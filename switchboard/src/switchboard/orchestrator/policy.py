"""What the orchestrator session may do besides its own MCP tools."""

from pathlib import Path
from typing import Any

from switchboard.runtimes.policy import is_path_inside, is_pattern_ok

SERVER_NAME = "switchboard"
MCP_PREFIX = f"mcp__{SERVER_NAME}__"
READ_ONLY_TOOLS = ("Read", "Glob", "Grep")
# The closed tool list; orchestrator/tools.py builds TOOL_SPECS in this order.
TOOL_NAMES = (
    "status",
    "create_task",
    "reorder_queue",
    "start_run",
    "send_to_run",
    "interrupt_run",
    "stop_run",
    "close_task",
    "reply_to_user",
    # M4 Task 16: deliveries from chat; routine questions only (Core refuses
    # every other kind, routine.refuse_orchestrator).
    "create_delivery",
    "answer_question",
    "escalate_question",
    # end M4 Task 16
    # M4L Task 10: a Linear issue as a delivery (M4's wake rules apply).
    "deliver_linear_issue",
    # end M4L Task 10
    # M4b Task 13: read-only stack reviews, from a user message only.
    "create_stack_review",
    "rerun_stack_review",
    # end M4b Task 13
)
_MCP_TOOLS = frozenset(f"{MCP_PREFIX}{name}" for name in TOOL_NAMES)
_PATH_KEY = {"Read": "file_path", "Glob": "path", "Grep": "path"}
_PATTERN_KEY = {"Glob": "pattern", "Grep": "glob"}  # Grep's "pattern" is a regex


def orchestrator_allows(
    tool_name: str, tool_input: dict[str, Any], repo_paths: list[Path]
) -> bool:
    """Allow switchboard MCP tools, and Read/Glob/Grep inside a configured repo.

    The path must be absolute: a missing or relative path resolves against the
    orchestrator's cwd, not a repo. Everything else (Bash, Edit, Write,
    NotebookEdit, WebFetch, WebSearch, Task, other MCP servers, unknown tools)
    is denied. Never raises: a malformed input is a denial.
    """
    if tool_name in _MCP_TOOLS:
        return True
    key = _PATH_KEY.get(tool_name)
    if key is None or not isinstance(tool_input, dict):
        return False
    raw = tool_input.get(key)
    if not isinstance(raw, str) or not Path(raw).is_absolute():
        return False
    pattern_key = _PATTERN_KEY.get(tool_name)
    if pattern_key is not None and not is_pattern_ok(tool_input.get(pattern_key)):
        return False
    try:
        return any(is_path_inside(repo, raw) for repo in repo_paths)
    except (OSError, ValueError):  # e.g. an embedded NUL byte, a symlink loop
        return False
