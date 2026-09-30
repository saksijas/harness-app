"""Codex seat launch spec: per-seat profile, argv grammar, pane env."""

from __future__ import annotations

import json
import stat
import tomllib
from pathlib import Path

import pytest

from hermes_orchestrator.codex_seat import (
    BYPASS_FLAG,
    HOOK_TRUST_FLAG,
    SEAT_SESSION_ENV,
    CodexSeatHooks,
    CodexSeatSpec,
    ParsedSeatCommand,
    kickoff_prompt,
    mcp_servers_from_channel_config,
    parse_seat_command,
    profile_path,
    remove_profile,
    render_profile,
    seat_command,
    seat_env,
    write_profile,
)

SEAT = "11111111-2222-3333-4444-555555555555"
NATIVE = "01a0ee35-6849-7351-912d-2b945ff3e760"
CODEX = "/opt/codex/bin/codex"

HOOKS = CodexSeatHooks(
    stop="/state/bin/hermes-orchestrator stop-callback",
    session_start="/state/bin/hermes-orchestrator seat-session-start",
    pre_tool_use=(
        "/state/bin/hermes-orchestrator review-gate",
        "/state/bin/hermes-orchestrator checkout-guard",
    ),
)


def _spec(tmp_path: Path, **overrides: object) -> CodexSeatSpec:
    values: dict[str, object] = {
        "seat_session": SEAT,
        "codex_home": tmp_path / "codex-a",
        "hooks": HOOKS,
        "instructions": 'You are the "Builder".\nLine two: \\ backslash, émoji 🚀',
        "model": "gpt-5.6-sol",
        "mcp_servers": {
            "harness-control": {
                "type": "stdio",
                "command": "/usr/bin/node",
                "args": ["/sidecar/index.js"],
                "env": {"HARNESS_CONTROL_SESSION": SEAT},
            },
            "linear.app": {"type": "http", "url": "https://mcp.linear.app/mcp"},
        },
    }
    values.update(overrides)
    return CodexSeatSpec(**values)  # type: ignore[arg-type]


def test_profile_round_trips_through_a_real_toml_parser(tmp_path: Path) -> None:
    spec = _spec(tmp_path)

    parsed = tomllib.loads(render_profile(spec))

    assert parsed["model"] == "gpt-5.6-sol"
    assert parsed["developer_instructions"] == spec.instructions
    assert parsed["mcp_servers"]["harness-control"] == {
        "command": "/usr/bin/node",
        "args": ["/sidecar/index.js"],
        "env": {"HARNESS_CONTROL_SESSION": SEAT},
    }
    assert parsed["mcp_servers"]["linear.app"] == {"url": "https://mcp.linear.app/mcp"}
    assert parsed["hooks"]["SessionStart"] == [
        {"hooks": [{"type": "command", "command": HOOKS.session_start}]}
    ]
    assert parsed["hooks"]["Stop"][0]["hooks"][0]["command"] == HOOKS.stop
    # No matcher: Codex tool names differ from Claude's.
    assert parsed["hooks"]["PreToolUse"] == [
        {"hooks": [{"type": "command", "command": c} for c in HOOKS.pre_tool_use]}
    ]


def test_profile_omits_what_the_spec_leaves_unset(tmp_path: Path) -> None:
    spec = _spec(
        tmp_path,
        instructions=None,
        model=None,
        mcp_servers={},
        hooks=CodexSeatHooks(stop="s", session_start="t"),
    )

    parsed = tomllib.loads(render_profile(spec))

    assert set(parsed) == {"hooks"}
    assert set(parsed["hooks"]) == {"SessionStart", "Stop"}


def test_server_with_neither_command_nor_url_refuses(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="neither command nor url"):
        render_profile(_spec(tmp_path, mcp_servers={"bad": {"type": "sse"}}))


def test_write_is_private_and_replaces_the_previous_launch(tmp_path: Path) -> None:
    first = write_profile(_spec(tmp_path, model="one"))
    second = write_profile(_spec(tmp_path, model="two"))

    assert first == second == profile_path(tmp_path / "codex-a", SEAT)
    assert first.name == f"harness-{SEAT}.config.toml"
    assert stat.S_IMODE(first.stat().st_mode) == 0o600
    assert tomllib.loads(first.read_text())["model"] == "two"

    remove_profile(tmp_path / "codex-a", SEAT)
    assert not first.exists()


def test_channel_config_servers_are_reused(tmp_path: Path) -> None:
    config = tmp_path / "seat.mcp.json"
    config.write_text(
        json.dumps({"mcpServers": {"harness-control": {"command": "/n"}}})
    )

    assert mcp_servers_from_channel_config(config) == {
        "harness-control": {"command": "/n"}
    }
    config.write_text("{}")
    with pytest.raises(ValueError, match="no mcpServers"):
        mcp_servers_from_channel_config(config)


def test_command_shapes_and_their_grammar() -> None:
    fresh = seat_command(CODEX, SEAT.upper())
    resumed = seat_command(CODEX, SEAT, native_session=NATIVE)

    assert fresh == [CODEX, "-p", f"harness-{SEAT}", BYPASS_FLAG, HOOK_TRUST_FLAG]
    assert resumed == [*fresh, "resume", NATIVE]
    assert parse_seat_command(fresh) == ParsedSeatCommand(SEAT, None)
    assert parse_seat_command(resumed) == ParsedSeatCommand(SEAT, NATIVE)


@pytest.mark.parametrize(
    "argv",
    [
        [CODEX],
        [CODEX, "-p", f"harness-{SEAT}"],
        [CODEX, "-p", f"other-{SEAT}", BYPASS_FLAG],
        [CODEX, "-p", f"harness-{SEAT}", BYPASS_FLAG, "resume"],
        [CODEX, "-p", f"harness-{SEAT}", BYPASS_FLAG, "resume", SEAT],
        [CODEX, "-p", f"harness-{SEAT}", BYPASS_FLAG, "resume", "--last"],
        [CODEX, "-p", f"harness-{SEAT}", BYPASS_FLAG, "; rm -rf /"],
        [CODEX, "exec", "-p", f"harness-{SEAT}", BYPASS_FLAG],
    ],
)
def test_anything_else_is_not_a_seat_command(argv: list[str]) -> None:
    assert parse_seat_command(argv) is None


def test_relative_executable_and_bad_ids_refuse() -> None:
    with pytest.raises(ValueError, match="absolute"):
        seat_command("codex", SEAT)
    with pytest.raises(ValueError):
        seat_command(CODEX, "not-a-uuid")
    with pytest.raises(ValueError):
        seat_command(CODEX, SEAT, native_session="--last")


def test_pane_env_names_the_account_and_the_seat(tmp_path: Path) -> None:
    assert seat_env(tmp_path / "codex-a", SEAT) == {
        "CODEX_HOME": str(tmp_path / "codex-a"),
        SEAT_SESSION_ENV: SEAT,
    }


def test_kickoff_only_on_a_fresh_start_and_only_its_own_text() -> None:
    fresh = seat_command(CODEX, SEAT, kickoff=True)
    assert fresh[-1] == kickoff_prompt(SEAT)
    assert f"next --session={SEAT}" in fresh[-1]
    assert parse_seat_command(fresh) == ParsedSeatCommand(SEAT, None)
    # A resume never kicks off, whatever is asked.
    resumed = seat_command(CODEX, SEAT, native_session=NATIVE, kickoff=True)
    assert resumed[-2:] == ["resume", NATIVE]
    # Any other trailing prompt, or another seat's kickoff, is refused.
    base = seat_command(CODEX, SEAT)
    assert parse_seat_command([*base, "rm -rf /"]) is None
    other = "22222222-2222-3333-4444-555555555555"
    assert parse_seat_command([*base, kickoff_prompt(other)]) is None
    assert parse_seat_command([*resumed, kickoff_prompt(SEAT)]) is None


def test_profile_trusts_the_seat_checkout_by_real_path(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)

    parsed = tomllib.loads(render_profile(_spec(tmp_path, trusted_dirs=(link,))))

    assert parsed["projects"] == {str(real.resolve()): {"trust_level": "trusted"}}
