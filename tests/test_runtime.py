from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import sqlite3
import stat
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psutil
import pytest

import hermes_orchestrator.runtime as runtime_module
from hermes_orchestrator.cells import DEVELOPMENT_LANE, HARNESS_LANE, REVIEW_LANE
from hermes_orchestrator.channel_hub import ChannelLauncher
from hermes_orchestrator.channel_names import control_env_names
from hermes_orchestrator.cmux import CmuxWorkspaceGroup
from hermes_orchestrator.cmux_surfaces import (
    CHANNEL_ENTRY,
    SKIP_PERMISSIONS_FLAG,
    CmuxLeadSeater,
    CmuxSurfaceBindings,
    CmuxSurfaceReconciler,
    CmuxSurfaceRef,
)
from hermes_orchestrator.codex_merger import MERGER_MODEL, MERGER_PROVIDER
from hermes_orchestrator.config import load_settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.launch_packages import render_instructions_document
from hermes_orchestrator.orchestrator_workspace import OrchestratorWorkspaceLifecycle
from hermes_orchestrator.profiles import JsonCommand, SubprocessJsonCommand
from hermes_orchestrator.project_teams import ProjectTeamService
from hermes_orchestrator.provider_sessions import ProviderSessionReceipts
from hermes_orchestrator.runtime import (
    DaemonAlreadyRunning,
    RuntimeArtifactObservation,
    _bounded_tree_size,
    _harness_lead_cwd,
    inventory_runtimes,
    open_runtime,
    resolve_sidecar_entry,
    runtime_keep_set_decision,
)
from hermes_orchestrator.scheduler import Scheduler
from hermes_orchestrator.system_winddown import (
    complete_resume,
    request_resume,
    request_wind_down,
)


class EligibleProfileCommand(JsonCommand):
    def __init__(self) -> None:
        self.config_dirs: list[str] = []

    def run_json(
        self,
        command: list[str],
        env: dict[str, str],
    ) -> dict[str, object]:
        assert command == ["claude", "auth", "status", "--json"]
        self.config_dirs.append(env["CLAUDE_CONFIG_DIR"])
        return {
            "loggedIn": True,
            "authMethod": "claude.ai",
            "apiProvider": "firstParty",
            "subscriptionType": "max",
            "email": "must-not-be-persisted@example.test",
        }


class PartiallyLoggedOutProfileCommand(JsonCommand):
    """INFRA-390 (live incident 2026-09-19): one profile probes as
    logged out -- the ``{"loggedIn": false}`` body
    ``SubprocessJsonCommand.run_json`` now returns for an exit-1
    ``claude auth status --json`` instead of raising
    ``CalledProcessError`` -- while every other profile probes
    eligible, proving ``open_runtime`` seats every healthy profile
    instead of crash-looping the whole daemon on the one unavailable
    account."""

    def __init__(self, unavailable_alias: str) -> None:
        self._unavailable_alias = unavailable_alias
        self.config_dirs: list[str] = []

    def run_json(
        self,
        command: list[str],
        env: dict[str, str],
    ) -> dict[str, object]:
        assert command == ["claude", "auth", "status", "--json"]
        config_dir = env["CLAUDE_CONFIG_DIR"]
        self.config_dirs.append(config_dir)
        if self._unavailable_alias in config_dir:
            return {"loggedIn": False}
        return {
            "loggedIn": True,
            "authMethod": "claude.ai",
            "apiProvider": "firstParty",
            "subscriptionType": "max",
            "email": "must-not-be-persisted@example.test",
        }


class OneAliasCrashesViaRealSubprocessCommand(JsonCommand):
    """Sol correction c506a423 packet 2 (INFRA-390 M1): unlike
    :class:`PartiallyLoggedOutProfileCommand` above (which only ever
    RETURNS a ``{"loggedIn": false}`` dict), one alias here goes
    through the REAL ``SubprocessJsonCommand`` against a real exit-1
    script with no parseable stdout -- a genuine probe crash, the
    actual incident this issue names (live 2026-09-19: a whole
    supervisor startup crash-looped on one profile's probe boundary
    failure). Every other alias still probes healthy through a plain
    dict, so ``open_runtime`` must seat those and only mark the
    crashing one ineligible."""

    def __init__(self, crashing_alias: str, crashing_script: Path) -> None:
        self._crashing_alias = crashing_alias
        self._crashing_script = crashing_script
        self._real = SubprocessJsonCommand(timeout_seconds=5.0)
        self.config_dirs: list[str] = []

    def run_json(
        self,
        command: list[str],
        env: dict[str, str],
    ) -> dict[str, object]:
        assert command == ["claude", "auth", "status", "--json"]
        config_dir = env["CLAUDE_CONFIG_DIR"]
        self.config_dirs.append(config_dir)
        if self._crashing_alias in config_dir:
            return self._real.run_json(
                [str(self._crashing_script), *command[1:]], env
            )
        return {
            "loggedIn": True,
            "authMethod": "claude.ai",
            "apiProvider": "firstParty",
            "subscriptionType": "max",
            "email": "must-not-be-persisted@example.test",
        }


class FakeKeychain:
    def __init__(self) -> None:
        self.reads: list[tuple[str, str]] = []

    def read(self, service: str, account: str) -> str:
        self.reads.append((service, account))
        return "linear-token"


def active_repo(
    tmp_path: Path, lead_worktree: Path | None = None
) -> tuple[Path, Path]:
    config = tmp_path / "config"
    config.mkdir()
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts/codex-merger.md").write_text("# merger\n", encoding="utf-8")
    (tmp_path / "prompts/claude-lead.md").write_text(
        "Work only on explicitly queued work.\n",
        encoding="utf-8",
    )
    # INFRA-260: seat_packages._PROMPT_FILES now carries a durable
    # default prompt asset for "orchestrator" too -- a configured repo
    # carries every durable-default prompt a real checkout carries.
    (tmp_path / "prompts/hermes-orchestrator.md").write_text(
        "# hermes-orchestrator.md\n\nOrchestrator instructions.\n",
        encoding="utf-8",
    )
    lead_worktree_line = (
        f"    lead_worktree: {lead_worktree}\n" if lead_worktree is not None else ""
    )
    (config / "projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: engineering\n"
        f"    repo_path: {tmp_path}\n"
        f"{lead_worktree_line}"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n",
        encoding="utf-8",
    )
    (config / "policies.yaml").write_text("mode: observe\n", encoding="utf-8")
    (config / "policies.local.yaml").write_text(
        "mode: active\n",
        encoding="utf-8",
    )
    (config / "linear.yaml").write_text(
        "assignee_ids: {operator: user-operator, ryan: user-ryan}\n"
        "teams:\n"
        "  engineering:\n"
        "    team_id: team-engineering\n"
        "    status_ids:\n"
        "      Todo: state-todo\n"
        "      In Development: state-development\n"
        "      Review: state-review\n"
        "      QA: state-qa\n"
        "      Done: state-done\n",
        encoding="utf-8",
    )
    (config / "profiles.yaml").write_text(
        "profiles:\n"
        f"  - {{alias: max-a, config_dir: {tmp_path / 'max-a'}}}\n"
        f"  - {{alias: max-b, config_dir: {tmp_path / 'max-b'}}}\n"
        f"  - {{alias: max-c, config_dir: {tmp_path / 'max-c'}}}\n"
        f"  - {{alias: max-d, config_dir: {tmp_path / 'max-d'}}}\n",
        encoding="utf-8",
    )
    return tmp_path, tmp_path / "state"


@dataclass(frozen=True)
class _FakeSnapshot:
    pressure: str
    can_admit: bool


def seed_live_fable_cell(
    state_dir: Path,
    *,
    cell_id: str = "cell-1",
    project_key: str = "demo",
) -> None:
    """Seed a durable, already-live development-lane cell before the
    daemon is opened, so ``open_runtime``'s INFRA-187 reconciliation has
    an existing Fable member to converge onto immediately."""

    stamp = datetime(2026, 8, 28, tzinfo=UTC).isoformat()
    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO project_cells("
                "cell_id, project_key, state, profile_alias, session_id, "
                "created_at, updated_at, lane_role) "
                "VALUES (?, ?, 'active', 'max-c', "
                "'11111111-1111-1111-1111-111111111111', ?, ?, "
                "'development')",
                (cell_id, project_key, stamp, stamp),
            )
    finally:
        database.close()


def seed_ready_reviewer_channel(
    state_dir: Path,
    *,
    project_key: str = "demo",
    thread_id: str = "thr-1",
    generation: int = 1,
    proven: bool,
) -> None:
    """Seed a durable ``ready`` reviewer channel before the daemon is
    opened. ``proven=False`` reproduces a legacy pre-INFRA-187 channel
    (NULL model/provider/model_verified_at) that requires the merger's
    own recovery-time reconciliation before it may ever bind."""

    stamp = datetime(2026, 8, 28, tzinfo=UTC).isoformat()
    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO reviewer_channels("
                "project_key, thread_id, generation, state, "
                "integration_branch, model, provider, model_verified_at, "
                "created_at, updated_at) "
                "VALUES (?, ?, ?, 'ready', 'main', ?, ?, ?, ?, ?)",
                (
                    project_key,
                    thread_id,
                    generation,
                    MERGER_MODEL if proven else None,
                    MERGER_PROVIDER if proven else None,
                    stamp if proven else None,
                    stamp,
                    stamp,
                ),
            )
    finally:
        database.close()


def test_active_runtime_assembles_live_dispatch_without_identity_persistence(
    tmp_path: Path,
) -> None:
    repo_root, state_dir = active_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)
    profiles = EligibleProfileCommand()
    keychain = FakeKeychain()

    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=profiles,
        keychain=keychain,
        base_env={},
    )
    try:
        assert runtime.dispatch is not None
        assert runtime.cells is not None
        assert [health.profile_alias for health in runtime.profile_health] == [
            "max-a",
            "max-b",
            "max-c",
            "max-d",
        ]
        assert all(health.eligible for health in runtime.profile_health)
        assert len(profiles.config_dirs) == 4
        # Sol correction a06cbce0: the daemon's own seeding bootstraps
        # each profile, so eligibility implies no first-run dialogs.
        for alias in ("max-a", "max-b", "max-c", "max-d"):
            document = json.loads(
                (tmp_path / alias / ".claude.json").read_text(encoding="utf-8")
            )
            assert document["hasCompletedOnboarding"] is True
            trusted = document["projects"][str(tmp_path)]
            assert trusted["hasTrustDialogAccepted"] is True
        assert keychain.reads == [
            ("hermes-orchestrator-linear", "default"),
            ("hermes-orchestrator-github", "default"),
            ("hermes-orchestrator-circleci", "default"),
        ]
        assert runtime.merge_flow is not None
        # INFRA-419: without cmux the seat-packet wake is still composed,
        # signal-less, so the pending listing says ``cmux_not_configured``.
        assert settings.cmux is None
        assert runtime.seat_packet_wakes is not None
        assert runtime.seat_packet_wakes._signal is None
        assert (settings.state_dir / "manifests").is_dir()
        assert runtime.database.scalar("SELECT count(*) FROM profile_leases") == 0
    finally:
        runtime.close()


def test_active_runtime_startup_survives_one_logged_out_profile(
    tmp_path: Path,
) -> None:
    """INFRA-390 (live incident 2026-09-19): a logged-out profile's
    ``claude auth status --json`` exits 1 with a valid ``{"loggedIn":
    false}`` body -- ``SubprocessJsonCommand.run_json`` now returns
    that body instead of raising ``CalledProcessError``, so
    ``open_runtime``'s per-profile health loop records it ineligible
    and keeps checking every other profile, instead of the whole
    forward-activation/rollback startup dying with every other
    profile (including a healthy one) never even probed."""

    from hermes_orchestrator.profiles import NOT_LOGGED_IN_REASON

    repo_root, state_dir = active_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)
    profiles = PartiallyLoggedOutProfileCommand(unavailable_alias="max-b")
    keychain = FakeKeychain()

    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=profiles,
        keychain=keychain,
        base_env={},
    )
    try:
        # Startup did not raise, and probed all four profiles --
        # the one unavailable profile never aborted the others.
        assert len(profiles.config_dirs) == 4
        by_alias = {
            health.profile_alias: health for health in runtime.profile_health
        }
        assert set(by_alias) == {"max-a", "max-b", "max-c", "max-d"}
        assert (by_alias["max-b"].eligible, by_alias["max-b"].reason) == (
            False,
            NOT_LOGGED_IN_REASON,
        )
        for alias in ("max-a", "max-c", "max-d"):
            assert by_alias[alias].eligible is True
            assert by_alias[alias].reason == "eligible"
        # The rest of startup proceeded normally on the healthy
        # profiles -- no global crash, no new credential subsystem.
        assert runtime.dispatch is not None
        assert runtime.cells is not None
        assert runtime.merge_flow is not None
    finally:
        runtime.close()


def test_active_runtime_startup_survives_one_probe_that_crashes(
    tmp_path: Path,
) -> None:
    """Sol correction c506a423 packet 2 (INFRA-390 M1): the test above
    only proves a REAL logged-out verdict (a returned dict) does not
    crash startup. It never proves the actual incident -- a probe that
    genuinely RAISES. Here one alias's probe runs a real exit-1 script
    with unparseable stdout through the real ``SubprocessJsonCommand``
    (so ``ProbeFailed`` is raised by production code, not injected),
    next to a healthy alias probed by a plain dict.

    This test FAILS on origin/main: comparing origin/main's
    ``src/hermes_orchestrator/profiles.py`` (unchanged since this
    branch's own parent, 5a3c59d4, per
    ``git log --oneline 5a3c59d4..origin/main -- .../profiles.py``
    producing no commits) against this corrected head shows
    ``SubprocessJsonCommand.run_json`` on origin/main has no
    ``except subprocess.CalledProcessError`` / ``except OSError``
    clause at all -- ``check=True`` lets a non-zero exit's
    ``CalledProcessError`` propagate straight out of ``run_json`` --
    and ``ClaudeProfileProbe.check`` on origin/main catches only
    ``ProbeTimedOut``, not a general exception, so that
    ``CalledProcessError`` propagates uncaught through ``check()``,
    the per-profile health loop, and ``open_runtime`` itself: this
    test would fail with an unhandled ``CalledProcessError`` instead
    of reaching any assertion."""

    repo_root, state_dir = active_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)

    crashing_script = tmp_path / "crashing-claude"
    crashing_script.write_text(
        "#!/bin/sh\necho 'unexpected crash' 1>&2\nexit 1\n",
        encoding="utf-8",
    )
    crashing_script.chmod(0o755)

    profiles = OneAliasCrashesViaRealSubprocessCommand(
        crashing_alias="max-b", crashing_script=crashing_script
    )
    keychain = FakeKeychain()

    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=profiles,
        keychain=keychain,
        base_env={},
    )
    try:
        # Startup completed and probed all four profiles -- the one
        # crashing probe never aborted the others.
        assert len(profiles.config_dirs) == 4
        by_alias = {
            health.profile_alias: health for health in runtime.profile_health
        }
        assert set(by_alias) == {"max-a", "max-b", "max-c", "max-d"}
        # The crashing probe is its own typed, ineligible outcome --
        # never a login verdict, never a crash: the script's exit 1
        # carries no parseable stdout, so this is ``probe_failed``,
        # never ``not_logged_in``.
        assert by_alias["max-b"].eligible is False
        assert by_alias["max-b"].reason == "probe_failed"
        for alias in ("max-a", "max-c", "max-d"):
            assert by_alias[alias].eligible is True
            assert by_alias[alias].reason == "eligible"
        # The rest of startup proceeded normally on the healthy
        # profiles -- no global crash.
        assert runtime.dispatch is not None
        assert runtime.cells is not None
        assert runtime.merge_flow is not None
    finally:
        runtime.close()


def test_only_one_live_runtime_can_own_daemon_state(tmp_path: Path) -> None:
    repo_root, state_dir = active_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)
    first = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        with pytest.raises(DaemonAlreadyRunning, match="already running"):
            open_runtime(
                settings,
                enable_live=True,
                profile_command=EligibleProfileCommand(),
                keychain=FakeKeychain(),
                base_env={},
            )
    finally:
        first.close()

    replacement = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    replacement.close()


def test_daemon_lock_closes_handle_when_acquire_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Handle:
        closed = False

        def fileno(self) -> int:
            return 42

        def close(self) -> None:
            self.closed = True

    handle = Handle()
    monkeypatch.setattr(Path, "open", lambda *args, **kwargs: handle)

    def fail_flock(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise OSError("flock failed")

    monkeypatch.setattr(runtime_module.fcntl, "flock", fail_flock)
    lock = runtime_module._DaemonLock(tmp_path / "daemon.lock")

    with pytest.raises(OSError, match="flock failed"):
        lock.acquire()

    assert handle.closed is True


def test_daemon_lock_closes_handle_when_unlock_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Handle:
        closed = False

        def fileno(self) -> int:
            return 42

        def close(self) -> None:
            self.closed = True

    handle = Handle()
    monkeypatch.setattr(Path, "open", lambda *args, **kwargs: handle)
    calls = 0

    def flaky_flock(*args, **kwargs):  # type: ignore[no-untyped-def]
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("unlock failed")

    monkeypatch.setattr(runtime_module.fcntl, "flock", flaky_flock)
    lock = runtime_module._DaemonLock(tmp_path / "daemon.lock")
    lock.acquire()

    with pytest.raises(OSError, match="unlock failed"):
        lock.release()

    assert handle.closed is True


def test_runtime_releases_daemon_lock_when_database_close_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root, state_dir = active_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)

    class RecordingLock:
        acquired = False
        released = False

        def acquire(self) -> None:
            self.acquired = True

        def release(self) -> None:
            self.released = True

    class ClosingDatabase:
        def close(self) -> None:
            raise RuntimeError("database close failed")

    lock = RecordingLock()
    database = ClosingDatabase()
    monkeypatch.setattr(runtime_module, "_DaemonLock", lambda path: lock)
    monkeypatch.setattr(
        runtime_module.Database,
        "open",
        classmethod(lambda cls, path: database),
    )
    monkeypatch.setattr(
        runtime_module,
        "EventStore",
        lambda value: (_ for _ in ()).throw(ValueError("assembly failed")),
    )

    with pytest.raises(RuntimeError, match="database close failed"):
        open_runtime(settings, enable_live=True)

    assert lock.acquired is True
    assert lock.released is True


def test_observation_runtime_never_loads_live_credentials(tmp_path: Path) -> None:
    repo_root, state_dir = active_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)
    keychain = FakeKeychain()

    runtime = open_runtime(settings, enable_live=False, keychain=keychain)
    try:
        assert runtime.dispatch is None
        assert runtime.cells is None
        assert runtime.profile_health == ()
        assert keychain.reads == []
    finally:
        runtime.close()


def test_active_runtime_fails_closed_without_lead_contract(tmp_path: Path) -> None:
    repo_root, state_dir = active_repo(tmp_path)
    (repo_root / "prompts/claude-lead.md").unlink()
    settings = load_settings(repo_root, state_dir)

    with pytest.raises(ValueError, match="claude-lead"):
        open_runtime(
            settings,
            enable_live=True,
            profile_command=EligibleProfileCommand(),
            keychain=FakeKeychain(),
            base_env={},
        )


def test_circleci_token_is_read_only_when_a_project_uses_circleci(
    tmp_path: Path,
) -> None:
    repo_root, state_dir = active_repo(tmp_path)
    projects = repo_root / "config" / "projects.yaml"
    projects.write_text(
        projects.read_text(encoding="utf-8").replace(
            "    github_repo:", "    ci: none\n    github_repo:"
        ),
        encoding="utf-8",
    )
    settings = load_settings(repo_root, state_dir)
    assert all(project.ci == "none" for project in settings.projects.values())
    keychain = FakeKeychain()
    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=keychain,
        base_env={},
    )
    try:
        assert keychain.reads == [
            ("hermes-orchestrator-linear", "default"),
            ("hermes-orchestrator-github", "default"),
        ]
        assert runtime.merge_flow is not None
    finally:
        runtime.close()


def test_active_runtime_wires_lead_terminal_wakes_as_completion_sink(
    tmp_path: Path,
) -> None:
    repo_root, state_dir = active_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)

    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        assert runtime.lead_wakes is not None
        assert runtime.cells is not None
        assert runtime.cells._completion_sink is runtime.lead_wakes
    finally:
        runtime.close()


def test_observation_runtime_still_exposes_lead_wakes(tmp_path: Path) -> None:
    repo_root, state_dir = active_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)

    runtime = open_runtime(settings, enable_live=False)
    try:
        # The Hermes pending_wakes surface works even without a live lead.
        assert runtime.lead_wakes is not None
        assert runtime.lead_wakes.pending() == ()
    finally:
        runtime.close()


def seed_idle_runnable_seat(
    state_dir: Path,
    *,
    project_key: str = "demo",
    issue_id: str = "INFRA-1",
    session_id: str = "22222222-2222-4222-8222-222222222222",
) -> None:
    """Seed a durable ACTIVE development cell that is genuinely idle
    (its session recorded a Stop and never started a turn since), one
    queued dependency-ready admitted issue, and a fresh green resource
    sample -- every predicate ``commit_work_ready`` requires -- before
    the daemon opens its own persistent connection over the same file.
    """

    now = datetime.now(UTC).isoformat()
    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO project_cells(cell_id, project_key, state, "
                "profile_alias, session_id, created_at, updated_at, "
                "lane_role) VALUES ('cell-idle', ?, 'active', 'max-c', "
                "?, ?, ?, 'development')",
                (project_key, session_id, now, now),
            )
            connection.execute(
                "INSERT INTO admitted_issues(issue_id, project_key, "
                "priority, state, instruction_id, dependency_ready, "
                "overlap_risk, admitted_at, updated_at) VALUES "
                "(?, ?, 1, 'queued', 'chat-1', 1, 0, ?, ?)",
                (issue_id, project_key, now, now),
            )
            connection.execute(
                "INSERT INTO resource_samples(sample_id, sampled_at, "
                "pressure, available_memory_bytes, total_memory_bytes, "
                "swap_used_bytes, load_one, logical_cpus, disk_json, "
                "managed_rss_bytes) VALUES ('sample-1', ?, 'green', 1, 2, "
                "0, 0.1, 8, '{}', 0)",
                (now,),
            )
            connection.execute(
                "INSERT INTO events(event_id, event_type, aggregate_type, "
                "aggregate_id, occurred_at, actor, payload_json) VALUES "
                "('evt-stop', 'lead_turn.stopped', 'lead_session', ?, ?, "
                "'lead', '{}')",
                (session_id, now),
            )
    finally:
        database.close()


def test_runtime_wires_replenishment_to_work_ready_wakes(tmp_path: Path) -> None:
    """INFRA-215: both the post-merge advance path and child settlement
    are wired, in ``open_runtime``, to the SAME immediate-replenishment
    function -- the one that makes the daemon's per-tick
    ``commit_work_ready`` call right away instead of waiting for the
    next maintenance tick."""

    repo_root, state_dir = active_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)
    seed_idle_runnable_seat(state_dir)

    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        assert runtime.post_merge is not None
        assert runtime.lead_children is not None
        assert runtime.post_merge.replenish is not None
        assert runtime.post_merge.replenish is runtime.lead_children._replenish

        runtime.post_merge.replenish("demo")

        assert runtime.lead_wakes is not None
        pending = runtime.lead_wakes.pending()
        assert len(pending) == 1
        assert pending[0].kind == "work_ready"
        assert pending[0].issue_id == "INFRA-1"
    finally:
        runtime.close()


def test_runtime_wires_control_operations_and_originating_seat(
    tmp_path: Path,
) -> None:
    """INFRA-252: the daemon's ONE ``control_operations`` store is
    threaded into both ``merge_flow.reviews`` (a proven merge's
    ``review.settled`` receipt) and ``post_merge`` (a verified
    activation's ``merge.activated`` receipt), and both carry an
    ``originating_seat`` resolver reading the SAME durable
    ``lead_assignments``/``project_cells`` rows."""

    repo_root, state_dir = active_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)
    seed_idle_runnable_seat(state_dir)

    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        assert runtime.merge_flow is not None
        assert runtime.post_merge is not None
        assert runtime.control_operations is not None
        assert (
            runtime.merge_flow.reviews.control_operations
            is runtime.control_operations
        )
        assert (
            runtime.post_merge.control_operations is runtime.control_operations
        )
        assert callable(runtime.merge_flow.reviews.originating_seat)
        assert callable(runtime.post_merge.originating_seat)
        # INFRA-252 (Sol restart-safety correction): the daemon's own
        # ``ReviewService`` is wired onto ``post_merge`` so restart
        # repair reaches both halves through one call.
        assert runtime.post_merge.reviews is runtime.merge_flow.reviews

        candidate_sha = "a" * 40
        # No assignment and no provenance yet: both resolvers fall
        # back to the seeded active development cell for "demo".
        assert runtime.merge_flow.reviews.originating_seat(
            "demo", "INFRA-9", candidate_sha
        ) == (
            ("cell-idle", "22222222-2222-4222-8222-222222222222"),
            "legacy_assignment",
        )
        assert runtime.post_merge.originating_seat(
            "demo", "INFRA-9", candidate_sha
        ) == (
            ("cell-idle", "22222222-2222-4222-8222-222222222222"),
            "legacy_assignment",
        )

        # A published assignment for a DIFFERENT session/cell takes
        # precedence over the active-cell fallback, and both resolvers
        # agree -- they read the same durable table.
        stamp = datetime.now(UTC).isoformat()
        with runtime.database.transaction() as connection:
            connection.execute(
                "INSERT INTO lead_assignments("
                "assignment_id, schema_version, project_key, issue_id, "
                "cell_id, session_id, profile_alias, instruction_id, "
                "queue_transition, state, created_at, updated_at, "
                "acknowledged_at, package_hash) VALUES "
                "('assign-1', 1, 'demo', 'INFRA-9', 'cell-origin', "
                "'33333333-3333-4333-8333-333333333333', 'max-a', "
                "'chat-1', 'queued->in_development', 'published', "
                "?, ?, NULL, NULL)",
                (stamp, stamp),
            )

        expected = (
            ("cell-origin", "33333333-3333-4333-8333-333333333333"),
            "legacy_assignment",
        )
        assert (
            runtime.merge_flow.reviews.originating_seat(
                "demo", "INFRA-9", candidate_sha
            )
            == expected
        )
        assert (
            runtime.post_merge.originating_seat(
                "demo", "INFRA-9", candidate_sha
            )
            == expected
        )
    finally:
        runtime.close()


def test_active_runtime_assembles_cmux_visibility_when_configured(
    tmp_path: Path,
) -> None:
    repo_root, state_dir = active_repo(tmp_path)
    (repo_root / "config/cmux.yaml").write_text(
        "cli:\n  - /apps/cmux\n", encoding="utf-8"
    )
    settings = load_settings(repo_root, state_dir)
    keychain = FakeKeychain()

    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=keychain,
        base_env={},
    )
    try:
        assert runtime.cmux_bindings is not None
        assert runtime.cmux_reconciler is not None
        assert runtime.cmux_hibernation is not None
        # The lead-intake router is part of production composition, so
        # published corrections and wakes actually reach classic seats.
        assert runtime.lead_intake is not None
        # INFRA-419: so is the seat-packet wake, over the real signal
        # route -- a published review packet reaches its Reviewer pane.
        assert runtime.seat_packet_wakes is not None
        assert runtime.seat_packet_wakes._signal is not None
        # The cmux socket password is read lazily at call time, never
        # during assembly: the documented credential read order holds.
        assert keychain.reads == [
            ("hermes-orchestrator-linear", "default"),
            ("hermes-orchestrator-github", "default"),
            ("hermes-orchestrator-circleci", "default"),
        ]
    finally:
        runtime.close()


def test_observation_runtime_exposes_bindings_without_a_cmux_port(
    tmp_path: Path,
) -> None:
    repo_root, state_dir = active_repo(tmp_path)
    (repo_root / "config/cmux.yaml").write_text(
        "cli:\n  - /apps/cmux\n", encoding="utf-8"
    )
    settings = load_settings(repo_root, state_dir)

    runtime = open_runtime(settings, enable_live=False)
    try:
        assert runtime.cmux_bindings is not None
        assert runtime.cmux_reconciler is None
        assert runtime.cmux_hibernation is None
    finally:
        runtime.close()


# ---------------------------------------------------------------------------
# INFRA-215 (role-packages plan Task 4): the daemon-owned production
# orchestrator lifecycle (``open_runtime``'s ``enable_live`` composition)
# resolves and consumes the SAME bound role package the manual
# ``orchestrator-workspace`` CLI boundary does, for the SAME durable
# generation, injecting it into ``OrchestratorWorkspaceLifecycle`` instead
# of always launching the legacy unmanaged command.
# ---------------------------------------------------------------------------


def _write_orchestrator_role(
    repo_root: Path,
    *,
    prompt_name: str = "claude-orchestrator.md",
    instructions: str = "# claude-orchestrator.md\n\nOrchestrator instructions.\n",
    model: str = "gpt-5.6-sol",
    runtime: str | None = None,
    required_skills: list[str] | None = None,
    optional_skills: list[str] | None = None,
    goal: str | None = None,
) -> None:
    """Configure ``roles.orchestrator.prompt_file`` (and friends), the
    one durable role-input shape ``RoleBindingsConfig.resolve`` accepts
    -- mirrors ``tests/test_cli.py``'s own ``_write_orchestrator_role``
    helper for the CLI-boundary tests this daemon-boundary suite is
    the production-composition counterpart to."""

    lines = ["orchestrator:", f"  prompt_file: {prompt_name}", f"  model: {model}"]
    if runtime is not None:
        lines.append(f"  runtime: {runtime}")
    if required_skills:
        lines.append(f"  required_skills: [{', '.join(required_skills)}]")
    if optional_skills:
        lines.append(f"  optional_skills: [{', '.join(optional_skills)}]")
    if goal:
        lines.append(f"  goal: {goal}")
    (repo_root / "config" / "roles.yaml").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )
    (repo_root / "prompts" / prompt_name).write_text(instructions, encoding="utf-8")


def _seed_active_orchestrator_generation(
    state_dir: Path, *, generation: int
) -> None:
    """Directly durable-seed a successor active orchestrator binding
    (what a real workspace rebuild's successor generation would leave
    behind) so ``CmuxSurfaceBindings.active_orchestrator()`` reports
    ``generation`` without ever driving a real cmux workspace through
    this test suite."""

    stamp = datetime(2026, 9, 7, tzinfo=UTC).isoformat()
    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO cmux_surface_bindings("
                "binding_id, role, workspace_uuid, surface_uuid, "
                "generation, state, created_at, updated_at) "
                "VALUES (?, 'orchestrator', 'ws-succ', 'surf-succ', ?, "
                "'active', ?, ?)",
                (f"binding-gen-{generation}", generation, stamp, stamp),
            )
    finally:
        database.close()


def test_daemon_composes_orchestrator_lifecycle_from_the_bound_launch_package(
    tmp_path: Path,
) -> None:
    """The daemon's own production composition (not the manual CLI
    boundary) resolves the configured orchestrator role package and
    injects it into ``OrchestratorWorkspaceLifecycle`` -- the composed
    pane command carries the bound model, ordered required-then-
    optional skills, and ``--in <package dir>``, and the materialized
    document on disk matches the exact rendered snapshot."""

    repo_root, state_dir = active_repo(tmp_path)
    (repo_root / "config/cmux.yaml").write_text(
        "cli:\n  - /apps/cmux\n", encoding="utf-8"
    )
    _write_orchestrator_role(
        repo_root,
        instructions="# claude-orchestrator.md\n\nOrchestrator instructions.\n",
        required_skills=["superpowers:testing", "superpowers:git"],
        optional_skills=["superpowers:refactor"],
        goal="keep the fleet healthy",
    )
    settings = load_settings(repo_root, state_dir)

    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        assert runtime.orchestrator_workspace is not None
        lifecycle = runtime.orchestrator_workspace.lifecycle
        package = lifecycle.package
        assert package is not None
        assert package.role == "orchestrator"
        assert package.runtime == "hermes"
        assert package.model == "gpt-5.6-sol"
        assert package.required_skills == (
            "superpowers:testing",
            "superpowers:git",
        )
        assert package.optional_skills == ("superpowers:refactor",)
        assert package.agents_path is not None
        assert package.agents_path.is_relative_to(state_dir / "packages")

        assert lifecycle.hermes_command == (
            "hermes chat --continue orchestrator --create-if-missing "
            "--model gpt-5.6-sol --skills superpowers:testing "
            "--skills superpowers:git --skills superpowers:refactor "
            f"--in {package.agents_path.parent}"
        )

        rendered = package.agents_path.read_text(encoding="utf-8")
        assert rendered == render_instructions_document(
            "# claude-orchestrator.md\n\nOrchestrator instructions.\n",
            goal="keep the fleet healthy",
            required_skills=("superpowers:testing", "superpowers:git"),
            optional_skills=("superpowers:refactor",),
        )
    finally:
        runtime.close()


_CONFIGURED_WORKSPACE_TOPOLOGY_ROLES_YAML = (
    "version: 2\n"
    "templates:\n"
    "  orchestrator:\n"
    "    kind: orchestrator\n"
    "    purpose: Global portfolio orchestrator\n"
    "    runtime: hermes\n"
    "    model: gpt-5.6-sol\n"
    "    visible_panel: true\n"
    "    role_package: portfolio-orchestrator-v1\n"
    "    wake_route: orchestrator-surface\n"
    "    workspace:\n"
    "      name: harness-architecture-coordinator\n"
    "      session_name: harness-architecture-coordinator\n"
    "      title: Harness Architecture Coordinator\n"
    "  implementer:\n"
    "    kind: implementer\n"
    "    purpose: Implementer\n"
    "    runtime: claude-code\n"
    "    model: fable\n"
    "    visible_panel: true\n"
    "    role_package: project-implementer-v1\n"
    "    wake_route: channel\n"
    "  merger:\n"
    "    kind: merger\n"
    "    purpose: Merger\n"
    "    runtime: codex\n"
    "    model: gpt-5.6-sol\n"
    "    visible_panel: true\n"
    "    role_package: bounded-merger-v1\n"
    "    wake_route: none\n"
    "assignments:\n"
    "  - project: null\n"
    "    role: orchestrator\n"
    "    required: true\n"
    "    lane_role: orchestrator\n"
    "  - project: demo\n"
    "    role: implementer\n"
    "    required: true\n"
    "    lane_role: development\n"
    "  - project: demo\n"
    "    role: merger\n"
    "    required: true\n"
    "    lane_role: merger\n"
)


def test_daemon_composes_orchestrator_lifecycle_under_configured_workspace_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-287: a configured Coordinator workspace identity
    (``config/roles.yaml``'s ``templates.orchestrator.workspace:``
    block, reached through a version-2 topology) reaches the daemon's
    own production composition -- the composed lifecycle's
    ``name``/``session_name``/``title`` are the CONFIGURED values, not
    the legacy ``orchestrator``/``Orchestrator`` defaults ``open_runtime``
    used to hard-code before ``coordinator_identity.
    resolve_coordinator_identity`` existed."""

    from tests.test_orchestrator_workspace import FakeWorkspacePort

    repo_root, state_dir = active_repo(tmp_path)
    (repo_root / "config/cmux.yaml").write_text(
        "cli:\n  - /apps/cmux\n", encoding="utf-8"
    )
    (repo_root / "config" / "roles.yaml").write_text(
        _CONFIGURED_WORKSPACE_TOPOLOGY_ROLES_YAML, encoding="utf-8"
    )
    settings = load_settings(repo_root, state_dir)
    assert settings.topology_error is None
    assert settings.coordinator_workspace is not None

    port = FakeWorkspacePort()
    monkeypatch.setattr(runtime_module, "CmuxCliAdapter", lambda *a, **k: port)
    monkeypatch.setattr(
        "hermes_orchestrator.orchestrator_workspace.PsProcessLineage",
        lambda: port,
    )

    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        owner = runtime.orchestrator_workspace
        assert owner is not None
        lifecycle = owner.lifecycle
        assert lifecycle.name == "harness-architecture-coordinator"
        assert lifecycle.session_name == "harness-architecture-coordinator"
        assert lifecycle.title == "Harness Architecture Coordinator"
    finally:
        runtime.close()


_UNMANAGED_ORCHESTRATOR_TOPOLOGY_ROLES_YAML = (
    _CONFIGURED_WORKSPACE_TOPOLOGY_ROLES_YAML.replace(
        "  - project: null\n"
        "    role: orchestrator\n"
        "    required: true\n"
        "    lane_role: orchestrator\n",
        "  - project: null\n"
        "    role: orchestrator\n"
        "    required: true\n"
        "    lane_role: orchestrator\n"
        "    managed: false\n",
    )
)


_CLAUDE_CODE_ORCHESTRATOR_TOPOLOGY_ROLES_YAML = (
    "version: 2\n"
    "templates:\n"
    "  orchestrator:\n"
    "    kind: orchestrator\n"
    "    purpose: Global portfolio orchestrator\n"
    "    runtime: claude-code\n"
    "    model: claude-fable-5\n"
    "    profile: max-a\n"
    "    unattended: true\n"
    "    visible_panel: true\n"
    "    role_package: portfolio-orchestrator-v1\n"
    "    wake_route: orchestrator-surface\n"
    "  implementer:\n"
    "    kind: implementer\n"
    "    purpose: Implementer\n"
    "    runtime: claude-code\n"
    "    model: fable\n"
    "    visible_panel: true\n"
    "    role_package: project-implementer-v1\n"
    "    wake_route: channel\n"
    "  merger:\n"
    "    kind: merger\n"
    "    purpose: Merger\n"
    "    runtime: codex\n"
    "    model: gpt-5.6-sol\n"
    "    visible_panel: true\n"
    "    role_package: bounded-merger-v1\n"
    "    wake_route: none\n"
    "assignments:\n"
    "  - project: null\n"
    "    role: orchestrator\n"
    "    required: true\n"
    "    lane_role: orchestrator\n"
    "  - project: demo\n"
    "    role: implementer\n"
    "    required: true\n"
    "    lane_role: development\n"
    "  - project: demo\n"
    "    role: merger\n"
    "    required: true\n"
    "    lane_role: merger\n"
)



_SHIPPED_COORDINATOR_PROMPT = (
    Path(__file__).resolve().parents[1] / "prompts" / "claude-coordinator.md"
)


def _orchestrator_daemon(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    roles_yaml: str,
    *,
    port: Any,
) -> Any:
    """One ``open_runtime`` composition over ``roles_yaml`` -- the
    daemon's own production composition -- with ``port`` standing in for
    the cmux adapter and the process table. The SHIPPED Coordinator
    prompt is the durable default asset, exactly as deployed."""

    repo_root, state_dir = tmp_path, tmp_path / "state"
    if not (repo_root / "config").exists():
        active_repo(tmp_path)
        (repo_root / "config/cmux.yaml").write_text(
            "cli:\n  - /apps/cmux\n", encoding="utf-8"
        )
        (repo_root / "prompts" / "claude-coordinator.md").write_text(
            _SHIPPED_COORDINATOR_PROMPT.read_text(encoding="utf-8"),
            encoding="utf-8",
        )
    (repo_root / "config" / "roles.yaml").write_text(roles_yaml, encoding="utf-8")
    monkeypatch.setattr(runtime_module, "CmuxCliAdapter", lambda *a, **k: port)
    monkeypatch.setattr(
        "hermes_orchestrator.orchestrator_workspace.PsProcessLineage",
        lambda: port,
    )
    settings = load_settings(repo_root, state_dir)
    assert settings.topology_error is None
    return open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )


def test_daemon_launches_the_shipped_claude_coordinator_and_proves_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-395 critiques C1 + C2 through the daemon's own production
    composition: the SHIPPED prompt, a port that runs the REAL
    ``validate_respawn_command``, a ``ps``-shaped process table. The
    Coordinator pane is created once under the profile's
    CLAUDE_CONFIG_DIR, its role is proven, and further maintenance
    ticks respawn nothing."""

    import asyncio
    import shlex as _shlex

    from hermes_orchestrator.cmux import validate_respawn_command
    from hermes_orchestrator.orchestrator_workspace import (
        COORDINATOR_PROGRESS_LOG,
        SEAT_ENV_NAMES,
        coordinator_kickoff,
    )
    from tests.test_orchestrator_workspace import ValidatingWorkspacePort

    port = ValidatingWorkspacePort()
    runtime = _orchestrator_daemon(
        tmp_path,
        monkeypatch,
        _CLAUDE_CODE_ORCHESTRATOR_TOPOLOGY_ROLES_YAML,
        port=port,
    )
    try:
        owner = runtime.orchestrator_workspace
        assert owner is not None
        lifecycle = owner.lifecycle
        package = lifecycle.package
        assert package is not None
        assert (package.runtime, package.model) == ("claude-code", "claude-fable-5")
        assert (package.profile, package.unattended) == ("max-a", True)
        command = lifecycle.hermes_command
        assert validate_respawn_command(command) == command
        assert _shlex.split(command) == [
            "claude",
            "--name",
            "orchestrator",
            "--model",
            "claude-fable-5",
            "--append-system-prompt-file",
            str(package.instructions_path),
            "--dangerously-skip-permissions",
            # INFRA-571: the first message names the progress log.
            coordinator_kickoff(tmp_path / "state" / COORDINATOR_PROGRESS_LOG),
        ]
        assert package.instructions_path.read_text(encoding="utf-8").startswith(
            _SHIPPED_COORDINATOR_PROMPT.read_text(encoding="utf-8")[:200]
        )

        state = asyncio.run(owner.start())
        assert owner.last_error is None
        assert state is not None and state.outcome == "created"
        assert port.created[-1]["lower_command"] == command
        assert set(port.created[-1]["env"]) == {
            "CLAUDE_CONFIG_DIR",
            *SEAT_ENV_NAMES,
        }
        for _ in range(2):
            ticked = asyncio.run(owner.tick())
            assert ticked is not None and ticked.outcome == "adopted"
        assert port.respawns == []
        assert len(port.created) == 1
    finally:
        runtime.close()


def test_daemon_keeps_a_claude_generation_after_the_topology_reverts_to_hermes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-395 critique I1: kickoff, CLAUDE_CONFIG_DIR and
    ``unattended`` derive from the FROZEN package, so reverting the
    topology to hermes (the first half of a rollback, before
    ``adopt-binding``) neither refuses the composition nor drops the
    daemon's owner -- the bound claude-code generation keeps being
    supervised, respawned with its own command."""

    import asyncio

    from tests.test_orchestrator_workspace import ValidatingWorkspacePort

    port = ValidatingWorkspacePort()
    claude_daemon = _orchestrator_daemon(
        tmp_path,
        monkeypatch,
        _CLAUDE_CODE_ORCHESTRATOR_TOPOLOGY_ROLES_YAML,
        port=port,
    )
    try:
        created = asyncio.run(claude_daemon.orchestrator_workspace.start())
        assert created is not None
    finally:
        claude_daemon.close()
    launched = port.created[-1]["lower_command"]

    reverted = _orchestrator_daemon(
        tmp_path,
        monkeypatch,
        _CONFIGURED_WORKSPACE_TOPOLOGY_ROLES_YAML.replace(
            "    workspace:\n"
            "      name: harness-architecture-coordinator\n"
            "      session_name: harness-architecture-coordinator\n"
            "      title: Harness Architecture Coordinator\n",
            "",
        ),
        port=port,
    )
    try:
        owner = reverted.orchestrator_workspace
        assert owner is not None  # the owner is NOT dropped
        assert owner.lifecycle.package is not None
        assert owner.lifecycle.package.runtime == "claude-code"
        assert owner.lifecycle.hermes_command == launched

        adopted = asyncio.run(owner.start())
        assert adopted is not None and adopted.outcome == "adopted"
        assert adopted.generation == created.generation

        port.kill_process(created.lower.surface_uuid)
        recovered = asyncio.run(owner.tick())
        assert recovered is not None and recovered.outcome == "recovered"
        assert [command for _ref, command in port.respawns] == [
            f"env CLAUDE_CONFIG_DIR={tmp_path / 'max-a'} {launched}"
        ]
        assert len(port.created) == 1
    finally:
        reverted.close()


def test_an_unattended_flip_never_changes_a_bound_generations_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-395 critique I5: ``unattended`` rides the generation's
    content hash. Flipping it in ``roles.yaml`` changes nothing a
    daemon restart or a respawn launches under the SAME generation --
    it shows up as ``binding_drift`` for ``adopt-binding`` to apply."""

    import asyncio

    from hermes_orchestrator.role_reconcile import reconcile_roles
    from tests.test_orchestrator_workspace import ValidatingWorkspacePort

    port = ValidatingWorkspacePort()
    attended_yaml = _CLAUDE_CODE_ORCHESTRATOR_TOPOLOGY_ROLES_YAML.replace(
        "    unattended: true\n", ""
    )
    first = _orchestrator_daemon(tmp_path, monkeypatch, attended_yaml, port=port)
    try:
        created = asyncio.run(first.orchestrator_workspace.start())
        assert created is not None
    finally:
        first.close()
    launched = port.created[-1]["lower_command"]
    assert "--dangerously-skip-permissions" not in launched

    flipped = _orchestrator_daemon(
        tmp_path,
        monkeypatch,
        _CLAUDE_CODE_ORCHESTRATOR_TOPOLOGY_ROLES_YAML,
        port=port,
    )
    try:
        owner = flipped.orchestrator_workspace
        assert owner is not None
        assert owner.lifecycle.hermes_command == launched
        port.kill_process(created.lower.surface_uuid)
        recovered = asyncio.run(owner.tick())
        assert recovered is not None and recovered.generation == created.generation
        assert [command for _ref, command in port.respawns] == [
            f"env CLAUDE_CONFIG_DIR={tmp_path / 'max-a'} {launched}"
        ]

        view = reconcile_roles(
            flipped.database,
            load_settings(tmp_path, tmp_path / "state").topology,
            project_keys=(),
            now=datetime.now(UTC),
        )
        [row] = [role for role in view.roles if role.kind == "orchestrator"]
        assert row.status == "drift"
        assert row.reason == (
            "binding_drift: unattended: desired True observed False"
        )
    finally:
        flipped.close()


def test_managed_false_leaves_the_active_binding_and_workspace_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-395 correction 5688ee45, packet 3, through the daemon's own
    production composition: the acceptance line is literal -- with
    ``managed: false`` the daemon performs ZERO workspace writes.
    Starting from a ledger with an ACTIVE binding and a live hermes
    workspace, two unmanaged restarts compose no owner at all: the
    workspace stays live, the binding row is byte-identical, and no
    workspace event is written. (The candidate reviewed at 21d40cbb
    closed that workspace here, through a second mechanism beside
    ``OrchestratorWorkspaceLifecycle.close()``; both are deleted. An
    operator who wants the old workspace gone closes it deliberately,
    while the role is still managed.)"""

    import asyncio

    from tests.test_orchestrator_workspace import ValidatingWorkspacePort

    def snapshot(database: Any) -> tuple[Any, ...]:
        bindings = tuple(
            tuple(sorted(dict(row).items()))
            for row in database.execute(
                "SELECT * FROM cmux_surface_bindings ORDER BY binding_id"
            ).fetchall()
        )
        events = tuple(
            (row["event_type"], row["total"])
            for row in database.execute(
                "SELECT event_type, count(*) AS total FROM events "
                "WHERE event_type LIKE 'cmux%' "
                "GROUP BY event_type ORDER BY event_type"
            ).fetchall()
        )
        return bindings, events

    port = ValidatingWorkspacePort()
    managed = _orchestrator_daemon(
        tmp_path, monkeypatch, _CONFIGURED_WORKSPACE_TOPOLOGY_ROLES_YAML, port=port
    )
    try:
        created = asyncio.run(managed.orchestrator_workspace.start())
        assert created is not None
        active = managed.cmux_bindings.active_orchestrator()
        assert active is not None and active.state == "active"
        before = snapshot(managed.database)
    finally:
        managed.close()

    for _restart in range(2):
        unmanaged = _orchestrator_daemon(
            tmp_path,
            monkeypatch,
            _UNMANAGED_ORCHESTRATOR_TOPOLOGY_ROLES_YAML,
            port=port,
        )
        try:
            assert unmanaged.orchestrator_workspace is None
            assert snapshot(unmanaged.database) == before
            still = unmanaged.cmux_bindings.active_orchestrator()
            assert still is not None and still.binding_id == active.binding_id
        finally:
            unmanaged.close()

    assert port.closed == []
    assert created.workspace_uuid in asyncio.run(port.live_workspace_uuids())
    assert len(port.created) == 1


def test_managed_false_on_an_empty_ledger_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No active binding: the unmanaged daemon binds no seat package
    and creates no surface row."""

    from tests.test_orchestrator_workspace import ValidatingWorkspacePort

    port = ValidatingWorkspacePort()
    runtime = _orchestrator_daemon(
        tmp_path, monkeypatch, _UNMANAGED_ORCHESTRATOR_TOPOLOGY_ROLES_YAML, port=port
    )
    try:
        assert runtime.orchestrator_workspace is None
        for table, where in (
            ("seat_package_bindings", "seat_id = 'orchestrator'"),
            ("cmux_surface_bindings", "role = 'orchestrator'"),
        ):
            assert (
                runtime.database.scalar(
                    f"SELECT count(*) FROM {table} WHERE {where}"
                )
                == 0
            )
        assert port.created == [] and port.closed == []
    finally:
        runtime.close()


def test_daemon_and_manual_cli_boundary_resolve_the_identical_coordinator_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-287's composition-equivalence proof: for the SAME
    configured ``config/roles.yaml``, the daemon's own production
    composition (``runtime.open_runtime``) and the manual
    ``orchestrator-workspace ensure`` CLI boundary resolve the IDENTICAL
    ``(name, session_name, title)`` -- never two independently derived
    identities, and never the legacy ``orchestrator``/``Orchestrator``
    defaults for either boundary once a workspace is configured."""

    import io

    from hermes_orchestrator.cli import main as cli_main
    from tests.test_orchestrator_workspace import FakeWorkspacePort

    repo_root, state_dir = active_repo(tmp_path)
    (repo_root / "config/cmux.yaml").write_text(
        "cli:\n  - /apps/cmux\n", encoding="utf-8"
    )
    (repo_root / "config" / "roles.yaml").write_text(
        _CONFIGURED_WORKSPACE_TOPOLOGY_ROLES_YAML, encoding="utf-8"
    )
    settings = load_settings(repo_root, state_dir)
    assert settings.coordinator_workspace is not None

    # Boundary 1: the daemon's own production composition.
    daemon_runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        daemon_owner = daemon_runtime.orchestrator_workspace
        assert daemon_owner is not None
        daemon_identity = (
            daemon_owner.lifecycle.name,
            daemon_owner.lifecycle.session_name,
            daemon_owner.lifecycle.title,
        )
    finally:
        daemon_runtime.close()

    # Boundary 2: the manual CLI ``ensure`` -- an isolated state dir, so
    # its own workspace-mutation fence never contends with anything the
    # daemon boundary above touched.
    cli_state_dir = tmp_path / "cli-state"
    port = FakeWorkspacePort()
    monkeypatch.setattr(
        "hermes_orchestrator.cli.CmuxCliAdapter", lambda *a, **k: port
    )
    monkeypatch.setattr(
        "hermes_orchestrator.orchestrator_workspace.PsProcessLineage",
        lambda: port,
    )
    stdout = io.StringIO()
    with contextlib.redirect_stdout(stdout):
        exit_code = cli_main(
            [
                "--repo-root",
                str(repo_root),
                "--state-dir",
                str(cli_state_dir),
                "orchestrator-workspace",
                "ensure",
                "--cmux-cli",
                "/fake/cmux",
                "--json",
            ]
        )
    assert exit_code == 0
    payload = json.loads(stdout.getvalue())
    cli_identity = (
        payload["workspace_identity"]["name"],
        payload["workspace_identity"]["session_name"],
        payload["workspace_identity"]["title"],
    )

    assert daemon_identity == cli_identity
    assert daemon_identity == (
        "harness-architecture-coordinator",
        "harness-architecture-coordinator",
        "Harness Architecture Coordinator",
    )


def test_daemon_reconciles_existing_legacy_workspace_to_configured_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reviewer correction 2dc3c5a3, packet 1, reproduced through the
    ``open_runtime`` launch boundary itself (not a standalone
    lifecycle): a workspace already bound under the legacy default
    identity, then a daemon composed under a NEWLY configured
    Coordinator workspace identity, must reconcile -- never silently
    adopt the stale legacy title/marker/durable session under the new
    identity's name."""

    import asyncio

    from tests.test_orchestrator_workspace import FakeWorkspacePort

    repo_root, state_dir = active_repo(tmp_path)
    (repo_root / "config/cmux.yaml").write_text(
        "cli:\n  - /apps/cmux\n", encoding="utf-8"
    )
    port = FakeWorkspacePort()
    monkeypatch.setattr(runtime_module, "CmuxCliAdapter", lambda *a, **k: port)
    monkeypatch.setattr(
        "hermes_orchestrator.orchestrator_workspace.PsProcessLineage",
        lambda: port,
    )

    # First daemon composition: no ``config/roles.yaml`` at all -- the
    # legacy ``orchestrator``/``Orchestrator``/``orchestrator`` defaults
    # (see ``test_daemon_orchestrator_workspace_unconfigured_takes_
    # legacy_path``). ``owner.start()`` actually ensures it, so a real
    # legacy binding/workspace/durable session exist afterward.
    legacy_settings = load_settings(repo_root, state_dir)
    legacy_runtime = open_runtime(
        legacy_settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        legacy_owner = legacy_runtime.orchestrator_workspace
        assert legacy_owner is not None
        legacy_state = asyncio.run(legacy_owner.start())
        assert legacy_state is not None
        assert legacy_state.outcome == "created"
        assert legacy_state.identity_name == "orchestrator"
        assert legacy_state.identity_session_name == "orchestrator"
    finally:
        legacy_runtime.close()

    # Second daemon composition, SAME state dir/database: now a
    # configured Coordinator workspace identity through a version-2
    # topology.
    (repo_root / "config" / "roles.yaml").write_text(
        _CONFIGURED_WORKSPACE_TOPOLOGY_ROLES_YAML, encoding="utf-8"
    )
    configured_settings = load_settings(repo_root, state_dir)
    assert configured_settings.coordinator_workspace is not None
    configured_runtime = open_runtime(
        configured_settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        owner = configured_runtime.orchestrator_workspace
        assert owner is not None
        lifecycle = owner.lifecycle
        assert lifecycle.name == "harness-architecture-coordinator"

        first = asyncio.run(owner.start())
        assert first is not None
        assert first.outcome == "identity_reconciled"
        assert first.identity_name == "harness-architecture-coordinator"
        assert first.identity_session_name == "harness-architecture-coordinator"
        assert first.identity_title == "Harness Architecture Coordinator"
        assert "--continue harness-architecture-coordinator" in (
            lifecycle.hermes_command
        )
        marked = asyncio.run(
            port.find_workspace_uuids(title_marker=lifecycle.marker)
        )
        assert first.workspace_uuid in marked

        # Idempotent: repeating with the SAME configured identity never
        # rebuilds again.
        second = asyncio.run(owner.tick())
        assert second is not None
        assert second.outcome in ("adopted", "recovered")
        assert second.generation == first.generation
        assert second.workspace_uuid == first.workspace_uuid
    finally:
        configured_runtime.close()


def test_daemon_orchestrator_reconciliation_respawns_the_same_bound_argv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The daemon's own reconciliation cadence
    (``OrchestratorWorkspaceOwner.start``/``.tick``) recovers a dead
    lower pane by respawning the EXACT SAME composed command the
    initial ``ensure`` used -- the bound package is resolved once, at
    daemon composition, never re-resolved per tick."""

    from hermes_orchestrator.orchestrator_workspace import LOWER_ROLE
    from tests.test_orchestrator_workspace import FakeWorkspacePort

    repo_root, state_dir = active_repo(tmp_path)
    (repo_root / "config/cmux.yaml").write_text(
        "cli:\n  - /apps/cmux\n", encoding="utf-8"
    )
    _write_orchestrator_role(
        repo_root,
        required_skills=["superpowers:testing"],
    )
    settings = load_settings(repo_root, state_dir)

    port = FakeWorkspacePort()
    monkeypatch.setattr(runtime_module, "CmuxCliAdapter", lambda *a, **k: port)
    monkeypatch.setattr(
        "hermes_orchestrator.orchestrator_workspace.PsProcessLineage",
        lambda: port,
    )

    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        owner = runtime.orchestrator_workspace
        assert owner is not None
        expected_command = owner.lifecycle.hermes_command
        assert "--skills superpowers:testing" in expected_command

        started = asyncio.run(owner.start())
        assert started is not None
        [created] = port.created
        assert created["lower_command"] == expected_command

        port.kill_process(started.lower.surface_uuid)
        ticked = asyncio.run(owner.tick())

        assert ticked is not None
        assert ticked.outcome == "recovered"
        assert LOWER_ROLE in ticked.respawned
        assert port.respawns[-1] == (started.lower, expected_command)
    finally:
        runtime.close()


def test_daemon_recovery_rebuild_binds_and_launches_the_successor_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-215 integration fix: a long-lived daemon whose orchestrator
    workspace dies out from under it (not merely a dead pane -- the
    whole workspace) rebuilds under the successor generation on its
    VERY NEXT reconciliation tick, in the SAME process, with NO
    restart. The FIRST successor launch must compose EXACTLY that
    generation's own package -- model, prompt/instructions, ordered
    required/optional skills, goal -- resolved and durably bound at the
    moment it launches, never the retiring generation's package carried
    forward under the new generation's identity, and never left unbound
    until some later call. Generation 1 and generation 2 are configured
    with DISTINCT values for every one of those fields, so a stale
    generation-1 value leaking into generation 2's launch is
    unambiguously detectable rather than accidentally matching."""

    from hermes_orchestrator.launch_packages import render_instructions_document
    from hermes_orchestrator.role_bindings import RoleBindingOverride
    from hermes_orchestrator.role_packages import RolePackageStore
    from tests.test_orchestrator_workspace import FakeWorkspacePort

    original_instructions = "# claude-orchestrator.md\n\nOriginal instructions.\n"
    successor_instructions = "# claude-orchestrator.md\n\nSuccessor instructions.\n"

    repo_root, state_dir = active_repo(tmp_path)
    (repo_root / "config/cmux.yaml").write_text(
        "cli:\n  - /apps/cmux\n", encoding="utf-8"
    )
    _write_orchestrator_role(
        repo_root,
        instructions=original_instructions,
        model="gpt-5.6-sol",
        required_skills=["superpowers:testing", "superpowers:git"],
        optional_skills=["superpowers:refactor"],
        goal="original goal",
    )
    settings = load_settings(repo_root, state_dir)

    port = FakeWorkspacePort()
    monkeypatch.setattr(runtime_module, "CmuxCliAdapter", lambda *a, **k: port)
    monkeypatch.setattr(
        "hermes_orchestrator.orchestrator_workspace.PsProcessLineage",
        lambda: port,
    )

    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        owner = runtime.orchestrator_workspace
        assert owner is not None
        started = asyncio.run(owner.start())
        assert started is not None
        first_package = owner.lifecycle.package
        assert first_package is not None
        first_hash = first_package.content_hash
        assert first_package.model == "gpt-5.6-sol"

        store = RolePackageStore(runtime.database)
        assert store.bound("orchestrator", 1) is not None

        # The operator changes EVERY configured field -- model, prompt
        # content, ordered required/optional skills, goal -- to a value
        # DISTINCT from generation 1's, all while this is still the
        # ONE live daemon process (``settings`` is mutated in place,
        # never reloaded, proving the successor generation's package is
        # resolved fresh from CURRENT state, not frozen from whatever
        # was true when this process started).
        (repo_root / "prompts" / "claude-orchestrator.md").write_text(
            successor_instructions, encoding="utf-8"
        )
        settings.roles.orchestrator = RoleBindingOverride(
            prompt_file="claude-orchestrator.md",
            model="claude-opus-4.5",
            required_skills=("superpowers:planning", "superpowers:review"),
            optional_skills=("superpowers:docs",),
            goal="successor goal",
        )

        # The whole workspace dies externally -- not just a pane --
        # so ``_adopt`` cannot recover it in place and ``ensure()``
        # must rebuild under the successor generation.
        asyncio.run(port.close_workspace(started.workspace_uuid))

        ticked = asyncio.run(owner.tick())
        assert ticked is not None
        assert ticked.outcome == "created"
        assert ticked.generation == 2

        # The successor generation's OWN package -- resolved from the
        # NOW-current config -- is what ``lifecycle.package`` reflects
        # immediately, in this SAME tick, never generation 1's
        # carried-forward package.
        successor_package = owner.lifecycle.package
        assert successor_package is not None
        assert successor_package.content_hash != first_hash
        assert successor_package.model == "claude-opus-4.5"
        assert successor_package.required_skills == (
            "superpowers:planning",
            "superpowers:review",
        )
        assert successor_package.optional_skills == ("superpowers:docs",)
        assert successor_package.goal == "successor goal"

        # The exact rendered document -- byte-for-byte -- carries
        # generation 2's own instructions/goal/ordered skills, and the
        # SAME document is what AGENTS.md (the hermes-runtime auto-
        # injection mechanism) materializes too.
        expected_document = render_instructions_document(
            successor_instructions,
            goal="successor goal",
            required_skills=("superpowers:planning", "superpowers:review"),
            optional_skills=("superpowers:docs",),
        )
        rendered = successor_package.instructions_path.read_text(encoding="utf-8")
        assert rendered == expected_document
        assert successor_package.agents_path is not None
        assert (
            successor_package.agents_path.read_text(encoding="utf-8")
            == expected_document
        )

        # The exact launched command, byte-for-byte.
        expected_command = (
            "hermes chat --continue orchestrator --create-if-missing "
            "--model claude-opus-4.5 --skills superpowers:planning "
            "--skills superpowers:review --skills superpowers:docs "
            f"--in {successor_package.agents_path.parent}"
        )
        assert owner.lifecycle.hermes_command == expected_command
        assert port.created[-1]["lower_command"] == expected_command

        # Not one stale generation-1 value survives into generation 2's
        # rendered document or composed command.
        for stale_value in (
            "gpt-5.6-sol",
            "Original instructions",
            "superpowers:testing",
            "superpowers:git",
            "superpowers:refactor",
            "original goal",
        ):
            assert stale_value not in rendered
            assert stale_value not in expected_command

        # Durably bound AT THAT MOMENT -- not merely reflected
        # in-memory, and not requiring a later call or a restart.
        bound = store.bound("orchestrator", 2)
        assert bound is not None
        assert bound.content_hash == successor_package.content_hash

        # The launched command carries the successor generation's own
        # composed argv, byte-exact.
        assert len(port.created) == 2
        assert port.created[-1]["lower_command"] == owner.lifecycle.hermes_command
    finally:
        runtime.close()


# ---------------------------------------------------------------------------
# INFRA-260: prove and bind the global Orchestrator role package for each
# runtime generation. ``config/roles.yaml``'s version-2 orchestrator
# template names ``role_package: portfolio-orchestrator-v1`` but no
# ``prompt_file`` -- the shape ``role_topology.to_role_bindings`` produces
# for every version-2 topology, since no template in the shipped topology
# files sets ``prompt_file`` explicitly (they all rely on the durable
# per-role default in ``seat_packages._PROMPT_FILES``, now including
# ``orchestrator`` -- see ``prompts/hermes-orchestrator.md``). Before this
# fix, ``resolve_orchestrator_package`` treated "no prompt_file" as
# genuinely unconfigured and returned ``None`` (no bind), which is exactly
# the live defect this reproduces at production scale: an already-active
# orchestrator surface binding with no seat-package binding at all,
# reported by ``roles status`` as ``unproven``.
# ---------------------------------------------------------------------------


def _configure_orchestrator_role_package_only(
    settings: object, *, role_package: str = "portfolio-orchestrator-v1"
) -> None:
    """Set ``settings.roles.orchestrator`` to exactly the shape a
    version-2 topology's ``to_role_bindings`` produces for a template
    with no ``prompt_file`` -- ``role_package`` configured, every other
    role input left at ``None`` (durable-default-worthy), so
    ``settings.roles.orchestrator is not None`` (this role IS
    configured) while ``.prompt_file`` stays unset."""

    from hermes_orchestrator.role_bindings import RoleBindingOverride

    settings.roles.orchestrator = RoleBindingOverride(role_package=role_package)  # type: ignore[attr-defined]


def _seed_active_orchestrator_surface(
    state_dir: Path, *, generation: int, binding_id: str | None = None
) -> None:
    """Directly durable-seed an ACTIVE orchestrator surface binding at
    ``generation`` -- the exact durable shape a real cmux pane bind
    would leave, reproducing the live-production starting condition
    (an already-active surface, no seat-package binding yet) without
    driving a real cmux workspace through this test suite."""

    stamp = datetime(2026, 9, 7, tzinfo=UTC).isoformat()
    binding_id = binding_id or f"binding-gen-{generation}"
    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO cmux_surface_bindings("
                "binding_id, role, workspace_uuid, surface_uuid, "
                "generation, state, created_at, updated_at) "
                "VALUES (?, 'orchestrator', ?, ?, ?, 'active', ?, ?)",
                (
                    binding_id,
                    f"ws-{binding_id}",
                    f"surf-{binding_id}",
                    generation,
                    stamp,
                    stamp,
                ),
            )
    finally:
        database.close()


def test_daemon_startup_binds_the_orchestrator_package_for_the_active_generation(
    tmp_path: Path,
) -> None:
    """Production-shaped reproduction of the live defect: an orchestrator
    surface is ALREADY active at some generation (35 in production; a
    smaller arbitrary generation here), and the version-2 topology's
    orchestrator template configures ``role_package`` with no
    ``prompt_file``. The daemon-startup resolver
    (``runtime.resolve_orchestrator_package``, called from
    ``open_runtime`` before the runtime ever reports ready) must bind
    ``portfolio-orchestrator-v1`` to that exact active generation --
    never generation 1, never left unbound."""

    from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.role_packages import RolePackageStore
    from hermes_orchestrator.runtime import resolve_orchestrator_package

    repo_root, state_dir = active_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)
    _configure_orchestrator_role_package_only(settings)
    _seed_active_orchestrator_surface(state_dir, generation=35)

    database = Database.open(state_dir / "state.db")
    try:
        bindings = CmuxSurfaceBindings(database=database, events=EventStore(database))

        package = resolve_orchestrator_package(
            settings, database=database, cmux_bindings=bindings
        )

        assert package is not None
        assert package.package_id == "portfolio-orchestrator-v1"

        store = RolePackageStore(database)
        bound = store.bound("orchestrator", 35)
        assert bound is not None
        snapshot = store.snapshot(bound.content_hash)
        assert snapshot is not None
        assert snapshot.package_id == "portfolio-orchestrator-v1"

        rows = database.execute(
            "SELECT generation FROM seat_package_bindings "
            "WHERE seat_id = 'orchestrator'"
        ).fetchall()
        assert [int(row["generation"]) for row in rows] == [35]
    finally:
        database.close()


def test_daemon_startup_orchestrator_binding_is_idempotent_across_restarts(
    tmp_path: Path,
) -> None:
    """A second daemon startup against the SAME active generation is a
    no-op: still exactly one ``seat_package_bindings`` row, same
    content hash -- never a second row, never re-bound."""

    from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.runtime import resolve_orchestrator_package

    repo_root, state_dir = active_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)
    _configure_orchestrator_role_package_only(settings)
    _seed_active_orchestrator_surface(state_dir, generation=35)

    database = Database.open(state_dir / "state.db")
    try:
        bindings = CmuxSurfaceBindings(database=database, events=EventStore(database))

        first = resolve_orchestrator_package(
            settings, database=database, cmux_bindings=bindings
        )
        assert first is not None
        second = resolve_orchestrator_package(
            settings, database=database, cmux_bindings=bindings
        )
        assert second is not None
        assert second.content_hash == first.content_hash

        count = database.scalar(
            "SELECT count(*) FROM seat_package_bindings WHERE seat_id = 'orchestrator'"
        )
        assert count == 1
    finally:
        database.close()


def test_daemon_startup_recovers_active_generation_despite_a_prebound_successor(
    tmp_path: Path,
) -> None:
    """Interrupted-rebuild regression (INFRA-260 correction 1):
    ``OrchestratorWorkspaceLifecycle._create`` resolves and durably
    binds the SUCCESSOR generation's role package (via the
    ``package_resolver`` seam -- the same explicit-``generation`` path
    exercised below) strictly BEFORE ``CmuxSurfaceBindings.replace``/
    ``bind_orchestrator`` ever commits that successor as the active
    surface (``orchestrator_workspace.py``'s ``_create``, ~1406-1435).
    A crash in that exact window leaves the active surface still
    reporting the CURRENT generation N while
    ``seat_package_bindings`` durably holds a package-only row for the
    never-adopted N+1 -- legitimate write-ahead state, never a
    disagreement. The daemon-startup implicit resolver must recover N
    (never raise ``orchestrator_generation_disagreement`` over the
    prebound N+1 row), and a LATER successful replacement to N+1 must
    reuse that exact immutable prebound package rather than re-binding
    it."""

    from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.role_packages import RolePackageStore
    from hermes_orchestrator.runtime import resolve_orchestrator_package

    repo_root, state_dir = active_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)
    _configure_orchestrator_role_package_only(settings)
    _seed_active_orchestrator_surface(state_dir, generation=3)

    database = Database.open(state_dir / "state.db")
    try:
        bindings = CmuxSurfaceBindings(database=database, events=EventStore(database))

        # Generation 3 is the ACTIVE, already-bound surface, exactly as
        # a prior daemon startup would have left it.
        active_package = resolve_orchestrator_package(
            settings, database=database, cmux_bindings=bindings
        )
        assert active_package is not None

        # The lifecycle prebinds successor generation 4 -- the explicit
        # ``package_resolver`` seam -- BEFORE the surface is ever
        # replaced. A crash right here is exactly the state this test
        # reproduces: the active surface on file still claims
        # generation 3.
        prebound_successor = resolve_orchestrator_package(
            settings, database=database, cmux_bindings=bindings, generation=4
        )
        assert prebound_successor is not None

        store = RolePackageStore(database)
        assert store.bound("orchestrator", 3) is not None
        assert store.bound("orchestrator", 4) is not None

        # Restart through the implicit resolver: recovers generation 3
        # (the ACTIVE surface) and reuses its existing binding -- never
        # raises over the prebound generation-4 row.
        recovered = resolve_orchestrator_package(
            settings, database=database, cmux_bindings=bindings
        )
        assert recovered is not None
        assert recovered.content_hash == active_package.content_hash

        # No spurious rows were written by the recovery; the prebound
        # successor row is left completely alone.
        rows = database.execute(
            "SELECT generation FROM seat_package_bindings "
            "WHERE seat_id = 'orchestrator' ORDER BY generation"
        ).fetchall()
        assert [int(row["generation"]) for row in rows] == [3, 4]

        # A later successful replacement actually rolls the surface
        # over to generation 4 -- the explicit-generation path's own
        # ``bound()``-first check (step 2) reuses the exact immutable
        # prebound package rather than re-binding it.
        with database.transaction() as connection:
            connection.execute(
                "UPDATE cmux_surface_bindings SET state = 'stale' "
                "WHERE role = 'orchestrator' AND generation = 3"
            )
        _seed_active_orchestrator_surface(
            state_dir, generation=4, binding_id="binding-gen-4"
        )

        replaced = resolve_orchestrator_package(
            settings, database=database, cmux_bindings=bindings, generation=4
        )
        assert replaced is not None
        assert replaced.content_hash == prebound_successor.content_hash

        after = database.scalar(
            "SELECT count(*) FROM seat_package_bindings WHERE seat_id = 'orchestrator'"
        )
        assert after == 2
    finally:
        database.close()


def test_daemon_startup_binds_a_new_generation_after_rollover(
    tmp_path: Path,
) -> None:
    """A generation rollover (the surface replaced by its successor)
    binds a brand-new, immutable row for the new generation -- the
    prior generation's own row/content stays completely untouched."""

    from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.role_packages import RolePackageStore
    from hermes_orchestrator.runtime import resolve_orchestrator_package

    repo_root, state_dir = active_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)
    _configure_orchestrator_role_package_only(settings)
    _seed_active_orchestrator_surface(state_dir, generation=35)

    database = Database.open(state_dir / "state.db")
    try:
        bindings = CmuxSurfaceBindings(database=database, events=EventStore(database))
        first = resolve_orchestrator_package(
            settings, database=database, cmux_bindings=bindings
        )
        assert first is not None
        store = RolePackageStore(database)
        first_bound = store.bound("orchestrator", 35)
        assert first_bound is not None

        # Roll the surface over to its successor generation -- retire
        # the old row, activate the new one, exactly as
        # ``CmuxSurfaceBindings.replace`` would leave behind.
        with database.transaction() as connection:
            connection.execute(
                "UPDATE cmux_surface_bindings SET state = 'stale' "
                "WHERE role = 'orchestrator' AND generation = 35"
            )
        _seed_active_orchestrator_surface(
            state_dir, generation=36, binding_id="binding-gen-36"
        )

        second = resolve_orchestrator_package(
            settings, database=database, cmux_bindings=bindings
        )
        assert second is not None

        rows = database.execute(
            "SELECT generation, content_hash FROM seat_package_bindings "
            "WHERE seat_id = 'orchestrator' ORDER BY generation"
        ).fetchall()
        assert [int(row["generation"]) for row in rows] == [35, 36]

        # Generation 35's own row is completely untouched.
        still_bound_35 = store.bound("orchestrator", 35)
        assert still_bound_35 is not None
        assert still_bound_35.content_hash == first_bound.content_hash
    finally:
        database.close()


def test_daemon_startup_with_no_active_surface_resolves_the_ledger_successor(
    tmp_path: Path,
) -> None:
    """INFRA-260 correction 4: no ACTIVE orchestrator surface does not
    imply a genuinely first-ever boot. A stale/retired generation-35
    row with no active successor (the exact production shape: a
    generation-35 binding went stale/lost and the surface that should
    have replaced it never committed) must resolve/bind generation 36
    -- the cmux ledger's actual next orchestrator generation -- never a
    reused/duplicate generation 1."""

    from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.role_packages import RolePackageStore
    from hermes_orchestrator.runtime import resolve_orchestrator_package

    repo_root, state_dir = active_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)
    _configure_orchestrator_role_package_only(settings)
    _seed_active_orchestrator_surface(state_dir, generation=35)

    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE cmux_surface_bindings SET state = 'stale' "
                "WHERE role = 'orchestrator' AND generation = 35"
            )

        bindings = CmuxSurfaceBindings(database=database, events=EventStore(database))
        assert bindings.active_orchestrator() is None

        package = resolve_orchestrator_package(
            settings, database=database, cmux_bindings=bindings
        )

        assert package is not None

        store = RolePackageStore(database)
        assert store.bound("orchestrator", 36) is not None
        assert store.bound("orchestrator", 1) is None

        rows = database.execute(
            "SELECT generation FROM seat_package_bindings "
            "WHERE seat_id = 'orchestrator' ORDER BY generation"
        ).fetchall()
        assert [int(row["generation"]) for row in rows] == [36]
    finally:
        database.close()


def test_daemon_orchestrator_package_is_immutable_across_config_mutation(
    tmp_path: Path,
) -> None:
    """A generation already bound to a snapshot is NEVER rebound from
    current config -- so mutating ``prompts/``/``roles.yaml``
    underneath an already-bound generation leaves the daemon's composed
    argv byte-identical, and only a NEW generation (the successor a
    real workspace rebuild would produce) ever binds the mutated
    config's package."""

    repo_root, state_dir = active_repo(tmp_path)
    (repo_root / "config/cmux.yaml").write_text(
        "cli:\n  - /apps/cmux\n", encoding="utf-8"
    )
    _write_orchestrator_role(
        repo_root,
        instructions="# claude-orchestrator.md\n\nOriginal instructions.\n",
        model="gpt-5.6-sol",
    )
    settings = load_settings(repo_root, state_dir)

    first_runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        first_lifecycle = first_runtime.orchestrator_workspace.lifecycle
        first_command = first_lifecycle.hermes_command
        first_hash = first_lifecycle.package.content_hash
    finally:
        first_runtime.close()

    # Mutate config underneath the already-bound generation 1.
    _write_orchestrator_role(
        repo_root,
        instructions="# claude-orchestrator.md\n\nMUTATED instructions.\n",
        model="claude-opus-4.5",
    )
    mutated_settings = load_settings(repo_root, state_dir)

    second_runtime = open_runtime(
        mutated_settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        second_lifecycle = second_runtime.orchestrator_workspace.lifecycle
        assert second_lifecycle.hermes_command == first_command
        assert second_lifecycle.package.content_hash == first_hash
        assert second_lifecycle.package.model == "gpt-5.6-sol"
    finally:
        second_runtime.close()

    # A NEW generation (the successor a real workspace rebuild would
    # leave durable) binds the mutated config for the first time.
    _seed_active_orchestrator_generation(state_dir, generation=2)

    third_runtime = open_runtime(
        mutated_settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        third_lifecycle = third_runtime.orchestrator_workspace.lifecycle
        third_package = third_lifecycle.package
        assert third_package is not None
        assert third_package.content_hash != first_hash
        assert third_package.model == "claude-opus-4.5"
    finally:
        third_runtime.close()


def test_daemon_orchestrator_package_survives_prompt_file_removed_after_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The durable-generation-first defect this correction fixes: an
    operator removing ``roles.orchestrator.prompt_file`` entirely (and
    deleting/mutating the old prompt file) AFTER a generation is
    already bound must never make the daemon's construction -- or its
    respawn/recovery reconciliation -- fall back to the legacy
    command. The existing durable binding for that generation always
    wins over "no config at all", never downgraded to ``None``."""

    from tests.test_orchestrator_workspace import FakeWorkspacePort

    repo_root, state_dir = active_repo(tmp_path)
    (repo_root / "config/cmux.yaml").write_text(
        "cli:\n  - /apps/cmux\n", encoding="utf-8"
    )
    _write_orchestrator_role(
        repo_root,
        required_skills=["superpowers:testing"],
        goal="keep the fleet healthy",
    )
    settings = load_settings(repo_root, state_dir)

    first_runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        first_lifecycle = first_runtime.orchestrator_workspace.lifecycle
        assert first_lifecycle.package is not None
        original_command = first_lifecycle.hermes_command
        original_hash = first_lifecycle.package.content_hash
    finally:
        first_runtime.close()

    # Remove the orchestrator role entirely -- genuinely unconfigured
    # from THIS point on -- and delete the old prompt's content.
    (repo_root / "config" / "roles.yaml").unlink()
    (repo_root / "prompts" / "claude-orchestrator.md").write_text(
        "instructions removed\n", encoding="utf-8"
    )
    unconfigured_settings = load_settings(repo_root, state_dir)

    port = FakeWorkspacePort()
    monkeypatch.setattr(runtime_module, "CmuxCliAdapter", lambda *a, **k: port)
    monkeypatch.setattr(
        "hermes_orchestrator.orchestrator_workspace.PsProcessLineage",
        lambda: port,
    )

    second_runtime = open_runtime(
        unconfigured_settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        second_lifecycle = second_runtime.orchestrator_workspace.lifecycle
        assert second_lifecycle.package is not None
        assert second_lifecycle.package.content_hash == original_hash
        assert second_lifecycle.hermes_command == original_command

        # Not just construction: the daemon's own reconciliation
        # cadence respawns a dead pane with this SAME original argv.
        owner = second_runtime.orchestrator_workspace
        assert owner is not None
        started = asyncio.run(owner.start())
        assert started is not None
        [created] = port.created
        assert created["lower_command"] == original_command

        port.kill_process(started.lower.surface_uuid)
        ticked = asyncio.run(owner.tick())
        assert ticked is not None
        assert ticked.outcome == "recovered"
        assert port.respawns[-1] == (started.lower, original_command)
    finally:
        second_runtime.close()


def test_daemon_orchestrator_package_survives_prompt_file_renamed_after_binding(
    tmp_path: Path,
) -> None:
    """Changing (not removing) ``roles.orchestrator.prompt_file`` to a
    DIFFERENT file, and the model, after a generation is already bound
    still composes the ORIGINAL bound argv/document -- the durable
    generation's existing binding wins over ANY current config, not
    only a genuinely unconfigured one."""

    repo_root, state_dir = active_repo(tmp_path)
    (repo_root / "config/cmux.yaml").write_text(
        "cli:\n  - /apps/cmux\n", encoding="utf-8"
    )
    _write_orchestrator_role(
        repo_root,
        prompt_name="claude-orchestrator.md",
        instructions="# claude-orchestrator.md\n\nOriginal instructions.\n",
        model="gpt-5.6-sol",
    )
    settings = load_settings(repo_root, state_dir)

    first_runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        first_lifecycle = first_runtime.orchestrator_workspace.lifecycle
        assert first_lifecycle.package is not None
        original_command = first_lifecycle.hermes_command
        original_hash = first_lifecycle.package.content_hash
    finally:
        first_runtime.close()

    # Point prompt_file at a DIFFERENT file and change the model --
    # a config change, not a removal.
    _write_orchestrator_role(
        repo_root,
        prompt_name="claude-orchestrator-v2.md",
        instructions="# claude-orchestrator-v2.md\n\nRenamed instructions.\n",
        model="claude-opus-4.5",
    )
    renamed_settings = load_settings(repo_root, state_dir)

    second_runtime = open_runtime(
        renamed_settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        second_lifecycle = second_runtime.orchestrator_workspace.lifecycle
        assert second_lifecycle.package is not None
        assert second_lifecycle.package.content_hash == original_hash
        assert second_lifecycle.package.model == "gpt-5.6-sol"
        assert second_lifecycle.hermes_command == original_command
    finally:
        second_runtime.close()


def test_daemon_orchestrator_workspace_unconfigured_takes_legacy_path(
    tmp_path: Path,
) -> None:
    """A truly unconfigured orchestrator binding (no
    ``roles.orchestrator.prompt_file``) still composes exactly today's
    unmanaged legacy command -- no bind, no materialize -- and every
    existing runtime test (built against this exact fixture with no
    ``config/roles.yaml`` at all) stays byte-for-byte unaffected."""

    repo_root, state_dir = active_repo(tmp_path)
    (repo_root / "config/cmux.yaml").write_text(
        "cli:\n  - /apps/cmux\n", encoding="utf-8"
    )
    settings = load_settings(repo_root, state_dir)

    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        assert runtime.orchestrator_workspace is not None
        lifecycle = runtime.orchestrator_workspace.lifecycle
        assert lifecycle.package is None
        assert lifecycle.hermes_command == (
            "hermes chat --continue orchestrator --create-if-missing"
        )
        assert (
            runtime.database.scalar(
                "SELECT count(*) FROM seat_package_bindings "
                "WHERE seat_id = 'orchestrator'"
            )
            == 0
        )
    finally:
        runtime.close()


def test_daemon_orchestrator_missing_snapshot_refuses_with_no_lifecycle(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An existing binding whose snapshot row has gone missing (a
    durable-state inconsistency) fails closed BEFORE the lifecycle is
    ever built -- the daemon composes no orchestrator workspace at all
    (owner ``None``), the specific reason is logged, and current config
    is never substituted in its place."""

    repo_root, state_dir = active_repo(tmp_path)
    (repo_root / "config/cmux.yaml").write_text(
        "cli:\n  - /apps/cmux\n", encoding="utf-8"
    )
    _write_orchestrator_role(repo_root)
    settings = load_settings(repo_root, state_dir)

    first_runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        package = first_runtime.orchestrator_workspace.lifecycle.package
        content_hash = package.content_hash
    finally:
        first_runtime.close()
    capsys.readouterr()

    database = Database.open(state_dir / "state.db")
    try:
        connection = database._connection
        connection.execute("PRAGMA foreign_keys = OFF")
        try:
            with database.transaction() as txn:
                txn.execute(
                    "DELETE FROM role_package_snapshots WHERE content_hash = ?",
                    (content_hash,),
                )
        finally:
            connection.execute("PRAGMA foreign_keys = ON")
    finally:
        database.close()

    second_runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        assert second_runtime.orchestrator_workspace is None
        captured = capsys.readouterr()
        assert "orchestrator workspace composition refused" in captured.err
        assert "snapshot_missing" in captured.err
    finally:
        second_runtime.close()


def test_daemon_orchestrator_unsupported_runtime_adapter_refuses(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Anything but ``hermes`` fails closed at this launch boundary
    with the specific ``unsupported_runtime_adapter:<runtime>`` reason
    -- no lifecycle, owner ``None`` -- even though the role-binding
    schema itself accepts a ``codex`` orchestrator (codex declares
    ``structured-control``)."""

    repo_root, state_dir = active_repo(tmp_path)
    (repo_root / "config/cmux.yaml").write_text(
        "cli:\n  - /apps/cmux\n", encoding="utf-8"
    )
    _write_orchestrator_role(repo_root, runtime="codex")
    settings = load_settings(repo_root, state_dir)

    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        assert runtime.orchestrator_workspace is None
        captured = capsys.readouterr()
        assert (
            "unsupported_runtime_adapter:codex" in captured.err
        )
    finally:
        runtime.close()


def test_daemon_orchestrator_shadowed_context_refuses_with_no_lifecycle(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The same real-loader shadow preflight the CLI boundary and
    ``LaunchPackageMaterializer`` itself enforce also refuses the
    daemon's production composition: an ancestor ``AGENTS.md`` between
    a discovered git root and the materialized package directory fails
    closed with no lifecycle built."""

    repo_root, state_dir = active_repo(tmp_path)
    (repo_root / "config/cmux.yaml").write_text(
        "cli:\n  - /apps/cmux\n", encoding="utf-8"
    )
    _write_orchestrator_role(repo_root)
    settings = load_settings(repo_root, state_dir)

    # A discovered git root at the state dir, shadowed by an AGENTS.md
    # sitting between it and `<state_dir>/packages/<hash>` -- the exact
    # shape ``launch_packages._context_shadow`` refuses on.
    (state_dir / ".git").mkdir(parents=True)
    (state_dir / "AGENTS.md").write_text("shadow content\n", encoding="utf-8")

    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        assert runtime.orchestrator_workspace is None
        captured = capsys.readouterr()
        assert "orchestrator_context_shadowed" in captured.err
    finally:
        runtime.close()


def test_daemon_orchestrator_truncated_context_refuses_with_no_lifecycle(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A rendered document exceeding the installed Hermes Agent
    loader's own context-file size floor fails closed with no
    lifecycle built, rather than launching a silently-truncated
    instructions document."""

    repo_root, state_dir = active_repo(tmp_path)
    (repo_root / "config/cmux.yaml").write_text(
        "cli:\n  - /apps/cmux\n", encoding="utf-8"
    )
    _write_orchestrator_role(
        repo_root, instructions="R" * 25_000, goal="oversized"
    )
    settings = load_settings(repo_root, state_dir)

    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        assert runtime.orchestrator_workspace is None
        captured = capsys.readouterr()
        assert "orchestrator_context_truncated" in captured.err
    finally:
        runtime.close()


# ---------------------------------------------------------------------------
# Sol correction b4b545f3 packet 1 (v5): fakechat is retired from
# production seat composition — open_runtime-composed classic seats
# attach the generated hermes-control MCP configuration, and the
# documented plain-classic fallback is the only degradation path.
# ---------------------------------------------------------------------------

SEAT_SESSION = "99999999-9999-4999-8999-999999999999"
SEAT_WORKSPACE = CmuxSurfaceRef(
    workspace_uuid="33333333-3333-4333-8333-333333333333",
    surface_uuid="33333333-3333-4333-8333-444444444444",
)
HUB_SESSION = "11111111-2222-4333-8444-555555555555"
HUB_SEAT = CmuxSurfaceRef(
    workspace_uuid="55555555-5555-4555-8555-555555555555",
    surface_uuid="55555555-5555-4555-8555-666666666666",
)
PACKET_ID = "b" * 32


def cmux_repo(
    base: Path, lead_worktree: Path | None = None
) -> tuple[Path, Path]:
    """An active repo with cmux configured and a sidecar build present."""

    repo_root, state_dir = active_repo(base, lead_worktree=lead_worktree)
    (repo_root / "config/cmux.yaml").write_text(
        "cli:\n  - /apps/cmux\n", encoding="utf-8"
    )
    entry = repo_root / "channels/hermes-control/dist/src/main.js"
    entry.parent.mkdir(parents=True)
    entry.write_text("// sidecar build\n", encoding="utf-8")
    return repo_root, state_dir


def fake_node(base: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Make the Node resolution deterministic for launcher composition."""

    node = base / "node-bin"
    node.write_text("#!/bin/sh\n", encoding="utf-8")
    real_which = shutil.which
    monkeypatch.setattr(
        runtime_module.shutil,
        "which",
        lambda name: str(node) if name == "node" else real_which(name),
    )
    return node


@dataclass
class FakeSeatPort:
    """Minimal fake CmuxControlPort driving one fresh-seat activation."""

    next_refs: list[CmuxSurfaceRef] = field(default_factory=list)
    live: set[CmuxSurfaceRef] = field(default_factory=set)
    created: list[dict[str, object]] = field(default_factory=list)
    resumes: list[tuple[CmuxSurfaceRef, str]] = field(default_factory=list)

    async def ping(self) -> None:
        return None

    async def create_workspace(
        self,
        *,
        title: str,
        cwd: Path,
        command: str | None = None,
        env: dict[str, str] | None = None,
        resolve_marker: str | None = None,
    ) -> CmuxSurfaceRef:
        self.created.append(
            {"title": title, "cwd": cwd, "command": command, "env": env}
        )
        ref = self.next_refs.pop(0)
        self.live.add(ref)
        return ref

    async def live_workspace_uuids(self) -> frozenset[str]:
        return frozenset(ref.workspace_uuid for ref in self.live)

    async def surface_alive(self, ref: CmuxSurfaceRef) -> bool:
        return ref in self.live

    async def close_workspace(self, workspace_uuid: str) -> None:
        self.live = {
            ref for ref in self.live if ref.workspace_uuid != workspace_uuid
        }

    async def set_surface_resume(self, ref: CmuxSurfaceRef, command: str) -> None:
        self.resumes.append((ref, command))

    async def set_status(self, workspace_uuid: str, key: str, value: str) -> None:
        return None

    async def rename_workspace(self, workspace_uuid: str, title: str) -> None:
        return None

    async def workspace_groups(self) -> tuple[CmuxWorkspaceGroup, ...]:
        return ()

    async def add_workspace_to_group(self, workspace_uuid: str, group: str) -> None:
        return None

    async def find_workspace_uuids(self, *, title_marker: str) -> frozenset[str]:
        raise NotImplementedError("no reconciliation in these tests")


class HubClient:
    """A protocol-exact stand-in for the hermes-control sidecar."""

    def __init__(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self.reader = reader
        self.writer = writer

    @classmethod
    async def connect(cls, path: Path) -> HubClient:
        reader, writer = await asyncio.open_unix_connection(str(path))
        return cls(reader, writer)

    async def send(self, message: dict[str, object]) -> None:
        self.writer.write((json.dumps(message) + "\n").encode())
        await self.writer.drain()

    async def receive(self) -> dict[str, object]:
        line = await asyncio.wait_for(self.reader.readline(), timeout=2)
        assert line, "connection closed while a reply was expected"
        return json.loads(line)

    async def receive_matching(self, **expected: object) -> dict[str, object]:
        """The next message with these fields; the production-composed
        hub interleaves derived control-ready events (registration
        receipts and the like), which are simply drained past."""

        for _ in range(10):
            message = await self.receive()
            if all(message.get(key) == value for key, value in expected.items()):
                return message
        raise AssertionError(f"no message matching {expected!r} arrived")

    async def close(self) -> None:
        self.writer.close()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            await self.writer.wait_closed()


def register_message(
    *, session_id: str, generation: int, capability: str
) -> dict[str, object]:
    return {
        "op": "register",
        "proto": 1,
        "project": "demo",
        "cell_id": "cell-demo",
        "session_id": session_id,
        "profile": "max-a",
        "generation": generation,
        "capability": capability,
    }


def test_active_runtime_composes_seats_on_hermes_control_without_fakechat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """v5: production composition wires no fakechat plane at all — the
    hub plus the hermes-control channel launcher are the wake path."""

    repo_root, state_dir = cmux_repo(tmp_path)
    fake_node(tmp_path, monkeypatch)
    settings = load_settings(repo_root, state_dir)

    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        # The fakechat wake router is no longer part of production
        # composition; the field stays only as an always-None socket.
        assert runtime.fakechat_router is None
        assert runtime.channel_hub is not None
        assert runtime.channel_capabilities is not None
        assert runtime.cells is not None
        seater = runtime.cells._surfaces
        assert isinstance(seater, CmuxLeadSeater)
        # The seat composer carries the hermes-control launcher and no
        # fakechat port source of any kind.
        assert isinstance(seater._channel_launch, ChannelLauncher)
        assert getattr(seater, "_signal_ports", None) is None
        # Sol correction a06cbce0: startup reconciliation reseats a
        # missing lead through the same channel launcher the seater
        # uses — with the control ledger for the fail-closed
        # channel.blocked receipt — never a blank replacement terminal.
        assert runtime.cmux_reconciler is not None
        assert runtime.cmux_reconciler._channel_launch is seater._channel_launch
        assert runtime.cmux_reconciler._control is not None
        # Sol correction c5600e31: restart recovery completes the same
        # bounded channel-trust confirmation and registration path as
        # normal seating — the reconciler is composed with the exact
        # same trust trigger the seater uses, never a separate or
        # missing one.
        assert runtime.cmux_reconciler._channel_trust is seater._channel_trust
        assert runtime.cmux_reconciler._channel_trust is not None
    finally:
        runtime.close()


def test_live_runtime_wires_the_seat_credential_wrapper_into_seater_and_reconciler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-587 correction 760829dc packet 7: the daemon's seater and its
    restart-recovery reconciler both resolve a granted cell's wrapper
    (this state dir, the cell, the current grant's event id) and none for
    an ungranted cell."""

    from hermes_orchestrator.account_credentials import current_grant
    from hermes_orchestrator.cmux import parse_seat_credential_prefix
    from tests.test_account_grant import record_grant

    repo_root, state_dir = cmux_repo(tmp_path)
    fake_node(tmp_path, monkeypatch)
    settings = load_settings(repo_root, state_dir)
    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        assert runtime.cells is not None and runtime.cmux_reconciler is not None
        resolvers = (
            runtime.cells._surfaces._seat_credential_prefix,
            runtime.cmux_reconciler._seat_credential_prefix,
        )
        assert all(resolve is not None for resolve in resolvers)
        assert [resolve("cell-demo") for resolve in resolvers] == [None, None]
        record_grant(
            runtime.database,
            project_key="demo",
            cell_id="cell-demo",
            role="builder",
            account_alias="a",
            target="cell",
            previous_account_alias=None,
        )
        grant = current_grant(runtime.database, "cell-demo")
        assert grant is not None
        for resolve in resolvers:
            wrapper = resolve("cell-demo")
            assert wrapper is not None
            parsed = parse_seat_credential_prefix([*wrapper, "claude"])
            assert parsed is not None
            assert (parsed.cell_id, parsed.grant_id) == ("cell-demo", grant.event_id)
            assert Path(parsed.state_dir) == Path(settings.state_dir)
    finally:
        runtime.close()


def test_live_runtime_composes_every_lead_cwd_from_the_dedicated_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sol correction c5600e31: with a dedicated ``lead_worktree``
    configured, bootstrap trust and every seat/cell composition site
    must agree on ``project.lead_cwd`` — never a mix of ``lead_worktree``
    for bootstrap and ``repo_path`` for the actual seat/cell cwd, which
    would let an eligible profile still hit the repository trust prompt
    in the launched seat.
    """

    lead_worktree = tmp_path / "demo-lead"
    lead_worktree.mkdir()
    repo_root, state_dir = cmux_repo(tmp_path, lead_worktree=lead_worktree)
    fake_node(tmp_path, monkeypatch)
    settings = load_settings(repo_root, state_dir)
    assert settings.projects["demo"].lead_cwd == lead_worktree

    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        assert runtime.cells is not None
        seater = runtime.cells._surfaces
        assert isinstance(seater, CmuxLeadSeater)
        assert seater._project_paths == {"demo": lead_worktree}
        assert runtime.cmux_reconciler is not None
        assert runtime.cmux_reconciler._project_paths == {"demo": lead_worktree}
        assert runtime.cells._project_paths == {"demo": lead_worktree}
        # The bootstrap trust document is written for the exact
        # directories the composed lanes launch from — otherwise an
        # eligible profile would still stop at the trust prompt in the
        # seat.
        # INFRA-396 (critique D-1): that set is now DERIVED from the one
        # lane mapping the seater resolves a seat's cwd through, so the
        # trust document and the launch cwd can never disagree. The
        # development lead's worktree, the harness lane's sibling
        # checkout and the review lane's repository root are all
        # operator-configured in ``config/projects.yaml``; enabling the
        # review lane pre-accepts folder trust for ``repo_path`` on the
        # Reviewer's profile exactly the way a Builder lane pre-accepts
        # its own worktree.
        document = json.loads(
            (tmp_path / "max-a" / ".claude.json").read_text(encoding="utf-8")
        )
        assert document["hasCompletedOnboarding"] is True
        composed = {str(path) for path in seater._project_paths.values()} | {
            str(path) for path in seater._lane_project_paths.values()
        }
        assert set(document["projects"]) == composed
        assert all(
            entry["hasTrustDialogAccepted"] is True
            for entry in document["projects"].values()
        )
        assert str(lead_worktree) in composed
        assert str(tmp_path) in composed
        # ...and the stable primary checkout is trusted ONLY because a
        # lane launches there: drop the review lane's path from the
        # composition and it is absent again, exactly as before
        # INFRA-396.
        assert str(tmp_path) not in (
            {str(path) for path in seater._project_paths.values()}
            | {
                str(path)
                for (_alias, lane), path in seater._lane_project_paths.items()
                if lane != REVIEW_LANE
            }
        )
    finally:
        runtime.close()


def test_harness_lead_cwd_derives_the_sibling_worktree_convention() -> None:
    """INFRA-219 R5b: the pure helper runtime.py duplicates from
    ``cli.py``'s ``_harness_lead_cwd`` (Sol correction 110ed759) --
    the harness lane's dedicated checkout is always a sibling of the
    development lead's own directory, never that directory itself."""

    lead_cwd = Path("/repos/demo-lead")
    harness_cwd = _harness_lead_cwd(lead_cwd)
    assert harness_cwd == Path("/repos/demo-lead-harness")
    assert harness_cwd != lead_cwd


def test_live_runtime_composes_a_distinct_harness_lane_project_path(
    tmp_path: Path,
) -> None:
    """INFRA-219 R5b (Sol correction 110ed759): the composed
    ``ProjectCellService`` must resolve the HARNESS lane to its own
    dedicated checkout, not the development ``lead_cwd`` runtime.py's
    plain ``project_paths`` map still carries -- otherwise a restored
    harness cell would launch/resume into the development lead's own
    worktree."""

    repo_root, state_dir = active_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)
    lead_cwd = settings.projects["demo"].lead_cwd

    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        assert runtime.cells is not None
        harness_cwd = runtime.cells._lane_project_paths[("demo", HARNESS_LANE)]
        assert harness_cwd == _harness_lead_cwd(lead_cwd)
        assert harness_cwd != lead_cwd
        # Lane-aware resolution: the harness lane's private ``_cell_cwd``
        # seam picks up the dedicated checkout...
        assert runtime.cells._cell_cwd("demo", HARNESS_LANE) == harness_cwd
        # ...while development-lane resolution is untouched -- no
        # development entry was ever added to ``_lane_project_paths``,
        # so it still falls back to the historical ``project_paths``
        # map, byte-compatible with pre-R5b composition.
        assert ("demo", DEVELOPMENT_LANE) not in runtime.cells._lane_project_paths
        assert runtime.cells._cell_cwd("demo", DEVELOPMENT_LANE) == lead_cwd
        assert runtime.cells._project_paths == {"demo": lead_cwd}
    finally:
        runtime.close()


def test_live_runtime_seats_the_review_lane_outside_the_builder_worktree(
    tmp_path: Path,
) -> None:
    """INFRA-396 critique I-1: the managed Reviewer must not run in the
    Builder's live worktree. The composed ``CmuxLeadSeater`` resolves
    the review lane to the project's REPOSITORY ROOT (``repo_path``, the
    existing config field and the checkout the hand-launched Reviewer
    runs in today), never ``lead_cwd``."""

    repo_root, state_dir = active_repo(tmp_path)
    (repo_root / "config/cmux.yaml").write_text(
        "cli:\n  - /apps/cmux\n", encoding="utf-8"
    )
    settings = load_settings(repo_root, state_dir)
    project = settings.projects["demo"]

    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        assert runtime.cmux_seater is not None
        review_cwd = runtime.cmux_seater._lane_project_paths[("demo", REVIEW_LANE)]
        assert review_cwd == project.repo_path
        # Development is untouched: no entry, so the historical
        # ``project_paths`` lookup still answers for it.
        assert (
            "demo",
            DEVELOPMENT_LANE,
        ) not in runtime.cmux_seater._lane_project_paths
        assert runtime.cmux_seater._project_paths == {"demo": project.lead_cwd}
    finally:
        runtime.close()


@pytest.mark.asyncio
async def test_composed_classic_seat_attaches_hermes_control_and_registers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sol tests 1 and 2: the open_runtime-composed classic seat uses
    the generated hermes-control MCP configuration and registers
    through the hub; the same production path creates no fakechat port
    and never adds the fakechat channel command."""

    with tempfile.TemporaryDirectory() as short:
        base = Path(short)
        repo_root, state_dir = cmux_repo(base)
        fake_node(base, monkeypatch)
        settings = load_settings(repo_root, state_dir)
        runtime = open_runtime(
            settings,
            enable_live=True,
            profile_command=EligibleProfileCommand(),
            keychain=FakeKeychain(),
            base_env={},
        )
        hub_started = False
        try:
            assert runtime.cells is not None
            assert runtime.channel_hub is not None
            seater = runtime.cells._surfaces
            assert isinstance(seater, CmuxLeadSeater)
            # Only the external cmux process is faked; the bindings,
            # launcher, capabilities, and hub are production-composed.
            port = FakeSeatPort(next_refs=[SEAT_WORKSPACE])
            seater._port = port

            seat = await seater.ensure(
                project_key="demo",
                cell_id="cell-demo",
                session_id=SEAT_SESSION,
                profile_alias="max-a",
                classic_command=(
                    f"claude --session-id {SEAT_SESSION} {SKIP_PERMISSIONS_FLAG}"
                ),
            )

            assert seat is not None
            [created] = port.created
            command = str(created["command"])
            # load_settings resolves the state dir (/var -> /private/var
            # on macOS), so the expectation derives from the settings.
            config_path = (
                settings.state_dir / "channels" / f"{SEAT_SESSION}.mcp.json"
            )
            prompt_path = settings.repo_root / "prompts" / "claude-lead.md"
            assert command == (
                f"claude --session-id {SEAT_SESSION} {SKIP_PERMISSIONS_FLAG} "
                f"--append-system-prompt-file {prompt_path} "
                f"--mcp-config {config_path} "
                f"--dangerously-load-development-channels {CHANNEL_ENTRY}"
            )
            # Sol test 2: no fakechat channel command, no fakechat port.
            assert "fakechat" not in command
            env = created["env"]
            assert isinstance(env, dict)
            assert "FAKECHAT_PORT" not in env
            assert (
                runtime.database.scalar(
                    "SELECT count(*) FROM fakechat_signal_ports"
                )
                == 0
            )
            # The generated config is the control-channel MCP server,
            # presented as ``harness-control`` (INFRA-394) with the
            # identity under both env prefixes.
            config = json.loads(config_path.read_text(encoding="utf-8"))
            assert list(config["mcpServers"]) == ["harness-control"]
            server = config["mcpServers"]["harness-control"]
            for name in control_env_names("SESSION"):
                assert server["env"][name] == SEAT_SESSION

            # Sol test 1: the same seat registers through the hub with
            # the capability the composed launcher issued for it.
            await runtime.channel_hub.start()
            hub_started = True
            capability = Path(
                server["env"]["HERMES_CONTROL_CAPABILITY_FILE"]
            ).read_text(encoding="ascii")
            client = await HubClient.connect(runtime.channel_hub.socket_path)
            try:
                await client.send(
                    register_message(
                        session_id=SEAT_SESSION,
                        generation=seat.generation,
                        capability=capability,
                    )
                )
                reply = await client.receive()
                assert reply == {"op": "registered", "proto": 1}
                assert SEAT_SESSION in runtime.channel_hub.registered_sessions()
            finally:
                await client.close()
        finally:
            if hub_started:
                await runtime.channel_hub.stop()
            runtime.close()


@pytest.mark.asyncio
async def test_hermes_control_delivery_fetch_and_ack_through_composition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sol test 3: hermes-control delivery, durable fetch, and exact
    ACK all remain covered through the production composition."""

    with tempfile.TemporaryDirectory() as short:
        base = Path(short)
        repo_root, state_dir = cmux_repo(base)
        fake_node(base, monkeypatch)
        settings = load_settings(repo_root, state_dir)
        runtime = open_runtime(
            settings,
            enable_live=True,
            profile_command=EligibleProfileCommand(),
            keychain=FakeKeychain(),
            base_env={},
        )
        hub_started = False
        try:
            hub = runtime.channel_hub
            assert hub is not None
            assert runtime.cmux_bindings is not None
            assert runtime.channel_capabilities is not None
            binding = runtime.cmux_bindings.bind_lead(
                project_key="demo",
                cell_id="cell-demo",
                session_id=HUB_SESSION,
                profile_alias="max-a",
                ref=HUB_SEAT,
            )
            runtime.cmux_bindings.record_classic(binding.binding_id, HUB_SESSION)
            capability = runtime.channel_capabilities.issue(
                HUB_SESSION
            ).read_text(encoding="ascii")
            await hub.start()
            hub_started = True

            # Durable fetch: a publish with no live channel stays a
            # durable pending event, never lost.
            status = await hub.publish(
                kind="HERMES_CORRECTION_READY",
                packet_id=PACKET_ID,
                cell_id="cell-demo",
                session_id=HUB_SESSION,
            )
            assert status == "pending"
            assert (
                str(
                    runtime.database.scalar(
                        "SELECT state FROM channel_events WHERE packet_id = ?",
                        (PACKET_ID,),
                    )
                )
                == "pending"
            )

            # Delivery: registration replays the durable pending event.
            client = await HubClient.connect(hub.socket_path)
            try:
                await client.send(
                    register_message(
                        session_id=HUB_SESSION,
                        generation=binding.generation,
                        capability=capability,
                    )
                )
                reply = await client.receive()
                assert reply == {"op": "registered", "proto": 1}
                event = await client.receive_matching(
                    op="event", packet_id=PACKET_ID
                )

                # Exact ACK: only the exact event id flips the durable
                # state to acked.
                await client.send(
                    {
                        "op": "ack",
                        "event_id": event["event_id"],
                        "packet_id": PACKET_ID,
                        "session_id": HUB_SESSION,
                    }
                )
                reply = await client.receive_matching(op="ack_ok")
                assert reply == {"op": "ack_ok", "event_id": event["event_id"]}
                assert (
                    str(
                        runtime.database.scalar(
                            "SELECT state FROM channel_events WHERE event_id = ?",
                            (event["event_id"],),
                        )
                    )
                    == "acked"
                )
            finally:
                await client.close()
        finally:
            if hub_started:
                assert runtime.channel_hub is not None
                await runtime.channel_hub.stop()
            runtime.close()


class TestResolveSidecarEntry:
    """INFRA-197: the sidecar build must be resolved where the daemon
    can actually launch it — the ACTIVE runtime artifact, when one
    exists, over the historical (and gitignored, so often absent)
    repo_root build."""

    def test_prefers_the_active_artifacts_own_sidecar_build(
        self, tmp_path: Path
    ) -> None:
        repo_root = tmp_path / "repo"
        repo_entry = (
            repo_root / "channels/hermes-control/dist/src/main.js"
        )
        repo_entry.parent.mkdir(parents=True)
        repo_entry.write_text("// repo_root build\n", encoding="utf-8")

        state_dir = tmp_path / "state"
        artifact = state_dir / "runtimes" / "deadbeef"
        artifact_entry = (
            artifact / "channels/hermes-control/dist/src/main.js"
        )
        artifact_entry.parent.mkdir(parents=True)
        artifact_entry.write_text("// artifact build\n", encoding="utf-8")
        (state_dir / "runtimes" / "ACTIVE").write_text(
            str(artifact) + "\n", encoding="utf-8"
        )

        resolved = resolve_sidecar_entry(
            repo_root=repo_root, state_dir=state_dir
        )

        assert resolved == artifact_entry

    def test_an_active_artifact_missing_its_sidecar_never_falls_back(
        self, tmp_path: Path
    ) -> None:
        """Sol correction f0a5a403 (packet 2): with an ACTIVE runtime
        recorded, the artifact-derived entry is returned even when the
        artifact's sidecar build is missing — the mutable, gitignored
        repo_root build must NEVER stand in for the active artifact
        identity; ChannelLauncher then refuses the missing entry."""

        repo_root = tmp_path / "repo"
        repo_entry = (
            repo_root / "channels/hermes-control/dist/src/main.js"
        )
        repo_entry.parent.mkdir(parents=True)
        repo_entry.write_text("// repo_root build\n", encoding="utf-8")

        state_dir = tmp_path / "state"
        artifact = state_dir / "runtimes" / "deadbeef"
        artifact.mkdir(parents=True)  # no channels/ inside this artifact
        (state_dir / "runtimes" / "ACTIVE").write_text(
            str(artifact) + "\n", encoding="utf-8"
        )

        resolved = resolve_sidecar_entry(
            repo_root=repo_root, state_dir=state_dir
        )

        # The repo build exists and is still not chosen: the resolved
        # path is the (absent) artifact entry, so the launcher's
        # file-exists guard fails the channel closed.
        assert resolved == (
            artifact / "channels/hermes-control/dist/src/main.js"
        )
        assert not resolved.exists()
        assert repo_entry.is_file()

    def test_an_empty_active_pointer_keeps_the_pre_activation_fallback(
        self, tmp_path: Path
    ) -> None:
        """A pointer file with no recorded runtime is the documented
        pre-activation state: the historical repo_root path remains
        available."""

        repo_root = tmp_path / "repo"
        state_dir = tmp_path / "state"
        (state_dir / "runtimes").mkdir(parents=True)
        (state_dir / "runtimes" / "ACTIVE").write_text(
            "\n", encoding="utf-8"
        )

        resolved = resolve_sidecar_entry(
            repo_root=repo_root, state_dir=state_dir
        )

        assert resolved == (
            repo_root / "channels/hermes-control/dist/src/main.js"
        )

    def test_yields_the_repo_root_path_when_neither_build_exists(
        self, tmp_path: Path
    ) -> None:
        """No ACTIVE pointer at all (a daemon that never activated an
        artifact): the resolved path is the historical repo_root
        location even though nothing exists there — the existing
        shutil.which("node") / ChannelLauncher file-exists guard is
        the fail-closed boundary, unchanged."""

        repo_root = tmp_path / "repo"
        state_dir = tmp_path / "state"

        resolved = resolve_sidecar_entry(
            repo_root=repo_root, state_dir=state_dir
        )

        assert resolved == (
            repo_root / "channels/hermes-control/dist/src/main.js"
        )
        assert not resolved.exists()


class BedrockOnMaxDProfileCommand(JsonCommand):
    """First-party auth everywhere except max-d, which probes as Bedrock."""

    def run_json(
        self,
        command: list[str],
        env: dict[str, str],
    ) -> dict[str, object]:
        assert command == ["claude", "auth", "status", "--json"]
        bedrock = env["CLAUDE_CONFIG_DIR"].endswith("max-d")
        return {
            "loggedIn": True,
            "authMethod": "claude.ai",
            "apiProvider": "bedrock" if bedrock else "firstParty",
            "subscriptionType": "max",
        }


def _insert_capacity_observation(
    runtime: object,
    alias: str,
    state: str,
    *,
    observed_at: datetime,
    resets_at: datetime | None = None,
) -> None:
    """Append one durable fable-capacity observation for the daemon pool."""

    with runtime.database.transaction() as connection:  # type: ignore[attr-defined]
        connection.execute(
            "INSERT INTO profile_capacity_observations("
            "profile_alias, model, state, source, observed_at, resets_at"
            ") VALUES (?, 'fable', ?, ?, ?, ?)",
            (
                alias,
                state,
                "provider_limit" if state == "capped" else "operator_attestation",
                observed_at.isoformat(),
                resets_at.isoformat() if resets_at is not None else None,
            ),
        )


def test_daemon_pool_refuses_a_replacement_with_a_current_fable_cap(
    tmp_path: Path,
) -> None:
    """INFRA-205 regression 1: a non-expired capped observation makes an
    authenticated (auth-eligible) profile ineligible for replacement
    selection — the daemon runtime's own pool must read the durable
    ``profile_capacity_observations`` rows, not auth health alone."""

    repo_root, state_dir = active_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)
    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        now = datetime.now(UTC)
        _insert_capacity_observation(
            runtime,
            "max-b",
            "capped",
            observed_at=now - timedelta(hours=1),
            resets_at=now + timedelta(hours=11),
        )
        _insert_capacity_observation(
            runtime, "max-c", "available", observed_at=now - timedelta(hours=1)
        )
        assert runtime.cells is not None
        pool = runtime.cells._profiles
        pool.restore("demo", "max-a", now)

        replacement = pool.reserve_replacement("demo", "max-a")

        # max-b is auth-eligible and first in registry order, but its
        # unexpired fable cap must exclude it; selection lands on max-c.
        assert replacement is not None
        assert replacement.profile_alias == "max-c"
    finally:
        runtime.close()


def test_daemon_pool_admits_a_profile_after_its_cap_reset_passed(
    tmp_path: Path,
) -> None:
    """INFRA-205 regression 2: once ``resets_at`` has passed, the stale
    cap no longer blocks that profile — the budget cycled and the same
    observation evidences availability again."""

    repo_root, state_dir = active_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)
    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        now = datetime.now(UTC)
        _insert_capacity_observation(
            runtime,
            "max-b",
            "capped",
            observed_at=now - timedelta(days=3),
            resets_at=now - timedelta(hours=1),
        )
        assert runtime.cells is not None
        pool = runtime.cells._profiles
        pool.restore("demo", "max-a", now)

        replacement = pool.reserve_replacement("demo", "max-a")

        assert replacement is not None
        assert replacement.profile_alias == "max-b"
    finally:
        runtime.close()


def test_daemon_pool_selects_deterministically_and_only_first_party_profiles(
    tmp_path: Path,
) -> None:
    """INFRA-205 regression 6: selection among eligible profiles is
    deterministic (first registry-ordered candidate passing every gate)
    and a non-first-party (Bedrock) profile is never a candidate, even
    when it holds current available capacity evidence."""

    repo_root, state_dir = active_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)
    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=BedrockOnMaxDProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        by_alias = {
            health.profile_alias: health for health in runtime.profile_health
        }
        assert by_alias["max-d"].eligible is False
        assert by_alias["max-d"].reason == "not_first_party_subscription"

        now = datetime.now(UTC)
        for alias in ("max-b", "max-c", "max-d"):
            _insert_capacity_observation(
                runtime, alias, "available", observed_at=now - timedelta(hours=1)
            )
        assert runtime.cells is not None
        pool = runtime.cells._profiles
        pool.restore("demo", "max-a", now)

        first = pool.reserve_replacement("demo", "max-a")
        assert first is not None
        # Deterministic: the first registry-ordered candidate that passes
        # both the auth and the capacity gate.
        assert first.profile_alias == "max-b"
        pool.cancel_replacement("demo")

        # Newer capped observations exclude every first-party candidate;
        # Bedrock max-d still holds available evidence but must never be
        # selected, so the reservation fails closed and the refusal names
        # only real candidates.
        for alias in ("max-b", "max-c"):
            _insert_capacity_observation(
                runtime,
                alias,
                "capped",
                observed_at=now,
                resets_at=now + timedelta(hours=11),
            )
        second = pool.reserve_replacement("demo", "max-a")

        assert second is None
        assert pool.last_refusal is not None
        assert "max-b: fable-capped until" in pool.last_refusal
        assert "max-c: fable-capped until" in pool.last_refusal
        assert "max-d" not in pool.last_refusal
    finally:
        runtime.close()


def test_resolve_prompt_file_prefers_the_activated_runtime(
    tmp_path: Path,
) -> None:
    """INFRA-214 (observed live 2026-09-01): the harness launch failed
    because the prompt resolved from the stale PRIMARY checkout, which
    does not carry the merged ``claude-harness.md``. Assets must come
    from the activated runtime so they are version-matched to the code
    actually running."""

    from hermes_orchestrator.runtime import resolve_prompt_file

    repo_root = tmp_path / "checkout"
    (repo_root / "prompts").mkdir(parents=True)
    state_dir = tmp_path / "state"
    runtime_root = state_dir / "runtimes" / "abc123"
    (runtime_root / "prompts").mkdir(parents=True)
    (runtime_root / "prompts" / "claude-harness.md").write_text("x")
    (state_dir / "runtimes" / "ACTIVE").write_text(str(runtime_root))

    resolved = resolve_prompt_file(
        "claude-harness.md", repo_root=repo_root, state_dir=state_dir
    )

    assert resolved == runtime_root / "prompts" / "claude-harness.md"
    assert resolved.is_file()
    # The stale checkout is never consulted while an ACTIVE runtime exists.
    assert not (repo_root / "prompts" / "claude-harness.md").exists()


def test_resolve_prompt_file_falls_back_only_before_activation(
    tmp_path: Path,
) -> None:
    """With no ACTIVE pointer recorded the documented pre-activation
    fallback applies; an empty pointer is treated the same way."""

    from hermes_orchestrator.runtime import resolve_prompt_file

    repo_root = tmp_path / "checkout"
    (repo_root / "prompts").mkdir(parents=True)
    state_dir = tmp_path / "state"
    (state_dir / "runtimes").mkdir(parents=True)

    expected = repo_root / "prompts" / "claude-lead.md"
    assert (
        resolve_prompt_file(
            "claude-lead.md", repo_root=repo_root, state_dir=state_dir
        )
        == expected
    )

    (state_dir / "runtimes" / "ACTIVE").write_text("   ")
    assert (
        resolve_prompt_file(
            "claude-lead.md", repo_root=repo_root, state_dir=state_dir
        )
        == expected
    )


def test_runtime_reconciles_existing_cell_and_proven_channel_into_ready_pair(
    tmp_path: Path,
) -> None:
    """INFRA-187 wave 2: a live Fable cell and an already-proven Sol
    reviewer channel, both created before this daemon ever started
    (e.g. a restart, or a pre-INFRA-187 project), converge into a
    ready pair the moment ``open_runtime`` runs -- with no scheduler
    cycle or dispatch required first."""

    repo_root, state_dir = active_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)
    seed_live_fable_cell(state_dir)
    seed_ready_reviewer_channel(state_dir, proven=True)

    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        teams = ProjectTeamService(runtime.database)
        assert "demo" in teams.ready_projects()
        team = teams.live_team("demo")
        assert team is not None
        assert team.state == "ready"
        assert team.fable_cell_id == "cell-1"
        assert team.sol_thread_id == "thr-1"
        assert team.sol_model == MERGER_MODEL
        assert team.sol_provider == MERGER_PROVIDER
    finally:
        runtime.close()


def test_unproven_channel_leaves_pair_not_ready_and_scheduler_holds(
    tmp_path: Path,
) -> None:
    """A reviewer channel that is durably ``ready`` but has never been
    proven (NULL model/provider/model_verified_at -- exactly what a
    legacy pre-INFRA-187 channel looks like) must never bind as the
    pair's Sol member on reconciliation alone; the pair stays short of
    ``ready`` and the scheduler holds queued work for that project
    behind ``pair_not_ready`` rather than resuming it off the live
    Fable cell alone."""

    repo_root, state_dir = active_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)
    seed_live_fable_cell(state_dir)
    seed_ready_reviewer_channel(state_dir, proven=False)

    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        teams = ProjectTeamService(runtime.database)
        assert "demo" not in teams.ready_projects()
        team = teams.live_team("demo")
        assert team is not None
        assert team.state == "builder_bound"
        assert team.fable_cell_id == "cell-1"
        assert team.sol_thread_id is None

        assert runtime.cells is not None
        runtime.queue.admit(
            AdmissionRequest(
                issue_id="ENG-1",
                project_key="demo",
                linear_priority=1,
                admitted_by="operator",
                instruction_id="chat-ENG-1",
            )
        )
        # The exact ``ready_pairs`` shape ``open_runtime`` wires into its
        # own scheduler -- a live cell is active for "demo", but the
        # unproven channel never let the pair become ready, so this
        # must hold rather than resume.
        scheduler = Scheduler(
            runtime.queue,
            mode="active",
            active_projects=runtime.cells.active_projects,
            ready_pairs=teams.ready_projects,
        )

        actions = scheduler.plan(_FakeSnapshot(pressure="green", can_admit=True))

        assert [(action.kind, action.execute) for action in actions] == [
            ("pair_not_ready", False)
        ]
        assert actions[0].project_key == "demo"
    finally:
        runtime.close()


def test_open_runtime_scheduler_holds_all_admission_during_system_wind_down(
    tmp_path: Path,
) -> None:
    """INFRA-330: ``open_runtime`` wires the scheduler it composes with
    the durable system-hold predicate (``system_winddown.system_hold``)
    exactly like it wires ``paused_projects`` -- once ``request_wind_down``
    is recorded on the runtime's own database, the very same composed
    scheduler that ``runtime.service.tick()`` drives plans only the one
    explaining ``admission_blocked`` action, and ordinary planning
    resumes once ``request_resume``/``complete_resume`` settle the row
    back to ``on``."""

    repo_root, state_dir = active_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)

    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        runtime.queue.admit(
            AdmissionRequest(
                issue_id="ENG-1",
                project_key="demo",
                linear_priority=1,
                admitted_by="operator",
                instruction_id="chat-ENG-1",
            )
        )
        runtime.service.start()

        baseline = runtime.service.tick()
        assert not any(
            "system execution is held" in action.reason
            for action in baseline.planned_actions
        )

        events = EventStore(runtime.database)
        request_wind_down(
            runtime.database,
            events=events,
            actor="operator",
            reason="shift over",
        )

        held = runtime.service.tick()
        assert [action.kind for action in held.planned_actions] == [
            "admission_blocked"
        ]
        assert "shift over" in held.planned_actions[0].reason
        assert held.planned_actions[0].evidence == {"system": "held"}

        request_resume(
            runtime.database, events=events, actor="operator", reason="back online"
        )
        complete_resume(runtime.database, events=events)

        resumed = runtime.service.tick()
        assert not any(
            "system execution is held" in action.reason
            for action in resumed.planned_actions
        )
    finally:
        runtime.close()


def test_daemon_wires_provider_sessions_and_live_attribution_into_seats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-215 Slice A wiring: the daemon's classic seat composer
    (``CmuxLeadSeater``), its restart-recovery reconciler
    (``CmuxSurfaceReconciler``), and the orchestrator workspace
    lifecycle all receive the SAME live ``ProviderSessionReceipts``
    store, the SAME immutable pre-launch software revision (the active
    runtime activation's git sha, evaluated once at build time), and
    their own live experiment-cohort resolver -- and both classic
    collaborators receive a session acknowledger."""

    repo_root, state_dir = cmux_repo(tmp_path)
    fake_node(tmp_path, monkeypatch)
    (repo_root / "config" / "policies.yaml").write_text(
        "mode: observe\n"
        "experiments:\n"
        "  demo:\n"
        "    experiment_id: pr2-throughput\n"
        "    variant_id: variant-a\n",
        encoding="utf-8",
    )
    settings = load_settings(repo_root, state_dir)
    settings.state_dir.mkdir(parents=True, exist_ok=True)

    stamp = datetime(2026, 9, 7, tzinfo=UTC).isoformat()
    database = Database.open(settings.state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO runtime_activations("
                "activation_id, schema_version, generation, binary_path, "
                "checkout_root, git_sha, database_schema, state, reason, "
                "activated_at, updated_at) VALUES "
                "('activation-1', 1, 1, '/bin/hermes', '/repo', "
                "'deadbeef01', ?, 'active', NULL, ?, ?)",
                (database.schema_version(), stamp, stamp),
            )
    finally:
        database.close()

    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        assert runtime.cells is not None
        seater = runtime.cells._surfaces
        assert isinstance(seater, CmuxLeadSeater)
        reconciler = runtime.cmux_reconciler
        assert isinstance(reconciler, CmuxSurfaceReconciler)

        for surface in (seater, reconciler):
            assert isinstance(surface._provider_sessions, ProviderSessionReceipts)
            assert surface._software_revision == "deadbeef01"
            assert surface._cohort is not None
            assert surface._cohort("demo") == ("pr2-throughput", "variant-a")
            assert surface._session_acknowledger is not None

        # Both collaborators share the exact SAME provider-session
        # store and cohort resolver -- never two independent instances
        # that could ever disagree about a receipt.
        assert seater._provider_sessions is reconciler._provider_sessions
        # Bound-method equality (same underlying ``LiveAttributionSource``
        # and method), not object identity -- ``attribution.experiment_for``
        # is accessed separately for each constructor call.
        assert seater._cohort == reconciler._cohort
        assert seater._cohort.__self__ is reconciler._cohort.__self__

        assert runtime.orchestrator_workspace is not None
        lifecycle = runtime.orchestrator_workspace.lifecycle
        assert lifecycle._provider_sessions is seater._provider_sessions
        assert lifecycle._software_revision == "deadbeef01"
        # The orchestrator workspace is not scoped to any one project,
        # so its zero-arg cohort resolver has no project key to resolve
        # against -- it always reports no active experiment.
        assert lifecycle._cohort is not None
        assert lifecycle._cohort() is None
        assert lifecycle._session_acknowledger is not None
        # INFRA-215: only the production composition requests the bounded
        # acknowledgement window (the lifecycle default is one immediate
        # attempt); the delay is whatever the runtime module currently
        # carries (zeroed under test by conftest, 2 s in production).
        from hermes_orchestrator import runtime as runtime_module

        assert lifecycle._acknowledge_attempts == runtime_module.ACKNOWLEDGE_ATTEMPTS
        assert lifecycle._acknowledge_attempts == 10
        assert lifecycle._acknowledge_delay == runtime_module.ACKNOWLEDGE_DELAY_SECONDS
    finally:
        runtime.close()


def test_classic_session_acknowledger_confirms_a_present_transcript_only(
    tmp_path: Path,
) -> None:
    """INFRA-215 Slice A wiring: ``_classic_session_acknowledger`` only
    acknowledges a genuine UUID for which the Claude CLI has already
    written a non-empty transcript under one of the leased profiles'
    OWN config directories -- never a hardcoded path, never file
    contents read, never a malformed id touching the filesystem at
    all."""

    profile_a = tmp_path / "profile-a"
    profile_b = tmp_path / "profile-b"
    session_id = "11111111-1111-1111-1111-111111111111"
    transcript = profile_b / "projects" / "some-project" / f"{session_id}.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text('{"role": "assistant"}\n', encoding="utf-8")

    acknowledger = runtime_module._classic_session_acknowledger(
        (profile_a, profile_b)
    )

    # Present, non-empty transcript -> acknowledged with the requested id.
    assert asyncio.run(acknowledger(session_id)) == session_id

    # No transcript anywhere in scope -> None.
    absent_id = "22222222-2222-2222-2222-222222222222"
    assert asyncio.run(acknowledger(absent_id)) is None

    # Malformed session id -> None, with no filesystem access attempted
    # (a bad id must never become a glob pattern).
    assert asyncio.run(acknowledger("not-a-uuid")) is None

    # An existing but EMPTY transcript file is not acknowledgement.
    empty_id = "33333333-3333-3333-3333-333333333333"
    empty_transcript = profile_b / "projects" / "some-project" / f"{empty_id}.jsonl"
    empty_transcript.write_text("", encoding="utf-8")
    assert asyncio.run(acknowledger(empty_id)) is None


#: Every column :func:`runtime_module._hermes_compression_tip` may
#: read off ``sessions`` (id/title/started_at resolution, operator
#: correction 5cb13819; the walk and its recency tie-break, correction
#: packet ac87d11d's successor, operator comment 530335e5) --
#: ``last_activity_at`` last, matching the installed
#: ``_sql_session_last_active`` (``hermes_state_common.py:279-301``).
_HERMES_SESSIONS_SCHEMA_SQL = (
    "CREATE TABLE sessions ("
    "id TEXT, title TEXT, started_at TEXT, "
    "parent_session_id TEXT, end_reason TEXT, ended_at TEXT, "
    "model_config TEXT, source TEXT, last_activity_at TEXT"
    ")"
)
#: The only ``messages`` columns the recency tie-break reads
#: (``_act_m.session_id``, ``_act_m.timestamp`` -- never content).
_HERMES_MESSAGES_SCHEMA_SQL = (
    "CREATE TABLE messages (session_id TEXT, timestamp TEXT)"
)


def _write_hermes_sessions_table(
    home: Path, rows: list[tuple[str, str, str]]
) -> None:
    """A ``<home>/state.db`` whose ``sessions`` table carries every
    column :func:`runtime_module._hermes_compression_tip` reads, plus
    an empty ``messages`` table (that function's recency tie-break
    queries it unconditionally, so it must exist even when no test
    row is a compression parent) -- ``rows`` is only ``(id, title,
    started_at)``; every other column is left ``NULL``/absent, so no
    row is ever a compression parent and the walk is a no-op --
    existing callers are unaffected. Tests that need a real
    compression lineage (or message activity) use
    :func:`_write_hermes_sessions_table_full` instead."""

    home.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(home / "state.db")
    try:
        connection.execute(_HERMES_SESSIONS_SCHEMA_SQL)
        connection.execute(_HERMES_MESSAGES_SCHEMA_SQL)
        connection.executemany(
            "INSERT INTO sessions (id, title, started_at) VALUES (?, ?, ?)",
            rows,
        )
        connection.commit()
    finally:
        connection.close()


def _write_hermes_sessions_table_full(
    home: Path,
    rows: list[
        tuple[
            str,
            str | None,
            str | None,
            str | None,
            str | None,
            str | None,
            str | None,
            str | None,
            str | None,
        ]
    ],
    messages: list[tuple[str, str]] | None = None,
) -> None:
    """Same ``sessions`` schema as :func:`_write_hermes_sessions_table`,
    but ``rows`` supplies every column
    :func:`runtime_module._hermes_compression_tip` reads: ``(id, title,
    started_at, parent_session_id, end_reason, ended_at, model_config,
    source, last_activity_at)`` -- used by the compression-chain tests
    below, which seed a real lineage. ``messages`` optionally seeds the
    ``messages`` table's own ``(session_id, timestamp)`` rows for the
    recency tie-break -- never message content, since the table has no
    other column."""

    home.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(home / "state.db")
    try:
        connection.execute(_HERMES_SESSIONS_SCHEMA_SQL)
        connection.execute(_HERMES_MESSAGES_SCHEMA_SQL)
        connection.executemany(
            "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows
        )
        if messages:
            connection.executemany(
                "INSERT INTO messages (session_id, timestamp) "
                "VALUES (?, ?)",
                messages,
            )
        connection.commit()
    finally:
        connection.close()


def test_hermes_session_acknowledger_confirms_an_exact_id(
    tmp_path: Path,
) -> None:
    """Mirrors ``SessionDB.get_session``: an exact ``id`` match
    resolves to that same id."""

    home = tmp_path / "hermes-home"
    _write_hermes_sessions_table(
        home, [("sess_1725660000_abcdef", "unrelated title", "2026-09-07")]
    )

    acknowledger = runtime_module._hermes_session_acknowledger(home)

    assert (
        asyncio.run(acknowledger("sess_1725660000_abcdef"))
        == "sess_1725660000_abcdef"
    )
    assert asyncio.run(acknowledger("no-such-session")) is None


def test_hermes_session_acknowledger_never_matches_an_id_prefix(
    tmp_path: Path,
) -> None:
    """The installed CLI's own ``--continue`` resolution
    (``_resolve_session_by_name_or_id``, ``hermes_cli/main.py:1753-
    1791``) calls ``SessionDB.get_session`` -- exact ``id`` only --
    never ``SessionDB.resolve_session_id`` (the separate exact-or-
    unique-prefix resolver used elsewhere, e.g. ``sessions_cmd.py``).
    A single session whose ``id`` merely STARTS WITH the requested
    name must therefore resolve to nothing (no id match, and no title
    match either), never infer identity from a prefix the real launch
    never uses."""

    home = tmp_path / "hermes-home"
    _write_hermes_sessions_table(
        home, [("sess_1725660000_abcdef", "unrelated title", "2026-09-07")]
    )

    acknowledger = runtime_module._hermes_session_acknowledger(home)

    assert asyncio.run(acknowledger("sess_172566")) is None


def test_hermes_session_acknowledger_refuses_an_ambiguous_id_prefix(
    tmp_path: Path,
) -> None:
    """Two ids sharing a prefix, neither equal to nor titled as the
    requested name: no exact ``id`` match, no title match -- ``None``,
    exactly like the installed ``--continue`` resolver (which never
    consults a prefix-matching step at all)."""

    home = tmp_path / "hermes-home"
    _write_hermes_sessions_table(
        home,
        [
            ("sess_1725660000_aaaa", "title one", "2026-09-07"),
            ("sess_1725660000_bbbb", "title two", "2026-09-06"),
        ],
    )

    acknowledger = runtime_module._hermes_session_acknowledger(home)

    assert asyncio.run(acknowledger("sess_1725660000_")) is None


def test_hermes_session_acknowledger_confirms_an_exact_title(
    tmp_path: Path,
) -> None:
    """Mirrors ``SessionDB.get_session_by_title``: a title-only session
    (the id is unrelated, timestamp-style) is acknowledged with ITS
    id, not the typed title."""

    home = tmp_path / "hermes-home"
    _write_hermes_sessions_table(
        home, [("1725660000123", "orchestrator", "2026-09-07")]
    )

    acknowledger = runtime_module._hermes_session_acknowledger(home)

    assert asyncio.run(acknowledger("orchestrator")) == "1725660000123"
    assert asyncio.run(acknowledger("no-such-title")) is None


def test_hermes_session_acknowledger_prefers_the_latest_numbered_variant(
    tmp_path: Path,
) -> None:
    """Mirrors ``SessionDB.resolve_session_by_title``: when a
    historical ``"<name> #2"`` continuation exists, its id -- the
    latest by ``started_at`` -- wins over the original exact-title
    session, exactly like the installed resolver."""

    home = tmp_path / "hermes-home"
    _write_hermes_sessions_table(
        home,
        [
            ("1725660000000", "orchestrator", "2026-09-01"),
            ("1725660000222", "orchestrator #2", "2026-09-05"),
        ],
    )

    acknowledger = runtime_module._hermes_session_acknowledger(home)

    assert asyncio.run(acknowledger("orchestrator")) == "1725660000222"


def test_hermes_session_acknowledger_fails_closed_with_no_durable_store(
    tmp_path: Path,
) -> None:
    """No ``state.db`` at all under the Hermes home -- no
    acknowledgement, fail closed."""

    acknowledger = runtime_module._hermes_session_acknowledger(
        tmp_path / "no-such-hermes-home"
    )

    assert asyncio.run(acknowledger("orchestrator")) is None


def test_hermes_session_acknowledger_refuses_a_malformed_name(
    tmp_path: Path,
) -> None:
    """A name failing the bounded grammar (empty, over 200 characters,
    or containing characters outside ``[A-Za-z0-9._:@+-]``) is refused
    before any filesystem access is attempted -- the acknowledger is
    bound to a Hermes home that does not exist on disk at all."""

    acknowledger = runtime_module._hermes_session_acknowledger(
        tmp_path / "no-such-hermes-home"
    )

    assert asyncio.run(acknowledger("")) is None
    assert asyncio.run(acknowledger("a" * 201)) is None
    assert asyncio.run(acknowledger("bad name!")) is None


def test_hermes_session_acknowledger_follows_the_compression_chain_to_the_live_tip(
    tmp_path: Path,
) -> None:
    """Mirrors ``SessionDB.get_compression_tip`` (``hermes_state.py:
    9726-9784``): resolving a historical parent's TITLE must not stop
    at that parent -- it must walk parent -> child continuation ->
    grandchild live tip and return the GRANDCHILD id. This is the exact
    defect the prior revision of this acknowledger had (rejected
    packet ac87d11d, operator comment 530335e5)."""

    home = tmp_path / "hermes-home"
    _write_hermes_sessions_table_full(
        home,
        [
            (
                "root-1",
                "orchestrator",
                "2026-09-01",
                None,
                "compression",
                "2026-09-01",
                None,
                None,
                None,
            ),
            (
                "mid-1",
                "unrelated child title",
                "2026-09-03",
                "root-1",
                "compression",
                "2026-09-03",
                None,
                None,
                None,
            ),
            (
                "tip-1",
                "unrelated grandchild title",
                "2026-09-05",
                "mid-1",
                None,
                None,
                None,
                None,
                None,
            ),
        ],
    )

    acknowledger = runtime_module._hermes_session_acknowledger(home)

    assert asyncio.run(acknowledger("orchestrator")) == "tip-1"


def test_hermes_session_acknowledger_prefers_a_continuation_over_a_stale_sibling(
    tmp_path: Path,
) -> None:
    """Mirrors the tier ``CASE`` in ``hermes_state.py:9763-9768``: a
    child still continuing the compression chain
    (``end_reason='compression'``) wins over a closed, stale sibling
    (e.g. ``ws_orphan_reap``) regardless of ``started_at`` ordering; and
    separately, a live child (``ended_at IS NULL``) also beats a closed
    stale sibling -- exactly the "stale websocket sibling" race the
    installed docstring (``hermes_state.py:9730-9738``) describes."""

    home = tmp_path / "hermes-home"
    _write_hermes_sessions_table_full(
        home,
        [
            # Group A: a continuing child must beat a closed, stale
            # sibling with a LATER started_at.
            (
                "parent-a",
                "title-a",
                "2026-09-01",
                None,
                "compression",
                "2026-09-01",
                None,
                None,
                None,
            ),
            (
                "child-a-continuing",
                "a-continuing",
                "2026-09-02",
                "parent-a",
                "compression",
                "2026-09-02",
                None,
                None,
                None,
            ),
            (
                "child-a-stale",
                "a-stale",
                "2026-09-03",
                "parent-a",
                "ws_orphan_reap",
                "2026-09-03",
                None,
                None,
                None,
            ),
            # Group B: a live child (ended_at IS NULL) must beat a
            # closed, stale sibling with a LATER started_at.
            (
                "parent-b",
                "title-b",
                "2026-09-01",
                None,
                "compression",
                "2026-09-01",
                None,
                None,
                None,
            ),
            (
                "child-b-live",
                "b-live",
                "2026-09-02",
                "parent-b",
                None,
                None,
                None,
                None,
                None,
            ),
            (
                "child-b-stale",
                "b-stale",
                "2026-09-03",
                "parent-b",
                "ws_orphan_reap",
                "2026-09-03",
                None,
                None,
                None,
            ),
        ],
    )

    acknowledger = runtime_module._hermes_session_acknowledger(home)

    assert asyncio.run(acknowledger("title-a")) == "child-a-continuing"
    assert asyncio.run(acknowledger("title-b")) == "child-b-live"


def test_hermes_session_acknowledger_breaks_a_same_tier_tie_by_recent_activity(
    tmp_path: Path,
) -> None:
    """Mirrors the WITHIN-tier recency tie-break
    (``_sql_session_last_active("child") DESC``,
    ``hermes_state.py:9769``, built by
    ``hermes_state_common.py:279-301``): two same-tier live children
    (both ``ended_at IS NULL``, identical ``started_at``) are
    disambiguated by "freshest of ``last_activity_at`` and
    ``MAX(messages.timestamp)``", NOT by ``started_at``/``id`` alone.
    Group D: the child with the later ``last_activity_at`` wins, with
    no ``messages`` rows for either. Group E: both children have a
    ``NULL`` ``last_activity_at`` (isolating the ``messages`` path),
    and the child with the later ``MAX(messages.timestamp)`` wins."""

    home = tmp_path / "hermes-home"
    _write_hermes_sessions_table_full(
        home,
        [
            (
                "parent-d",
                "title-d",
                "2026-09-01",
                None,
                "compression",
                "2026-09-01",
                None,
                None,
                None,
            ),
            (
                "child-d1",
                "d1",
                "2026-09-02",
                "parent-d",
                None,
                None,
                None,
                None,
                "2026-09-05T12:00:00",
            ),
            (
                "child-d2",
                "d2",
                "2026-09-02",
                "parent-d",
                None,
                None,
                None,
                None,
                "2026-09-05T08:00:00",
            ),
            (
                "parent-e",
                "title-e",
                "2026-09-01",
                None,
                "compression",
                "2026-09-01",
                None,
                None,
                None,
            ),
            (
                "child-e1",
                "e1",
                "2026-09-02",
                "parent-e",
                None,
                None,
                None,
                None,
                None,
            ),
            (
                "child-e2",
                "e2",
                "2026-09-02",
                "parent-e",
                None,
                None,
                None,
                None,
                None,
            ),
        ],
        messages=[
            ("child-e1", "2026-09-05T12:00:00"),
            ("child-e2", "2026-09-05T08:00:00"),
        ],
    )

    acknowledger = runtime_module._hermes_session_acknowledger(home)

    assert asyncio.run(acknowledger("title-d")) == "child-d1"
    assert asyncio.run(acknowledger("title-e")) == "child-e1"


def test_hermes_session_acknowledger_ignores_branch_delegate_and_tool_children(
    tmp_path: Path,
) -> None:
    """Mirrors the exclusion predicates in ``hermes_state.py:9760-
    9762``: a child carrying ``$._branched_from`` or
    ``$._delegate_from`` in ``model_config``, or with ``source =
    'tool'``, is never followed -- with every candidate child excluded,
    the walk finds no row and returns the PARENT's own id (``row is
    None`` -> ``return current``, ``hermes_state.py:9777-9778``)."""

    home = tmp_path / "hermes-home"
    _write_hermes_sessions_table_full(
        home,
        [
            (
                "parent-c",
                "title-c",
                "2026-09-01",
                None,
                "compression",
                "2026-09-01",
                None,
                None,
                None,
            ),
            (
                "child-c-branched",
                "branched",
                "2026-09-02",
                "parent-c",
                None,
                None,
                '{"_branched_from": "parent-c"}',
                None,
                None,
            ),
            (
                "child-c-delegate",
                "delegate",
                "2026-09-03",
                "parent-c",
                None,
                None,
                '{"_delegate_from": "parent-c"}',
                None,
                None,
            ),
            (
                "child-c-tool",
                "tool-child",
                "2026-09-04",
                "parent-c",
                None,
                None,
                None,
                "tool",
                None,
            ),
        ],
    )

    acknowledger = runtime_module._hermes_session_acknowledger(home)

    assert asyncio.run(acknowledger("title-c")) == "parent-c"


def test_hermes_session_acknowledger_fails_closed_on_a_lineage_cycle(
    tmp_path: Path,
) -> None:
    """A parent -> child -> parent cycle (each end_reason='compression',
    each the other's ``parent_session_id``) must be refused entirely --
    ``None``, no receipt -- rather than mirror the installed method's
    own ``return current`` on cycle detection (``hermes_state.py:9780-
    9781``); see :func:`runtime_module._hermes_compression_tip` for why
    this acknowledger is deliberately stricter."""

    home = tmp_path / "hermes-home"
    _write_hermes_sessions_table_full(
        home,
        [
            (
                "a",
                "cyclic",
                "2026-09-01",
                "b",
                "compression",
                None,
                None,
                None,
                None,
            ),
            (
                "b",
                "b-title",
                "2026-09-02",
                "a",
                "compression",
                None,
                None,
                None,
                None,
            ),
        ],
    )

    acknowledger = runtime_module._hermes_session_acknowledger(home)

    assert asyncio.run(acknowledger("cyclic")) is None


def test_hermes_session_acknowledger_resolves_to_itself_with_no_continuation(
    tmp_path: Path,
) -> None:
    """A session that is not itself a compression parent (no children,
    ``end_reason`` unrelated to ``'compression'``) resolves to ITSELF --
    mirrors ``get_compression_tip(resolved_id) or resolved_id`` when the
    walk's very first query finds no row."""

    home = tmp_path / "hermes-home"
    _write_hermes_sessions_table_full(
        home,
        [
            (
                "solo-1",
                "orchestrator",
                "2026-09-01",
                None,
                None,
                None,
                None,
                None,
                None,
            ),
        ],
    )

    acknowledger = runtime_module._hermes_session_acknowledger(home)

    assert asyncio.run(acknowledger("orchestrator")) == "solo-1"


def test_orchestrator_lifecycle_records_a_receipt_from_a_real_hermes_home(
    tmp_path: Path,
) -> None:
    """INFRA-215 Slice A (operator corrections 6cb8f6e0, 5cb13819;
    correction packet ac87d11d's successor, operator comment
    530335e5): production-shaped composition.
    ``OrchestratorWorkspaceLifecycle`` is constructed with the exact
    ``provider_sessions=``, ``software_revision=``, ``cohort=``, and
    ``session_acknowledger=`` keyword wiring ``open_runtime``
    (runtime.py) and the ``orchestrator-workspace`` CLI smoke both
    compose it with -- but the acknowledger here is the REAL
    ``_hermes_session_acknowledger``, bound to a tmp Hermes home whose
    OWN durable ``state.db`` ``sessions`` table (the installed agent's
    real resolver order, then its real compression-tip walk) carries a
    HISTORICAL compressed parent titled with the launched session name
    (``"orch"``, ``self._session_name``) and a live continuation tip.
    ``ensure()`` must record exactly one durable
    ``provider_session.acknowledged`` receipt carrying the TIP id --
    never the historical compressed parent, and never the launched
    seat name itself -- proving the acknowledger really resumes at the
    provider-observed live session rather than a dead compressed
    root."""

    from tests.test_orchestrator_workspace import FakeWorkspacePort, _package

    database = Database.open(tmp_path / "state.db")
    try:
        bindings = CmuxSurfaceBindings(
            database=database, events=EventStore(database)
        )
        provider_sessions = ProviderSessionReceipts(
            database, EventStore(database)
        )

        hermes_home = tmp_path / "hermes-home"
        _write_hermes_sessions_table_full(
            hermes_home,
            [
                (
                    "orch-parent",
                    "orch",
                    "2026-09-01",
                    None,
                    "compression",
                    "2026-09-01",
                    None,
                    None,
                    None,
                ),
                (
                    "orch-tip",
                    "orch continuation",
                    "2026-09-07",
                    "orch-parent",
                    None,
                    None,
                    None,
                    None,
                    None,
                ),
            ],
        )

        acknowledger = runtime_module._hermes_session_acknowledger(hermes_home)
        port = FakeWorkspacePort()
        owner = OrchestratorWorkspaceLifecycle(
            port=port,
            bindings=bindings,
            repo_root=Path("/repo/orchestrator"),
            state_dir=Path("/state/orchestrator"),
            name="orch",
            title="Orchestrator",
            lineage=port,
            package=_package(model="gpt-5.6-sol"),
            provider_sessions=provider_sessions,
            software_revision="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
            cohort=lambda: None,
            session_acknowledger=acknowledger,
        )

        state = asyncio.run(owner.ensure())

        assert state.outcome == "created"
        [receipt] = provider_sessions.for_seat("orch", state.generation)
        assert receipt.session_ref == "orch-tip"
        assert receipt.runtime == "hermes"
        assert receipt.transport == "hermes_chat"
    finally:
        database.close()


def test_orchestrator_lifecycle_records_no_receipt_with_no_matching_session(
    tmp_path: Path,
) -> None:
    """Mirror of the above -- no-ack truthfulness: the SAME real
    ``_hermes_session_acknowledger``, bound to a Hermes home with no
    durable session store at all, must record NO receipt even though
    the workspace itself is still built."""

    from tests.test_orchestrator_workspace import FakeWorkspacePort, _package

    database = Database.open(tmp_path / "state.db")
    try:
        bindings = CmuxSurfaceBindings(
            database=database, events=EventStore(database)
        )
        provider_sessions = ProviderSessionReceipts(
            database, EventStore(database)
        )

        # Deliberately never created: no durable ``state.db`` at all
        # under this home.
        hermes_home = tmp_path / "hermes-home"

        acknowledger = runtime_module._hermes_session_acknowledger(hermes_home)
        port = FakeWorkspacePort()
        owner = OrchestratorWorkspaceLifecycle(
            port=port,
            bindings=bindings,
            repo_root=Path("/repo/orchestrator"),
            state_dir=Path("/state/orchestrator"),
            name="orch",
            title="Orchestrator",
            lineage=port,
            package=_package(model="gpt-5.6-sol"),
            provider_sessions=provider_sessions,
            software_revision="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
            cohort=lambda: None,
            session_acknowledger=acknowledger,
        )

        state = asyncio.run(owner.ensure())

        assert state.outcome == "created"
        assert provider_sessions.for_seat("orch", state.generation) == []
    finally:
        database.close()


def test_daemon_composition_reconciles_topology_error_into_a_durable_receipt(
    tmp_path: Path,
) -> None:
    """INFRA-254 (Merger correction 45eff5e6): production composition
    (``open_runtime``) must pass ``settings.topology_error`` into
    ``TopologyAttention.reconcile`` at daemon startup -- proven
    end-to-end through the real durable ``control_operations`` table a
    live cell's own session receives the receipt on, exactly the way a
    real invalid ``config/roles.yaml`` deploy would."""

    repo_root, state_dir = active_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)
    seed_live_fable_cell(state_dir)
    invalid_settings = settings.model_copy(
        update={"topology_error": "unknown project 'ghost-project'"}
    )

    runtime = open_runtime(
        invalid_settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        assert runtime.topology_attention is not None
        rows = runtime.database.execute(
            "SELECT session_id, result_json, state FROM control_operations "
            "WHERE kind = 'config.topology_invalid'"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["session_id"] == "11111111-1111-1111-1111-111111111111"
        assert rows[0]["state"] == "published"
        result = json.loads(rows[0]["result_json"])
        assert result["diagnostics"] == "unknown project 'ghost-project'"
        assert result["fallback"] == "legacy_defaults"
    finally:
        runtime.close()

    # A subsequent daemon start on a valid topology settles the
    # receipt -- the same restart-durable convergence a real operator
    # fixing config/roles.yaml would observe.
    healed_runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        rows = healed_runtime.database.execute(
            "SELECT state FROM control_operations "
            "WHERE kind = 'config.topology_invalid'"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["state"] == "superseded"
    finally:
        healed_runtime.close()


# --------------------------------------------------------------------------
# INFRA-298 slice B2: read-only managed-artifact inventory.
# --------------------------------------------------------------------------


def _make_runtime_dir(
    runtimes_dir: Path, sha: str, *, write_marker: bool = True
) -> Path:
    target = runtimes_dir / sha
    target.mkdir(parents=True)
    if write_marker:
        (target / "RUNTIME_SHA").write_text(sha + "\n", encoding="ascii")
    return target


def _write_active_pointer(runtimes_dir: Path, target: Path) -> None:
    (runtimes_dir / "ACTIVE").write_text(str(target) + "\n", encoding="utf-8")


def _seed_runtime_activation(
    database: Database,
    *,
    generation: int,
    git_sha: str,
    checkout_root: Path,
    state: str,
    stamp: str = "2026-09-16T00:00:00+00:00",
    reason: str | None = None,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO runtime_activations("
            "activation_id, schema_version, generation, binary_path, "
            "checkout_root, git_sha, database_schema, state, reason, "
            "activated_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                f"activation-{generation}",
                1,
                generation,
                str(checkout_root / ".venv" / "bin" / "hermes-orchestrator"),
                str(checkout_root),
                git_sha,
                database.schema_version(),
                state,
                reason,
                stamp,
                stamp,
            ),
        )


def _seed_runtime_activation_raw_checkout_root(
    database: Database,
    *,
    generation: int,
    git_sha: str,
    checkout_root_raw: str,
    state: str,
    stamp: str = "2026-09-16T00:00:00+00:00",
) -> None:
    """Like :func:`_seed_runtime_activation`, but writes ``checkout_root``
    as the EXACT raw string given -- never routed through ``Path``,
    which would silently strip a trailing separator or collapse a dot
    segment before it ever reached the database (Merger correction
    10d9a51d, P3 test)."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO runtime_activations("
            "activation_id, schema_version, generation, binary_path, "
            "checkout_root, git_sha, database_schema, state, reason, "
            "activated_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                f"activation-{generation}",
                1,
                generation,
                checkout_root_raw + "/.venv/bin/hermes-orchestrator",
                checkout_root_raw,
                git_sha,
                database.schema_version(),
                state,
                None,
                stamp,
                stamp,
            ),
        )


def _seed_process_lease(
    database: Database,
    *,
    lease_id: str,
    cwd: str,
    pid: int,
    create_time: float,
    project_key: str = "demo",
    state: str = "active",
    stamp: str = "2026-09-16T00:00:00+00:00",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO process_leases("
            "lease_id, worker_id, project_key, kind, pid, pgid, executable, "
            "cwd, create_time, state, acquired_at, updated_at) "
            "VALUES (?, ?, ?, 'lead', ?, ?, 'python', ?, ?, ?, ?, ?)",
            (
                lease_id,
                None,
                project_key,
                pid,
                pid,
                cwd,
                create_time,
                state,
                stamp,
                stamp,
            ),
        )


def _seed_trust_anchor(
    database: Database,
    *,
    anchor_id: str,
    canonical_entry_path: str,
    state: str = "active",
    stamp: str = "2026-09-16T00:00:00+00:00",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO channel_trust_anchors("
            "anchor_id, cell_id, profile_alias, canonical_entry_path, "
            "entry_owner_uid, entry_sha256, dist_tree_sha256, manifest_name, "
            "manifest_version, channel_entry, build_mtime, "
            "launch_argv_template_json, workspace_uuid, surface_uuid, "
            "session_id, state, created_at) "
            "VALUES (?, 'cell-1', 'max-a', ?, 0, 'sha', 'sha', 'hermes-control', "
            "'1.0.0', 'main.js', ?, '[]', 'ws-1', 'surf-1', 'sess-1', ?, ?)",
            (anchor_id, canonical_entry_path, stamp, state, stamp),
        )


def _state_dir_snapshot(state_dir: Path) -> list[tuple[str, float, int]]:
    """A cheap tree fingerprint: (relative path, mtime, size) for every
    entry, used to prove a read-only call changed nothing on disk."""

    snapshot: list[tuple[str, float, int]] = []
    for entry in sorted(state_dir.rglob("*")):
        try:
            stat = entry.lstat()
        except OSError:
            continue
        snapshot.append(
            (str(entry.relative_to(state_dir)), stat.st_mtime, stat.st_size)
        )
    return snapshot


def _database_row_counts(database: Database) -> dict[str, int]:
    tables = [
        str(row["name"])
        for row in database.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    ]
    return {
        table: int(
            database.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
        )
        for table in tables
    }


def _full_database_snapshot(database: Database) -> dict[str, list[dict[str, object]]]:
    """Every row of every table, in full -- not just a count (Merger
    correction a910f81c: a replay proof must show no row was added,
    removed, OR CHANGED, which a row count alone cannot prove)."""

    tables = [
        str(row["name"])
        for row in database.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    ]
    return {
        table: [
            dict(row)
            for row in database.execute(f"SELECT * FROM {table} ORDER BY rowid")
        ]
        for table in tables
    }


def _full_tree_snapshot(
    root: Path,
) -> dict[str, tuple[str, float, int, bytes | str | None]]:
    """A recursive fingerprint of every entry under ``root`` -- relative
    path -> (entry kind, mtime, size, content) -- used to prove a
    read-only call changes NOTHING on disk, not even a byte inside an
    existing file (Merger correction a910f81c: a size/mtime-only
    fingerprint cannot prove file CONTENT was never rewritten in place
    at the same size). ``content`` is the file's own bytes for a
    regular file, the raw (never-followed) symlink target string for a
    symlink, and ``None`` for a directory. Every stat is ``lstat`` --
    never following a symlink -- so this never itself touches anything
    a symlink points to.

    SQLite's own ``-wal``/``-shm``/``-journal`` auxiliary files are
    EXCLUDED: a read-only connection's WAL bookkeeping can legitimately
    touch those bytes as an implementation detail of taking a read
    snapshot, which is not a mutation this test cares about proving --
    the durable DATA is separately, exactly proven row-for-row by
    :func:`_full_database_snapshot`.
    """

    skip_suffixes = ("-wal", "-shm", "-journal")
    snapshot: dict[str, tuple[str, float, int, bytes | str | None]] = {}
    if not root.exists() and not root.is_symlink():
        return snapshot
    for entry in sorted(root.rglob("*")):
        if entry.name.endswith(skip_suffixes):
            continue
        try:
            info = entry.lstat()
        except OSError:
            continue
        key = str(entry.relative_to(root))
        if entry.is_symlink():
            kind = "symlink"
            content: bytes | str | None = os.readlink(entry)
        elif stat.S_ISDIR(info.st_mode):
            kind = "dir"
            content = None
        else:
            kind = "file"
            try:
                content = entry.read_bytes()
            except OSError:
                content = None
        snapshot[key] = (kind, info.st_mtime, info.st_size, content)
    return snapshot


# -- RuntimeKeepDecision: pure, no filesystem or database access ---------


def _observation(
    *,
    artifact_class: str = "runtime",
    path: str = "/state/runtimes/deadbeef",
    runtime_sha: str | None = "a" * 40,
    active: bool | None = False,
    rollback_candidate: bool | None = False,
    referenced_by: tuple[str, ...] = (),
    live_process: bool | None = None,
    size_bytes: int | None = None,
    exists: bool = True,
) -> RuntimeArtifactObservation:
    return RuntimeArtifactObservation(
        artifact_class=artifact_class,
        path=path,
        runtime_sha=runtime_sha,
        active=active,
        rollback_candidate=rollback_candidate,
        referenced_by=referenced_by,
        live_process=live_process,
        size_bytes=size_bytes,
        exists=exists,
        observed_at="2026-09-16T00:00:00+00:00",
    )


def test_runtime_keep_set_decision_active_runtime_keeps() -> None:
    decision = runtime_keep_set_decision(
        _observation(active=True, referenced_by=("active_pointer",))
    )
    assert decision.keep is True
    assert "active_runtime" in decision.reasons


def test_runtime_keep_set_decision_rollback_candidate_keeps() -> None:
    decision = runtime_keep_set_decision(
        _observation(
            active=False,
            rollback_candidate=True,
            referenced_by=("activation_record",),
        )
    )
    assert decision.keep is True
    assert "rollback_candidate" in decision.reasons


def test_runtime_keep_set_decision_referenced_runtime_keeps() -> None:
    decision = runtime_keep_set_decision(
        _observation(referenced_by=("trust_anchor",))
    )
    assert decision.keep is True
    assert "referenced" in decision.reasons


def test_runtime_keep_set_decision_live_process_keeps() -> None:
    decision = runtime_keep_set_decision(_observation(live_process=True))
    assert decision.keep is True
    assert "live_process" in decision.reasons


def test_runtime_keep_set_decision_unreferenced_runtime_is_unknown_not_false() -> (
    None
):
    decision = runtime_keep_set_decision(
        _observation(active=False, rollback_candidate=False, referenced_by=())
    )
    assert decision.keep is None
    assert decision.reasons == ("unknown_reference",)


def test_runtime_keep_set_decision_unreadable_pointer_is_unknown() -> None:
    decision = runtime_keep_set_decision(
        _observation(active=None, rollback_candidate=None)
    )
    assert decision.keep is None
    assert decision.reasons == ("pointer_unreadable",)


def test_runtime_keep_set_decision_scratch_always_keeps() -> None:
    decision = runtime_keep_set_decision(
        _observation(
            artifact_class="scratch",
            active=None,
            rollback_candidate=None,
            exists=True,
        )
    )
    assert decision.keep is True
    assert decision.reasons == ("scratch_class",)

    # Even a scratch observation reported as not existing still always
    # keeps in this slice -- no scratch retention policy is authorized.
    still_scratch = runtime_keep_set_decision(
        _observation(artifact_class="scratch", exists=False)
    )
    assert still_scratch.keep is True
    assert still_scratch.reasons == ("scratch_class",)


def test_runtime_keep_set_decision_missing_runtime_path_does_not_keep() -> None:
    decision = runtime_keep_set_decision(_observation(exists=False))
    assert decision.keep is False
    assert decision.reasons == ("missing_path",)


def test_runtime_keep_set_decision_is_pure() -> None:
    fixed_now = lambda: datetime(2026, 9, 16, tzinfo=UTC)  # noqa: E731
    observation = _observation(active=True, referenced_by=("active_pointer",))
    first = runtime_keep_set_decision(observation, now=fixed_now)
    second = runtime_keep_set_decision(observation, now=fixed_now)
    assert first == second


# -- inventory_runtimes: real state_dir trees and (optionally) a real DB -


def test_inventory_runtimes_active_runtime_keeps_via_pointer(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    runtimes_dir = state_dir / "runtimes"
    active_sha = "a" * 40
    active_target = _make_runtime_dir(runtimes_dir, active_sha)
    _write_active_pointer(runtimes_dir, active_target)

    observations = inventory_runtimes(state_dir)
    runtime_observations = [
        observation
        for observation in observations
        if observation.artifact_class == "runtime"
    ]
    assert len(runtime_observations) == 1
    observation = runtime_observations[0]
    assert observation.path == str(active_target)
    assert observation.runtime_sha == active_sha
    assert observation.active is True
    assert "active_pointer" in observation.referenced_by
    decision = runtime_keep_set_decision(observation)
    assert decision.keep is True
    assert "active_runtime" in decision.reasons


# These inventory fixtures explicitly provision synthetic deployed databases.
def test_inventory_runtimes_rollback_candidate_via_activation_ledger(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    runtimes_dir = state_dir / "runtimes"
    prior_sha = "b" * 40
    active_sha = "c" * 40
    prior_target = _make_runtime_dir(runtimes_dir, prior_sha)
    active_target = _make_runtime_dir(runtimes_dir, active_sha)
    _write_active_pointer(runtimes_dir, active_target)

    database = Database.open(state_dir / "state.db", migrate_live=True)
    try:
        _seed_runtime_activation(
            database,
            generation=1,
            git_sha=prior_sha,
            checkout_root=prior_target,
            state="superseded",
        )
        _seed_runtime_activation(
            database,
            generation=2,
            git_sha=active_sha,
            checkout_root=active_target,
            state="active",
        )

        observations = {
            observation.path: observation
            for observation in inventory_runtimes(state_dir, database)
        }
    finally:
        database.close()

    prior_observation = observations[str(prior_target)]
    assert prior_observation.rollback_candidate is True
    assert "activation_record" in prior_observation.referenced_by
    decision = runtime_keep_set_decision(prior_observation)
    assert decision.keep is True
    assert "rollback_candidate" in decision.reasons

    active_observation = observations[str(active_target)]
    assert active_observation.active is True
    assert active_observation.rollback_candidate is False


def test_inventory_runtimes_unreferenced_runtime_is_unknown_not_false(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    runtimes_dir = state_dir / "runtimes"
    active_sha = "d" * 40
    orphan_sha = "e" * 40
    active_target = _make_runtime_dir(runtimes_dir, active_sha)
    orphan_target = _make_runtime_dir(runtimes_dir, orphan_sha)
    _write_active_pointer(runtimes_dir, active_target)

    database = Database.open(state_dir / "state.db", migrate_live=True)
    try:
        _seed_runtime_activation(
            database,
            generation=1,
            git_sha=active_sha,
            checkout_root=active_target,
            state="active",
        )
        observations = {
            observation.path: observation
            for observation in inventory_runtimes(state_dir, database)
        }
    finally:
        database.close()

    orphan_observation = observations[str(orphan_target)]
    assert orphan_observation.active is False
    assert orphan_observation.rollback_candidate is False
    assert orphan_observation.referenced_by == ()
    decision = runtime_keep_set_decision(orphan_observation)
    assert decision.keep is None
    assert decision.reasons == ("unknown_reference",)


def test_inventory_runtimes_missing_active_pointer_marks_every_runtime_unknown(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    runtimes_dir = state_dir / "runtimes"
    _make_runtime_dir(runtimes_dir, "f" * 40)
    _make_runtime_dir(runtimes_dir, "0" * 40)
    # Deliberately no ACTIVE pointer file written.

    observations = [
        observation
        for observation in inventory_runtimes(state_dir)
        if observation.artifact_class == "runtime"
    ]
    assert len(observations) == 2
    for observation in observations:
        assert observation.active is None
        decision = runtime_keep_set_decision(observation)
        assert decision.keep is None
        assert decision.reasons == ("pointer_unreadable",)


def test_inventory_runtimes_scratch_directories_always_keep(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True)
    (state_dir / "manifests").mkdir()
    (state_dir / "freezes").mkdir()
    (state_dir / "packages").mkdir()
    (state_dir / "an_unrecognized_scratch_dir").mkdir()

    observations = {
        observation.path: observation
        for observation in inventory_runtimes(state_dir)
        if observation.artifact_class == "scratch"
    }
    assert set(observations) == {
        str(state_dir / "manifests"),
        str(state_dir / "freezes"),
        str(state_dir / "packages"),
        str(state_dir / "an_unrecognized_scratch_dir"),
    }
    for observation in observations.values():
        decision = runtime_keep_set_decision(observation)
        assert decision.keep is True
        assert decision.reasons == ("scratch_class",)


def test_inventory_runtimes_symlink_escaping_state_dir_is_unknown(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    runtimes_dir = state_dir / "runtimes"
    runtimes_dir.mkdir(parents=True)
    outside = tmp_path / "outside-state-dir"
    outside.mkdir()
    (outside / "RUNTIME_SHA").write_text("a" * 40, encoding="ascii")
    escaping = runtimes_dir / ("1" * 40)
    escaping.symlink_to(outside, target_is_directory=True)

    observations = [
        observation
        for observation in inventory_runtimes(state_dir)
        if observation.artifact_class == "runtime"
    ]
    assert len(observations) == 1
    observation = observations[0]
    assert observation.path == str(escaping)
    assert observation.runtime_sha is None
    assert observation.size_bytes is None
    decision = runtime_keep_set_decision(observation)
    assert decision.keep is None


def test_inventory_runtimes_measure_size_is_opt_in(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    runtimes_dir = state_dir / "runtimes"
    target = _make_runtime_dir(runtimes_dir, "2" * 40)
    payload = target / "payload.bin"
    payload.write_bytes(b"x" * 4096)

    without_size = next(
        observation
        for observation in inventory_runtimes(state_dir)
        if observation.artifact_class == "runtime"
    )
    assert without_size.size_bytes is None

    with_size = next(
        observation
        for observation in inventory_runtimes(state_dir, measure_size=True)
        if observation.artifact_class == "runtime"
    )
    assert with_size.size_bytes is not None
    assert with_size.size_bytes >= 4096


def test_inventory_runtimes_daemon_process_and_trust_anchor_references(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    runtimes_dir = state_dir / "runtimes"
    sha = "3" * 40
    target = _make_runtime_dir(runtimes_dir, sha)
    _write_active_pointer(runtimes_dir, target)

    self_process = psutil.Process(os.getpid())
    database = Database.open(state_dir / "state.db", migrate_live=True)
    try:
        _seed_process_lease(
            database,
            lease_id="lease-1",
            cwd=str(target),
            pid=os.getpid(),
            create_time=self_process.create_time(),
        )
        entry_path = str(
            target / "channels" / "hermes-control" / "dist" / "src" / "main.js"
        )
        _seed_trust_anchor(
            database, anchor_id="anchor-1", canonical_entry_path=entry_path
        )
        observations = [
            observation
            for observation in inventory_runtimes(state_dir, database)
            if observation.artifact_class == "runtime"
        ]
    finally:
        database.close()

    assert len(observations) == 1
    observation = observations[0]
    assert observation.live_process is True
    assert "daemon_process" in observation.referenced_by
    assert "trust_anchor" in observation.referenced_by
    decision = runtime_keep_set_decision(observation)
    assert decision.keep is True
    assert "live_process" in decision.reasons


def test_inventory_runtimes_writes_nothing(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    runtimes_dir = state_dir / "runtimes"
    active_sha = "4" * 40
    active_target = _make_runtime_dir(runtimes_dir, active_sha)
    _write_active_pointer(runtimes_dir, active_target)
    (state_dir / "manifests").mkdir()

    database = Database.open(state_dir / "state.db", migrate_live=True)
    try:
        _seed_runtime_activation(
            database,
            generation=1,
            git_sha=active_sha,
            checkout_root=active_target,
            state="active",
        )
        before_tree = _state_dir_snapshot(state_dir)
        before_rows = _database_row_counts(database)

        inventory_runtimes(state_dir, database, measure_size=True)

        after_tree = _state_dir_snapshot(state_dir)
        after_rows = _database_row_counts(database)
    finally:
        database.close()

    assert after_tree == before_tree
    assert after_rows == before_rows


# -- inventory_runtimes: P1 (ledger authority) -----------------------------


def test_inventory_runtimes_interrupted_publish_protects_both_sides(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    runtimes_dir = state_dir / "runtimes"
    sha_a = "a" * 40
    sha_b = "b" * 40
    target_a = _make_runtime_dir(runtimes_dir, sha_a)
    target_b = _make_runtime_dir(runtimes_dir, sha_b)
    # The ledger has already committed B active, but the pointer still
    # names A -- the documented interrupted-publish state.
    _write_active_pointer(runtimes_dir, target_a)

    database = Database.open(state_dir / "state.db", migrate_live=True)
    try:
        _seed_runtime_activation(
            database,
            generation=1,
            git_sha=sha_a,
            checkout_root=target_a,
            state="superseded",
        )
        _seed_runtime_activation(
            database,
            generation=2,
            git_sha=sha_b,
            checkout_root=target_b,
            state="active",
        )

        observations = {
            observation.path: observation
            for observation in inventory_runtimes(state_dir, database)
        }

        obs_a = observations[str(target_a)]
        obs_b = observations[str(target_b)]

        # B is authoritative active per the ledger; the stale pointer
        # target (A) is never reported active.
        assert obs_b.active is True
        assert obs_a.active is False
        assert "interrupted_pointer" in obs_a.referenced_by
        assert "interrupted_pointer" in obs_b.referenced_by
        assert runtime_keep_set_decision(obs_a).keep is True
        assert runtime_keep_set_decision(obs_b).keep is True

        # Repair the pointer (the operator/daemon self-healing it) and
        # replay: the interrupted-pointer signal clears and nothing
        # durable changed across either read.
        before_rows = _database_row_counts(database)
        _write_active_pointer(runtimes_dir, target_b)
        replay = {
            observation.path: observation
            for observation in inventory_runtimes(state_dir, database)
        }
        after_rows = _database_row_counts(database)
    finally:
        database.close()

    assert replay[str(target_b)].active is True
    assert "interrupted_pointer" not in replay[str(target_b)].referenced_by
    assert "interrupted_pointer" not in replay[str(target_a)].referenced_by
    assert after_rows == before_rows


def test_inventory_runtimes_only_current_and_immediate_rollback_are_referenced(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    runtimes_dir = state_dir / "runtimes"
    sha_oldest = "1" * 40
    sha_rollback = "2" * 40
    sha_active = "3" * 40
    sha_failed = "4" * 40
    target_oldest = _make_runtime_dir(runtimes_dir, sha_oldest)
    target_rollback = _make_runtime_dir(runtimes_dir, sha_rollback)
    target_active = _make_runtime_dir(runtimes_dir, sha_active)
    target_failed = _make_runtime_dir(runtimes_dir, sha_failed)
    _write_active_pointer(runtimes_dir, target_active)

    database = Database.open(state_dir / "state.db", migrate_live=True)
    try:
        _seed_runtime_activation(
            database,
            generation=1,
            git_sha=sha_oldest,
            checkout_root=target_oldest,
            state="superseded",
        )
        _seed_runtime_activation(
            database,
            generation=2,
            git_sha=sha_rollback,
            checkout_root=target_rollback,
            state="superseded",
        )
        _seed_runtime_activation(
            database,
            generation=3,
            git_sha=sha_failed,
            checkout_root=target_failed,
            state="failed",
        )
        _seed_runtime_activation(
            database,
            generation=4,
            git_sha=sha_active,
            checkout_root=target_active,
            state="active",
        )

        observations = {
            observation.path: observation
            for observation in inventory_runtimes(state_dir, database)
        }
    finally:
        database.close()

    assert observations[str(target_active)].active is True

    rollback_obs = observations[str(target_rollback)]
    assert rollback_obs.rollback_candidate is True
    assert "activation_record" in rollback_obs.referenced_by
    assert runtime_keep_set_decision(rollback_obs).keep is True

    oldest_obs = observations[str(target_oldest)]
    assert oldest_obs.active is False
    assert oldest_obs.rollback_candidate is False
    assert oldest_obs.referenced_by == ()
    assert runtime_keep_set_decision(oldest_obs).keep is None

    failed_obs = observations[str(target_failed)]
    assert failed_obs.active is False
    assert failed_obs.rollback_candidate is False
    assert failed_obs.referenced_by == ()
    assert runtime_keep_set_decision(failed_obs).keep is None


def test_inventory_runtimes_only_live_process_lease_counts_as_reference(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    runtimes_dir = state_dir / "runtimes"
    sha = "5" * 40
    target = _make_runtime_dir(runtimes_dir, sha)
    _write_active_pointer(runtimes_dir, target)

    self_process = psutil.Process(os.getpid())
    database = Database.open(state_dir / "state.db", migrate_live=True)
    try:
        _seed_process_lease(
            database,
            lease_id="lease-stopped",
            cwd=str(target),
            pid=os.getpid(),
            create_time=self_process.create_time(),
            state="stopped",
        )
        _seed_process_lease(
            database,
            lease_id="lease-expired",
            cwd=str(target),
            pid=os.getpid(),
            create_time=self_process.create_time(),
            state="expired",
        )
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO role_package_snapshots("
                "content_hash, package_id, role, canonical_json, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    "hash-1",
                    "package-1",
                    "orchestrator",
                    f'{{"runtime": "{target}"}}',
                    "2026-09-16T00:00:00+00:00",
                ),
            )

        terminal_only = next(
            observation
            for observation in inventory_runtimes(state_dir, database)
            if observation.artifact_class == "runtime"
        )
        assert terminal_only.live_process is None
        assert "daemon_process" not in terminal_only.referenced_by
        assert not any(
            "launch" in reference for reference in terminal_only.referenced_by
        )

        _seed_process_lease(
            database,
            lease_id="lease-live",
            cwd=str(target),
            pid=os.getpid(),
            create_time=self_process.create_time(),
            state="active",
        )
        with_live_lease = next(
            observation
            for observation in inventory_runtimes(state_dir, database)
            if observation.artifact_class == "runtime"
        )
    finally:
        database.close()

    assert with_live_lease.live_process is True
    assert "daemon_process" in with_live_lease.referenced_by


def test_inventory_runtimes_reads_one_ledger_snapshot_despite_concurrent_commit(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    runtimes_dir = state_dir / "runtimes"
    sha_1 = "6" * 40
    sha_2 = "7" * 40
    target_1 = _make_runtime_dir(runtimes_dir, sha_1)
    target_2 = _make_runtime_dir(runtimes_dir, sha_2)
    _write_active_pointer(runtimes_dir, target_1)

    db_path = state_dir / "state.db"
    database = Database.open(db_path, migrate_live=True)
    try:
        _seed_runtime_activation(
            database,
            generation=1,
            git_sha=sha_1,
            checkout_root=target_1,
            state="active",
        )

        original_execute = database.execute
        ledger_reads: list[str] = []

        def racing_execute(
            sql: str, parameters: tuple = ()
        ) -> sqlite3.Cursor:
            cursor = original_execute(sql, parameters)
            if "FROM runtime_activations" in sql and not ledger_reads:
                ledger_reads.append(sql)
                # A second connection commits a whole new activation
                # generation immediately after this snapshot was already
                # pinned by ``Database.read_snapshot``.
                racer = sqlite3.connect(str(db_path))
                try:
                    racer.execute("PRAGMA busy_timeout = 5000")
                    racer.execute(
                        "UPDATE runtime_activations SET state = 'superseded' "
                        "WHERE state = 'active'"
                    )
                    racer.execute(
                        "INSERT INTO runtime_activations("
                        "activation_id, schema_version, generation, "
                        "binary_path, checkout_root, git_sha, "
                        "database_schema, state, reason, activated_at, "
                        "updated_at) VALUES "
                        "('activation-2', 1, 2, ?, ?, ?, ?, 'active', NULL, "
                        "?, ?)",
                        (
                            str(target_2 / ".venv" / "bin" / "hermes-orchestrator"),
                            str(target_2),
                            sha_2,
                            database.schema_version(),
                            "2026-09-16T00:00:01+00:00",
                            "2026-09-16T00:00:01+00:00",
                        ),
                    )
                    racer.commit()
                finally:
                    racer.close()
            return cursor

        database.execute = racing_execute  # type: ignore[method-assign]
        try:
            observations = {
                observation.path: observation
                for observation in inventory_runtimes(state_dir, database)
            }
        finally:
            database.execute = original_execute  # type: ignore[method-assign]
    finally:
        database.close()

    # The ledger was read exactly once for this call -- one durable cut.
    assert len(ledger_reads) == 1
    assert observations[str(target_1)].active is True
    assert observations[str(target_2)].active is False
    # The on-disk pointer (still target_1) matches the pre-race snapshot's
    # active identity, so no interrupted-publication signal fires --
    # the pointer boundary stayed conservative, not re-derived mid-read.
    assert "interrupted_pointer" not in observations[str(target_1)].referenced_by


# -- inventory_runtimes: P2 (enumeration and identity fencing) ------------


def test_inventory_runtimes_missing_active_and_rollback_paths_are_visible(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    runtimes_dir = state_dir / "runtimes"
    runtimes_dir.mkdir(parents=True)
    sha_active = "8" * 40
    sha_rollback = "9" * 40
    missing_active = runtimes_dir / sha_active
    missing_rollback = runtimes_dir / sha_rollback
    # Neither checkout_root directory exists on disk at all.
    _write_active_pointer(runtimes_dir, missing_active)

    database = Database.open(state_dir / "state.db", migrate_live=True)
    try:
        _seed_runtime_activation(
            database,
            generation=1,
            git_sha=sha_rollback,
            checkout_root=missing_rollback,
            state="superseded",
        )
        _seed_runtime_activation(
            database,
            generation=2,
            git_sha=sha_active,
            checkout_root=missing_active,
            state="active",
        )

        observations = {
            observation.path: observation
            for observation in inventory_runtimes(state_dir, database)
            if observation.artifact_class == "runtime"
        }
    finally:
        database.close()

    active_obs = observations[str(missing_active)]
    assert active_obs.exists is False
    assert active_obs.runtime_sha == sha_active
    assert active_obs.active is True
    assert "activation_record" in active_obs.referenced_by
    # Nothing on disk to keep, however durable the ledger's claim is.
    assert runtime_keep_set_decision(active_obs).keep is False

    rollback_obs = observations[str(missing_rollback)]
    assert rollback_obs.exists is False
    assert rollback_obs.runtime_sha == sha_rollback
    assert rollback_obs.rollback_candidate is True


def test_inventory_runtimes_staging_residue_is_visible_not_skipped(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    runtimes_dir = state_dir / "runtimes"
    runtimes_dir.mkdir(parents=True)
    sha = "c" * 40
    (runtimes_dir / f".{sha}.tmp-4242").mkdir()

    observations = [
        observation
        for observation in inventory_runtimes(state_dir)
        if observation.artifact_class == "runtime"
    ]
    assert len(observations) == 1
    observation = observations[0]
    assert observation.path == str(runtimes_dir / f".{sha}.tmp-4242")
    assert observation.runtime_sha is None
    decision = runtime_keep_set_decision(observation)
    assert decision.keep is None
    assert decision.reasons == ("staging_residue",)


def test_inventory_runtimes_tar_staging_residue_is_visible_not_skipped(
    tmp_path: Path,
) -> None:
    # materialize_artifact (activation.py) leaves a ``.{sha}.tar-{pid}``
    # archive FILE (not a directory) behind on a hard crash before its
    # ``finally: archive.unlink(missing_ok=True)`` can run.
    state_dir = tmp_path / "state"
    runtimes_dir = state_dir / "runtimes"
    runtimes_dir.mkdir(parents=True)
    sha = "c" * 40
    (runtimes_dir / f".{sha}.tar-4242").write_bytes(b"partial-tar-bytes")

    observations = [
        observation
        for observation in inventory_runtimes(state_dir)
        if observation.artifact_class == "runtime"
    ]
    assert len(observations) == 1
    observation = observations[0]
    assert observation.path == str(runtimes_dir / f".{sha}.tar-4242")
    assert observation.runtime_sha is None
    decision = runtime_keep_set_decision(observation)
    assert decision.keep is None
    assert decision.reasons == ("staging_residue",)


def test_inventory_runtimes_dangling_runtime_symlink_is_visible_not_followed(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    runtimes_dir = state_dir / "runtimes"
    runtimes_dir.mkdir(parents=True)
    dangling = runtimes_dir / ("d" * 40)
    dangling.symlink_to(tmp_path / "does-not-exist")

    observations = [
        observation
        for observation in inventory_runtimes(state_dir)
        if observation.artifact_class == "runtime"
    ]
    assert len(observations) == 1
    observation = observations[0]
    assert observation.path == str(dangling)
    assert observation.exists is True
    assert observation.size_bytes is None
    decision = runtime_keep_set_decision(observation)
    assert decision.keep is None
    assert decision.reasons == ("symlink",)


def test_inventory_runtimes_dangling_scratch_symlink_is_visible(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True)
    dangling = state_dir / "manifests"
    dangling.symlink_to(tmp_path / "does-not-exist-either")

    observations = [
        observation
        for observation in inventory_runtimes(state_dir)
        if observation.artifact_class == "scratch"
    ]
    assert len(observations) == 1
    observation = observations[0]
    assert observation.path == str(dangling)
    decision = runtime_keep_set_decision(observation)
    assert decision.keep is True
    assert decision.reasons == ("scratch_class",)


def test_inventory_runtimes_symlinked_runtimes_root_is_refused(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True)
    outside = tmp_path / "outside-runtimes"
    outside.mkdir()
    (outside / ("e" * 40)).mkdir()
    runtimes_dir = state_dir / "runtimes"
    runtimes_dir.symlink_to(outside, target_is_directory=True)
    (state_dir / "manifests").mkdir()

    observations = inventory_runtimes(state_dir)

    runtime_obs = [o for o in observations if o.artifact_class == "runtime"]
    assert len(runtime_obs) == 1
    assert runtime_obs[0].path == str(runtimes_dir)
    decision = runtime_keep_set_decision(runtime_obs[0])
    assert decision.keep is None
    assert decision.reasons == ("symlink_root",)

    # The outside directory's own sha-named child is never enumerated.
    assert not any(
        ("e" * 40) in o.path for o in observations if o is not runtime_obs[0]
    )

    # Scratch is unaffected by the compromised runtimes root.
    scratch_obs = [o for o in observations if o.artifact_class == "scratch"]
    assert {o.path for o in scratch_obs} == {str(state_dir / "manifests")}


def test_inventory_runtimes_symlinked_state_dir_refuses_everything(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside-state"
    outside.mkdir()
    (outside / "runtimes").mkdir()
    (outside / "manifests").mkdir()
    state_dir = tmp_path / "state"
    state_dir.symlink_to(outside, target_is_directory=True)

    observations = inventory_runtimes(state_dir)

    assert len(observations) == 1
    assert observations[0].path == str(state_dir)
    decision = runtime_keep_set_decision(observations[0])
    assert decision.keep is None
    assert decision.reasons == ("symlink_root",)


def test_inventory_runtimes_symlinked_runtimes_root_still_preserves_ledger_identity(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True)
    outside = tmp_path / "outside-runtimes"
    outside.mkdir()
    runtimes_dir = state_dir / "runtimes"
    sha_active = "a" * 40
    sha_rollback = "b" * 40
    active_path = runtimes_dir / sha_active
    rollback_path = runtimes_dir / sha_rollback
    runtimes_dir.symlink_to(outside, target_is_directory=True)

    database = Database.open(state_dir / "state.db", migrate_live=True)
    try:
        _seed_runtime_activation(
            database,
            generation=1,
            git_sha=sha_rollback,
            checkout_root=rollback_path,
            state="superseded",
        )
        _seed_runtime_activation(
            database,
            generation=2,
            git_sha=sha_active,
            checkout_root=active_path,
            state="active",
        )

        observations = inventory_runtimes(state_dir, database)
    finally:
        database.close()

    runtime_obs = {o.path: o for o in observations if o.artifact_class == "runtime"}

    # The symlink_root refusal itself is still reported.
    root_obs = runtime_obs[str(runtimes_dir)]
    assert runtime_keep_set_decision(root_obs).reasons == ("symlink_root",)

    # The ledger's active and rollback identities are NOT omitted just
    # because the root they nominally live under is fenced off: both
    # are reported by exact path and sha, existence unknown (never
    # lstat'd through the fenced symlink), keep unknown.
    active_obs = runtime_obs[str(active_path)]
    assert active_obs.runtime_sha == sha_active
    assert active_obs.active is True
    assert active_obs.exists is None
    active_decision = runtime_keep_set_decision(active_obs)
    assert active_decision.keep is None
    assert "symlink_root" in active_decision.reasons
    assert "active_runtime" in active_decision.reasons

    rollback_obs = runtime_obs[str(rollback_path)]
    assert rollback_obs.runtime_sha == sha_rollback
    assert rollback_obs.rollback_candidate is True
    assert rollback_obs.exists is None
    rollback_decision = runtime_keep_set_decision(rollback_obs)
    assert rollback_decision.keep is None
    assert "symlink_root" in rollback_decision.reasons
    assert "rollback_candidate" in rollback_decision.reasons


def test_inventory_runtimes_symlinked_state_dir_still_preserves_ledger_identity(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside-state"
    (outside / "runtimes").mkdir(parents=True)
    state_dir = tmp_path / "state"
    state_dir.symlink_to(outside, target_is_directory=True)

    # The Database connection is opened directly against the real
    # (non-symlinked) db path -- reading it never touches state_dir's
    # own fenced symlink at all.
    sha_active = "1" * 40
    active_path = state_dir / "runtimes" / sha_active
    database = Database.open(outside / "state.db", migrate_live=True)
    try:
        _seed_runtime_activation(
            database,
            generation=1,
            git_sha=sha_active,
            checkout_root=active_path,
            state="active",
        )

        observations = inventory_runtimes(state_dir, database)
    finally:
        database.close()

    by_path = {o.path: o for o in observations}
    assert by_path[str(state_dir)].unknown_reason == "symlink_root"

    active_obs = by_path[str(active_path)]
    assert active_obs.runtime_sha == sha_active
    assert active_obs.active is True
    assert active_obs.exists is None
    decision = runtime_keep_set_decision(active_obs)
    assert decision.keep is None
    assert "symlink_root" in decision.reasons
    assert "active_runtime" in decision.reasons


def test_inventory_runtimes_identity_mismatch_never_asserts_foreign_sha_or_active_false(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    runtimes_dir = state_dir / "runtimes"
    dir_sha = "f" * 40
    marker_sha = "0" * 40  # disagrees with the directory name
    target = _make_runtime_dir(runtimes_dir, dir_sha, write_marker=False)
    (target / "RUNTIME_SHA").write_text(marker_sha + "\n", encoding="ascii")
    _write_active_pointer(runtimes_dir, target)

    observations = [
        observation
        for observation in inventory_runtimes(state_dir)
        if observation.artifact_class == "runtime"
    ]
    assert len(observations) == 1
    observation = observations[0]
    assert observation.runtime_sha is None
    assert observation.active is None
    decision = runtime_keep_set_decision(observation)
    assert decision.keep is None
    assert decision.reasons == ("identity_mismatch",)


def test_inventory_runtimes_active_pointer_outside_root_is_rejected(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    runtimes_dir = state_dir / "runtimes"
    sha = "1" * 40
    target = _make_runtime_dir(runtimes_dir, sha)
    outside_target = tmp_path / "outside-runtimes-root"
    outside_target.mkdir()
    (runtimes_dir / "ACTIVE").write_text(str(outside_target) + "\n", encoding="utf-8")

    observations = [
        observation
        for observation in inventory_runtimes(state_dir)
        if observation.artifact_class == "runtime"
    ]
    assert len(observations) == 1
    observation = observations[0]
    assert observation.path == str(target)
    assert observation.active is None
    decision = runtime_keep_set_decision(observation)
    assert decision.keep is None
    assert decision.reasons == ("pointer_out_of_root",)


def test_inventory_runtimes_replay_across_new_surfaces_writes_nothing(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    runtimes_dir = state_dir / "runtimes"
    sha_active = "2" * 40
    target_active = _make_runtime_dir(runtimes_dir, sha_active)
    _write_active_pointer(runtimes_dir, target_active)
    residue_sha = "3" * 40
    (runtimes_dir / f".{residue_sha}.tmp-99").mkdir()
    (runtimes_dir / ("4" * 40)).symlink_to(tmp_path / "nowhere")
    (state_dir / "manifests").mkdir()

    fixed_now = lambda: datetime(2026, 9, 16, tzinfo=UTC)  # noqa: E731

    database = Database.open(state_dir / "state.db", migrate_live=True)
    try:
        _seed_runtime_activation(
            database,
            generation=1,
            git_sha=sha_active,
            checkout_root=target_active,
            state="active",
        )
        before_tree = _state_dir_snapshot(state_dir)
        before_rows = _database_row_counts(database)

        first = inventory_runtimes(
            state_dir, database, measure_size=True, now=fixed_now
        )
        second = inventory_runtimes(
            state_dir, database, measure_size=True, now=fixed_now
        )

        after_tree = _state_dir_snapshot(state_dir)
        after_rows = _database_row_counts(database)
    finally:
        database.close()

    assert after_tree == before_tree
    assert after_rows == before_rows
    assert first == second


# -- _bounded_tree_size: bounded, non-following, fail-closed walker -------


def test_bounded_tree_size_returns_none_past_entry_budget(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    for index in range(6):
        (root / f"empty-{index}").mkdir()

    assert _bounded_tree_size(root, entry_budget=3) is None


def test_bounded_tree_size_never_follows_symlinks(tmp_path: Path) -> None:
    external = tmp_path / "external"
    external.mkdir()
    (external / "big.bin").write_bytes(b"x" * 4096)

    root_link = tmp_path / "root-link"
    root_link.symlink_to(external, target_is_directory=True)
    assert _bounded_tree_size(root_link) is None

    root = tmp_path / "root"
    root.mkdir()
    (root / "real.bin").write_bytes(b"y" * 10)
    (root / "dir-link").symlink_to(external, target_is_directory=True)
    assert _bounded_tree_size(root) == 10

    root2 = tmp_path / "root2"
    root2.mkdir()
    (root2 / "real2.bin").write_bytes(b"z" * 7)
    (root2 / "file-link").symlink_to(external / "big.bin")
    assert _bounded_tree_size(root2) == 7


def test_bounded_tree_size_rejects_a_file_root(tmp_path: Path) -> None:
    file_root = tmp_path / "not-a-dir"
    file_root.write_text("x")
    assert _bounded_tree_size(file_root) is None


def test_bounded_tree_size_fails_closed_on_scandir_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "child").mkdir()

    real_scandir = os.scandir

    def failing_scandir(path: object = ".") -> object:
        if str(path) == str(root / "child"):
            raise OSError("simulated scandir failure")
        return real_scandir(path)

    monkeypatch.setattr(runtime_module.os, "scandir", failing_scandir)
    assert _bounded_tree_size(root) is None


def test_bounded_tree_size_fails_closed_on_permission_denied_child(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    blocked = root / "blocked"
    blocked.mkdir()
    (blocked / "secret.bin").write_bytes(b"s" * 5)
    blocked.chmod(0o000)
    try:
        assert _bounded_tree_size(root) is None
    finally:
        blocked.chmod(0o755)


def test_bounded_tree_size_exact_bytes_and_read_only(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    (root / "a.bin").write_bytes(b"1" * 100)
    (root / "sub" / "b.bin").write_bytes(b"2" * 250)

    before = _state_dir_snapshot(root.parent)
    result = _bounded_tree_size(root)
    after = _state_dir_snapshot(root.parent)

    assert result == 350
    assert after == before


# -- inventory_runtimes: Merger correction 12af188c P1 (ancestor fence, --
# -- ledger path validation) -----------------------------------------------


def test_inventory_runtimes_symlinked_ancestor_of_state_dir_is_fenced(
    tmp_path: Path,
) -> None:
    # /tmp/.../alias -> external, state_dir = alias/state. state_dir's
    # own leaf is an ordinary directory (on the external side); only an
    # ANCESTOR (alias) is a symlink. A leaf-only .is_symlink() check
    # would miss this entirely and traverse straight through.
    external = tmp_path / "external"
    external_sha = "a" * 40
    external_runtime_dir = external / "state" / "runtimes" / external_sha
    external_runtime_dir.mkdir(parents=True)
    (external_runtime_dir / "RUNTIME_SHA").write_text(
        external_sha, encoding="ascii"
    )
    (external_runtime_dir / "payload.bin").write_bytes(b"x" * 4096)
    (external / "state" / "manifests").mkdir()

    alias = tmp_path / "alias"
    alias.symlink_to(external, target_is_directory=True)
    state_dir = alias / "state"

    observations = inventory_runtimes(state_dir, measure_size=True)

    assert len(observations) == 1
    observation = observations[0]
    assert observation.path == str(state_dir)
    decision = runtime_keep_set_decision(observation)
    assert decision.keep is None
    assert decision.reasons == ("symlink_root",)
    # Nothing on the external target was read, enumerated, or sized.
    assert observation.size_bytes is None
    assert observation.runtime_sha is None


def test_inventory_runtimes_ledger_active_path_outside_root_is_ambiguous_not_missing(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    runtimes_dir = state_dir / "runtimes"
    runtimes_dir.mkdir(parents=True)

    outside_active = tmp_path / "outside-active-checkout"
    outside_active.mkdir()
    (outside_active / "marker.txt").write_text("do-not-read-me", encoding="utf-8")

    database = Database.open(state_dir / "state.db", migrate_live=True)
    try:
        _seed_runtime_activation(
            database,
            generation=1,
            git_sha="c" * 40,
            checkout_root=outside_active,
            state="active",
        )

        observations = {
            observation.path: observation
            for observation in inventory_runtimes(
                state_dir, database, measure_size=True
            )
            if observation.artifact_class == "runtime"
        }
    finally:
        database.close()

    observation = observations[str(outside_active)]
    assert observation.exists is None
    assert observation.active is None
    assert observation.rollback_candidate is None
    assert observation.runtime_sha is None
    # An "existing directory outside runtimes/" is never lstat'd, read,
    # or sized to find that out -- the lexical out-of-root proof alone
    # decides, before any filesystem access to the claimed path.
    assert observation.size_bytes is None
    decision = runtime_keep_set_decision(observation)
    assert decision.keep is None
    assert decision.reasons == ("ledger_path_out_of_root",)


def test_inventory_runtimes_ledger_rollback_path_outside_root_absent_is_ambiguous(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    runtimes_dir = state_dir / "runtimes"
    sha_active = "d" * 40
    active_target = _make_runtime_dir(runtimes_dir, sha_active)
    _write_active_pointer(runtimes_dir, active_target)

    # This checkout_root does not exist anywhere on disk at all.
    outside_rollback = tmp_path / "outside-rollback-checkout-does-not-exist"

    database = Database.open(state_dir / "state.db", migrate_live=True)
    try:
        _seed_runtime_activation(
            database,
            generation=1,
            git_sha="e" * 40,
            checkout_root=outside_rollback,
            state="superseded",
        )
        _seed_runtime_activation(
            database,
            generation=2,
            git_sha=sha_active,
            checkout_root=active_target,
            state="active",
        )

        observations = {
            observation.path: observation
            for observation in inventory_runtimes(state_dir, database)
            if observation.artifact_class == "runtime"
        }
    finally:
        database.close()

    # The legitimate in-root active row is entirely unaffected by the
    # bogus out-of-root rollback row.
    active_obs = observations[str(active_target)]
    assert active_obs.active is True
    assert "interrupted_pointer" not in active_obs.referenced_by

    rollback_obs = observations[str(outside_rollback)]
    assert rollback_obs.exists is None
    assert rollback_obs.rollback_candidate is None
    assert rollback_obs.runtime_sha is None
    decision = runtime_keep_set_decision(rollback_obs)
    assert decision.keep is None
    assert decision.reasons == ("ledger_path_out_of_root",)


def test_inventory_runtimes_replay_with_fenced_ancestor_and_out_of_root_writes_nothing(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    runtimes_dir = state_dir / "runtimes"
    sha_active = "f" * 40
    active_target = _make_runtime_dir(runtimes_dir, sha_active)
    _write_active_pointer(runtimes_dir, active_target)
    outside_rollback = tmp_path / "outside-rollback-replay"
    outside_rollback.mkdir()
    (outside_rollback / "untouched.txt").write_text("x", encoding="utf-8")

    fixed_now = lambda: datetime(2026, 9, 17, tzinfo=UTC)  # noqa: E731

    database = Database.open(state_dir / "state.db", migrate_live=True)
    try:
        _seed_runtime_activation(
            database,
            generation=1,
            git_sha="0" * 40,
            checkout_root=outside_rollback,
            state="superseded",
        )
        _seed_runtime_activation(
            database,
            generation=2,
            git_sha=sha_active,
            checkout_root=active_target,
            state="active",
        )
        before_tree = _state_dir_snapshot(state_dir)
        before_rows = _database_row_counts(database)
        before_outside = _state_dir_snapshot(tmp_path)

        first = inventory_runtimes(
            state_dir, database, measure_size=True, now=fixed_now
        )
        second = inventory_runtimes(
            state_dir, database, measure_size=True, now=fixed_now
        )

        after_tree = _state_dir_snapshot(state_dir)
        after_rows = _database_row_counts(database)
        after_outside = _state_dir_snapshot(tmp_path)
    finally:
        database.close()

    assert after_tree == before_tree
    assert after_rows == before_rows
    assert after_outside == before_outside
    assert first == second


# -- inventory_runtimes: Merger correction 10d9a51d (P1/P2/P3 follow-up) --


def test_inventory_runtimes_symlinked_ancestor_never_touches_leaf_or_external_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Merger correction 10d9a51d, P1 (instrumentation completed in
    a910f81c): a symlinked ancestor must stop
    ``_lstat_entry_and_ancestors`` IMMEDIATELY -- the leaf (``state_dir``
    itself) and everything beneath it on the external side (runtimes,
    scratch, a runtime's own ``RUNTIME_SHA`` marker) are NEVER touched
    by ANY read primitive this module uses -- ``os.lstat``, ``os.stat``,
    ``os.scandir``, or ``Path.read_text`` -- and existence is reported
    unknown, never ``True``. Reproduces the live incident cited in the
    packet: ``state_dir=/.../alias/state`` with ``alias -> external``
    asserted ``exists=True`` for the external leaf after the ancestor
    symlink had already been found."""

    external = tmp_path / "external"
    external_sha = "a" * 40
    external_runtime_dir = external / "state" / "runtimes" / external_sha
    external_runtime_dir.mkdir(parents=True)
    (external_runtime_dir / "RUNTIME_SHA").write_text(
        external_sha, encoding="ascii"
    )
    (external_runtime_dir / "payload.bin").write_bytes(b"x" * 4096)
    (external / "state" / "manifests").mkdir()

    alias = tmp_path / "alias"
    alias.symlink_to(external, target_is_directory=True)
    state_dir = alias / "state"

    real_lstat = os.lstat
    real_stat = os.stat
    real_scandir = os.scandir
    real_read_text = Path.read_text
    touched: list[str] = []

    def _recording_lstat(path: object, *args: object, **kwargs: object) -> object:
        touched.append(os.fspath(path))
        return real_lstat(path, *args, **kwargs)

    def _recording_stat(path: object, *args: object, **kwargs: object) -> object:
        touched.append(os.fspath(path))
        return real_stat(path, *args, **kwargs)

    def _recording_scandir(path: object = ".") -> object:
        touched.append(os.fspath(path))
        return real_scandir(path)

    def _recording_read_text(self: Path, *args: object, **kwargs: object) -> str:
        touched.append(os.fspath(self))
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(runtime_module.os, "lstat", _recording_lstat)
    monkeypatch.setattr(runtime_module.os, "stat", _recording_stat)
    monkeypatch.setattr(runtime_module.os, "scandir", _recording_scandir)
    monkeypatch.setattr(Path, "read_text", _recording_read_text)

    observations = inventory_runtimes(state_dir, measure_size=True)

    assert len(observations) == 1
    observation = observations[0]
    assert observation.path == str(state_dir)
    assert observation.exists is None
    decision = runtime_keep_set_decision(observation)
    assert decision.keep is None
    assert decision.reasons == ("symlink_root",)
    assert observation.size_bytes is None
    assert observation.runtime_sha is None

    normalized_state_dir = os.path.normpath(str(state_dir))
    normalized_alias = os.path.normpath(str(alias))
    # The leaf itself, and anything beneath the symlinked ancestor
    # (including the external runtime/scratch targets and the
    # RUNTIME_SHA marker's own content), was NEVER touched by any read
    # primitive -- lstat, stat, scandir, or read_text -- after the
    # ancestor symlink boundary.
    assert normalized_state_dir not in touched
    for recorded in touched:
        assert not recorded.startswith(normalized_alias + os.sep), recorded
    # The ancestor symlink itself WAS (correctly) inspected -- via lstat
    # only, never stat/scandir/read_text (which would follow or open it).
    assert normalized_alias in touched


def test_inventory_runtimes_fenced_root_out_of_root_ledger_paths_never_touched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Merger correction 10d9a51d, P2 (replay proof completed in
    a910f81c): the FENCED-root branch must apply the SAME lexical
    ``_validate_ledger_paths`` proof the ordinary branch does. An
    EXISTING and an ABSENT active/rollback ``checkout_root`` outside
    the lexical ``runtimes_dir`` root are each reported EXACTLY ONCE as
    ``'ledger_path_out_of_root'`` with ``exists=None``/``keep=None``,
    and neither is ever ``lstat``'d or ``stat``'d -- replay across two
    calls is proven read-only by snapshotting the ENTIRE filesystem
    tree under ``tmp_path`` (kind/mtime/size/content, never following a
    symlink) and every durable database row, before the first call and
    after the second, not merely by comparing the two returned observed
    tuples. Reproduces the live incident: a symlinked ``state_dir``
    with an active ``checkout_root`` at an EXISTING outside directory
    previously returned ``exists=True, active=True, referenced_by=
    ('activation_record',)`` for that outside target."""

    outside = tmp_path / "outside-state"
    (outside / "runtimes").mkdir(parents=True)
    state_dir = tmp_path / "state"
    state_dir.symlink_to(outside, target_is_directory=True)

    existing_active = tmp_path / "existing-active-outside"
    existing_active.mkdir()
    (existing_active / "do-not-read.txt").write_text("x", encoding="utf-8")
    absent_rollback = tmp_path / "absent-rollback-outside-does-not-exist"

    real_lstat = os.lstat
    real_stat = os.stat
    touched: list[str] = []

    def _recording_lstat(path: object, *args: object, **kwargs: object) -> object:
        touched.append(os.fspath(path))
        return real_lstat(path, *args, **kwargs)

    def _recording_stat(path: object, *args: object, **kwargs: object) -> object:
        touched.append(os.fspath(path))
        return real_stat(path, *args, **kwargs)

    database = Database.open(outside / "state.db", migrate_live=True)
    try:
        _seed_runtime_activation(
            database,
            generation=1,
            git_sha="c" * 40,
            checkout_root=absent_rollback,
            state="superseded",
        )
        _seed_runtime_activation(
            database,
            generation=2,
            git_sha="d" * 40,
            checkout_root=existing_active,
            state="active",
        )

        # Snapshots and their own lstat calls run UNPATCHED -- only the
        # two ``inventory_runtimes`` calls between them are instrumented,
        # so ``touched`` reflects exactly (and only) what the production
        # code itself accessed.
        before_tree = _full_tree_snapshot(tmp_path)
        before_db = _full_database_snapshot(database)

        monkeypatch.setattr(runtime_module.os, "lstat", _recording_lstat)
        monkeypatch.setattr(runtime_module.os, "stat", _recording_stat)

        fixed_now = lambda: datetime(2026, 9, 17, tzinfo=UTC)  # noqa: E731
        first = inventory_runtimes(state_dir, database, now=fixed_now)
        second = inventory_runtimes(state_dir, database, now=fixed_now)

        monkeypatch.undo()
        after_tree = _full_tree_snapshot(tmp_path)
        after_db = _full_database_snapshot(database)
    finally:
        database.close()

    assert after_tree == before_tree
    assert after_db == before_db

    for observations in (first, second):
        runtime_obs = [o for o in observations if o.artifact_class == "runtime"]
        matching_active = [
            o for o in runtime_obs if o.path == str(existing_active)
        ]
        matching_rollback = [
            o for o in runtime_obs if o.path == str(absent_rollback)
        ]
        assert len(matching_active) == 1
        assert len(matching_rollback) == 1

        active_obs = matching_active[0]
        assert active_obs.exists is None
        assert active_obs.active is None
        assert active_obs.rollback_candidate is None
        assert active_obs.runtime_sha is None
        active_decision = runtime_keep_set_decision(active_obs)
        assert active_decision.keep is None
        assert active_decision.reasons == ("ledger_path_out_of_root",)

        rollback_obs = matching_rollback[0]
        assert rollback_obs.exists is None
        assert rollback_obs.rollback_candidate is None
        rollback_decision = runtime_keep_set_decision(rollback_obs)
        assert rollback_decision.keep is None
        assert rollback_decision.reasons == ("ledger_path_out_of_root",)

    assert first == second

    normalized_existing = os.path.normpath(str(existing_active))
    normalized_absent = os.path.normpath(str(absent_rollback))
    assert normalized_existing not in touched
    assert normalized_absent not in touched
    # The EXISTING outside directory's own content was never read either.
    assert not any("do-not-read" in path for path in touched)

    collision = tmp_path / "outside-collision" / ("e" * 40)
    database = Database.open(outside / "state.db", migrate_live=True)
    try:
        with database.transaction() as connection:
            path = collision
            rows = ((f"{path.parent}/./{path.name}", 1), (str(path) + "/", 2))
            connection.executemany(
                "UPDATE runtime_activations SET checkout_root = ? WHERE generation = ?",
                rows,
            )
        collision_observations = inventory_runtimes(state_dir, database)
    finally:
        database.close()
    collision_path = str(collision)
    matching_collision = [o for o in collision_observations if o.path == collision_path]
    assert len(matching_collision) == 1
    assert matching_collision[0].unknown_reason == "ledger_path_out_of_root"
    assert matching_collision[0].exists is None


def test_inventory_runtimes_ledger_trailing_separator_is_one_canonical_observation(
    tmp_path: Path,
) -> None:
    """Merger correction 10d9a51d, P3: a ledger ``checkout_root``
    recorded with a trailing separator or a dot segment that resolves
    LEXICALLY to a valid in-root SHA directory must be carried
    downstream in its CANONICAL form -- one observation per artifact,
    not two. The old bug validated the normalized value but returned
    the raw spelling, so the scanned entry (clean path) and
    :func:`_missing_durable_observations`'s raw, trailing-slash path
    disagreed, producing a spurious SECOND, contradictory observation
    (``active=False``/``'interrupted_pointer'`` on the real scan,
    wrongly ``active=True`` on the phantom "missing" row) for the same
    artifact."""

    state_dir = tmp_path / "state"
    runtimes_dir = state_dir / "runtimes"
    sha_active = "1" * 40
    sha_rollback = "2" * 40
    active_target = _make_runtime_dir(runtimes_dir, sha_active)
    rollback_target = _make_runtime_dir(runtimes_dir, sha_rollback)
    _write_active_pointer(runtimes_dir, active_target)

    # Recorded with a trailing separator and a redundant dot segment --
    # both collapse, LEXICALLY, to the exact real SHA directory. Never
    # routed through ``Path`` (see ``_seed_runtime_activation_raw_
    # checkout_root``), which would silently normalize them away before
    # ever reaching the database.
    raw_active_checkout_root = str(active_target) + "/"
    raw_rollback_checkout_root = (
        f"{rollback_target.parent}/./{rollback_target.name}"
    )
    assert os.path.normpath(raw_active_checkout_root) == str(active_target)
    assert os.path.normpath(raw_rollback_checkout_root) == str(rollback_target)

    database = Database.open(state_dir / "state.db", migrate_live=True)
    try:
        _seed_runtime_activation_raw_checkout_root(
            database,
            generation=1,
            git_sha=sha_rollback,
            checkout_root_raw=raw_rollback_checkout_root,
            state="superseded",
        )
        _seed_runtime_activation_raw_checkout_root(
            database,
            generation=2,
            git_sha=sha_active,
            checkout_root_raw=raw_active_checkout_root,
            state="active",
        )

        observations = [
            o
            for o in inventory_runtimes(state_dir, database)
            if o.artifact_class == "runtime"
        ]
    finally:
        database.close()

    by_path: dict[str, list[RuntimeArtifactObservation]] = {}
    for observation in observations:
        by_path.setdefault(observation.path, []).append(observation)

    # Exactly ONE observation for each artifact, under its canonical
    # (no trailing separator, no dot segment) path -- never the raw
    # ledger spelling, and never two rows for the same artifact.
    assert len(by_path.get(str(active_target), ())) == 1
    assert len(by_path.get(str(rollback_target), ())) == 1
    assert raw_active_checkout_root not in by_path
    assert raw_rollback_checkout_root not in by_path

    active_obs = by_path[str(active_target)][0]
    assert active_obs.exists is True
    assert active_obs.active is True
    assert active_obs.rollback_candidate is False
    assert "interrupted_pointer" not in active_obs.referenced_by
    active_decision = runtime_keep_set_decision(active_obs)
    assert active_decision.keep is True

    rollback_obs = by_path[str(rollback_target)][0]
    assert rollback_obs.exists is True
    assert rollback_obs.rollback_candidate is True
    rollback_decision = runtime_keep_set_decision(rollback_obs)
    assert rollback_decision.keep is True


def test_inventory_runtimes_noncanonical_state_dir_spelling_is_one_observation(
    tmp_path: Path,
) -> None:
    """Merger correction a910f81c, bug 1: a VALID but noncanonical
    ``state_dir`` spelling (an embedded ``hop/..`` segment) must still
    produce exactly ONE observation for an existing active runtime --
    never a second, phantom 'missing' observation from the ledger side
    disagreeing with the real scanned entry purely over a spelling
    difference. Reproduces the live incident: the noncanonical scanned
    path was reported ``active=False``, no reference, ``keep=None``
    ('unknown_reference'), while a SEPARATE canonical "missing" row
    from the ledger side was wrongly ``exists=True, active=True,
    keep=True``."""

    real_state_dir = tmp_path / "state"
    runtimes_dir = real_state_dir / "runtimes"
    sha_active = "9" * 40
    active_target = _make_runtime_dir(runtimes_dir, sha_active)
    _write_active_pointer(runtimes_dir, active_target)

    noncanonical_state_dir = tmp_path / "hop" / ".." / "state"
    assert os.path.normpath(str(noncanonical_state_dir)) == str(real_state_dir)
    # tmp_path/"hop" need not even exist -- '..' is a pure LEXICAL
    # collapse, never a filesystem access, and 'hop' is never created.

    database = Database.open(real_state_dir / "state.db", migrate_live=True)
    try:
        _seed_runtime_activation(
            database,
            generation=1,
            git_sha=sha_active,
            checkout_root=active_target,
            state="active",
        )

        observations = [
            o
            for o in inventory_runtimes(noncanonical_state_dir, database)
            if o.artifact_class == "runtime"
        ]
    finally:
        database.close()

    by_path: dict[str, list[RuntimeArtifactObservation]] = {}
    for observation in observations:
        by_path.setdefault(observation.path, []).append(observation)

    assert len(by_path.get(str(active_target), ())) == 1
    active_obs = by_path[str(active_target)][0]
    assert active_obs.exists is True
    assert active_obs.active is True
    assert active_obs.rollback_candidate is False
    assert "activation_record" in active_obs.referenced_by
    assert "active_pointer" in active_obs.referenced_by
    assert active_obs.unknown_reason is None
    decision = runtime_keep_set_decision(active_obs)
    assert decision.keep is True
    assert "active_runtime" in decision.reasons


def test_inventory_runtimes_active_rollback_coalesce_same_canonical_missing_path(
    tmp_path: Path,
) -> None:
    """Merger correction a910f81c, bug 2 (ordinary/missing branch):
    active and rollback recorded with DIFFERENT raw spellings (a
    trailing separator, a dot segment) that normalize to the SAME
    valid in-root SHA path, for an artifact that does not exist on
    disk at all, must be reported as exactly ONE combined observation
    -- never two contradictory ('active-only' / 'rollback-only') rows
    for the identical missing path.

    Combined semantics: a canonical path that is BOTH the active and
    the immediate rollback candidate carries BOTH ``active=True`` AND
    ``rollback_candidate=True`` together on the single observation --
    the same two facts a SCANNED entry would independently compute for
    itself if it existed and happened to equal both ``ledger.
    active_path`` and ``ledger.rollback_path``; neither fact is
    dropped in favor of the other, and ``exists``/``keep`` are decided
    exactly once, from the one merged observation."""

    state_dir = tmp_path / "state"
    runtimes_dir = state_dir / "runtimes"
    runtimes_dir.mkdir(parents=True)
    active_sha = "7" * 40
    rollback_sha = "6" * 40
    canonical_path = runtimes_dir / active_sha  # never created on disk

    raw_active = str(canonical_path) + "/"
    raw_rollback = f"{runtimes_dir}/./{active_sha}"
    assert os.path.normpath(raw_active) == str(canonical_path)
    assert os.path.normpath(raw_rollback) == str(canonical_path)

    database = Database.open(state_dir / "state.db", migrate_live=True)
    try:
        _seed_runtime_activation_raw_checkout_root(
            database,
            generation=1,
            git_sha=rollback_sha,
            checkout_root_raw=raw_rollback,
            state="superseded",
        )
        _seed_runtime_activation_raw_checkout_root(
            database,
            generation=2,
            git_sha=active_sha,
            checkout_root_raw=raw_active,
            state="active",
        )

        observations = [
            o
            for o in inventory_runtimes(state_dir, database)
            if o.artifact_class == "runtime"
        ]
    finally:
        database.close()

    matching = [o for o in observations if o.path == str(canonical_path)]
    assert len(matching) == 1
    observation = matching[0]
    assert observation.exists is False
    assert observation.active is True
    assert observation.rollback_candidate is True
    # The coalescer processes the active row first; rollback identity
    # evidence must not overwrite that authoritative SHA.
    assert observation.runtime_sha == active_sha
    assert observation.referenced_by == ("activation_record",)
    decision = runtime_keep_set_decision(observation)
    assert decision.keep is False
    assert decision.reasons == ("missing_path",)
    observed_paths = {o.path for o in observations}
    assert raw_active not in observed_paths
    assert raw_rollback not in observed_paths


def test_inventory_runtimes_active_rollback_coalesce_same_canonical_fenced_path(
    tmp_path: Path,
) -> None:
    """Merger correction a910f81c, bug 2 (fenced-root branch): the same
    active/rollback canonical collision as the ordinary-branch test
    above, but with the runtimes root fenced off as a symlink --
    :func:`_fenced_ledger_identity_observations` must ALSO coalesce by
    canonical path, reporting one combined ``exists=None`` observation
    carrying both ``active=True`` and ``rollback_candidate=True``, not
    two."""

    outside = tmp_path / "outside-state"
    (outside / "runtimes").mkdir(parents=True)
    state_dir = tmp_path / "state"
    state_dir.symlink_to(outside, target_is_directory=True)
    runtimes_dir = state_dir / "runtimes"
    sha = "8" * 40
    canonical_path = runtimes_dir / sha

    raw_active = str(canonical_path) + "/"
    raw_rollback = f"{runtimes_dir}/./{sha}"
    assert os.path.normpath(raw_active) == str(canonical_path)
    assert os.path.normpath(raw_rollback) == str(canonical_path)

    database = Database.open(outside / "state.db", migrate_live=True)
    try:
        _seed_runtime_activation_raw_checkout_root(
            database,
            generation=1,
            git_sha=sha,
            checkout_root_raw=raw_rollback,
            state="superseded",
        )
        _seed_runtime_activation_raw_checkout_root(
            database,
            generation=2,
            git_sha=sha,
            checkout_root_raw=raw_active,
            state="active",
        )

        observations = [
            o
            for o in inventory_runtimes(state_dir, database)
            if o.artifact_class == "runtime"
        ]
    finally:
        database.close()

    matching = [o for o in observations if o.path == str(canonical_path)]
    assert len(matching) == 1
    observation = matching[0]
    assert observation.exists is None
    assert observation.active is True
    assert observation.rollback_candidate is True
    assert observation.runtime_sha == sha
    assert observation.unknown_reason == "symlink_root"
    assert observation.referenced_by == ("activation_record",)
    decision = runtime_keep_set_decision(observation)
    assert decision.keep is None
    assert decision.reasons == (
        "symlink_root",
        "active_runtime",
        "rollback_candidate",
        "referenced",
    )
    observed_paths = {o.path for o in observations}
    assert raw_active not in observed_paths
    assert raw_rollback not in observed_paths


# -- _bounded_tree_size: Merger correction 12af188c P2 (lazy scandir) -----


def test_bounded_tree_size_iterates_scandir_lazily_within_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    a_real_file = tmp_path / "stat-source.bin"
    a_real_file.write_bytes(b"z" * 3)
    file_stat = a_real_file.stat()

    consumed = {"count": 0}
    total_available = 10_000

    class _FakeEntry:
        def __init__(self, index: int) -> None:
            self.name = f"child-{index}"
            self.path = str(root / self.name)

        def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
            return file_stat

    class _FakeScandirIterator:
        def __enter__(self) -> _FakeScandirIterator:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def __iter__(self) -> _FakeScandirIterator:
            return self

        def __next__(self) -> _FakeEntry:
            if consumed["count"] >= total_available:
                raise StopIteration
            consumed["count"] += 1
            return _FakeEntry(consumed["count"])

    def fake_scandir(path: object = ".") -> _FakeScandirIterator:
        return _FakeScandirIterator()

    monkeypatch.setattr(runtime_module.os, "scandir", fake_scandir)

    entry_budget = 3
    result = _bounded_tree_size(root, entry_budget=entry_budget)

    assert result is None
    # The old ``list(it)`` bug consumed the whole (here, 10,000-entry)
    # listing before ever checking the budget. Lazy iteration must stop
    # at entry_budget + 1, nowhere near the full listing.
    assert consumed["count"] == entry_budget + 1


def test_inventory_runtimes_pointer_trailing_separator_is_the_same_canonical_identity(
    tmp_path: Path,
) -> None:
    """Merger correction 10d9a51d, P3 companion: the plain-text
    ``runtimes/ACTIVE`` pointer is compared against ledger and scanned
    paths by exact string identity, so a pointer recorded with a
    trailing separator (or dot segment) must resolve to the SAME
    canonical spelling -- the genuinely published artifact is ``active``
    once, never ``interrupted_pointer`` for a purely lexical reason."""

    state_dir = tmp_path / "state"
    runtimes_dir = state_dir / "runtimes"
    sha_active = "3" * 40
    active_target = _make_runtime_dir(runtimes_dir, sha_active)
    raw_pointer = f"{active_target.parent}/./{active_target.name}/"
    assert os.path.normpath(raw_pointer) == str(active_target)
    (runtimes_dir / "ACTIVE").write_text(raw_pointer + "\n", encoding="utf-8")

    database = Database.open(state_dir / "state.db", migrate_live=True)
    try:
        _seed_runtime_activation(
            database,
            generation=1,
            git_sha=sha_active,
            checkout_root=active_target,
            state="active",
        )
        observations = [
            o
            for o in inventory_runtimes(state_dir, database)
            if o.artifact_class == "runtime"
        ]
    finally:
        database.close()

    by_path: dict[str, list[RuntimeArtifactObservation]] = {}
    for observation in observations:
        by_path.setdefault(observation.path, []).append(observation)
    assert list(by_path) == [str(active_target)]
    (active_obs,) = by_path[str(active_target)]
    assert active_obs.exists is True
    assert active_obs.active is True
    assert "interrupted_pointer" not in active_obs.referenced_by


# -- INFRA-386 S3: recovery-archive composition wiring --------------------
#
# S1 (worktrees.py) declares WorktreeCustodian(..., recovery_archive:
# RecoveryArchivePort | None) and its own ArchiveReceipt (.path/.digest);
# S1b (worktree_recovery.py) implements RecoveryArchiveWriter against a
# RecoveryLease protocol that needs integration_branch (absent from the
# raw WorktreeLease row) and returns its OWN ArchiveReceipt (.archive_
# path). open_runtime wires the two together per configured project via
# runtime_module._build_recovery_archive / _ProjectScopedRecoveryArchive.


def test_open_runtime_recovery_archive_stays_none_when_unconfigured(
    tmp_path: Path,
) -> None:
    repo_root, state_dir = active_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)

    runtime = open_runtime(settings, enable_live=False)
    try:
        assert runtime.worktree_custodian is not None
        # No project configured worktree_recovery_archive_dir: S1's
        # byte-identical no-archive behavior (a dirty/unretained lease
        # defers truthfully rather than being removed).
        assert runtime.worktree_custodian._recovery_archive is None
    finally:
        runtime.close()


def test_open_runtime_wires_recovery_archive_for_a_configured_project(
    tmp_path: Path,
) -> None:
    repo_root, state_dir = active_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)
    archive_dir = tmp_path / "artifacts" / "demo" / "worktree-recovery"
    configured_project = settings.projects["demo"].model_copy(
        update={"worktree_recovery_archive_dir": archive_dir}
    )
    settings = settings.model_copy(
        update={"projects": {"demo": configured_project}}
    )

    runtime = open_runtime(settings, enable_live=False)
    try:
        assert runtime.worktree_custodian is not None
        port = runtime.worktree_custodian._recovery_archive
        assert isinstance(port, runtime_module._ProjectScopedRecoveryArchive)
    finally:
        runtime.close()


def test_build_recovery_archive_is_none_with_no_project_configured(
    tmp_path: Path,
) -> None:
    from hermes_orchestrator.config import ProjectConfig

    projects = {
        "demo": ProjectConfig(
            linear_team="engineering",
            repo_path=tmp_path,
            integration_branch="main",
            github_repo="owner/demo",
        )
    }

    assert runtime_module._build_recovery_archive(projects, git=object()) is None


def test_project_scoped_recovery_archive_routes_by_project_and_bridges_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The adapter (a) only builds a writer for a project that configured
    ``worktree_recovery_archive_dir`` -- an unconfigured project sharing
    the same custodian raises :class:`RecoveryArchiveNotConfigured`
    rather than silently archiving somewhere unintended -- and (b)
    bridges S1b's ``archive_path``/its own ``RecoveryLease`` (which needs
    ``integration_branch``, absent from the raw lease) to the ``path``/
    ``digest`` shape S1's ``RecoveryArchivePort`` reads."""

    from hermes_orchestrator.config import ProjectConfig

    archive_dir = tmp_path / "archive"
    projects = {
        "demo": ProjectConfig(
            linear_team="engineering",
            repo_path=tmp_path,
            integration_branch="main",
            github_repo="owner/demo",
            worktree_recovery_archive_dir=archive_dir,
        ),
        "other": ProjectConfig(
            linear_team="engineering",
            repo_path=tmp_path,
            integration_branch="trunk",
            github_repo="owner/other",
        ),
    }

    @dataclass
    class FakeReceipt:
        archive_path: str
        digest: str

    @dataclass
    class FakeWriter:
        archive_dir: Path
        git: object
        calls: list = field(default_factory=list)

        def archive(self, lease: object, path: Path, head_sha: str) -> FakeReceipt:
            self.calls.append((lease, path, head_sha))
            assert lease.integration_branch == "main"  # type: ignore[attr-defined]
            return FakeReceipt(
                archive_path=str(self.archive_dir / "lease-1-abc"),
                digest="deadbeef",
            )

    monkeypatch.setattr(runtime_module, "RecoveryArchiveWriter", FakeWriter)

    port = runtime_module._build_recovery_archive(projects, git=object())
    assert port is not None

    @dataclass
    class FakeLease:
        lease_id: str
        project_key: str
        issue_id: str
        branch: str
        remote: str

    configured_lease = FakeLease(
        lease_id="lease-1",
        project_key="demo",
        issue_id="ENG-1",
        branch="feature/x",
        remote="origin",
    )
    receipt = port.archive(configured_lease, Path("/tmp/x"), "a" * 40)
    assert receipt.path == str(archive_dir / "lease-1-abc")
    assert receipt.digest == "deadbeef"

    unconfigured_lease = FakeLease(
        lease_id="lease-2",
        project_key="other",
        issue_id="ENG-2",
        branch="feature/y",
        remote="origin",
    )
    with pytest.raises(runtime_module.RecoveryArchiveNotConfigured):
        port.archive(unconfigured_lease, Path("/tmp/y"), "b" * 40)


def test_runtime_wires_worktree_cleanup_hooks_into_queue_and_packets(
    tmp_path: Path,
) -> None:
    """INFRA-386 F2: ``open_runtime`` sets ``QueueService.worktree_leases``
    and ``SubagentPackets.worktree_leases`` to the runtime's ONE
    ``WorktreeLeases`` (the custodian's), so a completion through the
    composed queue and a child integration through the composed packets
    each enqueue the durable cleanup request. Nothing else is stubbed."""

    from hermes_orchestrator.worktrees import WorktreeLeaseInput

    repo_root, state_dir = active_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)
    runtime = open_runtime(settings, enable_live=False)
    try:
        leases = runtime.worktree_leases
        assert leases is not None
        assert runtime.queue.worktree_leases is leases
        assert runtime.subagent_packets is not None
        assert runtime.subagent_packets.worktree_leases is leases

        issue_lease = leases.register(
            WorktreeLeaseInput(
                project_key="demo",
                issue_id="ENG-7",
                repo_path=str(repo_root),
                path=str(tmp_path / "lanes" / "eng-7"),
                branch="feature/eng-7",
                remote="origin",
            )
        )
        runtime.queue.admit(AdmissionRequest("ENG-7", "demo", 2, "operator", "i-7"))
        runtime.queue.complete(
            "ENG-7", reason="linear_completed", evidence="https://linear.example/ENG-7"
        )
        refreshed = leases.get(issue_lease.lease_id)
        assert refreshed.cleanup_requested_at is not None
        assert refreshed.cleanup_reason == "issue.completed"
        requested = [
            str(row["aggregate_id"])
            for row in runtime.database.execute(
                "SELECT aggregate_id FROM events WHERE event_type = "
                "'worktree.cleanup_requested' ORDER BY sequence"
            ).fetchall()
        ]
        assert requested == [issue_lease.lease_id]

        child_lease = leases.register(
            WorktreeLeaseInput(
                project_key="demo",
                issue_id="ENG-8",
                repo_path=str(repo_root),
                path=str(tmp_path / "lanes" / "eng-8"),
                branch="feature/eng-8",
                remote="origin",
            )
        )
        session_id = "11111111-2222-4333-8444-555555555555"
        stamp = datetime.now(UTC).isoformat()
        with runtime.database.transaction() as connection:
            connection.execute(
                "INSERT INTO project_cells(cell_id, project_key, state, "
                "profile_alias, session_id, created_at, updated_at) "
                "VALUES ('cell-demo', 'demo', 'active', 'max-a', ?, ?, ?)",
                (session_id, stamp, stamp),
            )
        packets = runtime.subagent_packets
        packet = packets.create(
            issue_id="ENG-8",
            project_key="demo",
            cell_id="cell-demo",
            session_id=session_id,
            generation=1,
            model_tier="sonnet",
            effort="medium",
            allowed_files=("src/hermes_orchestrator/foo.py",),
            worktree=child_lease.path,
            red_test="tests/test_foo.py::test_red",
            verification=("uv run pytest tests/test_foo.py -q",),
            invariants="never touch bar.py",
            resource_note="single worker",
        )
        packets.reserve(packet.packet_id, session_id=session_id, tool_use_id="tu-1")
        packets.settle(packet.packet_id, outcome="completed", tool_use_id="tu-1")
        packets.accept(packet.packet_id, evidence={"diff_scope": []})

        child_refreshed = leases.get(child_lease.lease_id)
        assert child_refreshed.cleanup_requested_at is not None
        assert child_refreshed.cleanup_reason == "child_integrated"
        requested = [
            str(row["aggregate_id"])
            for row in runtime.database.execute(
                "SELECT aggregate_id FROM events WHERE event_type = "
                "'worktree.cleanup_requested' ORDER BY sequence"
            ).fetchall()
        ]
        assert requested == [issue_lease.lease_id, child_lease.lease_id]
        # The custodian's queue sees both requests through the same store.
        report = runtime.worktree_custodian.report_remaining(  # type: ignore[union-attr]
            "demo", git_worktrees=()
        )
        assert {row["lease_id"]: row["status"] for row in report} == {
            issue_lease.lease_id: "requested",
            child_lease.lease_id: "requested",
        }
    finally:
        runtime.close()


def test_live_runtime_seats_the_review_lane_in_the_project_folder(
    tmp_path: Path,
) -> None:
    """INFRA-428 slice B. With the project folder configured, the daemon
    the managed relaunch runs inside resolves the review lane to the
    Reviewer's OWN checkout in that folder -- not ``repo_path``, and
    not the Builder's ``lead_cwd``. This is the mapping
    ``cmux_surfaces._lane_cwd`` and ``CmuxLeadSeater.ensure`` derive a
    relaunched Reviewer's cwd from, so it is what moves the managed
    relaunch.

    The SAME mapping object is handed to ``ProjectCellService``, which
    is what lets ``_forbidden_lane_paths`` deny an issue lease on that
    path -- the required companion. Asserting identity, not equality,
    is the point: two comprehensions could drift, one object cannot."""

    repo_root, state_dir = active_repo(tmp_path)
    (repo_root / "config/cmux.yaml").write_text(
        "cli:\n  - /apps/cmux\n", encoding="utf-8"
    )
    # OUTSIDE ``repo_path`` (which is ``tmp_path`` here):
    # ``validate_worktree_root_disjoint_from_repo_path`` refuses a root
    # nested in the primary checkout.
    shared_root = tmp_path.parent / f"{tmp_path.name}-harness-worktrees"
    projects_yaml = repo_root / "config/projects.yaml"
    projects_yaml.write_text(
        projects_yaml.read_text(encoding="utf-8").replace(
            "    integration_branch: main\n",
            f"    worktree_root: {shared_root}\n    integration_branch: main\n",
            1,
        ),
        encoding="utf-8",
    )
    settings = load_settings(repo_root, state_dir)
    project = settings.projects["demo"]
    expected = shared_root / f"demo/{project.repo_path.name}-review"
    assert project.review_lane_cwd == expected

    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        assert runtime.cmux_seater is not None
        assert runtime.cells is not None
        seated = runtime.cmux_seater._lane_project_paths[("demo", REVIEW_LANE)]
        assert seated == expected
        assert seated != project.repo_path
        assert seated != project.lead_cwd
        # One derivation, shared by the seater and the cell service.
        assert runtime.cells._lane_project_paths[("demo", REVIEW_LANE)] == expected
        assert runtime.cells._cell_cwd("demo", REVIEW_LANE) == expected
        # The harness lane and development lane are untouched.
        assert runtime.cells._lane_project_paths[
            ("demo", HARNESS_LANE)
        ] == _harness_lead_cwd(project.lead_cwd)
        assert ("demo", DEVELOPMENT_LANE) not in runtime.cells._lane_project_paths
        assert runtime.cells._cell_cwd("demo", DEVELOPMENT_LANE) == project.lead_cwd
    finally:
        runtime.close()


def test_the_review_lane_checkout_is_in_the_forbidden_lane_set(
    tmp_path: Path,
) -> None:
    """The end of the companion chain, composed exactly as the daemon
    composes it: the path the seater launches the Reviewer into is one
    of the paths the cell service refuses to bind an issue lane onto.
    Before this slice the review lane had no entry in
    ``lane_project_paths`` at all, so ``_forbidden_lane_paths`` could
    not have named it however the derivation changed.

    (The rule is belt-and-braces -- see ``tests/test_worktrees.py::
    test_an_issue_lane_can_never_be_derived_at_the_review_checkout``.)"""

    from types import SimpleNamespace

    repo_root, state_dir = active_repo(tmp_path)
    (repo_root / "config/cmux.yaml").write_text(
        "cli:\n  - /apps/cmux\n", encoding="utf-8"
    )
    # OUTSIDE ``repo_path`` (which is ``tmp_path`` here):
    # ``validate_worktree_root_disjoint_from_repo_path`` refuses a root
    # nested in the primary checkout.
    shared_root = tmp_path.parent / f"{tmp_path.name}-harness-worktrees"
    projects_yaml = repo_root / "config/projects.yaml"
    projects_yaml.write_text(
        projects_yaml.read_text(encoding="utf-8").replace(
            "    integration_branch: main\n",
            f"    worktree_root: {shared_root}\n    integration_branch: main\n",
            1,
        ),
        encoding="utf-8",
    )
    settings = load_settings(repo_root, state_dir)
    project = settings.projects["demo"]

    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        assert runtime.cells is not None
        denied = runtime.cells._forbidden_lane_paths(
            SimpleNamespace(project_key="demo")
        )
        assert project.review_lane_cwd in denied
    finally:
        runtime.close()
