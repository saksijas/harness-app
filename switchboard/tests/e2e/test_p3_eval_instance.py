"""P3 Task 3: the mirror, the headless eval instance and EvalCapture.

The 008 draft's Task 0 spike, as scenarios (results in the task report):
(a) `engine.runners["publish"]` replaced by EvalCapture ends a delivery
    `delivered` with no push;
(b) the login-only gh runner passes admission's `_check_github`;
(c) a truncated mirror plus `url.insteadOf` passes `slug_for`, the repo
    guard and `fetch_target`, and `refuse_shallow` (the clone has the full
    history of `start_sha`);
(d) PARTIAL: harness-app at an older SHA (7831fc7) synced and ran
    tests/test_config.py offline (`uv sync --offline`, 21 passed), from the
    host's warm uv cache, not inside the validation sandbox (Ruling R10:
    Task 4 pre-warms per task in the sandbox).

Ways an eval could leak the solution or publish, written down before the
scenarios (Review Focus 1 and 2):
1. the workspace reaches `c1` through a ref, a reflog or the object store;
2. the hidden overlay (`accept/`) or its content is in the workspace;
3. a gh call other than the login check (a PR list, a PR create);
4. a push: a new ref in the mirror (the eval's "GitHub") or in the live
   world's bare remote;
5. a write to the live state database (mtime or row counts change);
6. any non-loopback connection or name lookup (the socket guard);
7. the eval leasing ports from the live range (fix round 1);
8. a server-mode live config (R5), or a state dir inside live state;
9. a Codex worker in laptop mode, which can read anything (R9).

031 Task 14: the eval task is a composed task (Deliver went with B): the
workspace is its build agent's worktree, and the delivery its PR, captured.
"""

import asyncio
import json

import pytest

from switchboard.evals import capture as capture_mod
from switchboard.evals import instance as instance_mod
from tests.e2e import m5_harness
from tests.e2e.m4_harness import commit_files, git
from tests.e2e.p3_harness import EvalDriver, P3World, git_lines

BRIEF = "Add mul(a, b) to calc.py, with a test."
PLAN_PATH = "docs/plans/mul.md"  # 031 Task 14: the agent's committed plan


def _world(tmp_path, monkeypatch) -> P3World:
    w = P3World(tmp_path, monkeypatch)
    w.start()  # the live daemon makes its database, then stops
    w.stop()
    return w


# P2b x P3
def _gh_issues_from_live_on(live, tmp_path) -> dict:
    """eval_config over a live config with GitHub issues on, globally and on
    every repo: both come out off."""
    on = live.settings.model_copy(
        update={"github_issues": live.settings.github_issues.model_copy(
            update={"enabled": True})}
    )  # fmt: skip
    repos = [r.model_copy(update={"github_issues": True}) for r in live.repos]
    cfg = instance_mod.eval_config(
        live.model_copy(update={"settings": on}),
        state_dir=tmp_path / "eval-state-gh-issues",
        repos=repos,
    )
    return {
        "enabled": cfg.settings.github_issues.enabled,
        "repos": [r.github_issues for r in cfg.repos],
    }


# end P2b x P3


def test_workspace_sees_only_ancestors(tmp_path, monkeypatch):
    w = _world(tmp_path, monkeypatch)
    task_dir = w.write_task("mul")
    overlay = (task_dir / "accept" / "test_mul.py").read_bytes()
    d = EvalDriver(w, tmp_path / "eval-state", accept_dirs=(task_dir / "accept",))
    try:
        forbidden = instance_mod.eval_forbidden_paths(d.instance)
        live = d.live_config
        for must in (
            live.repo("fixture").path,
            live.repo("app").path,
            live.settings.db_path.parent,
            task_dir / "accept",
        ):
            assert must.absolute() in forbidden, must
        _, _, ws = d.drive_composed("Add mul", BRIEF)  # 031 Task 14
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
            forbidden_paths=[str(p) for p in forbidden],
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
        mirror_before = git("--git-dir", str(d.mirror), "for-each-ref", cwd=tmp_path)
        # 031 Task 14: a composed task's agent builds; Core publishes
        task_id, agent, wt = d.drive_composed("Add mul", BRIEF)
        commit_files(wt, {PLAN_PATH: "# Add mul\n"}, "the plan", w.clock)
        commit_files(wt, w.solution_files, w.solution_message, w.clock)
        head = git("rev-parse", "HEAD", cwd=wt)
        published = d.finish_composed(task_id, agent, PLAN_PATH)
        assert not any(c["is_error"] for c in published), published
        wf = d.wait(
            lambda: (x := d.workflow()).status == "delivered" and x, "delivered", 30
        )
        captured = capture_mod.read_capture(d.instance.capture_dir, task_id)
        task = d.call(d.core.get_task, task_id)
        mirror_after = git("--git-dir", str(d.mirror), "for-each-ref", cwd=tmp_path)
        in_mirror = git(
            "--git-dir", str(d.mirror), "cat-file", "-t", head,
            cwd=tmp_path, check=False,
        )  # fmt: skip
        gh_calls = list(d.instance.gh.calls)
        cfg = d.instance.config
        live_cfg = d.instance.live  # P2b x P3
        runtimes = sorted(d.manager.runtimes)
        switched = list(d.instance.switched_personas)
        bundle = state / "captures" / task_id / capture_mod.BUNDLE
        bundle_heads = git("bundle", "list-heads", str(bundle), cwd=d.repo.path)
    finally:
        d.close()
    live_after = w.live_db_snapshot()
    live_remote_after = git("--git-dir", str(w.bare), "for-each-ref", cwd=tmp_path)
    refused_log = state / "gh-refused.log"

    assert wf.status == "delivered"
    assert captured is not None and captured["head_sha"] == head
    assert captured["target_sha"] == w.c0 and captured["bundle"] == "candidate.bundle"
    assert head in bundle_heads
    # Pair Task 8: the Pair reviewer (Codex) is switched too
    assert runtimes == ["claude"] and switched == ["Reviewer", "Pair Reviewer"]
    assert task.status == "done"
    # 031 Task 14: none at all (Deliver's admission made the login check)
    assert all(c == instance_mod.LOGIN_ARGS for c in gh_calls), gh_calls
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
        # P2b x P3 (ruling P3-R6): GitHub issues intake is off in the eval,
        # even when the live config turns it on
        "github_issues_enabled": s.github_issues.enabled,
        "repo_github_issues": [r.github_issues for r in cfg.repos],
        "github_issues_from_live_on": _gh_issues_from_live_on(live_cfg, tmp_path),
        # end P2b x P3
        # P2c x P3: no helper agents in an eval run, though the live config
        # has them on (the default)
        "live_helpers_enabled": live_cfg.settings.helpers.enabled,
        "helpers_enabled": s.helpers.enabled,
        # end P2c x P3
        "db_in_eval_state": s.db_path.parent == state,
        "accounts_kept": [a.alias for a in cfg.accounts],
        "repos": [[r.alias, r.github] for r in cfg.repos],
        "runtimes": runtimes,
        "personas_switched_to_claude": switched,
        "live_port_range": list(w_ports := w_live_ports(w)),
        "eval_port_range": list(s.port_range),
        "port_ranges_apart": apart(s.port_range, w_ports),
        "laptop_only": refusals(w, tmp_path),
    }
    assert off["port_ranges_apart"]
    assert off["laptop_only"]["server_mode"] == instance_mod.LAPTOP_ONLY
    # 031 Task 14: B's instance runs its own orchestrator (it composes the
    # task; test_compose_eval.py checks it talks to no world)
    assert off["telegram_chat_id"] is None and off["orchestrator_on"]
    assert not off["pr_watch_enabled"] and off["db_in_eval_state"]
    # P2b x P3
    assert off["github_issues_enabled"] is False
    assert not any(off["repo_github_issues"])
    from_on = off["github_issues_from_live_on"]
    assert from_on["enabled"] is False
    assert from_on["repos"] and not any(from_on["repos"])
    # end P2b x P3
    # P2c x P3
    assert off["live_helpers_enabled"] is True
    assert off["helpers_enabled"] is False
    # end P2c x P3
    w.record(
        "eval delivery",
        workflow=wf.status,
        task=task.status,
        capture=json.loads(json.dumps(captured)),
        bundle_heads=bundle_heads.split(),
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


def w_live_ports(w: P3World) -> tuple[int, int]:
    from switchboard.config import load_config

    return load_config(w.cfg).settings.port_range


def apart(a: tuple[int, int], b: tuple[int, int]) -> bool:
    return a[1] < b[0] or b[1] < a[0]


def refusals(w: P3World, tmp_path) -> dict[str, str]:
    """Each refusal EvalInstance makes before anything is written (R5 and
    the state-dir rule): the first part of its message."""
    from switchboard.config import load_config
    from switchboard.evals.instance import EvalInstance

    live = load_config(w.cfg)

    def refused(config, state_dir) -> str:
        inst = EvalInstance(config, state_dir=state_dir, repos=[], environ={})
        with pytest.raises(ValueError) as got:
            asyncio.run(inst.__aenter__())
        assert not (state_dir / "gh").exists(), "refused before anything is written"
        assert not (state_dir / "sb.db").exists()
        return str(got.value).split(" (")[0]

    server = live.model_copy(
        update={"settings": live.settings.model_copy(update={"worker_user": "sbw"})}
    )
    return {
        "server_mode": refused(server, tmp_path / "eval-server"),
        "holds_live_db": refused(live, tmp_path).replace(str(tmp_path), "<tmp>"),
        "in_live_worktrees": refused(
            live, live.settings.worktree_root / "eval"
        ).replace(str(tmp_path.resolve()), "<tmp>"),
        "in_live_repo": refused(live, w.fixture_path / "eval").replace(
            str(tmp_path.resolve()), "<tmp>"
        ),
    }
