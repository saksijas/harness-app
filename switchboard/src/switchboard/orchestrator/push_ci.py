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
  `allow`), and only while that SHA is still the branch's tip: inside the
  push lock, the answer is written only when the tip is the asked SHA;
  otherwise nothing is pushed and the question closes as superseded. Every
  other check runs again (the floor holds: a secret, a force-push or the
  default branch still refuse), and the answer is written only once they
  all pass: a refused push (a failed GitHub read, say) leaves the question
  open, so the operator can Allow it again;
- Deny pushes nothing and posts one quiet Feed line.
Answering twice, or answering an ask that no longer exists, writes nothing.

One outcome per question: every write of an answer (Allow, Deny, a stale
close) takes the per-question lock and checks, in the same transaction that
writes it, that no answer exists yet. Lock order: a push's lock, then a
question's (an answer never waits on a push lock while holding its own).

A question goes stale, and closes itself (`superseded`, with a Feed line),
when its task closes or the worker commits a new SHA on the task's branch:
on the next `push_branch` for that target, on an answer, and in the daemon's
tick (`sweep`). Its Telegram buttons then answer "no longer open".

Notice text is Core's own; paths are shown bounded and quoted (a worker
names them).

031 Task 5: a composed task's question also names its agent (`source_task`),
whose `sb/<agent>` is the branch that moves on; its Allow pushes through
`compose.publish.push_allowed` (the operator's own act on that SHA: the plan
check is not run again, the floor is).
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
CLOSED_KIND = "branch.push_question_closed"  # UNREAD and CLOSE_EXEMPT
SWITCHBOARD = "switchboard"  # who closed a stale question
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
    status: str  # pending | allowed | denied | superseded
    answered_by: str | None = None
    reason: str | None = None  # why a superseded question closed
    source_task: str | None = None  # 031 Task 5: a composed task's agent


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
    status = {
        "allow": "allowed", "deny": "denied", "superseded": "superseded"
    }.get(answer.get("choice"), "pending")  # fmt: skip
    return Ask(
        id=ask_id,
        task_id=str(data.get("task_id")),
        target=str(data.get("target")),
        source_sha=str(data.get("source_sha")),
        paths=[str(p) for p in data.get("paths") or []],
        status=status,
        answered_by=answer.get("by"),
        reason=answer.get("reason"),
        source_task=data.get("source_task"),  # 031 Task 5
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
    core: Core,
    task_id: str,
    target: str,
    sha: str,
    agent: list[str],
    ci: list[str],
    source_task: str | None = None,  # 031 Task 5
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
        # 031 Task 5: source_task only when there is one (manual rows unchanged)
        extra = {"source_task": source_task} if source_task else {}
        core._event(
            SUBJECT, ask_id, ASKED, task_id=task_id, target=target, source_sha=sha,
            paths=paths, message_id=mid, **extra,
        )  # fmt: skip
        # end 031 Task 5
        attention_store.record_tx(
            core,
            Event(GATE_KIND, _gate_key(ask_id), task_id, core.clock(), blocking=True),
            message_id=mid,
        )
    notices.post(core, mid, [(LABELS[c], callback(c, ask_id)) for c in CHOICES])
    found = get(core, ask_id)
    assert found is not None
    return found


def _answer_tx(core: Core, ask_id: str, choice: str, **data: Any) -> bool:
    """Write `ask_id`'s one answer and close its gate item, inside the
    caller's transaction; False (nothing written) when it has one already."""
    row = core.conn.execute(
        "SELECT 1 FROM events WHERE subject_type = ? AND subject_id = ?"
        " AND kind = ? LIMIT 1",
        (SUBJECT, ask_id, ANSWERED),
    ).fetchone()
    if row is not None:
        return False
    core._event(SUBJECT, ask_id, ANSWERED, choice=choice, **data)
    attention_store.close_key_tx(core, _gate_key(ask_id), f"push_ci {choice}")
    return True


def _refusal(core: Core, ask_id: str) -> AnswerRefused:
    """Why `ask_id` takes no answer now (closed, or answered already)."""
    a = get(core, ask_id)
    if a is None:
        return AnswerRefused("That question no longer exists.")
    if a.status == "superseded":
        return AnswerRefused(f"That question is no longer open: {a.reason}.")
    return AnswerRefused(f"That push was already {a.status}.")


def close_stale(core: Core, a: Ask, reason: str) -> bool:
    """Close a pending question that no longer applies (`reason`: "task
    closed" or "superseded by <sha>"): the answer event, its gate item
    closed, one quiet Feed line, in one transaction. Callers hold its lock.
    False (nothing written) when it was answered or closed already."""
    text = (
        f"Push question for {a.task_id}'s commit {a.source_sha[:12]} to "
        f"{a.target} closed: {reason}. Nothing was pushed."
    )
    with core.tx():
        if not _answer_tx(
            core, a.id, "superseded", reason=reason, by=SWITCHBOARD, via="core"
        ):
            return False
        mid = core._record_message_tx("core_to_user", "web", text, kind="notice")
        attention_store.record_tx(
            core,
            Event(CLOSED_KIND, f"push_closed:{a.id}", a.task_id, core.clock()),
            message_id=mid,
        )
    notices.post(core, mid)
    return True


async def close_if_open(core: Core, ask_id: str, reason: str) -> bool:
    """Close `ask_id` as `reason` under its lock, when it is still pending."""
    async with _lock(core, ask_id):
        a = get(core, ask_id)
        if a is None or a.status != "pending":
            return False
        return close_stale(core, a, reason)


async def supersede_for(
    core: Core,
    task_id: str,
    target: str,
    sha: str,
    source_task: str | None = None,  # 031 Task 5: only that agent's questions
) -> None:
    """The task's branch is at `sha` now: close its pending questions for
    `target` about any other SHA (each under its lock, like an answer)."""
    for a in pending(core):
        if (
            a.task_id == task_id
            and a.target == target
            and a.source_sha != sha
            and a.source_task == source_task  # 031 Task 5
        ):
            await close_if_open(core, a.id, f"superseded by {sha[:12]}")


@dataclass(frozen=True)
class Allowing:
    """An Allow on its way to the push: written only at push time, inside
    the push lock, once the branch's tip is still `sha` and every other
    check passed (a refused push leaves the question open)."""

    ask_id: str
    sha: str
    by: str
    via: str


async def check_open(core: Core, allowing: Allowing) -> None:
    """AnswerRefused when the question was answered or closed meanwhile;
    writes nothing (the Allow itself is written by `record_allow`)."""
    async with _lock(core, allowing.ask_id):
        a = get(core, allowing.ask_id)
        if a is None or a.status != "pending":
            raise _refusal(core, allowing.ask_id)


async def record_allow(core: Core, allowing: Allowing) -> None:
    """Write the Allow (the branch's tip is its SHA, every pre-push check
    passed, the caller holds the push lock). AnswerRefused when the question
    was answered or closed meanwhile: nothing is pushed then."""
    async with _lock(core, allowing.ask_id):
        with core.tx():
            ok = _answer_tx(
                core, allowing.ask_id, "allow", by=allowing.by, via=allowing.via
            )
        if not ok:
            raise _refusal(core, allowing.ask_id)


def _branch_head(
    config: Any,
    task: Any,
    source_task: str | None = None,  # 031 Task 5
    branch: str | None = None,  # fullaccess fixes: a delivery's wf.branch
) -> str | None:
    """The task's `sb/<task>` SHA in its repo (031 Task 5: `sb/<source_task>`,
    a composed task's agent), or None (unreadable). Blocking."""
    from switchboard.workflow import gitops

    try:
        repo = config.repo(task.repo)
        own = source_task or task.id  # 031 Task 5
        ref = branch or f"sb/{own}"  # fullaccess fixes
        out = gitops._read(
            repo, "rev-parse", "--verify", "-q", f"refs/heads/{ref}^{{commit}}"
        )
        return gitops._sha(out)
    except Exception:
        return None


async def stale_reason(core: Core, config: Any, a: Ask) -> str | None:
    """Why `a` no longer applies (its task closed, or the branch moved on),
    or None."""
    try:
        task = core.get_task(a.task_id)
    except Exception:
        return "task closed"
    if task.status in ("done", "cancelled"):
        return "task closed"
    # 031 Task 5: a composed task's question ends with its agent
    if a.source_task is not None:
        try:
            agent = core.get_task(a.source_task)
        except Exception:
            return "agent stopped"
        if agent.status in ("done", "cancelled"):
            return "agent stopped"
    # end 031 Task 5
    # fullaccess fixes: a delivery's branch is its workflow's
    from switchboard.orchestrator import push_branch

    found = push_branch.delivery_source(core, task)
    branch = found[0].branch if found is not None else None
    # end fullaccess fixes
    # 031 Task 5: a composed task's agent's branch
    head = await asyncio.to_thread(
        _branch_head, config, task, a.source_task, branch  # fullaccess fixes
    )
    # end 031 Task 5
    if head is not None and head != a.source_sha:
        return f"superseded by {head[:12]}"
    return None


async def sweep(core: Core, config: Any) -> None:
    """The daemon's tick: close every pending question that went stale."""
    for a in pending(core):
        async with _lock(core, a.id):
            fresh = get(core, a.id)
            if fresh is None or fresh.status != "pending":
                continue
            if reason := await stale_reason(core, config, fresh):
                close_stale(core, fresh, reason)  # False: answered meanwhile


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
    """The operator's Allow or Deny. Allow pushes exactly the asked SHA, only
    while it is the branch's tip (else the question closes as superseded),
    and returns push_branch's result (or `{"refused": reason}`); Deny returns
    `{"denied": True}`. AnswerRefused for an unknown, answered or closed ask."""
    from switchboard.orchestrator import push_branch
    from switchboard.orchestrator.repo_tools import Refused

    if choice not in CHOICES:
        raise AnswerRefused("Answer allow or deny.")
    async with _lock(core, ask_id):
        a = get(core, ask_id)
        if a is None:
            raise AnswerRefused("That question no longer exists.")
        if a.status == "superseded":
            raise AnswerRefused(f"That question is no longer open: {a.reason}.")
        if a.status != "pending":
            raise AnswerRefused(f"That push was already {a.status}.")
        if reason := await stale_reason(core, config, a):
            if not close_stale(core, a, reason):
                raise _refusal(core, ask_id)
            raise AnswerRefused(f"That question is no longer open: {reason}.")
        if choice == "deny":
            text = (
                f"Not pushed: you denied pushing {a.task_id}'s commit "
                f"{a.source_sha[:12]} to {a.target} (agent or CI configuration)."
            )
            with core.tx():
                if not _answer_tx(core, ask_id, "deny", by=by, via=via):
                    raise _refusal(core, ask_id)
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
    # Allow: the answer is written at push time, inside the push lock, once
    # the branch's tip is still the asked SHA and every pre-push check
    # passed (push_branch._push). This lock
    # is released first: a push holding its lock may need it (lock order).
    # 031 Task 5: a composed task's question pushes its agent's branch
    if a.source_task is not None:
        from switchboard.compose import publish

        allowing = Allowing(ask_id, a.source_sha, by, via)
        return await publish.push_allowed(core, config, a, allowing, runner=runner)
    # end 031 Task 5
    task = core.get_task(a.task_id)
    # fullaccess fixes: a delivery's question (the orchestrator's early push
    # on the operator's message) pushes through the same delivery path
    found = push_branch.delivery_source(core, task)
    if found is not None:
        task = found[0]
    # end fullaccess fixes
    try:
        return await push_branch.push_task_branch(
            core, config, task, a.target, operator=True, runner=runner,
            allow=Allowing(ask_id, a.source_sha, by, via),
            delivery=found is not None,  # fullaccess fixes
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
