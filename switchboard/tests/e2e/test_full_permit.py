"""016 salvage (Harness 315 and 477): `sb-test full` holds one permit per
repository and reuses a pass on the same tree, end to end.

Runs the real full tier in-process on a throwaway git tree (a mini
`switchboard/` project with two passing tests) and writes what each step
printed (no times, no tmp paths, no SHAs) to
tests/e2e/artifacts/full_permit.e2e.json; set SWITCHBOARD_UPDATE_ARTIFACTS=1
to rewrite it after an intended change.

The ways it can fail, one step each:

1. `first-pass`: a pass on a clean tree is not recorded. It runs pytest and
   ruff and records evidence for the commit.
2. `same-tree`: the same tree runs the suite again. It prints `already
   passed` with the commit and runs neither pytest nor ruff (exit 0).
3. `rerun`: there is no way to force a run. `--rerun` runs it.
4. `dirty`: an uncommitted file is covered by the commit's evidence. An
   untracked test runs the suite and records nothing.
5. `narrowed`: a filtered run (`-- -k x`) counts as evidence or reuses it.
   It runs and records nothing.
5b. `addopts`: an inherited PYTEST_ADDOPTS (`-k one`) narrows the run
   unseen, and the partial pass reuses or records evidence. It runs and
   records nothing.
5c. `changed-mid-run`: the tree changes while the suite runs (a test writes
   an untracked file), and the pass is recorded for the tree it started on.
   It records nothing.
6. `red` / `red-again`: a failure is recorded as evidence. A committed red
   test fails twice; the second run is not skipped.
7. `waits-then-reuses`: two full suites run at once on one repository, or a
   waiter runs the suite the holder just passed on the same tree. While the
   permit is held, a second `full` waits (one `waiting` line naming the
   holder's pid); once the holder records a pass for that tree and lets go,
   the waiter prints `already passed` and runs nothing.
8. A holder that dies leaves a stale lock. The permit is an OS file lock
   (`flock`), released with the process; nothing to clean up.
"""

import contextlib
import io
import json
import os
import re
import threading
from pathlib import Path

from switchboard.devtools import testsel

from .test_touched_select import GIT_ENV, SB, git

ARTIFACT = Path(__file__).parent / "artifacts" / "full_permit.e2e.json"

TREE = {
    ".gitignore": "__pycache__/\n.sb-test/\n",
    f"{SB}/pyproject.toml": "[project]\nname = 'mini'\n",
    f"{SB}/tests/test_one.py": "def test_one():\n    assert 1\n",
    f"{SB}/tests/test_two.py": "def test_two():\n    assert 2\n",
}


def build(tree: Path) -> None:
    for rel, text in TREE.items():
        (tree / rel).parent.mkdir(parents=True, exist_ok=True)
        (tree / rel).write_text(text)
    git(tree, "init", "-q", "-b", "main")
    git(tree, "add", "-A")
    git(tree, "commit", "-q", "-m", "main")


def commit(tree: Path, rel: str, text: str) -> None:
    (tree / SB / rel).write_text(text)
    git(tree, "add", "-A")
    git(tree, "commit", "-q", "-m", rel)


def scrub(text: str, tree: Path) -> list[str]:
    """The printed lines, deterministic: no tmp path, SHA, pid, time."""
    text = text.replace(str(tree), "<tree>")
    text = re.sub(r"\b[0-9a-f]{12}\b", "<sha>", text)
    text = re.sub(r"pid \d+", "pid <pid>", text)
    text = re.sub(r"\d{4}-\d\d-\d\dT[\d:]+Z", "<at>", text)
    text = re.sub(r"\b\d+s\b", "<secs>", text)
    text = re.sub(r"--timeout \d+ --junitxml \S+", "--timeout <n> --junitxml <x>", text)
    text = re.sub(r"\S*python\S* -m", "python -m", text)
    return [line for line in text.splitlines() if line.startswith(("$ ", "full"))]


def run_full(tree: Path, *args: str) -> tuple[int, list[str]]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        code = testsel.main(["full", "--root", str(tree), "--workers", "0", *args])
    return code, scrub(out.getvalue(), tree)


def test_one_permit_and_one_pass_per_tree(tmp_path: Path, monkeypatch) -> None:
    for k, v in GIT_ENV.items():
        monkeypatch.setenv(k, v)
    tree = tmp_path / "tree"
    build(tree)
    steps: dict[str, dict] = {}

    def step(name: str, *args: str) -> list[str]:
        code, lines = run_full(tree, *args)
        steps[name] = {"exit": code, "lines": lines}
        return lines

    ran = "$ python -m pytest"
    lines = step("first-pass")
    assert steps["first-pass"]["exit"] == 0, lines
    assert any(x.startswith(ran) for x in lines)
    assert "full: evidence recorded for <sha>" in lines

    lines = step("same-tree")
    assert steps["same-tree"]["exit"] == 0, lines
    assert not any(x.startswith("$ ") for x in lines), lines
    assert lines[-1].startswith("full: already passed at <sha>"), lines

    lines = step("rerun", "--rerun")
    assert any(x.startswith(ran) for x in lines), lines

    (tree / SB / "tests" / "test_new.py").write_text("def test_new():\n    pass\n")
    lines = step("dirty")
    assert any(x.startswith(ran) for x in lines), lines
    assert "full: no evidence recorded: the tree has uncommitted changes" in lines
    (tree / SB / "tests" / "test_new.py").unlink()

    lines = step("narrowed", "--", "-k", "one")
    assert any(x.startswith(ran) and x.endswith("-k one") for x in lines), lines
    assert "full: no evidence recorded: pytest arguments narrow the run" in lines

    monkeypatch.setenv("PYTEST_ADDOPTS", "-k one")
    lines = step("addopts")
    assert steps["addopts"]["exit"] == 0, lines
    assert any(x.startswith(ran) for x in lines), lines
    assert "full: no evidence recorded: PYTEST_ADDOPTS may narrow the run" in lines
    monkeypatch.delenv("PYTEST_ADDOPTS")

    stray = tree / "stray.txt"
    commit(
        tree,
        "tests/test_stray.py",
        "from pathlib import Path\n\n\ndef test_stray():\n"
        "    (Path(__file__).parents[2] / 'stray.txt').write_text('x')\n",
    )
    lines = step("changed-mid-run")
    assert steps["changed-mid-run"]["exit"] == 0, lines
    assert any(x.startswith(ran) for x in lines), lines
    assert "full: no evidence recorded: the tree changed during the run" in lines
    stray.unlink()
    lines = step("changed-mid-run-again")
    assert any(x.startswith(ran) for x in lines), lines
    stray.unlink()
    (tree / SB / "tests" / "test_stray.py").unlink()

    commit(tree, "tests/test_red.py", "def test_red():\n    assert 0\n")
    for name in ("red", "red-again"):
        lines = step(name)
        assert steps[name]["exit"] == 1, lines
        assert any(x.startswith(ran) for x in lines), lines
        assert not any("evidence recorded" in x for x in lines), lines

    # 7: a second full waits for the permit, then reuses the holder's pass.
    commit(tree, "tests/test_red.py", "def test_red():\n    assert 1\n")
    said: list[str] = []
    real_say = testsel._say
    monkeypatch.setattr(testsel, "_say", lambda t: (said.append(t), real_say(t)))
    result: dict = {}
    with testsel.full_permit(tree):
        waiter = threading.Thread(
            target=lambda: result.update(
                zip(("exit", "lines"), run_full(tree), strict=True)
            )
        )
        waiter.start()
        for _ in range(600):
            if any("waiting for the full-suite permit" in t for t in said):
                break
            waiter.join(0.05)
        assert any(
            re.search(r"waiting for the full-suite permit \(held by pid \d+", t)
            for t in said
        ), said
        assert waiter.is_alive()
        state = testsel.clean_state(tree)
        assert state is not None
        testsel.record_evidence(tree, state, secs=1.0)
    waiter.join(60)
    assert not waiter.is_alive()
    steps["waits-then-reuses"] = result
    assert result["exit"] == 0, result
    assert not any(x.startswith("$ ") for x in result["lines"]), result
    assert result["lines"][-1].startswith("full: already passed at <sha>"), result

    rendered = json.dumps(steps, indent=2, sort_keys=True) + "\n"
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1" or not ARTIFACT.exists():
        ARTIFACT.write_text(rendered)
    assert json.loads(ARTIFACT.read_text()) == json.loads(rendered), (
        "artifact differs; rerun with SWITCHBOARD_UPDATE_ARTIFACTS=1"
    )
