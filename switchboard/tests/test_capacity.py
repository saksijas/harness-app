from datetime import timedelta

import pytest

from switchboard.core import capacity
from switchboard.core.service import Core
from switchboard.core.store import connect


@pytest.fixture
def core(tmp_path, config):
    c = Core(connect(tmp_path / "db.sqlite"))
    capacity.sync_accounts(c, config.accounts)
    return c


def busy(core, account):
    t = core.create_task("T", "app")
    return core.create_run(t.id, "claude", "build", account, "/wt", "b")


def test_pick_free_account_in_alias_order(core):
    assert capacity.pick_account(core, "claude") == "claude-a"
    busy(core, "claude-a")
    assert capacity.pick_account(core, "claude") == "claude-b"
    busy(core, "claude-b")
    assert capacity.pick_account(core, "claude") is None
    assert capacity.pick_account(core, "codex") is None


def test_idle_run_frees_account(core):
    run = busy(core, "claude-a")
    core.set_run_status(run.id, "idle")
    assert capacity.pick_account(core, "claude") == "claude-a"


def test_cooldown_and_unusable_skip(core):
    capacity.set_cooldown(core, "claude-a", core.clock() + timedelta(minutes=5))
    capacity.mark_unusable(core, "claude-b")
    assert capacity.pick_account(core, "claude") is None


def test_expired_cooldown_is_usable_again(core):
    capacity.set_cooldown(core, "claude-a", core.clock() - timedelta(minutes=1))
    assert capacity.pick_account(core, "claude") == "claude-a"


def test_sync_keeps_usable_and_cooldown(core, config):
    capacity.mark_unusable(core, "claude-a")
    capacity.set_cooldown(core, "claude-b", core.clock() + timedelta(minutes=5))
    capacity.sync_accounts(core, config.accounts)
    assert capacity.pick_account(core, "claude") is None
    n = core.conn.execute("SELECT COUNT(*) AS n FROM accounts").fetchone()["n"]
    assert n == len(config.accounts)


def test_state_changes_write_events(core):
    capacity.set_cooldown(core, "claude-a", core.clock() + timedelta(minutes=5))
    capacity.mark_unusable(core, "claude-b")
    rows = core.conn.execute(
        "SELECT subject_id, kind FROM events WHERE subject_type = 'account'"
        " ORDER BY id"
    ).fetchall()
    assert [(r["subject_id"], r["kind"]) for r in rows] == [
        ("claude-a", "account.cooldown"),
        ("claude-b", "account.unusable"),
    ]


def test_global_slot(core):
    assert capacity.has_global_slot(core, 1)
    busy(core, "claude-a")
    assert not capacity.has_global_slot(core, 1)


def test_next_queued_by_position(core):
    assert capacity.next_queued_task(core) is None
    core.create_task("draft", "app")
    a = core.create_task("A", "app", queued=True)
    b = core.create_task("B", "app", queued=True)
    core.reorder_queue([b.id, a.id])
    assert capacity.next_queued_task(core).id == b.id
