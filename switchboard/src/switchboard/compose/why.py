"""068: why a composed task is waiting (spec 2026-11-10-068 D1, D3).

`classify` derives one reason per open composed task from rows that already
exist; nothing is stored. First match wins:

1. `needs_you` ("⚠ Needs your call"): a question of the task is pending (a
   workflow question or a CI push question), or its workflow is paused.
2. working (None): a build agent is queued, running or waiting, or Core's
   plan graph runs.
3. `loop` ("⚠ Loop"): LOOP_TURNS counted turns since the last progress (a
   push of the task's branch, a new agent, an answered question, the task's
   start).
4. `waits` ("⏳ Waits: <who>"), only others can move it: a review agent at
   work (`reviewer`), an armed timer wait (`CI`), or a PR with nothing of
   Switchboard's at work (`a person`).
5. None otherwise (the end-of-turn idle question covers an idle task).

`quiet_builders` (D3) lists the build agents whose transcript stopped
growing: their run is `running`, waits for no limit reset, and its
`last_activity_at` (the newest message or tool row) is older than
QUIET_MINUTES.

Evidence is Core's words (ids, kinds, times, counts), never agent text.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from switchboard.compose import records
from switchboard.core.service import Core, NotFound

LOOP_TURNS = 3
QUIET_MINUTES = 45
BUSY_STATES = ("queued", "running", "waiting")  # caps.BUSY_STATES
PUSHED_EVENT = "task.branch_pushed"  # orchestrator.push_branch.PUSHED_EVENT
TURN_EVENT = "compose.turn"  # caps.TURN_EVENT
TIMER_UNTIL = "timeout"  # wakes.TIMER_UNTIL
NEEDS_YOU = "⚠ Needs your call"
LOOP = "⚠ Loop"
WAITS = "⏳ Waits: {who}"
WHO = ("reviewer", "CI", "a person")
Kind = Literal["waits", "needs_you", "loop"]
_ASKED = {
    "plan": "plan approval",
    "ask": "a question from the orchestrator",
    "cap": "the turn cap question",
    "idle": "the nothing-running question",
    "budget": "the budget cap question",
    "wakes": "the waking-often question",
}


@dataclass(frozen=True)
class Why:
    kind: Kind
    who: str | None  # one of WHO for `waits`; else None
    label: str
    evidence: tuple[str, ...]


def _since_progress(core: Core, c: records.ComposedTask) -> tuple[str, str]:
    """(when, what) of the task's last progress."""
    marks = [(core.get_task(c.task_id).created_at, "the task started")]
    row = core.conn.execute(
        "SELECT at FROM events WHERE subject_type = 'task' AND subject_id = ?"
        " AND kind = ? ORDER BY id DESC LIMIT 1",
        (c.task_id, PUSHED_EVENT),
    ).fetchone()
    if row is not None:
        marks.append((row["at"], "a push of its branch"))
    if agents := records.agents(core, c.task_id):
        newest = max(agents, key=lambda a: a.created_at)
        marks.append((newest.created_at, f"agent {newest.agent_id} started"))
    if c.workflow_id is not None:
        row = core.conn.execute(
            "SELECT MAX(answered_at) AS at FROM workflow_questions"
            " WHERE workflow_id = ? AND answered_at IS NOT NULL",
            (c.workflow_id,),
        ).fetchone()
        if row is not None and row["at"]:
            marks.append((row["at"], "an answered question"))
    return max(marks)


def turns_since_progress(core: Core, c: records.ComposedTask) -> tuple[int, str, str]:
    """The task's counted turns after its last progress, and that progress
    (when, what)."""
    at, what = _since_progress(core, c)
    row = core.conn.execute(
        "SELECT COUNT(*) FROM events WHERE subject_type = 'task' AND subject_id = ?"
        " AND kind = ? AND at > ?",
        (c.task_id, TURN_EVENT, at),
    ).fetchone()
    return int(row[0]), at, what


def _needs_you(core: Core, c: records.ComposedTask) -> Why | None:
    from switchboard.orchestrator import push_ci
    from switchboard.workflow import control
    from switchboard.workflow import records as wrecords

    assert c.workflow_id is not None
    q = wrecords.pending_question(core, c.workflow_id)
    if q is not None:
        compose = q.body.get("compose") if isinstance(q.body, dict) else None
        what = _ASKED.get(str(compose), f"a {q.kind} question")
        line = f"{what} ({q.id}) waits for your answer since {q.created_at}"
        return Why("needs_you", None, NEEDS_YOU, (line,))
    for ask in push_ci.pending(core):
        if ask.task_id == c.task_id:
            line = (
                f"a push of agent or CI files to {ask.target} ({ask.id}) waits"
                " for Allow or Deny"
            )
            return Why("needs_you", None, NEEDS_YOU, (line,))
    if control.is_paused(core, c.workflow_id):
        line = "the task is paused: resume it, or name it in a message"
        return Why("needs_you", None, NEEDS_YOU, (line,))
    return None


def _waits(who: str, *lines: str) -> Why:
    return Why("waits", who, WAITS.format(who=who), tuple(lines))


def classify(core: Core, task_id: str) -> Why | None:
    """The task's one waiting reason, or None (working, idle, closed, not a
    composed task). Reads only."""
    from switchboard.compose import plan_graph, publish

    try:
        c = records.get(core, task_id)
    except NotFound:
        return None
    if c.finished_outcome or c.workflow_id is None:
        return None
    if core.get_task(task_id).status in publish.CLOSED:
        return None
    if (why := _needs_you(core, c)) is not None:
        return why
    live = records.agents(core, task_id, live_only=True)
    busy = [a for a in live if a.state in BUSY_STATES]
    if any(a.capability == "build" for a in busy) or plan_graph.active(core, task_id):
        return None
    turns, at, what = turns_since_progress(core, c)
    if turns >= LOOP_TURNS:
        line = f"{turns} orchestrator turns since the last progress ({what}, {at})"
        return Why("loop", None, LOOP, (line,))
    reviewers = [a for a in busy if a.capability == "review"]
    if reviewers:
        return _waits(
            "reviewer",
            *(
                f"review agent {a.agent_id} ({a.runtime}) is {a.state},"
                f" started {a.created_at}"
                for a in reviewers
            ),
        )
    wait = records.armed_wait(core, task_id)
    if wait is not None and wait.until == TIMER_UNTIL:
        return _waits(
            "CI", f"a timer wait armed by {wait.armed_by} runs until {wait.deadline}"
        )
    if c.pr_url and not busy:
        return _waits("a person", f"PR {c.pr_url} is open; no agent is at work")
    return None


# --- D3: quiet builders --------------------------------------------------------


@dataclass(frozen=True)
class Quiet:
    agent_id: str
    task_id: str
    run_id: str
    since: str  # the run's last_activity_at


def quiet_builders(core: Core, now: datetime) -> list[Quiet]:
    """Every live build agent of an open composed task whose run is
    `running`, waits for no limit reset, and has not grown its transcript
    for QUIET_MINUTES."""
    from switchboard.core import run_recovery

    edge = now - timedelta(minutes=QUIET_MINUTES)
    out = []
    for c in records.open_composed(core):
        for a in records.agents(core, c.task_id, live_only=True):
            if a.capability != "build" or a.run_id is None:
                continue
            run = core.get_run(a.run_id)
            if run.status != "running":
                continue
            if datetime.fromisoformat(run.last_activity_at) > edge:
                continue
            if run_recovery.open_wait(core, run.id) is not None:
                continue
            out.append(Quiet(a.agent_id, c.task_id, run.id, run.last_activity_at))
    return out
