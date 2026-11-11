"""076b end to end (spec 2026-11-11-076b-review-per-plan-task-design): with
the repo's `review.per_plan_task` on, Core reviews each plan task's pushed
head with a composed review agent before it opens the task's PR (013), on
the real daemon (WakeCostWorld, the fake runtimes and GitHub).

Ways it can fail, written before the code:
1. with the setting off anything changes (a reviewer spawns, a PR waits);
2. a PR opens before a review passed the task's head;
3. task A's approve opens task B's PR (or C's), or B's reviewer is not at
   B's own head;
4. a `changes` does not reach the task's own builder with its findings, or
   the builder's fix is not reviewed again at its new head;
5. past the round cap the task loops on, or the operator is asked twice;
6. a verdict that landed while Core did not act on it (a restart) leaves
   the task `reviewing` for good;
7. a reviewer that ends its turn with no verdict stalls the task: it is
   not nudged, nudged twice, never replaced, or replaced past the cap.
"""

import pytest

from switchboard.compose import plan_run
from tests.e2e.test_013_parallel_plan import (
    _stack_on_built,
    approved_plan,
    gh_pr,
    plan_rows,
    states,
    wait_state,
)
from tests.e2e.wakecost_harness import WakeCostWorld

ON = {"review": {"per_plan_task": True}}
FINDING = {"severity": "Important", "path": "app/api.py", "line": 2,
           "text": "login() accepts an empty password"}  # fmt: skip


def world(tmp_path, monkeypatch, *, on: bool = True, **settings) -> WakeCostWorld:
    w = WakeCostWorld(tmp_path, monkeypatch, max_parallel_builders=2)
    if on:
        w.edit_repo(**ON)
    if settings:
        w.edit_settings(**settings)
    w.start()
    _stack_on_built(w, True)  # 062: B and C start on A's open PR
    return w


@pytest.fixture
def w(tmp_path, monkeypatch):
    world_ = world(tmp_path, monkeypatch)
    yield world_
    world_.stop()


def reviewers(w: WakeCostWorld, t: str) -> list[dict]:
    return w.rows(
        "SELECT agent_id, checkout_ref, state, run_id FROM compose_agents"
        " WHERE task_id = ? AND capability = 'review' ORDER BY ordinal",
        t,
    )


def reviewer_at(w: WakeCostWorld, t: str, sha: str) -> str:
    """The review agent Core spawned at `sha`, once its run started."""

    def live() -> list[dict]:
        return [
            r for r in reviewers(w, t)
            if r["checkout_ref"] == sha and r["run_id"]
            and r["state"] not in ("stopped", "done")
        ]  # fmt: skip

    w.wait(lambda: bool(live()), f"a review agent at {sha[:12]}")
    w.settle()
    (r,) = live()
    return r["agent_id"]


def built_by(w: WakeCostWorld, t: str, key: str, files: dict[str, str]) -> str:
    """Task `key`'s builder commits `files` and ends its turn; its new head."""
    agent = plan_rows(w, t)[key]["agent_id"]
    sha = w.agents.commit(agent, files)
    w.agents.idle(agent, f"{key} done, tests pass")
    return sha


def give(w: WakeCostWorld, reviewer: str, kind: str, **body) -> None:
    said = w.agents.tool(
        reviewer, "verdict", {"kind": kind, "text": "Read it.", **body}
    )
    assert "reported to the orchestrator" in said, said
    w.agents.idle(reviewer, "Reviewed.")


def test_off_opens_each_pr_as_today(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, on=False)
    try:
        t, _ = approved_plan(w)
        wait_state(w, t, "A", "building")
        built_by(w, t, "A", {"app/schema.py": "TABLE = 'users'\n"})
        a = wait_state(w, t, "A", "built")
        assert gh_pr(w, a["pr_number"])["base"] == "main"
        assert reviewers(w, t) == []
        assert w.events(kind=plan_run.REVIEWING) == []
    finally:
        w.stop()


def test_a_review_per_task_before_its_pr(w):
    t, _ = approved_plan(w)
    wait_state(w, t, "A", "building")
    head_a = built_by(w, t, "A", {"app/schema.py": "TABLE = 'users'\n"})
    # 2 pushed, but no PR: a review agent at A's pushed head first
    a = wait_state(w, t, "A", "reviewing")
    assert a["pr_url"] is None and w.prs() == []
    assert w.remote_sha(f"sb/{t}-A") == head_a
    ra = reviewer_at(w, t, head_a)
    w.tick(seconds=60)
    assert states(w, t)["A"] == "reviewing"  # no PR while the review runs
    give(w, ra, "approve")
    a = wait_state(w, t, "A", "built")
    assert gh_pr(w, a["pr_number"])["base"] == "main"
    w.record("076b A: reviewed, then its PR", head=head_a, reviewer=ra)

    # 3 B and C start on A's open PR; each gets its own reviewer at its head
    wait_state(w, t, "B", "building")
    wait_state(w, t, "C", "building")
    head_b = built_by(w, t, "B", {"app/api.py": "def login(p):\n    return True\n"})
    head_c = built_by(w, t, "C", {"app/ui.py": "PAGE = 'login'\n"})
    wait_state(w, t, "B", "reviewing")
    wait_state(w, t, "C", "reviewing")
    rb, rc = reviewer_at(w, t, head_b), reviewer_at(w, t, head_c)
    assert len({ra, rb, rc}) == 3
    give(w, rc, "approve")  # C's approve opens C's PR, not B's
    wait_state(w, t, "C", "built")
    w.tick(seconds=60)
    assert states(w, t)["B"] == "reviewing"
    assert plan_rows(w, t)["B"]["pr_url"] is None

    # 4 changes: B's own builder gets the findings, fixes, a new review
    builder_b = plan_rows(w, t)["B"]["agent_id"]
    give(w, rb, "changes", findings=[FINDING])
    w.wait(lambda: any("empty password" in x for x in w.sent_texts(builder_b)),
           "B's builder told the findings")  # fmt: skip
    note = next(x for x in w.sent_texts(builder_b) if "empty password" in x)
    assert "Review round 1" in note and head_b[:7] in note, note
    builder_c = plan_rows(w, t)["C"]["agent_id"]
    assert not any("empty password" in x for x in w.sent_texts(builder_c))
    assert states(w, t)["B"] == "reviewing"
    fixed = built_by(w, t, "B", {"app/api.py": "def login(p):\n    return bool(p)\n"})
    rb2 = reviewer_at(w, t, fixed)
    assert rb2 != rb
    give(w, rb2, "approve")
    b = wait_state(w, t, "B", "built")
    assert w.remote_sha(b["branch"]) == fixed
    assert gh_pr(w, b["pr_number"])["base"] == f"sb/{t}-A"
    got = [(e["key"], e["head"]) for e in w.events(kind=plan_run.REVIEWING)]
    assert got == [("A", head_a), ("B", head_b), ("C", head_c), ("B", fixed)], got
    w.record("076b B and C: own reviewers, a changes round", states=states(w, t))


def test_past_the_round_cap_the_task_parks_and_asks_once(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, review={"github_rounds": 1})
    try:
        t, _ = approved_plan(w)
        wait_state(w, t, "A", "building")
        one = built_by(w, t, "A", {"app/schema.py": "TABLE = 1\n"})
        give(w, reviewer_at(w, t, one), "changes", findings=[FINDING])
        two = built_by(w, t, "A", {"app/schema.py": "TABLE = 2\n"})
        give(w, reviewer_at(w, t, two), "changes", findings=[FINDING])
        a = wait_state(w, t, "A", "failed")
        (why,) = w.rows("SELECT why FROM plan_tasks WHERE task_id = ? AND key = 'A'", t)
        assert "review rounds" in why["why"] and a["pr_url"] is None, (why, a)
        asked = w.rows(
            "SELECT body_json FROM workflow_questions WHERE body_json LIKE ?",
            "%plan task A%",
        )
        assert len(asked) == 1, asked
        builder = a["agent_id"]
        assert sum("Review round" in x for x in w.sent_texts(builder)) <= 1
        w.tick(seconds=120)
        assert states(w, t)["A"] == "failed" and w.prs() == []
        assert len(reviewers(w, t)) == 2
    finally:
        w.stop()


def test_recovery_rechecks_a_reviewing_task(w, monkeypatch):
    t, _ = approved_plan(w)
    wait_state(w, t, "A", "building")
    head = built_by(w, t, "A", {"app/schema.py": "TABLE = 'users'\n"})
    wait_state(w, t, "A", "reviewing")
    ra = reviewer_at(w, t, head)
    # 6 the verdict lands but Core never acts on it (the daemon went down)
    real = plan_run.on_review_idle
    monkeypatch.setattr(plan_run, "on_review_idle", lambda core, agent: None)
    give(w, ra, "approve")
    monkeypatch.setattr(plan_run, "on_review_idle", real)
    assert states(w, t)["A"] == "reviewing"
    w.restart()
    _stack_on_built(w, True)
    assert states(w, t)["A"] == "reviewing"
    w.tick(seconds=60)
    a = wait_state(w, t, "A", "built")
    assert gh_pr(w, a["pr_number"])["base"] == "main"
    assert len(reviewers(w, t)) == 1  # re-checked, not reviewed again
    w.record("076b recovery from reviewing", reviewer=ra)


NUDGE = "Give your verdict with the verdict tool."


def nudges(w: WakeCostWorld, reviewer: str) -> int:
    return sum(NUDGE in x for x in w.sent_texts(reviewer))


def test_a_silent_reviewer_is_nudged_replaced_then_parked(w):
    t, _ = approved_plan(w)
    wait_state(w, t, "A", "building")
    head = built_by(w, t, "A", {"app/schema.py": "TABLE = 'users'\n"})
    wait_state(w, t, "A", "reviewing")
    r1 = reviewer_at(w, t, head)
    # 7 its turn ends with no verdict: ONE nudge
    w.agents.idle(r1, "Looked around.")
    w.wait(lambda: nudges(w, r1) == 1, "the nudge")
    w.tick(seconds=60)  # the tick re-checks: no second nudge, no replacement
    assert nudges(w, r1) == 1 and len(reviewers(w, t)) == 1
    assert states(w, t)["A"] == "reviewing"
    # its next idle, still no verdict: spent, a replacement at the same head
    w.agents.idle(r1, "Still looking.")
    r2 = reviewer_at(w, t, head)
    assert r2 != r1 and nudges(w, r1) == 1
    assert {r["agent_id"]: r["state"] for r in reviewers(w, t)}[r1] == "stopped"
    # the replacement is silent twice too: past the cap, parked, asked once
    w.agents.idle(r2, "Hmm.")
    w.wait(lambda: nudges(w, r2) == 1, "the replacement's nudge")
    w.agents.idle(r2, "Hmm again.")
    a = wait_state(w, t, "A", "failed")
    (why,) = w.rows("SELECT why FROM plan_tasks WHERE task_id = ? AND key = 'A'", t)
    assert why["why"] == "parked: reviewer gave no verdict", why
    assert a["pr_url"] is None and w.prs() == []
    asked = w.rows(
        "SELECT body_json FROM workflow_questions WHERE body_json LIKE ?",
        "%plan task A%",
    )
    assert len(asked) == 1, asked
    w.tick(seconds=120)
    assert len(reviewers(w, t)) == 2 and states(w, t)["A"] == "failed"
    nb = w.notebook(t)
    for said in ("nudged to give its verdict", "replaced", "parked: reviewer"):
        assert said in nb, (said, nb)
    w.record("076b silent reviewer: nudged, replaced, parked", why=why["why"])
