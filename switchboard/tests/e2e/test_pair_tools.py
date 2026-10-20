"""Pair Task 6: the pair worker tools (`send_to_peer`, `verdict`, `done`,
`linear_read`, `linear_comment`) on the Claude server and as Codex dynamic
tools, the policy that allows them, and Core's Linear tools.

Task 6 runs before the Pair kind exists, so the runtime scenarios start the
REAL ClaudeRuntime and CodexRuntime (capture client / scripted app-server)
with a hand-built `RunSpec(pair_role=...)`; the Linear scenario runs the real
daemon (`LinearWorld`, FakeLinear). One artifact, `pair_tools`, world `linear`.

Ways it can fail, written before the code:
1. the author's server lacks a tool, or lists one it must not have (the
   reviewer gets `done`, `linear_read` or `linear_comment`; a plain run gets
   any pair tool);
2. a reviewer's call to an author verdict (`agree`) or to `done` is carried to
   Core instead of refused in the tool;
3. a 20 KB+ message is cut and sent instead of refused whole; a `done` with a
   URL that is not a GitHub pull request is carried to Core;
4. the policy allows a pair tool the run was not served (a repo MCP server
   named like ours), or a non-pair tool because it was passed as `pair_tools`;
5. Codex: the reviewer registers more than `send_to_peer` and `verdict`; an
   unregistered tool name is served; a malformed call reaches Core; a refused
   dynamic tool silently runs the pair without its tools;
6. `linear_read` is answered unfenced, or from the agent's side (no Core run);
7. `linear_comment` posts at once or twice (lost journal, a repeat call), or
   goes to an issue that is not the task's;
8. the rule-of-two check flags the pair tools on a worker role, or lets a
   reviewer have the author's.
"""

import asyncio
from pathlib import Path
from typing import Any

import pytest
from claude_agent_sdk import PermissionResultAllow, ToolPermissionContext
from mcp_types import CallToolRequestParams

from switchboard.core.runs import RunClosed
from switchboard.runtimes import policy
from switchboard.runtimes import worker_tools as wt
from switchboard.runtimes.base import RunSpec
from switchboard.runtimes.claude import ClaudeRuntime
from switchboard.security import rule_of_two
from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.m4l_harness import LinearWorld
from tests.test_claude_runtime import FakeClient, Recorder
from tests.test_codex_runtime import Callbacks, make, settle

ARTIFACT = "pair_tools"
PR = "https://github.com/acme/app/pull/12"
AUTHOR_SERVER = {
    "send_to_peer",
    "verdict",
    "done",
    "request_agent",
    "linear_read",
    "linear_comment",
}


class PairRecorder(Recorder):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.closed = False

    async def pair_tool(self, run_id, name, body):
        if self.closed:
            raise RunClosed(run_id)
        self.calls.append((name, body))
        return f"core:{name}"

    async def request_agent(self, run_id, kind, brief):
        return "helper"


class PairCodexCallbacks(Callbacks):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def pair_tool(self, run_id, name, body):
        self.calls.append((name, body))
        return f"core:{name}"

    async def request_agent(self, run_id, kind, brief):
        return "helper"

    async def record_runtime_event(self, run_id, kind, data): ...


async def _names(server: Any) -> set[str]:
    entry = server["instance"].get_request_handler("tools/list")
    res = await entry.handler(None, None)
    return {t.name for t in res.tools}


async def _call(server: Any, name: str, args: dict[str, Any]) -> tuple[str, bool]:
    entry = server["instance"].get_request_handler("tools/call")
    res = await entry.handler(None, CallToolRequestParams(name=name, arguments=args))
    return res.content[0].text, bool(res.is_error)


def _spec(tmp_path: Path, role: str | None, **kw: Any) -> RunSpec:
    return RunSpec(
        run_id="r_1",
        cwd=tmp_path,
        config_dir=tmp_path / "cfg",
        model="claude-opus-5-5",
        session_id=None,
        auto_allow_commands=(),
        pair_role=role,  # type: ignore[arg-type]
        **kw,
    )


async def _claude(tmp_path: Path, role: str | None, **kw: Any):
    FakeClient.instances.clear()
    rt = ClaudeRuntime(client_factory=FakeClient)
    rt.callbacks = PairRecorder()
    await rt.start(_spec(tmp_path, role, **kw), "go")
    return rt, rt.callbacks, FakeClient.instances[0].options


def _server(opts: Any) -> Any:
    return opts.mcp_servers[wt.SERVER]


# --- 1. who gets which tools ---------------------------------------------------


async def test_author_server_lists_exactly_its_tools(tmp_path):
    rt, _, opts = await _claude(tmp_path, "author", helper_tool=True)
    assert await _names(_server(opts)) == AUTHOR_SERVER
    await rt.close("r_1")


async def test_reviewer_server_lists_peer_and_verdict_only(tmp_path):
    rt, _, opts = await _claude(tmp_path, "reviewer")
    assert await _names(_server(opts)) == {"send_to_peer", "verdict"}
    await rt.close("r_1")


async def test_a_plain_run_gets_no_pair_tool(tmp_path):
    rt, _, opts = await _claude(tmp_path, None, routine_tool=True)
    assert await _names(_server(opts)) == {"ask_orchestrator"}
    await rt.close("r_1")


# --- 2. the tool checks the call, Core answers it -------------------------------


async def test_calls_reach_core_with_a_checked_body(tmp_path):
    rt, rec, opts = await _claude(tmp_path, "author", helper_tool=True)
    srv = _server(opts)
    assert await _call(srv, "send_to_peer", {"text": "look at x"}) == (
        "core:send_to_peer",
        False,
    )
    assert await _call(srv, "verdict", {"kind": "ready_for_review", "text": "ok"}) == (
        "core:verdict",
        False,
    )
    assert await _call(srv, "done", {"pr_url": PR}) == ("core:done", False)
    assert await _call(srv, "linear_read", {"ref": "ENG-1"}) == (
        "core:linear_read",
        False,
    )
    assert await _call(srv, "linear_comment", {"body": "hi"}) == (
        "core:linear_comment",
        False,
    )
    assert rec.calls == [
        ("send_to_peer", {"text": "look at x"}),
        ("verdict", {"kind": "ready_for_review", "text": "ok"}),
        ("done", {"pr_url": PR}),
        ("linear_read", {"ref": "ENG-1"}),
        ("linear_comment", {"body": "hi"}),
    ]
    await rt.close("r_1")


async def test_reviewer_cannot_call_done_or_author_verdicts(tmp_path):
    with pytest.raises(ValueError, match="unknown tool"):
        wt.pair_body("done", "reviewer", {"pr_url": PR})
    rt, rec, opts = await _claude(tmp_path, "reviewer")
    out, err = await _call(_server(opts), "verdict", {"kind": "agree", "text": ""})
    assert err and "invalid" in out
    assert await _call(_server(opts), "verdict", {"kind": "approve"}) == (
        "core:verdict",
        False,
    )
    assert rec.calls == [("verdict", {"kind": "approve", "text": ""})]
    await rt.close("r_1")


async def test_message_over_20kb_is_refused_not_cut(tmp_path):
    rt, rec, opts = await _claude(tmp_path, "author")
    out, err = await _call(
        _server(opts), "send_to_peer", {"text": "x" * (20 * 1024 + 1)}
    )
    assert err and "20 KB" in out and rec.calls == []
    ok, _ = await _call(_server(opts), "send_to_peer", {"text": "x" * (20 * 1024)})
    assert ok == "core:send_to_peer"
    await rt.close("r_1")


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/a/b/pull/1",
        "https://github.com/a/b/issues/1",
        "https://evil.example/a/b/pull/1",
        "https://github.com/a/b/pull/1/files",
        "https://github.com/a/b/pull/x",
        "",
    ],
)
def test_done_takes_only_a_github_pull_url(url):
    with pytest.raises(ValueError):
        wt.pair_body("done", "author", {"pr_url": url})


def test_a_stopped_run_is_told_so(tmp_path):
    async def go():
        rt, rec, opts = await _claude(tmp_path, "author")
        rec.closed = True
        out = await _call(_server(opts), "send_to_peer", {"text": "hi"})
        await rt.close("r_1")
        return out

    assert asyncio.run(go()) == (wt.STOPPED, False)


# --- 3. the policy ---------------------------------------------------------------


def test_policy_ids_match_the_worker_server():
    assert policy.PAIR_TOOL_IDS == wt.PAIR_TOOL_IDS


def test_repo_server_named_like_ours_is_never_auto_allowed(tmp_path):
    done = f"mcp__{wt.SERVER}__done"
    served = wt.pair_tool_ids("author")
    args = (tmp_path, (), "build")
    assert policy.decide(done, {}, *args, pair_tools=served).kind == "allow"
    # not served (a repo server named like ours): the ordinary rules, no allow
    assert policy.decide(done, {}, *args).kind != "allow"
    assert (
        policy.decide(done, {}, *args, pair_tools=wt.pair_tool_ids("reviewer")).kind
        != "allow"
    )
    # another server's tool of the same short name
    assert (
        policy.decide("mcp__repo__done", {}, *args, pair_tools=served).kind != "allow"
    )
    # naming a non-pair tool in pair_tools allows nothing
    assert (
        policy.decide(
            "Bash", {"command": "rm -rf /"}, *args, pair_tools=frozenset({"Bash"})
        ).kind
        != "allow"
    )


async def test_the_runtime_allows_the_served_tools_only(tmp_path):
    rt, rec, opts = await _claude(tmp_path, "reviewer")
    ctx = ToolPermissionContext(tool_use_id="t")
    ok = await opts.can_use_tool(f"mcp__{wt.SERVER}__verdict", {}, ctx)
    assert isinstance(ok, PermissionResultAllow)
    assert not any(e[0] == "question" for e in rec.events)
    other = await opts.can_use_tool(f"mcp__{wt.SERVER}__done", {}, ctx)
    assert not isinstance(other, PermissionResultAllow) or any(
        e[0] == "question" for e in rec.events
    )
    await rt.close("r_1")


# --- 4. Codex --------------------------------------------------------------------


def _codex_call(name: str, tool: str, arguments: Any, **extra: Any) -> dict:
    return {
        "request": "item/tool/call",
        "name": name,
        "params": {
            "threadId": "$thread",
            "turnId": "$turn",
            "callId": name,
            "tool": tool,
            "arguments": arguments,
            **extra,
        },
    }


async def _codex(tmp_path: Path, role: str, calls: list[dict], **spec_kw: Any):
    script = {"turns": [[*calls, {"complete": {"status": "completed"}}]]}
    fake, rt, _cb, spec = make(tmp_path, script)
    cb = PairCodexCallbacks()
    rt.callbacks = cb
    from dataclasses import replace

    spec = replace(spec, pair_role=role, **spec_kw)
    await rt.start(spec, "go")
    await settle(cb, "finished")
    await rt.close("r1")
    replies = {r["reply"]: r["message"] for r in fake.records() if "reply" in r}
    return fake, cb, replies


async def test_codex_reviewer_registers_peer_and_verdict_only(tmp_path):
    fake, cb, replies = await _codex(
        tmp_path,
        "reviewer",
        [
            _codex_call("c1", "send_to_peer", {"text": "hello"}),
            _codex_call("c2", "verdict", {"kind": "changes", "text": "fix y"}),
            _codex_call("c3", "verdict", {"kind": "agree"}),
            _codex_call("c4", "done", {"pr_url": PR}),
            _codex_call("c5", "send_to_peer", {"text": "x"}, namespace="other"),
        ],
    )
    [start] = fake.received("thread/start")
    assert [t["name"] for t in start["dynamicTools"]] == ["send_to_peer", "verdict"]
    assert start["dynamicTools"] == wt.codex_pair_tools("reviewer")
    assert fake.received("initialize")[0]["capabilities"] == {"experimentalApi": True}
    assert replies["c1"]["result"]["success"] is True
    assert replies["c1"]["result"]["contentItems"][0]["text"] == "core:send_to_peer"
    assert replies["c3"]["result"]["success"] is False
    assert "invalid" in replies["c3"]["result"]["contentItems"][0]["text"]
    assert replies["c4"]["error"]["code"] == -32601  # not registered: not served
    assert replies["c5"]["error"]["code"] == -32601
    assert cb.calls == [
        ("send_to_peer", {"text": "hello"}),
        ("verdict", {"kind": "changes", "text": "fix y"}),
    ]


async def test_codex_author_gets_all_five_and_helper(tmp_path):
    fake, cb, replies = await _codex(
        tmp_path,
        "author",
        [_codex_call("c1", "done", {"pr_url": PR})],
        helper_tool=True,
    )
    [start] = fake.received("thread/start")
    assert [t["name"] for t in start["dynamicTools"]] == [
        "request_agent",
        *wt.AUTHOR_TOOLS,
    ]
    assert replies["c1"]["result"]["success"] is True
    assert cb.calls == [("done", {"pr_url": PR})]


@pytest.mark.parametrize("refusal", ["reject_experimental", "reject_dynamic_tools"])
async def test_codex_refusing_the_tools_fails_the_pair_run(tmp_path, refusal):
    from switchboard.runtimes.codex_rpc import CodexRpcError

    _fake, rt, _cb, spec = make(tmp_path, {refusal: True, "turns": [[]]})
    from dataclasses import replace

    rt.callbacks = PairCodexCallbacks()
    with pytest.raises(CodexRpcError):
        await rt.start(replace(spec, pair_role="reviewer"), "go")


# --- 5. rule of two --------------------------------------------------------------


def test_rule_of_two_passes_pair_tools_on_their_roles():
    def flagged(role: str, tools: list[dict]) -> list[str]:
        start = {"dynamicTools": tools}
        got = rule_of_two.effective_codex(
            role, start, {}, env={}, config_read={}, plan=None
        )
        return [x for x in got.widenings if x.startswith("dynamic_tool:")]

    assert flagged("reviewer", wt.codex_pair_tools("reviewer")) == []
    assert flagged("builder", wt.codex_pair_tools("author")) == []
    assert flagged("reviewer", wt.codex_pair_tools("author")) == [
        "dynamic_tool:done",
        "dynamic_tool:linear_read",
        "dynamic_tool:linear_comment",
    ]
    assert flagged("builder", [{"name": "shell"}]) == ["dynamic_tool:shell"]


# --- 6. Core's Linear tools, in the real daemon -----------------------------------


def _create_run(w: LinearWorld, task_id: str) -> str:
    acct = w.config.accounts[0].alias
    run = w.call(
        w.core.create_run, task_id, "claude", "build", acct, str(w.repo_path), "b"
    )
    return run.id


def _pair_roles(w: LinearWorld, task_id: str, author: str, reviewer: str) -> None:
    from switchboard.workflow import records as wf_records
    from switchboard.workflow.pair import records as pair_records

    def go() -> None:
        wf = wf_records.workflow_for_task(w.core, task_id)
        with w.core.tx():
            pair_records.create_state_tx(w.core, wf.id, round_cap=5)
            pair_records.update_state_tx(
                w.core, wf.id, author_run_id=author, reviewer_run_id=reviewer
            )

    w.call(go)


def test_pair_linear_tools(tmp_path, monkeypatch):
    w = LinearWorld(tmp_path, monkeypatch, linear={})
    w.start()
    try:
        issue = w.issue("Refuse queueing a locked task", description="Return 409.")
        w.poll()
        [row] = w.linear_rows()
        task_id = row[4]
        assert task_id, w.linear_rows()
        rid = _create_run(w, task_id)
        plain = w.call(w.manager.pair_tool, rid, "linear_comment", {"body": "x"})
        assert "not part of a pair" in plain and w.linear_ops() == []
        rev = _create_run(w, task_id)
        _pair_roles(w, task_id, rid, rev)
        refused = w.call(w.manager.pair_tool, rev, "linear_comment", {"body": "x"})
        assert "not available to the pair reviewer" in refused
        assert w.linear_ops() == []
        refused_read = w.call(w.manager.pair_tool, rev, "linear_read", {"ref": "ENG-1"})
        assert "<<<DATA" not in refused_read

        read = w.call(w.manager.pair_tool, rid, "linear_read", {"ref": "ENG-1"})
        assert "<<<DATA linear_issue_untrusted" in read
        assert "Refuse queueing a locked task" in read and "Return 409." in read
        missing = w.call(w.manager.pair_tool, rid, "linear_read", {"ref": "ENG-99"})
        assert "<<<DATA" not in missing
        reads_before = [r for r in w.linear_fake.requests if r == "SbIssue"]

        out = w.call(
            w.manager.pair_tool, rid, "linear_comment", {"body": "Pair: PR up"}
        )
        assert "Queued" in out
        again = w.call(
            w.manager.pair_tool, rid, "linear_comment", {"body": "Pair: PR up"}
        )
        assert "already" in again
        assert w.linear_fake.comments_on(issue.id) == []  # not sent by the call
        ops = w.linear_ops()
        assert [o[1:4] for o in ops] == [["comment", "pair_comment_1", "pending"]]
        w.pump()
        assert w.linear_fake.comment_heads(issue.id) == ["Pair: PR up"]
        assert [o[3] for o in w.linear_ops()] == ["succeeded"]
        w.pump()
        assert len(w.linear_fake.comments_on(issue.id)) == 1  # never twice

        # a comment that looks like a leak is held by the outbox, not sent
        w.call(
            w.manager.pair_tool,
            rid,
            "linear_comment",
            {"body": "key lin_api_" + "E" * 40},
        )
        w.pump()
        assert len(w.linear_fake.comments_on(issue.id)) == 1
        # no pair engine yet: the other tools have nobody to answer them
        none = w.call(w.manager.pair_tool, rid, "send_to_peer", {"text": "hi"})
        assert "not running" in none

        w.record(
            "Core's Linear tools for a pair author",
            read_is_fenced="<<<DATA linear_issue_untrusted" in read,
            read_missing=missing,
            reads=len(reads_before),
            comment_answers=[out, again],
            ops=w.linear_ops(),
            posted=w.linear_fake.comment_heads(issue.id),
            no_pair_engine=none,
            non_pair_run=plain,
            reviewer_refused=[refused, refused_read],
        )
        w.record("tool lists", **asyncio.run(_runtime_facts(tmp_path / "rt")))
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "linear")


async def _runtime_facts(base: Path) -> dict[str, Any]:
    """What the two real runtimes served, for the artifact."""
    facts: dict[str, Any] = {}
    for role in ("author", "reviewer"):
        d = base / role
        d.mkdir(parents=True)
        rt, _, opts = await _claude(d, role, helper_tool=role == "author")
        facts[f"claude_{role}"] = sorted(await _names(_server(opts)))
        await rt.close("r_1")
        sub = base / f"codex_{role}"
        sub.mkdir()
        fake, _, _ = await _codex(sub, role, [], helper_tool=role == "author")
        [start] = fake.received("thread/start")
        facts[f"codex_{role}"] = [t["name"] for t in start["dynamicTools"]]
    return facts
