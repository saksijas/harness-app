"""Pair Task 23: the Worktrees page (Look L6, L7).

`GET /api/worktrees` lists every worktree on disk with its state, age, disk
use and dirty flag; `POST /api/worktrees/cleanup` removes one safely.

Three kinds of row:
- `task`: an open task's worktree (`tasks.worktree`);
- `workspace`: a live workflow workspace (a Deliver candidate) that is not a
  task's own worktree. Listed, never cleaned: its delivery uses it;
- `leftover`: a closed task's worktree still on disk (a crash or a failing
  `git worktree remove` in close).

Clean up of an open task is `RunManager.close_task(id, "cancelled")` (the plan
is kept, `before_remove` runs, the branch and its commits stay); of a
leftover, `workspace_sweep.sweep_task`. It is refused while a run is live.

Disk use and the dirty flag are the slow parts, so they are read in a thread
and cached for WORKTREES_CACHE_S; the rows themselves are read fresh. The disk
walk never follows a symlink and stops at DISK_WALK_CAP entries. The dirty
flag is `worktrees.is_dirty` (the admin-dir pin, never the worktree's own
`.git` file).
"""

import asyncio
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from switchboard.core import plan_keep, workspace_sweep, worktrees
from switchboard.core.models import ACTIVE_RUN_STATUSES, Task
from switchboard.core.runs import PublicationInProgress, RunManager
from switchboard.web.cards import CardOut, Dot, _age, cards_for
from switchboard.workflow import records

WORKTREES_CACHE_S = 60  # disk use and dirty only; the rows themselves are read fresh
DISK_WALK_CAP = 200_000  # entries; past it disk_bytes is None

STATE_WORDS = {
    "needs_you": "Needs you",
    "working": "Working",
    "done": "Done",
    "idle": "Idle",
}
CLOSED = ("done", "cancelled")

# path -> (read at, disk_bytes, dirty)
_CACHE: dict[str, tuple[float, int | None, bool | None]] = {}


def forget_cache() -> None:
    _CACHE.clear()


def disk_bytes(path: Path, *, cap: int = DISK_WALK_CAP) -> int | None:
    """The bytes of the regular files under `path`, by an `os.scandir` walk
    that never follows a symlink (a link counts as nothing and is not entered)
    and gives up past `cap` entries (None). None too when `path` cannot be
    read. Blocking: call it with asyncio.to_thread."""
    if os.path.islink(path):  # a top-level link would walk what it points at
        return None
    total = 0
    seen = 0
    stack = [str(path)]
    first = True
    while stack:
        here = stack.pop()
        try:
            with os.scandir(here) as it:
                for entry in it:
                    seen += 1
                    if seen > cap:
                        return None
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            if first:
                return None
        first = False
    return total


class WorktreeRowOut(BaseModel):
    path: str
    repo: str
    branch: str | None
    task_id: str | None
    task_title: str | None
    task_status: str | None
    kind: Literal["task", "workspace", "leftover"]
    dot: Dot
    state: str
    age_seconds: int
    disk_bytes: int | None
    dirty: bool | None
    live_run: bool
    can_clean: bool


class WorktreesOut(BaseModel):
    rows: list[WorktreeRowOut]
    total_bytes: int


class CleanupIn(BaseModel):
    task_id: str


class CleanupOut(BaseModel):
    removed: str
    plan_kept: bool


class _NoHooks:
    """The sweep's lifecycle when no delivery engine runs (no repo hooks)."""

    def __init__(self, manager: RunManager) -> None:
        self._manager = manager

    @property
    def config(self) -> Any:
        return self._manager.config

    def has_hooks(self, alias: str, phase: str) -> bool:
        return False

    async def before_remove(self, task: Task, path: Path) -> None:
        return None


# workspace Task 3: the rows, factored out of GET /worktrees for the
# workspace tree (web/workspace_api.py), with their two helpers
def live_tasks(core: Any) -> set[str]:
    marks = ",".join("?" for _ in ACTIVE_RUN_STATUSES)
    rows = core.conn.execute(
        f"SELECT DISTINCT task_id FROM runs WHERE status IN ({marks})",
        ACTIVE_RUN_STATUSES,
    )
    return {r["task_id"] for r in rows}


def probe(
    manager: RunManager,
    items: list[tuple[str, str]],
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, tuple[bool, int | None, bool | None]]:
    """{path: (exists, disk_bytes, dirty)} for (path, repo alias) pairs;
    disk and dirty from the cache while it is fresh. Runs in a thread."""
    out: dict[str, tuple[bool, int | None, bool | None]] = {}
    now = clock()
    for path, alias in items:
        if not os.path.isdir(path):
            _CACHE.pop(path, None)
            out[path] = (False, None, None)
            continue
        hit = _CACHE.get(path)
        if hit is not None and now - hit[0] < WORKTREES_CACHE_S:
            out[path] = (True, hit[1], hit[2])
            continue
        disk = disk_bytes(Path(path))
        try:
            dirty = worktrees.is_dirty(manager.config.repo(alias), Path(path))
        except KeyError:
            dirty = None
        _CACHE[path] = (now, disk, dirty)
        out[path] = (True, disk, dirty)
    return out


async def worktree_rows(
    manager: RunManager, *, clock: Callable[[], float] = time.monotonic
) -> list[WorktreeRowOut]:
    """Every worktree on disk: open tasks' (`task`, or `workspace` for a
    delivery's registered one), live workspaces that are no task's own, and
    closed tasks' (`leftover`). SQLite on the event loop, disk and dirty in a
    thread (cached)."""
    core = manager.core
    now = core.clock()
    live = live_tasks(core)
    task_rows = core.conn.execute(
        "SELECT * FROM tasks WHERE worktree IS NOT NULL AND worktree != ''"
        " ORDER BY created_at, id"
    ).fetchall()
    tasks = [Task.from_row(r) for r in task_rows]
    own = {t.worktree for t in tasks}
    all_spaces = core.conn.execute(
        "SELECT path FROM workspaces WHERE released_at IS NULL"
    ).fetchall()
    space_paths = {r["path"] for r in all_spaces}
    spaces = [
        ws
        for ws in core.conn.execute(
            "SELECT * FROM workspaces WHERE released_at IS NULL"
            " ORDER BY created_at, rowid"
        ).fetchall()
        if ws["path"] not in own
    ]
    space_tasks: dict[str, Task] = {}
    for ws in spaces:
        try:
            space_tasks[ws["task_id"]] = core.get_task(ws["task_id"])
        except Exception:
            continue
    found = await asyncio.to_thread(
        probe,
        manager,
        [(t.worktree or "", t.repo) for t in tasks]
        + [
            (ws["path"], space_tasks[ws["task_id"]].repo)
            for ws in spaces
            if ws["task_id"] in space_tasks
        ],
    )
    wanted = list(dict.fromkeys([t.id for t in tasks] + list(space_tasks)))
    cards: dict[str, CardOut] = {
        c.task_id: c for c in cards_for(core, manager.config, wanted, now)
    }
    for tid in wanted:  # a helper child is folded into its parent's card
        if tid not in cards:
            for c in cards_for(core, manager.config, [tid], now):
                cards[c.task_id] = c

    out: list[WorktreeRowOut] = []

    def add(
        task: Task,
        path: str,
        kind: str,
        age: int | None = None,
        delivery: bool = False,
    ) -> None:
        exists, disk, dirty = found[path]
        if not exists:
            return
        card = cards.get(task.id)
        if kind == "leftover":
            word = "Done" if task.status == "done" else "Cancelled"
            dot: Dot = "success" if task.status == "done" else "neutral"
        elif card is not None:
            word, dot = STATE_WORDS[card.state], card.dot
        else:
            word, dot = "Idle", "neutral"
        is_live = task.id in live
        out.append(
            WorktreeRowOut(
                path=path,
                repo=task.repo,
                branch=task.branch,
                task_id=task.id,
                task_title=task.title,
                task_status=task.status,
                kind=kind,  # type: ignore[arg-type]
                dot=dot,
                state=word,
                age_seconds=age
                if age is not None
                else (card.age_seconds if card is not None else 0),
                disk_bytes=disk,
                dirty=dirty,
                live_run=is_live,
                # a delivery's worktree is never cleaned from here
                can_clean=not is_live and not delivery and kind in ("task", "leftover"),
            )
        )

    for t in tasks:
        if t.status in CLOSED:
            add(t, t.worktree or "", "leftover")
        elif t.workflow != "manual":
            # an open delivery: its worktree is its delivery's (a live
            # workspace path too, when it is registered as one)
            same = t.worktree in space_paths
            add(t, t.worktree or "", "workspace" if same else "task", delivery=True)
        else:
            add(t, t.worktree or "", "task")
    for ws in spaces:
        task = space_tasks.get(ws["task_id"])
        if task is not None:
            add(task, ws["path"], "workspace", _age(now, ws["created_at"]))
    return out


# end workspace Task 3


def worktrees_router(
    manager: RunManager,
    lifecycle: Any | None = None,
    *,
    clock: Callable[[], float] = time.monotonic,
) -> APIRouter:
    """`lifecycle`: the delivery engine's hook lifecycle (`engine.hooks`);
    None: no hooks. SQLite stays on the event-loop thread (home_api, R8)."""
    core = manager.core
    sweeper = lifecycle if lifecycle is not None else _NoHooks(manager)
    router = APIRouter()

    def state_dir() -> Path:
        return manager.config.settings.db_path.parent

    @router.get("/worktrees")
    async def list_worktrees() -> WorktreesOut:
        out = await worktree_rows(manager, clock=clock)  # workspace Task 3
        total = sum(r.disk_bytes or 0 for r in out)
        return WorktreesOut(rows=out, total_bytes=total)

    @router.post(
        "/worktrees/cleanup",
        responses={
            404: {"description": "no such task or worktree"},
            409: {"description": "a run is live, or a delivery uses it"},
            502: {"description": "the worktree could not be removed"},
        },
    )
    async def cleanup(body: CleanupIn) -> CleanupOut:
        try:
            task = core.get_task(body.task_id)
        except Exception as exc:
            raise HTTPException(404, "That task is gone.") from exc
        path = Path(task.worktree) if task.worktree else None
        if path is None or not await asyncio.to_thread(path.is_dir):
            spaces = [ws.path for ws in records.live_workspaces(core, task.id)]
            if any([await asyncio.to_thread(os.path.isdir, p) for p in spaces]):
                raise HTTPException(409, "That workspace is in use by its delivery.")
            raise HTTPException(404, "That task has no worktree.")
        if task.status not in CLOSED and task.workflow != "manual":
            raise HTTPException(409, "That worktree is in use by its delivery.")
        if task.id in live_tasks(core):
            raise HTTPException(409, "A run is live: stop it before cleaning up.")
        try:
            manager.config.repo(task.repo)
        except KeyError as exc:
            raise HTTPException(
                502,
                f"The repository {task.repo!r} is not registered, so no sweep will"
                f" remove {path}: delete it by hand, or register the repository.",
            ) from exc
        if task.status in CLOSED:
            if not await workspace_sweep.sweep_task(core, sweeper, task.id):
                raise HTTPException(
                    502,
                    "The worktree could not be removed. Switchboard retries every"
                    " 10 minutes, or use Clean up again.",
                )
        else:
            try:
                await manager.close_task(task.id, "cancelled", by="operator")
            except PublicationInProgress as exc:
                raise HTTPException(409, str(exc)) from exc
            if await asyncio.to_thread(path.exists):
                raise HTTPException(
                    502,
                    "The task is closed, but its worktree is still on disk. It now"
                    " shows as a leftover; Switchboard retries every 10 minutes, or"
                    " use Clean up again.",
                )
        _CACHE.pop(str(path), None)
        kept = bool(plan_keep.list_plans(state_dir(), task.id))
        return CleanupOut(removed=str(path), plan_kept=kept)

    return router
