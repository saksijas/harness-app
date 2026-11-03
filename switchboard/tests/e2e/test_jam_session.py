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
6. a new run after a stop starts a new session although the stored one can
   be resumed (operator 2026-11-03); or, when it cannot (the account moved,
   the runtime refuses the session), the fresh session forgets the jam (no
   recap) or the transcript does not say it went on in a new session;
7. archive leaves the run, the checkout or the jam in the active list, or
   still takes messages; or it loses the jam (unarchive must bring it back
   and resume it);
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
    # the stored conversation shows the message the first prompt carried
    page = w.api("GET", f"/api/runs/{run1.id}/transcript").json()["entries"]
    assert [(e["kind"], e["source"], e["body"]) for e in page] == [
        ("user", "operator", "How does the queue work?")
    ]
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

    # 5. no account free: the message waits; the queued run resumes the
    # stored session on the account that holds it, with just that message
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
    how, spec2, text2 = w.opened(run2.id)
    assert (how, spec2.session_id, run2.account) == (
        "resume", run1.session_id, run1.account,
    )  # fmt: skip
    assert text2 == "Third: should we add priorities?"
    assert head_of(Path(run2.worktree)) == (base, "detached")
    w.record("no account, then the stored session", run=run2.id, opened=how)

    # 6a. the account that holds the session is out: a fresh session on the
    # other one, seeded with the recap, and one "continued" line
    w.reply(j, "Priorities would need a column.")
    assert w.api("POST", f"/api/runs/{run2.id}/stop").status_code == 200
    w.call(st.set_disabled, w.core, run2.account, True, "test")
    assert w.say(j, "Moved accounts?").status_code == 202
    run3 = w.run(j, 3)
    how, _, text3 = w.opened(run3.id)
    assert how == "start" and run3.account != run2.account
    assert "<<<DATA jam_recap" in text3
    assert (
        "It is FIFO per repo." in text3 and "Priorities would need a column." in text3
    )
    assert text3.index("<<<END DATA jam_recap>>>") < text3.index("Moved accounts?")
    assert w.system_lines(run3.id) == [jam_prompt.CONTINUED]
    w.call(st.set_disabled, w.core, run2.account, False)
    w.record("account moved", run=run3.id, opened=how, system=w.system_lines(run3.id))

    # 6b. the runtime cannot resume the stored session: a fresh seeded one
    w.reply(j, "Yes, on the other account.")
    assert w.api("POST", f"/api/runs/{run3.id}/stop").status_code == 200
    rt = w.fake("claude")

    async def gone(spec, prompt):
        raise RuntimeError("No conversation found with session ID")

    monkeypatch.setattr(rt, "resume", gone)
    assert w.say(j, "Still there?").status_code == 202
    run4 = w.run(j, 4)
    how, _, text4 = w.opened(run4.id)
    assert how == "start" and run4.account == run3.account
    assert "<<<DATA jam_recap" in text4 and "Yes, on the other account." in text4
    assert text4.rstrip().endswith("Still there?")
    assert w.system_lines(run4.id) == [jam_prompt.CONTINUED]
    assert w.call(w.core.get_run, run4.id).status == "running"
    monkeypatch.undo()
    w.record("resume failed", run=run4.id, opened=how, system=w.system_lines(run4.id))

    # 8. none of it reached the orchestrator
    assert len(w.brain_prompts) == wakes

    # 9. a week quiet: the idle run stops and the checkout goes; a new
    # message makes the checkout again and resumes the session
    w.reply(j, "Here.")
    w.clock.advance(timedelta(days=jam_service.IDLE_STOP_DAYS, minutes=1))
    w.call(jam_service.tick, w.manager)
    assert w.call(w.core.get_run, run4.id).status == "stopped"
    assert not Path(run4.worktree).exists()
    assert w.say(j, "Back again").status_code == 202
    run5 = w.run(j, 5)
    assert w.opened(run5.id)[0] == "resume"
    assert head_of(Path(run5.worktree)) == (base, "detached")
    w.record("idle stop", stopped=run4.id, new_run=run5.id)

    # 7. archive: read-only in Archived until unarchive; nothing is lost
    w.reply(j, "Welcome back.")
    out = w.api("POST", f"/api/jams/{j}/archive")
    assert out.status_code == 200 and out.json()["archived_at"], out.text
    assert w.call(w.core.get_run, run5.id).status == "stopped"
    assert not Path(run5.worktree).exists()
    assert [x["jam_id"] for x in w.api("GET", "/api/jams").json()] == []
    assert [x["jam_id"] for x in w.api("GET", "/api/jams?archived=true").json()] == [j]
    late = w.say(j, "one more")
    assert late.status_code == 409 and "archived" in late.text
    assert w.detail(j)["run_id"] == run5.id  # still readable
    assert w.detail(j)["run_ids"] == [r.id for r in w.runs(j)]
    back = w.api("POST", f"/api/jams/{j}/unarchive")
    assert back.status_code == 200 and back.json()["archived_at"] is None
    assert w.say(j, "one more").status_code == 202
    run6 = w.run(j, 6)
    assert w.opened(run6.id)[0] == "resume"
    assert w.api("GET", "/api/jams/j_missing").status_code == 404
    w.record("archived and back", runs=len(w.runs(j)))
    assert len(w.brain_prompts) == wakes
    w.write_artifact(ARTIFACT)
