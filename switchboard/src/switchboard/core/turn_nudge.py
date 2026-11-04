"""CC8: Core's response to a turn that ends asking permission (spec
2026-11-04-cc8 D2-D8).

`RunManager.turn_finished` calls `maybe_nudge` first (after 030's hand-off
check). On a match (core/turn_end.classify) for a build or plan run, Core
sends one message into the same live session and the turn goes on: the run
stays `running`, nothing goes idle, no orchestrator wake, no turn source.
Hooks stay the operator's: this is Core's own turn-end handling, never a
hook in an agent's settings."""

import logging
from typing import Any

from switchboard import attention_store
from switchboard.core import turn_end
from switchboard.runtimes import worker_tools

log = logging.getLogger(__name__)

EVENT = "run.nudged"
# tools that route a question already: a turn that used one is never nudged
ROUTED_TOOLS = frozenset({"AskUserQuestion", worker_tools.TOOL, worker_tools.TOOL_ID})


def mark_asked(manager: Any, run_id: str) -> None:
    """The run asked through a routed channel in this turn (D3)."""
    manager._turn_asked.add(run_id)


def _eligible(manager: Any, run: Any) -> bool:
    """A composed build agent's current run, or a manual build or plan run
    (D2). Never a step run, a reviewer, a read helper, a helper child or a
    jam."""
    from switchboard.compose import records as compose_records
    from switchboard.helpers import start as helper_start

    core = manager.core
    if run.step_id is not None:
        return False
    agent = compose_records.agent_for_run(core, run.id)
    if agent is not None:
        return (
            agent.capability == "build"
            and agent.run_id == run.id
            and agent.state not in compose_records.ENDED_STATES
        )
    if manager._jam_of(run.task_id) is not None:
        return False
    if helper_start.child_row(core, run.id) is not None:
        return False
    snap = manager.snapshot_of(run)
    if snap.role == "review":
        return False
    task = core.get_task(run.task_id)
    return snap.capability == "build" or task.mode == "plan"


def _compose_ask_pending(manager: Any, run: Any) -> bool:
    """The orchestrator asked the operator for this agent (`ask_operator`
    with `agent`) and the answer is still pending."""
    from switchboard.compose import records as compose_records
    from switchboard.workflow import records as wrecords

    core = manager.core
    agent = compose_records.agent_for_run(core, run.id)
    if agent is None:
        return False
    wf_id = compose_records.get(core, agent.task_id).workflow_id
    if wf_id is None:
        return False
    q = wrecords.pending_question(core, wf_id)
    return q is not None and q.body.get("agent") == agent.agent_id


def _counts(core: Any, run_id: str) -> tuple[int, bool]:
    """(nudges so far, leave this turn alone): this turn was started by a
    nudge, or someone interrupted it (the newest nudge or interrupt is newer
    than the run's newest idle)."""
    rows = core.conn.execute(
        "SELECT kind, MAX(id) AS last, COUNT(*) AS n FROM events"
        " WHERE subject_type = 'run' AND subject_id = ?"
        " AND (kind IN (?, 'run.interrupted') OR (kind = 'run.status'"
        " AND json_extract(data_json, '$.status') = 'idle'))"
        " GROUP BY kind",
        (run_id, EVENT),
    ).fetchall()
    got = {r["kind"]: (int(r["last"]), int(r["n"])) for r in rows}
    last_nudge, n = got.get(EVENT, (0, 0))
    last_stop = got.get("run.interrupted", (0, 0))[0]
    last_idle = got.get("run.status", (0, 0))[0]
    return n, max(last_nudge, last_stop) > last_idle


def away(core: Any, task_id: str) -> bool:
    """The operator is away: no dashboard stream is open (D6)."""
    return attention_store.presence_of(core).focused(task_id) is None


async def maybe_nudge(manager: Any, run_id: str, summary: str) -> bool:
    """Nudge the run (True: the turn goes on, do not idle). Never raises."""
    asked = run_id in manager._turn_asked
    manager._turn_asked.discard(run_id)
    settings = manager.config.settings.turn_end
    if not settings.nudge or asked:
        return False
    core = manager.core
    try:
        run = core.get_run(run_id)
        if run.status != "running" or run_id in manager._moving:
            return False
        crew = manager.crew
        if crew is not None and crew.stop_all_on:
            return False
        match = turn_end.classify(summary)
        if match is None or not _eligible(manager, run):
            return False
        if core.pending_question_for(run_id) is not None:
            return False
        if _compose_ask_pending(manager, run):
            return False
        n, leave = _counts(core, run_id)
        is_away = away(core, run.task_id)
        if leave or n >= turn_end.cap(settings, away=is_away):
            return False
        text = turn_end.nudge_text(match, away=is_away)
        core.record_event(
            "run", run_id, EVENT, match=match.kind, phrase=match.phrase,
            sentence=match.sentence, n=n + 1, away=is_away,
        )  # fmt: skip
    except Exception:
        log.exception("the turn-end check of run %s failed", run_id)
        return False
    await manager._deliver(run, text, "queue")
    core.record_run_message(run_id, f"[core] {text}")
    manager._transcribe(run_id, "user", text, source="core")
    return True
