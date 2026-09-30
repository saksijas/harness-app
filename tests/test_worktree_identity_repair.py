"""INFRA-371 correction 45505909 (Sol packet 2, important; plus packet
1's standalone-repair half of its own required third test).

Sol's reproduction: the standalone ``repair_worktree_identities``
maintenance operation computed the resolved ``checkout_key`` for a row
it was converting, but its final compare-and-set updated only
``worktree_identity`` -- every row it converted therefore stayed LIVE
forever with ``checkout_key IS NULL``, and
``durable_live_worktree_identity_matches_in`` (the durable-seed lookup a
write boundary consults before minting a fresh identity marker) selects
every such row through its unbounded, per-row ``os.path.realpath``
fallback scan -- exactly the cost correction 3f756037 (Sol packet 2)
already closed for a MANUALLY keyed row, reopened for any row that ever
passes through standalone repair.

The draft on this branch (commit 5fae6d6) already carries the
``checkout_key`` column into repair's own ``UPDATE ... SET
worktree_identity = ?, checkout_key = ? ... WHERE worktree_identity IS
NULL`` compare-and-set for both ``worktree_leases`` and
``subagent_packets`` (see ``resolved_identity``/the two conversion loops
in ``graph_lifecycle.repair_worktree_identities``) -- this file's own
required tests below PROVE that, rather than re-derive the fix: every
test here drives the PRODUCTION ``repair_worktree_identities``/CLI
wiring end to end, and none constructs its own rows with a
manually-populated ``checkout_key`` the way the correction 3f756037
benchmark this one models did.

Every test in this file owns
``graph_lifecycle.repair_worktree_identities`` and the
``work-graph repair-worktree-identities`` CLI handler exclusively (per
this child's file-ownership boundary) -- nothing here edits
``tests/test_graph_lifecycle.py`` or ``tests/test_cli.py``; the handful
of small fixtures/helpers those files also define are copied locally
instead of imported, so this file touches nothing there. Shared,
already-public test fixtures (``tests.test_project_work_graph``) are
imported normally, exactly as ``tests/test_graph_lifecycle.py`` itself
does.
"""

from __future__ import annotations

import json
import os
import threading
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path

import pytest

from hermes_orchestrator import graph_lifecycle
from hermes_orchestrator.cli import main
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.graph_lifecycle import (
    compute_worktree_identity,
    repair_worktree_identities,
)
from hermes_orchestrator.subagent_packets import SubagentPackets
from tests.test_project_work_graph import NOW, PROJECT, seed_issue, seed_packet


@pytest.fixture
def database(tmp_path):
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def _seed_lease_at(
    database,
    *,
    issue_id: str,
    path,
    project_key: str = PROJECT,
    state: str = "leased",
    worktree_identity: str | None = None,
    checkout_key: str | None = None,
) -> None:
    """A ``worktree_leases`` row at a CALLER-CHOSEN ``path``, with an
    explicit ``worktree_identity``/``checkout_key`` (both default
    ``None``, a pre-migration row) -- a small, independent copy of
    ``tests.test_graph_lifecycle.seed_lease`` (that file is a sibling
    child's exclusive territory) so this module needs nothing from it."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO worktree_leases("
            "lease_id, project_key, issue_id, repo_path, path, branch, "
            "remote, state, acquired_at, updated_at, worktree_identity, "
            "checkout_key) VALUES (?, ?, ?, ?, ?, 'feature/x', 'origin', "
            "?, ?, ?, ?, ?)",
            (
                f"lease-{issue_id}",
                project_key,
                issue_id,
                str(Path(path).parent),
                str(path),
                state,
                NOW.isoformat(),
                NOW.isoformat(),
                worktree_identity,
                checkout_key,
            ),
        )


def _repair_produced_unrelated_rows(
    database, tmp_path: Path, *, count: int, project_key: str
) -> None:
    """Produce ``count`` LIVE, unrelated ``worktree_leases`` rows through
    the PRODUCTION standalone repair path itself: each is planted
    ``worktree_identity IS NULL`` at its OWN real, existing directory
    (never a manually populated ``checkout_key``), then
    :func:`repair_worktree_identities` converts the whole batch in one
    call. Asserts every converted row's own ``checkout_key`` is
    non-NULL -- proof this fixture actually produces "repaired live"
    rows (Sol's own required distinction from a row whose path no
    longer exists, which legitimately gets ``wt:legacy:`` and a NULL
    key, and is never counted here)."""

    root = tmp_path / f"unrelated-{project_key}"
    root.mkdir(exist_ok=True)
    with database.transaction() as connection:
        for i in range(count):
            lane = root / f"{i:06d}"
            lane.mkdir()
            connection.execute(
                "INSERT INTO worktree_leases(lease_id, project_key, "
                "issue_id, repo_path, path, branch, remote, state, "
                "acquired_at, updated_at, worktree_identity, "
                "checkout_key) VALUES (?, ?, ?, '/repo', ?, 'feature/x', "
                "'origin', 'active', ?, ?, NULL, NULL)",
                (
                    f"lease-{project_key}-{i:06d}",
                    project_key,
                    f"{project_key.upper()}-{i:06d}",
                    str(lane),
                    NOW.isoformat(),
                    NOW.isoformat(),
                ),
            )
    result = repair_worktree_identities(
        database, batch_size=count + 10, project_key=project_key
    )
    assert result["leases_converted"] == count
    assert result["remaining"] == 0
    rows = database.execute(
        "SELECT worktree_identity, checkout_key FROM worktree_leases "
        "WHERE project_key = ?",
        (project_key,),
    ).fetchall()
    assert len(rows) == count
    assert all(row["worktree_identity"].startswith("wt:phys:") for row in rows)
    assert all(row["checkout_key"] is not None for row in rows)


@dataclass(frozen=True)
class _CliResult:
    exit_code: int
    stdout: str
    stderr: str

    @property
    def output(self) -> str:
        return self.stdout + self.stderr


def _invoke(arguments: list[str]) -> _CliResult:
    """A small, independent copy of ``tests.test_cli.invoke`` (that file
    is a sibling child's exclusive territory)."""

    stdout = StringIO()
    stderr = StringIO()
    try:
        with redirect_stdout(stdout), redirect_stderr(stderr):
            exit_code = main(arguments)
    except SystemExit as error:
        exit_code = int(error.code)
    return _CliResult(exit_code, stdout.getvalue(), stderr.getvalue())


def _base_arguments(configured_repo: tuple[Path, Path]) -> list[str]:
    repo_root, state_dir = configured_repo
    return ["--repo-root", str(repo_root), "--state-dir", str(state_dir)]


# ---------------------------------------------------------------------------
# Required test (a): the production repair service and CLI persist
# checkout_key for both lease and packet rows; replay leaves both
# columns unchanged.
# ---------------------------------------------------------------------------


def test_repair_worktree_identities_persists_checkout_key_for_lease_and_packet_rows(
    database, tmp_path
) -> None:
    """Acceptance: "Every standalone repair conversion persists
    worktree_identity and its canonical checkout_key in the same
    exact-row CAS, just as composed repair does." Required test (a),
    service half: both ``worktree_leases`` and ``subagent_packets``."""

    lease_lane = tmp_path / "lease-lane"
    lease_lane.mkdir()
    packet_lane = tmp_path / "packet-lane"
    packet_lane.mkdir()

    seed_issue(database, "INFRA-CKPT-LEASE", state="in_development")
    _seed_lease_at(database, issue_id="INFRA-CKPT-LEASE", path=lease_lane)
    seed_issue(database, "INFRA-CKPT-PACKET", state="in_development")
    seed_packet(
        database,
        "pkt-ckpt-1",
        issue_id="INFRA-CKPT-PACKET",
        state="planned",
        worktree=str(packet_lane),
        worktree_identity=None,
    )

    result = repair_worktree_identities(database, project_key=PROJECT)
    assert result["leases_converted"] == 1
    assert result["packets_converted"] == 1
    assert result["remaining"] == 0

    lease_row = database.execute(
        "SELECT worktree_identity, checkout_key FROM worktree_leases "
        "WHERE issue_id = ?",
        ("INFRA-CKPT-LEASE",),
    ).fetchone()
    assert lease_row["worktree_identity"].startswith("wt:phys:")
    assert lease_row["checkout_key"] == os.path.realpath(str(lease_lane))

    packet_row = database.execute(
        "SELECT worktree_identity, checkout_key FROM subagent_packets "
        "WHERE packet_id = ?",
        ("pkt-ckpt-1",),
    ).fetchone()
    assert packet_row["worktree_identity"].startswith("wt:phys:")
    assert packet_row["checkout_key"] == os.path.realpath(str(packet_lane))

    replay = repair_worktree_identities(database, project_key=PROJECT)
    assert replay["leases_converted"] == 0
    assert replay["packets_converted"] == 0

    lease_row_after = database.execute(
        "SELECT worktree_identity, checkout_key FROM worktree_leases "
        "WHERE issue_id = ?",
        ("INFRA-CKPT-LEASE",),
    ).fetchone()
    packet_row_after = database.execute(
        "SELECT worktree_identity, checkout_key FROM subagent_packets "
        "WHERE packet_id = ?",
        ("pkt-ckpt-1",),
    ).fetchone()
    assert tuple(lease_row_after) == tuple(lease_row)
    assert tuple(packet_row_after) == tuple(packet_row)


def test_repair_worktree_identities_never_leaves_a_repaired_live_row_checkout_key_null(
    database, tmp_path
) -> None:
    """Sol's exact reproduction: "Production repair reproduced
    worktree_identity=wt:phys:... with checkout_key=NULL." A repaired
    LIVE row (its path still exists) must never remain that way. A row
    whose stored path no longer exists at all is a SEPARATE, legitimate
    case -- ``wt:legacy:<row_id>`` with a NULL key,
    ``worktree_identity_or_legacy``'s own documented unprovable outcome
    -- and is asserted here too, but never folded into the "repaired
    live" count."""

    live_lane = tmp_path / "still-here"
    live_lane.mkdir()
    gone_lane = tmp_path / "vanished"  # never created

    seed_issue(database, "INFRA-STILL-HERE", state="in_development")
    _seed_lease_at(database, issue_id="INFRA-STILL-HERE", path=live_lane)
    seed_issue(database, "INFRA-VANISHED", state="in_development")
    _seed_lease_at(database, issue_id="INFRA-VANISHED", path=gone_lane)

    result = repair_worktree_identities(database, project_key=PROJECT)
    assert result["leases_converted"] == 2

    rows = {
        str(row["issue_id"]): row
        for row in database.execute(
            "SELECT issue_id, worktree_identity, checkout_key FROM worktree_leases"
        ).fetchall()
    }

    live_row = rows["INFRA-STILL-HERE"]
    assert live_row["worktree_identity"].startswith("wt:phys:")
    assert live_row["checkout_key"] == os.path.realpath(str(live_lane))

    vanished_row = rows["INFRA-VANISHED"]
    assert vanished_row["worktree_identity"] == "wt:legacy:lease-INFRA-VANISHED"
    assert vanished_row["checkout_key"] is None


def test_cli_work_graph_repair_worktree_identities_persists_checkout_key(
    configured_repo: tuple[Path, Path],
) -> None:
    """Required test (a), CLI half: the real ``work-graph
    repair-worktree-identities`` command persists ``checkout_key`` for a
    converted lease row, and a replay leaves both columns unchanged."""

    repo_root, state_dir = configured_repo
    arguments = _base_arguments(configured_repo)
    project = "demo"

    lane = repo_root / "cli-checkout-key-lane"
    lane.mkdir()
    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO admitted_issues(issue_id, project_key, "
                "priority, state, admitted_at, updated_at) VALUES "
                "('INFRA-CLI-CKPT', ?, 1, 'in_development', "
                "'2026-09-18T00:00:00+00:00', '2026-09-18T00:00:00+00:00')",
                (project,),
            )
            connection.execute(
                "INSERT INTO worktree_leases(lease_id, project_key, "
                "issue_id, repo_path, path, branch, remote, state, "
                "acquired_at, updated_at) VALUES "
                "('lease-INFRA-CLI-CKPT', ?, 'INFRA-CLI-CKPT', ?, ?, "
                "'feature/x', 'origin', 'leased', "
                "'2026-09-18T00:00:00+00:00', '2026-09-18T00:00:00+00:00')",
                (project, str(repo_root), str(lane)),
            )
    finally:
        database.close()

    repair_result = _invoke(
        [
            *arguments,
            "work-graph",
            "repair-worktree-identities",
            "--project",
            project,
            "--json",
        ]
    )
    assert repair_result.exit_code == 0, repair_result.output
    assert json.loads(repair_result.stdout)["leases_converted"] == 1

    database = Database.open(state_dir / "state.db")
    try:
        row = database.execute(
            "SELECT worktree_identity, checkout_key FROM worktree_leases "
            "WHERE lease_id = 'lease-INFRA-CLI-CKPT'"
        ).fetchone()
    finally:
        database.close()
    assert row["worktree_identity"].startswith("wt:phys:")
    assert row["checkout_key"] == os.path.realpath(str(lane))

    replay_result = _invoke(
        [
            *arguments,
            "work-graph",
            "repair-worktree-identities",
            "--project",
            project,
            "--json",
        ]
    )
    assert replay_result.exit_code == 0, replay_result.output
    assert json.loads(replay_result.stdout)["leases_converted"] == 0

    database = Database.open(state_dir / "state.db")
    try:
        row_after = database.execute(
            "SELECT worktree_identity, checkout_key FROM worktree_leases "
            "WHERE lease_id = 'lease-INFRA-CLI-CKPT'"
        ).fetchone()
    finally:
        database.close()
    assert tuple(row_after) == tuple(row)


# ---------------------------------------------------------------------------
# Required test (b): 10, 1,000 and 5,000 unrelated LIVE rows produced
# through the PRODUCTION repair path must not inflate a later writer
# transaction's VM steps / realpath calls, while the same-checkout
# durable seed is still found.
# ---------------------------------------------------------------------------


def test_repair_produced_rows_do_not_inflate_writer_transaction_bounds(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Required test (b). Models
    ``tests.test_graph_lifecycle.test_create_writer_transaction_realpath_and_vm_steps_bounded_by_unrelated_rows``
    (correction 3f756037, Sol packet 2) exactly, with ONE change that is
    the entire point of this correction: every "unrelated" row is
    produced through :func:`repair_worktree_identities` itself
    (:func:`_repair_produced_unrelated_rows`), never a manual INSERT
    with a hand-populated ``checkout_key`` -- Sol's own finding was that
    the prior benchmark "passes only because it manually seeds every
    unrelated row with a populated key; it does not exercise rows
    produced by repair." A same-checkout durable seed (a fully keyed
    lease at the identical path) must still be found and reconciled by
    a later ``SubagentPackets.create`` writer transaction, and the
    ``os.path.realpath``/SQLite VM-step cost of THAT transaction must
    stay a small constant as the repaired backlog grows 10 -> 1,000 ->
    5,000."""

    def seed_and_measure(db_path: Path, other_count: int, real_realpath):
        db = Database.open(db_path)
        try:
            _repair_produced_unrelated_rows(
                db,
                tmp_path,
                count=other_count,
                project_key=f"other-repair-{other_count}",
            )

            lane = tmp_path / f"repair-bounded-target-{other_count}"
            lane.mkdir()
            target_identity = compute_worktree_identity(str(lane))
            seed_issue(
                db,
                f"TARGET-REPAIR-LEASE-{other_count}",
                state="in_development",
                project_key=PROJECT,
            )
            _seed_lease_at(
                db,
                issue_id=f"TARGET-REPAIR-LEASE-{other_count}",
                path=lane,
                worktree_identity=target_identity,
                checkout_key=real_realpath(str(lane)),
            )

            seed_issue(
                db,
                f"TARGET-REPAIR-PACKET-{other_count}",
                state="in_development",
                project_key=PROJECT,
            )
            packets = SubagentPackets(
                db,
                events=EventStore(db),
                now=lambda: NOW,
                worktree_identity=compute_worktree_identity,
            )

            state = {"counting": False, "steps": 0, "realpath_calls": 0}

            def trace(sql: str) -> None:
                text = sql.strip().upper()
                if text.startswith("BEGIN IMMEDIATE"):
                    state["counting"] = True
                elif text.startswith("COMMIT") or text.startswith("ROLLBACK"):
                    state["counting"] = False

            def progress() -> int:
                if state["counting"]:
                    state["steps"] += 1
                return 0

            def counting_realpath(path):
                if state["counting"]:
                    state["realpath_calls"] += 1
                return real_realpath(path)

            db._connection.set_trace_callback(trace)
            db._connection.set_progress_handler(progress, 1)
            try:
                with monkeypatch.context() as ctx:
                    ctx.setattr(os.path, "realpath", counting_realpath)
                    packet = packets.create(
                        issue_id=f"TARGET-REPAIR-PACKET-{other_count}",
                        project_key=PROJECT,
                        cell_id="cell-1",
                        session_id="session-1",
                        generation=1,
                        model_tier="sonnet",
                        effort="medium",
                        allowed_files=("src/hermes_orchestrator/foo.py",),
                        worktree=str(lane),
                        red_test="tests/test_foo.py::test_red",
                        verification=("uv run pytest tests/test_foo.py -q",),
                        invariants="never touch bar.py",
                        resource_note="single worker",
                    )
            finally:
                db._connection.set_progress_handler(None, 0)
                db._connection.set_trace_callback(None)
            assert packet.worktree_identity == target_identity
            return state["steps"], state["realpath_calls"]
        finally:
            db.close()

    real_realpath = os.path.realpath
    steps_10, real_10 = seed_and_measure(
        tmp_path / "repair-vmstep-10.db", 10, real_realpath
    )
    steps_1000, real_1000 = seed_and_measure(
        tmp_path / "repair-vmstep-1000.db", 1000, real_realpath
    )
    steps_5000, real_5000 = seed_and_measure(
        tmp_path / "repair-vmstep-5000.db", 5000, real_realpath
    )

    assert steps_10 > 0
    assert real_10 > 0
    # Small constant, independent of N: repair-produced rows are all
    # keyed, so the durable-seed lookup's own fallback (``checkout_key
    # IS NULL``) query never has anything of theirs to walk, and the
    # realpath count for the later writer transaction is IDENTICAL
    # regardless of how many such rows exist.
    assert real_1000 == real_10
    assert real_5000 == real_10
    # VM steps: bounded the same tolerance as the correction 3f756037
    # harness this models -- 500x more unrelated, repair-produced live
    # rows (10 -> 5000) does not inflate the count anywhere close to
    # proportionally.
    assert steps_5000 < steps_10 * 5
    assert steps_1000 < steps_10 * 5


def test_repair_produced_rows_do_not_inflate_lease_register_bounds(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The acceptance sentence's OTHER named writer transaction: "packet
    creation and lease registration remain bounded as unrelated
    repaired live rows grow." Same shape as the ``create`` sweep above,
    against ``WorktreeLeases.register`` instead, at 10 and 5,000
    repair-produced unrelated rows -- the two ends of the required
    range are enough to prove the SAME small-constant bound holds for
    this write boundary too, without paying for the full three-point
    sweep twice."""

    from hermes_orchestrator.worktrees import WorktreeLeaseInput, WorktreeLeases

    def seed_and_measure(db_path: Path, other_count: int, real_realpath):
        db = Database.open(db_path)
        try:
            _repair_produced_unrelated_rows(
                db,
                tmp_path,
                count=other_count,
                project_key=f"other-repair-register-{other_count}",
            )

            lane = tmp_path / f"repair-bounded-register-target-{other_count}"
            lane.mkdir()
            target_identity = compute_worktree_identity(str(lane))
            seed_issue(
                db,
                f"TARGET-REGISTER-{other_count}",
                state="in_development",
                project_key=PROJECT,
            )
            _seed_lease_at(
                db,
                issue_id=f"TARGET-REGISTER-{other_count}",
                path=lane,
                worktree_identity=target_identity,
                checkout_key=real_realpath(str(lane)),
            )

            second_lane = tmp_path / f"repair-bounded-register-second-{other_count}"
            second_lane.mkdir()
            leases = WorktreeLeases(
                db,
                events=EventStore(db),
                now=lambda: NOW,
                worktree_identity=compute_worktree_identity,
            )

            state = {"counting": False, "steps": 0, "realpath_calls": 0}

            def trace(sql: str) -> None:
                text = sql.strip().upper()
                if text.startswith("BEGIN IMMEDIATE"):
                    state["counting"] = True
                elif text.startswith("COMMIT") or text.startswith("ROLLBACK"):
                    state["counting"] = False

            def progress() -> int:
                if state["counting"]:
                    state["steps"] += 1
                return 0

            def counting_realpath(path):
                if state["counting"]:
                    state["realpath_calls"] += 1
                return real_realpath(path)

            db._connection.set_trace_callback(trace)
            db._connection.set_progress_handler(progress, 1)
            try:
                with monkeypatch.context() as ctx:
                    ctx.setattr(os.path, "realpath", counting_realpath)
                    lease = leases.register(
                        WorktreeLeaseInput(
                            project_key=PROJECT,
                            issue_id=f"TARGET-REGISTER-{other_count}",
                            repo_path=str(tmp_path),
                            path=str(second_lane),
                            branch="feature/y",
                            remote="origin",
                        )
                    )
            finally:
                db._connection.set_progress_handler(None, 0)
                db._connection.set_trace_callback(None)
            # The new lease is at its OWN, distinct path -- no durable
            # seed to reconcile onto -- so only the bound (never an
            # unrelated-row leak into the count) is under test here.
            assert lease.worktree_identity != target_identity
            return state["steps"], state["realpath_calls"]
        finally:
            db.close()

    real_realpath = os.path.realpath
    steps_10, real_10 = seed_and_measure(
        tmp_path / "repair-register-vmstep-10.db", 10, real_realpath
    )
    steps_5000, real_5000 = seed_and_measure(
        tmp_path / "repair-register-vmstep-5000.db", 5000, real_realpath
    )

    assert steps_10 > 0
    assert real_10 > 0
    assert real_5000 == real_10
    assert steps_5000 < steps_10 * 5


# ---------------------------------------------------------------------------
# Packet 1's standalone-repair half of its own required third test: the
# reconciliation event and the identity CAS commit together, roll back
# together, a replay writes nothing further, and two competing repair
# runs on the same NULL row produce exactly one conversion and one
# event.
# ---------------------------------------------------------------------------


def test_standalone_repair_cas_and_reseed_event_commit_and_rollback_together(
    database, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure injected right after repair's own CAS update AND its
    ``identity_reseeded`` event append -- both already executed on
    repair's ONE transaction -- must roll back BOTH together (proof
    they are not two separately-committed effects); a clean retry
    commits both together; a further replay writes nothing more, and
    never appends a second, duplicate event for the same row."""

    shared = tmp_path / "reseed-atomic-shared"
    shared.mkdir()
    seed_issue(database, "INFRA-ATOMIC-LEASE", state="in_development")
    i1 = compute_worktree_identity(str(shared))
    _seed_lease_at(
        database,
        issue_id="INFRA-ATOMIC-LEASE",
        path=shared,
        worktree_identity=i1,
        checkout_key=os.path.realpath(str(shared)),
    )
    seed_issue(database, "INFRA-ATOMIC-PACKET", state="in_development")
    seed_packet(
        database,
        "pkt-atomic-1",
        issue_id="INFRA-ATOMIC-PACKET",
        state="planned",
        worktree=str(shared),
        worktree_identity=None,
    )

    original_append = graph_lifecycle._append_identity_reseeded
    fail_state = {"armed": True}

    def flaky_append(connection, **kwargs):
        original_append(connection, **kwargs)
        if fail_state["armed"]:
            raise RuntimeError("simulated crash after CAS+event")

    monkeypatch.setattr(graph_lifecycle, "_append_identity_reseeded", flaky_append)

    with pytest.raises(RuntimeError, match="simulated crash"):
        repair_worktree_identities(database, project_key=PROJECT)

    rolled_back = database.execute(
        "SELECT worktree_identity, checkout_key FROM subagent_packets "
        "WHERE packet_id = ?",
        ("pkt-atomic-1",),
    ).fetchone()
    assert rolled_back["worktree_identity"] is None
    assert rolled_back["checkout_key"] is None
    reseed_count = database.execute(
        "SELECT COUNT(*) AS n FROM events WHERE event_type = "
        "'subagent_packet.identity_reseeded' AND aggregate_id = ?",
        ("pkt-atomic-1",),
    ).fetchone()["n"]
    assert reseed_count == 0

    fail_state["armed"] = False
    result = repair_worktree_identities(database, project_key=PROJECT)
    assert result["packets_converted"] == 1

    committed = database.execute(
        "SELECT worktree_identity, checkout_key FROM subagent_packets "
        "WHERE packet_id = ?",
        ("pkt-atomic-1",),
    ).fetchone()
    assert committed["worktree_identity"] == i1
    assert committed["checkout_key"] == os.path.realpath(str(shared))
    reseed_rows = database.execute(
        "SELECT payload_json FROM events WHERE event_type = "
        "'subagent_packet.identity_reseeded' AND aggregate_id = ?",
        ("pkt-atomic-1",),
    ).fetchall()
    assert len(reseed_rows) == 1
    assert json.loads(reseed_rows[0]["payload_json"])["source_rows"] == [
        "worktree_leases:lease-INFRA-ATOMIC-LEASE"
    ]

    replay = repair_worktree_identities(database, project_key=PROJECT)
    assert replay["packets_converted"] == 0
    unchanged = database.execute(
        "SELECT worktree_identity, checkout_key FROM subagent_packets "
        "WHERE packet_id = ?",
        ("pkt-atomic-1",),
    ).fetchone()
    assert tuple(unchanged) == tuple(committed)
    reseed_count_after_replay = database.execute(
        "SELECT COUNT(*) AS n FROM events WHERE event_type = "
        "'subagent_packet.identity_reseeded' AND aggregate_id = ?",
        ("pkt-atomic-1",),
    ).fetchone()["n"]
    assert reseed_count_after_replay == 1


def test_competing_standalone_repair_runs_convert_once_and_emit_one_event(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two standalone repair calls, each on its own real
    ``sqlite3``-backed connection to the SAME database file, racing on
    the SAME ``worktree_identity IS NULL`` packet row: both compute
    their identity for it BEFORE either takes repair's write lock
    (finding 2's own no-write-lock-during-computation design,
    reproduced here with a barrier instead of a sleep), so both see the
    row as still NULL and both carry a resolved, reconciled identity
    into their own transaction. Only the FIRST to actually take the
    write lock converts the row and appends the event; the second's own
    compare-and-set matches zero rows (already non-NULL), so it emits
    no duplicate event -- exactly one conversion, exactly one event."""

    db_path = tmp_path / "competing-state.db"
    setup = Database.open(db_path)
    try:
        shared = tmp_path / "competing-shared"
        shared.mkdir()
        seed_issue(setup, "INFRA-RACE-LEASE", state="in_development")
        i1 = compute_worktree_identity(str(shared))
        _seed_lease_at(
            setup,
            issue_id="INFRA-RACE-LEASE",
            path=shared,
            worktree_identity=i1,
            checkout_key=os.path.realpath(str(shared)),
        )
        seed_issue(setup, "INFRA-RACE-PACKET", state="in_development")
        seed_packet(
            setup,
            "pkt-race-1",
            issue_id="INFRA-RACE-PACKET",
            state="planned",
            worktree=str(shared),
            worktree_identity=None,
        )
    finally:
        setup.close()

    barrier = threading.Barrier(2, timeout=5)
    original_resolved = graph_lifecycle.resolve_legacy_row_checkout_in

    def synced_identity_or_legacy(connection, project_key, path, row_id, **kwargs):
        # Correction 34c0d70b: repair's lock-free computation is the
        # one-resolution seam ``resolve_legacy_row_checkout_in``.
        resolution = original_resolved(connection, project_key, path, row_id, **kwargs)
        barrier.wait()
        return resolution

    monkeypatch.setattr(
        graph_lifecycle, "resolve_legacy_row_checkout_in", synced_identity_or_legacy
    )

    results: dict[str, dict] = {}
    errors: list[BaseException] = []

    def run(label: str) -> None:
        connection = Database.open(db_path, busy_timeout_ms=5000)
        try:
            results[label] = repair_worktree_identities(connection, project_key=PROJECT)
        except BaseException as error:  # pragma: no cover - surfaced below
            errors.append(error)
        finally:
            connection.close()

    thread_a = threading.Thread(target=run, args=("a",))
    thread_b = threading.Thread(target=run, args=("b",))
    thread_a.start()
    thread_b.start()
    thread_a.join(timeout=10)
    thread_b.join(timeout=10)

    assert not thread_a.is_alive()
    assert not thread_b.is_alive()
    assert not errors, errors
    total_converted = (
        results["a"]["packets_converted"] + results["b"]["packets_converted"]
    )
    assert total_converted == 1

    verify = Database.open(db_path)
    try:
        row = verify.execute(
            "SELECT worktree_identity, checkout_key FROM subagent_packets "
            "WHERE packet_id = ?",
            ("pkt-race-1",),
        ).fetchone()
        assert row["worktree_identity"] == i1
        assert row["checkout_key"] == os.path.realpath(str(shared))
        event_count = verify.execute(
            "SELECT COUNT(*) AS n FROM events WHERE event_type = "
            "'subagent_packet.identity_reseeded' AND aggregate_id = ?",
            ("pkt-race-1",),
        ).fetchone()["n"]
        assert event_count == 1
    finally:
        verify.close()


# ---------------------------------------------------------------------------
# INFRA-371 correction 34c0d70b (Sol packets 1 and 5): the standalone repair
# service and its CLI consume ONE resolved checkout per row, revalidated
# under the write lock right before the CAS, and refuse operational
# identity failures typed instead of stamping wt:legacy.
# ---------------------------------------------------------------------------


def _run_git(args: tuple[str, ...], cwd: Path) -> str:
    import subprocess

    result = subprocess.run(
        ("git", *args), cwd=cwd, capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _run_git(("init", "-q"), path)
    _run_git(("config", "user.email", "sol@example.com"), path)
    _run_git(("config", "user.name", "Sol"), path)
    (path / "README.md").write_text("seed\n", encoding="utf-8")
    _run_git(("add", "-A"), path)
    _run_git(("commit", "-q", "-m", "seed"), path)


def _lease_row(database, lease_id: str):
    return database.execute(
        "SELECT worktree_identity, checkout_key FROM worktree_leases "
        "WHERE lease_id = ?",
        (lease_id,),
    ).fetchone()


def _packet_row(database, packet_id: str):
    return database.execute(
        "SELECT worktree_identity, checkout_key FROM subagent_packets "
        "WHERE packet_id = ?",
        (packet_id,),
    ).fetchone()


def _retarget_symlink(alias: Path, target: Path) -> None:
    alias.unlink()
    alias.symlink_to(target, target_is_directory=True)


def test_repair_refuses_checkout_moved_on_retarget_or_rename_before_the_row_cas(
    database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Packet 1, required test 2 (standalone repair half): the repair
    computes each row's ONE resolution lock-free, then re-proves it
    under its own write lock immediately before the row CAS. A
    concurrent symlink retarget (lease row) or directory rename swap
    (packet row) landing in that window raises typed ``CheckoutMoved``
    out of the repair, rolling the whole batch back with zero
    identity/key/event writes; the replay converts each row ONCE to a
    coherent pair for the checkout its path names then."""

    checkout_a = tmp_path / "repair-a"
    checkout_a.mkdir()
    checkout_b = tmp_path / "repair-b"
    checkout_b.mkdir()
    alias = tmp_path / "repair-alias"
    alias.symlink_to(checkout_a, target_is_directory=True)
    seed_issue(database, "INFRA-MOVED-LEASE", state="in_development")
    _seed_lease_at(database, issue_id="INFRA-MOVED-LEASE", path=alias)

    swap_path = tmp_path / "repair-swap"
    swap_path.mkdir()
    swap_other = tmp_path / "repair-swap-other"
    swap_other.mkdir()
    seed_issue(database, "INFRA-MOVED-PACKET", state="in_development")
    seed_packet(
        database,
        "pkt-moved-1",
        issue_id="INFRA-MOVED-PACKET",
        state="planned",
        worktree=str(swap_path),
        worktree_identity=None,
    )
    identity_b = compute_worktree_identity(str(checkout_b))
    identity_other = compute_worktree_identity(str(swap_other))

    original_revalidate = graph_lifecycle.revalidate_resolved_checkout
    interleave = {"armed": True}

    def move_then_revalidate(resolved):
        # "Before the row CAS": the write lock is already held here.
        if interleave["armed"]:
            interleave["armed"] = False
            _retarget_symlink(alias, checkout_b)
            os.rename(swap_path, tmp_path / "repair-swap.old")
            os.rename(swap_other, swap_path)
        return original_revalidate(resolved)

    monkeypatch.setattr(
        graph_lifecycle, "revalidate_resolved_checkout", move_then_revalidate
    )
    events_before = database.scalar("SELECT COUNT(*) FROM events")
    with pytest.raises(graph_lifecycle.CheckoutMoved) as excinfo:
        repair_worktree_identities(database, project_key=PROJECT)
    assert excinfo.value.code == "checkout_moved"
    assert tuple(_lease_row(database, "lease-INFRA-MOVED-LEASE")) == (None, None)
    assert tuple(_packet_row(database, "pkt-moved-1")) == (None, None)
    assert database.scalar("SELECT COUNT(*) FROM events") == events_before
    assert database.scalar("SELECT COUNT(*) FROM worktree_identity_reseeds") == 0

    result = repair_worktree_identities(database, project_key=PROJECT)
    assert result["leases_converted"] == 1
    assert result["packets_converted"] == 1
    assert result["remaining"] == 0
    lease = _lease_row(database, "lease-INFRA-MOVED-LEASE")
    assert lease["worktree_identity"] == identity_b
    assert lease["checkout_key"] == os.path.realpath(str(checkout_b))
    packet = _packet_row(database, "pkt-moved-1")
    assert packet["worktree_identity"] == identity_other
    assert packet["checkout_key"] == os.path.realpath(str(swap_path))


def test_cli_repair_refuses_checkout_moved_typed_with_zero_writes(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Packet 1, required test 2 (CLI half): ``work-graph
    repair-worktree-identities`` exits 2 naming ``checkout_moved`` when
    a retarget lands before the row CAS, writes nothing, and converts
    the row coherently on the next invocation."""

    repo_root, state_dir = configured_repo
    arguments = _base_arguments(configured_repo)
    checkout_a = repo_root / "cli-moved-a"
    checkout_a.mkdir()
    checkout_b = repo_root / "cli-moved-b"
    checkout_b.mkdir()
    alias = repo_root / "cli-moved-alias"
    alias.symlink_to(checkout_a, target_is_directory=True)
    database = Database.open(state_dir / "state.db")
    try:
        seed_issue(
            database, "INFRA-CLI-MOVED", state="in_development", project_key="demo"
        )
        _seed_lease_at(
            database, issue_id="INFRA-CLI-MOVED", path=alias, project_key="demo"
        )
    finally:
        database.close()

    original_revalidate = graph_lifecycle.revalidate_resolved_checkout
    interleave = {"armed": True}

    def move_then_revalidate(resolved):
        if interleave["armed"]:
            interleave["armed"] = False
            _retarget_symlink(alias, checkout_b)
        return original_revalidate(resolved)

    monkeypatch.setattr(
        graph_lifecycle, "revalidate_resolved_checkout", move_then_revalidate
    )
    refused = _invoke(
        [*arguments, "work-graph", "repair-worktree-identities", "--project", "demo"]
    )
    assert refused.exit_code == 2, refused.output
    assert "checkout_moved" in refused.stderr
    database = Database.open(state_dir / "state.db")
    try:
        assert tuple(_lease_row(database, "lease-INFRA-CLI-MOVED")) == (None, None)
        assert database.scalar("SELECT COUNT(*) FROM events") == 0
    finally:
        database.close()

    converted = _invoke(
        [
            *arguments,
            "work-graph",
            "repair-worktree-identities",
            "--project",
            "demo",
            "--json",
        ]
    )
    assert converted.exit_code == 0, converted.output
    assert json.loads(converted.stdout)["leases_converted"] == 1
    database = Database.open(state_dir / "state.db")
    try:
        row = _lease_row(database, "lease-INFRA-CLI-MOVED")
    finally:
        database.close()
    assert row["worktree_identity"] == compute_worktree_identity(str(checkout_b))
    assert row["checkout_key"] == os.path.realpath(str(checkout_b))


# --- Packet 5: operational identity failures for an EXISTING checkout ------


@dataclass
class _OperationalFault:
    """One injectable operational condition on an existing checkout:
    ``prepare`` materializes the checkout (returning its expected
    ``wt:phys`` identity where it can be known up front), ``inject``
    breaks it, ``repair`` restores it."""

    name: str
    git: bool

    def prepare(self, lane: Path, monkeypatch: pytest.MonkeyPatch) -> str | None:
        raise NotImplementedError

    def inject(self, lane: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        raise NotImplementedError

    def repair(self, lane: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        raise NotImplementedError


class _GitNonZero(_OperationalFault):
    def __init__(self) -> None:
        super().__init__(name="git_nonzero", git=True)
        self.head: bytes = b""

    def prepare(self, lane, monkeypatch):
        _init_repo(lane)
        return graph_lifecycle.compute_git_worktree_identity(str(lane))

    def inject(self, lane, monkeypatch):
        self.head = (lane / ".git" / "HEAD").read_bytes()
        (lane / ".git" / "HEAD").write_bytes(b"not a ref\n")

    def repair(self, lane, monkeypatch):
        (lane / ".git" / "HEAD").write_bytes(self.head)


class _GitTimeout(_OperationalFault):
    def __init__(self) -> None:
        super().__init__(name="git_timeout", git=True)
        self.armed = False

    def prepare(self, lane, monkeypatch):
        _init_repo(lane)
        expected = graph_lifecycle.compute_git_worktree_identity(str(lane))
        original_run = graph_lifecycle.subprocess.run

        def timing_out(args, **kwargs):
            if self.armed and tuple(args[:2]) == ("git", "rev-parse"):
                raise graph_lifecycle.subprocess.TimeoutExpired(args, 0.01)
            return original_run(args, **kwargs)

        monkeypatch.setattr(graph_lifecycle.subprocess, "run", timing_out)
        return expected

    def inject(self, lane, monkeypatch):
        self.armed = True

    def repair(self, lane, monkeypatch):
        self.armed = False


class _MarkerReadFailure(_OperationalFault):
    def __init__(self) -> None:
        super().__init__(name="marker_read_failure", git=False)

    def prepare(self, lane, monkeypatch):
        lane.mkdir()
        return compute_worktree_identity(str(lane))

    def inject(self, lane, monkeypatch):
        marker = lane / ".hermes-worktree-identity"
        marker.rename(lane.parent / f"{lane.name}.marker-aside")
        marker.mkdir()

    def repair(self, lane, monkeypatch):
        marker = lane / ".hermes-worktree-identity"
        marker.rmdir()
        (lane.parent / f"{lane.name}.marker-aside").rename(marker)


class _MarkerWriteFailure(_OperationalFault):
    def __init__(self) -> None:
        super().__init__(name="marker_write_failure", git=False)

    def prepare(self, lane, monkeypatch):
        if os.geteuid() == 0:
            pytest.skip("directory permissions do not bind root")
        lane.mkdir()
        return None  # minted on the successful replay

    def inject(self, lane, monkeypatch):
        lane.chmod(0o500)

    def repair(self, lane, monkeypatch):
        lane.chmod(0o755)


_FAULTS = (_GitNonZero, _GitTimeout, _MarkerReadFailure, _MarkerWriteFailure)


@pytest.mark.parametrize("fault_type", _FAULTS, ids=lambda t: t().name)
def test_repair_refuses_operational_failure_typed_then_replay_converts_to_phys(
    database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault_type
) -> None:
    """Packet 5, required tests 1 and 2 (standalone repair half), one
    injected condition per case -- ``git rev-parse`` non-zero, a
    ``git rev-parse`` timeout, an unreadable marker, an unwritable
    marker directory -- on an EXISTING checkout named by a
    ``worktree_identity IS NULL`` lease row. The repair refuses typed
    (``WorktreeIdentityOperationalRefusal``, ``code ==
    worktree_identity_operational``, naming the row), writes no
    identity, key or event, leaves the row NULL (``remaining`` still
    counts it), and NEVER stamps ``wt:legacy``. Once the condition is
    repaired, the ordinary replay converts the SAME row to ``wt:phys``
    with its matching ``checkout_key`` exactly once; a further replay
    converts nothing more."""

    fault = fault_type()
    lane = tmp_path / f"op-{fault.name}"
    expected = fault.prepare(lane, monkeypatch)
    seed_issue(database, "INFRA-OP", state="in_development")
    _seed_lease_at(database, issue_id="INFRA-OP", path=lane)
    try:
        fault.inject(lane, monkeypatch)
        with pytest.raises(
            graph_lifecycle.WorktreeIdentityOperationalRefusal
        ) as excinfo:
            repair_worktree_identities(database, project_key=PROJECT)
        assert excinfo.value.code == "worktree_identity_operational"
        assert excinfo.value.row_id == "lease-INFRA-OP"
        assert excinfo.value.checkout_path == str(lane)
        assert "wt:legacy" not in str(excinfo.value.args[0]).split("never")[0]
        assert tuple(_lease_row(database, "lease-INFRA-OP")) == (None, None)
        assert database.scalar("SELECT COUNT(*) FROM events") == 0
        assert database.scalar("SELECT COUNT(*) FROM worktree_identity_reseeds") == 0
        assert (
            database.scalar(
                "SELECT COUNT(*) FROM worktree_leases WHERE worktree_identity IS NULL"
            )
            == 1
        )
    finally:
        fault.repair(lane, monkeypatch)

    result = repair_worktree_identities(database, project_key=PROJECT)
    assert result["leases_converted"] == 1
    assert result["remaining"] == 0
    row = _lease_row(database, "lease-INFRA-OP")
    assert row["worktree_identity"].startswith("wt:phys:")
    if expected is not None:
        assert row["worktree_identity"] == expected
    assert row["checkout_key"] == os.path.realpath(str(lane))

    replay = repair_worktree_identities(database, project_key=PROJECT)
    assert replay["leases_converted"] == 0
    assert tuple(_lease_row(database, "lease-INFRA-OP")) == tuple(row)


def test_cli_repair_reports_operational_refusal_and_converts_after_repair(
    configured_repo: tuple[Path, Path],
) -> None:
    """Packet 5 through the CLI: ``work-graph repair-worktree-identities``
    exits 2 naming ``worktree_identity_operational`` and the row for an
    existing checkout with a broken ``.git/HEAD``, writes nothing, and
    converts the row to ``wt:phys`` once HEAD is restored."""

    repo_root, state_dir = configured_repo
    arguments = _base_arguments(configured_repo)
    lane = repo_root / "cli-op-lane"
    _init_repo(lane)
    expected = graph_lifecycle.compute_git_worktree_identity(str(lane))
    database = Database.open(state_dir / "state.db")
    try:
        seed_issue(database, "INFRA-CLI-OP", state="in_development", project_key="demo")
        _seed_lease_at(database, issue_id="INFRA-CLI-OP", path=lane, project_key="demo")
    finally:
        database.close()

    head = lane / ".git" / "HEAD"
    original_head = head.read_bytes()
    head.write_bytes(b"not a ref\n")
    refused = _invoke(
        [*arguments, "work-graph", "repair-worktree-identities", "--project", "demo"]
    )
    assert refused.exit_code == 2, refused.output
    assert "worktree_identity_operational" in refused.stderr
    assert "lease-INFRA-CLI-OP" in refused.stderr
    database = Database.open(state_dir / "state.db")
    try:
        assert tuple(_lease_row(database, "lease-INFRA-CLI-OP")) == (None, None)
        assert database.scalar("SELECT COUNT(*) FROM events") == 0
    finally:
        database.close()

    head.write_bytes(original_head)
    converted = _invoke(
        [
            *arguments,
            "work-graph",
            "repair-worktree-identities",
            "--project",
            "demo",
            "--json",
        ]
    )
    assert converted.exit_code == 0, converted.output
    assert json.loads(converted.stdout) == {
        "leases_converted": 1,
        "packets_converted": 0,
        "nodes_converted": 0,
        "bindings_converted": 0,
        "remaining": 0,
    }
    database = Database.open(state_dir / "state.db")
    try:
        row = _lease_row(database, "lease-INFRA-CLI-OP")
    finally:
        database.close()
    assert row["worktree_identity"] == expected
    assert row["checkout_key"] == os.path.realpath(str(lane))


def test_repair_stamps_legacy_only_for_absent_absolute_and_unanchored_relative_paths(
    database, tmp_path: Path
) -> None:
    """Packet 5, required test 3 (standalone repair half): a positively
    missing absolute path and a relative path with no recorded
    repository root are the ONLY rows the repair stamps
    ``wt:legacy:<row_id>`` (with a NULL key); an existing checkout in
    the same batch converts to ``wt:phys`` beside them."""

    missing = tmp_path / "repair-missing"
    seed_issue(database, "INFRA-LEG-ABS", state="in_development")
    _seed_lease_at(database, issue_id="INFRA-LEG-ABS", path=missing)
    seed_issue(database, "INFRA-LEG-REL", state="in_development")
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO worktree_leases(lease_id, project_key, issue_id, "
            "repo_path, path, branch, remote, state, acquired_at, updated_at) "
            "VALUES ('lease-INFRA-LEG-REL', ?, 'INFRA-LEG-REL', '/repo', "
            "'relative/lane', 'feature/x', 'origin', 'leased', ?, ?)",
            (PROJECT, NOW.isoformat(), NOW.isoformat()),
        )
    present = tmp_path / "repair-present"
    present.mkdir()
    seed_issue(database, "INFRA-LEG-PRESENT", state="in_development")
    _seed_lease_at(database, issue_id="INFRA-LEG-PRESENT", path=present)

    result = repair_worktree_identities(database, project_key=PROJECT)
    assert result["leases_converted"] == 3
    assert result["remaining"] == 0
    assert tuple(_lease_row(database, "lease-INFRA-LEG-ABS")) == (
        "wt:legacy:lease-INFRA-LEG-ABS",
        None,
    )
    assert tuple(_lease_row(database, "lease-INFRA-LEG-REL")) == (
        "wt:legacy:lease-INFRA-LEG-REL",
        None,
    )
    present_row = _lease_row(database, "lease-INFRA-LEG-PRESENT")
    assert present_row["worktree_identity"] == compute_worktree_identity(str(present))
    assert present_row["checkout_key"] == os.path.realpath(str(present))
