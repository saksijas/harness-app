"""The usage census records capacity for Codex accounts too."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from hermes_orchestrator.codex_accounts import (
    CODEX_CAPACITY_MODEL,
    CodexAccountReading,
    CodexCapacity,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.profiles import ProfileConfig, ProfileHealth, ProfileRegistry
from hermes_orchestrator.usage_census import census_codex_accounts

NOW = datetime(2026, 9, 29, tzinfo=UTC)


class _Probe:
    def __init__(self, readings: dict[str, CodexAccountReading]) -> None:
        self._readings = readings

    def read(self, alias: str) -> CodexAccountReading:
        return self._readings[alias]


def test_codex_accounts_are_recorded_and_reported(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    Database.open(db_path).close()
    seats = ProfileRegistry(
        (
            ProfileConfig("max-a", tmp_path / "max-a"),
            ProfileConfig("codex-a", tmp_path / "codex-a", provider="codex"),
            ProfileConfig("codex-b", tmp_path / "codex-b", provider="codex"),
        )
    )
    probe = _Probe(
        {
            "codex-a": CodexAccountReading(
                ProfileHealth("codex-a", True, "eligible", NOW),
                CodexCapacity(capped=False, used_percent=12.0, resets_at=None),
            ),
            "codex-b": CodexAccountReading(
                ProfileHealth("codex-b", False, "not_logged_in", NOW), None
            ),
        }
    )

    rows = census_codex_accounts(seats, db_path=db_path, base_env={}, probe=probe)

    assert [(r["account"], r["status"], r["recorded"]) for r in rows] == [
        ("codex-a", "eligible", True),
        ("codex-b", "not_logged_in", False),
    ]
    database = Database.open(db_path)
    try:
        recorded = database.execute(
            "SELECT profile_alias, model, state, used_percent "
            "FROM profile_capacity_observations"
        ).fetchall()
    finally:
        database.close()
    assert [tuple(row) for row in recorded] == [
        ("codex-a", CODEX_CAPACITY_MODEL, "available", 12.0)
    ]


def test_no_codex_account_reads_and_writes_nothing(tmp_path: Path) -> None:
    seats = ProfileRegistry((ProfileConfig("max-a", tmp_path / "max-a"),))

    assert (
        census_codex_accounts(
            seats, db_path=tmp_path / "absent.db", base_env={}, probe=_Probe({})
        )
        == []
    )
    assert not (tmp_path / "absent.db").exists()
