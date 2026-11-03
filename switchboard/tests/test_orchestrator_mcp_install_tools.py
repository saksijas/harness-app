"""049 Task 7: install_mcp and remove_mcp, the orchestrator's drafts.

Failure modes, written before the code:
1. a draft is made outside the operator's own message (a worker's text or a
   question's wake starts an install);
2. the tool result, the tool log or the audit event carries a pasted value
   or a tool description;
3. a scope names a repo that is not registered;
4. a removal is drafted for a server that is not installed;
5. the install loads before the operator approves.
"""

import asyncio
import json

import pytest

from switchboard.core import mcp_installs as mi
from switchboard.core import mcp_pins
from switchboard.orchestrator.agent import WakeContext
from switchboard.orchestrator.tools import OrchestratorTools

SECRET = "sk-live-0123456789"


async def _noop(text: str) -> None:
    return None


def ok(result):
    assert not result.get("is_error"), result
    return json.loads(result["content"][0]["text"])


def err(result) -> str:
    assert result.get("is_error") is True, result
    return result["content"][0]["text"]


@pytest.fixture
def world(harness, tmp_path):
    async def prober(d):
        return [{"name": "search", "read_only": True}]

    installer = mi.McpInstaller(
        harness.core, harness.manager.config, prober=prober,
        roots=(tmp_path / "worktrees",),
    )  # fmt: skip
    harness.manager.mcp_installer = installer
    harness.installer = installer

    def tools_for(text: str, kind: str = "user_message"):
        msg = harness.core.record_message("user_to_orch", "web", text)
        wake = WakeContext(
            kind=kind, message_id=msg.id if kind == "user_message" else None
        )
        return OrchestratorTools(harness.manager, _noop, wake=wake)

    harness.tools_for = tools_for
    return harness


def all_text(core) -> str:
    rows = []
    for table in ("events", "mcp_installs", "mcp_pins"):
        rows += [
            json.dumps([str(x) for x in tuple(r)])
            for r in core.conn.execute(f"SELECT * FROM {table}")
        ]
    return "\n".join(rows)


async def test_refused_outside_user_wake(world):
    for kind in ("events", "routine_question", "question"):
        tools = world.tools_for("install sentry", kind=kind)
        text = err(
            await tools.install_mcp(
                {"name": "sentry", "url": "https://mcp.sentry.dev/mcp"}
            )
        )
        assert (
            "only during a wake caused by a user message" in text
            or "not available" in text
        )
        err(await tools.remove_mcp({"name": "sentry"}))
    assert mi.list_installs(world.core) == []


async def test_install_drafts_and_audits(world):
    tools = world.tools_for("please install the Sentry MCP")
    got = ok(await tools.install_mcp({
        "name": "sentry", "url": "https://mcp.sentry.dev/mcp",
        "header_keys": ["Authorization"], "reason": "operator asked",
    }))  # fmt: skip
    assert got["state"] == "needs_secrets" and got["scope"] == "@orchestrator"
    assert "approves it on the dashboard" in got["note"]
    (row,) = mi.list_installs(world.core)
    assert row.id == got["install_id"] and row.message_id == tools.wake.message_id
    acted = [
        r
        for r in world.core.conn.execute(
            "SELECT * FROM events WHERE kind = 'operator_ask.acted'"
        )
    ]
    assert (
        len(acted) == 1 and json.loads(acted[0]["data_json"])["action"] == "mcp_install"
    )
    # nothing loads before approve
    assert mcp_pins.live_pins(world.core, "@orchestrator", "claude") == {}
    # the message must name it
    tools = world.tools_for("please help")
    assert "does not name this server" in err(
        await tools.install_mcp(
            {"name": "linear2", "url": "https://mcp.linear.app/mcp"}
        )
    )


async def test_result_has_no_values_or_descriptions(world):
    snippet = {
        "sentry": {
            "command": "npx",
            "args": ["-y", "sentry-mcp@1.0.0"],
            "env": {"TOKEN": SECRET},
        }
    }
    tools = world.tools_for(f"install sentry: {json.dumps(snippet)}")
    result = await tools.install_mcp({"name": "sentry", "snippet": snippet})
    got = ok(result)
    assert got["dropped_values"] is True and "rotated" in got["note"]
    assert SECRET not in json.dumps(result)
    # the audit's copy of the message, the tool log and the rows: no value
    assert SECRET not in all_text(world.core)
    (row,) = mi.list_installs(world.core)
    assert row.package["package"] == "sentry-mcp" and row.env_keys == ["TOKEN"]
    # a probed tool's description never reaches the result (only names exist)
    assert "description" not in json.dumps(result)


async def test_unknown_repo_scope(world):
    tools = world.tools_for("install sentry for the jam")
    text = err(
        await tools.install_mcp(
            {
                "name": "sentry",
                "url": "https://mcp.sentry.dev",
                "scope": {"kind": "jam", "repo": "nope"},
            }
        )
    )
    assert "registered repo alias" in text and "app" in text
    got = ok(
        await tools.install_mcp(
            {
                "name": "sentry",
                "url": "https://mcp.sentry.dev",
                "scope": {"kind": "jam", "repo": "app"},
            }
        )
    )
    assert got["scope"] == "@jam:app"


async def test_remove_drafts_removal(world, tmp_path):
    tools = world.tools_for("remove sentry")
    assert "is not installed" in err(await tools.remove_mcp({"name": "sentry"}))
    # an active install, then its removal draft
    tools = world.tools_for("install sentry")
    got = ok(
        await tools.install_mcp({"name": "sentry", "url": "https://mcp.sentry.dev/mcp"})
    )
    for _ in range(100):
        if mi.get(world.core, got["install_id"]).state == "ready":
            break
        await asyncio.sleep(0.01)
    world.installer.approve(got["install_id"], "me")
    tools = world.tools_for("remove sentry")
    rm = ok(await tools.remove_mcp({"name": "sentry", "reason": "done"}))
    assert rm["action"] == "remove" and rm["state"] == "ready"
    assert "sentry" in mcp_pins.live_pins(world.core, "@orchestrator", "claude")


def test_tool_log_names_no_value():
    from switchboard.orchestrator.tools import _mcp_summary

    text = _mcp_summary(
        {
            "name": "s",
            "command": f"npx --api-key={SECRET}",
            "scope": {"kind": "jam", "repo": "app"},
        }
    )
    assert text == "name=s scope=jam/app form=command"


def test_rule_of_two_lists_tools_user_wake_only():
    from switchboard.orchestrator import policy

    assert {"install_mcp", "remove_mcp"} <= policy.USER_WAKE_TOOLS
    assert "install_mcp" not in policy.UNGATED_TOOLS
    assert "install_mcp" not in policy.TASK_WAKE_TOOLS
