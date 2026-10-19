"""Pair rows (migration 20): the conversation state of one pair workflow and
its messages. Readers are plain SELECTs; the `_tx` writers need `core.tx()`."""

import json
import sqlite3
from dataclasses import dataclass
from typing import Any, Literal

from switchboard.core.service import Core, NotFound
from switchboard.core.store import new_id

PEER_MESSAGE_MAX_BYTES = 20 * 1024
Phase = Literal["plan", "code"]
Role = Literal["author", "reviewer"]

_STATE_JSON = {"nudges": "nudges_json", "statements": "statements_json"}
_STATE_COLS = (
    "phase", "round", "round_cap", "comment_reset_used", "awaiting",
    "approved_round", "pushback_round", "author_run_id", "reviewer_run_id",
    "reviewer_task_id", "review_head_sha", "approved_sha", "approved_at",
    "pr_number", "pr_url", "done_failures",
)  # fmt: skip


@dataclass(frozen=True)
class PairState:
    workflow_id: str
    phase: str
    round: int
    round_cap: int
    comment_reset_used: int
    awaiting: str
    approved_round: int | None
    pushback_round: int | None
    nudges: dict[str, int]
    statements: dict[str, str]
    author_run_id: str | None
    reviewer_run_id: str | None
    reviewer_task_id: str | None
    review_head_sha: str | None
    approved_sha: str | None
    approved_at: str | None
    pr_number: int | None
    pr_url: str | None
    done_failures: int
    updated_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "PairState":
        d = dict(row)
        d["nudges"] = json.loads(d.pop("nudges_json"))
        d["statements"] = json.loads(d.pop("statements_json"))
        return cls(**d)


@dataclass(frozen=True)
class PairMessage:
    id: str
    workflow_id: str
    seq: int
    phase: str
    round: int
    sender: str
    recipient: str
    kind: str
    verdict: str | None
    text: str
    delivered_at: str | None
    created_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "PairMessage":
        return cls(**dict(row))


def _need_tx(core: Core, who: str) -> None:
    if not core.conn.in_transaction:
        raise AssertionError(f"{who} needs core.tx()")


def create_state_tx(core: Core, wf_id: str, *, round_cap: int) -> PairState:
    _need_tx(core, "create_state_tx")
    core.conn.execute(
        "INSERT INTO pair_state (workflow_id, round_cap, updated_at) VALUES (?,?,?)",
        (wf_id, round_cap, core.now()),
    )
    return get_state(core, wf_id)


def get_state(core: Core, wf_id: str) -> PairState:
    row = core.conn.execute(
        "SELECT * FROM pair_state WHERE workflow_id=?", (wf_id,)
    ).fetchone()
    if row is None:
        raise NotFound(f"no pair state for workflow {wf_id}")
    return PairState.from_row(row)


def update_state_tx(core: Core, wf_id: str, **cols: Any) -> PairState:
    """Set columns by name (`nudges` and `statements` are dicts)."""
    _need_tx(core, "update_state_tx")
    sets: list[str] = []
    args: list[Any] = []
    for name, value in cols.items():
        if name in _STATE_JSON:
            sets.append(f"{_STATE_JSON[name]}=?")
            args.append(json.dumps(value, sort_keys=True))
        elif name in _STATE_COLS:
            sets.append(f"{name}=?")
            args.append(value)
        else:
            raise ValueError(f"unknown pair_state column {name!r}")
    sets.append("updated_at=?")
    args += [core.now(), wf_id]
    cur = core.conn.execute(
        f"UPDATE pair_state SET {', '.join(sets)} WHERE workflow_id=?", args
    )
    if cur.rowcount != 1:
        raise NotFound(f"no pair state for workflow {wf_id}")
    return get_state(core, wf_id)


def append_message_tx(
    core: Core,
    wf_id: str,
    *,
    sender: str,
    recipient: str,
    kind: str,
    text: str,
    verdict: str | None = None,
) -> PairMessage:
    """Append to the workflow's conversation, in the state's phase and round.
    ValueError over 20 KB."""
    _need_tx(core, "append_message_tx")
    if len(text.encode()) > PEER_MESSAGE_MAX_BYTES:
        raise ValueError(
            f"a peer message is at most {PEER_MESSAGE_MAX_BYTES // 1024} KB; "
            "put the detail in a file and name it"
        )
    state = get_state(core, wf_id)
    seq = core.conn.execute(
        "SELECT COALESCE(MAX(seq), 0) + 1 FROM pair_messages WHERE workflow_id=?",
        (wf_id,),
    ).fetchone()[0]
    msg_id = new_id("pm")
    core.conn.execute(
        "INSERT INTO pair_messages (id, workflow_id, seq, phase, round, sender,"
        " recipient, kind, verdict, text, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (msg_id, wf_id, seq, state.phase, state.round, sender, recipient, kind,
         verdict, text, core.now()),
    )  # fmt: skip
    return _message(core, msg_id)


def _message(core: Core, message_id: str) -> PairMessage:
    row = core.conn.execute(
        "SELECT * FROM pair_messages WHERE id=?", (message_id,)
    ).fetchone()
    if row is None:
        raise NotFound(f"no pair message {message_id}")
    return PairMessage.from_row(row)


def undelivered(core: Core, wf_id: str, recipient: Role) -> list[PairMessage]:
    """Messages for `recipient` (or `both`) not yet delivered, in order."""
    rows = core.conn.execute(
        "SELECT * FROM pair_messages WHERE workflow_id=? AND delivered_at IS NULL"
        " AND recipient IN (?, 'both') ORDER BY seq",
        (wf_id, recipient),
    ).fetchall()
    return [PairMessage.from_row(r) for r in rows]


def mark_delivered_tx(core: Core, message_id: str) -> None:
    _need_tx(core, "mark_delivered_tx")
    core.conn.execute(
        "UPDATE pair_messages SET delivered_at=? WHERE id=? AND delivered_at IS NULL",
        (core.now(), message_id),
    )


def conversation(
    core: Core, wf_id: str, *, phase: Phase | None = None
) -> list[PairMessage]:
    sql, args = "SELECT * FROM pair_messages WHERE workflow_id=?", [wf_id]
    if phase is not None:
        sql, args = sql + " AND phase=?", [*args, phase]
    rows = core.conn.execute(sql + " ORDER BY seq", args).fetchall()
    return [PairMessage.from_row(r) for r in rows]


def state_for_run(core: Core, run_id: str) -> PairState | None:
    """The pair state a run belongs to: its author or reviewer run, or the
    run of one of the workflow's steps."""
    row = core.conn.execute(
        "SELECT workflow_id FROM pair_state WHERE author_run_id=?1"
        " OR reviewer_run_id=?1 UNION"
        " SELECT s.workflow_id FROM workflow_steps s"
        " JOIN pair_state p ON p.workflow_id = s.workflow_id WHERE s.run_id=?1",
        (run_id,),
    ).fetchone()
    return None if row is None else get_state(core, row[0])
