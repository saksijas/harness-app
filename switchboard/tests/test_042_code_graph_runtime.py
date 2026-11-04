"""042 Task 3: the policy fence and the Claude runtime.

Failure modes, written before the code:
1. a graph call reads another worktree (or the server's default graph),
   under skip permissions or full access too;
2. a PR tool (gh, the network) runs;
3. a server that is missing or off its pin fails the run, or loads;
4. the graph is never refreshed before a call, or refreshed for other tools;
5. the prompt names a graph the run does not have.
"""

import asyncio
from pathlib import Path

import pytest

from switchboard.core import code_graph
from switchboard.core import mcp_installs as mi
from switchboard.core import mcp_pins
from switchboard.runtimes import policy
from switchboard.runtimes.base import RunSpec
from switchboard.runtimes.claude import (
    ClaudeRuntime,
    _capability_hooks,
    graph_prompt_line,
)

WT = Path("/w/app/t_1")
Q = "mcp__code_graph__query_graph"


def decide(tool, inp, **kw):
    return policy.decide(tool, inp, WT, (), "build", code_graph=WT, **kw)


def test_own_worktree_allowed():
    for t in code_graph.GRAPH_TOOLS:
        d = decide(f"mcp__code_graph__{t}", {"project_path": str(WT)})
        assert d.kind == "allow", t
    assert decide(Q, {"project_path": str(WT) + "/"}).kind == "allow"


@pytest.mark.parametrize(
    "inp", [{}, {"project_path": "/w/app/t_2"}, {"project_path": 3},
            {"project_path": "/w/app/t_1/../t_2"}],
)  # fmt: skip
def test_other_path_denied_everywhere(inp):
    for kw in ({}, {"skip_permissions": True}, {"full_access": True}):
        d = decide(Q, inp, **kw)
        assert d.kind == "deny" and str(WT) in d.reason, kw


def test_pr_tools_denied():
    for t in ("list_prs", "get_pr_impact", "triage_prs"):
        d = decide(f"mcp__code_graph__{t}", {"project_path": str(WT)},
                   skip_permissions=True)  # fmt: skip
        assert d.kind == "deny"


def test_without_graph_nothing_changes():
    d = policy.decide("Read", {"file_path": str(WT / "a")}, WT, (), "build")
    assert d == policy.decide(
        "Read", {"file_path": str(WT / "a")}, WT, (), "build", code_graph=WT
    )


class Callbacks:
    def __init__(self):
        self.events, self.fresh = [], []

    async def record_runtime_event(self, run_id, kind, data):
        self.events.append((kind, data))

    async def code_graph_fresh(self, run_id):
        self.fresh.append(run_id)
        return "fresh"


def spec_with(tmp_path, pinned: bool) -> RunSpec:
    binary = tmp_path / "opt" / "graphify-mcp"
    binary.parent.mkdir(exist_ok=True)
    binary.write_text("#!/bin/sh\n")
    d = mcp_pins.ServerDef(
        "code_graph", "stdio", str(binary), (), None, {"GRAPHIFY_BACKEND": "none"},
        None,
    )  # fmt: skip
    pins = ()
    if pinned:
        path, digest, files = mcp_pins.hash_files(d, ())
        pins = (
            mcp_pins.Pin(
                "p", "@code_graph:app", "claude", "code_graph",
                mcp_pins.definition_sha256(d), "{}", mcp_pins.env_sha256(d),
                path, digest, tuple(files), "core", "now",
            ),
        )  # fmt: skip
    loaded = mi.Loaded(server=d, read_only=frozenset(code_graph.GRAPH_TOOLS),
                       install_id="code_graph")  # fmt: skip
    return RunSpec(
        run_id="r1", cwd=WT, config_dir=tmp_path, model=None, session_id=None,
        auto_allow_commands=(),
        installed_mcp=(loaded,), installed_pins=mcp_pins.PinSet(
            "@code_graph:app", "claude", pins, ()),
        code_graph=WT,
    )  # fmt: skip


def runtime():
    rt = ClaudeRuntime.__new__(ClaudeRuntime)
    rt.callbacks = Callbacks()
    return rt


def test_loaded_is_recorded(tmp_path):
    rt = runtime()
    servers = asyncio.run(rt._installed_servers(spec_with(tmp_path, True)))
    assert list(servers) == ["code_graph"]
    assert [k for k, _ in rt.callbacks.events] == ["run.runtime.code_graph_loaded"]


def test_unpinned_is_quiet(tmp_path):
    rt = runtime()
    servers = asyncio.run(rt._installed_servers(spec_with(tmp_path, False)))
    assert servers == {}
    ((kind, data),) = rt.callbacks.events
    assert kind == "run.runtime.code_graph_unavailable"
    assert "not pinned" in data["reason"] and "doctor" in data["fix"]


def test_missing_binary_is_quiet(tmp_path):
    rt = runtime()
    spec = spec_with(tmp_path, True)
    Path(spec.installed_mcp[0].server.command).unlink()
    assert asyncio.run(rt._installed_servers(spec)) == {}
    assert rt.callbacks.events[0][0] == "run.runtime.code_graph_unavailable"


def test_hook_refreshes_before_graph_calls_only(tmp_path):
    spec = spec_with(tmp_path, True)
    seen = []

    async def fresh():
        seen.append(1)

    hooks = _capability_hooks(spec, graph_fresh=fresh)
    hook = hooks["PreToolUse"][0].hooks[0]
    out = asyncio.run(
        hook({"tool_name": Q, "tool_input": {"project_path": str(WT)}}, "t", None)
    )
    assert out == {} and seen == [1]
    asyncio.run(hook({"tool_name": "Read", "tool_input": {"file_path": "/x"}}, "t", None))
    out = asyncio.run(hook({"tool_name": Q, "tool_input": {"project_path": "/x"}}, "t", None))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert seen == [1]


def test_prompt_line_names_the_worktree():
    line = graph_prompt_line(WT)
    assert f'"{WT}"' in line and "query_graph" in line and "shortest_path" in line


class OpenRecorder(Callbacks):
    async def session_started(self, run_id, session_id): ...
    async def activity(self, run_id): ...
    async def message(self, run_id, text): ...
    async def turn_finished(self, run_id, summary): ...
    async def failed(self, run_id, kind, detail): ...


def opened(tmp_path, pinned):
    from dataclasses import replace

    from tests.test_claude_runtime import FakeClient

    FakeClient.instances.clear()
    s = replace(spec_with(tmp_path, pinned), cwd=tmp_path, code_graph=tmp_path,
                instructions="persona")  # fmt: skip
    rt = ClaudeRuntime(client_factory=FakeClient)
    rt.callbacks = OpenRecorder()

    async def go():
        await rt.start(s, "do it")
        await asyncio.sleep(0)  # the warm build is scheduled
        await rt.close(s.run_id)

    asyncio.run(go())
    return FakeClient.instances[0].options, rt.callbacks


def test_open_with_graph(tmp_path):
    options, rec = opened(tmp_path, True)
    assert "code_graph" in options.mcp_servers
    append = options.system_prompt["append"]
    assert append.startswith("persona\n\n") and f'"{tmp_path}"' in append
    assert rec.fresh == ["r1"]  # the first build started at open


def test_open_without_graph_says_nothing(tmp_path):
    options, rec = opened(tmp_path, False)
    assert "code_graph" not in (options.mcp_servers or {})
    assert options.system_prompt["append"] == "persona" and rec.fresh == []
