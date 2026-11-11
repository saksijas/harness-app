"""002a reviewer-fix's bounds (`reviewer_fix.parse`, `check_paths`) and its
commit (`build_commit`) on a real repo.

The ways it could fail, written first:
1. a new, deleted, renamed or binary file, or a mode change, passes as a
   "modification";
2. more than 3 files or 50 changed lines pass; a header line (`---`, `+++`)
   is counted as a changed line;
3. a path that leaves the repo (`..`, absolute, quoted) passes;
4. agent config or a file outside the reviewed change passes;
5. a patch that does not apply still writes a commit or a ref;
6. the commit's parent is not the reviewed head.
"""

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from switchboard.compose import reviewer_fix as rf
from switchboard.runtimes import worker_tools


def diff(path: str, n: int = 1, old: str | None = None) -> str:
    minus = "".join(f"-old {i}\n" for i in range(n))
    plus = "".join(f"+new {i}\n" for i in range(n))
    return f"--- a/{old or path}\n+++ b/{path}\n@@ -1,{n} +1,{n} @@\n{minus}{plus}"


@pytest.mark.parametrize(
    ("patch", "why"),
    [
        ("", "empty"),
        ("diff --git a/x b/x\nnew file mode 100644\n" + diff("x"), "only may modify"),
        ("diff --git a/x b/x\ndeleted file mode 100644\n" + diff("x"), "only may"),
        ("diff --git a/x b/y\nrename from x\nrename to y\n", "only may modify"),
        ("diff --git a/x b/x\nold mode 100644\nnew mode 100755\n", "only may"),
        ("Binary files a/x and b/x differ\n", "only may modify"),
        ("--- /dev/null\n+++ b/x\n@@ -0,0 +1 @@\n+x\n", "is not a/<path>"),
        (diff("y", old="x"), "renamed or created"),
        (diff("../etc/passwd"), "not a plain repo path"),
        ('--- "a/x y"\n+++ "b/x y"\n@@ -1 +1 @@\n-a\n+b\n', "is not a/<path>"),
        ("".join(diff(f"f{i}") for i in range(4)), "touches 4 files"),
        (diff("x", n=26), "changes 52 lines"),
        ("hello\n", "not a unified diff"),
        ("x" * (rf.MAX_PATCH + 1), "over"),
    ],
)
def test_parse_refuses(patch, why):
    with pytest.raises(rf.Refused, match=why):
        rf.parse(patch)


def test_parse_counts_only_changed_lines():
    got = rf.parse(diff("a.py", n=10) + diff("b.py") + diff("c.py"))
    assert got == rf.Parsed(("a.py", "b.py", "c.py"), 24)
    assert rf.parse(diff("a.py", n=25)).lines == 50  # the bound itself passes


def test_check_paths():
    p = rf.parse(diff("app/x.py"))
    rf.check_paths(p, ["app/x.py", "app/y.py"])
    with pytest.raises(rf.Refused, match="not in the reviewed change"):
        rf.check_paths(p, ["app/y.py"])
    with pytest.raises(rf.Refused, match="agent config"):
        rf.check_paths(rf.parse(diff("CLAUDE.md")), ["CLAUDE.md"])


def test_the_tool_checks_the_shape():
    one = [{"severity": "Minor", "text": "x is wrong"}]
    ok = {"patch": diff("x"), "note": "fix x", "findings": [1, 1]}
    got = worker_tools.review_keys({"findings": one, "fix": ok})["fix"]
    assert got == {**ok, "findings": [1]}
    for bad in ({"patch": diff("x"), "note": "x"}, {**ok, "note": "a\nb"},
                {**ok, "extra": 1}, {**ok, "patch": ""}, {**ok, "findings": []},
                {**ok, "findings": [2]}, {**ok, "findings": [0]}):  # fmt: skip
        with pytest.raises(ValueError, match="fix"):
            worker_tools.review_keys({"findings": one, "fix": bad})
    with pytest.raises(ValueError, match="this verdict has 0"):
        worker_tools.review_keys({"fix": ok})  # a fix names the verdict's findings


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
        env={"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
             "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
             "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
             "PATH": "/usr/bin:/bin:/opt/homebrew/bin"},
    ).stdout.strip()  # fmt: skip


def test_build_commit_on_a_real_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "x.py").write_text("old 0\n")
    _git(repo, "add", "x.py")
    _git(repo, "commit", "-q", "-m", "x")
    head = _git(repo, "rev-parse", "HEAD")
    cfg = SimpleNamespace(path=repo)
    at = "2026-11-10T12:00:00+00:00"

    with pytest.raises(rf.Refused, match="does not apply"):
        rf.build_commit(cfg, head, diff("x.py").replace("old 0", "nope"), "m",
                        rf.REF_PREFIX + "r/", at)  # fmt: skip
    assert _git(repo, "for-each-ref", rf.REF_PREFIX) == ""

    commit = rf.build_commit(cfg, head, diff("x.py"), "reviewer-fix: x\n",
                             rf.REF_PREFIX + "r/", at)  # fmt: skip
    assert _git(repo, "rev-parse", f"{commit}^") == head
    assert _git(repo, "show", f"{commit}:x.py") == "new 0"
    assert _git(repo, "log", "-1", "--format=%an", commit) == rf.AUTHOR[0]
    assert _git(repo, "rev-parse", f"{rf.REF_PREFIX}r/{commit[:12]}") == commit
    # the main checkout and its index are untouched
    assert (repo / "x.py").read_text() == "old 0\n"
    assert _git(repo, "status", "--porcelain") == ""
