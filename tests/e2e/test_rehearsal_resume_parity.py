"""INFRA-605 scenario: a resumed rehearsal gives the verdict a full run gives.

The property the issue exists for, proven through the real entry point
(``tools rehearse run``) on a ``sqlite-file`` manifest:

    rehearse run --refresh     -> full run on the integration head; pins
                                  milestones after ``seed`` and ``grow``
    (lane) add migration 002 and change ``shape`` (after the milestones)
    rehearse run               -> resumes from ``grow``: applies the 002
                                  tail, runs ``shape`` and ``check`` only
    rehearse run --no-resume   -> the same checkout from the base: every
                                  phase, the same verdict

and the variant where the changed ``shape`` fails: both runs fail at
``shape``. Each phase is an ``sh`` script that appends a marker line to
``$MARKERS`` and writes tables into the working copy
(``$REHEARSAL_DATABASE``); ``check`` (final) asserts the base, every
phase's table and every migration are there, so a resumed run proves it
restored the milestone and applied the tail.

The scenario writes ``rehearsal-resume-parity.e2e.json`` (and the
failing variant ``rehearsal-resume-parity-failing.e2e.json``); a second
run yields the identical digest.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.harness import E2EHarness, git

ISSUE = "ENG-605"

APPLY = """\
echo apply >> "$MARKERS"
for file in migrations/*.sql; do
  "$PY" -c "import os, sqlite3, sys; \
c = sqlite3.connect(os.environ['REHEARSAL_DATABASE']); \
c.execute('CREATE TABLE IF NOT EXISTS applied(name PRIMARY KEY)'); \
c.execute('INSERT OR IGNORE INTO applied VALUES (?)', (sys.argv[1],)); \
c.commit()" "$(basename "$file")"
done
"""
SEED = """\
echo seed >> "$MARKERS"
sh scripts/apply.sh
"$PY" -c "import os, sqlite3; c = sqlite3.connect(os.environ['REHEARSAL_DATABASE']); \
c.execute('CREATE TABLE seeded(x)'); c.commit()"
"""
GROW = """\
echo grow >> "$MARKERS"
"$PY" -c "import os, sqlite3; c = sqlite3.connect(os.environ['REHEARSAL_DATABASE']); \
c.execute('CREATE TABLE grown(x)'); c.commit()"
"""
SHAPE = """\
echo shape-{version} >> "$MARKERS"
"$PY" -c "import os, sqlite3; c = sqlite3.connect(os.environ['REHEARSAL_DATABASE']); \
c.execute('CREATE TABLE shaped_{version}(x)'); c.commit()"
"""
SHAPE_FAILING = """\
echo shape-broken >> "$MARKERS"
exit 3
"""
CHECK = """\
echo check >> "$MARKERS"
"$PY" -c "import glob, os, sqlite3; \
c = sqlite3.connect(os.environ['REHEARSAL_DATABASE']); \
tables = {r[0] for r in c.execute('SELECT name FROM sqlite_master')}; \
assert {'base_marker', 'seeded', 'grown'} <= tables, tables; \
assert any(t.startswith('shaped_') for t in tables), tables; \
names = sorted(os.path.basename(p) for p in glob.glob('migrations/*.sql')); \
assert [r[0] for r in c.execute('SELECT name FROM applied ORDER BY name')] == names"
"""


def _manifest(root: Path) -> Path:
    path = root / "rehearsals" / "demo.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(
        "\n".join(
            [
                "version: 1",
                "name: parity-demo",
                "store: {backend: sqlite-file, namespace: parity, "
                f"root: {root / 'milestones'}}}",
                f"base: {{kind: live-copy, path: {root / 'live.db'}}}",
                "envelope:",
                "  tree: []",
                '  chain_key_version: "harness-rehearsal v1"',
                "append_only:",
                "  migs:",
                "    tree: migrations",
                "    apply: {argv: [sh, scripts/apply.sh]}",
                "budget: {max_total_gib: 1, min_free_gib: 0, keep_last: 5, "
                "full_run_estimate_seconds: 1280}",
                "phases:",
                "  - name: seed",
                "    argv: [sh, scripts/seed.sh]",
                "    inputs: {tree: [scripts/seed.sh, scripts/apply.sh], "
                "append_only: [migs]}",
                "    cost: 900",
                "    milestone: true",
                "  - name: grow",
                "    argv: [sh, scripts/grow.sh]",
                "    inputs: {tree: [scripts/grow.sh]}",
                "    cost: 300",
                "    milestone: true",
                "  - name: shape",
                "    argv: [sh, scripts/shape.sh]",
                "    inputs: {tree: [scripts/shape.sh]}",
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


def _checkout(root: Path) -> Path:
    """A git checkout at its integration head (``origin/main``)."""

    checkout = root / "rehearsal-checkout"
    (checkout / "scripts").mkdir(parents=True)
    (checkout / "migrations").mkdir()
    for name, text in {
        "apply.sh": APPLY,
        "seed.sh": SEED,
        "grow.sh": GROW,
        "shape.sh": SHAPE.format(version="v1"),
        "check.sh": CHECK,
    }.items():
        (checkout / "scripts" / name).write_text(text, encoding="utf-8")
    (checkout / "migrations" / "001_init.sql").write_text("-- init\n")
    git(checkout, "init", "-q", "-b", "main")
    git(checkout, "config", "user.email", "e2e@example.com")
    git(checkout, "config", "user.name", "E2E")
    git(checkout, "add", "-A")
    git(checkout, "commit", "-q", "-m", "base")
    git(checkout, "update-ref", "refs/remotes/origin/main", "HEAD")
    return checkout


def _live_base(root: Path) -> None:
    connection = sqlite3.connect(root / "live.db")
    connection.execute("CREATE TABLE base_marker(x)")
    connection.commit()
    connection.close()


def _markers(root: Path) -> list[str]:
    path = root / "markers.txt"
    return path.read_text().split() if path.exists() else []


def _rehearse(
    e2e: E2EHarness, manifest: Path, checkout: Path, *extra: str, step: str
) -> dict[str, Any]:
    run = e2e.run_cli(
        "tools",
        "rehearse",
        "run",
        ISSUE,
        "--manifest",
        str(manifest),
        "--checkout",
        str(checkout),
        *extra,
        "--json",
        step=step,
    )
    assert isinstance(run.json, dict), run.output
    return {"exit_code": run.exit_code, **run.json}


def _outcome(payload: dict[str, Any]) -> tuple[int, str, str | None]:
    """A run's verdict: exit code, verdict and the phase it failed at."""

    failed = [
        phase["name"] for phase in payload["phases"] if phase["exit_code"] != 0
    ]
    return payload["exit_code"], payload["verdict"], failed[0] if failed else None


def drive_parity(
    e2e: E2EHarness, monkeypatch: pytest.MonkeyPatch, *, failing: bool
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Refresh, change the lane, then run it resumed and ``--no-resume``;
    returns ``(resumed, full)``."""

    root = e2e.root
    monkeypatch.setenv("MARKERS", str(root / "markers.txt"))
    monkeypatch.setenv("PY", sys.executable)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "e2e-rehearsal-seat")
    _live_base(root)
    manifest = _manifest(root)
    checkout = _checkout(root)
    e2e.mark("arrange-rehearsal", detail="sqlite-file manifest, checkout, live base")

    refresh = _rehearse(e2e, manifest, checkout, "--refresh", step="rehearse-refresh")
    assert _outcome(refresh) == (0, "pass", None), refresh
    assert refresh["plan_verdict"] == "full"
    assert [phase["name"] for phase in refresh["phases"]] == [
        "seed",
        "grow",
        "shape",
        "check",
    ]
    pinned = {
        phase["name"]: phase["milestone_id"]
        for phase in refresh["phases"]
        if phase.get("milestone_id")
    }
    assert set(pinned) == {"seed", "grow"}
    for name, milestone_id in pinned.items():
        e2e.alias(milestone_id, f"<milestone:{name}>")
    e2e.alias(refresh["run_id"], "<run:refresh>")

    # The lane: an append-only migration, and a change to a phase after
    # the last milestone.
    (checkout / "migrations" / "002_rates.sql").write_text("-- rates\n")
    (checkout / "scripts" / "shape.sh").write_text(
        SHAPE_FAILING if failing else SHAPE.format(version="v2"), encoding="utf-8"
    )
    git(checkout, "add", "-A")
    git(checkout, "commit", "-q", "-m", "lane: migration 002 and a new shape")
    before_lane = len(_markers(root))
    e2e.mark("lane-change", detail="add migrations/002_rates.sql; edit shape.sh")

    resumed = _rehearse(e2e, manifest, checkout, step="rehearse-resumed")
    resumed_markers = _markers(root)[before_lane:]
    full = _rehearse(e2e, manifest, checkout, "--no-resume", step="rehearse-full")
    full_markers = _markers(root)[before_lane + len(resumed_markers) :]
    for payload, label in ((resumed, "resumed"), (full, "full")):
        e2e.alias(payload["run_id"], f"<run:{label}>")
    e2e.mark(
        "compare",
        detail=(
            f"resumed {_outcome(resumed)} from "
            f"{(resumed['resumed_from'] or {}).get('phase_name')} ran "
            f"{resumed_markers}; full {_outcome(full)} ran {full_markers}"
        ),
    )
    resumed["markers"], full["markers"] = resumed_markers, full_markers
    return resumed, full


def _assert_parity(
    resumed: dict[str, Any], full: dict[str, Any], *, failing: bool
) -> None:
    expected = (1, "phase_failed", "shape") if failing else (0, "pass", None)
    assert _outcome(resumed) == _outcome(full) == expected, (resumed, full)

    # The resumed run: from the ``grow`` milestone (before the changed
    # phase), the 002 tail applied, the earlier phases skipped.
    assert resumed["plan_verdict"] == "resume"
    assert resumed["resumed_from"]["phase_name"] == "grow"
    assert resumed["resumed_from"]["phase_index"] == 1
    assert resumed["tails"] == {"migs": ["002_rates.sql"]}
    assert isinstance(resumed["wall_seconds"], float)
    assert resumed["estimated_full_seconds"] == 1280
    ran = [phase["name"] for phase in resumed["phases"]]
    assert ran == (
        ["append-only-tail", "shape"]
        if failing
        else ["append-only-tail", "shape", "check"]
    )
    assert "seed" not in resumed["markers"] and "grow" not in resumed["markers"]
    assert resumed["markers"][0] == "apply"

    # The full run: the same checkout from the base, every phase.
    assert full["plan_verdict"] == "full"
    assert full["resumed_from"] is None
    assert [phase["name"] for phase in full["phases"]] == (
        ["seed", "grow", "shape"] if failing else ["seed", "grow", "shape", "check"]
    )
    assert full["markers"][:3] == ["seed", "apply", "grow"]
    if failing:
        assert resumed["receipt"] is None and full["receipt"] is None
        assert resumed["working"] and full["working"]
    else:
        for payload in (resumed, full):
            receipt = json.loads(Path(payload["receipt"]).read_text())["document"]
            assert receipt["verdict"] == "pass"
            assert receipt["mode"] == "lane"
            assert receipt["dirty"] is False


@pytest.mark.parametrize("failing", [False, True], ids=["passing", "failing"])
def test_a_resumed_run_gives_the_verdict_of_a_no_resume_run(
    e2e: E2EHarness, monkeypatch: pytest.MonkeyPatch, failing: bool
) -> None:
    resumed, full = drive_parity(e2e, monkeypatch, failing=failing)
    _assert_parity(resumed, full, failing=failing)

    name = "rehearsal-resume-parity" + ("-failing" if failing else "")
    path = e2e.write_artifact(name)
    written = json.loads(path.read_text(encoding="utf-8"))
    assert written == json.loads(json.dumps(e2e.artifact(), default=str))
    steps = [entry["step"] for entry in written["steps"]]
    assert steps == [
        "arrange-rehearsal",
        "rehearse-refresh",
        "lane-change",
        "rehearse-resumed",
        "rehearse-full",
        "compare",
    ]
    cli = {entry["step"]: entry for entry in written["steps"] if entry["kind"] == "cli"}
    assert cli["rehearse-refresh"]["exit_code"] == 0
    assert (
        cli["rehearse-resumed"]["exit_code"]
        == cli["rehearse-full"]["exit_code"]
        == (1 if failing else 0)
    )
    assert all(entry["refusal_code"] is None for entry in cli.values())
    # Each lane run leaves exactly one finished run row, the same in both.
    finished = (
        {"state": "failed", "verdict": "phase_failed"}
        if failing
        else {"state": "succeeded", "verdict": "pass"}
    )
    for step in ("rehearse-resumed", "rehearse-full"):
        runs = cli[step]["db_diff"]["rehearsal_runs"]
        assert runs["inserted"] == [finished], (step, runs)


@pytest.mark.parametrize("failing", [False, True], ids=["passing", "failing"])
def test_rehearsal_resume_parity_artifact_is_deterministic(
    e2e_factory: Callable[[str], E2EHarness],
    monkeypatch: pytest.MonkeyPatch,
    failing: bool,
) -> None:
    name = "rehearsal-resume-parity" + ("-failing" if failing else "")
    first = e2e_factory("first")
    drive_parity(first, monkeypatch, failing=failing)
    first_path = first.write_artifact(name)

    second = e2e_factory("second")
    drive_parity(second, monkeypatch, failing=failing)
    second_path = second.write_artifact(name)

    assert first.artifact()["digest"] == second.artifact()["digest"]
    assert first_path.read_bytes() == second_path.read_bytes()
