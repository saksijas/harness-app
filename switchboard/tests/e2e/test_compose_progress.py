"""031 Task 10: `progress` and `read_task_notes` on a composed task (t_82
asks 5 and 6, B-R31), through the real orchestrator tools in user wakes.

Failure modes, written down before the code:
1. `progress` on a composed task raises NotFound (the stack-review branch),
   or answers as a delivery with an ETA a composed task cannot have;
2. an agent is missing, or its run's seconds and turns are another run's
   (or not None while it is queued);
3. `turns`, `turn_cap`, `paused` or `waiting` (the armed wait, "paused"
   while paused, the wait again once resumed, or None) is
   wrong, or the answer carries a summary or other worker text (the tool is
   ungated: Core's facts only);
4. the overview omits an open composed task, lists a finished one, or
   lists a composed agent's run among the manual runs;
5. `read_task_notes` does not list an agent's live notes as
   `<agent_id>/live/<name>`, lists them twice, goes deeper than one level,
   or reads a name it did not list, or loses an agent's live notes when
   only its run knows its worktree;
6. the plan Task 3 kept (`kept/plans/<name>`) is not listed;
7. a note is returned unfenced (it is an agent's text).
"""

import json
from pathlib import Path

import pytest

from switchboard.compose import records
from tests.e2e.compose_harness import ComposeAgents, ComposeWorld, approved_task

FINDINGS = "f: the login form posts to /session\n"


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = ComposeWorld(tmp_path, monkeypatch)
    world.start()
    yield world
    world.stop()


@pytest.fixture
def a(w) -> ComposeAgents:
    return w.agents


def call(w: ComposeWorld, tool: str, args: dict) -> dict:
    got = w.brain_call(tool, args)
    assert not got["is_error"], got
    return json.loads(got["result"])


def test_progress_and_notes_of_a_composed_task(w, a):
    t, agent = approved_task(w, a)
    a.write_note(agent, ".switchboard/findings.md", FINDINGS)

    # 1-3: one composed task's progress
    p = call(w, "progress", {"task_id": t})
    assert p["kind"] == "composed" and p["task_id"] == t, p
    assert "eta_seconds" not in p and "typical_seconds" not in p, p
    c = w.call(records.get, w.core, t)  # Core's own counter (031 Task 8)
    assert p["turn_cap"] == c.turn_cap == records.MAX_TURNS, p
    assert p["turns"] == c.turns, p
    # the armed wait (031 Task 8 arms all_idle when a turn leaves live agents)
    wait = w.call(records.armed_wait, w.core, t)
    want = None if wait is None else {"until": wait.until, "deadline": wait.deadline}
    assert p["waiting"] == want and p["paused"] is False, p
    [row] = p["agents"]
    assert row["agent_id"] == agent and row["capability"] == "build", row
    state = w.call(records.agent, w.core, agent).state  # Core's own row
    assert row["runtime"] == "claude" and row["state"] == state, row
    assert isinstance(row["seconds"], int) and isinstance(row["turns"], int), row
    assert FINDINGS.strip() not in json.dumps(p)  # Core's facts only
    assert want is not None and want["until"] == "all_idle", want
    w.record("1 progress of a composed task", progress=p)

    # 4: the overview lists it
    o = call(w, "progress", {})
    [listed] = [c for c in o["composed"] if c["task_id"] == t]
    assert o["composed_total"] >= 1, o
    assert listed["agents_live"] == 1 and listed["turn_cap"] == records.MAX_TURNS
    # the agent's own run is live, and listed under `composed`, never `runs`
    run = w.call(w.core.get_run, w.call(records.agent, w.core, agent).run_id)
    assert run.status in ("running", "waiting", "idle"), run.status
    assert agent not in {r["task_id"] for r in o["runs"]}, o["runs"]
    w.record(
        "2 the overview lists open composed tasks, not their agents' runs",
        composed=o["composed"],
        runs=[r["task_id"] for r in o["runs"]],
    )

    # 5-7: the task's notes, its agent's one level down, the kept plan
    docs = call(w, "read_task_notes", {"task_id": t})
    names = [d["name"] for d in docs["docs"]]
    assert names.count(f"{agent}/live/findings.md") == 1, names
    assert any(n.startswith("kept/plans/") for n in names), names
    # one level only: no name carries two task ids
    assert all(sum(x.startswith("t_") for x in n.split("/")) <= 1 for n in names)
    name = f"{agent}/live/findings.md"
    read = call(w, "read_task_notes", {"task_id": t, "name": name})
    assert read["text"].startswith("<<<DATA task_notes_untrusted:"), read["text"]
    assert FINDINGS.strip() in read["text"]
    missing = w.brain_call(
        "read_task_notes", {"task_id": t, "name": f"{agent}/../findings.md"}
    )
    assert missing["is_error"], missing
    w.record(
        "3 read_task_notes lists the agent's notes and the kept plan",
        names=names,
        read=read,
        unknown_name=missing["result"],
    )

    # 8: a child with no worktree on record: its notes come from its run's
    w.call(_forget_worktree, w, agent)
    assert w.call(w.core.get_task, agent).worktree is None
    assert run.worktree and Path(run.worktree).is_dir(), run.worktree
    names = [d["name"] for d in call(w, "read_task_notes", {"task_id": t})["docs"]]
    assert names.count(name) == 1, names
    again = call(w, "read_task_notes", {"task_id": t, "name": name})
    assert FINDINGS.strip() in again["text"], again
    w.record("4 no worktree on the child: read from its run's", names=names)

    # 9: paused, then resumed (the real tools, on the operator's message)
    got = w.brain_call("pause_delivery", {"task_id": t})
    assert not got["is_error"], got
    paused = call(w, "progress", {"task_id": t})
    assert paused["paused"] is True and paused["waiting"] == "paused", paused
    got = w.brain_call("resume_delivery", {"task_id": t})
    assert not got["is_error"], got
    resumed = call(w, "progress", {"task_id": t})
    wait = w.call(records.armed_wait, w.core, t)
    assert wait is not None and resumed["paused"] is False, resumed
    assert resumed["waiting"] == {"until": wait.until, "deadline": wait.deadline}
    w.record(
        "5 pause and resume",
        paused={k: paused[k] for k in ("paused", "waiting")},
        resumed={k: resumed[k] for k in ("paused", "waiting")},
    )

    # 10: a finished task leaves the overview
    before = call(w, "progress", {})["composed_total"]
    got = w.brain_user_wake(
        f"cancel {t}", calls=[("finish", {"task": t, "outcome": "cancelled"})]
    )
    assert not got["is_error"], got
    after = call(w, "progress", {})
    assert t not in {c["task_id"] for c in after["composed"]}, after["composed"]
    assert after["composed_total"] == before - 1, (before, after)
    w.record(
        "6 a cancelled task leaves the overview",
        composed_total=[before, after["composed_total"]],
    )
    w.write_artifact("compose_progress")


def _forget_worktree(w: ComposeWorld, agent_id: str) -> None:
    """The child task's worktree column cleared (the run keeps its own)."""
    with w.core.tx():
        w.core.conn.execute(
            "UPDATE tasks SET worktree = NULL WHERE id = ?", (agent_id,)
        )


def test_a_queued_agent_has_no_run_facts(w, a):
    t, agent = w.composed_with_build_agent(a)
    queued = w.seed_agent(t, "read", "claude")
    w.call(_set_queued, w, queued)
    rows = {r["agent_id"]: r for r in call(w, "progress", {"task_id": t})["agents"]}
    assert list(rows) == [agent, queued]  # ordinal order
    assert (rows[queued]["seconds"], rows[queued]["turns"]) == (None, None)
    assert rows[agent]["seconds"] is not None


def _set_queued(w: ComposeWorld, agent_id: str) -> None:
    with w.core.tx():
        records.set_agent_state_tx(w.core, agent_id, "queued")
