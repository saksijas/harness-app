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

076b (spec 2026-11-11-076b): with the repo's `review.per_plan_task` on, a
pushed task is `reviewing` until a composed review agent Core spawned at its
pushed head passes it (`review_gate.refusal`, counting only that task's own
reviewers); only then is its PR opened. The reviewer's idle
(`on_review_idle`) re-runs `_built`'s second half at the head it pushed
(`_at_head`): an approve opens the PR; a `changes` sends the findings to
the task's own builder, whose next push is reviewed again; past
`review.github_rounds` the task is parked (`failed`) and the operator asked
once. The tick re-checks `reviewing` tasks (recovery).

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
REVIEWING = "compose.plan_task_reviewing"  # 076b: a reviewer spawned at a head
REVIEW_CHANGES = "compose.plan_task_review_changes"  # 076b: findings sent
REVIEW_SPAWNS = 2  # 076b: reviewers at one head that ended with no verdict
REVIEW_NUDGED = "compose.plan_task_review_nudged"  # 076b fix: one per reviewer
NUDGE = "Give your verdict with the verdict tool."
SILENT = "parked: reviewer gave no verdict"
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
# 076b: the first line is plan_graph.REVIEW_MARK (who this review is for)
REVIEW_HEADER = (
    "{mark} Core started this review agent at the pushed head {sha} of plan "
    "task {key} ({title}) on branch {target}, before Core opens the task's "
    "PR. Review only this task's own change: `git diff {base}..{sha}`. End "
    "with your verdict: an approve lets Core open the PR; changes go to the "
    "task's builder, and its next push is reviewed again. The task's brief "
    "follows."
)
BUILDER_NOTE = (
    "[Core] Review round {n} of plan task {key} at {sha7}: {reviewer} asked "
    "for changes before Core opens the task's PR (076b). Fix each finding and "
    "commit, then end your turn: Core pushes your branch and reviews the new "
    "head. The review:\n\n{review}"
)
PARK_OPTIONS = [
    "Fix it myself, then open the PR",
    "Open the PR with the findings open",
    "Stop the task",
]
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
    if r.state in ("building", "reviewing", "built", "approved"):  # 076b
        _spawn_bg(b, _built(core, b, r.task_id, r.key))


# 076b: a review per plan task before its PR
def on_review_idle(core: Core, agent: records.Agent) -> None:
    """A plan task's reviewer ended a turn: Core acts on its verdict at the
    pushed head (an approve opens the PR, a `changes` goes to the builder)."""
    b = _bound(core)
    if b is None or agent.capability != "review":
        return
    r = plan_graph.of_reviewer(core, agent.agent_id)
    if r is not None and r.state == "reviewing":
        _spawn_bg(b, _review_landed(core, b, r.task_id, r.key))


async def _review_landed(core: Core, b: _Binding, task_id: str, key: str) -> None:
    try:
        async with _lock(b, task_id):
            await _at_head(core, b, task_id, key)
        await pump(core, task_id)
    except Exception:
        log.exception("the review of plan task %s of %s was not acted on", key, task_id)


async def _at_head(core: Core, b: _Binding, task_id: str, key: str) -> None:
    """The second half of `_built` at the head already pushed (a re-push of
    an unmoved head is refused, "nothing to push"): a passed review opens
    the PR, else `_reviewed` acts. Under the lock."""
    r = plan_graph.row(core, task_id, key)
    if r.state != "reviewing" or not r.head_sha or not _open(core, task_id):
        return
    target, sha = f"sb/{task_id}-{key}", str(r.head_sha)
    if not _per_plan_task(core, b, task_id) or await _reviewed(core, b, r, target, sha):
        await _open_pr(core, b, r, target, sha)


def _per_plan_task(core: Core, b: _Binding, task_id: str) -> bool:
    from switchboard.compose import review_gate

    try:
        return review_gate.per_plan_task(_repo(b, core, task_id))
    except Exception:
        return False


async def _reviewed(
    core: Core, b: _Binding, r: plan_graph.Row, target: str, sha: str
) -> bool:
    """True when a review of the task's own passed `sha` (its PR may
    open); else the task is `reviewing` at `sha` and Core acts: findings to
    the builder, a reviewer spawned, or it waits for one. Under the lock."""
    from switchboard.compose import review_gate

    mine = set(plan_graph.reviewers(core, r.task_id, r.key))
    if review_gate.refusal(core, r.task_id, target, sha, agents=mine) is None:
        return True
    if r.state != "reviewing" or r.head_sha != sha:
        with core.tx():
            r = plan_graph.set_tx(
                core, r.task_id, r.key, state="reviewing", head_sha=sha
            )
    bad = [
        (a, ev) for a, ev in review_gate.at_head(core, r.task_id, sha, mine)
        if not ev.get("passes")
    ]  # fmt: skip
    if bad:
        await _not_passed(core, b, r, sha, *bad[-1])
        return False
    at = [
        a for a in records.agents(core, r.task_id)
        if a.agent_id in mine and a.checkout_ref == sha
    ]  # fmt: skip
    if any(a.state in IN_TURN for a in at):
        return False  # its verdict is coming
    # 076b fix: an idle reviewer here has no verdict at this head: one
    # nudge; its next idle with still none spends it
    for a in [a for a in at if a.state == "idle"]:
        if not await _silent_spent(core, b, r, a):
            return False
    # every reviewer at this head has now ended with no verdict
    ended = [a for a in records.agents(core, r.task_id)
             if a.agent_id in mine and a.checkout_ref == sha]  # fmt: skip
    if len(ended) >= REVIEW_SPAWNS:
        await _park(
            core, b, r, SILENT,
            asked=f"{len(ended)} review agents at {sha[:12]} gave no verdict",
        )  # fmt: skip
        return False
    await _spawn_reviewer(core, b, r, target, sha)
    return False


IN_TURN = ("queued", "running", "waiting")


def _idles(core: Core, agent_id: str) -> int:
    """How many turns of the agent's runs have ended (`run.status` idle)."""
    got = core.conn.execute(
        "SELECT COUNT(*) AS n FROM events e JOIN runs r ON r.id = e.subject_id"
        " WHERE e.subject_type = 'run' AND e.kind = 'run.status'"
        " AND json_extract(e.data_json, '$.status') = 'idle' AND r.task_id = ?",
        (agent_id,),
    ).fetchone()
    return int(got["n"])


async def _silent_spent(
    core: Core, b: _Binding, r: plan_graph.Row, a: records.Agent
) -> bool:
    """An idle reviewer with no verdict at the head: the first time it gets
    ONE nudge (False: wait for it); once a later turn ended with still no
    verdict, it is stopped (True: spent, counted toward REVIEW_SPAWNS).
    Restart-safe: the nudge records the turns ended so far."""
    from switchboard.compose import agents as compose_agents

    nudged = [
        e for e in core.events_for("task", r.task_id)
        if e["kind"] == REVIEW_NUDGED and e.get("agent_id") == a.agent_id
    ]  # fmt: skip
    if not nudged:
        idles = _idles(core, a.agent_id)
        with core.tx():
            core._event(
                "task", r.task_id, REVIEW_NUDGED, key=r.key, agent_id=a.agent_id,
                head=a.checkout_ref, idles=idles,
            )  # fmt: skip
            notebook.core_line_tx(
                core, r.task_id,
                f"Plan task {r.key}: {a.agent_id} ended its turn with no verdict;"
                " nudged to give its verdict",
            )  # fmt: skip
        try:
            await compose_agents.message(b.manager, core, a.agent_id, NUDGE)
            return False
        except Exception as exc:
            log.warning("the reviewer %s was not nudged: %s", a.agent_id, exc)
    elif _idles(core, a.agent_id) <= int(nudged[-1].get("idles") or 0):
        return False  # the nudge's turn has not ended yet
    await compose_agents._end(
        b.manager, core, b.config, a,
        f"(review) gave no verdict for plan task {r.key} after Core's nudge:"
        " replaced",
    )  # fmt: skip
    return True


async def _spawn_reviewer(
    core: Core, b: _Binding, r: plan_graph.Row, target: str, sha: str
) -> None:
    """A composed review agent at `sha`, as review_quorum and review_fallback
    spawn one (`capability="review"`)."""
    from switchboard.compose import agents as compose_agents

    head = REVIEW_HEADER.format(
        mark=plan_graph.review_mark(r.task_id, r.key), sha=sha, key=r.key,
        title=r.title, target=target, base=(r.base_sha or r.plan_commit)[:12],
    )  # fmt: skip
    try:
        agent = await compose_agents.spawn(
            b.manager, core, b.config, r.task_id, brief=f"{head}\n\n{r.brief}",
            runtime=RUNTIME, capability="review", account=None, checkout_ref=sha,
        )  # fmt: skip
    except Exception as exc:
        await _fail(core, b, r.task_id, r.key, f"its reviewer could not start: {exc}")
        return
    with core.tx():
        core._event(
            "task", r.task_id, REVIEWING, key=r.key, agent_id=agent.agent_id,
            head=sha,
        )  # fmt: skip
        notebook.core_line_tx(
            core, r.task_id,
            f"Plan task {r.key} is pushed at {sha[:12]}: {agent.agent_id} reviews"
            f" it before Core opens its PR (repos.yaml review.per_plan_task)",
        )  # fmt: skip


REVIEW_TEXT_MAX = 6000


def _review_text(core: Core, task_id: str, agent_id: str) -> str:
    """The reviewer's notebook summaries, oldest first: its verdict's (the
    text and its findings) and its turn's (a reviewer reviews one head)."""
    got = core.conn.execute(
        "SELECT text FROM notebook_entries WHERE task_id = ? AND agent_id = ?"
        " AND kind = 'summary' ORDER BY seq",
        (task_id, agent_id),
    )
    texts = list(dict.fromkeys(str(r["text"]) for r in got))
    out = "\n\n".join(texts) or "(no summary recorded)"
    return out[-REVIEW_TEXT_MAX:]


async def _not_passed(
    core: Core, b: _Binding, r: plan_graph.Row, sha: str, reviewer: str,
    ev: dict[str, Any],
) -> None:  # fmt: skip
    """A verdict at `sha` that does not pass: once per head, a `changes`
    goes to the task's builder; past the round cap, or any other kind (an
    escalate, a flagged approve), the task is parked and the operator
    asked once."""
    from switchboard.review_gh import flow as review_flow

    sent = [
        e for e in core.events_for("task", r.task_id)
        if e["kind"] == REVIEW_CHANGES and e.get("key") == r.key
    ]  # fmt: skip
    if any(e.get("head") == sha for e in sent):
        return  # already sent for this head: the builder's next push moves on
    n = len(sent) + 1
    cap = review_flow.cap(core, b.config)
    kind = str(ev.get("kind") or "verdict")
    park = kind != "changes" or n > cap
    with core.tx():
        core._event(
            "task", r.task_id, REVIEW_CHANGES, key=r.key, head=sha, round=n,
            reviewer=reviewer, verdict=kind, parked=park,
        )  # fmt: skip
    if park:
        if kind == "changes":
            why = (
                f"parked: review rounds used up ({n - 1} of {cap}), changes at"
                f" {sha[:12]}"
            )
        else:
            why = f"parked: {reviewer}'s {kind} at {sha[:12]} does not pass its review"
        await _park(core, b, r, why, asked=f"the builder had its {cap} review round(s)")
        return
    note = BUILDER_NOTE.format(
        n=n, key=r.key, sha7=sha[:7], reviewer=reviewer,
        review=_review_text(core, r.task_id, reviewer),
    )  # fmt: skip
    from switchboard.compose import agents as compose_agents

    try:
        await compose_agents.message(b.manager, core, str(r.agent_id), note)
    except Exception as exc:
        await _fail(
            core, b, r.task_id, r.key,
            f"its builder could not be sent the review's findings: {exc}",
        )  # fmt: skip
        return
    with core.tx():
        notebook.core_line_tx(
            core, r.task_id,
            f"Plan task {r.key}: {reviewer} asked for changes at {sha[:12]}"
            f" (round {n} of {cap}); its builder {r.agent_id} has the findings",
        )  # fmt: skip


async def _park(
    core: Core, b: _Binding, r: plan_graph.Row, why: str, *, asked: str
) -> None:
    """The task stops (`failed` with `why`, no wake) and the operator is
    asked once, as 055's round cap asks (review_gh.flow._ask_operator)."""
    from switchboard.compose import questions

    with core.tx():
        plan_graph.set_tx(core, r.task_id, r.key, state="failed", why=why)
        core._event("task", r.task_id, FAILED, key=r.key, why=why)
        notebook.core_line_tx(
            core, r.task_id, f"Plan task {r.key} is {why}; the operator is asked"
        )
    title = core.get_task(r.task_id).title
    question = (
        f"Plan task {r.key} of {title} is parked before its PR: {why}. Its"
        " review is in the task's notebook. What now?"
    )
    try:
        with core.tx():
            questions.raise_ask_tx(
                core, r.task_id, question=question, options=list(PARK_OPTIONS),
                why=asked,
                recommendation="Read the review in the notebook and decide",
            )  # fmt: skip
    except ValueError as exc:
        with core.tx():
            notebook.core_line_tx(
                core, r.task_id, f"Plan task {r.key} is {why}; not asked ({exc})"
            )


# end 076b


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
            moving = ("building", "reviewing", "built", "approved")  # 076b
            if r.state not in moving or not _open(core, task_id):
                return
            target = f"sb/{task_id}-{key}"
            try:
                r = await _restack_if_due(core, b, r)
                got = await publish.push_composed(
                    core, b.config, b.gh_runner, _wake(core), task_id,
                    agent_id=str(r.agent_id), target_branch=target,
                )  # fmt: skip
            except (Refused, restack_onto.Conflict, ValueError) as exc:
                # 076b: the builder's turn left the reviewed head unmoved
                if r.state == "reviewing" and str(exc).startswith("nothing to push"):
                    await _at_head(core, b, task_id, key)
                    return
                if r.state in ("building", "reviewing"):  # 076b
                    await _fail(core, b, task_id, key, f"not pushed: {exc}")
                return
            if got.get("status") == "asked":
                await _fail(
                    core, b, task_id, key,
                    f"its push asks the operator first: {got.get('message', '')}",
                )  # fmt: skip
                return
            sha = str(got.get("sha") or "")
            if r.state not in ("building", "reviewing"):  # a later turn: PR moves on
                with core.tx():
                    plan_graph.set_tx(core, task_id, key, head_sha=sha)
                return
            # 076b: a review of the task's own passed this head first
            if _per_plan_task(core, b, task_id) and not await _reviewed(
                core, b, r, target, sha
            ):
                return
            # end 076b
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
                " ('pending', 'building', 'reviewing', 'built', 'approved')"
            )
        ]
    except Exception:
        log.exception("the plan tick failed")
        return
    for task_id in ids:
        await _recheck_reviewing(core, task_id)  # 076b
        if plan_graph.active(core, task_id):
            await pump(core, task_id)


async def _recheck_reviewing(core: Core, task_id: str) -> None:
    """076b recovery: each `reviewing` task is checked again at its pushed
    head, as `built` is (no push): a passed review opens its PR, a verdict
    Core never acted on is acted on, a reviewer that ended with none is
    spawned again. Never raises."""
    b = _bound(core)
    if b is None:
        return
    for r in plan_graph.rows(core, task_id):
        if r.state != "reviewing":
            continue
        try:
            async with _lock(b, task_id):
                await _at_head(core, b, task_id, r.key)
        except Exception:
            log.exception("plan task %s of %s was not re-checked", r.key, task_id)
