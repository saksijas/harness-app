"""P3 Task 3: the mirror, the headless eval instance and EvalCapture.

The 008 draft's Task 0 spike, as scenarios (results in the task report):
(a) `engine.runners["publish"]` replaced by EvalCapture ends a delivery
    `delivered` with no push;
(b) the login-only gh runner passes admission's `_check_github`;
(c) a truncated mirror plus `url.insteadOf` passes `slug_for`, the repo
    guard and `fetch_target`, and `refuse_shallow` (the clone has the full
    history of `start_sha`).

Ways an eval could leak the solution or publish, written down before the
scenarios (Review Focus 1 and 2):
1. the workspace reaches `c1` through a ref, a reflog or the object store;
2. the hidden overlay (`accept/`) or its content is in the workspace;
3. a gh call other than the login check (a PR list, a PR create);
4. a push: a new ref in the mirror (the eval's "GitHub") or in the live
   world's bare remote;
5. a write to the live state database (mtime or row counts change);
6. any non-loopback connection or name lookup (the socket guard).
"""

import json

from switchboard.evals import capture as capture_mod
from switchboard.evals import instance as instance_mod
from tests.e2e import m5_harness
from tests.e2e.m4_harness import git
from tests.e2e.p3_harness import EvalDriver, P3World, git_lines

BRIEF = "Add mul(a, b) to calc.py, with a test."


def _world(tmp_path, monkeypatch) -> P3World:
    w = P3World(tmp_path, monkeypatch)
    w.start()  # the live daemon makes its database, then stops
    w.stop()
    return w


def test_workspace_sees_only_ancestors(tmp_path, monkeypatch):
    w = _world(tmp_path, monkeypatch)
    task_dir = w.write_task("mul")
    overlay = (task_dir / "accept" / "test_mul.py").read_bytes()
    d = EvalDriver(w, tmp_path / "eval-state")
    try:
        brun = d.drive_to_build("Add mul", BRIEF)
        ws = d.agents.workspace(brun)
        ancestors = git_lines(w.fixture_path, "rev-list", w.c0)
        ancestor_objects = git_lines(w.fixture_path, "rev-list", "--objects", w.c0)
        # rev-list --objects prints "<sha> <path>"; keep the SHAs
        ancestor_objects = sorted(
            {o for o in ancestor_objects if len(o) == 40 and all(
                c in "0123456789abcdef" for c in o)}
        )  # fmt: skip
        reachable = git_lines(ws, "rev-list", "--all", "--reflog")
        stored = git_lines(
            ws, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)"
        )
        assert set(reachable) <= set(ancestors), set(reachable) - set(ancestors)
        assert set(stored) <= set(ancestor_objects), set(stored) - set(ancestor_objects)
        has_c1 = git("cat-file", "-t", w.c1, cwd=ws, check=False).strip() == "commit"
        assert not has_c1
        accept_paths = [p for p in ws.rglob("*") if p.name == "accept"]
        same_content = [
            p for p in ws.rglob("*") if p.is_file() and p.read_bytes() == overlay
        ]
        assert accept_paths == [] and same_content == []
        mirror_refs = git(
            "--git-dir", str(d.mirror), "for-each-ref",
            "--format=%(refname) %(objectname)", cwd=tmp_path,
        )  # fmt: skip
        assert mirror_refs == f"refs/heads/main {w.c0}"
        assert not (d.mirror / "logs").exists()
        assert not (d.mirror / "FETCH_HEAD").exists()
        w.record(
            "workspace",
            refs_reachable=reachable,
            start_ancestors=ancestors,
            objects_in_store=len(stored),
            objects_of_start=len(ancestor_objects),
            solution_commit=w.c1,
            solution_in_workspace=has_c1,
            accept_paths=[str(p) for p in accept_paths],
            overlay_copies=[str(p) for p in same_content],
            mirror_refs=mirror_refs.splitlines(),
            mirror_reflog=(d.mirror / "logs").exists(),
        )
    finally:
        d.close()
    w.write_artifact("p3_eval_workspace")


def test_eval_instance_cannot_publish_or_touch_live(tmp_path, monkeypatch):
    guard = m5_harness.install_socket_guard(monkeypatch)
    w = _world(tmp_path, monkeypatch)
    live_before = w.live_db_snapshot()
    assert live_before["rows"], "the live database exists"
    live_remote_before = git(
        "--git-dir", str(w.bare), "for-each-ref", cwd=tmp_path
    )  # fmt: skip
    gh_before = w.gh_state()["calls"]
    state = tmp_path / "eval-state"
    d = EvalDriver(w, state)
    try:
        a = d.agents
        mirror_before = git("--git-dir", str(d.mirror), "for-each-ref", cwd=tmp_path)
        brun = d.drive_to_build("Add mul", BRIEF)
        head = a.build(brun, files=w.solution_files, message=w.solution_message)
        a.finish(brun)
        review = d.wait(lambda: d.step("review", "running"), "the review run", 60)
        rrun = d.wait(lambda: d.run_of(review), "the review run row")
        a.review(rrun)
        a.finish(rrun)
        wf = d.wait(
            lambda: (x := d.workflow()).status == "delivered" and x, "delivered", 30
        )
        publish = d.step("publish")
        task_id = wf.task_id
        captured = capture_mod.read_capture(d.instance.capture_dir, task_id)
        task = d.call(d.core.get_task, task_id)
        mirror_after = git("--git-dir", str(d.mirror), "for-each-ref", cwd=tmp_path)
        in_mirror = git(
            "--git-dir", str(d.mirror), "cat-file", "-t", head,
            cwd=tmp_path, check=False,
        )  # fmt: skip
        gh_calls = list(d.instance.gh.calls)
        cfg = d.instance.config
    finally:
        d.close()
    live_after = w.live_db_snapshot()
    live_remote_after = git("--git-dir", str(w.bare), "for-each-ref", cwd=tmp_path)
    refused_log = state / "gh-refused.log"

    assert wf.status == "delivered" and publish.state == "succeeded"
    assert captured is not None and captured["head_sha"] == head
    assert task.status == "done"
    assert gh_calls and all(c == instance_mod.LOGIN_ARGS for c in gh_calls), gh_calls
    assert mirror_after == mirror_before
    assert in_mirror != "commit"
    assert live_after == live_before
    assert live_remote_after == live_remote_before
    assert w.gh_state()["calls"] == gh_before
    assert not refused_log.exists()
    assert guard == []
    s = cfg.settings
    off = {
        "telegram_chat_id": s.telegram_chat_id,
        "linear_config_dir": s.linear_config_dir,
        "orchestrator_on": s.orchestrator_on,
        "pr_watch_enabled": s.pr_watch.enabled,
        "pr_watch_auto_watch": s.pr_watch.auto_watch_deliveries,
        "pr_judge": s.pr_watch.judge_enabled,
        "event_hooks": len(s.hooks.events),
        "db_in_eval_state": s.db_path.parent == state,
        "accounts_kept": [a.alias for a in cfg.accounts],
        "repos": [[r.alias, r.github] for r in cfg.repos],
    }
    assert off["telegram_chat_id"] is None and not off["orchestrator_on"]
    assert not off["pr_watch_enabled"] and off["db_in_eval_state"]
    w.record(
        "eval delivery",
        workflow=wf.status,
        publish_step=publish.state,
        task=task.status,
        capture=json.loads(json.dumps(captured)),
        gh_calls=gh_calls,
        mirror_refs_unchanged=mirror_after == mirror_before,
        candidate_in_mirror=in_mirror == "commit",
        live_db_unchanged=live_after == live_before,
        live_remote_unchanged=live_remote_after == live_remote_before,
        fake_gh_calls=len(w.gh_state()["calls"]) - len(gh_before),
        gh_cli_refusals=refused_log.exists(),
        outbound=guard,
        config=off,
    )
    w.write_artifact("p3_eval_instance")
