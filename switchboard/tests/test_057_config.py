"""057 Task 1: the wake-cost switches (each defaults to the new behaviour)
and migration 40 (`compose_waits.wake`, `compose_waits.cont`).

Ways it can fail: a switch defaults to the old path; a 39 database loses
its armed waits; `Wait.from_row` cannot read a row with the new columns."""

import sqlite3

from switchboard.compose.records import Wait
from switchboard.config import ComposeSettings, Settings
from switchboard.core import migrations
from switchboard.core.migrations import LATEST_VERSION, migrate, schema_version
from switchboard.core.store import SCHEMA


def test_switches_default_to_the_new_behaviour():
    c = ComposeSettings()
    assert c.wake_coalesce_s == 90
    assert c.wake_skip_routine is True
    assert c.limit_quiet is True
    assert c.wake_rewake_s == 60
    assert c.max_wakes_per_hour == 6
    assert c.wake_slim is True
    fields = Settings.model_fields
    assert fields["orchestrator_wake_model"].default == "claude-sonnet-5-5"


def test_switches_can_be_turned_back():
    c = ComposeSettings(
        wake_coalesce_s=0, wake_skip_routine=False, limit_quiet=False,
        wake_rewake_s=0, max_wakes_per_hour=0, wake_slim=False,
    )  # fmt: skip
    assert (c.wake_coalesce_s, c.max_wakes_per_hour, c.wake_rewake_s) == (0, 0, 0)


def _at(tmp_path, version: int) -> sqlite3.Connection:
    conn = sqlite3.connect(tmp_path / "s.db", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    migrate(conn, [m for m in migrations.MIGRATIONS if m[0] <= version])
    return conn


def test_migration_40_adds_the_wait_flags(tmp_path):
    assert LATEST_VERSION >= 40  # 042: 41 follows
    conn = _at(tmp_path, 39)
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute(
        "INSERT INTO compose_waits(id, task_id, until, deadline, armed_by)"
        " VALUES ('cw_1', 't_1', 'all_idle', 'd', 'core')"
    )
    migrate(conn)
    assert schema_version(conn) == LATEST_VERSION
    row = conn.execute("SELECT * FROM compose_waits").fetchone()
    wait = Wait.from_row(row)
    assert (wait.wake, wait.cont) == (0, 0)
