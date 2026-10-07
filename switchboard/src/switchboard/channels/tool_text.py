"""A tool-permission request as a sentence and a block, never raw JSON.

Everything here is agent text and therefore data: control and bidi characters
are stripped, the description is flattened to one line, and every line of the
block is prefixed so injected text (a fake "Allow" line) cannot pass for
Switchboard's own words. Output is plain text; callers never render it as
HTML or Markdown.
"""

import re
from dataclasses import dataclass
from typing import Any

from switchboard.workflow.body import _CONTROL

MAX_NOTE = 300
MAX_VALUE = 200
MAX_KEYS = 12
MAX_PREVIEW_LINES = 12
_SPLIT = re.compile(r"\s*(?:&&|;|\n)\s*")


@dataclass(frozen=True)
class ToolSummary:
    heading: str
    note: str  # one flattened line, may be empty
    lines: list[str]  # the block, one entry per line, already prefixed
    prefix: str  # what every line of the block starts with


def clean(value: Any) -> str:
    return _CONTROL.sub("", value if isinstance(value, str) else str(value))


def one_line(value: Any, cap: int) -> str:
    text = " ".join(clean(value).split())
    return text if len(text) <= cap else text[: cap - 1] + "…"


def _commands(command: str) -> list[str]:
    return [c for c in _SPLIT.split(clean(command)) if c.strip()]


def _preview(text: str, prefix: str) -> list[str]:
    rows = clean(text).split("\n")
    out = [
        prefix + one_line(r, MAX_VALUE) if r.strip() else prefix.rstrip() for r in rows
    ]
    if len(out) > MAX_PREVIEW_LINES:
        extra = len(out) - MAX_PREVIEW_LINES
        out = out[:MAX_PREVIEW_LINES] + [f"…({extra} more lines)"]
    return out


def _edit_lines(inp: dict[str, Any]) -> list[str]:
    pairs = inp["edits"] if isinstance(inp.get("edits"), list) else [inp]
    lines: list[str] = []
    for e in pairs:
        if not isinstance(e, dict):
            continue
        if isinstance(e.get("old_string"), str):
            lines += _preview(e["old_string"], "- ")
        if isinstance(e.get("new_string"), str):
            lines += _preview(e["new_string"], "+ ")
    return lines[: MAX_PREVIEW_LINES * 2]


def summarize(tool: Any, inp: Any) -> ToolSummary:
    name = one_line(tool, 60) if tool else ""
    data: dict[str, Any] = inp if isinstance(inp, dict) else {}
    note = one_line(data["description"], MAX_NOTE) if data.get("description") else ""
    path = one_line(data.get("file_path") or data.get("path") or "", MAX_VALUE)
    if name == "Bash" and isinstance(data.get("command"), str):
        return ToolSummary(
            "Agent wants to run a command", note, _commands(data["command"]), "$ "
        )
    if name in ("Edit", "MultiEdit") and path:
        return ToolSummary(f"Agent wants to edit {path}", "", _edit_lines(data), "")
    if name == "Write" and path:
        body = data.get("content")
        lines = _preview(body, "+ ") if isinstance(body, str) else []
        return ToolSummary(f"Agent wants to write {path}", "", lines, "")
    if name in ("Read", "Glob", "Grep"):
        target = one_line(data.get("pattern") or "", MAX_VALUE)
        shown = " in ".join(x for x in (target, path) if x) or "files"
        return ToolSummary(f"Agent wants to read {shown}", note, [], "")
    pairs = [
        f"{one_line(k, 40)}: {one_line(v, MAX_VALUE)}"
        for k, v in list(data.items())[:MAX_KEYS]
    ]
    if len(data) > MAX_KEYS:
        pairs.append(f"…({len(data) - MAX_KEYS} more)")
    return ToolSummary(f"Agent wants to use {name or 'a tool'}", "", pairs, "")
