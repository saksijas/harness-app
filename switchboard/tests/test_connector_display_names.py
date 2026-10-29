"""check_servers with the Claude CLI's two spellings of a claude.ai connector.

CLI 2.1.285 reports a connector's server as `claude_ai_Linear`; 2.1.304
reports `claude.ai Linear`. Ways it can fail (written before the fix):
1. A listed connector in the new spelling is not matched and gets switched
   off, so the orchestrator silently loses Linear.
2. An unlisted connector in the new spelling is taken for a foreign MCP
   server and refuses the whole session (the orchestrator cannot wake).
3. Toggling uses Switchboard's spelling instead of the CLI's, so the
   connector stays on.
4. A real foreign server loads with a warning (softer check, 2026-10-29).
5. The old spelling breaks.
"""

import asyncio
from typing import Any

import pytest

from switchboard.runtimes.connector_session import check_servers

OWN = "switchboard"


def claude_ai(name: str) -> dict[str, Any]:
    return {
        "name": name,
        "status": "connected",
        "scope": "claudeai",
        "config": {"type": "claudeai-proxy", "url": "https://mcp-proxy.example"},
    }


class Cli:
    def __init__(self, servers: list[dict[str, Any]]) -> None:
        self.status = [{"name": OWN, "status": "connected", "config": {"type": "sdk"}}]
        self.status += servers
        self.toggled: list[tuple[str, bool]] = []

    async def get_mcp_status(self) -> dict[str, Any]:
        return {"mcpServers": [dict(s) for s in self.status]}

    async def toggle_mcp_server(self, name: str, enabled: bool) -> None:
        self.toggled.append((name, enabled))
        for s in self.status:
            if s["name"] == name:
                s["status"] = "connected" if enabled else "disabled"


def check(cli: Cli, listed: list[str]) -> list[str]:
    return asyncio.run(check_servers(cli, own={OWN}, connectors=listed))


@pytest.mark.parametrize(
    "linear, docs",
    [
        ("claude.ai Linear", "claude.ai Claude Docs"),  # CLI 2.1.304
        ("claude_ai_Linear", "claude_ai_Claude_Docs"),  # CLI 2.1.285
    ],
)
def test_listed_stays_unlisted_goes_off(linear: str, docs: str) -> None:
    cli = Cli([claude_ai(linear), claude_ai(docs)])
    off = check(cli, ["Linear", "Notion"])
    assert off == [docs]  # 2: switched off, not refused
    assert cli.toggled == [(docs, False)]  # 3: the CLI's own spelling
    assert (linear, False) not in cli.toggled  # 1: Linear stays on


def test_a_foreign_server_loads_with_a_warning(caplog) -> None:
    # softer check (2026-10-29), a deliberate change: no longer refused
    local = {"name": "my-local", "status": "connected", "config": {"type": "stdio"}}
    cli = Cli([claude_ai("claude.ai Linear"), local])
    assert check(cli, ["Linear"]) == []  # 4
    assert "my-local" in caplog.text


def test_a_lookalike_name_without_the_claude_ai_transport_is_not_a_connector(
    caplog,
) -> None:
    fake = {"name": "claude.ai Linear", "status": "connected"}
    fake["config"] = {"type": "stdio"}
    cli = Cli([fake])
    assert check(cli, []) == []  # not switched off as a connector
    assert cli.toggled == [] and "claude.ai Linear" in caplog.text
