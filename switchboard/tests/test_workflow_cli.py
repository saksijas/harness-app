"""M5 Task 18: `switchboard workflow executor <wf_id> python` and the tick's
re-kick of a workflow parked on an executor problem (spec §7.4, E27).

The CLI is driven through `cli.main([...])` with a temp config dir against the
`world` fixture's database (the "daemon" holds it open, WAL, as in production).
`rekick_executor_waits` runs on `workflow_fixtures.world` with
`_executor_waits` filled by hand, plus one scenario where the wait is real: a
LangGraph workflow parked because its executor is missing, repaired, picked up
and advanced by Python.

Failure modes, written down before the code:
(1) the repair leaves a LangGraph workflow on LangGraph, or moves it without a
    `workflow.executor_changed` event (`by: operator`, `frm: langgraph`,
    `to: python`), or leaves `executor_version` set, or touches or removes the
    graph thread row (it stays), or exits non-zero, or does not say that the
    daemon picks it up within 10 s;
(2) a refusal (an effective uid that is not the state dir's owner, an unknown
    id, a workflow already on Python, a target other than `python`) exits 0 or
    anything but 2, prints more than one line or nothing, or writes a row (the
    events and workflows tables are compared before and after); a refusal by
    uid or for a missing database creates the database or any file in the
    state dir (S4: root-owned -wal/-shm); an id with terminal escapes is echoed
    raw;
(3) a workflow parked on `ExecutorUnavailable` is never kicked after the
    repair, or is kicked every tick (only once); a terminal one is kicked
    (it must be dropped), or stays in the table; a still-LangGraph one is
    dropped or kicked; a missing workflow raises or stays in the table; the
    method reads more than once per entry or writes anything; and after the
    repair the workflow is not actually advanced by Python;
(4) the tick does not call it, calls it before the caps, or calls it outside
    the tick's `try` so that a failure inside it stops the ticker (a failure
    must be logged like the rest of the tick and the next tick must run).
"""

import os
import sqlite3  # M5 final fix A
import time
from pathlib import Path

import pytest
import yaml

import switchboard.app as app_module
from switchboard.app import build
from switchboard.cli import main
from switchboard.runtimes.fake import FakeRuntime
from switchboard.workflow import executors, transitions
from switchboard.workflow import records as rec
from tests import workflow_fixtures
from tests.test_executors import (
    MISSING,
    lg_workflow,  # 031 Task 14: was lg_delivery
    spy_kicks,
)

world = workflow_fixtures.world
run_kind = workflow_fixtures.run_kind  # 031 Task 14: the kind Python advances

TARGET = "the daemon picks it up within 10 s"


def write_config(tmp_path: Path, *, db_path: Path, repo_path: Path) -> Path:
    d = tmp_path / "cfg-cli"
    d.mkdir(exist_ok=True)
    (d / "switchboard.yaml").write_text(
        yaml.safe_dump(
            {
                "db_path": str(db_path),
                "worktree_root": str(tmp_path / "wt-cli"),
                "tailscale_login": "me@example.com",
            }
        )
    )
    (d / "accounts.yaml").write_text(
        yaml.safe_dump(
            {
                "accounts": [
                    {
                        "alias": "claude-a",
                        "provider": "claude",
                        "config_dir": str(tmp_path / "ca-cli"),
                    }
                ]
            }
        )
    )
    (d / "repos.yaml").write_text(
        yaml.safe_dump(
            {"repos": [{"alias": "app", "path": str(repo_path), "github": "octo/app"}]}
        )
    )
    return d


@pytest.fixture
def cfg(world, tmp_path) -> Path:
    return write_config(
        tmp_path,
        db_path=world.config.settings.db_path,
        repo_path=world.config.repos[0].path,
    )


def run_cli(cfg: Path, *args: str) -> int:
    return main(["workflow", "executor", *args, "--config", str(cfg)])


def snapshot(world) -> dict:
    conn = world.core.conn
    return {
        "events": conn.execute("SELECT COUNT(*) FROM events").fetchone()[0],
        "workflows": [
            tuple(r)
            for r in conn.execute(
                "SELECT id, executor, executor_version, updated_at FROM workflows"
                " ORDER BY id"
            )
        ],
        "threads": [
            tuple(r)
            for r in conn.execute("SELECT * FROM graph_threads ORDER BY workflow_id")
        ],
    }


def one_line(text: str) -> str:
    assert text.count("\n") == 1 and text.endswith("\n"), repr(text)
    return text.rstrip("\n")


# --- (1) the repair ------------------------------------------------------------


async def test_the_repair_moves_a_langgraph_workflow_to_python(world, cfg, capsys):
    wf = lg_workflow(world)
    thread_before = snapshot(world)["threads"]
    assert thread_before, "the fixture has no graph thread"
    assert run_cli(cfg, wf, "python") == 0
    out = capsys.readouterr()
    assert out.out == (f"workflow {wf} now runs on the python executor; {TARGET}\n")
    assert out.err == ""
    row = rec.get_workflow(world.core, wf)
    assert (row.executor, row.executor_version) == ("python", None)
    (ev,) = [
        e
        for e in world.core.events_for("workflow", wf)
        if e["kind"] == "workflow.executor_changed"
    ]
    assert (ev["frm"], ev["to"], ev["by"]) == ("langgraph", "python", "operator")
    # the thread row stays (never delete anything)
    assert snapshot(world)["threads"] == thread_before
    assert rec.graph_thread(world.core, wf) is not None


# --- (2) the refusals ----------------------------------------------------------


def not_the_owner(monkeypatch) -> None:
    uid = os.stat(os.getcwd()).st_uid  # any directory this process owns
    monkeypatch.setattr(os, "geteuid", lambda: uid + 1)


@pytest.mark.parametrize("case", ["not_owner", "unknown", "python", "target"])
async def test_a_refusal_exits_2_with_one_line_and_writes_nothing(
    world, cfg, capsys, monkeypatch, case
):
    wf = lg_workflow(world)
    args = [wf, "python"]
    expect = ""
    if case == "not_owner":
        not_the_owner(monkeypatch)
        expect = "sudo -u"
    elif case == "unknown":
        args = ["wf_nope", "python"]
        expect = "wf_nope"
    elif case == "python":
        _, wf_py, _ = workflow_fixtures.kind_wf(world)  # 031 Task 14: on python
        args = [wf_py, "python"]
        expect = "already"
    else:
        args = [wf, "langgraph"]
        expect = "python"
    before = snapshot(world)
    assert run_cli(cfg, *args) == 2
    out = capsys.readouterr()
    assert out.out == ""
    assert expect in one_line(out.err)
    if case == "not_owner":
        assert f"switchboard workflow executor {wf} python" in out.err
        assert "daemon user" in out.err
    assert snapshot(world) == before
    row = rec.get_workflow(world.core, wf)
    assert row.executor == "langgraph"


def test_a_refusal_before_the_database_creates_nothing(tmp_path, capsys, monkeypatch):
    state = tmp_path / "state-fresh"
    state.mkdir()
    cfg = write_config(tmp_path, db_path=state / "sb.db", repo_path=tmp_path / "r")
    # an unknown id with no database: one line, and no database is made
    assert run_cli(cfg, "wf_nope", "python") == 2
    assert one_line(capsys.readouterr().err)
    assert list(state.iterdir()) == []
    # not the state dir's owner: refused before anything is opened
    not_the_owner(monkeypatch)
    assert run_cli(cfg, "wf_nope", "python") == 2
    assert "sudo -u" in one_line(capsys.readouterr().err)
    assert list(state.iterdir()) == []


async def test_an_id_with_terminal_escapes_is_not_echoed_raw(world, cfg, capsys):
    assert run_cli(cfg, "wf_\x1b[31m‮evil\r", "python") == 2
    err = capsys.readouterr().err
    assert "\x1b" not in err and "‮" not in err and "\r" not in err
    one_line(err)


# M5 final fix A
# (5) (product review P2-1) the repair's write stays in the WAL while the
#     daemon holds the database open, so doctor's immutable read (the
#     `graph threads` line) still shows the workflow on LangGraph right after
#     the repair and keeps telling the operator to run it.


def _graph_threads_line(cfg: Path) -> str:
    from switchboard.config import load_config
    from switchboard.workflow.graph import acceptance

    checks = acceptance.doctor_checks(
        load_config(cfg), environ={}, daemon_user="me", uid_of=None
    )
    (line,) = [c.detail for c in checks if c.name == "graph threads"]
    return line


async def test_doctor_sees_the_repair_while_the_daemon_holds_the_wal(
    world, cfg, capsys
):
    wf = lg_workflow(world)
    db = world.config.settings.db_path
    # doctor has seen the workflow on LangGraph (the daemon checkpointed)
    world.core.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    assert _graph_threads_line(cfg).startswith("1 active workflow on langgraph")
    # the daemon's connection (world.core.conn) stays open across the repair
    assert run_cli(cfg, wf, "python") == 0
    capsys.readouterr()
    assert _graph_threads_line(cfg).startswith("0 active workflows on langgraph")
    ro = sqlite3.connect(f"{db.absolute().as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        row = ro.execute(
            "SELECT executor, executor_version FROM workflows WHERE id = ?", (wf,)
        ).fetchone()
        changed = ro.execute(
            "SELECT count(*) FROM events WHERE subject_id = ?"
            " AND kind = 'workflow.executor_changed'",
            (wf,),
        ).fetchone()[0]
    finally:
        ro.close()
    assert tuple(row) == ("python", None)
    assert changed == 1


# end M5 final fix A


async def test_the_repair_command_is_one_way(world, cfg, capsys):
    wf = lg_workflow(world)
    assert run_cli(cfg, wf, "python") == 0
    capsys.readouterr()
    assert run_cli(cfg, wf, "python") == 2  # now already on python
    assert "already" in one_line(capsys.readouterr().err)


# --- (3) rekick_executor_waits --------------------------------------------------


async def test_a_repaired_workflow_is_kicked_once_and_a_parked_one_stays(world):
    wf = lg_workflow(world)
    kicked = spy_kicks(world)
    world.engine._executor_waits[wf] = "langgraph"
    assert world.engine.rekick_executor_waits() == []  # still LangGraph: parked
    assert kicked == [] and world.engine._executor_waits == {wf: "langgraph"}
    transitions.set_executor(world.core, wf, to="python", by="operator")
    assert world.engine.rekick_executor_waits() == [wf]
    assert kicked == [wf] and world.engine._executor_waits == {}
    assert world.engine.rekick_executor_waits() == []  # only once
    assert kicked == [wf]


async def test_a_terminal_or_missing_workflow_is_dropped_without_a_kick(world):
    done = lg_workflow(world, status="cancelled")
    parked = lg_workflow(world)
    kicked = spy_kicks(world)
    world.engine._executor_waits.update(
        {done: "langgraph", "wf_gone": "langgraph", parked: "langgraph"}
    )
    assert world.engine.rekick_executor_waits() == []
    assert kicked == []
    assert world.engine._executor_waits == {parked: "langgraph"}


async def test_the_rekick_reads_once_per_entry_and_writes_nothing(world):
    a, b = lg_workflow(world), lg_workflow(world)
    transitions.set_executor(world.core, b, to="python", by="operator")
    kicked = spy_kicks(world)
    world.engine._executor_waits.update({a: "langgraph", b: "langgraph"})
    before = snapshot(world)
    statements: list[str] = []
    world.core.conn.set_trace_callback(statements.append)
    try:
        assert world.engine.rekick_executor_waits() == [b]
    finally:
        world.core.conn.set_trace_callback(None)
    assert len(statements) == 2, statements
    assert all(s.lstrip().upper().startswith("SELECT") for s in statements)
    assert snapshot(world) == before and kicked == [b]


async def test_a_repair_unparks_a_workflow_the_executor_could_not_run(
    world, cfg, monkeypatch, capsys, run_kind
):
    monkeypatch.setitem(executors.EXECUTORS, "langgraph", MISSING)
    wf = lg_workflow(world)
    step = world.open_step(wf)
    await world.advance(wf)
    assert world.run_of(step.id) is None  # LangGraph unavailable: nothing ran
    assert world.engine._executor_waits == {wf: "langgraph"}
    assert "langgraph executor is not available" in world.engine.waiting_reason(wf)
    # a tick before the repair changes nothing
    assert world.engine.rekick_executor_waits() == []
    await world.engine.settle()
    assert world.run_of(step.id) is None
    assert run_cli(cfg, wf, "python") == 0
    capsys.readouterr()
    assert world.engine.rekick_executor_waits() == [wf]
    await world.engine.settle()
    assert world.run_of(step.id) is not None  # Python advanced it
    assert world.engine._executor_waits == {}
    assert "executor is not available" not in (world.engine.waiting_reason(wf) or "")
    assert world.engine.rekick_executor_waits() == []


# --- (4) the tick --------------------------------------------------------------


def test_the_tick_calls_the_rekick_after_the_caps_and_survives_its_failure(
    config, monkeypatch, caplog
):
    monkeypatch.setattr(app_module, "TICK_SECONDS", 0.01)
    app, _manager = build(config, runtimes={"claude": FakeRuntime()})
    engine = app.state.engine
    calls: list[str] = []
    real_budgets = engine.check_budgets

    async def budgets():
        calls.append("budgets")
        return await real_budgets()

    def rekick():
        calls.append("rekick")
        if calls.count("rekick") == 1:
            raise RuntimeError("rekick exploded")
        return []

    monkeypatch.setattr(engine, "check_budgets", budgets)
    monkeypatch.setattr(engine, "rekick_executor_waits", rekick)
    from fastapi.testclient import TestClient

    with TestClient(app):
        deadline = time.monotonic() + 5
        while calls.count("rekick") < 4 and time.monotonic() < deadline:
            time.sleep(0.01)
    assert calls.count("rekick") >= 4, calls  # the failure did not stop the ticker
    assert "rekick exploded" in caplog.text
    pairs = len(calls) // 2
    assert calls[: pairs * 2] == ["budgets", "rekick"] * pairs, calls  # after the caps
