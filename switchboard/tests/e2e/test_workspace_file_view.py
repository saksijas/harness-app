"""workspace Task 9, E2E `file-view` (spec 2026-10-28-workspace-ui §3, §6):
GET /api/worktrees/file, the target of a file:line link, on the real daemon
over a real git worktree. Artifact: `artifacts/workspace-file-view.e2e.json`.

The world: a task worktree with a 900-line file, a short file, a file with
a secret-looking assignment, a binary file, a symlink to a file outside the
worktree, a symlinked directory, and a hard link to the short file.

Failure modes, written before the code (AGENTS.md):
1. The window is wrong: not ±200 lines around the asked line, the start
   line off by one, a line past the end not clamped, or no line given not
   starting at 1.
2. A symlink is followed: a symlinked file, or a path through a symlinked
   directory, shows what it points at (outside the worktree).
3. A free path escapes: `..`, an absolute path, or anything under `.git`.
4. A hard-linked file is read (its other name may be outside the worktree).
5. A binary file is dumped as text.
6. A secret in the file is shown as written (the text goes through redact).
7. A missing file, an unknown task or a task with no worktree is not 404.
"""

import os
from pathlib import Path
from urllib.parse import urlencode

from switchboard.core import worktrees
from tests.e2e.ws_harness import WSWorld

SECRET = "placeholder-not-a-real-value"


def _task(w: WSWorld, worktree: bool = True) -> str:
    core, config = w.core, w.manager.config
    tid = core.create_task("File build", "app").id
    if worktree:
        root = Path(config.settings.worktree_root)
        path, branch = worktrees.ensure_worktree(config.repo("app"), root, tid)
        core.set_task_worktree(tid, str(path), branch)
    return tid


def test_file_view(tmp_path, monkeypatch):
    w = WSWorld(tmp_path, monkeypatch)
    w.start()
    try:
        tid = w.call(_task, w)
        bare = w.call(_task, w, False)
        wt = Path(w.call(w.core.get_task, tid).worktree)
        (wt / "src").mkdir()
        (wt / "src" / "long.py").write_text(
            "".join(f"line {n}\n" for n in range(1, 901))
        )
        (wt / "short.txt").write_text("one\ntwo\nthree\n")
        (wt / "conf.env").write_text(f"NAME=app\nSERVICE_TOKEN={SECRET}\n")
        (wt / "blob.bin").write_bytes(b"\x00\x01\x02 binary")
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("do not show\n")
        (wt / "link.txt").symlink_to(outside / "secret.txt")
        (wt / "linked").symlink_to(outside)
        # a hard link: both names refused (one of them may be anywhere)
        (outside / "kept.txt").write_text("linked\n")
        os.link(outside / "kept.txt", wt / "hard.txt")

        def get(path: str, line: int | None = None, task: str = tid):
            q = {"task_id": task, "path": path}
            if line is not None:
                q["line"] = str(line)
            return w.api("GET", f"/api/worktrees/file?{urlencode(q)}")

        def ok(path: str, line: int | None = None) -> dict:
            r = get(path, line)
            assert r.status_code == 200, (path, r.text)
            return r.json()

        mid = ok("src/long.py", 450)  # 1
        lines = mid["text"].split("\n")
        assert (mid["start_line"], mid["line"], mid["total_lines"]) == (250, 450, 900)
        assert len(lines) == 401 and lines[0] == "line 250" and lines[-1] == "line 650"
        assert lines[450 - mid["start_line"]] == "line 450"
        top = ok("src/long.py")
        assert (top["start_line"], top["line"]) == (1, None)
        assert top["text"].split("\n")[-1] == "line 201"
        end = ok("src/long.py", 5000)
        assert (end["line"], end["start_line"]) == (900, 700)
        assert end["text"].split("\n")[-1] == "line 900"
        short = ok("short.txt", 2)
        assert (short["text"], short["start_line"], short["total_lines"]) == (
            "one\ntwo\nthree", 1, 3,
        )  # fmt: skip
        conf = ok("conf.env")  # 6
        assert SECRET not in conf["text"] and "NAME=app" in conf["text"]

        refused = {
            p: get(p).status_code
            for p in (
                "link.txt", "linked/secret.txt", "hard.txt", "blob.bin",  # 2, 4, 5
                "../outside/secret.txt", str(outside / "secret.txt"), ".git",  # 3
                "src/../short.txt", "missing.py",  # 3, 7
            )
        }  # fmt: skip
        assert refused == {
            "link.txt": 409, "linked/secret.txt": 409, "hard.txt": 409,
            "blob.bin": 409, "../outside/secret.txt": 404,
            str(outside / "secret.txt"): 404, ".git": 404,
            "src/../short.txt": 404, "missing.py": 404,
        }  # fmt: skip
        details = {
            p: get(p).json()["detail"] for p in ("link.txt", "hard.txt", "blob.bin")
        }
        assert all("do not show" not in d for d in details.values())
        tasks = {
            "unknown": get("short.txt", task="t_nope").status_code,
            "no_worktree": get("short.txt", task=bare).status_code,
        }
        assert tasks == {"unknown": 404, "no_worktree": 404}  # 7
    finally:
        w.stop()

    w.record(
        "1 windows",
        middle={k: mid[k] for k in ("start_line", "line", "total_lines")},
        middle_ends=[lines[0], lines[-1]],
        top={k: top[k] for k in ("start_line", "line")},
        end={k: end[k] for k in ("start_line", "line")},
        short=short,
    )
    w.record("2 the secret redacted", conf=conf["text"])
    w.record(
        "3 refusals",
        refused={k.replace(str(tmp_path), "<tmp>"): v for k, v in refused.items()},
        details=details,
        tasks=tasks,
    )
    w.write_artifact("workspace-file-view")
