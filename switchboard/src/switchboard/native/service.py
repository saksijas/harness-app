"""Native tasks: admit and start (091 Task 1; spec 2026-11-25-091 §4).

A native task is a `native_tasks` row and a plain manual task (`mode="code"`,
Claude), the way a jam is a `jams` row and a manual task. Its runs are
ordinary RunManager runs; RunManager's native hooks (core/runs.py, 091 Task
1) put them in the native lane (native/lane.py).
"""

import logging
from typing import Any

from switchboard.config import Config
from switchboard.core.models import Run, Task
from switchboard.core.service import Core
from switchboard.core.store import new_id
from switchboard.native import lane, prs, store

log = logging.getLogger(__name__)

RUNTIME = "claude"  # spec §5.1: a Codex native lane is out of this round
CLAUDE_ONLY = "native tasks run on Claude only"
ADMITTED = "native.admitted"


def admit(
    core: Core,
    config: Config,
    *,
    title: str,
    repo: str,
    goal: str,
    linear_id: str | None,
    reviewers: tuple[str, ...] | None,
    direct: bool,
    origin: str,
    runtime: str = RUNTIME,
) -> Task:
    """The native task (a plain manual task) with its `native_tasks` row and one
    `native.admitted` event, in one transaction; no run (`start`). Its
    branch is named from its Linear issue when it has one
    (`compose.admit.issue_branch_tx`), else the run's `sb/<task id>`. The
    reviewers are `reviewers`, else the repo's. ValueError: not Claude, an
    unknown repo."""
    from switchboard.compose.admit import issue_branch_tx

    if runtime != RUNTIME:
        raise ValueError(CLAUDE_ONLY)
    try:
        repo_cfg = config.repo(repo)
    except KeyError:
        raise ValueError(f"unknown repo {repo!r}") from None
    who = tuple(reviewers) if reviewers else tuple(repo_cfg.reviewers)
    text = lane.brief(
        goal,
        issue=(linear_id, "") if linear_id else None,
        reviewers=who,
        direct=direct,
    )
    task_id = new_id("t")
    with core.tx():
        core._insert_task(
            task_id, title, repo_cfg.alias, body=goal, linear_id=linear_id,
            runtime=RUNTIME, queued=False, mode="code", persona_id=None,
            workflow="manual", origin=origin,
        )  # fmt: skip
        branch = issue_branch_tx(core, task_id, linear_id, title) if linear_id else None
        if branch is not None:
            core.conn.execute(
                "UPDATE tasks SET branch = ? WHERE id = ?", (branch, task_id)
            )
        store.insert_task_tx(core, task_id, brief=text, reviewers=who, direct=direct)
        core._event(
            "task", task_id, ADMITTED, origin=origin, linear_id=linear_id,
            reviewers=list(who), direct=direct, branch=branch,
        )  # fmt: skip
    return core.get_task(task_id)


async def start(manager: Any, task_id: str) -> Run | None:
    """The task's first run, its prompt the stored brief; None: queued for
    capacity (RunManager.start_task)."""
    row = store.for_task(manager.core, task_id)
    if row is None:
        raise ValueError(f"task {task_id} is not a native task")
    return await manager.start_task(task_id, runtime=RUNTIME, prompt=row.brief)


# 091 Task 4: park, the nudge, and "stopped without a reason" (spec §7.1, §8)
PARKED = "native.parked"
NUDGED = "native.nudged"
STOPPED_SHORT_EVENT = "native.stopped_short"
PARKED_TEXT = "Parked. End your turn now."
NUDGE = "You stopped without parking. Continue, or park and say what you wait on."
STOPPED_SHORT = "Stopped without a reason"
LAST_MESSAGE_MAX = 2000


async def park(manager: Any, run_id: str, reason: str, waiting_on: list[str]) -> str:
    """The session's `park`: record why and what it waits on (`native.parked`),
    clear the nudge marks. Every entry that is a PR URL not recorded yet goes
    through `prs.record` first (a `gh pr create | tee` the recorder missed).
    Never raises for a PR it cannot record: the park still stands."""
    core = manager.core
    task_id = core.get_run(run_id).task_id
    if store.for_task(core, task_id) is None:
        raise ValueError(f"task {task_id} is not a native task")
    for entry in waiting_on:
        found = prs.URL.search(entry)
        if found is None:
            continue
        if store.pr_for(core, found.group(1), int(found.group(2))) is not None:
            continue
        try:
            await prs.record(manager, run_id, found.group(0))
        except Exception:
            log.exception("recording %s for %s failed", found.group(0), task_id)
    with core.tx():
        store.park_tx(core, task_id, reason, waiting_on)
        core._event("task", task_id, PARKED, reason=reason, waiting_on=list(waiting_on))
    # 091 final fix I6: a park on the operator, or on nothing that can wake
    # it, tells him once (never fails the park)
    from switchboard.native import status

    status.notify_park(core, manager.notify_operator, task_id)
    # end 091 final fix I6
    return PARKED_TEXT


def _parked_this_turn(core: Core, run_id: str, row: store.NativeTask) -> bool:
    """Parked, and after the message that opened this turn (the nudge, a
    wake or the operator's own words: `run.turn_source`)."""
    from switchboard.core.runs import TURN_SOURCE_EVENT

    if row.parked_at is None:
        return False

    def newest(subject: str, subject_id: str, kind: str) -> int:
        got = core.conn.execute(
            "SELECT MAX(id) FROM events WHERE subject_type = ? AND subject_id = ?"
            " AND kind = ?",
            (subject, subject_id, kind),
        ).fetchone()[0]
        return int(got or 0)

    return newest("task", row.task_id, PARKED) > newest(
        "run", run_id, TURN_SOURCE_EVENT
    )


async def on_idle(manager: Any, run_id: str, summary: str) -> None:
    """A native session's turn ended (RunManager.turn_finished, the run is
    `idle`). In order: an open question, or a park in this turn: nothing (a
    later task delivers waiting wakes here). Not nudged since its last park
    or wake: send `NUDGE` into the same session. Already nudged: flag it once
    (`stopped_short_at`, `native.stopped_short`) and send the operator one
    notice."""
    core = manager.core
    row = store.for_task(core, core.get_run(run_id).task_id)
    if row is None:
        return
    task_id = row.task_id
    if core.pending_question_for(run_id) is not None:
        return
    # 091 Task 5: wakes that waited for this idle are delivered now; a park
    # with nothing left to wait on closes the task
    from switchboard.native import wakes

    if store.undelivered(core, task_id) and task_id in await wakes.deliver_due(manager):
        return
    if _parked_this_turn(core, run_id, row):
        parked = store.for_task(core, task_id)
        if parked is not None and parked.parked_at is not None:
            await wakes.close_if_done(manager, task_id, run_id)
        return
    # end 091 Task 5
    if row.nudged_at is None:
        with core.tx():
            store.mark_nudged_tx(core, task_id)
            core._event("task", task_id, NUDGED, run_id=run_id)
        try:
            await manager.send(run_id, NUDGE, source="core")
        except Exception:
            log.exception("the nudge of native task %s failed", task_id)
            with core.tx():
                store.clear_stop_marks_tx(core, task_id)
        return
    if row.stopped_short_at is not None:
        return  # flagged already: the operator has the one notice
    from switchboard.core.models import agent_title

    task = core.get_task(task_id)
    text = f"{agent_title(task)[:120]}: {STOPPED_SHORT.lower()}"
    message_id = None
    with core.tx():
        store.mark_stopped_short_tx(core, task_id)
        core._event(
            "task", task_id, STOPPED_SHORT_EVENT, run_id=run_id,
            last=summary[:LAST_MESSAGE_MAX],
        )  # fmt: skip
        if manager.notify_operator is not None:
            message_id = core._record_message_tx(
                "core_to_user", "telegram", text, kind="notice"
            )
            # 091 gate fix: the attention gate decides what reaches the phone,
            # as for every other operator notice (prwatch/notices.py)
            from switchboard import attention_store
            from switchboard.attention import Event

            attention_store.record_tx(
                core,
                Event(
                    STOPPED_SHORT_EVENT,
                    f"native:{task_id}:stopped_short:{run_id}",
                    task_id,
                    core.clock(),
                ),
                message_id=message_id,
            )
            # end 091 gate fix
    if message_id is not None and manager.notify_operator is not None:
        try:
            manager.notify_operator(message_id)
        except Exception:
            log.exception("posting the stopped-short notice of %s failed", task_id)


# end 091 Task 4


# 091 Task 7: the orchestrator's message_agent on a native task
async def message(manager: Any, task_id: str, text: str, *, message_id: str) -> str:
    """The operator's `text` for the task's session: an operator wake (key
    `op:<message_id>`, 091 Task 5), delivered now when the session can take
    it (a running one reads it when its turn ends), else at its next idle.
    ValueError: not a native task, or the task is closed. Returns how it
    went (fix 1): "sent", "queued until the session is idle", or
    "deferred: <reason>"."""
    # 091 Task 5: a wake row, then delivery
    from switchboard.native import wakes

    core = manager.core
    if store.for_task(core, task_id) is None:
        raise ValueError(f"task {task_id} is not a native task")
    if core.get_task(task_id).status in ("done", "cancelled"):
        raise ValueError("the task is closed")
    with core.tx():
        key = wakes.operator_key(core, task_id, message_id, text)
        store.add_wake_tx(core, task_id, key=key, kind="operator", text=text)
    outcome, reason = await wakes.deliver_now(manager, task_id)
    if outcome == wakes.SENT:
        return "sent"
    if outcome == wakes.DEFERRED_OUTCOME:
        return f"deferred: {reason}"
    return "queued until the session is idle"
    # end 091 Task 5


# end 091 Task 7
