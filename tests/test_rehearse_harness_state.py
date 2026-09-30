"""INFRA-605 slice E: the harness's own state.db rehearsal.

Every test works on tmp copies of a fixture database. A tmp migrations
directory (the shipped set plus a synthetic ``0999``) stands in for a
branch that adds one migration. ``rehearse run`` is slice D's; these
tests cover the harness side of it -- ``tools rehearse plan`` on the
real ``config/rehearsals/hermes-orchestrator.yaml`` (with only the
store root and base path pointed at tmp), the ``migrate`` entry the
manifest's phase and tail invoke, and one end-to-end ``rehearse run`` of
that manifest. That run never launches ``uv``: only the process boundary
is stubbed, checking each argv is ``uv run <entry>`` and running the
entry under this interpreter.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from hermes_orchestrator import db as db_module
from hermes_orchestrator.cli import main
from hermes_orchestrator.db import Database
from hermes_orchestrator.rehearsal import applied_digest, canonical_applied

REPO = Path(__file__).resolve().parents[1]
MANIFEST = REPO / "config" / "rehearsals" / "hermes-orchestrator.yaml"
NAME = "harness-state-rehearsal"
NEW_MIGRATION = "0999_rehearsal_probe.sql"


def _git(root: Path, *argv: str) -> str:
    return subprocess.run(
        [
            "git",
            "-c",
            "user.name=Rehearsal Test",
            "-c",
            "user.email=rehearsal@example.invalid",
            "-C",
            str(root),
            *argv,
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def fixture_db(tmp_path: Path) -> Path:
    """A state.db migrated by the shipped set (the rehearsal base)."""

    path = tmp_path / "fixture" / "state.db"
    Database.open(path).close()
    return path


@pytest.fixture
def migrations(tmp_path: Path) -> Path:
    """The shipped migrations as a tmp directory (no 0999 yet)."""

    target = tmp_path / "migrations"
    shutil.copytree(db_module._MIGRATIONS_DIR, target)
    return target


def _add_0999(migrations: Path) -> None:
    (migrations / NEW_MIGRATION).write_text(
        "CREATE TABLE rehearsal_probe (id INTEGER PRIMARY KEY);\n"
        "INSERT INTO schema_migrations(version, applied_at) "
        "VALUES (999, '2026-09-29T00:00:00Z');\n",
        encoding="utf-8",
    )


def _versions(path: Path) -> list[int]:
    connection = sqlite3.connect(path)
    try:
        return [
            row[0]
            for row in connection.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            )
        ]
    finally:
        connection.close()


def _content(path: Path) -> list[tuple[Any, ...]]:
    connection = sqlite3.connect(path)
    try:
        return [
            tuple(row)
            for row in connection.execute(
                "SELECT type, name, sql FROM sqlite_master ORDER BY name"
            )
        ] + [
            tuple(row)
            for row in connection.execute("SELECT * FROM schema_migrations")
        ]
    finally:
        connection.close()


def _migrate(path: Path) -> int:
    return db_module._migrate_main(["migrate", str(path)])


# -- the migrate entry ---------------------------------------------------------


def test_migrate_applies_only_the_tail(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fixture_db: Path,
    migrations: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    copy = tmp_path / "work" / "state.db"
    copy.parent.mkdir()
    shutil.copy(fixture_db, copy)
    before = _versions(copy)
    assert max(before) < 999
    _add_0999(migrations)
    monkeypatch.setattr(db_module, "_MIGRATIONS_DIR", migrations)

    assert _migrate(copy) == 0

    assert "schema_version=999" in capsys.readouterr().out
    after = _versions(copy)
    assert max(after) == 999
    assert after == [*before, 999]
    connection = sqlite3.connect(copy)
    try:
        assert connection.execute("SELECT count(*) FROM rehearsal_probe").fetchone()[
            0
        ] == 0
    finally:
        connection.close()
    # The fixture the copy came from is untouched.
    assert max(_versions(fixture_db)) < 999


def test_migrate_twice_changes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fixture_db: Path,
    migrations: Path,
) -> None:
    copy = tmp_path / "work" / "state.db"
    copy.parent.mkdir()
    shutil.copy(fixture_db, copy)
    _add_0999(migrations)
    monkeypatch.setattr(db_module, "_MIGRATIONS_DIR", migrations)
    assert _migrate(copy) == 0
    once = _content(copy)

    assert _migrate(copy) == 0

    assert _content(copy) == once
    assert _versions(copy).count(999) == 1


def test_migrate_refuses_the_canonical_live_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "home"
    live = home / ".local/share/hermes-orchestrator/state.db"
    live.parent.mkdir(parents=True)
    Database.open(tmp_path / "seed.db").close()
    shutil.copy(tmp_path / "seed.db", live)
    monkeypatch.setenv("HOME", str(home))
    before = live.read_bytes()

    assert _migrate(live) == 2

    assert "live state database" in capsys.readouterr().err
    assert live.read_bytes() == before


def test_migrate_refuses_a_deployed_state_dir(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A state.db beside a ``runtimes/`` registry is a deployment."""

    deployed = tmp_path / "deployed"
    (deployed / "runtimes").mkdir(parents=True)
    Database.open(tmp_path / "seed.db").close()
    shutil.copy(tmp_path / "seed.db", deployed / "state.db")

    assert _migrate(deployed / "state.db") == 2

    assert "live state database" in capsys.readouterr().err


def test_python_dash_m_entry_refuses_the_live_path(tmp_path: Path) -> None:
    """The real ``python -m hermes_orchestrator.db migrate`` process."""

    home = tmp_path / "home"
    live = home / ".local/share/hermes-orchestrator/state.db"
    live.parent.mkdir(parents=True)
    env = {**os.environ, "HOME": str(home)}
    result = subprocess.run(
        [sys.executable, "-m", "hermes_orchestrator.db", "migrate", str(live)],
        capture_output=True,
        text=True,
        env=env,
        cwd=REPO,
        check=False,
    )
    assert result.returncode == 2
    assert "refusing to migrate the live state database" in result.stderr
    assert not live.exists()


def test_migrate_refuses_a_missing_copy_without_creating_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    absent = tmp_path / "nowhere" / "state.db"

    assert _migrate(absent) == 2

    assert not absent.exists()
    assert "no database copy" in capsys.readouterr().err


# -- the harness manifest ------------------------------------------------------


def test_the_manifest_migrate_phase_calls_the_entry() -> None:
    manifest = yaml.safe_load(MANIFEST.read_text(encoding="utf-8"))
    entry = ["-m", "hermes_orchestrator.db", "migrate", "{database}"]
    phase = next(p for p in manifest["phases"] if p["name"] == "migrate")
    apply = manifest["append_only"]["state_migrations"]["apply"]["argv"]
    assert phase["argv"][-5:] == ["python", *entry]
    assert apply[-5:] == ["python", *entry]


def test_the_example_jobs_file_schedules_rehearsal_prune_daily_at_three() -> None:
    jobs = yaml.safe_load((REPO / "config" / "jobs.example.yaml").read_text())
    job = next(j for j in jobs["jobs"] if j["name"] == "rehearsal-prune")
    assert job["daily_at"] == "03:00"
    assert "interval_seconds" not in job
    assert job["command"][-4:] == ["rehearse", "milestones", "prune", "--all"]


@pytest.fixture
def harness_checkout(tmp_path: Path) -> Path:
    """A git tree shaped like the harness: envelope, db.py, migrations."""

    root = tmp_path / "harness-checkout"
    package = root / "src" / "hermes_orchestrator"
    shutil.copytree(db_module._MIGRATIONS_DIR, package / "migrations")
    shutil.copy(db_module.__file__, package / "db.py")
    (package / "explain.py").write_text("# explain\n")
    (package / "cli.py").write_text("# cli\n")
    (root / "pyproject.toml").write_text('[project]\nname = "demo"\n')
    (root / "uv.lock").write_text("# lock\n")
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    # A merged head: ``--refresh`` runs only at origin/<integration_branch>.
    _git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    return root


@pytest.fixture
def tmp_manifest(tmp_path: Path) -> Path:
    """The real harness manifest with only the live-touching paths moved."""

    data = yaml.safe_load(MANIFEST.read_text(encoding="utf-8"))
    data["store"]["root"] = str(tmp_path / "milestones")
    data["base"]["path"] = str(tmp_path / "base" / "state.db")
    path = tmp_path / "rehearsals" / "hermes-orchestrator.yaml"
    path.parent.mkdir()
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def _plan(
    capsys: pytest.CaptureFixture[str], state: Path, manifest: Path, checkout: Path
) -> dict[str, Any]:
    code = main(
        [
            "--repo-root",
            str(state.parent),
            "--state-dir",
            str(state),
            "tools",
            "rehearse",
            "plan",
            "INFRA-605",
            "--manifest",
            str(manifest),
            "--checkout",
            str(checkout),
            "--json",
        ]
    )
    out = capsys.readouterr().out.strip().splitlines()
    payload = json.loads(out[-1])
    assert code == 0, payload
    return payload


def _record_migrate_milestone(state: Path, payload: dict[str, Any]) -> None:
    applied = {
        name: tuple(tuple(entry) for entry in spec["entries"])
        for name, spec in payload["append_only"].items()
    }
    phase = payload["chain"]["phases"][0]
    stamp = "2026-09-29T14:03:11Z"
    database = Database.open(state / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO rehearsal_runs(run_id, manifest_name, "
                "manifest_digest, project_key, issue_id, checkout, head_sha, "
                "mode, state, verdict, wall_seconds, estimated_full_seconds, "
                "started_at, finished_at) VALUES ('run-1', ?, ?, 'harness', "
                "'INFRA-600', ?, ?, 'refresh', 'succeeded', 'pass', 30, 120, "
                "?, ?)",
                (
                    NAME,
                    payload["manifest"]["digest"],
                    payload["checkout"],
                    payload["head_sha"],
                    stamp,
                    stamp,
                ),
            )
            connection.execute(
                "INSERT INTO rehearsal_milestones(milestone_id, manifest_name, "
                "kind, phase_index, phase_name, chain_key, applied_json, "
                "applied_digest, base_digest, head_sha, run_id, backend_ref, "
                "size_bytes, state, created_at, updated_at) VALUES ("
                "'ms-migrate', ?, 'milestone', 0, ?, ?, ?, ?, ?, ?, 'run-1', "
                "'harness_milestone_00_x', 1000, 'ready', ?, ?)",
                (
                    NAME,
                    phase["name"],
                    phase["key"],
                    canonical_applied(applied),
                    applied_digest(applied),
                    payload["chain"]["base_digest"],
                    payload["head_sha"],
                    stamp,
                    stamp,
                ),
            )
    finally:
        database.close()


def test_plan_sees_the_new_migration_as_a_one_migration_tail(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    harness_checkout: Path,
    tmp_manifest: Path,
) -> None:
    state = tmp_path / "state"
    Database.open(state / "state.db").close()
    (tmp_path / "base").mkdir()
    Database.open(tmp_path / "base" / "state.db").close()

    first = _plan(capsys, state, tmp_manifest, harness_checkout)
    assert first["verdict"] == "full"
    assert first["tails"] == {}
    _record_migrate_milestone(state, first)

    migrations = harness_checkout / "src" / "hermes_orchestrator" / "migrations"
    _add_0999(migrations)
    _git(harness_checkout, "add", "-A")
    _git(harness_checkout, "commit", "-q", "-m", "add 0999")

    second = _plan(capsys, state, tmp_manifest, harness_checkout)

    assert second["verdict"] == "resume"
    assert second["resume_from"]["milestone_id"] == "ms-migrate"
    assert second["tails"] == {"state_migrations": [NEW_MIGRATION]}
    assert second["tail_commands"] == [
        ["uv", "run", "python", "-m", "hermes_orchestrator.db", "migrate", "{database}"]
    ]


# -- the integrity phase -------------------------------------------------------


def _phase_argv(name: str) -> list[str]:
    manifest = yaml.safe_load(MANIFEST.read_text(encoding="utf-8"))
    return list(next(p for p in manifest["phases"] if p["name"] == name)["argv"])


def _integrity(database: Path) -> subprocess.CompletedProcess[str]:
    argv = _phase_argv("integrity")
    assert argv[:3] == ["uv", "run", "python"]
    command = [sys.executable, *argv[3:]]
    command = [part.replace("{database}", str(database)) for part in command]
    return subprocess.run(command, capture_output=True, text=True, check=False)


def test_the_integrity_phase_passes_a_clean_database(fixture_db: Path) -> None:
    result = _integrity(fixture_db)
    assert result.returncode == 0, result.stdout + result.stderr


def test_the_integrity_phase_fails_on_a_foreign_key_violation(
    tmp_path: Path,
) -> None:
    path = tmp_path / "fk.db"
    connection = sqlite3.connect(path)
    connection.executescript(
        "PRAGMA foreign_keys=OFF;"
        "CREATE TABLE parent(id INTEGER PRIMARY KEY);"
        "CREATE TABLE child(id INTEGER PRIMARY KEY, "
        "parent_id INTEGER REFERENCES parent(id));"
        "INSERT INTO child VALUES (1, 42);"
    )
    connection.commit()
    connection.close()

    result = _integrity(path)

    assert result.returncode == 1
    assert "child" in result.stdout


# -- one end-to-end run of the real manifest ---------------------------------


class _UvBoundary:
    """``CommandPermits`` at the process boundary: every manifest command
    must be ``uv run python ...`` or ``uv run harness ...``; the entry
    then runs under this interpreter instead of a uv-built venv."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], str, int]] = []

    def run(
        self,
        command_class: str,
        argv: Any,
        *,
        session_id: str,
        cwd: Any = None,
        timeout_seconds: Any = None,
        env: Any = None,
        **_: Any,
    ) -> int:
        argv = list(argv)
        assert argv[:2] == ["uv", "run"], argv
        entry, rest = argv[2], argv[3:]
        if entry == "python":
            command = [sys.executable, *rest]
        elif entry == "harness":
            command = [
                sys.executable,
                "-c",
                "import sys; from hermes_orchestrator.cli import entrypoint; "
                "sys.argv[0] = 'harness'; entrypoint()",
                *rest,
            ]
        else:
            raise AssertionError(f"not a harness entry: {argv}")
        result = subprocess.run(
            command, cwd=cwd, env=env, capture_output=True, text=True, check=False
        )
        self.calls.append((argv, result.stdout, result.returncode))
        return result.returncode


def test_rehearse_run_on_the_real_manifest_passes_end_to_end(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    harness_checkout: Path,
    tmp_manifest: Path,
    fixture_db: Path,
) -> None:
    from hermes_orchestrator import cli as cli_module

    (tmp_path / "base").mkdir()
    shutil.copy(fixture_db, tmp_path / "base" / "state.db")
    state = tmp_path / "state"
    Database.open(state / "state.db").close()
    boundary = _UvBoundary()
    monkeypatch.setattr(
        cli_module, "_command_permits_for", lambda args, settings: boundary
    )
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "test-seat")

    code = main(
        [
            "--repo-root",
            str(tmp_path),
            "--state-dir",
            str(state),
            "tools",
            "rehearse",
            "run",
            "INFRA-605",
            "--manifest",
            str(tmp_manifest),
            "--checkout",
            str(harness_checkout),
            "--refresh",
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])

    assert code == 0, (payload, boundary.calls)
    assert payload["verdict"] == "pass"
    assert [call[0][2] for call in boundary.calls] == ["python", "python", "harness"]
    migrate, integrity, smoke = boundary.calls
    assert "schema_version=" in migrate[1]
    assert integrity[2] == 0
    # The board read the rehearsed lane's state dir, not the test's.
    lane_dir = smoke[0][smoke[0].index("--state-dir") + 1]
    assert Path(lane_dir).parent == tmp_path / "milestones"
    # board refuses a schema below the bundled max: [] proves it read the
    # migrated copy.
    assert json.loads(smoke[1]) == []
    assert payload["receipt"] is not None
