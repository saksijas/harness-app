"""INFRA-598: the counted, per-seat ``heavy`` command permit.

A seat (a lead session plus every child it launched, which inherit the
lead's ``CLAUDE_CODE_SESSION_ID``) runs at most ``seat_heavy_slots``
(default 2) heavy verification jobs at once. Driven through the real
``command-permit`` CLI entry -- as genuine OS subprocesses where
concurrency matters -- against tmp state directories only.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path

import pytest

from hermes_orchestrator.command_permits import (
    CommandPermits,
    PermitTimeout,
    seat_key,
)

LEAD_A = "11111111-aaaa-4aaa-8aaa-000000000001"
LEAD_B = "22222222-bbbb-4bbb-8bbb-000000000002"


@dataclass(frozen=True)
class _Result:
    exit_code: int
    stdout: str
    stderr: str


def _cli(arguments: list[str]) -> _Result:
    from hermes_orchestrator.cli import main

    stdout, stderr = StringIO(), StringIO()
    try:
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(arguments)
    except SystemExit as error:
        code = int(error.code or 0)
    return _Result(code, stdout.getvalue(), stderr.getvalue())


def _base(configured_repo: tuple[Path, Path]) -> list[str]:
    repo_root, state_dir = configured_repo
    return ["--repo-root", str(repo_root), "--state-dir", str(state_dir)]


_WAIT_FOR_GO = (
    "import pathlib, sys, time\n"
    "work = pathlib.Path(sys.argv[1])\n"
    "(work / ('started-' + sys.argv[2])).touch()\n"
    "deadline = time.monotonic() + 60\n"
    "while not (work / ('go-' + sys.argv[2])).exists():\n"
    "    if time.monotonic() > deadline:\n"
    "        sys.exit(9)\n"
    "    time.sleep(0.02)\n"
)


class _Job:
    """One real ``command-permit run --class heavy`` process whose
    wrapped command marks ``started-<name>`` and then waits for
    ``go-<name>``."""

    def __init__(
        self,
        configured_repo: tuple[Path, Path],
        work: Path,
        name: str,
        *,
        session: str | None,
        command_class: str = "heavy",
        env: dict[str, str] | None = None,
    ) -> None:
        self.work = work
        self.name = name
        session_args = [] if session is None else ["--session", session]
        self.process = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import sys; from hermes_orchestrator.cli import main; "
                "sys.exit(main(sys.argv[1:]))",
                *_base(configured_repo),
                "command-permit",
                "run",
                "--class",
                command_class,
                *session_args,
                "--",
                sys.executable,
                "-c",
                _WAIT_FOR_GO,
                str(work),
                name,
            ],
            env=env,
        )

    @property
    def started(self) -> bool:
        return (self.work / f"started-{self.name}").exists()

    def go(self) -> int:
        (self.work / f"go-{self.name}").touch()
        return self.process.wait(timeout=30)

    def kill(self) -> None:
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait(timeout=10)


def _wait_until(predicate, *, seconds: float = 20.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _clean_env() -> dict[str, str]:
    env = dict(os.environ)
    env.pop("CLAUDE_CODE_SESSION_ID", None)
    env.pop("CLAUDE_SESSION_ID", None)
    return env


@pytest.fixture
def work(tmp_path: Path) -> Path:
    directory = tmp_path / "work"
    directory.mkdir()
    return directory


def test_third_heavy_run_of_a_seat_waits_and_other_seats_are_unaffected(
    configured_repo: tuple[Path, Path], work: Path
) -> None:
    permits = CommandPermits(configured_repo[1] / "permits")
    env = _clean_env()
    jobs: list[_Job] = []
    try:
        first = _Job(configured_repo, work, "a1", session=LEAD_A, env=env)
        second = _Job(configured_repo, work, "a2", session=LEAD_A, env=env)
        jobs += [first, second]
        assert _wait_until(lambda: first.started and second.started)

        third = _Job(configured_repo, work, "a3", session=LEAD_A, env=env)
        jobs.append(third)
        # The third run of the SAME seat queues: a live waiter for LEAD_A,
        # and its wrapped command never starts while both slots are held.
        assert _wait_until(lambda: permits.waiting_sessions("heavy") == [LEAD_A])
        time.sleep(0.6)
        assert not third.started

        # Another seat is unaffected by LEAD_A's full slots.
        other = _Job(configured_repo, work, "b1", session=LEAD_B, env=env)
        jobs.append(other)
        assert _wait_until(lambda: other.started)
        assert not third.started

        listing = _cli(
            [
                *_base(configured_repo),
                "command-permit",
                "holder",
                "--class",
                "heavy",
                "--json",
            ]
        )
        assert listing.exit_code == 0, listing.stderr
        seats = json.loads(listing.stdout)["seats"]
        assert sorted(seats) == [LEAD_A, LEAD_B]
        assert sorted(holder["slot"] for holder in seats[LEAD_A]) == [0, 1]
        assert [holder["slot"] for holder in seats[LEAD_B]] == [0]
        assert not any(h["stale"] for held in seats.values() for h in held)

        report = _cli([*_base(configured_repo), "command-permit", "report", "--json"])
        assert report.exit_code == 0, report.stderr
        usage = json.loads(report.stdout)["seat_usage"]
        assert usage["slots_per_seat"] == 2
        assert usage["seats"][LEAD_A]["holding"] == 2
        assert usage["seats"][LEAD_A]["waiting"] == 1
        assert usage["seats"][LEAD_B]["holding"] == 1
        assert usage["seats"][LEAD_B]["waiting"] == 0

        # One of LEAD_A's two finishes: the third is admitted.
        assert first.go() == 0
        assert _wait_until(lambda: third.started)
        assert second.go() == 0
        assert third.go() == 0
        assert other.go() == 0
    finally:
        for job in jobs:
            job.kill()

    assert permits.holders("heavy") == []
    report = json.loads(
        _cli([*_base(configured_repo), "command-permit", "report", "--json"]).stdout
    )
    seat_a = report["seat_usage"]["seats"][LEAD_A]
    assert (seat_a["acquisitions"], seat_a["releases"], seat_a["holding"]) == (3, 3, 0)
    assert seat_a["wait_seconds"]["max"] > 0.5
    text = _cli([*_base(configured_repo), "command-permit", "report"]).stdout
    assert f"heavy seat={LEAD_A}: holding=0/2 waiting=0 acquisitions=3" in text


def test_children_default_to_the_lead_session_from_the_environment(
    configured_repo: tuple[Path, Path], work: Path
) -> None:
    """A child passes no ``--session``: ``CLAUDE_CODE_SESSION_ID`` (which
    Claude Code exports with the LEAD's id to a sub-agent's Bash calls)
    decides its seat, so two children fill their lead's two slots."""

    permits = CommandPermits(configured_repo[1] / "permits")
    env = {**_clean_env(), "CLAUDE_CODE_SESSION_ID": LEAD_A}
    jobs = [
        _Job(configured_repo, work, f"c{index}", session=None, env=env)
        for index in range(3)
    ]
    try:
        assert _wait_until(lambda: sum(job.started for job in jobs) == 2)
        assert _wait_until(lambda: permits.waiting_sessions("heavy") == [LEAD_A])
        held = permits.holders("heavy", session_id=LEAD_A)
        assert [holder.session_id for holder in held] == [LEAD_A, LEAD_A]
        running = [job for job in jobs if job.started]
        assert running[0].go() == 0
        assert _wait_until(lambda: all(job.started for job in jobs))
    finally:
        for job in jobs:
            (work / f"go-{job.name}").touch()
        for job in jobs:
            job.process.wait(timeout=30)
            job.kill()


def test_a_killed_holder_does_not_leak_its_slot(
    configured_repo: tuple[Path, Path], work: Path
) -> None:
    permits = CommandPermits(configured_repo[1] / "permits")
    job = _Job(configured_repo, work, "dead", session=LEAD_A, env=_clean_env())
    wrapped: list[int] = []
    try:
        assert _wait_until(lambda: job.started)
        import psutil

        wrapped = [child.pid for child in psutil.Process(job.process.pid).children()]
        job.process.send_signal(signal.SIGKILL)
        job.process.wait(timeout=10)
    finally:
        for pid in wrapped:
            with __import__("contextlib").suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        job.kill()

    # The dead holder's sidecar survives, flagged stale ...
    held = permits.holders("heavy", session_id=LEAD_A)
    assert [(holder.slot, holder.stale) for holder in held] == [(0, True)]
    # ... but the OS freed its lock: both of the seat's slots are free.
    with (
        permits.acquire(
            "heavy", session_id=LEAD_A, command=["pytest"], timeout_seconds=2
        ),
        permits.acquire(
            "heavy", session_id=LEAD_A, command=["pytest"], timeout_seconds=2
        ),
    ):
        live = permits.holders("heavy", session_id=LEAD_A)
        assert sorted((h.slot, h.stale) for h in live) == [(0, False), (1, False)]
        with (
            pytest.raises(PermitTimeout) as refused,
            permits.acquire(
                "heavy", session_id=LEAD_A, command=["pytest"], timeout_seconds=0.2
            ),
        ):
            pass
        assert refused.value.holder is not None
        assert refused.value.holder.session_id == LEAD_A


def test_competing_acquires_for_the_last_slot_admit_exactly_one(
    tmp_path: Path,
) -> None:
    """Two independent openers (separate ``CommandPermits`` and open file
    descriptions) race for a seat's last free slot: flock admits one."""

    permit_dir = tmp_path / "permits"
    holder = CommandPermits(permit_dir)
    contenders = [CommandPermits(permit_dir), CommandPermits(permit_dir)]
    barrier = threading.Barrier(2)
    outcomes: list[str] = []
    release = threading.Event()

    def contend(permits: CommandPermits) -> None:
        barrier.wait()
        try:
            with permits.acquire(
                "heavy", session_id=LEAD_A, command=["x"], timeout_seconds=0.5
            ):
                outcomes.append("won")
                release.wait(5)
        except PermitTimeout:
            outcomes.append("refused")

    with holder.acquire("heavy", session_id=LEAD_A, command=["x"], timeout_seconds=1):
        threads = [threading.Thread(target=contend, args=(p,)) for p in contenders]
        for thread in threads:
            thread.start()
        assert _wait_until(lambda: len(outcomes) == 2, seconds=5)
        release.set()
        for thread in threads:
            thread.join(5)
    assert sorted(outcomes) == ["refused", "won"]


def test_release_is_idempotent_and_removes_only_its_own_slot(tmp_path: Path) -> None:
    permits = CommandPermits(tmp_path / "permits")
    with (
        permits.acquire(
            "heavy", session_id=LEAD_A, command=["a"], timeout_seconds=1
        ) as first,
        permits.acquire("heavy", session_id=LEAD_A, command=["b"], timeout_seconds=1),
    ):
        first.release()
        first.release()  # replay: a no-op
        remaining = permits.holders("heavy")
        assert [(h.slot, h.command) for h in remaining] == [(1, ["b"])]
        # The freed slot is reusable while slot 1 is still held.
        with permits.acquire(
            "heavy", session_id=LEAD_A, command=["c"], timeout_seconds=1
        ):
            assert sorted(h.slot for h in permits.holders("heavy")) == [0, 1]
    assert permits.holders("heavy") == []
    rows = permits.ledger.read()
    released = [row for row in rows if row["event"] == "released"]
    assert len(released) == 3
    assert len({row["permit_id"] for row in released}) == 3
    assert {row["slot"] for row in rows} == {0, 1}
    assert {
        row["admission_mode_effective"]
        for row in rows
        if "admission_mode_effective" in row
    } == {"seat_counted"}


def test_typecheck_stays_exclusive_host_wide_across_seats(
    configured_repo: tuple[Path, Path],
) -> None:
    permits = CommandPermits(configured_repo[1] / "permits")
    with permits.acquire(
        "typecheck", session_id=LEAD_A, command=["tsc"], timeout_seconds=1
    ):
        refused = _cli(
            [
                *_base(configured_repo),
                "command-permit",
                "run",
                "--class",
                "typecheck",
                "--session",
                LEAD_B,
                "--timeout",
                "0.2",
                "--",
                sys.executable,
                "-c",
                "pass",
            ]
        )
        # A heavy run for the same seat is a different class: unaffected.
        admitted = _cli(
            [
                *_base(configured_repo),
                "command-permit",
                "run",
                "--class",
                "heavy",
                "--session",
                LEAD_A,
                "--timeout",
                "1",
                "--",
                sys.executable,
                "-c",
                "pass",
            ]
        )
    assert refused.exit_code == os.EX_TEMPFAIL
    assert LEAD_A in refused.stderr
    assert admitted.exit_code == 0, admitted.stderr
    assert not any(
        permit_dir_file.name.startswith("typecheck.seat-")
        for permit_dir_file in (configured_repo[1] / "permits").iterdir()
    )


def test_typecheck_counts_toward_the_seats_two_heavy_slots(
    configured_repo: tuple[Path, Path], work: Path
) -> None:
    """INFRA-598 critique finding 1 (blocking): a typecheck is itself a
    heavy verification job, so acquiring it must ALSO take a seat heavy
    slot -- in code, not only in the lead/merger prompts' text. With
    LEAD_A's two heavy slots already held, a typecheck for LEAD_A waits
    on its OWN nested heavy-slot acquisition (never even reaching the
    typecheck exclusive lock); a typecheck for a different seat, with
    its own two unused slots, is unaffected."""

    permits = CommandPermits(configured_repo[1] / "permits")
    env = _clean_env()
    jobs: list[_Job] = []
    try:
        first = _Job(configured_repo, work, "h1", session=LEAD_A, env=env)
        second = _Job(configured_repo, work, "h2", session=LEAD_A, env=env)
        jobs += [first, second]
        assert _wait_until(lambda: first.started and second.started)

        refused = _cli(
            [
                *_base(configured_repo),
                "command-permit",
                "run",
                "--class",
                "typecheck",
                "--session",
                LEAD_A,
                "--timeout",
                "0.5",
                "--",
                sys.executable,
                "-c",
                "pass",
            ]
        )
        assert refused.exit_code == os.EX_TEMPFAIL, refused.stderr
        # The refusal happened waiting for the seat slot: the typecheck
        # exclusive lock was never even contended for.
        assert permits.holder("typecheck") is None

        admitted = _cli(
            [
                *_base(configured_repo),
                "command-permit",
                "run",
                "--class",
                "typecheck",
                "--session",
                LEAD_B,
                "--timeout",
                "2",
                "--",
                sys.executable,
                "-c",
                "pass",
            ]
        )
        assert admitted.exit_code == 0, admitted.stderr

        assert first.go() == 0
        assert second.go() == 0
    finally:
        for job in jobs:
            job.kill()


def test_sigterm_on_the_wrapper_terminates_and_reaps_the_child_and_frees_the_slot(
    configured_repo: tuple[Path, Path], work: Path
) -> None:
    """INFRA-598 critique finding 2: SIGTERM and SIGHUP have no default
    Python exception (unlike SIGINT, which already raises
    KeyboardInterrupt), so without an explicit handler a signal
    delivered while the wrapper blocks in the wrapped child's
    ``process.wait()`` would just retry the interrupted syscall --
    ``CommandPermits.run``'s ``except BaseException:
    _terminate_and_reap(process)`` would never run, and the wrapped
    child (plus the slot it holds) would outlive the wrapper. Proves
    both halves: the wrapped child is actually gone, and the seat slot
    is free, once the wrapper itself has exited."""

    permits = CommandPermits(configured_repo[1] / "permits")
    job = _Job(configured_repo, work, "sigterm", session=LEAD_A, env=_clean_env())
    wrapped: list[int] = []
    try:
        assert _wait_until(lambda: job.started)
        import psutil

        wrapped = [child.pid for child in psutil.Process(job.process.pid).children()]
        assert wrapped, "expected the wrapper to have spawned the wrapped child"

        job.process.send_signal(signal.SIGTERM)
        assert job.process.wait(timeout=10) == 128 + signal.SIGTERM
        # The child was terminated and reaped BEFORE the wrapper exited.
        assert not any(psutil.pid_exists(pid) for pid in wrapped)
    finally:
        for pid in wrapped:
            with __import__("contextlib").suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        job.kill()

    assert permits.holders("heavy") == []


def test_host_status_heavy_commands_entry_counts_running_and_waiting(
    configured_repo: tuple[Path, Path], work: Path
) -> None:
    """INFRA-598 critique finding 3: host status's heavy_commands must
    carry a 'heavy' entry whose running is the live (non-stale) HOLDER
    COUNT -- the counted class can have more holders than the 0/1 every
    exclusive class's single sidecar gives -- and whose waiting is
    permits.waiting('heavy')."""

    permits = CommandPermits(configured_repo[1] / "permits")
    idle = _cli([*_base(configured_repo), "host-pressure", "--json"])
    assert idle.exit_code == 0, idle.stderr
    assert json.loads(idle.stdout)["heavy_commands"]["heavy"] == {
        "running": 0,
        "waiting": 0,
    }

    jobs = [
        _Job(configured_repo, work, f"h{index}", session=LEAD_A, env=_clean_env())
        for index in range(2)
    ]
    try:
        assert _wait_until(lambda: all(job.started for job in jobs))
        third = _Job(configured_repo, work, "h2", session=LEAD_A, env=_clean_env())
        jobs.append(third)
        assert _wait_until(lambda: permits.waiting_sessions("heavy") == [LEAD_A])

        busy = _cli([*_base(configured_repo), "host-pressure", "--json"])
        assert busy.exit_code == 0, busy.stderr
        assert json.loads(busy.stdout)["heavy_commands"]["heavy"] == {
            "running": 2,
            "waiting": 1,
        }
    finally:
        for job in jobs:
            job.kill()


def test_seat_slots_come_from_one_config_value(
    configured_repo: tuple[Path, Path],
) -> None:
    repo_root, state_dir = configured_repo
    (repo_root / "config" / "policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n"
        "throughput:\n  seat_heavy_slots: 1\n",
        encoding="utf-8",
    )
    permits = CommandPermits(state_dir / "permits")
    with permits.acquire("heavy", session_id=LEAD_A, command=["x"], timeout_seconds=1):
        refused = _cli(
            [
                *_base(configured_repo),
                "command-permit",
                "run",
                "--class",
                "heavy",
                "--session",
                LEAD_A,
                "--timeout",
                "0.2",
                "--",
                sys.executable,
                "-c",
                "pass",
            ]
        )
    assert refused.exit_code == os.EX_TEMPFAIL
    assert "heavy" in refused.stderr
    report = json.loads(
        _cli([*_base(configured_repo), "command-permit", "report", "--json"]).stdout
    )
    assert report["seat_usage"]["slots_per_seat"] == 1
    assert report["seat_usage"]["seats"][LEAD_A]["timeouts"] == 1


def test_holder_text_output_and_free(configured_repo: tuple[Path, Path]) -> None:
    free = _cli(
        [*_base(configured_repo), "command-permit", "holder", "--class", "heavy"]
    )
    assert (free.exit_code, free.stdout.strip()) == (0, "free")
    permits = CommandPermits(configured_repo[1] / "permits")
    with permits.acquire("heavy", session_id=LEAD_B, command=["x"], timeout_seconds=1):
        text = _cli(
            [*_base(configured_repo), "command-permit", "holder", "--class", "heavy"]
        ).stdout
        mine = _cli(
            [
                *_base(configured_repo),
                "command-permit",
                "holder",
                "--class",
                "heavy",
                "--session",
                LEAD_A,
                "--json",
            ]
        ).stdout
    assert f"seat={LEAD_B} holding=1" in text
    assert f"slot=0 pid={os.getpid()}" in text
    assert json.loads(mine) == {"class": "heavy", "seats": {}}


def test_seat_key_is_filename_safe_and_stable() -> None:
    assert seat_key(LEAD_A) == seat_key(LEAD_A)
    assert seat_key(LEAD_A) != seat_key(LEAD_B)
    assert seat_key("../../etc/passwd").isalnum()
