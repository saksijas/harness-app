"""082 end to end (spec 2026-11-12-082 D8): the launch guard, on the real
daemon (ComposeWorld, the fake runtimes, gh and the GitHub remote).

Ways it can fail, written before the code:
1. the race: two `open_task` calls on one PR at once both pass the early
   in-use check (it runs before awaited GitHub reads) and both admit, so two
   tasks push to one branch;
2. two open tasks on one branch (a database from before 082): the second
   task's agent starts anyway, or a run row is written for it, or its claim
   is left held;
3. a false refusal: a task's second agent (its own parallel work), a task on
   another PR, or the first of the two tasks is refused;
4. the kill switch (`compose.launch_guard: false`) does not turn it off;
5. a refusal names a branch (GitHub's text) instead of task ids;
6. (fix round 1) the last check, made after the claim, refuses only after
   the agent's worktree was made, leaving a checkout behind.
"""

import asyncio
import json
from pathlib import Path

from switchboard.compose import records
from switchboard.core import launch_guard, worktrees
from switchboard.workflow import targets
from tests.e2e.compose_harness import REPO, ComposeWorld
from tests.e2e.m4_harness import write_world_artifact

ARTIFACT = "082_launch_guard"


def open_two_at_once(w: ComposeWorld, pr: int, monkeypatch) -> list[dict]:
    """Two `open_task` calls on PR `pr` at once, from two user messages (two
    wakes in flight): the second starts once the first is inside its awaited
    target reads."""
    assert w.brain is not None
    brain = w.brain
    real = targets.resolve
    entered: list[asyncio.Event] = []

    async def resolve(*args, **kwargs):
        entered[0].set()
        return await real(*args, **kwargs)

    def call(n: int):
        return brain.call("open_task", {
            "repo": REPO, "title": f"Finish login {n}",
            "goal": "Finish the login PR, tested",
            "target": {"pr": f"app#{pr}"},
        })  # fmt: skip

    async def go() -> list[dict]:
        entered.append(asyncio.Event())
        with brain.tools.in_wake("user_message", message_id="m-race-1"):
            one = asyncio.ensure_future(call(1))
            await entered[0].wait()
            brain.tools.wake.message_id = "m-race-2"
            two = asyncio.ensure_future(call(2))
            return list(await asyncio.gather(one, two))

    monkeypatch.setattr(targets, "resolve", resolve)
    try:
        return w.call(go)
    finally:
        monkeypatch.setattr(targets, "resolve", real)


def runs_of(w: ComposeWorld, task_id: str) -> int:
    return w.rows("SELECT COUNT(*) AS n FROM runs WHERE task_id = ?", task_id)[0]["n"]


def test_launch_guard(tmp_path, monkeypatch):
    w = ComposeWorld(tmp_path, monkeypatch)
    w.start()
    try:
        # 1 the race: both calls pass the early check, one is admitted
        passed: list[str] = []
        real = targets._in_use

        def counted(engine, slug, branch):
            got = real(engine, slug, branch)
            if got is None:
                passed.append(branch)
            return got

        monkeypatch.setattr(targets, "_in_use", counted)
        pr = w.gh_open_pr(head="feature/login")
        before = w.rows("SELECT COUNT(*) AS n FROM tasks")[0]["n"]
        got = open_two_at_once(w, pr.number, monkeypatch)
        monkeypatch.setattr(targets, "_in_use", real)
        assert len(passed) == 2, passed  # the race happened: both passed early
        ok = [g for g in got if not g.get("is_error")]
        bad = [g for g in got if g.get("is_error")]
        assert len(ok) == 1 and len(bad) == 1, got
        a = json.loads(ok[0]["content"][0]["text"])["task_id"]
        why = bad[0]["content"][0]["text"]
        assert f"another open delivery ({a}) already uses that branch" in why, why
        assert "feature/login" not in why  # 5
        assert w.rows("SELECT COUNT(*) AS n FROM tasks")[0]["n"] == before + 1
        w.add_ref("tasks", a)
        w.record("1 the race: one task opened", opened=a, refused=why)

        # 2 a database from before 082: two open tasks on one branch
        b = w.open_composed("Login again", "Finish the login PR again")
        branch = w.call(records.get, w.core, a).branch

        def same_branch() -> None:
            with w.core.tx():
                w.core.conn.execute(
                    "UPDATE workflows SET branch = ? WHERE task_id = ?", (branch, b)
                )
                w.core.conn.execute(
                    "UPDATE composed_tasks SET branch = ? WHERE task_id = ?",
                    (branch, b),
                )

        w.call(same_branch)
        # B was admitted second: refused even while A has no live run
        refused = w.spawn_raw(b, "build", "claude")
        assert refused["is_error"], refused
        text = refused["result"]
        assert launch_guard.DUPLICATE.format(other=a) in text, text
        assert "feature/login" not in text  # 5
        (agent_b,) = [x.agent_id for x in w.call(records.agents, w.core, b)]
        assert runs_of(w, agent_b) == 0
        assert w.agent(agent_b).state == "stopped"
        held = w.rows(
            "SELECT COUNT(*) AS n FROM reservations WHERE task_id = ?"
            " AND released_at IS NULL",
            agent_b,
        )
        assert held[0]["n"] == 0  # 2 the claim was released
        refusals = w.events(kind="launch.refused")
        assert [e["subject_id"] for e in refusals] == [agent_b], refusals
        w.record("2 the second task's agent is refused", refused=text)

        # 6 the last check (after the claim): the conflict appears while the
        # launch awaits the git config guard; refused, and no worktree made
        c = w.open_composed("Login thrice", "Finish the login PR a third time")
        real_guard = worktrees.guard_git_config
        armed = [True]

        async def guard_then_collide(*args, **kwargs):
            if armed and armed.pop():
                with w.core.tx():
                    for table in ("workflows", "composed_tasks"):
                        w.core.conn.execute(
                            f"UPDATE {table} SET branch = ? WHERE task_id = ?",
                            (branch, c),
                        )
            return await real_guard(*args, **kwargs)

        made: list[str] = []  # worktrees made (an ended agent's are removed)
        real_make = worktrees.ensure_worktree_at

        def make(repo, root, task_id, *args, **kwargs):
            made.append(task_id)
            return real_make(repo, root, task_id, *args, **kwargs)

        monkeypatch.setattr(worktrees, "guard_git_config", guard_then_collide)
        monkeypatch.setattr(worktrees, "ensure_worktree_at", make)
        late = w.spawn_raw(c, "build", "claude")
        monkeypatch.setattr(worktrees, "guard_git_config", real_guard)
        monkeypatch.setattr(worktrees, "ensure_worktree_at", real_make)
        assert not armed, "the launch never reached the last check"
        assert made == [], made  # 6 refused before the worktree was made
        assert late["is_error"], late
        assert launch_guard.DUPLICATE.format(other=a) in late["result"], late
        (agent_c,) = [x.agent_id for x in w.call(records.agents, w.core, c)]
        root = Path(w.config.settings.worktree_root) / w.config.repo(REPO).alias
        assert not (root / agent_c).exists()  # 6 no worktree left
        assert runs_of(w, agent_c) == 0
        w.record("6 the last check: refused, no worktree", worktree=False)

        # 3 no false refusal: A (admitted first) runs, then its second agent
        a1 = w.spawn(a, "build", "claude")
        a2 = w.spawn(a, "review", "claude")
        assert runs_of(w, a1) == 1 and runs_of(w, a2) == 1
        # and with A live, B is still refused
        again = w.spawn_raw(b, "read", "claude")
        assert (
            again["is_error"]
            and launch_guard.DUPLICATE.format(other=a) in (again["result"])
        ), again
        # a task on another PR starts
        other = w.open_composed("Signup", "Add a signup page")
        o1 = w.spawn(other, "build", "claude")
        assert w.agent(o1).state != "stopped"  # started, or queued for capacity
        w.record("3 own agents and another task start", agents=[a1, a2, o1])

        # 4 the kill switch
        w.config.settings.compose.launch_guard = False
        b1 = w.spawn(b, "read", "claude")
        assert w.agent(b1).state != "stopped"
        # B's two and C's, nothing since
        assert len(w.events(kind="launch.refused")) == 3
        w.record("4 launch_guard off: the second task starts", agent=b1)
        write_world_artifact(w, ARTIFACT, "guard")
    finally:
        w.stop()
