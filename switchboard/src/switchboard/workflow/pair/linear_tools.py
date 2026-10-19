"""The Pair author's `linear_read` and `linear_comment` (Pair Task 6).

Core runs both; the agent never holds a Linear key. A read goes out with the
daemon's key and comes back fenced as data. A comment is journaled in the
Linear outbox (kind `comment`) on the task's own issue, so it takes the same
road as every write-back: a deterministic comment id (a lost answer is
reconciled, never posted twice), the leak scan, backoff and the operator's
retry. Every answer is a short text Switchboard wrote; Linear's own error
text never reaches the agent.
"""

import json
from typing import Any

import httpx

from switchboard.config import Config
from switchboard.core.models import Run
from switchboard.core.service import Core
from switchboard.linear import auth, writeback
from switchboard.linear.client import (
    LinearAuthError,
    LinearClient,
    LinearRateLimited,
    LinearRejected,
    LinearUnavailable,
)
from switchboard.linear.outbox import LinearOutbox
from switchboard.workflow.prompting import fence

LABEL = "linear_issue_untrusted"
MILESTONE = "pair_comment_"
NO_KEY = "Linear is not available to this run: {problem}."
NOT_FOUND = "Linear has no such issue, or the key cannot see it."
UNAVAILABLE = "Linear did not answer; try again later."
NO_ISSUE = "This task has no Linear issue to comment on."
WRITE_BACK_OFF = "Linear write-back is off in this install; the comment was not queued."
QUEUED = "Queued the comment for Linear. Core posts it after a leak check."
DUPLICATE = "That comment is already queued or posted."


async def handle(
    core: Core,
    config: Config,
    run: Run,
    name: str,
    body: dict[str, Any],
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    """The text the agent is told for one `linear_read` / `linear_comment`."""
    if name == "linear_read":
        return await _read(config, str(body["ref"]), transport)
    if name == "linear_comment":
        return _comment(core, config, run, str(body["body"]))
    raise ValueError(f"unknown linear tool {name!r}")


async def _read(
    config: Config, ref: str, transport: httpx.AsyncBaseTransport | None
) -> str:
    key = auth.read_key(config)
    if key.key is None:
        return NO_KEY.format(problem=key.problem or "Linear is off")
    try:
        client = LinearClient(key.key, transport=transport)
    except LinearAuthError:
        return NO_KEY.format(problem="the API key is not sendable")
    try:
        detail = await client.issue(ref)
    except LinearRejected:
        return NOT_FOUND
    except LinearAuthError:
        return NO_KEY.format(problem="Linear rejected the API key")
    except (LinearRateLimited, LinearUnavailable):
        return UNAVAILABLE
    finally:
        await client.aclose()
    s = detail.summary
    lines = [
        f"{s.identifier}: {s.title}",
        f"State: {s.state_name}. Team: {s.team_key}. URL: {s.url}",
        "Labels: " + (", ".join(lb.name for lb in s.labels) or "none"),
        "",
        detail.description or "(no description)",
    ]
    cap = config.settings.linear.max_comments
    comments = detail.comments[-cap:] if cap else ()
    for c in comments:
        lines += ["", f"Comment by {c.user_name} at {c.created_at}:", c.body]
    return fence(LABEL, "\n".join(lines))


def _comment(core: Core, config: Config, run: Run, text: str) -> str:
    if not config.settings.linear.write_back:
        return WRITE_BACK_OFF
    row = core.conn.execute(
        "SELECT issue_id FROM linear_issues WHERE task_id = ?", (run.task_id,)
    ).fetchone()
    if row is None:
        return NO_ISSUE
    issue_id = row["issue_id"]
    ops = core.conn.execute(
        "SELECT request_json FROM linear_ops WHERE task_id = ? AND kind = 'comment'"
        " AND milestone LIKE ?",
        (run.task_id, MILESTONE + "%"),
    ).fetchall()
    if any(json.loads(o["request_json"]).get("body") == text for o in ops):
        return DUPLICATE
    milestone = f"{MILESTONE}{len(ops) + 1}"
    op_key = f"comment:{issue_id}:{milestone}"
    spec = writeback.OpSpec(
        "comment",
        milestone,
        op_key,
        {
            "issue_id": issue_id,
            "body": text,
            "comment_id": writeback.comment_uuid(
                op_key, writeback._install_secret(core)
            ),
        },
    )
    with core.tx():
        LinearOutbox(core, config)._insert_tx(run.task_id, spec)
    return QUEUED
