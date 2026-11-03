"""048 Task 1: the agent registry for every model session that is not a run
(spec 2026-11-03-048-050 §3.2, §3.3; plan P2-P5).

Runs register themselves (`runs`, `run_transcript`). Everything else that
talks to a model (orchestrator turns, the PR-watch judge, the labeller, asks)
takes a slot here: one write when it starts (`start`), its transcript as it
goes (`append`, or a `Recorder` fed SDK messages), one write when it ends
(`finish`). A new kind of agent calls `start(...)` and the Agents tab lists
it; kinds are free text.

Each start and end emits one event (`subject_type="agent"`,
`agent.started` / `agent.ended`) so the dashboard's live stream refetches
the list. Bodies go through `core/transcript.py`'s `text_body`/`tool_body`
(the same caps and redaction as a run's transcript). Nothing here raises
into a turn: the Recorder and the orchestrator's use of it log instead.
"""

import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from switchboard.core import transcript
from switchboard.core.service import Core, NotFound
from switchboard.core.store import iso
from switchboard.steps import clean

log = logging.getLogger(__name__)

STATUSES = ("running", "done", "failed")
RESTARTED = "daemon restarted"
ERROR_MAX = 300


def new_id() -> str:
    return "ag_" + uuid.uuid4().hex[:12]


def start(
    core: Core,
    *,
    kind: str,
    label: str,
    parent_id: str | None = None,
    task_id: str | None = None,
    repo: str | None = None,
    account: str | None = None,
    model: str | None = None,
    short: bool = False,
) -> str:
    """A new running session; its id."""
    agent_id = new_id()
    with core.tx():
        core.conn.execute(
            "INSERT INTO agent_sessions (id, kind, label, parent_id, task_id, repo,"
            " account, model, status, short, started_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, ?)",
            (agent_id, kind, label, parent_id, task_id, repo, account, model,
             int(short), core.now()),
        )  # fmt: skip
        core._event("agent", agent_id, "agent.started", kind=kind, short=short)
    return agent_id


def get(core: Core, agent_id: str) -> Any:
    row = core.conn.execute(
        "SELECT * FROM agent_sessions WHERE id = ?", (agent_id,)
    ).fetchone()
    if row is None:
        raise NotFound(f"agent {agent_id}")
    return row


def append(
    core: Core,
    agent_id: str,
    kind: str,
    body: transcript.Body,
    *,
    source: str | None = None,
    tool: str | None = None,
    tool_id: str | None = None,
    is_error: bool | None = None,
) -> int:
    """One transcript row, the session's next seq; returns it. Assistant text
    also becomes the session's `last_line` (when a line of it shows)."""
    with core.tx():
        if kind == "tool_result" and tool is None and tool_id is not None:
            row = core.conn.execute(
                "SELECT tool FROM agent_transcript WHERE agent_id = ? AND tool_id = ?"
                " AND kind = 'tool_use' ORDER BY seq DESC LIMIT 1",
                (agent_id, tool_id),
            ).fetchone()
            tool = row["tool"] if row is not None else None
        seq = core.conn.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 FROM agent_transcript WHERE agent_id = ?",
            (agent_id,),
        ).fetchone()[0]
        core.conn.execute(
            "INSERT INTO agent_transcript (agent_id, seq, at, kind, source, tool,"
            " tool_id, is_error, body, body_bytes)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (agent_id, seq, core.now(), kind, source, tool, tool_id,
             None if is_error is None else int(is_error), body.text, body.size),
        )  # fmt: skip
        if kind == "assistant" and (line := clean(body.text)):
            core.conn.execute(
                "UPDATE agent_sessions SET last_line = ? WHERE id = ?", (line, agent_id)
            )
    return int(seq)


def finish(
    core: Core,
    agent_id: str,
    *,
    status: str,
    cost_usd: float | None = None,
    error: str | None = None,
) -> None:
    """End a running session (`done` or `failed`); an ended one stays as it
    was."""
    if status not in ("done", "failed"):
        raise ValueError(f"not an end status: {status}")
    line = clean(error)[:ERROR_MAX] if error else None
    with core.tx():
        cur = core.conn.execute(
            "UPDATE agent_sessions SET status = ?, ended_at = ?, error = ?,"
            " cost_usd = COALESCE(?, cost_usd) WHERE id = ? AND status = 'running'",
            (status, core.now(), line, cost_usd, agent_id),
        )
        if cur.rowcount:
            core._event("agent", agent_id, "agent.ended", status=status)


def add_cost(core: Core, agent_id: str, usd: float) -> None:
    """Add one turn's cost to a long-lived session (the orchestrator chat)."""
    with core.tx():
        core.conn.execute(
            "UPDATE agent_sessions SET cost_usd = COALESCE(cost_usd, 0) + ?"
            " WHERE id = ?",
            (usd, agent_id),
        )


def recover(core: Core) -> int:
    """At daemon start: every session still running ends `failed`, error
    "daemon restarted"; the number ended."""
    ids = [
        r["id"]
        for r in core.conn.execute(
            "SELECT id FROM agent_sessions WHERE status = 'running'"
        )
    ]
    for agent_id in ids:
        finish(core, agent_id, status="failed", error=RESTARTED)
    return len(ids)


def prune(core: Core, before: datetime) -> int:
    """Drop the ended sessions that ended before `before`, with their
    transcripts; the number of sessions."""
    cutoff = iso(before)
    with core.tx():
        core.conn.execute(
            "DELETE FROM agent_transcript WHERE agent_id IN (SELECT id FROM"
            " agent_sessions WHERE status != 'running' AND ended_at < ?)",
            (cutoff,),
        )
        cur = core.conn.execute(
            "DELETE FROM agent_sessions WHERE status != 'running' AND ended_at < ?",
            (cutoff,),
        )
    return cur.rowcount


class Recorder:
    """Feeds one session's transcript from what a Claude SDK stream yields.
    Never raises (it logs). `said` turns true at the first assistant text."""

    def __init__(self, core: Core, agent_id: str) -> None:
        self.core = core
        self.agent_id = agent_id
        self.said = False
        self.cost_usd: float | None = None

    def _append(self, kind: str, body: transcript.Body, **cols: Any) -> None:
        try:
            append(self.core, self.agent_id, kind, body, **cols)
        except Exception:
            log.exception("agent %s: a transcript row was not kept", self.agent_id)

    def user(self, text: str, *, source: str) -> None:
        self._append("user", transcript.text_body(text), source=source)

    def assistant(self, text: str) -> None:
        if text.strip():
            self.said = True
        self._append("assistant", transcript.text_body(text))

    def message(self, msg: Any) -> None:
        try:
            self._message(msg)
        except Exception:
            log.exception("agent %s: a message was not recorded", self.agent_id)

    def _message(self, msg: Any) -> None:
        from claude_agent_sdk import (
            AssistantMessage,
            ResultMessage,
            TextBlock,
            ToolResultBlock,
            ToolUseBlock,
            UserMessage,
        )

        from switchboard.runtimes.claude_signals import result_text

        if isinstance(msg, AssistantMessage):
            for block in msg.content:
                if isinstance(block, TextBlock):
                    self.assistant(block.text)
                elif isinstance(block, ToolUseBlock):
                    self._append(
                        "tool_use", transcript.tool_body(block.input),
                        tool=block.name[:100], tool_id=block.id,
                    )  # fmt: skip
        elif isinstance(msg, UserMessage) and isinstance(msg.content, list):
            for block in msg.content:
                if isinstance(block, ToolResultBlock):
                    self._append(
                        "tool_result", transcript.tool_body(result_text(block.content)),
                        tool_id=block.tool_use_id, is_error=block.is_error is True,
                    )  # fmt: skip
        elif isinstance(msg, ResultMessage) and msg.total_cost_usd is not None:
            self.cost_usd = float(msg.total_cost_usd)


async def short_call[T](
    core: Core,
    *,
    kind: str,
    label: str,
    prompt: str,
    call: Callable[[], Awaitable[T]],
    text_of: Callable[[T], str] = str,
    cost_of: Callable[[T], float | None] = lambda _r: None,
    task_id: str | None = None,
    repo: str | None = None,
    account: str | None = None,
    model: str | None = None,
) -> T:
    """A one-turn, tool-less call as a short session (plan P2): the prompt,
    then the answer; ended `done`, or `failed` with the exception's type and
    re-raised. Registration failures never stop the call."""
    agent_id: str | None = None
    try:
        agent_id = start(
            core, kind=kind, label=label, task_id=task_id, repo=repo,
            account=account, model=model, short=True,
        )  # fmt: skip
        Recorder(core, agent_id).user(prompt, source="core")
    except Exception:
        log.exception("a %s call was not registered", kind)
    try:
        result = await call()
    except BaseException as exc:
        if agent_id is not None:
            try:
                finish(core, agent_id, status="failed", error=type(exc).__name__)
            except Exception:
                log.exception("agent %s was not ended", agent_id)
        raise
    if agent_id is not None:
        try:
            Recorder(core, agent_id).assistant(text_of(result))
            finish(core, agent_id, status="done", cost_usd=cost_of(result))
        except Exception:
            log.exception("agent %s was not ended", agent_id)
    return result
