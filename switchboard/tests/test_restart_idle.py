"""The restart's idle predicate in isolation (core/restart.Restarter.busy).

Ways it could fail, written down before the code:
1. a restart while a run is mid-turn (`starting` or `running`);
2. a restart while a Core step holds its workflow (freeze, validate,
   publish running);
3. a restart while a host command runs, or while an account move is in
   flight;
4. a run waiting on a question, an idle run or a finished one counts as
   busy (the restart would wait forever: M4R recovery resumes those);
5. the busy list names nothing the operator can recognise.
"""

from types import SimpleNamespace

from switchboard.core import restart
from switchboard.core.service import Core
from switchboard.core.store import connect


def world(tmp_path, config):
    core = Core(connect(tmp_path / "db.sqlite"))
    manager = SimpleNamespace(core=core, config=config, _moving=set(), _opening={})
    hosts = SimpleNamespace(running=None)
    return core, manager, restart.Restarter(core, config, manager, hosts=hosts)


def run_with(core, status: str):
    task = core.create_task("t", "app")
    run = core.create_run(task.id, "claude", "build", "claude-a", "/w", "b")
    core.set_run_status(run.id, status)
    return run


def test_idle_states_are_not_busy(tmp_path, config) -> None:
    core, _, r = world(tmp_path, config)
    for status in ("waiting", "idle", "done", "failed", "stopped"):
        run_with(core, status)
    assert r.busy() == []


def test_live_runs_are_busy(tmp_path, config) -> None:
    core, _, r = world(tmp_path, config)
    a = run_with(core, "running")
    b = run_with(core, "starting")
    got = r.busy()
    assert any(a.id in x for x in got) and any(b.id in x for x in got)


def test_core_steps_moves_and_host_commands_are_busy(tmp_path, config) -> None:
    core, manager, r = world(tmp_path, config)
    core.conn.execute("PRAGMA foreign_keys=OFF")  # a bare step row, no workflow
    with core.tx():
        core.conn.execute(
            "INSERT INTO workflow_steps (id, workflow_id, seq, kind, state,"
            " input_json, created_at) VALUES ('st_v', 'wf_x', 1, 'validate',"
            " 'running', '{}', '2026-10-22T00:00:00+00:00')"
        )
    assert any("validate" in x for x in r.busy())
    with core.tx():
        core.conn.execute("UPDATE workflow_steps SET state = 'done'")
    assert r.busy() == []
    manager._moving.add("r_moving")
    assert any("r_moving" in x for x in r.busy())
    manager._moving.clear()
    r.hosts.running = "hc_1"
    assert any("hc_1" in x for x in r.busy())
