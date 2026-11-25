"""Native tasks: admit and start (091 Task 1; spec 2026-11-25-091 §4).

A native task is a `native_tasks` row and a plain manual task (`mode="code"`,
Claude), the way a jam is a `jams` row and a manual task. Its runs are
ordinary RunManager runs; RunManager's native hooks (core/runs.py, 091 Task
1) put them in the native lane (native/lane.py).
"""

from typing import Any

from switchboard.config import Config
from switchboard.core.models import Run, Task
from switchboard.core.service import Core
from switchboard.core.store import new_id
from switchboard.native import lane, store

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


# 091 Task 7: the orchestrator's message_agent on a native task
async def message(manager: Any, task_id: str, text: str, *, message_id: str) -> None:
    """`text` into the task's session: its latest run, when idle or running.
    ValueError: not a native task, or no live session. (Task 5 replaces the
    body with a wake row; `message_id` is the operator's message.)"""
    if store.for_task(manager.core, task_id) is None:
        raise ValueError(f"task {task_id} is not a native task")
    runs = manager.core.list_runs(task_id=task_id)
    run = runs[0] if runs else None  # newest first
    if run is None or run.status not in ("idle", "running"):
        raise ValueError("the task has no live session")
    await manager.send(run.id, text, source="operator")


# end 091 Task 7
