"""Core's check of an agent's gh write, and its audit (D5).

A builder on `app` (full access) whose delivery adopted PR #7: the guard
allows a write to that PR; Core then confirms with the daemon's login (the
fake gh's `agent_writes` state) that a review thread or a workflow run
belongs to it, before the command runs. Every answer is recorded on the
run (`run.runtime.gh_write`) and the task (`agent.gh_write`), redacted.

Failure modes written down before the code:
1. a thread of another PR, or of another repo, is resolved or replied to;
2. a workflow run of another branch or another repo is re-run;
3. GitHub cannot answer (an error, a timeout, an unknown id) and the write
   goes through anyway (it must fail closed);
4. Core trusts the guard's view from the session's open: the own PR changed
   since, and a write to the old one still goes through;
5. a builder with no PR yet writes;
6. no record of a write, or a token in the record (a tool result, an
   event's data, the command line).
"""

import shlex
from pathlib import Path

from switchboard import config as config_mod
from switchboard.activity import REDACTED
from switchboard.core import agent_gh
from tests.e2e.gh_harness import SECRET_TOKEN, GhWorld
from tests.e2e.m4_harness import Agents, codex_script, to_build_gated

ARTIFACT = "agents_gh_writes"


def resolve(thread: str) -> str:
    query = (
        f'mutation {{ resolveReviewThread(input: {{threadId: "{thread}"}})'
        " { thread { id isResolved } } }"
    )
    return f"gh api graphql -f query={shlex.quote(query)}"


def reply(thread: str) -> str:
    query = (
        "mutation($t: ID!) { addPullRequestReviewThreadReply(input:"
        ' {pullRequestReviewThreadId: $t, body: "fixed in the next commit"})'
        " { comment { id } } }"
    )
    return f"gh api graphql -f query={shlex.quote(query)} -f t={thread}"


def test_agents_gh_writes(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(config_mod, "MACOS", True)
    monkeypatch.setattr(agent_gh, "VERIFY_TIMEOUT", 1.0)
    w = GhWorld(tmp_path, monkeypatch)
    codex_script(w, {"turns": []})
    w.start()
    try:
        a = Agents(w)
        f = to_build_gated(
            w, a, "Queue 409 (gh writes)",
            on_gate=lambda gate: w.own_pr(w.workflow()["task_id"], 7),
        )  # fmt: skip
        builder = f["build_run"]["id"]
        branch = w.branch_of(f["task"])
        assert w.gh_of(builder) == ["act", "octo/app#7"]
        w.agent_writes(
            threads={
                "PRRT_own": {"slug": "octo/app", "number": 7},
                "PRRT_other": {"slug": "octo/app", "number": 8},
                "PRRT_lib": {"slug": "octo/lib", "number": 7},
            },
            runs={
                "100": {"head_branch": branch, "full_name": "octo/app"},
                "101": {"head_branch": "main", "full_name": "octo/app"},
                "102": {"head_branch": branch, "full_name": "octo/lib"},
            },
        )

        def call(command: str) -> list[str]:
            got = w.can_use_tool(builder, "Bash", {"command": command})
            return [got.behavior, getattr(got, "message", "") or ""]

        # 1, 2: Core confirms the thread or run is the own PR's
        rows = {
            "resolve own thread": call(resolve("PRRT_own")),
            "reply on own thread": call(reply("PRRT_own")),
            "resolve another PR's thread": call(resolve("PRRT_other")),
            "resolve another repo's thread": call(resolve("PRRT_lib")),
            "resolve an unknown thread": call(resolve("PRRT_nope")),
            "rerun own run": call("gh run rerun 100 --failed"),
            "rerun another branch's run": call("gh run rerun 101"),
            "rerun another repo's run": call("gh run rerun 102"),
            "rerun an unknown run": call("gh run rerun 103"),
            "comment on own PR": call("gh pr comment 7 -R octo/app -b 'on it'"),
        }
        allowed = {k for k, (b, _) in rows.items() if b == "allow"}
        assert allowed == {
            "resolve own thread", "reply on own thread", "rerun own run",
            "comment on own PR",
        }, rows  # fmt: skip
        assert "octo/app#8, not this task's own PR" in rows[
            "resolve another PR's thread"
        ][1]
        assert "ran on main" in rows["rerun another branch's run"][1]
        assert "could not confirm" in rows["resolve an unknown thread"][1]
        assert "could not confirm" in rows["rerun an unknown run"][1]
        lookups = w.gh_calls()
        assert any("id=PRRT_own" in c for c in lookups), lookups
        assert ["api", "repos/octo/app/actions/runs/100"] in lookups, lookups
        w.record("1-2 Core confirms threads and runs with the daemon's login",
                 rows=rows, lookups=len(lookups))  # fmt: skip

        # 1b (correction p1): the thread id given twice (Core would check
        # PRRT_own, gh would send PRRT_other: -F applies after -f): denied
        # by the guard, no lookup, no allowed write recorded
        before = len(w.run_events(builder, agent_gh.WRITE_EVENT))
        calls_before = len(w.gh_calls())
        query = (
            "mutation($threadId: ID!) { resolveReviewThread(input:"
            " {threadId: $threadId}) { thread { id } } }"
        )
        twice = call(
            f"gh api graphql -f query={shlex.quote(query)}"
            " -F threadId=PRRT_other -f threadId=PRRT_own"
        )
        assert twice[0] == "deny" and "more than once" in twice[1], twice
        assert len(w.gh_calls()) == calls_before
        assert len(w.run_events(builder, agent_gh.WRITE_EVENT)) == before
        w.record("1b a thread id given twice: denied, nothing looked up",
                 twice=twice)  # fmt: skip

        # 3: GitHub errors and timeouts deny
        w.set_gh(agent_fail="error")
        error = call(resolve("PRRT_own"))
        w.set_gh(agent_fail="timeout")
        timeout = call("gh run rerun 100")
        w.set_gh(agent_fail=None)
        assert error[0] == "deny" and "try again" in error[1], error
        assert timeout[0] == "deny" and "try again" in timeout[1], timeout
        assert "ghp_" not in error[1]  # gh's stderr is never echoed
        w.record("3 an error or a timeout denies", error=error, timeout=timeout)

        # 4: the own PR moved since the session opened (Core adopted #9):
        # the session's guard still says #7, Core's fresh read denies
        w.own_pr(f["task"], 9)
        stale = call("gh pr comment 7 -R octo/app -b 'still here'")
        assert stale[0] == "deny" and "#9" in stale[1], stale
        w.own_pr(f["task"], 7)
        w.record("4 Core reads the own PR again for every write", stale=stale)

        # 5: a builder with no PR yet (a manual task) writes nothing
        manual = w.start_on("Builder on app (no PR)", "app")
        assert w.gh_of(manual["id"]) == ["act", None]
        got = w.can_use_tool(manual["id"], "Bash", {"command": "gh pr comment 7 -b x"})
        assert got.behavior == "deny" and agent_gh.NO_PR_YET in got.message, got
        w.record("5 no PR yet: denied", got=[got.behavior, got.message])

        # 6: the record, redacted (a token in the command and in event data)
        leaked = call(f"gh pr comment 7 -R octo/app -b 'oops {SECRET_TOKEN}'")
        assert leaked[0] == "allow"
        events = w.run_events(builder, agent_gh.WRITE_EVENT)
        summary = [[e["what"], e["target"], e["verdict"]] for e in events]
        assert len(events) == len(rows) + 4, summary
        assert all(SECRET_TOKEN not in str(e) for e in events)
        assert REDACTED in events[-1]["command"]
        task_events = [
            e for e in w.call(w.core.events_for, "task", f["task"])
            if e["kind"] == agent_gh.TASK_WRITE_EVENT
        ]  # fmt: skip
        assert len(task_events) == len(events)
        w.call(
            w.manager.record_runtime_event, builder, "run.runtime.tool_result",
            {"tool_id": "t1", "output": f"hosts.yml says {SECRET_TOKEN}",
             "nested": {"lines": [f"oauth_token: {SECRET_TOKEN}"]}},
        )  # fmt: skip
        [result] = w.run_events(builder, "run.runtime.tool_result")
        assert SECRET_TOKEN not in str(result)
        assert result["output"] == f"hosts.yml says {REDACTED}"
        assert result["nested"] == {"lines": [f"oauth_token: {REDACTED}"]}
        w.record(
            "6 every write recorded on the run and the task; tokens redacted",
            writes=summary, task_events=len(task_events), tool_result=result,
        )  # fmt: skip
        assert Path(w.run_row(builder).worktree).exists()
    finally:
        w.stop()
    w.write_artifact(ARTIFACT)
