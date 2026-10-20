"""Opt-in live checklist of connectors (deploy/README.md, "Connectors live
checklist", C1-C7). Skipped by default (`addopts = -m 'not live'`).

    SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR=<a logged-in account dir> \\
    SWITCHBOARD_LIVE_CONNECTOR=Linear \\
        uv run pytest -m live tests/live/test_connectors_live.py -k c1 -s
    uv run pytest -m live tests/live/test_connectors_live.py -k c4 -s  # codex on PATH
    uv run pytest -m live tests/live/test_connectors_live.py -rs       # the rest

- C1 (here): with strict MCP the pinned CLI loads no claude.ai connector;
  without it, the account's connector is listed as `claude_ai_<name>`, scope
  `claudeai` (what runtimes/connector_session checks). Spends no turn.
- C4 (here): the pinned Codex's own schema has the `apps` keys and the
  `prompt` approval mode Switchboard sends (no login needed).
- C2, C3, C5, C6, C7: by hand on a logged-in host (listed as skips).

Real output goes into the deploy guide's checklist record. A result that
differs from what the code assumes is an open item or a fix with the fake
changed to match, never a fake adjusted on its own.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from switchboard.runtimes.connector_session import is_claude_ai
from switchboard.runtimes.connectors import claude_server

pytestmark = pytest.mark.live


def _env(name: str, what: str) -> str:
    value = os.environ.get(name)
    if not value:
        pytest.skip(f"{name} is not set ({what})")
    return value


async def _status(config_dir: Path, cwd: Path, strict: bool) -> list[dict]:
    from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient

    options = ClaudeAgentOptions(
        cwd=cwd,
        env={"CLAUDE_CONFIG_DIR": str(config_dir)},
        setting_sources=[],
        strict_mcp_config=strict,
        tools=[],
    )
    client = ClaudeSDKClient(options=options)
    await client.connect()
    try:
        return list((await client.get_mcp_status())["mcpServers"])
    finally:
        await client.disconnect()


async def test_c1_strict_mcp_drops_connectors_and_names_them(tmp_path):
    config_dir = Path(
        _env("SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR", "a logged-in Claude account dir")
    )
    name = _env("SWITCHBOARD_LIVE_CONNECTOR", "a connector linked on that account")
    strict = await _status(config_dir, tmp_path, True)
    assert not [s for s in strict if is_claude_ai(s)], strict
    loose = await _status(config_dir, tmp_path, False)
    shown = [{k: s.get(k) for k in ("name", "status", "scope")} for s in loose]
    print(json.dumps(shown))
    found = [s for s in loose if s.get("name") == claude_server(name)]
    assert found and is_claude_ai(found[0]), loose


def test_c4_codex_schema_has_the_apps_keys(tmp_path):
    codex = shutil.which("codex")
    if codex is None:
        pytest.skip("codex is not on PATH")
    subprocess.run(
        [codex, "app-server", "generate-json-schema", "--out", str(tmp_path)],
        check=True,
        capture_output=True,
        env={**os.environ, "CODEX_HOME": str(tmp_path / "home")},
    )
    path = tmp_path / "codex_app_server_protocol.v2.schemas.json"
    schema = json.loads(path.read_text())
    defs = schema["definitions"]
    app = defs["AppConfig"]["properties"]
    for key in ("enabled", "default_tools_approval_mode", "approvals_reviewer"):
        assert key in app, key
    assert "prompt" in defs["AppToolApproval"]["enum"]
    assert "_default" in defs["AppsConfig"]["properties"]
    item = next(
        o
        for o in defs["ThreadItem"]["oneOf"]
        if o.get("properties", {}).get("type", {}).get("enum") == ["mcpToolCall"]
    )
    assert "appContext" in item["properties"]
    assert "connectorId" in defs["McpToolCallAppContext"]["properties"]


@pytest.mark.parametrize(
    "item",
    [
        "C2: the connector's real tool names against connectors.read_tools",
        "C3: the hosts a connector call reaches (the proxy journal)",
        "C5: Codex asks before an app tool call; accept runs it, decline refuses it",
        "C6: an account or plugin MCP server refuses a connector session",
        "C7: an API-key login lists no claude.ai connector",
    ],
)
def test_by_hand(item):
    pytest.skip(f"by hand on a logged-in host: {item}")
