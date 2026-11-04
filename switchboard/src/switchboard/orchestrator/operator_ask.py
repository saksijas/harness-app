"""The operator's ask (031 Task 4; B-R25, B-R33): on the operator's own chat
message the orchestrator's call is its judgement that the operator asked for
it, so a connector write runs and a grant applies without the tap (Task 5:
a publish, without the plan approval). Each is audited by `record_tx` with
the operator's exact stored message beside it. Any other wake keeps its tap.
"""

from collections.abc import Sequence
from typing import Any

from switchboard import attention_store
from switchboard.attention import Event
from switchboard.core.service import Core

ACTED = "operator_ask.acted"  # attention: Unread on the task's Feed


def asked(wake: Any) -> bool:
    """This turn is the operator's own message, with its id known."""
    return wake.kind == "user_message" and bool(wake.message_id)


def record_tx(
    core: Core,
    wake: Any,
    *,
    action: str,
    task_id: str | None,
    detail: dict[str, Any],
    redact: Sequence[str] = (),
) -> str:
    """Inside core.tx(): one `operator_ask.acted` event with the action, its
    task (None: the orchestrator's own), `detail`, the message id and the
    stored message's text, verbatim; returns the event's id. ValueError when
    `asked(wake)` is false (an audit row without an operator message is a
    bug); NotFound when the message is not stored. With a task, an Unread
    item on its Feed too."""
    if not core.conn.in_transaction:
        raise AssertionError("record_tx needs core.tx()")
    if not asked(wake):
        raise ValueError(
            f"not the operator's message (this wake: {wake.kind or 'none'})"
        )
    message = core.get_message(wake.message_id)  # NotFound: not stored
    text = message.text
    # 049 Task 7: a value the operator pasted (an MCP snippet's env) never
    # reaches the event log, even through the audit's verbatim copy.
    for value in sorted({v for v in redact if v and len(v) >= 4}, key=len)[::-1]:
        text = text.replace(value, "[redacted]")
    subject = ("task", task_id) if task_id else ("orchestrator", "orchestrator")
    core._event(
        *subject, ACTED, action=action, task_id=task_id, detail=detail,
        message_id=message.id, message_text=text,
    )  # fmt: skip
    event_id = str(core.conn.execute("SELECT last_insert_rowid()").fetchone()[0])
    if task_id:
        attention_store.record_tx(
            core, Event(ACTED, f"operator_ask:{event_id}", task_id, core.clock())
        )
    return event_id


def record(
    core: Core,
    wake: Any,
    *,
    action: str,
    task_id: str | None,
    detail: dict[str, Any],
    redact: Sequence[str] = (),
) -> str:
    """`record_tx` in its own transaction (callers outside Core's writers)."""
    with core.tx():
        return record_tx(
            core, wake, action=action, task_id=task_id, detail=detail, redact=redact
        )
