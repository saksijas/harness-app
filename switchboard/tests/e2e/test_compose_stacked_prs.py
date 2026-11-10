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
from tests.e2e.m4_harness import SLUG, gh_calls, notices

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


def test_no_stack_in_an_eval_instance(w, tmp_path):
    from switchboard.compose import publish

    t, _ = stacked(w)  # pushed live; the capture is registered after
    cap = publish.ComposeCapture(tmp_path / "capture")
    w.call(lambda: publish.CAPTURES.__setitem__(w.core, cap))
    try:
        got = open_pr(w, t, branch=f"sb/{t}-api")
    finally:
        w.call(lambda: publish.CAPTURES.pop(w.core, None))
    assert got.refused and "not captured in an eval" in got.reason, got
    assert rows(w, t) == [] and cap.pr(t) is None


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
    # 067: only with compose.finish_accepts_draft off
    object.__setattr__(w.config.settings.compose, "finish_accepts_draft", False)
    t, _, one, two = two_prs(w, draft=True)
    got = finish(w, t, pr_urls=[one["url"], two["url"]])
    assert got.refused and "draft" in got.reason, got
    assert watches(w, t) == []


# 067 finish drafts
def test_a_draft_in_the_stack_finishes_by_default_and_stays_a_draft(w):
    assert w.config.settings.compose.finish_accepts_draft is True
    t, _, one, two = two_prs(w, draft=True)
    done = finish(w, t, pr_urls=[one["url"], two["url"]])
    assert not done.refused and done.result == "finished: PR verified", done
    ready = [n for n in notices(w) if n["text"].startswith("PRs ready")]
    assert len(ready) == 1, notices(w)
    full = w.call(
        lambda: w.core.conn.execute(
            "SELECT text FROM messages WHERE id = ?", (ready[0]["id"],)
        ).fetchone()["text"]
    )
    assert "mark it ready" in full, full
    assert len(watches(w, t)) == 2


# end 067


def test_a_stack_pr_on_the_wrong_base_is_not_finished(w):
    t, _, one, two = two_prs(w)
    state = w.gh_state()
    for row in state["prs"]:
        if row["number"] == two["number"]:
            row["base"] = "main"  # someone retargeted it by hand, early
    w.set_gh(**{k: v for k, v in state.items() if k != "calls"})
    got = finish(w, t, pr_urls=[one["url"], two["url"]])
    assert got.refused and f"base is main, not sb/{t}" in got.reason, got


# --- showing the stack --------------------------------------------------------------


def test_the_snapshot_index_and_detail_show_the_stack_in_order(w):
    from switchboard.compose import wakes
    from switchboard.core.snapshot import status_snapshot

    plain, _ = approved_task(w, w.agents, title="Plain")
    t, _, one, two = two_prs(w)
    a, b = one["number"], two["number"]
    snap = w.call(status_snapshot, w.core)
    assert snap["pr_stacks"] == [
        {"task_id": t, "prs": [f"#{a} sb/{t} → main", f"#{b} sb/{t}-api → sb/{t}"]}
    ]
    index = w.call(wakes._index, w.core)
    assert any(line.startswith(f"- {t} (") and f"PRs #{a} ← #{b}" in line
               for line in index), index  # fmt: skip
    assert not any("PRs #" in line for line in index if plain in line)
    detail = w.api("GET", f"/api/tasks/{t}").json()
    assert [(p["position"], p["number"], p["head"], p["base"]) for p in
            detail["pr_stack"]] == [(1, a, f"sb/{t}", "main"),
                                    (2, b, f"sb/{t}-api", f"sb/{t}")]  # fmt: skip
    assert detail["pr_stack"][0]["url"] == one["url"]
    assert detail["pr_stack"][0]["watch_state"] is None  # not finished yet
    assert "pr_stack" not in w.api("GET", f"/api/tasks/{plain}").json()
    done = finish(w, t, pr_urls=[one["url"], two["url"]])
    assert not done.refused, done
    after = w.api("GET", f"/api/tasks/{t}").json()["pr_stack"]
    assert [p["watch_state"] for p in after] == ["watching", "watching"]


# --- merging: the next PR is retargeted -------------------------------------------


def gh_read(w: ComposeWorld, pr: dict, state: str = "OPEN", **over) -> None:
    """The watcher's read of `pr` (a fake gh `pr_reads` row), like `w.merge`."""
    gh = w.gh_state()
    reads = gh.setdefault("pr_reads", {})
    reads[f"{SLUG}#{pr['number']}"] = {
        "number": pr["number"], "url": pr["url"], "state": state,
        "headRefOid": w.remote_sha(pr["head"]) or pr["headRefOid"],
        "baseRefName": pr["base"], "headRefName": pr["head"],
        "author": pr["author"], "isDraft": False, "isCrossRepository": False,
        "mergedAt": None, "issue_comments": [], "review_comments": [],
        "reviews": [], "checks": "none", **over,
    }  # fmt: skip
    w.set_gh(**{k: v for k, v in gh.items() if k != "calls"})


def finished_stack(w: ComposeWorld) -> tuple[str, dict, dict]:
    t, _, one, two = two_prs(w)
    done = finish(w, t, pr_urls=[one["url"], two["url"]])
    assert not done.refused, done
    gh_read(w, two)
    return t, one, two


def gh_base(w: ComposeWorld, pr: dict) -> str:
    return next(p["base"] for p in w.prs() if p["number"] == pr["number"])


def stack_lines(w: ComposeWorld) -> list[str]:
    return [n["text"] for n in notices(w) if "PR #" in n["text"]]


def test_a_stack_opens_finishes_merges_and_retargets(w):
    t, one, two = finished_stack(w)
    w.set_gh(pr_edit=True)
    w.merge(one)
    w.tick(seconds=60)
    assert gh_base(w, two) == "main"
    edits = gh_calls(w, "pr", "edit")
    assert edits == [["pr", "edit", str(two["number"]), f"--repo={SLUG}",
                      "--base=main"]]  # fmt: skip
    stack = rows(w, t)
    assert [r["base"] for r in stack] == ["main", "main"]
    assert watches(w, t) == [
        {"number": one["number"], "state": "stopped"},
        {"number": two["number"], "state": "watching"},
    ]
    moved = [x for x in stack_lines(w) if "now targets main" in x]
    assert len(moved) == 1 and "Core moved it" in moved[0], stack_lines(w)
    # the top PR is still watched: nothing of the task closed for the merge
    # (a newer interrupt replaces the task's older one, as for one PR)
    assert closed_for_merge(w, t) == [], closed_for_merge(w, t)
    # the top PR merges: nothing more is edited, the task's items close
    w.merge({**two, "base": "main"})
    w.tick(minutes=6)
    assert len(gh_calls(w, "pr", "edit")) == 1
    assert [x["state"] for x in watches(w, t)] == ["stopped", "stopped"]
    # 075 Task 1: each merge is unread news (never a push); what stays open
    # is the last merge's news, until the operator opens the task
    merged = w.rows(
        "SELECT id, decision FROM attention_items WHERE task_id = ?"
        " AND event_kind = 'pr.merged' ORDER BY created_at, rowid",
        t,
    )
    assert [m["decision"] for m in merged] == ["unread", "unread"]
    assert open_items(w, t) == [merged[-1]["id"]], open_items(w, t)
    assert "pr.merged" not in [i["event_kind"] for i in w.interrupts(t)]
    events = [
        {k: e.get(k) for k in ("kind", "number", "base_before", "base", "by")}
        for e in w.call(w.core.events_for, "task", t)
        if e["kind"].startswith("compose.pr_")
    ]
    w.record(
        "1 a stack of two PRs: opened, finished, merged, retargeted",
        stack=stack, events=events, edits=edits, notices=stack_lines(w),
        watches=watches(w, t),
    )  # fmt: skip
    w.write_artifact("compose_stacked_prs")


def open_items(w: ComposeWorld, t: str) -> list[str]:
    got = w.rows(
        "SELECT id FROM attention_items WHERE task_id = ? AND closed_at IS NULL", t
    )
    return [r["id"] for r in got]


def closed_for_merge(w: ComposeWorld, t: str) -> list[dict]:
    return [
        e
        for e in w.call(w.core.events_for, "task", t)
        if e["kind"] == "attention.closed" and e.get("why") == "pr merged"
    ]


def test_a_failed_retarget_asks_the_operator(w):
    t, one, two = finished_stack(w)  # no pr_edit: the fake refuses the edit
    w.merge(one)
    w.tick(seconds=60)
    assert gh_base(w, two) == f"sb/{t}"
    assert rows(w, t)[1]["base"] == f"sb/{t}"
    by_hand = [x for x in stack_lines(w) if x.startswith("Retarget PR")]
    assert len(by_hand) == 1 and "by hand" in by_hand[0], stack_lines(w)


def test_github_retargeted_it_already(w):
    t, one, two = finished_stack(w)
    w.set_gh(pr_edit=True)
    gh_read(w, two, baseRefName="main")  # the merged head branch was deleted
    w.merge(one)
    w.tick(seconds=60)
    assert gh_calls(w, "pr", "edit") == []
    assert rows(w, t)[1]["base"] == "main"
    assert any("GitHub moved it" in x for x in stack_lines(w)), stack_lines(w)


def test_a_failed_read_before_the_edit_retargets_on_a_later_pass(w):
    """Review M1: the read of the next PR fails (twice: whichever of the
    merge hook and the next PR's own pass comes first) before any edit. No
    "edit failed" or "by hand" text, the row keeps its base, a pending
    retarget is recorded, and the next PR's later pass retargets it."""
    from switchboard.compose import finish as compose_finish

    t, one, two = finished_stack(w)
    w.set_gh(pr_edit=True, view_faults={str(two["number"]): 2})
    w.merge(one)
    w.tick(seconds=60)
    assert gh_calls(w, "pr", "edit") == []
    assert not [x for x in stack_lines(w) if "edit failed" in x or "by hand" in x]
    assert rows(w, t)[1]["base"] == f"sb/{t}"
    pending = [
        e
        for e in w.call(w.core.events_for, "task", t)
        if e["kind"] == "compose.pr_retarget_pending"
    ]
    assert len(pending) == 1 and pending[0]["number"] == two["number"], pending
    w.tick(minutes=16)  # the next PR's watch backs off, then passes
    assert gh_base(w, two) == "main" and rows(w, t)[1]["base"] == "main"
    assert len(gh_calls(w, "pr", "edit")) == 1
    moved = [x for x in stack_lines(w) if "now targets main" in x]
    assert len(moved) == 1, stack_lines(w)
    assert not [x for x in stack_lines(w) if "edit failed" in x or "by hand" in x]
    assert w.call(compose_finish.unfinished, w.core) == []


def test_a_hand_watched_stack_pr_still_gets_the_tasks_watch(w):
    """Review M2: the operator watched the top PR by hand (no task) before
    finish: the task's watch of it still exists, and the task is not
    unfinished, before or after a restart."""
    from switchboard.compose import finish as compose_finish
    from switchboard.prwatch import actions

    t, _, one, two = two_prs(w)
    settings = w.manager.config.settings.pr_watch
    manual, created = w.call(actions.watch, w.core, settings, two["url"])
    assert created and manual.task_id is None
    done = finish(w, t, pr_urls=[one["url"], two["url"]])
    assert not done.refused, done
    assert [(x["number"], x["state"]) for x in watches(w, t)] == [
        (one["number"], "watching"),
        (two["number"], "watching"),
    ]
    live = w.rows("SELECT id FROM pr_watches WHERE state != 'stopped'")
    assert len(live) == 2  # one watch per PR: the hand watch is the task's now
    assert w.call(compose_finish.unfinished, w.core) == []
    w.restart()
    w.settle()
    assert w.call(compose_finish.unfinished, w.core) == []
    assert len(watches(w, t)) == 2


def test_a_lower_pr_closed_unmerged_is_not_retargeted(w):
    t, one, _ = finished_stack(w)
    w.set_gh(pr_edit=True)
    gh_read(w, one, state="CLOSED")
    w.tick(seconds=60)
    assert gh_calls(w, "pr", "edit") == []
    assert rows(w, t)[1]["base"] == f"sb/{t}"
    closed = [x for x in stack_lines(w) if "closed without merging" in x]
    assert any(f"still targets sb/{t}" in x for x in closed), stack_lines(w)


def second_agent(w: ComposeWorld, t: str) -> str:
    got = w.spawn_quiet(t, "build", "claude")
    assert not got.get("is_error"), got
    agent = json.loads(got["content"][0]["text"])["agent_id"]
    w.add_ref("agents", agent)
    run_id = w.call(records.agent, w.core, agent).run_id
    w.call(w.manager.turn_finished, run_id, "")
    w.settle()
    return agent
