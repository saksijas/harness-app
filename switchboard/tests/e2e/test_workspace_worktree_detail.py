"""workspace Task 8, E2E `worktree-detail` (spec 2026-10-28-workspace-ui §3,
§6): GET /api/worktrees/detail and /api/worktrees/diff on the real daemon
over a real git worktree. Artifact: `artifacts/workspace-worktree-detail.e2e.json`.

The world: `app` with a task worktree two commits ahead of a main that moved
one commit on, a file changed again but not committed, an untracked text
file, an untracked binary file, an untracked symlink to a file outside the
worktree and an untracked 2 MiB file; a PR watch on the task with two
judged checks.

Failure modes, written before the code (AGENTS.md):
1. A changed file is missing (committed, uncommitted or untracked), or the
   list is not `changed_files`'s (the Changes tab disagrees with the run's
   Files panel).
2. Commits are missing, out of order (newest first), include main's own, or
   ahead/behind are swapped.
3. A diff is not against the merge base (an uncommitted change missing), an
   untracked file is not shown as all added, or a binary file is dumped as
   text.
4. A path that is not in the task's changed list is diffed (a free path:
   another file, `..`, an absolute path): it must be 404.
5. An untracked symlink is followed (its target's content shown).
6. A huge diff is sent whole: it must be cut at 1 MiB with its full size.
7. The PR's checks are not the PR watch's, or a task with no PR invents one.
8. The main checkout is read as a task (ahead/behind or files made up), an
   unknown task is not 404, or neither or both of task_id and repo pass.
"""

from pathlib import Path
from urllib.parse import urlencode

from switchboard.core import worktrees
from tests.e2e.m4_harness import commit_files
from tests.e2e.ws_harness import WSWorld

MIB = 1024 * 1024
PR_URL = "https://example.com/octo/app/pull/7"


def _task(w: WSWorld) -> str:
    core, config = w.core, w.manager.config
    root = Path(config.settings.worktree_root)
    tid = core.create_task("Detail build", "app").id
    path, branch = worktrees.ensure_worktree(config.repo("app"), root, tid)
    core.set_task_worktree(tid, str(path), branch)
    with core.tx():
        core.conn.execute("UPDATE tasks SET status = 'active' WHERE id = ?", (tid,))
    return tid


def _watch(w: WSWorld, tid: str) -> None:
    core = w.core
    now = core.now()
    with core.tx():
        core.conn.execute(
            "INSERT INTO pr_watches (id, url, slug, number, task_id, origin, state,"
            " pr_state, checks, checks_json, next_poll_at, deadline_at, created_at,"
            " updated_at) VALUES ('pw_detail', ?, 'octo/app', 7, ?, 'manual',"
            " 'watching', 'OPEN', 'failing', ?, ?, ?, ?, ?)",
            (
                PR_URL, tid, '[["test", "pass"], ["lint", "fail"]]',
                now, now, now, now,
            ),
        )  # fmt: skip


def test_worktree_detail(tmp_path, monkeypatch):
    w = WSWorld(tmp_path, monkeypatch)
    w.start()
    try:
        tid = w.call(_task, w)
        quiet = w.call(_task, w)  # a task with no PR and no change
        wt = Path(w.call(w.core.get_task, tid).worktree)
        commit_files(
            wt, {"src/a.py": "x = 1\n", "docs/b.md": "# B\n"}, "add a and b", w.clock
        )
        commit_files(wt, {"src/a.py": "x = 2\n"}, "change a", w.clock)
        commit_files(w.repo_path, {"later.py": "3\n"}, "main moves on", w.clock)
        (wt / "src" / "a.py").write_text("x = 3\n")  # not committed
        (wt / "new.txt").write_text("hello\nworld\n")
        (wt / "bin.dat").write_bytes(b"\x00\x01\x02")
        outside = tmp_path / "secret.txt"
        outside.write_text("do not show\n")
        (wt / "link.txt").symlink_to(outside)
        (wt / "big.txt").write_text(("z" * 63 + "\n") * (2 * MIB // 64))
        w.call(_watch, w, tid)

        def detail(query: str) -> dict:
            r = w.api("GET", f"/api/worktrees/detail?{query}")
            assert r.status_code == 200, r.text
            return r.json()

        def diff(path: str, task: str = tid):
            query = urlencode({"task_id": task, "path": path})
            return w.api("GET", f"/api/worktrees/diff?{query}")

        got = detail(f"task_id={tid}")
        run_files = sorted(f["path"] for f in got["files"])
        assert run_files == [
            "big.txt",
            "bin.dat",
            "docs/b.md",
            "link.txt",
            "new.txt",
            "src/a.py",
        ]  # 1
        untracked = sorted(f["path"] for f in got["files"] if f["untracked"])
        assert untracked == ["big.txt", "bin.dat", "link.txt", "new.txt"]
        assert [c["subject"] for c in got["commits"]] == [
            "change a",
            "add a and b",
        ]  # 2
        assert (got["ahead"], got["behind"]) == (2, 1)
        assert got["branch"] == f"sb/{tid}"
        assert got["pr"] == {
            "number": 7, "url": PR_URL, "state": "OPEN", "source": "watch",
            "checks": [
                {"name": "test", "state": "pass", "url": None},
                {"name": "lint", "state": "fail", "url": None},
            ],
        }  # fmt: skip  # 7

        a = diff("src/a.py").json()  # 3
        assert (
            a["binary"] is False and "+x = 3" in a["diff"] and "x = 2" not in a["diff"]
        )
        new = diff("new.txt").json()
        assert new["diff"].splitlines()[-2:] == ["+hello", "+world"]
        assert diff("bin.dat").json() == {
            "path": "bin.dat", "diff": "", "binary": True, "bytes": 3,
            "truncated": False,
        }  # fmt: skip
        link = diff("link.txt").json()  # 5
        assert "do not show" not in link["diff"] and str(outside) in link["diff"]
        big = diff("big.txt").json()  # 6
        assert big["truncated"] is True and big["bytes"] > MIB
        assert len(big["diff"].encode()) <= MIB
        refused = {
            p: diff(p).status_code
            for p in ("later.py", "../secret.txt", str(outside), "src/../src/a.py", "")
        }
        assert set(refused.values()) <= {404, 422}, refused  # 4
        assert refused["later.py"] == 404 and refused["../secret.txt"] == 404

        none = detail(f"task_id={quiet}")  # 7
        assert (none["pr"], none["files"], none["commits"]) == (None, [], [])
        main = detail("repo=app")  # 8
        assert (main["branch"], main["ahead"], main["behind"], main["files"]) == (
            "main", None, None, [],
        )  # fmt: skip
        assert main["commits"][0]["subject"] == "main moves on"
        bad = {
            "unknown": w.api("GET", "/api/worktrees/detail?task_id=t_nope").status_code,
            "both": w.api(
                "GET", f"/api/worktrees/detail?task_id={tid}&repo=app"
            ).status_code,
            "neither": w.api("GET", "/api/worktrees/detail").status_code,
            "no_repo": w.api("GET", "/api/worktrees/detail?repo=nope").status_code,
        }
        assert bad == {"unknown": 404, "both": 422, "neither": 422, "no_repo": 404}
    finally:
        w.stop()

    w.record(
        "1 a task worktree",
        branch=got["branch"], base_known=bool(got["base"]),
        ahead=got["ahead"], behind=got["behind"],
        files=[
            {k: f[k] for k in ("path", "added", "deleted", "untracked")}
            for f in sorted(got["files"], key=lambda f: f["path"])
        ],
        commits=[c["subject"] for c in got["commits"]],
        pr=got["pr"],
    )  # fmt: skip
    w.record(
        "2 diffs",
        a=a["diff"].splitlines()[-1], new=new["diff"].splitlines()[-2:],
        link=link["diff"].splitlines()[-1].replace(str(tmp_path), "<tmp>"),
        big={"truncated": big["truncated"], "bytes": big["bytes"]},
        refused={k.replace(str(tmp_path), "<tmp>"): v for k, v in refused.items()},
    )  # fmt: skip
    w.record(
        "3 a quiet task, the main checkout, and refusals",
        quiet={"pr": none["pr"], "files": none["files"], "commits": none["commits"]},
        main={"branch": main["branch"], "first_commit": main["commits"][0]["subject"]},
        refused=bad,
    )  # fmt: skip
    w.write_artifact("workspace-worktree-detail")


# workspace Task 8 review: a changed file's name is a path, never a pattern.
# Ways it can fail, written first: `glob/a*.py` diffed as a pathspec matches
# `glob/ab.py` too, so its diff shows another file's lines.


def test_diff_paths_are_literal(tmp_path, monkeypatch):
    w = WSWorld(tmp_path, monkeypatch)
    w.start()
    try:
        tid = w.call(_task, w)
        wt = Path(w.call(w.core.get_task, tid).worktree)
        commit_files(
            wt, {"glob/a*.py": "x = 1\n", "glob/ab.py": "y = 1\n"}, "globs", w.clock
        )
        q = urlencode({"task_id": tid, "path": "glob/a*.py"})
        r = w.api("GET", f"/api/worktrees/diff?{q}")
        assert r.status_code == 200, r.text
        star = r.json()["diff"]
    finally:
        w.stop()
    assert "+x = 1" in star and "y = 1" not in star and "ab.py" not in star
    w.record("1 a glob-named file", lines=star.splitlines()[-1:])
    w.write_artifact("workspace-worktree-diff-literal")
