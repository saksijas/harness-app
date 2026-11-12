"""086 T3, E2E (spec 2026-11-12-086 §3, R17-R24): the Changes page's data.
`GET /api/worktrees/detail?task_id=` flags each changed file that the
composed task's approved plan does not name (`outside_plan`) and names the
plan it compared with (`plan`). Artifact: `artifacts/changes_086.e2e.json`.

Failure modes, written before the code (spec §3):
1. A file the plan names (by its path or a folder) is flagged.
2. A file the plan never named is not flagged.
4. With no approved plan (asked but not approved, a manual run) the flags
   read as "everything is outside" instead of null.
7. The diff route reads a path outside the task's changed list.
8. Generated churn (a lockfile) is flagged.
Also: the plan file itself is flagged; the composed task's own id and its
build agent's disagree; a v2 asked after v1's approval keeps v1's flags.
"""

from pathlib import Path
from urllib.parse import urlencode

import pytest

from switchboard.core import worktrees
from tests.e2e.compose_harness import (
    PLAN_PATH,
    ComposeWorld,
    acts_on_answers,
    settle_orchestrator,
)
from tests.e2e.m4_harness import commit_files

PLAN = (
    "# Add login\n\n"
    "Change `src/a.py:12` and write the notes under `docs/`.\n"
    "Not a path: `records.agent(...)`, `https://example.com/x.py`, `*`.\n"
)
PLAN2 = PLAN + "\nAlso `src/b.py`.\n"
CHANGED = {
    "src/a.py": "x = 1\n",
    "docs/x.md": "# Notes\n",
    "src/b.py": "y = 2\n",
    "uv.lock": "lock\n",
}


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = ComposeWorld(tmp_path, monkeypatch)
    world.start()
    yield world
    world.stop()


def detail(w: ComposeWorld, task_id: str) -> dict:
    r = w.api("GET", f"/api/worktrees/detail?task_id={task_id}")
    assert r.status_code == 200, r.text
    return r.json()


def flags(d: dict) -> dict[str, bool | None]:
    return {f["path"]: f["outside_plan"] for f in d["files"]}


def ask(w: ComposeWorld, t: str, agent: str, text: str) -> None:
    w.agents.commit_plan(agent, PLAN_PATH, text)
    got = w.brain_user_wake(
        f"plan of {t}",
        calls=[
            ("request_plan_approval", {"task": t, "plan_ref": f"{agent}:{PLAN_PATH}"})
        ],
    )
    assert not got["is_error"], got


def approve(w: ComposeWorld, t: str, agent: str) -> None:
    before = len(w.brain_calls)
    go = acts_on_answers(w, t, agent)
    try:
        assert w.tap_label(t, "Approve") == "✓ Approve"
        w.wait(lambda: len(w.brain_calls) > before, "the Approve wake's message")
        settle_orchestrator(w)
    finally:
        w.compose_script.remove(go)


def manual_task(w: ComposeWorld) -> str:
    core, config = w.core, w.manager.config
    root = Path(config.settings.worktree_root)
    tid = core.create_task("Manual change", "app").id
    path, branch = worktrees.ensure_worktree(config.repo("app"), root, tid)
    core.set_task_worktree(tid, str(path), branch)
    return tid


def test_changes_flag_files_outside_the_approved_plan(w):
    t, agent = w.composed_with_build_agent(w.agents)

    # (4) asked, not approved: every flag is null, no plan named
    ask(w, t, agent, PLAN)
    w.agents.commit(agent, CHANGED)
    d = detail(w, agent)
    assert d["plan"] is None
    assert set(flags(d).values()) == {None}, flags(d)
    w.record("1 asked, not approved", files=flags(d), plan=d["plan"])

    # approved: only src/b.py is outside (1, 2, 8; the plan file is in scope)
    approve(w, t, agent)
    d = detail(w, agent)
    assert d["plan"] == {"version": 1, "path": PLAN_PATH}
    assert flags(d) == {
        PLAN_PATH: False,
        "docs/x.md": False,
        "src/a.py": False,
        "src/b.py": True,
        "uv.lock": False,
    }
    w.record("2 approved", files=flags(d), plan=d["plan"])

    # the composed task's own id has no branch of its own (its agents do)
    own = detail(w, t)
    assert own["branch"] is None and own["files"] == [] and own["plan"] is None
    w.record(
        "3 the composed task's id",
        branch=own["branch"] is not None,
        plan=own["plan"],
        flagged=sorted(p for p, f in flags(own).items() if f),
    )

    # v2 asked: no approved plan until it is approved, then v2's set
    ask(w, t, agent, PLAN2)
    d = detail(w, agent)
    assert d["plan"] is None and set(flags(d).values()) == {None}
    approve(w, t, agent)
    d = detail(w, agent)
    assert d["plan"] == {"version": 2, "path": PLAN_PATH}
    assert not any(flags(d).values()), flags(d)
    w.record("4 v2 approved", files=flags(d), plan=d["plan"])

    # (7) the diff route still refuses a path outside the changed list
    def diff(path: str):
        return w.api(
            "GET", f"/api/worktrees/diff?{urlencode({'task_id': agent, 'path': path})}"
        )

    assert diff("src/b.py").status_code == 200
    refused = [
        p
        for p in ("src/c.py", "../secret", "/etc/passwd")
        if diff(p).status_code == 404
    ]
    assert refused == ["src/c.py", "../secret", "/etc/passwd"]
    w.record("5 the diff route", refused=refused)

    # (4) a manual run: null flags, no plan
    m = w.call(manual_task, w)
    wt = Path(w.call(w.core.get_task, m).worktree)
    commit_files(wt, {"src/b.py": "z = 3\n"}, "manual change", w.clock)
    md = detail(w, m)
    assert md["plan"] is None and flags(md) == {"src/b.py": None}
    w.record("6 a manual run", files=flags(md), plan=md["plan"])
    w.write_artifact("changes_086")
