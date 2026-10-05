"""One-line, bounded, secret-free summaries of agent tool calls.

Stored in `run.tool` / `orchestrator.tool` events and streamed to the
dashboard, so a summary never contains file contents, edit text or anything
that looks like a credential. Redaction is best effort; the inputs that carry
content (Write, Edit, MCP tool arguments) are reduced to a path or to argument
names instead.
"""

import re
from typing import Any
from urllib.parse import urlsplit

SUMMARY_MAX = 200
REDACTED = "***"

# Orchestrator arguments typed by the user: recorded as a size only.
_FREE_TEXT = frozenset({"body", "text"})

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
    # NAME=value / NAME: value where NAME mentions a secret (or ends in _KEY)
    re.compile(
        r"(?i)\b([A-Z0-9_.-]*(?:TOKEN|SECRET|PASS|PWD|API[_-]?KEY|"
        r"ACCESS[_-]?KEY|PRIVATE[_-]?KEY|CREDENTIALS?|AUTH|_KEY)[A-Z0-9_.-]*"
        r"\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|\S+)"
    ),
    # "some-key-or-token-name": "value" (JSON bodies and headers)
    re.compile(
        r"(?i)(\"[^\"\n]*(?:key|token|secret|pass|auth)[^\"\n]*\"\s*:\s*)"
        r"(\"[^\"\n]*\"|[^\s,}\]]+)"
    ),
    # Cookie / Set-Cookie header values (up to the closing quote or line end)
    re.compile(r"(?i)(\b(?:set-)?cookie\s*:\s*)([^\"'\n]+)"),
    # curl -u user:pass, -uuser:pass, --user user:pass, --user=user:pass
    re.compile(r"(?i)((?:^|\s)(?:-u|--user)(?:=|\s*))([^\s:]*:\S+)"),
    # `-p` is a password flag for these tools (-pSECRET or -p SECRET); this
    # over-redacts `docker run -p 80:80`, which is the safe side. Elsewhere
    # `-p` (mkdir -p, git add -p, psql -p PORT) is left alone.
    re.compile(
        r"(\b(?:mysql|mysqldump|mysqladmin|mariadb|docker|podman|sshpass|"
        r"mongosh?)\b[^;&|\n]*?\s-p\s?)(\S+)"
    ),
    # aws configure set <name> <value>: any value
    re.compile(r"(?i)(\baws\s+configure\s+set\s+\S+\s+)(\S+)"),
    # --password value, --token=value
    re.compile(
        r"(?i)(--?(?:token|password|passwd|secret|api-key|apikey|auth)[= ]\s*)"
        r"(\"[^\"]*\"|'[^']*'|\S+)"
    ),
    # M4L Task 1: Linear personal API keys and OAuth tokens, wherever they
    # appear (group 1 is empty, so the whole token is hidden).
    re.compile(r"()(lin_(?:api|oauth)_[A-Za-z0-9]{8,})"),
    # end M4L Task 1
)
# Well-known token shapes, replaced whole.
_TOKENS = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"sk-[A-Za-z0-9_-]{20,}|xox[abprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|"
    r"glpat-[A-Za-z0-9_-]{20,}|npm_[A-Za-z0-9]{10,}|[sr]k_(?:live|test)_[A-Za-z0-9]{8,}|"
    r"AIza[0-9A-Za-z_-]{16,}|xapp-[A-Za-z0-9-]{10,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
    r"\.[A-Za-z0-9_-]+)"
)


_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
)


def _hide(match: re.Match[str]) -> str:
    tail = match.group(3) if match.re.groups >= 3 else ""
    return match.group(1) + REDACTED + tail


def redact(text: str) -> str:
    text = _PRIVATE_KEY.sub(REDACTED, text)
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


def _first_command_line(command: str) -> str:
    """Only the first line, cut before a heredoc/here-string marker: later
    lines and heredoc bodies are file content, never summarized."""
    lines = command.strip().splitlines()
    return lines[0].split("<<")[0] if lines else ""


def _bare_url(url: str) -> str:
    """Scheme, host and path only: no user:pass@, query string or fragment."""
    try:
        parts = urlsplit(url.strip())
        if not parts.netloc:
            return re.split(r"[?#]", url.strip())[0]
        host = parts.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        if parts.port:
            host = f"{host}:{parts.port}"
        return f"{parts.scheme}://{host}{parts.path}"
    except ValueError:
        return ""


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
        if name == "Bash":
            text = _first_command_line(text)
        elif name == "WebFetch":
            text = _bare_url(text)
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
        if key in _FREE_TEXT and isinstance(value, str):
            parts.append(f"{key}={len(value)} chars")  # never the content
        elif isinstance(value, str):
            parts.append(f"{key}={one_line(value, 60)}")
        elif isinstance(value, bool | int):
            parts.append(f"{key}={value}")
        elif isinstance(value, list):
            parts.append(f"{key}=[{len(value)}]")
    return one_line(redact(" ".join(parts)))
