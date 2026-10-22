"""031 Task 7 (F6, B-R12): the fresh user session, in isolation:
`ClaudeBrain.fresh_user()` and the Orchestrator's `_attempt_fresh_user`.

Ways it could fail, written before the code:
1. the twin is not a user session (`session_kind` set), so its connectors do
   not load or its tools are cut to a non-user wake's;
2. it runs on the read-only egress (`egress_ro`), so a server's namespace
   cannot reach the connector hosts;
3. it shares the chat session's client (the chat is closed or reused), or
   it does not share the WakeContext (a connector write on the operator's
   message would ask the tap);
4. making it changes the parent brain (its session kind, client, egress);
5. the Orchestrator drops the wake's `message_id` (operator_ask.asked()
   fails), resumes a session id, stores the fresh session's id over
   `SESSION_KEY`, or leaves the WakeContext set after the turn;
6. a failed fresh user wake resets the chat session (SESSION_KEY cleared),
   or a message that names no composed task leaves the chat session.
"""

import asyncio
from types import SimpleNamespace

from switchboard.config import ConnectorsSettings, RepoConfig, SandboxConfig
from switchboard.orchestrator.agent import (
    SESSION_KEY,
    BrainReply,
    Orchestrator,
    WakeEvent,
)
from switchboard.orchestrator.claude_brain import ClaudeBrain
from switchboard.orchestrator.policy import MCP_PREFIX, TOOL_NAMES
from switchboard.orchestrator.tools import allowed_tool_names
from switchboard.runtimes.egress import EgressPlan

MCP = EgressPlan("netns", "sb-mcp", ("mcp-proxy.anthropic.com",), (), "a" * 64)
RO = EgressPlan("netns", "sb-ro", (), (), "b" * 64)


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


def test_fresh_user_is_a_user_session_with_its_own_client(tmp_path):
    b = brain(
        tmp_path,
        connectors=ConnectorsSettings(claude=["Linear"]),
        approvals=SimpleNamespace(core=None),
        egress=MCP,
        egress_ro=RO,
    )
    b._client = object()  # the chat session's, connected
    twin = b.fresh_user()
    assert twin.session_kind is None and twin.connectors_on()
    assert twin.egress is MCP and twin.egress is not RO
    assert twin._client is None and b._client is not None
    assert twin.wake is b.wake  # the one shared WakeContext
    visible = {t.removeprefix(MCP_PREFIX) for t in twin._visible()}
    assert visible == set(TOOL_NAMES)  # the user's tools, all of them
    options = twin.options(None)
    assert options.strict_mcp_config is False and options.resume is None
    assert options.disallowed_tools == []
    # the parent is as it was
    assert b.session_kind is None and b.egress is MCP and b.connectors_on()
    # made from an ephemeral's parent, never from its read-only twin
    assert b.ephemeral("run_idle").egress is RO
    assert b.fresh_user().egress is MCP


def test_fresh_user_without_connectors_loads_none(tmp_path):
    twin = brain(tmp_path).fresh_user()
    assert twin.session_kind is None and not twin.connectors_on()


class Brain:
    """A scripted brain with `fresh_user`: each session records what it
    was opened with and what the WakeContext said during its turn."""

    def __init__(self, log: list, name: str = "chat", fail: bool = False) -> None:
        self.log, self.name, self.fail = log, name, fail
        self.wake = None
        self.opened: list[str | None] = []

    def fresh_user(self) -> "Brain":
        twin = Brain(self.log, "fresh", self.fail)
        twin.wake = self.wake
        return twin

    async def open(self, session_id: str | None) -> None:
        self.log.append((self.name, "open", session_id))

    async def ask(self, prompt: str) -> BrainReply:
        w = self.wake
        self.log.append((self.name, "ask", w.kind, w.message_id, w.task_ids))
        if self.fail:
            return BrainReply(None, True, "boom")
        return BrainReply(f"sess-{self.name}", False, "")

    async def close(self) -> None:
        self.log.append((self.name, "close"))


def orchestrator(core, b: Brain) -> Orchestrator:
    async def warn(text: str) -> None:
        return None

    o = Orchestrator(core, b, warn_user=warn)
    # `named_tasks` reads composed tasks; these tests name them by hand
    o.compose = SimpleNamespace(started=lambda event: None)
    return o


def test_fresh_user_wake_keeps_the_message_and_never_stores_its_session(core):
    log: list = []
    o = orchestrator(core, Brain(log))
    core.set_kv(SESSION_KEY, "sess-chat-old")
    msg = core.record_message("user_to_orch", "web", "how is t_000000000001?")
    event = WakeEvent(
        "user_message", "x", message_id=msg.id, named=("t_000000000001",)
    )
    assert asyncio.run(o._attempt(event)) is True
    assert log == [
        ("fresh", "open", None),
        ("fresh", "ask", "user_message", msg.id, ()),
        ("fresh", "close"),
    ]
    assert core.get_kv(SESSION_KEY) == "sess-chat-old"
    assert o.wake.kind is None and o.wake.message_id is None
    # a message that names nothing: the chat session, resumed
    log.clear()
    plain = WakeEvent("user_message", "y", message_id=msg.id)
    assert asyncio.run(o._attempt(plain)) is True
    assert log[0] == ("chat", "open", "sess-chat-old")


def test_a_failed_fresh_user_wake_never_resets_the_chat(core):
    log: list = []
    o = orchestrator(core, Brain(log, fail=True))
    core.set_kv(SESSION_KEY, "sess-chat-old")
    msg = core.record_message("user_to_orch", "web", "how is t_000000000001?")
    event = WakeEvent(
        "user_message", "x", message_id=msg.id, named=("t_000000000001",)
    )
    assert o._ephemeral(event)
    assert asyncio.run(o._handle(event)) is False  # degraded, the message kept
    assert core.get_kv(SESSION_KEY) == "sess-chat-old"
    assert {entry[0] for entry in log} == {"fresh"}  # the chat never opened
    assert sum(1 for entry in log if entry[1] == "open") == 3
