"""INFRA-481: a configuration that fails to load refuses, never crashes.

Incident (2026-09-22 ~18:05Z): the repo_path checkout lost its untracked
``config/roles.yaml``; main's tracked one names projects that checkout's
``config/projects.yaml`` does not declare, and it carries an explicit
Coordinator ``workspace:`` block, so ``load_settings`` took INFRA-287's
fail-closed branch and EVERY command on that repo_root printed a
traceback. The refusal stays; it is now one named line with the fix.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from hermes_orchestrator.config import SettingsLoadError, load_settings
from tests.test_cli import invoke
from tests.test_config import (
    _WORKSPACE_YAML,
    _topology_repo,
    _topology_yaml_with_orchestrator_workspace,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _mismatched_repo(tmp_path: Path) -> Path:
    """projects.yaml declares ``agent-orchestration`` and ``pr2``; the
    roles.yaml (with a Coordinator workspace identity) assigns
    ``pr2-reboot`` -- the incident's exact naming mismatch."""

    (tmp_path / "repo").mkdir()
    repo = _topology_repo(tmp_path / "repo")
    roles = _topology_yaml_with_orchestrator_workspace(_WORKSPACE_YAML)
    assert roles.count("  - project: pr2\n") == 3
    roles = roles.replace("  - project: pr2\n", "  - project: pr2-reboot\n")
    (repo / "config/roles.yaml").write_text(roles, encoding="utf-8")
    return repo


def _assert_refusal_line(stderr: str, repo: Path) -> None:
    assert "Traceback" not in stderr
    lines = stderr.strip().splitlines()
    assert len(lines) == 1, stderr
    line = lines[0]
    assert line.startswith("settings_load_refused: ")
    assert str(repo.resolve()) in line
    assert "config/roles.yaml assigns project(s) pr2-reboot" in line
    assert "config/projects.yaml does not declare" in line
    assert "`hermes-orchestrator roles validate" in line


def test_load_settings_still_fails_closed_with_named_error(tmp_path: Path) -> None:
    repo = _mismatched_repo(tmp_path)

    with pytest.raises(SettingsLoadError) as excinfo:
        load_settings(repo)

    # Still a ValueError: INFRA-287's fail-closed semantics are unchanged.
    assert isinstance(excinfo.value, ValueError)
    assert "Coordinator workspace identity" in str(excinfo.value)
    assert "pr2-reboot" in excinfo.value.detail


def test_cli_main_refuses_in_one_line(tmp_path: Path) -> None:
    repo = _mismatched_repo(tmp_path)

    result = invoke(
        [
            "--repo-root",
            str(repo),
            "--state-dir",
            str(tmp_path / "state"),
            "system",
            "status",
        ]
    )

    assert result.exit_code == 1
    _assert_refusal_line(result.stderr, repo)
    assert not (tmp_path / "state").exists()


def test_console_entrypoint_process_refuses_without_traceback(
    tmp_path: Path,
) -> None:
    """The REAL console-script entry (``cli.entrypoint``) in a fresh
    process: exit 1, one refusal line on stderr, no traceback."""

    repo = _mismatched_repo(tmp_path)
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")}

    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "from hermes_orchestrator.cli import entrypoint; entrypoint()",
            "--repo-root",
            str(repo),
            "--state-dir",
            str(tmp_path / "state"),
            "issue",
            "submit",
            "INFRA-1",
            "--correction",
            "0" * 32,
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )

    assert completed.returncode == 1, completed.stderr
    _assert_refusal_line(completed.stderr, repo)


def test_roles_validate_reports_the_same_mismatch(tmp_path: Path) -> None:
    """``roles validate`` needs no settings load, so it still runs and
    names the unknown project for the same file pair."""

    repo = _mismatched_repo(tmp_path)

    result = invoke(["--repo-root", str(repo), "roles", "validate"])

    assert result.exit_code != 0
    assert "unknown project 'pr2-reboot'" in result.stdout + result.stderr


def test_a_hook_is_not_blocked_by_a_config_refusal(tmp_path: Path) -> None:
    """Exit 2 from a Claude Code hook blocks: at ``stop-callback`` it
    would keep every seat on this repo_root from ending its turn."""

    repo = _mismatched_repo(tmp_path)

    result = invoke(
        [
            "--repo-root",
            str(repo),
            "--state-dir",
            str(tmp_path / "state"),
            "stop-callback",
        ]
    )

    assert result.exit_code == 1
    _assert_refusal_line(result.stderr, repo)
