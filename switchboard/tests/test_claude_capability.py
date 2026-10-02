# switchboard/tests/test_claude_capability.py
"""Claude enforces the role capability twice (M3b Task 4, Review Focus 3).

Failure modes pinned here: a repo's `.claude/settings.json` `permissions.allow`
(evaluated by the CLI BEFORE `can_use_tool`) lets a read-only role edit source
or run `Bash(*)`, because no PreToolUse hook answers first; the hook returns
`allow` (which would skip the operator for things the CLI would otherwise ask)
instead of passing; a build run gets the hook (changing M2 behaviour);
`can_use_tool` turns a denied edit into an operator question; a read-only Bash
command that may write is auto-allowed instead of asked; the hook matches only
some tools.
"""

from dataclasses import replace
from pathlib import Path

from claude_agent_sdk import (
    PermissionResultAllow,
    PermissionResultDeny,
    ToolPermissionContext,
)

from switchboard.runtimes.claude import ClaudeRuntime
from tests.test_claude_runtime import FakeClient, Recorder, spec


async def open_run(tmp_path: Path, capability: str):
    FakeClient.instances.clear()
    (tmp_path / ".switchboard").mkdir(exist_ok=True)
    (tmp_path / ".switchboard" / "up").symlink_to("..")
    rt = ClaudeRuntime(client_factory=FakeClient)
    rt.callbacks = Recorder()
    s = replace(spec(tmp_path), capability=capability)
    await rt.start(s, "go")
    return rt, FakeClient.instances[0], s


async def run_hook(client, tool: str, tool_input: dict) -> dict:
    [matcher] = client.options.hooks["PreToolUse"]
    assert matcher.matcher is None  # every tool, MCP included
    [hook] = matcher.hooks
    return await hook(
        {"tool_name": tool, "tool_input": tool_input, "hook_event_name": "PreToolUse"},
        "tu1",
        {"signal": None},
    )


async def test_build_runs_have_no_capability_hook(tmp_path) -> None:
    _, client, _ = await open_run(tmp_path, "build")
    assert not client.options.hooks
    assert client.options.setting_sources == ["project"]


async def test_read_only_hook_denies_edits_and_asks_for_the_unknown(tmp_path) -> None:
    _, client, _ = await open_run(tmp_path, "read_only")
    for path in ("src/x.py", ".switchboard/../src/x.py", ".switchboard/up/src/x.py"):
        deny = await run_hook(client, "Edit", {"file_path": path})
        out = deny["hookSpecificOutput"]
        assert out["hookEventName"] == "PreToolUse"
        assert out["permissionDecision"] == "deny"
        assert ".switchboard" in out["permissionDecisionReason"]
    for command in ("uv run pytest", "sed -i s/a/b/ x", "git commit -m x", "tee f"):
        ask = await run_hook(client, "Bash", {"command": command})
        # "ask" beats a repo allow rule such as Bash(*)
        assert ask["hookSpecificOutput"]["permissionDecision"] == "ask"
    mcp = await run_hook(client, "mcp__x__write", {})
    assert mcp["hookSpecificOutput"]["permissionDecision"] == "ask"
    # nothing to decide: the normal flow (and can_use_tool) continues
    assert await run_hook(client, "Write", {"file_path": ".switchboard/plan.md"}) == {}
    assert await run_hook(client, "Bash", {"command": "git status"}) == {}
    assert await run_hook(client, "Read", {"file_path": "src/x.py"}) == {}


async def test_read_only_hook_survives_odd_input(tmp_path) -> None:
    _, client, _ = await open_run(tmp_path, "read_only")
    [matcher] = client.options.hooks["PreToolUse"]
    [hook] = matcher.hooks
    out = await hook({"hook_event_name": "PreToolUse"}, None, {"signal": None})
    assert out["hookSpecificOutput"]["permissionDecision"] == "ask"
    out = await hook(
        {"tool_name": "Write", "tool_input": "x", "hook_event_name": "PreToolUse"},
        None,
        {"signal": None},
    )
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


async def test_read_only_can_use_tool_denies_without_asking_the_operator(
    tmp_path,
) -> None:
    rt, client, _ = await open_run(tmp_path, "read_only")
    ctx = ToolPermissionContext(tool_use_id="t")
    for path in ("src/x.py", ".switchboard/../src/x.py", ".switchboard/up/x.py"):
        denied = await client.options.can_use_tool("Write", {"file_path": path}, ctx)
        assert isinstance(denied, PermissionResultDeny)
        assert ".switchboard" in denied.message and not denied.interrupt
    allowed = await client.options.can_use_tool(
        "Write", {"file_path": ".switchboard/p.md"}, ctx
    )
    assert isinstance(allowed, PermissionResultAllow)
    allowed = await client.options.can_use_tool("Bash", {"command": "git log"}, ctx)
    assert isinstance(allowed, PermissionResultAllow)
    assert [e for e in rt.callbacks.events if e[0] == "question"] == []
    rt.callbacks.answer = {"allow": False}
    await client.options.can_use_tool("Bash", {"command": "sed -i s/a/b/ x"}, ctx)
    await client.options.can_use_tool("Bash", {"command": "uv run pytest"}, ctx)
    assert [e[1] for e in rt.callbacks.events if e[0] == "question"] == [
        "permission",
        "permission",
    ]


async def test_build_can_use_tool_keeps_the_m2_behaviour(tmp_path) -> None:
    rt, client, _ = await open_run(tmp_path, "build")
    ctx = ToolPermissionContext(tool_use_id="t")
    ok = await client.options.can_use_tool("Edit", {"file_path": "src/x.py"}, ctx)
    assert isinstance(ok, PermissionResultAllow)
    ok = await client.options.can_use_tool("Bash", {"command": "uv run pytest"}, ctx)
    assert isinstance(ok, PermissionResultAllow)
    assert [e for e in rt.callbacks.events if e[0] == "question"] == []
    rt.callbacks.answer = {"allow": False}
    no = await client.options.can_use_tool("Edit", {"file_path": "/etc/x"}, ctx)
    assert isinstance(no, PermissionResultDeny)
    assert [e[1] for e in rt.callbacks.events if e[0] == "question"] == ["permission"]
