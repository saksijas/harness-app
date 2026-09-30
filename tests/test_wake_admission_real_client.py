"""Sol 1eab7d17 C03: the single admission deadline plus its bounded
cleanup must hold against the REAL production ``CodexRpcClient`` -- never
a double -- and returning from that cleanup must never abandon the
spawned RPC process/group or its registry custody.

Two real subprocess doubles exercise this:

* SILENT never answers ``initialize`` at all -- the admission connect
  itself must expire and abort within budget.
* IGNORES_EOF completes the handshake and answers the scan, but refuses
  to exit on stdin EOF (and ignores SIGTERM) -- the bounded ``close``
  must overrun its cleanup tolerance and fall back to ``abort`` (a
  process-group SIGKILL), never leave the child running.

A third test exercises :meth:`CodexRpcClient.abort` directly.
"""

# ruff: noqa: F811 -- the ``database``/``manifest_root`` fixtures are
# imported by name (per the child brief) so pytest can see them; every
# test function's same-named parameter is that fixture request, not a
# real redefinition.

from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.codex_desktop_ipc import OwnerStartOutcome
from hermes_orchestrator.codex_queue import (
    _ADMISSION_CLEANUP_SECONDS,
    CodexQueueDelivery,
)
from hermes_orchestrator.codex_rpc import CodexRpcClient
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.processes import ProcessRegistry
from tests.test_codex_queue import (
    _instant_sleep,
    _RecordingJournal,
    database,  # noqa: F401
    make_merger,
    manifest_root,  # noqa: F401
    stored_channel,
    wake_event,
)

# -- scripted subprocess doubles (written to tmp_path, run under
# ``sys.executable``) -----------------------------------------------------

_SILENT_SCRIPT = """
import time

# Never reads, never writes: the ``initialize`` handshake never
# completes. Dies only by signal.
while True:
    time.sleep(0.05)
"""

_IGNORES_EOF_SCRIPT = """
import json
import signal
import sys
import time

# Only a SIGKILL of the whole process group ends this script -- it
# refuses to exit on stdin EOF and ignores SIGTERM.
signal.signal(signal.SIGTERM, signal.SIG_IGN)

RESPONSE_DELAY = 0.3


def emit(message):
    sys.stdout.write(json.dumps(message) + "\\n")
    sys.stdout.flush()


for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    message = json.loads(line)
    if "id" not in message:
        continue
    method = message.get("method")
    if method == "initialize":
        emit(
            {
                "id": message["id"],
                "result": {
                    "codexHome": "/tmp/codex-home",
                    "platformFamily": "unix",
                    "platformOs": "macos",
                    "userAgent": "fake-codex",
                },
            }
        )
        continue
    # Slow enough that a small admission budget expires mid-scan.
    time.sleep(RESPONSE_DELAY)
    if method == "thread/turns/list":
        result = {"data": []}
    elif method == "thread/items/list":
        result = {"data": []}
    elif method == "thread/queue/list":
        result = {"items": []}
    else:
        result = {}
    emit({"id": message["id"], "result": result})

while True:
    time.sleep(0.1)
"""


def _write_script(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


class _FastIdleRpc:
    """Fast classification double: an empty turn history reads as idle
    instantly, so ``_classify_thread_state`` -- which awaits
    ``client.start()`` directly, with no admission deadline around it at
    all -- never touches the real, unresponsive subprocess. Every
    connection after this first one is the real client under test, so
    the measured elapsed time below belongs entirely to the bounded
    admission probe."""

    async def start(self) -> None:
        return None

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        return {"data": []}

    async def close(self) -> None:
        return None


class _OwnerStartDouble:
    """Reports the desktop owner accepted the start. ``thread_activity``
    is deliberately not implemented: the idle classification above never
    reaches the stale-turn branch that would consult it."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str | None]] = []

    async def start(
        self, thread_id: str, message: str, *, cwd: str | None = None
    ) -> OwnerStartOutcome:
        self.calls.append((thread_id, message, cwd))
        return OwnerStartOutcome(
            started=True, owner_client_id="owner-1", reason="owner_started"
        )


class _RpcFactorySwitcher:
    """First call (thread classification) returns the fast fake; every
    call after that returns the one real client, built lazily and
    reused if ever asked for twice."""

    def __init__(self, build_real: Any) -> None:
        self._build_real = build_real
        self.calls = 0
        self.real_client: Any = None

    def __call__(self) -> Any:
        self.calls += 1
        if self.calls == 1:
            return _FastIdleRpc()
        if self.real_client is None:
            self.real_client = self._build_real()
        return self.real_client


def _capturing_process_factory(
    captured: list[asyncio.subprocess.Process],
) -> Any:
    """Wrap ``asyncio.create_subprocess_exec`` so the test can inspect
    the exact spawned ``Process`` after teardown."""

    async def factory(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        process = await asyncio.create_subprocess_exec(*args, **kwargs)
        captured.append(process)
        return process

    return factory


def _other_tasks() -> set[asyncio.Task[Any]]:
    current = asyncio.current_task()
    return {task for task in asyncio.all_tasks() if task is not current}


@pytest.fixture
def processes(database: Database) -> ProcessRegistry:
    return ProcessRegistry(database, EventStore(database), grace_seconds=1.0)


@pytest.mark.asyncio
async def test_silent_handshake_expires_and_kills_the_real_child(
    tmp_path: Path,
    database: Database,
    manifest_root: Path,
    processes: ProcessRegistry,
) -> None:
    stored_channel(database)
    merger = make_merger(database)
    script = _write_script(tmp_path, "silent_server.py", _SILENT_SCRIPT)
    captured: list[asyncio.subprocess.Process] = []

    def build_real() -> CodexRpcClient:
        return CodexRpcClient(
            [sys.executable, str(script)],
            processes=processes,
            project_key="demo",
            process_factory=_capturing_process_factory(captured),
        )

    switcher = _RpcFactorySwitcher(build_real)
    owner = _OwnerStartDouble()
    journal = _RecordingJournal()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        owner_start=owner,
        rpc_factory=switcher,
        admission_wait_seconds=0.05,
        admission_poll_seconds=0.01,
        processes=processes,
        sleep=_instant_sleep,
        journal=journal,
    )
    event = wake_event(manifest_root, event_id="evt-silent", candidate_sha="3" * 40)

    before = _other_tasks()
    started_at = time.monotonic()
    result = await delivery.deliver("demo", event)
    elapsed = time.monotonic() - started_at
    after = _other_tasks()

    # Sol 1eab7d17 C03 evidence: the buggy path took 5.059s on this
    # exact scenario. The fixed deadline plus its documented cleanup
    # tolerance must hold well clear of that, and decisively under 2s.
    assert elapsed <= 0.05 + _ADMISSION_CLEANUP_SECONDS + 0.3, elapsed
    assert elapsed < 2.0, elapsed

    assert (result.delivered, result.started, result.reason) == (
        False,
        False,
        "admission_uncertain",
    )
    assert switcher.calls == 2  # classification, then the real probe
    assert len(owner.calls) == 1

    row = database.execute(
        "SELECT state, claim_token, dispatch_key, input_digest, dispatched_at, "
        "admission_kind, admission_proof_json, admitted_at "
        "FROM wake_deliveries WHERE event_id = ?",
        (event.event_id,),
    ).fetchone()
    assert row["state"] == "pending"
    assert row["claim_token"] is None
    assert row["dispatch_key"] is not None
    assert row["input_digest"] is not None
    assert row["dispatched_at"] is not None
    assert row["admission_kind"] is None
    assert row["admission_proof_json"] is None
    assert row["admitted_at"] is None

    assert len(captured) == 1
    process = captured[0]
    pid = process.pid
    assert process.returncode == -9
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    with pytest.raises(ProcessLookupError):
        os.killpg(pid, 0)

    lease_row = database.execute(
        "SELECT state, stop_reason, exit_code FROM process_leases "
        "WHERE kind = 'codex_app_server'"
    ).fetchone()
    assert lease_row is not None
    assert lease_row["state"] == "stopped"
    assert lease_row["stop_reason"] == "exited"
    assert lease_row["exit_code"] == -9

    leaked = after - before
    assert not leaked, f"leaked tasks from the client: {leaked}"


@pytest.mark.asyncio
async def test_ignores_eof_handshake_is_bounded_and_killed_on_close_overrun(
    tmp_path: Path,
    database: Database,
    manifest_root: Path,
    processes: ProcessRegistry,
) -> None:
    stored_channel(database)
    merger = make_merger(database)
    script = _write_script(tmp_path, "ignores_eof_server.py", _IGNORES_EOF_SCRIPT)
    captured: list[asyncio.subprocess.Process] = []

    def build_real() -> CodexRpcClient:
        return CodexRpcClient(
            [sys.executable, str(script)],
            processes=processes,
            project_key="demo",
            process_factory=_capturing_process_factory(captured),
        )

    switcher = _RpcFactorySwitcher(build_real)
    owner = _OwnerStartDouble()
    journal = _RecordingJournal()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        owner_start=owner,
        rpc_factory=switcher,
        # Large enough that the handshake (answered instantly) always
        # completes, small enough that the first post-handshake scan
        # request -- deliberately slowed on the script side -- expires
        # mid-scan, exercising the abort path (never a complete-but-slow
        # scan that just happens to finish inside the budget).
        admission_wait_seconds=0.15,
        admission_poll_seconds=0.02,
        processes=processes,
        sleep=_instant_sleep,
        journal=journal,
    )
    event = wake_event(
        manifest_root, event_id="evt-ignores-eof", candidate_sha="4" * 40
    )

    before = _other_tasks()
    started_at = time.monotonic()
    result = await delivery.deliver("demo", event)
    elapsed = time.monotonic() - started_at
    after = _other_tasks()

    assert elapsed < 2.0, elapsed

    assert result.delivered is False
    assert result.started is False
    # A complete-but-empty scan (admission_unproven) is acceptable if the
    # scan happens to finish inside the budget; the script is timed so it
    # normally does not, and the deadline expires mid-scan instead
    # (admission_uncertain) -- either way the row/receipt/lease facts
    # below must hold.
    assert result.reason in ("admission_uncertain", "admission_unproven")

    row = database.execute(
        "SELECT state, claim_token, dispatch_key, input_digest, dispatched_at, "
        "admission_kind, admission_proof_json, admitted_at "
        "FROM wake_deliveries WHERE event_id = ?",
        (event.event_id,),
    ).fetchone()
    assert row["state"] == "pending"
    assert row["claim_token"] is None
    assert row["dispatch_key"] is not None
    assert row["input_digest"] is not None
    assert row["dispatched_at"] is not None
    assert row["admission_kind"] is None
    assert row["admission_proof_json"] is None
    assert row["admitted_at"] is None

    assert len(captured) == 1
    process = captured[0]
    pid = process.pid
    # The child answered the handshake and ignores both EOF and
    # SIGTERM, so a graceful close can never end it -- only the
    # overrun-triggered abort's SIGKILL does.
    assert process.returncode == -9
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    with pytest.raises(ProcessLookupError):
        os.killpg(pid, 0)

    lease_row = database.execute(
        "SELECT state, stop_reason, exit_code FROM process_leases "
        "WHERE kind = 'codex_app_server'"
    ).fetchone()
    assert lease_row is not None
    assert lease_row["state"] == "stopped"
    assert lease_row["stop_reason"] == "exited"
    assert lease_row["exit_code"] == -9

    leaked = after - before
    assert not leaked, f"leaked tasks from the client: {leaked}"


@pytest.mark.asyncio
async def test_client_abort_is_bounded_idempotent_and_settles_the_lease(
    tmp_path: Path,
    database: Database,
    processes: ProcessRegistry,
) -> None:
    script = _write_script(tmp_path, "ignores_eof_direct.py", _IGNORES_EOF_SCRIPT)
    captured: list[asyncio.subprocess.Process] = []
    client = CodexRpcClient(
        [sys.executable, str(script)],
        processes=processes,
        project_key="demo",
        process_factory=_capturing_process_factory(captured),
    )
    await client.start()
    assert len(captured) == 1
    process = captured[0]
    pid = process.pid

    started_at = time.monotonic()
    await client.abort()
    elapsed = time.monotonic() - started_at

    assert elapsed < 1.0, elapsed
    assert process.returncode == -9
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    with pytest.raises(ProcessLookupError):
        os.killpg(pid, 0)

    lease_row = database.execute(
        "SELECT state, stop_reason, exit_code, updated_at FROM process_leases "
        "WHERE kind = 'codex_app_server'"
    ).fetchone()
    assert lease_row is not None
    assert lease_row["state"] == "stopped"
    assert lease_row["stop_reason"] == "exited"
    assert lease_row["exit_code"] == -9

    # A second abort() is a no-op: no exception, no re-signal, and the
    # already-settled lease row is left untouched.
    await client.abort()
    still_row = database.execute(
        "SELECT state, exit_code, updated_at FROM process_leases "
        "WHERE kind = 'codex_app_server'"
    ).fetchone()
    assert (still_row["state"], still_row["exit_code"]) == ("stopped", -9)
    assert still_row["updated_at"] == lease_row["updated_at"]

    # A subsequent close() is also a no-op: no exception raised.
    await client.close()

    # abort() on a client that was never started is a no-op too.
    fresh = CodexRpcClient(
        [sys.executable, str(script)],
        processes=processes,
        project_key="demo",
    )
    fresh_started_at = time.monotonic()
    await fresh.abort()
    assert time.monotonic() - fresh_started_at < 1.0


# -- Sol bdad038c correction: the leader exiting on its own must never
# settle group custody while a forked descendant still holds the group
# and its stdio pipes. Three more real-subprocess scripts exercise the
# exact defect described in the evidence: the leader forks a child that
# retains stdio, ignores SIGTERM, and then the leader exits 0 -- long
# before ``os.killpg(original_pgid, 0)`` would ever raise on its own.
# -------------------------------------------------------------------------

_FORK_AND_EXIT_SCRIPT = """
import os
import signal
import time

# Leader forks immediately, WITHOUT ever reading stdin or answering
# ``initialize``, then exits 0 right away (os._exit skips atexit so
# nothing extra runs). The descendant inherits stdin/stdout/stderr,
# ignores SIGTERM, and never exits except by SIGKILL of the whole
# process group -- it is what must still be killed after the leader is
# already gone.
pid = os.fork()
if pid == 0:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    while True:
        time.sleep(0.1)
else:
    os._exit(0)
"""

# Answers ``initialize`` and the admission scan (each after a 0.04s
# reply delay, mirroring the existing ignored-EOF script so a 0.05s
# admission budget expires mid-scan), then forks a descendant exactly
# like ``_FORK_AND_EXIT_SCRIPT``'s and exits 0 as the leader -- either
# on stdin EOF (``__MODE__`` "eof", exercising a bounded graceful
# ``close()``) or immediately after the handshake (``__MODE__``
# "immediate", so the leader is already gone before the deadline even
# reaches the scan).
_HANDSHAKE_THEN_FORK_TEMPLATE = """
import json
import os
import signal
import sys
import time

MODE = "__MODE__"


def emit(message):
    sys.stdout.write(json.dumps(message) + "\\n")
    sys.stdout.flush()


def fork_and_exit():
    pid = os.fork()
    if pid == 0:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        while True:
            time.sleep(0.1)
    else:
        os._exit(0)


for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    message = json.loads(line)
    if "id" not in message:
        continue
    method = message.get("method")
    if method == "initialize":
        emit(
            {
                "id": message["id"],
                "result": {
                    "codexHome": "/tmp/codex-home",
                    "platformFamily": "unix",
                    "platformOs": "macos",
                    "userAgent": "fake-codex",
                },
            }
        )
        if MODE == "immediate":
            fork_and_exit()
        continue
    time.sleep(0.04)
    if method == "thread/turns/list":
        result = {"data": []}
    elif method == "thread/items/list":
        result = {"data": []}
    elif method == "thread/queue/list":
        result = {"items": []}
    else:
        result = {}
    emit({"id": message["id"], "result": result})

# stdin hit EOF -- e.g. a graceful ``close()`` closed it.
if MODE == "eof":
    fork_and_exit()
else:
    os._exit(0)
"""


def _write_handshake_then_fork_script(tmp_path: Path, name: str, mode: str) -> Path:
    text = _HANDSHAKE_THEN_FORK_TEMPLATE.replace("__MODE__", mode)
    return _write_script(tmp_path, name, text)


async def _assert_group_gone(pgid: int, *, timeout: float = 1.0) -> None:
    """Test-side allowance for the OS (launchd on macOS) to finish
    reaping a SIGKILLed zombie descendant, decoupled from production's
    own (shorter) :data:`_GROUP_REAP_SECONDS` verification window --
    this loop spends real, but bounded, TEST time, never production
    time, and only confirms what production already claimed."""

    deadline = time.monotonic() + timeout
    while True:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return
        if time.monotonic() >= deadline:
            pytest.fail(
                f"process group {pgid} still has a surviving member "
                f"after {timeout}s"
            )
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_leader_exits_before_handshake_expiry_descendant_group_is_killed(
    tmp_path: Path,
    database: Database,
    manifest_root: Path,
    processes: ProcessRegistry,
) -> None:
    stored_channel(database)
    merger = make_merger(database)
    script = _write_script(tmp_path, "fork_and_exit_server.py", _FORK_AND_EXIT_SCRIPT)
    captured: list[asyncio.subprocess.Process] = []

    def build_real() -> CodexRpcClient:
        return CodexRpcClient(
            [sys.executable, str(script)],
            processes=processes,
            project_key="demo",
            process_factory=_capturing_process_factory(captured),
        )

    switcher = _RpcFactorySwitcher(build_real)
    owner = _OwnerStartDouble()
    journal = _RecordingJournal()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        owner_start=owner,
        rpc_factory=switcher,
        admission_wait_seconds=0.05,
        admission_poll_seconds=0.01,
        processes=processes,
        sleep=_instant_sleep,
        journal=journal,
    )
    event = wake_event(manifest_root, event_id="evt-fork-exit", candidate_sha="5" * 40)

    before = _other_tasks()
    started_at = time.monotonic()
    result = await delivery.deliver("demo", event)
    elapsed = time.monotonic() - started_at
    after = _other_tasks()

    # Same tolerance as the silent-handshake control: one admission
    # budget plus the bounded cleanup tolerance, decisively under 2s.
    assert elapsed <= 0.05 + _ADMISSION_CLEANUP_SECONDS + 0.5, elapsed
    assert elapsed < 2.0, elapsed

    assert result.delivered is False
    assert result.started is False
    assert result.reason in ("admission_uncertain", "admission_unproven")
    assert switcher.calls == 2  # classification, then the real probe
    assert len(owner.calls) == 1

    row = database.execute(
        "SELECT state, claim_token, dispatch_key, input_digest, dispatched_at, "
        "admission_kind, admission_proof_json, admitted_at "
        "FROM wake_deliveries WHERE event_id = ?",
        (event.event_id,),
    ).fetchone()
    assert row["state"] == "pending"
    assert row["claim_token"] is None
    assert row["dispatch_key"] is not None
    assert row["input_digest"] is not None
    assert row["dispatched_at"] is not None
    assert row["admission_kind"] is None
    assert row["admission_proof_json"] is None
    assert row["admitted_at"] is None

    assert len(captured) == 1
    process = captured[0]
    pid = process.pid
    # The leader never answered ``initialize`` at all -- it forked and
    # exited 0 on its own, well before the deadline fired.
    assert process.returncode == 0

    # The group is verified gone (allowing real, bounded TEST time for
    # the OS to finish reaping the SIGKILLed descendant) BEFORE custody
    # is asserted settled, per the Sol correction: custody must never
    # be settled while any member of the group survives.
    await _assert_group_gone(pid)

    lease_row = database.execute(
        "SELECT state, stop_reason, exit_code FROM process_leases "
        "WHERE kind = 'codex_app_server'"
    ).fetchone()
    assert lease_row is not None
    assert lease_row["state"] == "stopped"
    assert lease_row["stop_reason"] == "exited"
    assert lease_row["exit_code"] == 0

    leaked = after - before
    assert not leaked, f"leaked tasks from the client: {leaked}"


@pytest.mark.asyncio
async def test_leader_exits_during_graceful_close_descendant_group_is_killed(
    tmp_path: Path,
    database: Database,
    manifest_root: Path,
    processes: ProcessRegistry,
) -> None:
    stored_channel(database)
    merger = make_merger(database)
    script = _write_handshake_then_fork_script(
        tmp_path, "handshake_then_fork_on_eof.py", "eof"
    )
    captured: list[asyncio.subprocess.Process] = []

    def build_real() -> CodexRpcClient:
        return CodexRpcClient(
            [sys.executable, str(script)],
            processes=processes,
            project_key="demo",
            process_factory=_capturing_process_factory(captured),
        )

    switcher = _RpcFactorySwitcher(build_real)
    owner = _OwnerStartDouble()
    journal = _RecordingJournal()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        owner_start=owner,
        rpc_factory=switcher,
        admission_wait_seconds=0.05,
        admission_poll_seconds=0.01,
        processes=processes,
        sleep=_instant_sleep,
        journal=journal,
    )
    event = wake_event(
        manifest_root, event_id="evt-fork-on-eof", candidate_sha="6" * 40
    )

    before = _other_tasks()
    started_at = time.monotonic()
    result = await delivery.deliver("demo", event)
    elapsed = time.monotonic() - started_at
    after = _other_tasks()

    assert elapsed <= 0.05 + _ADMISSION_CLEANUP_SECONDS + 0.5, elapsed
    assert elapsed < 2.0, elapsed

    assert result.delivered is False
    assert result.started is False
    assert result.reason in ("admission_uncertain", "admission_unproven")
    assert switcher.calls == 2
    assert len(owner.calls) == 1

    row = database.execute(
        "SELECT state, claim_token, dispatch_key, input_digest, dispatched_at, "
        "admission_kind, admission_proof_json, admitted_at "
        "FROM wake_deliveries WHERE event_id = ?",
        (event.event_id,),
    ).fetchone()
    assert row["state"] == "pending"
    assert row["claim_token"] is None
    assert row["dispatch_key"] is not None
    assert row["input_digest"] is not None
    assert row["dispatched_at"] is not None
    assert row["admission_kind"] is None
    assert row["admission_proof_json"] is None
    assert row["admitted_at"] is None

    assert len(captured) == 1
    process = captured[0]
    pid = process.pid
    # The handshake completed; the leader only forked and exited once
    # the probe's bounded ``close()`` closed stdin (EOF).
    assert process.returncode == 0

    await _assert_group_gone(pid)

    lease_row = database.execute(
        "SELECT state, stop_reason, exit_code FROM process_leases "
        "WHERE kind = 'codex_app_server'"
    ).fetchone()
    assert lease_row is not None
    assert lease_row["state"] == "stopped"
    assert lease_row["stop_reason"] == "exited"
    assert lease_row["exit_code"] == 0

    leaked = after - before
    assert not leaked, f"leaked tasks from the client: {leaked}"


@pytest.mark.asyncio
async def test_leader_exits_mid_scan_before_abort_descendant_group_is_killed(
    tmp_path: Path,
    database: Database,
    manifest_root: Path,
    processes: ProcessRegistry,
) -> None:
    stored_channel(database)
    merger = make_merger(database)
    script = _write_handshake_then_fork_script(
        tmp_path, "handshake_then_fork_immediate.py", "immediate"
    )
    captured: list[asyncio.subprocess.Process] = []

    def build_real() -> CodexRpcClient:
        return CodexRpcClient(
            [sys.executable, str(script)],
            processes=processes,
            project_key="demo",
            process_factory=_capturing_process_factory(captured),
        )

    switcher = _RpcFactorySwitcher(build_real)
    owner = _OwnerStartDouble()
    journal = _RecordingJournal()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        owner_start=owner,
        rpc_factory=switcher,
        admission_wait_seconds=0.05,
        admission_poll_seconds=0.01,
        processes=processes,
        sleep=_instant_sleep,
        journal=journal,
    )
    event = wake_event(
        manifest_root, event_id="evt-fork-immediate", candidate_sha="7" * 40
    )

    before = _other_tasks()
    started_at = time.monotonic()
    result = await delivery.deliver("demo", event)
    elapsed = time.monotonic() - started_at
    after = _other_tasks()

    assert elapsed <= 0.05 + _ADMISSION_CLEANUP_SECONDS + 0.5, elapsed
    assert elapsed < 2.0, elapsed

    assert result.delivered is False
    assert result.started is False
    assert result.reason in ("admission_uncertain", "admission_unproven")
    assert switcher.calls == 2
    assert len(owner.calls) == 1

    row = database.execute(
        "SELECT state, claim_token, dispatch_key, input_digest, dispatched_at, "
        "admission_kind, admission_proof_json, admitted_at "
        "FROM wake_deliveries WHERE event_id = ?",
        (event.event_id,),
    ).fetchone()
    assert row["state"] == "pending"
    assert row["claim_token"] is None
    assert row["dispatch_key"] is not None
    assert row["input_digest"] is not None
    assert row["dispatched_at"] is not None
    assert row["admission_kind"] is None
    assert row["admission_proof_json"] is None
    assert row["admitted_at"] is None

    assert len(captured) == 1
    process = captured[0]
    pid = process.pid
    # The leader forked and exited right after answering ``initialize``
    # -- gone well before the admission deadline fires mid-scan.
    assert process.returncode == 0

    await _assert_group_gone(pid)

    lease_row = database.execute(
        "SELECT state, stop_reason, exit_code FROM process_leases "
        "WHERE kind = 'codex_app_server'"
    ).fetchone()
    assert lease_row is not None
    assert lease_row["state"] == "stopped"
    assert lease_row["stop_reason"] == "exited"
    assert lease_row["exit_code"] == 0

    leaked = after - before
    assert not leaked, f"leaked tasks from the client: {leaked}"
