"""Deployment opens must never migrate as a side effect of review or hooks."""

import sqlite3
from pathlib import Path

import pytest

import hermes_orchestrator.db as module
from hermes_orchestrator.db import Database, LiveDatabaseRefused


def deployed(tmp_path: Path, monkeypatch):
    root = tmp_path / "deployed"
    root.mkdir()
    path = root / "state.db"
    db = Database.open(path)
    db.close()
    registry = root / "runtimes"
    registry.mkdir()
    runtime = registry / "accepted"
    runtime.mkdir()
    (registry / "ACTIVE").write_text(str(runtime))
    return path, runtime


def snapshot(path):
    with sqlite3.connect(path) as c:
        return list(c.iterdump())


def test_candidate_refused_before_sqlite_connect(tmp_path, monkeypatch):
    path, _ = deployed(tmp_path, monkeypatch)
    before = snapshot(path)
    real = module.sqlite3.connect

    def forbidden(*args, **kwargs):
        pytest.fail("candidate reached SQLite before identity refusal")

    monkeypatch.setattr(module.sqlite3, "connect", forbidden)
    with pytest.raises(LiveDatabaseRefused, match="Candidate code"):
        Database.open(path)
    monkeypatch.setattr(module.sqlite3, "connect", real)
    assert snapshot(path) == before


def test_symlink_cannot_hide_live_path(tmp_path, monkeypatch):
    path, _ = deployed(tmp_path, monkeypatch)
    alias = tmp_path / "disposable.db"
    alias.symlink_to(path)
    with pytest.raises(LiveDatabaseRefused):
        Database.open(alias)


def test_active_runtime_opens_without_migration_runner(tmp_path, monkeypatch):
    path, runtime = deployed(tmp_path, monkeypatch)
    monkeypatch.setattr(module, "__file__", str(runtime / "src/db.py"))
    monkeypatch.setattr(
        Database, "_apply_migrations", lambda self: pytest.fail("implicit migration")
    )
    before = snapshot(path)
    db = Database.open(path)
    assert db._connection.total_changes == 0
    db.close()
    assert snapshot(path) == before


def test_pending_migration_requires_explicit_activation(tmp_path, monkeypatch):
    path, runtime = deployed(tmp_path, monkeypatch)
    monkeypatch.setattr(module, "__file__", str(runtime / "src/db.py"))
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    for old in module._MIGRATIONS_DIR.glob("*.sql"):
        (migrations / old.name).write_bytes(old.read_bytes())
    version = max(int(p.name.split("_")[0]) for p in migrations.glob("*.sql")) + 1
    (migrations / f"{version:04d}_probe.sql").write_text(
        f"BEGIN IMMEDIATE; CREATE TABLE activation_probe (id INTEGER); "
        f"INSERT INTO schema_migrations VALUES ({version}, CURRENT_TIMESTAMP); COMMIT;"
    )
    monkeypatch.setattr(module, "_MIGRATIONS_DIR", migrations)
    before = snapshot(path)
    with pytest.raises(LiveDatabaseRefused, match="explicit runtime-activate"):
        Database.open(path)
    assert snapshot(path) == before
    db = Database.open(path, migrate_live=True)
    assert db.schema_version() == version
    db.close()


def test_missing_active_identity_refuses(tmp_path, monkeypatch):
    path, _ = deployed(tmp_path, monkeypatch)
    (path.parent / "runtimes/ACTIVE").unlink()
    with pytest.raises(LiveDatabaseRefused, match="identity unavailable"):
        Database.open(path)


def test_retained_historical_ledger_entry_does_not_require_migration(
    tmp_path, monkeypatch
):
    path, runtime = deployed(tmp_path, monkeypatch)
    # Historical 84 was superseded without deleting its durable receipt.
    with sqlite3.connect(path) as c:
        c.execute(
            "INSERT OR IGNORE INTO schema_migrations VALUES (84, CURRENT_TIMESTAMP)"
        )
    monkeypatch.setattr(module, "__file__", str(runtime / "src/db.py"))
    before = snapshot(path)
    db = Database.open(path)
    assert db._connection.total_changes == 0
    db.close()
    assert snapshot(path) == before


def test_activation_window_refuses_immediately_and_names_retry_path(
    tmp_path, monkeypatch
):
    """INFRA-536: a live schema ahead of this runtime (the window between
    an activation's migration and its ACTIVE flip) refuses at once, zero
    writes, naming the retry path and the explicit escape hatch."""

    path, runtime = deployed(tmp_path, monkeypatch)
    monkeypatch.setattr(module, "__file__", str(runtime / "src/db.py"))
    version = max(module.shipped_migration_versions(module._MIGRATIONS_DIR)) + 1
    with sqlite3.connect(path) as c:
        c.execute(
            "INSERT INTO schema_migrations VALUES (?, CURRENT_TIMESTAMP)", (version,)
        )
    before = snapshot(path)
    with pytest.raises(LiveDatabaseRefused, match="retry the same command") as raised:
        Database.open(path)
    assert snapshot(path) == before
    assert "explicit runtime-activate" in str(raised.value)


def test_shipped_migration_versions_reads_the_directory(tmp_path):
    (tmp_path / "0001_init.sql").write_text("BEGIN IMMEDIATE; COMMIT;")
    (tmp_path / "0002_next.sql").write_text("BEGIN IMMEDIATE; COMMIT;")
    (tmp_path / "notes.txt").write_text("")
    assert module.shipped_migration_versions(tmp_path) == {1, 2}
    assert module.shipped_migration_versions(tmp_path / "absent") == set()
