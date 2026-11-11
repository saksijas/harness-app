"""013 (spec 2026-11-04-013 D3 to D7): Core runs an approved plan's tasks.

Bound per Core by app.build (`bind`, as review_gh.flow). Every entry point
never raises and does nothing when unbound, compose is off, or the task has
no plan tasks:

- `pump(task_id)`: start every ready task (plan_graph.ready) while there is
  room: `compose.max_parallel_builders` minus the task's builders at work,
  a free run slot (`max_concurrent_runs` minus active runs), a Claude
  account that can run now, and crew's gate for a builder when crew is on.
  Each start is a `build` agent (`agents.spawn`) on the approved plan commit
  (no dependency), the dependency's pushed tip, or the default-branch tip
  the dependency landed as. With no room, one notebook line says why
  (again only when the reason changes). Called on the plan's approval
  (`kick`), when a task is built, approved or merged, and on the tick.
- `on_idle(agent)`: a plan builder ended a turn: its task is built. Core
  restacks it first when its base squash-merged meanwhile
  (`restack_onto`), pushes it to `sb/<task>-<key>` and opens its PR on its
  dependency's branch (or the default branch), then watches it. A later
  idle re-pushes (the PR moves on). A refusal fails the task.
- `on_review_pass(url, items)` and `on_merged(url, pr)`: the PR watcher saw
  an APPROVED review, or the merge; dependents start. The last one wakes
  the orchestrator once (`compose.plan_done`) with the PRs for `finish`.
- `on_agent_ended(agent, why)`: a plan builder stopped or failed before it
  was built: the task fails (the agent's own failure wakes as before).

The orchestrator is woken only by a failure (`compose.plan_task_failed`)
and the end; never per start or finish (057).
"""

import asyncio
import contextlib
import json
import logging
import weakref
from dataclasses import dataclass, field
from typing import Any

from switchboard.compose import notebook, plan_graph, records
from switchboard.config import Config
from switchboard.core.service import Core, NotFound

log = logging.getLogger(__name__)

BLOCKED_KV = "plan_run.blocked."
STARTED = "compose.plan_task_started"
BUILT = "compose.plan_task_built"
RESTACKED = "compose.plan_task_restacked"
APPROVED = "compose.plan_task_approved"
MERGED = "compose.plan_task_merged"
FAILED = "compose.plan_task_failed"  # also its wake kind
DONE = "compose.plan_done"  # also its wake kind
RUNTIME = "claude"
HEADER = (
    "[Core] Plan task {key} of task {task}: {title}. Core started this "
    "builder from the approved plan (013); your branch starts on {base}. "
    "Build only this task, run its own tests and commit. End your turn with "
    "your report when the task is done: Core then pushes your branch and "
    "opens its PR. "
    # 059 agents unblock: an edit voids the operator's approval
    "Never edit the approved plan file: write findings, trace output and "
    "decisions to a sibling doc next to it (<plan-stem>-findings.md). "
    # end 059 agents unblock
    "The task's brief follows."
)
APPROVAL_LINE = (
    " Core runs the plan's {n} tasks itself (013): it starts each when its "
    "dependencies are approved (or, with plan_stack_on_built, once their PRs "
    "are open), pushes and opens each PR. Do not spawn "
    "builders for them or arm all_idle for them; you are woken only for a "
    "failure and once at the end, with the PRs to finish with."
)


@dataclass
class _Binding:
    manager: Any
    config: Config
    gh_runner: Any
    engine: Any = None
    waker: Any = None
    locks: dict[str, asyncio.Lock] = field(default_factory=dict)
    tasks: set[Any] = field(default_factory=set)


_BINDINGS: "weakref.WeakKeyDictionary[Core, _Binding]" = weakref.WeakKeyDictionary()


def bind(
    core: Core,
    manager: Any,
    config: Config,
    gh_runner: Any,
    *,
    engine: Any = None,
    waker: Any = None,
) -> None:
    _BINDINGS[core] = _Binding(manager, config, gh_runner, engine, waker)


def _bound(core: Core) -> _Binding | None:
    b = _BINDINGS.get(core)
    if b is None or not b.config.settings.compose.enabled:
        return None
    return b


def _lock(b: _Binding, task_id: str) -> asyncio.Lock:
    return b.locks.setdefault(task_id, asyncio.Lock())


def _spawn_bg(b: _Binding, coro: Any) -> None:
    task = asyncio.get_running_loop().create_task(coro)
    b.tasks.add(task)
    task.add_done_callback(b.tasks.discard)


def approval_line(core: Core, task_id: str) -> str:
    """What the approval wake's line adds when Core runs the plan ("")."""
    n = len(plan_graph.rows(core, task_id))
    return APPROVAL_LINE.format(n=n) if n else ""


def kick(core: Core, task_id: str) -> None:
    """Pump the task soon (from sync code on the loop). Never raises."""
    b = _bound(core)
    if b is None:
        return
    with contextlib.suppress(RuntimeError):  # no running loop: the tick pumps it
        _spawn_bg(b, pump(core, task_id))


# --- starting ------------------------------------------------------------------------


def _open(core: Core, task_id: str) -> bool:
    """The plan is approved and the task open, unfinished and not paused."""
    from switchboard.compose import publish
    from switchboard.workflow import control

    try:
        c = records.get(core, task_id)
    except NotFound:
        return False
    if not c.plan_approved_at or c.finished_outcome:
        return False
    if core.get_task(task_id).status in publish.CLOSED:
        return False
    return not (c.workflow_id and control.is_paused(core, c.workflow_id))


def _active_runs(core: Core) -> int:
    from switchboard.core.models import ACTIVE_RUN_STATUSES

    marks = ", ".join("?" for _ in ACTIVE_RUN_STATUSES)
    row = core.conn.execute(
        f"SELECT COUNT(*) AS n FROM runs WHERE status IN ({marks})",
        tuple(ACTIVE_RUN_STATUSES),
    ).fetchone()
    return int(row["n"])


async def room(core: Core, b: _Binding, task_id: str) -> tuple[int, str | None]:
    """How many tasks may start now, and why none when 0."""
    from switchboard.core import capacity, crew_link, host_pressure, knobs

    settings = b.config.settings
    if (low := host_pressure.holds(core)) is not None:  # 016 salvage
        return 0, low
    cap = int(knobs.value(core, settings, "compose.max_parallel_builders"))
    building = sum(1 for r in plan_graph.rows(core, task_id) if r.state == "building")
    if building >= cap:
        return 0, (
            f"{building} plan builders are at work, the most at once "
            "(compose.max_parallel_builders)"
        )
    slots = int(knobs.value(core, settings, "max_concurrent_runs"))
    free = slots - _active_runs(core)
    if free <= 0:
        return 0, f"no free run slot ({slots} runs at once, max_concurrent_runs)"
    sel = capacity.select_account(core, RUNTIME)
    if sel.alias is None:
        why = "; ".join(f"{r.alias}: {r.reason}" for r in sel.refusals[:3])
        return 0, f"no Claude account can run now ({why or 'none configured'})"
    if (link := crew_link.for_config(core, b.config)) is not None:
        refused = await link.check(crew_link.role_of("build"), sel.alias)
        if refused is not None:
            return 0, f"crew: {refused.text}"
    return min(cap - building, free), None


def _blocked(core: Core, task_id: str, why: str | None) -> None:
    """One notebook line per new reason; a start clears it."""
    key = BLOCKED_KV + task_id
    if why is None:
        if core.get_kv(key) is not None:
            core.set_kv(key, None)
        return
    if core.get_kv(key) == why:
        return
    core.set_kv(key, why)
    with core.tx():
        notebook.core_line_tx(core, task_id, f"Plan tasks wait: {why}")


def _start_point(core: Core, r: plan_graph.Row) -> tuple[str, str | None, str]:
    """(base_sha, landed_sha, words) a ready task starts on."""
    if r.base_key is None:
        return r.plan_commit, None, f"the approved plan commit {r.plan_commit[:12]}"
    dep = plan_graph.row(core, r.task_id, r.base_key)
    if dep.state == "merged" and dep.landed_sha:
        return (
            dep.landed_sha,
            dep.landed_sha,
            (f"the default branch at {dep.landed_sha[:12]} (task {dep.key} merged)"),
        )
    assert dep.head_sha, f"plan task {dep.key} has no pushed tip"
    return (
        dep.head_sha,
        None,
        f"task {dep.key}'s branch {dep.branch} at {dep.head_sha[:12]}",
    )


async def pump(core: Core, task_id: str) -> list[str]:
    """Start ready tasks while there is room (see the module docstring);
    the keys started. Never raises."""
    b = _bound(core)
    if b is None:
        return []
    started: list[str] = []
    try:
        async with _lock(b, task_id):
            while _open(core, task_id):
                ready = plan_graph.ready(
                    plan_graph.rows(core, task_id),
                    stack_on_built=_stack_on_built(core, b, task_id),  # 062
                )
                if not ready:
                    _blocked(core, task_id, None)
                    break
                n, why = await room(core, b, task_id)
                if n <= 0:
                    _blocked(core, task_id, why)
                    break
                _blocked(core, task_id, None)
                if not await _start(core, b, ready[0]):
                    continue  # failed: the next ready task, if any
                started.append(ready[0].key)
        await _maybe_done(core, b, task_id)
    except Exception:
        log.exception("the plan of composed task %s was not pumped", task_id)
    return started


async def _start(core: Core, b: _Binding, r: plan_graph.Row) -> bool:
    from switchboard.compose import agents as compose_agents

    base, landed, words = _start_point(core, r)
    with core.tx():
        plan_graph.set_tx(
            core, r.task_id, r.key, state="building", base_sha=base,
            landed_sha=landed, started_at=core.now(),
        )  # fmt: skip
    head = HEADER.format(key=r.key, task=r.task_id, title=r.title, base=words)
    try:
        agent = await compose_agents.spawn(
            b.manager, core, b.config, r.task_id, brief=f"{head}\n\n{r.brief}",
            runtime=RUNTIME, capability="build", account=None, checkout_ref=base,
        )  # fmt: skip
    except Exception as exc:
        await _fail(core, b, r.task_id, r.key, f"its builder could not start: {exc}")
        return False
    with core.tx():
        plan_graph.set_tx(core, r.task_id, r.key, agent_id=agent.agent_id)
        core._event(
            "task", r.task_id, STARTED, key=r.key, agent_id=agent.agent_id,
            base_sha=base,
        )  # fmt: skip
        notebook.core_line_tx(
            core, r.task_id,
            f"Core started plan task {r.key} ({r.title}) with {agent.agent_id} on"
            f" {words}",
        )  # fmt: skip
    return True


# --- built ---------------------------------------------------------------------------


def is_plan_agent(core: Core, agent_id: str) -> bool:
    return plan_graph.of_agent(core, agent_id) is not None


def on_idle(core: Core, agent: records.Agent) -> None:
    """A plan builder ended a turn: built (or re-pushed) in the background."""
    b = _bound(core)
    if b is None or (r := plan_graph.of_agent(core, agent.agent_id)) is None:
        return
    if r.state in ("building", "built", "approved"):
        _spawn_bg(b, _built(core, b, r.task_id, r.key))


def on_agent_ended(core: Core, agent: records.Agent, why: str) -> None:
    """A plan builder stopped before it was built: its task failed. No wake
    here (an agent failure wakes as `compose.agent_failed`)."""
    r = plan_graph.of_agent(core, agent.agent_id)
    if r is None or r.state != "building":
        return
    try:
        with core.tx():
            plan_graph.set_tx(core, r.task_id, r.key, state="failed", why=why[:300])
            core._event("task", r.task_id, FAILED, key=r.key, why=why[:300])
    except Exception:
        log.exception("plan task %s of %s was not marked failed", r.key, r.task_id)


def _wake(core: Core) -> Any:
    from switchboard.orchestrator.agent import WakeEvent

    return WakeEvent("plan_run", "013: Core runs a plan task")


def _repo(b: _Binding, core: Core, task_id: str) -> Any:
    return b.config.repo(core.get_task(task_id).repo)


# 062 stack on built
def _stack_on_built(core: Core, b: _Binding, task_id: str) -> bool:
    from switchboard.config import repo_plan_stack_on_built

    try:
        return repo_plan_stack_on_built(b.config, core.get_task(task_id).repo)
    except Exception:
        return False


# end 062


async def _restack_if_due(core: Core, b: _Binding, r: plan_graph.Row) -> plan_graph.Row:
    """Before the first push: when the base squash-merged since this task
    started, replay its own commits onto the default tip it landed as."""
    from switchboard.compose import restack_onto
    from switchboard.workflow import gitops

    if r.base_key is None or r.branch is not None:
        return r
    dep = plan_graph.row(core, r.task_id, r.base_key)
    if dep.state != "merged" or not dep.landed_sha or r.base_sha == dep.landed_sha:
        return r
    repo = _repo(b, core, r.task_id)
    old = str(r.base_sha)
    if await asyncio.to_thread(gitops.is_ancestor, repo, old, dep.landed_sha):
        return r  # a merge commit: the history is already in the default branch
    agent = records.agent(core, str(r.agent_id))
    new = await asyncio.to_thread(
        restack_onto.replay_onto, repo, str(agent.branch), old_base=old,
        new_base=dep.landed_sha,
    )  # fmt: skip
    with core.tx():
        r = plan_graph.set_tx(
            core, r.task_id, r.key, base_sha=dep.landed_sha, landed_sha=dep.landed_sha
        )
        core._event(
            "task", r.task_id, RESTACKED, key=r.key, old_base=old,
            new_base=dep.landed_sha, head=new,
        )  # fmt: skip
        notebook.core_line_tx(
            core, r.task_id,
            f"Core restacked plan task {r.key} onto {dep.landed_sha[:12]} (task"
            f" {dep.key} squash-merged): --onto, its own commits only. Its"
            f" builder's worktree still shows the old base: tell it to run"
            f" `git reset --hard` before more work",
        )  # fmt: skip
    return r


async def _built(core: Core, b: _Binding, task_id: str, key: str) -> None:
    from switchboard.compose import publish, restack_onto
    from switchboard.orchestrator.repo_tools import Refused

    try:
        async with _lock(b, task_id):
            r = plan_graph.row(core, task_id, key)
            if r.state not in ("building", "built", "approved") or not _open(
                core, task_id
            ):
                return
            target = f"sb/{task_id}-{key}"
            try:
                r = await _restack_if_due(core, b, r)
                got = await publish.push_composed(
                    core, b.config, b.gh_runner, _wake(core), task_id,
                    agent_id=str(r.agent_id), target_branch=target,
                )  # fmt: skip
            except (Refused, restack_onto.Conflict, ValueError) as exc:
                if r.state == "building":
                    await _fail(core, b, task_id, key, f"not pushed: {exc}")
                return
            if got.get("status") == "asked":
                await _fail(
                    core, b, task_id, key,
                    f"its push asks the operator first: {got.get('message', '')}",
                )  # fmt: skip
                return
            sha = str(got.get("sha") or "")
            if r.state != "building":  # a later turn: the PR moves on
                with core.tx():
                    plan_graph.set_tx(core, task_id, key, head_sha=sha)
                return
            await _open_pr(core, b, r, target, sha)
        await pump(core, task_id)
    except Exception:
        log.exception("plan task %s of %s was not published", key, task_id)


def _base_branch(core: Core, b: _Binding, r: plan_graph.Row) -> str:
    repo = _repo(b, core, r.task_id)
    if r.base_key is None or r.landed_sha:
        return str(repo.default_branch)
    dep = plan_graph.row(core, r.task_id, r.base_key)
    return str(dep.branch) if dep.state != "merged" else str(repo.default_branch)


async def _open_pr(
    core: Core, b: _Binding, r: plan_graph.Row, target: str, sha: str
) -> None:
    from switchboard.compose import publish
    from switchboard.orchestrator.repo_tools import Refused

    task = core.get_task(r.task_id)
    base = _base_branch(core, b, r)
    deps = ", ".join(r.depends_on) or "none"
    body = (
        f"Plan task {r.key} of {task.title} ({r.task_id}), built by"
        f" {r.agent_id}. Depends on: {deps}. Stacked on {base}.\n\n{r.brief}"
    )
    try:
        pr = await publish.open_pr(
            core, b.config, b.gh_runner, _wake(core), r.task_id,
            title=f"{r.title} ({task.title}, {r.key})"[:200], body=body,
            branch=target, base=base, tree=True,
        )  # fmt: skip
    except Refused as exc:
        await _fail(core, b, r.task_id, r.key, f"pushed, but no PR: {exc}")
        return
    with core.tx():
        plan_graph.set_tx(
            core, r.task_id, r.key, state="built", branch=target, head_sha=sha,
            pr_number=pr["number"], pr_url=pr["url"], built_at=core.now(),
        )  # fmt: skip
        core._event(
            "task", r.task_id, BUILT, key=r.key, url=pr["url"], head_sha=sha,
            base=base,
        )  # fmt: skip
        notebook.core_line_tx(
            core, r.task_id, f"Plan task {r.key} is built: PR {pr['url']} on {base}"
        )
    if b.engine is not None:
        try:
            b.engine.watch_pr_of(task, pr["url"])
        except Exception:
            log.exception("the PR of plan task %s was not watched", r.key)


# --- approved and merged -----------------------------------------------------------


TRUSTED = ("OWNER", "MEMBER", "COLLABORATOR")  # who can approve a plan PR


def _approved(items: Any) -> bool:
    """An APPROVED review by the repo's owner, a member or a collaborator
    (a drive-by review on a public repo starts nothing)."""
    return any(
        getattr(i, "kind", None) == "review"
        and str(getattr(i, "review_state", "") or "").upper() == "APPROVED"
        and str(getattr(i, "association", "") or "").upper() in TRUSTED
        for i in items or ()
    )


async def on_review_pass(core: Core, url: str, items: Any) -> None:
    """A PR watch pass: an APPROVED review approves its plan task. Never
    raises."""
    try:
        r = plan_graph.of_pr(core, url)
        if r is None or r.state != "built" or not _approved(items):
            return
        with core.tx():
            plan_graph.set_tx(core, r.task_id, r.key, state="approved",
                              approved_at=core.now())  # fmt: skip
            core._event("task", r.task_id, APPROVED, key=r.key, url=url)
            notebook.core_line_tx(
                core, r.task_id, f"Plan task {r.key}'s PR is approved: {url}"
            )
        await pump(core, r.task_id)
    except Exception:
        log.exception("the approval of %s was not recorded", url)


async def _default_tip(b: _Binding, core: Core, repo: Any) -> str | None:
    """The default branch's GitHub tip, fetched (its objects are local)."""
    from switchboard.compose import publish
    from switchboard.core import worktrees
    from switchboard.core.github import github_auth
    from switchboard.workflow import gitops

    auth = github_auth(b.config)
    if auth is None or not repo.github:
        return None
    remote = await asyncio.to_thread(
        gitops.remote_auth, auth, b.config.settings.db_path.parent
    )
    with worktrees.guard_scope():
        worktrees.hold(repo, await worktrees.guard_git_config(core, repo, b.config))
        return await asyncio.to_thread(
            publish._tip, remote, repo, str(repo.github), repo.default_branch
        )


async def on_merged(core: Core, url: str) -> None:
    """A plan task's PR merged: merged (and approved), the default tip it
    landed as recorded, and its dependents start. Never raises."""
    try:
        r = plan_graph.of_pr(core, url)
        b = _bound(core)
        if r is None or r.state in ("merged", "failed"):
            return
        landed = None
        if b is not None:
            try:
                landed = await _default_tip(b, core, _repo(b, core, r.task_id))
            except Exception:
                log.exception("the default tip after %s was not read", url)
        with core.tx():
            plan_graph.set_tx(
                core, r.task_id, r.key, state="merged", merged_at=core.now(),
                approved_at=r.approved_at or core.now(), landed_sha=landed,
            )  # fmt: skip
            core._event("task", r.task_id, MERGED, key=r.key, url=url, landed=landed)
            notebook.core_line_tx(
                core, r.task_id, f"Plan task {r.key}'s PR merged: {url}"
            )
        await pump(core, r.task_id)
    except Exception:
        log.exception("the merge of %s was not recorded", url)


def onto_hint(core: Core, url: str, target: str) -> str:
    """The exact restack command for a plan task's PR whose base merged
    after it was pushed (Core never force-pushes), or ""."""
    r = plan_graph.of_pr(core, url)
    if r is None or r.base_sha is None or r.branch is None:
        return ""
    return (
        f" To restack it by hand: git fetch origin && git rebase --onto"
        f" origin/{target} {r.base_sha[:12]} {r.branch}, then push it."
    )


# --- failure and the end -----------------------------------------------------------


async def _fail(core: Core, b: _Binding, task_id: str, key: str, why: str) -> None:
    why = " ".join(why.split())[:300]
    with core.tx():
        plan_graph.set_tx(core, task_id, key, state="failed", why=why)
        core._event("task", task_id, FAILED, key=key, why=why)
    line = (
        f"Plan task {key} failed: {why}. Its dependents wait; fix it (message"
        " or respawn its builder, push_branch and open_pr), re-plan, or finish"
    )
    if b.waker is not None:
        b.waker.invariant(task_id, FAILED, line)
    else:
        with core.tx():
            notebook.core_line_tx(core, task_id, line)


async def _maybe_done(core: Core, b: _Binding, task_id: str) -> None:
    """Every plan task approved or merged: one `compose.plan_done` wake."""
    rs = plan_graph.rows(core, task_id)
    if not rs or any(r.state not in plan_graph.DONE for r in rs):
        return
    if any(e["kind"] == DONE for e in core.events_for("task", task_id)):
        return
    urls = [p.url for p in records.pr_rows(core, task_id)]
    with core.tx():
        core._event("task", task_id, DONE, urls=urls)
    line = (
        f"Every plan task of {task_id} is approved or merged. Finish with"
        f" outcome pr and pr_urls {json.dumps(urls)} (stack order)."
    )
    if b.waker is not None:
        b.waker.invariant(task_id, DONE, line)


async def tick(core: Core) -> None:
    """The daemon's tick: pump every open composed task with a running plan.
    Never raises."""
    if _bound(core) is None:
        return
    try:
        ids = [
            row["task_id"]
            for row in core.conn.execute(
                "SELECT DISTINCT task_id FROM plan_tasks WHERE state IN"
                " ('pending', 'building', 'built', 'approved')"
            )
        ]
    except Exception:
        log.exception("the plan tick failed")
        return
    for task_id in ids:
        if plan_graph.active(core, task_id):
            await pump(core, task_id)
