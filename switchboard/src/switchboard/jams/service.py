"""Jams: create, talk, archive, and the idle stop (047 Task 3; spec §4).

A jam is a `jams` row and a manual plan-mode task (`origin="jam"`, the `jam`
persona, plan D1). Its runs are ordinary RunManager runs; RunManager's jam
hooks (core/runs.py, 047 Task 2) give them a detached checkout at the jam's
`base_sha`, Core's jam prompt and a locked-down spec.

Every message is stored first (`jam_messages`). A live run gets it now; with
no live run a new run starts, and its first prompt carries every message no
run got yet plus a recap (plan D3). A start with no free account queues the
task: the message waits, and the queued run's first prompt carries it.
Nothing here wakes or tells the orchestrator.
"""

import asyncio
import logging
from datetime import timedelta
from pathlib import Path
from typing import Any

from switchboard.core import worktrees
from switchboard.core.models import Run
from switchboard.core.service import Core
from switchboard.core.store import new_id
from switchboard.jams import store
from switchboard.jams.store import Jam

log = logging.getLogger(__name__)

PERSONA_SEED_KEY = "jam"
ORIGIN = "jam"
RUNTIME = "claude"  # plan D4
TEXT_MAX = 20_000
TITLE_MAX = 60
IDLE_STOP_DAYS = 7
LIVE = ("starting", "running", "waiting", "idle")
ARCHIVED = "this jam is archived"
REPO_GONE = "repo {alias} is not in the config any more; the jam is read-only"


def _persona_id(core: Core) -> str:
    row = core.conn.execute(
        "SELECT id FROM personas WHERE seed_key = ?", (PERSONA_SEED_KEY,)
    ).fetchone()
    if row is None:
        raise ValueError("the jam persona is missing (restart the daemon to seed it)")
    return str(row["id"])


def _title(text: str) -> str:
    line = " ".join(text.split())
    return line[:TITLE_MAX].rstrip() or "Jam"


async def base_sha(manager: Any, engine: Any, repo: Any) -> str:
    """The default branch's head: fetched from GitHub when the repo has one
    and the daemon is signed in, else the clone's own branch."""
    if repo.github and engine is not None and getattr(engine, "github", None):
        from switchboard.workflow import gitops

        try:
            with worktrees.guard_scope():
                worktrees.hold(
                    repo,
                    await worktrees.guard_git_config(
                        manager.core, repo, manager.config
                    ),
                )
                auth = await engine.remote_auth()
                fetched = await asyncio.to_thread(
                    gitops.fetch_target, auth, repo, repo.github, repo.default_branch
                )
            return str(fetched.target_sha)
        except Exception:
            log.exception("fetching %s for a jam failed; using the clone", repo.alias)
    out = await asyncio.to_thread(
        worktrees._run_git,
        repo.path,
        ["rev-parse", "--verify", f"refs/heads/{repo.default_branch}^{{commit}}"],
    )
    return out.strip()


async def create(
    manager: Any, *, repo: str, title: str | None, engine: Any = None
) -> Jam:
    """A new jam and its task; no run until the first message. ValueError:
    an unknown repo, the persona missing."""
    core: Core = manager.core
    try:
        repo_cfg = manager.config.repo(repo)
    except KeyError:
        raise ValueError(f"unknown repo {repo!r}") from None
    sha = await base_sha(manager, engine, repo_cfg)
    pid = _persona_id(core)
    name = _title(title) if title and title.strip() else "New jam"
    task_id = new_id("t")
    with core.tx():
        core._insert_task(
            task_id, name, repo_cfg.alias, body="", linear_id=None, runtime=RUNTIME,
            queued=False, mode="plan", persona_id=pid, workflow="manual",
            origin=ORIGIN,
        )  # fmt: skip
        jam = store.insert_jam_tx(
            core, jam_id=None, task_id=task_id, repo=repo_cfg.alias, title=name,
            base_sha=sha,
        )  # fmt: skip
        if not (title and title.strip()):
            core._event("task", task_id, "jam.untitled")
    return jam


def current_run(core: Core, jam: Jam) -> Run | None:
    runs = core.list_runs(task_id=jam.task_id)
    return runs[0] if runs else None


def check_open(manager: Any, jam: Jam) -> None:
    """ValueError: archived, or its repo is gone from the config."""
    if jam.archived_at is not None:
        raise ValueError(ARCHIVED)
    try:
        manager.config.repo(jam.repo)
    except KeyError:
        raise ValueError(REPO_GONE.format(alias=jam.repo)) from None


def _untitled(core: Core, jam: Jam) -> bool:
    """Created without a title and not titled from a first message yet."""
    kinds = [e["kind"] for e in core.events_for("task", jam.task_id)]
    return "jam.untitled" in kinds and "jam.titled" not in kinds


async def send(manager: Any, jam_id: str, text: str, *, kind: str = "operator") -> None:
    """Store the message, then hand it to a live run or start one (see the
    module docstring). ValueError: archived, repo gone, empty, too long."""
    core: Core = manager.core
    jam = store.get(core, jam_id)  # NotFound
    check_open(manager, jam)
    text = text.strip()
    if not text:
        raise ValueError("the message is empty")
    if len(text) > TEXT_MAX:
        raise ValueError(f"the message is over {TEXT_MAX} characters; shorten it")
    # 047 Task 4: the turn that ends next is the draft's (distil.py, D11)
    from switchboard.jams import distil

    if kind == "operator" and distil.busy(core, jam):
        raise ValueError(distil.BUSY)
    # end 047 Task 4
    with core.tx():
        message = store.add_message_tx(core, jam.jam_id, kind, text)  # type: ignore[arg-type]
        store.touch_tx(core, jam.jam_id)
        if kind == "operator" and _untitled(core, jam):
            name = _title(text)
            core.conn.execute(
                "UPDATE jams SET title = ? WHERE jam_id = ?", (name, jam.jam_id)
            )
            core.conn.execute(
                "UPDATE tasks SET title = ? WHERE id = ?", (name, jam.task_id)
            )
            core._event("task", jam.task_id, "jam.titled", title=name)
    await deliver(manager, jam.jam_id, message.id, kind=kind)


async def deliver(manager: Any, jam_id: str, message_id: str, *, kind: str) -> None:
    """Send a stored message to the jam's live run, or start a run whose
    first prompt carries it."""
    from switchboard.core.runs import RunClosed, WorkspaceBusy

    core: Core = manager.core
    jam = store.get(core, jam_id)
    run = current_run(core, jam)
    task = core.get_task(jam.task_id)
    if task.status == "queued":
        return  # the queued start's first prompt carries it
    if run is not None and run.status in LIVE:
        if not manager.runtimes[run.runtime].has_session(run.id):
            return  # opening: its first prompt was built; the next turn carries it
        text = store.get_message(core, message_id).text
        try:
            await manager.send(
                run.id,
                text,
                "queue",
                source="operator" if kind == "operator" else "core",
            )
        except RunClosed:
            pass  # it closed meanwhile: start a new run below
        else:
            with core.tx():
                store.deliver_tx(core, [message_id], run.id)
            return
    try:
        await manager.start_task(jam.task_id, runtime=RUNTIME)
    except WorkspaceBusy:
        return  # a start is in progress; its first prompt carries it


async def archive(manager: Any, jam_id: str) -> Jam:
    """Stop the run and release the checkout; the jam moves to Archived,
    read-only until `unarchive` (operator 2026-11-03). The task stays open:
    nothing stored is lost, and the stored session resumes after unarchive."""
    core: Core = manager.core
    jam = store.get(core, jam_id)
    run = current_run(core, jam)
    if run is not None and run.status not in ("done", "stopped"):
        await manager.stop(run.id, by="operator")  # 050 Task 1: Archive
    await release_checkout(manager, jam)
    with core.tx():
        store.archive_tx(core, jam.jam_id)
    return store.get(core, jam.jam_id)


async def unarchive(manager: Any, jam_id: str) -> Jam:
    core: Core = manager.core
    jam = store.get(core, jam_id)
    with core.tx():
        store.unarchive_tx(core, jam.jam_id)
        store.touch_tx(core, jam.jam_id)
    return store.get(core, jam.jam_id)


# 047 Task 7
BUSY_TURN = "the agent is answering; refresh when it is idle"


async def refresh(manager: Any, jam_id: str, *, engine: Any = None) -> Jam:
    """Move the jam to the default branch's latest commit (plan D7): refused
    while a turn runs or a draft is being written; else the idle run stops,
    the checkout goes, and the next message's run (resuming the session) is
    told where the checkout is now."""
    from switchboard.jams import distil

    core: Core = manager.core
    jam = store.get(core, jam_id)
    check_open(manager, jam)
    run = current_run(core, jam)
    if run is not None and run.status in ("starting", "running", "waiting"):
        raise ValueError(BUSY_TURN)
    if distil.busy(core, jam):
        raise ValueError(distil.BUSY)
    sha = await base_sha(manager, engine, manager.config.repo(jam.repo))
    if sha == jam.base_sha:
        return jam
    if run is not None and run.status == "idle":
        await manager.stop(run.id, by="operator")  # 050 Task 1: Refresh
    await release_checkout(manager, jam)
    with core.tx():
        store.set_base_tx(core, jam.jam_id, sha)
        store.touch_tx(core, jam.jam_id)
        core._event("task", jam.task_id, "jam.refreshed", base_sha=sha)
    return store.get(core, jam.jam_id)


# end 047 Task 7


async def release_checkout(manager: Any, jam: Jam) -> None:
    """Remove the jam's checkout (the next run makes it again)."""
    task = manager.core.get_task(jam.task_id)
    if not task.worktree:
        return
    repo = manager.config.repo(jam.repo)
    await asyncio.to_thread(worktrees.release_worktree, repo, Path(task.worktree))


async def tick(manager: Any) -> None:
    """The daemon's tick: a jam quiet for IDLE_STOP_DAYS with an idle run is
    stopped and its checkout released (not archived). Never raises."""
    core: Core = manager.core
    cutoff = core.clock() - timedelta(days=IDLE_STOP_DAYS)
    for jam in store.list_jams(core):
        try:
            if jam.last_active_at > cutoff.isoformat(timespec="seconds"):
                continue
            run = current_run(core, jam)
            if run is None or run.status != "idle":
                continue
            await manager.stop(run.id)
            await release_checkout(manager, jam)
            core.record_task_event(jam.task_id, "jam.idle_stopped", run_id=run.id)
        except Exception:
            log.exception("the idle stop of jam %s failed", jam.jam_id)
