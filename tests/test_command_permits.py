"""Tests for host-wide, command-lifetime permits (INFRA-215)."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from hermes_orchestrator.command_permits import (
    CommandPermits,
    PermitTimeout,
)


def test_permit_dir_created_with_restrictive_mode(tmp_path):
    permit_dir = tmp_path / "nested" / "permits"
    CommandPermits(permit_dir)

    assert permit_dir.is_dir()
    assert stat.S_IMODE(permit_dir.stat().st_mode) == 0o700


def test_holder_round_trips_while_held(tmp_path):
    permits = CommandPermits(tmp_path / "permits")

    assert permits.holder("typecheck") is None

    with permits.acquire(
        "typecheck",
        session_id="abc-session",
        command=["tsc", "--noEmit"],
        timeout_seconds=1,
    ):
        held = permits.holder("typecheck")
        assert held is not None
        assert held.pid == os.getpid()
        assert held.session_id == "abc-session"
        assert held.command == ["tsc", "--noEmit"]
        assert held.stale is False
        assert held.host
        assert held.acquired_at

    assert permits.holder("typecheck") is None


def test_second_acquirer_waits_for_first_release(tmp_path):
    permits = CommandPermits(tmp_path / "permits")
    first_acquired = threading.Event()
    second_acquired = threading.Event()
    release_first = threading.Event()

    def hold_first() -> None:
        with permits.acquire(
            "typecheck", session_id="first", command=["a"], timeout_seconds=5
        ):
            first_acquired.set()
            release_first.wait(timeout=5)

    def try_second() -> None:
        with permits.acquire(
            "typecheck",
            session_id="second",
            command=["b"],
            timeout_seconds=5,
            poll_interval=0.02,
        ):
            second_acquired.set()

    holder_thread = threading.Thread(target=hold_first)
    holder_thread.start()
    assert first_acquired.wait(timeout=2)

    waiter_thread = threading.Thread(target=try_second)
    waiter_thread.start()

    # The permit is still held: the second acquirer must not succeed yet.
    assert not second_acquired.wait(timeout=0.2)

    release_first.set()
    holder_thread.join(timeout=2)

    # Now that the first has released, the second acquires promptly.
    assert second_acquired.wait(timeout=2)
    waiter_thread.join(timeout=2)


def test_permit_timeout_carries_holder_metadata(tmp_path):
    permits = CommandPermits(tmp_path / "permits")

    with (
        permits.acquire(
            "typecheck",
            session_id="holder-session",
            command=["tsc", "--noEmit"],
            timeout_seconds=2,
        ),
        pytest.raises(PermitTimeout) as exc_info,
        permits.acquire(
            "typecheck",
            session_id="waiter-session",
            command=["tsc"],
            timeout_seconds=0.2,
            poll_interval=0.02,
        ),
    ):
        pass  # pragma: no cover - never reached

    error = exc_info.value
    assert error.command_class == "typecheck"
    assert error.holder is not None
    assert error.holder.pid == os.getpid()
    assert error.holder.session_id == "holder-session"
    assert error.holder.command == ["tsc", "--noEmit"]

    # The permit is free again after the holder's `with` block exits.
    with permits.acquire(
        "typecheck", session_id="after", command=["x"], timeout_seconds=1
    ):
        pass


def test_stale_sidecar_is_reported_and_does_not_block_acquire(tmp_path):
    permit_dir = tmp_path / "permits"
    permits = CommandPermits(permit_dir, pid_alive=lambda pid: pid != 999999)

    sidecar = permit_dir / "typecheck.holder.json"
    sidecar.write_text(
        json.dumps(
            {
                "pid": 999999,
                "session_id": "dead-session",
                "command": ["tsc"],
                "acquired_at": "2026-01-01T00:00:00+00:00",
                "host": "somehost",
            }
        ),
        encoding="utf-8",
    )

    stale_holder = permits.holder("typecheck")
    assert stale_holder is not None
    assert stale_holder.stale is True
    assert stale_holder.pid == 999999

    # No process actually holds the flock, so a fresh acquire proceeds and
    # overwrites the stale sidecar promptly.
    with permits.acquire(
        "typecheck", session_id="fresh", command=["tsc"], timeout_seconds=1
    ):
        fresh_holder = permits.holder("typecheck")
        assert fresh_holder is not None
        assert fresh_holder.session_id == "fresh"
        assert fresh_holder.stale is False

    assert permits.holder("typecheck") is None


def test_run_returns_subprocess_exit_code_and_frees_permit(tmp_path):
    permits = CommandPermits(tmp_path / "permits")

    code = permits.run(
        "typecheck",
        [sys.executable, "-c", "import sys; sys.exit(3)"],
        session_id="run-session",
    )

    assert code == 3
    assert permits.holder("typecheck") is None

    with permits.acquire(
        "typecheck", session_id="after-run", command=["x"], timeout_seconds=1
    ):
        pass


def test_run_frees_permit_when_subprocess_raises(tmp_path):
    permits = CommandPermits(tmp_path / "permits")

    with pytest.raises(FileNotFoundError):
        permits.run(
            "typecheck",
            ["/no/such/executable-infra-215"],
            session_id="raises-session",
        )

    assert permits.holder("typecheck") is None

    with permits.acquire(
        "typecheck", session_id="after-raise", command=["x"], timeout_seconds=1
    ):
        pass


def test_run_reaps_wrapped_child_before_release_on_exception_during_wait(
    tmp_path, monkeypatch
):
    """INFRA-296 correction 4e219aa4 P6 reproduction: the move from
    ``subprocess.run`` to a bare ``Popen`` dropped its cleanup -- an
    exception raised while waiting (``KeyboardInterrupt``, or anything
    else) must terminate/kill and reap the wrapped child BEFORE the
    class permit's context manager releases it, never after. This
    proves the ORDER (via :func:`_terminate_and_reap` completing
    before :meth:`CommandPermits._release` runs), not just that both
    eventually happen."""

    import hermes_orchestrator.command_permits as command_permits_module

    permits = _fast_permits(tmp_path)
    order: list[str] = []
    original_terminate_and_reap = command_permits_module._terminate_and_reap
    original_release = CommandPermits._release

    def recording_terminate_and_reap(process, **kwargs):
        order.append("terminate_and_reap_start")
        original_terminate_and_reap(process, **kwargs)
        order.append("terminate_and_reap_done")

    def recording_release(self, *args, **kwargs):
        order.append("release")
        return original_release(self, *args, **kwargs)

    monkeypatch.setattr(
        command_permits_module, "_terminate_and_reap", recording_terminate_and_reap
    )
    monkeypatch.setattr(CommandPermits, "_release", recording_release)

    original_wait = subprocess.Popen.wait
    calls = {"n": 0}

    def flaky_wait(self, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise KeyboardInterrupt("simulated interrupt while waiting")
        return original_wait(self, *args, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "wait", flaky_wait)

    with pytest.raises(KeyboardInterrupt):
        permits.run(
            "typecheck",
            [sys.executable, "-c", "import time; time.sleep(30)"],
            session_id="s",
        )

    # INFRA-598 finding 1: a typecheck also takes a seat heavy slot, so
    # unwinding releases it too (the typecheck lock first, then the
    # seat slot) -- both still strictly after the reap completes.
    assert order == [
        "terminate_and_reap_start",
        "terminate_and_reap_done",
        "release",
        "release",
    ]
    assert permits.holder("typecheck") is None


def test_run_preserves_exit_code_evidence_for_normal_and_nonzero_exits(tmp_path):
    """INFRA-296 correction 4e219aa4 P6: the restored cleanup path must
    not disturb the ordinary (no-exception) case -- normal and
    nonzero exits still annotate ``exit_code`` and free the permit."""

    permits = _fast_permits(tmp_path)

    ok_code = permits.run(
        "typecheck", [sys.executable, "-c", "import sys; sys.exit(0)"], session_id="s"
    )
    ok_released = next(
        row for row in _typecheck_rows(permits) if row["event"] == "released"
    )
    assert ok_code == 0
    assert ok_released["exit_code"] == 0
    assert permits.holder("typecheck") is None

    bad_code = permits.run(
        "typecheck", [sys.executable, "-c", "import sys; sys.exit(7)"], session_id="s"
    )
    bad_released = [
        row for row in _typecheck_rows(permits) if row["event"] == "released"
    ][-1]
    assert bad_code == 7
    assert bad_released["exit_code"] == 7
    assert permits.holder("typecheck") is None


@pytest.mark.parametrize(
    "bad_class",
    [
        "Typecheck",
        "1abc",
        "",
        "has space",
        "under_score!",
        "a" * 33,
    ],
)
def test_invalid_command_class_rejected(tmp_path, bad_class):
    permits = CommandPermits(tmp_path / "permits")

    with pytest.raises(ValueError):
        permits.holder(bad_class)

    with (
        pytest.raises(ValueError),
        permits.acquire(bad_class, session_id="s", command=["x"], timeout_seconds=0.1),
    ):
        pass  # pragma: no cover - never reached


def test_different_command_classes_do_not_block_each_other(tmp_path):
    permits = CommandPermits(tmp_path / "permits")

    with (
        permits.acquire("typecheck", session_id="s1", command=["a"], timeout_seconds=1),
        permits.acquire("lint", session_id="s2", command=["b"], timeout_seconds=1),
    ):
        pass  # both held concurrently without timing out


# --- INFRA-296: resource-classified verification evidence ----------------

from hermes_orchestrator.command_permits import (  # noqa: E402
    DEFAULT_REPORT_LIMIT,
    ClassificationBounds,
    ObservedTree,
    PermitEvidenceLedger,
    TreeObserver,
    classify_observation,
    evaluate_admission,
    format_report,
    heavy_executable,
    is_heavy_process,
    permit_report,
    sample_wrapped_process,
    summarize_evidence,
)

_MIB = 1024 * 1024
_POLICY_ID = ClassificationBounds().policy_id

# A synthetic two-level tree: this child touches 64 MiB, then spawns a
# grandchild that idles, so descendant accounting sees two live
# processes and a real RSS peak. No Node/TypeScript/Vitest anywhere.
_ALLOCATING_TREE = (
    "import subprocess, sys, time\n"
    "buf = bytearray(64 * 1024 * 1024)\n"
    "for i in range(0, len(buf), 4096):\n"
    "    buf[i] = 1\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(0.9)'])\n"
    "time.sleep(0.9)\n"
    "child.wait()\n"
)


def _rows(permits: CommandPermits) -> list[dict]:
    return permits.ledger.read()


def _typecheck_rows(permits: CommandPermits) -> list[dict]:
    """INFRA-598 finding 1: a typecheck also takes a seat heavy slot, so
    the ledger carries a nested "heavy" acquire/release pair (and a
    "heavy" timeout when the seat is full) around the typecheck's own
    rows. Tests about the typecheck permit itself read only its rows."""
    return [row for row in _rows(permits) if row["command_class"] == "typecheck"]


def _fast_permits(tmp_path, **kwargs) -> CommandPermits:
    return CommandPermits(tmp_path / "permits", sample_interval=0.05, **kwargs)


def _permit_dir_contains(permit_dir, needle: str) -> bool:
    """INFRA-296 correction 4e219aa4 P4: search every file anywhere
    under ``permit_dir`` -- the current ledger, a rotated ``.1``, the
    P2 spool directory, sidecars, locks -- for ``needle``, as bytes.
    Broader than reading just ``ledger.path`` so a sentinel or a
    digest that only ever reached a spooled/rotated file is still
    caught."""
    needle_bytes = needle.encode("utf-8")
    for path in Path(permit_dir).rglob("*"):
        if not path.is_file():
            continue
        try:
            if needle_bytes in path.read_bytes():
                return True
        except OSError:
            continue
    return False


def test_acquire_records_acquired_and_released_evidence_rows(tmp_path):
    permits = _fast_permits(tmp_path)

    with permits.acquire(
        "typecheck",
        session_id="evidence-session",
        command=["fake-check", "--noEmit"],
        timeout_seconds=1,
    ) as lease:
        permit_id = lease.permit_id
        assert permit_id
        lease.annotate(exit_code=0)

    # INFRA-598 finding 1: a typecheck also takes a seat heavy slot, so
    # the ledger additionally carries that nested "heavy" acquire/release
    # pair around the typecheck's own. Only the "typecheck" rows are this
    # test's concern.
    rows = [row for row in _rows(permits) if row["command_class"] == "typecheck"]
    assert [row["event"] for row in rows] == ["acquired", "released"]
    acquired, released = rows
    assert acquired["permit_id"] == released["permit_id"] == permit_id
    assert acquired["command_class"] == released["command_class"] == "typecheck"
    assert acquired["session_id"] == "evidence-session"
    assert "command" not in acquired  # INFRA-296 P5: no argv, ever
    assert acquired["executable"] == "fake-check"
    # INFRA-296 correction 4e219aa4 P4: no argv digest either.
    assert "command_digest" not in acquired
    assert "command_digest" not in released
    assert acquired["pid"] == os.getpid()
    assert acquired["declared_class"] is None
    assert acquired["declared_independent"] is False
    assert acquired["would_admit_concurrently"] is False
    assert acquired["admission_mode_requested"] == "serialized"
    assert acquired["admission_mode_effective"] == "serialized"
    assert acquired["admission_refusal"] is None
    assert acquired["wait_seconds"] >= 0
    assert acquired["bounds"] == ClassificationBounds().as_dict()
    assert acquired["policy_id"] == _POLICY_ID
    assert released["duration_seconds"] >= 0
    assert released["exit_code"] == 0
    assert released["observed"]["heavy_descendants"] == []
    # Nothing ran inside this plain `acquire()` block, so no descendant
    # was ever observed: unmeasured, whatever was declared (INFRA-296
    # P1 -- a sample being taken is not the same as something being
    # seen alive).
    assert released["observed"]["peak_process_count"] == 0
    assert released["observed_class"] == "unmeasured"
    assert released["misadmission"] is False
    assert released["policy_id"] == _POLICY_ID
    # The ledger sits next to the locks and the permit itself is free again.
    assert permits.ledger.path == tmp_path / "permits" / "evidence.jsonl"
    assert permits.holder("typecheck") is None


def test_run_measures_descendant_tree_peak_rss_and_process_count(tmp_path):
    permits = _fast_permits(tmp_path)

    code = permits.run(
        "typecheck",
        [sys.executable, "-c", _ALLOCATING_TREE],
        session_id="tree-session",
        declared_class="python_light",
        declared_independent=True,
    )

    assert code == 0
    released = [row for row in _typecheck_rows(permits) if row["event"] == "released"]
    assert len(released) == 1
    observed = released[0]["observed"]
    assert observed["samples"] >= 3
    assert observed["peak_rss_bytes"] >= 48 * _MIB
    assert observed["peak_process_count"] >= 2
    assert observed["heavy_descendants"] == []
    assert released[0]["observed_class"] == "python_light"
    assert released[0]["would_admit_concurrently"] is True
    assert released[0]["misadmission"] is False
    assert released[0]["exit_code"] == 0


def test_heavy_vitest_descendant_flips_observed_class(tmp_path):
    permits = _fast_permits(tmp_path)
    # The shape of a ``node_modules/.bin/vitest`` shim: a shell script whose
    # argv names ``vitest`` and which runs the real worker underneath it.
    # (A symlink named ``node`` cannot stand in here: the macOS framework
    # Python re-execs itself and rewrites argv[0] to the real binary.)
    shim = tmp_path / "node_modules" / ".bin" / "vitest"
    shim.parent.mkdir(parents=True)
    shim.write_text(
        f"#!/bin/sh\n{sys.executable} -c 'import time; time.sleep(0.6)'\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)

    permits.run(
        "typecheck",
        [str(shim), "run"],
        session_id="vitest-session",
        declared_class="python_light",
        declared_independent=True,
    )

    released = next(row for row in _rows(permits) if row["event"] == "released")
    assert "vitest" in released["observed"]["heavy_descendants"]
    assert released["observed"]["peak_process_count"] >= 2
    assert released["observed_class"] == "heavy_node"
    assert released["would_admit_concurrently"] is True
    # The declaration was wrong: the future policy would have overlapped
    # a heavy tree. This is exactly the row the report must surface.
    assert released["misadmission"] is True


def test_peak_rss_over_heavy_bound_classifies_heavy_without_node(tmp_path):
    bounds = ClassificationBounds(
        light_rss_bytes=_MIB, light_process_cap=8, heavy_rss_bytes=2 * _MIB
    )
    permits = _fast_permits(tmp_path, bounds=bounds)

    permits.run(
        "typecheck",
        [sys.executable, "-c", _ALLOCATING_TREE],
        session_id="fat-session",
        declared_class="python_light",
        declared_independent=True,
    )

    released = next(row for row in _rows(permits) if row["event"] == "released")
    assert released["observed"]["heavy_descendants"] == []
    assert released["observed"]["peak_rss_bytes"] > 2 * _MIB
    assert released["observed_class"] == "heavy_node"
    assert released["misadmission"] is True
    assert released["bounds"] == bounds.as_dict()


def test_declared_class_must_be_a_known_resource_class(tmp_path):
    permits = _fast_permits(tmp_path)

    with (
        pytest.raises(ValueError),
        permits.acquire(
            "typecheck",
            session_id="s",
            command=["x"],
            timeout_seconds=0.1,
            declared_class="mystery",
        ),
    ):
        pass  # pragma: no cover - never reached

    assert _rows(permits) == []
    assert permits.holder("typecheck") is None


def test_timeout_records_a_timeout_row_naming_the_holder(tmp_path):
    permits = _fast_permits(tmp_path)

    with (
        permits.acquire(
            "typecheck", session_id="holder", command=["a"], timeout_seconds=1
        ),
        pytest.raises(PermitTimeout),
        permits.acquire(
            "typecheck",
            session_id="waiter",
            command=["b"],
            timeout_seconds=0.15,
            poll_interval=0.02,
        ),
    ):
        pass  # pragma: no cover - never reached

    # "holder" and "waiter" are different seats, so the waiter gets its
    # own seat slot and times out on the host-wide typecheck lock itself.
    events = [(row["event"], row["session_id"]) for row in _typecheck_rows(permits)]
    assert events == [
        ("acquired", "holder"),
        ("timeout", "waiter"),
        ("released", "holder"),
    ]
    timeout_row = _typecheck_rows(permits)[1]
    assert timeout_row["holder_session_id"] == "holder"
    assert timeout_row["holder_pid"] == os.getpid()
    assert timeout_row["wait_seconds"] >= 0.15


def test_waiting_acquirer_records_its_queue_wait(tmp_path):
    permits = _fast_permits(tmp_path)
    first_acquired = threading.Event()
    release_first = threading.Event()

    def hold_first() -> None:
        with permits.acquire(
            "typecheck", session_id="first", command=["a"], timeout_seconds=5
        ):
            first_acquired.set()
            release_first.wait(timeout=5)

    holder_thread = threading.Thread(target=hold_first)
    holder_thread.start()
    assert first_acquired.wait(timeout=2)
    waiter_thread = threading.Timer(0.3, release_first.set)
    waiter_thread.start()
    with permits.acquire(
        "typecheck",
        session_id="second",
        command=["b"],
        timeout_seconds=5,
        poll_interval=0.02,
    ):
        pass
    holder_thread.join(timeout=2)
    waiter_thread.join(timeout=2)

    waits = {
        row["session_id"]: row["wait_seconds"]
        for row in _rows(permits)
        if row["event"] == "acquired"
    }
    assert waits["first"] < 0.1
    assert waits["second"] >= 0.25


@pytest.mark.parametrize(
    ("name", "cmdline", "label"),
    [
        ("node", ["/usr/local/bin/node", "x.js"], "node"),
        ("python3.13", ["python", "-m", "pytest"], None),
        ("node", ["node", "node_modules/.bin/vitest", "run"], "vitest"),
        ("bash", ["/bin/sh", "/repo/node_modules/.bin/vitest", "run"], "vitest"),
        ("python", ["python", "node_modules/.bin/vitest"], "vitest"),
        ("tsc", ["tsc", "--noEmit"], "tsc"),
        ("node", ["/opt/bin/Python", "-c", "x"], "node"),
        ("bash", ["bash", "-c", "echo node"], None),
        (None, [], None),
    ],
)
def test_heavy_executable_by_executable_or_script_token(name, cmdline, label):
    assert heavy_executable(name, cmdline) == label
    assert is_heavy_process(name, cmdline) is (label is not None)


def test_classify_observation_rule_table():
    bounds = ClassificationBounds(
        light_rss_bytes=100, light_process_cap=2, heavy_rss_bytes=200
    )

    def tree(rss, count, heavy=(), samples=1):
        return ObservedTree(rss, count, samples, tuple(heavy))

    assert classify_observation(None, declared_independent=True, bounds=bounds) == (
        "unmeasured"
    )
    assert (
        classify_observation(
            tree(0, 0, samples=0), declared_independent=True, bounds=bounds
        )
        == "unmeasured"
    )
    assert (
        classify_observation(
            tree(50, 1, ["node"]), declared_independent=True, bounds=bounds
        )
        == "heavy_node"
    )
    assert (
        classify_observation(tree(201, 1), declared_independent=True, bounds=bounds)
        == "heavy_node"
    )
    assert (
        classify_observation(tree(100, 2), declared_independent=True, bounds=bounds)
        == "python_light"
    )
    assert (
        classify_observation(tree(101, 2), declared_independent=True, bounds=bounds)
        == "python_other"
    )
    assert (
        classify_observation(tree(100, 3), declared_independent=True, bounds=bounds)
        == "python_other"
    )
    assert (
        classify_observation(tree(100, 2), declared_independent=False, bounds=bounds)
        == "python_other"
    )


def _released(
    klass,
    *,
    would_admit,
    observed_class,
    rss=10,
    heavy=(),
    wait=0.0,
    permit_id=None,
    policy_id=_POLICY_ID,
):
    row = {
        "event": "released",
        "permit_id": permit_id or f"{klass}-{observed_class}-{rss}",
        "command_class": klass,
        "session_id": "s",
        "wait_seconds": wait,
        "duration_seconds": 1.0,
        "would_admit_concurrently": would_admit,
        "observed": {
            "peak_rss_bytes": rss,
            "peak_process_count": 1,
            "samples": 3,
            "heavy_descendants": list(heavy),
        },
        "observed_class": observed_class,
        "misadmission": would_admit and observed_class != "python_light",
    }
    if policy_id is not None:
        row["policy_id"] = policy_id
    return row


def _acquired(klass, *, would_admit, wait, declared="python_light", permit_id=None):
    return {
        "event": "acquired",
        "permit_id": permit_id or f"{klass}-{wait}",
        "command_class": klass,
        "session_id": "s",
        "wait_seconds": wait,
        "declared_class": declared,
        "would_admit_concurrently": would_admit,
    }


def test_resource_classified_is_refused_until_evidence_is_sufficient():
    light = [
        _released("pytest-full", would_admit=True, observed_class="python_light")
        for _ in range(3)
    ]

    decision = evaluate_admission(
        "serialized", light, min_light_runs=3, policy_id=_POLICY_ID
    )
    assert decision.effective == "serialized"
    assert decision.reason is None

    decision = evaluate_admission(
        "resource_classified", light[:2], min_light_runs=3, policy_id=_POLICY_ID
    )
    assert decision.effective == "serialized"
    assert decision.reason == "insufficient_light_evidence"
    assert (decision.light_runs, decision.required_light_runs) == (2, 3)

    heavy = _released(
        "pytest-full", would_admit=True, observed_class="heavy_node", heavy=["node"]
    )
    decision = evaluate_admission(
        "resource_classified", [*light, heavy], min_light_runs=3, policy_id=_POLICY_ID
    )
    assert decision.reason == "heavy_incidence_among_light"
    assert decision.misadmissions == 1

    # Undeclared runs never count toward the bar, however light they were.
    undeclared = [
        _released("pytest-full", would_admit=False, observed_class="python_light")
        for _ in range(10)
    ]
    decision = evaluate_admission(
        "resource_classified", undeclared, min_light_runs=3, policy_id=_POLICY_ID
    )
    assert decision.reason == "insufficient_light_evidence"
    assert decision.light_runs == 0

    # Even with the bar met this runtime never relaxes serialization.
    decision = evaluate_admission(
        "resource_classified", light, min_light_runs=3, policy_id=_POLICY_ID
    )
    assert decision.effective == "serialized"
    assert decision.reason == "relaxed_admission_not_implemented"
    assert decision.as_dict()["light_runs"] == 3
    assert decision.as_dict()["policy_id"] == _POLICY_ID


def test_summarize_evidence_reports_per_class_shape():
    rows = [
        _acquired(
            "typecheck", would_admit=False, wait=0.0, declared=None, permit_id="t1"
        ),
        _released("typecheck", would_admit=False, observed_class="heavy_node",
                  rss=900, heavy=["node", "tsc"], permit_id="t1"),
        _acquired("typecheck", would_admit=False, wait=4.0, declared="heavy_node",
                  permit_id="t2"),
        _released("typecheck", would_admit=False, observed_class="heavy_node",
                  rss=1100, heavy=["node"], permit_id="t2"),
        _acquired("pytest-full", would_admit=True, wait=1.0, permit_id="p1"),
        _released("pytest-full", would_admit=True, observed_class="python_light",
                  rss=300, permit_id="p1"),
        _acquired("pytest-full", would_admit=True, wait=3.0, permit_id="p2"),
        _released("pytest-full", would_admit=True, observed_class="heavy_node",
                  rss=500, heavy=["vitest"], permit_id="p2"),
        {"event": "acquired", "permit_id": "orphan", "command_class": "pytest-full",
         "session_id": "s", "wait_seconds": 2.0, "declared_class": None,
         "would_admit_concurrently": False},
        {"event": "timeout", "permit_id": "t", "command_class": "pytest-full",
         "session_id": "s", "wait_seconds": 9.0},
        {"event": "released", "permit_id": "x", "command_class": "",
         "session_id": "s"},
    ]

    summary = summarize_evidence(rows)

    assert list(summary) == ["pytest-full", "typecheck"]
    assert summary["typecheck"] == {
        "acquisitions": 2,
        "releases": 2,
        "timeouts": 0,
        "unreleased": 0,
        "wait_seconds": {
            "count": 2, "min": 0.0, "median": 2.0, "max": 4.0, "total": 4.0
        },
        "duration_seconds": {
            "count": 2, "min": 1.0, "median": 1.0, "max": 1.0, "total": 2.0
        },
        "peak_rss_bytes": {
            "count": 2, "min": 900, "median": 1000, "max": 1100, "total": 2000
        },
        "peak_process_count": {
            "count": 2, "min": 1, "median": 1, "max": 1, "total": 2
        },
        "heavy_incidence": 2,
        "observed": {
            "heavy_node": 2, "python_light": 0, "python_other": 0, "unmeasured": 0
        },
        "declared": {"heavy_node": 1, "none": 1},
        "would_admit_concurrently": 0,
        "misadmissions": 0,
    }
    pytest_full = summary["pytest-full"]
    assert pytest_full["acquisitions"] == 3
    assert pytest_full["releases"] == 2
    assert pytest_full["timeouts"] == 1
    assert pytest_full["unreleased"] == 1
    assert pytest_full["wait_seconds"]["max"] == 9.0
    assert pytest_full["heavy_incidence"] == 1
    assert pytest_full["observed"]["python_light"] == 1
    assert pytest_full["observed"]["heavy_node"] == 1
    assert pytest_full["would_admit_concurrently"] == 2
    assert pytest_full["misadmissions"] == 1
    assert summarize_evidence(rows, command_class="typecheck").keys() == {"typecheck"}


def test_permit_report_reads_bounded_tail_and_skips_malformed_lines(tmp_path):
    permits = _fast_permits(
        tmp_path, admission_mode="resource_classified", min_light_runs=1
    )
    ledger_path = permits.ledger.path
    ledger_path.parent.mkdir(exist_ok=True)
    with ledger_path.open("a", encoding="utf-8") as handle:
        handle.write("this is not json\n")
        handle.write(json.dumps({"no_event_key": True}) + "\n")
        for wait in range(5):
            handle.write(
                json.dumps(_acquired("lint", would_admit=False, wait=float(wait)))
                + "\n"
            )

    report = permit_report(permits, limit=3)

    assert report["ledger"] == str(ledger_path)
    assert report["limit"] == 3
    assert report["rows_read"] == 3
    # The two junk lines sit ahead of the 5 valid ones, so a bounded
    # tail read of the last 3 lines never reaches them.
    assert report["rows_skipped"] == 0
    assert report["classes"]["lint"]["wait_seconds"]["min"] == 2.0
    assert report["admission"] == {
        "requested": "resource_classified",
        "effective": "serialized",
        "reason": "insufficient_light_evidence",
        "light_runs": 0,
        "misadmissions": 0,
        "required_light_runs": 1,
        "policy_id": permits.bounds.policy_id,
    }
    assert report["bounds"] == ClassificationBounds().as_dict()
    assert report["policy_id"] == permits.bounds.policy_id
    text = format_report(report)
    assert "reason=insufficient_light_evidence" in text
    assert text.splitlines()[-1].startswith("lint: acquisitions=3")

    full = permit_report(permits)
    assert full["rows_read"] == 5
    assert full["rows_skipped"] == 2

    with pytest.raises(ValueError):
        permit_report(permits, limit=0)
    with pytest.raises(ValueError):
        permit_report(permits, command_class="Not Valid")

    empty = permit_report(_fast_permits(tmp_path / "other"))
    assert empty["rows_read"] == 0
    assert empty["classes"] == {}
    assert "no evidence rows" in format_report(empty)


def test_ledger_append_failure_never_blocks_the_permit(tmp_path, monkeypatch):
    permits = _fast_permits(tmp_path)
    # Make the ledger path a directory so every append fails with OSError.
    permits.ledger.path.mkdir()

    code = permits.run(
        "typecheck", [sys.executable, "-c", "pass"], session_id="s"
    )

    assert code == 0
    assert permits.holder("typecheck") is None
    assert permits.ledger.read() == []


def test_ledger_appends_serialize_across_threads(tmp_path):
    ledger = PermitEvidenceLedger(tmp_path / "evidence.jsonl")

    def write(index: int) -> None:
        for _ in range(20):
            ledger.append({"event": "acquired", "i": index, "pad": "x" * 500})

    threads = [threading.Thread(target=write, args=(i,)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    rows = ledger.read(limit=1000)
    assert len(rows) == 80
    assert sorted({row["i"] for row in rows}) == [0, 1, 2, 3]


def test_requesting_resource_classified_records_refusal_and_still_serializes(
    tmp_path,
):
    permits = _fast_permits(
        tmp_path, admission_mode="resource_classified", min_light_runs=2
    )
    second_acquired = threading.Event()

    with permits.acquire(
        "typecheck",
        session_id="first",
        command=["a"],
        timeout_seconds=1,
        declared_class="python_light",
        declared_independent=True,
    ):
        def try_second() -> None:
            with permits.acquire(
                "typecheck",
                session_id="second",
                command=["b"],
                timeout_seconds=5,
                poll_interval=0.02,
                declared_class="python_light",
                declared_independent=True,
            ):
                second_acquired.set()

        waiter = threading.Thread(target=try_second)
        waiter.start()
        # Both declared light and independent, yet the second still waits.
        assert not second_acquired.wait(timeout=0.3)
    assert second_acquired.wait(timeout=2)
    waiter.join(timeout=2)

    # INFRA-598 finding 1: a typecheck also takes a seat heavy slot, so
    # the ledger additionally carries a nested "heavy" acquired row per
    # typecheck acquisition. Only the "typecheck" rows are this test's
    # concern.
    acquired = [
        row
        for row in _rows(permits)
        if row["event"] == "acquired" and row["command_class"] == "typecheck"
    ]
    assert [row["admission_mode_requested"] for row in acquired] == [
        "resource_classified",
        "resource_classified",
    ]
    assert {row["admission_mode_effective"] for row in acquired} == {"serialized"}
    assert acquired[0]["admission_refusal"] == "insufficient_light_evidence"


def test_tree_observer_keeps_peaks_and_heavy_names_across_samples():
    samples = iter(
        [
            (10, 1, ()),
            (500, 3, ("node",)),
            (200, 2, ("node", "tsc")),
        ]
    )
    exhausted = (0, 0, ())

    observer = TreeObserver(
        os.getpid(), interval=0.01, sampler=lambda pid: next(samples, exhausted)
    )
    observer.start()
    deadline = threading.Event()
    deadline.wait(0.2)
    observed = observer.stop()

    assert observed.samples >= 4
    assert observed.peak_rss_bytes == 500
    assert observed.peak_process_count == 3
    assert observed.heavy_descendants == ("node", "tsc")
    assert (
        classify_observation(
            observed, declared_independent=True, bounds=ClassificationBounds()
        )
        == "heavy_node"
    )


# --- INFRA-296 correction 77c0baea: P1 observation identity ---------------


def test_measured_requires_a_positive_process_count_not_merely_a_sample():
    # Exactly the shape the correction's evidence reproduced: two
    # samples taken (the periodic loop's first tick plus stop()'s
    # final one), yet neither ever found a live descendant. The old
    # rule (``samples > 0``) was always true; this must not be.
    observed = ObservedTree(
        peak_rss_bytes=0, peak_process_count=0, samples=2, heavy_descendants=()
    )
    assert observed.measured is False
    assert (
        classify_observation(
            observed, declared_independent=True, bounds=ClassificationBounds()
        )
        == "unmeasured"
    )


def test_classify_observation_forces_heavy_from_wrapped_command_identity_alone():
    bounds = ClassificationBounds()
    # A known heavy runner is heavy even with no observation at all --
    # a race the sampler lost must never fall through to "light".
    assert (
        classify_observation(
            None, declared_independent=True, bounds=bounds, command=["node", "-e", ""]
        )
        == "heavy_node"
    )
    assert (
        classify_observation(
            ObservedTree(0, 0, 0, ()),
            declared_independent=True,
            bounds=bounds,
            command=["/usr/bin/env", "tsc", "--noEmit"],
        )
        == "heavy_node"
    )
    # A non-heavy wrapped command with nothing observed stays unmeasured.
    assert (
        classify_observation(
            None,
            declared_independent=True,
            bounds=bounds,
            command=[sys.executable, "-c", "pass"],
        )
        == "unmeasured"
    )


def test_zero_observed_descendants_cannot_become_qualifying_light_evidence():
    """Production sampler, real subprocess -- but sampled only after it
    has already exited: exactly the "vanished before observation" shape
    a sub-250ms command can hit when the sampler loses the race
    entirely. Must read as unmeasured, never python_light."""

    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait(timeout=5)

    observer = TreeObserver(process.pid, interval=0.05, sampler=sample_wrapped_process)
    observer.start()
    observed = observer.stop()

    assert observed.peak_process_count == 0
    assert observed.measured is False
    assert (
        classify_observation(
            observed, declared_independent=True, bounds=ClassificationBounds()
        )
        == "unmeasured"
    )


def test_run_sub_250ms_node_command_is_heavy_never_light(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not available on this host")
    permits = _fast_permits(tmp_path)

    code = permits.run(
        "typecheck",
        [node, "-e", ""],
        session_id="s",
        declared_class="python_light",
        declared_independent=True,
    )

    assert code == 0
    released = next(row for row in _rows(permits) if row["event"] == "released")
    assert released["observed_class"] == "heavy_node"
    # Declared light, observed heavy: exactly the misadmission the
    # future resource_classified policy must never make.
    assert released["misadmission"] is True


def test_run_failed_launch_release_cannot_satisfy_light_threshold(tmp_path):
    permits = _fast_permits(
        tmp_path, admission_mode="resource_classified", min_light_runs=1
    )

    with pytest.raises(FileNotFoundError):
        permits.run(
            "typecheck",
            ["/no/such/executable-infra-296"],
            session_id="s",
            declared_class="python_light",
            declared_independent=True,
        )

    released = next(row for row in _rows(permits) if row["event"] == "released")
    assert released["observed_class"] == "unmeasured"
    assert released["misadmission"] is True

    decision = permits.admission()
    assert decision.light_runs == 0
    assert decision.reason != "relaxed_admission_not_implemented"


def test_run_failed_launch_ignores_an_unrelated_live_child_of_the_cli_process(
    tmp_path,
):
    """INFRA-296 correction 4e219aa4 P1 reproduction: a wrapped command
    that never launches must always be unmeasured/non-qualifying, even
    when the calling process already owns an unrelated live child at
    the moment ``run`` is attempted. Before the fix, ``acquire`` always
    started a generic observer against ``os.getpid()`` before ``run``
    ever tried ``Popen`` -- so that observer's very first (synchronous)
    sample saw this test's own unrelated child and the failed launch's
    release row came back measured ``python_light``."""

    permits = _fast_permits(
        tmp_path, admission_mode="resource_classified", min_light_runs=1
    )
    unrelated_child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"]
    )
    try:
        with pytest.raises(FileNotFoundError):
            permits.run(
                "typecheck",
                ["/no/such/executable-infra-296-corr-4e219aa4"],
                session_id="s",
                declared_class="python_light",
                declared_independent=True,
            )

        released = next(row for row in _rows(permits) if row["event"] == "released")
        assert released["observed_class"] == "unmeasured"
        assert released["misadmission"] is True
        assert released["observed"]["peak_process_count"] == 0

        decision = permits.admission()
        assert decision.light_runs == 0
    finally:
        unrelated_child.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            unrelated_child.wait(timeout=5)
        if unrelated_child.poll() is None:
            unrelated_child.kill()
            unrelated_child.wait(timeout=5)


def test_acquire_direct_context_manager_keeps_generic_descendant_observation(
    tmp_path,
):
    """INFRA-296 correction 4e219aa4 P1: only the ``run`` path skips the
    generic long-lived-parent observer. A direct ``acquire()`` caller
    (the future scheduler / anything that isn't wrapping one specific
    subprocess) must keep observing whatever it itself spawns while
    holding the permit -- exactly the pre-existing, intentional
    behavior."""

    permits = _fast_permits(tmp_path)

    with permits.acquire(
        "typecheck",
        session_id="s",
        command=["fake-check"],
        timeout_seconds=1,
        declared_class="python_light",
        declared_independent=True,
    ):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.3)"])
        child.wait(timeout=5)

    released = next(row for row in _rows(permits) if row["event"] == "released")
    assert released["observed"]["peak_process_count"] >= 1
    assert released["observed_class"] == "python_light"
    assert released["misadmission"] is False


def test_run_redirects_observation_onto_the_wrapped_child_not_the_cli_parent(
    tmp_path,
):
    permits = _fast_permits(tmp_path)

    code = permits.run(
        "typecheck",
        [sys.executable, "-c", "import time; time.sleep(0.3)"],
        session_id="s",
        declared_class="python_light",
        declared_independent=True,
    )

    assert code == 0
    released = next(row for row in _rows(permits) if row["event"] == "released")
    # The wrapped process was genuinely alive and sampled: a real
    # positive observation, not the CLI parent's own (irrelevant) tree.
    assert released["observed"]["peak_process_count"] >= 1
    assert released["observed_class"] == "python_light"
    assert released["misadmission"] is False


# --- INFRA-296 correction 77c0baea: P2 bounded evidence publication -------


def _hold_ledger_lock_in_a_subprocess(lock_path, hold_seconds: float):
    script = (
        "import fcntl, time\n"
        f"handle = open({str(lock_path)!r}, 'a+')\n"
        "fcntl.flock(handle.fileno(), fcntl.LOCK_EX)\n"
        f"time.sleep({hold_seconds})\n"
    )
    process = subprocess.Popen([sys.executable, "-c", script])
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + 5
    # Best-effort: give the child a moment to actually take the flock.
    while time.monotonic() < deadline:
        try:
            probe = lock_path.open("a+")
        except OSError:
            time.sleep(0.01)
            continue
        try:
            fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            probe.close()
            break
        else:
            fcntl.flock(probe.fileno(), fcntl.LOCK_UN)
            probe.close()
            time.sleep(0.01)
    return process


def test_evidence_lock_contention_bounds_run_and_frees_the_permit(tmp_path):
    permits = CommandPermits(
        tmp_path / "permits", sample_interval=0.05, evidence_lock_timeout=0.05
    )
    holder = _hold_ledger_lock_in_a_subprocess(permits.ledger._lock_path, 1.5)
    try:
        started = time.monotonic()
        code = permits.run(
            "typecheck", [sys.executable, "-c", "pass"], session_id="s"
        )
        elapsed = time.monotonic() - started
    finally:
        holder.wait(timeout=5)

    assert code == 0
    # Bounded: never waited out the external holder's 1.5s hold.
    assert elapsed < 1.0
    assert permits.holder("typecheck") is None

    # INFRA-598 finding 1: a typecheck also takes a seat heavy slot, so
    # the ledger additionally carries that nested "heavy" acquire/release
    # pair around the typecheck's own.
    rows = [row for row in _rows(permits) if row["command_class"] == "typecheck"]
    assert [row["event"] for row in rows] == ["acquired", "released"]
    assert any(
        row.get("evidence_publication") == "evidence_publication_deferred"
        for row in rows
    )
    # Every line that did land is a complete, parseable row.
    for line in permits.ledger.path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            json.loads(line)


def test_independent_command_classes_do_not_block_each_other_on_publication(
    tmp_path,
):
    permits = CommandPermits(
        tmp_path / "permits", sample_interval=0.05, evidence_lock_timeout=0.05
    )
    holder = _hold_ledger_lock_in_a_subprocess(permits.ledger._lock_path, 1.5)
    results: dict[str, int] = {}
    try:
        def run(klass: str) -> None:
            results[klass] = permits.run(
                klass, [sys.executable, "-c", "pass"], session_id=klass
            )

        threads = [
            threading.Thread(target=run, args=(klass,))
            for klass in ("typecheck", "lint")
        ]
        started = time.monotonic()
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        elapsed = time.monotonic() - started
    finally:
        holder.wait(timeout=5)

    assert results == {"typecheck": 0, "lint": 0}
    assert elapsed < 1.0
    assert permits.holder("typecheck") is None
    assert permits.holder("lint") is None


def test_append_interruption_leaves_no_partial_line_and_permit_stays_releasable(
    tmp_path, monkeypatch
):
    permits = _fast_permits(tmp_path)
    original_write = os.write
    calls = {"n": 0}

    def flaky_write(fd, data):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("simulated interruption")
        return original_write(fd, data)

    monkeypatch.setattr(os, "write", flaky_write)

    code = permits.run("typecheck", [sys.executable, "-c", "pass"], session_id="s")

    assert code == 0
    # The class permit was never wedged by the evidence fault.
    assert permits.holder("typecheck") is None

    if permits.ledger.path.exists():
        for line in permits.ledger.path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                json.loads(line)  # never raises: no partial/truncated line

    monkeypatch.setattr(os, "write", original_write)
    outcome = permits.ledger.append(
        {"event": "acquired", "permit_id": "replay", "command_class": "typecheck",
         "session_id": "s"}
    )
    assert outcome == "recorded"
    assert any(row.get("permit_id") == "replay" for row in _rows(permits))


def test_short_os_write_return_is_retried_never_truncated(tmp_path, monkeypatch):
    """INFRA-296 correction 4e219aa4 P2: a short ``os.write`` return
    (some bytes written, no exception raised) must never surface as a
    truncated line or a false ``recorded``/``deferred`` outcome -- the
    prior interruption test only covered ``os.write`` raising before
    writing anything, never a genuine partial write. Both the locked
    write and the deferred spool's temp-file write retry the remaining
    bytes, so this is safe recovery: the line is always complete and
    the outcome is whatever it would otherwise have been."""

    permits = _fast_permits(tmp_path)
    original_write = os.write
    calls = {"n": 0}

    def short_write(fd, data):
        calls["n"] += 1
        if calls["n"] == 1 and len(data) > 4:
            # Half the buffer, no exception -- exactly the shape a
            # single untrusted ``os.write`` call would have accepted.
            return original_write(fd, data[: len(data) // 2])
        return original_write(fd, data)

    monkeypatch.setattr(os, "write", short_write)

    with permits.acquire(
        "typecheck", session_id="s", command=["fake-check"], timeout_seconds=1
    ):
        pass

    assert calls["n"] >= 2  # the short write actually happened and was retried

    for candidate in (
        permits.ledger.path,
        *permits.ledger._spool_dir.glob("*.jsonl"),
    ):
        if not candidate.exists():
            continue
        for line in candidate.read_text(encoding="utf-8").splitlines():
            if line.strip():
                json.loads(line)  # never raises: no partial/truncated line

    # INFRA-598 finding 1: a typecheck also takes a seat heavy slot, so
    # the ledger additionally carries that nested "heavy" acquire/release
    # pair around the typecheck's own.
    rows = [row for row in _rows(permits) if row["command_class"] == "typecheck"]
    assert [row["event"] for row in rows] == ["acquired", "released"]


def test_partial_write_then_error_rolls_back_before_replay(tmp_path, monkeypatch):
    permits = _fast_permits(tmp_path)
    original_write = os.write
    calls = 0
    def partial_then_error(fd, data):
        nonlocal calls
        calls += 1
        if calls == 1:
            return original_write(fd, data[: len(data) // 2])
        raise OSError("simulated failure after a partial write")
    row = _acquired("typecheck", would_admit=False, wait=0.0)
    monkeypatch.setattr(os, "write", partial_then_error)
    assert permits.ledger.append(row) == "evidence_publication_failed"
    assert permits.ledger.path.read_bytes() == b""
    monkeypatch.setattr(os, "write", original_write)
    assert permits.ledger.append(row) == "recorded"
    assert [row["event"] for row in permits.ledger.read()] == ["acquired"]


def test_concurrent_short_writes_and_deferred_fallback_never_interleave(tmp_path):
    """INFRA-296 correction 4e219aa4 P2: several threads appending at
    once, some forced onto the lock-free/spool fallback (by holding
    the publication lock briefly against them) and all suffering
    short ``os.write`` returns, must still leave every row in the
    ledger (post-fold) as a complete, independently parseable JSON
    line -- never a fragment, never two rows fused together."""

    permits = _fast_permits(tmp_path, evidence_lock_timeout=0.05)
    original_write = os.write
    write_lock = threading.Lock()

    def short_write(fd, data):
        with write_lock:
            if len(data) > 8:
                first = original_write(fd, data[: len(data) // 2])
                return first
            return original_write(fd, data)

    writer_count = 12
    barrier = threading.Barrier(writer_count)
    errors: list[BaseException] = []

    def append_one(index: int) -> None:
        try:
            barrier.wait(timeout=5)
            import unittest.mock as mock

            with mock.patch("os.write", short_write):
                permits.ledger.append(
                    {
                        "event": "acquired",
                        "permit_id": f"concurrent-{index}",
                        "command_class": "typecheck",
                        "session_id": "s",
                    }
                )
        except BaseException as error:  # pragma: no cover - failure path
            errors.append(error)

    threads = [
        threading.Thread(target=append_one, args=(i,)) for i in range(writer_count)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert not errors

    # Fold whatever landed in the spool, then every line -- ledger and
    # any still-unfolded spool file -- must parse as exactly one
    # complete, independent JSON row.
    permits.ledger._fold_spool_best_effort()
    seen_ids = set()
    for candidate in [permits.ledger.path, *permits.ledger._spool_dir.glob("*.jsonl")]:
        if not candidate.exists():
            continue
        for line in candidate.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)  # never raises: no fragment, no fused rows
            seen_ids.add(row["permit_id"])

    assert seen_ids == {f"concurrent-{i}" for i in range(writer_count)}


def test_replay_after_interrupted_publication_lands_exactly_once(tmp_path, monkeypatch):
    """INFRA-296 correction 4e219aa4 P2: a publication interrupted hard
    enough to fail outright (the write itself raises, logged and
    swallowed) must never wedge the class permit, and a later, healthy
    append for the same logical row must land exactly once -- not
    zero (lost) and not twice (duplicated by a fold or a naive retry
    that doesn't know the first attempt already failed)."""

    permits = _fast_permits(tmp_path)
    original_write = os.write

    def failing_write(fd, data):
        raise OSError("simulated total publication failure")

    monkeypatch.setattr(os, "write", failing_write)
    with permits.acquire(
        "typecheck", session_id="s", command=["fake-check"], timeout_seconds=1
    ):
        pass
    # The permit is free even though publication for this acquisition
    # failed outright -- evidence never blocks the permit itself.
    assert permits.holder("typecheck") is None

    monkeypatch.setattr(os, "write", original_write)
    outcome = permits.ledger.append(
        {
            "event": "acquired",
            "permit_id": "replay-once",
            "command_class": "typecheck",
            "session_id": "s",
        }
    )
    assert outcome == "recorded"

    matches = [row for row in _rows(permits) if row.get("permit_id") == "replay-once"]
    assert len(matches) == 1


# --- INFRA-296 correction 77c0baea: P3 bounded read ------------------------


def test_read_snapshot_bounds_bytes_read_regardless_of_ledger_size(tmp_path):
    permits = _fast_permits(tmp_path)
    ledger_path = permits.ledger.path
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    row = {
        "event": "acquired", "permit_id": "p", "command_class": "typecheck",
        "session_id": "s", "wait_seconds": 0.0,
    }
    line = json.dumps(row) + "\n"
    with ledger_path.open("w", encoding="utf-8") as handle:
        for _ in range(50_000):
            handle.write(line)
    total_size = ledger_path.stat().st_size

    snapshot = permits.ledger.read_snapshot(limit=100)

    assert len(snapshot.rows) == 100
    # Bounded: nowhere near a full scan of a many-MiB ledger.
    assert snapshot.bytes_read < total_size / 50


def test_oversized_unterminated_final_row_stays_within_the_byte_budget(tmp_path):
    """INFRA-296 correction 4e219aa4 P3 reproduction: a 2 MiB+
    unterminated final row (no trailing newline -- e.g. a crash mid
    write, pre-dating this correction's complete-line guarantees) must
    never force ``read_snapshot`` to scan the whole file just because
    ``limit`` newlines were never found. ``bytes_read`` must stay
    within ``limit * MAX_ROW_BYTES`` regardless, and the unreadable
    row is dropped and counted rather than silently vanishing."""

    from hermes_orchestrator.command_permits import MAX_ROW_BYTES

    permits = _fast_permits(tmp_path)
    ledger_path = permits.ledger.path
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    huge_row = "x" * (2 * 1024 * 1024 + 1)  # no trailing newline at all
    ledger_path.write_text(huge_row, encoding="utf-8")
    total_size = ledger_path.stat().st_size
    assert total_size > MAX_ROW_BYTES

    snapshot = permits.ledger.read_snapshot(limit=1)

    assert snapshot.bytes_read <= 1 * MAX_ROW_BYTES
    assert snapshot.bytes_read < total_size
    assert snapshot.rows == []
    assert snapshot.truncated_tail is True
    assert snapshot.rows_skipped >= 1

    # The report stays available -- no crash, no unbounded read.
    report = permit_report(permits, limit=1)
    assert report["rows_read"] == 0
    assert report["truncated_tail"] is True


def test_non_finite_and_overflowing_numeric_fields_are_skipped(tmp_path):
    """INFRA-296 correction 4e219aa4 P3 reproduction: a JSON exponent
    like ``1e1000000`` parses to ``float('inf')`` without raising, and
    a merely-huge finite float (``1e300``) converts to a nonsense-but-
    valid ``int`` without raising either. Before this correction the
    first reached ``OverflowError`` inside report aggregation and the
    second silently produced garbage evidence; both must instead be
    skipped as malformed rows, and the report must stay available."""

    permits = _fast_permits(tmp_path)
    ledger_path = permits.ledger.path
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    good = _acquired("typecheck", would_admit=False, wait=1.0, permit_id="good")
    infinite_wait = (
        '{"event": "acquired", "permit_id": "inf-wait", '
        '"command_class": "typecheck", "session_id": "s", '
        '"wait_seconds": 1e1000000}'
    )
    huge_finite_rss = {
        **_released(
            "typecheck", would_admit=False, observed_class="python_other",
            permit_id="huge-rss",
        ),
        "observed": {
            "peak_rss_bytes": 1e300, "peak_process_count": 1, "samples": 1,
            "heavy_descendants": [],
        },
    }
    nan_duration = {
        **_released(
            "typecheck", would_admit=False, observed_class="python_other",
            permit_id="nan-duration",
        ),
        "duration_seconds": float("nan"),
    }
    with ledger_path.open("w", encoding="utf-8") as handle:
        handle.write(json.dumps(good) + "\n")
        handle.write(infinite_wait + "\n")
        handle.write(json.dumps(huge_finite_rss) + "\n")
        handle.write(json.dumps(nan_duration, allow_nan=True) + "\n")

    snapshot = permits.ledger.read_snapshot()
    assert snapshot.rows_skipped == 3
    assert [row["permit_id"] for row in snapshot.rows] == ["good"]

    # Never raises OverflowError converting a rejected row's numerics.
    report = permit_report(permits)
    assert report["rows_skipped"] == 3
    assert report["rows_read"] == 1


def test_permit_report_reads_the_ledger_exactly_once(tmp_path, monkeypatch):
    permits = _fast_permits(
        tmp_path, admission_mode="resource_classified", min_light_runs=1
    )
    permits.ledger.append(_acquired("typecheck", would_admit=True, wait=0.0))
    permits.ledger.append(
        _released(
            "typecheck", would_admit=True, observed_class="python_light",
            permit_id="p1",
        )
    )

    calls = {"n": 0}
    original = PermitEvidenceLedger.read_snapshot

    def counting(self, *, limit=DEFAULT_REPORT_LIMIT):
        calls["n"] += 1
        return original(self, limit=limit)

    monkeypatch.setattr(PermitEvidenceLedger, "read_snapshot", counting)

    report = permit_report(permits)

    assert calls["n"] == 1
    assert report["rows_read"] == 2
    assert report["admission"]["light_runs"] == 1


def test_malformed_field_types_are_skipped_and_counted(tmp_path):
    permits = _fast_permits(tmp_path)
    ledger_path = permits.ledger.path
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    good = _acquired("typecheck", would_admit=False, wait=1.0, permit_id="good")
    bad_wait = {
        **_acquired("typecheck", would_admit=False, wait=1.0, permit_id="bad1"),
        "wait_seconds": "bad",
    }
    bad_observed = {
        **_released(
            "typecheck", would_admit=False, observed_class="python_other",
            permit_id="bad2",
        ),
        "observed": {
            "peak_rss_bytes": "nope", "peak_process_count": 1, "samples": 1,
            "heavy_descendants": [],
        },
    }
    with ledger_path.open("w", encoding="utf-8") as handle:
        for row in (good, bad_wait, bad_observed):
            handle.write(json.dumps(row) + "\n")

    snapshot = permits.ledger.read_snapshot()
    assert snapshot.rows_skipped == 2
    assert [row["permit_id"] for row in snapshot.rows] == ["good"]

    report = permit_report(permits)
    assert report["rows_skipped"] == 2
    assert report["rows_read"] == 1


# --- INFRA-296 correction 77c0baea: P4 policy identity ---------------------


def test_tightened_bounds_make_stale_rows_non_qualifying(tmp_path):
    permissive = ClassificationBounds(
        light_rss_bytes=10_000_000, light_process_cap=8, heavy_rss_bytes=20_000_000
    )
    permits = CommandPermits(
        tmp_path / "permits", sample_interval=0.05, bounds=permissive,
        admission_mode="resource_classified", min_light_runs=2,
    )
    for i in range(3):
        permits.ledger.append(
            _released(
                "typecheck", would_admit=True, observed_class="python_light",
                permit_id=f"perm-{i}", policy_id=permissive.policy_id,
            )
        )

    decision = permits.admission()
    assert decision.light_runs == 3
    assert decision.reason == "relaxed_admission_not_implemented"

    tightened = ClassificationBounds(
        light_rss_bytes=1000, light_process_cap=1, heavy_rss_bytes=2000
    )
    assert tightened.policy_id != permissive.policy_id
    tight_permits = CommandPermits(
        tmp_path / "permits", sample_interval=0.05, bounds=tightened,
        admission_mode="resource_classified", min_light_runs=2,
    )

    tight_decision = tight_permits.admission()
    assert tight_decision.light_runs == 0
    assert tight_decision.reason == "policy_mismatch"


def test_unchanged_policy_replay_stays_idempotently_eligible(tmp_path):
    bounds = ClassificationBounds(
        light_rss_bytes=500, light_process_cap=4, heavy_rss_bytes=1000
    )
    permits = CommandPermits(
        tmp_path / "permits", sample_interval=0.05, bounds=bounds,
        admission_mode="resource_classified", min_light_runs=2,
    )
    for i in range(2):
        permits.ledger.append(
            _released(
                "typecheck", would_admit=True, observed_class="python_light",
                permit_id=f"a{i}", policy_id=bounds.policy_id,
            )
        )

    first = permits.admission()
    assert first.light_runs == 2
    assert first.reason == "relaxed_admission_not_implemented"

    # A fresh instance built from bounds with the SAME numbers (a
    # different process, a replay) hashes to the identical policy_id
    # and remains eligible against the same evidence.
    replay_bounds = ClassificationBounds(
        light_rss_bytes=500, light_process_cap=4, heavy_rss_bytes=1000
    )
    assert replay_bounds.policy_id == bounds.policy_id
    replay_permits = CommandPermits(
        tmp_path / "permits", sample_interval=0.05, bounds=replay_bounds,
        admission_mode="resource_classified", min_light_runs=2,
    )
    second = replay_permits.admission()
    assert second.light_runs == 2
    assert second.reason == "relaxed_admission_not_implemented"


def test_legacy_rows_without_policy_id_are_readable_but_non_authorizing(tmp_path):
    permits = _fast_permits(
        tmp_path, admission_mode="resource_classified", min_light_runs=1
    )
    legacy_row = _released(
        "typecheck", would_admit=True, observed_class="python_light",
        permit_id="legacy", policy_id=None,
    )
    assert "policy_id" not in legacy_row
    permits.ledger.append(legacy_row)

    rows = _rows(permits)
    assert len(rows) == 1  # readable
    assert "policy_id" not in rows[0]

    decision = permits.admission()
    assert decision.light_runs == 0
    # Absent policy identity is a form of mismatch: it never authorizes
    # resource-classified admission, whatever the exact typed reason.
    assert decision.reason in ("insufficient_light_evidence", "policy_mismatch")
    assert decision.reason != "relaxed_admission_not_implemented"


# --- INFRA-296 correction 77c0baea: P5 no argv ------------------------------


def test_run_never_persists_argv_with_a_secret_sentinel(tmp_path):
    permits = _fast_permits(tmp_path)
    sentinel = "TOP_SECRET_SENTINEL_296"
    argv = [sys.executable, "-c", "import sys; sys.exit(0)", "--token", sentinel]
    # INFRA-296 correction 4e219aa4 P4: a low-entropy secret is exactly
    # the case a deterministic full-argv digest would leak through --
    # guessable, so no verifier for it may be retained either.
    argv_digest = hashlib.sha256(
        "\x1f".join(str(part) for part in argv).encode("utf-8")
    ).hexdigest()

    code = permits.run("typecheck", argv, session_id="s")

    assert code == 0
    assert not _permit_dir_contains(permits._permit_dir, sentinel)
    assert not _permit_dir_contains(permits._permit_dir, argv_digest)

    # INFRA-598 finding 1: a typecheck also takes a seat heavy slot, so
    # the ledger additionally carries that nested "heavy" acquire/release
    # pair around the typecheck's own. Only the "typecheck" rows are this
    # test's concern.
    rows = [r for r in _rows(permits) if r["command_class"] == "typecheck"]
    acquired = next(r for r in rows if r["event"] == "acquired")
    released = next(r for r in rows if r["event"] == "released")
    assert "command" not in acquired
    assert "command" not in released
    # INFRA-296 correction 4e219aa4 P4: no argv digest at all -- it was
    # dead complexity no reporting or admission path ever consumed.
    assert "command_digest" not in acquired
    assert "command_digest" not in released
    assert acquired["executable"] == os.path.basename(sys.executable)
    assert released["executable"] == os.path.basename(sys.executable)

    # Report and admission both work fine without argv ever existing.
    report = permit_report(permits)
    assert report["rows_read"] == 4
    assert report["classes"]["typecheck"]["acquisitions"] == 1


def test_timeout_never_persists_argv_with_a_secret_sentinel(tmp_path):
    permits = _fast_permits(tmp_path)
    sentinel = "TOP_SECRET_SENTINEL_296_TIMEOUT"
    waiter_argv = [sys.executable, "--secret", sentinel]
    argv_digest = hashlib.sha256(
        "\x1f".join(str(part) for part in waiter_argv).encode("utf-8")
    ).hexdigest()

    with (
        permits.acquire(
            "typecheck", session_id="holder", command=["a"], timeout_seconds=5
        ),
        pytest.raises(PermitTimeout),
        permits.acquire(
            "typecheck",
            session_id="waiter",
            command=waiter_argv,
            timeout_seconds=0.1,
            poll_interval=0.02,
        ),
    ):
        pass  # pragma: no cover - never reached

    assert not _permit_dir_contains(permits._permit_dir, sentinel)
    assert not _permit_dir_contains(permits._permit_dir, argv_digest)
    timeout_row = next(row for row in _rows(permits) if row["event"] == "timeout")
    assert "command" not in timeout_row
    assert "command_digest" not in timeout_row
    assert timeout_row["executable"] == os.path.basename(sys.executable)


def test_ledger_rotates_at_a_bounded_size(tmp_path, monkeypatch):
    import hermes_orchestrator.command_permits as command_permits_module

    monkeypatch.setattr(command_permits_module, "MAX_LEDGER_BYTES", 2000)
    permits = _fast_permits(tmp_path)

    for i in range(200):
        permits.ledger.append(
            {
                "event": "acquired", "permit_id": f"p{i}", "command_class": "typecheck",
                "session_id": "s", "wait_seconds": 0.0,
            }
        )

    rotated = permits.ledger.path.with_name(permits.ledger.path.name + ".1")
    assert rotated.exists()
    # Bounded going forward: the CURRENT file never grows unboundedly.
    assert permits.ledger.path.stat().st_size < 4000

    current_rows = permits.ledger.read(limit=10_000)
    # The reader only ever covers the current (post-rotation) file.
    assert all(row["permit_id"] != "p0" for row in current_rows)
    assert any(row["permit_id"] == "p199" for row in current_rows)


def test_spool_stays_bounded_under_sustained_publication_lock_contention(
    tmp_path, monkeypatch
):
    """INFRA-296 correction 4e219aa4 P4 reproduction: with the shared
    publication lock held continuously by another process, EVERY
    append is deferred to the P2 spool -- none can fold or rotate the
    ledger file, since both require the lock. Before this correction's
    spool bound, that meant unbounded growth under sustained
    contention even though the (unreachable, un-rotated) ledger file
    itself was still small. The spool's own cap must keep total
    retained evidence bounded regardless."""

    import hermes_orchestrator.command_permits as command_permits_module

    monkeypatch.setattr(command_permits_module, "MAX_SPOOL_BYTES", 4000)
    monkeypatch.setattr(command_permits_module, "MAX_SPOOL_FILES", 1000)
    permits = _fast_permits(tmp_path, evidence_lock_timeout=0.001)
    holder = _hold_ledger_lock_in_a_subprocess(permits.ledger._lock_path, 4.0)
    try:
        for i in range(300):
            outcome = permits.ledger.append(
                {
                    "event": "acquired",
                    "permit_id": f"contended-{i}",
                    "command_class": "typecheck",
                    "session_id": "s",
                    "wait_seconds": 0.0,
                }
            )
            assert outcome == "evidence_publication_deferred"

        spool_size = sum(
            entry.stat().st_size for entry in permits.ledger._spool_dir.glob("*.jsonl")
        )
        ledger_size = (
            permits.ledger.path.stat().st_size
            if permits.ledger.path.exists()
            else 0
        )
        rotated = permits.ledger.path.with_name(permits.ledger.path.name + ".1")
        rotated_size = rotated.stat().st_size if rotated.exists() else 0

        # Bounded throughout -- 300 rows at a real row's size would
        # otherwise have grown the spool far past this.
        assert spool_size <= 4000 + 512
        assert ledger_size + rotated_size + spool_size < 6000
    finally:
        holder.wait(timeout=10)


def test_concurrent_rotation_and_deferred_publication_leaves_no_fragments(
    tmp_path, monkeypatch
):
    """INFRA-296 correction 4e219aa4 P4: many threads appending at once
    against a small ``MAX_LEDGER_BYTES`` -- some winning the
    publication lock (and so folding the spool and rotating), others
    deferred to the spool -- must never produce a fragment, a fused
    row, a path race (two writers colliding on the same spool
    filename), or a current ledger file that keeps growing past its
    bound. Rotation is lossy for old rows by design (only the current
    file plus one rotated generation are kept), so this proves
    integrity and boundedness, not that every one of many rotations'
    worth of rows survives."""

    import hermes_orchestrator.command_permits as command_permits_module

    monkeypatch.setattr(command_permits_module, "MAX_LEDGER_BYTES", 3000)
    permits = _fast_permits(tmp_path, evidence_lock_timeout=0.01)

    writer_count = 8
    per_writer = 10
    errors: list[BaseException] = []

    def append_many(index: int) -> None:
        try:
            for j in range(per_writer):
                permits.ledger.append(
                    {
                        "event": "acquired",
                        "permit_id": f"w{index}-{j}",
                        "command_class": "typecheck",
                        "session_id": "s",
                        "wait_seconds": 0.0,
                    }
                )
        except BaseException as error:  # pragma: no cover - failure path
            errors.append(error)

    threads = [
        threading.Thread(target=append_many, args=(i,)) for i in range(writer_count)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    assert not errors  # no path race raised (e.g. a spool filename collision)

    permits.ledger._fold_spool_best_effort()

    seen: list[str] = []
    rotated = permits.ledger.path.with_name(permits.ledger.path.name + ".1")
    for candidate in [
        permits.ledger.path,
        rotated,
        *permits.ledger._spool_dir.glob("*.jsonl"),
    ]:
        if not candidate.exists():
            continue
        for line in candidate.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)  # never raises: no fragment, no fused rows
            seen.append(row["permit_id"])

    # No row was ever published twice, whatever the fold/rotation race.
    assert len(seen) == len(set(seen))
    # The current file itself never grew unboundedly despite sustained
    # concurrent contention between rotation and deferred publication.
    assert permits.ledger.path.stat().st_size < 6000
