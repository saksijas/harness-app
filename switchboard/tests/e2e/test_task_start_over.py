"""050 Task 8, E2E world 6 (spec 2026-11-03-048-050 §8): Start over on a
composed task with an open PR and an approved plan: a new task on a new
branch, the plan copied and approved, the old task cancelled, the PR closed
with "Superseded by <new task link>", and both links present.

The real daemon (the compose world) with the fake gh. Failure modes,
written before the code (AGENTS.md):
1. the new task shares the old branch, or keeps no plan (Keep is the
   default when one was approved), or its plan is not approved;
2. the old task stays open, or its agent keeps running;
3. the PR stays open, or closes without the comment naming the new task;
4. either task's card misses the link to the other.
"""

from switchboard.compose import approval, records
from tests.e2e.compose_harness import ComposeWorld
from tests.e2e.m4_harness import write_world_artifact

ARTIFACT = "task_start_over"


def approve_plan(w, t, agent, path):
    cfg = w.config.repo("app")
    ref = f"{agent}:{path}"
    got_path, commit, blob = w.call(approval.resolve_plan_ref, w.core, t, ref, repo=cfg)
    data = (w.agents._worktree(agent) / path).read_bytes()

    def record():
        with w.core.tx():
            approval.record_plan_tx(
                w.core, t, plan_ref=ref, path=got_path, commit=commit, blob=blob,
                data=data, state_dir=w.config.settings.db_path.parent,
            )  # fmt: skip
            records.update_tx(
                w.core, t, plan_approved_at=w.core.now(), plan_approved_by="operator"
            )

    w.call(record)
    return commit


def test_start_over_composed(tmp_path, monkeypatch):
    w = ComposeWorld(tmp_path, monkeypatch)
    w.start()
    try:
        t, agent = w.composed_with_build_agent(w.agents)
        w.agents.commit_plan(agent, "docs/plans/login.md", "# Plan\n\n1. Add login.\n")
        commit = approve_plan(w, t, agent, "docs/plans/login.md")
        pr = w.gh_open_pr(f"sb/{t}")
        url = w.prs()[-1]["url"]

        def set_pr():
            with w.core.tx():
                records.update_tx(w.core, t, pr_url=url, pr_number=pr.number)

        w.call(set_pr)
        w.set_gh(pr_close=True)
        card = w.api("GET", f"/api/tasks/{t}/situation").json()
        assert {a["name"]: a["enabled"] for a in card["actions"]}["start_over"]

        r = w.api("POST", f"/api/tasks/{t}/start-over", json={})
        assert r.status_code == 200, r.text
        got = r.json()
        new = got["task_id"]
        assert got["title"] == "Add login (attempt 2)"
        assert got["plan_kept"] is True and got["warnings"] == []
        assert got["closed_prs"] == [url]
        old_c = w.call(records.get, w.core, t)
        new_c = w.call(records.get, w.core, new)
        assert new_c.branch == f"sb/{new}" and new_c.branch != old_c.branch
        assert new_c.plan_ref == old_c.plan_ref and new_c.plan_commit == commit
        assert new_c.plan_approved_by == "operator" and new_c.plan_approved_at
        assert w.call(w.core.get_task, t).status == "cancelled"
        assert w.agent(agent).state in records.ENDED_STATES
        w.record("1 a new task on a new branch, the plan kept and approved",
                 title=got["title"], plan_kept=got["plan_kept"],
                 new_branch=new_c.branch != old_c.branch,
                 old_status="cancelled")  # fmt: skip

        state = w.gh_state()
        row = next(p for p in state["prs"] if p["number"] == pr.number)
        assert row["state"] == "CLOSED"
        (closed,) = state["closed_comments"]
        assert closed["comment"].startswith("Superseded by ")
        assert closed["comment"].endswith(f"/app/tasks/{new}")
        links = closed["comment"].endswith(f"/app/tasks/{new}")
        w.record("2 the old PR closed with the comment",
                 pr_state=row["state"], comment_links_new=links)  # fmt: skip

        old_card = w.api("GET", f"/api/tasks/{t}/situation").json()
        new_card = w.api("GET", f"/api/tasks/{new}/situation").json()
        assert old_card["restarted_as"] == {"task_id": new, "title": got["title"]}
        assert new_card["restarted_from"]["task_id"] == t
        assert "Plan approved by operator" in new_card["done_so_far"]
        w.record("3 both cards link each other",
                 old_links_new=True, new_links_old=True)  # fmt: skip
        write_world_artifact(w, ARTIFACT, "start_over_composed")
    finally:
        w.stop()
