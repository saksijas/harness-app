"""INFRA-482: a stale copy refuses and names the ACTIVE launcher; ``env``."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path, PurePosixPath

import pytest

import hermes_orchestrator.db as db_module
from hermes_orchestrator import cli, paths
from hermes_orchestrator.db import (
    Database,
    LiveDatabaseRefused,
    StaleRuntimeRefused,
    bundled_migration_max,
)
from hermes_orchestrator.deploy.launchd import render_bootstrap


def _one_migration_ahead(state_dir: Path) -> Path:
    """A disposable state dir whose ledger is one version past the bundle."""

    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / "state.db"
    Database.open(path).close()
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO schema_migrations(version, applied_at) "
            "VALUES (?, CURRENT_TIMESTAMP)",
            (bundled_migration_max() + 1,),
        )
    return path


def _dump(path: Path) -> list[str]:
    with sqlite3.connect(path) as connection:
        return list(connection.iterdump())


def test_state_dir_one_migration_ahead_refuses_naming_the_launcher(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    path = _one_migration_ahead(state_dir)
    launcher = state_dir.resolve() / "bin" / "hermes-orchestrator"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("#!/usr/bin/env bash\n")
    before = _dump(path)

    with pytest.raises(StaleRuntimeRefused) as raised:
        Database.open(path)

    refusal = raised.value
    assert isinstance(refusal, LiveDatabaseRefused)
    assert refusal.reason == "stale_runtime_copy"
    assert refusal.bundled_max == bundled_migration_max()
    assert refusal.database_max == bundled_migration_max() + 1
    assert refusal.launcher == launcher
    assert str(refusal).startswith("stale_runtime_copy:")
    assert str(launcher) in str(refusal)
    # Nothing was written by the refused open.
    assert _dump(path) == before


def test_state_dir_one_migration_ahead_without_a_launcher_advises_a_newer_checkout(
    tmp_path: Path,
) -> None:
    """No ``<state>/bin/hermes-orchestrator`` is installed: name no launcher.

    Naming a path that is not actually there would just trade one wrong
    path for another, so the refusal instead advises a checkout that
    ships the database's version.
    """
    state_dir = tmp_path / "state"
    path = _one_migration_ahead(state_dir)
    before = _dump(path)

    with pytest.raises(StaleRuntimeRefused) as raised:
        Database.open(path)

    refusal = raised.value
    assert refusal.launcher is None
    assert "bin/hermes-orchestrator" not in str(refusal)
    assert f"migration {bundled_migration_max() + 1}" in str(refusal)
    # Nothing was written by the refused open.
    assert _dump(path) == before


def test_database_at_the_bundled_max_still_opens(tmp_path: Path) -> None:
    path = tmp_path / "state.db"
    Database.open(path).close()
    database = Database.open(path)
    try:
        assert database.schema_version() == bundled_migration_max()
    finally:
        database.close()


def test_live_non_migrating_open_with_db_ahead_does_not_raise_stale_runtime_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The live, non-migrating branch owns "database ahead of ACTIVE" itself.

    INFRA-536 handles this window there (wait for ACTIVE to flip, raise
    ActivationSettled, CLI re-execs). ``_refuse_stale_runtime`` must not
    preempt it, so today's behaviour on this branch -- the existing
    generic ``LiveDatabaseRefused`` below -- is what fires, not
    ``StaleRuntimeRefused``.
    """
    root = tmp_path / "deployed"
    path = _one_migration_ahead(root)
    runtime = root / "runtimes" / "accepted"
    runtime.mkdir(parents=True)
    (root / "runtimes" / "ACTIVE").write_text(str(runtime))
    monkeypatch.setattr(db_module, "__file__", str(runtime / "src/db.py"))

    with pytest.raises(
        LiveDatabaseRefused, match="explicit runtime-activate"
    ) as raised:
        Database.open(path)

    assert not isinstance(raised.value, StaleRuntimeRefused)


def test_candidate_refusal_on_deployed_state_names_the_launcher(
    tmp_path: Path,
) -> None:
    root = tmp_path / "deployed"
    root.mkdir()
    path = root / "state.db"
    Database.open(path).close()
    runtime = root / "runtimes" / "accepted"
    runtime.mkdir(parents=True)
    (root / "runtimes" / "ACTIVE").write_text(str(runtime))

    with pytest.raises(LiveDatabaseRefused, match="Candidate code") as raised:
        Database.open(path)
    assert str(root.resolve() / "bin" / "hermes-orchestrator") in str(raised.value)


def test_env_config_root_round_trips_through_render_bootstrap() -> None:
    """``_env``'s regex (INFRA-582: ``paths``, shared with the resolver)
    parses a launcher ``render_bootstrap`` actually renders, not a
    hand-written stand-in for one."""
    text = render_bootstrap(
        uv_binary=PurePosixPath("/opt/homebrew/bin/uv"),
        config_repo=PurePosixPath("/Users/example/config-root"),
        state_dir=PurePosixPath("/Users/example/state"),
    )
    match = paths._LAUNCHER_CONFIG_ROOT.search(text)
    assert match is not None and match.group(1) == "/Users/example/config-root"


def _deployed_state_dir(tmp_path: Path) -> tuple[Path, Path, Path]:
    state_dir = (tmp_path / "state").resolve()
    _one_migration_ahead(state_dir)
    runtime = state_dir / "runtimes" / ("a" * 40)
    runtime.mkdir(parents=True)
    (runtime / "RUNTIME_SHA").write_text("a" * 40 + "\n")
    (state_dir / "runtimes" / "ACTIVE").write_text(f"{runtime}\n")
    config_root = tmp_path / "config-root"
    launcher = state_dir / "bin" / "hermes-orchestrator"
    launcher.parent.mkdir()
    launcher.write_text(
        render_bootstrap(
            uv_binary=PurePosixPath("/opt/homebrew/bin/uv"),
            config_repo=PurePosixPath(config_root),
            state_dir=PurePosixPath(state_dir),
        )
    )
    return state_dir, runtime, config_root


def _assert_env_report(
    report: dict[str, object], state_dir: Path, runtime: Path, config_root: Path
) -> None:
    assert report["state_dir"] == str(state_dir)
    assert report["active_runtime"] == str(runtime)
    assert report["runtime_sha"] == "a" * 40
    assert report["launcher"] == str(state_dir / "bin" / "hermes-orchestrator")
    assert report["launcher_exists"] is True
    assert report["config_root"] == str(config_root)
    assert report["schema_version"] == bundled_migration_max() + 1
    assert report["bundled_migration_max"] == bundled_migration_max()
    assert report["running_active_runtime"] is False
    assert report["stale"] is True
    # Neither fixture checkout is a git repo, so drift is reported as
    # null rather than raised.
    assert report["checkouts"]["config_root"] == {
        "path": str(config_root),
        "head": None,
        "ahead": None,
        "behind": None,
    }
    assert report["checkouts"]["active_runtime"] == {
        "path": str(runtime),
        "head": None,
        "ahead": None,
        "behind": None,
    }


def test_env_through_the_cli_entry_point(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state_dir, runtime, config_root = _deployed_state_dir(tmp_path)
    before = _dump(state_dir / "state.db")

    code = cli.main(
        [
            "--repo-root",
            str(tmp_path / "elsewhere"),
            "--state-dir",
            str(state_dir),
            "env",
            "--json",
        ]
    )

    assert code == 0
    report = json.loads(capsys.readouterr().out)
    _assert_env_report(report, state_dir, runtime, config_root)
    # env is read-only even against a database it could not open.
    assert _dump(state_dir / "state.db") == before


def test_env_human_output_flags_a_stale_copy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state_dir, _runtime, _config_root = _deployed_state_dir(tmp_path)

    assert cli.main(["--state-dir", str(state_dir), "env"]) == 0

    captured = capsys.readouterr()
    assert f"state_dir: {state_dir}\n" in captured.out
    assert "stale: True\n" in captured.out
    assert "stale_runtime_copy" in captured.err
    assert str(state_dir / "bin" / "hermes-orchestrator") in captured.err


def test_env_with_no_deployment_reports_absences(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state_dir = tmp_path / "empty"
    state_dir.mkdir()

    assert cli.main(["--state-dir", str(state_dir), "env", "--json"]) == 0

    report = json.loads(capsys.readouterr().out)
    assert report["active_runtime"] is None
    assert report["runtime_sha"] is None
    assert report["config_root"] is None
    assert report["launcher_exists"] is False
    assert report["schema_version"] is None
    assert report["stale"] is False
    assert report["checkouts"] == {"config_root": None, "active_runtime": None}
    assert not (state_dir / "state.db").exists()


def _git(args: list[str], cwd: Path) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        },
    )


def _git_head(cwd: Path) -> str:
    completed = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def _one_commit_ahead_of_origin_main(root: Path) -> str:
    """A git checkout whose HEAD is one commit ahead of a local
    ``origin/main`` ref, created without any network access or fetch."""

    root.mkdir(parents=True, exist_ok=True)
    _git(["-c", "init.defaultBranch=main", "init", "-q"], root)
    (root / "README.md").write_text("first\n")
    _git(["add", "README.md"], root)
    _git(["commit", "-q", "-m", "first"], root)
    _git(["update-ref", "refs/remotes/origin/main", _git_head(root)], root)
    (root / "README.md").write_text("second\n")
    _git(["commit", "-q", "-am", "second"], root)
    return _git_head(root)


def _launcher_naming_config_root(state_dir: Path, config_root: Path) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    launcher = state_dir / "bin" / "hermes-orchestrator"
    launcher.parent.mkdir(parents=True)
    launcher.write_text(
        render_bootstrap(
            uv_binary=PurePosixPath("/opt/homebrew/bin/uv"),
            config_repo=PurePosixPath(config_root),
            state_dir=PurePosixPath(state_dir),
        )
    )


def test_env_json_reports_ahead_behind_for_a_git_config_root(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state_dir = (tmp_path / "state").resolve()
    config_root = tmp_path / "config-root"
    head_sha = _one_commit_ahead_of_origin_main(config_root)
    _launcher_naming_config_root(state_dir, config_root)

    assert cli.main(["--state-dir", str(state_dir), "env", "--json"]) == 0

    report = json.loads(capsys.readouterr().out)
    entry = report["checkouts"]["config_root"]
    assert entry == {
        "path": str(config_root),
        "head": head_sha,
        "ahead": 1,
        "behind": 0,
    }


def test_env_json_reports_null_drift_for_a_non_git_config_root(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state_dir = (tmp_path / "state").resolve()
    config_root = tmp_path / "config-root"
    config_root.mkdir(parents=True)
    _launcher_naming_config_root(state_dir, config_root)

    code = cli.main(["--state-dir", str(state_dir), "env", "--json"])

    assert code == 0
    report = json.loads(capsys.readouterr().out)
    entry = report["checkouts"]["config_root"]
    assert entry == {
        "path": str(config_root),
        "head": None,
        "ahead": None,
        "behind": None,
    }


def test_env_through_the_installed_console_script(tmp_path: Path) -> None:
    script = Path(sys.executable).parent / "hermes-orchestrator"
    if not script.is_file():
        pytest.skip("console script not installed in this environment")
    state_dir, runtime, config_root = _deployed_state_dir(tmp_path)

    completed = subprocess.run(
        [str(script), "--state-dir", str(state_dir), "env", "--json"],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "HOME": str(tmp_path)},
        timeout=120,
    )

    assert completed.returncode == 0, completed.stderr
    _assert_env_report(json.loads(completed.stdout), state_dir, runtime, config_root)
