"""A full-access build run exports git's config pin, not its location pin
(t_20436f1534d6, operator decision 2026-10-23: "Drop pin on full-access").

`worktrees.build_git_env` pins a build run's git with GIT_DIR, GIT_COMMON_DIR
and GIT_WORK_TREE (so a sandboxed agent cannot steer the CLI's own startup
git to a git dir it planted) plus the BUILD_GIT_CONFIG pairs (hooks and
fsmonitor off, replace refs and the commit graph off, every credential
helper reset). Every command the agent runs inherits it: a test suite's
`git init`/`git config`/`git commit` in a temp dir then wrote the shared
repository's .git (core.worktree, core.bare, refs, commits). A full-access
build run already runs unsandboxed as the operator, so the location pin
protects nothing there: it keeps the config pairs only, and git finds the
worktree from its own `.git` file. Sandboxed build runs, Pair authors and
read-only runs keep the whole pin.

The real daemon (FullAccessWorld): `app` is full access, `lib` is not.

Failure modes written down before the code:
5. a full-access build run still exports GIT_DIR, GIT_COMMON_DIR or
   GIT_WORK_TREE (Claude: options.env; Codex: the app-server env or
   shell_environment_policy.set);
6. a full-access run loses the config pairs: the hooks path, fsmonitor, or
   `credential.helper=` last (Rule of Two's `git:credential_helper`);
7. without the location pin, git in the worktree no longer resolves the
   task branch or the real common dir (commits fail or land elsewhere);
8. a sandboxed build run (`lib`), a Pair author or a read-only run loses
   its pin;
9. the full-access path skips the pin_problem / nested_repo_problem
   refusals that applied before.
"""

import os
import subprocess
from pathlib import Path

from switchboard.core import worktrees
from switchboard.security import rule_of_two
from tests.e2e.fa_harness import FullAccessWorld, effective_env
from tests.e2e.m4_harness import (
    Clock,
    codex_received,
    codex_script,
    git,
)

ARTIFACT = "full_access_git_pin"
LOCATION = ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE")
IDENTITY = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def location(env: dict[str, str]) -> list[str]:
    return [k for k in LOCATION if k in env]


def pairs(env: dict[str, str]) -> list[list[str]]:
    return [list(p) for p in rule_of_two._git_pairs(env)]


def shared_state(repo: Path) -> dict:
    """What a leaked pin would change in `repo`'s .git (read unpinned)."""
    gd = repo / ".git"
    return {
        "config": worktrees.canonical_sha256((gd / "config").read_bytes()),
        "refs": git("for-each-ref", "--format=%(refname) %(objectname)", cwd=repo),
        "worktrees": sorted(p.name for p in (gd / "worktrees").iterdir()),
    }


def run_git(env: dict[str, str], cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=cwd, env=env, capture_output=True, text=True
    )
    assert proc.returncode == 0, (args, proc.stderr)
    return proc.stdout.strip()


def refusals(git_dir: Path, wt: Path) -> tuple[str, str]:
    """build_git_env's refusal with and without full access."""
    got = []
    for fa in (True, False):
        try:
            worktrees.build_git_env(git_dir, wt, full_access=fa)
        except worktrees.WorktreeError as exc:
            got.append(str(exc))
        else:
            got.append("not refused")
    return got[0], got[1]


def failure_detail(w: FullAccessWorld, run_id: str) -> str:
    q = w.wait(
        lambda: (
            (q := w.call(w.core.pending_question_for, run_id))
            and q.kind == "failure"
            and q
        ),
        f"run {run_id}'s failure question",
    )
    return str(q.body.get("detail") or q.body)


def test_full_access_git_pin(tmp_path, monkeypatch) -> None:
    w = FullAccessWorld(tmp_path, monkeypatch)
    log = codex_script(w, {"turns": []})
    w.start()
    try:
        expected = [[k, v] for k, v in worktrees.BUILD_GIT_CONFIG]
        assert expected[-1] == ["credential.helper", ""]

        # 1. app's Claude builder: the config pairs, no location variable
        # (031 Task 14: its manual run; a delivery's build step before)
        b = w.start_on("Queue 409 (full access git pin)", "app")
        options = w.claude_client(b["id"]).options
        assert w.manager._spec(w.run_row(b["id"])).full_access is True
        env = dict(options.env or {})
        assert location(env) == [], location(env)
        assert "GIT_CONFIG_COUNT" in env
        assert pairs(env) == expected, pairs(env)
        assert rule_of_two._git_widenings(env, "build") == []
        w.record(
            "1 app's Claude builder: the config pin, no location variable",
            location=location(env),
            pairs=pairs(env),
            widenings=rule_of_two._git_widenings(env, "build"),
        )

        # 2. with its effective env, git elsewhere stays there; git in the
        # worktree still finds the task's branch and the repo's real .git
        eff = {**effective_env(options), **IDENTITY}
        before = shared_state(w.repo_path)
        fresh = tmp_path / "fresh"
        fresh.mkdir()
        run_git(eff, fresh, "init", "-q")
        run_git(eff, fresh, "config", "user.name", "x")
        run_git(eff, fresh, "commit", "-q", "--allow-empty", "-m", "init")
        assert run_git(eff, fresh, "rev-list", "--count", "HEAD") == "1"
        after = shared_state(w.repo_path)
        assert after == before, (before, after)
        row = w.run_row(b["id"])
        wt = Path(row.worktree)
        branch = run_git(eff, wt, "rev-parse", "--abbrev-ref", "HEAD")
        common = run_git(eff, wt, "rev-parse", "--path-format=absolute",
                         "--git-common-dir")  # fmt: skip
        assert branch == row.branch, (branch, row.branch)
        assert Path(common).resolve() == (w.repo_path / ".git").resolve()
        w.record(
            "2 git init/config/commit elsewhere leaves app's .git alone; git in"
            " the worktree resolves the run's branch and the real common dir",
            shared_unchanged=after == before,
            fresh_commits=run_git(eff, fresh, "rev-list", "--count", "HEAD"),
            branch_is_runs=branch == row.branch,
            common_dir_is_repos=Path(common).resolve()
            == (w.repo_path / ".git").resolve(),
        )

        # 3. app's Codex builder: neither the app-server env nor the
        # thread's shell_environment_policy.set names a location
        cx = w.start_on("Codex builder on app", "app", runtime="codex")
        w.wait(lambda: codex_received(log, "turn/start"), "the Codex turn")
        assert w.manager._spec(w.run_row(cx["id"])).full_access is True
        cenv = w.codex_env(cx["id"])
        thread = codex_received(log, "thread/start")[-1]
        policy = thread["config"]["shell_environment_policy"]["set"]
        for got in (cenv, policy):
            assert location(got) == [], location(got)
            assert "GIT_CONFIG_COUNT" in got
            assert pairs(got) == expected, pairs(got)
        w.record(
            "3 app's Codex builder: the app-server env and the shell policy"
            " carry the config pin, no location variable",
            server_env=location(cenv),
            policy_set=location(policy),
            policy_pairs=pairs(policy),
        )

        # 4. positive control: lib's builder (full_access: false), a Pair
        # author on app and app's Planner keep the whole pin
        lb = w.start_on("Builder on lib", "lib")
        assert w.manager._spec(w.run_row(lb["id"])).full_access is False
        lenv = w.claude_client(lb["id"]).options.env
        lwt = Path(w.run_row(lb["id"]).worktree)
        lgit = w.lib_path.absolute() / ".git"
        assert lenv["GIT_DIR"] == str(lgit / "worktrees" / lwt.name)
        assert lenv["GIT_COMMON_DIR"] == str(lgit)
        assert lenv["GIT_WORK_TREE"] == str(lwt.absolute())
        assert pairs(lenv) == expected
        author = w.start_pair_author("Pair author on app")
        assert w.manager._spec(w.run_row(author["id"])).full_access is False
        aenv = w.claude_client(author["id"]).options.env
        awt = Path(w.run_row(author["id"]).worktree)
        agit = w.repo_path.absolute() / ".git"
        assert aenv["GIT_DIR"] == str(agit / "worktrees" / awt.name)
        assert aenv["GIT_COMMON_DIR"] == str(agit)
        assert aenv["GIT_WORK_TREE"] == str(awt.absolute())
        w.call(w.manager.stop, author["id"])  # its account back
        planner = w.start_on("Planner on app", "app", mode="plan")
        p_opts = w.claude_client(planner["id"]).options
        penv = p_opts.env
        pwt = Path(p_opts.cwd).absolute()
        assert penv["GIT_DIR"] == str(agit / "worktrees" / pwt.name)
        assert penv["GIT_COMMON_DIR"] == str(agit)
        assert penv["GIT_CONFIG_GLOBAL"] == os.devnull
        w.record(
            "4 lib's builder, a Pair author and app's Planner keep the whole pin",
            lib=location(lenv),
            pair_author=location(aenv),
            planner=location(penv),
        )

        # 5. the refusals still hold on a full-access build run: a repo
        # that enables extensions.worktreeConfig (the guard only warns on a
        # full-access repo; the pin cannot hold, so the start is refused)
        gd = w.repo_path / ".git"
        git("config", "extensions.worktreeConfig", "true", cwd=w.repo_path)
        try:
            pr = w.start_on("Builder on app (worktreeConfig)", "app")
            detail = failure_detail(w, pr["id"])
            same_pin = refusals(gd, Path(w.run_row(pr["id"]).worktree))
        finally:
            git("config", "--unset", "extensions.worktreeConfig", cwd=w.repo_path)
        assert "refused to start a build run" in detail, detail
        assert "config enables extensions.worktreeConfig" in detail, detail
        started = [
            c
            for c in w.claude_clients
            if Path(c.options.cwd) == Path(w.run_row(pr["id"]).worktree)
        ]
        assert started == []
        # ... and a nested repository staged in the builder's worktree: the
        # same refusal with or without full access
        (wt / "sub").mkdir()
        git("init", "-q", cwd=wt / "sub")
        git("commit", "-q", "--allow-empty", "-m", "x", cwd=wt / "sub", clock=Clock())
        git("add", "sub", cwd=wt)
        same_nested = refusals(gd, wt)
        assert "extensions.worktreeConfig" in same_pin[0], same_pin
        assert "nested git repository at sub" in same_nested[0], same_nested
        for text, again in (same_pin, same_nested):
            assert text == again, (text, again)
        w.record(
            "5 the refusals hold with full access: worktreeConfig refuses the"
            " start (pin_problem, no CLI); a nested repository refuses the same",
            refused="refused to start a build run" in detail,
            pin_problem="config enables extensions.worktreeConfig" in detail,
            same_pin_refusal=same_pin[0] == same_pin[1],
            same_nested_refusal=same_nested[0] == same_nested[1],
        )
    finally:
        w.stop()
    w.write_artifact(ARTIFACT)
