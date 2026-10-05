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


def build_worker_server(ask: Ask) -> McpSdkServerConfig:
    """The in-process server with exactly one tool, `ask_orchestrator`."""
    return create_sdk_mcp_server(
        SERVER, tools=[tool(TOOL, DESCRIPTION, INPUT_SCHEMA)(_handler(ask))]
    )


def codex_dynamic_tool() -> dict[str, Any]:
    """The Codex `DynamicToolSpec` (Task 13b registers it)."""
    return {
        "type": "function",
        "name": TOOL,
        "description": DESCRIPTION,
        "inputSchema": INPUT_SCHEMA,
    }
