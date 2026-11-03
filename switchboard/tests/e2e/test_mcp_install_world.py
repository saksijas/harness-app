"""049 Task 12, the E2E world (spec 2026-11-03-049 §11): the daemon as
app.build wires it. The orchestrator's install_mcp drafts a stdio server
from the operator's message (the real fake MCP server, tests/fakes), the
operator saves its key through the API, Core probes the real process,
the operator approves, the orchestrator's next session loads it (the real
brain factory) and its read-only tool runs unasked; a remove_mcp then
unloads it.

Failure modes, written before the code:
1. a joint is not wired (the daemon's installer, the API, the tool, the
   brain's loader): the flow stops at a 404, "not available", or a session
   without the server;
2. the value typed on the card reaches an API response, an event or a row;
3. the server loads before approve, or after its removal.
"""

import json
import sys
import time
from pathlib import Path

from claude_agent_sdk import PermissionResultAllow
from claude_agent_sdk.types import ToolPermissionContext
from fastapi.testclient import TestClient

from switchboard.app import build, claude_brain_factory
from switchboard.orchestrator.agent import WakeContext
from switchboard.orchestrator.tools import OrchestratorTools
from switchboard.runtimes.fake import FakeRuntime
from tests.test_claude_brain import FakeClient

H = {"Tailscale-User-Login": "me@example.com"}
FAKE = str(Path(__file__).resolve().parents[1] / "fakes" / "fake_mcp_server.py")
SECRET = "sk-e2e-0123456789"


async def _noop(text: str) -> None:
    return None


def wait_state(client, install_id, state, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rows = client.get("/api/mcp-installs?state=all", headers=H).json()["installs"]
        row = next(r for r in rows if r["id"] == install_id)
        if row["state"] == state:
            return row
        if row["state"] == "failed":
            raise AssertionError(row["error"])
        time.sleep(0.05)
    raise AssertionError(f"{install_id} never reached {state}: {row['state']}")


def open_brain(config, manager):
    FakeClient.instances.clear()
    tools = OrchestratorTools(manager, _noop)
    brain = claude_brain_factory(config)(tools)
    brain.client_factory = FakeClient
    return brain


def test_install_approve_load_remove(config):
    app, manager = build(config, runtimes={"claude": FakeRuntime()})
    with TestClient(app) as client:
        core = manager.core
        portal = client.portal  # the app's own loop, where kick() runs

        def tool(name, args, text):
            msg = core.record_message("user_to_orch", "web", text)
            wake = WakeContext(kind="user_message", message_id=msg.id)
            t = OrchestratorTools(manager, _noop, wake=wake)
            res = portal.call(getattr(t, name), args)
            assert not res.get("is_error"), res
            return json.loads(res["content"][0]["text"])

        got = tool(
            "install_mcp",
            {"name": "fakemcp", "command": sys.executable, "args": [FAKE],
             "env_keys": ["TOKEN"], "reason": "operator asked"},
            "please install the fakemcp server",
        )  # fmt: skip
        assert got["state"] == "needs_secrets"
        iid = got["install_id"]
        brain = open_brain(config, manager)
        portal.call(brain.open, None)
        assert set(FakeClient.instances[-1].options.mcp_servers) == {"switchboard"}

        r = client.post(f"/api/mcp-installs/{iid}/secrets", headers=H,
                        json={"values": {"TOKEN": SECRET}})  # fmt: skip
        assert r.status_code == 200 and SECRET not in r.text
        ready = wait_state(client, iid, "ready")
        assert [t["name"] for t in ready["tools"]] == [
            "list_issues", "create_issue", "resolve_issue",
        ]  # fmt: skip
        assert ready["tools"][0]["read_only"] is True
        r = client.post(f"/api/mcp-installs/{iid}/approve", headers=H)
        assert r.status_code == 200 and r.json()["state"] == "active"

        portal.call(brain.open, None)
        servers = FakeClient.instances[-1].options.mcp_servers
        assert servers["fakemcp"]["env"] == {"TOKEN": SECRET}
        allowed = portal.call(
            brain._can_use_tool,
            "mcp__fakemcp__list_issues",
            {},
            ToolPermissionContext(),
        )
        assert isinstance(allowed, PermissionResultAllow)

        rm = tool("remove_mcp", {"name": "fakemcp"}, "remove fakemcp please")
        r = client.post(f"/api/mcp-installs/{rm['install_id']}/approve", headers=H)
        assert r.json()["state"] == "removed"
        portal.call(brain.open, None)
        assert set(FakeClient.instances[-1].options.mcp_servers) == {"switchboard"}
        active = client.get("/api/mcp-installs?state=active", headers=H).json()
        assert active["installs"] == []

        for table in ("events", "mcp_installs", "mcp_pins", "messages"):
            for row in core.conn.execute(f"SELECT * FROM {table}"):
                assert SECRET not in json.dumps([str(x) for x in tuple(row)]), table
