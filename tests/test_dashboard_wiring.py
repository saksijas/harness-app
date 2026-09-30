"""Runtime/daemon wiring for the Orchestrator workspace, and the
one-shot read-only ``dashboard`` inspection entry.

INFRA-341: the terminal dashboard's automatic launch, respawn, and
tick-driven refresh loop are retired -- the browser operations console
(``serve-console``) is the live display now. What remains here is the
Orchestrator workspace composition/daemon wiring (unrelated to the
dashboard proper) and the ``dashboard`` command's read-only, one-shot
safety properties (schema-generation refusal, no write access, no
daemon-lock collision). Nothing here calls a model.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_orchestrator.cli import _run_daemon
from hermes_orchestrator.config import load_settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.execution_occupancy import resolve_slot_limit
from hermes_orchestrator.profiles import ProfileConfig, ProfileRegistry
from hermes_orchestrator.runtime import open_runtime
from tests.test_runtime import EligibleProfileCommand, FakeKeychain, active_repo
from tests.test_supervisor import FakeService

_ALIASES = ("max-a", "max-b", "max-c", "max-d")


def _registry(tmp_path: Path) -> ProfileRegistry:
    return ProfileRegistry(
        tuple(ProfileConfig(alias, tmp_path / alias) for alias in _ALIASES)
    )


# ---------------------------------------------------------------------------
# INFRA-191 (Sol packet 575fe76c #1): the daemon owns the two-pane
# Orchestrator workspace autonomously — composed in runtime.py, ensured
# at startup, reconciled from the bounded maintenance slot.
# ---------------------------------------------------------------------------

from hermes_orchestrator.cmux_surfaces import (  # noqa: E402
    CmuxSurfaceBindings,
)
from hermes_orchestrator.orchestrator_workspace import (  # noqa: E402
    SEAT_ENV,
    OrchestratorWorkspaceLifecycle,
    OrchestratorWorkspaceOwner,
)
from tests.test_orchestrator_workspace import (  # noqa: E402
    FakeWorkspacePort,
)


def _cmux_configured(repo_root: Path) -> None:
    (repo_root / "config" / "cmux.yaml").write_text(
        "cli:\n  - /apps/cmux\n", encoding="utf-8"
    )


def test_open_runtime_composes_the_workspace_owner_outside_panes(
    tmp_path: Path,
) -> None:
    repo_root, state_dir = active_repo(tmp_path)
    _cmux_configured(repo_root)
    settings = load_settings(repo_root, state_dir)
    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        owner = runtime.orchestrator_workspace
        assert isinstance(owner, OrchestratorWorkspaceOwner)
        assert owner.lifecycle.inside_marked_pane is False
    finally:
        runtime.close()


def test_open_runtime_marks_a_daemon_inside_a_pane_as_fail_closed(
    tmp_path: Path,
) -> None:
    # Sol K1: no daemon may run inside a pane. One launched with the
    # pane marker composes a lifecycle that refuses every operation —
    # never a second workspace or supervisor, fail closed.
    repo_root, state_dir = active_repo(tmp_path)
    _cmux_configured(repo_root)
    settings = load_settings(repo_root, state_dir)
    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={SEAT_ENV: "orchestrator"},
    )
    try:
        owner = runtime.orchestrator_workspace
        assert isinstance(owner, OrchestratorWorkspaceOwner)
        assert owner.lifecycle.inside_marked_pane is True
    finally:
        runtime.close()


def test_open_runtime_without_cmux_composes_no_owner(
    tmp_path: Path,
) -> None:
    repo_root, state_dir = active_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)
    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        assert runtime.orchestrator_workspace is None
    finally:
        runtime.close()


def _owner_over(tmp_path: Path, port: FakeWorkspacePort):
    database = Database.open(tmp_path / "owner-state.db")
    bindings = CmuxSurfaceBindings(
        database=database, events=EventStore(database)
    )
    owner = OrchestratorWorkspaceOwner(
        OrchestratorWorkspaceLifecycle(
            port=port,
            bindings=bindings,
            repo_root=Path("/repo/orchestrator"),
            state_dir=Path("/state/orchestrator"),
            name="daemonized",
            lineage=port,
        )
    )
    return database, owner


@pytest.mark.asyncio
async def test_daemon_startup_autonomously_ensures_the_workspace(
    tmp_path: Path,
) -> None:
    port = FakeWorkspacePort()
    database, owner = _owner_over(tmp_path, port)
    try:
        service = FakeService()

        await _run_daemon(
            service, once=True, interval=60, orchestrator_workspace=owner
        )

        # No manual CLI step: the startup hook created the two-pane
        # workspace and the maintenance tick adopted it unchanged.
        assert service.ticks == 1
        assert len(port.created) == 1
        [workspace] = port.workspaces.values()
        assert len(workspace.panes) == 2
        assert owner.ensures == 2
        assert owner.last_state is not None
        assert owner.last_state.outcome == "adopted"
    finally:
        database.close()


@pytest.mark.asyncio
async def test_daemon_restart_adopts_once_and_reconciles_the_lower_pane(
    tmp_path: Path,
) -> None:
    port = FakeWorkspacePort()
    database, first_owner = _owner_over(tmp_path, port)
    try:
        await _run_daemon(
            FakeService(),
            once=True,
            interval=60,
            orchestrator_workspace=first_owner,
        )
        started = first_owner.last_state
        assert started is not None
        port.kill_process(started.lower.surface_uuid)

        # A daemon restart composes a fresh owner over the same durable
        # bindings: it adopts the surviving workspace exactly once and
        # respawns the dead Hermes session in place — no second
        # workspace, no second daemon.
        second_owner = OrchestratorWorkspaceOwner(first_owner.lifecycle)
        await _run_daemon(
            FakeService(),
            once=True,
            interval=60,
            orchestrator_workspace=second_owner,
        )

        assert len(port.created) == 1
        assert len(port.workspaces) == 1
        assert port.respawns[-1][0].surface_uuid == (
            started.lower.surface_uuid
        )
    finally:
        database.close()


# ---------------------------------------------------------------------------
# Sol K1 (a6bc7ca2): the upper pane is the lock-free read-only dashboard
# entry; the one daemon keeps the exclusive state lock; no
# DaemonAlreadyRunning, no respawn loop.
# ---------------------------------------------------------------------------

import json  # noqa: E402
import sqlite3  # noqa: E402
from contextlib import redirect_stderr, redirect_stdout  # noqa: E402
from io import StringIO  # noqa: E402

from hermes_orchestrator.cli import main  # noqa: E402
from hermes_orchestrator.runtime import _DaemonLock  # noqa: E402


def _invoke(arguments: list[str]) -> tuple[int, str]:
    stdout = StringIO()
    stderr = StringIO()
    try:
        with redirect_stdout(stdout), redirect_stderr(stderr):
            exit_code = main(arguments)
    except SystemExit as error:
        exit_code = int(error.code)
    return exit_code, stdout.getvalue() + stderr.getvalue()


def test_dashboard_entry_runs_readonly_while_the_daemon_holds_the_lock(
    tmp_path: Path,
) -> None:
    # The production topology: the one daemon owns the exclusive state
    # lock the entire time; the one-shot dashboard entry still works
    # because it never takes the lock and never migrates.
    repo_root, state_dir = active_repo(tmp_path)
    Database.open(state_dir / "state.db").close()
    lock = _DaemonLock(state_dir / "daemon.lock")
    lock.acquire()
    try:
        exit_code, output = _invoke(
            [
                "--repo-root",
                str(repo_root),
                "--state-dir",
                str(state_dir),
                "dashboard",
                "--json",
            ]
        )
    finally:
        lock.release()

    assert exit_code == 0
    payload = json.loads(output)
    assert payload["read_only"] is True
    assert payload["daemon_lock"] is False
    assert "snapshot" in payload
    assert "generated_at" in payload["snapshot"]


def test_dashboard_without_json_points_at_the_live_dashboard(
    tmp_path: Path,
) -> None:
    # INFRA-357: the plain-text terminal frame is retired. Without
    # `--json` the command still performs the same read-only collection
    # (and its refusals), then points at the live browser dashboard.
    repo_root, state_dir = active_repo(tmp_path)
    Database.open(state_dir / "state.db").close()

    exit_code, output = _invoke(
        [
            "--repo-root",
            str(repo_root),
            "--state-dir",
            str(state_dir),
            "dashboard",
        ]
    )

    assert exit_code == 0
    assert output.endswith("\n")
    assert "\x1b[" not in output
    assert "http://127.0.0.1:8787/dashboard" in output
    assert "dashboard --json" in output
    assert "HERMES" not in output
    assert "Capacity detail" not in output

    exit_code, detail = _invoke(
        [
            "--repo-root",
            str(repo_root),
            "--state-dir",
            str(state_dir),
            "dashboard",
            "--detail",
        ]
    )
    assert exit_code == 0
    assert "Capacity detail" in detail
    assert "snapshot.capacity" in detail


def test_dashboard_json_prints_the_read_model_snapshot(
    tmp_path: Path,
) -> None:
    # `--json` prints the same read model the browser console draws
    # from (`DashboardSources.collect`'s snapshot), not a bare tick
    # counter -- the shape a caller scripting against this command
    # actually wants to parse.
    repo_root, state_dir = active_repo(tmp_path)
    Database.open(state_dir / "state.db").close()

    exit_code, output = _invoke(
        [
            "--repo-root",
            str(repo_root),
            "--state-dir",
            str(state_dir),
            "dashboard",
            "--json",
        ]
    )

    assert exit_code == 0
    assert "\n" not in output.rstrip("\n")
    payload = json.loads(output)
    assert payload["read_only"] is True
    assert payload["daemon_lock"] is False
    snapshot = payload["snapshot"]
    assert set(snapshot) >= {
        "generated_at",
        "usage",
        "leases",
        "codex",
        "tasks",
    }


def test_dashboard_refuses_any_schema_generation_mismatch(
    tmp_path: Path,
) -> None:
    # Database.open always applies pending migrations, so the
    # dashboard proves the open is a no-op first — a checkout ahead of
    # or behind the database refuses instead of mutating daemon state.
    repo_root, state_dir = active_repo(tmp_path)
    Database.open(state_dir / "state.db").close()
    connection = sqlite3.connect(state_dir / "state.db")
    try:
        connection.execute(
            "INSERT INTO schema_migrations(version, applied_at) "
            "VALUES (9999, '2026-08-31T00:00:00+00:00')"
        )
        connection.commit()
    finally:
        connection.close()

    exit_code, output = _invoke(
        [
            "--repo-root",
            str(repo_root),
            "--state-dir",
            str(state_dir),
            "dashboard",
            "--json",
        ]
    )

    assert exit_code == 1
    payload = json.loads(output)
    assert payload["error"] == "schema generation mismatch"
    assert payload["database_schema"] == 9999


@pytest.mark.asyncio
async def test_console_pane_stays_live_across_maintenance_intervals(
    tmp_path: Path,
) -> None:
    # With the daemon holding the REAL exclusive lock for the entire
    # run, the console-topology browser pane keeps proving its role
    # tick after tick: exactly one daemon owns the state, and the
    # DaemonAlreadyRunning respawn loop Sol evidenced cannot exist —
    # zero respawns across multiple maintenance intervals. INFRA-341:
    # the upper pane is a browser surface at the console's loopback
    # URL, not a ticking dashboard terminal.
    port = FakeWorkspacePort()
    database, owner = _owner_over(tmp_path, port)
    lock = _DaemonLock(tmp_path / "owner-state-daemon.lock")
    lock.acquire()
    try:
        started = await owner.start()
        assert started is not None and started.outcome == "created"
        assert port.created[0]["console_url"] == "http://127.0.0.1:8787/"
        for _ in range(3):
            ticked = await owner.tick()
            assert ticked is not None and ticked.outcome == "adopted"
        assert port.respawns == []
        assert len(port.created) == 1
        assert len(port.workspaces) == 1
    finally:
        lock.release()
        database.close()


# ---------------------------------------------------------------------------
# Sol L3 (9cbe7613): the dashboard is genuinely read-only — one
# long-lived mode=ro connection for the schema probe and every read.
# ---------------------------------------------------------------------------

import os  # noqa: E402
import stat  # noqa: E402

from hermes_orchestrator.cli import _ReadOnlyDashboardDatabase  # noqa: E402


def _recording_connect(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every sqlite URI/path the CLI opens, passing through."""

    recorded: list[str] = []
    real_connect = sqlite3.connect

    def recorder(target, *args, **kwargs):  # type: ignore[no-untyped-def]
        recorded.append(str(target))
        return real_connect(target, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", recorder)
    return recorded


def test_write_forbidden_filesystem_fails_closed_no_immutable_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Sol M2: a WAL reader that cannot map its -shm index must refuse.
    # A write-forbidding view of the filesystem does not prove the
    # daemon is not writing the same file through another view, so an
    # unlocked immutable=1 retry is forbidden — the entry fails closed.
    repo_root, state_dir = active_repo(tmp_path)
    Database.open(state_dir / "state.db").close()
    recorded = _recording_connect(monkeypatch)
    os.chmod(state_dir / "state.db", stat.S_IRUSR)
    os.chmod(state_dir, stat.S_IRUSR | stat.S_IXUSR)
    try:
        exit_code, output = _invoke(
            [
                "--repo-root",
                str(repo_root),
                "--state-dir",
                str(state_dir),
                "dashboard",
                "--json",
            ]
        )
    finally:
        os.chmod(state_dir, stat.S_IRWXU)
        os.chmod(state_dir / "state.db", stat.S_IRUSR | stat.S_IWUSR)

    assert exit_code == 1
    assert json.loads(output)["error"] == "read-only probe failed"
    ro_attempts = [uri for uri in recorded if "mode=ro" in uri]
    assert len(ro_attempts) == 1
    assert all("immutable" not in uri for uri in recorded)


def test_transient_probe_error_never_downgrades_to_immutable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A database whose probe errors (no schema_migrations table here)
    # refuses; it must never be retried through an unlocked
    # immutable=1 connection.
    repo_root, state_dir = active_repo(tmp_path)
    state_dir.mkdir(parents=True, exist_ok=True)
    bogus = sqlite3.connect(state_dir / "state.db")
    bogus.execute("CREATE TABLE unrelated (x INTEGER)")
    bogus.commit()
    bogus.close()
    recorded = _recording_connect(monkeypatch)

    exit_code, output = _invoke(
        [
            "--repo-root",
            str(repo_root),
            "--state-dir",
            str(state_dir),
            "dashboard",
            "--json",
        ]
    )

    assert exit_code == 1
    assert json.loads(output)["error"] == "read-only probe failed"
    assert all("immutable" not in uri for uri in recorded)


def test_concurrent_daemon_commits_are_visible_without_reopening(
    tmp_path: Path,
) -> None:
    # Coordinated mode=ro WAL reads observe the writing daemon's
    # commits on the SAME long-lived connection — the property the
    # immutable contract would forfeit.
    writer = Database.open(tmp_path / "state.db")
    try:
        connection = sqlite3.connect(
            f"file:{tmp_path / 'state.db'}?mode=ro", uri=True
        )
        connection.row_factory = sqlite3.Row
        try:
            wrapper = _ReadOnlyDashboardDatabase(connection)
            count_sql = "SELECT count(*) FROM profile_leases"
            assert wrapper.execute(count_sql).fetchone()[0] == 0

            with writer.transaction() as writing:
                writing.execute(
                    "INSERT INTO profile_leases("
                    "profile_alias, project_key, state, acquired_at, "
                    "cooldown_until) VALUES (?, ?, ?, ?, ?)",
                    (
                        "max-b",
                        "demo",
                        "active",
                        "2026-08-31T00:00:00+00:00",
                        None,
                    ),
                )

            assert wrapper.execute(count_sql).fetchone()[0] == 1
        finally:
            connection.close()
    finally:
        writer.close()


def test_dashboard_leaves_the_database_and_fence_untouched(
    tmp_path: Path,
) -> None:
    # No migrations, no transactions, no lock file: the database bytes
    # are identical after a dashboard run and the ownership fence is
    # never created. (A WAL-journal reader inherently touches the
    # -shm index; that is SQLite reader behavior, not a write by this
    # entry, and the main database file never changes.)
    import hashlib

    repo_root, state_dir = active_repo(tmp_path)
    Database.open(state_dir / "state.db").close()
    before = hashlib.sha256((state_dir / "state.db").read_bytes()).hexdigest()

    exit_code, _ = _invoke(
        [
            "--repo-root",
            str(repo_root),
            "--state-dir",
            str(state_dir),
            "dashboard",
            "--json",
        ]
    )

    assert exit_code == 0
    after = hashlib.sha256((state_dir / "state.db").read_bytes()).hexdigest()
    assert after == before
    assert not (state_dir / "daemon.lock").exists()


def test_readonly_wrapper_exposes_exactly_the_query_surface(
    tmp_path: Path,
) -> None:
    # One shared mode=ro connection serves the schema probe AND the
    # sources' reads; the wrapper offers execute() and scalar() -- the
    # two pure-read primitives DashboardSources' full call graph uses
    # (INFRA-264) -- and nothing that could mutate: no transaction, no
    # close-and-reopen, and the underlying connection stays mode=ro.
    database = Database.open(tmp_path / "state.db")
    database.close()
    connection = sqlite3.connect(
        f"file:{tmp_path / 'state.db'}?mode=ro", uri=True
    )
    connection.row_factory = sqlite3.Row
    try:
        wrapper = _ReadOnlyDashboardDatabase(connection)
        applied = wrapper.execute(
            "SELECT coalesce(max(version), 0) FROM schema_migrations"
        ).fetchone()[0]
        assert applied > 0
        rows = wrapper.execute(
            "SELECT profile_alias FROM profile_leases", ()
        ).fetchall()
        assert rows == []
        # scalar() matches Database.scalar's exact semantics: first
        # column of the first row, and None (not a raised error) when
        # no row matches.
        assert wrapper.scalar(
            "SELECT coalesce(max(version), 0) FROM schema_migrations"
        ) == applied
        assert (
            wrapper.scalar(
                "SELECT profile_alias FROM profile_leases WHERE profile_alias = ?",
                ("nonexistent",),
            )
            is None
        )
        assert not hasattr(wrapper, "transaction")
        with pytest.raises(sqlite3.OperationalError):
            wrapper.execute(
                "INSERT INTO schema_migrations(version, applied_at) "
                "VALUES (12345, 'never')"
            )
    finally:
        connection.close()


# ---------------------------------------------------------------------------
# INFRA-264: the real read-only adapter composed with the real
# DashboardSources/batch_status, over a genuinely migrated schema --
# not the adapter tested in isolation (test_readonly_wrapper_exposes_
# exactly_the_query_surface above) and not batch_status tested against
# a plain Database (test_dashboard_sources.py's BatchProvider tests).
# ---------------------------------------------------------------------------

import asyncio  # noqa: E402
from datetime import UTC, datetime  # noqa: E402

from hermes_orchestrator.dashboard_sources import DashboardSources  # noqa: E402
from hermes_orchestrator.project_driver import batch_status  # noqa: E402

_BATCH_NOW = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)


def _seed_two_project_batch_rows(database: Database) -> None:
    """Seed durable rows across every table ``batch_status`` reads,
    for two configured projects (``pr2`` and ``proj-b``), each row
    with a distinct id and a timezone-aware timestamp -- exactly the
    shape a live Orchestrator database has once at least one project
    has admitted work, which is what makes every dashboard tick reach
    ``project_driver.batch_status`` and, through it,
    ``database.scalar``."""

    with database.transaction() as connection:
        # admitted_issues: pr2 has two live issues, proj-b has one
        # already-terminal issue.
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, admitted_at, updated_at"
            ") VALUES ('PR2-1', 'pr2', 1, 'queued', "
            "'2026-09-08T09:00:00+00:00', '2026-09-08T09:00:00+00:00')",
        )
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, admitted_at, updated_at"
            ") VALUES ('PR2-2', 'pr2', 2, 'in_development', "
            "'2026-09-08T09:05:00+00:00', '2026-09-08T09:05:00+00:00')",
        )
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, admitted_at, updated_at"
            ") VALUES ('PROJB-1', 'proj-b', 1, 'done', "
            "'2026-09-08T08:00:00+00:00', '2026-09-08T08:30:00+00:00')",
        )
        # wake_deliveries: one in-flight candidate for pr2.
        connection.execute(
            "INSERT INTO wake_deliveries("
            "project_key, event_id, status, issue_id, candidate_sha, "
            "base_sha, branch, manifest_path, manifest_digest, "
            "manifest_device, manifest_inode, manifest_size, "
            "manifest_mtime_ns, manifest_mode, state, created_at, "
            "updated_at) VALUES ('pr2', 'wd-1', 'open', 'PR2-3', "
            "?, 'base-sha', 'feature', '/tmp/manifest', 'digest', 0, "
            "0, 0, 0, 0, 'pending', ?, ?)",
            (
                "c" * 40,
                "2026-09-08T09:10:00+00:00",
                "2026-09-08T09:10:00+00:00",
            ),
        )
        # lead_corrections: one pending correction for pr2.
        connection.execute(
            "INSERT INTO lead_corrections("
            "correction_id, project_key, issue_id, source, repository, "
            "branch, pr_number, reviewed_sha, packets_json, state, "
            "created_at) VALUES ('corr-1', 'pr2', 'PR2-2', 'reviewer', "
            "'org/repo', 'feature', 7, 'sha-rev', '[]', 'pending', "
            "'2026-09-08T09:15:00+00:00')",
        )
        # merge_settlements + submitted_verdicts: two independent
        # pending-merge signals for proj-b.
        connection.execute(
            "INSERT INTO merge_settlements("
            "settlement_id, project_key, issue_id, event_id, repository, "
            "branch, pr_number, base_sha, candidate_sha, thread_id, "
            "thread_generation, manifest_version, path, state, "
            "created_at, updated_at) VALUES ('settle-1', 'proj-b', "
            "'PROJB-1', 'ev-settle-1', 'org/repo', 'feature', 9, "
            "'base-sha', 'candidate-sha', 'thread-1', 1, 1, 'guarded', "
            "'merging', '2026-09-08T08:35:00+00:00', "
            "'2026-09-08T08:35:00+00:00')",
        )
        connection.execute(
            "INSERT INTO submitted_verdicts("
            "event_id, project_key, issue_id, candidate_sha, "
            "reviewed_thread_id, reviewed_generation, verdict_json, "
            "state, created_at, updated_at) VALUES ('verdict-1', "
            "'proj-b', 'PROJB-1', 'candidate-sha', 'thread-1', 1, "
            "'{}', 'submitted', '2026-09-08T08:36:00+00:00', "
            "'2026-09-08T08:36:00+00:00')",
        )
        # worktree_leases: one active lease for pr2.
        connection.execute(
            "INSERT INTO worktree_leases("
            "lease_id, project_key, issue_id, repo_path, path, branch, "
            "remote, state, acquired_at, updated_at) VALUES "
            "('lease-1', 'pr2', 'PR2-2', '/repo', '/worktrees/pr2-2', "
            "'feature', 'origin', 'active', '2026-09-08T09:06:00+00:00', "
            "'2026-09-08T09:06:00+00:00')",
        )


def test_real_readonly_adapter_composes_with_dashboard_sources_batch_status(
    tmp_path: Path,
) -> None:
    # Build a real, currently-migrated Database (so the schema is the
    # live one, not a hand-rolled subset), seed rows batch_status
    # reads across every table it touches for two configured projects,
    # then open the exact same coordinated mode=ro connection the
    # production `_dashboard` entry opens and wrap it in the REAL
    # `_ReadOnlyDashboardDatabase`. No mock stands in for the adapter
    # or for batch_status anywhere below.
    database = Database.open(tmp_path / "state.db")
    _seed_two_project_batch_rows(database)
    database.close()

    connection = sqlite3.connect(
        f"file:{tmp_path / 'state.db'}?mode=ro", uri=True
    )
    connection.row_factory = sqlite3.Row
    try:
        wrapper = _ReadOnlyDashboardDatabase(connection)

        # (1) batch_status directly through the real adapter.
        pr2_status = batch_status(
            wrapper, "pr2", now=_BATCH_NOW, slot_limit=resolve_slot_limit()
        )
        assert pr2_status.admitted == ("PR2-1", "PR2-2")
        assert pr2_status.terminal == ()
        assert pr2_status.pending_candidates == 1
        assert pr2_status.pending_corrections == 1
        assert pr2_status.pending_merges == 0
        assert pr2_status.live_leases == 1

        projb_status = batch_status(
            wrapper, "proj-b", now=_BATCH_NOW, slot_limit=resolve_slot_limit()
        )
        assert projb_status.admitted == ("PROJB-1",)
        assert projb_status.terminal == ("PROJB-1",)
        assert projb_status.pending_candidates == 0
        assert projb_status.pending_corrections == 0
        # one merge_settlements ('merging') + one submitted_verdicts
        # ('submitted') = two independent pending-merge signals.
        assert projb_status.pending_merges == 2
        assert projb_status.live_leases == 0

        # (2) the full DashboardSources.collect composition, through
        # the same real adapter -- this is the exact call path
        # (DashboardSources.collect -> BatchFactSource._batch_fact ->
        # project_driver.batch_status -> database.scalar) that raised
        # AttributeError before this fix.
        sources = DashboardSources(database=wrapper, registry=_registry(tmp_path))
        snapshot = asyncio.run(sources.collect(_BATCH_NOW))
        batches = {fact.project_key: fact for fact in snapshot.batches}
        assert "pr2" in batches
        assert "proj-b" in batches
        pr2_fact = batches["pr2"]
        assert pr2_fact.admitted_total == 2
        assert pr2_fact.terminal_total == 0
        assert pr2_fact.pending == (
            "candidates=1 corrections=1 merges=0 leases=1"
        )
        projb_fact = batches["proj-b"]
        assert projb_fact.admitted_total == 1
        assert projb_fact.terminal_total == 1
        assert projb_fact.pending == (
            "candidates=0 corrections=0 merges=2 leases=0"
        )
    finally:
        connection.close()


def test_production_shaped_collect_reads_a_graph_for_every_project(
    tmp_path: Path,
) -> None:
    # Red-first (manually verified while developing this fix, not
    # captured as a stash): before `scalar` existed on
    # `_ReadOnlyDashboardDatabase`, this exact collection raised
    # `AttributeError: '_ReadOnlyDashboardDatabase' object has no
    # attribute 'scalar'` from inside `project_driver.batch_status`.
    # INFRA-357: the terminal `render_frame` step is retired; the real
    # readonly-adapter -> `DashboardSources.collect` path (what
    # `dashboard --json` prints) is exercised directly.
    database = Database.open(tmp_path / "state.db")
    _seed_two_project_batch_rows(database)
    database.close()

    connection = sqlite3.connect(
        f"file:{tmp_path / 'state.db'}?mode=ro", uri=True
    )
    connection.row_factory = sqlite3.Row
    try:
        sources = DashboardSources(
            database=_ReadOnlyDashboardDatabase(connection),
            registry=_registry(tmp_path),
        )
        snapshot = asyncio.run(sources.collect(_BATCH_NOW))
        keys = {fact.project_key for fact in snapshot.work_graphs}
        assert {"pr2", "proj-b"} <= keys
    finally:
        connection.close()
