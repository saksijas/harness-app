"""Wake routing for composed tasks (031 Task 7; B-R9 to B-R12, B-R16, B-R29,
F6, F11, F15, F29).

What wakes the orchestrator about a composed task, each wake a fresh
`task_event` turn whose prompt is its line and its tasks' notebooks, nothing
else (`task_prompt`: no status snapshot, no `worker_notes`):
- `compose.wait_met`: the task's armed `wait_for` now holds (an agent's idle
  or end, `agent_state_changed`). An idle with no wait armed is a notebook
  line only (B-R9);
- `compose.wait_timeout`: the armed wait's deadline passed (`tick`, B-R16);
- `compose.answered`: the operator answered one of the task's questions;
- `compose.agent_failed`, `compose.push_denied`, `compose.agent_waiting`:
  an agent failed twice (or any way that would have asked the operator), an
  agent's own push was denied, an agent could not move to another account
  (`invariant`: a Core line in the notebook, then the wake; B-R10, B-R11).
  A quiet account move wakes nothing.

At most one wake per (task, kind) is in flight: a repeat is dropped until
that wake's turn starts (`started`). While the task is paused (B-R29) its
wakes are held: at most one is kept, in kv (`compose.held_wake.<task>`), and
`release` delivers it on resume. Every wake that is submitted is recorded as
the task event `compose.wake` (`wake_kind`, `line`).

A chat message that names a composed task (`named_tasks`: its id, or the
title of an open one) runs in a fresh user session whose prompt is
`user_prompt` (B-R12): the message, a fenced tail of the chat, a one-line
index of the open composed tasks and the named tasks' notebooks.
"""

import json
import logging
import re
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from switchboard.compose import notebook, records
from switchboard.compose.records import Wait
from switchboard.core.service import Core, NotFound
from switchboard.core.store import iso, new_id
from switchboard.workflow.prompting import fence

log = logging.getLogger(__name__)

UNTIL = ("any_idle", "all_idle")  # or "agent:<id>"
# 057 D4: a wait for time alone (a CI run, a reset): only its deadline fires
TIMER_UNTIL = "timeout"
UNTIL = (*UNTIL, TIMER_UNTIL)
AGENT_UNTIL = "agent:"
WAIT_MIN_SECONDS, WAIT_MAX_SECONDS, WAIT_DEFAULT_SECONDS = 60, 4 * 3600, 1800
CHAT_TAIL, CHAT_TAIL_BYTES = 6, 4 * 1024
WAKE_KINDS = (
    "compose.wait_met",
    "compose.wait_timeout",
    "compose.answered",
    "compose.agent_failed",
    "compose.push_denied",
    "compose.agent_waiting",
    "compose.resume",
    "compose.plan_task_failed",  # 013 D7
    "compose.plan_done",  # 013 D7
    "compose.agent_quiet",  # 068 Task 3
)
TASK_EVENT = "task_event"  # orchestrator.policy.TASK_WAKE
WAKE_EVENT = "compose.wake"
NOTE_KIND = "compose.note"  # attention: Unread, never a push
HELD_KV = "compose.held_wake."
# 057: a routine event that woke nothing (why: limit, routine, rewake, cap),
# and one folded into another wake (spec 2026-11-04-057 D1-D4, D7)
SKIPPED_EVENT = "compose.wake_skipped"
COALESCED_EVENT = "compose.wake_coalesced"
QUIET_HEAD = "Since your last wake (Core, no wake):"
# 057 D1: never held (an operator's answer, plan approval, a resume); the
# most decisive kind names a coalesced wake; a burst settles this long
URGENT_KINDS = ("compose.answered", "compose.resume")
RANK = (
    "compose.answered", "compose.resume", "compose.agent_failed",
    "compose.plan_task_failed", "compose.plan_done",  # 013 D7
    "compose.push_denied", "compose.wait_timeout", "compose.agent_waiting",
    "compose.agent_quiet",  # 068 Task 3
    "compose.wait_met",
)  # fmt: skip
SETTLE_S = 5
CAP_CLEARED_EVENT = "compose.wake_cap_cleared"  # 057 D4: Continue
# 068 Task 3: a build agent whose transcript stopped growing gets one nudge,
# then the orchestrator is woken once (spec 2026-11-10-068 D3). Growth is
# its own transcript rows (why.growth), never streamed output.
QUIET_KIND = "compose.agent_quiet"
NUDGED_EVENT = "compose.agent_nudged"  # agent_id, run_id, quiet_since, transcript_seq
ESCALATED_EVENT = "compose.agent_escalated"  # on the task: agent_id, run_id, nudge
NUDGE_TEXT = (
    "Core: your transcript has not grown for {m} minutes. Say in one line where"
    " you are; stop a command that hangs, then carry on with the brief."
)
NUDGE_LINE = "Agent {agent} was quiet for {m} min: Core nudged it once."
QUIET_LINE = (
    "Agent {agent} stayed quiet {m} min after Core's nudge (run {run}): decide"
    " whether to message, stop or replace it."
)
# end 068 Task 3
# 057 D2: what Core tells an agent whose wait says `continue`, and at most
# how many times per wait before the orchestrator is woken instead
CONTINUE_TEXT = (
    "Continue with the brief from where you stopped. When the work is done,"
    " say so in your summary."
)
CONTINUE_MAX = 20
ROUTINE_LINE = (
    "Agent {agent} ended a turn; {n} agent(s) still at work: Core keeps"
    " waiting for all_idle (no wake)"
)
CONTINUE_LINE = "Core told agent {agent} to continue (wait_for continue; no wake)"
CHAT_LABEL = "chat_tail"
# A named user wake's sections after the message (the harness splits on them).
CHAT_HEAD = "Recent chat"
INDEX_HEAD = "Open composed tasks"
NOTEBOOKS_HEAD = "Notebooks of the tasks this message names"
USER_SECTIONS = (CHAT_HEAD, INDEX_HEAD, NOTEBOOKS_HEAD)
TITLE_MIN_CHARS = 8
_TASK_ID = re.compile(r"\bt_[0-9a-f]{12}\b")
_CHAT_WHO = {"user_to_orch": "operator", "orch_to_user": "you"}
# 031 Task 8: how an answer's wake line names the limits' questions
_LIMIT_WHAT = {
    "cap": "the turn cap question",
    "idle": "the nothing-running question",
    "budget": "the budget cap question",
}
# end 031 Task 8


# --- prompts (pure reads) ---------------------------------------------------------


def task_prompt(core: Core, event: Any) -> str:
    """A task wake's prompt: `[task_event] <line>` and the notebooks of the
    event's own tasks. No status snapshot, no `worker_notes`, nothing of
    any other task (Review Focus 4)."""
    head = f"[{event.kind}] {event.text}"
    books = notebook.notebooks(core, event.task_ids)
    return f"{head}\n\n{books}" if books else head


def _collapse(text: str) -> str:
    return " ".join(text.casefold().split())


def named_tasks(core: Core, text: str) -> tuple[str, ...]:
    """The composed tasks `text` names, in order of first appearance: a
    composed task id (any status), or the title (casefolded, whitespace
    collapsed, at least TITLE_MIN_CHARS) of an open composed task."""
    found: dict[str, int] = {}
    for m in _TASK_ID.finditer(text):
        if m[0] not in found and records.is_composed(core, m[0]):
            found[m[0]] = m.start()
    said = _collapse(text)
    for c in records.open_composed(core):
        if c.task_id in found:
            continue
        title = _collapse(core.get_task(c.task_id).title)
        if len(title) >= TITLE_MIN_CHARS and (at := said.find(title)) >= 0:
            found[c.task_id] = at
    return tuple(sorted(found, key=lambda t: found[t]))


def _chat_tail(core: Core, message_id: str | None) -> str:
    """The last CHAT_TAIL operator and orchestrator messages before
    `message_id` (all of them when None), oldest first, the oldest dropped
    until the text is at most CHAT_TAIL_BYTES."""
    sql = "SELECT direction, text FROM messages WHERE direction IN (?, ?)"
    args: list[Any] = list(_CHAT_WHO)
    if message_id is not None:
        try:
            sql += " AND rowid < ?"
            args.append(core.message_rowid(message_id))
        except NotFound:
            pass
    rows = core.conn.execute(sql + " ORDER BY rowid DESC LIMIT ?", (*args, CHAT_TAIL))
    lines = [f"{_CHAT_WHO[r['direction']]}: {r['text']}" for r in rows][::-1]
    while len(lines) > 1 and len("\n".join(lines).encode()) > CHAT_TAIL_BYTES:
        lines.pop(0)
    text = "\n".join(lines)
    if len(text.encode()) > CHAT_TAIL_BYTES:
        text = text.encode()[:CHAT_TAIL_BYTES].decode("utf-8", errors="ignore")
    return text


def _state_words(core: Core, c: records.ComposedTask) -> str:
    """The task's agents by state, its armed wait, its PR stack, an open
    question, a pause."""
    from switchboard.workflow import control
    from switchboard.workflow import records as wrecords

    counts: dict[str, int] = {}
    for a in records.agents(core, c.task_id, live_only=True):
        counts[a.state] = counts.get(a.state, 0) + 1
    words = [", ".join(f"{n} {s}" for s, n in sorted(counts.items())) or "no agent"]
    if (wait := records.armed_wait(core, c.task_id)) is not None:
        words.append(f"waiting for {wait.until}")
    # stacked PRs Task 5: a stack of two or more PRs, bottom first
    stack = records.pr_rows(core, c.task_id)
    if len(stack) > 1:
        words.append("PRs " + " ← ".join(f"#{p.number}" for p in stack))
    if c.workflow_id is not None:
        if wrecords.pending_question(core, c.workflow_id) is not None:
            words.append("question open")
        if control.is_paused(core, c.workflow_id):
            words.append("paused")
    return "; ".join(words)


def _index(core: Core) -> list[str]:
    """One line per open composed task: id, state words, title (fenced as
    `orchestrator_title` fences one a non-user wake wrote)."""
    from switchboard.core.snapshot import orchestrator_title

    out = []
    for c in records.open_composed(core):
        task = core.get_task(c.task_id)
        title = orchestrator_title(core, task)
        out.append(f"- {c.task_id} ({_state_words(core, c)}): {title}")
    return out


def user_prompt(
    core: Core, text: str, named: tuple[str, ...], *, message_id: str | None = None
) -> str:
    """A named user wake's prompt (B-R12): the message (`text` as the
    Orchestrator built it, attachment lines kept), the chat tail before it
    (operator and orchestrator text only, fenced), the index of open
    composed tasks and the named tasks' notebooks. No status snapshot and no
    `worker_notes`: the `status` tool has the rest."""
    parts = [text]
    tail = _chat_tail(core, message_id)
    if tail:
        parts.append(
            f"{CHAT_HEAD} (the operator's messages and yours, oldest first):\n"
            + fence(CHAT_LABEL, tail)
        )
    index = _index(core)
    parts.append(f"{INDEX_HEAD}:\n" + ("\n".join(index) if index else "(none)"))
    parts.append(f"{NOTEBOOKS_HEAD}:\n" + (notebook.notebooks(core, named) or "(none)"))
    return "\n\n".join(parts)


# --- waits (pure checks) ----------------------------------------------------------


def clamp_timeout(timeout_s: int | None) -> int:
    """B-R16: WAIT_DEFAULT_SECONDS when None, else within the bounds."""
    if timeout_s is None:
        return WAIT_DEFAULT_SECONDS
    return max(WAIT_MIN_SECONDS, min(WAIT_MAX_SECONDS, int(timeout_s)))


def met(core: Core, task_id: str, until: str) -> bool:
    """The condition now: `any_idle`, one live agent idle or none live;
    `all_idle`, every live agent idle (queued, running and waiting are not);
    `agent:<id>`, that agent idle or ended."""
    if until == TIMER_UNTIL:  # 057 D4: the deadline (tick) fires it
        return False
    live = records.agents(core, task_id, live_only=True)
    # 013 D7: Core's plan builders are not the orchestrator's to wait for
    from switchboard.compose import plan_graph

    if plan := plan_graph.agent_ids(core, task_id):
        live = [a for a in live if a.agent_id not in plan]
    # end 013 D7
    if until == "any_idle":
        return not live or any(a.state == "idle" for a in live)
    if until == "all_idle":
        return all(a.state == "idle" for a in live)
    try:
        agent = records.agent(core, until.removeprefix(AGENT_UNTIL))
    except NotFound:
        return True  # gone: nothing left to wait for
    return agent.state == "idle" or agent.state in records.ENDED_STATES


# 031 Task 14: a composed task admitted outside the daemon (`switchboard task
# add --mode deliver`) asks for its one wake with this task event; the
# daemon's tick gives it (`ComposeWaker.tick`), and the boot's resume
# (compose/recover.py) counts as it.
DUE_EVENT = "compose.wake_due"


def due_wakes(core: Core) -> list[tuple[str, str]]:
    """(task id, line) of each active composed task whose latest
    `compose.wake_due` has no `compose.wake` after it, oldest first."""
    rows = core.conn.execute(
        "SELECT e.subject_id, e.data_json FROM events e"
        " JOIN tasks t ON t.id = e.subject_id"
        " WHERE e.subject_type = 'task' AND e.kind = ?"
        " AND t.status = 'active' AND NOT EXISTS (SELECT 1 FROM events w"
        "  WHERE w.subject_type = 'task' AND w.subject_id = e.subject_id"
        "  AND w.kind = ? AND w.id > e.id)"
        " ORDER BY e.id",
        (DUE_EVENT, WAKE_EVENT),
    ).fetchall()
    out: dict[str, str] = {}
    for row in rows:
        line = str(json.loads(row["data_json"]).get("line") or "")
        out[row["subject_id"]] = line or f"Task {row['subject_id']}: compose it"
    return list(out.items())


# end 031 Task 14


# --- 057 D5, D6: what a task wake's session is -------------------------------------


def wake_choice(core: Core, settings: Any, event: Any) -> tuple[str | None, bool]:
    """(model, slim) of the fresh session for `event`. Every task wake is
    slim with `compose.wake_slim`; a routine one also gets
    `orchestrator_wake_model` (budget mode frugal: its frugal model), while
    an urgent one (an operator answer, plan approval, a resume) keeps the
    orchestrator's model (None). Any other wake: (None, False), the
    session as before."""
    from switchboard.core import spend

    if event.kind != TASK_EVENT:
        return None, False
    slim = bool(settings.compose.wake_slim)
    if not event.reason or event.reason in URGENT_KINDS:
        return None, slim
    model = settings.orchestrator_wake_model or None
    if model is not None:
        model = spend.model_for(core, model)
    return model, slim


def tokens(text: str) -> int:
    """An estimate: 4 characters a token."""
    return (len(text) + 3) // 4


def prefix_tokens(repos: list[Any]) -> int:
    """The cacheable prefix of a task wake's session: its system prompt
    and its tools' names, descriptions and schemas (constant for a config)."""
    from switchboard.orchestrator.policy import session_tools
    from switchboard.orchestrator.prompt import session_system_prompt
    from switchboard.orchestrator.tools import TOOL_SPECS

    shown = set(session_tools(TASK_EVENT))
    tools = "".join(n + d + json.dumps(sc) for n, d, sc in TOOL_SPECS if n in shown)
    return tokens(session_system_prompt(TASK_EVENT, repos) + tools)


# end 057 D5, D6


def _rank(kind: str) -> int:
    return RANK.index(kind) if kind in RANK else len(RANK)


class ComposeWaker:
    """Built by app.build when compose is on and the orchestrator exists;
    `Orchestrator.compose`, `RunManager.compose_waker` and
    `DeliveryEngine.compose_waker` hold it."""

    def __init__(
        self,
        core: Core,
        orchestrator: Any,
        clock: Callable[[], datetime],
        settings: Any = None,  # 057: ComposeSettings (None: the defaults)
    ) -> None:
        from switchboard.config import ComposeSettings

        self.core = core
        self.orchestrator = orchestrator
        self.clock = clock
        self.settings = settings if settings is not None else ComposeSettings()
        # 057 D3: per task, Core's lines since its last wake that woke nothing
        # (a limit wait); the next real wake's prompt carries them
        self._quiet: dict[str, list[str]] = {}
        # 057 D1: per task, the routine events held for its next wake, when
        # they are due, and when the task was last woken
        self._held: dict[str, list[tuple[str, str]]] = {}
        self._due: dict[str, datetime] = {}
        self._last: dict[str, datetime] = {}
        self._tasks: set[Any] = set()  # 057 D2: Core's continues in flight
        self.repos: Any = ()  # 057 D5: the configured repos (app.build)
        self._prefix: int | None = None
        # 057 D4: a met condition re-checked after the rewake guard, when
        # each (task, until) last woke, and the tasks held at the hour's cap
        self._recheck: dict[str, datetime] = {}
        self._met_at: dict[tuple[str, str], datetime] = {}
        self._blocked: set[str] = set()
        self._in_flight: set[tuple[str, str]] = set()
        # 031 Task 8: the delivery engine (app.build), which notifies the
        # questions the end of a turn raises; None leaves them to the
        # attention gate's seeded replay
        self.engine: Any = None
        # end 031 Task 8

    # --- wait_for -------------------------------------------------------------------

    def arm_tx(
        self,
        task_id: str,
        until: str,
        timeout_s: int | None,
        *,
        by: str,
        wake: bool = False,  # 057 D2: wake whenever met
        cont: bool = False,  # 057 D2: Core continues a healthy turn
        deadline: str | None = None,  # 057 D2: a re-arm keeps the deadline
    ) -> Wait:
        """Inside the caller's transaction: arm the task's wait, replacing
        (`cancelled`) one already armed. ValueError, nothing written: an
        unknown condition, an agent that is not a live agent of this task, a
        finished task. NotFound: not a composed task. `timeout_s` is clamped
        to the bounds (the caller says so)."""
        from switchboard.compose import publish

        core = self.core
        records._need_tx(core, "arm_tx")
        c = records.get(core, task_id)
        if core.get_task(task_id).status in publish.CLOSED or c.finished_outcome:
            raise ValueError(f"task {task_id} is finished: nothing to wait for")
        if until not in UNTIL:
            agent_id = until.removeprefix(AGENT_UNTIL)
            if not until.startswith(AGENT_UNTIL) or not agent_id:
                raise ValueError(
                    "until must be any_idle, all_idle, timeout or agent:<agent_id>"
                )
            try:
                agent = records.agent(core, agent_id)
            except NotFound:
                agent = None
            if agent is None or agent.task_id != task_id:
                raise ValueError(f"{agent_id} is not an agent of task {task_id}")
            if agent.state in records.ENDED_STATES:
                raise ValueError(f"agent {agent_id} has stopped: nothing to wait for")
        now = core.now()
        core.conn.execute(
            "UPDATE compose_waits SET fired_at = ?, fired_why = 'cancelled'"
            " WHERE task_id = ? AND fired_at IS NULL",
            (now, task_id),
        )
        if deadline is None:
            deadline = iso(self.clock() + timedelta(seconds=clamp_timeout(timeout_s)))
        wait_id = new_id("cw")
        core.conn.execute(
            "INSERT INTO compose_waits (id, task_id, until, deadline, armed_by,"
            " wake, cont) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (wait_id, task_id, until, deadline, by, int(wake), int(cont)),
        )
        wait = records.armed_wait(core, task_id)
        assert wait is not None and wait.id == wait_id
        return wait

    def check(self, task_id: str, agent_id: str | None = None) -> bool:
        """Fire the task's armed wait if its condition holds now (one
        transaction, compare-and-set), then wake. True when it fired.
        057 D2: with `wake_skip_routine`, a met wait not marked `wake` that
        needs no decision (`_decision`) wakes nothing (`_routine`). `agent_id`:
        the agent whose state change this is. True: it woke. Never raises."""
        try:
            wait = records.armed_wait(self.core, task_id)
            if wait is None or not met(self.core, task_id, wait.until):
                return False
            if (
                self.settings.wake_skip_routine
                and not wait.wake
                and not self._decision(task_id, wait, agent_id)
            ):
                self._routine(wait, agent_id)
                return False  # fired, but nothing woke
            if self._too_soon(wait):  # 057 D4
                return False
            if not self._fire(wait, "met"):
                return False
            self.wake(
                (task_id,), "compose.wait_met",
                f"task {task_id}: the wait for {wait.until} is met",
            )  # fmt: skip
            self._met_at[(task_id, wait.until)] = self.clock()  # 057 D4
            return True
        except Exception:
            log.exception("the wait of composed task %s was not checked", task_id)
            return False

    def agent_state_changed(self, task_id: str, agent_id: str) -> None:
        """An agent of the task went idle, or ended: the armed wait, if any,
        is checked. An idle with no wait armed does nothing more (B-R9)."""
        self.check(task_id, agent_id)

    # 057 D4: the loop guard
    def _too_soon(self, wait: Wait) -> bool:
        """The same condition woke this task less than `wake_rewake_s` ago:
        the wait stays armed and the tick checks it again then."""
        rewake = self.settings.wake_rewake_s
        last = self._met_at.get((wait.task_id, wait.until))
        if not rewake or last is None:
            return False
        due = last + timedelta(seconds=rewake)
        if self.clock() >= due:
            return False
        if wait.task_id not in self._recheck:
            self.core.record_task_event(
                wait.task_id, SKIPPED_EVENT, why="rewake", until=wait.until
            )
        self._recheck[wait.task_id] = due
        return True

    def _hour_count(self, task_id: str, now: datetime) -> int:
        """The task's routine wakes in the last hour, from its last
        `compose.wake_cap_cleared` on."""
        since = iso(now - timedelta(hours=1))
        row = self.core.conn.execute(
            "SELECT MAX(at) FROM events WHERE subject_type = 'task'"
            " AND subject_id = ? AND kind = ?",
            (task_id, CAP_CLEARED_EVENT),
        ).fetchone()
        if row[0] is not None and row[0] > since:
            since = row[0]
        marks = ", ".join("?" for _ in URGENT_KINDS)
        got = self.core.conn.execute(
            "SELECT COUNT(*) FROM events WHERE subject_type = 'task'"
            " AND subject_id = ? AND kind = ? AND at >= ?"
            f" AND json_extract(data_json, '$.wake_kind') NOT IN ({marks})",
            (task_id, WAKE_EVENT, since, *URGENT_KINDS),
        ).fetchone()
        return int(got[0])

    def _capped(self, task_id: str, now: datetime) -> bool:
        """At `max_wakes_per_hour` the task's routine wakes are held and the
        operator is asked once (Continue / Pause): held while that question
        is open; one that could not be raised (another question is open) is
        tried again at the next routine wake."""
        cap = self.settings.max_wakes_per_hour
        if not cap:
            return False
        if self._wakes_question(task_id):
            self._blocked.add(task_id)
            return True
        n = self._hour_count(task_id, now)
        if n < cap:
            self._blocked.discard(task_id)
            return False
        if task_id not in self._blocked:
            self._blocked.add(task_id)
            self.core.record_task_event(task_id, SKIPPED_EVENT, why="cap", wakes=n)
        from switchboard.compose import questions

        try:
            with self.core.tx():
                questions.raise_wakes_tx(self.core, task_id, n)
                wf_id = records.get(self.core, task_id).workflow_id
        except ValueError as exc:
            log.info("the wakes question of %s was not raised: %s", task_id, exc)
            return True
        self._notify(wf_id)
        return True

    def _wakes_question(self, task_id: str) -> bool:
        from switchboard.workflow import records as wrecords

        try:
            wf_id = records.get(self.core, task_id).workflow_id
        except NotFound:
            return False
        q = wrecords.pending_question(self.core, wf_id) if wf_id else None
        return q is not None and q.body.get("compose") == "wakes"

    def _notify(self, wf_id: str | None) -> None:
        import asyncio

        if self.engine is None or wf_id is None:
            return
        task = asyncio.get_running_loop().create_task(
            self.engine.notify_workflow_question(wf_id)
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _uncap(self, task_id: str, action: str) -> None:
        """The operator answered the wakes question: Continue delivers the
        held events as one wake (a fresh hour); Pause holds them for the
        resume and pauses the task."""
        import asyncio

        self._blocked.discard(task_id)
        if action == "continue":
            if self._held.get(task_id):
                self._deliver(task_id, self.clock())
            return
        self._due.pop(task_id, None)
        for kind, line in self._held.pop(task_id, []):
            self._hold(task_id, kind, line)
        if self.engine is None:
            return
        from switchboard.workflow import control

        task = asyncio.get_running_loop().create_task(
            control.pause(
                self.engine, task_id, by="operator", via="question",
                message_id=None, reason="it kept waking the orchestrator",
            )
        )  # fmt: skip
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # end 057 D4

    # 057 D2: the decision rule (spec 2026-11-04-057 D2)
    def _decision(self, task_id: str, wait: Wait, agent_id: str | None) -> bool:
        """The orchestrator must decide now: no agent of the task is busy
        (queued, running or waiting) any more; or the agent whose change met
        the wait ended, or ended its turn with no summary (not healthy)."""
        from switchboard.compose.agents import _turn_summary
        from switchboard.compose.caps import BUSY_STATES

        live = records.agents(self.core, task_id, live_only=True)
        if not any(a.state in BUSY_STATES for a in live):
            return True
        if agent_id is None:
            return False
        try:
            agent = records.agent(self.core, agent_id)
        except NotFound:
            return True
        if agent.state in records.ENDED_STATES:
            return True
        if agent.state == "idle" and agent.run_id is not None:
            return not _turn_summary(self.core, agent.run_id).strip()
        return False

    def _routine(self, wait: Wait, agent_id: str | None) -> bool:
        """A met wait that needs no decision: Core continues the agent
        (`cont`) or keeps waiting for all_idle, same deadline, with a
        notebook line and `compose.wake_skipped`. True: the wait fired."""
        import asyncio

        core, task_id = self.core, wait.task_id
        go_on = bool(wait.cont) and agent_id is not None
        if go_on and self._continues(wait) >= CONTINUE_MAX:
            go_on = False
            if self._fire(wait, "met"):
                self.wake((task_id,), "compose.wait_met",
                          f"task {task_id}: the wait for {wait.until} is met"
                          f" ({CONTINUE_MAX} turns continued by Core)")  # fmt: skip
            return True
        if not self._fire(wait, "met"):
            return False
        if go_on:
            assert agent_id is not None
            with core.tx():
                core._event("task", task_id, SKIPPED_EVENT, why="continue",
                            until=wait.until, agent_id=agent_id,
                            wait_id=wait.id)  # fmt: skip
            task = asyncio.get_running_loop().create_task(
                self._continue(wait, agent_id)
            )
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            return True
        live = records.agents(core, task_id, live_only=True)
        busy = sum(1 for a in live if a.state not in ("idle",))
        with core.tx():
            self.arm_tx(task_id, "all_idle", None, by=wait.armed_by,
                        deadline=wait.deadline)  # fmt: skip
            line = ROUTINE_LINE.format(agent=agent_id or "?", n=busy)
            notebook.core_line_tx(core, task_id, line)
            core._event("task", task_id, SKIPPED_EVENT, why="routine",
                        until=wait.until, agent_id=agent_id)  # fmt: skip
        return True

    def _continues(self, wait: Wait) -> int:
        """How many times Core continued an agent under this wait's chain
        (the re-arms keep `deadline`, `until` and `cont`)."""
        row = self.core.conn.execute(
            "SELECT COUNT(*) FROM events WHERE subject_type = 'task'"
            " AND subject_id = ? AND kind = ? AND json_extract(data_json,"
            " '$.why') = 'continue' AND json_extract(data_json, '$.until') = ?"
            " AND id > COALESCE((SELECT MAX(id) FROM events WHERE"
            " subject_type = 'task' AND subject_id = ? AND kind = ?), 0)",
            (wait.task_id, SKIPPED_EVENT, wait.until, wait.task_id, WAKE_EVENT),
        ).fetchone()
        return int(row[0])

    async def _continue(self, wait: Wait, agent_id: str) -> None:
        """Send CONTINUE_TEXT and re-arm the same wait; a send that fails
        (the agent stopped meanwhile) wakes the orchestrator instead."""
        from switchboard.compose import agents as compose_agents

        task_id = wait.task_id
        # 068 Task 4: over its budget Core starts no new work either
        from switchboard.compose import caps

        settings = self.engine.manager.config.settings.budget
        if caps.budget_reached(self.core, task_id, settings) is not None:
            self.wake((task_id,), "compose.wait_met",
                      f"task {task_id}: the wait for {wait.until} is met; Core"
                      f" did not continue agent {agent_id}: the task's budget"
                      " is reached")  # fmt: skip
            return
        # end 068 Task 4
        try:
            manager = self.engine.manager
            await compose_agents.message(
                manager, self.core, agent_id, CONTINUE_TEXT, "queue"
            )
            with self.core.tx():
                self.arm_tx(task_id, wait.until, None, by=wait.armed_by,
                            cont=True, deadline=wait.deadline)  # fmt: skip
                notebook.core_line_tx(
                    self.core, task_id, CONTINUE_LINE.format(agent=agent_id)
                )
        except Exception as exc:
            log.info("agent %s was not continued: %s", agent_id, exc)
            self.wake((task_id,), "compose.wait_met",
                      f"task {task_id}: the wait for {wait.until} is met; Core"
                      f" could not continue agent {agent_id}")  # fmt: skip

    # end 057 D2

    def _fire(self, wait: Wait, why: str) -> bool:
        with self.core.tx():
            cur = self.core.conn.execute(
                "UPDATE compose_waits SET fired_at = ?, fired_why = ?"
                " WHERE id = ? AND fired_at IS NULL",
                (self.core.now(), why, wait.id),
            )
        return cur.rowcount == 1

    async def tick(self) -> None:
        """Each armed wait past its deadline fires as `timeout` and wakes
        its task once (B-R16); a finished task's is cancelled, no wake.
        031 Task 14: then each wake asked for from outside the daemon."""
        now = self.clock()
        for task_id, due in list(self._recheck.items()):  # 057 D4
            if due <= now:
                self._recheck.pop(task_id, None)
                self.check(task_id)
        self.flush_due(now)  # 057 D1
        rows = self.core.conn.execute(
            "SELECT * FROM compose_waits WHERE fired_at IS NULL ORDER BY deadline, id"
        ).fetchall()
        for row in rows:
            wait = Wait.from_row(row)
            try:
                if datetime.fromisoformat(wait.deadline) > now:
                    continue
                self._timeout(wait)  # 031 Task 9
            except Exception:
                log.exception("the wait %s did not time out", wait.id)
        # 031 Task 14
        try:
            for task_id, line in due_wakes(self.core):
                if not self.held(task_id):  # a paused one: after its resume
                    self.wake((task_id,), "compose.resume", line)
        except Exception:
            log.exception("the composed tasks' due wakes were not given")
        # end 031 Task 14
        await self._nudge_quiet(now)  # 068 Task 3

    # 068 Task 3
    def _last_nudge(self, task_id: str, run_id: str) -> Any:
        """The latest `compose.agent_nudged` of the run (id, at, the
        transcript seq it was nudged at), or None."""
        return self.core.conn.execute(
            "SELECT id, at, json_extract(data_json, '$.transcript_seq') AS seq"
            " FROM events WHERE subject_type = 'task' AND subject_id = ?"
            " AND kind = ? AND json_extract(data_json, '$.run_id') = ?"
            " ORDER BY id DESC LIMIT 1",
            (task_id, NUDGED_EVENT, run_id),
        ).fetchone()

    def _escalated(self, task_id: str, nudge_id: int) -> bool:
        row = self.core.conn.execute(
            "SELECT 1 FROM events WHERE subject_type = 'task' AND subject_id = ?"
            " AND kind = ? AND json_extract(data_json, '$.nudge') = ? LIMIT 1",
            (task_id, ESCALATED_EVENT, nudge_id),
        ).fetchone()
        return row is not None

    async def _nudge_quiet(self, now: datetime) -> None:
        """Each quiet build agent (why.quiet_builders): no nudge since its
        transcript last grew, one queued message (NUDGE_TEXT); nudged
        QUIET_MINUTES ago with no growth since, one wake of the orchestrator
        (QUIET_KIND). Then nothing until the transcript grows. A paused task
        is left alone. Never raises."""
        from switchboard.compose import agents as compose_agents
        from switchboard.compose import why

        if self.engine is None:
            return
        try:
            quiet = why.quiet_builders(self.core, now)
        except Exception:
            log.exception("the quiet build agents were not read")
            return
        m = why.QUIET_MINUTES
        for q in quiet:
            try:
                if self.held(q.task_id):
                    continue
                last = self._last_nudge(q.task_id, q.run_id)
                # grown since the nudge: a newer row of its own (why.growth)
                if last is None or q.seq > int(last["seq"] or 0):
                    await compose_agents.message(
                        self.engine.manager, self.core, q.agent_id,
                        NUDGE_TEXT.format(m=m), "queue",
                    )  # fmt: skip
                    with self.core.tx():
                        self.core._event(
                            "task", q.task_id, NUDGED_EVENT, agent_id=q.agent_id,
                            run_id=q.run_id, quiet_since=q.since,
                            transcript_seq=q.seq,
                        )  # fmt: skip
                        notebook.core_line_tx(
                            self.core,
                            q.task_id,
                            NUDGE_LINE.format(agent=q.agent_id, m=m),
                        )
                    continue
                nudged_at = datetime.fromisoformat(last["at"])
                if now - nudged_at < timedelta(minutes=m):
                    continue
                if self._escalated(q.task_id, int(last["id"])):
                    continue
                with self.core.tx():
                    self.core._event(
                        "task", q.task_id, ESCALATED_EVENT, agent_id=q.agent_id,
                        run_id=q.run_id, nudge=int(last["id"]),
                    )  # fmt: skip
                line = QUIET_LINE.format(agent=q.agent_id, m=m, run=q.run_id)
                self.invariant(q.task_id, QUIET_KIND, line)
            except Exception:
                log.exception("the quiet agent %s was not nudged", q.agent_id)

    # end 068 Task 3

    # 031 Task 9: the deadline's firing (tick, and compose/recover at boot),
    # and whether a task's wake is already on its way
    def _timeout(self, wait: Wait) -> bool:
        """The wait's deadline passed: it fires as `timeout` and wakes its
        task (`compose.wait_timeout`); a finished or closed task's wait is
        cancelled, no wake. True when it woke the task."""
        from switchboard.compose import publish

        c = records.get(self.core, wait.task_id)
        closed = self.core.get_task(wait.task_id).status in publish.CLOSED
        if closed or c.finished_outcome:
            self._fire(wait, "cancelled")
            return False
        if not self._fire(wait, "timeout"):
            return False
        self.wake(
            (wait.task_id,), "compose.wait_timeout",
            f"task {wait.task_id}: the wait for {wait.until} timed out",
        )  # fmt: skip
        return True

    def pending(self, task_id: str) -> bool:
        """A wake of the task, of any kind, was submitted and its turn has
        not started yet (or it was kept for recovery)."""
        return any(t == task_id for t, _ in self._in_flight) or bool(
            self._held.get(task_id)  # 057 D1: held for its window
        )

    # end 031 Task 9

    # --- answers and invariant events ----------------------------------------------

    def answered(self, task_id: str, question_id: str) -> None:
        """The operator answered one of the task's questions: always a wake
        (an answer is the operator's; the wake is the task's). Never raises."""
        try:
            from switchboard.workflow import questions as wq

            q = wq.get(self.core, question_id)
            action = (q.answer or {}).get("action", "answer")
            if q.body.get("compose") == "wakes":  # 057 D4
                self._uncap(task_id, str(action))
                return
            plan = q.body.get("compose") == "plan"
            what = "the plan approval" if plan else "a question"
            # 031 Task 8: Resume on the idle question is a resume wake
            if q.body.get("compose") == "idle" and action == "resume":
                self.wake(
                    (task_id,), "compose.resume",
                    f"task {task_id}: the operator resumed it ({question_id})",
                )  # fmt: skip
                return
            what = _LIMIT_WHAT.get(str(q.body.get("compose")), what)
            # end 031 Task 8
            # 013 D3, D7: an approved plan with tasks runs under Core
            more = ""
            if plan and action == "approve":
                from switchboard.compose import plan_run

                more = plan_run.approval_line(self.core, task_id)
            # end 013
            # 075c: Core's answer at the question's deadline says so
            from switchboard.workflow import deadlines

            if deadlines.auto_answered(q):
                self.wake(
                    (task_id,), "compose.answered",
                    f"task {task_id}: Core auto-answered {what} ({question_id})"
                    f" with its default {q.body.get('default_answer')!r}: the"
                    " deadline passed and it was low risk. The operator may"
                    " still correct it.",
                )  # fmt: skip
                return
            # end 075c
            self.wake(
                (task_id,), "compose.answered",
                f"task {task_id}: the operator answered {what} ({question_id}):"
                f" {action}{more}",
            )  # fmt: skip
            if more:  # 013: after the wake, so its line is first
                plan_run.kick(self.core, task_id)
        except Exception:
            log.exception("the answer to %s did not wake its task", question_id)

    def invariant(self, task_id: str, kind: str, line: str) -> None:
        """Core's line in the task's notebook and an Unread `compose.note`
        Feed item (one transaction), then the wake (B-R10, B-R11). Never
        raises."""
        from switchboard import attention_store
        from switchboard.attention import Event

        try:
            with self.core.tx():
                entry = notebook.core_line_tx(self.core, task_id, line)
                attention_store.record_tx(
                    self.core,
                    Event(NOTE_KIND, f"{NOTE_KIND}:{entry.id}", task_id, self.clock()),
                )
            self.wake((task_id,), kind, entry.text)
        except Exception:
            log.exception("the %s of composed task %s was not routed", kind, task_id)

    # 057 D3
    def quiet(self, task_id: str, line: str) -> None:
        """Core's line in the task's notebook, and kept for the task's next
        real wake (its prompt's "Since your last wake" line): no wake, no
        Feed item. Records `compose.wake_skipped` (why `limit`). Never
        raises."""
        try:
            with self.core.tx():
                entry = notebook.core_line_tx(self.core, task_id, line)
                self.core._event(
                    "task", task_id, SKIPPED_EVENT, why="limit", line=entry.text
                )
            self._quiet.setdefault(task_id, []).append(entry.text)
        except Exception:
            log.exception("the quiet line of composed task %s was lost", task_id)

    def _take_quiet(self, task_ids: tuple[str, ...]) -> list[str]:
        return [x for t in task_ids for x in self._quiet.pop(t, [])]

    # end 057 D3

    # --- pause (B-R29) -------------------------------------------------------------

    def held(self, task_id: str) -> bool:
        """The task is paused (control.is_paused): its wakes are held."""
        from switchboard.workflow import control

        try:
            wf_id = records.get(self.core, task_id).workflow_id
        except NotFound:
            return False
        return wf_id is not None and control.is_paused(self.core, wf_id)

    def _hold(self, task_id: str, kind: str, line: str) -> None:
        key = HELD_KV + task_id
        raw = self.core.get_kv(key)
        count = 1
        if raw is not None:
            try:
                count = int(json.loads(raw).get("count", 0)) + 1
            except (ValueError, AttributeError, TypeError):
                count = 2
        held = {"kind": kind, "line": line, "count": count}
        self.core.set_kv(key, json.dumps(held, sort_keys=True))

    def release(self, task_id: str) -> None:
        """Resume: the one held wake (the latest kind and line, with how
        many were held), if any. Never raises."""
        try:
            key = HELD_KV + task_id
            raw = self.core.get_kv(key)
            if raw is None:
                return
            self.core.set_kv(key, None)
            held = json.loads(raw)
            line = str(held.get("line") or f"task {task_id} was resumed")
            count = int(held.get("count") or 1)
            if count > 1:
                line += f" ({count} wakes were held while the task was paused)"
            self.wake((task_id,), str(held.get("kind") or "compose.resume"), line)
        except Exception:
            log.exception("the held wake of composed task %s was lost", task_id)

    # --- the wake --------------------------------------------------------------------

    def wake(self, task_ids: tuple[str, ...], kind: str, line: str) -> None:
        """Wake the orchestrator about these tasks with `kind` and `line`. A
        paused task keeps it as its held wake (B-R29). 057 D1: with
        `wake_coalesce_s`, a routine event is held for the task's window and
        delivered with every other event held (`flush_due`, from the tick);
        an urgent one (URGENT_KINDS) goes at once, carrying them. With 0,
        each call is submitted as before (`_submit`)."""
        live = []
        for task_id in dict.fromkeys(task_ids):
            if self.held(task_id):
                self._hold(task_id, kind, line)
            else:
                live.append(task_id)
        if not live:
            return
        now = self.clock()
        if not self.settings.wake_coalesce_s:
            # 057 D4: the hour's cap holds routine wakes here too
            if kind not in URGENT_KINDS:
                capped = [t for t in live if self._capped(t, now)]
                for t in capped:
                    self._held.setdefault(t, []).append((kind, line))
                live = [t for t in live if t not in capped]
            if live:
                self._submit(tuple(live), kind, [(kind, line)])
            return
        for task_id in live:
            held = self._held.setdefault(task_id, [])
            if (kind, line) not in held:
                held.append((kind, line))
            if kind in URGENT_KINDS:
                self._deliver(task_id, now)
            elif task_id not in self._due:
                window = timedelta(seconds=self.settings.wake_coalesce_s)
                last = self._last_wake(task_id)
                due = now + timedelta(seconds=SETTLE_S)
                self._due[task_id] = max(due, last + window) if last else due

    # 057 D1
    def _last_wake(self, task_id: str) -> datetime | None:
        """When the task was last woken: this process's memory, else its
        latest `compose.wake` event (a restart keeps the window)."""
        if task_id in self._last:
            return self._last[task_id]
        row = self.core.conn.execute(
            "SELECT at FROM events WHERE subject_type = 'task' AND subject_id = ?"
            " AND kind = ? ORDER BY id DESC LIMIT 1",
            (task_id, WAKE_EVENT),
        ).fetchone()
        return datetime.fromisoformat(row["at"]) if row is not None else None

    def flush_due(self, now: datetime) -> int:
        """Deliver each task's held events whose time has come; a task with
        a wake still in flight waits for the next tick. The wakes sent."""
        sent = 0
        for task_id, due in list(self._due.items()):
            if due > now:
                continue
            try:
                if self.held(task_id):  # paused meanwhile: its held wake
                    self._due.pop(task_id, None)
                    for kind, line in self._held.pop(task_id, []):
                        self._hold(task_id, kind, line)
                    continue
                if self.pending_in_flight(task_id):
                    continue
                if self._capped(task_id, now):  # 057 D4
                    continue
                sent += self._deliver(task_id, now)
            except Exception:
                log.exception("the held wakes of composed task %s failed", task_id)
        return sent

    def pending_in_flight(self, task_id: str) -> bool:
        return any(t == task_id for t, _ in self._in_flight)

    def _deliver(self, task_id: str, now: datetime) -> int:
        """Every held event of the task as one wake, named by its most
        decisive kind. 1 when it was submitted."""
        items = self._held.pop(task_id, [])
        self._due.pop(task_id, None)
        if not items:
            return 0
        kind = min((k for k, _ in items), key=_rank)
        if not self._submit((task_id,), kind, items):
            # a wake of that kind is still on its way: kept for the next tick
            self._held[task_id] = items + self._held.get(task_id, [])
            self._due[task_id] = now + timedelta(seconds=SETTLE_S)
            return 0
        self._last[task_id] = now
        return 1

    # end 057 D1

    def _submit(
        self, task_ids: tuple[str, ...], kind: str, items: list[tuple[str, str]]
    ) -> bool:
        """Submit `WakeEvent("task_event", "<kind>: <line>" per item,
        task_ids=..., reason=kind)` for the tasks not already woken for
        `kind` (one in flight per (task, kind), until its turn starts).
        Records `compose.wake` on each (057: `merged`, and one
        `compose.wake_coalesced` per further item). False: none was."""
        from switchboard.orchestrator.agent import WakeEvent

        live = [t for t in task_ids if (t, kind) not in self._in_flight]
        if not live:
            return False
        text = "\n".join(f"{k}: {x}" for k, x in items)
        line = "\n".join(x for _, x in items) if len(items) > 1 else items[0][1]
        # 057 D3: the quiet lines since the task's last wake ride along
        if quiet := self._take_quiet(tuple(live)):
            more = "\n" + QUIET_HEAD + "\n" + "\n".join(f"- {q}" for q in quiet)
            text, line = text + more, line + more
        extra: dict[str, Any] = {"merged": len(items)} if len(items) > 1 else {}
        event = WakeEvent(
            TASK_EVENT, text, task_ids=tuple(live), reason=kind,
            wake_id=new_id("wk"),  # 031 Task 8: its turn is counted once
        )  # fmt: skip
        extra["prompt_tokens"] = self._measure(event)  # 057 D5
        named = next(i for i, (k, _) in enumerate(items) if k == kind)
        folded = [x for i, x in enumerate(items) if i != named]
        for task_id in live:
            self._in_flight.add((task_id, kind))
            self.core.record_task_event(
                task_id, WAKE_EVENT, wake_kind=kind, line=line, **extra
            )
            for k, x in folded:
                self.core.record_task_event(
                    task_id, COALESCED_EVENT, wake_kind=k, line=x, into=kind
                )
        self.orchestrator.submit(event)
        return True

    def _measure(self, event: Any) -> int | None:
        """057 D5: the wake's first call, estimated: the session's prefix
        (system prompt and tools, constant) and this prompt."""
        try:
            if self._prefix is None:
                self._prefix = prefix_tokens(list(self.repos))
            return self._prefix + tokens(task_prompt(self.core, event))
        except Exception:
            log.exception("the prompt of a wake was not measured")
            return None

    def started(self, event: Any) -> None:
        """The Orchestrator starts this wake's turn: its tasks may be woken
        for its kind again."""
        if event.kind == TASK_EVENT and event.reason:
            for task_id in event.task_ids:
                self._in_flight.discard((task_id, event.reason))

    # 031 Task 7 correction 1 (vd_5690f278a6a4/p2)
    def kept(self, event: Any) -> None:
        """The Orchestrator could not run this wake and keeps it for
        recovery: its tasks count as woken for its kind again, so a repeat
        meanwhile is folded into it (the replay itself is re-submitted by
        the Orchestrator, and `started` clears them again)."""
        if event.kind == TASK_EVENT and event.reason:
            for task_id in event.task_ids:
                self._in_flight.add((task_id, event.reason))

    # end 031 Task 7 correction 1
