"""INFRA-605 C onto A: rows SqliteFileStore wrote, read by A's real plan."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.milestone_store import (
    MilestoneMeta,
    SqliteFileStore,
    backend_ref,
    identity_digest,
    record_milestone,
)
from hermes_orchestrator.rehearsal import applied_digest
from tests.test_rehearsal_plan import (
    MANIFEST_NAME,
    PINNED,
    _applied_at,
    _change_phase_10,
    _plan,
)
from tests.test_rehearsal_plan import checkout as _checkout_fixture
from tests.test_rehearsal_plan import manifest as _manifest_fixture
from tests.test_rehearsal_plan import state as _state_fixture

checkout = _checkout_fixture
manifest = _manifest_fixture
state = _state_fixture


def _save_and_record(
    store: SqliteFileStore, state_dir: Path, payload: dict[str, Any], phase_index: int
) -> MilestoneMeta:
    phase = payload["chain"]["phases"][phase_index]
    meta = MilestoneMeta.build(
        manifest=MANIFEST_NAME,
        phase_index=phase_index,
        phase_name=phase["name"],
        key=phase["key"],
        applied=_applied_at(payload, phase_index),
        head_sha=payload["head_sha"],
        base_digest=payload["chain"]["base_digest"],
        created_at=f"2026-09-29T14:0{phase_index % 10}:00+00:00",
    )
    working = store.new_working(run_id="r1")
    assert working.path is not None
    working.path.parent.mkdir(parents=True, exist_ok=True)
    sqlite3.connect(working.path).close()
    saved = store.save(working, meta=meta)
    store.drop_working(working)
    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            record_milestone(connection, saved, ref=backend_ref(store, saved))
    finally:
        database.close()
    return saved


def test_plan_reads_rows_the_sqlite_store_wrote(
    capsys,
    state: Path,
    manifest: Path,
    checkout: Path,
    tmp_path: Path,
) -> None:
    store = SqliteFileStore(tmp_path / "milestones")
    baseline = _plan(capsys, state, manifest, checkout)
    saved = {n: _save_and_record(store, state, baseline, n - 1) for n in PINNED}

    database = Database.open(state / "state.db")
    try:
        row = database.execute(
            "SELECT milestone_id, applied_digest, chain_key, backend_ref, state "
            "FROM rehearsal_milestones WHERE phase_index = 4"
        ).fetchone()
    finally:
        database.close()
    meta = saved[5]
    assert row[0] == meta.milestone_id
    assert row[1] == applied_digest(meta.applied)
    assert row[2] == meta.key
    assert row[3] == f"{meta.milestone_id}.sqlite"
    assert row[4] == "ready"
    assert meta.milestone_id.startswith("milestone_04_")
    digest = identity_digest(
        phase_index=4,
        key=meta.key,
        applied=meta.applied,
        base_digest=meta.base_digest,
    )
    assert meta.milestone_id == f"milestone_04_{digest}"

    _change_phase_10(checkout)
    payload = _plan(capsys, state, manifest, checkout)

    assert payload["verdict"] == "resume"
    assert payload["resume_from"]["phase_index"] == 4
    assert payload["resume_from"]["milestone_id"] == meta.milestone_id
    assert payload["tails"] == {"db_migrations": []}
    # The store's own listing agrees with the ledger it mirrored.
    assert {m.milestone_id for m in store.list()} == {
        m.milestone_id for m in saved.values()
    }


def test_a_rejected_entry_has_no_ledger_row() -> None:
    reject = MilestoneMeta.reject("milestone_00_" + "0" * 40)
    with pytest.raises(ValueError):
        record_milestone(sqlite3.connect(":memory:"), reject, ref="x")


def test_a_resave_takes_over_the_row(
    capsys, state: Path, manifest: Path, checkout: Path, tmp_path: Path
) -> None:
    """A stale row re-saved by a later run is that run's: its run, head,
    kind, state and timestamps all move, not only size and state."""

    from dataclasses import replace

    store = SqliteFileStore(tmp_path / "milestones")
    payload = _plan(capsys, state, manifest, checkout)
    first = _save_and_record(store, state, payload, 0)
    database = Database.open(state / "state.db")
    try:
        with database.transaction() as connection:
            for run_id in ("run-old", "run-new"):
                connection.execute(
                    "INSERT INTO rehearsal_runs(run_id, manifest_name, "
                    "manifest_digest, checkout, mode, state, started_at) "
                    "VALUES (?, ?, 'd', 'c', 'refresh', 'running', 'now')",
                    (run_id, MANIFEST_NAME),
                )
            connection.execute(
                "UPDATE rehearsal_milestones SET state = 'stale', "
                "run_id = 'run-old' WHERE milestone_id = ?",
                (first.milestone_id,),
            )
            again = replace(
                first, head_sha="f" * 40, created_at="2026-09-30T00:00:00+00:00"
            )
            record_milestone(
                connection,
                again,
                ref=backend_ref(store, again),
                kind="green",
                run_id="run-new",
                now="2026-09-30T00:00:01+00:00",
            )
        row = database.execute(
            "SELECT kind, head_sha, run_id, state, created_at, updated_at "
            "FROM rehearsal_milestones WHERE milestone_id = ?",
            (first.milestone_id,),
        ).fetchone()
    finally:
        database.close()
    assert tuple(row) == (
        "green",
        "f" * 40,
        "run-new",
        "ready",
        "2026-09-30T00:00:00+00:00",
        "2026-09-30T00:00:01+00:00",
    )
