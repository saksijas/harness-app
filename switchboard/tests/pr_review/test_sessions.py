"""Sandboxed review sessions on the fake `claude`/`codex` CLIs, and the
Claude review token's Keychain handling (077 Task 5)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from switchboard.pr_review import sessions
from switchboard.pr_review.sessions import (
    ClaudeSession,
    CodexSession,
    CredentialProblem,
    SessionFailed,
    SessionInput,
    UsageLimited,
)

FAKE_CLI = Path(__file__).with_name("fake_model_cli.py")
MARKER = "HOSTILE-MARKER-123"
SCHEMA = {"type": "object", "properties": {"findings": {"type": "array"}}}


def _fake(root: Path, name: str, script: dict[str, Any]) -> tuple[str, Path]:
    """An executable `claude`/`codex` that replays `script`; returns
    (binary path, log path)."""

    root.mkdir(parents=True, exist_ok=True)
    script_path = root / f"{name}-script.json"
    script_path.write_text(json.dumps(script))
    log = root / f"{name}.log"
    exe = root / name
    exe.write_text(
        f"#!/bin/sh\nexec {sys.executable} {FAKE_CLI} {name} {script_path} "
        f'{log} {MARKER} "$@"\n'
    )
    exe.chmod(0o755)
    return str(exe), log


def _request(root: Path, **over: Any) -> SessionInput:
    tree = root / "tree"
    inputs = root / "inputs"
    git_dir = root / "mirror.git"
    for d in (tree, inputs, git_dir):
        d.mkdir(parents=True, exist_ok=True)
    (inputs / "pr.diff").write_text("diff")
    base: dict[str, Any] = {
        "cwd": tree,
        "inputs_dir": inputs,
        "git_dir": git_dir,
        "private_dir": root / "sessions",
        "prompt": "review this",
        "schema": SCHEMA,
        "model": "m-1",
        "effort": "high",
        "timeout_s": 30,
        "max_turns": 5,
    }
    return SessionInput(**{**base, **over})


def _records(log: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in log.read_text().splitlines()]


OK = {"structured": {"findings": []}}


def test_claude_env_has_no_gh_token_and_empty_config_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GH_TOKEN", "ghp-leak")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp-leak2")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-leak")
    binary, log = _fake(tmp_path / "bin", "claude", {"reviewer": [OK]})
    out = ClaudeSession("sk-ant-oat01-tok", account="a", binary=binary)(
        _request(tmp_path)
    )
    assert out.raw == {"findings": []}
    assert out.account == "a"
    (rec,) = _records(log)
    names = set(rec["env_names"])
    assert not names & {"GH_TOKEN", "GITHUB_TOKEN", "SLACK_BOT_TOKEN"}
    assert rec["config_dir_empty"] is True
    assert rec["has_oauth_token"] is True
    assert rec["restricted"] and rec["strict_mcp"]
    assert rec["permission_mode"] == "dontAsk"
    assert rec["tools"] == "Read,Grep,Glob"
    assert rec["can_read_inputs"] is True
    # the call's private directory is gone afterwards
    assert list((tmp_path / "sessions").iterdir()) == []


def test_claude_without_token_is_a_credential_problem(tmp_path: Path) -> None:
    with pytest.raises(CredentialProblem):
        ClaudeSession("", account="a", binary="claude")(_request(tmp_path))


def test_claude_usage_limit_carries_reset(tmp_path: Path) -> None:
    binary, _ = _fake(
        tmp_path / "bin",
        "claude",
        {
            "reviewer": [
                {"limit": "You've hit your session limit · resets 2:40pm (UTC)"}
            ]
        },
    )
    with pytest.raises(UsageLimited) as raised:
        ClaudeSession("tok", account="a", binary=binary)(_request(tmp_path))
    assert raised.value.reset == "2:40pm (UTC)"


def test_claude_failure_is_a_session_failure(tmp_path: Path) -> None:
    binary, _ = _fake(
        tmp_path / "bin", "claude", {"reviewer": [{"exit": 3, "stderr": "boom"}]}
    )
    with pytest.raises(SessionFailed):
        ClaudeSession("tok", account="a", binary=binary)(_request(tmp_path))


def _codex_dir(tmp_path: Path, auth: str = '{"tokens": "original"}') -> Path:
    home = tmp_path / "codex-home-acct"
    home.mkdir()
    (home / "auth.json").write_text(auth)
    return home


def test_codex_runs_on_a_copy_with_the_review_profile(tmp_path: Path) -> None:
    config_dir = _codex_dir(tmp_path)
    binary, log = _fake(tmp_path / "bin", "codex", {"reviewer": [OK]})
    out = CodexSession(config_dir, account="c", binary=binary)(_request(tmp_path))
    assert out.raw == {"findings": []}
    assert out.usage.known and out.usage.input_tokens == 800
    assert out.usage.tools is not None and out.usage.tools["rg"]["calls"] == 1
    (rec,) = _records(log)
    assert rec["codex_review_profile"] is True
    assert rec["codex_home_files"] == ["auth.json", "config.toml"]
    assert rec["ephemeral"] is True
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in rec["env_names"]
    assert (config_dir / "auth.json").read_text() == '{"tokens": "original"}'


def test_codex_without_auth_json_is_a_credential_problem(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(CredentialProblem):
        CodexSession(empty, account="c", binary="codex")(_request(tmp_path))


def test_codex_refreshed_login_written_back_only_if_unchanged(
    tmp_path: Path,
) -> None:
    refresh = {"structured": {"findings": []}, "refresh_login": True}
    # 1. nobody else touched the account's login: the refresh is adopted
    config_dir = _codex_dir(tmp_path)
    binary, _ = _fake(tmp_path / "bin1", "codex", {"reviewer": [refresh]})
    CodexSession(config_dir, account="c", binary=binary)(_request(tmp_path / "r1"))
    assert (config_dir / "auth.json").read_text() == '{"tokens": "refreshed"}'
    assert not list(config_dir.glob(".auth.json.pr-review-*"))

    # 2. the account's login changed during the run: that one wins
    other = tmp_path / "other"
    other.mkdir()
    config_dir2 = _codex_dir(other)
    binary2, _ = _fake(tmp_path / "bin2", "codex", {"reviewer": [refresh]})

    def runner(argv: Any, **kw: Any) -> sessions.RunResult:
        (config_dir2 / "auth.json").write_text('{"tokens": "seat-refresh"}')
        return sessions.run_process(argv, **kw)

    CodexSession(config_dir2, account="c", binary=binary2, runner=runner)(
        _request(tmp_path / "r2")
    )
    assert (config_dir2 / "auth.json").read_text() == '{"tokens": "seat-refresh"}'
    assert not list(config_dir2.glob(".auth.json.pr-review-*"))


def test_codex_config_denies_home_but_reads_the_tree(tmp_path: Path) -> None:
    text = sessions.codex_config_toml(
        path_value="/usr/bin",
        command_home=tmp_path / "h",
        readable=[tmp_path / "tree", tmp_path / "home"],
        deny_home=tmp_path / "home",
    )
    assert f'"{tmp_path / "home"}" = "deny"' in text
    assert text.count(f'"{tmp_path / "home"}"') == 1
    assert f'"{tmp_path / "tree"}" = "read"' in text
    assert 'inherit = "none"' in text and "mcp_servers" not in text


def test_sandbox_tool_and_profile() -> None:
    assert sessions.sandbox_tool("darwin", exists=lambda p: True) == "sandbox-exec"
    assert sessions.sandbox_tool("linux", which=lambda n: "/usr/bin/bwrap") == "bwrap"
    assert sessions.sandbox_tool("linux", which=lambda n: None) is None
    profile = sessions.Sandbox(
        home=Path("/Users/op"), readable=(Path("/Users/op/tree"),)
    ).profile()
    assert '(deny file-read-data (subpath "/Users/op"))' in profile
    assert '(allow file-read-data (subpath "/Users/op/tree"))' in profile


# -- the review token ----------------------------------------------------------


def test_review_token_reads_the_keychain(monkeypatch: pytest.MonkeyPatch) -> None:
    from switchboard.pr_review import secrets

    calls: list[list[str]] = []

    def run(argv: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "sk-ant-oat01-x\n", "")

    monkeypatch.setattr(secrets, "_run", run)
    assert sessions.review_token("claude-a") == "sk-ant-oat01-x"
    assert calls == [
        [
            "security",
            "find-generic-password",
            "-s",
            "switchboard-review-token",
            "-a",
            "claude-a",
            "-w",
        ]
    ]
    monkeypatch.setattr(
        secrets, "_run", lambda argv: subprocess.CompletedProcess(argv, 44, "", "")
    )
    assert sessions.review_token("claude-a") is None
