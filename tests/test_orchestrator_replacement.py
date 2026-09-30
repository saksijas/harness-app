"""INFRA-516: an orchestrator model change, adopted by the daemon itself.

Every test drives the REAL entry points -- the ``hermes-orchestrator
hermes-command`` ``profile_apply``/``profile_retry``/``profile_revert``
intents, ``/console/profiles`` and the daemon's maintenance tick as the
daemon composes it (``cli._orchestrator_replacement_tick``, run by
``_run_daemon``) -- over a real configured repo and its schema-shaped
temp state database, with the REAL package store, topology loader,
``select_profile`` and ``adopt_binding``. Only process control is a
double: the daemon's ``daemon.lock`` is taken on the temp state
directory (the fence an active daemon holds), a new daemon start is a
fresh runtime plus a journaled ``daemon.started``, and the cmux
workspace port is ``tests.test_orchestrator_workspace.ValidatingWorkspacePort``.
No test reaches launchctl, the live daemon or the live state database.
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.db import Database
from tests.remote.test_profile_rollout import keychain  # noqa: F401  (fixture)
from tests.test_cli import (
    _coordinator_deployment,
    _coordinator_topology_yaml,
    _set_topology,
    base_arguments,
    invoke,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


class Crash(BaseException):
    """The daemon process dies here (SIGKILL): nothing of the tick's own
    may run after it. The helper releases ``daemon.lock`` the way the
    kernel drops a dead process's flock."""


def _journal_daemon_started(state_dir: Path) -> None:
    """A new daemon process started: ``confirm_startup`` journals this
    on every daemon run."""

    connection = sqlite3.connect(state_dir / "state.db")
    try:
        with connection:
            connection.execute(
                "INSERT INTO events(event_id, occurred_at, event_type, "
                "aggregate_type, aggregate_id, correlation_id, actor, "
                "payload_json) VALUES (?, ?, 'daemon.started', 'daemon', "
                "'daemon', NULL, 'test-daemon', '{}')",
                (uuid.uuid4().hex, datetime.now(UTC).isoformat()),
            )
    finally:
        connection.close()


@pytest.fixture
def deployment(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> Iterator[Any]:
    """A claude-code Coordinator at generation 2 (the topology change
    adopted), cmux configured, an ACTIVE instance (its daemon holds
    daemon.lock) and the shipped model tiers."""

    repo_root, _state_dir = configured_repo
    port = _coordinator_deployment(configured_repo, monkeypatch)
    (repo_root / "config" / "model-tiers.yaml").write_text(
        (REPO_ROOT / "config" / "model-tiers.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (repo_root / "config" / "cmux.yaml").write_text(
        "cli:\n  - /fake/cmux\n", encoding="utf-8"
    )
    (repo_root / "config" / "policies.yaml").write_text(
        "mode: active\nmax_unresolved_ci_merges: 2\n", encoding="utf-8"
    )
    (repo_root / "config" / "linear.yaml").write_text(
        "assignee_ids: {operator: user-operator, ryan: user-ryan}\n"
        "teams:\n"
        "  ENG:\n"
        "    team_id: team-eng\n"
        "    status_ids:\n"
        "      Todo: state-todo\n"
        "      In Development: state-development\n"
        "      Review: state-review\n"
        "      QA: state-qa\n"
        "      Done: state-done\n",
        encoding="utf-8",
    )
    _set_topology(configured_repo, _coordinator_topology_yaml())
    assert _adopt_by_hand(configured_repo, 1).exit_code == 0
    yield port


def _adopt_by_hand(configured_repo: tuple[Path, Path], generation: int) -> Any:
    """An operator's own ``orchestrator-workspace adopt-binding``."""

    return invoke(
        [
            *base_arguments(configured_repo),
            "orchestrator-workspace",
            "adopt-binding",
            "--cmux-cli",
            "/fake/cmux",
            "--expected-generation",
            str(generation),
            "--json",
        ]
    )


@asynccontextmanager
async def _daemon(
    configured_repo: tuple[Path, Path], *, fence: bool = True
) -> AsyncIterator[tuple[Any, Any]]:
    """One daemon process: its runtime over the temp state database,
    ``daemon.lock`` held (as an active daemon holds it for its lifetime)
    and the replacement tick exactly as the daemon command composes it.
    Leaving the block -- normally or by a :class:`Crash` -- is the
    process ending: the lock is released like a dead process's flock."""

    from hermes_orchestrator import cli
    from hermes_orchestrator.config import load_settings
    from hermes_orchestrator.runtime import acquire_workspace_fence, open_runtime

    repo_root, state_dir = configured_repo
    settings = load_settings(repo_root, state_dir)
    runtime = open_runtime(settings, enable_live=False)
    try:
        if fence:
            runtime._daemon_lock = acquire_workspace_fence(state_dir)
        yield runtime, cli._orchestrator_replacement_tick(settings, runtime)
    finally:
        runtime.close()


async def _atick(
    configured_repo: tuple[Path, Path],
    *,
    adopter: Callable[[int], Any] | None = None,
    timeout: float | None = None,
) -> Any:
    async with _daemon(configured_repo) as (_runtime, replacement):
        assert replacement is not None
        if adopter is not None:
            replacement.adopter = adopter
        if timeout is not None:
            replacement.adopt_timeout = timeout
        report = await replacement.tick()
        if report.outcome == "restart":
            # The same process only repeats the request; the NEXT
            # process verifies.
            assert replacement.restart_requested
            again = await replacement.tick()
            assert (again.outcome, again.rollout_id) == ("restart", report.rollout_id)
        return report


def _tick(configured_repo: tuple[Path, Path], **kw: Any) -> Any:
    """One daemon maintenance tick in a fresh daemon process."""

    return asyncio.run(_atick(configured_repo, **kw))


def _restart(configured_repo: tuple[Path, Path]) -> Any:
    """The daemon exited 75 and launchd relaunched it: the new process
    journals ``daemon.started``, then its first tick verifies."""

    _journal_daemon_started(configured_repo[1])
    return _tick(configured_repo)


def _command(
    configured_repo: tuple[Path, Path], request: dict[str, Any]
) -> dict[str, Any]:
    result = invoke(
        [
            *base_arguments(configured_repo),
            "hermes-command",
            "--json",
            json.dumps(request),
        ]
    )
    return json.loads(result.stdout)


def _apply(
    configured_repo: tuple[Path, Path],
    *,
    model: str = "opus",
    generation: int = 2,
    key: str = "orch-1",
) -> dict[str, Any]:
    return _command(
        configured_repo,
        {
            "intent": "profile_apply",
            "profile": "instance",
            "scope": "orchestrator_replacement",
            "implementer_model": model,
            "expected_generation": str(generation),
            "idempotency_key": key,
        },
    )


def _retry(configured_repo: tuple[Path, Path], rollout_id: int = 1) -> dict[str, Any]:
    return _command(
        configured_repo,
        {"intent": "profile_retry", "profile": "instance", "rollout_id": rollout_id},
    )


def _revert(configured_repo: tuple[Path, Path], rollout_id: int = 1) -> dict[str, Any]:
    return _command(
        configured_repo,
        {"intent": "profile_revert", "profile": "instance", "rollout_id": rollout_id},
    )


def _rows(configured_repo: tuple[Path, Path]) -> list[dict[str, Any]]:
    database = Database.open(configured_repo[1] / "state.db")
    try:
        return [
            dict(row)
            for row in database.execute(
                "SELECT * FROM profile_rollouts ORDER BY rollout_id"
            ).fetchall()
        ]
    finally:
        database.close()


def _seat(configured_repo: tuple[Path, Path]) -> Any:
    from hermes_orchestrator.instance_profiles import orchestrator_seat

    database = Database.open(configured_repo[1] / "state.db")
    try:
        return orchestrator_seat(database)
    finally:
        database.close()


def _dump(configured_repo: tuple[Path, Path]) -> list[str]:
    """The whole state database, row for row (zero-write proofs)."""

    connection = sqlite3.connect(configured_repo[1] / "state.db")
    try:
        return list(connection.iterdump())
    finally:
        connection.close()


def _launched_model(port: Any) -> str:
    command = port.created[-1]["lower_command"]
    return command.split("--model ", 1)[1].split(" ", 1)[0]


def _assert_restarting(
    configured_repo: tuple[Path, Path], report: Any, steps: tuple[str, ...]
) -> None:
    assert (report.outcome, report.code, report.steps) == ("restart", None, steps)
    [*_, row] = _rows(configured_repo)
    assert (row["state"], row["supervisor_step"]) == ("pending", "restarting")


def _assert_converged(
    configured_repo: tuple[Path, Path],
    port: Any,
    *,
    revision: str | None,
    generation: int = 3,
    model: str = "opus",
) -> None:
    seat = _seat(configured_repo)
    assert (seat.generation, seat.bound, seat.profile_revision) == (
        generation,
        True,
        revision,
    )
    assert _launched_model(port) == model
    # Exactly one rebuild per replacement: generation 1 (hermes), 2 (the
    # topology adoption), then one per converged replacement.
    assert len(port.created) == generation
    [*_, row] = _rows(configured_repo)
    assert (row["state"], row["failure_reason"], row["supervisor_step"]) == (
        "done",
        None,
        None,
    )


def _settled(configured_repo: tuple[Path, Path]) -> tuple[str, str | None]:
    [*_, row] = _rows(configured_repo)
    return row["state"], row["failure_reason"]


# ---------------------------------------------------------------------------
# Normal, replay and the acceptance journey from /console/profiles


@asynccontextmanager
async def _console(
    configured_repo: tuple[Path, Path],
    keychain: Any,  # noqa: F811
) -> AsyncIterator[Any]:
    import httpx

    from hermes_orchestrator.config import load_settings
    from hermes_orchestrator.remote.api import create_operations_app
    from hermes_orchestrator.remote.auth import SESSION_COOKIE_NAME
    from hermes_orchestrator.remote.serve import build_console_dependencies
    from tests.remote.test_profile_rollout import (
        CLIENT_ADDRESS,
        FINGERPRINT,
        USER_AGENT,
    )

    repo_root, state_dir = configured_repo
    settings = load_settings(repo_root, state_dir)
    database = Database.open(state_dir / "state.db")
    try:
        dependencies = build_console_dependencies(
            database=database,
            github_repos={"demo": "owner/demo"},
            playbook_path=repo_root / "playbooks.yaml",
            secret_store=keychain,
            settings=settings,
        )
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(
                create_operations_app(dependencies), client=CLIENT_ADDRESS
            ),
            base_url="http://testserver",
            headers={"user-agent": USER_AGENT},
        )
        client.cookies.set(
            SESSION_COOKIE_NAME, dependencies.sessions.create(FINGERPRINT).value
        )
        try:
            yield client
        finally:
            await client.aclose()
    finally:
        database.close()


def _rollout_item(page: str, rollout_id: int) -> str:
    match = re.search(
        rf'<li class="rollout" data-rollout="{rollout_id}".*?</li>', page, re.S
    )
    assert match is not None, page
    return match.group(0)


@pytest.mark.asyncio
async def test_a_console_apply_is_adopted_by_the_daemon_tick_and_restarts(
    configured_repo: tuple[Path, Path],
    deployment: Any,
    keychain: Any,  # noqa: F811
) -> None:
    """Acceptance: an apply from /console/profiles records the intent;
    the daemon's tick adopts it in process and asks for the restart; the
    relaunched daemon's tick verifies and records ``done``; the rollout
    row, the bound package and the page all name the new revision."""

    from tests.remote.test_profile_rollout_apply import _hidden
    from tests.remote.test_profile_selected_workers import _confirm

    port = deployment
    async with _console(configured_repo, keychain) as client:
        page = await client.get(
            "/console/profiles?scope=orchestrator_replacement&implementer_model=opus"
        )
        assert page.status_code == 200
        assert 'data-valid="true"' in page.text
        assert 'value="orchestrator_replacement"' in page.text
        assert "unavailable: needs INFRA-281" not in page.text
        assert _hidden(page.text, "expected_generation") == "2"
        prepared = await client.post(
            "/console/actions/profile-apply/prepare",
            data={
                "csrf": _hidden(page.text, "csrf"),
                "target": "instance",
                "scope": "orchestrator_replacement",
                "implementer_model": "opus",
                "expected_revision": "",
                "expected_generation": "2",
            },
        )
        assert prepared.status_code == 200, prepared.text
        confirmed = await _confirm(client, prepared.text)
        assert confirmed.status_code == 200
        assert "<strong>accepted</strong>" in confirmed.text
        [row] = _rows(configured_repo)
        assert (row["state"], row["target_generation"]) == ("pending", 2)
        assert row["supervisor_step"] is None
        # Nothing is replaced by the apply itself.
        assert len(port.created) == 2

        # The daemon tick adopts in process, then asks to restart.
        report = await _atick(configured_repo)
        _assert_restarting(configured_repo, report, ("adopting", "restarting"))
        assert _seat(configured_repo).generation == 3
        assert len(port.created) == 3

        # launchd relaunched the daemon: its first tick verifies.
        _journal_daemon_started(configured_repo[1])
        report = await _atick(configured_repo)
        assert (report.outcome, report.code) == ("done", None)
        _assert_converged(configured_repo, port, revision=row["revision_id"])

        api = await client.get("/api/profile-rollout")
        [view] = [
            item
            for item in api.json()["rollouts"]
            if item["rollout_id"] == row["rollout_id"]
        ]
        assert (view["status"], view["implementer_model"]) == ("done", "opus")
        assert (await _atick(configured_repo)).outcome == "idle"


def test_replay_of_the_apply_and_of_the_tick_is_a_no_op(
    configured_repo: tuple[Path, Path], deployment: Any
) -> None:
    port = deployment
    applied = _apply(configured_repo)
    assert (applied["code"], applied["state"]["outcome"]) == ("accepted", "applied")
    before = _dump(configured_repo)
    replayed = _apply(configured_repo)
    assert replayed["state"]["outcome"] == "replayed"
    assert _dump(configured_repo) == before

    _assert_restarting(
        configured_repo, _tick(configured_repo), ("adopting", "restarting")
    )
    assert _restart(configured_repo).outcome == "done"
    converged = _dump(configured_repo)

    assert _tick(configured_repo).outcome == "idle"
    assert _apply(configured_repo)["state"]["outcome"] == "replayed"
    assert _dump(configured_repo) == converged
    _assert_converged(configured_repo, port, revision=applied["state"]["revision_id"])


# ---------------------------------------------------------------------------
# A daemon killed at each step resumes on its next start, one adoption


@pytest.mark.parametrize(
    "crash", ["journal:adopting", "after_adopt", "journal:restarting"]
)
def test_a_crash_at_any_step_resumes_on_the_next_daemon_start(
    configured_repo: tuple[Path, Path],
    deployment: Any,
    monkeypatch: pytest.MonkeyPatch,
    crash: str,
) -> None:
    """The daemon dies (no cleanup of the tick's own runs) right after
    each durable step; launchd relaunches it, and the NEW daemon's tick
    resumes from the row alone -- exactly one adoption (one rebuild),
    then the restart and ``done``."""

    from hermes_orchestrator import cli
    from hermes_orchestrator.instance_profiles import InstanceProfiles

    port = deployment
    revision = _apply(configured_repo)["state"]["revision_id"]
    if crash.startswith("journal:"):
        step = crash.split(":", 1)[1]
        real_step = InstanceProfiles.orchestrator_step

        def crashing_step(self: Any, rollout: Any, name: str) -> Any:
            moved = real_step(self, rollout, name)
            if name == step:
                monkeypatch.setattr(InstanceProfiles, "orchestrator_step", real_step)
                raise Crash(crash)
            return moved

        monkeypatch.setattr(InstanceProfiles, "orchestrator_step", crashing_step)
    else:
        real_adopter = cli._orchestrator_profile_adopter

        def crashing_adopter(*a: Any, **kw: Any) -> Any:
            adopt = real_adopter(*a, **kw)

            async def run(generation: int) -> Any:
                await adopt(generation)
                monkeypatch.setattr(cli, "_orchestrator_profile_adopter", real_adopter)
                raise Crash(crash)

            return run

        monkeypatch.setattr(cli, "_orchestrator_profile_adopter", crashing_adopter)

    with pytest.raises(Crash):
        _tick(configured_repo)
    [row] = _rows(configured_repo)
    assert row["state"] == "pending"
    expected = {
        "journal:adopting": "adopting",
        "after_adopt": "adopting",
        "journal:restarting": "restarting",
    }[crash]
    assert row["supervisor_step"] == expected
    assert len(port.created) == (2 if crash == "journal:adopting" else 3)

    # launchd relaunches the killed daemon (a signal is a non-zero exit).
    _journal_daemon_started(configured_repo[1])
    report = _tick(configured_repo)
    if crash == "journal:restarting":
        # The new daemon IS the restart: verified straight to done.
        assert (report.outcome, report.steps) == ("done", ())
    else:
        # ``adopting`` resumed: adopt only if it had not landed, then the
        # restart the crash pre-empted.
        steps = ("restarting",)
        _assert_restarting(configured_repo, report, steps)
        assert _restart(configured_repo).outcome == "done"
    _assert_converged(configured_repo, port, revision=revision)
    assert _tick(configured_repo).outcome == "idle"
    assert len(port.created) == 3


def test_a_hung_adopter_settles_a_typed_timeout_and_the_daemon_keeps_running(
    configured_repo: tuple[Path, Path], deployment: Any
) -> None:
    """``adopt_binding`` never returns: the tick cancels it at the bound,
    settles ``orchestrator_adopt_timeout`` and the daemon loop keeps
    running (no restart requested); a retry then converges."""

    from hermes_orchestrator.cli import _run_daemon
    from tests.test_supervisor import FakeService

    port = deployment
    revision = _apply(configured_repo)["state"]["revision_id"]
    cancelled: list[bool] = []

    async def hung(_generation: int) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    async def scenario() -> tuple[Any, float]:
        async with _daemon(configured_repo) as (_runtime, replacement):
            replacement.adopter = hung
            replacement.adopt_timeout = 0.2
            reports: list[Any] = []

            async def tick() -> Any:
                started = time.monotonic()
                report = await replacement.tick()
                reports.append((report, time.monotonic() - started))
                return report

            shutdown = asyncio.Event()
            daemon = asyncio.create_task(
                _run_daemon(
                    FakeService(),
                    once=False,
                    interval=60,
                    shutdown_event=shutdown,
                    orchestrator_replacement=tick,
                )
            )
            for _ in range(100):
                if reports:
                    break
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.2)
            # Settled typed, and the daemon is still running its loop.
            assert not daemon.done()
            assert not replacement.restart_requested
            shutdown.set()
            await asyncio.wait_for(daemon, 10)
            [(report, elapsed)] = reports
            return report, elapsed

    report, elapsed = asyncio.run(scenario())
    assert (report.outcome, report.code, report.steps) == (
        "failed",
        "orchestrator_adopt_timeout",
        ("adopting",),
    )
    assert elapsed < 5.0
    assert cancelled == [True]
    assert "roles status" in report.note and "profile_retry" in report.note
    assert _settled(configured_repo) == ("failed", "orchestrator_adopt_timeout")
    assert _seat(configured_repo).generation == 2 and len(port.created) == 2

    assert _retry(configured_repo)["code"] == "accepted"
    _assert_restarting(
        configured_repo, _tick(configured_repo), ("adopting", "restarting")
    )
    assert _restart(configured_repo).outcome == "done"
    _assert_converged(configured_repo, port, revision=revision)


@pytest.mark.asyncio
async def test_a_restart_outcome_ends_the_daemon_loop_on_its_own(
    configured_repo: tuple[Path, Path], deployment: Any
) -> None:
    """``_run_daemon`` stops its own loop when the tick reports
    ``restart`` (the daemon command then exits
    ``ORCHESTRATOR_RESTART_EXIT``, which launchd relaunches); no shutdown
    signal is needed."""

    from hermes_orchestrator.cli import _run_daemon
    from hermes_orchestrator.orchestrator_replacement import (
        ORCHESTRATOR_RESTART_EXIT,
    )
    from tests.test_supervisor import FakeService

    await asyncio.to_thread(_apply, configured_repo)
    async with _daemon(configured_repo) as (_runtime, replacement):
        shutdown = asyncio.Event()
        await asyncio.wait_for(
            _run_daemon(
                FakeService(),
                once=False,
                interval=60,
                shutdown_event=shutdown,
                orchestrator_replacement=replacement.tick,
            ),
            30,
        )
        assert shutdown.is_set() and replacement.restart_requested
    assert ORCHESTRATOR_RESTART_EXIT == 75
    assert _rows(configured_repo)[0]["supervisor_step"] == "restarting"


# ---------------------------------------------------------------------------
# The fence: only the active daemon adopts in process


def test_only_an_active_fenced_daemon_composes_the_tick(
    configured_repo: tuple[Path, Path], deployment: Any
) -> None:
    """Observe mode never reaches this path: its apply is refused typed
    with zero writes, and no daemon composes the tick there; an active
    process without daemon.lock composes none either."""

    async def composed(fence: bool) -> Any:
        async with _daemon(configured_repo, fence=fence) as (_runtime, tick):
            return tick

    assert asyncio.run(composed(True)) is not None
    assert asyncio.run(composed(False)) is None
    (configured_repo[0] / "config" / "policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n", encoding="utf-8"
    )
    before = _dump(configured_repo)
    refused = _apply(configured_repo)
    assert refused["code"] == "rejected"
    assert refused["state"]["reason"] == "orchestrator_replacement_unavailable"
    assert _dump(configured_repo) == before
    assert asyncio.run(composed(True)) is None


def test_the_in_process_adopter_requires_the_explicit_fence(
    configured_repo: tuple[Path, Path], deployment: Any
) -> None:
    """The fence is not weakened: the in-process adopter exists only when
    its caller says it is the daemon (``in_process_fence=True``, set only
    by ``_orchestrator_replacement_tick``) AND it refuses to run unless
    the runtime really holds daemon.lock; the manual ``adopt-binding`` is
    still refused ``workspace_fence_held`` while the daemon holds it."""

    from hermes_orchestrator import cli

    port = deployment

    async def scenario() -> None:
        async with _daemon(configured_repo, fence=False) as (runtime, _tick):
            from hermes_orchestrator.config import load_settings

            settings = load_settings(*configured_repo)
            identity = cli.resolve_coordinator_identity(
                settings, name=None, title=None, session_name=None
            )
            kwargs: dict[str, Any] = {
                "identity": identity,
                "cmux_cli": ["/fake/cmux"],
                "inside_marked_pane": False,
            }
            with pytest.raises(ValueError):
                cli._orchestrator_profile_adopter(
                    settings, runtime, in_process_fence=False, **kwargs
                )
            adopt = cli._orchestrator_profile_adopter(
                settings, runtime, in_process_fence=True, **kwargs
            )
            with pytest.raises(RuntimeError, match="workspace lifecycle fence"):
                await adopt(2)

    asyncio.run(scenario())
    assert _seat(configured_repo).generation == 2 and len(port.created) == 2

    async def manual_while_fenced() -> Any:
        async with _daemon(configured_repo):
            return await asyncio.to_thread(_adopt_by_hand, configured_repo, 2)

    refused = asyncio.run(manual_while_fenced())
    assert refused.exit_code != 0
    assert "workspace_fence_held" in refused.stdout
    assert _seat(configured_repo).generation == 2


# ---------------------------------------------------------------------------
# Stale identity and competing mutations


def test_a_stale_expected_generation_is_refused_with_zero_writes(
    configured_repo: tuple[Path, Path], deployment: Any
) -> None:
    port = deployment
    before = _dump(configured_repo)
    for generation in (1, 3):
        refused = _apply(configured_repo, generation=generation, key=f"g{generation}")
        assert refused["code"] == "rejected"
        assert refused["state"]["reason"] == "binding_generation_stale"
    assert _dump(configured_repo) == before
    assert len(port.created) == 2
    assert _tick(configured_repo).outcome == "idle"
    assert _dump(configured_repo) == before


def test_a_competing_adoption_of_the_revision_settles_without_a_restart(
    configured_repo: tuple[Path, Path], deployment: Any
) -> None:
    """Competing mutation: an operator's own ``adopt-binding`` (daemon
    not running) lands a new generation between the apply and the next
    daemon tick. Adoption follows the pending rollout's revision, so the
    tick finds the orchestrator already on it and records ``done`` with
    no adoption and no restart."""

    port = deployment
    revision = _apply(configured_repo)["state"]["revision_id"]
    moved = _adopt_by_hand(configured_repo, 2)
    assert moved.exit_code == 0, moved.stdout
    assert json.loads(moved.stdout)["generation"] == 3

    report = _tick(configured_repo)
    assert (report.outcome, report.steps) == ("done", ())
    _assert_converged(configured_repo, port, revision=revision)


def test_a_row_for_a_replaced_generation_is_refused_before_adopting(
    configured_repo: tuple[Path, Path], deployment: Any
) -> None:
    """Stale at the tick: the row targets a generation that is no longer
    active (here: recorded against generation 1, as a row that outlived
    its orchestrator would be). The tick refuses it typed
    ``binding_generation_stale`` without adopting; a retry re-targets the
    live generation and converges."""

    port = deployment
    revision = _apply(configured_repo)["state"]["revision_id"]
    connection = sqlite3.connect(configured_repo[1] / "state.db")
    try:
        with connection:
            connection.execute("UPDATE profile_rollouts SET target_generation = 1")
    finally:
        connection.close()

    report = _tick(configured_repo)
    assert (report.outcome, report.code, report.steps) == (
        "failed",
        "binding_generation_stale",
        (),
    )
    assert "profile_retry" in report.note
    assert len(port.created) == 2
    assert _settled(configured_repo) == ("failed", "binding_generation_stale")

    assert _retry(configured_repo)["code"] == "accepted"
    [row] = _rows(configured_repo)
    assert (row["state"], row["target_generation"]) == ("pending", 2)
    _assert_restarting(
        configured_repo, _tick(configured_repo), ("adopting", "restarting")
    )
    assert _restart(configured_repo).outcome == "done"
    _assert_converged(configured_repo, port, revision=revision)


def test_a_second_apply_or_revert_while_one_is_in_flight_is_refused_typed(
    configured_repo: tuple[Path, Path], deployment: Any
) -> None:
    _apply(configured_repo)
    for mid_flight in (False, True):
        if mid_flight:
            # Adopted, restart requested, not yet verified: still pending.
            assert _tick(configured_repo).outcome == "restart"
        before = _dump(configured_repo)
        refused = _apply(
            configured_repo,
            model="sonnet",
            generation=3 if mid_flight else 2,
            key="orch-2",
        )
        assert refused["code"] == "rejected"
        assert refused["state"]["reason"] == "orchestrator_rollout_in_flight"
        reverted = _revert(configured_repo)
        assert reverted["state"]["reason"] == "orchestrator_rollout_in_flight"
        # A retry of a pending row re-arms nothing (zero writes).
        assert _retry(configured_repo)["state"]["outcome"] == "unchanged"
        assert _dump(configured_repo) == before


# ---------------------------------------------------------------------------
# Refusals and failures: typed, the daemon keeps running


def test_an_adoption_refusal_fails_typed_and_the_daemon_keeps_running(
    configured_repo: tuple[Path, Path], deployment: Any
) -> None:
    port = deployment
    prompt = configured_repo[0] / "prompts" / "claude-coordinator.md"
    text = prompt.read_text(encoding="utf-8")
    revision = _apply(configured_repo)["state"]["revision_id"]
    prompt.unlink()

    report = _tick(configured_repo)
    assert (report.outcome, report.code, report.steps) == (
        "failed",
        "orchestrator_package_unbound",
        ("adopting",),
    )
    assert "profile_retry" in report.note
    assert _seat(configured_repo).generation == 2 and len(port.created) == 2
    assert _settled(configured_repo) == ("failed", "orchestrator_package_unbound")

    prompt.write_text(text, encoding="utf-8")
    assert _retry(configured_repo)["code"] == "accepted"
    _assert_restarting(
        configured_repo, _tick(configured_repo), ("adopting", "restarting")
    )
    assert _restart(configured_repo).outcome == "done"
    _assert_converged(configured_repo, port, revision=revision)


def test_a_restart_without_proof_is_recorded_unverified(
    configured_repo: tuple[Path, Path], deployment: Any
) -> None:
    """The relaunched daemon journaled no ``daemon.started`` after the
    ``restarting`` stamp: the row is failed
    ``orchestrator_restart_unverified`` (never ``done`` on the adoption
    alone); a retry then settles done, the orchestrator being on it."""

    port = deployment
    revision = _apply(configured_repo)["state"]["revision_id"]
    assert _tick(configured_repo).outcome == "restart"
    report = _tick(configured_repo)
    assert (report.outcome, report.code) == (
        "failed",
        "orchestrator_restart_unverified",
    )
    assert "daemon.started" in report.note and "roles status" in report.note
    assert _retry(configured_repo)["code"] == "accepted"
    assert _tick(configured_repo).outcome == "done"
    _assert_converged(configured_repo, port, revision=revision)


def test_an_unexpected_tick_error_settles_the_row_failed(
    configured_repo: tuple[Path, Path],
    deployment: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An exception no step types settles the row
    ``orchestrator_supervisor_error`` (so the next tick does not drive it
    into the same error again); profile_retry then converges."""

    import hermes_orchestrator.orchestrator_replacement as module

    port = deployment
    revision = _apply(configured_repo)["state"]["revision_id"]
    real_seat = module.orchestrator_seat

    def broken(_database: Any) -> Any:
        monkeypatch.setattr(module, "orchestrator_seat", real_seat)
        raise ValueError("seat read exploded")

    monkeypatch.setattr(module, "orchestrator_seat", broken)
    report = _tick(configured_repo)
    assert (report.outcome, report.code) == ("failed", "orchestrator_supervisor_error")
    assert "seat read exploded" in report.note and "profile_retry" in report.note
    assert _settled(configured_repo) == ("failed", "orchestrator_supervisor_error")
    assert _tick(configured_repo).outcome == "idle"

    assert _retry(configured_repo)["code"] == "accepted"
    assert _tick(configured_repo).outcome == "restart"
    assert _restart(configured_repo).outcome == "done"
    _assert_converged(configured_repo, port, revision=revision)


# ---------------------------------------------------------------------------
# Follow-on: the revert is a second replacement back to the prior revision


def test_revert_after_done_replaces_the_orchestrator_again(
    configured_repo: tuple[Path, Path], deployment: Any
) -> None:
    port = deployment
    _apply(configured_repo)
    assert _tick(configured_repo).outcome == "restart"
    assert _restart(configured_repo).outcome == "done"
    assert _launched_model(port) == "opus"

    reverted = _revert(configured_repo)
    assert reverted["code"] == "accepted", reverted
    assert reverted["state"]["target"]["generation"] == 3
    rows = _rows(configured_repo)
    assert [(r["action"], r["state"]) for r in rows] == [
        ("apply", "done"),
        ("revert", "pending"),
    ]
    assert rows[1]["revision_id"] is None  # back to the base configuration

    assert _tick(configured_repo).outcome == "restart"
    assert _restart(configured_repo).outcome == "done"
    _assert_converged(
        configured_repo, port, revision=None, generation=4, model="claude-fable-5"
    )
    assert _revert(configured_repo)["state"]["outcome"] == "replayed"
    assert len(_rows(configured_repo)) == 2


def test_replaying_the_original_apply_after_a_retarget_is_replayed(
    configured_repo: tuple[Path, Path], deployment: Any
) -> None:
    """A retry re-targets the row to the generation active now; the
    original request (same key and revision, its older expected
    generation) replays as ``replayed`` with zero writes -- not
    ``idempotency_key_conflict``."""

    applied = _apply(configured_repo)

    async def refusing(_generation: int) -> None:
        raise RuntimeError("adopter refused")

    assert _tick(configured_repo, adopter=refusing).code == "orchestrator_adopt_error"
    # An operator's own adopt-binding of an edited prompt moves the
    # orchestrator to generation 3 while the row is failed.
    prompt = configured_repo[0] / "prompts" / "claude-coordinator.md"
    prompt.write_text(
        prompt.read_text(encoding="utf-8") + "\nEdited.\n", encoding="utf-8"
    )
    moved = _adopt_by_hand(configured_repo, 2)
    assert moved.exit_code == 0, moved.stdout
    assert json.loads(moved.stdout)["generation"] == 3
    assert _retry(configured_repo)["code"] == "accepted"
    [row] = _rows(configured_repo)
    assert (row["state"], row["target_generation"]) == ("pending", 3)
    before = _dump(configured_repo)
    replayed = _apply(configured_repo)
    assert replayed["state"]["outcome"] == "replayed", replayed
    assert replayed["state"]["revision_id"] == applied["state"]["revision_id"]
    assert _dump(configured_repo) == before


# ---------------------------------------------------------------------------
# /console/profiles: the orchestrator row's own actions (packet 2d)


@pytest.mark.asyncio
async def test_the_page_hides_pending_row_actions_and_offers_revert_once_settled(
    configured_repo: tuple[Path, Path],
    deployment: Any,
    keychain: Any,  # noqa: F811
) -> None:
    async def items(rollout_id: int) -> str:
        async with _console(configured_repo, keychain) as client:
            page = await client.get("/console/profiles")
            assert page.status_code == 200
            return _rollout_item(page.text, rollout_id)

    await asyncio.to_thread(_apply, configured_repo)
    pending = await items(1)
    assert "· orchestrator (generation 2)" in pending
    assert ", ," not in pending and "(orchestrator, " not in pending
    assert "profile-retry" not in pending and "profile-revert" not in pending

    assert (await _atick(configured_repo)).outcome == "restart"
    restarting = await items(1)
    assert "daemon step restarting" in restarting
    assert "profile-retry" not in restarting and "profile-revert" not in restarting

    _journal_daemon_started(configured_repo[1])
    assert (await _atick(configured_repo)).outcome == "done"
    done = await items(1)
    assert "profile-retry" not in done
    assert "(replaces the orchestrator again)" in done

    assert (await asyncio.to_thread(_revert, configured_repo))["code"] == "accepted"
    assert (await _atick(configured_repo)).outcome == "restart"
    _journal_daemon_started(configured_repo[1])
    assert (await _atick(configured_repo)).outcome == "done"
    settled_revert = await items(2)
    assert "· revert ·" in settled_revert
    assert "· orchestrator (generation 3)" in settled_revert
    assert "profile-revert" in settled_revert
    assert "(replaces the orchestrator again)" in settled_revert
    assert "profile-retry" not in settled_revert
    # The superseded apply row is no longer current: no actions.
    superseded = await items(1)
    assert "profile-revert" not in superseded and "profile-retry" not in superseded
