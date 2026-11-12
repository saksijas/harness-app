"""Startup sweep of closed tasks' workspaces (roadmap 018 W6).

`RunManager.close_task` releases a task's worktree and port lease, but a
crash (or a failing `git worktree remove`) between stopping the runs and
freeing them leaves a done or cancelled task holding both. The daemon runs
this once at startup, after recovery: for each such task it runs the repo's
`before_remove` hooks if they have not run yet and the directory is still
there, removes the worktree, frees the lease and records `workspace.swept`.
"""

import asyncio
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from switchboard.core import (  # 048 Task 2: agent_sessions; 058: app_db
    agent_sessions,
    app_db,
    plan_keep,
    port_lease,
    transcript,
    worktrees,
)
from switchboard.core.service import Core

log = logging.getLogger(__name__)

EVERY = timedelta(minutes=10)


def _candidates(core: Core) -> list[Any]:
    return core.conn.execute(
        "SELECT t.id FROM tasks t WHERE t.status IN ('done', 'cancelled')"
        " AND (t.id IN (SELECT task_id FROM port_leases)"
        "      OR t.id IN (SELECT task_id FROM app_dbs)"  # 058 Task 1
        "      OR (t.worktree IS NOT NULL AND t.worktree != ''))"
        # 031 Task 14 (D3): a retired Deliver task's work is kept for the
        # operator (compose/retire_deliver.py); the Worktrees page cleans it
        " AND t.id NOT IN (SELECT subject_id FROM events"
        "      WHERE subject_type = 'task' AND kind = 'deliver.retired')"
        # end 031 Task 14
        " ORDER BY t.created_at, t.id"
    ).fetchall()


async def sweep_closed_workspaces(
    core: Core, lifecycle: Any, now: datetime
) -> list[str]:
    """The ids of the closed tasks whose leftovers were cleaned up. A task
    whose cleanup fails stays for the next start; the others go on."""
    swept: list[str] = []
    for row in _candidates(core):
        if await sweep_task(core, lifecycle, row["id"]):
            swept.append(row["id"])
    # workspace Task 1: closed tasks' transcripts past their keep days
    try:
        keep = lifecycle.config.settings.transcript_keep_days
        transcript.prune(core, now - timedelta(days=keep))
        agent_sessions.prune(core, now - timedelta(days=keep))  # 048 Task 2
    except Exception:
        log.exception("pruning the run transcripts failed")
    # end workspace Task 1
    return swept


# Pair Task 23: the loop body, for one task (the Worktrees page's Clean up of a
# leftover calls it too).
async def sweep_task(core: Core, lifecycle: Any, task_id: str) -> bool:
    """One closed task's leftovers (its worktree, its port lease): True if they
    were cleaned. False: the task is open or unknown, has nothing left, its
    repo is not registered, or the cleanup failed (logged; the next sweep
    retries)."""
    try:
        task = core.get_task(task_id)
    except Exception:
        return False
    if task.status not in ("done", "cancelled"):
        return False
    path = Path(task.worktree) if task.worktree else None
    present = path is not None and await asyncio.to_thread(path.exists)
    leased = port_lease.leased_base(core.conn, task.id) is not None
    has_db = app_db.has_db(core, task.id)  # 058 Task 1
    if not present and not leased and not has_db:
        return False
    try:
        ran = False
        if present and path is not None:
            try:
                repo = lifecycle.config.repo(task.repo)
            except KeyError:
                log.warning(
                    "task %s: repo %r is not registered; worktree %s left",
                    task.id,
                    task.repo,
                    path,
                )
                return False
            if lifecycle.has_hooks(task.repo, "before_remove") and not _ran(
                core, task.id
            ):
                await lifecycle.before_remove(task, path)
                ran = True
            # Orchestrator control: the plan and notes are kept before the
            # removal, as close_task does (never raises).
            plan_keep.keep_plan_for_task(
                core, lifecycle.config.settings.db_path.parent, task.id, path
            )
            # end Orchestrator control
            await asyncio.to_thread(worktrees.release_worktree, repo, path)
        # 058 Task 1: its app DB; a failure raises, so the lease stays and the
        # next sweep retries both
        if has_db:
            await app_db.drop(core, lifecycle.config, task.id)
        # end 058 Task 1
        with core.tx():
            port_lease.free_ports_tx(core.conn, task.id)
            core._event(
                "task",
                task.id,
                "workspace.swept",
                task_id=task.id,
                ran_before_remove=ran,
            )
        return True
    except Exception:
        log.exception("sweeping the workspace of task %s failed", task.id)
        return False


# end Pair Task 23


def _ran(core: Core, task_id: str) -> bool:
    row = core.conn.execute(
        "SELECT 1 FROM hook_runs WHERE task_id = ? AND phase = 'before_remove' LIMIT 1",
        (task_id,),
    ).fetchone()
    return row is not None
