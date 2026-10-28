"""workspace Task 1: the per-run transcript (spec 2026-10-28-workspace-ui
§2.1), the dashboard's full record of a session.

`events` keeps one redacted line per tool call on purpose (activity.py), and
Telegram, the Feed, the miner and the global SSE read it. The transcript is
its own table, served only to the dashboard: what the agent says and is
told, whole, and each tool call's input and result with every string
through `activity.redact`.

Size rules:
- text (assistant, user) is stored whole and as sent, like `run.message`;
- each string of a tool input or result is at most REDACT_CAP (redact cuts
  it first and adds its marker: what is past the cap is never stored);
- the whole stored body is at most TRANSCRIPT_BODY_CAP, cut with its own
  marker; that cut only ever sees text that is already redacted;
- `body_bytes` is the size before any cap (the UI says what was dropped).

The writers are RunManager's runtime callbacks; none of them raises into the
agent's stream (they log instead).
"""

import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from switchboard.activity import REDACTED, redact
from switchboard.core.service import Core
from switchboard.core.store import iso

TRANSCRIPT_BODY_CAP = 1024 * 1024
KINDS = ("user", "assistant", "tool_use", "tool_result", "system")
# A key that names a credential: its scalar value is hidden whole (the same
# words as redact's `"key": value` rule, which a per-string pass never sees).
_SECRET_KEY = re.compile(r"(?i)key|token|secret|pass|auth")


@dataclass(frozen=True)
class Body:
    text: str  # what is stored
    size: int  # UTF-8 bytes before any cap (`body_bytes`)


def _utf8(text: str) -> int:
    return len(text.encode("utf-8", "surrogatepass"))


def _clean(text: str) -> str:
    """No lone surrogates (SQLite stores UTF-8 only)."""
    return text.encode("utf-8", "replace").decode("utf-8")


def text_body(text: str) -> Body:
    """A message, whole and unredacted (as `run.message` keeps it)."""
    return Body(_clean(text), _utf8(text))


def _redacted(value: Any, key: str | None = None) -> Any:
    if isinstance(value, str):
        if key is not None and _SECRET_KEY.search(key):
            return REDACTED
        return redact(value)
    if isinstance(value, dict):
        return {str(k): _redacted(v, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redacted(v) for v in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact(str(value))


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _cap(text: str) -> str:
    data = text.encode("utf-8", "replace")
    if len(data) <= TRANSCRIPT_BODY_CAP:
        return text
    cut = TRANSCRIPT_BODY_CAP
    while data[cut] & 0xC0 == 0x80:  # never mid-character
        cut -= 1
    return data[:cut].decode("utf-8") + (
        f"\n[switchboard: {len(data) - cut} bytes past the 1 MB transcript "
        "limit were not kept]"
    )


def tool_body(value: Any) -> Body:
    """A tool's input or result: a string stays text, anything else is JSON;
    every string redacted (and capped by redact), then the whole capped."""
    if isinstance(value, str):
        return Body(_cap(_clean(redact(value))), _utf8(value))
    size = _utf8(_dumps(value))
    return Body(_cap(_clean(_dumps(_redacted(value)))), size)


def append(
    core: Core,
    run_id: str,
    kind: str,
    body: Body,
    *,
    source: str | None = None,
    tool: str | None = None,
    tool_id: str | None = None,
    is_error: bool | None = None,
) -> int:
    """One row, the run's next `seq`; returns it. A result with no `tool`
    takes the name of its own run's call of the same `tool_id`."""
    with core.tx():
        if kind == "tool_result" and tool is None and tool_id is not None:
            row = core.conn.execute(
                "SELECT tool FROM run_transcript WHERE run_id = ? AND tool_id = ?"
                " AND kind = 'tool_use' ORDER BY seq DESC LIMIT 1",
                (run_id, tool_id),
            ).fetchone()
            tool = row["tool"] if row is not None else None
        seq = core.conn.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 FROM run_transcript WHERE run_id = ?",
            (run_id,),
        ).fetchone()[0]
        core.conn.execute(
            "INSERT INTO run_transcript (run_id, seq, at, kind, source, tool,"
            " tool_id, is_error, body, body_bytes)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                seq,
                core.now(),
                kind,
                source,
                tool,
                tool_id,
                None if is_error is None else int(is_error),
                body.text,
                body.size,
            ),
        )
    return int(seq)


def entries(core: Core, run_id: str) -> list[dict[str, Any]]:
    """Every row of the run, oldest first."""
    rows = core.conn.execute(
        "SELECT * FROM run_transcript WHERE run_id = ? ORDER BY seq", (run_id,)
    ).fetchall()
    return [dict(r) for r in rows]


def prune(core: Core, before: datetime) -> int:
    """Drop the rows of every run whose task closed (done or cancelled, by its
    newest `task.status` event) before `before`; the number of rows."""
    with core.tx():
        cur = core.conn.execute(
            "DELETE FROM run_transcript WHERE run_id IN ("
            " SELECT r.id FROM runs r JOIN tasks t ON t.id = r.task_id"
            " WHERE t.status IN ('done', 'cancelled') AND ("
            "  SELECT MAX(e.at) FROM events e WHERE e.subject_type = 'task'"
            "  AND e.subject_id = t.id AND e.kind = 'task.status') < ?)",
            (iso(before),),
        )
    return cur.rowcount
