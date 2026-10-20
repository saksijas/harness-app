"""The operator's Allow/Deny of a `push_branch` that changes agent or CI
configuration (the operator's floor: such a push always asks once).

A manual task has no workflow question to hang this on, so it is its own
small gate, stored as events (no table): `push_ci.asked` on subject
`push_ci`/<ask id> names the task, the target branch, the exact source SHA
and the gated paths; `push_ci.answered` holds `allow` or `deny`, who and
through what. One ask per (task, target, SHA): while it is pending,
`push_branch` refuses with "waiting for the operator's answer" and asks
nothing new; a new SHA asks again.

The operator answers on Telegram (`pc:allow|deny:<ask id>` buttons on the
interrupting notice) or on the dashboard (the Inbox card,
`POST /api/ci-gate/{ask_id}/{choice}`), both through `answer`:
- Allow pushes exactly the asked SHA (`push_branch.push_task_branch` with
  `pin`), with every other check run again (the floor holds: a secret, a
  force-push or the default branch still refuse);
- Deny pushes nothing and posts one quiet Feed line.
Answering twice, or answering an ask that no longer exists, writes nothing.

Notice text is Core's own; paths are shown bounded and quoted (a worker
names them).
"""

import asyncio
import json
import re
import weakref
from dataclasses import dataclass
from typing import Any

from switchboard import attention_store
from switchboard.attention import Event
from switchboard.core.service import Core
from switchboard.core.store import new_id
from switchboard.prwatch import notices

SUBJECT = "push_ci"
ASKED = "push_ci.asked"
ANSWERED = "push_ci.answered"
GATE_KIND = "gate.push_ci"  # attention.INTERRUPT_KINDS
DENIED_KIND = "branch.push_denied"  # attention.UNREAD_KINDS
PREFIX = "pc"
CHOICES = ("allow", "deny")
_DATA = re.compile(r"^pc:(allow|deny):(pc_[0-9a-f]{12})$")
SHOWN = 5
PATH_MAX = 120
LABELS = {"allow": "Allow push", "deny": "Deny"}

_LOCKS: "weakref.WeakKeyDictionary[Core, dict[str, asyncio.Lock]]" = (
    weakref.WeakKeyDictionary()
)


class AnswerRefused(Exception):
    """The ask is unknown or already answered; the message is plain words."""


@dataclass(frozen=True)
class Ask:
    id: str
    task_id: str
    target: str
    source_sha: str
    paths: list[str]
    status: str  # pending | allowed | denied
    answered_by: str | None = None


def shown_path(path: str) -> str:
    """A worker-named path, bounded and quoted (no newline reaches a notice)."""
    return repr(path[:PATH_MAX] + ("…" if len(path) > PATH_MAX else ""))


def shown_paths(paths: list[str]) -> str:
    more = f" and {len(paths) - SHOWN} more" if len(paths) > SHOWN else ""
    return ", ".join(shown_path(p) for p in paths[:SHOWN]) + more


def _ask_of(core: Core, ask_id: str, data: dict[str, Any]) -> Ask:
    row = core.conn.execute(
        "SELECT data_json FROM events WHERE subject_type = ? AND subject_id = ?"
        " AND kind = ? ORDER BY id LIMIT 1",
        (SUBJECT, ask_id, ANSWERED),
    ).fetchone()
    answer = json.loads(row["data_json"]) if row else {}
    status = {"allow": "allowed", "deny": "denied"}.get(answer.get("choice"), "pending")
    return Ask(
        id=ask_id,
        task_id=str(data.get("task_id")),
        target=str(data.get("target")),
        source_sha=str(data.get("source_sha")),
        paths=[str(p) for p in data.get("paths") or []],
        status=status,
        answered_by=answer.get("by"),
    )


def get(core: Core, ask_id: str) -> Ask | None:
    row = core.conn.execute(
        "SELECT data_json FROM events WHERE subject_type = ? AND subject_id = ?"
        " AND kind = ? ORDER BY id LIMIT 1",
        (SUBJECT, ask_id, ASKED),
    ).fetchone()
    return _ask_of(core, ask_id, json.loads(row["data_json"])) if row else None


def latest_for(core: Core, task_id: str, target: str, sha: str) -> Ask | None:
    """The newest ask for exactly this push (task, target, source SHA)."""
    row = core.conn.execute(
        "SELECT subject_id, data_json FROM events WHERE subject_type = ?"
        " AND kind = ? AND json_extract(data_json, '$.task_id') = ?"
        " AND json_extract(data_json, '$.target') = ?"
        " AND json_extract(data_json, '$.source_sha') = ?"
        " ORDER BY id DESC LIMIT 1",
        (SUBJECT, ASKED, task_id, target, sha),
    ).fetchone()
    if row is None:
        return None
    return _ask_of(core, row["subject_id"], json.loads(row["data_json"]))


def pending(core: Core) -> list[Ask]:
    """Every ask still waiting for the operator, oldest first (the Inbox)."""
    rows = core.conn.execute(
        "SELECT subject_id, data_json FROM events e WHERE subject_type = ?"
        " AND kind = ? AND NOT EXISTS (SELECT 1 FROM events a WHERE"
        " a.subject_type = e.subject_type AND a.subject_id = e.subject_id"
        " AND a.kind = ?) ORDER BY id",
        (SUBJECT, ASKED, ANSWERED),
    ).fetchall()
    return [_ask_of(core, r["subject_id"], json.loads(r["data_json"])) for r in rows]


def callback(verb: str, ask_id: str) -> str:
    return f"{PREFIX}:{verb}:{ask_id}"


def is_button(data: str) -> bool:
    return data.startswith(f"{PREFIX}:")


def _gate_key(ask_id: str) -> str:
    return f"push_ci:{ask_id}"


def ask(
    core: Core, task_id: str, target: str, sha: str, agent: list[str], ci: list[str]
) -> Ask:
    """Raise the one question for this push: the event, an interrupting
    notice with Allow / Deny (on the task), posted after the commit."""
    ask_id = new_id("pc")
    paths = [*agent, *ci]
    kinds = " and ".join(k for k, found in (("agent", agent), ("CI", ci)) if found)
    text = (
        f"Push {task_id}'s commit {sha[:12]} to {target}? It changes {kinds} "
        f"configuration: {shown_paths(paths)}. Allow pushes exactly that commit; "
        "Deny pushes nothing."
    )
    with core.tx():
        channel = "telegram" if notices.bound(core) else "web"
        mid = core._record_message_tx("core_to_user", channel, text, kind="notice")
        core._event(
            SUBJECT, ask_id, ASKED, task_id=task_id, target=target, source_sha=sha,
            paths=paths, message_id=mid,
        )  # fmt: skip
        attention_store.record_tx(
            core,
            Event(GATE_KIND, _gate_key(ask_id), task_id, core.clock(), blocking=True),
            message_id=mid,
        )
    notices.post(core, mid, [(LABELS[c], callback(c, ask_id)) for c in CHOICES])
    found = get(core, ask_id)
    assert found is not None
    return found


def _lock(core: Core, ask_id: str) -> asyncio.Lock:
    return _LOCKS.setdefault(core, {}).setdefault(ask_id, asyncio.Lock())


async def answer(
    core: Core,
    config: Any,
    ask_id: str,
    choice: str,
    *,
    by: str,
    via: str,
    runner: Any,
) -> dict[str, Any]:
    """The operator's Allow or Deny. Allow pushes exactly the asked SHA and
    returns push_branch's result (or `{"refused": reason}`); Deny returns
    `{"denied": True}`. AnswerRefused for an unknown or answered ask."""
    from switchboard.orchestrator import push_branch
    from switchboard.orchestrator.repo_tools import Refused

    if choice not in CHOICES:
        raise AnswerRefused("Answer allow or deny.")
    async with _lock(core, ask_id):
        a = get(core, ask_id)
        if a is None:
            raise AnswerRefused("That question no longer exists.")
        if a.status != "pending":
            raise AnswerRefused(f"That push was already {a.status}.")
        with core.tx():
            core._event(SUBJECT, ask_id, ANSWERED, choice=choice, by=by, via=via)
            attention_store.close_key_tx(core, _gate_key(ask_id), f"push_ci {choice}")
        if choice == "deny":
            text = (
                f"Not pushed: you denied pushing {a.task_id}'s commit "
                f"{a.source_sha[:12]} to {a.target} (agent or CI configuration)."
            )
            with core.tx():
                mid = core._record_message_tx(
                    "core_to_user", "web", text, kind="notice"
                )
                attention_store.record_tx(
                    core,
                    Event(DENIED_KIND, f"push_denied:{ask_id}", a.task_id,
                          core.clock()),
                    message_id=mid,
                )  # fmt: skip
            notices.post(core, mid)
            return {"denied": True, "notice": text}
    task = core.get_task(a.task_id)
    try:
        return await push_branch.push_task_branch(
            core, config, task, a.target, operator=True, runner=runner,
            pin=a.source_sha,
        )  # fmt: skip
    except Refused as exc:
        return {"refused": str(exc)}


async def handle_button(core: Core, config: Any, data: str, runner: Any) -> str:
    """A Telegram tap; the plain answer shown to the operator."""
    m = _DATA.fullmatch(data)
    if m is None:
        return "That button is no longer valid."
    try:
        got = await answer(
            core, config, m[2], m[1], by="operator", via="telegram", runner=runner
        )
    except AnswerRefused as exc:
        return str(exc)
    if got.get("denied"):
        return "Denied: nothing was pushed."
    if "refused" in got:
        return str(got["refused"])[:190]
    return str(got.get("notice", "Pushed."))[:190]
