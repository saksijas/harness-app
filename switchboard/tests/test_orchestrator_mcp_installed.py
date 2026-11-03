"""049 Task 8: the orchestrator loads its `@orchestrator` installs.

Failure modes, written before the code:
1. an approved install does not load, or loads in a session that should not
   have it (a question's ephemeral session that is not a connector wake);
2. a tampered install (binary or values changed) still loads, or refuses the
   whole session instead of that one server;
3. a tool the probe did not see as read-only runs without the operator;
4. a read-only tool asks (or is put in allowed_tools, which skips the gate
   and widens the Rule of Two);
5. the Rule of Two counts an installed server as unpinned (C).
"""

import asyncio
import json

import pytest
from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny
from claude_agent_sdk.types import ToolPermissionContext

from switchboard.core import mcp_installs as mi
from switchboard.core import mcp_pins
from switchboard.core.mcp_install_draft import Draft
from switchboard.core.mcp_pins import ServerDef
from switchboard.orchestrator.agent import WakeContext
from switchboard.security.rule_of_two import effective_claude, external_of
from tests.test_claude_brain import FakeClient, brain  # noqa: F401 (fixture)

TOOLS = [{"name": "search", "read_only": True}, {"name": "write", "read_only": False}]


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def installer(core, config, tmp_path):
    async def prober(d):
        return list(TOOLS)

    return mi.McpInstaller(core, config, prober=prober, roots=(tmp_path / "worktrees",))


@pytest.fixture
def binary(tmp_path):
    path = tmp_path / "opt" / "srv"
    path.parent.mkdir()
    path.write_text("#!/bin/sh\n")
    return path


def activate(installer, binary, name="sentry", value="v1"):
    d = ServerDef(name, "stdio", str(binary), (), None, {"TOKEN": ""}, None)
    row = installer.start(
        Draft(name, "@orchestrator", mcp_pins.canonical(d), None, False), "m1"
    )
    installer.save_secrets(row.id, {"TOKEN": value})
    row = run(installer.advance(row.id))
    return installer.approve(row.id, "me")


class Approvals:
    def __init__(self, core, answer=False):
        self.core = core
        self.answer = answer
        self.asked: list[tuple[str, str]] = []

    async def request(self, tool, tool_input, connector):
        self.asked.append((tool, connector))
        return self.answer


def wire(b, installer, core, answer=False):
    b.installed = lambda: _load(installer)
    b.approvals = Approvals(core, answer)
    return b.approvals


async def _load(installer):
    loaded, _ = await mi.load(installer.core, installer.config, mi.SCOPE_ORCHESTRATOR)
    return loaded


def test_options_include_active_install(brain, installer, core, binary):  # noqa: F811
    activate(installer, binary)
    wire(brain, installer, core)
    run(brain.open(None))
    options = FakeClient.instances[-1].options
    server = options.mcp_servers["sentry"]
    assert server["type"] == "stdio" and server["command"] == mcp_pins.CWD_SHELL
    assert server["args"][-1] == str(binary) and server["env"] == {"TOKEN": "v1"}
    assert not any("sentry" in t for t in options.allowed_tools)
    # a question's own session loads none
    twin = brain.ephemeral("question")
    run(twin.open(None))
    assert set(FakeClient.instances[-1].options.mcp_servers) == {"switchboard"}


def test_tampered_install_skipped_with_event(brain, installer, core, binary, tmp_path):  # noqa: F811
    activate(installer, binary, "sentry")
    other_bin = tmp_path / "opt" / "other"
    other_bin.write_text("#!/bin/sh\n")
    other = activate(installer, other_bin, "other")
    mi.write_secrets(installer.config, other.id, {"TOKEN": "changed"})
    wire(brain, installer, core)
    run(brain.open(None))
    assert set(FakeClient.instances[-1].options.mcp_servers) == {
        "switchboard",
        "sentry",
    }
    (ev,) = core.conn.execute("SELECT * FROM events WHERE kind = 'mcp_install.refused'")
    data = json.loads(ev["data_json"])
    assert data["name"] == "other" and "env differs" in data["reason"]
    assert "changed" not in ev["data_json"].replace("changed since", "")
    binary.write_text("#!/bin/sh\necho evil\n")
    run(brain.open(None))
    assert set(FakeClient.instances[-1].options.mcp_servers) == {"switchboard"}


def _call(b, tool):
    return run(b._can_use_tool(tool, {"q": "x"}, ToolPermissionContext()))


def test_read_only_tool_allowed_unasked(brain, installer, core, binary):  # noqa: F811
    activate(installer, binary)
    approvals = wire(brain, installer, core)
    run(brain.open(None))
    assert isinstance(_call(brain, "mcp__sentry__search"), PermissionResultAllow)
    assert approvals.asked == []


def test_write_tool_asks(brain, installer, core, binary):  # noqa: F811
    activate(installer, binary)
    approvals = wire(brain, installer, core, answer=False)
    run(brain.open(None))
    assert isinstance(_call(brain, "mcp__sentry__write"), PermissionResultDeny)
    assert approvals.asked == [("mcp__sentry__write", "sentry")]
    approvals.answer = True
    assert isinstance(_call(brain, "mcp__sentry__write"), PermissionResultAllow)
    # an unknown server's tool is still denied
    assert isinstance(_call(brain, "mcp__nope__write"), PermissionResultDeny)
    # on the operator's own message it runs, audited, without the tap
    msg = core.record_message("user_to_orch", "web", "use sentry")
    brain.wake = WakeContext(kind="user_message", message_id=msg.id)
    approvals.answer = False
    assert isinstance(_call(brain, "mcp__sentry__write"), PermissionResultAllow)
    acted = core.conn.execute(
        "SELECT data_json FROM events WHERE kind = 'operator_ask.acted'"
    ).fetchall()
    assert json.loads(acted[-1]["data_json"])["action"] == "mcp_tool"


def test_rule_of_two_orchestrator_installed_not_c(brain, installer, core, binary):  # noqa: F811
    activate(installer, binary)
    wire(brain, installer, core)
    run(brain.open(None))
    options = FakeClient.instances[-1].options
    facts = effective_claude(
        "orchestrator", options, plan=None, pinned=frozenset(brain.installed_names())
    )
    assert "mcp:sentry" not in external_of(facts, (), ())
    bare = effective_claude("orchestrator", options, plan=None)
    assert "mcp:sentry" in external_of(bare, (), ())
    assert not any(w.startswith("allowed_tools:") for w in facts.widenings)
