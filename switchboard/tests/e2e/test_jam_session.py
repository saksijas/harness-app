"""047 Task 3: a jam's session, end to end (spec 2026-11-03-jam-design §4,
§7; plan D1-D4). One artifact, `jam_session`.

Failure modes, written before the code (AGENTS.md):
1. creating a jam starts a run (it must wait for the first message), or an
   unknown repo is accepted;
2. the jam agent works on a branch it could commit to, or on anything but a
   detached checkout of the jam's `base_sha`;
3. its spec has a write tool, gh, MCP, connectors or full access;
4. its first prompt lacks Core's role text or the operator's message; a
   second message while it is idle starts a second run instead of going to
   the same session;
5. a message sent while no account is free is lost: the queued run's first
   prompt must carry it;
6. a new run after a stop forgets the jam (no recap of the earlier turns);
7. archive leaves the run, the checkout or the jam in the list, or still
   takes messages;
8. a jam turn reaches the orchestrator;
9. a jam quiet for a week keeps its idle session and checkout; or the next
   message after the idle stop finds no checkout.
"""

from datetime import timedelta
from pathlib import Path

from switchboard.core import account_state as st
from switchboard.jams import prompt as jam_prompt
from switchboard.jams import service as jam_service
from switchboard.runtimes.tool_profiles import HELPER_TOOLS
from tests.e2e.jam_harness import JamWorld
from tests.e2e.m4_harness import git

ARTIFACT = "jam_session"


def head_of(path: Path) -> tuple[str, str]:
    """(HEAD's sha, the branch HEAD names or "detached")."""
    sha = git("rev-parse", "HEAD", cwd=path)
    branch = git("symbolic-ref", "-q", "HEAD", cwd=path, check=False) or "detached"
    return sha, branch


def test_jam_session(tmp_path, monkeypatch):
    w = JamWorld(tmp_path, monkeypatch)
    w.start()
    wakes = len(w.brain_prompts)

    # 1. create: no run; an unknown repo is refused
    bad = w.api("POST", "/api/jams", json={"repo": "nope"})
    assert bad.status_code == 422, bad.text
    j = w.jam()
    d = w.detail(j)
    assert (d["run_id"], d["state"], d["outputs"]) == (None, None, [])
    assert d["jam"]["title"] == "New jam"
    base = d["jam"]["base_sha"]
    assert base == w.remote_sha("main")
    w.record("created", jam=j, base_sha=base, title=d["jam"]["title"])

    # 2. the first message starts one run on a detached checkout at base_sha
    r = w.say(j, "How does the queue work?")
    assert r.status_code == 202, r.text
    run1 = w.run(j)
    [(spec, first)] = w.started(j)
    cwd = Path(run1.worktree)
    assert head_of(cwd) == (base, "detached")
    task = w.task_of(j)
    assert git("branch", "--list", f"sb/{task}*", cwd=w.repo_path) == ""
    # 3. the locked-down spec
    assert spec.tools == HELPER_TOOLS and spec.helper
    assert spec.gh is None and spec.mcp_pins is None and not spec.allow_mcp
    assert spec.connectors == () and not spec.full_access
    assert not {"Edit", "Write", "WebFetch", "WebSearch", "Task"} & set(spec.tools)
    # 4. Core's role text, the repo and the message; the title from it
    assert first.startswith(jam_prompt.ROLE_TEXT)
    assert f"Repository app at {base}." in first
    assert "How does the queue work?" in first
    assert w.detail(j)["jam"]["title"] == "How does the queue work?"
    w.record(
        "first message",
        run=run1.id,
        worktree_head=list(head_of(cwd)),
        tools=sorted(spec.tools),
        gh=spec.gh,
        mcp=spec.allow_mcp,
        title=w.detail(j)["jam"]["title"],
    )

    # 4. a second message while idle goes to the same session
    w.reply(j, "It is FIFO per repo.")
    assert w.detail(j)["state"] == "idle"
    assert w.say(j, "And priorities?").status_code == 202
    sent = [(rid, text) for rid, text, _ in w.fake("claude").sent if rid == run1.id]
    assert sent == [(run1.id, "And priorities?")]
    assert len(w.runs(j)) == 1
    w.reply(j, "There are none yet.")
    w.record("second message", runs=len(w.runs(j)), sent=[t for _, t in sent])

    # 5. no account free: the message waits, the queued run carries it
    assert w.api("POST", f"/api/runs/{run1.id}/stop").status_code == 200
    for alias in ("claude-a", "claude-b"):
        w.call(st.set_disabled, w.core, alias, True, "test")
    assert w.say(j, "Third: should we add priorities?").status_code == 202
    assert len(w.runs(j)) == 1
    assert w.call(w.core.get_task, task).status == "queued"
    for alias in ("claude-a", "claude-b"):
        w.call(st.set_disabled, w.core, alias, False)
    w.call(w.manager.pump_queue)
    run2 = w.run(j, 2)
    assert run2.id != run1.id
    _, second = w.started(j)[-1]
    # 6. the recap of the earlier turns, then the waiting message
    assert "<<<DATA jam_recap" in second
    assert "It is FIFO per repo." in second and "And priorities?" in second
    assert second.index("<<<END DATA jam_recap>>>") < second.index(
        "Third: should we add priorities?"
    )
    assert head_of(Path(run2.worktree)) == (base, "detached")
    w.record("no account, then a new run", run=run2.id, recap=True)

    # 8. none of it reached the orchestrator
    assert len(w.brain_prompts) == wakes

    # 9. a week quiet: the idle run stops and the checkout goes; a new
    # message makes both again
    w.reply(j, "Priorities would need a column.")
    w.clock.advance(timedelta(days=jam_service.IDLE_STOP_DAYS, minutes=1))
    w.call(jam_service.tick, w.manager)
    assert w.call(w.core.get_run, run2.id).status == "stopped"
    assert not Path(run2.worktree).exists()
    assert w.say(j, "Back again").status_code == 202
    run3 = w.run(j, 3)
    assert head_of(Path(run3.worktree)) == (base, "detached")
    w.record("idle stop", stopped=run2.id, new_run=run3.id)

    # 7. archive
    out = w.api("POST", f"/api/jams/{j}/archive")
    assert out.status_code == 200 and out.json()["archived_at"], out.text
    assert w.call(w.core.get_run, run3.id).status == "stopped"
    assert not Path(run3.worktree).exists()
    assert [x["jam_id"] for x in w.api("GET", "/api/jams").json()] == []
    assert [x["jam_id"] for x in w.api("GET", "/api/jams?archived=true").json()] == [j]
    late = w.say(j, "one more")
    assert late.status_code == 409 and "archived" in late.text
    assert w.api("GET", "/api/jams/j_missing").status_code == 404
    w.record("archived", status=w.call(w.core.get_task, task).status)
    assert len(w.brain_prompts) == wakes
    w.write_artifact(ARTIFACT)
