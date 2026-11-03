"""028 Task 3: a failed required check is classified against the base commit.

The P2c `test` helper world (`HelperWorld`, a plain task, so the base is the
merge-base of the parent's head and the default branch). One world per test.

Ways it can fail, written before the code:
1. a red base reads as the builder's failure, or the operator is told twice
   for one base (two requests), or the base command runs twice;
2. a real regression reads as inherited or flaky (no confirming re-run);
3. a command that fails once and then passes reads as a regression;
4. a command that cannot run anywhere is sent to the builder, or the
   operator is not told, or is told twice;
5. an optional failure is classified or leads the answer;
6. a base that cannot be checked out fails the request;
7. a restart leaves the base checkout behind;
8. the base checkout is left behind after a request.
"""

import asyncio
import json
import sys
from pathlib import Path

from switchboard.helpers import test_kind
from tests.e2e.m4_harness import commit_files, git
from tests.e2e.p2c_harness import HelperWorld
from tests.e2e.test_p2c_test_kind import CHANGE, _plain_run, _round

PY = sys.executable
HAS_CHANGE = "import pathlib,sys;q=pathlib.Path('core/queue.py').exists();"
# fails only where the head's change is (core/queue.py)
REGRESSES = HAS_CHANGE + "print('FAILED tests/test_queue.py::test_409' if q else '');"
REGRESSES += "sys.exit(1 if q else 0)"
# at the head: fails the first time (no marker in the checkout), then passes
FLAKY = (
    HAS_CHANGE + "m=pathlib.Path('.flaky');"
    "ok=(not q) or m.exists();m.write_text('x');sys.exit(0 if ok else 1)"
)
MISSING = "print('sh: lintr: command not found');raise SystemExit(127)"


def world(tmp_path, monkeypatch, cmds) -> HelperWorld:
    w = HelperWorld(tmp_path, monkeypatch, validation=cmds)
    w.start()
    return w


def body(answer: str) -> list[str]:
    """The fenced result's lines (without the header and the fences)."""
    return answer.splitlines()[2:-1]


def classes_of(w: HelperWorld) -> list[dict | None]:
    rows = w.rows(
        "SELECT data_json FROM events WHERE kind = 'helper.test_finished' ORDER BY id"
    )
    return [json.loads(r["data_json"]).get("classes") for r in rows]


def test_inherited_twice_one_base_run_one_notice(tmp_path, monkeypatch):
    w = world(
        tmp_path,
        monkeypatch,
        [{"name": "unit", "run": [PY, "-c", "raise SystemExit(3)"]}],
    )
    try:
        answer, _, _, row = _round(w, "Queue fix (inherited)")
        lines = body(answer)
        assert lines[0].startswith("Regressions: 0. Inherited: 1 (fails the same way")
        assert lines[1].startswith("unit: failed (exit 3,")
        assert " - inherited: fails the same way at base " in lines[1]
        assert row["state"] == "done"
        # a second request on the same branch: the base is cached
        run = w.rows("SELECT id, worktree FROM runs")[0]
        commit_files(
            Path(run["worktree"]), {"core/more.py": "x = 1\n"}, "more", w.clock
        )
        again = w.request(run["id"], "test", "run the checks again")
        assert " - inherited: " in again
        assert w.rows("SELECT COUNT(*) AS n FROM base_checks")[0]["n"] == 1
        assert classes_of(w) == [{"inherited": 1}, {"inherited": 1}]
        [base] = w.rows("SELECT base_sha FROM check_classes LIMIT 1")
        items = w.rows(
            "SELECT event_kind, decision FROM attention_items WHERE key = ?",
            f"check_inherited:app:{base['base_sha']}",
        )
        assert items == [{"event_kind": "check.inherited", "decision": "unread"}]
        [note] = w.rows(
            "SELECT text FROM messages WHERE kind = 'notice' AND text LIKE ?",
            "The app checks unit fail at %",
        )
        assert "not theirs to fix" in note["text"]
    finally:
        w.stop()


def test_regression_confirmed(tmp_path, monkeypatch):
    cmds = [{"name": "unit", "run": [PY, "-c", REGRESSES]}]
    w = world(tmp_path, monkeypatch, cmds)
    try:
        answer, _, _, _ = _round(w, "Queue fix (regression)")
        lines = body(answer)
        assert lines[0] == "Regressions: 1. Inherited: 0. Flaky: 0."
        assert lines[1].endswith(" - regression")
        assert "Last 40 lines of unit:" in answer
        [c] = w.rows("SELECT class, base_exit, confirm_exit FROM check_classes")
        assert c == {"class": "regression", "base_exit": 0, "confirm_exit": 1}
        assert w.rows("SELECT key FROM attention_items WHERE key LIKE 'check_%'") == []
    finally:
        w.stop()


def test_regression_with_new_ids(tmp_path, monkeypatch):
    """The base fails too, but the head fails a test the base does not."""
    code = (
        HAS_CHANGE + "print('FAILED tests/a.py::old');"
        "print('FAILED tests/q.py::new' if q else '');sys.exit(1)"
    )
    w = world(tmp_path, monkeypatch, [{"name": "unit", "run": [PY, "-c", code]}])
    try:
        answer, _, _, _ = _round(w, "Queue fix (new ids)")
        lines = body(answer)
        assert lines[1].endswith(" - regression: new failing tests tests/q.py::new")
        [c] = w.rows("SELECT new_ids_json, shared_ids_json FROM check_classes")
        assert json.loads(c["new_ids_json"]) == ["tests/q.py::new"]
        assert json.loads(c["shared_ids_json"]) == ["tests/a.py::old"]
    finally:
        w.stop()


def test_flaky(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, [{"name": "unit", "run": [PY, "-c", FLAKY]}])
    try:
        answer, _, _, _ = _round(w, "Queue fix (flaky)")
        lines = body(answer)
        assert lines[0] == "Regressions: 0. Inherited: 0. Flaky: 1."
        assert lines[1].endswith(" - flaky: passed on a re-run")
        assert classes_of(w) == [{"flaky": 1}]
    finally:
        w.stop()


def test_broken_command(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, [{"name": "unit", "run": [PY, "-c", MISSING]}])
    try:
        answer, _, _, _ = _round(w, "Queue fix (broken)")
        lines = body(answer)
        assert lines[0] == (
            "Regressions: 0. Inherited: 0. Flaky: 0. Broken: 1 (the operator's to fix)."
        )
        assert " - broken command: it cannot run at base " in lines[1]
        assert lines[1].endswith("either; the operator fixes it in repos.yaml")
        [base] = w.rows("SELECT base_sha FROM check_classes")
        items = w.rows(
            "SELECT event_kind FROM attention_items WHERE key = ?",
            f"check_broken:app:unit:{base['base_sha']}",
        )
        assert items == [{"event_kind": "config_error"}]
        [note] = w.rows(
            "SELECT text FROM messages WHERE kind = 'notice' AND text LIKE ?",
            "The app check `unit` can't run%",
        )
        assert "command not found" in note["text"]
    finally:
        w.stop()


def test_optional_failure_not_classified(tmp_path, monkeypatch):
    cmds = [
        {"name": "docs", "run": [PY, "-c", "raise SystemExit(1)"], "required": False}
    ]
    w = world(tmp_path, monkeypatch, cmds)
    try:
        answer, _, _, _ = _round(w, "Queue fix (optional)")
        lines = body(answer)
        assert lines[0].startswith("docs: failed (exit 1,")
        assert lines[0].endswith(" (optional)")
        assert not any(line.startswith("Regressions:") for line in lines)
        assert w.rows("SELECT * FROM check_classes") == []
        assert classes_of(w) == [None]
    finally:
        w.stop()


def test_base_checkout_fails_unclassified(tmp_path, monkeypatch):
    monkeypatch.setattr(test_kind, "base_sha_for", lambda *a: "f" * 40)
    cmds = [{"name": "unit", "run": [PY, "-c", "raise SystemExit(3)"]}]
    w = world(tmp_path, monkeypatch, cmds)
    try:
        answer, _, _, row = _round(w, "Queue fix (no base)")
        lines = body(answer)
        assert lines[1].startswith("unit: failed (exit 3,") and lines[1].endswith("s)")
        assert "Unclassified: 1" in lines[0]
        [c] = w.rows("SELECT class FROM check_classes")
        assert c["class"] == "unclassified"
        assert row["state"] == "done"
    finally:
        w.stop()


def test_recover_sweeps_base_checkout(tmp_path, monkeypatch):
    from switchboard.helpers import start

    cmds = [{"name": "unit", "run": [PY, "-c", "print('x')"]}]
    w = world(tmp_path, monkeypatch, cmds)
    try:
        run = _plain_run(w, "Queue fix (recover)")
        sha = commit_files(Path(run["worktree"]), CHANGE, "queue: 409", w.clock)
        task_id = w.rows("SELECT task_id FROM runs")[0]["task_id"]

        def insert() -> None:
            with w.core.tx():
                w.core.conn.execute(
                    "INSERT INTO helper_requests (id, parent_task_id, parent_run_id,"
                    " kind, brief, state, created_at, updated_at)"
                    " VALUES ('hl_sweep', ?, ?, 'test', 'b', 'running', 'n', 'n')",
                    (task_id, run["id"]),
                )

        w.call(insert)
        base = Path(run["worktree"]).parent / "hl_sweep.base"
        # the base checkout a daemon killed mid-classification leaves behind
        git("worktree", "add", "--detach", str(base), sha, cwd=w.repo_path)
        w.call(lambda: asyncio.ensure_future(start.recover_tests(w.manager)))
        w.wait(lambda: not base.exists(), "the swept base checkout")
        w.wait(
            lambda: (
                w.rows("SELECT state FROM helper_requests WHERE id = 'hl_sweep'")[0][
                    "state"
                ]
                == "failed"
            ),
            "the swept row",
        )
    finally:
        w.stop()
