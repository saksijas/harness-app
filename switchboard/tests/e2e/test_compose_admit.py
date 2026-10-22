"""031 Task 1: admitting a composed task (design B) and seeding its agents.

Failure modes: a composed task is written without its workflow row or its
`composed_tasks` row (or in separate transactions, so a crash leaves half of
it); `started_by` is not written, or a child does not inherit it; a refusal
(compose off, an unknown repo, an empty goal) raises or leaves a row behind;
a goal over 2000 characters is stored whole; an adopted target's branch and PR
are dropped; a seeded agent has a run, no child task or no real worktree; a
server enables compose; `compose` keys become denied (or stop being flagged)
for `change_config`.
"""

import pytest
import yaml

from switchboard.compose import admit, records
from switchboard.core import config_changes
from switchboard.workflow.targets import Target
from tests.e2e.compose_harness import ComposeWorld, Rule
from tests.e2e.m4_harness import git
from tests.e2e.m4s_security_harness import run_cli
from tests.e2e.test_m4s_egress import write_server_config

GOAL = "Users can log in with GitHub"
COUNTED = ("tasks", "workflows", "composed_tasks", "compose_agents", "events")


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = ComposeWorld(tmp_path, monkeypatch)
    world.start()
    yield world
    world.stop()


@pytest.fixture
def w_off(tmp_path, monkeypatch):
    world = ComposeWorld(tmp_path, monkeypatch, enabled=False)
    world.start()
    yield world
    world.stop()


def counts(w: ComposeWorld) -> dict[str, int]:
    return {t: w.rows(f"SELECT COUNT(*) AS n FROM {t}")[0]["n"] for t in COUNTED}


def admit_on(w: ComposeWorld, **kw) -> admit.Admitted:
    args = {
        "title": "Add login", "repo": "app", "goal": GOAL,
        "started_by": "operator", "origin": "dashboard", **kw,
    }  # fmt: skip
    return w.call(admit.admit_composed, w.core, w.config, **args)


def test_admit_composed_writes_task_workflow_and_goal(w):
    t = w.open_composed("Add login", GOAL)
    task = w.task(t)
    assert task["workflow"] == "composed" and task["started_by"] == "operator"
    assert task["status"] == "active" and task["mode"] == "deliver"
    wf = w.rows("SELECT * FROM workflows WHERE task_id = ?", t)
    assert [r["kind"] for r in wf] == ["composed"]
    ct = w.call(records.get, w.core, t)
    assert ct.goal == GOAL and ct.workflow_id == wf[0]["id"]
    assert (ct.turn_cap, ct.turns, ct.branch) == (40, 0, f"sb/{t}")
    assert ct.finished_outcome is None and ct.pr_number is None
    assert w.call(records.is_composed, w.core, t)
    assert [c.task_id for c in w.call(records.open_composed, w.core)] == [t]
    created = w.events(kind="task.created")
    assert [(e["subject_id"], e["origin"], e["workflow"]) for e in created] == [
        (t, "dashboard", "composed")
    ]
    # A Core-started one says so; it is still a composed task.
    t2 = w.open_composed("Fix flake", "The flaky test passes", started_by="core")
    assert w.task(t2)["started_by"] == "core"
    w.record(
        "1 an operator's composed task",
        task={k: task[k] for k in ("id", "workflow", "status", "started_by", "mode")},
        workflow={k: wf[0][k] for k in ("id", "kind", "status", "branch", "base_ref",
                                       "repo_slug", "cycle_cap")},
        composed={
            "goal": ct.goal, "branch": ct.branch, "turns": ct.turns,
            "turn_cap": ct.turn_cap, "target_json": ct.target_json,
            "finished_outcome": ct.finished_outcome, "history": ct.history,
        },
        created=[{k: e[k] for k in ("subject_id", "origin", "workflow", "mode")}
                 for e in created],
    )  # fmt: skip
    w.record("2 a Core-started one", task=t2, started_by=w.task(t2)["started_by"])
    w.write_artifact("compose_admit")


def test_seed_agent_makes_a_child_with_a_worktree(w):
    t = w.open_composed("Add login", "g")
    ag = w.seed_agent(t)
    agent = w.call(records.agent, w.core, ag)
    assert agent.run_id is None and agent.state == "idle"
    assert (agent.task_id, agent.ordinal, agent.capability) == (t, 1, "build")
    child = w.task(ag)
    assert child["parent_id"] == t and child["started_by"] == w.task(t)["started_by"]
    assert child["workflow"] == "manual"
    wt = w.worktree(ag)
    assert wt.exists() and agent.branch == f"sb/{ag}"
    assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=wt) == f"sb/{ag}"
    # From the task branch's tip, which was made from the default head.
    tip = git("rev-parse", f"sb/{t}", cwd=w.repo_path)
    assert tip == w.seed_sha and git("rev-parse", "HEAD", cwd=wt) == tip
    # A second agent takes the next ordinal; both are live.
    ag2 = w.seed_agent(t, capability="review", runtime="codex")
    live = w.call(records.agents, w.core, t, live_only=True)
    assert [(a.agent_id, a.ordinal) for a in live] == [(ag, 1), (ag2, 2)]
    assert w.call(records.agent_for_run, w.core, "r_nope") is None
    # The harness's agents commit for real in the seeded worktree.
    sha = w.agents.commit(ag, {"login.py": "def login():\n    return True\n"})
    assert w.agents.head(ag) == sha != tip


def test_compose_brain_runs_rules_through_the_real_tools(w):
    """The harness's own vocabulary (F14): a rule matches the wake, its
    placeholders resolve from what the world knows, every call is recorded,
    and one that cannot resolve is an error call that never reaches a tool."""
    t, ag = w.composed_with_build_agent(w.agents)
    # 031 Task 7: the chat session is open first; a message naming a composed
    # task then runs in a fresh user session of its own (B-R12)
    w.chat("hello")
    # end 031 Task 7
    w.compose_script = [
        Rule(
            lambda v: v.kind == "user_message" and "how is" in v.text,
            [
                ("reply_to_user", {"text": "task $task, agent $agent:1"}),
                ("reply_to_user", {"text": "agent $agent:2"}),
                ("not_a_tool", {}),
            ],
        )
    ]
    w.chat(f"how is {t}?")
    w.wait(lambda: len(w.brain_calls) == 3, "the three scripted calls")
    wake = w.brain_wakes()[-1]
    assert (wake["kind"], wake["task_ids"], wake["fresh_session"]) == (
        "user_message", [t], True,
    )  # fmt: skip
    calls = [(c["tool"], c["is_error"]) for c in w.brain_calls]
    assert calls == [
        ("reply_to_user", False), ("reply_to_user", True), ("not_a_tool", True)
    ]  # fmt: skip
    assert w.brain_calls[0]["args"] == {"text": f"task {t}, agent {ag}"}
    assert "the world knows 1 agents" in w.brain_calls[1]["result"]
    w.chat("and now?")  # the user's session is still open: not fresh
    assert w.brain_wakes()[-1]["fresh_session"] is False
    assert w.brain_wakes()[-1]["kind"] == "user_message"  # 031 Task 7


def test_compose_off_refuses(w_off):
    before = counts(w_off)
    got = admit_on(w_off)
    assert got.task is None and got.workflow_id is None
    assert got.error is not None and "compose is off" in got.error
    assert counts(w_off) == before


@pytest.mark.parametrize(
    ("kw", "needle"),
    [
        ({"repo": "nope"}, "repo 'nope' is not registered"),
        ({"goal": "  \n\t "}, "the goal is empty"),
        ({"goal": "‮\u0007"}, "the goal is empty"),  # only controls and bidi
    ],
)
def test_other_refusals_write_nothing(w, kw, needle):
    before = counts(w)
    got = admit_on(w, **kw)
    assert (got.task, got.workflow_id) == (None, None)
    assert got.error is not None and needle in got.error, got.error
    assert counts(w) == before


def test_goal_is_cleaned_and_cut_to_2000(w):
    got = admit_on(w, goal="  ‮Log in\u0007\n" + "x" * 2500)
    assert got.error is None and got.task is not None
    goal = w.call(records.get, w.core, got.task.id).goal
    assert len(goal) == 2000 and goal.startswith("Log in\nxxx")


def test_a_target_sets_branch_and_pr(w):
    target = Target(
        branch="feature/login", base_ref="main", head_sha=w.seed_sha,
        start_sha=w.seed_sha, pr_number=7,
    )  # fmt: skip
    got = admit_on(w, target=target)
    assert got.error is None and got.task is not None
    ct = w.call(records.get, w.core, got.task.id)
    assert (ct.branch, ct.pr_number) == ("feature/login", 7)
    assert ct.target_json is not None and '"pr_number": 7' in ct.target_json
    wf = w.rows("SELECT branch FROM workflows WHERE id = ?", got.workflow_id)
    assert wf[0]["branch"] == "feature/login"


def test_server_mode_refuses_compose(tmp_path):
    cfg = write_server_config(tmp_path)
    path = cfg / "switchboard.yaml"
    data = yaml.safe_load(path.read_text())
    data["compose"] = {"enabled": True}
    path.write_text(yaml.safe_dump(data))
    code, out, err = run_cli("doctor", "--config", str(cfg))
    assert code != 0
    assert "compose.enabled: true is refused in server mode" in out + err
    assert "roadmap 036" in out + err


def test_compose_keys_are_sensitive_not_denied():
    assert not any(k.startswith("compose") for k in config_changes.DENIED)
    assert config_changes.sensitive_keys(["compose.intake"]) == ("compose.intake",)
    assert config_changes.sensitive_keys(["compose.enabled"]) == ("compose.enabled",)
