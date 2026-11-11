"""Connectors Task 4: the check a Claude session with connectors passes right
after `connect()` (plan 2026-10-20 §2.3, mechanism B).

The pinned CLI (2.1.285) drops every claude.ai connector under
`--strict-mcp-config` (its own words: "MCP servers are restricted to
explicitly passed config here"), so a connector session runs with strict MCP
off. What it then loaded is read back (`get_mcp_status`) and must be exactly
the servers Switchboard passed in its options plus allowlisted claude.ai
connectors:
- a claude.ai connector the operator did not list is switched off
  (`toggle_mcp_server`) before the first turn, and the status is read again;
  `can_use_tool` denies its tools anyway (the second wall);
- any other server (the account's `~/.claude.json`, a plugin's, a project
  `.mcp.json`) refuses the session: it closes before any turn, with a plain
  reason (ConnectorsRefused).
Nothing loads silently: a status that cannot be read refuses too.

Softer check (operator, 2026-10-29): an unknown server, or an unlisted
connector that stays on, no longer refuses the session. It loads, and the
check logs a warning naming it (the orchestrator was down for a whole wake
over connectors the account itself had added). An unlisted claude.ai
connector is still switched off first. A status that cannot be read still
refuses.
"""

import logging
from collections.abc import Collection, Sequence
from typing import Any

from switchboard.runtimes.base import RunRefused
from switchboard.runtimes.connectors import CLAUDE_PREFIX, claude_server

CLAUDE_AI_TYPE = "claudeai-proxy"
CLAUDE_AI_SCOPES = frozenset({"claudeai"})
FIX = (
    "remove that MCP server from the account's Claude configuration (its "
    "config dir's .claude.json, an operator plugin) or turn connectors off "
    "(connectors.claude: [] in switchboard.yaml, or the repo's connectors: "
    "false)"
)
MAX_SHOWN = 10
log = logging.getLogger(__name__)


class ConnectorsRefused(RunRefused):
    """The session loaded an MCP server that is neither Switchboard's nor an
    allowlisted connector; a worker run fails `mcp`."""

    error_kind = "mcp"


def _servers(status: Any) -> list[dict[str, Any]]:
    servers = status.get("mcpServers") if isinstance(status, dict) else None
    if not isinstance(servers, list) or not all(isinstance(s, dict) for s in servers):
        raise ConnectorsRefused(
            "the CLI's MCP status could not be read", FIX
        )
    return servers


# CLI 2.1.304 reports a connector's server as "claude.ai Linear"; 2.1.285 as
# "claude_ai_Linear". Both compare as the second (claude_server's spelling).
DISPLAY_PREFIX = "claude.ai "


def server_id(name: str) -> str:
    """`name` in claude_server's spelling (unchanged if it is not one)."""
    if name.startswith(DISPLAY_PREFIX):
        return claude_server(name[len(DISPLAY_PREFIX):])
    return name


def is_claude_ai(server: dict[str, Any]) -> bool:
    """A claude.ai connector as the CLI reports one (its name in either
    spelling, and its scope or transport)."""
    name = server.get("name")
    config = server.get("config")
    kind = config.get("type") if isinstance(config, dict) else None
    return (
        isinstance(name, str)
        and server_id(name).startswith(CLAUDE_PREFIX)
        and (server.get("scope") in CLAUDE_AI_SCOPES or kind == CLAUDE_AI_TYPE)
    )


def _shown(names: Sequence[str]) -> str:
    cut = [repr(n[:60]) for n in names[:MAX_SHOWN]]
    more = len(names) - MAX_SHOWN
    return ", ".join(cut) + (f" and {more} more" if more > 0 else "")


async def check_servers(
    client: Any,
    *,
    own: Collection[str],
    connectors: Sequence[str],
    status: Any = None,
) -> list[str]:
    """Check what a connector session loaded; returns the unlisted claude.ai
    connectors it switched off. Raises ConnectorsRefused (the caller closes
    the session) for anything else. `status`: a `get_mcp_status()` the
    caller already read (None: read it here)."""
    allowed = {claude_server(n).casefold() for n in connectors}
    off: list[str] = []
    extra: list[str] = []
    if status is None:
        status = await client.get_mcp_status()
    for server in _servers(status):
        name = server.get("name")
        if not isinstance(name, str):
            extra.append(repr(name))
        elif name in own:
            continue
        elif is_claude_ai(server):
            if server_id(name).casefold() not in allowed:
                off.append(name)
        else:
            extra.append(name)
    if extra:  # softer check: loaded, with a warning
        log.warning(
            "MCP servers other than Switchboard's and the allowlisted connectors "
            "loaded: %s (%s)",
            _shown(extra),
            FIX,
        )
    for name in off:
        try:
            await client.toggle_mcp_server(name, False)
        except Exception as exc:  # softer check: it stays on, with a warning
            log.warning("could not switch off connector %s: %r", name, exc)
    if off:
        again = _servers(await client.get_mcp_status())
        still = [
            str(s.get("name"))
            for s in again
            if s.get("name") in off and s.get("status") != "disabled"
        ]
        if still:  # softer check: a warning
            log.warning(
                "claude.ai connectors that are not allowlisted stayed on: %s (%s)",
                _shown(still),
                FIX,
            )
    return off
