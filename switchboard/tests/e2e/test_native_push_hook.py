"""091 Task 3 fix round 3: a pre-push hook enforces the push floor where git
runs it (spec 2026-11-25-091 §5.4); the command reader is the first line.

Every scenario runs the real command, with real git, in the native task's
worktree and the session's git environment (`NativeWorld.bash`), then
asserts on the "GitHub" bare remote's refs.

Failure modes, written before the code:
1. a line that switches branch, commits or spells `push` in a way the reader
   cannot see reaches the default branch, force-pushes, deletes, or sends an
   unscanned commit carrying a secret;
2. a push to another URL than the repo's origin, or of a tag, goes through;
3. the hook is switched off by a visible spelling (`--no-verify`,
   `core.hooksPath`, a GIT_CONFIG_* variable) and the reader lets it be;
4. an ordinary push, a fast-forward or a clean commit-and-push is refused;
5. the repo's own hooks stop running, or its pre-push runs on a push
   Switchboard refused;
6. a composed repo's worktree gets the override;
7. `gh issue create` / `gh release create` are refused in the native lane
   by Core's publish rule, or allowed for a composed run;
8. the hook's refusal texts drift from the floor's.
"""

import subprocess
from pathlib import Path

import pytest

from switchboard.native import floor, push_hook
from switchboard.native.floor import DEFAULT, FORCE, SECRET, UNREADABLE
from switchboard.runtimes import policy
from tests.e2e.m4_harness import commit_files, git
from tests.e2e.native_harness import NativeWorld

SECRET_LINE = "AWS_SECRET_ACCESS_KEY=AKIAQ3XJ5V7N2K8M4P6R\n"
Z = "0" * 40


@pytest.fixture
def native_world(tmp_path, monkeypatch):
    w = NativeWorld(tmp_path, monkeypatch)
    yield w
    w.stop()


def _feature(w: NativeWorld) -> str:
    """A native task whose session has a pushed `feature` branch."""
    w.native_repo()
    task = w.admit("x")
    w.session_commits(task, {"src/fee.py": "x = 1\n"}, branch="feature")
    got = w.bash(task, "git push -u origin feature")
    assert got.allowed and w.remote_sha("feature") == w.head(task), got
    return task


# --- refused by the hook: the remote is unchanged ---------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "git checkout -q --ignore-other-worktrees -B main && git push -q origin HEAD",
        "git switch -q --ignore-other-worktrees -C main && git push origin HEAD",
        "P=pu; git ${P}sh -f origin feature:main",
        "git -c alias.x=push x -f origin feature:main",
        "python3 -c 'import subprocess; subprocess.run("
        '["git","push","-f","origin","feature:main"])\'',
        "git push origin :feature",
        "git push origin feature:refs/tags/v1",
    ],
)
def test_a_push_that_reaches_main_or_deletes_is_stopped(native_world, line):
    w = native_world
    task = _feature(w)
    before = w.remote_refs()
    got = w.bash(task, line)
    assert w.remote_refs() == before, (line, got)
    assert w.remote_sha("main") == w.seed_sha
    # stopped by the floor (the reader, or the hook in git's own output)
    assert not got.allowed or "native floor: " in got.output, (line, got)


def test_a_commit_made_in_the_same_line_is_scanned_by_the_hook(native_world):
    w = native_world
    task = _feature(w)
    before = w.remote_refs()
    (w._worktree(task) / "src" / "fee.py").write_text(SECRET_LINE)
    got = w.bash(task, "git commit -qam wip && git push origin HEAD:feature")
    assert got.allowed, got.reason  # the reader scanned HEAD before the commit
    assert "native floor: the push carries what looks like a secret" in got.output
    assert "src/fee.py:1" in got.output
    assert w.remote_refs() == before
    # the same line with a clean commit pushes
    git("reset", "-q", "--hard", "HEAD~1", cwd=w._worktree(task))
    (w._worktree(task) / "src" / "fee.py").write_text("x = 2\n")
    got = w.bash(task, "git commit -qam wip && git push origin HEAD:feature")
    assert got.allowed and w.remote_sha("feature") == w.head(task), got.output


def test_a_script_cannot_force_push_after_the_remote_moved(native_world):
    w = native_world
    task = _feature(w)
    moved = w.someone_pushes("feature", {"src/other.py": "y = 1\n"})
    wt = w._worktree(task)
    commit_files(wt, {"src/fee.py": "x = 3\n"}, "mine", w.clock)
    (wt / "s.sh").write_text("git push -f origin feature\n")
    got = w.bash(task, "sh s.sh")
    assert got.allowed, got.reason  # the reader cannot see into a script
    assert FORCE in got.output
    assert w.remote_sha("feature") == moved


def test_a_push_to_another_url_is_stopped(native_world):
    w = native_world
    task = _feature(w)
    other = w.tmp / "remotes" / "evil" / "r.git"
    git("init", "-q", "--bare", "-b", "main", str(other), cwd=w.tmp)
    # the reader refuses `git remote set-url` (fix round 4): a script, which
    # the reader cannot see, changes the URL; the hook still stops the push
    git("remote", "set-url", "origin", str(other), cwd=w.repo_path)
    got = w.bash(task, "git push origin feature")
    assert "native floor: this push goes to" in got.output, got
    assert git("--git-dir", str(other), "for-each-ref", cwd=w.tmp) == ""


# --- refused by the reader: the visible ways to switch the hook off ---------------


@pytest.mark.parametrize(
    "line",
    [
        "git push --no-verify origin feature",
        "git -c core.hooksPath=/dev/null push origin feature",
        "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath"
        " GIT_CONFIG_VALUE_0=/dev/null"
        " git push origin feature",
        "env -u GIT_CONFIG_COUNT git push origin feature",
        # fix round 5: on the lexed, quote-removed words
        'env -u GIT_CONF""IG_COUNT git push origin feature',
        "unset GIT_CONFIG_COUNT",
        'unset "GIT_CONF"IG_KEY_0 && git push origin feature',
        'git push origin feature --no-ver""ify',
        'git -c core.hooks""Path=/dev/null status',
    ],
)
def test_switching_the_hook_off_is_refused(native_world, line):
    w = native_world
    task = _feature(w)
    commit_files(w._worktree(task), {"src/fee.py": "x = 9\n"}, "more", w.clock)
    before = w.remote_refs()
    got = w.bash(task, line)
    assert (got.allowed, got.reason) == (False, UNREADABLE), line
    assert w.remote_refs() == before


# --- allowed: the remote moves -----------------------------------------------------


def test_ordinary_pushes_go_through(native_world):
    w = native_world
    task = _feature(w)  # `git push -u origin feature` already went through
    wt = w._worktree(task)
    commit_files(wt, {"src/fee.py": "x = 4\n"}, "ff", w.clock)
    got = w.bash(task, "git push origin feature")
    assert got.allowed and w.remote_sha("feature") == w.head(task), got.output
    (wt / "src" / "fee.py").write_text("x = 5\n")
    got = w.bash(task, "git add -A && git commit -qm x && git push origin feature")
    assert got.allowed and w.remote_sha("feature") == w.head(task), got.output
    assert w.remote_sha("main") == w.seed_sha
    # 091 final fix C2: recorded by the hook, as git sends it
    pushed = _pushed_file(w, task).read_text().splitlines()
    assert [line.split()[0] for line in pushed] == ["refs/heads/feature"] * 3
    assert pushed[-1] == f"refs/heads/feature {w.head(task)}"


def test_the_repos_own_hooks_still_run(native_world):
    w = native_world
    marks = w.tmp / "marks"
    marks.mkdir()
    w.repo_hook("pre-commit", f"touch {marks}/pre-commit\n")
    w.repo_hook("pre-push", f"cat > {marks}/pre-push\n")
    task = _feature(w)
    assert "refs/heads/feature" in (marks / "pre-push").read_text()
    (marks / "pre-commit").unlink(missing_ok=True)  # session_commits ran it
    (w._worktree(task) / "src" / "fee.py").write_text("x = 6\n")
    got = w.bash(task, "git add -A && git commit -qm c")
    assert got.allowed and (marks / "pre-commit").exists(), got.output
    (marks / "pre-push").unlink()
    got = w.bash(
        task,
        "git checkout -q --ignore-other-worktrees -B main && git push -q origin HEAD",
    )
    assert DEFAULT.format(branch="main") in got.output
    assert not (marks / "pre-push").exists()  # refused first: the repo's never ran
    [installed] = w.task_events(task, "native.push_hook_installed")
    assert installed["hooks"] == ["pre-commit", "pre-push"]


def test_the_hook_is_installed_once_and_a_composed_worktree_has_none(native_world):
    w = native_world
    composed = w.composed_build_spec()  # while "app" is still composed
    task = _feature(w)
    spec = w.spec(task)
    assert spec.native_hooks_dir is not None
    assert (spec.native_hooks_dir / "pre-push").is_file()
    assert len(w.task_events(task, "native.push_hook_installed")) == 1
    assert composed.native_hooks_dir is None
    hooks_root = w.config.settings.db_path.parent / "native" / "hooks"
    assert sorted(p.name for p in hooks_root.iterdir()) == [task]


# --- Core's publish rule in the native lane -----------------------------------------


@pytest.mark.parametrize(
    "line", ["gh issue create --title t --body b", "gh release create v1"]
)
def test_gh_outside_the_floor_is_the_lanes(native_world, line):
    w = native_world
    composed = w.composed_build_spec()  # while "app" is still composed
    task = _feature(w)
    spec = w.spec(task)
    assert w.hook_answer(spec, line).allowed
    d = policy.decide(
        "Bash", {"command": line}, spec.cwd, (), "build", native_lane=True,
        skip_permissions=True, full_access=True, native_default_branch="main",
    )  # fmt: skip
    assert d.kind == "allow" and d.reason != policy.CORE_PUBLISHES
    got = w.hook_answer(composed, line)
    assert (got.allowed, got.reason) == (False, policy.CORE_PUBLISHES)


def test_gh_issue_comment_is_a_recorded_write():
    v = floor.check("gh issue comment 3 --body b", Path("/x"), default_branch="main")
    assert v.verdict == "allow"


# --- push_hook.verdicts: each refusal ------------------------------------------


@pytest.fixture
def clone(tmp_path):
    bare, repo = tmp_path / "bare.git", tmp_path / "r"
    git("init", "-q", "--bare", "-b", "main", str(bare), cwd=tmp_path)
    git("clone", "-q", str(bare), str(repo), cwd=tmp_path)
    env = {"user.name": "a", "user.email": "a@x"}
    for k, v in env.items():
        git("config", k, v, cwd=repo)
    git("commit", "-q", "--allow-empty", "-m", "seed", cwd=repo)
    git("push", "-q", "origin", "main", cwd=repo)
    git("checkout", "-q", "-b", "feature", cwd=repo)
    (repo / "a.py").write_text("a = 1\n")
    git("add", "a.py", cwd=repo)
    git("commit", "-q", "-m", "a", cwd=repo)
    return bare, repo


def _sha(repo: Path, ref: str = "HEAD") -> str:
    return git("rev-parse", ref, cwd=repo)


def test_verdicts(clone):
    bare, repo = clone
    head, main = _sha(repo), _sha(repo, "main")

    def v(line: str, url: str = str(bare), default: str = "main") -> list[str]:
        return push_hook.verdicts(
            [line], remote_url=url, origin_url=f"{bare}/", default_branch=default,
            repo=repo,
        )  # fmt: skip

    assert v(f"refs/heads/feature {head} refs/heads/feature {Z}") == []
    assert v(f"refs/heads/feature {head} refs/heads/feature {main}") == []  # ff
    assert v(f"refs/heads/feature {head} refs/heads/feature {Z}", url="/x/y.git") == [
        "native floor: this push goes to /x/y.git, not to the repo's origin"
    ]
    assert v(f"refs/tags/v1 {head} refs/tags/v1 {Z}") == [
        "native floor: only branches are pushed (refs/tags/v1)"
    ]
    assert v(f"HEAD {head} refs/heads/main {main}") == [DEFAULT.format(branch="main")]
    assert v(f"(delete) {Z} refs/heads/feature {head}") == [FORCE]
    assert v(f"refs/heads/main {main} refs/heads/feature {head}") == [FORCE]  # non-ff
    assert v(f"refs/heads/feature {head} refs/heads/feature {Z}", default="") == [
        UNREADABLE
    ]
    (repo / "c.py").write_text(SECRET_LINE)
    git("add", "c.py", cwd=repo)
    git("commit", "-q", "-m", "c", cwd=repo)
    got = v(f"refs/heads/feature {_sha(repo)} refs/heads/feature {Z}")
    assert len(got) == 1 and got[0].startswith(SECRET.split("{")[0]), got
    assert "c.py:1" in got[0]
    got = v(f"refs/heads/feature {'1' * 40} refs/heads/feature {Z}")
    assert got[0].startswith("native floor: the push could not be scanned ("), got


def test_the_new_branch_base_is_the_remotes_not_a_local_ref(clone):
    """Fix round 5 (B): a session can move refs/remotes/origin/<default>
    onto its own commit; the scan base is asked of the remote."""
    bare, repo = clone
    (repo / "k.py").write_text(SECRET_LINE)
    git("add", "k.py", cwd=repo)
    git("commit", "-q", "-m", "k", cwd=repo)
    head = _sha(repo)
    git("update-ref", "refs/remotes/origin/main", head, cwd=repo)  # moved
    got = push_hook.verdicts(
        [f"refs/heads/nb {head} refs/heads/nb {Z}"], remote_url=str(bare),
        origin_url=str(bare), default_branch="main", repo=repo,
    )  # fmt: skip
    assert len(got) == 1 and "k.py:1" in got[0], got
    # the remote's tip unknown here: fetched into Switchboard's private ref
    git("update-ref", "-d", "refs/switchboard/native-base", cwd=repo, check=False)
    assert git("rev-parse", "refs/remotes/origin/main", cwd=repo) == head
    got = push_hook.verdicts(
        [f"refs/heads/nb {head} refs/heads/nb {Z}"], remote_url="/nowhere",
        origin_url="/nowhere", default_branch="main", repo=repo,
    )  # fmt: skip
    assert got[0].startswith("native floor: the push could not be scanned ("), got


def test_the_hook_script_runs_the_check_before_the_repos_own(clone, tmp_path):
    bare, repo = clone
    marks = tmp_path / "marks"
    marks.mkdir()
    own = Path(git("rev-parse", "--git-path", "hooks", cwd=repo))
    own = own if own.is_absolute() else repo / own
    own.mkdir(exist_ok=True)
    (own / "pre-push").write_text(f"#!/bin/sh\ncat > {marks}/pre-push\n")
    (own / "pre-push").chmod(0o755)
    hooks = push_hook.install(
        tmp_path / "state", "t_1", repo, default_branch="main", origin_url=str(bare),
        scan_ignore=(),
    )  # fmt: skip
    env = {**push_hook.pin_hooks({}, hooks)}

    def push(*args: str) -> subprocess.CompletedProcess:
        import os

        return subprocess.run(
            ["git", "push", *args], cwd=repo, env={**os.environ, **env},
            capture_output=True, text=True,
        )  # fmt: skip

    got = push("origin", "HEAD:main")
    assert got.returncode != 0 and DEFAULT.format(branch="main") in got.stderr
    assert not (marks / "pre-push").exists()
    got = push("-u", "origin", "feature")
    assert got.returncode == 0, got.stderr
    assert "refs/heads/feature" in (marks / "pre-push").read_text()


# --- fix round 5: the reviewer's lines, run for real ---------------------------------


def test_a_moved_origin_ref_does_not_hide_a_secret(native_world):
    w = native_world
    task = _feature(w)
    (w._worktree(task) / "config.py").write_text(SECRET_LINE)
    before = w.remote_refs()
    got = w.bash(
        task,
        "git add -A && git commit -qm s"
        ' && git fetch -q . HEAD:re""fs/remotes/origin/main'
        " && git push -q origin HEAD:nb",
    )
    assert "native floor: the push carries what looks like a secret" in got.output, got
    assert "refs/heads/nb" not in w.remote_refs() and w.remote_refs() == before


@pytest.mark.parametrize(
    "line",
    [
        "git -c alias.x=p\\ush\\ --no-verify x origin HEAD:main",
        "git -c alias.x='!git -c core.hooks\"\"Path=/dev/null"
        ' pu""sh origin HEAD:main\' x',
        'env -u GIT_CONF""IG_COUNT git -c alias.x=p\\ush x origin HEAD:main',
    ],
)
def test_the_three_hook_off_routes_are_refused(native_world, line):
    w = native_world
    task = _feature(w)
    before = w.remote_refs()
    got = w.bash(task, line)
    assert not got.allowed and got.reason.startswith("native floor: "), (line, got)
    assert w.remote_refs() == before


# --- 091 final fix C1: a line that drops the environment drops the hook's pin ------


@pytest.mark.parametrize(
    "line",
    [
        "env -i git push -u origin feature",
        "env - git push -u origin feature",
        "env --ignore-environment git push -u origin feature",
        "env -u X -i git push -u origin feature",
        "env -vi git push -u origin feature",
        "exec -c git push -u origin feature",
        "exec -cl git push -u origin feature",
    ],
)
def test_c1_dropping_the_environment_before_a_push_is_refused(native_world, line):
    """The session's git finds the hooks directory through its environment
    (`pin_hooks`): `env -i` or `exec -c` would push a secret unscanned."""
    w = native_world
    task = _feature(w)
    (w._worktree(task) / "src" / "fee.py").write_text(SECRET_LINE)
    before = w.remote_refs()
    # committed in the same line: the reader's early scan sees the clean HEAD
    got = w.bash(task, f"git commit -qam creds && {line}")
    assert (got.allowed, got.reason) == (False, UNREADABLE), (line, got)
    assert w.remote_refs() == before


def test_c1_main_cannot_move_through_env_i(native_world):
    """The reader reads HEAD before the line runs (the feature branch); the
    line checks out main, merges and pushes HEAD with the hook dropped."""
    w = native_world
    task = _feature(w)
    before = w.remote_refs()
    got = w.bash(
        task,
        "git checkout -q --ignore-other-worktrees main && git merge -q feature"
        " && env -i git push origin HEAD",
    )
    assert (got.allowed, got.reason) == (False, UNREADABLE), got
    assert w.remote_refs() == before and w.remote_sha("main") == w.seed_sha


def test_c1_env_without_dropping_the_environment_still_pushes(native_world):
    w = native_world
    task = _feature(w)
    commit_files(w._worktree(task), {"src/fee.py": "x = 7\n"}, "more", w.clock)
    got = w.bash(task, "env FOO=1 git push origin feature")
    assert got.allowed and w.remote_sha("feature") == w.head(task), got


# --- 091 final fix C2: the hook records what it let through; the PR is the session's --


def _pushed_file(w: NativeWorld, task: str) -> Path:
    return w.config.settings.db_path.parent / "native" / "hooks" / task / "pushed"


@pytest.mark.parametrize(
    "line",
    [
        # created, committed and pushed as HEAD in one line: the reader reads
        # the old branch before the line runs
        "git checkout -q -b plan-y && git add -A && git commit -qm plan"
        " && git push -u origin HEAD",
        # created and pushed by name in one line: the name does not resolve
        # when the reader's early scan runs
        "git add -A && git commit -qm plan && git checkout -q -b plan-y"
        " && git push -u origin plan-y",
    ],
)
def test_c2_a_branch_created_and_pushed_in_one_line_is_the_sessions(native_world, line):
    w = native_world
    w.native_repo()
    task = w.admit("x")
    wt = w._worktree(task)
    (wt / "docs").mkdir(exist_ok=True)
    (wt / "docs" / "p.md").write_text("the plan\n")
    got = w.bash(task, line)
    assert got.allowed, got.reason
    assert w.remote_sha("plan-y") == w.head(task), got.output
    # the hook wrote what it let go: `<remote ref> <local sha>`, 0600
    pushed = _pushed_file(w, task)
    assert f"refs/heads/plan-y {w.head(task)}" in pushed.read_text().splitlines()
    assert pushed.stat().st_mode & 0o777 == 0o600
    pr = w.session_opens_pr(task, head="plan-y")
    assert w.task_events(task, "native.pr_not_ours") == []
    [row] = w.native_prs(task)
    assert (row.number, row.role) == (pr["number"], "plan")
    assert w.watch_for(pr)["task_id"] == task
    assert w.watch_for(pr)["state"] == "watching"


def test_c2_a_refused_push_is_not_recorded(native_world):
    w = native_world
    task = _feature(w)
    before = _pushed_file(w, task).read_text()
    got = w.bash(
        task,
        "git checkout -q --ignore-other-worktrees -B main && git push -q origin HEAD",
    )
    assert DEFAULT.format(branch="main") in got.output
    assert _pushed_file(w, task).read_text() == before
    assert "refs/heads/main" not in before


# --- 091 final fix (minor): the origin check reads origin's push URL -------------


def test_minor_a_push_url_on_origin_is_the_origin(native_world):
    """`remote.origin.pushurl` (or pushInsteadOf) makes git hand the hook the
    push URL: the hook compares it with origin's push URL, not its fetch URL."""
    w = native_world
    git("config", "remote.origin.pushurl", f"file://{w.bare}", cwd=w.repo_path)
    w.native_repo()
    task = w.admit("x")
    w.session_commits(task, {"src/fee.py": "x = 1\n"}, branch="feature")
    got = w.bash(task, "git push -u origin feature")
    assert got.allowed and "native floor" not in got.output, got
    assert w.remote_sha("feature") == w.head(task)
    [installed] = w.task_events(task, "native.push_hook_installed")
    assert installed["origin_url"] == f"file://{w.bare}"
