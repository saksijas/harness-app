"""The `ask_orchestrator` worker tool (M4 Task 13a; spec §10).

A routine question is one a worker raised through this tool, and nothing
else is ever routine: only the orchestrator may answer it (Core enforces
this in `workflow/routine.py` and `RunManager.answer`, not prompt text).

Claude gets it as the in-process SDK MCP server `switchboard_worker`,
passed while `strict_mcp_config` stays on, so repo, user and plugin MCP
config still never load (M3b). Codex gets the same spec as a dynamic tool
behind `delivery.codex_routine_tool` (Task 13b).
"""

from collections.abc import Awaitable, Callable
from typing import Any

from claude_agent_sdk import McpSdkServerConfig, create_sdk_mcp_server, tool

SERVER = "switchboard_worker"
TOOL = "ask_orchestrator"
TOOL_ID = f"mcp__{SERVER}__{TOOL}"
DESCRIPTION = (
    "Ask the Switchboard orchestrator a routine question about this repository: its "
    "conventions, where something is, which command does what, what a term in the "
    "brief means. Not for product decisions, scope, risk or permissions: use "
    "AskUserQuestion for those. Returns the answer text."
)
INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "question": {"type": "string", "minLength": 1, "maxLength": 2000},
        "context": {"type": "string", "maxLength": 2000},
        "options": {
            "type": "array",
            "items": {"type": "string", "minLength": 1, "maxLength": 200},
            "maxItems": 6,
        },
    },
    "required": ["question"],
    "additionalProperties": False,
}
# What the tool returns when the run stopped while its question was pending.
STOPPED = "The run was stopped; there is no answer."
Ask = Callable[[dict[str, Any]], Awaitable[str]]


def routine_body(args: Any) -> dict[str, Any]:
    """The question body Core stores (spec §10.1); ValueError on anything else."""
    if not isinstance(args, dict) or set(args) - {"question", "context", "options"}:
        raise ValueError("arguments must be an object with question, context, options")
    question = args.get("question")
    if not isinstance(question, str) or not question.strip() or len(question) > 2000:
        raise ValueError("question must be 1..2000 characters")
    context = args.get("context", "")
    if not isinstance(context, str) or len(context) > 2000:
        raise ValueError("context must be at most 2000 characters")
    options = args.get("options", [])
    if (
        not isinstance(options, list)
        or len(options) > 6
        or not all(isinstance(o, str) and 0 < len(o) <= 200 for o in options)
    ):
        raise ValueError("options must be at most 6 strings of 1..200 characters")
    return {"question": question.strip(), "context": context, "options": options}


def _handler(ask: Ask) -> Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]:
    async def handler(args: dict[str, Any]) -> dict[str, Any]:
        try:
            body = routine_body(args)
        except ValueError as exc:
            return {
                "content": [{"type": "text", "text": f"invalid question: {exc}"}],
                "is_error": True,
            }
        return {"content": [{"type": "text", "text": await ask(body)}]}

    return handler


def build_worker_server(
    ask: Ask | None,
    request: "Request | None" = None,  # P2c Task 2
) -> McpSdkServerConfig:
    """The in-process server: `ask_orchestrator` when `ask` is given and
    (P2c Task 2) `request_agent` when `request` is; at least one."""
    tools = []
    if ask is not None:
        tools.append(tool(TOOL, DESCRIPTION, INPUT_SCHEMA)(_handler(ask)))
    # P2c Task 2
    if request is not None:
        helper = tool(HELPER_TOOL, HELPER_DESCRIPTION, HELPER_SCHEMA)
        tools.append(helper(_helper_handler(request)))
    if not tools:
        raise ValueError("the worker server needs at least one tool")
    # end P2c Task 2
    return create_sdk_mcp_server(SERVER, tools=tools)


def codex_dynamic_tool() -> dict[str, Any]:
    """The Codex `DynamicToolSpec` (Task 13b registers it)."""
    return {
        "type": "function",
        "name": TOOL,
        "description": DESCRIPTION,
        "inputSchema": INPUT_SCHEMA,
    }


# P2c Task 2: `request_agent`, a worker asks Core for a helper agent. Core
# decides (kind allowlist, depth 1, caps, budget: core/runs.RunManager), never
# the orchestrator; the tool only carries the call. Served from the same
# server (Claude) and as a Codex dynamic tool twin.
HELPER_TOOL = "request_agent"
HELPER_TOOL_ID = f"mcp__{SERVER}__{HELPER_TOOL}"
HELPER_KINDS = ("review", "research", "test", "implement")
HELPER_BRIEF_MAX = 4000
HELPER_DESCRIPTION = (
    "Ask Switchboard for a helper: review (a second read of your committed work), "
    "research (read-only investigation of the repository), test (run the "
    "repository's checks on your latest commit), implement (propose a separate "
    "task to the operator). Commit your work first: helpers see your latest "
    "commit only. Returns the helper's result as data."
)
HELPER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": list(HELPER_KINDS)},
        "brief": {"type": "string", "minLength": 1, "maxLength": HELPER_BRIEF_MAX},
    },
    "required": ["kind", "brief"],
    "additionalProperties": False,
}
# (kind, brief) -> the text the worker is told.
Request = Callable[[str, str], Awaitable[str]]


def helper_body(args: Any) -> tuple[str, str]:
    """(kind, brief) of a `request_agent` call; ValueError on anything else."""
    if not isinstance(args, dict) or set(args) != {"kind", "brief"}:
        raise ValueError("arguments must be an object with exactly kind and brief")
    kind, brief = args["kind"], args["brief"]
    if kind not in HELPER_KINDS:
        raise ValueError(f"kind must be one of {', '.join(HELPER_KINDS)}")
    if not isinstance(brief, str) or not brief.strip():
        raise ValueError("brief must be 1..4000 characters")
    if len(brief) > HELPER_BRIEF_MAX:
        raise ValueError("brief must be 1..4000 characters")
    return kind, brief.strip()


def _helper_handler(
    request: Request,
) -> Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]:
    async def handler(args: dict[str, Any]) -> dict[str, Any]:
        try:
            kind, brief = helper_body(args)
        except ValueError as exc:
            return {
                "content": [{"type": "text", "text": f"invalid request: {exc}"}],
                "is_error": True,
            }
        return {"content": [{"type": "text", "text": await request(kind, brief)}]}

    return handler


def codex_helper_tool() -> dict[str, Any]:
    """The Codex `DynamicToolSpec` of `request_agent`."""
    return {
        "type": "function",
        "name": HELPER_TOOL,
        "description": HELPER_DESCRIPTION,
        "inputSchema": HELPER_SCHEMA,
    }


# end P2c Task 2
