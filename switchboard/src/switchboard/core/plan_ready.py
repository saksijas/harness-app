"""Plan ready: a manual plan-mode task's live `.switchboard/plan.md`.

A plan-mode Planner is read-only: it writes its design to
`<worktree>/.switchboard/plan.md` (uncommitted) and goes idle. This module
reads that file through `plan_keep.read_plan` (no symlinks, regular files
only, 1 MiB cap) so that:

- the Inbox and Home say "Plan ready" for the idle run (`ready_tasks`);
- the task page shows the live text (`live_plan`);
- an idle run sends one operator notice per new plan content, keyed by its
  sha256 (`on_idle`): a `task.plan_ready` event is the dedupe, and the
  notice goes to Telegram only when the daemon has a poster.

The plan is agent text: it is never put in a notice (Core's own words and
`agent_title` only), and the API returns it as a JSON string."""

import asyncio
import hashlib
import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from switchboard.core import plan_keep
from switchboard.core.models import Task

if TYPE_CHECKING:
    from switchboard.core.service import Core

log = logging.getLogger(__name__)

PLAN_READY_TITLE = "Plan ready"
READY_EVENT = "task.plan_ready"
CLOSED = ("done", "cancelled")


@dataclass(frozen=True)
class LivePlan:
    text: str
    sha256: str
    bytes: int


def is_plan_task(task: Task) -> bool:
    """A manual task in plan mode (a delivery's planner writes plan.json)."""
    return task.mode == "plan" and task.workflow == "manual"


def read_live(worktree: str | Path | None) -> LivePlan | None:
    """The worktree's plan.md, or None (no worktree, no file, or refused: a
    symlink, a FIFO, a hard link). Blocking file IO: call from a thread."""
    if not worktree:
        return None
    try:
        data = plan_keep.read_plan(Path(worktree))
    except (plan_keep.PlanRefused, OSError) as exc:
        log.info("plan.md in %s not read: %s", worktree, exc)
        return None
    if data is None:
        return None
    return LivePlan(
        text=data.decode("utf-8", errors="replace"),
        sha256=hashlib.sha256(data).hexdigest(),
        bytes=len(data),
    )


def live_plan(task: Task) -> LivePlan | None:
    """The live plan of a plan-mode manual task (blocking)."""
    if not is_plan_task(task) or task.status in CLOSED:
        return None
    return read_live(task.worktree)


def ready_tasks(core: "Core") -> set[str]:
    """Open manual plan-mode tasks whose worktree has a readable plan.md
    (the Inbox's "Plan ready"). Reads one small file per such task."""
    rows = core.conn.execute(
        "SELECT id, worktree FROM tasks WHERE mode = 'plan'"
        " AND workflow = 'manual' AND worktree IS NOT NULL"
        " AND status NOT IN ('done', 'cancelled')"
    ).fetchall()
    out: set[str] = set()
    for row in rows:
        try:
            ok = plan_keep.read_plan(Path(row["worktree"])) is not None
        except (plan_keep.PlanRefused, OSError):
            ok = False
        if ok:
            out.add(row["id"])
    return out


def _notified(core: "Core", task_id: str, sha: str) -> bool:
    row = core.conn.execute(
        "SELECT 1 FROM events WHERE subject_type = 'task' AND subject_id = ?"
        " AND kind = ? AND json_extract(data_json, '$.sha256') = ? LIMIT 1",
        (task_id, READY_EVENT, sha),
    ).fetchone()
    return row is not None


def notice_text(task: Task, base_url: str) -> str:
    from switchboard.core.models import agent_title

    link = f"{base_url.rstrip('/')}/app/tasks/{task.id}"
    return f"Plan ready: {agent_title(task)[:120]}. Open the task to read it. {link}"


async def on_idle(
    core: "Core",
    run_id: str,
    *,
    base_url: str,
    notify: Callable[[str], None] | None,
) -> bool:
    """A run went idle: when it is a plan-mode manual run whose plan.md is
    new (by sha256), record `task.plan_ready` and, with a poster, one
    Telegram notice. True when this plan was new. Never raises."""
    try:
        run = core.get_run(run_id)
        task = core.get_task(run.task_id)
        if not is_plan_task(task) or task.status in CLOSED:
            return False
        plan = await asyncio.to_thread(read_live, task.worktree)
        if plan is None or _notified(core, task.id, plan.sha256):
            return False
        message_id = None
        with core.tx():
            core._event(
                "task",
                task.id,
                READY_EVENT,
                run_id=run_id,
                sha256=plan.sha256,
                bytes=plan.bytes,
            )
            if notify is not None:
                message_id = core._record_message_tx(
                    "core_to_user",
                    "telegram",
                    notice_text(task, base_url),
                    kind="notice",
                )
                # Pair Task 4: one plan-ready interrupt per plan, under its task
                from switchboard import attention_store
                from switchboard.attention import Event

                attention_store.record_tx(
                    core,
                    Event(
                        "plan_mode.ready",
                        f"plan_ready:{task.id}:{plan.sha256}",
                        task.id,
                        core.clock(),
                    ),
                    message_id=message_id,
                )
                # end Pair Task 4
    except Exception:
        log.exception("plan ready check for run %s failed", run_id)
        return False
    if message_id is not None and notify is not None:
        try:
            notify(message_id)
        except Exception:
            log.exception("posting the plan-ready notice of %s failed", run_id)
    return True
