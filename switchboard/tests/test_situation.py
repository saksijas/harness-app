"""050 Task 2: the "what is going on" card, built by Core from its own rows
(spec 2026-11-03-048-050 §5, D7, D11).

Failure modes, written before the code (AGENTS.md):
1. an error kind shows as its code (`rate_limit`) or an unknown kind breaks
   the card;
2. the failing command is the wrong call (an older error, a call of another
   run), is not cut, or a result with no call raises;
3. a stop's `by` is lost, or a stop from before 050 claims a `by`;
4. a composed task's card does not say which agent failed;
5. a paused task's card misses who paused it and why;
6. `done_so_far` grows without bound.
"""

import json

import pytest

from switchboard.compose import admit, notebook, records
from switchboard.core import situation, transcript
from switchboard.core.service import NotFound
from switchboard.workflow import control


@pytest.fixture
def cfg(config):
    config.settings.compose.enabled = True
    config.repos[0].github = "o/app"
    return config


def manual_run(core, title="Fix login", *, status="running"):
    task = core.create_task(title, "app", body="Make login work")
    run = core.create_run(task.id, "claude", "build", "claude-a", "/w", "sb/x")
    if status != "starting":
        core.set_run_status(run.id, status)
    return task.id, run.id


def tool(core, run_id, name, args, result, *, tid="tu_1", is_error=True):
    transcript.append(core, run_id, "tool_use", transcript.tool_body(args),
                      tool=name, tool_id=tid)  # fmt: skip
    transcript.append(core, run_id, "tool_result", transcript.tool_body(result),
                      tool_id=tid, is_error=is_error)  # fmt: skip


def test_error_words_table():
    assert situation.error_words("rate_limit") == "the account hit its limit"
    assert situation.error_words("auth") == "the account is logged out"
    assert situation.error_words("crash") == "the agent process crashed"
    assert situation.error_words("policy") == "a guard refused a command"
    assert situation.error_words("stalled") == "no output for a while"
    assert situation.error_words("weird_kind") == "it failed (weird_kind)"


def test_failing_command_codex_and_claude(core):
    _, run = manual_run(core)
    tool(core, run, "Bash", {"command": "ls"}, "ok", tid="a", is_error=False)
    tool(core, run, "Bash", {"command": "uv run pytest -q"},
         "1 failed\nExit code 1", tid="b")  # fmt: skip
    assert situation.failing_command(core, run) == ("uv run pytest -q", 1)
    _, codex = manual_run(core, "Codex")
    tool(core, codex, "commandExecution", {"command": ["bash", "-lc", "make"]},
         {"output": "boom", "exit_code": 2}, tid="c")  # fmt: skip
    assert situation.failing_command(core, codex) == ("bash -lc make", 2)


def test_failing_command_cut_and_orphan(core):
    _, run = manual_run(core)
    tool(core, run, "Bash", {"command": "x" * 500}, "Exit code 3")
    command, code = situation.failing_command(core, run)
    assert len(command) == 200 and code == 3
    _, orphan = manual_run(core, "Orphan")
    transcript.append(core, orphan, "tool_result", transcript.tool_body("no exit"),
                      tool_id="nope", is_error=True)  # fmt: skip
    assert situation.failing_command(core, orphan) == (None, None)
    _, none = manual_run(core, "None")
    assert situation.failing_command(core, none) == (None, None)


async def test_manual_failed_card(harness):
    core, manager = harness.core, harness.manager
    task = core.create_task("Fix login", "app")
    run = await manager.start_task(task.id)
    tool(core, run.id, "Bash", {"command": "pytest"}, "E   assert 1\nExit code 1")
    await manager.failed(run.id, "crash", "the CLI exited")
    got = situation.situation(core, task.id)
    why = got["why_stopped"]
    assert why["kind"] == "failed"
    assert "the agent process crashed" in why["text"]
    assert why["command"] == "pytest" and why["exit_code"] == 1
    assert got["subject_run_id"] == run.id
    assert got["doing_now"].startswith("Waiting for your answer")


async def test_stopped_by_each_and_unrecorded(harness):
    core, manager = harness.core, harness.manager
    for by in ("operator", "orchestrator", "core"):
        task = core.create_task(f"T {by}", "app")
        run = await manager.start_task(task.id)
        await manager.stop(run.id, by=by)
        why = situation.situation(core, task.id)["why_stopped"]
        assert why["kind"] == "stopped" and why["by"] == by, why
        assert why["at"]
    # a stop recorded before 050: no `by` in its event
    tid, rid = manual_run(core, "Old")
    core.set_run_status(rid, "stopped")
    why = situation.situation(core, tid)["why_stopped"]
    assert why["by"] is None
    assert why["text"] == "stopped (who stopped it was not recorded)"


def test_paused_composed_card(core, cfg):
    got = admit.admit_composed(
        core, cfg, title="Login", repo="app", goal="Users can log in",
        started_by="operator", origin="dashboard",
    )  # fmt: skip
    tid = got.task.id
    wf_id = records.get(core, tid).workflow_id
    record = {"by": "operator", "via": "web", "reason": "lunch", "at": core.now()}
    with core.tx():
        core.set_kv_tx(control.PAUSE_KV + wf_id, json.dumps(record))
    s = situation.situation(core, tid)
    assert s["kind"] == "composed"
    assert s["why_stopped"]["kind"] == "paused"
    assert s["why_stopped"]["by"] == "operator"
    assert "lunch" in s["why_stopped"]["text"]


def test_composed_agent_failed_card(core, cfg):
    got = admit.admit_composed(
        core, cfg, title="Login", repo="app", goal="Users can log in",
        started_by="operator", origin="dashboard",
    )  # fmt: skip
    parent = got.task.id
    child = core.create_task("build: Login", "app")
    run = core.create_run(child.id, "claude", "build", "claude-a", "/w", "b")
    with core.tx():
        records.insert_agent_tx(
            core, agent_id=child.id, task_id=parent, ordinal=1,
            capability="build", runtime="claude", account="claude-a",
            branch=f"sb/{child.id}", checkout_ref="0" * 40, state="stopped",
            brief_digest="d",
        )  # fmt: skip
        records.set_agent_run_tx(core, child.id, run.id)
        notebook.core_line_tx(
            core, parent, f"Agent {child.id} failed: crash (the CLI exited)"
        )
    tool(core, run.id, "Bash", {"command": "pytest"}, "Exit code 1")
    core.set_run_status(run.id, "failed", error_kind="crash")
    s = situation.situation(core, parent)
    why = s["why_stopped"]
    assert why["kind"] == "failed"
    assert why["text"].startswith(f"Failed at agent {child.id} (build)")
    assert "the agent process crashed" in why["text"]
    assert why["command"] == "pytest" and why["exit_code"] == 1
    assert s["subject_run_id"] == run.id
    # the agent's own child task shows the same failure
    assert situation.situation(core, child.id)["why_stopped"]["kind"] == "failed"


async def test_doing_now_running_and_waiting(harness):
    core, manager = harness.core, harness.manager
    task = core.create_task("Fix login", "app")
    run = await manager.start_task(task.id)
    core.record_event("run", run.id, "run.turn_source", source="operator")
    s = situation.situation(core, task.id)
    assert s["doing_now"].startswith("The agent is working (turn 1")
    assert s["why_stopped"] is None
    await manager.turn_finished(run.id, "done for now")
    assert "waits for a message" in situation.situation(core, task.id)["doing_now"]


def test_done_so_far_max_five(core, cfg):
    got = admit.admit_composed(
        core, cfg, title="Login", repo="app", goal="Users can log in",
        started_by="operator", origin="dashboard",
    )  # fmt: skip
    parent = got.task.id
    for i in range(1, 8):
        child = core.create_task(f"build {i}", "app")
        with core.tx():
            records.insert_agent_tx(
                core, agent_id=child.id, task_id=parent, ordinal=i,
                capability="build", runtime="claude", account=None,
                branch=f"sb/{child.id}", checkout_ref=None, state="done",
                brief_digest="d",
            )  # fmt: skip
    lines = situation.situation(core, parent)["done_so_far"]
    assert len(lines) == 5
    assert all("done" in ln for ln in lines)


def test_unknown_task(core):
    with pytest.raises(NotFound):
        situation.situation(core, "t_nope")
