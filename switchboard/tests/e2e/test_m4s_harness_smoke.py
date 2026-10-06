"""The M4S harness itself (plan Task 16, step 1): a capture-mode laptop
world boots with the steering brain, and one manual Claude run is captured.

Failure modes: the capture world silently runs M4's FakeRuntime (no options
to read, every scenario-3 fact vacuous); the captured client is not the
run's session (wrong cwd, prompt not sent); the world is not a laptop (no
`.git/config` guard, a server egress plan); the brain is M4's, not the
steering one; the session outlives the run's stop.
"""

from switchboard.runtimes.claude import ClaudeRuntime
from switchboard.runtimes.egress import EGRESS_EVENT
from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.m4s_harness import CapturingClient, M4SWorld, SteeringBrain, claude_facts


def test_m4s_harness_smoke(tmp_path, monkeypatch):
    w = M4SWorld(tmp_path, monkeypatch, claude="capture", brain=SteeringBrain)
    w.start()
    try:
        assert isinstance(w.runtimes["claude"], ClaudeRuntime)
        assert isinstance(w.brain, SteeringBrain)
        guard = w.call(w.core.events_for, "repo_guard", "app")
        _, run = w.start_task("Smoke", mode="plan")
        client = w.claude_client(run["id"])
        assert isinstance(client, CapturingClient) and len(w.claude_clients) == 1
        assert str(client.options.cwd) == w.run_row(run["id"]).worktree
        assert len(client.queries) == 1 and "Smoke" in client.queries[0]
        egress = [
            {k: e[k] for k in ("mode", "ns")}
            for e in w.call(w.core.events_for, "run", run["id"])
            if e["kind"] == EGRESS_EVENT
        ]
        assert egress == [{"mode": "laptop", "ns": None}]
        r = w.api("POST", f"/api/runs/{run['id']}/stop")
        assert r.status_code == 200, r.text
        w.wait(lambda: client.disconnects == 1, "the session closed")
        w.record(
            "a laptop capture world: one manual run captured, then stopped",
            guard=[[e["kind"], e["by"]] for e in guard],
            options={
                k: claude_facts(client.options)[k]
                for k in ("tools", "pre_tool_use_hook")
            },
            egress=egress,
            run=w.run_row(run["id"]).status,
        )
    finally:
        w.stop()
    write_world_artifact(w, "m4s_harness_smoke", "laptop_capture")
