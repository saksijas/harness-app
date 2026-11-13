# switchboard/tests/e2e/test_compose_revive.py (usage-limit recovery Task 3)
"""A composed agent whose run still fails for a usage limit or a transient
crash is revived through the limit wait (`run_recovery.revive`): it stays
live, its worktree and branch kept, and Core resumes it at the reset or
after a short backoff. Revives are capped by `compose.max_revives`; past
the cap the agent ends as before (`compose.agent_failed`).

Ways it can fail, written before the code:
1. a crash read while the agent waits for its reset is retried into the
   limit (`crash.first`) or ends the agent;
2. an unknown-reset limit or a connection crash ends the agent instead of
   waiting (today's `compose.on_failed`);
3. revive 1 opens a fresh session (the conversation is lost for nothing),
   or revive 2 resumes the old session (the one that keeps failing);
4. a fresh session's first prompt lacks the brief or a note sent earlier;
5. the cap is never reached (an agent revived for ever), is off by one, or
   resets when the agent's run changes;
6. a crash revive wakes the orchestrator (only a limit wait does);
7. past the cap the agent ends with no word of its restarts, or with two
   wakes or no `compose.note` item;
8. an `auth` failure is revived (it never clears by itself).

Each test owns one world of `artifacts/compose_revive.e2e.json`."""

from datetime import timedelta

import pytest

from switchboard.compose import agents as compose_agents
from switchboard.core import run_recovery
from tests.e2e.compose_harness import LIMIT, ComposeWorld, kinds
from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.m4r_harness import fence_labels

ARTIFACT = "compose_revive"
ACCOUNT = "claude-b"  # pinned: no other account to move to
NOTE = "NOTE-SENT-EARLIER: keep the login form"


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = ComposeWorld(tmp_path, monkeypatch)
    world.start()
    yield world
    world.stop()


# --- helpers ------------------------------------------------------------------


def pinned_agent(w: ComposeWorld) -> tuple[str, str, str]:
    """A composed task and its build agent, pinned to ACCOUNT and running
    its first turn: (task, agent, run id)."""
    t = w.open_composed("Revive", "Revive, tested")
    agent = w.spawn(t, account=ACCOUNT)
    run = w.call(w.core.get_run, w.agent(agent).run_id)
    assert run.account == ACCOUNT and run.status == "running", run
    assert run.session_id, "the fake reports a session at start"
    return t, agent, run.id


def fail(w: ComposeWorld, run_id: str, kind: str, detail: str) -> None:
    w.call(w.manager.failed, run_id, kind, detail)
    w.settle()


def waits(w: ComposeWorld, run_id: str) -> list[dict]:
    return [
        {"cause": e["cause"], "revive": e.get("revive")}
        for e in w.run_events(run_id, run_recovery.WAIT_EVENT)
    ]


def live(w: ComposeWorld, run_id: str) -> dict:
    run = w.call(w.core.get_run, run_id)
    has = w.manager.runtimes[run.runtime].has_session(run_id)
    return {"status": run.status, "session": has}


def crash_kinds(w: ComposeWorld, task_id: str) -> list[str]:
    return [
        r["kind"]
        for r in w.rows(
            "SELECT kind FROM events WHERE subject_type = 'task' AND subject_id = ?"
            " AND kind LIKE 'crash.%' ORDER BY id",
            task_id,
        )
    ]


def lines(w: ComposeWorld, t: str) -> list[str]:
    rows = w.rows(
        "SELECT text FROM notebook_entries WHERE task_id = ? AND author = 'core'"
        " ORDER BY seq",
        t,
    )
    return [r["text"] for r in rows]


def due_in(w: ComposeWorld, run_id: str) -> float:
    """Minutes from now until the run's wait is due, plus one."""
    until = w.manager._limit_waits[run_id]
    return (until - w.clock.now).total_seconds() / 60 + 1


def on_branch(w: ComposeWorld, agent: str) -> bool:
    import subprocess

    tree = w.worktree(agent)
    head = subprocess.run(
        ["git", "-C", str(tree), "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()  # fmt: skip
    return tree.is_dir() and head == w.agent(agent).branch


def revive_three_times(w: ComposeWorld) -> tuple[str, str, str, list[dict]]:
    """An unknown-reset limit (revive 1), then two connection crashes
    (revives 2 and 3), each resumed: (task, agent, run id, the prompts)."""
    t, agent, run_id = pinned_agent(w)
    sid = w.call(w.core.get_run, run_id).session_id
    # a note recorded for the agent's next first prompt, as message() keeps
    # one sent while the agent had no run
    w.call(w.core.record_task_event, agent, compose_agents.NOTE_EVENT, text=NOTE)
    start = len(w.prompts_for(run_id))
    fail(w, run_id, "rate_limit", LIMIT)
    assert w.agent(agent).state == "waiting"
    assert live(w, run_id) == {"status": "running", "session": False}
    w.tick(minutes=due_in(w, run_id))
    assert w.agent(agent).state == "running"
    for n, detail in ((2, "ClosedResourceError()"), (3, "CLIConnectionError('gone')")):
        woken = kinds(w, t)
        fail(w, run_id, "crash", detail)
        assert w.agent(agent).state == "waiting", n
        assert kinds(w, t) == woken, "a crash revive wakes nobody"
        w.tick(minutes=due_in(w, run_id))
        assert w.agent(agent).state == "running", n
        assert live(w, run_id) == {"status": "running", "session": True}, n
        w.agents.session_started(run_id, f"sess-revive-{n}")
    prompts = w.prompts_for(run_id)[start:]
    assert [p["how"] for p in prompts] == ["resume"] * 3
    assert prompts[0]["session_id"] == sid  # revive 1: the same session
    assert [p["session_id"] for p in prompts[1:]] == [None, None]  # fresh
    return t, agent, run_id, prompts


# --- scenarios ----------------------------------------------------------------


def test_resume_after_limit_no_crash(w):
    """A 429 with a known reset, then the SDK's crash read during the wait:
    the agent keeps waiting (no `crash.first`) and resumes its session at
    the reset, its worktree and branch intact."""
    _, agent, run_id = pinned_agent(w)
    sid = w.call(w.core.get_run, run_id).session_id
    reset = int((w.clock.now + timedelta(hours=1)).timestamp())
    fail(w, run_id, "rate_limit", f"usage limit reached|{reset}")
    fail(w, run_id, "crash", "ClosedResourceError()")
    waiting = {"agent": w.agent(agent).state, **live(w, run_id)}
    assert waiting == {"agent": "waiting", "status": "running", "session": False}
    assert crash_kinds(w, agent) == []
    assert waits(w, run_id) == [
        {"cause": "limit", "revive": None},
        {"cause": "crash_over_limit", "revive": None},
    ]
    start = len(w.prompts_for(run_id))
    w.tick(minutes=61)
    [resumed] = w.prompts_for(run_id)[start:]
    assert resumed["how"] == "resume" and resumed["session_id"] == sid
    after = {"agent": w.agent(agent).state, **live(w, run_id)}
    assert after == {"agent": "running", "status": "running", "session": True}
    assert on_branch(w, agent)
    w.record(
        "1 a crash during the limit wait waits on; the reset resumes the session",
        waiting=waiting,
        waits=waits(w, run_id),
        crashes=crash_kinds(w, agent),
        after=after,
        same_session=resumed["session_id"] == sid,
    )
    write_world_artifact(w, ARTIFACT, "resume_after_limit")


def test_revive_within_cap(w):
    """Three transient failures, three revives: revive 1 resumes the same
    session, revives 2 and 3 open fresh ones that restate the brief and the
    notes. The agent stays live throughout."""
    t, agent, run_id, prompts = revive_three_times(w)
    assert waits(w, run_id) == [
        {"cause": "limit", "revive": 1},
        {"cause": "crash", "revive": 2},
        {"cause": "crash", "revive": 3},
    ]
    assert prompts[0]["prompt"].startswith(run_recovery.CONTINUE)
    for p in prompts[1:]:
        assert "orchestrator_brief" in fence_labels(p["prompt"])
        assert NOTE in p["prompt"]
    restarts = [line for line in lines(w, t) if "restarts at" in line]
    assert [line.rsplit("(", 1)[1] for line in restarts] == [
        "revive 1 of 3)", "revive 2 of 3)", "revive 3 of 3)",
    ]  # fmt: skip
    assert crash_kinds(w, agent) == []
    assert w.agent(agent).state == "running"
    assert on_branch(w, agent)
    w.record(
        "1 three revives, each resumed; from the second a fresh session",
        waits=waits(w, run_id),
        sessions=["same" if p["session_id"] else "fresh" for p in prompts],
        fences=[fence_labels(p["prompt"]) for p in prompts],
        restarts=[line.split(": ", 1)[1] for line in restarts],
        state=w.agent(agent).state,
    )
    write_world_artifact(w, ARTIFACT, "within_cap")


def test_past_cap_falls_back(w):
    """A fourth transient failure ends the agent as today's path does, its
    line naming the restarts: one `compose.agent_failed` wake and one
    `compose.note` item for it."""
    t, agent, run_id, _ = revive_three_times(w)
    before = kinds(w, t).count("compose.agent_failed")
    fail(w, run_id, "crash", "ClosedResourceError()")
    assert w.agent(agent).state == "stopped"
    head = f"Agent {agent} failed: crash, restarted 3 times"
    [ended] = [line for line in lines(w, t) if line.startswith(head)]
    w.settle_wakes()
    assert kinds(w, t).count("compose.agent_failed") == before + 1
    items = w.rows(
        "SELECT a.event_kind FROM attention_items a JOIN notebook_entries n"
        " ON a.key = 'compose.note:' || n.id WHERE n.task_id = ?"
        " AND n.text LIKE '%restarted 3 times%'",
        t,
    )
    assert items == [{"event_kind": "compose.note"}]
    assert len(waits(w, run_id)) == 3, "no fourth revive"
    w.record(
        "1 past the cap the agent ends, its restarts named",
        state=w.agent(agent).state,
        line=ended.replace(agent, "<agent>"),
        failed_wakes=kinds(w, t).count("compose.agent_failed") - before,
        items=[i["event_kind"] for i in items],
    )
    write_world_artifact(w, ARTIFACT, "past_cap")


def test_auth_is_never_revived(w):
    """A login failure never clears by itself: the agent ends as today, with
    no limit wait."""
    t, agent, run_id = pinned_agent(w)
    fail(w, run_id, "auth", "Invalid API key")
    assert w.agent(agent).state == "stopped"
    assert waits(w, run_id) == []
    assert any(f"Agent {agent} failed: auth" in line for line in lines(w, t))
    assert not any("restarted" in line for line in lines(w, t))
    w.record(
        "1 auth ends the agent with no revive",
        state=w.agent(agent).state,
        waits=waits(w, run_id),
    )
    write_world_artifact(w, ARTIFACT, "auth")
