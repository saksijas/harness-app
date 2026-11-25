"""Orchestrator tools as plain functions against a real RunManager + FakeRuntime.

Failure modes pinned here:
1. An `answer_question` (or any answering) tool slips into the list, so the
   orchestrator could answer permissions, approvals, decisions or failures.
2. `create_task` in an unknown repo, or for a runtime other than claude (no
   Codex runtime in M2), creates a task that can never start.
3. `start_run` on a task that already has a live, failed or idle run creates a
   second run in the same worktree; `start_run` on a closed task or a
   non-claude task starts anyway.
4. A tool raises instead of returning an error result (missing argument,
   wrong type, NotFound, RunClosed, ValueError, an unexpected exception): the
   model sees a protocol error and retries blindly.
5. `interrupt_run` on an idle or stopped run calls into a closed session.
6. Orchestrator follow-ups are recorded as `[operator]` in the run transcript.
7. `reorder_queue` given a string iterates its characters as task ids.
8. A tool reaches SQLite directly instead of going through Core/RunManager.
9. A tool's input schema accepts unknown keys, or the SDK rewrites it.
10. `send_to_run` on a failed run resumes it with orchestrator text (an implicit
    "retry" of the user's failure question); `send_to_run`/`interrupt_run` on a
    waiting run, or one with a pending question, steers or interrupts a worker
    blocked on a question only the user may answer.
11. Oversize titles, bodies or messages are accepted (schema without maxLength,
    or the limit not enforced on direct calls).
12. `stop_run` or `close_task` on a run (or a task with a run) that has a
    pending question cancels that question, after which `start_run` restarts
    the task: a retry around the user's failure question (ruling final #1).
"""

import asyncio
import inspect
import json

import pytest

from switchboard.core import capacity
from switchboard.core.runs import RunClosed
from switchboard.orchestrator import tools as tools_module
from switchboard.orchestrator.policy import MCP_PREFIX
from switchboard.orchestrator.tools import (
    TOOL_SPECS,
    OrchestratorTools,
    allowed_tool_names,
    build_server,
)
from tests.workflow_fixtures import user_wake_context

TOOL_NAMES = [
    "status", "create_task", "reorder_queue", "start_run", "send_to_run",
    "interrupt_run", "stop_run", "close_task", "reply_to_user",
    # M4 Task 16: the delivery tools (spec §10.4, §11.4). 031 Task 14, a
    # deliberate change: create_delivery and deliver_linear_issue went with
    # Deliver (open_task starts the work, its `issue` an issue's).
    "answer_question", "escalate_question",
    # M4b Task 13, a deliberate change: read-only stack reviews.
    "create_stack_review", "rerun_stack_review",
    # yolo mode, a deliberate change: proposes a grant; never grants one.
    "propose_grant",
    # config changes, a deliberate change: Core changes settings on request.
    "change_config",
    # P2 Task 5, a deliberate change: Core's PR watch.
    "watch_pr", "pr_watch_status",
    # P2b Task 8: deliver_github_issue went with Deliver (031 Task 14).
    # Orchestrator repo tools, a deliberate change: Core syncs and reads.
    "sync_repo", "github_read",
    # Orchestrator control, a deliberate change: pause, notes, timings (031
    # Task 14: amend_delivery went with Deliver).
    "pause_delivery", "resume_delivery",
    "retry_task", "resume_task", "start_over_task",  # 050 Task 9
    "read_task_notes", "progress",
    # Orchestrator push_branch, a deliberate change: Core pushes a task's
    # committed sb/ branch.
    "push_branch",
    # 031 Task 2, a deliberate change: a composed task's notebook.
    "note", "notebook_read",
    # end 031 Task 2
    # 031 Task 3, a deliberate change: a composed task's operator questions.
    "request_plan_approval", "ask_operator",
    # end 031 Task 3
    # 031 Task 4, a deliberate change: a composed task from chat, a Linear read.
    "open_task", "linear_read",
    # end 031 Task 4
    # 031 Task 5, a deliberate change: Core opens the PR and ends the task.
    "open_pr", "finish",
    # end 031 Task 5
    # 031 Task 6, a deliberate change: a composed task's agents.
    "spawn_agent", "message_agent", "stop_agent",
    # end 031 Task 6
    # 031 Task 7, a deliberate change: a wake when a composed task's agents
    # are idle, or at a deadline.
    "wait_for",
    # end 031 Task 7
    # fullaccess, a deliberate change: the operator's chores and Core's
    # integration status.
    "host_command", "trust_git_config", "restart_daemon", "integrations_status",
    "github_prs",
    # end fullaccess
    # 041, a deliberate change: Core clones and registers a repo the daemon
    # can push to, on the operator's message.
    "add_repo",
    # end 041
    # orchestrator first, a deliberate change: Core fetches into its own refs,
    # GETs a registered repo's API, and copies a file into an agent checkout
    "fetch_ref", "gh_api", "place_file",
    # end orchestrator first
    # 049 Task 7, a deliberate change: Core drafts an MCP install or removal
    # on the operator's message; the operator approves it on the card.
    "install_mcp", "remove_mcp",
    # end 049 Task 7
    # 034 Task 5, a deliberate change: a gate check's result on the operator's
    # message.
    "record_gate_result",
    # end 034 Task 5
    # 052 Task 5, a deliberate change: crew's controls on the operator's message
    "crew_drain", "crew_undrain", "crew_stop_all",
    # end 052 Task 5
    # direct mode, a deliberate change: a composed task's plan waived on the
    # operator's message
    "waive_plan",
    # end direct mode
    # 032 Task 2, a deliberate change: a link queued for the Research Scout on
    # the operator's message
    "queue_study",
    # end 032 Task 2
    # 088 T15, a deliberate change: the hosted crew loops' pause, stop and
    # resume on the operator's message
    "crew_host_pause", "crew_host_stop", "crew_host_resume",
    # end 088 T15
    # 088 T17, a deliberate change: the crew view's stored reads (ungated)
    "crew_loops", "crew_fleet", "crew_needs",
    # end 088 T17
    # 091 Task 7, a deliberate change: the jam's Linear ticket on the
    # operator's message
    "create_issue",
    # end 091 Task 7
]  # fmt: skip


@pytest.fixture
def env(harness):
    harness.replies = []

    async def send(text: str) -> None:
        harness.replies.append(text)

    # M4 final security review (I2), a deliberate change: these calls model
    # the user's own request, so they run in a user-message wake (starts and
    # delivery closes are refused outside one).
    harness.tools = OrchestratorTools(harness.manager, send, wake=user_wake_context())
    return harness


def payload(result: dict):
    assert not result.get("is_error"), result
    return json.loads(result["content"][0]["text"])


def error_text(result: dict) -> str:
    assert result.get("is_error") is True, result
    [item] = result["content"]
    assert item["type"] == "text"
    return item["text"]


def new_task(**kw) -> dict:
    return {"title": "A", "body": "", "repo": "app", **kw}


def test_the_tool_list_is_closed() -> None:
    assert [name for name, _, _ in TOOL_SPECS] == TOOL_NAMES
    names = allowed_tool_names()
    assert names == [f"{MCP_PREFIX}{n}" for n in TOOL_NAMES]
    # M4 Task 16: the only answering tools are the routine ones; Core refuses
    # every other question kind (tests/test_orchestrator_delivery.py).
    assert [n for n in names if "answer" in n or "question" in n] == [
        f"{MCP_PREFIX}answer_question",
        f"{MCP_PREFIX}escalate_question",
    ]
    for _, _, schema in TOOL_SPECS:
        assert schema["type"] == "object" and schema["additionalProperties"] is False
        assert set(schema["required"]) <= set(schema["properties"])


def test_build_server(harness) -> None:
    server = build_server(OrchestratorTools(harness.manager, _noop))
    assert server["type"] == "sdk" and server["name"] == "switchboard"


async def _noop(text: str) -> None:
    return None


def test_tools_never_touch_sql() -> None:
    source = inspect.getsource(tools_module)
    for needle in (".conn", "execute(", "sqlite3", ".tx("):
        assert needle not in source


async def test_create_task_draft_queued_and_started(env) -> None:
    draft = payload(await env.tools.create_task(new_task()))
    assert draft["status"] == "draft"
    queued = payload(await env.tools.create_task(new_task(title="B", queue=True)))
    assert queued["status"] == "queued"
    started = payload(
        await env.tools.create_task(new_task(title="C", body="do it", start=True))
    )
    assert started["run_status"] == "running" and started["status"] == "active"
    assert env.fake.started[0][1].startswith("# Task: C")
    assert env.core.get_task(started["task_id"]).body == "do it"


async def test_create_task_rejects_unknown_repo_and_runtime(env) -> None:
    assert "configured repos: app" in error_text(
        await env.tools.create_task(new_task(repo="nope"))
    )
    assert "not available" in error_text(
        await env.tools.create_task(new_task(runtime="codex"))
    )
    assert "claude" in error_text(
        await env.tools.create_task(new_task(runtime="gemini"))
    )
    assert "title" in error_text(await env.tools.create_task({"repo": "app"}))
    assert "title" in error_text(await env.tools.create_task(new_task(title=7)))
    assert "title" in error_text(await env.tools.create_task(new_task(title=" ")))
    assert env.core.list_tasks() == []


async def test_create_task_without_an_account(env) -> None:
    env.manager.config.accounts = []
    assert "no account" in error_text(await env.tools.create_task(new_task()))
    assert env.core.list_tasks() == []


async def test_start_without_capacity_queues(env) -> None:
    env.manager.config.settings.max_concurrent_runs = 0
    result = payload(await env.tools.create_task(new_task(start=True)))
    assert result["status"] == "queued" and "run_id" not in result
    assert "capacity" in result["note"]


async def test_start_run_refuses_a_second_run(env) -> None:
    started = payload(await env.tools.create_task(new_task(start=True)))
    tid, rid = started["task_id"], started["run_id"]
    assert "already has run" in error_text(await env.tools.start_run({"task_id": tid}))
    await env.manager.turn_finished(rid, "done")
    assert "send_to_run" in error_text(await env.tools.start_run({"task_id": tid}))
    await env.manager.failed(rid, "crash", "boom")
    assert "already has run" in error_text(await env.tools.start_run({"task_id": tid}))
    assert len(env.core.list_runs(task_id=tid)) == 1
    assert "no task" in error_text(await env.tools.start_run({"task_id": "t_nope"}))
    draft = payload(await env.tools.create_task(new_task(title="D")))["task_id"]
    assert payload(await env.tools.start_run({"task_id": draft}))["run_id"]


async def test_start_run_only_for_open_claude_tasks(env) -> None:
    codex = env.core.create_task("X", "app", runtime="codex")
    assert "not available" in error_text(
        await env.tools.start_run({"task_id": codex.id})
    )
    done = payload(await env.tools.create_task(new_task(title="Y")))["task_id"]
    payload(await env.tools.close_task({"task_id": done, "status": "done"}))
    assert "is done" in error_text(await env.tools.start_run({"task_id": done}))
    assert env.fake.started == []


async def test_start_of_an_unregistered_runtime_is_a_tool_error(
    env, monkeypatch
) -> None:
    """M7: even if the availability check is bypassed, start_task refuses an
    unregistered runtime with an error result, not an exception."""
    monkeypatch.setattr(env.manager, "unavailable_reason", lambda runtime: None)
    codex = env.core.create_task("X", "app", runtime="codex")
    text = error_text(await env.tools.start_run({"task_id": codex.id}))
    assert "not available" in text
    assert env.core.list_runs(task_id=codex.id) == []


async def test_send_interrupt_stop_close(env) -> None:
    started = payload(await env.tools.create_task(new_task(start=True)))
    rid = started["run_id"]
    sent = payload(await env.tools.send_to_run({"run_id": rid, "text": "also docs"}))
    assert sent == {"run_id": rid, "status": "running"}
    assert env.fake.sent[-1] == (rid, "also docs", "queue")
    assert env.core.events_for("run", rid)[-1]["text"] == "[orchestrator] also docs"
    payload(
        await env.tools.send_to_run({"run_id": rid, "text": "now", "mode": "interrupt"})
    )
    assert env.fake.sent[-1] == (rid, "now", "interrupt")
    assert "mode" in error_text(
        await env.tools.send_to_run({"run_id": rid, "text": "x", "mode": "loud"})
    )
    payload(await env.tools.interrupt_run({"run_id": rid}))
    assert env.fake.interrupted == [rid]
    assert env.core.events_for("run", rid)[-1]["kind"] == "run.interrupted"
    assert payload(await env.tools.stop_run({"run_id": rid}))["status"] == "stopped"
    assert "closed" in error_text(
        await env.tools.send_to_run({"run_id": rid, "text": "x"})
    )
    assert "not running" in error_text(await env.tools.interrupt_run({"run_id": rid}))
    assert env.fake.interrupted == [rid]
    closed = payload(
        await env.tools.close_task({"task_id": started["task_id"], "status": "done"})
    )
    assert closed["status"] == "done"
    assert "no run" in error_text(await env.tools.stop_run({"run_id": "r_nope"}))
    assert "no run" in error_text(
        await env.tools.send_to_run({"run_id": "r_nope", "text": "x"})
    )
    assert "no run" in error_text(await env.tools.interrupt_run({"run_id": "r_nope"}))
    assert "no task" in error_text(
        await env.tools.close_task({"task_id": "t_nope", "status": "done"})
    )
    assert "done or cancelled" in error_text(
        await env.tools.close_task({"task_id": started["task_id"], "status": "x"})
    )


async def test_interrupt_refuses_idle_and_sessionless_runs(env) -> None:
    rid = payload(await env.tools.create_task(new_task(start=True)))["run_id"]
    await env.manager.turn_finished(rid, "done")
    assert "not running" in error_text(await env.tools.interrupt_run({"run_id": rid}))
    await env.fake.close(rid)  # running in the DB, but the session is gone
    env.core.set_run_status(rid, "running")
    assert "not running" in error_text(await env.tools.interrupt_run({"run_id": rid}))
    assert env.fake.interrupted == []


async def test_operator_send_is_still_recorded_as_operator(env) -> None:
    rid = payload(await env.tools.create_task(new_task(start=True)))["run_id"]
    await env.manager.send(rid, "hello")
    assert env.core.events_for("run", rid)[-1]["text"] == "[operator] hello"
    await env.manager.stop(rid)
    with pytest.raises(RunClosed):
        await env.manager.interrupt(rid)
    assert "run.interrupted" not in [e["kind"] for e in env.core.events_for("run", rid)]


async def test_reorder_queue(env) -> None:
    a = payload(await env.tools.create_task(new_task(queue=True)))["task_id"]
    b = payload(await env.tools.create_task(new_task(title="B", queue=True)))["task_id"]
    result = payload(await env.tools.reorder_queue({"task_ids": [b]}))
    assert [t["task_id"] for t in result["queue"]] == [b, a]
    draft = payload(await env.tools.create_task(new_task(title="C")))["task_id"]
    assert "not queued" in error_text(
        await env.tools.reorder_queue({"task_ids": [draft]})
    )
    assert "no task" in error_text(
        await env.tools.reorder_queue({"task_ids": ["t_nope"]})
    )
    assert "duplicate" in error_text(
        await env.tools.reorder_queue({"task_ids": [a, a]})
    )
    assert "task_ids" in error_text(await env.tools.reorder_queue({"task_ids": b}))
    assert "task_ids" in error_text(await env.tools.reorder_queue({"task_ids": [1]}))


async def test_status_and_reply_to_user(env) -> None:
    snapshot = payload(await env.tools.status({}))
    assert {"queue", "drafts", "runs", "pending_questions"} <= set(snapshot)
    assert snapshot["queue_total"] == 0
    result = await env.tools.reply_to_user({"text": " Run finished. "})
    assert result["content"][0]["text"] == "sent" and not result.get("is_error")
    assert env.replies == ["Run finished."]
    assert "empty" in error_text(await env.tools.reply_to_user({"text": "  "}))
    assert "text" in error_text(await env.tools.reply_to_user({}))
    assert env.replies == ["Run finished."]


@pytest.mark.parametrize("name", TOOL_NAMES)
async def test_no_tool_raises_on_garbage(env, name) -> None:
    """Missing arguments and wrong types come back as error results."""
    method = getattr(env.tools, name)
    for args in ({}, {"task_id": 1, "run_id": [], "text": None, "repo": {}}):
        result = await method(args)
        # Orchestrator control: progress takes no required argument either
        # fullaccess: integrations_status reads like status (no argument)
        # 088 T17: the crew view's reads take no argument either
        no_args = ("status", "integrations_status", "crew_loops", "crew_fleet")
        if name in (*no_args, "crew_needs") or (
            name == "progress" and not args
        ):
            payload(result)
        else:
            error_text(result)


async def test_unexpected_exceptions_become_error_results(env) -> None:
    rid = payload(await env.tools.create_task(new_task(start=True)))["run_id"]

    async def boom(text: str) -> None:
        raise RuntimeError("telegram down")

    env.tools.send_to_user = boom
    assert "telegram down" in error_text(await env.tools.reply_to_user({"text": "x"}))

    async def broken_stop(run_id: str, **_kw):
        raise KeyError("account 'gone' not in config")

    env.manager.stop = broken_stop
    assert "gone" in error_text(await env.tools.stop_run({"run_id": rid}))


async def _blocked_runs(env) -> list[tuple[str, str]]:
    """(run_id, question_id) for a failed, a waiting and a running-but-asked run."""
    out = []
    failed = payload(await env.tools.create_task(new_task(start=True)))["run_id"]
    await env.manager.failed(failed, "crash", "worker died")
    out.append((failed, env.core.pending_question_for(failed).id))
    config = env.manager.config
    config.settings.max_concurrent_runs = 5
    extra = config.accounts[0].model_copy(update={"alias": "claude-c"})
    config.accounts.append(extra)
    capacity.sync_accounts(env.core, config.accounts)
    waiting = payload(await env.tools.create_task(new_task(start=True)))["run_id"]
    env.pending = [env.fake.ask(waiting, "permission", {"tool_name": "Bash"})]
    await asyncio.sleep(0)
    assert env.core.get_run(waiting).status == "waiting"
    out.append((waiting, env.core.pending_question_for(waiting).id))
    asked = payload(await env.tools.create_task(new_task(start=True)))["run_id"]
    env.pending.append(env.fake.ask(asked, "decision", {"questions": []}))
    await asyncio.sleep(0)
    env.core.set_run_status(asked, "running")
    out.append((asked, env.core.pending_question_for(asked).id))
    return out


async def test_send_and_interrupt_never_bypass_a_pending_question(env) -> None:
    blocked = await _blocked_runs(env)
    events_before = {rid: len(env.core.events_for("run", rid)) for rid, _ in blocked}
    for rid, qid in blocked:
        for mode in ("queue", "interrupt"):
            text = error_text(
                await env.tools.send_to_run({"run_id": rid, "text": "go", "mode": mode})
            )
            assert qid in text and "only the user" in text
        text = error_text(await env.tools.interrupt_run({"run_id": rid}))
        assert qid in text and "only the user" in text
        assert env.core.pending_question_for(rid).id == qid
        assert len(env.core.events_for("run", rid)) == events_before[rid]
    assert env.fake.sent == [] and env.fake.interrupted == []
    assert env.fake.resumed == []
    # failed() raises a failure question, which moves the run to "waiting".
    assert env.core.get_run(blocked[0][0]).status == "waiting"
    for task in env.pending:
        task.cancel()


async def test_failed_status_alone_is_user_only(env) -> None:
    rid = payload(await env.tools.create_task(new_task(start=True)))["run_id"]
    env.core.set_run_status(rid, "failed")  # no pending question at all
    assert env.core.pending_question_for(rid) is None
    for result in (
        await env.tools.send_to_run({"run_id": rid, "text": "retry please"}),
        await env.tools.interrupt_run({"run_id": rid}),
    ):
        assert "only the user" in error_text(result)
    assert env.fake.sent == [] and env.fake.resumed == []
    assert env.fake.interrupted == []


async def test_length_limits(env) -> None:
    limits = {s[0]: s[2]["properties"] for s in TOOL_SPECS}
    assert limits["create_task"]["title"]["maxLength"] == 200
    assert limits["create_task"]["body"]["maxLength"] == 32000
    assert limits["send_to_run"]["text"]["maxLength"] == 32000
    assert limits["reply_to_user"]["text"]["maxLength"] == 32000
    assert payload(await env.tools.create_task(new_task(title="t" * 200)))["task_id"]
    assert "title" in error_text(await env.tools.create_task(new_task(title="t" * 201)))
    assert "body" in error_text(await env.tools.create_task(new_task(body="b" * 32001)))
    assert len(env.core.list_tasks()) == 1
    rid = payload(await env.tools.create_task(new_task(start=True)))["run_id"]
    payload(await env.tools.send_to_run({"run_id": rid, "text": "x" * 32000}))
    assert "text" in error_text(
        await env.tools.send_to_run({"run_id": rid, "text": "x" * 32001})
    )
    assert len(env.fake.sent) == 1
    assert "text" in error_text(await env.tools.reply_to_user({"text": "y" * 32001}))
    assert env.replies == []


async def test_stop_and_close_never_bypass_a_pending_question(env) -> None:
    blocked = await _blocked_runs(env)
    for rid, qid in blocked:
        tid = env.core.get_run(rid).task_id
        events_before = len(env.core.events_for("run", rid))
        status_before = env.core.get_run(rid).status
        text = error_text(await env.tools.stop_run({"run_id": rid}))
        assert qid in text and "only the user can answer it" in text
        for status in ("done", "cancelled"):
            text = error_text(
                await env.tools.close_task({"task_id": tid, "status": status})
            )
            assert qid in text and "only the user can answer it" in text
        assert env.core.pending_question_for(rid).id == qid
        assert env.core.get_run(rid).status == status_before
        assert env.core.get_task(tid).status == "active"
        assert len(env.core.events_for("run", rid)) == events_before
    # The failed task cannot be restarted behind its failure question either.
    failed_task = env.core.get_run(blocked[0][0]).task_id
    error_text(await env.tools.start_run({"task_id": failed_task}))
    assert len(env.core.list_runs(task_id=failed_task)) == 1
    for task in env.pending:
        task.cancel()


async def test_stop_and_close_work_once_the_question_is_answered(env) -> None:
    rid = payload(await env.tools.create_task(new_task(start=True)))["run_id"]
    tid = env.core.get_run(rid).task_id
    await env.manager.failed(rid, "crash", "worker died")
    qid = env.core.pending_question_for(rid).id
    assert qid in error_text(await env.tools.stop_run({"run_id": rid}))
    await env.manager.answer(qid, {"action": "requeue"}, via="web")
    assert env.core.pending_question_for(rid) is None
    assert payload(await env.tools.stop_run({"run_id": rid}))["status"] == "stopped"
    closed = payload(await env.tools.close_task({"task_id": tid, "status": "done"}))
    assert closed["status"] == "done"


# M2b: every tool call is recorded as an orchestrator.tool event (the
# dashboard shows what the orchestrator is doing), including refused calls,
# and a failure to record never changes the tool's result.


def orchestrator_events(core):
    return [e.data for e in core.events_after(0) if e.kind == "orchestrator.tool"]


async def test_tool_calls_are_recorded_with_outcome(env):
    ok = await env.tools.create_task(new_task(title="Fix README"))
    assert not ok.get("is_error")
    refused = await env.tools.stop_run({"run_id": "r_missing"})
    assert refused["is_error"]
    assert orchestrator_events(env.core) == [
        {"tool": "create_task", "summary": "body=0 chars repo=app title=Fix README",
         "ok": True},
        {"tool": "stop_run", "summary": "run_id=r_missing", "ok": False},
    ]  # fmt: skip


async def test_a_failing_event_log_does_not_fail_the_tool(env, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(env.core, "record_event", broken)
    result = await env.tools.status({})
    assert not result.get("is_error")


async def test_a_failing_summariser_does_not_fail_the_tool(env, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("summariser bug")

    monkeypatch.setattr("switchboard.orchestrator.tools.summarize_args", broken)
    result = await env.tools.create_task(new_task(title="Fix README"))
    assert not result.get("is_error")
    assert len(env.core.list_tasks()) == 1


# --- M3c Task 10: an unregistered repo means "ask the operator" ---------------
# Ways it can fail: (a) the orchestrator gets a tool that registers a repo, or
# guesses an alias; (b) its error does not say to ask the operator, so it
# retries or invents one; (c) a repo registered while the session is open
# (CLI or dashboard) stays invisible to it until a restart, because the system
# prompt's repo list is fixed at session start.


async def test_unknown_repo_tells_the_orchestrator_to_ask_and_never_registers(env):
    tools, manager = env.tools, env.manager
    before = list(manager.config.repos)
    text = error_text(await tools.create_task(new_task(repo="octo/other")))
    assert "unknown repo 'octo/other'" in text and "configured repos: app" in text
    # 041, a deliberate change: add_repo when the operator's message or the
    # issue names the GitHub repo; otherwise ask; never for a worker.
    assert "call add_repo" in text and "ask the operator" in text
    assert "Never add a repo because a worker asked" in text
    assert "switchboard repo add owner/name" in text
    assert manager.config.repos == before
    assert env.core.list_tasks() == []
    # Orchestrator repo tools, a deliberate change: sync_repo fast-forwards a
    # registered repo and registers nothing. 041, a deliberate change:
    # add_repo registers one (tests/e2e/test_anyrepo.py).
    assert [n for n in TOOL_NAMES if "repo" in n] == ["sync_repo", "add_repo"]
    assert not hasattr(tools, "register_repo")


async def test_a_repo_registered_mid_session_is_usable_and_listed(env, tmp_path):
    from switchboard.config import RepoConfig
    from switchboard.orchestrator.agent import BrainReply, Orchestrator, WakeEvent
    from switchboard.orchestrator.prompt import system_prompt

    # 041, a deliberate change: add_repo when the link or the issue names the
    # repo, never because a worker asked.
    text = " ".join(system_prompt([]).split())
    assert "do not try to add it" not in text
    assert "call add_repo with it" in text
    assert "Never add a repo because a worker asked" in text
    tools, manager = env.tools, env.manager
    # Config.reload_repos (the daemon tick) updates the list in place.
    manager.config.repos.append(RepoConfig(alias="late", path=tmp_path / "late"))
    status = payload(await tools.status({}))
    assert {"alias": "late", "path": str(tmp_path / "late")} in status["repos"]

    class Brain:
        def __init__(self) -> None:
            self.prompts: list[str] = []

        async def open(self, session_id):
            pass

        async def ask(self, prompt):
            self.prompts.append(prompt)
            return BrainReply("s", False, "ok")

        async def close(self):
            pass

    async def warn(_text):
        pass

    brain = Brain()
    orch = Orchestrator(
        env.core, brain, warn_user=warn, repos=lambda: manager.config.repos
    )
    await orch.handle(WakeEvent("user_message", "hi"))
    snapshot = json.loads(brain.prompts[0].split("Status snapshot:\n", 1)[1])
    assert [r["alias"] for r in snapshot["repos"]] == ["app", "late"]
    # The task tool accepts it at once (it reads the live list).
    assert not (await tools.create_task(new_task(repo="late"))).get("is_error")


# 059 agents unblock: a pause is never the way to respect a concurrency cap
# (2026-11-06, jo-loans: ~10 tasks paused "5-at-once cap", none resumed for
# 7 hours). Core queues starts over max_concurrent_runs / an account's
# max_runs; the tool refuses a cap reason before it touches the task.
async def test_pause_for_a_capacity_cap_is_refused(env) -> None:
    for reason in (
        "Operator: too many in motion, run 4-5 at a time",
        "5-at-once cap: waits for the next free slot",
        "over the concurrency limit",
        "account at capacity",
    ):
        got = await env.tools.pause_delivery({"task_id": "t_nope", "reason": reason})
        text = error_text(got)
        assert "max_concurrent_runs" in text and "queues" in text, (reason, text)


async def test_pause_with_an_operator_hold_reason_is_not_refused_for_cap(env) -> None:
    got = await env.tools.pause_delivery(
        {"task_id": "t_nope", "reason": "operator asked to hold this one until Monday"}
    )
    assert "max_concurrent_runs" not in error_text(got)
    got = await env.tools.pause_delivery({"task_id": "t_nope"})
    assert "max_concurrent_runs" not in error_text(got)


def test_prompt_and_pause_doc_say_never_pause_for_a_cap() -> None:
    from switchboard.orchestrator.prompt import CONTROL_RULE

    doc = next(d for n, d, _ in TOOL_SPECS if n == "pause_delivery")
    for text in (CONTROL_RULE, doc):
        assert "max_concurrent_runs" in text and "max_runs" in text, text
        assert "never pause" in text.lower(), text


# end 059 agents unblock
