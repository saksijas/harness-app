"""INFRA-605 slice C: SqliteFileStore and the retention planner, on real files."""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest

from hermes_orchestrator import refusals
from hermes_orchestrator.milestone_store import (
    GIB,
    MILESTONE_CONFLICT,
    MILESTONE_VANISHED,
    MilestoneMeta,
    MilestoneStoreRefused,
    SqliteFileStore,
    plan_retention,
)

MIGRATIONS = (("0140_a.sql", "d" * 64), ("0141_b.sql", "e" * 64))
BASE = "ab" * 32


def _key(label: str) -> str:
    return hashlib.sha256(label.encode()).hexdigest()


def _meta(
    phase: int = 1,
    *,
    key: str | None = None,
    applied: tuple[tuple[str, str], ...] = MIGRATIONS[:1],
    manifest: str = "harness-state-rehearsal",
    created_at: str = "2026-09-29T00:00:00+00:00",
) -> MilestoneMeta:
    return MilestoneMeta.build(
        manifest=manifest,
        phase_index=phase,
        phase_name=f"phase-{phase}",
        key=key or _key(f"k{phase}"),
        applied={"state_migrations": applied},
        head_sha="c" * 40,
        base_digest=BASE,
        created_at=created_at,
    )


def _write_db(path: Path, value: str, *, wal: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    if wal:
        connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("CREATE TABLE IF NOT EXISTS marker (value TEXT)")
    connection.execute("DELETE FROM marker")
    connection.execute("INSERT INTO marker VALUES (?)", (value,))
    connection.commit()
    connection.close()


def _read_db(path: Path) -> str:
    connection = sqlite3.connect(path)
    try:
        return connection.execute("SELECT value FROM marker").fetchone()[0]
    finally:
        connection.close()


def _snapshot(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()
    }


@pytest.fixture
def store(tmp_path: Path) -> SqliteFileStore:
    return SqliteFileStore(tmp_path / "milestones")


def test_save_restore_and_list(store: SqliteFileStore) -> None:
    working = store.new_working(run_id="run_1")
    assert working.path is not None
    _write_db(working.path, "after-phase-1", wal=True)
    meta = _meta()

    saved = store.save(working, meta=meta)

    assert saved.state == "ready" and saved.size_bytes > 0
    assert (store.root / f"{meta.milestone_id}.sqlite").is_file()
    assert (store.root / f"{meta.milestone_id}.meta.json").is_file()
    assert not list(store.root.glob(".tmp_*"))
    assert [m.identity() for m in store.list()] == [meta.identity()]
    assert store.usage_bytes() >= saved.size_bytes

    # A later run restores the milestone into its own working copy.
    later = store.new_working(run_id="run_2")
    assert later.path is not None
    _write_db(later.path, "garbage", wal=True)
    stale_wal = Path(f"{later.path}-wal")
    stale_wal.write_bytes(b"not a wal")
    store.restore(saved, working=later)
    assert not stale_wal.exists()
    assert not Path(f"{later.path}-shm").exists()
    assert _read_db(later.path) == "after-phase-1"

    store.drop_working(later)
    assert not later.path.parent.exists()


def test_save_replay_is_a_no_op(store: SqliteFileStore) -> None:
    working = store.new_working(run_id="run_1")
    assert working.path is not None
    _write_db(working.path, "one")
    first = store.save(working, meta=_meta())
    before = _snapshot(store.root)

    _write_db(working.path, "two")  # same key => same content by definition
    again = store.save(working, meta=_meta())

    assert again.identity() == first.identity()
    after = _snapshot(store.root)
    assert {k: v for k, v in after.items() if "lane_" not in k} == {
        k: v for k, v in before.items() if "lane_" not in k
    }


def test_interrupted_save_converges_on_replay(store: SqliteFileStore) -> None:
    working = store.new_working(run_id="run_1")
    assert working.path is not None
    _write_db(working.path, "one")
    meta = _meta()
    store.root.mkdir(parents=True, exist_ok=True)
    # Crash after the database rename, before the sidecar rename.
    (store.root / f"{meta.milestone_id}.sqlite").write_bytes(b"partial")
    (store.root / f".tmp_{meta.milestone_id}.meta.json").write_text("{}")
    assert [m.state for m in store.list()] == ["tmp", "reject"]

    saved = store.save(working, meta=meta)

    assert saved.state == "ready"
    assert [m.state for m in store.list()] == ["ready"]


def test_restore_of_a_vanished_milestone_refuses(store: SqliteFileStore) -> None:
    working = store.new_working(run_id="run_1")
    assert working.path is not None
    _write_db(working.path, "one")
    meta = store.save(working, meta=_meta())
    store.drop(meta)
    store.drop(meta)  # replay of a drop is a no-op
    target = store.new_working(run_id="run_2")
    assert target.path is not None

    with pytest.raises(MilestoneStoreRefused) as caught:
        store.restore(meta, working=target)

    assert caught.value.code == MILESTONE_VANISHED
    assert MILESTONE_VANISHED in refusals.REFUSALS
    assert not target.path.exists()


def test_conflicting_milestone_refuses_with_zero_writes(
    store: SqliteFileStore,
) -> None:
    working = store.new_working(run_id="run_1")
    assert working.path is not None
    _write_db(working.path, "one")
    store.save(working, meta=_meta(manifest="first"))
    before = _snapshot(store.root)

    with pytest.raises(MilestoneStoreRefused) as caught:
        store.save(working, meta=_meta(manifest="second"))
    assert caught.value.code == MILESTONE_CONFLICT

    # An unreadable sidecar is a conflict too, never overwritten.
    other = _meta(phase=2)
    (store.root / f"{other.milestone_id}.sqlite").write_bytes(b"x")
    (store.root / f"{other.milestone_id}.meta.json").write_text("not json")
    snapshot = _snapshot(store.root)
    with pytest.raises(MilestoneStoreRefused) as caught:
        store.save(working, meta=other)
    assert caught.value.code == MILESTONE_CONFLICT
    assert _snapshot(store.root) == snapshot
    assert {k: v for k, v in snapshot.items() if k in before} == before
    assert MILESTONE_CONFLICT in refusals.REFUSALS


def test_restore_refuses_a_milestone_with_another_identity(
    store: SqliteFileStore,
) -> None:
    working = store.new_working(run_id="run_1")
    assert working.path is not None
    _write_db(working.path, "one")
    store.save(working, meta=_meta(manifest="first"))
    target = store.new_working(run_id="run_2")
    with pytest.raises(MilestoneStoreRefused) as caught:
        store.restore(_meta(manifest="second"), working=target)
    assert caught.value.code == MILESTONE_CONFLICT


def test_capture_base_reads_only_and_restores(
    store: SqliteFileStore, tmp_path: Path
) -> None:
    from datetime import UTC, datetime

    live = tmp_path / "live" / "state.db"
    _write_db(live, "base", wal=True)
    before = live.read_bytes()

    key = store.capture_base(live, now=datetime(2026, 9, 1, tzinfo=UTC))
    assert live.read_bytes() == before
    assert store.current_base(live) == (key, datetime(2026, 9, 1, tzinfo=UTC))
    assert store.current_base(tmp_path / "other.db") is None
    assert not [p for p in store.root.iterdir() if p.name.startswith(".tmp_")]

    working = store.new_working(run_id="run_1")
    assert working.path is not None
    store.restore_base(base_digest=key, working=working)
    assert _read_db(working.path) == "base"
    with pytest.raises(MilestoneStoreRefused) as caught:
        store.restore_base(base_digest="cd" * 32, working=working)
    assert caught.value.code == MILESTONE_VANISHED


def test_a_recapture_of_changed_state_is_a_new_current_base(
    store: SqliteFileStore, tmp_path: Path
) -> None:
    from datetime import UTC, datetime

    live = tmp_path / "live" / "state.db"
    _write_db(live, "one", wal=False)
    first = store.capture_base(live, now=datetime(2026, 9, 1, tzinfo=UTC))
    _write_db(live, "two", wal=False)
    second = store.capture_base(live, now=datetime(2026, 9, 9, tzinfo=UTC))

    assert first != second
    assert store.current_base(live) == (second, datetime(2026, 9, 9, tzinfo=UTC))
    assert store.base_keys() == {first, second}
    store.drop_base(first)
    assert store.base_keys() == {second}
    assert store.base_bytes() == store._base(second).stat().st_size + len(
        store._base_sidecar(second).read_bytes()
    )


# -- retention ---------------------------------------------------------------------


def _sized(meta: MilestoneMeta, gib: float) -> MilestoneMeta:
    from dataclasses import replace

    return replace(meta, size_bytes=int(gib * GIB))


HEAD_SETS = {"state_migrations": MIGRATIONS}
COSTS = {1: 100, 2: 10, 3: 10, 4: 500, 5: 10}


def _plan(milestones, **overrides):
    head_keys = {index: _key(f"k{index}") for index in range(1, 6)}
    arguments = dict(
        head_keys=head_keys,
        head_sets=HEAD_SETS,
        costs=COSTS,
        max_total_bytes=100 * GIB,
        keep_last=None,
        min_free_gib=10,
        disk_free_gib=50.0,
        yellow_disk_gib=12,
        reclaim_disk_margin_gib=3,
        new_size_bytes=None,
    )
    arguments["reclaim_margin_gib"] = arguments.pop("reclaim_disk_margin_gib")
    arguments.update(overrides)
    return plan_retention(milestones, **arguments)


def test_retention_order_rejects_stale_budget_keep_last() -> None:
    reject = MilestoneMeta.reject("milestone_09_" + "0" * 40)
    tmp = MilestoneMeta.reject(".tmp_x.sqlite", state="tmp")
    stale_key = _sized(_meta(2, key=_key("old")), 1)
    rewritten = _sized(_meta(3, applied=(("0140_a.sql", "f" * 64),)), 1)
    cheap = _sized(_meta(2, created_at="2026-09-29T01:00:00+00:00"), 4)
    valuable = _sized(_meta(4), 4)
    first = _sized(_meta(1, applied=()), 4)

    plan = _plan(
        [reject, tmp, stale_key, rewritten, cheap, valuable, first],
        max_total_bytes=9 * GIB,
    )

    reasons = [(d.meta.milestone_id, d.reason) for d in plan.drops]
    assert reasons[:4] == [
        (reject.milestone_id, "reject"),
        (tmp.milestone_id, "reject"),
        (stale_key.milestone_id, "stale"),
        (rewritten.milestone_id, "stale"),
    ]
    # Budget: 12 GiB > 9; lowest cost_saved/size goes first (phase 1: 100/4).
    assert reasons[4:] == [(first.milestone_id, "budget")]
    assert {m.milestone_id for m in plan.kept} == {
        cheap.milestone_id,
        valuable.milestone_id,
    }

    capped = _plan([cheap, valuable, first], keep_last=1)
    assert [d.reason for d in capped.drops] == ["keep_last", "keep_last"]
    assert [m.milestone_id for m in capped.kept] == [valuable.milestone_id]


def test_a_lane_retention_keeps_what_its_chain_cannot_match() -> None:
    """Lane mode: another chain's milestones are not stale to a lane; only
    rejects and the byte budget drop."""

    tmp = MilestoneMeta.reject(".tmp_x.sqlite", state="tmp")
    mainline = _sized(_meta(2, key=_key("mainline")), 1)
    other_lane = _sized(_meta(3, key=_key("other")), 1)

    plan = _plan([tmp, mainline, other_lane], drop_stale=False)
    assert [(d.meta.milestone_id, d.reason) for d in plan.drops] == [
        (tmp.milestone_id, "reject")
    ]
    over = _plan([mainline, other_lane], drop_stale=False, max_total_bytes=GIB)
    assert [d.reason for d in over.drops] == ["budget"]


def test_retention_ties_drop_the_oldest_first() -> None:
    older = _sized(_meta(2, created_at="2026-09-01T00:00:00+00:00"), 1)
    newer = _sized(
        _meta(2, applied=MIGRATIONS, created_at="2026-09-02T00:00:00+00:00"), 1
    )
    plan = _plan([newer, older], keep_last=1)
    assert [d.meta.milestone_id for d in plan.drops] == [older.milestone_id]


def test_retention_never_drops_a_protected_milestone() -> None:
    stale = _sized(_meta(2, key=_key("old")), 50)
    plan = _plan(
        [stale], protected=frozenset({stale.milestone_id}), max_total_bytes=GIB
    )
    assert plan.drops == ()


def test_retention_skips_the_save_without_a_fresh_disk_reading() -> None:
    kept = _sized(_meta(1), 4)
    plan = _plan([kept], disk_free_gib=None, new_size_bytes=4 * GIB, keep_last=1)
    assert plan.save_allowed is False
    assert plan.skip_reason == "no_fresh_disk_reading"
    # Without the save there is nothing to make room for.
    assert plan.drops == ()


def test_retention_disk_floor_uses_yellow_plus_margin() -> None:
    plan = _plan([], disk_free_gib=20.0, new_size_bytes=4 * GIB, min_free_gib=10)
    # floor = max(10, 12 + 3) = 15; 20 - 4 = 16 > 15
    assert plan.floor_gib == 15 and plan.save_allowed
    tight = _plan([], disk_free_gib=18.0, new_size_bytes=4 * GIB, min_free_gib=10)
    assert not tight.save_allowed and tight.skip_reason == "disk_floor"
    manifest_floor = _plan(
        [], disk_free_gib=50.0, new_size_bytes=4 * GIB, min_free_gib=48
    )
    assert manifest_floor.floor_gib == 48 and manifest_floor.skip_reason == "disk_floor"


def test_retention_counts_freed_space_toward_the_floor() -> None:
    stale = _sized(_meta(2, key=_key("old")), 5)
    plan = _plan([stale], disk_free_gib=18.0, new_size_bytes=4 * GIB)
    # 18 + 5 freed - 4 = 19 > 15
    assert plan.save_allowed
    assert [d.reason for d in plan.drops] == ["stale"]


def test_retention_skips_a_save_the_budget_cannot_hold() -> None:
    protected = _sized(_meta(1), 8)
    plan = _plan(
        [protected],
        protected=frozenset({protected.milestone_id}),
        max_total_bytes=10 * GIB,
        new_size_bytes=4 * GIB,
    )
    assert not plan.save_allowed and plan.skip_reason == "budget"
