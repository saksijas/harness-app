"""031 Task 4: the wake classes of composed tasks, the wake's own tasks, the
task-event session and the operator's ask, in isolation.

Ways it could fail, written before the code:
1. a tool in no class, or in two (TASK_WAKE_TOOLS gaining a name this task
   does not build);
2. an agent id that resolves to another task (message_agent and stop_agent
   scoped to the wrong parent), or an unknown agent counted in scope;
3. a merged wake that widens `task_ids`, or a `task_event` wake merged with
   other events; `WakeContext.task_ids` left set after the turn;
4. `open_task` from a non-user wake;
5. a NULL `started_by` treated as the operator's;
6. a tool in TASK_WAKE_TOOLS hidden from the real brain's task-wake session,
   or `push_branch` and `progress` missing there (F4);
7. a worker wake that reads another task's notebook (F5);
8. a task-event session without connectors, or on the read-only egress (so
   a server's namespace cannot reach the connector hosts); a `run_idle` or
   routine session with them;
9. an operator_ask audit row written on a wake that is not the operator's
   message, without a stored message, or with words other than the stored
   message's; an Unread item for a row that names no task.
Plan-approval wake tools (task t_db4bad6d4f62), the CLI being the external
boundary:
10. the task-event prompt names a tool that is not a real one, or never
    gives the mcp__switchboard__ prefix (the model calls the bare name);
11. the first prompt goes out before the switchboard server lists this
    session's tools;
12. a switchboard server that never loads still gets a turn.
"""

import asyncio
import re  # plan-approval wake tools
from types import SimpleNamespace
from typing import Any  # plan-approval wake tools

import pytest
from claude_agent_sdk import ResultMessage  # plan-approval wake tools

from switchboard.attention import UNREAD_KINDS
from switchboard.compose import admit, records
from switchboard.compose.prompt import task_system_prompt  # plan-approval wake tools
from switchboard.config import ConnectorsSettings, RepoConfig, SandboxConfig
from switchboard.core.service import Core, NotFound
from switchboard.orchestrator import operator_ask, policy
from switchboard.orchestrator.agent import (
    BrainReply,
    Orchestrator,
    WakeContext,
    WakeEvent,
    _merge,
)
from switchboard.orchestrator.claude_brain import ClaudeBrain
from switchboard.orchestrator.policy import (
    MCP_PREFIX,
    NOT_OPERATOR_STARTED,
    NOT_YOUR_TASK,
    TASK_WAKE,
    TASK_WAKE_TOOLS,
    TOOL_NAMES,
    UNGATED_TOOLS,
    USER_WAKE_TOOLS,
    session_tools,
)
from switchboard.orchestrator.tools import OrchestratorTools, allowed_tool_names
from switchboard.runtimes.egress import EgressPlan

MCP = EgressPlan("netns", "sb-mcp", ("mcp-proxy.anthropic.com",), (), "a" * 64)
RO = EgressPlan("netns", "sb-ro", (), (), "b" * 64)


@pytest.fixture
def cfg(config):
    config.settings.compose.enabled = True
    config.repos[0].github = "o/app"  # the slug; admitting needs no checkout
    return config


def composed(core: Core, cfg, title: str, started_by: str = "operator") -> str:
    got = admit.admit_composed(
        core, cfg, title=title, repo="app", goal=f"{title}, tested",
        started_by=started_by, origin="dashboard",  # type: ignore[arg-type]
    )  # fmt: skip
    assert got.error is None and got.task is not None, got.error
    return got.task.id


def agent_of(core: Core, task_id: str) -> str:
    """An agent row (and its child task) of `task_id`."""
    child = core.create_task(f"build: {task_id}", "app")
    with core.tx():
        records.insert_agent_tx(
            core, agent_id=child.id, task_id=task_id, capability="build",
            runtime="claude", state="idle", brief_digest="0" * 64,
        )  # fmt: skip
    return child.id


def brain(tmp_path, **kw) -> ClaudeBrain:
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    return ClaudeBrain(
        model="claude-opus-5-5",
        config_dir=tmp_path / "acct",
        cwd=tmp_path / "orch",
        server={"type": "sdk", "name": "switchboard", "instance": None},
        allowed_tools=allowed_tool_names(),
        repos=[RepoConfig(alias="app", path=repo)],
        sandbox=SandboxConfig(),
        **kw,
    )


def scoped(core: Core, wake: WakeContext, *, off: bool = False) -> SimpleNamespace:
    """What `_task_scope_refusal` reads of an OrchestratorTools."""
    tools = SimpleNamespace(core=core, wake=wake, _compose_off=lambda: off)
    tools._scope_task = lambda n, a: OrchestratorTools._scope_task(tools, n, a)  # type: ignore[arg-type]
    tools._started_by = lambda t: OrchestratorTools._started_by(tools, t)  # type: ignore[arg-type]
    return tools


def refusal(tools: SimpleNamespace, name: str, args: dict) -> str | None:
    got = OrchestratorTools._task_scope_refusal(tools, name, args)  # type: ignore[arg-type]
    return None if got is None else got["content"][0]["text"]


# --- 1, 6: the classes and the task-event session -----------------------------------


def test_every_tool_in_exactly_one_class():
    assert set(TOOL_NAMES) == USER_WAKE_TOOLS | TASK_WAKE_TOOLS | set(UNGATED_TOOLS)
    assert not (USER_WAKE_TOOLS & TASK_WAKE_TOOLS)
    assert not (TASK_WAKE_TOOLS & set(UNGATED_TOOLS))
    assert not (USER_WAKE_TOOLS & set(UNGATED_TOOLS))
    # 031 Task 5: open_pr and finish join (F14); Task 4 added no name.
    # 031 Task 6: spawn_agent, message_agent and stop_agent join (F14)
    # 031 Task 7: wait_for joins (F14)
    assert {
        "note", "request_plan_approval", "ask_operator", "open_pr", "finish",
        "spawn_agent", "message_agent", "stop_agent", "wait_for",
    } == TASK_WAKE_TOOLS  # fmt: skip
    # fullaccess, a deliberate change: the chores and reads after them
    # 041, a deliberate change: add_repo after those
    # orchestrator first, a deliberate change: the fetch tools after add_repo
    # 049 Task 7, a deliberate change: install_mcp and remove_mcp last
    # 034 Task 5, a deliberate change: record_gate_result after them
    # 052 Task 5, a deliberate change: the three crew tools after them
    # direct mode, a deliberate change: waive_plan after them
    # 032 Task 2, a deliberate change: queue_study after it
    # 088 T15, a deliberate change: the three crew host tools after it
    # 088 T17, a deliberate change: the three crew view reads after them
    # 091 Task 7, a deliberate change: create_issue last
    assert TOOL_NAMES[-33:-24] == (
        "ask_operator", "open_task", "linear_read", "open_pr", "finish",
        "spawn_agent", "message_agent", "stop_agent", "wait_for",
    )  # fmt: skip
    # end 031 Task 7
    # end 031 Task 6
    # end 031 Task 5
    assert "open_task" in USER_WAKE_TOOLS and "linear_read" in UNGATED_TOOLS
    assert {"push_branch", "notebook_read"} == policy.COMPOSED_SCOPED
    # Risk 7: linear_tools.handle gets no run; its write is never reachable.
    assert "linear_comment" not in TOOL_NAMES


def test_task_wake_session_shows_push_branch_and_progress(tmp_path):
    expected = (
        "status", "reply_to_user", "github_read", "progress", "push_branch",
        "note", "notebook_read", "request_plan_approval", "ask_operator",
        "linear_read",
        "open_pr", "finish",  # 031 Task 5
        "spawn_agent", "message_agent", "stop_agent",  # 031 Task 6
        "wait_for",  # 031 Task 7
        # orchestrator first, a deliberate change: the read and fetch tools
        "github_prs", "fetch_ref", "gh_api", "place_file",
        # 059 agents unblock, a deliberate change: waive_plan on an answer
        "waive_plan",
    )  # fmt: skip
    assert session_tools(TASK_WAKE) == expected  # TOOL_NAMES order (F4)
    twin = brain(tmp_path).ephemeral(TASK_WAKE)
    visible = {t.removeprefix(MCP_PREFIX) for t in twin._visible()}
    assert {"push_branch", "progress", *TASK_WAKE_TOOLS} <= visible
    assert visible == set(expected)
    hidden = {t.removeprefix(MCP_PREFIX) for t in twin.options(None).disallowed_tools}
    assert hidden == set(TOOL_NAMES) - set(expected)
    assert "open_task" in hidden  # the operator's message only
    # The other kinds are unchanged.
    assert session_tools("user_message") == TOOL_NAMES
    assert session_tools("run_idle") == policy.NON_USER_SESSION_TOOLS
    assert session_tools("routine_question") == policy.QUESTION_SESSION_TOOLS


# --- 3: merging, and the turn's task_ids --------------------------------------------


def test_task_event_never_merged_and_merge_drops_task_ids():
    a = WakeEvent("task_event", "task t_a: agent wake", task_ids=("t_a",))
    b = WakeEvent("task_event", "task t_b: agent wake", task_ids=("t_b",))
    idle = WakeEvent("run_idle", "idle", task_ids=("t_c",))
    question = WakeEvent("question", "q", task_ids=("t_d",))
    got = Orchestrator.wakes([a, idle, b, question])
    assert got[:2] == [a, b]  # each task_event is its own wake
    assert [e.kind for e in got] == ["task_event", "task_event", "events"]
    assert got[2].task_ids == ()  # a merged wake never widens scope
    assert _merge([idle, question]).task_ids == ()
    assert (
        "task_event"
        not in __import__(
            "switchboard.orchestrator.agent", fromlist=["INFO_KINDS"]
        ).INFO_KINDS
    )


class _SeeingBrain:
    """A brain that records the shared wake's task_ids during each ask."""

    def __init__(self) -> None:
        self.wake = WakeContext()  # replaced by the Orchestrator's (F7)
        self.seen: list[tuple[str | None, tuple[str, ...]]] = []

    async def open(self, session_id):
        return None

    async def ask(self, prompt):
        self.seen.append((self.wake.kind, self.wake.task_ids))
        return BrainReply("s", False, "")

    async def close(self):
        return None


def test_wake_task_ids_set_during_the_turn_and_cleared_after(core):
    seeing = _SeeingBrain()

    async def warn(text: str) -> None:
        return None

    orch = Orchestrator(core, seeing, warn_user=warn)
    assert seeing.wake is orch.wake  # one shared object (F7)

    async def go() -> None:
        # _attempt (the user's session) and _attempt_fresh (any other wake)
        await orch.handle(WakeEvent("user_message", "hi", task_ids=("t_u",)))
        assert orch.wake.task_ids == ()
        await orch.handle(
            WakeEvent("task_event", "task t_x: agent wake", task_ids=("t_x",))
        )
        assert orch.wake.task_ids == () and orch.wake.kind is None

    asyncio.run(go())
    assert seeing.seen == [("user_message", ("t_u",)), ("task_event", ("t_x",))]
    # A brain without the attribute is left alone.
    bare = SimpleNamespace(open=None, ask=None, close=None)
    Orchestrator(core, bare, warn_user=warn)  # type: ignore[arg-type]
    assert not hasattr(bare, "wake")


# --- 2, 5, 7: the scope rule ----------------------------------------------------------


def test_scope_task_of_an_agent_is_its_parent(core, cfg):
    mine, other = composed(core, cfg, "Mine"), composed(core, cfg, "Other")
    theirs = agent_of(core, other)
    tools = scoped(core, WakeContext(kind=TASK_WAKE, task_ids=(mine,)))
    scope = OrchestratorTools._scope_task
    assert scope(tools, "message_agent", {"agent_id": theirs}) == other  # type: ignore[arg-type]
    assert scope(tools, "stop_agent", {"agent_id": f" {theirs} "}) == other  # type: ignore[arg-type]
    assert scope(tools, "message_agent", {"agent_id": "t_000000000000"}) is None  # type: ignore[arg-type]
    assert scope(tools, "message_agent", {"agent_id": 7}) is None  # type: ignore[arg-type]
    assert scope(tools, "note", {"task": f" {mine} "}) == mine  # type: ignore[arg-type]
    assert scope(tools, "note", {}) is None  # type: ignore[arg-type]


def test_scope_rule_on_a_worker_wake(core, cfg):
    mine, other = composed(core, cfg, "Mine"), composed(core, cfg, "Other")
    by_core = composed(core, cfg, "Core's", started_by="core")
    nulled = composed(core, cfg, "Nulled")
    core.conn.execute("UPDATE tasks SET started_by = NULL WHERE id = ?", (nulled,))
    manual = core.create_task("manual", "app").id
    wake = WakeContext(kind=TASK_WAKE, task_ids=(mine, by_core, nulled, manual))
    tools = scoped(core, wake)
    not_yours = NOT_YOUR_TASK.format(ids=", ".join(wake.task_ids))
    # outside the wake's tasks (F5: notebook_read of any task)
    for name in ("note", "ask_operator", "request_plan_approval", "notebook_read"):
        assert refusal(tools, name, {"task": other}) == not_yours, name
    assert refusal(tools, "note", {}) == not_yours  # no task: never in scope
    # an acting tool on a task the operator did not start (NULL included, B-R3)
    for t in (by_core, nulled):
        assert refusal(tools, "note", {"task": t}) == NOT_OPERATOR_STARTED.format(id=t)
        assert refusal(tools, "notebook_read", {"task": t}) is None  # a read
    # an acting tool's task must be composed
    assert refusal(tools, "note", {"task": manual}) == (
        NOT_OPERATOR_STARTED.format(id=manual)
    )
    # inside: the scope rule lets the tool decide
    assert refusal(tools, "note", {"task": mine}) is None
    # push_branch: scoped on a composed task only; a manual one is as built
    assert refusal(tools, "push_branch", {"task": other}) == not_yours
    assert refusal(tools, "push_branch", {"task": "t_000000000000"}) is None
    assert refusal(tools, "push_branch", {"task": manual}) is None
    # tools outside the classes it scopes
    assert refusal(tools, "status", {}) is None
    assert refusal(tools, "github_read", {"ref": "app#1"}) is None
    # compose off: the B tool's own admit.OFF answers
    assert refusal(scoped(core, wake, off=True), "note", {"task": other}) is None


def test_scope_rule_on_the_operators_message(core, cfg):
    other = composed(core, cfg, "Other")
    by_core = composed(core, cfg, "Core's", started_by="core")
    manual = core.create_task("manual", "app").id
    tools = scoped(core, WakeContext(kind="user_message", message_id="m_1"))
    for t in (other, by_core):
        assert refusal(tools, "note", {"task": t}) is None
        assert refusal(tools, "notebook_read", {"task": t}) is None
    assert refusal(tools, "note", {"task": manual}) == (
        f"not found: task {manual} is not a composed task"
    )
    assert refusal(tools, "note", {}) is None  # the tool names the missing arg


# --- 8: connectors on a task-event session -----------------------------------------


def test_task_wake_session_loads_connectors_and_keeps_user_egress(tmp_path):
    approvals = SimpleNamespace(core=None)
    b = brain(
        tmp_path,
        connectors=ConnectorsSettings(claude=["Linear"]),
        approvals=approvals,
        egress=MCP,
        egress_ro=RO,
    )
    assert b.connectors_on() and b.egress is MCP
    task = b.ephemeral(TASK_WAKE)
    assert task.connectors_on() and task.egress is MCP  # sb-mcp kept
    options = task.options(None)
    assert options.strict_mcp_config is False
    assert "Connectors:" in options.system_prompt
    assert "operator's own message runs at once" in options.system_prompt
    # orchestrator first, a deliberate change: a worker question's session
    # loads them too (reads unasked, a write waits for the tap)
    question = b.ephemeral("routine_question")
    assert question.connectors_on() and question.egress is MCP
    assert question.options(None).strict_mcp_config is False
    assert "Connectors:" in question.options(None).system_prompt
    for kind in ("run_idle", "events"):
        other = b.ephemeral(kind)
        assert not other.connectors_on() and other.egress is RO, kind
        assert other.options(None).strict_mcp_config is True, kind
    # The wake is the one shared object, copied by reference.
    assert task.wake is b.wake
    # No connectors configured: no task-event session loads any either.
    plain = brain(tmp_path).ephemeral(TASK_WAKE)
    assert not plain.connectors_on()


# --- 9: operator_ask ---------------------------------------------------------------


def test_operator_ask_asked_and_record_tx(core):
    text = "File a Linear issue  for the flaky test.\n(exactly this)"
    msg = core.record_message("user_to_orch", "web", text)
    task = core.create_task("A task", "app")
    user = WakeContext(kind="user_message", message_id=msg.id)
    assert operator_ask.ACTED in UNREAD_KINDS
    assert operator_ask.asked(user)
    for wake in (
        WakeContext(),
        WakeContext(kind="user_message"),
        WakeContext(kind="user_message", message_id=""),
        WakeContext(kind=TASK_WAKE, message_id=msg.id),
        WakeContext(kind="events", message_id=msg.id),
    ):
        assert not operator_ask.asked(wake), wake
        with pytest.raises(ValueError), core.tx():
            operator_ask.record_tx(core, wake, action="grant", task_id=None, detail={})
    with pytest.raises(NotFound), core.tx():
        operator_ask.record_tx(
            core, WakeContext(kind="user_message", message_id="m_000000000000"),
            action="grant", task_id=None, detail={},
        )  # fmt: skip
    with pytest.raises(AssertionError):  # needs the caller's transaction
        operator_ask.record_tx(core, user, action="grant", task_id=None, detail={})
    rows = core.conn.execute(
        "SELECT * FROM events WHERE kind = ?", (operator_ask.ACTED,)
    )
    assert rows.fetchall() == []

    with core.tx():
        first = operator_ask.record_tx(
            core, user, action="connector_write", task_id=None,
            detail={"tool": "mcp__claude_ai_Linear__create_issue"},
        )  # fmt: skip
    with core.tx():
        second = operator_ask.record_tx(
            core, user, action="push", task_id=task.id, detail={"sha": "abc"}
        )
    assert first.isdigit() and int(second) > int(first)
    got = core.conn.execute(
        "SELECT id, subject_type, subject_id, data_json FROM events WHERE kind = ?"
        " ORDER BY id",
        (operator_ask.ACTED,),
    ).fetchall()
    assert [(str(r["id"]), r["subject_type"], r["subject_id"]) for r in got] == [
        (first, "orchestrator", "orchestrator"),
        (second, "task", task.id),
    ]
    import json

    data = json.loads(got[1]["data_json"])
    assert data == {
        "action": "push",
        "task_id": task.id,
        "detail": {"sha": "abc"},
        "message_id": msg.id,
        "message_text": text,  # verbatim, the stored row's
    }
    # An Unread item for the row that names a task, none for the other.
    items = core.conn.execute(
        "SELECT key, task_id, decision FROM attention_items WHERE event_kind = ?",
        (operator_ask.ACTED,),
    ).fetchall()
    assert [tuple(r) for r in items] == [(f"operator_ask:{second}", task.id, "unread")]


# --- 10 to 12: plan-approval wake tools ----------------------------------------------


def test_task_prompt_tool_names_resolve(tmp_path):
    repos = [RepoConfig(alias="app", path=tmp_path)]
    prompt = task_system_prompt(repos)
    assert f"{MCP_PREFIX}<name>" in prompt  # the prefix, stated
    assert f"call {MCP_PREFIX}message_agent, not message_agent" in prompt
    shown = set(session_tools(TASK_WAKE))
    operator_only = {
        "open_task", "read_task_notes", "pause_delivery", "resume_delivery"
    }  # fmt: skip
    assert not operator_only & shown and operator_only <= set(TOOL_NAMES)
    # every full name the prompt gives is a tool this session is shown
    full = set(re.findall(rf"{re.escape(MCP_PREFIX)}([a-z_]+)\b", prompt))
    assert full and full <= shown, full - shown
    # every short name is one too, or operator-only; the rest are arguments
    words = set(re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", prompt))
    arguments = {
        "agent_id", "all_idle", "plan_ref", "depends_on", "pr_urls",
        "agents_push",  # a repo flag (#186), not a tool
        "deadline_minutes", "default_answer",  # 075c: ask_operator's
    }  # fmt: skip
    assert words - arguments <= shown | operator_only, words - arguments - shown
    named = set(re.findall(r"\b[a-z_]+\b", prompt))
    assert named >= TASK_WAKE_TOOLS  # each composed-task tool, by its name


class _McpCli:
    """The Claude CLI behind the brain: `get_mcp_status` plays `statuses`
    (the last one repeats); `log` keeps the order of status reads and
    queries."""

    def __init__(self, options: Any, statuses: list[str]) -> None:
        self.options = options
        self.statuses = statuses
        self.log: list[str] = []
        self.closed = False

    async def connect(self) -> None:
        self.log.append("connect")

    async def get_mcp_status(self) -> dict[str, Any]:
        state = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        self.log.append(f"status:{state}")
        server: dict[str, Any] = {"name": "switchboard", "status": state}
        if state == "connected":
            names = [*self.options.allowed_tools, *self.options.disallowed_tools]
            server["tools"] = [{"name": n.removeprefix(MCP_PREFIX)} for n in names]
        return {"mcpServers": [server]}

    async def query(self, prompt: str) -> None:
        self.log.append("query")

    async def receive_response(self) -> Any:
        yield ResultMessage(
            subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
            num_turns=1, session_id="s", result="ok",
        )  # fmt: skip

    async def interrupt(self) -> None:
        return None

    async def disconnect(self) -> None:
        self.closed = True


def _mcp_brain(tmp_path, statuses: list[str]) -> tuple[ClaudeBrain, list[_McpCli]]:
    made: list[_McpCli] = []

    def factory(options: Any) -> _McpCli:
        made.append(_McpCli(options, list(statuses)))
        return made[-1]

    return brain(tmp_path, client_factory=factory).ephemeral(TASK_WAKE), made


def test_open_waits_for_switchboard_tools(tmp_path):
    b, made = _mcp_brain(tmp_path, ["pending", "pending", "connected"])

    async def go() -> BrainReply:
        await b.open(None)
        return await b.ask("the Approve wake")

    reply = asyncio.run(go())
    assert not reply.is_error
    assert made[0].log == [
        "connect", "status:pending", "status:pending", "status:connected", "query"
    ]  # fmt: skip


def test_open_fails_when_switchboard_never_loads(tmp_path):
    b, made = _mcp_brain(tmp_path, ["pending"])
    b.mcp_ready_timeout = 0.3

    with pytest.raises(RuntimeError, match="switchboard"):
        asyncio.run(b.open(None))
    cli = made[0]
    assert cli.closed and b._client is None
    assert "query" not in cli.log and cli.log.count("status:pending") >= 2
