"""013: Core runs an approved plan's tasks in parallel (spec
2026-11-04-013), with the 057 wake defaults on (WakeCostWorld).

The world: a plan of four tasks, B and C on A, D on B.

Ways it could fail, written down before the code:
1. B or C starts before A is approved, or D before B; or a ready task waits
   for a whole "wave" instead of its own dependency;
2. more builders run than `compose.max_parallel_builders` allows;
3. with no account to run on, something starts anyway, or every tick writes
   another status line;
4. a squash merge of A leaves B's and C's PRs carrying A's commits again
   (no --onto), or the restacked heads fail the plan check because the
   plan commit is only in A's squashed history;
5. the orchestrator is woken per task start, build or approval (057);
6. the end is never told, or `finish` refuses the merged PR of A.
"""

import json
import subprocess

import pytest

from switchboard.compose import plan_graph, records
from tests.e2e.compose_harness import PLAN_PATH, Rule, outcome
from tests.e2e.m4_harness import SLUG
from tests.e2e.wakecost_harness import WakeCostWorld

FOUR = (
    "# Login in four parts\n\nA first, then B and C, then D.\n\n"
    "```switchboard-tasks\n"
    "- key: A\n  title: Schema\n  brief: Add the users table.\n"
    "- key: B\n  title: API\n  brief: Add the login API.\n  depends_on: [A]\n"
    "- key: C\n  title: UI\n  brief: Add the login page.\n  depends_on: [A]\n"
    "- key: D\n  title: Docs\n  brief: Document the API.\n  depends_on: [B]\n"
    "```\n"
)


def make(tmp_path, monkeypatch, cap: int = 2) -> WakeCostWorld:
    w = WakeCostWorld(tmp_path, monkeypatch, max_parallel_builders=cap)
    w.start()
    return w


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = make(tmp_path, monkeypatch)
    yield world
    world.stop()


def plan_rows(w: WakeCostWorld, t: str) -> dict[str, dict]:
    rows = w.rows(
        "SELECT key, state, agent_id, base_sha, landed_sha, branch, pr_url,"
        " pr_number FROM plan_tasks WHERE task_id = ? ORDER BY ordinal",
        t,
    )
    return {r["key"]: r for r in rows}


def states(w: WakeCostWorld, t: str) -> dict[str, str]:
    return {k: r["state"] for k, r in plan_rows(w, t).items()}


def asked_plan(w: WakeCostWorld, text: str = FOUR) -> str:
    """A composed task whose planner committed `text` and asked for it."""
    t, planner = w.composed_with_build_agent(w.agents, title="Login in four")
    w.agents.commit_plan(planner, PLAN_PATH, text)
    got = w.brain_user_wake(
        f"plan of {t}",
        calls=[
            ("request_plan_approval", {"task": t, "plan_ref": f"{planner}:{PLAN_PATH}"})
        ],
    )
    assert not got["is_error"], got
    return t


def approve(w: WakeCostWorld, t: str) -> None:
    assert w.tap_label(t, "Approve") == "✓ Approve"
    w.settle()


def approved_plan(w: WakeCostWorld, text: str = FOUR) -> tuple[str, str]:
    t = asked_plan(w, text)
    approve(w, t)
    return t, ""


def wait_state(w: WakeCostWorld, t: str, key: str, state: str) -> dict:
    def there() -> bool:
        row = plan_rows(w, t).get(key) or {}
        return row.get("state") == state and (
            state != "building" or row.get("agent_id") is not None
        )

    w.wait(there, f"plan task {key} {state}")
    w.settle()
    return plan_rows(w, t)[key]


def build(w: WakeCostWorld, t: str, key: str, files: dict[str, str]) -> dict:
    """Task `key`'s builder commits `files` and ends its turn: Core pushes it
    and opens its PR."""
    agent = plan_rows(w, t)[key]["agent_id"]
    w.agents.commit(agent, files)
    w.agents.idle(agent, f"{key} done, tests pass")
    return wait_state(w, t, key, "built")


def gh_pr(w: WakeCostWorld, number: int) -> dict:
    return next(p for p in w.prs() if p["number"] == number)


def approve_on_github(w: WakeCostWorld, row: dict) -> None:
    pr = gh_pr(w, row["pr_number"])
    gh = w.gh_state()
    gh.setdefault("pr_reads", {})[f"{SLUG}#{pr['number']}"] = {
        "number": pr["number"], "url": pr["url"], "state": "OPEN",
        "headRefOid": w.remote_sha(pr["head"]), "baseRefName": pr["base"],
        "headRefName": pr["head"], "author": pr["author"], "isDraft": False,
        "isCrossRepository": False, "mergedAt": None, "issue_comments": [],
        "review_comments": [], "checks": "none",
        "reviews": [{
            "gh_id": 900 + pr["number"], "author": "operator",
            "association": "OWNER", "body": "LGTM",
            "created_at": "2026-11-04T10:00:00Z", "commit_id": "c" * 40,
            "review_state": "APPROVED",
        }],
    }  # fmt: skip
    w.set_gh(**{k: v for k, v in gh.items() if k != "calls"})
    passes(w, row, "approved")


def passes(w: WakeCostWorld, row: dict, state: str, minutes: int = 30) -> None:
    """The clock runs (a minute a step) until the PR's watch has seen it."""
    for _ in range(minutes):
        got = w.rows("SELECT state FROM plan_tasks WHERE pr_url = ?", row["pr_url"])
        if got and got[0]["state"] == state:
            return
        w.tick(minutes=1)
    raise AssertionError(f"PR {row['pr_url']} never read as {state}")


def bare(w: WakeCostWorld, *args: str) -> str:
    return subprocess.run(
        ["git", "--git-dir", str(w.bare), "-c", "user.email=o@o", "-c",
         "user.name=operator", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()  # fmt: skip


def squash_merge(w: WakeCostWorld, row: dict) -> str:
    """GitHub squash-merges the PR: one new commit on main with its head's
    tree; the PR reads MERGED. The new main tip."""
    head = w.remote_sha(row["branch"])
    main = w.remote_sha("main")
    sha = bare(w, "commit-tree", f"{head}^{{tree}}", "-p", str(main), "-m", "A (#1)")
    bare(w, "update-ref", "refs/heads/main", sha)
    w.merge(gh_pr(w, row["pr_number"]))
    passes(w, row, "merged")
    return sha


def wake_kinds(w: WakeCostWorld, t: str) -> list[str]:
    return [e["wake_kind"] for e in w.wake_events(t)]


def _stack_on_built(w: WakeCostWorld, on: bool) -> None:
    """062: the plan's dependents start on a built (PR open) dependency."""
    object.__setattr__(w.config.settings, "plan_stack_on_built", on)


def test_four_tasks_run_as_their_dependencies_allow(w):
    _stack_on_built(w, False)  # 062: this test is the wait-for-approval path
    t, _ = approved_plan(w)
    # A runs alone: B and C wait for A's approval, D for B's
    a = wait_state(w, t, "A", "building")
    assert states(w, t) == {"A": "building", "B": "pending", "C": "pending",
                            "D": "pending"}  # fmt: skip
    assert wake_kinds(w, t) == ["compose.answered"]  # the approval, only
    a = build(w, t, "A", {"app/schema.py": "TABLE = 'users'\n"})
    assert a["branch"] == f"sb/{t}-A"
    assert gh_pr(w, a["pr_number"])["base"] == "main"
    assert states(w, t)["B"] == "pending"  # built is not approved
    # A approved on GitHub: B and C start at once, on A's pushed tip
    approve_on_github(w, a)
    wait_state(w, t, "B", "building")
    c = wait_state(w, t, "C", "building")
    assert states(w, t) == {"A": "approved", "B": "building", "C": "building",
                            "D": "pending"}  # fmt: skip
    assert c["base_sha"] == w.remote_sha(f"sb/{t}-A")
    # A squash-merges while B and C build: each is restacked before its push
    landed = squash_merge(w, a)
    assert plan_rows(w, t)["A"]["landed_sha"] == landed
    b = build(w, t, "B", {"app/api.py": "def login():\n    return True\n"})
    c = build(w, t, "C", {"app/ui.py": "PAGE = 'login'\n"})
    for row in (b, c):
        assert row["base_sha"] == row["landed_sha"] == landed
        log = bare(w, "log", "--format=%s", f"{landed}..{row['branch']}").splitlines()
        assert log == ["change"], log  # only its own commit, on the squash
        assert gh_pr(w, row["pr_number"])["base"] == "main"
    assert len(w.events(kind="compose.plan_task_restacked")) == 2
    # B approved: D starts on B's branch (C still building is no wave gate)
    approve_on_github(w, b)
    d = wait_state(w, t, "D", "building")
    assert d["base_sha"] == w.remote_sha(f"sb/{t}-B")
    d = build(w, t, "D", {"docs/api.md": "# Login API\n"})
    assert gh_pr(w, d["pr_number"])["base"] == f"sb/{t}-B"
    # the end: the orchestrator's one wake finishes with the stack in order
    # (A merged already and is not read again)
    urls: list[str] = []
    finish = Rule(
        lambda v: "compose.plan_done" in v.text and t in v.task_ids,
        [("finish", {"task": t, "outcome": "pr", "pr_urls": urls})],
    )
    w.compose_script.append(finish)
    sql = "SELECT url FROM compose_prs WHERE task_id = ? ORDER BY position"
    urls += [r["url"] for r in w.rows(sql, t)]
    approve_on_github(w, c)
    approve_on_github(w, d)
    assert states(w, t) == {"A": "merged", "B": "approved", "C": "approved",
                            "D": "approved"}  # fmt: skip
    w.tick(seconds=120)
    w.wait(lambda: w.brain_calls and w.brain_calls[-1]["tool"] == "finish",
           "the finish of the plan_done wake")  # fmt: skip
    got = outcome(w.brain_calls[-1])
    assert not got.refused, got
    assert w.call(records.get, w.core, t).finished_outcome == "pr"
    # one wake for the approval and one for the end: none per task (057)
    assert wake_kinds(w, t) == ["compose.answered", "compose.plan_done"]
    starts = [e["key"] for e in w.events(kind="compose.plan_task_started")]
    assert starts == ["A", "B", "C", "D"]
    assert w.events(kind="compose.plan_done")[0]["urls"] == urls
    w.record(
        "1 four tasks: A, then B and C in parallel, a squash restack, then D",
        states=states(w, t), starts=starts, wakes=wake_kinds(w, t),
        bases={k: gh_pr(w, r["pr_number"])["base"] for k, r in plan_rows(w, t).items()},
    )  # fmt: skip


def test_the_cap_holds_and_no_capacity_starts_nothing(tmp_path, monkeypatch):
    from switchboard.core import capacity

    w = make(tmp_path, monkeypatch, cap=1)
    try:
        aliases = [a.alias for a in w.config.accounts if a.provider == "claude"]
        until = w.clock.now.replace(year=w.clock.now.year + 1)
        t = asked_plan(w)
        for alias in aliases:  # every Claude account cools down: no capacity
            w.call(capacity.set_cooldown, w.core, alias, until)
        approve(w, t)
        w.tick(seconds=60)
        assert states(w, t) == {k: "pending" for k in "ABCD"}
        lines = [x for x in w.notebook(t).splitlines() if "Plan tasks wait" in x]
        assert len(lines) == 1 and "no Claude account" in lines[0], lines
        for alias in aliases:
            w.call(capacity.enable_account, w.core, alias)
            sql = "UPDATE accounts SET cooldown_until = NULL WHERE alias = ?"
            w.call(lambda a=alias, q=sql: w.core.conn.execute(q, (a,)))
        w.tick(seconds=20)
        a = wait_state(w, t, "A", "building")
        a = build(w, t, "A", {"app/schema.py": "TABLE = 'users'\n"})
        approve_on_github(w, a)
        wait_state(w, t, "B", "building")
        w.tick(seconds=30)
        assert states(w, t)["C"] == "pending"  # the cap of 1 holds
        lines = [x for x in w.notebook(t).splitlines() if "Plan tasks wait" in x]
        assert any("most at once" in x for x in lines), lines
        build(w, t, "B", {"app/api.py": "x = 1\n"})
        wait_state(w, t, "C", "building")  # B is built: its slot is free
        building = [e for e in w.events(kind="compose.plan_task_started")]
        assert [e["key"] for e in building] == ["A", "B", "C"]
        assert wake_kinds(w, t) == ["compose.answered"]
    finally:
        w.stop()


def test_a_malformed_block_refuses_the_request(w):
    t, planner = w.composed_with_build_agent(w.agents, title="Bad plan")
    bad = FOUR.replace("depends_on: [B]", "depends_on: [Z]")
    w.agents.commit_plan(planner, PLAN_PATH, bad)
    got = w.brain_user_wake(
        f"plan of {t}",
        calls=[
            ("request_plan_approval", {"task": t, "plan_ref": f"{planner}:{PLAN_PATH}"})
        ],
    )
    assert got["is_error"] and "unknown task Z" in got["result"], got
    assert w.call(plan_graph.rows, w.core, t) == []
    assert json.loads(json.dumps(states(w, t))) == {}


# 062 stack on built
def test_stack_on_built_starts_dependents_on_the_open_pr(w):
    _stack_on_built(w, True)
    t, _ = approved_plan(w)
    wait_state(w, t, "A", "building")
    a = build(w, t, "A", {"app/schema.py": "TABLE = 'users'\n"})
    # no approval on GitHub: B and C start on A's pushed tip anyway
    wait_state(w, t, "B", "building")
    wait_state(w, t, "C", "building")
    rows = plan_rows(w, t)
    assert rows["B"]["base_sha"] == rows["C"]["base_sha"] == w.remote_sha(a["branch"])
    assert states(w, t)["D"] == "pending"  # D waits on B, still building
    w.record("062 stack on built: B and C start on A's open PR",
             states=states(w, t))  # fmt: skip


# end 062
