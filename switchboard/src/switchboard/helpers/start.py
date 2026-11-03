"""A helper starts as a read-only child task and reports back (P2c Task 3).

The life of a `review` or `research` request after Core decides `start`:

1. `start_helper`: the child task (`parent_id` = the parent, title
   "Helper <kind> for <agent_title(parent)>", the kind's helper persona, H7)
   and the commit it will see (the parent branch's head, H3) are written
   with the row's move to `waiting_capacity`, in one transaction;
2. `try_start`: a detached checkout of that commit becomes the child's
   worktree, and its run starts through `RunManager._start` with a helper
   launch: the waiting parent lends its run slot (H6), and a start with no
   capacity leaves the row `waiting_capacity` (never queued) for the tick;
   a started run moves the row to `running`;
3. the child's turn ends (`child_finished`): its final message, cut to
   `result_cap_chars`, is the result; the row is `done`, the child task is
   closed (its checkout removed), and the parent is told
   `decide.outcome_text` (Core's header line, then the result fenced);
4. `tick` (the daemon's tick): a row waiting for capacity is retried until
   `wait_minutes`, then refused `no_capacity`; a running row past
   `timeout_minutes` is stopped `timed_out`. Both count from the row's
   `created_at`, so a restart forgets nothing;
5. `after_stop`: a stopped parent ends its open requests (the child task is
   closed); a child stopped by anyone else fails its request.

`engine` is the delivery engine (its `manager` is the RunManager) or the
RunManager itself.
"""

import asyncio
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from switchboard.config import RepoConfig
from switchboard.core import knobs, worktrees  # 054 Task 2: knobs
from switchboard.core.models import Task, agent_title
from switchboard.core.service import Core
from switchboard.core.store import new_id
from switchboard.helpers import decide as helper_decide
from switchboard.helpers import store
from switchboard.helpers.store import HelperRow

log = logging.getLogger(__name__)

# kind -> (persona seed_key, the child's mode)
PERSONAS = {
    "review": ("helper-reviewer", "review"),
    "research": ("helper-researcher", "plan"),
}
CHILD_BODY = "A helper Core started for task {parent}. Its brief is in its prompt."
CLOSED = ("done", "cancelled")
PARENT_BUDGET = "parent budget reached"  # P2c Task 6: the reason, as the row keeps it


def _manager(engine: Any) -> Any:
    return getattr(engine, "manager", engine)


# --- what the parent sees ------------------------------------------------------


async def parent_head(manager: Any, row: HelperRow) -> tuple[str | None, bool]:
    """(the commit a helper of this request would see, whether the parent's
    branch has a commit beyond its start). A parent on a branch (a build, a
    plain task run): the branch head, read from the main repo, against the
    workflow's start SHA (else the default branch). A detached parent (a
    planner): its workflow's start commit, which is its checkout. Never
    raises: anything unreadable is (None, False)."""
    core: Core = manager.core
    run = core.get_run(row.parent_run_id)
    task = core.get_task(row.parent_task_id)
    try:
        repo = manager.config.repo(task.repo)
    except KeyError:
        return None, False
    wf = core.conn.execute(
        "SELECT start_sha FROM workflows WHERE task_id = ?", (task.id,)
    ).fetchone()
    start: str | None = wf["start_sha"] if wf is not None else None
    if not run.branch:
        return start, start is not None
    return await asyncio.to_thread(_branch_commits, repo, run.branch, start)


def _branch_commits(
    repo: RepoConfig, branch: str, start: str | None
) -> tuple[str | None, bool]:
    from switchboard.workflow import gitops, repo_instructions

    head = worktrees.branch_head(repo, branch)
    if head is None:
        return None, False
    base = start or repo_instructions.manual_base(repo)
    if base is None:
        return head, True
    try:
        return head, not gitops.is_ancestor(repo, head, base)
    except Exception:
        log.exception("comparing %s with its start failed", branch)
        return head, False


# --- dispatch and start ---------------------------------------------------------


async def dispatch(manager: Any, helper_id: str) -> None:
    """A new request: Core decides, then starts it or answers the parent."""
    try:
        await _dispatch(manager, helper_id)
    except Exception:
        # Fix round 1: nothing may leave the parent waiting on a request.
        log.exception("dispatching helper %s failed", helper_id)
        try:
            # P2c final fix: past `running` the only way out is `failed`
            cur = store.get(manager.core.conn, helper_id)
            running = cur is not None and cur.state == "running"
            ended = "failed" if running else "refused"
            if not await end(manager, helper_id, ended, reason="start_failed"):
                await _tell(manager, helper_id)  # it ended before the error
        except Exception:
            log.exception("answering helper %s failed", helper_id)


async def _dispatch(manager: Any, helper_id: str) -> None:
    core: Core = manager.core
    row = store.get(core.conn, helper_id)
    assert row is not None
    head, has_commit = await parent_head(manager, row)
    verdict = helper_decide.decide(
        core,
        row,
        knobs.section(core, manager.config.settings, "helpers"),  # 054 Task 2
        has_commit=has_commit,
        budget=manager.config.settings.budget,  # P2c Task 6
    )
    if verdict == "start" and row.kind in PERSONAS:
        await start_helper(core, manager.workflow_guard or manager, row, head=head)
        return
    # P2c Task 4
    if verdict == "start" and row.kind == "test":
        await _run_test(manager, row, head)
        return
    # end P2c Task 4
    # P2c Task 5: `implement` becomes an operator proposal; the parent is
    # told at once and does not wait for the operator.
    if verdict == "propose":
        from switchboard.helpers import proposals

        text = await proposals.propose(core, manager.workflow_guard, row)
        await manager.resolve_helper(helper_id, text)
        return
    # end P2c Task 5
    if verdict != "refuse":
        # A verdict with no route here (a kind without a start).
        with core.tx() as conn:
            store.set_state_tx(
                conn, helper_id, "refused", now=core.clock(), reason="unavailable"
            )
    await _tell(manager, helper_id)


# P2c Task 4
async def _run_test(manager: Any, row: HelperRow, head: str | None) -> None:
    """A `test` request runs no model and has no child task: the row is
    `running` while Core runs the repo's checks, then `done` with the
    summary (capped), or `failed` (`start_failed`) if they cannot run."""
    from switchboard.helpers import test_kind

    core: Core = manager.core
    if head is None:
        await end(manager, row.id, "refused", reason="no_commit")
        return
    with core.tx() as conn:
        moved = store.set_state_tx(
            conn, row.id, "running", now=core.clock(), seen_sha=head
        )
    if not moved:  # ended meanwhile (its parent stopped)
        return
    running = store.get(core.conn, row.id)
    assert running is not None
    engine = manager.workflow_guard or manager
    try:
        text = await test_kind.run_test_kind(core, engine, running)
    except Exception as exc:
        # Past `running` the only way out is `failed` (not `refused`).
        log.warning("helper test %s could not run: %r", row.id, exc)
        await end(manager, row.id, "failed", reason="start_failed")
        return
    await end(manager, row.id, "done", result=text)


async def recover_tests(manager: Any) -> None:
    """Restart: a `test` request still `running` lost its checks with the
    daemon. It ends `failed` (`interrupted`) and any leftover checkout and
    logs are removed."""
    import shutil

    from switchboard.helpers import test_kind

    core: Core = manager.core
    for (helper_id,) in core.conn.execute(
        "SELECT id FROM helper_requests WHERE state = 'running'"
        " AND kind = 'test' AND child_task_id IS NULL"
    ).fetchall():
        row = store.get(core.conn, helper_id)
        assert row is not None
        try:
            repo = manager.config.repo(core.get_task(row.parent_task_id).repo)
            # 028 Task 3: and the base checkout of a classified failure
            for suffix in ("test", "base"):
                root = manager.config.settings.worktree_root
                path = root / repo.alias / f"{row.id}.{suffix}"
                await asyncio.to_thread(worktrees.release_worktree, repo, path)
                await asyncio.to_thread(shutil.rmtree, path, True)
            # end 028 Task 3
        except Exception:
            log.exception("sweeping helper test %s failed", helper_id)
        shutil.rmtree(test_kind.log_dir_of(manager, helper_id), ignore_errors=True)
        with core.tx() as conn:
            store.set_state_tx(
                conn,
                helper_id,
                "failed",
                now=core.clock(),
                reason="interrupted",
            )


# end P2c Task 4


async def start_helper(
    core: Core, engine: Any, row: HelperRow, *, head: str | None = None
) -> None:
    """Create the child task and start its run (see the module docstring).
    The row must be `requested`; a row that ended meanwhile (its parent
    stopped) starts nothing. `head`: the commit `dispatch` already read
    (None: read it now)."""
    manager = _manager(engine)
    if head is None:
        head, _ = await parent_head(manager, row)
    persona = _persona(core, row.kind)
    if head is None or persona is None:
        reason = "no_commit" if head is None else "unavailable"
        await end(manager, row.id, "refused", reason=reason)
        return
    parent = core.get_task(row.parent_task_id)
    child_id = new_id("t")
    try:
        _write_child(core, row, parent, persona, child_id, head)
    except _Ended:
        return  # the request ended meanwhile (its parent stopped)
    await try_start(manager, row.id)


class _Ended(Exception):
    """The request left `requested` before its child was written."""


def _write_child(
    core: Core, row: HelperRow, parent: Task, persona: Any, child_id: str, head: str
) -> None:
    """The child task, its parent link and the row's move, one transaction."""
    _, mode = PERSONAS[row.kind]
    with core.tx() as conn:
        core._insert_task(
            child_id,
            f"Helper {row.kind} for {agent_title(parent)}",
            parent.repo,
            body=CHILD_BODY.format(parent=parent.id),
            linear_id=None,
            runtime=persona["runtime"],
            queued=False,
            mode=mode,
            persona_id=persona["id"],
            workflow="manual",
        )
        conn.execute(
            "UPDATE tasks SET parent_id = ? WHERE id = ?", (parent.id, child_id)
        )
        moved = store.set_state_tx(
            conn,
            row.id,
            "waiting_capacity",
            now=core.clock(),
            child_task_id=child_id,
            seen_sha=head,
        )
        if not moved:
            raise _Ended(row.id)


def _persona(core: Core, kind: str) -> Any:
    """The kind's helper persona row (archived ones too: Core's own), or
    None when it is gone."""
    seed_key, _ = PERSONAS[kind]
    return core.conn.execute(
        "SELECT id, runtime, role FROM personas WHERE seed_key = ?", (seed_key,)
    ).fetchone()


async def try_start(manager: Any, helper_id: str) -> None:
    """Start the child run of a `waiting_capacity` request: `running` when it
    started; still `waiting_capacity` with no capacity; refused
    `start_failed` when it cannot start at all."""
    from switchboard.core.runs import StartWaiting, StepLaunch

    core: Core = manager.core
    row = store.get(core.conn, helper_id)
    if row is None or row.state != "waiting_capacity" or not row.child_task_id:
        return
    if helper_id in manager._helper_starting:
        return
    manager._helper_starting.add(helper_id)
    try:
        child = core.get_task(row.child_task_id)
        launch = StepLaunch(
            step_id=None,
            persona_id=child.persona_id or "",
            mode=child.mode,
            workspace=await _checkout(manager, row, child),
            branch=None,
            prompt=await _prompt(manager, row, child),
            helper=True,
        )
        out = await manager._start(child.id, launch=launch)
    except Exception as exc:  # fix round 1: whatever it is, the parent hears
        log.warning("helper %s could not start: %r", helper_id, exc)
        await end(manager, helper_id, "refused", reason="start_failed")
        return
    finally:
        manager._helper_starting.discard(helper_id)
    if isinstance(out, StartWaiting):
        return
    if core.get_run(out.id).status in ("failed", "stopped", "done"):
        await end(manager, helper_id, "refused", reason="start_failed")
        return
    with core.tx() as conn:
        moved = store.set_state_tx(conn, helper_id, "running", now=core.clock())
    if not moved:  # ended while the run started (its parent stopped)
        if core.get_run(out.id).status not in ("done", "stopped"):
            await manager.stop(out.id)
        await _close_child(manager, child.id, "cancelled")
        return
    # Fix round 1: the child's turn ended before the move (its result kept).
    if (early := manager._helper_early.pop(out.id, None)) is not None:
        await child_finished(manager, out.id, early)


async def _checkout(manager: Any, row: HelperRow, child: Task) -> Path:
    """The child's detached checkout of `seen_sha` (made once; a retry
    reuses it)."""
    if child.worktree:
        return Path(child.worktree)
    if row.seen_sha is None:
        raise ValueError(f"helper {row.id} has no commit to check out")
    repo = manager.config.repo(child.repo)
    git_config = await worktrees.guard_git_config(manager.core, repo, manager.config)
    path = await asyncio.to_thread(
        worktrees.helper_checkout,
        repo,
        manager.config.settings.worktree_root,
        child.id,
        row.seen_sha,
        git_config=git_config,
    )
    manager.core.set_task_worktree(child.id, str(path), "")
    return path


async def _prompt(manager: Any, row: HelperRow, child: Task) -> str:
    """Core's helper prompt, then the brief fenced, then the repository's
    instructions fenced (read at the default branch, the manual runs'
    trusted base; never the parent's commit)."""
    from switchboard.workflow import prompting, repo_instructions

    repo = manager.config.repo(child.repo)
    persona = _persona(manager.core, row.kind)
    role, runtime = persona["role"], persona["runtime"]

    def read() -> str | None:
        return repo_instructions.read_at(
            repo,
            repo_instructions.manual_base(repo),
            skills=repo_instructions.skills_for(repo, role),
            runtime=runtime,
        )

    assert row.seen_sha is not None
    # agents gh: the helper's gh line, the answer its RunSpec gets (read)
    from switchboard.core import agent_gh

    access = agent_gh.access_for(
        manager.core, manager.config, child, capability="read_only", helper=True,
        runtime=str(runtime),
    )  # fmt: skip
    # end agents gh
    return prompting.helper_prompt(
        row.kind,
        title=agent_title(manager.core.get_task(row.parent_task_id)),
        repo=repo.alias,
        task_id=child.id,
        seen_sha=row.seen_sha,
        brief=row.brief,
        result_cap=manager.config.settings.helpers.result_cap_chars,
        repo_instructions=await asyncio.to_thread(read),
        gh=prompting.gh_line(access, runtime=str(runtime)),  # agents gh
    ).text


# --- the end ----------------------------------------------------------------------


async def end(
    manager: Any,
    helper_id: str,
    state: str,
    *,
    reason: str | None = None,
    result: str | None = None,
) -> bool:
    """End the request: the row moves (False, nothing else, when it already
    ended), its child task closes (its run stopped, its checkout removed),
    and the parent is told."""
    core: Core = manager.core
    with core.tx() as conn:
        moved = store.set_state_tx(
            conn, helper_id, state, now=core.clock(), reason=reason, result=result
        )
    if not moved:
        return False
    row = store.get(core.conn, helper_id)
    assert row is not None
    if row.child_task_id:
        await _close_child(
            manager, row.child_task_id, "done" if state == "done" else "cancelled"
        )
    await _tell(manager, helper_id)
    return True


async def _close_child(manager: Any, task_id: str, status: str) -> None:
    if manager.core.get_task(task_id).status in CLOSED:
        return
    try:
        await manager.close_task(task_id, status)
    except Exception:
        log.exception("closing helper task %s failed", task_id)


async def _tell(manager: Any, helper_id: str) -> None:
    row = store.get(manager.core.conn, helper_id)
    assert row is not None
    await manager.resolve_helper(
        helper_id, helper_decide.outcome_text(row, manager.config.settings.helpers)
    )


def child_row(core: Core, run_id: str) -> HelperRow | None:
    """The open request whose child task this run belongs to, or None."""
    marks = ",".join("?" * len(store.OPEN_STATES))
    found = core.conn.execute(
        "SELECT h.id FROM helper_requests h JOIN runs r ON r.task_id ="
        f" h.child_task_id WHERE r.id = ? AND h.state IN ({marks})",
        (run_id, *store.OPEN_STATES),
    ).fetchone()
    return store.get(core.conn, found[0]) if found is not None else None


async def child_finished(manager: Any, run_id: str, summary: str) -> None:
    """The child's turn ended: its final message is the result."""
    row = child_row(manager.core, run_id)
    if row is not None and row.state == "waiting_capacity":
        # Fix round 1: still starting; `try_start` finishes it after the move.
        manager._helper_early[run_id] = summary
        return
    if row is None or row.state != "running":
        return
    cap = manager.config.settings.helpers.result_cap_chars
    await end(
        manager, row.id, "done", result=(summary or helper_decide.NO_RESULT)[:cap]
    )


async def child_failed(manager: Any, run_id: str, error_kind: str) -> None:
    """The child's run failed: the request fails, the parent continues."""
    row = child_row(manager.core, run_id)
    if row is not None and row.state == "running":
        await end(manager, row.id, "failed", reason=error_kind)


async def after_stop(manager: Any, run_id: str) -> None:
    """A run stopped: as a parent, its open requests end (`parent_stopped`);
    as a helper child stopped by someone else, its request fails."""
    core: Core = manager.core
    await end_parent_requests(manager, run_id, "parent_stopped")
    row = child_row(core, run_id)
    if row is not None and row.state == "running":
        await end(manager, row.id, "failed", reason="stopped")


# --- the tick ----------------------------------------------------------------------


def open_requests_of(core: Core, run_id: str) -> list[tuple[str, str]]:
    """(id, state) of the open requests this run made, oldest first. P2c
    Task 5: its proposals still waiting for the operator too (`proposed`),
    so a parent that ends withdraws them."""
    waiting = (*store.OPEN_STATES, store.PROPOSED)  # P2c Task 5
    marks = ",".join("?" * len(waiting))
    rows = core.conn.execute(
        f"SELECT id, state FROM helper_requests WHERE parent_run_id = ?"
        f" AND state IN ({marks}) ORDER BY created_at, rowid",
        (run_id, *waiting),
    ).fetchall()
    return [(r[0], r[1]) for r in rows]


async def end_parent_requests(manager: Any, run_id: str, reason: str) -> None:
    """The parent run stopped or failed: each open request it made ends
    (`failed` when its helper ran, else `refused`) with `reason`, its child
    task closed."""
    for helper_id, state in open_requests_of(manager.core, run_id):
        # P2c Task 5: a waiting proposal is withdrawn (its draft cancelled).
        if state == store.PROPOSED:
            from switchboard.helpers import proposals

            await proposals.withdraw(manager, helper_id, reason)
            continue
        # end P2c Task 5
        ended = "failed" if state == "running" else "refused"
        await end(manager, helper_id, ended, reason=reason)


def _age(core: Core, row: HelperRow) -> timedelta:
    return core.clock() - datetime.fromisoformat(row.created_at)


async def tick(manager: Any) -> None:
    """Retry the requests waiting for capacity; end those past their wait or
    timeout (both from `created_at`). One request failing never stops the
    others."""
    core: Core = manager.core
    settings = manager.config.settings.helpers
    rows = core.conn.execute(
        "SELECT id FROM helper_requests WHERE state IN ('waiting_capacity','running')"
        " ORDER BY created_at, rowid"
    ).fetchall()
    wait = timedelta(minutes=settings.wait_minutes)
    timeout = timedelta(minutes=settings.timeout_minutes)
    for (helper_id,) in rows:
        row = store.get(core.conn, helper_id)
        if row is None:
            continue
        try:
            if row.state == "waiting_capacity" and _age(core, row) >= wait:
                await end(manager, helper_id, "refused", reason="no_capacity")
            elif row.state == "waiting_capacity":
                await try_start(manager, helper_id)
            elif row.state == "running" and _age(core, row) >= timeout:
                await end(manager, helper_id, "timed_out", reason="timeout")
        except Exception:
            log.exception("helper %s: the tick failed", helper_id)
