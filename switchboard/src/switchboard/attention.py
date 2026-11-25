"""The attention gate's rules. Pure: no I/O, no clock (Pair Task 2).

Every event that wants the operator's eye goes through `decide`. The answer
is an Interrupt (one per task, pushed now or held), an Unread (a badge and no
push) or a Drop. Blocking events are never unread and never dropped."""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

log = logging.getLogger(__name__)

# Pair Task 2
BURST_SECONDS = 30
INTERRUPT_KINDS: frozenset[str] = frozenset(
    {
        "pair.plan_ready",
        "deliver.plan_approval",
        "plan_mode.ready",
        "budget.cap",
        "permission.asked",
        "decision.asked",
        "routine.escalated",
        "gate.grant",
        "gate.connector",  # Connectors Task 3: a connector write's Allow/Deny
        "gate.helper_proposal",
        "gate.linear_held",
        "pair.escalation",
        "agent.escalate",
        "deliver.stuck_repeat",
        "pr.ready",
        "review.ready",
        "task.stopped",
        "stall.second",
        "crash.second",
        "pr.merged",
        "prwatch.closed",
        "prwatch.needs_operator",
        "advice.change",
        "chat.reply",
        # Pair Task 3: a Core notice to the operator (account health, a row
        # handed to Telegram with no item of its own, GitHub issue intake)
        "core.notice",
        # end Pair Task 3
        # Pair Task 18: a check that cannot run as configured (F11)
        "config_error",
        # end Pair Task 18
    }
)
UNREAD_KINDS: frozenset[str] = frozenset(
    {
        "pair.peer_message",
        "pair.round",
        "pair.quiet",
        "run.turn_finished",
        "stall.first",
        "crash.first",
        "pair.account_moved",
        "pair.crash_resumed",
        "pair.scan_note",
        "capacity.waiting",
        "helper.result",
        "improve.finding",
        "improve.digest",
        "prwatch.update",
        "merge_next.drafted",
        "chat.relay",
        "config.changed",  # config changes: the quiet notice of a change made
        # Pair Task 18: a delivery waiting on an open config error (F11)
        "config_error.waiting",
        # end Pair Task 18
    }
)
# 032 Task 4: Friday's Upgrade digest (improve/proposals.upgrade_digest)
UNREAD_KINDS = UNREAD_KINDS | {"improve.upgrade"}
# end 032 Task 4
# 033 Task 3: Core auto-started a proposal of an earned category
UNREAD_KINDS = UNREAD_KINDS | {"improve.auto_started"}
# end 033 Task 3
# Pair Task 11: Core moved a run to another account on a usage limit
UNREAD_KINDS = UNREAD_KINDS | {"run.account_moved"}
# end Pair Task 11
# Orchestrator push_branch: Core pushed a task's commits, or the operator
# denied a push (quiet Feed items); the agent/CI question waits for them.
UNREAD_KINDS = UNREAD_KINDS | {
    "branch.pushed", "branch.push_denied", "branch.push_question_closed",
}  # fmt: skip
INTERRUPT_KINDS = INTERRUPT_KINDS | {"gate.push_ci"}
# 088 T7: the platform repo's crew asks and alarms
INTERRUPT_KINDS = INTERRUPT_KINDS | {"crew.ask", "crew.alarm"}
UNREAD_KINDS = UNREAD_KINDS | {"crew.ask_open", "crew.decided"}
# end 088 T7
# end Orchestrator push_branch
# 031 Task 3: a composed task's plan approval and ask_operator question
INTERRUPT_KINDS = INTERRUPT_KINDS | {"compose.plan_ready", "compose.ask"}
# end 031 Task 3
# 031 Task 8: a composed task's turn cap and a task with nothing to move it
# (its budget question is `budget.cap`, already an interrupt)
INTERRUPT_KINDS = INTERRUPT_KINDS | {"compose.cap", "compose.idle"}
INTERRUPT_KINDS = INTERRUPT_KINDS | {"compose.wakes"}  # 057 D4
# end 031 Task 8
# 031 Task 4: what the operator's own message allowed (orchestrator/
# operator_ask.py), a quiet line on the task's Feed
UNREAD_KINDS = UNREAD_KINDS | {"operator_ask.acted"}
# end 031 Task 4
# 031 Task 5: a composed task answered without a PR, and an agent's own
# publish refused (agents never publish): quiet lines on the task's Feed
UNREAD_KINDS = UNREAD_KINDS | {"compose.answered_done", "compose.publish_refused"}
# end 031 Task 5
# 031 Task 7: Core's line about a composed task that woke the orchestrator (an
# agent failed or could not move, its push denied): a Feed line, never a push
UNREAD_KINDS = UNREAD_KINDS | {"compose.note"}
# end 031 Task 7
# fullaccess: a full-access repo's .git/config changed since trusted (the
# work went on); once per (repo, file), to the phone. The orchestrator's
# host commands and restart are its own Feed lines.
INTERRUPT_KINDS = INTERRUPT_KINDS | {"repo.git_config_warned"}
# end fullaccess
# 031 Task 14: a composed plan approved by the repo's auto_approve_plan (D2),
# and the open Deliver workflows retired at the first boot without Deliver
# (D3): quiet lines, never a push
UNREAD_KINDS = UNREAD_KINDS | {"compose.plan_auto_approved", "deliver.retired"}
# end 031 Task 14
# 028 Task 3: a repo's checks fail at the base too (inherited); once per
# (repo, base SHA), a quiet line, never a push
UNREAD_KINDS = UNREAD_KINDS | {"check.inherited"}
# end 028 Task 3
# 056 Task 4: an unusually expensive task, and a spend cap reached (the Home
# card shows the hold): quiet lines, never a push
UNREAD_KINDS = UNREAD_KINDS | {"spend.expensive", "spend.cap"}
# end 056 Task 4
# 075 Task 1: Telegram only when the operator must act. A merged PR and a PR
# closed without a merge are news: the task's Feed line and unread dot, never
# a push. A PR to merge (`pr.ready`) still pushes. A task-less notice stays an
# interrupt: an unread item needs a task to show on.
INTERRUPT_KINDS = INTERRUPT_KINDS - {"pr.merged", "prwatch.closed"}
UNREAD_KINDS = UNREAD_KINDS | {"pr.merged", "prwatch.closed"}
# end 075 Task 1
# 075c: a question's deadline reminder asks the operator to act (an
# interrupt); Core's auto-answer is a quiet line on the task's Feed
INTERRUPT_KINDS = INTERRUPT_KINDS | {"question.deadline_reminder"}
UNREAD_KINDS = UNREAD_KINDS | {"question.auto_answered"}
# end 075c
# 078: the orchestrator replayed the wakes it kept over a usage-limit reset
# (a quiet Feed line, never a push)
UNREAD_KINDS = UNREAD_KINDS | {"orchestrator.limit_recovered"}
# end 078
# 086 T7: the operator's "Send a test" (core/notify_watch.py): a task-less
# interrupt through the real gate and outbox
INTERRUPT_KINDS = INTERRUPT_KINDS | {"notify.test"}
# end 086 T7
# 088 T17: a hosted crew loop stopped on an error or a host problem (an
# Interrupt; `crew_stop_interrupts` decides, before any item is made). A
# park, a rotation, a limit or an `off` makes no item at all.
INTERRUPT_KINDS = INTERRUPT_KINDS | {"crew.loop.stopped"}
# 091 gate fix: a native session stopped without a reason needs the operator
# (spec 2026-11-25-091 §8): an interrupt, through the gate
INTERRUPT_KINDS = INTERRUPT_KINDS | {"native.stopped_short"}
# end 091 gate fix
# 091 Task 6: a native task's four one-line notices (native/status.py)
INTERRUPT_KINDS = INTERRUPT_KINDS | {
    "native.plan_pr_opened", "native.plan_approved", "native.pr_opened",
    "native.ready_to_merge",
    "native.park_needs_you",  # 091 final fix N3: a park nothing can end
}  # fmt: skip
# end 091 Task 6
ROTATION_CODES = frozenset({"error: context", "shift"})


def crew_stop_interrupts(code: str | None) -> bool:
    """A crew stop code the operator must hear about: `error`, `error: …`
    (but `error: context`, a rotation) and `host: …` (crew contract §3.5)."""
    code = (code or "").strip()
    if code in ROTATION_CODES:
        return False
    return code == "error" or code.startswith(("error:", "host:"))


# end 088 T17
# 075 Task 1: no new pr.merged item is an interrupt; kept for the old rows
SILENT_KINDS = frozenset({"pr.merged"})
CLOSE_EXEMPT = frozenset({"pr.merged", "task.stopped", "pr.ready", "review.ready"})
# Orchestrator push_branch: a push question closed because its task closed
# still gets its Feed line
CLOSE_EXEMPT = CLOSE_EXEMPT | {"branch.push_question_closed"}
# Pair Task 3: a delivery's task is `done` once its PR is open, and the PR
# watcher's notices are about that PR (closed, failed checks, comments).
# Exempt for done tasks only: a cancelled task's watch notices drop.
DONE_EXEMPT = frozenset({"prwatch.closed", "prwatch.needs_operator"})
# end Pair Task 3
# Pair Task 4: Linear's write-back runs after the delivery's PR opened (its
# task is `done` by then); a write-back held by the exfil scan needs the
# operator all the same.
DONE_EXEMPT = DONE_EXEMPT | {"gate.linear_held"}
# end Pair Task 4
CLOSED_STATUSES = frozenset({"done", "cancelled"})


@dataclass(frozen=True)
class Event:
    kind: str
    key: str
    task_id: str | None
    at: datetime
    seeded: bool = False
    blocking: bool = False
    pr_state: str | None = None


@dataclass(frozen=True)
class TaskFacts:
    status: str | None
    acknowledged_at: datetime | None
    focused: bool | None
    last_push_at: datetime | None
    open_interrupt_key: str | None


@dataclass(frozen=True)
class Interrupt:
    push: Literal["now", "hold", "none"]
    silent: bool
    replaces: str | None


@dataclass(frozen=True)
class Unread:
    pass


@dataclass(frozen=True)
class Drop:
    reason: str


def push_now(task: TaskFacts | None, now: datetime) -> Literal["now", "hold"]:
    """Hold while the operator is looking at the task, and inside a 30 s burst
    after the last push (held items merge into the next push). Unknown
    presence sends."""
    if task is None:
        return "now"
    if task.focused is True:
        return "hold"
    if task.last_push_at is not None and now - task.last_push_at < timedelta(
        seconds=BURST_SECONDS
    ):
        return "hold"
    return "now"


def decide(
    event: Event, task: TaskFacts | None, now: datetime
) -> Interrupt | Unread | Drop:
    if (
        task is not None
        and task.status in CLOSED_STATUSES
        and event.kind not in CLOSE_EXEMPT
        # Pair Task 3
        and not (task.status == "done" and event.kind in DONE_EXEMPT)
        # end Pair Task 3
    ):
        return Drop("closed")
    if event.kind == "pr.ready" and event.pr_state in ("MERGED", "CLOSED"):
        return Drop("pr_ended")
    if event.seeded:
        if event.blocking:
            return Interrupt(
                push="none",
                silent=event.kind in SILENT_KINDS,
                replaces=task.open_interrupt_key if task else None,
            )
        return Drop("seeded")
    known = event.kind in INTERRUPT_KINDS or event.kind in UNREAD_KINDS
    if not known:
        log.warning("attention: unclassified kind %r treated as interrupt", event.kind)
    if event.blocking or event.kind in INTERRUPT_KINDS or not known:
        return Interrupt(
            push=push_now(task, now),
            silent=event.kind in SILENT_KINDS,
            replaces=task.open_interrupt_key if task else None,
        )
    return Unread()


# end Pair Task 2
