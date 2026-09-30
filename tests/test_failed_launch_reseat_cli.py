"""INFRA-302 (reopened): the REAL-COMPOSITION seam for the failed-launch
reseat's package binding (Sol correction f43f4cad, finding P1).

``cli._compose_failed_launch_reseat`` reuses ``cli._open_rotation_
collaborators`` -- the same one-shot composition ``rotate-lead`` itself
uses -- but that composition used to supply neither ``packages`` to
``ProjectCellService`` nor ``replacement_packages``/
``replacement_package_materializer`` to its ``CmuxLeadSeater``. A staged
visible takeover therefore froze no replacement package, and
``ProjectCellService.transfer_failed_launch_in`` bound none, so the
successor's supported semantic ACK (``issue_targeting.
acknowledge_target_in``) had nothing to validate a package against.

These tests drive the ACTUAL ``_compose_failed_launch_reseat`` composition
through the real ``failed-launch-reseat`` CLI command (``main`` ->
``open_runtime(enable_live=False)`` -> ``_compose_failed_launch_reseat`` ->
``_open_rotation_collaborators``) -- never a fake reseat outcome, and
never a monkeypatch of ``_compose_failed_launch_reseat``,
``CmuxLeadSeater.stage``, or ``CmuxLeadSeater.ensure`` themselves (that
is exactly what ``tests/test_cli.py``'s own four ``failed-launch-reseat``
tests do, deliberately, to isolate the CLI's parser/dispatch/output
shaping from the transition -- this file exists precisely to cover the
transition's REAL collaborator wiring those tests skip). The only faked
seams are the process/network boundary: the cmux CLI client
(``CmuxCliAdapter`` -> ``tests.test_cmux_surfaces.FakePort``) and the
Claude profile auth probe (``ClaudeProfileProbe.check``).

The package-managed predecessor cell is built the same way
``tests/test_failed_launch_reseat.py``'s own ``_prepare_failed_launch``
builds its fixture -- a real classic-seat ``dispatch()`` through a
standalone, fixture-only ``ProjectCellService`` (never the composition
under test) -- so the incumbent's assignment/claim/lease/packet are
production-shaped rows, not hand-rolled SQL guesses at
``assignment_supersede``'s identity predicates.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest

from hermes_orchestrator import cli as cli_module
from hermes_orchestrator.assignment_supersede import AssignmentReplayHolds
from hermes_orchestrator.cells import ProjectCellService
from hermes_orchestrator.claude import ClaudeEvent, LeadTurnRequest
from hermes_orchestrator.cmux import CmuxSurfaceRef
from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.issue_targeting import (
    TargetActivationRefused,
    acknowledge_target_in,
)
from hermes_orchestrator.lead_assignments import LeadAssignments
from hermes_orchestrator.linear import LinearProjection
from hermes_orchestrator.profiles import ProfileHealth, ProfilePool, ProfileRegistry
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.work_claims import WorkerBindings
from hermes_orchestrator.worktrees import WorktreeLeases
from tests.test_cli import (
    _write_cmux_config,
    _write_profiles_config,
    base_arguments,
    invoke,
)
from tests.test_cmux_surfaces import FakePort

INCUMBENT_SESSION = UUID("11111111-1111-4111-8111-111111111111")


def test_rotation_retry_claim_cannot_bypass_live_reseat(tmp_path: Path) -> None:
    from hermes_orchestrator.lead_rotation import LeadRotation
    from tests.test_lead_rotation import insert_live_reseat

    database = Database.open(tmp_path / "claim.db")
    try:
        insert_live_reseat(database, cell_id="other-cell", state="staged")
        rotation = object.__new__(LeadRotation)
        rotation._database = database
        rotation._events = EventStore(database)
        rotation._registration_wait_seconds = 10
        refusal, token = rotation._claim_attempt("cell-demo", "handoff-demo")
        assert refusal is not None
        assert token is None
        assert database.scalar("SELECT count(*) FROM events") == 0
    finally:
        database.close()


FRESH_REPLACEMENT_REF = CmuxSurfaceRef(
    workspace_uuid="77777777-7777-4777-8777-777777777777",
    surface_uuid="77777777-7777-4777-8777-888888888888",
)


# --- fixture-only collaborators (never the composition under test) -----


class _IssueGit:
    """Minimal git double -- enough for ``_bind_issue_lane`` to
    materialize a first-assignment worktree lease (mirrors
    ``tests.test_failed_launch_reseat``'s own ``_IssueGit``)."""

    def worktree_add_branch(self, repo_path: Path, path: Path, branch: str) -> None:
        return None

    def local_branch_exists(self, repo_path: Path, branch: str) -> bool:
        return False

    def fetch(self, repo_path: Path, remote: str, branch: str) -> None:
        return None

    def worktree_add_new_branch(
        self, repo_path: Path, path: Path, branch: str, start_point: str
    ) -> None:
        return None

    def worktree_list(self, repo_path: Path) -> tuple[str, ...]:
        return ()

    def branch(self, path: Path) -> str | None:
        return None


class _FixtureSeater:
    """Minimal ``LeadSeatEnsurer`` -- arms the classic-seat dispatch that
    creates the INCUMBENT's rows without spawning a real terminal. Never
    used by the composition under test -- only by the fixture builder
    that legitimately produces the predecessor's durable rows."""

    async def ensure(self, **identity: object) -> object:
        return object()


class _FixtureRunner:
    def __init__(self) -> None:
        self.retired: list[UUID] = []

    def start_lead(
        self, request: LeadTurnRequest
    ) -> AsyncIterator[ClaudeEvent]:  # pragma: no cover
        raise AssertionError("classic-seat dispatch must never start a lead")

    def resume_lead(
        self, session_id: UUID, request: LeadTurnRequest
    ) -> AsyncIterator[ClaudeEvent]:  # pragma: no cover
        raise AssertionError("classic-seat dispatch must never resume a lead")

    async def retire_session(self, session_id: UUID) -> None:
        self.retired.append(session_id)


class _FixtureLinear:
    async def validate(self, project_key: str, issue_id: str) -> object:
        return object()

    async def project(
        self, issue_id: str, target: LinearProjection, effect_id: str
    ) -> object:
        return object()


def _admit(queue: QueueService, issue_id: str, *, project_key: str) -> None:
    queue.admit(
        AdmissionRequest(
            issue_id=issue_id,
            project_key=project_key,
            linear_priority=1,
            admitted_by="operator",
            instruction_id=f"chat-{issue_id}",
        )
    )


def _seed_package_managed_predecessor(
    repo_root: Path,
    state_dir: Path,
    *,
    project_key: str = "demo",
    cell_id: str = "cell-1",
    issue_id: str = "ENG-9",
    incumbent_session: UUID = INCUMBENT_SESSION,
    fresh_replacement: str = "max-d",
) -> dict[str, object]:
    """Seed the live INFRA-323 shape: a package-managed development cell
    on a capped profile, its real published/unacknowledged first
    assignment (claim+lease+hold), a fresh available replacement, and
    the two other profiles leased to unrelated projects.

    The incumbent's seat/assignment are produced by a REAL ``dispatch()``
    through a standalone ``ProjectCellService`` -- never the composition
    under test -- exactly as ``tests.test_failed_launch_reseat``'s own
    ``_prepare_failed_launch`` does. Only the capacity observations and
    other-project leases are raw inserted rows (pure data, not behavior).
    """

    database = Database.open(state_dir / "state.db")
    try:
        events = EventStore(database)
        queue = QueueService(database, events, {project_key})
        registry = ProfileRegistry.load(repo_root / "config" / "profiles.yaml")
        fixed_now = datetime(2026, 9, 13, tzinfo=UTC)
        profiles = ProfilePool(registry, now=lambda: fixed_now)
        for profile in registry.profiles:
            profiles.record_health(
                ProfileHealth(
                    profile_alias=profile.alias,
                    eligible=True,
                    reason="eligible",
                    last_checked_at=fixed_now,
                )
            )
        leases = WorktreeLeases(database, events)
        assignments = LeadAssignments(database, events=events)
        service = ProjectCellService(
            database=database,
            events=events,
            queue=queue,
            profiles=profiles,
            runner=_FixtureRunner(),
            linear=_FixtureLinear(),
            project_paths={project_key: repo_root},
            session_ids=lambda: incumbent_session,
            cell_ids=lambda: cell_id,
            worktree_leases=leases,
            issue_git=_IssueGit(),
            issue_repo_paths={project_key: repo_root},
            surfaces=_FixtureSeater(),
            classic_seats=True,
            assignments=assignments,
        )
        _admit(queue, issue_id, project_key=project_key)
        dispatched = asyncio.run(service.dispatch(issue_id))
        assert dispatched.status == "seated", dispatched

        [packet] = assignments.pending_for_session(str(incumbent_session))
        incumbent_profile = packet.profile_alias

        bindings = CmuxSurfaceBindings(database=database, events=events)
        bindings.bind_lead(
            project_key=project_key,
            cell_id=cell_id,
            session_id=str(incumbent_session),
            profile_alias=incumbent_profile,
            ref=CmuxSurfaceRef(
                workspace_uuid="22222222-2222-4222-8222-222222222222",
                surface_uuid="33333333-3333-4333-8333-333333333333",
            ),
        )

        holds = AssignmentReplayHolds(database, events=events)
        holds.hold(
            assignment_id=packet.assignment_id,
            session_id=str(incumbent_session),
            reason="operator investigation of a stuck launch",
        )

        stamp = datetime.now(UTC).isoformat()
        with database.transaction() as connection:
            # ``ProfilePool``'s durable capacity-evidence port
            # (``ProfileCapacityEvidence.latest``) reads observations by
            # the LITERAL model key ``"fable"`` (``durable_cap_refusal``/
            # ``_capacity_refusal`` both call ``latest(alias, "fable")``)
            # -- never a provider model id -- matching
            # ``tests.test_cli._seed_capacity_observation``'s own
            # convention exactly, since this fixture is read by the
            # REAL composed pool, not a fake.
            connection.execute(
                "INSERT INTO profile_capacity_observations("
                "profile_alias, model, state, source, observed_at, "
                "resets_at) VALUES (?, 'fable', 'capped', "
                "'provider_limit', ?, ?)",
                (incumbent_profile, stamp, "2026-09-20T00:00:00+00:00"),
            )
            connection.execute(
                "INSERT INTO profile_capacity_observations("
                "profile_alias, model, state, source, observed_at, "
                "resets_at) VALUES (?, 'fable', 'available', "
                "'operator_attestation', ?, NULL)",
                (fresh_replacement, stamp),
            )
            for alias, other_project in (
                ("max-b", "pr2"),
                ("max-c", "agent-orchestration"),
            ):
                if alias in (incumbent_profile, fresh_replacement):
                    continue
                connection.execute(
                    "INSERT OR IGNORE INTO profile_leases(profile_alias, "
                    "project_key, state, acquired_at, lane_role) VALUES "
                    "(?, ?, 'active', ?, 'development')",
                    (alias, other_project, stamp),
                )
        return {
            "project_key": project_key,
            "cell_id": cell_id,
            "issue_id": issue_id,
            "incumbent_session": str(incumbent_session),
            "incumbent_profile": incumbent_profile,
            "assignment_id": packet.assignment_id,
        }
    finally:
        database.close()


def _incumbent_ownership_snapshot(
    state_dir: Path, *, cell_id: str
) -> tuple[object, object, object]:
    """The three durable rows a refused transfer must never touch."""

    database = Database.open(state_dir / "state.db")
    try:
        cell = database.execute(
            "SELECT profile_alias, session_id, state FROM project_cells "
            "WHERE cell_id = ?",
            (cell_id,),
        ).fetchone()
        lease = database.execute(
            "SELECT profile_alias, project_key, state FROM profile_leases "
            "ORDER BY profile_alias"
        ).fetchall()
        binding = WorkerBindings(database, events=EventStore(database)).active_for_cell(
            cell_id
        )
        return (
            dict(cell) if cell is not None else None,
            [dict(row) for row in lease],
            None if binding is None else (binding.session_id, binding.generation),
        )
    finally:
        database.close()


def _install_process_seams(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fake ONLY the process/network seams -- the cmux CLI client and the
    Claude profile auth probe -- never the composition itself."""

    monkeypatch.setattr(
        cli_module,
        "CmuxCliAdapter",
        lambda *args, **kwargs: FakePort(
            next_refs=[
                FRESH_REPLACEMENT_REF,
                CmuxSurfaceRef(
                    workspace_uuid="99999999-9999-4999-8999-999999999999",
                    surface_uuid="99999999-9999-4999-8999-000000000000",
                ),
            ]
        ),
    )

    def _eligible_check(self: object, alias: str) -> ProfileHealth:
        return ProfileHealth(
            profile_alias=alias,
            eligible=True,
            reason="eligible",
            last_checked_at=datetime.now(UTC),
        )

    monkeypatch.setattr(cli_module.ClaudeProfileProbe, "check", _eligible_check)


def _run_failed_launch_reseat(
    configured_repo: tuple[Path, Path],
    *,
    cell_id: str,
    incumbent_session: str,
    replacement: str | None = "max-d",
) -> dict[str, object]:
    result = invoke(
        [
            *base_arguments(configured_repo),
            "failed-launch-reseat",
            "--cell",
            cell_id,
            "--session",
            incumbent_session,
            *(["--replacement", replacement] if replacement is not None else []),
            "--json",
        ]
    )
    payload = json.loads(result.stdout)
    payload["_exit_code"] = result.exit_code
    payload["_output"] = result.output
    return payload


# --- 1. Package-managed predecessor -> real composition -> successor ---
# --- ACK succeeds --------------------------------------------------------


def test_supported_semantic_ack_succeeds_through_real_cli_composition(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The exact Sol P1 regression: through the REAL
    ``_compose_failed_launch_reseat`` composition (never a fake reseat
    outcome), a package-managed predecessor's failed-launch reseat
    stages the replacement's visible seat carrying its frozen launch
    package, transfers ownership binding EXACTLY that package, and
    publishes a successor that passes ``issue_targeting.
    acknowledge_target_in`` -- the SAME supported semantic ACK guard the
    sidecar channel and the Stop-hook fallback both call -- rather than
    raising ``TargetActivationRefused`` because the successor's
    ``package_hash`` was left ``None``.
    """

    repo_root, state_dir = configured_repo
    _write_cmux_config(repo_root)
    _write_profiles_config(repo_root)
    _install_process_seams(monkeypatch)
    monkeypatch.setattr("hermes_orchestrator.attribution_source._active_git_sha",
                        lambda _: "a" * 40)

    from tests.test_cmux_surfaces import (
        FakeChannelLaunch,
        FakeTrustTrigger,
        TrustVerdict,
        _classic_acknowledger,
    )
    monkeypatch.setattr(cli_module, "build_channel_collaborators", lambda **_: (
        FakeChannelLaunch(config=state_dir / "channel.json"),
        FakeTrustTrigger(verdict=TrustVerdict(confirmed=True)),
    ))
    monkeypatch.setattr(FakeChannelLaunch, "generate",
                        lambda self, **kw: state_dir / f"{kw['session_id']}.mcp.json")
    monkeypatch.setattr(
        cli_module, "_classic_session_acknowledger",
        lambda *_: _classic_acknowledger("11111111-2222-4333-8444-555555555555"),
    )

    seed = _seed_package_managed_predecessor(repo_root, state_dir)

    outcome = _run_failed_launch_reseat(
        configured_repo,
        cell_id=str(seed["cell_id"]),
        incumbent_session=str(seed["incumbent_session"]),
    )

    assert outcome.get("refused") is None, outcome
    assert outcome["_exit_code"] == 0, outcome["_output"]
    assert outcome["kind"] == "awaiting_ack", outcome
    successor_assignment_id = str(outcome["successor_assignment_id"])
    replacement_session_id = str(outcome["replacement_session_id"])
    assert outcome["replacement_profile_alias"] == "max-d"

    database = Database.open(state_dir / "state.db")
    try:
        events = EventStore(database)
        assignments = LeadAssignments(database, events=events)

        successor_row = database.execute(
            "SELECT state, package_hash, profile_alias, session_id "
            "FROM lead_assignments WHERE assignment_id = ?",
            (successor_assignment_id,),
        ).fetchone()
        assert successor_row is not None
        assert successor_row["state"] == "published"
        assert successor_row["package_hash"] is not None, (
            "the successor's package_hash must be bound -- the whole "
            "point of this composition fix"
        )
        assert successor_row["profile_alias"] == "max-d"
        assert successor_row["session_id"] == replacement_session_id

        from hermes_orchestrator.provider_sessions import ProviderSessionReceipts
        [receipt] = ProviderSessionReceipts(database, events).for_seat(
            str(seed["cell_id"]), 2
        )
        assert receipt.content_hash == successor_row["package_hash"]
        assert receipt.session_ref == "11111111-2222-4333-8444-555555555555"

        with database.transaction() as connection:
            acknowledged = acknowledge_target_in(
                connection,
                database=database,
                events=events,
                assignments=assignments,
                assignment_id=successor_assignment_id,
                session_id=replacement_session_id,
            )
        assert acknowledged.assignment_id == successor_assignment_id

        acknowledged_row = database.execute(
            "SELECT state FROM lead_assignments WHERE assignment_id = ?",
            (successor_assignment_id,),
        ).fetchone()
        assert acknowledged_row["state"] == "acknowledged"

        bound_hash = database.execute(
            "SELECT content_hash FROM seat_package_bindings "
            "WHERE seat_id = ? ORDER BY generation DESC LIMIT 1",
            (str(seed["cell_id"]),),
        ).fetchone()
        assert bound_hash is not None
        assert bound_hash["content_hash"] == successor_row["package_hash"]
    finally:
        database.close()


# --- 2. Missing/unbindable staged package refuses transfer, incumbent --
# --- ownership untouched -------------------------------------------------


def test_missing_staged_package_refuses_transfer_incumbent_unchanged(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the replacement's role-package prompt cannot resolve at all
    (the live analogue: a role misconfigured or a prompt asset missing
    between staging and transfer), nothing is ever frozen for the
    staged takeover. ``ProjectCellService.transfer_failed_launch_in``
    -- wired with a real package binder by this composition -- refuses
    the transfer with ``RotationBlocked``/``TRANSFER_REFUSED`` rather
    than moving ownership unbound, and the incumbent's
    ``project_cells``/``profile_leases``/``worker_bindings`` rows are
    left exactly as they were.
    """

    repo_root, state_dir = configured_repo
    _write_cmux_config(repo_root)
    _write_profiles_config(repo_root)
    _install_process_seams(monkeypatch)

    seed = _seed_package_managed_predecessor(repo_root, state_dir)

    # An "implementer" role bound to a prompt asset that does not exist
    # -- never resolvable, so every live preview (and therefore every
    # freeze) resolves to ``None``, exactly as an unbindable/never-
    # stored frozen row would. Deliberately NOT the shared
    # ``claude-lead.md`` the base composition also needs for the
    # classic lead's own (unrelated) prompt resolution -- deleting that
    # would refuse the whole composition before ever reaching package
    # logic at all.
    (repo_root / "config" / "roles.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    implementer:\n"
        "      prompt_file: missing-implementer-package.md\n",
        encoding="utf-8",
    )

    before = _incumbent_ownership_snapshot(state_dir, cell_id=str(seed["cell_id"]))

    outcome = _run_failed_launch_reseat(
        configured_repo,
        cell_id=str(seed["cell_id"]),
        incumbent_session=str(seed["incumbent_session"]),
    )

    assert outcome["_exit_code"] == 1, outcome["_output"]
    assert outcome.get("refused") in ("TRANSFER_REFUSED", "SUCCESSOR_INCOMPLETE"), (
        outcome
    )

    after = _incumbent_ownership_snapshot(state_dir, cell_id=str(seed["cell_id"]))
    assert after == before, (
        "a refused transfer must never move project_cells/profile_leases/"
        "worker_bindings ownership off the incumbent"
    )

    database = Database.open(state_dir / "state.db")
    try:
        successor_state = database.execute(
            "SELECT state FROM lead_assignments WHERE assignment_id = ?",
            (seed["assignment_id"],),
        ).fetchone()
        assert successor_state["state"] == "published", (
            "the ORIGINAL first assignment must still be the live, "
            "unsuperseded packet after a refused transfer"
        )
    finally:
        database.close()


# --- 3. A changed package resolution cannot disagree with the ---------
# --- committed/launched identity -----------------------------------------


def test_changed_resolution_after_transfer_never_disagrees_with_bound_hash(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once a failed-launch reseat has committed a binding, a LATER
    change to the live role-package configuration (the prompt file
    content, hence its content-addressed hash) must never retroactively
    change what was already bound -- ``seat_package_bindings``' row for
    the replacement's generation is the frozen, launched identity, not
    a live re-resolution."""

    from hermes_orchestrator.config import load_settings
    from hermes_orchestrator.role_packages import RolePackageStore
    from hermes_orchestrator.runtime import resolve_prompt_file
    from hermes_orchestrator.seat_packages import SeatPackageBinder

    repo_root, state_dir = configured_repo
    _write_cmux_config(repo_root)
    _write_profiles_config(repo_root)
    _install_process_seams(monkeypatch)

    seed = _seed_package_managed_predecessor(repo_root, state_dir)

    outcome = _run_failed_launch_reseat(
        configured_repo,
        cell_id=str(seed["cell_id"]),
        incumbent_session=str(seed["incumbent_session"]),
    )
    assert outcome.get("refused") is None, outcome
    assert outcome["_exit_code"] == 0, outcome["_output"]

    database = Database.open(state_dir / "state.db")
    try:
        successor_row = database.execute(
            "SELECT package_hash FROM lead_assignments WHERE assignment_id = ?",
            (outcome["successor_assignment_id"],),
        ).fetchone()
        launched_hash = successor_row["package_hash"]
        assert launched_hash is not None

        bound_before = database.execute(
            "SELECT content_hash FROM seat_package_bindings "
            "WHERE seat_id = ? ORDER BY generation DESC LIMIT 1",
            (str(seed["cell_id"]),),
        ).fetchone()
        assert bound_before["content_hash"] == launched_hash
    finally:
        database.close()

    # The live role-package configuration changes AFTER the transfer
    # already committed -- a different prompt resolves to a different
    # content-addressed hash.
    (repo_root / "prompts" / "claude-lead.md").write_text(
        "# claude-lead.md (changed after the reseat committed)\n",
        encoding="utf-8",
    )
    settings = load_settings(repo_root, state_dir)
    binder = SeatPackageBinder(
        RolePackageStore(database := Database.open(state_dir / "state.db")),
        settings=settings,
        prompt_resolver=resolve_prompt_file,
    )
    try:
        changed_snapshot = binder.preview_snapshot(
            str(seed["project_key"]), "implementer"
        )
    finally:
        database.close()
    assert changed_snapshot is not None
    assert changed_snapshot.content_hash != launched_hash, (
        "the live resolution must have actually changed for this test "
        "to prove anything"
    )

    database = Database.open(state_dir / "state.db")
    try:
        bound_after = database.execute(
            "SELECT content_hash FROM seat_package_bindings "
            "WHERE seat_id = ? ORDER BY generation DESC LIMIT 1",
            (str(seed["cell_id"]),),
        ).fetchone()
        assert bound_after["content_hash"] == launched_hash, (
            "a later live resolution change must never retroactively "
            "disagree with the already-committed, already-launched "
            "binding"
        )
        assert bound_after["content_hash"] != changed_snapshot.content_hash
    finally:
        database.close()


# --- 4. INFRA-328 (Sol correction 0b2b8c29): a FAILED package-managed --
# --- predecessor reseats through the REAL composition, exactly once ---


def _seed_package_managed_failed_predecessor(
    repo_root: Path,
    state_dir: Path,
    *,
    project_key: str = "demo",
    cell_id: str = "cell-1",
    issue_id: str = "ENG-9",
    incumbent_session: UUID = INCUMBENT_SESSION,
    fresh_replacement: str = "max-d",
) -> dict[str, object]:
    """The live INFRA-323 shape, but the incumbent never confirmed at
    all: same package-managed development cell, capped profile, and
    real published/unacknowledged first assignment (claim+lease+hold)
    as :func:`_seed_package_managed_predecessor`, except the throwaway
    dispatch service is wired with a REAL ``SeatPackageBinder`` (so the
    predecessor's OWN first assignment carries a real, generation-1
    bound package -- exactly the strict identity INFRA-328 now proves
    for a failed incumbent), no cmux lead seat is ever bound for it
    (a failed incumbent never acquires process custody), and the cell
    is left durably ``failed`` with a ``project_cell.start_failed``
    event naming ``subscription_limit`` -- the same durable proof
    ``tests.test_failed_launch_reseat``'s own ``_prepare_failed_incumbent``
    fixture writes.
    """

    from hermes_orchestrator.config import load_settings
    from hermes_orchestrator.role_packages import RolePackageStore
    from hermes_orchestrator.runtime import resolve_prompt_file
    from hermes_orchestrator.seat_packages import SeatPackageBinder

    database = Database.open(state_dir / "state.db")
    try:
        events = EventStore(database)
        queue = QueueService(database, events, {project_key})
        registry = ProfileRegistry.load(repo_root / "config" / "profiles.yaml")
        fixed_now = datetime(2026, 9, 13, tzinfo=UTC)
        profiles = ProfilePool(registry, now=lambda: fixed_now)
        for profile in registry.profiles:
            profiles.record_health(
                ProfileHealth(
                    profile_alias=profile.alias,
                    eligible=True,
                    reason="eligible",
                    last_checked_at=fixed_now,
                )
            )
        leases = WorktreeLeases(database, events)
        assignments = LeadAssignments(database, events=events)
        settings = load_settings(repo_root, state_dir)
        seat_packages = SeatPackageBinder(
            RolePackageStore(database), settings=settings,
            prompt_resolver=resolve_prompt_file,
        )
        service = ProjectCellService(
            database=database,
            events=events,
            queue=queue,
            profiles=profiles,
            runner=_FixtureRunner(),
            linear=_FixtureLinear(),
            project_paths={project_key: repo_root},
            session_ids=lambda: incumbent_session,
            cell_ids=lambda: cell_id,
            worktree_leases=leases,
            issue_git=_IssueGit(),
            issue_repo_paths={project_key: repo_root},
            surfaces=_FixtureSeater(),
            classic_seats=True,
            assignments=assignments,
            packages=seat_packages,
        )
        _admit(queue, issue_id, project_key=project_key)
        dispatched = asyncio.run(service.dispatch(issue_id))
        assert dispatched.status == "seated", dispatched

        [packet] = assignments.pending_for_session(str(incumbent_session))
        incumbent_profile = packet.profile_alias
        assert packet.package_hash is not None, (
            "the package-managed throwaway dispatch must bind the "
            "predecessor's own first assignment to a real package"
        )

        holds = AssignmentReplayHolds(database, events=events)
        holds.hold(
            assignment_id=packet.assignment_id,
            session_id=str(incumbent_session),
            reason="operator investigation of a stuck launch",
        )

        stamp = datetime.now(UTC).isoformat()
        with database.transaction() as connection:
            connection.execute(
                "UPDATE project_cells SET state = 'failed', updated_at = ? "
                "WHERE cell_id = ?",
                (stamp, cell_id),
            )
            events.append(
                connection,
                EventInput(
                    event_type="project_cell.start_failed",
                    aggregate_type="project_cell",
                    aggregate_id=cell_id,
                    payload={
                        "project_key": project_key,
                        "profile_alias": incumbent_profile,
                        "issue_id": issue_id,
                        "session_id": str(incumbent_session),
                        "reason": "subscription_limit",
                    },
                ),
            )
            connection.execute(
                "INSERT INTO profile_capacity_observations("
                "profile_alias, model, state, source, observed_at, "
                "resets_at) VALUES (?, 'fable', 'capped', "
                "'provider_limit', ?, ?)",
                (incumbent_profile, stamp, "2026-09-20T00:00:00+00:00"),
            )
            connection.execute(
                "INSERT INTO profile_capacity_observations("
                "profile_alias, model, state, source, observed_at, "
                "resets_at) VALUES (?, 'fable', 'available', "
                "'operator_attestation', ?, NULL)",
                (fresh_replacement, stamp),
            )
            for alias, other_project in (
                ("max-b", "pr2"),
                ("max-c", "agent-orchestration"),
            ):
                if alias in (incumbent_profile, fresh_replacement):
                    continue
                connection.execute(
                    "INSERT OR IGNORE INTO profile_leases(profile_alias, "
                    "project_key, state, acquired_at, lane_role) VALUES "
                    "(?, ?, 'active', ?, 'development')",
                    (alias, other_project, stamp),
                )
        return {
            "project_key": project_key,
            "cell_id": cell_id,
            "issue_id": issue_id,
            "incumbent_session": str(incumbent_session),
            "incumbent_profile": incumbent_profile,
            "assignment_id": packet.assignment_id,
            "predecessor_package_hash": packet.package_hash,
            "predecessor_generation": 1,
        }
    finally:
        database.close()


def test_failed_incumbent_supported_semantic_ack_succeeds_through_real_cli_composition(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-328 (Sol correction 0b2b8c29): the failed-incumbent analogue
    of ``test_supported_semantic_ack_succeeds_through_real_cli_composition``
    above -- a package-managed predecessor that never confirmed at all
    (durably ``failed`` before ever launching) reseats through the REAL
    ``_compose_failed_launch_reseat`` composition exactly once, its
    frozen replacement package provenance is preserved end to end, and
    the successor passes ``issue_targeting.acknowledge_target_in`` --
    the SAME supported semantic ACK guard -- exactly once."""

    repo_root, state_dir = configured_repo
    _write_cmux_config(repo_root)
    _write_profiles_config(repo_root)
    _install_process_seams(monkeypatch)
    monkeypatch.setattr("hermes_orchestrator.attribution_source._active_git_sha",
                        lambda _: "a" * 40)

    from tests.test_cmux_surfaces import (
        FakeChannelLaunch,
        FakeTrustTrigger,
        TrustVerdict,
        _classic_acknowledger,
    )
    monkeypatch.setattr(cli_module, "build_channel_collaborators", lambda **_: (
        FakeChannelLaunch(config=state_dir / "channel.json"),
        FakeTrustTrigger(verdict=TrustVerdict(confirmed=True)),
    ))
    monkeypatch.setattr(FakeChannelLaunch, "generate",
                        lambda self, **kw: state_dir / f"{kw['session_id']}.mcp.json")
    monkeypatch.setattr(
        cli_module, "_classic_session_acknowledger",
        lambda *_: _classic_acknowledger("11111111-2222-4333-8444-555555555555"),
    )

    seed = _seed_package_managed_failed_predecessor(repo_root, state_dir)

    outcome = _run_failed_launch_reseat(
        configured_repo,
        cell_id=str(seed["cell_id"]),
        incumbent_session=str(seed["incumbent_session"]),
    )

    assert outcome.get("refused") is None, outcome
    assert outcome["_exit_code"] == 0, outcome["_output"]
    assert outcome["kind"] == "awaiting_ack", outcome
    successor_assignment_id = str(outcome["successor_assignment_id"])
    replacement_session_id = str(outcome["replacement_session_id"])
    assert outcome["replacement_profile_alias"] == "max-d"

    database = Database.open(state_dir / "state.db")
    try:
        events = EventStore(database)
        assignments = LeadAssignments(database, events=events)

        successor_row = database.execute(
            "SELECT state, package_hash, profile_alias, session_id, "
            "seat_generation FROM lead_assignments WHERE assignment_id = ?",
            (successor_assignment_id,),
        ).fetchone()
        assert successor_row is not None
        assert successor_row["state"] == "published"
        assert successor_row["package_hash"] is not None
        # An unchanged role-package resolution legitimately produces the
        # SAME content hash for the predecessor's and the replacement's
        # generations -- the frozen provenance this proves is that the
        # successor's package is the REPLACEMENT's own bound generation
        # (below), never a value merely carried over unproven.
        assert seed["predecessor_package_hash"] is not None
        assert successor_row["profile_alias"] == "max-d"
        assert successor_row["session_id"] == replacement_session_id

        bound_hash = database.execute(
            "SELECT content_hash FROM seat_package_bindings "
            "WHERE seat_id = ? AND generation = ?",
            (str(seed["cell_id"]), successor_row["seat_generation"]),
        ).fetchone()
        assert bound_hash is not None
        assert bound_hash["content_hash"] == successor_row["package_hash"]

        with database.transaction() as connection:
            acknowledged = acknowledge_target_in(
                connection,
                database=database,
                events=events,
                assignments=assignments,
                assignment_id=successor_assignment_id,
                session_id=replacement_session_id,
            )
        assert acknowledged.assignment_id == successor_assignment_id

        acknowledged_row = database.execute(
            "SELECT state FROM lead_assignments WHERE assignment_id = ?",
            (successor_assignment_id,),
        ).fetchone()
        assert acknowledged_row["state"] == "acknowledged"

        # ``acknowledge_target_in`` is the exactly-once semantic ACK: a
        # second call against the now-acknowledged (no longer
        # ``published``) packet must refuse, never silently re-run.
        with (
            database.transaction() as connection,
            pytest.raises(TargetActivationRefused),
        ):
            acknowledge_target_in(
                connection,
                database=database,
                events=events,
                assignments=assignments,
                assignment_id=successor_assignment_id,
                session_id=replacement_session_id,
            )
    finally:
        database.close()


# --- 5. INFRA-328 (Sol correction a7fdf5ae, reviewed commit f34b268) ---
# --- a failed incumbent's packet with NO recorded generation refuses ---


def test_failed_incumbent_null_generation_refuses_before_any_write(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sol correction a7fdf5ae (reviewed commit f34b268): the strict
    failed-incumbent proof used to enforce generation equality ONLY
    when the packet's own ``seat_generation`` was non-NULL, so a packet
    missing that evidence entirely bypassed the check outright. This is
    the same real package-managed failed-incumbent composition as
    ``test_failed_incumbent_supported_semantic_ack_succeeds_through_
    real_cli_composition`` above -- its predecessor packet's generation
    is confirmed to be 1 -- but here that column is NULLed out before
    the CLI reseat ever runs, exactly Sol's probe. The CLI reseat must
    refuse ``IDENTITY_DRIFT:generation`` before any
    ``failed_launch_reseats`` row, staged replacement seat, or
    packet/claim/lease/binding write -- never recovering the missing
    generation from the incumbent's currently selected worker binding.
    Restoring the recorded generation to its original value lets the
    SAME fixture reseat exactly once and pass the authentic semantic
    ACK, proving the refusal above was specific to the missing
    evidence, not the fixture."""

    repo_root, state_dir = configured_repo
    _write_cmux_config(repo_root)
    _write_profiles_config(repo_root)
    _install_process_seams(monkeypatch)
    monkeypatch.setattr("hermes_orchestrator.attribution_source._active_git_sha",
                        lambda _: "a" * 40)

    from tests.test_cmux_surfaces import (
        FakeChannelLaunch,
        FakeTrustTrigger,
        TrustVerdict,
        _classic_acknowledger,
    )
    monkeypatch.setattr(cli_module, "build_channel_collaborators", lambda **_: (
        FakeChannelLaunch(config=state_dir / "channel.json"),
        FakeTrustTrigger(verdict=TrustVerdict(confirmed=True)),
    ))
    monkeypatch.setattr(FakeChannelLaunch, "generate",
                        lambda self, **kw: state_dir / f"{kw['session_id']}.mcp.json")
    monkeypatch.setattr(
        cli_module, "_classic_session_acknowledger",
        lambda *_: _classic_acknowledger("11111111-2222-4333-8444-555555555555"),
    )

    seed = _seed_package_managed_failed_predecessor(repo_root, state_dir)
    assert seed["predecessor_generation"] == 1

    before = _incumbent_ownership_snapshot(state_dir, cell_id=str(seed["cell_id"]))

    database = Database.open(state_dir / "state.db")
    try:
        recorded = database.execute(
            "SELECT seat_generation FROM lead_assignments "
            "WHERE assignment_id = ?",
            (seed["assignment_id"],),
        ).fetchone()
        assert recorded["seat_generation"] == 1
        with database.transaction() as connection:
            connection.execute(
                "UPDATE lead_assignments SET seat_generation = NULL "
                "WHERE assignment_id = ?",
                (seed["assignment_id"],),
            )
    finally:
        database.close()

    outcome = _run_failed_launch_reseat(
        configured_repo,
        cell_id=str(seed["cell_id"]),
        incumbent_session=str(seed["incumbent_session"]),
    )
    assert outcome["_exit_code"] == 1, outcome["_output"]
    assert outcome.get("refused") == "IDENTITY_DRIFT:generation", outcome

    after = _incumbent_ownership_snapshot(state_dir, cell_id=str(seed["cell_id"]))
    assert after == before, (
        "a refusal at proof time must never move project_cells/"
        "profile_leases/worker_bindings ownership off the incumbent"
    )

    database = Database.open(state_dir / "state.db")
    try:
        assert (
            database.scalar(
                "SELECT count(*) FROM failed_launch_reseats WHERE cell_id = ?",
                (str(seed["cell_id"]),),
            )
            == 0
        ), "a refused proof must stage nothing"
        packet_row = database.execute(
            "SELECT state, session_id, seat_generation, work_claim_id, "
            "worktree_lease_id FROM lead_assignments WHERE assignment_id = ?",
            (seed["assignment_id"],),
        ).fetchone()
        assert packet_row["state"] == "published"
        assert packet_row["session_id"] == str(seed["incumbent_session"])
        assert packet_row["seat_generation"] is None
        assert packet_row["work_claim_id"] is not None
        assert packet_row["worktree_lease_id"] is not None

        # Restore the predecessor's own recorded generation -- the
        # SAME fixture, with its evidence intact, must still reseat
        # exactly once and pass the authentic semantic ACK.
        with database.transaction() as connection:
            connection.execute(
                "UPDATE lead_assignments SET seat_generation = 1 "
                "WHERE assignment_id = ?",
                (seed["assignment_id"],),
            )
    finally:
        database.close()

    outcome = _run_failed_launch_reseat(
        configured_repo,
        cell_id=str(seed["cell_id"]),
        incumbent_session=str(seed["incumbent_session"]),
    )
    assert outcome.get("refused") is None, outcome
    assert outcome["_exit_code"] == 0, outcome["_output"]
    assert outcome["kind"] == "awaiting_ack", outcome
    successor_assignment_id = str(outcome["successor_assignment_id"])
    replacement_session_id = str(outcome["replacement_session_id"])
    assert outcome["replacement_profile_alias"] == "max-d"

    database = Database.open(state_dir / "state.db")
    try:
        events = EventStore(database)
        assignments = LeadAssignments(database, events=events)

        successor_row = database.execute(
            "SELECT state, package_hash, profile_alias, session_id, "
            "seat_generation FROM lead_assignments WHERE assignment_id = ?",
            (successor_assignment_id,),
        ).fetchone()
        assert successor_row is not None
        assert successor_row["state"] == "published"
        assert successor_row["profile_alias"] == "max-d"
        assert successor_row["session_id"] == replacement_session_id

        with database.transaction() as connection:
            acknowledged = acknowledge_target_in(
                connection,
                database=database,
                events=events,
                assignments=assignments,
                assignment_id=successor_assignment_id,
                session_id=replacement_session_id,
            )
        assert acknowledged.assignment_id == successor_assignment_id

        acknowledged_row = database.execute(
            "SELECT state FROM lead_assignments WHERE assignment_id = ?",
            (successor_assignment_id,),
        ).fetchone()
        assert acknowledged_row["state"] == "acknowledged"

        with (
            database.transaction() as connection,
            pytest.raises(TargetActivationRefused),
        ):
            acknowledge_target_in(
                connection,
                database=database,
                events=events,
                assignments=assignments,
                assignment_id=successor_assignment_id,
                session_id=replacement_session_id,
            )
    finally:
        database.close()
