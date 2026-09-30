"""INFRA-616: the full integrity check runs as a background job.

Startup reconciliation gates on ``PRAGMA quick_check``; the full
``PRAGMA integrity_check`` runs through ``tools integrity-check``, the
command the ``integrity-check`` job in ``config/jobs.yaml`` runs.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
import yaml

from hermes_orchestrator import cli
from hermes_orchestrator.db import Database


def _healthy(path: Path) -> Path:
    Database.open(path).close()
    return path


def _index_mismatch(path: Path) -> Path:
    """An index whose entries no longer match its definition: structure
    is intact (quick_check says ok) but index content is not."""

    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE t(a INTEGER, b TEXT)")
        connection.execute("CREATE INDEX i ON t(a)")
        connection.executemany(
            "INSERT INTO t VALUES (?, ?)", [(n, str(n)) for n in range(50)]
        )
        connection.commit()
        connection.execute("PRAGMA writable_schema = ON")
        connection.execute(
            "UPDATE sqlite_master SET sql = 'CREATE INDEX i ON t(b)' "
            "WHERE name = 'i'"
        )
        connection.commit()
    finally:
        connection.close()
    return path


def _invoke(tmp_path: Path, *words: str) -> int:
    return cli.main(
        [
            "--repo-root",
            str(tmp_path),
            "--state-dir",
            str(tmp_path / "state"),
            "tools",
            "integrity-check",
            *words,
        ]
    )


def test_a_healthy_database_passes_and_is_not_written(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = _healthy(tmp_path / "state.db")
    before = db.read_bytes()
    assert _invoke(tmp_path, "--db", str(db), "--json") == 0
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] is True
    assert result["messages"] == ["ok"]
    assert db.read_bytes() == before


def test_index_corruption_quick_check_misses_fails_the_full_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = _index_mismatch(tmp_path / "state.db")
    connection = sqlite3.connect(db)
    try:
        # The startup gate's pragma cannot see this corruption ...
        assert connection.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    finally:
        connection.close()
    # ... which is why the full check still runs, as a job.
    assert _invoke(tmp_path, "--db", str(db)) == 1
    out = capsys.readouterr().out
    assert "integrity-check FAILED" in out
    assert "missing from index i" in out


def test_a_missing_database_is_refused_without_creating_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "absent.db"
    assert _invoke(tmp_path, "--db", str(db)) == 2
    assert "no state database" in capsys.readouterr().out
    assert not db.exists()


def test_the_default_db_is_the_state_dir_state_db(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "state").mkdir()
    _healthy(tmp_path / "state" / "state.db")
    assert _invoke(tmp_path, "--json") == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_the_example_job_command_parses_through_cli_main(
    capsys: pytest.CaptureFixture[str],
) -> None:
    example = Path(__file__).resolve().parents[1] / "config" / "jobs.example.yaml"
    [job] = [
        job
        for job in yaml.safe_load(example.read_text())["jobs"]
        if job["name"] == "integrity-check"
    ]
    assert job["daily_at"] == "04:30"
    with pytest.raises(SystemExit) as parsed:
        cli.main([*job["command"][1:], "--help"])
    assert parsed.value.code == 0
    assert "tools integrity-check" in capsys.readouterr().out
