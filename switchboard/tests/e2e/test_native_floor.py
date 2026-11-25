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
]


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
    assert (v.verdict, v.reason) == ("deny", reason)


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


def test_not_a_publish():
    assert floor.check("git status", CWD, default_branch="main").verdict == (
        "not_publish"
    )
    for line in ("ls -la && cat README.md", "gh pr view 12", "git log | head"):
        assert floor.check(line, CWD, default_branch="main").verdict == "not_publish"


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
    wrote = w.events(task, kind="native.wrote")  # the push and the create
    assert [e["command"] for e in wrote] == ["git push -u origin x-plan", pr["command"]]
    [recorded] = w.events(task, kind="native.pr_recorded")
    assert (recorded["number"], recorded["role"]) == (pr["number"], "plan")
    # recorded once per PR: a second record of the same URL writes nothing
    assert w.record_again(task, pr["url"]) is None
    assert len(w.native_prs(task)) == 1
    assert len(w.events(task, kind="native.pr_recorded")) == 1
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
    [failed] = w.events(task, kind="native.pr_record_failed")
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
    assert w.events(task, kind="native.wrote") == []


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
        assert (got.allowed, got.reason) == (False, reason), line
    assert w.remote_sha("x-build") is None  # nothing pushed
    assert w.remote_sha("main") == w.seed_sha
    assert w.events(task, kind="native.wrote") == []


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
