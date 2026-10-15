"""Plain-English steps for run events (repolish spec §8.1).

`step_for` is pure: no I/O, no clock, no config, and it never raises. It reads
only fields that switchboard.activity already made safe, reduces paths to
basenames, and cleans agent text to one bounded line. Every surface (the
dashboard timeline, the agents panel, Telegram) takes its words from here."""

import re
from dataclasses import asdict, dataclass, replace
from typing import Any

from switchboard.activity import redact  # repolish final fix (A-m1)
from switchboard.core.models import Event

MAX = 120
# C0/C1 controls and bidi overrides/isolates/marks.
_UNSAFE = re.compile("[\u0000-\u001f\u007f-\u009f‎‏‪-‮⁦-⁩]")
_TAGS = re.compile(r"<[^>]*>")
_SED = re.compile(r"^sed -n '?(\d+),(\d+)p'? (\S+)$")
_TESTS = re.compile(
    r"\b(pytest|vitest|jest|pnpm (run )?test|npm (run )?test|uv run pytest"
    r"|go test|cargo test)\b"
)
_LINT = re.compile(r"\b(ruff|eslint|mypy|tsc|pnpm (run )?(lint|typecheck))\b")
_GIT_READ = re.compile(r"^git (status|log|diff|show|branch|rev-parse)\b")
_LIST = re.compile(r"^(ls|find|tree)\b")


@dataclass(frozen=True)
class Step:
    kind: str  # narration | tool | pill | error | question | plan | hidden
    icon: str
    text: str
    group: str | None  # read | search | edit | run | web | tool; None: never grouped
    resets_at: int | None = None


HIDDEN = Step("hidden", "dot", "", None)


def clean(value: Any) -> str:
    """One safe line: the first non-empty line, tags, controls and bidi
    marks removed, secrets redacted, whitespace collapsed, capped at MAX."""
    if not isinstance(value, str):
        return ""
    line = next((ln for ln in value.splitlines() if ln.strip()), "")
    # repolish final fix (A-m1): secret-free (spec 8.1), plan items included
    flat = " ".join(redact(_UNSAFE.sub("", _TAGS.sub("", line))).split())
    # end repolish final fix
    return flat if len(flat) <= MAX else flat[: MAX - 1].rstrip() + "…"


def base(path: Any) -> str:
    """A path's last part, cleaned ("a file" when there is none)."""
    if not isinstance(path, str) or not path.strip():
        return "a file"
    name = path.strip().rstrip("/").rsplit("/", 1)[-1]
    return clean(name) or "a file"


def _bash(summary: str) -> Step:
    cmd = summary.strip()
    if m := _SED.match(cmd):
        text = f"Read lines {m[1]}–{m[2]} of {base(m[3])}"  # noqa: RUF001
        return Step("tool", "read", text, "read")
    if _TESTS.search(cmd):
        return Step("tool", "run", "Ran the tests", "run")
    if _LINT.search(cmd):
        return Step("tool", "run", "Ran the linter", "run")
    if _GIT_READ.match(cmd):
        return Step("tool", "run", "Checked git", "run")
    if _LIST.match(cmd):
        return Step("tool", "search", "Listed files", "search")
    return Step("tool", "run", "Ran a command", "run")


def _tool(tool: Any, summary: Any) -> Step:
    s = summary if isinstance(summary, str) else ""
    match tool:
        case "Read":
            return Step("tool", "read", f"Read {base(s)}", "read")
        case "Edit" | "MultiEdit" | "NotebookEdit":
            return Step("tool", "edit", f"Edited {base(s)}", "edit")
        case "Write":
            return Step("tool", "edit", f"Created {base(s)}", "edit")
        case "Grep" | "Glob" | "LS":
            return Step("tool", "search", "Searched the code", "search")
        case "Bash":
            return _bash(s)
        case "WebFetch":
            return Step("tool", "web", "Read a web page", "web")
        case "WebSearch":
            return Step("tool", "web", "Searched the web", "web")
        case "Task" | "Agent":
            return Step("tool", "helper", "Handed part of the work to a helper", None)
        case "AskUserQuestion":
            return Step("question", "question", "Asked you a question", None)
        case "TodoWrite":
            return HIDDEN  # the run.plan event that follows carries it (Task 9)
        case "Skill":
            return Step("tool", "tool", "Used a skill", "run")
        case _:
            # spec §8.1: an unknown tool is its own group, never "Ran …"
            return Step("tool", "tool", "Used a tool", "tool")


_STATUS = {
    "starting": Step("pill", "play", "Started", None),
    "waiting": Step("pill", "question", "Waiting for you", None),
    "idle": Step("pill", "pause", "Finished its turn", None),
    "failed": Step("error", "alert", "Stopped after an error", None),
    "done": Step("pill", "check", "Finished", None),
    "stopped": Step("pill", "pause", "Stopped", None),
}


def _rate_limit(d: dict) -> Step:
    status = d.get("status")
    at = d.get("resets_at")
    at = at if isinstance(at, int) and not isinstance(at, bool) else None
    if status == "rejected":
        text = "Paused — its account hit its usage limit"
        return Step("pill", "pause", text, None, at)
    if status == "allowed_warning":
        return Step("pill", "alert", "Getting close to its usage limit", None)
    return HIDDEN


def _plan(d: dict) -> Step:
    items = d.get("items")
    if not isinstance(items, list) or not items:
        return HIDDEN
    done = sum(1 for i in items if isinstance(i, dict) and i.get("state") == "done")
    return Step("plan", "plan", f"Updated its plan ({done} of {len(items)} done)", None)


# repolish Task 9
PLAN_MAX = 20
_STATES = {"completed": "done", "in_progress": "active", "pending": "pending"}


def plan_items(tool_input: Any) -> list[dict[str, str]] | None:
    """TodoWrite's todos as [{text, state}], or None when malformed."""
    todos = tool_input.get("todos") if isinstance(tool_input, dict) else None
    if not isinstance(todos, list):
        return None
    items = []
    for t in todos[:PLAN_MAX]:
        if not isinstance(t, dict):
            continue
        text = clean(t.get("content"))
        if text:
            items.append(
                {"text": text, "state": _STATES.get(t.get("status"), "pending")}
            )
    return items or None


# end repolish Task 9


def step_for(event: Event) -> Step:
    """The step for one run event; never raises."""
    try:
        d = event.data if isinstance(event.data, dict) else {}
        match event.kind:
            case "run.message":
                text = clean(d.get("text"))
                return Step("narration", "say", text, None) if text else HIDDEN
            case "run.tool":
                return _tool(d.get("tool"), d.get("summary"))
            case "run.status":
                return _STATUS.get(d.get("status"), HIDDEN)
            case "run.plan":
                return _plan(d)
            case "run.runtime.rate_limit":
                return _rate_limit(d)
            case "run.created":
                return Step("pill", "play", "Starting up", None)
            case "run.account_switched":
                return Step("pill", "play", "Moved to another account", None)
            case "run.stalled":
                return Step("error", "alert", "Went quiet and was checked on", None)
            case "run.interrupted":
                return Step("pill", "pause", "You interrupted it", None)
            case "question.raised":
                return Step("question", "question", "Asked you a question", None)
            case "question.answered":
                return Step("pill", "check", "You answered", None)
            case _:
                return HIDDEN
    except Exception:  # never raises: the raw log still has the event
        return HIDDEN


# P2e Task 8 fix round 1: a failed tool shows as `is_error` on its row.
TOOL_RESULT = "run.runtime.tool_result"


def mark_failed_tools(events: list[Event]) -> list[Event]:
    """The same events, with `is_error: True` copied onto each `run.tool` row
    whose `tool_id` a `run.runtime.tool_result` in the list reported failed.
    Pure; a result on another page leaves its row as it was."""
    failed = {
        e.data.get("tool_id")
        for e in events
        if e.kind == TOOL_RESULT
        and isinstance(e.data, dict)
        and e.data.get("is_error") is True
        and isinstance(e.data.get("tool_id"), str)
    }
    if not failed:
        return events
    return [
        replace(e, data={**e.data, "is_error": True})
        if e.kind == "run.tool" and e.data.get("tool_id") in failed
        else e
        for e in events
    ]


def step_dict(event: Event) -> dict | None:
    """The step as served on EventOut (None for non-run subjects)."""
    if event.subject_type != "run":
        return None
    return asdict(step_for(event))
