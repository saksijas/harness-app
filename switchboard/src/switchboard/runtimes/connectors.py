"""Connectors Task 2: which subscription connector a tool call belongs to,
and whether it reads or writes (plan 2026-10-20 §2.2).

A subscription connector is one the operator linked to their account
(claude.ai -> Connectors for Claude, ChatGPT apps for Codex). Only the names
`switchboard.yaml` `connectors:` lists may load; every other connector's tool
is nobody's to call.

Tool ids:
- Claude: `mcp__<server>__<tool>`, where the CLI names a claude.ai connector
  `claude_ai_<display name>` (`claude_server` mirrors its normalisation;
  claude-agent-sdk 0.2.162's bundled CLI 2.1.285, recorded in the deploy
  guide's Connectors live checklist).
- Codex: an app's call is an `mcpToolCall` item of the `codex_apps` server
  whose `appContext.connectorId` names the app (codex-cli 0.159.3);
  Switchboard spells it `mcp__codex_apps__<app>__<tool>` (`codex_tool_id`)
  on the run's timeline and in a permission question.

Read or write: `fnmatch` (case-sensitive) of the bare tool name against
`connectors.read_tools`; anything that does not match is a write, which waits
for the operator. A pattern that matches every tool is a config error.

A leaf module, like tool_profiles: it imports nothing of switchboard.
"""

import fnmatch
import re
from collections.abc import Iterable, Sequence
from typing import Literal

CLAUDE_PREFIX = "claude_ai_"
CODEX_APPS = "codex_apps"
MCP = "mcp__"
SEP = "__"
CONNECTOR_WRITE = "connector_write"  # runtimes/approval_kind's kind
CONNECTOR_WRITE_LABEL = "writes to a connected workspace (Linear, Notion, ...)"
DEFAULT_READ_TOOLS = ("get_*", "list_*", "search*", "fetch*", "query*")
# Egress for each engine's connectors (server mode: sb-mcp and opted-in
# builder namespaces). Claude reaches claude.ai connectors through Anthropic's
# MCP proxy (`claudeai-proxy` servers); Codex reaches ChatGPT apps through
# chatgpt.com. Live checklist C3 confirms them on a host.
DEFAULT_HOSTS = {
    "claude": ("mcp-proxy.anthropic.com",),
    "codex": ("chatgpt.com",),
}
RUNTIMES = ("claude", "codex")
MAX_NAMES = 20
MAX_NAME = 64
MAX_PATTERNS = 50
MAX_PATTERN = 100
NAME_RE = re.compile(r"[A-Za-z0-9 _.\-]{1,64}")
# A read glob that matches all of these matches every tool (config error).
_PROBES = (
    "create_issue",
    "delete_page",
    "send_message",
    "update",
    "post",
    "write",
    "x",
    "_",
    "9",
    "Z_DROP",
    "a-b.c",
)
# What a probe calls to check the write gate (`write_probe`).
_WRITE_PROBES = (
    "create_issue",
    "delete_page",
    "send_message",
    "update_record",
    "switchboard_write_probe",
)
Kind = Literal["read", "write"]


def name_problem(name: object) -> str | None:
    """Why `name` cannot be a connector name (None: it can)."""
    if not isinstance(name, str):
        return "connector names must be strings"
    if not name.strip():
        return "a connector name is empty"
    if not NAME_RE.fullmatch(name):
        shown = name[:40] if name.isprintable() else repr(name[:40])
        return (
            f"connector name {shown!r} must be 1..{MAX_NAME} letters, digits, "
            "spaces, '_', '-' or '.'"
        )
    return None


def _key(name: str) -> str:
    return name.strip().casefold()


def claude_server(name: str) -> str:
    """The server id the Claude CLI gives the claude.ai connector `name`:
    `claude.ai <name>` with every character but [A-Za-z0-9_-] made `_`,
    runs of `_` folded into one and `_` trimmed at both ends."""
    raw = re.sub(r"[^A-Za-z0-9_-]", "_", f"claude.ai {name.strip()}")
    return re.sub(r"_+", "_", raw).strip("_")


def codex_tool_id(app: str, tool: str) -> str:
    """Switchboard's spelling of a Codex app's tool call."""
    return f"{MCP}{CODEX_APPS}{SEP}{app}{SEP}{tool}"


def split(tool_id: object) -> tuple[str, str] | None:
    """(server, rest) of `mcp__<server>__<rest>`, or None."""
    if not isinstance(tool_id, str) or not tool_id.startswith(MCP):
        return None
    server, sep, rest = tool_id[len(MCP) :].partition(SEP)
    if not sep or not server or not rest:
        return None
    return server, rest


def bare_tool(tool_id: str) -> str:
    """The tool's own name: the part after the server (and after the app
    for a Codex id)."""
    parts = split(tool_id)
    if parts is None:
        return tool_id
    server, rest = parts
    if server == CODEX_APPS:
        _, sep, tool = rest.partition(SEP)
        return tool if sep else rest
    return rest


def is_connector_tool(tool_id: object) -> bool:
    """A tool of some subscription connector (allowlisted or not)."""
    parts = split(tool_id)
    if parts is None:
        return False
    server, _ = parts
    return server == CODEX_APPS or server.startswith(CLAUDE_PREFIX)


def connector_of(tool_id: object, runtime: str, allowed: Iterable[str]) -> str | None:
    """The allowlisted connector `tool_id` belongs to, or None (not a
    connector tool, another runtime's, or not on the allowlist). Names match
    case-insensitively; the configured spelling is returned."""
    parts = split(tool_id)
    if parts is None:
        return None
    server, rest = parts
    names = [n for n in allowed if isinstance(n, str) and name_problem(n) is None]
    if runtime == "claude":
        if not server.startswith(CLAUDE_PREFIX):
            return None
        return next(
            (n for n in names if claude_server(n).casefold() == server.casefold()),
            None,
        )
    if runtime == "codex":
        app, sep, tool = rest.partition(SEP)
        if server != CODEX_APPS or not sep or not app or not tool:
            return None
        return next((n for n in names if _key(n) == _key(app)), None)
    return None


def is_read(tool_name: str, read_tools: Iterable[str]) -> bool:
    """`tool_name` (bare) matches a read pattern; case-sensitive."""
    if not isinstance(tool_name, str) or not tool_name:
        return False
    return any(fnmatch.fnmatchcase(tool_name, p) for p in read_tools)


def classify(
    tool_id: object,
    runtime: str,
    allowed: Sequence[str],
    read_tools: Sequence[str],
) -> tuple[Kind, str] | None:
    """("read" | "write", connector) for a tool of an allowlisted connector;
    None for anything else."""
    name = connector_of(tool_id, runtime, allowed)
    if name is None:
        return None
    assert isinstance(tool_id, str)
    kind: Kind = "read" if is_read(bare_tool(tool_id), read_tools) else "write"
    return kind, name


def matches_everything(pattern: str) -> bool:
    """A read pattern that would make every tool a read: only wildcards, or
    one that matches every probe name."""
    if "*" in pattern and set(pattern) <= {"*", "?"}:
        return True
    return all(fnmatch.fnmatchcase(p, pattern) for p in _PROBES)


def pattern_problem(pattern: object) -> str | None:
    if not isinstance(pattern, str):
        return "connectors.read_tools: patterns must be strings"
    if not pattern.strip() or len(pattern) > MAX_PATTERN or not pattern.isprintable():
        return f"connectors.read_tools: bad pattern {pattern[:40]!r}"
    if matches_everything(pattern):
        return (
            f"connectors.read_tools: {pattern!r} matches every tool, so every "
            "write would run unasked; name the read tools (e.g. get_*, list_*)"
        )
    return None


def write_probe(read_tools: Iterable[str]) -> str:
    """A tool name that `read_tools` calls a write (the Rule-of-Two probe's
    write call)."""
    reads = tuple(read_tools)
    return next(
        (t for t in _WRITE_PROBES if not is_read(t, reads)), _WRITE_PROBES[-1]
    )
