"""INFRA-605 slice D: ``tools rehearse run`` / ``status`` / ``milestones``.

Every test drives ``cli.main`` against a tmp state database (migrated
to 0143), a tmp git checkout and a tmp ``sqlite-file`` store. The fake
manifest has three phases, each an ``sh`` script that appends a marker
line to ``$MARKERS`` and writes a table into the working copy
(``$REHEARSAL_DATABASE``): ``seed`` (pinned milestone, applies the
``migs`` append-only set), ``grow`` and ``check`` (final; it asserts
the base, ``seed`` and ``grow`` tables are all there, so a resumed run
proves the milestone was restored).
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator import milestone_store
from hermes_orchestrator.cli import main
from hermes_orchestrator.db import Database
from hermes_orchestrator.refusals import REFUSALS

ISSUE = "ENG-605"
NAME = "demo-run"
REPO = Path(__file__).resolve().parents[1]

SEED = """\
echo seed >> "$MARKERS"
if [ -n "$HOLD" ]; then
  echo seed-holding >> "$MARKERS"
  while [ ! -e "$RELEASE" ]; do sleep 0.05; done
fi
"$PY" -c "import os, sqlite3; c = sqlite3.connect(os.environ['REHEARSAL_DATABASE']); \
c.execute('CREATE TABLE seeded(x)'); c.execute('INSERT INTO seeded VALUES (1)'); \
c.commit()"
"""
GROW = """\
echo grow >> "$MARKERS"
"$PY" -c "import os, sqlite3; c = sqlite3.connect(os.environ['REHEARSAL_DATABASE']); \
c.execute('CREATE TABLE IF NOT EXISTS grown(x)'); c.commit()"
"""
CHECK = """\
echo check-{version} >> "$MARKERS"
"$PY" -c "import os, sqlite3; c = sqlite3.connect(os.environ['REHEARSAL_DATABASE']); \
assert c.execute('SELECT count(*) FROM seeded').fetchone()[0] == 1; \
c.execute('SELECT * FROM grown'); c.execute('SELECT * FROM base_marker')"
test ! -e "$FAIL_FLAG"
"""
APPLY = """\
echo apply >> "$MARKERS"
test ! -e "$FAIL_TAIL"
"""


def _git(checkout: Path, *argv: str) -> str:
    return subprocess.run(
        [
            "git",
            "-c",
            "user.name=Rehearsal Test",
            "-c",
            "user.email=rehearsal@example.invalid",
            "-C",
            str(checkout),
            *argv,
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit(checkout: Path, message: str, *, mainline: bool = True) -> None:
    """Commit everything; ``mainline`` also moves ``origin/main`` to it (a
    merged head, where ``--refresh`` may run)."""

    _git(checkout, "add", "-A")
    _git(checkout, "commit", "-q", "-m", message)
    if mainline:
        _git(checkout, "update-ref", "refs/remotes/origin/main", "HEAD")


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    flags = {
        "MARKERS": tmp_path / "markers.txt",
        "FAIL_FLAG": tmp_path / "fail-check",
        "FAIL_TAIL": tmp_path / "fail-tail",
        "RELEASE": tmp_path / "release",
    }
    for key, value in flags.items():
        monkeypatch.setenv(key, str(value))
    monkeypatch.setenv("PY", sys.executable)
    monkeypatch.delenv("HOLD", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "test-seat")
    return flags


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    root = tmp_path / "demo-issue-ENG-605"
    (root / "scripts").mkdir(parents=True)
    (root / "migrations").mkdir()
    (root / "scripts" / "seed.sh").write_text(SEED)
    (root / "scripts" / "grow.sh").write_text(GROW)
    (root / "scripts" / "check.sh").write_text(CHECK.format(version="v1"))
    (root / "scripts" / "apply.sh").write_text(APPLY)
    (root / "migrations" / "001_init.sql").write_text("-- init\n")
    _git(root, "init", "-q", "-b", "main")
    _commit(root, "base")
    return root


@pytest.fixture
def base_db(tmp_path: Path) -> Path:
    path = tmp_path / "live.db"
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE base_marker(x)")
    connection.commit()
    connection.close()
    return path


@pytest.fixture
def store_root(tmp_path: Path) -> Path:
    return tmp_path / "milestones"


@pytest.fixture
def manifest(tmp_path: Path, base_db: Path, store_root: Path) -> Path:
    path = tmp_path / "rehearsals" / "demo.yaml"
    path.parent.mkdir()
    path.write_text(
        "\n".join(
            [
                "version: 1",
                f"name: {NAME}",
                f"store: {{backend: sqlite-file, namespace: demo, root: {store_root}}}",
                f"base: {{kind: live-copy, path: {base_db}}}",
                "envelope:",
                "  tree: []",
                '  chain_key_version: "harness-rehearsal v1"',
                "append_only:",
                "  migs:",
                "    tree: migrations",
                "    apply: {argv: [sh, scripts/apply.sh]}",
                "budget: {max_total_gib: 1, min_free_gib: 0, keep_last: 5, "
                "full_run_estimate_seconds: 980}",
                "phases:",
                "  - name: seed",
                "    argv: [sh, scripts/seed.sh]",
                "    inputs: {tree: [scripts/seed.sh], append_only: [migs]}",
                "    cost: 900",
                "    milestone: true",
                "  - name: grow",
                "    argv: [sh, scripts/grow.sh]",
                "    inputs: {tree: [scripts/grow.sh]}",
                "    cost: 40",
                "  - name: check",
                "    argv: [sh, scripts/check.sh]",
                "    inputs: {tree: [scripts/check.sh]}",
                "    cost: 40",
                "    final: true",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return path


@pytest.fixture
def state(tmp_path: Path) -> Path:
    state_dir = tmp_path / "state"
    Database.open(state_dir / "state.db").close()
    return state_dir


def _argv(state_dir: Path, *argv: str) -> list[str]:
    return [
        "--repo-root",
        str(state_dir.parent),
        "--state-dir",
        str(state_dir),
        "tools",
        "rehearse",
        *argv,
        "--json",
    ]


def _cli(
    capsys: pytest.CaptureFixture[str], state_dir: Path, *argv: str
) -> tuple[int, dict[str, Any]]:
    code = main(_argv(state_dir, *argv))
    out = capsys.readouterr().out.strip().splitlines()
    return code, json.loads(out[-1]) if out else {}


def _run(
    capsys: pytest.CaptureFixture[str],
    state_dir: Path,
    manifest: Path,
    checkout: Path,
    *extra: str,
) -> tuple[int, dict[str, Any]]:
    return _cli(
        capsys,
        state_dir,
        "run",
        ISSUE,
        "--manifest",
        str(manifest),
        "--checkout",
        str(checkout),
        *extra,
    )


def _markers(env: dict[str, Path]) -> list[str]:
    path = env["MARKERS"]
    return path.read_text().split() if path.exists() else []


def _rows(state_dir: Path, sql: str, *params: object) -> list[tuple[Any, ...]]:
    connection = sqlite3.connect(f"file:{state_dir / 'state.db'}?mode=ro", uri=True)
    try:
        return [tuple(row) for row in connection.execute(sql, params)]
    finally:
        connection.close()


def _events(state_dir: Path) -> list[str]:
    return [
        str(row[0])
        for row in _rows(
            state_dir,
            "SELECT event_type FROM events WHERE event_type LIKE 'rehearsal.%' "
            "ORDER BY rowid",
        )
    ]


def _tree(root: Path) -> dict[str, str]:
    """Every file under ``root`` and its content digest."""

    if not root.exists():
        return {}
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _state_fingerprint(state_dir: Path) -> dict[str, str]:
    """The database and its WAL (an empty WAL is a reader's bookkeeping)."""

    def digest(path: Path) -> str:
        data = path.read_bytes() if path.exists() else b""
        return hashlib.sha256(data).hexdigest()

    return {name: digest(state_dir / name) for name in ("state.db", "state.db-wal")}


def _everything(state_dir: Path, store_root: Path) -> dict[str, Any]:
    rehearsals = state_dir / "rehearsals"
    return {
        "state": _state_fingerprint(state_dir),
        "store": _tree(store_root),
        # Lock files are empty flock anchors, never content.
        "receipts": {
            name: digest
            for name, digest in _tree(rehearsals).items()
            if not name.startswith("locks/")
        },
    }


def _milestone_rows(state_dir: Path) -> list[tuple[Any, ...]]:
    return _rows(
        state_dir,
        "SELECT milestone_id, kind, phase_index, state, backend_ref, run_id "
        "FROM rehearsal_milestones ORDER BY phase_index, milestone_id",
    )


def _run_rows(state_dir: Path) -> list[tuple[Any, ...]]:
    return _rows(
        state_dir,
        "SELECT run_id, state, verdict, resumed_from_phase_index FROM "
        "rehearsal_runs ORDER BY started_at, run_id",
    )


def test_run_saves_a_milestone_after_phase_one_and_records_it(
    capsys: pytest.CaptureFixture[str],
    env: dict[str, Path],
    state: Path,
    manifest: Path,
    checkout: Path,
    store_root: Path,
) -> None:
    code, payload = _run(capsys, state, manifest, checkout, "--refresh")

    assert code == 0, payload
    assert payload["verdict"] == "pass"
    assert payload["plan_verdict"] == "full"
    assert payload["resumed_from"] is None
    assert payload["estimated_full_seconds"] == 980
    assert isinstance(payload["wall_seconds"], float)
    assert _markers(env) == ["seed", "grow", "check-v1"]
    rows = _milestone_rows(state)
    assert [(row[1], row[2], row[3]) for row in rows] == [
        ("milestone", 0, "ready"),
        ("green", 2, "ready"),
    ]
    phase_one = rows[0]
    assert payload["phases"][0]["milestone_id"] == phase_one[0]
    # C's backend_ref() for the sqlite store, and the file exists.
    assert phase_one[4] == f"{phase_one[0]}.sqlite"
    assert (store_root / phase_one[4]).is_file()
    assert phase_one[5] == payload["run_id"]
    assert _run_rows(state) == [(payload["run_id"], "succeeded", "pass", None)]
    assert _events(state) == [
        "rehearsal.run_started",
        "rehearsal.milestone_saved",
        "rehearsal.milestone_saved",
        "rehearsal.completed",
    ]
    # The working copy is dropped on success; the receipt verifies.
    assert not (store_root / f"lane_{payload['run_id']}").exists()
    receipt = json.loads(Path(payload["receipt"]).read_text())
    assert receipt["document"]["verdict"] == "pass"
    assert receipt["document"]["green_milestone_id"] == rows[1][0]
    assert receipt["document"]["head_sha"] == _git(checkout, "rev-parse", "HEAD")

    code, status = _cli(
        capsys,
        state,
        "status",
        ISSUE,
        "--manifest",
        str(manifest),
        "--checkout",
        str(checkout),
    )
    assert code == 0
    assert status["last_run"]["run_id"] == payload["run_id"]
    assert status["receipt"]["valid"] is True
    assert status["green"]["milestone_id"] == rows[1][0]


def test_second_run_after_a_phase_three_change_resumes_from_phase_one(
    capsys: pytest.CaptureFixture[str],
    env: dict[str, Path],
    state: Path,
    manifest: Path,
    checkout: Path,
) -> None:
    code, first = _run(capsys, state, manifest, checkout, "--refresh")
    assert code == 0, first
    (checkout / "scripts" / "check.sh").write_text(CHECK.format(version="v2"))
    _commit(checkout, "phase 3 changes")

    code, second = _run(capsys, state, manifest, checkout, "--refresh")

    assert code == 0, second
    assert second["plan_verdict"] == "resume"
    assert second["resumed_from"]["phase_index"] == 0
    assert second["resumed_from"]["phase_name"] == "seed"
    assert second["resumed_from"]["milestone_id"] == first["phases"][0]["milestone_id"]
    assert isinstance(second["wall_seconds"], float)
    assert second["estimated_full_seconds"] == 980
    assert second["estimated_seconds"] == 80
    # seed ran once, in the first run; check-v2 found its table restored.
    assert _markers(env) == ["seed", "grow", "check-v1", "grow", "check-v2"]
    # The old green went stale and was pruned; exactly one ready green.
    greens = {row[0]: row[3] for row in _milestone_rows(state) if row[1] == "green"}
    assert greens == {first["green"]: "gone", second["green"]: "ready"}
    assert _run_rows(state)[-1][1:] == ("succeeded", "pass", 0)


def test_resume_past_a_phase_runs_its_owed_hook_once_before_the_first_phase(
    capsys: pytest.CaptureFixture[str],
    env: dict[str, Path],
    state: Path,
    manifest: Path,
    checkout: Path,
) -> None:
    text = manifest.read_text()
    text = text.replace(
        "budget:",
        "hooks:\n  regen: {argv: [sh, -c, 'echo hook >> \"$MARKERS\"']}\nbudget:",
    ).replace("    milestone: true\n", "    milestone: true\n    after: [regen]\n")
    manifest.write_text(text)
    code, first = _run(capsys, state, manifest, checkout)
    assert code == 0, first
    assert "hook" not in _markers(env)
    (checkout / "scripts" / "check.sh").write_text(CHECK.format(version="v2"))
    _commit(checkout, "phase 3 changes")

    code, second = _run(capsys, state, manifest, checkout)

    assert code == 0, second
    assert second["resumed_from"]["phase_index"] == 0
    assert _markers(env) == ["seed", "grow", "check-v1", "hook", "grow", "check-v2"]


def test_replay_on_an_unchanged_tree_is_green_current_and_writes_nothing(
    capsys: pytest.CaptureFixture[str],
    env: dict[str, Path],
    state: Path,
    manifest: Path,
    checkout: Path,
    store_root: Path,
) -> None:
    code, first = _run(capsys, state, manifest, checkout, "--refresh")
    assert code == 0, first
    before = _everything(state, store_root)
    markers = _markers(env)

    code, replay = _run(capsys, state, manifest, checkout, "--refresh")

    assert code == 0, replay
    assert replay["verdict"] == "green_current"
    assert replay["run_id"] is None
    assert replay["resumed_from"]["kind"] == "green"
    assert replay["receipt"] == first["receipt"]
    assert _markers(env) == markers
    assert _everything(state, store_root) == before


def test_a_crash_between_save_and_ledger_row_converges_without_a_duplicate(
    capsys: pytest.CaptureFixture[str],
    env: dict[str, Path],
    state: Path,
    manifest: Path,
    checkout: Path,
    store_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = milestone_store.record_milestone

    def crash(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("killed between the save and its ledger row")

    monkeypatch.setattr(milestone_store, "record_milestone", crash)
    with pytest.raises(RuntimeError, match="killed"):
        main(
            _argv(
                state,
                "run",
                ISSUE,
                "--manifest",
                str(manifest),
                "--checkout",
                str(checkout),
            )
        )
    capsys.readouterr()
    # The milestone reached the store; its row and the event did not.
    saved = [
        meta
        for meta in milestone_store.SqliteFileStore(store_root).list()
        if meta.state == "ready"
    ]
    assert [meta.phase_index for meta in saved] == [0]
    assert _milestone_rows(state) == []
    assert [row[1] for row in _run_rows(state)] == ["running"]
    monkeypatch.setattr(milestone_store, "record_milestone", real)

    code, replay = _run(capsys, state, manifest, checkout)

    assert code == 0, replay
    assert replay["resumed_from"]["milestone_id"] == saved[0].milestone_id
    rows = _milestone_rows(state)
    assert [(row[0], row[2]) for row in rows if row[1] == "milestone"] == [
        (saved[0].milestone_id, 0)
    ]
    assert [row[1] for row in _run_rows(state)] == ["abandoned", "succeeded"]
    # seed never ran again, and only one phase-0 milestone file exists.
    assert _markers(env) == ["seed", "grow", "check-v1"]
    phase_zero = [
        name for name in _tree(store_root) if name.startswith("milestone_00_")
    ]
    assert len(phase_zero) == 2  # the .sqlite and its .meta.json
    assert "rehearsal.run_abandoned" in _events(state)
    # The abandoned run's working copy was reclaimed.
    assert not any(name.startswith("lane_") for name in _tree(store_root))


def test_concurrent_runs_of_one_issue_one_proceeds_the_other_refuses(
    capsys: pytest.CaptureFixture[str],
    env: dict[str, Path],
    state: Path,
    manifest: Path,
    checkout: Path,
    store_root: Path,
) -> None:
    child_env = {**os.environ, "HOLD": "1"}
    child_env["PYTHONPATH"] = os.pathsep.join(
        [str(REPO / "src"), child_env.get("PYTHONPATH", "")]
    )
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys; from hermes_orchestrator.cli import main; "
            "raise SystemExit(main(sys.argv[1:]))",
            *_argv(
                state,
                "run",
                ISSUE,
                "--manifest",
                str(manifest),
                "--checkout",
                str(checkout),
            ),
        ],
        env=child_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 60
        while "seed-holding" not in _markers(env):
            assert child.poll() is None, child.communicate()
            assert time.monotonic() < deadline, "the first run never started"
            time.sleep(0.05)
        before = _everything(state, store_root)

        code, refused = _run(capsys, state, manifest, checkout)

        assert code == 1
        assert refused["refused"] == "rehearsal_run_in_progress"
        assert refused["refusal"]["code"] == "rehearsal_run_in_progress"
        assert _everything(state, store_root) == before
    finally:
        env["RELEASE"].write_text("go")
        out, err = child.communicate(timeout=120)
    assert child.returncode == 0, err
    assert json.loads(out.strip().splitlines()[-1])["verdict"] == "pass"
    assert _markers(env).count("seed") == 1
    assert [row[1] for row in _run_rows(state)] == ["succeeded"]


def test_a_failed_phase_keeps_the_working_copy(
    capsys: pytest.CaptureFixture[str],
    env: dict[str, Path],
    state: Path,
    manifest: Path,
    checkout: Path,
    store_root: Path,
) -> None:
    env["FAIL_FLAG"].write_text("fail")

    code, failed = _run(capsys, state, manifest, checkout)

    assert code == 1
    assert failed["verdict"] == "phase_failed"
    assert failed["phases"][-1]["name"] == "check"
    assert failed["phases"][-1]["exit_code"] != 0
    working = Path(failed["working"])
    assert working.is_file()
    assert working.parent.name == f"lane_{failed['run_id']}"
    assert _run_rows(state) == [(failed["run_id"], "failed", "phase_failed", None)]
    # The milestone saved before the failure is kept and recorded.
    assert [(row[1], row[3]) for row in _milestone_rows(state)] == [
        ("milestone", "ready")
    ]
    assert "rehearsal.phase_failed" in _events(state)
    code, status = _cli(
        capsys,
        state,
        "status",
        ISSUE,
        "--manifest",
        str(manifest),
        "--checkout",
        str(checkout),
    )
    assert code == 0
    assert status["working"] == str(working)

    env["FAIL_FLAG"].unlink()
    code, fixed = _run(capsys, state, manifest, checkout)
    assert code == 0, fixed
    assert fixed["resumed_from"]["phase_index"] == 0
    # The failed run's kept lane is reclaimed by the next run.
    assert not working.parent.exists()


def test_a_failed_append_only_tail_refuses_and_keeps_the_working_copy(
    capsys: pytest.CaptureFixture[str],
    env: dict[str, Path],
    state: Path,
    manifest: Path,
    checkout: Path,
) -> None:
    code, first = _run(capsys, state, manifest, checkout)
    assert code == 0, first
    (checkout / "migrations" / "002_rates.sql").write_text("-- rates\n")
    _commit(checkout, "a new migration")
    env["FAIL_TAIL"].write_text("fail")

    code, refused = _run(capsys, state, manifest, checkout)

    assert code == 1
    assert refused["refused"] == "rehearsal_append_tail_failed"
    assert "002_rates.sql" in refused["detail"]
    assert Path(refused["working"]).is_file()
    assert _run_rows(state)[-1][1:3] == ("failed", "tail_failed")

    env["FAIL_TAIL"].unlink()
    code, fixed = _run(capsys, state, manifest, checkout)
    assert code == 0, fixed
    assert fixed["tails"] == {"migs": ["002_rates.sql"]}
    assert _markers(env) == [
        "seed",
        "grow",
        "check-v1",
        "apply",
        "apply",
        "grow",
        "check-v1",
    ]


def test_a_milestone_that_vanishes_is_replanned_from_the_base(
    capsys: pytest.CaptureFixture[str],
    env: dict[str, Path],
    state: Path,
    manifest: Path,
    checkout: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code, first = _run(capsys, state, manifest, checkout)
    assert code == 0, first
    (checkout / "scripts" / "check.sh").write_text(CHECK.format(version="v2"))
    _commit(checkout, "phase 3 changes")
    real = milestone_store.SqliteFileStore.restore

    def vanish_first(
        self: milestone_store.SqliteFileStore, meta: Any, *, working: Any
    ) -> None:
        self.drop(meta)
        real(self, meta, working=working)

    monkeypatch.setattr(milestone_store.SqliteFileStore, "restore", vanish_first)

    code, replanned = _run(capsys, state, manifest, checkout)

    assert code == 0, replanned
    assert replanned["replanned"] is True
    assert replanned["resumed_from"] is None
    assert _markers(env).count("seed") == 2
    assert _run_rows(state)[-1][1:] == ("succeeded", "pass", None)


def test_a_milestone_that_vanishes_twice_exits_65(
    capsys: pytest.CaptureFixture[str],
    env: dict[str, Path],
    state: Path,
    manifest: Path,
    checkout: Path,
    store_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code, first = _run(capsys, state, manifest, checkout)
    assert code == 0, first
    (checkout / "scripts" / "check.sh").write_text(CHECK.format(version="v2"))
    _commit(checkout, "phase 3 changes")

    def vanished(*args: Any, **kwargs: Any) -> None:
        raise milestone_store.MilestoneStoreRefused(
            milestone_store.MILESTONE_VANISHED, "gone under us"
        )

    monkeypatch.setattr(milestone_store.SqliteFileStore, "restore", vanished)
    monkeypatch.setattr(milestone_store.SqliteFileStore, "restore_base", vanished)
    # A lane with no registered capture restores its own live copy.
    monkeypatch.setattr(
        milestone_store.SqliteFileStore, "restore_private_base", vanished
    )

    code, refused = _run(capsys, state, manifest, checkout)

    assert code == 65
    assert refused["refused"] == "rehearsal_milestone_vanished"
    assert refused["refusal"]["code"] == "rehearsal_milestone_vanished"
    assert _run_rows(state)[-1][1:3] == ("failed", "milestone_vanished")
    assert not any(name.startswith("lane_") for name in _tree(store_root))
    assert _markers(env) == ["seed", "grow", "check-v1"]


def test_a_refusal_writes_nothing(
    capsys: pytest.CaptureFixture[str],
    env: dict[str, Path],
    state: Path,
    tmp_path: Path,
    checkout: Path,
    store_root: Path,
) -> None:
    before = _everything(state, store_root)

    code, refused = _run(capsys, state, tmp_path / "absent.yaml", checkout)

    assert code == 1
    assert refused["refused"] == "rehearsal_manifest_missing"
    assert _everything(state, store_root) == before
    assert not (state / "rehearsals").exists()
    assert _markers(env) == []


def test_milestones_prune_dry_run_drops_nothing(
    capsys: pytest.CaptureFixture[str],
    env: dict[str, Path],
    state: Path,
    manifest: Path,
    checkout: Path,
    store_root: Path,
) -> None:
    code, first = _run(capsys, state, manifest, checkout, "--refresh")
    assert code == 0, first
    # A save interrupted mid-copy leaves a tmp entry: a reject prune drops.
    (store_root / ".tmp_milestone_01_deadbeef.sqlite").write_bytes(b"half")
    before = _everything(state, store_root)

    code, dry = _cli(
        capsys,
        state,
        "milestones",
        "prune",
        "--manifest",
        str(manifest),
        "--checkout",
        str(checkout),
        "--dry-run",
    )

    assert code == 0, dry
    (item,) = dry["manifests"]
    assert [drop["milestone_id"] for drop in item["would_drop"]] == [
        ".tmp_milestone_01_deadbeef.sqlite"
    ]
    assert _everything(state, store_root) == before

    code, listed = _cli(
        capsys, state, "milestones", "list", "--manifest", str(manifest)
    )
    assert code == 0, listed
    states = {
        entry["milestone_id"]: entry["ledger_state"]
        for entry in listed["manifests"][0]["milestones"]
    }
    assert sorted(value for value in states.values() if value) == ["ready", "ready"]
    assert (store_root / ".tmp_milestone_01_deadbeef.sqlite").exists()

    code, pruned = _cli(
        capsys,
        state,
        "milestones",
        "prune",
        "--manifest",
        str(manifest),
        "--checkout",
        str(checkout),
    )
    assert code == 0, pruned
    assert not (store_root / ".tmp_milestone_01_deadbeef.sqlite").exists()
    # Never the green or the phase-1 milestone of the current tree.
    assert [row[3] for row in _milestone_rows(state)] == ["ready", "ready"]


def test_the_new_refusal_codes_are_registered() -> None:
    for code in (
        "rehearsal_append_tail_failed",
        "rehearsal_milestone_vanished",
        "rehearsal_run_in_progress",
        "rehearsal_store_backend_unavailable",
    ):
        assert code in REFUSALS


def test_a_postgres_template_store_refuses_as_backend_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hermes_orchestrator import rehearsal_cli
    from hermes_orchestrator.rehearsal_manifest import load_manifest

    monkeypatch.setenv("DATABASE_URL", "postgresql://u@127.0.0.1:5432/jo")
    loaded = load_manifest(REPO / "config" / "rehearsals" / "pr2.yaml")
    store = rehearsal_cli.open_store(loaded)
    with pytest.raises(milestone_store.MilestoneStoreRefused) as caught:
        store.list()
    assert caught.value.code == "rehearsal_store_backend_unavailable"
    assert "tracked separately" in REFUSALS[caught.value.code].meaning


# -- lane / refresh, the green transaction, base capture, prune --all -------------


def _base_sidecars(store_root: Path) -> dict[str, dict[str, Any]]:
    return {
        path.stem.removeprefix("base_"): json.loads(path.read_text())
        for path in store_root.glob("base_*.json")
    }


def test_a_lane_run_keeps_mainline_milestones_and_writes_no_green(
    capsys: pytest.CaptureFixture[str],
    env: dict[str, Path],
    state: Path,
    manifest: Path,
    checkout: Path,
    tmp_path: Path,
) -> None:
    code, first = _run(capsys, state, manifest, checkout, "--refresh")
    assert code == 0, first
    lane = tmp_path / "lane-ENG-700"
    subprocess.run(["git", "clone", "-q", str(checkout), str(lane)], check=True)
    (lane / "scripts" / "seed.sh").write_text(SEED + "\n# lane change\n")
    _commit(lane, "lane", mainline=False)

    code, lanerun = _cli(
        capsys, state, "run", "ENG-700", "--manifest", str(manifest),
        "--checkout", str(lane),
    )

    assert code == 0, lanerun
    assert lanerun["green"] is None
    assert lanerun["milestones_dropped"] == []
    assert _run_rows(state)[-1][1:3] == ("succeeded", "pass")
    greens = [row for row in _milestone_rows(state) if row[1] == "green"]
    assert [(row[0], row[3]) for row in greens] == [(first["green"], "ready")]
    code, plan = _cli(
        capsys, state, "plan", ISSUE, "--manifest", str(manifest),
        "--checkout", str(checkout),
    )
    assert code == 0, plan
    assert plan["verdict"] == "green_current"


def test_a_crash_after_the_green_commit_still_has_a_receipt(
    capsys: pytest.CaptureFixture[str],
    env: dict[str, Path],
    state: Path,
    manifest: Path,
    checkout: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hermes_orchestrator import rehearsal_cli

    real = rehearsal_cli._save

    def save(run: Any, phase_index: int, *, kind: str) -> str | None:
        saved = real(run, phase_index, kind=kind)
        if kind == "green":
            raise RuntimeError("killed after the green commit")
        return saved

    monkeypatch.setattr(rehearsal_cli, "_save", save)
    with pytest.raises(RuntimeError, match="killed"):
        main(_argv(state, "run", ISSUE, "--manifest", str(manifest),
                   "--checkout", str(checkout), "--refresh"))
    capsys.readouterr()
    # The green and the run's success committed together.
    assert [row[1:3] for row in _run_rows(state)] == [("succeeded", "pass")]
    assert _events(state)[-1] == "rehearsal.completed"
    monkeypatch.setattr(rehearsal_cli, "_save", real)

    code, replay = _run(capsys, state, manifest, checkout, "--refresh")

    assert code == 0, replay
    assert replay["verdict"] == "green_current"
    receipt = json.loads(Path(replay["receipt"]).read_text())
    assert receipt["document"]["verdict"] == "pass"


def test_a_resaved_green_takes_its_new_run(
    capsys: pytest.CaptureFixture[str],
    env: dict[str, Path],
    state: Path,
    manifest: Path,
    checkout: Path,
) -> None:
    code, first = _run(capsys, state, manifest, checkout, "--refresh")
    assert code == 0, first
    (checkout / "scripts" / "check.sh").write_text(CHECK.format(version="v2"))
    _commit(checkout, "v2")
    code, second = _run(capsys, state, manifest, checkout, "--refresh")
    assert code == 0, second
    (checkout / "scripts" / "check.sh").write_text(CHECK.format(version="v1"))
    _commit(checkout, "v1 again")

    code, third = _run(capsys, state, manifest, checkout, "--refresh")

    assert code == 0, third
    assert third["green"] == first["green"]
    receipt = json.loads(Path(third["receipt"]).read_text())
    assert receipt["document"]["green_milestone_id"] == first["green"]
    assert receipt["document"]["head_sha"] == _git(checkout, "rev-parse", "HEAD")
    row = _rows(
        state,
        "SELECT run_id, head_sha, state FROM rehearsal_milestones "
        "WHERE milestone_id = ?",
        first["green"],
    )
    assert row == [(third["run_id"], receipt["document"]["head_sha"], "ready")]


def test_no_resume_recaptures_the_base_and_prune_drops_the_old_capture(
    capsys: pytest.CaptureFixture[str],
    env: dict[str, Path],
    state: Path,
    manifest: Path,
    checkout: Path,
    base_db: Path,
    store_root: Path,
) -> None:
    code, first = _run(capsys, state, manifest, checkout, "--refresh")
    assert code == 0, first
    (old_key,) = _base_sidecars(store_root)
    connection = sqlite3.connect(base_db)
    connection.execute("INSERT INTO base_marker VALUES (1)")
    connection.commit()
    connection.close()
    # A fresh capture is reused: the live change is not seen yet.
    code, replay = _run(capsys, state, manifest, checkout, "--refresh")
    assert replay["verdict"] == "green_current"

    code, fresh = _run(capsys, state, manifest, checkout, "--refresh",
                       "--no-resume")

    assert code == 0, fresh
    assert fresh["plan_verdict"] == "full"
    assert fresh["green"] != first["green"]
    new_key = next(key for key in _base_sidecars(store_root) if key != old_key)
    code, dry = _cli(capsys, state, "milestones", "prune", "--manifest",
                     str(manifest), "--checkout", str(checkout), "--dry-run")
    assert code == 0, dry
    assert dry["manifests"][0]["would_drop_bases"] == [old_key]
    code, pruned = _cli(capsys, state, "milestones", "prune", "--manifest",
                        str(manifest), "--checkout", str(checkout))
    assert code == 0, pruned
    assert pruned["manifests"][0]["dropped_bases"] == [old_key]
    assert set(_base_sidecars(store_root)) == {new_key}
    assert not (store_root / f"base_{old_key}.sqlite").exists()


def test_a_base_older_than_max_age_is_recaptured(
    capsys: pytest.CaptureFixture[str],
    env: dict[str, Path],
    state: Path,
    manifest: Path,
    checkout: Path,
    base_db: Path,
    store_root: Path,
) -> None:
    code, first = _run(capsys, state, manifest, checkout, "--refresh")
    assert code == 0, first
    ((old_key, sidecar),) = _base_sidecars(store_root).items()
    sidecar["captured_at"] = "2026-01-01T00:00:00+00:00"
    (store_root / f"base_{old_key}.json").write_text(json.dumps(sidecar))
    connection = sqlite3.connect(base_db)
    connection.execute("INSERT INTO base_marker VALUES (1)")
    connection.commit()
    connection.close()

    code, second = _run(capsys, state, manifest, checkout, "--refresh")

    assert code == 0, second
    assert second["plan_verdict"] == "full"
    assert _markers(env).count("seed") == 2
    assert len(_base_sidecars(store_root)) == 2


def test_a_replan_that_finds_a_matching_green_reports_green_current(
    capsys: pytest.CaptureFixture[str],
    env: dict[str, Path],
    state: Path,
    manifest: Path,
    checkout: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code, first = _run(capsys, state, manifest, checkout, "--refresh")
    assert code == 0, first

    def set_green(value: str) -> None:
        connection = sqlite3.connect(state / "state.db")
        connection.execute(
            "UPDATE rehearsal_milestones SET state = ? WHERE milestone_id = ?",
            (value, first["green"]),
        )
        connection.commit()
        connection.close()

    # The plan sees no green, so it resumes from the phase-0 milestone.
    set_green("stale")
    real = milestone_store.SqliteFileStore.restore

    def vanish_and_land_green(
        self: milestone_store.SqliteFileStore, meta: Any, *, working: Any
    ) -> None:
        self.drop(meta)
        set_green("ready")  # another refresh landed the matching green
        real(self, meta, working=working)

    monkeypatch.setattr(
        milestone_store.SqliteFileStore, "restore", vanish_and_land_green
    )

    code, replanned = _run(capsys, state, manifest, checkout, "--refresh")

    assert code == 0, replanned
    assert replanned["verdict"] == "green_current"
    assert replanned["replanned"] is True
    assert replanned["receipt"] == first["receipt"]
    assert _markers(env) == ["seed", "grow", "check-v1"]
    assert _run_rows(state)[-1][1:3] == ("succeeded", "green_current")
    assert _events(state)[-1] == "rehearsal.completed"


def test_prune_all_keys_against_the_integration_head_and_refuses_per_manifest(
    capsys: pytest.CaptureFixture[str],
    env: dict[str, Path],
    state: Path,
    manifest: Path,
    checkout: Path,
    tmp_path: Path,
) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "policies.yaml").write_text("mode: observe\n")
    other = tmp_path / "rehearsals" / "other.yaml"
    other.write_text(
        manifest.read_text()
        .replace(f"name: {NAME}", "name: other-run")
        .replace("namespace: demo", "namespace: other")
        .replace(str(tmp_path / "milestones"), str(tmp_path / "other-milestones"))
    )
    (tmp_path / "config" / "projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {checkout}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n"
        "    rehearsal:\n"
        "      manifest: rehearsals/demo.yaml\n"
        "  other:\n"
        "    linear_team: OPS\n"
        f"    repo_path: {tmp_path / 'never-cloned'}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/other\n"
        "    rehearsal:\n"
        "      manifest: rehearsals/other.yaml\n",
        encoding="utf-8",
    )
    code, first = _run(capsys, state, manifest, checkout, "--refresh")
    assert code == 0, first
    mainline_seed = first["phases"][0]["milestone_id"]
    # The checkout moves past the integration head; a lane saves there.
    (checkout / "scripts" / "seed.sh").write_text(SEED + "\n# lane change\n")
    _commit(checkout, "lane", mainline=False)
    code, lanerun = _run(capsys, state, manifest, checkout)
    assert code == 0, lanerun
    lane_seed = lanerun["phases"][0]["milestone_id"]

    code, pruned = _cli(capsys, state, "milestones", "prune", "--all")

    assert code == 1, pruned
    by_name = {item["manifest"]: item for item in pruned["manifests"]}
    assert by_name["other-run"]["refused"] == "rehearsal_checkout_missing"
    assert by_name["other-run"]["refusal"]["code"] == "rehearsal_checkout_missing"
    demo = by_name[NAME]
    assert demo["keyed_against"] == "origin/main"
    assert [drop["milestone_id"] for drop in demo["dropped"]] == [lane_seed]
    states = {row[0]: row[3] for row in _milestone_rows(state)}
    assert states[mainline_seed] == "ready"
    assert states[first["green"]] == "ready"
    assert states[lane_seed] == "gone"


# -- INFRA-605 pre-submit critique: findings 1-4 ----------------------------------


def _write_projects(
    tmp_path: Path, checkout: Path, *, other_manifest: str = "rehearsals/other.yaml"
) -> None:
    """``demo`` (this checkout, ENG) and ``other`` (OPS) with rehearsals."""

    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "policies.yaml").write_text("mode: observe\n")
    (tmp_path / "config" / "projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {checkout}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n"
        "    rehearsal:\n"
        "      manifest: rehearsals/demo.yaml\n"
        "  other:\n"
        "    linear_team: OPS\n"
        f"    repo_path: {checkout}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/other\n"
        "    rehearsal:\n"
        f"      manifest: {other_manifest}\n",
        encoding="utf-8",
    )


def test_a_milestone_built_beside_gitignored_files_survives_prune_all(
    capsys: pytest.CaptureFixture[str],
    env: dict[str, Path],
    state: Path,
    manifest: Path,
    checkout: Path,
    tmp_path: Path,
) -> None:
    # seed keys on the whole scripts/ directory, where a gitignored build
    # output lives (PR2's generated Prisma client under its src input).
    manifest.write_text(
        manifest.read_text().replace(
            "inputs: {tree: [scripts/seed.sh], append_only: [migs]}",
            "inputs: {tree: [scripts], append_only: [migs]}",
        )
    )
    (checkout / ".gitignore").write_text("scripts/generated/\n")
    _commit(checkout, "ignore generated output")
    (checkout / "scripts" / "generated").mkdir()
    (checkout / "scripts" / "generated" / "client.js").write_text("// v1\n")
    code, first = _run(capsys, state, manifest, checkout, "--refresh")
    assert code == 0, first
    # Regenerating the ignored output moves no key.
    (checkout / "scripts" / "generated" / "client.js").write_text("// v2\n")
    code, plan = _cli(capsys, state, "plan", ISSUE, "--manifest", str(manifest),
                      "--checkout", str(checkout))
    assert code == 0, plan
    assert plan["verdict"] == "green_current"
    other = tmp_path / "rehearsals" / "other.yaml"
    other.write_text(manifest.read_text().replace(f"name: {NAME}", "name: other-run"))
    _write_projects(tmp_path, checkout)

    code, pruned = _cli(capsys, state, "milestones", "prune", "--all")

    assert code == 0, pruned
    demo = next(item for item in pruned["manifests"] if item["manifest"] == NAME)
    assert demo["keyed_against"] == "origin/main"
    assert demo["dropped"] == []
    states = {row[0]: row[3] for row in _milestone_rows(state)}
    assert states[first["phases"][0]["milestone_id"]] == "ready"
    assert states[first["green"]] == "ready"


def test_refresh_off_the_integration_head_refuses_and_writes_nothing(
    capsys: pytest.CaptureFixture[str],
    env: dict[str, Path],
    state: Path,
    manifest: Path,
    checkout: Path,
    store_root: Path,
) -> None:
    code, first = _run(capsys, state, manifest, checkout, "--refresh")
    assert code == 0, first
    # The lane moves ahead of origin/main.
    (checkout / "scripts" / "seed.sh").write_text(SEED + "\n# lane change\n")
    _commit(checkout, "lane", mainline=False)
    before = _everything(state, store_root)
    markers = _markers(env)

    code, refused = _run(capsys, state, manifest, checkout, "--refresh")

    assert code == 1
    assert refused["refused"] == "rehearsal_refresh_not_integration_head"
    assert refused["refusal"]["code"] == "rehearsal_refresh_not_integration_head"
    assert _everything(state, store_root) == before
    assert _markers(env) == markers
    assert [row[1] for row in _run_rows(state)] == ["succeeded"]
    greens = [row for row in _milestone_rows(state) if row[1] == "green"]
    assert [(row[0], row[3]) for row in greens] == [(first["green"], "ready")]


def _whole_rows(state_dir: Path, table: str) -> list[tuple[Any, ...]]:
    return _rows(state_dir, f"SELECT * FROM {table} ORDER BY rowid")


@pytest.mark.parametrize("dirt", ["untracked", "tracked"])
def test_refresh_in_a_dirty_checkout_at_the_integration_head_refuses(
    capsys: pytest.CaptureFixture[str],
    env: dict[str, Path],
    state: Path,
    manifest: Path,
    checkout: Path,
    store_root: Path,
    dirt: str,
) -> None:
    code, first = _run(capsys, state, manifest, checkout, "--refresh")
    assert code == 0, first
    # HEAD is still origin/main; only the working tree moved.
    assert _git(checkout, "rev-parse", "HEAD") == _git(
        checkout, "rev-parse", "origin/main"
    )
    if dirt == "untracked":
        (checkout / "scripts" / "notes.txt").write_text("local\n")
        named = "scripts/notes.txt"
    else:
        (checkout / "scripts" / "grow.sh").write_text(GROW + "# local edit\n")
        named = "scripts/grow.sh"
    ledger = {
        table: _whole_rows(state, table)
        for table in ("rehearsal_milestones", "rehearsal_runs", "events")
    }
    before = _everything(state, store_root)
    markers = _markers(env)

    code, refused = _run(capsys, state, manifest, checkout, "--refresh")

    assert code == 1
    assert refused["refused"] == "rehearsal_refresh_not_integration_head"
    assert refused["refusal"]["code"] == "rehearsal_refresh_not_integration_head"
    assert named in refused["detail"]
    assert "run_id" not in refused
    assert {
        table: _whole_rows(state, table) for table in ledger
    } == ledger
    assert _everything(state, store_root) == before
    assert _markers(env) == markers
    greens = [row for row in _milestone_rows(state) if row[1] == "green"]
    assert [(row[0], row[3]) for row in greens] == [(first["green"], "ready")]


def _receipt(payload: dict[str, Any]) -> dict[str, Any]:
    return json.loads(Path(payload["receipt"]).read_text())["document"]


def test_a_receipt_says_whether_the_checkout_was_dirty(
    capsys: pytest.CaptureFixture[str],
    env: dict[str, Path],
    state: Path,
    manifest: Path,
    checkout: Path,
) -> None:
    code, refresh = _run(capsys, state, manifest, checkout, "--refresh")
    assert code == 0, refresh
    assert _receipt(refresh)["dirty"] is False

    (checkout / "scripts" / "check.sh").write_text(CHECK.format(version="v2"))
    _commit(checkout, "lane", mainline=False)
    code, clean = _run(capsys, state, manifest, checkout)
    assert code == 0, clean
    assert _receipt(clean)["dirty"] is False

    (checkout / "scripts" / "check.sh").write_text(CHECK.format(version="v3"))
    (checkout / "scratch.txt").write_text("untracked\n")
    code, dirty = _run(capsys, state, manifest, checkout)
    assert code == 0, dirty
    document = _receipt(dirty)
    assert document["dirty"] is True
    # The signature covers the flag: the receipt still verifies.
    code, status = _cli(
        capsys, state, "status", ISSUE, "--manifest", str(manifest),
        "--checkout", str(checkout),
    )
    assert code == 0, status
    assert status["receipt"]["valid"] is True
    assert status["receipt"]["dirty"] is True


def test_a_lane_no_resume_never_moves_the_registered_base(
    capsys: pytest.CaptureFixture[str],
    env: dict[str, Path],
    state: Path,
    manifest: Path,
    checkout: Path,
    base_db: Path,
    store_root: Path,
) -> None:
    code, first = _run(capsys, state, manifest, checkout, "--refresh")
    assert code == 0, first
    sidecars = _base_sidecars(store_root)
    connection = sqlite3.connect(base_db)
    connection.execute("INSERT INTO base_marker VALUES (1)")
    connection.commit()
    connection.close()

    code, lane = _cli(capsys, state, "run", "ENG-700", "--manifest",
                      str(manifest), "--checkout", str(checkout), "--no-resume")

    assert code == 0, lane
    assert lane["plan_verdict"] == "full"
    assert lane["green"] is None
    # The lane's live copy was its own: no new capture, none current.
    assert _base_sidecars(store_root) == sidecars
    assert not any(name.startswith("lane_") for name in _tree(store_root))
    code, plan = _cli(capsys, state, "plan", ISSUE, "--manifest", str(manifest),
                      "--checkout", str(checkout))
    assert code == 0, plan
    assert plan["verdict"] == "green_current"


def test_a_base_that_vanishes_before_restore_is_picked_again(
    capsys: pytest.CaptureFixture[str],
    env: dict[str, Path],
    state: Path,
    manifest: Path,
    checkout: Path,
    base_db: Path,
    store_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code, first = _run(capsys, state, manifest, checkout, "--refresh")
    assert code == 0, first
    (old_key,) = _base_sidecars(store_root)
    connection = sqlite3.connect(base_db)
    connection.execute("INSERT INTO base_marker VALUES (1)")
    connection.commit()
    connection.close()
    real = milestone_store.SqliteFileStore.restore_base
    calls: list[str] = []

    def refresh_lands_first(
        self: milestone_store.SqliteFileStore, *, base_digest: str, working: Any
    ) -> None:
        calls.append(base_digest)
        if len(calls) == 1:
            # A concurrent refresh registers a new capture and drops ours.
            self.capture_base(base_db)
            self.drop_base(base_digest)
        real(self, base_digest=base_digest, working=working)

    monkeypatch.setattr(
        milestone_store.SqliteFileStore, "restore_base", refresh_lands_first
    )
    # A lane whose first phase changed plans full from the registered base.
    lane_tree = tmp_path / "lane-ENG-700"
    subprocess.run(["git", "clone", "-q", str(checkout), str(lane_tree)],
                   check=True)
    (lane_tree / "scripts" / "seed.sh").write_text(SEED + "\n# lane change\n")
    _commit(lane_tree, "lane", mainline=False)

    code, lane = _cli(capsys, state, "run", "ENG-700", "--manifest",
                      str(manifest), "--checkout", str(lane_tree))

    assert code == 0, lane
    assert lane["replanned"] is True
    (new_key,) = _base_sidecars(store_root)
    assert calls == [old_key, new_key]
    assert _run_rows(state)[-1][1:3] == ("succeeded", "pass")


def test_prune_all_prunes_the_rest_when_one_manifest_is_missing(
    capsys: pytest.CaptureFixture[str],
    env: dict[str, Path],
    state: Path,
    manifest: Path,
    checkout: Path,
    store_root: Path,
    tmp_path: Path,
) -> None:
    _write_projects(tmp_path, checkout, other_manifest="rehearsals/absent.yaml")
    code, first = _run(capsys, state, manifest, checkout, "--refresh")
    assert code == 0, first
    (store_root / ".tmp_milestone_01_deadbeef.sqlite").write_bytes(b"half")

    code, pruned = _cli(capsys, state, "milestones", "prune", "--all")

    assert code == 1, pruned
    assert len(pruned["manifests"]) == 2
    by_project = {item["project_key"]: item for item in pruned["manifests"]}
    assert by_project["other"]["refused"] == "rehearsal_manifest_missing"
    assert [drop["milestone_id"] for drop in by_project["demo"]["dropped"]] == [
        ".tmp_milestone_01_deadbeef.sqlite"
    ]
    assert not (store_root / ".tmp_milestone_01_deadbeef.sqlite").exists()


def test_prune_all_with_a_checkout_is_a_usage_error(
    capsys: pytest.CaptureFixture[str],
    state: Path,
    checkout: Path,
    tmp_path: Path,
) -> None:
    _write_projects(tmp_path, checkout)
    before = _state_fingerprint(state)

    code = main(_argv(state, "milestones", "prune", "--all", "--checkout",
                      str(checkout)))

    assert code == 2
    assert "usage error" in capsys.readouterr().err
    assert _state_fingerprint(state) == before


def test_prune_streams_the_integration_head_into_the_keying_tree(
    checkout: Path,
) -> None:
    from hermes_orchestrator import rehearsal_cli

    with rehearsal_cli._keying_tree(checkout, "origin/main") as tree:
        assert (tree / "scripts" / "seed.sh").read_text() == SEED
        assert not (tree / ".git").exists()
    from hermes_orchestrator.rehearsal_manifest import RehearsalRefused

    with pytest.raises(RehearsalRefused) as caught:
        rehearsal_cli._export_tree(checkout, "0" * 40, checkout.parent / "x",
                                   label="nowhere")
    assert caught.value.code == "rehearsal_checkout_missing"


# -- INFRA-605 pre-submit critique: findings 5-9 ----------------------------------


def _store_lock_held(state_dir: Path, store_root: Path) -> bool:
    """A non-blocking probe of the store lock from another open file."""

    from hermes_orchestrator import rehearsal_cli

    store = milestone_store.SqliteFileStore(store_root)
    with rehearsal_cli._flock(
        rehearsal_cli._store_lock(state_dir, store), blocking=False
    ) as acquired:
        return not acquired


def test_a_run_reconciles_under_the_store_lock(
    capsys: pytest.CaptureFixture[str],
    env: dict[str, Path],
    state: Path,
    manifest: Path,
    checkout: Path,
    store_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hermes_orchestrator import rehearsal_cli

    real = rehearsal_cli.reconcile
    held: list[bool] = []

    def probe(*args: Any, **kwargs: Any) -> Any:
        held.append(_store_lock_held(state, store_root))
        return real(*args, **kwargs)

    monkeypatch.setattr(rehearsal_cli, "reconcile", probe)

    code, payload = _run(capsys, state, manifest, checkout)

    assert code == 0, payload
    assert held == [True]


def test_a_milestone_dropped_mid_restore_replans_instead_of_crashing(
    capsys: pytest.CaptureFixture[str],
    env: dict[str, Path],
    state: Path,
    manifest: Path,
    checkout: Path,
    store_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code, first = _run(capsys, state, manifest, checkout, "--refresh")
    assert code == 0, first
    (checkout / "scripts" / "check.sh").write_text(CHECK.format(version="v2"))
    _commit(checkout, "phase 3 changes")
    real = milestone_store._clone_file
    held: list[bool] = []

    def drop_then_clone(source: Path, target: Path) -> None:
        if source.name.startswith("milestone_"):
            held.append(_store_lock_held(state, store_root))
            source.unlink()
        real(source, target)

    monkeypatch.setattr(milestone_store, "_clone_file", drop_then_clone)

    code, replanned = _run(capsys, state, manifest, checkout, "--refresh")

    assert code == 0, replanned
    assert held == [True]  # the restore reads the store under its lock
    assert replanned["replanned"] is True
    assert replanned["resumed_from"] is None
    assert _run_rows(state)[-1][1:] == ("succeeded", "pass", None)
    assert _markers(env).count("seed") == 2


def test_prune_abandons_dead_runs_and_drops_their_working_copies(
    capsys: pytest.CaptureFixture[str],
    env: dict[str, Path],
    state: Path,
    manifest: Path,
    checkout: Path,
    store_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code, first = _run(capsys, state, manifest, checkout, "--refresh")
    assert code == 0, first
    mainline = tmp_path / "mainline"
    subprocess.run(["git", "clone", "-q", str(checkout), str(mainline)],
                   check=True)
    # ENG-701 fails a phase and keeps its working copy.
    (checkout / "scripts" / "check.sh").write_text(CHECK.format(version="v2"))
    _commit(checkout, "phase 3 changes", mainline=False)
    env["FAIL_FLAG"].write_text("fail")
    code, failed = _cli(capsys, state, "run", "ENG-701", "--manifest",
                        str(manifest), "--checkout", str(checkout))
    assert code == 1, failed
    env["FAIL_FLAG"].unlink()
    # ENG-702 dies mid-run: its row stays running and pins its resume point.
    from hermes_orchestrator import rehearsal_cli

    def killed(*args: Any, **kwargs: Any) -> int:
        raise RuntimeError("killed mid-phase")

    monkeypatch.setattr(rehearsal_cli._Run, "command", killed)
    with pytest.raises(RuntimeError, match="killed"):
        main(_argv(state, "run", "ENG-702", "--manifest", str(manifest),
                   "--checkout", str(checkout)))
    capsys.readouterr()
    monkeypatch.undo()
    runs = {row[0]: row[1] for row in _run_rows(state)}
    dead = next(run_id for run_id, value in runs.items() if value == "running")
    assert {f"lane_{failed['run_id']}", f"lane_{dead}"} <= {
        name.split("/", 1)[0] for name in _tree(store_root)
    }
    # Merge reclaimed the issue worktree: `run --clean` can no longer key it.
    import shutil

    shutil.rmtree(checkout)

    code, dry = _cli(capsys, state, "milestones", "prune", "--manifest",
                     str(manifest), "--checkout", str(mainline), "--dry-run")
    assert code == 0, dry
    assert dry["manifests"][0]["would_abandon"] == [dead]
    assert _rows(state, "SELECT state FROM rehearsal_runs WHERE run_id = ?",
                 dead) == [("running",)]

    code, pruned = _cli(capsys, state, "milestones", "prune", "--manifest",
                        str(manifest), "--checkout", str(mainline))

    assert code == 0, pruned
    (item,) = pruned["manifests"]
    assert item["abandoned"] == [dead]
    assert sorted(item["dropped_working"]) == sorted([failed["run_id"], dead])
    assert not any(name.startswith("lane_") for name in _tree(store_root))
    assert _rows(state, "SELECT state FROM rehearsal_runs WHERE run_id = ?",
                 dead) == [("abandoned",)]
    assert "rehearsal.run_abandoned" in _events(state)


def test_a_refresh_whose_green_is_not_saved_fails(
    capsys: pytest.CaptureFixture[str],
    env: dict[str, Path],
    state: Path,
    manifest: Path,
    checkout: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    from hermes_orchestrator import rehearsal_cli

    code, first = _run(capsys, state, manifest, checkout, "--refresh")
    assert code == 0, first
    (checkout / "scripts" / "check.sh").write_text(CHECK.format(version="v2"))
    _commit(checkout, "phase 3 changes")
    real = rehearsal_cli._retention

    def over_budget(*args: Any, **kwargs: Any) -> Any:
        plan = real(*args, **kwargs)
        if kwargs.get("new_size_bytes") is None:
            return plan
        # Resuming from seed, the only save left is the green.
        return replace(plan, save_allowed=False, skip_reason="over_budget")

    monkeypatch.setattr(rehearsal_cli, "_retention", over_budget)

    code, refresh = _run(capsys, state, manifest, checkout, "--refresh")

    assert code == 1, refresh
    assert refresh["verdict"] == "green_not_saved"
    assert refresh["green"] is None
    assert refresh["receipt"] is None
    assert _run_rows(state)[-1][1:3] == ("failed", "green_not_saved")
    assert _events(state)[-2:] == [
        "rehearsal.milestone_skipped",
        "rehearsal.run_failed",
    ]
    greens = [row for row in _milestone_rows(state) if row[1] == "green"]
    assert [row[0] for row in greens] == [first["green"]]
    monkeypatch.undo()
    code, plan = _cli(capsys, state, "plan", ISSUE, "--manifest", str(manifest),
                      "--checkout", str(checkout))
    assert code == 0, plan
    assert plan["verdict"] == "resume"


def test_a_crash_between_the_green_file_and_its_commit_is_replayed(
    capsys: pytest.CaptureFixture[str],
    env: dict[str, Path],
    state: Path,
    manifest: Path,
    checkout: Path,
    store_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # grow is a milestone too, so a replay has only the final phase left.
    manifest.write_text(
        manifest.read_text().replace(
            "    cost: 40\n  - name: check",
            "    cost: 40\n    milestone: true\n  - name: check",
        )
    )
    real = milestone_store.record_milestone

    def crash_on_green(*args: Any, **kwargs: Any) -> None:
        if kwargs.get("kind") == "green":
            raise RuntimeError("killed between the green file and its commit")
        real(*args, **kwargs)

    monkeypatch.setattr(milestone_store, "record_milestone", crash_on_green)
    with pytest.raises(RuntimeError, match="killed"):
        main(_argv(state, "run", ISSUE, "--manifest", str(manifest),
                   "--checkout", str(checkout), "--refresh"))
    capsys.readouterr()
    assert [row[1] for row in _milestone_rows(state)] == ["milestone", "milestone"]
    finals = [name for name in _tree(store_root) if name.startswith("milestone_02_")]
    assert len(finals) == 2  # the green's .sqlite and .meta.json
    assert [row[1] for row in _run_rows(state)] == ["running"]
    monkeypatch.setattr(milestone_store, "record_milestone", real)

    code, replay = _run(capsys, state, manifest, checkout, "--refresh")

    assert code == 0, replay
    assert replay["resumed_from"]["phase_index"] == 1
    assert [phase["name"] for phase in replay["phases"]] == ["check"]
    assert _markers(env) == ["seed", "grow", "check-v1", "check-v1"]
    greens = [row for row in _milestone_rows(state) if row[1] == "green"]
    assert [(row[3], row[5]) for row in greens] == [("ready", replay["run_id"])]
    assert [row[1] for row in _run_rows(state)] == ["abandoned", "succeeded"]
    assert sorted(
        name for name in _tree(store_root) if name.startswith("milestone_02_")
    ) == sorted(finals)
