"""stacked PRs (spec 2026-10-29-stacked-prs): a composed task opens a stack
of PRs, each on the one below it, finishes with the whole stack, and Core
watches every PR and retargets the next one when a lower one merges.

Failure modes, written down before the code:
1. a PR from a head this task never pushed, another task's branch, the
   default branch, or a branch outside `sb/<task>-<name>`;
2. a base outside the stack or out of order (a tree, a cycle, a PR into
   another task's branch);
3. the plan check made only at the bottom head, so an upper head without the
   approved plan is published on a worker wake;
4. a second PR for one head; two `open_pr` calls at once make two rows at
   one position;
5. composed_tasks.pr_url/pr_number moved off the bottom PR;
6. a head not stacked on its base (the base moved past it) is opened;
7. a stack on a task that continues an adopted PR (B-R28), or in an eval
   instance (the capture records one PR per task);
8. `finish` verifies one PR and leaves others unverified or unwatched; a
   draft in the middle passes; a single `pr_url` for a two-PR stack passes;
9. the first merge closes the task's attention items or stops the other
   watches;
10. the retarget edits a PR outside the stack, runs twice, or reports success
    when GitHub kept the old base; a failure is silent;
11. the status snapshot or the task detail misses the stack's order, or
    changes shape for a task without a stack.

`test_a_stack_opens_finishes_merges_and_retargets` writes
`compose_stacked_prs.e2e.json`.
"""

import json

import pytest

from switchboard.compose import records
from tests.e2e.compose_harness import ComposeWorld, approved_task, outcome
from tests.e2e.m4_harness import notices

CODE = "def login():\n    return True\n"
API = "def api():\n    return 1\n"
UI = "def ui():\n    return 2\n"


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = ComposeWorld(tmp_path, monkeypatch)
    world.start()
    yield world
    world.stop()


def push(w: ComposeWorld, t: str, agent: str, target: str | None = None) -> None:
    args = {"task": t, "agent_id": agent}
    if target is not None:
        args["target_branch"] = target
    got = outcome(w.brain_task_wake(t, calls=[("push_branch", args)]))
    assert not got.refused and got.status == "pushed", got


def open_pr(w: ComposeWorld, t: str, **extra) -> object:
    args = {"task": t, "title": extra.pop("title", "Login"), "body": "b", **extra}
    return outcome(w.brain_task_wake(t, calls=[("open_pr", args)]))


def stacked(w: ComposeWorld) -> tuple[str, str]:
    """An approved task whose agent pushed `sb/<t>` and then, one commit on,
    `sb/<t>-api`: (task, agent)."""
    a = w.agents
    t, agent = approved_task(w, a)
    a.commit(agent, {"app/login.py": CODE})
    push(w, t, agent)
    a.commit(agent, {"app/api.py": API})
    push(w, t, agent, f"sb/{t}-api")
    return t, agent


def rows(w: ComposeWorld, t: str) -> list[dict]:
    return w.rows(
        "SELECT position, head, base, number, draft FROM compose_prs"
        " WHERE task_id = ? ORDER BY position",
        t,
    )


# --- opening ----------------------------------------------------------------------


def test_open_pr_stacks_each_pr_on_the_one_below(w):
    t, _ = stacked(w)
    one = open_pr(w, t)
    assert not one.refused, one
    assert one.result == {
        "number": one.result["number"], "url": one.result["url"],
        "position": 1, "branch": f"sb/{t}", "base": "main",
    }  # fmt: skip
    two = open_pr(w, t, branch=f"sb/{t}-api", title="API", draft=True)
    assert not two.refused, two
    assert (two.result["position"], two.result["base"]) == (2, f"sb/{t}")
    prs = {p["number"]: p for p in w.prs()}
    assert prs[two.result["number"]]["base"] == f"sb/{t}"
    assert prs[two.result["number"]]["isDraft"] is True
    assert rows(w, t) == [
        {"position": 1, "head": f"sb/{t}", "base": "main",
         "number": one.result["number"], "draft": 0},
        {"position": 2, "head": f"sb/{t}-api", "base": f"sb/{t}",
         "number": two.result["number"], "draft": 1},
    ]  # fmt: skip
    c = w.call(records.get, w.core, t)
    assert (c.pr_number, c.pr_url) == (one.result["number"], one.result["url"])


def test_open_pr_refusals(w):
    t, agent = stacked(w)
    other, _ = approved_task(w, w.agents, title="Other")
    got = {}
    got["unpushed head"] = open_pr(w, t, branch=f"sb/{t}-ui")
    got["another task's branch"] = open_pr(w, t, branch=f"sb/{other}")
    got["the default branch"] = open_pr(w, t, branch="main")
    got["a base off the stack"] = open_pr(w, t, base=f"sb/{t}-api")
    assert not open_pr(w, t).refused
    got["the same head again"] = open_pr(w, t)
    got["a base that is not the top"] = open_pr(w, t, branch=f"sb/{t}-api", base="main")
    # the task branch moves past sb/<t>-api: that head is no longer on its base
    w.agents.commit(agent, {"app/login.py": CODE + "# more\n"})
    push(w, t, agent)
    got["a head not stacked on its base"] = open_pr(w, t, branch=f"sb/{t}-api")
    for why, o in got.items():
        assert o.refused, (why, o)
    reasons = {k: o.reason for k, o in got.items()}
    assert "push_branch" in reasons["unpushed head"]
    assert f"sb/{t}-<name>" in reasons["another task's branch"]
    assert f"sb/{t}-<name>" in reasons["the default branch"]
    assert "base must be main" in reasons["a base off the stack"]
    assert "already" in reasons["the same head again"]
    assert f"base must be sb/{t}" in reasons["a base that is not the top"]
    assert "not stacked" in reasons["a head not stacked on its base"]
    assert len(rows(w, t)) == 1
    w.record("refusals", **reasons)


def test_two_open_prs_at_once_make_one_row_per_position(w):
    t, _ = stacked(w)
    a, b = w.concurrently(
        ("open_pr", {"task": t, "title": "x", "body": "b"}),
        ("open_pr", {"task": t, "title": "y", "body": "b"}),
    )
    assert sorted([a.refused, b.refused]) == [False, True], (a, b)
    assert [r["position"] for r in rows(w, t)] == [1]


def test_no_stack_on_an_adopted_pr(w):
    pr = w.gh_open_pr(head="feature/login")
    got = w.brain_user_wake(
        "compose on it",
        calls=[("open_task", {"repo": "app", "title": "Finish login", "goal": "g",
                              "target": {"pr": f"app#{pr.number}"}})],
    )  # fmt: skip
    assert not got["is_error"], got
    t = json.loads(got["result"])["task_id"]
    refused = w.brain_user_wake(
        f"stack on {t}",
        [("open_pr", {"task": t, "title": "x", "body": "b", "branch": f"sb/{t}-api"})],
    )
    assert refused["is_error"]
    assert f"this task continues PR #{pr.number}" in refused["result"]
    assert rows(w, t) == []


def test_the_plan_check_runs_at_every_head(w):
    a = w.agents
    t, agent = approved_task(w, a)
    a.commit(agent, {"app/login.py": CODE})
    push(w, t, agent)
    assert not open_pr(w, t).refused
    # a second build agent, from main: its history lacks the approved plan.
    # The operator's own message pushes it (no plan check there); a worker
    # wake's open_pr is refused at that head.
    raw = second_agent(w, t)
    a.commit(raw, {"app/raw.py": UI})
    got = w.brain_user_wake(
        f"push {raw}",
        calls=[("push_branch", {"task": t, "agent_id": raw,
                                "target_branch": f"sb/{t}-raw"})],
    )  # fmt: skip
    assert not got["is_error"], got
    got = open_pr(w, t, branch=f"sb/{t}-raw")
    assert got.refused and "plan" in got.reason, got
    assert len(rows(w, t)) == 1


# --- finishing ----------------------------------------------------------------------


def two_prs(w: ComposeWorld, **second) -> tuple[str, str, dict, dict]:
    """`stacked` with both PRs open: (task, agent, bottom, top) as GitHub's rows."""
    t, agent = stacked(w)
    one = open_pr(w, t)
    two = open_pr(w, t, branch=f"sb/{t}-api", title="API", **second)
    assert not one.refused and not two.refused, (one, two)
    prs = {p["number"]: p for p in w.prs()}
    return t, agent, prs[one.result["number"]], prs[two.result["number"]]


def finish(w: ComposeWorld, t: str, **args) -> object:
    call = ("finish", {"task": t, "outcome": "pr", **args})
    return outcome(w.brain_task_wake(t, calls=[call]))


def watches(w: ComposeWorld, t: str) -> list[dict]:
    return w.rows(
        "SELECT number, state FROM pr_watches WHERE task_id = ? ORDER BY number", t
    )


def test_finish_takes_the_whole_stack_in_order(w):
    t, _, one, two = two_prs(w)
    got = {
        "one url": finish(w, t, pr_url=one["url"]),
        "out of order": finish(w, t, pr_urls=[two["url"], one["url"]]),
        "only the top": finish(w, t, pr_urls=[two["url"]]),
    }
    for why, o in got.items():
        assert o.refused and one["url"] in o.reason and two["url"] in o.reason, (why, o)
    assert w.task(t)["status"] != "done"
    done = finish(w, t, pr_urls=[one["url"], two["url"]])
    assert not done.refused and done.result == "finished: PR verified", done
    c = w.call(records.get, w.core, t)
    assert (c.finished_outcome, c.pr_number, c.pr_url) == (
        "pr",
        one["number"],
        one["url"],
    )
    assert watches(w, t) == [
        {"number": one["number"], "state": "watching"},
        {"number": two["number"], "state": "watching"},
    ]
    ready = [n for n in notices(w) if n["text"].startswith("PRs ready")]
    assert len(ready) == 1, notices(w)


def test_a_draft_in_the_stack_is_not_finished(w):
    t, _, one, two = two_prs(w, draft=True)
    got = finish(w, t, pr_urls=[one["url"], two["url"]])
    assert got.refused and "draft" in got.reason, got
    assert watches(w, t) == []


def test_a_stack_pr_on_the_wrong_base_is_not_finished(w):
    t, _, one, two = two_prs(w)
    state = w.gh_state()
    for row in state["prs"]:
        if row["number"] == two["number"]:
            row["base"] = "main"  # someone retargeted it by hand, early
    w.set_gh(**{k: v for k, v in state.items() if k != "calls"})
    got = finish(w, t, pr_urls=[one["url"], two["url"]])
    assert got.refused and f"base is main, not sb/{t}" in got.reason, got


def second_agent(w: ComposeWorld, t: str) -> str:
    got = w.spawn_quiet(t, "build", "claude")
    assert not got.get("is_error"), got
    agent = json.loads(got["content"][0]["text"])["agent_id"]
    w.add_ref("agents", agent)
    run_id = w.call(records.agent, w.core, agent).run_id
    w.call(w.manager.turn_finished, run_id, "")
    w.settle()
    return agent
