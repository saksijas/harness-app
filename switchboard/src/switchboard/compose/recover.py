"""Composed tasks after a restart (031 Task 9; B-R18, F16, Review Focus 5).

At daemon start, after RunManager.recover has re-attached the agents' runs
(and `control.hold_on_restart` held a paused task's), and before
Orchestrator.recover replays the operator's messages, `recover` goes
through each open composed task once, in this order:
1. its agents meet their runs: a queued, running or idle agent whose run
   ended or is gone (or, with no run, whose child task closed) while the
   daemon was down is ended with a Core line (`agents._end`, which may meet
   the task's wait); a running agent whose run is idle is idle, unless the
   task is paused (the pause held that run). A `waiting` agent is
   run_recovery's. Nothing is spawned, messaged or stopped through the
   orchestrator;
2. paused: nothing more (its wait stays armed; the waker holds a later
   wake, B-R29);
3. an armed wait past its deadline fires as `timeout`
   (`ComposeWaker._timeout`), one whose condition holds fires as `met`
   (`check`); any other stays as it is, its deadline kept: no new row, no
   wake;
4. nothing armed: nothing while a question of the task is open or a wake of
   it is already on its way (`ComposeWaker.pending`: RunManager.recover's
   `compose.agent_failed`, a wait fired above); else exactly one
   `compose.resume` wake.

Each task's outcome is the task event `compose.recovered` (`action`,
`stopped_agents`), never an attention item: nothing reaches the operator.
A wake the old daemon held in memory is not replayed (Orchestrator.recover
replays user messages only); its wait had fired, so step 4 gives the task
its one resume wake. Turns need nothing: they are in the DB, counted once
per wake id.
"""

import logging
from datetime import datetime
from typing import Any

from switchboard.compose import agents as compose_agents
from switchboard.compose import caps, notebook, publish, records
from switchboard.compose.records import Agent
from switchboard.core.models import Run
from switchboard.core.service import Core, NotFound
from switchboard.workflow import control

log = logging.getLogger(__name__)

RESUME_KIND = "compose.resume"
RESUME_LINE = "Daemon restarted. Resume task {id} from its notebook."
RECOVERED_EVENT = "compose.recovered"  # on the task: action, stopped_agents
GONE_WHY = "its run ended while the daemon was down"
RECONCILED = ("queued", "running", "idle")  # `waiting`: run_recovery's wait
RUN_ENDED = ("done", "stopped", "failed")


async def recover(core: Core, waker: Any, now: datetime) -> list[str]:
    """Steps 1 to 4 above for every open composed task; the ids of the
    tasks given a `compose.resume` wake. A task that fails is logged and
    left as it is. Never raises."""
    resumed = []
    try:
        tasks = records.open_composed(core)
    except Exception:
        log.exception("the open composed tasks were not read at restart")
        return []
    for c in tasks:
        # 031 Task 14: a draft waits for its Start; nothing of it runs
        if core.get_task(c.task_id).status == "draft":
            continue
        # end 031 Task 14
        try:
            stopped = await _reconcile(core, waker, c)
            c = records.get(core, c.task_id)
            if c.finished_outcome or core.get_task(c.task_id).status in publish.CLOSED:
                continue  # its finish completed meanwhile: nothing to resume
            action = _wake(core, waker, c, now)
            core.record_task_event(
                c.task_id, RECOVERED_EVENT, action=action, stopped_agents=stopped
            )
        except Exception:
            log.exception("composed task %s was not recovered", c.task_id)
            continue
        if action == "resume":
            resumed.append(c.task_id)
    return resumed


def _paused(core: Core, c: records.ComposedTask) -> bool:
    return c.workflow_id is not None and control.is_paused(core, c.workflow_id)


def _run(core: Core, agent: Agent) -> Run | None:
    if agent.run_id is None:
        return None
    try:
        return core.get_run(agent.run_id)
    except NotFound:
        return None


def _gone(core: Core, agent: Agent, run: Run | None) -> bool:
    """The agent's run ended (or is gone); with no run, its child closed."""
    if agent.run_id is None:
        return core.get_task(agent.agent_id).status in publish.CLOSED
    # 030: a run stopped for a context hand-off whose next run has not
    # started yet (queued for capacity) is not gone while the child is open
    if run is not None and run.status == "stopped" and _handed_off(core, agent, run):
        return core.get_task(agent.agent_id).status in publish.CLOSED
    # end 030
    return run is None or run.status in RUN_ENDED


# 030
def _handed_off(core: Core, agent: Agent, run: Run) -> bool:
    """The agent's latest `context.handoff` is from `run`."""
    events = [
        e for e in core.events_for("task", agent.agent_id)
        if e["kind"] == "context.handoff"
    ]  # fmt: skip
    return bool(events) and events[-1].get("run_id") == run.id


# end 030


async def _reconcile(core: Core, waker: Any, c: records.ComposedTask) -> list[str]:
    """Step 1: the agents it ended."""
    paused = _paused(core, c)
    stopped = []
    for agent in records.agents(core, c.task_id, live_only=True):
        if agent.state not in RECONCILED:
            continue
        run = _run(core, agent)
        if _gone(core, agent, run):
            await _end(core, waker, agent)
            stopped.append(agent.agent_id)
        elif run is not None and run.status == "idle" and agent.state == "running":
            if not paused:
                with core.tx():
                    records.set_agent_state_tx(core, agent.agent_id, "idle")
    return stopped


async def _end(core: Core, waker: Any, agent: Agent) -> None:
    """The agent ends as `stop_agent` would end it, with GONE_WHY; with no
    engine, its row and Core line only."""
    engine = getattr(waker, "engine", None)
    if engine is not None:
        await compose_agents._end(engine.manager, core, engine.config, agent, GONE_WHY)
        return
    with core.tx():
        records.set_agent_state_tx(core, agent.agent_id, "stopped")
        notebook.core_line_tx(core, agent.task_id, f"Agent {agent.agent_id} {GONE_WHY}")
    waker.agent_state_changed(agent.task_id, agent.agent_id)


def _wake(core: Core, waker: Any, c: records.ComposedTask, now: datetime) -> str:
    """Steps 2 to 4: the action taken."""
    if _paused(core, c):
        return "paused"
    wait = records.armed_wait(core, c.task_id)
    if wait is not None:
        if datetime.fromisoformat(wait.deadline) <= now:
            waker._timeout(wait)
            return "wait_timeout"
        return "wait_met" if waker.check(c.task_id) else "kept_wait"
    if caps.question_open(core, c):
        return "asked"
    if waker.pending(c.task_id):
        return "woken"
    waker.wake((c.task_id,), RESUME_KIND, RESUME_LINE.format(id=c.task_id))
    return "resume"
