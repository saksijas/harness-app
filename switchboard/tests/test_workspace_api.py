"""workspace Task 3: a session's one state word (spec 2026-10-28-workspace-ui
§2.2) and the session facts the tree derives from Core's rows.

Failure modes, written before the code (AGENTS.md):
1. A run with a pending question reads as running or failed (the operator
   is not told it needs them); a `waiting` status without a question reads
   as anything but waiting.
2. A running run with no output past the heartbeat's quiet threshold reads
   as running (Orca's honest "No recent update" is lost), or a fresh one
   reads as quiet; the threshold is off by one (at the threshold is quiet).
3. `starting` is not running; `idle`, `failed`, `done`, `stopped` are not
   their words; an ended run with a stale question reads as waiting.
4. The quiet minutes come from the run's last activity when the heartbeat
   has its own (newer) reading, or a run with no heartbeat has no minutes.
5. The permission mode ignores the run's own full-access or
   skip-permissions event, or calls a Codex run "asks".
6. The last line is a hidden or empty message, carries markup or a secret,
   or is another run's.
"""

from datetime import timedelta

import pytest

from switchboard.core.service import Core
from switchboard.core.store import connect, iso
from switchboard.web.workspace_api import (
    last_line,
    permission_mode,
    session_state,
    state_word,
)


@pytest.mark.parametrize(
    ("status", "pending", "quiet", "word"),
    [
        ("starting", False, 0, "running"),
        ("running", False, 19, "running"),
        ("running", False, 20, "quiet"),
        ("running", False, None, "running"),
        ("running", True, 30, "waiting"),
        ("waiting", False, 0, "waiting"),
        ("idle", False, 99, "idle"),
        ("idle", True, 0, "waiting"),
        ("failed", False, 0, "failed"),
        ("failed", True, 0, "waiting"),
        ("done", False, 0, "ended"),
        ("stopped", True, 0, "ended"),
    ],
)
def test_one_word_per_state(status, pending, quiet, word):
    assert state_word(status, pending, quiet, quiet_after=20) == word


@pytest.fixture
def core(tmp_path) -> Core:
    return Core(connect(tmp_path / "db.sqlite"))


def _run(core: Core, runtime: str = "claude", status: str = "running") -> str:
    task = core.create_task("t", "app")
    run_id = core.create_run(task.id, runtime, "build", "a", "/w", "b").id
    core.set_run_status(run_id, status)
    return run_id


def test_quiet_minutes_prefer_the_heartbeat_reading(core):
    run_id = _run(core)
    now = core.clock()
    with core.tx():
        core.conn.execute(
            "UPDATE runs SET last_activity_at = ? WHERE id = ?",
            (iso(now - timedelta(minutes=45)), run_id),
        )
    run = core.get_run(run_id)
    assert session_state(run, False, None, now=now, quiet_after=20) == ("quiet", 45)
    assert session_state(run, False, 3, now=now, quiet_after=20) == ("running", 3)
    ended = core.get_run(_run(core, status="done"))
    assert session_state(ended, False, None, now=now, quiet_after=20) == ("ended", None)


def test_the_permission_mode_reads_the_runs_own_events(core):
    plain, skips, full = _run(core), _run(core), _run(core)
    codex = _run(core, runtime="codex")
    core.record_event("run", skips, "run.runtime.skip_permissions", on=True)
    core.record_event("run", full, "run.runtime.full_access", on=True)
    core.record_event("run", full, "run.runtime.skip_permissions", on=True)
    got = {
        r: permission_mode(core, core.get_run(r)) for r in (plain, skips, full, codex)
    }
    assert got == {
        plain: "asks",
        skips: "skips",
        full: "full_access",
        codex: "sandboxed",
    }


def test_the_last_line_is_the_newest_message_that_shows(core):
    run_id, other = _run(core), _run(core)
    token = "".join(("gh", "p_", "K" * 36))
    core.record_run_message(run_id, f"<b>Fixed</b> it with {token}\nsecond line")
    core.record_run_message(run_id, "   \n\n")
    core.record_run_message(other, "not mine")
    line = last_line(core, run_id)
    assert line.startswith("Fixed it with")
    assert token not in line and "<b>" not in line and "second" not in line
    assert last_line(core, _run(core)) == ""
