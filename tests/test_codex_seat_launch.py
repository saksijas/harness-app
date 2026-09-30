"""Codex seats slice 4: the seater launches a Codex slot through
``codex-seat-exec``; restart accepts that stored command."""

from __future__ import annotations

import json
import shlex
import tomllib
from collections.abc import Iterator
from pathlib import Path

import pytest

from hermes_orchestrator.cmux import SKIP_PERMISSIONS_FLAG
from hermes_orchestrator.cmux_surfaces import CmuxBindingConflict, CmuxSurfaceBindings
from hermes_orchestrator.codex_seat import (
    BYPASS_FLAG,
    HOOK_TRUST_FLAG,
    SEAT_SESSION_ENV,
    CodexSeatHooks,
    CodexSeatLauncher,
    build_codex_seat_launcher,
    exec_environment,
    kickoff_prompt,
    profile_path,
    seat_exec_argv,
    seat_exec_session,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.lead_restart import _validate_resume_command
from hermes_orchestrator.profiles import ProfileConfig, ProfileRegistry
from hermes_orchestrator.seat_native_sessions import record_session_start
from tests.test_cli import invoke
from tests.test_cmux_surfaces import (
    LEAD,
    NOW,
    SESSION,
    FakeChannelLaunch,
    FakePort,
    demo_seat,
    seater,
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
    counter = iter(range(1, 100))
    return CmuxSurfaceBindings(
        database=database,
        events=EventStore(database),
        now=lambda: NOW,
        ids=lambda: f"binding-{next(counter)}",
    )


NATIVE = "01a0ee35-6849-7351-912d-2b945ff3e760"
LAUNCHER = [
    "/state/bin/hermes-orchestrator",
    "--repo-root",
    "/cfg",
    "--state-dir",
    "/state",
]
CODEX = "/opt/codex/bin/codex"
HOOKS = CodexSeatHooks(
    stop="/state/bin/h stop-callback", session_start="/state/bin/h seat-session-start"
)


def _launcher(providers: dict[str, str]) -> CodexSeatLauncher:
    return CodexSeatLauncher(
        launcher_base=LAUNCHER,
        hooks=HOOKS,
        codex_executable=CODEX,
        providers=providers,
    )


def test_exec_argv_round_trips_and_nothing_else_parses(tmp_path: Path) -> None:
    argv = seat_exec_argv(
        LAUNCHER, seat_session=SESSION, codex_home=tmp_path, codex_executable=CODEX
    )

    assert seat_exec_session(argv) == SESSION
    assert seat_exec_session([*argv, "--extra"]) is None
    assert seat_exec_session([*LAUNCHER, "codex-seat-exec", "--seat", "x"]) is None
    assert seat_exec_session(["claude", "--resume", SESSION]) is None
    with pytest.raises(ValueError, match="metacharacter-free"):
        seat_exec_argv(
            LAUNCHER,
            seat_session=SESSION,
            codex_home=Path("/tmp/a b"),
            codex_executable=CODEX,
        )


def test_exec_environment_drops_claude_and_route_keys(tmp_path: Path) -> None:
    env = exec_environment(
        {
            "PATH": "/bin",
            "CLAUDE_CONFIG_DIR": "/c",
            "AWS_PROFILE": "x",
            "CLAUDE_CODE_USE_BEDROCK": "1",
        },
        codex_home=tmp_path,
        seat_session=SESSION,
    )

    assert env == {
        "PATH": "/bin",
        "CODEX_HOME": str(tmp_path),
        SEAT_SESSION_ENV: SESSION,
    }


def test_factory_is_none_without_codex_and_refuses_when_unlaunchable(
    tmp_path: Path,
) -> None:
    claude_only = ProfileRegistry((ProfileConfig("max-a", tmp_path / "a"),))
    mixed = ProfileRegistry(
        (
            ProfileConfig("max-a", tmp_path / "a"),
            ProfileConfig("codex-a", tmp_path / "c", provider="codex"),
        )
    )

    assert (
        build_codex_seat_launcher(claude_only, repo_root=tmp_path, state_dir=tmp_path)
        is None
    )
    unlaunchable = build_codex_seat_launcher(
        mixed, repo_root=tmp_path, state_dir=tmp_path / "state"
    )
    assert unlaunchable is not None
    assert unlaunchable.is_codex("codex-a") and not unlaunchable.is_codex("max-a")
    with pytest.raises(ValueError, match="no stable Harness launcher"):
        unlaunchable.command(seat_session=SESSION, codex_home=tmp_path / "c")


@pytest.mark.asyncio
async def test_a_codex_lease_launches_codex_seat_exec(
    bindings: object, tmp_path: Path
) -> None:
    codex_home = tmp_path / "codex-a"
    channel = tmp_path / f"{SESSION}.mcp.json"
    channel.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "harness-control": {
                        "type": "stdio",
                        "command": "/usr/bin/node",
                        "args": ["/sidecar.js"],
                        "env": {"HARNESS_CONTROL_SESSION": SESSION},
                    }
                }
            }
        )
    )
    prompt = tmp_path / "prompts" / "claude-lead.md"
    prompt.parent.mkdir()
    prompt.write_text("You are the Builder.")
    port = FakePort(next_refs=[LEAD])
    launch = FakeChannelLaunch(config=channel)

    await seater(
        bindings,  # type: ignore[arg-type]
        port,
        profiles={"max-a": codex_home},
        prompt_files={"development": prompt},
        channel_launch=launch,
        codex_seats=_launcher({"max-a": "codex"}),
    ).ensure(
        **demo_seat(),
        classic_command=f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}",
    )

    [created] = port.created
    command = str(created["command"])
    assert seat_exec_session(shlex.split(command)) == SESSION
    assert "claude" not in command
    # The stored resume command is the same launcher (restore/restart
    # re-resolve the native session at exec time).
    [(_, resume)] = port.resumes
    assert resume.endswith(command)
    assert _validate_resume_command(resume, SESSION)
    assert not _validate_resume_command(resume, NATIVE)
    # The seat's profile carries the prompt, the channel and the hooks.
    profile = tomllib.loads(profile_path(codex_home, SESSION).read_text())
    assert profile["developer_instructions"] == "You are the Builder."
    assert profile["mcp_servers"]["harness-control"]["command"] == "/usr/bin/node"
    assert profile["hooks"]["SessionStart"][0]["hooks"][0]["command"] == (
        HOOKS.session_start
    )
    assert len(launch.generated) == 1


@pytest.mark.asyncio
async def test_a_claude_lease_is_untouched_by_codex_seats(
    bindings: object, tmp_path: Path
) -> None:
    port = FakePort(next_refs=[LEAD])

    await seater(
        bindings,  # type: ignore[arg-type]
        port,
        codex_seats=_launcher({"max-a": "claude"}),
    ).ensure(
        **demo_seat(),
        classic_command=f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}",
    )

    [created] = port.created
    assert str(created["command"]).startswith(f"claude --session-id {SESSION}")


@pytest.mark.asyncio
async def test_an_unlaunchable_codex_lease_refuses_before_any_workspace(
    bindings: object, tmp_path: Path
) -> None:
    port = FakePort(next_refs=[LEAD])
    unavailable = CodexSeatLauncher.unavailable(
        "no codex", providers={"max-a": "codex"}
    )

    with pytest.raises(CmuxBindingConflict, match="no codex"):
        await seater(
            bindings,  # type: ignore[arg-type]
            port,
            profiles={"max-a": tmp_path},
            prompt_files={"development": tmp_path / "prompts" / "claude-lead.md"},
            codex_seats=unavailable,
        ).ensure(
            **demo_seat(),
            classic_command=f"claude --session-id {SESSION} {SKIP_PERMISSIONS_FLAG}",
        )

    assert port.created == []


def _exec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: Path
) -> tuple[int, list[object], str]:
    import hermes_orchestrator.cli as cli

    calls: list[object] = []
    monkeypatch.setattr(
        cli, "_execve", lambda path, argv, env: calls.append((path, argv, env))
    )
    result = invoke(
        [
            "--state-dir",
            str(tmp_path / "state"),
            "hook",
            "codex-seat-exec",
            "--seat",
            SESSION,
            "--codex-home",
            str(home),
            "--codex",
            CODEX,
        ]
    )
    return result.exit_code, calls, result.stderr


def test_seat_exec_starts_fresh_then_resumes_the_recorded_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "state").mkdir()
    home = tmp_path / "codex-a"
    home.mkdir()
    profile_path(home, SESSION).write_text("")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/stale")

    code, [(path, argv, env)], _ = _exec(tmp_path, monkeypatch, home)
    assert code == 0 and path == CODEX
    # A fresh seat starts its own first turn (Codex creates the session
    # lazily), so it can record its native id and be woken by queue.
    assert argv[-3:] == [BYPASS_FLAG, HOOK_TRUST_FLAG, kickoff_prompt(SESSION)]
    assert env["CODEX_HOME"] == str(home) and "CLAUDE_CONFIG_DIR" not in env

    database = Database.open(tmp_path / "state" / "state.db")
    try:
        with database.transaction() as connection:
            record_session_start(
                connection,
                EventStore(database),
                seat_session=SESSION,
                runtime="codex",
                native_session=NATIVE,
                source="startup",
                transcript_path=None,
                now=__import__("datetime").datetime.now(__import__("datetime").UTC),
            )
    finally:
        database.close()

    code, [(_, argv, _)], _ = _exec(tmp_path, monkeypatch, home)
    # A resume carries no kickoff.
    assert code == 0 and argv[-2:] == ["resume", NATIVE]


def test_seat_exec_refuses_without_the_seat_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "state").mkdir()

    code, calls, stderr = _exec(tmp_path, monkeypatch, tmp_path / "missing")

    assert (code, calls) == (1, [])
    assert "profile is missing" in stderr
