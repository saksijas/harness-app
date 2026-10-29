"""workspace Task 3: session state and the workspace tree (spec
2026-10-28-workspace-ui §2.2, §3).

`session_state` is the one place a session's state word is derived; the
tree, the session header and the phone list all use it (Orca: one glyph per
state everywhere):

| state   | from                                                        |
|---------|-------------------------------------------------------------|
| running | starting/running, output within the heartbeat's threshold   |
| quiet   | running, no output for `silent_minutes` or more             |
| waiting | a pending question, or status waiting                       |
| idle    | status idle (it finished its turn)                          |
| failed  | status failed                                               |
| ended   | done / stopped (a stale question does not make it waiting)  |

`GET /workspace/tree`: repos (in config order), each with its main checkout
(a read-only row, key `main:<alias>`) and its worktree rows from
`worktrees_api.worktree_rows` (the Worktrees page's query), each with its
sessions: the runs of its task, newest first, the ended ones folded into
`earlier`. A composed agent is a child task with its own worktree, so its
runs sit on its own row and carry its `agent_id`. Ahead/behind against the
default branch are read in a thread and cached AHEAD_CACHE_S; SQLite stays
on the event loop.
"""

import asyncio
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel

from switchboard.core import worktrees
from switchboard.core.models import Event, Run
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.steps import clean
from switchboard.web.health_api import minutes_between
from switchboard.web.worktrees_api import WorktreeRowOut, worktree_rows

State = Literal["running", "quiet", "waiting", "idle", "failed", "ended"]
Permission = Literal["asks", "skips", "full_access", "sandboxed"]
AHEAD_CACHE_S = 60
SCAN = 50  # run.message rows looked back for the last line (as cards do)
FULL_ACCESS_EVENT = "run.runtime.full_access"
SKIP_PERMISSIONS_EVENT = "run.runtime.skip_permissions"

# (repo alias, branch) -> (read at, (ahead, behind) or None)
_AHEAD: dict[tuple[str, str], tuple[float, tuple[int, int] | None]] = {}


def forget_cache() -> None:
    _AHEAD.clear()


# --- session state ------------------------------------------------------------


def state_word(
    status: str, pending: bool, quiet_minutes: int | None, *, quiet_after: int
) -> State:
    """The state word of a run's status, whether a question waits on it and
    how many minutes it has been quiet (None: unknown, never quiet)."""
    if status in ("done", "stopped"):
        return "ended"
    if pending or status == "waiting":
        return "waiting"
    if status == "failed":
        return "failed"
    if status == "idle":
        return "idle"
    if quiet_minutes is not None and quiet_minutes >= quiet_after:
        return "quiet"
    return "running"


def session_state(
    run: Run,
    pending_question: bool,
    heartbeat: int | None,
    *,
    now: datetime,
    quiet_after: int,
) -> tuple[State, int | None]:
    """(state, quiet minutes) of `run`. `heartbeat`: the heartbeat's minutes
    since the run's last output, when it has a reading; else the minutes since
    the run's last activity. Minutes only for a live run."""
    if run.status not in ("starting", "running"):
        word = state_word(run.status, pending_question, None, quiet_after=quiet_after)
        return word, None
    minutes = heartbeat
    if minutes is None:
        minutes = minutes_between(run.last_activity_at, now)
    word = state_word(run.status, pending_question, minutes, quiet_after=quiet_after)
    return word, minutes


def permission_mode(core: Core, run: Run) -> Permission:
    """What the run may do without asking, from its own events: full access,
    then skip permissions; else a Codex run is sandboxed and a Claude run
    asks."""
    kinds = {
        r["kind"]
        for r in core.conn.execute(
            "SELECT DISTINCT kind FROM events WHERE subject_type = 'run'"
            " AND subject_id = ? AND kind IN (?, ?)",
            (run.id, FULL_ACCESS_EVENT, SKIP_PERMISSIONS_EVENT),
        )
    }
    if FULL_ACCESS_EVENT in kinds:
        return "full_access"
    if SKIP_PERMISSIONS_EVENT in kinds:
        return "skips"
    return "sandboxed" if run.runtime == "codex" else "asks"


def last_line(core: Core, run_id: str) -> str:
    """The newest agent message's first line that shows (`steps.clean`:
    no markup, no secrets, bounded), as the cards preview it; "" for none."""
    rows = core.conn.execute(
        "SELECT * FROM events WHERE subject_type = 'run' AND subject_id = ?"
        " AND kind = 'run.message' ORDER BY id DESC LIMIT ?",
        (run_id, SCAN),
    )
    for row in rows:
        if line := clean(str(Event.from_row(row).data.get("text") or "")):
            return line
    return ""


# --- the tree -------------------------------------------------------------------


class SessionOut(BaseModel):
    run_id: str
    agent_id: str | None  # a composed agent's id (its child task)
    role: str
    runtime: str
    state: State
    quiet_minutes: int | None  # a live run's minutes without output
    age_seconds: int  # since its last activity
    last_line: str
    permission_mode: Permission


class TreeWorktreeOut(BaseModel):
    key: str  # a task id, `main:<alias>`, or `<task id>:<dir>` for a workspace
    kind: Literal["main", "task", "workspace", "leftover"]
    path: str
    branch: str | None
    task_id: str | None
    task_title: str | None
    dirty: bool | None
    ahead: int | None  # against the default branch; None for main / unknown
    behind: int | None
    sessions: list[SessionOut]  # newest first, not ended
    earlier: list[SessionOut]  # the ended ones, newest first ("n earlier")


class TreeRepoOut(BaseModel):
    alias: str
    default_branch: str
    worktrees: list[TreeWorktreeOut]


class WorkspaceTreeOut(BaseModel):
    repos: list[TreeRepoOut]


def _ahead_behind(
    manager: RunManager, pairs: list[tuple[str, str]], clock: Callable[[], float]
) -> dict[tuple[str, str], tuple[int, int] | None]:
    """{(alias, branch): (ahead, behind) or None}, cached. Runs in a thread."""
    out: dict[tuple[str, str], tuple[int, int] | None] = {}
    now = clock()
    for alias, branch in pairs:
        hit = _AHEAD.get((alias, branch))
        if hit is not None and now - hit[0] < AHEAD_CACHE_S:
            out[(alias, branch)] = hit[1]
            continue
        try:
            got: tuple[int, int] | None = worktrees.ahead_behind(
                manager.config.repo(alias), branch
            )
        except (KeyError, ValueError, worktrees.WorktreeError):
            got = None
        _AHEAD[(alias, branch)] = (now, got)
        out[(alias, branch)] = got
    return out


def _sessions(
    core: Core, task_id: str, *, now: datetime, quiet_after: int
) -> tuple[list[SessionOut], list[SessionOut]]:
    runs = [
        Run.from_row(r)
        for r in core.conn.execute(
            "SELECT * FROM runs WHERE task_id = ? ORDER BY created_at DESC, rowid DESC",
            (task_id,),
        )
    ]
    if not runs:
        return [], []
    marks = ", ".join("?" * len(runs))
    ids = [r.id for r in runs]
    pending = {
        r["run_id"]
        for r in core.conn.execute(
            f"SELECT run_id FROM questions WHERE status = 'pending'"
            f" AND run_id IN ({marks})",
            ids,
        )
    }
    output = {
        r["run_id"]: r["last_output_at"]
        for r in core.conn.execute(
            f"SELECT run_id, last_output_at FROM run_heartbeats"
            f" WHERE run_id IN ({marks})",
            ids,
        )
    }
    agent = core.conn.execute(
        "SELECT agent_id FROM compose_agents WHERE agent_id = ?", (task_id,)
    ).fetchone()
    live: list[SessionOut] = []
    ended: list[SessionOut] = []
    for run in runs:
        word, quiet = session_state(
            run,
            run.id in pending,
            minutes_between(output.get(run.id), now),
            now=now,
            quiet_after=quiet_after,
        )
        session = SessionOut(
            run_id=run.id,
            agent_id=agent["agent_id"] if agent is not None else None,
            role=run.role,
            runtime=run.runtime,
            state=word,
            quiet_minutes=quiet,
            age_seconds=max(
                0,
                int(
                    (now - datetime.fromisoformat(run.last_activity_at)).total_seconds()
                ),
            ),
            last_line=last_line(core, run.id),
            permission_mode=permission_mode(core, run),
        )
        (ended if word == "ended" else live).append(session)
    return live, ended


def _key(row: WorktreeRowOut) -> str:
    if row.kind == "workspace":
        return f"{row.task_id}:{Path(row.path).name}"
    return row.task_id or row.path


async def workspace_tree(
    manager: RunManager, *, clock: Callable[[], float] = time.monotonic
) -> WorkspaceTreeOut:
    core, config = manager.core, manager.config
    now = core.clock()
    quiet_after = config.settings.silent_minutes()
    rows = await worktree_rows(manager, clock=clock)
    pairs = list(dict.fromkeys((r.repo, r.branch) for r in rows if r.branch))
    counts = await asyncio.to_thread(_ahead_behind, manager, pairs, clock)
    repos: list[TreeRepoOut] = []
    for repo in config.repos:
        items = [
            TreeWorktreeOut(
                key=f"main:{repo.alias}", kind="main", path=str(repo.path),
                branch=repo.default_branch, task_id=None, task_title=None,
                dirty=None, ahead=None, behind=None, sessions=[], earlier=[],
            )
        ]  # fmt: skip
        for row in rows:
            if row.repo != repo.alias:
                continue
            got = counts.get((row.repo, row.branch)) if row.branch else None
            live, ended = (
                _sessions(core, row.task_id, now=now, quiet_after=quiet_after)
                if row.task_id
                else ([], [])
            )
            items.append(
                TreeWorktreeOut(
                    key=_key(row), kind=row.kind, path=row.path, branch=row.branch,
                    task_id=row.task_id, task_title=row.task_title, dirty=row.dirty,
                    ahead=got[0] if got else None, behind=got[1] if got else None,
                    sessions=live, earlier=ended,
                )
            )  # fmt: skip
        repos.append(
            TreeRepoOut(
                alias=repo.alias, default_branch=repo.default_branch, worktrees=items
            )
        )
    return WorkspaceTreeOut(repos=repos)


def workspace_router(
    manager: RunManager, *, clock: Callable[[], float] = time.monotonic
) -> APIRouter:
    """Mounted inside `api_router` (its Tailscale + same-origin guards)."""
    router = APIRouter()

    @router.get("/workspace/tree")
    async def get_workspace_tree() -> WorkspaceTreeOut:
        return await workspace_tree(manager, clock=clock)

    return router
