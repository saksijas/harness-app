"""030: a composed build agent hands off to a fresh session before its
context window fills (spec 2026-11-03-030-context-handoff-design.md).

Failure modes, written down before the code:
1. rising context use asks more than once in a session (a repeat sample,
   or the same session after a restart);
2. a turn that ends with the note goes idle (wakes, notebook summary)
   instead of handing off, or the fresh session misses the agent's own
   prompt, the note (fenced as data) or the diff;
3. the old session is closed without a reason-coded stop (050's
   `stop(by="core", reason="rotate:context")`, plan decision A1);
4. a hand-off loop: no limit on hand-offs per agent;
5. a turn without the note after an ask is forced into a hand-off;
6. a read agent, or the setting at 0, is asked;
7. an agent stopped while the hand-off runs gets a new session;
8. a next run that is queued for capacity ends the agent at the next
   reconcile, or starts without the note;
9. a next run that cannot start leaves a live agent with no run, silently.
"""

from typing import Any

import pytest

from switchboard.compose import agents as compose_agents
from switchboard.compose import records
from switchboard.compose import recover as compose_recover
from switchboard.core.runs import RunManager
from switchboard.workflow import checkpoint
from switchboard.workflow.prompting import SAME_WORKTREE, fence
from tests.e2e.compose_harness import ComposeWorld

NOTE = "RESUME NOTE\nDone: a\nUnfinished: b\nResume with: uv run pytest"


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = ComposeWorld(tmp_path, monkeypatch)
    world.start()
    yield world
    world.stop()


def asks(w: ComposeWorld, run_id: str) -> list[tuple[str, str, str]]:
    return [
        s for s in w.fake("claude").sent if s[0] == run_id and "RESUME NOTE" in s[1]
    ]


def run_events(w: ComposeWorld, run_id: str, kind: str) -> list[dict]:
    return [e for e in w.call(w.core.events_for, "run", run_id) if e["kind"] == kind]


def task_events(w: ComposeWorld, task_id: str, kind: str) -> list[dict]:
    return [e for e in w.call(w.core.events_for, "task", task_id) if e["kind"] == kind]


def report(w: ComposeWorld, run_id: str, *used: int, window: int = 1000) -> None:
    for n in used:
        w.call(w.fake("claude").report_context, run_id, n, window)
    w.settle()


def build_agent(w: ComposeWorld) -> tuple[str, str, str]:
    t = w.open_composed("Add login", "Add login, tested")
    a = w.spawn(t, "build", "claude")
    run_id = w.agent(a).run_id
    assert run_id is not None
    return t, a, run_id


def hand_off(w: ComposeWorld, run_id: str, note: str = NOTE) -> None:
    w.call(w.manager.turn_finished, run_id, note)
    w.settle()


def started_prompt(w: ComposeWorld, run_id: str) -> str:
    got = [p for s, p in w.fake("claude").started if s.run_id == run_id]
    assert len(got) == 1, got
    return got[0]


def test_rising_context_use_hands_off_exactly_once(w):
    fake = w.fake("claude")
    t, a, run1 = build_agent(w)
    wakes = len(w.brain_wakes())
    old = w.call(w.core.get_run, run1)

    report(w, run1, 300, 500, 610, 700, 850)
    sent = asks(w, run1)
    assert len(sent) == 1 and sent[0][2] == "queue", sent
    assert sent[0][1] == checkpoint.handoff_ask(61)
    asked = run_events(w, run1, "run.context_handoff_asked")
    assert len(asked) == 1
    assert asked[0]["generation"] == 0 and asked[0]["percent"] == 61.0

    hand_off(w, run1)

    # the old session ends with a reason-coded stop (050)
    assert run1 in fake.closed
    stopped = [
        e for e in run_events(w, run1, "run.status") if e.get("status") == "stopped"
    ]
    assert len(stopped) == 1
    assert stopped[0]["by"] == "core" and stopped[0]["reason"] == "rotate:context"
    assert len(run_events(w, run1, "run.context_handoff")) == 1

    # the same agent continues in a new run with a fresh session
    agent = w.agent(a)
    run2 = agent.run_id
    assert run2 is not None and run2 != run1
    new = w.call(w.core.get_run, run2)
    assert new.status == "running"
    assert new.worktree == old.worktree and new.account == old.account
    assert agent.state == "running"
    assert not [s for s, _ in fake.resumed if s.run_id == run2]
    prompt = started_prompt(w, run2)
    assert prompt.startswith(compose_agents.prompt_for(w.core, agent).split("\n")[0])
    assert "build the login" in prompt  # the agent's brief, restated
    assert fence("resume_note_untrusted", NOTE) in prompt
    assert SAME_WORKTREE in prompt
    assert "diff_untrusted" in prompt

    events = task_events(w, a, "context.handoff")
    assert len(events) == 1
    assert events[0]["run_id"] == run1 and events[0]["percent"] == 61.0
    assert "handed off to a fresh session at 61% context" in w.notebook(t)
    assert len(w.brain_wakes()) == wakes  # no idle wake
    statuses = [e.get("status") for e in run_events(w, run1, "run.status")]
    assert "idle" not in statuses  # never idle: no notebook summary


def test_next_generation_asks_again_and_max_stops(w, monkeypatch):
    _t, a, run1 = build_agent(w)
    report(w, run1, 700)
    hand_off(w, run1)
    run2 = w.agent(a).run_id

    # the limit is per agent: one hand-off made, a limit of 1 asks no more
    monkeypatch.setattr(RunManager, "MAX_HANDOFFS", 1)
    report(w, run2, 900)
    assert asks(w, run2) == []
    monkeypatch.setattr(RunManager, "MAX_HANDOFFS", 5)

    report(w, run2, 700)
    assert len(asks(w, run2)) == 1
    asked = run_events(w, run2, "run.context_handoff_asked")
    assert [e["generation"] for e in asked] == [1]
    # Review Focus 1: the ask is a durable event, not memory: a repeat
    # sample (as after a daemon restart) asks nothing more
    report(w, run2, 800, 900)
    assert len(asks(w, run2)) == 1


def test_turn_without_note_goes_idle(w):
    fake = w.fake("claude")
    _t, a, run1 = build_agent(w)
    # a note without an ask is an ordinary summary
    w.call(w.manager.turn_finished, run1, NOTE)
    w.settle()
    assert w.call(w.core.get_run, run1).status == "idle"
    assert w.agent(a).run_id == run1
    # asked, then a turn ending without the marker: idle as usual
    w.call(w.core.set_run_status, run1, "running")  # its next turn
    report(w, run1, 900)
    assert len(asks(w, run1)) == 1
    w.call(w.manager.turn_finished, run1, "done, I will write a RESUME NOTE later")
    w.settle()
    assert w.call(w.core.get_run, run1).status == "idle"
    assert w.agent(a).state == "idle"
    assert w.agent(a).run_id == run1
    assert run1 not in fake.closed
    assert task_events(w, a, "context.handoff") == []


def test_read_agent_and_off_setting_never_ask(w, monkeypatch):
    t = w.open_composed("Add login", "g")
    reader = w.spawn(t, "read", "claude")
    report(w, w.agent(reader).run_id, 900)
    assert asks(w, w.agent(reader).run_id) == []

    monkeypatch.setattr(w.manager.config.settings.compose, "context_handoff_percent", 0)
    builder = w.spawn(t, "build", "claude")
    report(w, w.agent(builder).run_id, 900)
    assert asks(w, w.agent(builder).run_id) == []


def test_stopped_during_handoff_opens_nothing(w, monkeypatch):
    _t, a, run1 = build_agent(w)
    report(w, run1, 700)
    m = w.manager
    real = m._read_diff

    async def go() -> None:
        import asyncio

        gate = asyncio.Event()

        async def slow(run: Any) -> Any:
            await gate.wait()
            return await real(run)

        monkeypatch.setattr(m, "_read_diff", slow)
        await m.turn_finished(run1, NOTE)
        await asyncio.sleep(0)
        await compose_agents.stop(m, w.core, a, by="operator")
        gate.set()

    w.call(go)
    w.settle()
    runs = w.rows("SELECT id, status FROM runs WHERE task_id = ?", a)
    assert [r["id"] for r in runs] == [run1]
    assert runs[0]["status"] == "stopped"
    assert w.agent(a).state == "stopped"
    assert task_events(w, a, "context.handoff") == []


def test_queued_next_run_keeps_the_agent_and_gets_the_note(w, monkeypatch):
    _t, a, run1 = build_agent(w)
    report(w, run1, 700)
    m = w.manager
    real_start = RunManager.start_task

    async def queued(self: Any, *args: Any, **kw: Any) -> None:
        return None  # no capacity: the task waits in the queue

    monkeypatch.setattr(RunManager, "start_task", queued)
    hand_off(w, run1)
    assert w.call(w.core.get_run, run1).status == "stopped"
    agent = w.agent(a)
    assert agent.run_id == run1 and agent.state not in records.ENDED_STATES
    # a reconcile while it waits does not end the agent
    run = w.call(w.core.get_run, run1)
    assert w.call(compose_recover._gone, w.core, agent, run) is False

    # the queue starts it later: the note reaches that run's first prompt
    monkeypatch.setattr(RunManager, "start_task", real_start)
    w.call(m.start_task, a, runtime="claude")
    w.settle()
    run2 = w.agent(a).run_id
    assert run2 not in (None, run1)
    assert fence("resume_note_untrusted", NOTE) in started_prompt(w, run2)
    # a later run of the agent does not get it again
    assert not w.call(m._pending_handoff, a, "r_later")


def test_next_run_that_cannot_start_ends_the_agent_visibly(w, monkeypatch):
    t, a, run1 = build_agent(w)
    report(w, run1, 700)

    async def refused(self: Any, *args: Any, **kw: Any) -> None:
        raise ValueError("the runtime is not available")

    monkeypatch.setattr(RunManager, "start_task", refused)
    hand_off(w, run1)
    assert w.agent(a).state == "stopped"
    assert "could not continue after a context hand-off" in w.notebook(t)


def test_a_run_that_cannot_hand_off_now_goes_idle(w):
    _t, a, run1 = build_agent(w)
    report(w, run1, 700)
    w.call(w.manager._moving.add, run1)  # a session move is under way
    try:
        hand_off(w, run1)
    finally:
        w.call(w.manager._moving.discard, run1)
    assert w.call(w.core.get_run, run1).status == "idle"
    assert w.agent(a).run_id == run1
    assert task_events(w, a, "context.handoff") == []
