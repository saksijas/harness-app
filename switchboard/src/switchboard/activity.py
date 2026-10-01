"""One-line, bounded, secret-free summaries of agent tool calls.

Stored in `run.tool` / `orchestrator.tool` events and streamed to the
dashboard, so a summary never contains file contents, edit text or anything
that looks like a credential. Redaction is best effort; the inputs that carry
content (Write, Edit, MCP tool arguments) are reduced to a path or to argument
names instead.
"""

import re
from typing import Any

SUMMARY_MAX = 200
REDACTED = "***"

# Which input field summarizes each built-in tool (never a content field).
_FIELD = {
    "Bash": "command",
    "Read": "file_path",
    "Write": "file_path",
    "Edit": "file_path",
    "MultiEdit": "file_path",
    "NotebookEdit": "notebook_path",
    "Glob": "pattern",
    "WebFetch": "url",
    "WebSearch": "query",
    "Task": "description",
    "Agent": "description",
    "Skill": "skill",
}

# Applied in order; each keeps group 1 (and group 3) and hides group 2.
_SECRETS = (
    # Authorization header values
    re.compile(r"(?i)(\b(?:bearer|basic|token)\s+)([A-Za-z0-9._~+/=-]{8,})"),
    # user:password@ in URLs
    re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://[^/\s:@]+:)([^/\s@]+)(@)"),
    # NAME=value / NAME: value where NAME mentions a secret
    re.compile(
        r"(?i)\b([A-Z0-9_.-]*(?:TOKEN|SECRET|PASSWORD|PASSWD|API[_-]?KEY|"
        r"ACCESS[_-]?KEY|PRIVATE[_-]?KEY|CREDENTIALS?|AUTH)[A-Z0-9_.-]*"
        r"\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|\S+)"
    ),
    # --password value, --token=value
    re.compile(
        r"(?i)(--?(?:token|password|passwd|secret|api-key|apikey|auth)[= ]\s*)"
        r"(\"[^\"]*\"|'[^']*'|\S+)"
    ),
)
# Well-known token shapes, replaced whole.
_TOKENS = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"sk-[A-Za-z0-9_-]{20,}|xox[abprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|"
    r"glpat-[A-Za-z0-9_-]{20,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
    r"\.[A-Za-z0-9_-]+)"
)


def _hide(match: re.Match[str]) -> str:
    tail = match.group(3) if match.re.groups >= 3 else ""
    return match.group(1) + REDACTED + tail


def redact(text: str) -> str:
    text = _TOKENS.sub(REDACTED, text)
    for pattern in _SECRETS:
        text = pattern.sub(_hide, text)
    return text


def one_line(text: str, limit: int = SUMMARY_MAX) -> str:
    """Collapse whitespace and cut to `limit` characters (ending with "…")."""
    flat = " ".join(text.split())
    if len(flat) <= limit:
        return flat
    return flat[: limit - 1] + "…"


def summarize_tool(name: str, tool_input: Any) -> str:
    """What a tool call is about, for the activity feed."""
    if not isinstance(tool_input, dict):
        return ""
    if name == "Grep":
        pattern, path = tool_input.get("pattern"), tool_input.get("path")
        text = str(pattern) if isinstance(pattern, str) else ""
        if isinstance(path, str) and path:
            text = f"{text} in {path}"
    elif name == "TodoWrite":
        todos = tool_input.get("todos")
        text = f"{len(todos)} todos" if isinstance(todos, list) else ""
    elif name == "AskUserQuestion":
        questions = tool_input.get("questions")
        text = f"{len(questions)} question(s)" if isinstance(questions, list) else ""
    elif (field := _FIELD.get(name)) is not None:
        value = tool_input.get(field)
        text = value if isinstance(value, str) else ""
    else:
        # MCP and unknown tools: argument names only, never their values.
        text = ", ".join(sorted(str(k) for k in tool_input)[:10])
    return one_line(redact(text))


def summarize_args(args: Any) -> str:
    """Orchestrator tool arguments: short string values, redacted."""
    if not isinstance(args, dict):
        return ""
    parts = []
    for key in sorted(args):
        value = args[key]
        if isinstance(value, str):
            parts.append(f"{key}={one_line(value, 60)}")
        elif isinstance(value, bool | int):
            parts.append(f"{key}={value}")
        elif isinstance(value, list):
            parts.append(f"{key}=[{len(value)}]")
    return one_line(redact(" ".join(parts)))
