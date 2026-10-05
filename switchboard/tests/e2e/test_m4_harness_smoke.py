"""The M4 harness's own regression test (Task 18): the daemon boots on the
harness world, a delivery is admitted from a dashboard chat message, the
Planner's output raises the plan gate, the daemon restarts, the operator
approves and the build run starts.

Failure modes:
1. the daemon's git reaches the "GitHub" remote by any path other than the
   explicit https://github.com/ URL rewritten by Switchboard's own
   remote.gitconfig (the clone has no origin; the temp HOME's global
   config points github.com at a decoy that does not exist): the fetch at
   admission would fail or record another SHA than the remote's main;
2. the fake gh's state (its recorded calls) is lost by `World.restart()`;
3. two runs of this test produce different artifacts (ids, SHAs, times or
   temp paths leaking in);
4. the plan gate is not raised from the Planner's output, reaches Telegram
   more than once (also across the restart), or approving it does not start
   the build run in the delivery's worktree on its branch.

The artifact is tests/e2e/artifacts/m4_harness_smoke.e2e.json.
"""

from tests.e2e.m4_harness import Agents, World, git, global_config_ls_remote


def test_m4_harness_smoke(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        a = Agents(w)
        # 1. the operator asks in the dashboard chat; the orchestrator's wake
        # runs (the scripted brain does nothing for this text) and the
        # delivery is admitted from the conversation.
        m = w.chat("Please make POST /queue answer 409 for a runtime-locked task.")
        tid = w.admit_conversation(
            "Queue 409 for locked tasks",
            "Make POST /queue answer 409 when the task is runtime-locked.",
            from_message_id=m,
        )
        wf = w.workflow()
        brief = w.brief()
        assert wf["task_id"] == tid
        assert wf["admitted_via"] == "orchestrator"
        assert [x["id"] for x in brief["transcript"]] == [m]
        assert wf["start_sha"] == w.remote_sha("main") == w.seed_sha
        decoy_exit = global_config_ls_remote()
        assert decoy_exit != 0  # the global config would not have reached it
        remotes = git("remote", cwd=w.repo_path).split()
        assert remotes == ["unused"]
        plan = w.wait(lambda: w.step("plan", "running"), "the plan run")
        run = w.run_of(plan)
        assert run is not None and run["runtime"] == "claude"
        w.record(
            "1 conversation admission",
            message=m,
            task=tid,
            workflow={
                k: wf[k]
                for k in (
                    "id",
                    "status",
                    "admitted_by",
                    "admitted_via",
                    "branch",
                    "base_ref",
                    "repo_slug",
                    "start_sha",
                    "cycle_cap",
                )
            },
            brief={
                "source": brief["source"],
                "transcript": [[x["id"], x["direction"]] for x in brief["transcript"]],
            },
            remote_main=w.remote_sha("main"),
            clone_remotes=remotes,
            global_config_ls_remote_fails=decoy_exit != 0,
            plan_run={k: run[k] for k in ("id", "runtime", "status", "worktree")},
            brain_calls=w.brain_calls,
        )

        # 2. the Planner writes its plan and ends its turn -> the plan gate.
        a.plan(run, criteria=["POST /queue answers 409 for a locked task"])
        a.finish(run)
        gate = w.wait(w.question, "the plan gate")
        w.wait(lambda: w.telegram.sent, "the gate on Telegram")
        assert gate["kind"] == "approval" and gate["body"]["gate"] == "plan"
        assert w.telegram_texts() == [w.first_line(gate)]
        assert w.snapshot()["steps"] == [
            [1, "plan", "initial", "succeeded"],
            [2, "plan_gate", "initial", "running"],
        ]
        gh_calls = w.gh_state()["calls"]
        assert ["api", "user"] in gh_calls
        w.record(
            "2 the plan gate",
            question={
                "id": gate["id"],
                "kind": gate["kind"],
                "status": gate["status"],
                "version": gate["body"]["version"],
                "criteria": gate["body"]["acceptance_criteria"],
                "actions": gate["body"]["actions"],
            },
            snapshot=w.snapshot(),
            gh_calls=gh_calls,
        )

        # 3. the daemon restarts with the gate pending.
        w.restart()
        assert w.question()["id"] == gate["id"]
        assert w.gh_state()["calls"][: len(gh_calls)] == gh_calls
        w.record(
            "3 restart with the gate pending",
            question_status=w.question()["status"],
            gh_calls_kept=len(w.gh_state()["calls"]) >= len(gh_calls),
            telegram=w.snapshot()["telegram"],
        )

        # 4. the operator approves -> the build step's run starts.
        r = w.answer(gate["id"], {"action": "approve"})
        assert r.status_code == 200, r.text
        build = w.wait(lambda: w.step("build", "running"), "the build run")
        brun = w.wait(lambda: w.run_of(build), "the build run row")
        wf = w.workflow()
        assert wf["approved_plan_id"] == gate["body"]["plan_output_id"]
        assert brun["worktree"].endswith(f"/{tid}")
        spec, _ = w.fake("claude").started[-1]
        assert spec.run_id == brun["id"]
        w.record(
            "4 approve -> build run",
            answer_status=r.status_code,
            approved_plan=wf["approved_plan_id"],
            build_run={k: brun[k] for k in ("id", "runtime", "status", "worktree")},
            branch=wf["branch"],
            worktree_branch=f"sb/{tid}",
            capability=spec.capability,
            routine_tool=spec.routine_tool,
            snapshot=w.snapshot(),
        )
        w.write_artifact("m4_harness_smoke")
    finally:
        w.stop()
