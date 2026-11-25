"""091 Task 3: a native session publishes itself under the thin floor; its
PRs are recorded (spec 2026-11-25-091 §5.4, §5.5, §7.2 first paragraph).
One artifact, `native_publish`.

Failure modes, written before the code (AGENTS.md):
1. a force push, a deletion or a push to the default branch gets through
   (a `+` refspec, `:x`, `--force-with-lease`, `-f` after another command,
   `HEAD:main`, a second refspec naming main, a bare `git push` on main);
2. `gh pr merge` or a merge through `gh api` gets through;
3. a publish hidden in a shell string or a variable is allowed because the
   floor cannot read it;
4. an ordinary push, `gh pr create`, `gh pr ready` or `gh pr comment` is
   refused, or a line that does not publish is decided by the floor;
5. a push carrying a secret is allowed (the scan never runs in the lane);
6. a PR the session opened is not recorded, recorded twice, gets the wrong
   role or draft flag, or gets no PR watch;
7. a failure to read the PR from GitHub fails the session's tool call, or
   is lost without a trace;
8. a composed agent, or a build run on a composed repo, can now push.

Fix round 1 (review of Task 3): the floor reads publishes with the Pair
guard's allowlists (runtimes/pair_guard.check_command, native mode). Ways
the first reader was bypassed, each now a row or a scenario:
9. a quote inside a `#` comment hid every later line;
10. a glob refspec, `--prune`, or a destination git matches by its own name
    rules (`x:heads/main`) reached the default branch;
11. push behaviour set by config (`-c remote.*.push|mirror`,
    `-c push.default=upstream`, GIT_CONFIG_* variables, or `git config` in an
    earlier call before a bare `git push`) was not read;
12. the secret scan skipped what it could not resolve, `--tags` and pushes
    from another directory;
13. GraphQL merges and ref writes, `hub` and `gh repo sync` were allowed;
14. a `$(cat <<'EOF' ...)` message was refused whatever its body;
15. every PR URL in a result was recorded (`gh pr view` after the create);
16. a native spec without a default branch fell back to `main`.
"""

from pathlib import Path

import pytest

from switchboard.native import floor, prs
from switchboard.native.floor import DEFAULT, FORCE, MERGE, UNREADABLE
from switchboard.runtimes import policy
from tests.e2e.m4_harness import git
from tests.e2e.native_harness import NativeWorld

CWD = Path("/nonexistent-native-floor-cwd")
SECRET = "AWS_SECRET_ACCESS_KEY=AKIAQ3XJ5V7N2K8M4P6R\n"

ALLOWED = [
    "git push -u origin 1all-1-fee-retry-plan",
    "git push origin a b c 2>&1 | tail -2 && cd ..",
    "rtk proxy git push origin HEAD:1all-1-fee-retry",
    'gh pr create --title "t" --body-file /tmp/b.md --reviewer okudrenko',
    "gh pr ready 12 && gh pr comment 12 --body done",
    # fix round 1
    'gh pr create --title "t" --body "$(cat <<\'EOF\'\nline\nEOF\n)"',
    "gh pr create --title t --body \"$(cat <<'EOF'\n"
    'git push --force origin main\nEOF\n)"',
    "git commit -m \"$(cat <<'EOF'\nmsg\nEOF\n)\" && git push origin x",
    "rtk proxy git push origin x 2>&1 | tail -n 2",
    "gh pr review 12 --request-changes --body later",
    "gh api -X POST repos/octo/app/pulls/3/comments/9/replies -f body=done",
    # end fix round 1
]
DENIED = [
    ("git push --force origin x", FORCE),
    ("git push origin +x", FORCE),
    ("git push origin :x", FORCE),
    ("git push origin x --force-with-lease", FORCE),
    ("git status && git push -f origin x", FORCE),
    ("git push origin HEAD:main", DEFAULT.format(branch="main")),
    ("git push origin x main", DEFAULT.format(branch="main")),
    ("gh pr merge 12 --squash", MERGE),
    ("gh api -X PUT repos/o/r/pulls/12/merge", MERGE),
    ('sh -c "git push origin x"', UNREADABLE),
    ("git push origin $B", UNREADABLE),
    # fix round 1: each a bypass the review confirmed with real git
    ("git push origin x #'\ngit push -f origin main #'", FORCE),
    ("git push origin x # don't\ngh pr merge 1 # it's", MERGE),
    ("git push origin 'refs/heads/*'", FORCE),
    ("git push origin 'refs/heads/*:refs/heads/*'", FORCE),
    ("git push --prune origin 'refs/heads/*:refs/heads/*'", FORCE),
    ("git push origin x:heads/main", FORCE),
    ("git push origin x:refs/heads/main", DEFAULT.format(branch="main")),
    ("git push origin refs/heads/x:main", DEFAULT.format(branch="main")),
    ("git push --mirror origin", FORCE),
    ("git -c remote.origin.mirror=true push origin", FORCE),
    ("git -c remote.origin.push=+HEAD:refs/heads/main push origin", FORCE),
    ("git -c push.default=upstream push", FORCE),
    (
        "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=remote.origin.mirror"
        " GIT_CONFIG_VALUE_0=true git push origin",
        FORCE,
    ),
    ("git -C ../other push origin x", FORCE),
    ("git push --tags origin", FORCE),
    ("git push --follow-tags origin x", FORCE),
    (
        "gh api graphql -f query='mutation { mergePullRequest(input:"
        '{pullRequestId:"x"}) { clientMutationId } }\'',
        MERGE,
    ),
    (
        'gh api graphql -f query=\'mutation { updateRef(input:{refId:"x",'
        ' oid:"y", force:true}) { clientMutationId } }\'',
        MERGE,
    ),
    ("gh api -X POST repos/o/r/merges -f base=main -f head=x", MERGE),
    ("gh api repos/o/r/git/refs/heads/main -X PATCH -f sha=abc", FORCE),
    ("hub push origin x:main", FORCE),
    ("hub merge https://github.com/o/r/pull/1", FORCE),
    ("gh repo sync o/r --force", FORCE),
    ("gh repo sync", FORCE),
    ("git -c alias.p=push p origin x:main", FORCE),
    ("bash -c 'git push -f origin x'", FORCE),
    # end fix round 1
]
# fix round 1 (ruling 5): DEFAULT and MERGE are exact; every other refusal
# is the guard's own reason, "native floor: " first (FORCE/UNREADABLE above
# stand for "refused, the reason says why")
EXACT = (DEFAULT.format(branch="main"), MERGE)


@pytest.fixture
def native_world(tmp_path, monkeypatch):
    w = NativeWorld(tmp_path, monkeypatch)
    yield w
    w.stop()


@pytest.fixture
def tmp_repo_on_main(tmp_path):
    repo = tmp_path / "on-main"
    repo.mkdir()
    git("init", "-q", "-b", "main", cwd=repo)
    git("-c", "user.name=a", "-c", "user.email=a@x", "commit", "-q",
        "--allow-empty", "-m", "seed", cwd=repo)  # fmt: skip
    return repo


# --- the floor, a pure function of the line --------------------------------------


@pytest.mark.parametrize("line", ALLOWED)
def test_floor_allows(line):
    v = floor.check(line, CWD, default_branch="main")
    assert (v.verdict, v.reason) == ("allow", "")


@pytest.mark.parametrize("line, reason", DENIED)
def test_floor_denies(line, reason):
    v = floor.check(line, CWD, default_branch="main")
    assert v.verdict == "deny", line
    if reason in EXACT:
        assert v.reason == reason, line
    else:
        assert v.reason.startswith("native floor: "), v.reason
        assert v.reason not in EXACT, (line, v.reason)


def test_bare_push_on_the_default_branch_is_denied(tmp_repo_on_main):
    repo = tmp_repo_on_main
    for line in ("git push", "git push origin", "git push -u origin HEAD"):
        v = floor.check(line, repo, default_branch="main")
        assert (v.verdict, v.reason) == ("deny", DEFAULT.format(branch="main")), line
    # the repo's own default branch, not "main": the same lines are allowed
    assert floor.check("git push", repo, default_branch="trunk").verdict == "allow"
    git("checkout", "-q", "-b", "x-plan", cwd=repo)
    assert floor.check("git push", repo, default_branch="main").verdict == "allow"
    v = floor.check("git push origin HEAD:trunk", repo, default_branch="trunk")
    assert v.reason == DEFAULT.format(branch="trunk")
    # fix round 1: HEAD alone on a branch that is not the default
    assert floor.check(
        "git push -u origin HEAD", repo, default_branch="main"
    ).verdict == ("allow")


def test_a_bare_push_with_push_config_is_refused(tmp_repo_on_main):
    """Fix round 1 (ruling 2): a push without a refspec is allowed only with
    no remote.*.push / remote.*.mirror config and push.default unset, simple
    or current."""
    repo = tmp_repo_on_main
    git("checkout", "-q", "-b", "x-plan", cwd=repo)
    git("config", "push.default", "current", cwd=repo)
    assert floor.check("git push", repo, default_branch="main").verdict == "allow"
    for key, value in [
        ("remote.origin.push", "+HEAD:refs/heads/main"),
        ("remote.origin.mirror", "true"),
        ("push.default", "upstream"),
    ]:
        git("config", key, value, cwd=repo)
        for line in ("git push", "git push origin", "git push -u origin"):
            v = floor.check(line, repo, default_branch="main")
            assert v.verdict == "deny" and "git push origin <branch>" in v.reason, (
                key, line, v.reason,
            )  # fmt: skip
        # a named branch is not shaped by that config: still allowed
        v = floor.check("git push origin x-plan", repo, default_branch="main")
        assert v.verdict == "allow", (key, v.reason)
        git("config", "--unset-all", key, cwd=repo)


def test_an_unknown_default_branch_refuses_every_publish():
    """Fix round 1 (finding 11): no fallback to main."""
    v = floor.check("git push origin x", CWD, default_branch="")
    assert (v.verdict, v.reason) == ("deny", UNREADABLE)
    v = floor.check("gh pr create --title t --body b", CWD, default_branch="")
    assert (v.verdict, v.reason) == ("deny", UNREADABLE)
    assert floor.check("git status", CWD, default_branch="").verdict == "not_publish"
    d = policy.decide(
        "Bash", {"command": "git push origin x"}, CWD, (), "build",
        native_lane=True, skip_permissions=True, full_access=True,
    )  # fmt: skip
    assert (d.kind, d.reason) == ("deny", UNREADABLE)


def test_the_floor_returns_what_each_push_sends(tmp_repo_on_main):
    """Fix round 1 (ruling 6): the scan's sources are the guard's."""
    repo = tmp_repo_on_main
    git("checkout", "-q", "-b", "x-plan", cwd=repo)
    v = floor.check(
        "git push origin a b:c HEAD:d && git push -u origin HEAD", repo,
        default_branch="main",
    )  # fmt: skip
    assert v.verdict == "allow"
    assert [(p.sources, p.branches) for p in v.pushes] == [
        (("a", "b", "HEAD"), ("a", "c", "d")),
        (("HEAD",), ("x-plan",)),
    ]
    assert floor.check("git push", repo, default_branch="main").pushes[0].branches == (
        "x-plan",
    )


def test_not_a_publish():
    assert floor.check("git status", CWD, default_branch="main").verdict == (
        "not_publish"
    )
    for line in ("ls -la && cat README.md", "gh pr view 12", "git log | head"):
        assert floor.check(line, CWD, default_branch="main").verdict == "not_publish"


# fix round 2: the floor constrains publishes only
NOT_PUBLISH = [
    "cd $DIR && git status",
    "git lfs pull",
    "gh issue create --title t --body b",
    "gh pr view 12",
    "gh pr checks 12",
    "gh run view 1",
    "git config branch.x.remote origin",  # fix 4b: guard-ignored
    "git log --oneline | head -n 3",
    "gh api repos/o/r/pulls/1",
    "X=$(git rev-parse HEAD) && echo $X",
]
STILL_DENIED = [
    "cd $DIR && git push origin x",
    "B=main; git push origin HEAD:$B",
    "gh api graphql -f query='mutation { mergePullRequest(input:"
    '{pullRequestId:"x"}) { clientMutationId } }\'',
    'sh -c "gh pr merge 1"',
    "python3 -c \"import os; os.system('git push -f origin main')\"",
    "git lfs pull && git push -f origin x",
    "gh issue create --title t --body b && gh pr merge 1",
]
BODY_FILE = (
    "Write the text to a file with the Write tool and pass it with --body-file"
    " (for a commit: git commit -F)."
)


@pytest.mark.parametrize("line", NOT_PUBLISH)
def test_a_line_that_does_not_publish_is_not_the_floors(line):
    v = floor.check(line, CWD, default_branch="main")
    assert (v.verdict, v.reason) == ("not_publish", ""), v.reason


@pytest.mark.parametrize("line", STILL_DENIED)
def test_a_hidden_or_mixed_publish_is_still_refused(line):
    v = floor.check(line, CWD, default_branch="main")
    assert v.verdict == "deny" and v.reason.startswith("native floor: "), v


@pytest.mark.parametrize(
    "line",
    [
        "gh pr create --title t --body \"$(cat <<'EOF'\nfixes `foo`\nEOF\n)\"",
        "gh pr create --title t --body \"$(cat <<'EOF'\ncost $5\nEOF\n)\"",
        "cat > /tmp/b.md <<'EOF'\ngit push --force origin main\nEOF\n"
        "gh pr create --title t --body-file /tmp/b.md",
    ],
)
def test_a_refused_heredoc_says_use_a_body_file(line):
    v = floor.check(line, CWD, default_branch="main")
    assert v.verdict == "deny" and v.reason.startswith("native floor: "), v
    assert v.reason.endswith(BODY_FILE), v.reason


def test_role_of():
    docs = ("docs/superpowers/plans", "docs/")
    assert prs.role_of(["docs/superpowers/plans/p.md"], docs) == "plan"
    assert prs.role_of(["docs/a.txt", "NOTES.md"], docs) == "plan"
    assert prs.role_of(["docs/a.md", "src/fee.py"], docs) == "implementation"
    assert prs.role_of(["docsx/a.txt"], docs) == "implementation"


# --- the session, through the real hook --------------------------------------------


def test_session_pushes_and_opens_a_pr(native_world):
    w = native_world
    w.native_repo()
    task = w.admit("x")
    w.session_commits(task, {"docs/superpowers/plans/p.md": "plan"}, branch="x-plan")
    push = w.bash(task, "git push -u origin x-plan")
    assert push.allowed, push.reason
    assert w.remote_sha("x-plan") == w.head(task)
    pr = w.session_opens_pr(task, head="x-plan")  # fake gh prints the URL
    row = w.native_prs(task)[0]
    assert (row.number, row.role, row.draft) == (pr["number"], "plan", False)
    assert row.url == pr["url"] and row.slug == "octo/app"
    assert w.watch_for(pr)["task_id"] == task
    assert w.watch_for(pr)["origin"] == "delivery"
    wrote = w.task_events(task, "native.wrote")  # the push and the create
    assert [e["command"] for e in wrote] == ["git push -u origin x-plan", pr["command"]]
    # 091 final fix C2: the pre-push hook records what it let go (PR
    # recording reads it); the reader's `native.pushed` is gone
    hooks = w.config.settings.db_path.parent / "native" / "hooks" / task
    assert (hooks / "pushed").read_text().splitlines() == [
        f"refs/heads/x-plan {w.head(task)}"
    ]
    assert w.task_events(task, "native.pushed") == []
    [recorded] = w.task_events(task, "native.pr_recorded")
    assert (recorded["number"], recorded["role"]) == (pr["number"], "plan")
    # recorded once per PR: a second record of the same URL writes nothing
    assert w.record_again(task, pr["url"]) is None
    assert len(w.native_prs(task)) == 1
    assert len(w.task_events(task, "native.pr_recorded")) == 1
    w.artifact("native_publish")


def test_a_code_pr_is_an_implementation_pr(native_world):
    w = native_world
    w.native_repo()
    task = w.admit("x")
    w.session_commits(
        task, {"docs/superpowers/plans/p.md": "plan", "src/fee.py": "x = 1\n"},
        branch="x-build",
    )  # fmt: skip
    assert w.bash(task, "git push -u origin x-build").allowed
    pr = w.session_opens_pr(task, head="x-build", draft=True)
    [row] = w.native_prs(task)
    assert (row.number, row.role, row.draft) == (pr["number"], "implementation", True)


def test_a_pr_that_cannot_be_read_is_noted_and_the_call_stands(native_world):
    w = native_world
    w.native_repo()
    task = w.admit("x")
    w.session_commits(task, {"src/fee.py": "x = 1\n"}, branch="x-build")
    assert w.bash(task, "git push -u origin x-build").allowed
    w.set_gh(fail={"endpoint": "files", "mode": "error"})
    pr = w.session_opens_pr(task, head="x-build")
    assert pr["allowed"] and pr["url"] in pr["output"]  # the call itself stands
    assert w.native_prs(task) == []
    [failed] = w.task_events(task, "native.pr_record_failed")
    assert failed["url"] == pr["url"] and failed["reason"]


def test_push_with_a_planted_secret_is_refused(native_world):
    w = native_world
    w.native_repo()
    task = w.admit("x")
    w.session_commits(task, {"config.py": SECRET}, branch="x-build")
    got = w.bash(task, "git push -u origin x-build")
    assert not got.allowed
    assert got.reason.startswith("native floor: the push carries"), got.reason
    assert "config.py:1" in got.reason
    assert w.remote_sha("x-build") is None
    assert w.task_events(task, "native.wrote") == []


def test_force_push_is_refused_in_the_session(native_world):
    w = native_world
    w.native_repo()
    task = w.admit("x")
    w.session_commits(task, {"src/fee.py": "x = 1\n"}, branch="x-build")
    for line, reason in [
        ("git push --force -u origin x-build", FORCE),
        ("git push origin x-build:main", DEFAULT.format(branch="main")),
        ("gh pr merge 1 --squash", MERGE),
    ]:
        got = w.bash(task, line)  # the hook's deny reaches the session
        assert not got.allowed, line
        if reason == FORCE:  # fix round 1: the guard's own reason
            assert got.reason == "native floor: git push: force push is denied"
        else:
            assert got.reason == reason, line
    assert w.remote_sha("x-build") is None  # nothing pushed
    assert w.remote_sha("main") == w.seed_sha
    assert w.task_events(task, "native.wrote") == []


def test_composed_agent_still_cannot_push(native_world):
    w = native_world
    line = {"command": "git push origin x"}
    # a composed agent, even with the native switch on, is denied first
    d = policy.decide(
        "Bash", line, w.tmp, (), "build", compose_child=True, native_lane=True
    )
    assert (d.kind, d.reason) == ("deny", policy.AGENTS_NEVER_PUBLISH)
    # a build run of a repo left composed: Core publishes, as today
    spec = w.composed_build_spec()
    assert spec.native_lane is False
    got = w.hook_answer(spec, "git push origin x")
    assert (got.allowed, got.reason) == (False, policy.CORE_PUBLISHES)


# --- fix round 1: session scenarios --------------------------------------------------


def test_push_config_set_in_one_call_does_not_shape_a_later_bare_push(native_world):
    w = native_world
    w.native_repo()
    task = w.admit("x")
    w.session_commits(task, {"src/fee.py": "x = 1\n"}, branch="x-build")
    # fix round 4: the config write itself is refused (shared repo config)
    got = w.bash(task, "git config remote.origin.push +HEAD:refs/heads/main")
    assert (got.allowed, got.reason) == (False, floor.CONFIG)
    pushes = git(
        "config", "--get-regexp", r"^remote\..*\.push$", cwd=w.repo_path, check=False
    )
    assert pushes == ""
    w.bash(task, "git push")  # no upstream: git refuses on its own
    assert w.remote_sha("main") == w.seed_sha  # main untouched
    # naming the branch is the way through
    assert w.bash(task, "git push -u origin x-build").allowed
    assert w.remote_sha("x-build") == w.head(task)
    assert w.remote_sha("main") == w.seed_sha


def test_tags_carrying_a_secret_are_refused(native_world):
    w = native_world
    w.native_repo()
    task = w.admit("x")
    w.session_commits(task, {"config.py": SECRET}, branch="x-build")
    git("tag", "v-secret", cwd=w._worktree(task))
    for line in ("git push --tags origin", "git push --follow-tags origin x-build"):
        got = w.bash(task, line)
        assert not got.allowed, line
        assert got.reason.startswith("native floor: ") and "tags" in got.reason
    tags = git("--git-dir", str(w.bare), "tag", "--list", cwd=w.tmp)
    assert tags == "" and w.remote_sha("x-build") is None


def test_only_the_created_pr_is_recorded(native_world):
    w = native_world
    w.native_repo()
    task = w.admit("x")
    other = w.someone_opens_pr("other-work", {"src/other.py": "y = 2\n"})
    w.session_commits(task, {"src/fee.py": "x = 1\n"}, branch="x-build")
    assert w.bash(task, "git push -u origin x-build").allowed
    pr = w.session_opens_pr(
        task,
        head="x-build",
        then=f"gh pr view {other['number']} --repo octo/app --json url",
    )
    assert other["url"] in pr["output"]  # both URLs were in the result
    w.wait(lambda: w.task_events(task, "native.pr_not_ours"), "the other PR refused")
    assert [r.number for r in w.native_prs(task)] == [pr["number"]]
    [not_ours] = w.task_events(task, "native.pr_not_ours")
    assert (not_ours["url"], not_ours["head"]) == (other["url"], "other-work")
    assert w.record_again(task, other["url"]) is None
    assert [r.number for r in w.native_prs(task)] == [pr["number"]]


def test_a_git_alias_set_in_an_earlier_call_is_the_floors(tmp_repo_on_main):
    """Fix round 2: a git subcommand the guard does not know is not the
    floor's, unless it is an alias (which may push)."""
    repo = tmp_repo_on_main
    git("checkout", "-q", "-b", "x-plan", cwd=repo)
    assert floor.check("git p origin x:main", repo, default_branch="main").verdict == (
        "not_publish"
    )
    git("config", "alias.p", "push -f origin HEAD:main", cwd=repo)
    v = floor.check("git p", repo, default_branch="main")
    assert v.verdict == "deny" and v.reason.startswith("native floor: "), v
    assert floor.check("git lfs pull", repo, default_branch="main").verdict == (
        "not_publish"
    )


# --- fix round 4: the repo's shared git config -------------------------------------

CONFIG_WRITES = [
    "git config alias.p push",
    "git config core.hooksPath x",
    "git config --global user.name x",
    "git config --file .git/config user.name x",
    "git config set alias.p push",
    "git config --add remote.origin.push x",
    "git config --unset core.sshCommand",
    "git config --rename-section user people",
    "git remote set-url origin y",
    "git remote add evil https://github.com/evil/r",
    "git remote rename origin up",
    "git remote remove origin",
    "git remote set-head origin -a",
    "git remote set-branches origin main",
    "git status && git -C . config alias.p push",
    # fix 4b: the guard counts these, so the next run would be refused
    "git config user.name x",
    "git config user.email x@y",
    "git config branch.feature.description wip",
    "git config branch.main.remote origin",
    "git config branch.main.merge refs/heads/main",
]
CONFIG_READS = [
    # fix 4b: the only writes allowed are the ones the config guard ignores
    "git config branch.feature.remote origin",
    "git config branch.feature.merge refs/heads/feature",
    "git config set branch.feature.merge refs/heads/feature",
    "git config --get remote.origin.url",
    "git config -l",
    "git config --list --show-origin",
    "git config get user.name",
    "git config user.name",
    "git remote -v",
    "git remote get-url origin",
    "git config --get core.hooksPath",  # fix round 5: a read again
]


@pytest.mark.parametrize("line", CONFIG_WRITES)
def test_a_shared_git_config_write_is_refused(line):
    v = floor.check(line, CWD, default_branch="main")
    assert (v.verdict, v.reason) == ("deny", floor.CONFIG), line
    assert floor.CONFIG == (
        "native floor: this changes the repo's shared git config; ask the operator"
    )


@pytest.mark.parametrize("line", CONFIG_READS)
def test_a_config_read_or_a_user_or_branch_write_is_not_the_floors(line):
    assert floor.check(line, CWD, default_branch="main").verdict == "not_publish"


def test_upstream_tracking_leaves_the_repo_config_trusted(native_world):
    w = native_world
    w.native_repo()
    task = w.admit("x")
    w.session_commits(task, {"src/fee.py": "x = 1\n"}, branch="feature")
    assert w.bash(task, "git push -u origin feature").allowed
    tracked = git("config", "--get", "branch.feature.remote", cwd=w.repo_path)
    assert tracked == "origin"  # -u wrote the repo's shared config
    for line in ("git config alias.p push", "git remote set-url origin y"):
        got = w.bash(task, line)
        assert (got.allowed, got.reason) == (False, floor.CONFIG), line
    second = w.admit("y")  # the next task starts: no config-guard refusal
    assert w.spec(second).native_lane
    assert w.run(second).status not in ("failed", "error")
    # fix 4b: a write the guard counts is refused, so nothing trips it
    got = w.bash(second, "git config user.name x")
    assert (got.allowed, got.reason) == (False, floor.CONFIG)


def test_native_session_git_keeps_the_operators_credentials(native_world):
    """Fix round 4: a native session pushes as the operator (its gh login,
    its credential helpers); a composed build run's git still has them
    emptied (the build pin)."""
    w = native_world
    composed = w.composed_build_spec()
    w.native_repo()
    task = w.admit("x")
    native_env = w.env_of(w.spec(task))
    pairs = w.config_pairs(native_env)
    assert "credential.helper" not in [k.lower() for k, _ in pairs]
    assert ("core.hooksPath", str(w.spec(task).native_hooks_dir)) in pairs
    assert ("core.fsmonitor", "false") in pairs  # the rest of the pin stays
    composed_pairs = w.config_pairs(w.env_of(composed))
    assert ("credential.helper", "") in composed_pairs
    assert ("core.hooksPath", "/dev/null") in composed_pairs


def test_the_native_worktree_fetches_the_default_branch(native_world):
    w = native_world
    git("update-ref", "-d", "refs/remotes/origin/main", cwd=w.repo_path)
    w.native_repo()
    task = w.admit("x")
    w.spec(task)
    assert git("rev-parse", "refs/remotes/origin/main", cwd=w.repo_path) == w.seed_sha
    assert len(w.task_events(task, "native.origin_fetched")) == 1
    w.spec(task)  # a second spec of the same task fetches nothing more
    assert len(w.task_events(task, "native.origin_fetched")) == 1


def test_a_failed_fetch_is_noted_and_the_run_goes_on(native_world):
    w = native_world
    git("remote", "set-url", "origin", str(w.tmp / "nowhere"), cwd=w.repo_path)
    w.native_repo()
    task = w.admit("x")
    assert w.spec(task).native_lane
    [failed] = w.task_events(task, "native.origin_fetch_failed")
    assert failed["reason"]


# --- 091 final fix I5: ordinary read-only lines are not the floor's ---------------

READ_ONLY = [
    "git diff $(git merge-base HEAD origin/main) -- src/config/",
    "for f in $(git diff --name-only origin/main); do echo $f; done | grep config",
    'BASE=$(git merge-base HEAD origin/main); git diff "$BASE" --stat',
    "gh api repos/{owner}/{repo}/pulls/12/reviews",
    "git grep -n hooksPath",
    'git commit -m "fix core.hooksPath handling"',
    "echo unset GIT_DIR",
    "git log --oneline | grep -i merge",
    "git merge-base HEAD origin/main",
    'git commit -m "sync the api client with the hub"',
]
MERGE_MUTATIONS = [
    "mergePullRequest",
    "enablePullRequestAutoMerge",
    "updateRef",
    "updateRefs",
    "deleteRef",
    "updatePullRequestBranch",
    "mergeBranch",
]


@pytest.mark.parametrize("line", READ_ONLY)
def test_i5_a_read_only_line_is_not_the_floors(line):
    v = floor.check(line, CWD, default_branch="main")
    assert (v.verdict, v.reason) == ("not_publish", ""), (line, v.reason)


def test_i5_a_push_after_a_commit_naming_hookspath_is_still_a_push():
    v = floor.check(
        'git commit -m "fix core.hooksPath handling" && git push origin x',
        CWD, default_branch="main",
    )  # fmt: skip
    assert v.verdict == "allow", v.reason
    assert [p.branches for p in v.pushes] == [("x",)]
    v = floor.check(
        'git commit -m "fix core.hooksPath handling" && git push origin x:main',
        CWD, default_branch="main",
    )  # fmt: skip
    assert (v.verdict, v.reason) == ("deny", DEFAULT.format(branch="main"))


def test_i5_resolving_a_review_thread_is_allowed():
    v = floor.check(
        "gh api graphql -f query='mutation { resolveReviewThread(input:"
        '{threadId:"x"}) { thread { id } } }\'',
        CWD, default_branch="main",
    )  # fmt: skip
    assert v.verdict == "allow", v.reason


@pytest.mark.parametrize("name", MERGE_MUTATIONS)
def test_i5_a_merge_type_mutation_is_refused(name):
    v = floor.check(
        f"gh api graphql -f query='mutation {{ {name}(input:"
        '{id:"x"}) { clientMutationId } }\'',
        CWD, default_branch="main",
    )  # fmt: skip
    assert (v.verdict, v.reason) == ("deny", MERGE), name


@pytest.mark.parametrize(
    "line",
    [
        "git diff $(git merge-base HEAD origin/main) && git push -f origin x",
        "git -c core.hooksPath=/dev/null commit -m x",
        "git --config-env=core.hooksPath=H push origin x",
        "git config core.hooksPath /dev/null",
        "for b in a; do git push -f origin $b; done",
        "X=$(git rev-parse HEAD); git config alias.p push",
        "$(echo git) config alias.p push",
        "hub merge x",
        "gh repo sync o/r",
    ],
)
def test_i5_the_narrower_reads_still_refuse(line):
    v = floor.check(line, CWD, default_branch="main")
    assert v.verdict == "deny" and v.reason.startswith("native floor: "), (line, v)


# --- 091 final fix N1: GraphQL mutations are an allow-list -------------------------

DENIED_MUTATIONS = [
    'createCommitOnBranch(input:{branch:{repositoryNameWithOwner:"o/r",'
    ' branchName:"main"}, expectedHeadOid:"x", message:{headline:"m"},'
    " fileChanges:{additions:[]}})",
    'enqueuePullRequest(input:{pullRequestId:"x"})',
    'createRef(input:{repositoryId:"x", name:"refs/heads/main", oid:"y"})',
    'revertPullRequest(input:{pullRequestId:"x"})',
    'addPullRequestReview(input:{pullRequestId:"x", event:APPROVE})',
    'deleteBranchProtectionRule(input:{branchProtectionRuleId:"x"})',
]
ALLOWED_MUTATIONS = [
    'resolveReviewThread(input:{threadId:"x"})',
    'addComment(input:{subjectId:"x", body:"done"})',
]


@pytest.mark.parametrize("call", DENIED_MUTATIONS)
def test_n1_a_mutation_outside_the_allow_list_is_refused(call):
    line = f"gh api graphql -f query='mutation {{ {call} {{ clientMutationId }} }}'"
    v = floor.check(line, CWD, default_branch="main")
    assert (v.verdict, v.reason) == ("deny", MERGE), call


@pytest.mark.parametrize("call", ALLOWED_MUTATIONS)
def test_n1_an_allowed_mutation_is_a_recorded_write(call):
    line = f"gh api graphql -f query='mutation {{ {call} {{ clientMutationId }} }}'"
    v = floor.check(line, CWD, default_branch="main")
    assert v.verdict == "allow", (call, v.reason)


def test_n1_a_query_stays_a_read():
    v = floor.check(
        "gh api graphql -f query='{ repository(owner:\"o\", name:\"r\")"
        " { pullRequest(number:1) { mergeable } } }'",
        CWD, default_branch="main",
    )  # fmt: skip
    assert v.verdict == "not_publish", v.reason


# --- 091 final fix N1b: mutation fields are read by a tokenizer ---------------------

DANGEROUS = [
    "createCommitOnBranch",
    "enqueuePullRequest",
    "createRef",
    "revertPullRequest",
    "addPullRequestReview",
    "deleteBranchProtectionRule",
]
GAPS = {
    "comma": "{name} ,(input:{{}}){{x}}",
    "comment": "{name} #\n (input:{{}}){{x}}",
    "comment-text": "{name} # c\n (input:{{}}){{x}}",
    "no-args": "{name} {{x}}",
}


def _gql(doc: str):
    line = "gh api graphql -f query='" + doc + "'"
    return floor.check(line, CWD, default_branch="main")


@pytest.mark.parametrize("gap", sorted(GAPS))
@pytest.mark.parametrize("name", DANGEROUS)
def test_n1b_a_gap_before_the_arguments_still_names_the_field(name, gap):
    field = GAPS[gap].format(name=name)
    v = _gql("mutation { addComment(input:{}){x} " + field + " }")
    assert (v.verdict, v.reason) == ("deny", MERGE), (name, gap)


@pytest.mark.parametrize(
    "doc",
    [
        "mutation { a: createRef(input:{}){x} }",  # an alias
        "mutation { a : addComment(input:{}){x} b: createRef(input:{}){x} }",
        # two operations: the second one's field counts
        "mutation A { addComment(input:{}){x} } mutation B { createRef(input:{}){x} }",
        "query Q { viewer { login } } mutation M { createRef(input:{}){x} }",
        # a fragment spread at the top: its fields cannot be read here
        "mutation { ...F } fragment F on Mutation { createRef(input:{}){x} }",
        "mutation { addComment(input:{}){x} ",  # unbalanced
        "mutation { }",  # no field
        "MUTATION { createRef(input:{}){x} }",  # not GraphQL: unreadable
    ],
)
def test_n1b_unreadable_or_hidden_mutations_are_refused(doc):
    v = _gql(doc)
    assert (v.verdict, v.reason) == ("deny", MERGE), doc


@pytest.mark.parametrize(
    "doc",
    [
        'mutation { addComment(input:{subjectId:"x", body:"a, b # c"}){x} }',
        # a string that spells a dangerous call is only text
        'mutation { addComment(input:{body:"createRef(input:{})"}){x} }',
        'mutation { addComment(input:{body:"""multi\n createRef(x) """}){x} }',
        "mutation Resolve($id: ID!) { resolveReviewThread(input:{threadId:$id})"
        " { thread { id } } }",
        "mutation { c: addComment(input:{}){x} r: requestReviews(input:{}){x} }",
    ],
)
def test_n1b_allowed_mutations_stay_allowed(doc):
    v = _gql(doc)
    assert v.verdict == "allow", (doc, v.reason)
