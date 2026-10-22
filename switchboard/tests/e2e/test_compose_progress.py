"""031 Task 10: `progress` and `read_task_notes` on a composed task (t_82
asks 5 and 6, B-R31), through the real orchestrator tools in user wakes.

Failure modes, written down before the code:
1. `progress` on a composed task raises NotFound (the stack-review branch),
   or answers as a delivery with an ETA a composed task cannot have;
2. an agent is missing, or its run's seconds and turns are another run's
   (or not None while it is queued);
3. `turns`, `turn_cap` or `waiting` (the armed wait, "paused" or None) is
   wrong, or the answer carries a summary or other worker text (the tool is
   ungated: Core's facts only);
4. the overview omits an open composed task, or lists a finished one;
5. `read_task_notes` does not list an agent's live notes as
   `<agent_id>/live/<name>`, lists them twice, goes deeper than one level,
   or reads a name it did not list;
6. the plan Task 3 kept (`kept/plans/<name>`) is not listed;
7. a note is returned unfenced (it is an agent's text).
"""

import json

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


def arm_wait(w: ComposeWorld, task_id: str) -> None:
    """An armed `wait_for(all_idle)` row, as Task 7's tool writes it."""

    def write() -> None:
        with w.core.tx():
            w.core.conn.execute(
                "INSERT INTO compose_waits (id, task_id, until, deadline,"
                " armed_by) VALUES (?, ?, 'all_idle', ?, 'orchestrator')",
                ("w_probe", task_id, "2026-10-22T13:00:00+00:00"),
            )

    w.call(write)


def test_progress_and_notes_of_a_composed_task(w, a):
    t, agent = approved_task(w, a)
    a.write_note(agent, ".switchboard/findings.md", FINDINGS)

    # 1-3: one composed task's progress
    p = call(w, "progress", {"task_id": t})
    assert p["kind"] == "composed" and p["task_id"] == t, p
    assert "eta_seconds" not in p and "typical_seconds" not in p, p
    assert p["turn_cap"] == records.MAX_TURNS and p["turns"] == 0, p
    assert p["waiting"] is None and p["paused"] is False, p
    [row] = p["agents"]
    assert row["agent_id"] == agent and row["capability"] == "build", row
    assert row["runtime"] == "claude" and row["state"] == "idle", row
    assert isinstance(row["seconds"], int) and isinstance(row["turns"], int), row
    assert FINDINGS.strip() not in json.dumps(p)  # Core's facts only
    arm_wait(w, t)
    waiting = call(w, "progress", {"task_id": t})["waiting"]
    assert waiting == {"until": "all_idle", "deadline": "2026-10-22T13:00:00+00:00"}
    w.record("1 progress of a composed task", progress=p, waiting=waiting)

    # 4: the overview lists it
    o = call(w, "progress", {})
    [listed] = [c for c in o["composed"] if c["task_id"] == t]
    assert o["composed_total"] >= 1, o
    assert listed["agents_live"] == 1 and listed["turn_cap"] == records.MAX_TURNS
    w.record("2 the overview lists open composed tasks", composed=o["composed"])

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
    w.write_artifact("compose_progress")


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
