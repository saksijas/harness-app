"""035: the suite runs in parallel (pytest-xdist), so every worker must collect
the same test ids, and every worker gets its own world.

(1) xdist refuses a run when two workers collect different ids: an id built
    from a function's repr (`<function f at 0x...>`) or a set's order changes
    per process. Two collections under different hash seeds must agree.
(2) Each worker has its own HOME, TMPDIR and XDG dirs under the session's
    basetemp (tests/conftest.py `_per_worker_world`), so two workers never
    share `~/.switchboard`, `~/.crew`, a cache or a scratch file.
"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parents[1]


def _collect(seed: str) -> list[str]:
    env = {**os.environ, "PYTHONHASHSEED": seed}
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q",
         "-p", "no:cacheprovider", "-p", "no:xdist", "tests"],
        cwd=PROJECT, env=env, capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert out.returncode == 0, out.stdout[-2000:] + out.stderr[-2000:]
    return [line for line in out.stdout.splitlines() if "::" in line]


def test_every_worker_collects_the_same_ids():  # (1)
    first, second = _collect("1"), _collect("2")
    assert len(first) > 1000
    assert [i for i in first if " at 0x" in i] == []
    assert sorted(set(first) ^ set(second)) == []


def test_each_worker_has_its_own_home_and_tmp(worker_id):  # (2)
    world = Path(os.environ["SWITCHBOARD_TEST_WORLD"])
    assert world.name.startswith(f"sbt-{worker_id}-")
    home = Path(os.environ["HOME"])
    assert home == world / "home"
    assert Path.home() == home
    assert Path(tempfile.gettempdir()) == world / "tmp"
    for name in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME",
                 "XDG_STATE_HOME"):  # fmt: skip
        assert Path(os.environ[name]).is_relative_to(home)
    assert os.environ["SWITCHBOARD_TEST_WORKER"] == worker_id
    # git sees CI's global config, never the operator's
    name = subprocess.run(
        ["git", "config", "--global", "user.email"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()  # fmt: skip
    assert name == "ci@example.invalid"


REPORT = "SB_035_WORLD_REPORT"


@pytest.mark.parametrize("n", range(8))
def test_report_world(n, worker_id):
    """Writes this worker's world to $SB_035_REPORT (only when it is set)."""
    report = os.environ.get(REPORT)
    if not report:
        pytest.skip("only inside test_two_workers_never_share_a_world")
    with open(report, "a") as f:
        f.write(f"{worker_id} {os.environ['HOME']} {tempfile.gettempdir()}\n")


def test_two_workers_never_share_a_world(tmp_path):
    report = tmp_path / "worlds.txt"
    env = {**os.environ, REPORT: str(report)}
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
         "-n", "2", "--dist", "load",
         "tests/test_035_parallel.py::test_report_world"],
        cwd=PROJECT, env=env, capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert out.returncode == 0, out.stdout[-2000:]
    rows = {tuple(line.split()) for line in report.read_text().splitlines()}
    by_worker = {w: (home, tmp) for w, home, tmp in rows}
    assert sorted(by_worker) == ["gw0", "gw1"]
    assert len(rows) == 2  # one world per worker, stable for its whole run
    homes = {home for home, _ in by_worker.values()}
    tmps = {tmp for _, tmp in by_worker.values()}
    assert len(homes) == 2 and len(tmps) == 2
    assert os.environ["HOME"] not in homes  # nor this process's world
    for home in homes:
        assert not Path(home).exists()  # removed when the worker ends


@pytest.fixture
def worker_id(request) -> str:
    """xdist's id (`gw0`, ...), `master` when serial."""
    return getattr(request.config, "workerinput", {}).get("workerid", "master")
