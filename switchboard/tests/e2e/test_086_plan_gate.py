"""086 T1: the plan gate on the plan page. The web bar sends Core's existing
`approve`, `comment` and `stop`; Core is the guard, so the e2e asserts Core.

Written before the code, the ways it could fail (spec §1):

1. the operator approves v1 after v2 was asked: an old plan gets built;
2. a Telegram tap on v1's Approve does the same;
3. the refused approval writes something (an approval time, a notebook line);
4. the real approval of v2 is not recorded as the operator's;
5. "Request changes" (a comment) does not land as an open point.

`test_plan_gate_086` writes `plan_gate_086.e2e.json`.
"""

import pytest

from tests.e2e.compose_harness import PLAN, PLAN_PATH, ComposeWorld, acts_on_answers

PLAN2 = PLAN + "\n## Also\n\n- log out\n"


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = ComposeWorld(tmp_path, monkeypatch)
    world.start()
    yield world
    world.stop()


def ask_plan(w: ComposeWorld, t: str, agent: str, text: str) -> str:
    w.agents.commit_plan(agent, PLAN_PATH, text)
    got = w.brain_call(
        "request_plan_approval", {"task": t, "plan_ref": f"{agent}:{PLAN_PATH}"}
    )
    assert not got["is_error"], got
    return got["result"].removeprefix("approval asked: ")


def composed(w: ComposeWorld, t: str) -> dict:
    return w.rows("SELECT * FROM composed_tasks WHERE task_id = ?", t)[0]


def facts(w: ComposeWorld, t: str) -> dict:
    c = composed(w, t)
    p = w.api("GET", f"/api/tasks/{t}/plan").json()
    return {
        "approved_at_set": c["plan_approved_at"] is not None,
        "approved_by": c["plan_approved_by"],
        "plan_version": p["version"],
        "states": [v["state"] for v in p["versions"]],
        "asking": p["question_id"] is not None,
        "open_points": sum(
            1 for e in w.notebook(t).splitlines() if "Operator on the plan" in e
        ),
    }


def test_plan_gate_086(w):
    t, agent = w.composed_with_build_agent(w.agents)
    acts_on_answers(w, t, agent)
    q1 = ask_plan(w, t, agent, PLAN)
    w.record("1 v1 asked", **facts(w, t))

    # (5) "Request changes" on v1 lands as an open point and answers v1
    r = w.answer(q1, {"action": "comment", "text": "Split the session work"})
    assert r.status_code == 200, r.text
    after = facts(w, t)
    assert after["open_points"] == 1 and not after["approved_at_set"], after
    w.record("2 a comment on v1", after=after)

    # the orchestrator revises: v2 asked (one open question per task, so v1
    # is answered first)
    q2 = ask_plan(w, t, agent, PLAN2)
    assert q1 != q2
    base = facts(w, t)
    assert base["plan_version"] == 2 and base["asking"], base
    w.record("3 v2 asked", **base)

    # (1, 3) v1 approved over the API: refused, nothing written
    r = w.answer(q1, {"action": "approve"})
    assert r.status_code in (409, 422), r.text
    assert facts(w, t) == base
    w.record("4 v1 approved over the API", status=r.status_code, after=facts(w, t))

    # (2, 3) a Telegram tap on v1's Approve: refused, nothing written
    tap = w.tap(q1, "0")
    assert not tap.startswith("✓"), tap
    assert facts(w, t) == base
    w.record("5 Telegram tap on v1 Approve", answer=tap, after=facts(w, t))

    # (4) v2 approved: the operator's
    r = w.answer(q2, {"action": "approve"})
    assert r.status_code == 200, r.text
    done = facts(w, t)
    assert done["approved_at_set"] and done["approved_by"] == "operator", done
    w.record("6 v2 approved", after=done)
    w.write_artifact("plan_gate_086")
