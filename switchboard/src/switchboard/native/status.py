"""A native task's phase, and its four notices (091 Task 6; spec
2026-11-25-091 §7.3, §8).

`phase` reads stored rows only (the task, `native_*`, the PR watch rows and
their items, the run, events): no gh, no git, no network. First match wins:

1. the task is closed: `Done`;
2. an open implementation PR, and every open one is approved with passed
   checks: `Ready to merge`;
3. an open implementation PR: `In review`;
4. the plan is approved, or the task is `direct`: `Building`;
5. an open plan PR: `Plan in review`;
6. else `Designing`.

`needs_you` (an open question, the stopped-short flag, or the newest
`native.wake_deferred` reason a delivery has not followed) and `fixing` (the
run is working on a turn a delivered wake began) ride on top; `card_text`
is what the card shows.

The four notices (`notify_once`) are one Telegram line each, sent once per
(PR, kind), through the attention gate like every operator notice
(`prwatch/notices.py`).
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from switchboard.core.service import Core
from switchboard.native import store

log = logging.getLogger(__name__)

Label = Literal[
    "Designing", "Plan in review", "Building", "In review", "Ready to merge", "Done"
]
Gate = Callable[[str], None]  # RunManager.notify_operator

PLAN_PR_OPENED = "native.plan_pr_opened"
PLAN_APPROVED = "native.plan_approved"
PR_OPENED = "native.pr_opened"
READY_TO_MERGE = "native.ready_to_merge"
QUESTION_MAX = 120
START_FAILED = "native.start_failed"  # 091 final fix I2 (compose/admit.py)
SETUP_FAILED = "native.setup_failed"  # 091 final fix I2 (core/runs.py)


@dataclass(frozen=True)
class PrLine:
    url: str
    role: str
    state: str  # OPEN | MERGED | CLOSED
    review: str  # APPROVED | CHANGES_REQUESTED | "" (no verdict)
    checks: str  # the watch's: pending, passed, failed, none, waiting, unknown


@dataclass(frozen=True)
class Phase:
    label: Label
    fixing: bool
    needs_you: str | None
    prs: tuple[PrLine, ...]

    @property
    def text(self) -> str:
        """The card's line."""
        if self.needs_you:
            return f"Needs you: {self.needs_you}"
        return "Fixing" if self.fixing else self.label


def card_text(p: Phase) -> str:
    return p.text


# --- reads --------------------------------------------------------------------------


def _review(core: Core, watch_id: str, agents: set[str], own: str) -> str:
    """The watch's review verdict: any person's standing CHANGES_REQUESTED,
    else an APPROVED, else "". Each reviewer's newest verdict stands, from
    the stored items of a reviewer with an OWNER, MEMBER or COLLABORATOR
    association (or an agent reviewer); never Switchboard's own login."""
    from switchboard.native import wakes

    rows = core.conn.execute(
        "SELECT author, association, review_state FROM pr_watch_items"
        " WHERE watch_id = ? AND kind = 'review' ORDER BY created_at, gh_id",
        (watch_id,),
    ).fetchall()
    verdicts: dict[str, str] = {}
    for r in rows:
        who = r["author"]
        if who == own or (r["association"] not in wakes.WRITERS and who not in agents):
            continue
        state = (r["review_state"] or "").upper()
        if state in ("APPROVED", "CHANGES_REQUESTED"):
            verdicts[who] = state
        elif state == "DISMISSED":
            verdicts.pop(who, None)
    got = set(verdicts.values())
    if "CHANGES_REQUESTED" in got:
        return "CHANGES_REQUESTED"
    return "APPROVED" if "APPROVED" in got else ""


def _lines(core: Core, task_id: str) -> tuple[PrLine, ...]:
    from switchboard.native import wakes
    from switchboard.prwatch import store as prwatch_store

    config = wakes.bound_config(core)
    agents = set(config.settings.native.agent_reviewers) if config else set()
    own = prwatch_store.own_login(core.conn)
    out = []
    for p in store.prs(core, task_id):
        watch = prwatch_store.watch_for_pr(core.conn, p.slug, p.number)
        state = watch.pr_state if watch is not None else None
        out.append(
            PrLine(
                url=p.url,
                role=p.role,
                state=state if state in ("MERGED", "CLOSED") else "OPEN",
                review=_review(core, watch.id, agents, own)
                if watch is not None
                else "",
                checks=(watch.checks if watch is not None else None) or "unknown",
            )
        )
    return tuple(out)


def _label(
    core: Core, task: Any, row: store.NativeTask, prs: tuple[PrLine, ...]
) -> Label:
    if task.status in ("done", "cancelled"):
        return "Done"
    open_impl = [p for p in prs if p.role == "implementation" and p.state == "OPEN"]
    if open_impl:
        if all(p.review == "APPROVED" and p.checks == "passed" for p in open_impl):
            return "Ready to merge"
        return "In review"
    if row.plan_approved_at is not None or row.direct:
        return "Building"
    if any(p.role == "plan" and p.state == "OPEN" for p in prs):
        return "Plan in review"
    return "Designing"


def _fixing(core: Core, task_id: str, run: Any) -> bool:
    """The run is working on a turn a delivered wake began: its newest
    `run.turn_source` came right before a `native.woken` of this run."""
    from switchboard.core.runs import TURN_SOURCE_EVENT
    from switchboard.native import wakes

    if run is None or run.status != "running":
        return False
    turn = core.conn.execute(
        "SELECT MAX(id) FROM events WHERE subject_type = 'run' AND subject_id = ?"
        " AND kind = ?",
        (run.id, TURN_SOURCE_EVENT),
    ).fetchone()[0]
    if turn is None:
        return False
    woken = core.conn.execute(
        "SELECT MAX(id) FROM events WHERE subject_type = 'task' AND subject_id = ?"
        " AND kind = ? AND json_extract(data_json, '$.run_id') = ?",
        (task_id, wakes.DELIVERED, run.id),
    ).fetchone()[0]
    return woken is not None and int(woken) > int(turn)


def _needs_you(core: Core, task_id: str, row: store.NativeTask, run: Any) -> str | None:
    from switchboard.native import service, wakes

    if run is not None and (q := core.pending_question_for(run.id)) is not None:
        from switchboard.web.cards import _question_summary

        return " ".join(_question_summary(q).split())[:QUESTION_MAX]
    if row.stopped_short_at is not None:
        return service.STOPPED_SHORT
    last = core.conn.execute(
        "SELECT kind, json_extract(data_json, '$.reason') AS reason FROM events"
        " WHERE subject_type = 'task' AND subject_id = ? AND kind IN (?, ?)"
        " ORDER BY id DESC LIMIT 1",
        (task_id, wakes.DEFERRED, wakes.DELIVERED),
    ).fetchone()
    if last is not None and last["kind"] == wakes.DEFERRED and last["reason"]:
        return str(last["reason"])
    if (parked := park_needs_you(core, row)) is not None:  # 091 final fix I6
        return parked
    # 091 final fix I2: a task with no run says why its start failed
    if run is None:
        failed = core.conn.execute(
            "SELECT kind, json_extract(data_json, '$.reason') AS reason,"
            " json_extract(data_json, '$.path') AS path FROM events"
            " WHERE subject_type = 'task' AND subject_id = ? AND kind IN (?, ?)"
            " ORDER BY id DESC LIMIT 1",
            (task_id, START_FAILED, SETUP_FAILED),
        ).fetchone()
        if failed is not None and failed["reason"]:
            if failed["kind"] == SETUP_FAILED and failed["path"]:
                return f"{failed['path']}: {failed['reason']}"
            return str(failed["reason"])
    # end 091 final fix I2
    return None


def phase(core: Core, task_id: str) -> Phase | None:
    """The native task's phase, from stored rows only; None for a task that
    is not native."""
    row = store.for_task(core, task_id)
    if row is None:
        return None
    task = core.get_task(task_id)
    newest = core.conn.execute(
        "SELECT id FROM runs WHERE task_id = ? ORDER BY created_at DESC, rowid DESC"
        " LIMIT 1",
        (task_id,),
    ).fetchone()
    run = core.get_run(newest["id"]) if newest is not None else None
    prs = _lines(core, task_id)
    closed = task.status in ("done", "cancelled")
    return Phase(
        label=_label(core, task, row, prs),
        fixing=False if closed else _fixing(core, task_id, run),
        needs_you=None if closed else _needs_you(core, task_id, row, run),
        prs=prs,
    )


def as_dict(p: Phase) -> dict[str, Any]:
    """The orchestrator's view of a phase."""
    return {
        "phase": p.label,
        "fixing": p.fixing,
        "needs_you": p.needs_you,
        "card": p.text,
        "prs": [
            {
                "url": x.url, "role": x.role, "state": x.state,
                "review": x.review, "checks": x.checks,
            }
            for x in p.prs
        ],
    }  # fmt: skip


# --- the four notices ---------------------------------------------------------------


def notify_once(
    core: Core,
    post: Gate | None,
    task_id: str,
    kind: str,
    ref: str,
    text: str,
) -> bool:
    """One notice line, once per (`ref`: the PR, `kind`), through the
    attention gate (`prwatch/notices.py`'s way). True when it was new. Never
    raises: a notice must not fail the code that triggers it."""
    from switchboard import attention_store
    from switchboard.attention import Event

    key = f"native:{task_id}:{kind}:{ref}"
    message_id = None
    try:
        with core.tx():
            if core.conn.execute(
                "SELECT 1 FROM attention_items WHERE key = ?", (key,)
            ).fetchone():
                return False
            message_id = core._record_message_tx(
                "core_to_user", "telegram" if post else "web", text, kind="notice"
            )
            attention_store.record_tx(
                core, Event(kind, key, task_id, core.clock()), message_id=message_id
            )
    except Exception:
        log.exception("the native notice %s of %s was not recorded", kind, task_id)
        return False
    if post is not None:
        try:
            post(message_id)
        except Exception:
            log.exception("posting the native notice %s of %s failed", kind, task_id)
    return True


def title_of(core: Core, task_id: str) -> str:
    from switchboard.core.models import agent_title

    return agent_title(core.get_task(task_id))[:120]


def plan_approved(core: Core, post: Gate | None, row: Any, by: str) -> bool:
    """ "Plan approved by <login>; building: <task title>", once per plan PR."""
    return notify_once(
        core, post, row.task_id, PLAN_APPROVED, str(row.number),
        f"Plan approved by {by}; building: {title_of(core, row.task_id)}",
    )  # fmt: skip


# 091 final fix I6: a park nothing can end
PARK_NEEDS_YOU = "native.park_needs_you"


def park_needs_you(core: Core, row: store.NativeTask) -> str | None:
    """The park reason, when the task is parked on the operator (`operator`
    in `waiting_on`) or on nothing that can wake it (no live PR watch of the
    task and no undelivered wake), and the park does not close the task
    (`wakes.closable`, 091 final fix N2); else None."""
    if row.parked_at is None:
        return None
    reason = row.park_reason or "parked"
    if any(w.strip().casefold() == "operator" for w in row.waiting_on):
        return reason
    # 091 final fix N2: the final park after the last merge closes the task
    from switchboard.native import wakes

    if wakes.closable(core, row):
        return None
    watched = core.conn.execute(
        "SELECT 1 FROM pr_watches WHERE task_id = ? AND state = 'watching' LIMIT 1",
        (row.task_id,),
    ).fetchone()
    if watched is None and not store.undelivered(core, row.task_id):
        return reason
    return None


def notify_park(core: Core, post: Gate | None, task_id: str) -> bool:
    """One notice for a park that needs the operator, once per park (keyed
    by the task and the park's `native.parked` event)."""
    from switchboard.native import service

    row = store.for_task(core, task_id)
    if row is None or (reason := park_needs_you(core, row)) is None:
        return False
    park = core.conn.execute(
        "SELECT MAX(id) FROM events WHERE subject_type = 'task' AND subject_id = ?"
        " AND kind = ?",
        (task_id, service.PARKED),
    ).fetchone()[0]
    return notify_once(
        core, post, task_id, PARK_NEEDS_YOU, str(park),
        f"{title_of(core, task_id)}: needs you: {reason[:200]}",
    )  # fmt: skip


# end 091 final fix I6
