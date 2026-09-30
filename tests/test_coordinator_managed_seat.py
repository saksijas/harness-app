"""INFRA-571: the Coordinator as a managed claude-code seat.

Every test drives the daemon's own production composition
(``open_runtime`` -> ``OrchestratorWorkspaceOwner``) over a topology that
names ``runtime: claude-code`` for the orchestrator, with a validating
fake cmux port and a ``ps``-shaped process table standing in for the
host. Nothing real is launched.
"""

from __future__ import annotations

import asyncio
import os
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.cli import _hermes_handlers
from hermes_orchestrator.cmux import CmuxError, CmuxSurfaceRef
from hermes_orchestrator.config import load_settings
from hermes_orchestrator.coordinator_restart import (
    AGGREGATE_ID,
    AGGREGATE_TYPE,
    DISCARDED,
    REQUESTED,
    RESTARTED,
    CoordinatorRestartRequests,
)
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.hermes_tools import HermesCommandService
from hermes_orchestrator.lead_outbox import LeadCorrectionOutbox
from hermes_orchestrator.orchestrator_workspace import (
    COORDINATOR_PROGRESS_LOG,
    coordinator_kickoff,
)
from hermes_orchestrator.subagent_packets import SubagentPackets
from tests.test_orchestrator_workspace import ValidatingWorkspacePort
from tests.test_runtime import (
    _CLAUDE_CODE_ORCHESTRATOR_TOPOLOGY_ROLES_YAML,
    _CONFIGURED_WORKSPACE_TOPOLOGY_ROLES_YAML,
    _SHIPPED_COORDINATOR_PROMPT,
    _orchestrator_daemon,
    active_repo,
)

CEILING = "200000"


def _managed_coordinator(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    port: ValidatingWorkspacePort,
    roles_yaml: str = _CLAUDE_CODE_ORCHESTRATOR_TOPOLOGY_ROLES_YAML,
) -> Any:
    """The opt-in managed Coordinator: a claude-code orchestrator
    template plus ``coordinator_context_ceiling: true``."""

    active_repo(tmp_path)
    config = tmp_path / "config"
    (config / "cmux.yaml").write_text("cli:\n  - /apps/cmux\n", encoding="utf-8")
    (config / "policies.yaml").write_text(
        "mode: observe\ncoordinator_context_ceiling: true\n", encoding="utf-8"
    )
    (tmp_path / "prompts" / "claude-coordinator.md").write_text(
        _SHIPPED_COORDINATOR_PROMPT.read_text(encoding="utf-8"), encoding="utf-8"
    )
    return _orchestrator_daemon(tmp_path, monkeypatch, roles_yaml, port=port)


def _state_dir(tmp_path: Path) -> Path:
    return load_settings(tmp_path, tmp_path / "state").state_dir


def _respawn_line(tmp_path: Path, command: str) -> str:
    return (
        f"env CLAUDE_CODE_AUTO_COMPACT_WINDOW={CEILING} "
        f"CLAUDE_CONFIG_DIR={tmp_path / 'max-a'} {command}"
    )


def test_daemon_launches_the_coordinator_with_card_cap_and_progress_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    port = ValidatingWorkspacePort()
    runtime = _managed_coordinator(tmp_path, monkeypatch, port)
    try:
        owner = runtime.orchestrator_workspace
        assert owner is not None
        state = asyncio.run(owner.start())
        assert owner.last_error is None
        assert state is not None and state.outcome == "created"

        [created] = port.created
        # The context cap is in the pane's process environment.
        env = created["env"]
        assert isinstance(env, dict)
        assert env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == CEILING
        assert env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "max-a")

        argv = shlex.split(str(created["lower_command"]))
        assert argv[:5] == [
            "claude",
            "--name",
            "orchestrator",
            "--model",
            "claude-fable-5",
        ]
        # The appended system prompt opens with the Coordinator card.
        prompt_flag = argv.index("--append-system-prompt-file")
        instructions = Path(argv[prompt_flag + 1]).read_text(encoding="utf-8")
        assert "<!-- command-card:begin role=orchestrator;" in instructions
        assert "## Command card: Coordinator" in instructions
        assert "## Progress log and boundary restarts" in instructions
        # The first message names the handoff file to resume from.
        progress_log = _state_dir(tmp_path) / COORDINATOR_PROGRESS_LOG
        assert argv[-1] == coordinator_kickoff(progress_log)
        assert str(progress_log) in argv[-1]
    finally:
        runtime.close()


def _hermes_command(tmp_path: Path, runtime: Any, raw: dict[str, Any]) -> Any:
    """``hermes-command --json`` exactly as the CLI composes it: the real
    ``_hermes_handlers`` map over the runtime's own database."""

    events = EventStore(runtime.database)
    handlers = _hermes_handlers(
        load_settings(tmp_path, tmp_path / "state"),
        runtime,
        LeadCorrectionOutbox(
            database=runtime.database,
            events=events,
            project_for_issue=lambda issue_id: "demo",
        ),
        SubagentPackets(runtime.database, events=events),
    )
    return HermesCommandService(runtime.queue, handlers=handlers).execute(raw)


def _request_restart(tmp_path: Path, runtime: Any, **fields: Any) -> dict[str, Any]:
    result = _hermes_command(
        tmp_path, runtime, {"intent": "request_coordinator_restart", **fields}
    )
    assert result.code == "accepted", result.state
    return dict(result.state)


def _journal(runtime: Any) -> list[tuple[str, dict[str, Any]]]:
    import json

    return [
        (str(row["event_type"]), json.loads(row["payload_json"]))
        for row in runtime.database.execute(
            "SELECT event_type, payload_json FROM events "
            "WHERE aggregate_type = ? AND aggregate_id = ? ORDER BY sequence",
            (AGGREGATE_TYPE, AGGREGATE_ID),
        ).fetchall()
    ]


def _write_log(path: Path, text: str = "## Next\n- dispatch INFRA-1\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _age(path: Path, seconds: float = 3600.0) -> None:
    """Backdate ``path`` so it provably predates any request made now."""

    stat = path.stat()
    os.utime(path, (stat.st_atime - seconds, stat.st_mtime - seconds))


def test_boundary_restart_relaunches_fresh_from_the_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    port = ValidatingWorkspacePort()
    runtime = _managed_coordinator(tmp_path, monkeypatch, port)
    try:
        owner = runtime.orchestrator_workspace
        created = asyncio.run(owner.start())
        assert created is not None
        launched = str(port.created[-1]["lower_command"])
        progress_log = _state_dir(tmp_path) / COORDINATOR_PROGRESS_LOG

        # The Coordinator, at a boundary: request, then rewrite the log.
        requested = _request_restart(tmp_path, runtime, requested_by="coordinator")
        assert requested["state"] == "pending" and requested["replayed"] is False
        request_id = requested["request_id"]
        _write_log(progress_log)

        restarted = asyncio.run(owner.tick())
        assert owner.last_error is None
        assert restarted is not None
        assert restarted.outcome == "boundary_restarted"
        assert restarted.respawned == ("hermes",)
        # Same surface, same generation: a respawn in place, not a rebuild.
        assert restarted.generation == created.generation
        assert restarted.lower == created.lower
        assert len(port.created) == 1
        [(ref, command)] = port.respawns
        assert ref == created.lower
        assert command == _respawn_line(tmp_path, launched)
        # The relaunch's resume input is the handoff file.
        assert shlex.split(command)[-1] == coordinator_kickoff(progress_log)
        # Journaled durably, naming the request it settled.
        assert [kind for kind, _ in _journal(runtime)] == [REQUESTED, RESTARTED]
        settled = _journal(runtime)[-1][1]
        assert settled["request_id"] == request_id
        assert settled["generation"] == created.generation
        assert settled["surface_uuid"] == created.lower.surface_uuid
        assert CoordinatorRestartRequests(runtime.database).pending() is None

        # Replay: the request is settled, so the next tick adopts.
        again = asyncio.run(owner.tick())
        assert again is not None and again.outcome == "adopted"
        assert len(port.respawns) == 1
        assert len(_journal(runtime)) == 2
    finally:
        runtime.close()


def test_a_request_is_held_until_the_log_is_rewritten_after_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    port = ValidatingWorkspacePort()
    runtime = _managed_coordinator(tmp_path, monkeypatch, port)
    try:
        owner = runtime.orchestrator_workspace
        assert asyncio.run(owner.start()) is not None
        progress_log = _state_dir(tmp_path) / COORDINATOR_PROGRESS_LOG

        # No log at all: held.
        first = _request_restart(tmp_path, runtime)
        held = asyncio.run(owner.tick())
        assert held is not None and held.outcome == "adopted"
        assert port.respawns == []

        # A log written BEFORE the request (not rewritten after it): held.
        _write_log(progress_log, "## Stale\n")
        _age(progress_log)
        held = asyncio.run(owner.tick())
        assert held is not None and held.outcome == "adopted"
        assert port.respawns == []
        # Requesting again while pending is idempotent.
        again = _request_restart(tmp_path, runtime)
        assert again["request_id"] == first["request_id"]
        assert again["replayed"] is True
        assert [kind for kind, _ in _journal(runtime)] == [REQUESTED]

        # Rewriting the log after the request releases it.
        _write_log(progress_log)
        released = asyncio.run(owner.tick())
        assert released is not None and released.outcome == "boundary_restarted"
        assert len(port.respawns) == 1
        assert _journal(runtime)[-1] == (
            RESTARTED,
            {
                "request_id": first["request_id"],
                "reason": "boundary_restart",
                "binding_id": released.binding_id,
                "generation": released.generation,
                "surface_uuid": released.lower.surface_uuid,
            },
        )
    finally:
        runtime.close()


def test_cancel_discards_a_pending_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    port = ValidatingWorkspacePort()
    runtime = _managed_coordinator(tmp_path, monkeypatch, port)
    try:
        owner = runtime.orchestrator_workspace
        assert asyncio.run(owner.start()) is not None
        requested = _request_restart(tmp_path, runtime)
        cancelled = _request_restart(tmp_path, runtime, cancel=True)
        assert cancelled["state"] == "cancelled"
        assert cancelled["request_id"] == requested["request_id"]
        assert _request_restart(tmp_path, runtime, cancel=True) == {
            "state": "none_pending"
        }
        _write_log(_state_dir(tmp_path) / COORDINATOR_PROGRESS_LOG)
        ticked = asyncio.run(owner.tick())
        assert ticked is not None and ticked.outcome == "adopted"
        assert port.respawns == []
        assert [kind for kind, _ in _journal(runtime)] == [REQUESTED, DISCARDED]
    finally:
        runtime.close()


@dataclass
class FlakyRespawnPort(ValidatingWorkspacePort):
    """A port whose next ``failures`` respawns raise like a cmux outage."""

    failures: int = 0

    async def respawn_surface(self, ref: CmuxSurfaceRef, command: str) -> None:
        if self.failures > 0:
            self.failures -= 1
            raise CmuxError("respawn failed")
        await super().respawn_surface(ref, command)


def test_a_failed_respawn_keeps_the_request_and_the_next_tick_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    port = FlakyRespawnPort()
    runtime = _managed_coordinator(tmp_path, monkeypatch, port)
    try:
        owner = runtime.orchestrator_workspace
        assert asyncio.run(owner.start()) is not None
        requested = _request_restart(tmp_path, runtime)
        _write_log(_state_dir(tmp_path) / COORDINATOR_PROGRESS_LOG)

        port.failures = 1
        assert asyncio.run(owner.tick()) is None
        assert owner.last_error is not None and "respawn failed" in owner.last_error
        pending = CoordinatorRestartRequests(runtime.database).pending()
        assert pending is not None and pending.request_id == requested["request_id"]
        assert [kind for kind, _ in _journal(runtime)] == [REQUESTED]

        retried = asyncio.run(owner.tick())
        assert retried is not None and retried.outcome == "boundary_restarted"
        assert len(port.respawns) == 1
        assert [kind for kind, _ in _journal(runtime)] == [REQUESTED, RESTARTED]
    finally:
        runtime.close()


def test_a_crash_respawn_discards_a_pending_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dead Coordinator is respawned fresh from the progress log anyway;
    a request left pending must not restart that new session again."""

    port = ValidatingWorkspacePort()
    runtime = _managed_coordinator(tmp_path, monkeypatch, port)
    try:
        owner = runtime.orchestrator_workspace
        created = asyncio.run(owner.start())
        assert created is not None
        launched = str(port.created[-1]["lower_command"])
        _request_restart(tmp_path, runtime)
        _write_log(_state_dir(tmp_path) / COORDINATOR_PROGRESS_LOG)

        port.kill_process(created.lower.surface_uuid)
        recovered = asyncio.run(owner.tick())
        assert recovered is not None and recovered.outcome == "recovered"
        assert [command for _ref, command in port.respawns] == [
            _respawn_line(tmp_path, launched)
        ]
        journal = _journal(runtime)
        assert [kind for kind, _ in journal] == [REQUESTED, DISCARDED]
        assert journal[-1][1]["reason"] == "crash_respawn"

        again = asyncio.run(owner.tick())
        assert again is not None and again.outcome == "adopted"
        assert len(port.respawns) == 1
    finally:
        runtime.close()


def test_a_hermes_coordinator_discards_restart_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Boundary restarts are a claude-code seat feature: a hermes pane
    keeps its session and the request is settled without a restart."""

    port = ValidatingWorkspacePort()
    runtime = _managed_coordinator(
        tmp_path, monkeypatch, port, _CONFIGURED_WORKSPACE_TOPOLOGY_ROLES_YAML
    )
    try:
        owner = runtime.orchestrator_workspace
        assert asyncio.run(owner.start()) is not None
        _request_restart(tmp_path, runtime)
        _write_log(_state_dir(tmp_path) / COORDINATOR_PROGRESS_LOG)

        ticked = asyncio.run(owner.tick())
        assert ticked is not None and ticked.outcome == "adopted"
        assert port.respawns == []
        journal = _journal(runtime)
        assert [kind for kind, _ in journal] == [REQUESTED, DISCARDED]
        assert journal[-1][1]["reason"] == "runtime_not_claude_code"
    finally:
        runtime.close()


def test_an_unprintable_state_dir_falls_back_to_the_reviewed_kickoff() -> None:
    from hermes_orchestrator.orchestrator_workspace import (
        DEFAULT_COORDINATOR_KICKOFF,
    )

    assert (
        coordinator_kickoff(Path("/Users/o'hara/state") / COORDINATOR_PROGRESS_LOG)
        == DEFAULT_COORDINATOR_KICKOFF
    )
    assert coordinator_kickoff(Path("/srv/state/handoffs/coordinator.md")).endswith(
        "progress log /srv/state/handoffs/coordinator.md if it exists and resume "
        "from it."
    )
