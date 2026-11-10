"""048 Task 3, E2E world 1 (spec 2026-11-03-048-050 §8.1): every agent shows
up in Agents with its role.

One world: a composed task with two agents (a build and a review child), a
helper child of the build agent, a PR-watch judge call (the fake judge at
the model boundary) and an orchestrator chat wake (the World's scripted
brain), all through the real daemon; then `GET /api/agents`.

Failure modes, written before the code (AGENTS.md):
1. a kind of agent is missing (the judge or the orchestrator have no run);
2. a role is wrong (a composed agent listed as a task, a helper missed);
3. the judge is listed with the agents instead of folded under `short`;
4. an agent session is not served its own transcript (the judge's prompt
   and answer, the orchestrator's prompt and reply).
"""

import json

from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.p2_harness import P2World
from tests.e2e.test_p2_judge import H1, H2, PR, answer, commit, inline, push, setup

ARTIFACT = "agents_registry"


def seed_composed(w: P2World) -> dict[str, str]:
    """A composed task with two agent children, each with a run, and a
    helper child of the build agent (the rows compose and helpers write)."""
    core = w.core

    def write() -> dict[str, str]:
        ids: dict[str, str] = {}
        parent = core.create_task("Ship the login page", "app", workflow="composed")
        ids["composed"] = parent.id
        for n, cap in enumerate(("build", "review")):
            child = core.create_task(f"login {cap}", "app")
            run = core.create_run(child.id, "claude", "build", "claude-a", "/w", "b")
            with core.tx():
                core.conn.execute(
                    "INSERT INTO compose_agents (agent_id, task_id, run_id, ordinal,"
                    " capability, runtime, state, brief_digest, created_at)"
                    " VALUES (?, ?, ?, ?, ?, 'claude', 'running', 'd', ?)",
                    (child.id, parent.id, run.id, n, cap, core.now()),
                )
            ids[cap] = run.id
        helper = core.create_task("check the tests", "app")
        hrun = core.create_run(helper.id, "claude", "build", "claude-a", "/w", "b")
        with core.tx():
            core.conn.execute(
                "INSERT INTO helper_requests (id, parent_task_id, parent_run_id,"
                " kind, brief, state, child_task_id, created_at, updated_at)"
                " VALUES ('hr_1', ?, ?, 'test', 'run the tests', 'running', ?,"
                " 'n', 'n')",
                (parent.id, ids["build"], helper.id),
            )
        ids["helper"] = hrun.id
        return ids

    return w.call(write)


def test_every_agent_is_listed(tmp_path, monkeypatch):
    w = P2World(tmp_path, monkeypatch)
    try:
        setup(w, inline(501, "core/a.py"))
        ids = seed_composed(w)
        # the judge: a fix lands, one judgement runs on the fake judge
        push(w, H2, {H1: [commit(H2, "core/a.py")]})
        w.judge.script(answer(H2, ("C501", "fixed")))
        w.advance(5)
        w.poll()
        assert w.judge_next() == "done"
        # the orchestrator: one chat wake
        w.chat("What is moving?")
        w.settle()

        r = w.api("GET", "/api/agents")
        assert r.status_code == 200, r.text
        body = r.json()
        by_role = {a["role"]: a for a in body["agents"]}
        assert by_role["agent · build"]["run_id"] == ids["build"]
        assert by_role["agent · review"]["run_id"] == ids["review"]
        assert by_role["helper · test"]["run_id"] == ids["helper"]
        assert by_role["agent · build"]["label"] == "login build"
        assert "task · code" not in by_role  # the composed task itself runs nothing
        chat = by_role["orchestrator"]
        assert (chat["source"], chat["label"]) == ("session", "Orchestrator chat")
        [judge] = body["short"]
        assert (judge["role"], judge["label"], judge["state"]) == (
            "judge",
            f"PR judge octo/app#{PR}",
            "ended",
        )
        assert "judge" not in by_role

        page = w.api("GET", f"/api/agents/{judge['id']}/transcript").json()
        kinds = [(e["kind"], e["source"]) for e in page["entries"]]
        assert kinds == [("user", "core"), ("assistant", None)]
        assert "## Comment C501" in page["entries"][0]["body"]
        assert json.loads(page["entries"][1]["body"])["head_sha"] == H2
        chat_page = w.api("GET", f"/api/agents/{chat['id']}/transcript").json()
        assert chat_page["entries"][0]["kind"] == "user"
        assert "What is moving?" in chat_page["entries"][0]["body"]

        w.record(
            "1 every agent listed with its role; the judge folded under short",
            agents=sorted([a["role"], a["label"], a["source"]] for a in body["agents"]),
            short=[[s["role"], s["label"], s["state"]] for s in body["short"]],
            judge_transcript=[k[0] for k in kinds],
        )
        write_world_artifact(w, ARTIFACT, "every_agent")
    finally:
        w.stop()
