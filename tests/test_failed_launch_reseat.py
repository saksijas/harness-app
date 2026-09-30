"""INFRA-302 (reopened): the FAILED-LAUNCH RESEAT owner-scoped repair.

Fixture shapes are adapted from ``tests.test_takeover_continuation``'s
``_prepare_visible_takeover`` (classic-seat dispatch wired with a real
``WorktreeLeases``/``LeadAssignments`` so a genuine bound, UNACKNOWLEDGED
first packet exists) and ``tests.test_cells``'s ``_prepare_staged_
takeover`` (the replacement's cmux seat staged via ``record_intent`` ->
``bind_intent``, left ``residual``) -- but this file's cells never go
through a handoff/permit at all: the whole point of a FAILED-LAUNCH
RESEAT is that the seat never had any transferred custody for a
handoff to protect.

``managed_launches.STAGED_REPLACEMENT_SQL`` already carries the
``failed_launch_reseats`` clause a concurrent agent landed on this
worktree while this module was written (a residual cmux binding
matching a LIVE 'staged' ``failed_launch_reseats`` row counts as a
staged seat for ``CmuxSurfaceBindings.lead_seat_for``, hence
``ProjectCellService._swap_seats_in``), so PHASE 1's seat-stage call
and PHASE 2's transfer routinely complete inside the SAME ``run()``
call once the seat is proven -- there is no separate worktree
dependency left to work around here. ``test_seat_not_proven_leaves_
state_staged`` below proves the ``SEAT_NOT_PROVEN`` branch directly,
independent of that SQL's exact shape, with a ``bindings`` double
whose ``lead_seat_for`` always returns ``None``.
"""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from hermes_orchestrator.assignment_supersede import AssignmentReplayHolds
from hermes_orchestrator.cells import ProjectCellService, RotationBlocked
from hermes_orchestrator.claude import ClaudeEvent, LeadTurnRequest
from hermes_orchestrator.cmux_surfaces import CmuxBinding, CmuxSurfaceBindings
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.failed_launch_reseat import FailedLaunchReseat, ReseatRefused
from hermes_orchestrator.lead_assignments import LeadAssignments
from hermes_orchestrator.linear import LinearProjection
from hermes_orchestrator.profiles import ProfileHealth, ProfilePool, ProfileRegistry
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.system_winddown import (
    complete_resume,
    request_resume,
    request_wind_down,
)
from hermes_orchestrator.worktrees import WorktreeLeases
from tests.test_cmux_surfaces import FRESH, LEAD

SESSION_ID = UUID("11111111-1111-4111-8111-111111111111")
REPLACEMENT_SESSION = UUID("22222222-2222-4222-8222-222222222222")
SESSION_ID_2 = UUID("33333333-3333-4333-8333-333333333333")
REPLACEMENT_SESSION_2 = UUID("44444444-4444-4444-8444-444444444444")
#: The horizon on the incumbent's base weekly-Fable ``capped``
#: observation seeded by ``_prepare_failed_launch`` -- the ONE value a
#: reseat may report as the incumbent's outage horizon.
INCUMBENT_WEEKLY_RESETS_AT = "2026-09-20T00:00:00+00:00"


# --- shared fixtures (this file's own copies, matching every other
# ``test_*.py`` in this suite) -----------------------------------------


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def queue(database: Database) -> QueueService:
    return QueueService(database, EventStore(database), {"demo", "demo2"})


@pytest.fixture
def registry(tmp_path: Path) -> ProfileRegistry:
    path = tmp_path / "profiles.yaml"
    path.write_text(
        "profiles:\n"
        "  - alias: max-a\n"
        f"    config_dir: {tmp_path / '.claude-max-a'}\n"
        "  - alias: max-b\n"
        f"    config_dir: {tmp_path / '.claude-max-b'}\n"
        "  - alias: max-c\n"
        f"    config_dir: {tmp_path / '.claude-max-c'}\n"
        "  - alias: max-d\n"
        f"    config_dir: {tmp_path / '.claude-max-d'}\n",
        encoding="utf-8",
    )
    return ProfileRegistry.load(path)


@pytest.fixture
def profiles(registry: ProfileRegistry) -> ProfilePool:
    pool = ProfilePool(registry, now=lambda: datetime(2026, 9, 13, tzinfo=UTC))
    for profile in registry.profiles:
        pool.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=datetime(2026, 9, 13, tzinfo=UTC),
            )
        )
    return pool


def admit(queue: QueueService, issue_id: str, *, project_key: str = "demo") -> None:
    queue.admit(
        AdmissionRequest(
            issue_id=issue_id,
            project_key=project_key,
            linear_priority=1,
            admitted_by="operator",
            instruction_id=f"chat-{issue_id}",
        )
    )


class RecordingRunner:
    """A ``LeadRunner`` double: classic-seat dispatch never starts or
    resumes a runner-managed lead; records retirements for assertions."""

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


class RecordingLinear:
    def __init__(self) -> None:
        self.targets: list[tuple[str, str | None, str]] = []

    async def project(
        self, issue_id: str, target: LinearProjection, effect_id: str
    ) -> object:
        self.targets.append((issue_id, target.status, target.assignee_alias))
        return object()


class _IssueGit:
    """A minimal git fake -- enough for ``_bind_issue_lane`` to
    materialize a first-assignment worktree lease (mirrors
    ``tests.test_cells._IssueLaneGit``)."""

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


class _Seater:
    """Minimal ``LeadSeatEnsurer`` -- arms the classic-seat dispatch
    path without spawning a real terminal."""

    async def ensure(self, **identity: object) -> object:
        return object()


class FakeReplacementSelector:
    """Minimal ``ReplacementSelector`` double.

    The real ``ProfilePool`` capacity/eligibility machinery is not
    under test here (it is its own slice); this double only proves
    ``FailedLaunchReseat`` calls the ``ReplacementSelector`` Protocol
    correctly and layers its OWN additional exclusions (leased-
    elsewhere, already-reseated-elsewhere) on top of whatever it
    returns.
    """

    def __init__(
        self,
        *,
        eligible: tuple[str, ...] = (),
        capped: frozenset[str] = frozenset(),
    ) -> None:
        self._eligible = eligible
        self._capped = capped
        self.last_refusal: str | None = None
        self.cooldowns: dict[str, datetime | None] = {}

    def eligible_replacements(
        self,
        project_key: str,
        exclude_alias: str,
        *,
        lane_role: str = "development",
        own_reservations: frozenset[str] = frozenset(),
    ) -> tuple[str, ...]:
        candidates = tuple(alias for alias in self._eligible if alias != exclude_alias)
        self.last_refusal = None if candidates else "no configured candidates"
        return candidates

    def durable_cap_refusal(
        self, alias: str, now: datetime | None = None
    ) -> str | None:
        return f"{alias} is durably fable-capped" if alias in self._capped else None

    def set_cooldown(self, alias: str, cooldown_until: datetime | None) -> None:
        self.cooldowns[alias] = cooldown_until


class FakeReseatSeater:
    """Stands in for ``cmux_surfaces.CmuxLeadSeater``: stages the
    replacement's seat through the SAME ``record_intent`` ->
    ``bind_intent`` path production uses
    (``tests.test_cells._prepare_staged_takeover``), left residual,
    idempotent on a repeat call, and records every call made."""

    def __init__(self, bindings: CmuxSurfaceBindings) -> None:
        self._bindings = bindings
        self.stage_calls: list[tuple[str, str, str]] = []
        self.close_calls: list[str] = []
        # Mirrors the real ``CmuxLeadSeater.close_retired`` port: it
        # catches ``CmuxError`` and returns ``False``, it never raises.
        self.fail_close_once = False
        # A genuinely unexpected failure -- kept as its own case so the
        # exception-propagation path stays covered too.
        self.raise_close_once = False
        self.fail_stage_once = False

    async def stage(
        self,
        *,
        project_key: str,
        cell_id: str,
        session_id: str,
        profile_alias: str,
        issue_id: str | None = None,
        classic_command: str | None = None,
        lane_role: str = "development",
    ) -> CmuxBinding | None:
        self.stage_calls.append((cell_id, session_id, profile_alias))
        if self.fail_stage_once:
            self.fail_stage_once = False
            return None
        existing = self._bindings.database.execute(
            "SELECT binding_id FROM cmux_surface_bindings "
            "WHERE cell_id = ? AND session_id = ? AND role = 'lead'",
            (cell_id, session_id),
        ).fetchone()
        if existing is not None:
            return self._bindings.get(str(existing["binding_id"]))
        if self._bindings.active_lead(cell_id) is None:
            # Mirrors the real ``CmuxLeadSeater.stage``
            # (``activate=self._bindings.active_lead(cell_id) is
            # None``): with no active incumbent seat -- exactly a
            # FAILED-LAUNCH RESEAT's failed incumbent -- there is
            # nothing to overlap, so the replacement seats directly
            # ``active`` instead of the residual write-ahead state.
            return self._bindings.bind_lead(
                project_key=project_key,
                cell_id=cell_id,
                session_id=session_id,
                profile_alias=profile_alias,
                ref=FRESH,
                lane_role=lane_role,
            )
        intent = self._bindings.record_intent(
            project_key=project_key,
            cell_id=cell_id,
            session_id=session_id,
            profile_alias=profile_alias,
            lane_role=lane_role,
        )
        return self._bindings.bind_intent(intent.intent_id, ref=FRESH)

    async def close_retired(self, retired: CmuxBinding) -> bool:
        self.close_calls.append(retired.binding_id)
        if self.raise_close_once:
            self.raise_close_once = False
            raise RuntimeError("simulated close_retired failure")
        if self.fail_close_once:
            self.fail_close_once = False
            return False
        return True


class _NeverProvenBindings(CmuxSurfaceBindings):
    """A ``CmuxSurfaceBindings`` double whose ``lead_seat_for`` always
    reports no seat -- deterministically exercises PHASE 2's
    ``SEAT_NOT_PROVEN`` branch regardless of what ``managed_launches.
    STAGED_REPLACEMENT_SQL`` currently recognizes."""

    def lead_seat_for(self, cell_id: str, session_id: str) -> CmuxBinding | None:
        return None


# --- fixture builder ----------------------------------------------------


async def _prepare_failed_launch(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    tmp_path: Path,
    *,
    project_key: str = "demo",
    cell_id: str = "cell-demo",
    issue_id: str = "ENG-9",
    session_id: UUID = SESSION_ID,
    replacement_session_id: UUID = REPLACEMENT_SESSION,
    eligible: tuple[str, ...] = ("max-d",),
    lease_others: bool = True,
    bind_incumbent_seat: bool = True,
) -> dict[str, object]:
    """Dispatch ``issue_id`` onto a real classic-seat cell -- committing
    a real, UNACKNOWLEDGED ``lead_assignments`` packet bound to a real
    worktree lease and work claim -- bind the incumbent's real cmux
    lead seat, place a durable replay hold on the live packet (mirrors
    the live incident's own shape), and record the incumbent's profile
    as durably fable-capped with a fresh ``available`` observation on
    every ``eligible`` alias. Returns every object a test needs."""

    repo = tmp_path / project_key
    repo.mkdir()
    events = EventStore(database)
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    runner = RecordingRunner()
    service = ProjectCellService(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=RecordingLinear(),
        project_paths={project_key: repo},
        session_ids=lambda: session_id,
        cell_ids=lambda: cell_id,
        worktree_leases=leases,
        issue_git=_IssueGit(),
        issue_repo_paths={project_key: repo},
        surfaces=_Seater(),
        classic_seats=True,
        assignments=assignments,
    )
    admit(queue, issue_id, project_key=project_key)
    dispatched = await service.dispatch(issue_id)
    assert dispatched.status == "seated"

    [packet] = assignments.pending_for_session(str(session_id))
    incumbent_profile = packet.profile_alias

    bindings = CmuxSurfaceBindings(database=database, events=events)
    # INFRA-328: a genuinely FAILED incumbent never acquired process
    # custody -- its cmux lead seat never became active -- so a
    # failed-incumbent fixture passes ``bind_incumbent_seat=False`` to
    # skip this. Every existing (live-incumbent) test keeps binding it,
    # unchanged.
    incumbent = (
        bindings.bind_lead(
            project_key=project_key,
            cell_id=cell_id,
            session_id=str(session_id),
            profile_alias=incumbent_profile,
            ref=LEAD,
        )
        if bind_incumbent_seat
        else None
    )

    holds = AssignmentReplayHolds(database, events=events)
    hold = holds.hold(
        assignment_id=packet.assignment_id,
        session_id=str(session_id),
        reason="operator investigation of a stuck launch",
    )

    stamp = datetime.now(UTC).isoformat()
    with database.transaction() as connection:
        # ``model`` carries the CAPACITY FAMILY ('fable'), never a
        # provider model id -- ``cells.record_provider_limit_observation``
        # defaults ``model="fable"`` and every reader scopes to it
        # (``profiles`` ``latest(alias, "fable")``,
        # ``cells._complete_capacity_ingestion``'s ``model = 'fable'``),
        # matching ``tests.test_failed_launch_reseat_cli``'s and
        # ``tests.test_cli._seed_capacity_observation``'s convention.
        connection.execute(
            "INSERT INTO profile_capacity_observations("
            "profile_alias, model, state, source, observed_at, resets_at, "
            "detail, limit_kind) VALUES (?, 'fable', 'capped', "
            "'provider_limit', ?, ?, ?, 'fable')",
            (
                incumbent_profile,
                stamp,
                INCUMBENT_WEEKLY_RESETS_AT,
                "weekly fable limit reached",
            ),
        )
        for alias in eligible:
            connection.execute(
                "INSERT INTO profile_capacity_observations("
                "profile_alias, model, state, source, observed_at, "
                "resets_at, detail, limit_kind) VALUES (?, "
                "'fable', 'available', 'provider_limit', ?, "
                "NULL, NULL, NULL)",
                (alias, stamp),
            )
        if lease_others:
            for alias, other_project in (
                ("max-b", "pr2"),
                ("max-c", "agent-orchestration"),
            ):
                if alias == incumbent_profile or alias in eligible:
                    continue
                connection.execute(
                    "INSERT OR IGNORE INTO profile_leases(profile_alias, "
                    "project_key, state, acquired_at, lane_role) VALUES "
                    "(?, ?, 'active', ?, 'development')",
                    (alias, other_project, stamp),
                )

    seater = FakeReseatSeater(bindings)
    reseat_runner = RecordingRunner()
    fake_profiles = FakeReplacementSelector(
        eligible=eligible, capped=frozenset({incumbent_profile})
    )
    reseat = FailedLaunchReseat(
        database,
        events=events,
        cells=service,
        profiles=fake_profiles,
        assignments=assignments,
        seater=seater,
        bindings=bindings,
        runner=reseat_runner,
        replacement_session_ids=lambda: replacement_session_id,
    )

    return {
        "service": service,
        "assignments": assignments,
        "leases": leases,
        "runner": runner,
        "reseat_runner": reseat_runner,
        "bindings": bindings,
        "incumbent": incumbent,
        "incumbent_profile": incumbent_profile,
        "hold": hold,
        "fake_profiles": fake_profiles,
        "seater": seater,
        "reseat": reseat,
        "assignment_id": packet.assignment_id,
        "project_key": project_key,
        "cell_id": cell_id,
        "issue_id": issue_id,
        "session_id": session_id,
        "replacement_session_id": replacement_session_id,
        "worktree_lease_id": packet.worktree_lease_id,
        "events": events,
    }


async def _prepare_failed_incumbent(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    tmp_path: Path,
    *,
    project_key: str = "demo",
    cell_id: str = "cell-demo",
    issue_id: str = "ENG-9",
    session_id: UUID = SESSION_ID,
    replacement_session_id: UUID = REPLACEMENT_SESSION,
    eligible: tuple[str, ...] = ("max-d",),
    lease_others: bool = True,
    start_failed_reason: str | None = "subscription_limit",
    retire_incumbent_binding: bool = False,
    record_start_failed_event: bool = True,
) -> dict[str, object]:
    """INFRA-328: land ``_prepare_failed_launch``'s real dispatched cell
    -- an UNACKNOWLEDGED packet bound to a real work claim and worktree
    lease, under a durable replay hold, on a durably-capped profile --
    in the LIVE INFRA-323 shape instead: the cell durably ``failed``
    BEFORE it ever confirmed (never seating the incumbent's cmux lead
    seat, mirroring the production zero-process-custody incumbent), and
    (unless a test overrides it) a durable ``project_cell.start_failed``
    event naming ``start_failed_reason``. ``retire_incumbent_binding``
    additionally retires the real generation-1 worker binding a plain
    ``dispatch`` always leaves active, so the SAME fixture proves both
    the "still active" and "already retired" incumbent-binding shapes.
    """

    ctx = await _prepare_failed_launch(
        database,
        queue,
        profiles,
        tmp_path,
        project_key=project_key,
        cell_id=cell_id,
        issue_id=issue_id,
        session_id=session_id,
        replacement_session_id=replacement_session_id,
        eligible=eligible,
        lease_others=lease_others,
        bind_incumbent_seat=False,
    )
    events: EventStore = ctx["events"]  # type: ignore[assignment]
    stamp = datetime.now(UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "UPDATE project_cells SET state = 'failed', updated_at = ? "
            "WHERE cell_id = ?",
            (stamp, cell_id),
        )
        if retire_incumbent_binding:
            connection.execute(
                "UPDATE worker_bindings SET state = 'retired', "
                "retired_at = ?, retired_reason = 'start_failed' "
                "WHERE cell_id = ? AND session_id = ? AND state = 'active'",
                (stamp, cell_id, str(session_id)),
            )
        if record_start_failed_event:
            events.append(
                connection,
                EventInput(
                    event_type="project_cell.start_failed",
                    aggregate_type="project_cell",
                    aggregate_id=cell_id,
                    payload={
                        "project_key": project_key,
                        "profile_alias": ctx["incumbent_profile"],
                        "issue_id": issue_id,
                        "session_id": str(session_id),
                        "reason": start_failed_reason,
                    },
                ),
            )
    return ctx


def _counts(database: Database) -> tuple[int, int, int, int]:
    return (
        int(database.scalar("SELECT count(*) FROM failed_launch_reseats") or 0),
        int(database.scalar("SELECT count(*) FROM profile_leases") or 0),
        int(database.scalar("SELECT count(*) FROM lead_assignments") or 0),
        int(database.scalar("SELECT count(*) FROM events") or 0),
    )


async def _assert_refused(
    reseat: FailedLaunchReseat,
    cell_id: str,
    incumbent_session_id: str,
    database: Database,
    reason_code: str,
    *,
    replacement_alias: str | None = None,
) -> ReseatRefused:
    before = _counts(database)
    with pytest.raises(ReseatRefused) as excinfo:
        await reseat.run(
            cell_id=cell_id,
            incumbent_session_id=incumbent_session_id,
            replacement_alias=replacement_alias,
        )
    assert excinfo.value.reason_code == reason_code
    assert _counts(database) == before
    return excinfo.value


# --- 1. happy path -------------------------------------------------------


@pytest.mark.asyncio
async def test_happy_path_stage_transfer_confirm(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    tmp_path: Path,
) -> None:
    ctx = await _prepare_failed_launch(database, queue, profiles, tmp_path)
    reseat: FailedLaunchReseat = ctx["reseat"]  # type: ignore[assignment]
    assignments: LeadAssignments = ctx["assignments"]  # type: ignore[assignment]
    assert ctx["incumbent_profile"] == "max-a"

    # The staged replacement seat is recognized (``managed_launches.
    # STAGED_REPLACEMENT_SQL``'s ``failed_launch_reseats`` clause) as
    # soon as it exists, so PHASE 1 and PHASE 2 complete inside this ONE
    # call -- it lands directly on PHASE 3's ``awaiting_ack`` check.
    transferred = await reseat.run(
        cell_id="cell-demo", incumbent_session_id=str(SESSION_ID)
    )
    assert transferred.kind == "awaiting_ack"
    assert transferred.successor_assignment_id is not None
    assert (
        database.scalar(
            "SELECT count(*) FROM events "
            "WHERE event_type = 'failed_launch_reseat.staged'"
        )
        == 1
    )
    assert (
        database.scalar(
            "SELECT state FROM failed_launch_reseats WHERE cell_id = 'cell-demo'"
        )
        == "transferred"
    )

    assert (
        database.scalar(
            "SELECT count(*) FROM profile_leases WHERE profile_alias = 'max-a'"
        )
        == 0
    )
    assert (
        database.scalar(
            "SELECT project_key FROM profile_leases WHERE profile_alias = 'max-d'"
        )
        == "demo"
    )
    assert (
        database.scalar(
            "SELECT project_key FROM profile_leases WHERE profile_alias = 'max-b'"
        )
        == "pr2"
    )
    assert (
        database.scalar(
            "SELECT project_key FROM profile_leases WHERE profile_alias = 'max-c'"
        )
        == "agent-orchestration"
    )
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(REPLACEMENT_SESSION)
    assert (
        database.scalar(
            "SELECT profile_alias FROM project_cells WHERE cell_id = 'cell-demo'"
        )
        == "max-d"
    )

    gen2 = database.execute(
        "SELECT generation, session_id, profile_alias FROM worker_bindings "
        "WHERE cell_id = 'cell-demo' AND state = 'active'"
    ).fetchone()
    assert gen2["generation"] == 2
    assert gen2["session_id"] == str(REPLACEMENT_SESSION)
    assert gen2["profile_alias"] == "max-d"

    incumbent_binding = ctx["incumbent"]
    incumbent_state = database.scalar(
        "SELECT state FROM cmux_surface_bindings WHERE binding_id = ?",
        (incumbent_binding.binding_id,),
    )
    assert incumbent_state == "residual"
    staged_state = database.scalar(
        "SELECT state FROM cmux_surface_bindings WHERE session_id = ?",
        (str(REPLACEMENT_SESSION),),
    )
    assert staged_state == "active"

    predecessor = assignments.get(ctx["assignment_id"])
    assert predecessor.state == "superseded"
    successor = assignments.get(transferred.successor_assignment_id)
    assert successor.state == "published"
    assert successor.issue_id == "ENG-9"
    assert successor.instruction_id == predecessor.instruction_id
    assert successor.work_claim_id == predecessor.work_claim_id
    assert successor.worktree_lease_id == predecessor.worktree_lease_id
    assert successor.session_id == str(REPLACEMENT_SESSION)
    assert successor.profile_alias == "max-d"
    assert successor.seat_generation == 2

    hold_row = database.execute(
        "SELECT released_at, successor_assignment_id FROM "
        "assignment_replay_holds WHERE assignment_id = ?",
        (ctx["assignment_id"],),
    ).fetchone()
    assert hold_row["released_at"] is not None
    assert hold_row["successor_assignment_id"] == successor.assignment_id

    acked = assignments.acknowledge(
        successor.assignment_id, session_id=str(REPLACEMENT_SESSION)
    )
    assert acked

    completed = await reseat.run(
        cell_id="cell-demo", incumbent_session_id=str(SESSION_ID)
    )
    assert completed.kind == "completed"
    reseat_runner: RecordingRunner = ctx["reseat_runner"]  # type: ignore[assignment]
    seater: FakeReseatSeater = ctx["seater"]  # type: ignore[assignment]
    assert reseat_runner.retired == [SESSION_ID]
    assert seater.close_calls == [incumbent_binding.binding_id]
    assert (
        database.scalar(
            "SELECT count(*) FROM events "
            "WHERE event_type = 'project_cell.incumbent_retired'"
        )
        == 1
    )
    assert (
        database.scalar(
            "SELECT state FROM failed_launch_reseats WHERE cell_id = 'cell-demo'"
        )
        == "completed"
    )

    again = await reseat.run(
        cell_id="cell-demo", incumbent_session_id=str(SESSION_ID)
    )
    assert again.kind == "already_completed"
    assert reseat_runner.retired == [SESSION_ID]
    assert seater.close_calls == [incumbent_binding.binding_id]


# --- 2. idempotency -------------------------------------------------------


@pytest.mark.asyncio
async def test_staging_twice_is_idempotent(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """Forces a stop at ``staged`` (the seat call fails once) so a
    resumed call re-proves identities, skips the insert, and re-calls
    the (idempotent) seat stage -- exactly the resumable-from-staged
    path the design calls for -- rather than cascading straight through
    to ``transferred`` as the happy path does."""

    ctx = await _prepare_failed_launch(database, queue, profiles, tmp_path)
    reseat: FailedLaunchReseat = ctx["reseat"]  # type: ignore[assignment]
    seater: FakeReseatSeater = ctx["seater"]  # type: ignore[assignment]
    seater.fail_stage_once = True

    first = await reseat.run(cell_id="cell-demo", incumbent_session_id=str(SESSION_ID))
    assert first.kind == "staged"
    second = await reseat.run(
        cell_id="cell-demo", incumbent_session_id=str(SESSION_ID)
    )
    assert second.kind == "awaiting_ack"
    assert first.reseat_id == second.reseat_id
    assert database.scalar("SELECT count(*) FROM failed_launch_reseats") == 1
    assert (
        database.scalar(
            "SELECT count(*) FROM events "
            "WHERE event_type = 'failed_launch_reseat.staged'"
        )
        == 1
    )
    assert (
        database.scalar(
            "SELECT count(*) FROM cmux_surface_bindings WHERE session_id = ?",
            (str(REPLACEMENT_SESSION),),
        )
        == 1
    )
    assert len(seater.stage_calls) == 2


@pytest.mark.asyncio
async def test_idempotent_confirm_after_close_retired_raises(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    tmp_path: Path,
) -> None:
    ctx = await _prepare_failed_launch(database, queue, profiles, tmp_path)
    reseat: FailedLaunchReseat = ctx["reseat"]  # type: ignore[assignment]
    assignments: LeadAssignments = ctx["assignments"]  # type: ignore[assignment]
    seater: FakeReseatSeater = ctx["seater"]  # type: ignore[assignment]
    reseat_runner: RecordingRunner = ctx["reseat_runner"]  # type: ignore[assignment]

    transferred = await reseat.run(
        cell_id="cell-demo", incumbent_session_id=str(SESSION_ID)
    )
    assert transferred.kind == "awaiting_ack"
    assignments.acknowledge(
        transferred.successor_assignment_id, session_id=str(REPLACEMENT_SESSION)
    )

    seater.raise_close_once = True
    with pytest.raises(RuntimeError, match="simulated close_retired failure"):
        await reseat.run(cell_id="cell-demo", incumbent_session_id=str(SESSION_ID))

    assert (
        database.scalar(
            "SELECT state FROM failed_launch_reseats WHERE cell_id = 'cell-demo'"
        )
        == "transferred"
    )

    completed = await reseat.run(
        cell_id="cell-demo", incumbent_session_id=str(SESSION_ID)
    )
    assert completed.kind == "completed"
    incumbent_binding = ctx["incumbent"]
    assert seater.close_calls == [
        incumbent_binding.binding_id,
        incumbent_binding.binding_id,
    ]
    assert reseat_runner.retired == [SESSION_ID, SESSION_ID]
    assert (
        database.scalar(
            "SELECT count(*) FROM events "
            "WHERE event_type = 'project_cell.incumbent_retired'"
        )
        == 1
    )


# --- 3. refusals before effects -------------------------------------------


@pytest.mark.asyncio
async def test_refuses_new_stage_while_system_wound_down(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """INFRA-330: a NEW reseat refuses zero-write while execution is
    held, and proceeds once the system is explicitly resumed."""

    ctx = await _prepare_failed_launch(database, queue, profiles, tmp_path)
    events: EventStore = ctx["events"]  # type: ignore[assignment]
    request_wind_down(
        database, events=events, actor="operator", reason="test off"
    )

    error = await _assert_refused(
        ctx["reseat"], "cell-demo", str(SESSION_ID), database, "SYSTEM_HELD"
    )
    assert "winding_down" in error.detail

    request_resume(database, events=events, actor="operator", reason="test on")
    # The dispatch fixture leaves its own pending Linear external effect
    # (the fake project-update adapter never settles it) -- unrelated to
    # this launch gate, so settle it directly for ``complete_resume`` to
    # reopen admission, mirroring the real adapter's own completion.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE external_effects SET state = 'completed' "
            "WHERE state = 'pending'"
        )
    complete_resume(database, events=events)

    transferred = await ctx["reseat"].run(  # type: ignore[union-attr]
        cell_id="cell-demo", incumbent_session_id=str(SESSION_ID)
    )
    assert transferred.kind == "awaiting_ack"
    assert transferred.successor_assignment_id is not None


@pytest.mark.asyncio
async def test_refuses_when_first_assignment_already_acknowledged(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    ctx = await _prepare_failed_launch(database, queue, profiles, tmp_path)
    assignments: LeadAssignments = ctx["assignments"]  # type: ignore[assignment]
    assignments.acknowledge(ctx["assignment_id"], session_id=str(SESSION_ID))
    await _assert_refused(
        ctx["reseat"], "cell-demo", str(SESSION_ID), database, "ASSIGNMENT_ACKNOWLEDGED"
    )


@pytest.mark.asyncio
async def test_refuses_with_a_started_child(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    ctx = await _prepare_failed_launch(database, queue, profiles, tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_children(session_id, child_id, state, started_at) "
            "VALUES (?, 'child-1', 'started', ?)",
            (str(SESSION_ID), datetime.now(UTC).isoformat()),
        )
    await _assert_refused(
        ctx["reseat"],
        "cell-demo",
        str(SESSION_ID),
        database,
        "CUSTODY_PRESENT:children",
    )


@pytest.mark.asyncio
async def test_refuses_with_a_reserved_subagent_packet(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    ctx = await _prepare_failed_launch(database, queue, profiles, tmp_path)
    stamp = datetime.now(UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO subagent_packets(packet_id, issue_id, project_key, "
            "cell_id, session_id, generation, model_tier, effort, "
            "allowed_files_json, worktree, depends_on_json, red_test, "
            "verification_json, invariants, resource_note, state, "
            "created_at, updated_at) VALUES ('packet-1', 'ENG-9', 'demo', "
            "'cell-demo', ?, 1, 'standard', 'medium', '[]', '/tmp/x', "
            "'[]', 'test', '[]', '', '', 'reserved', ?, ?)",
            (str(SESSION_ID), stamp, stamp),
        )
    await _assert_refused(
        ctx["reseat"],
        "cell-demo",
        str(SESSION_ID),
        database,
        "CUSTODY_PRESENT:children",
    )


@pytest.mark.asyncio
async def test_refuses_with_a_recorded_candidate(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    ctx = await _prepare_failed_launch(database, queue, profiles, tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO candidate_provenance(project_key, issue_id, "
            "candidate_sha, event_id, capture_state, captured_at) VALUES "
            "('demo', 'ENG-9', 'deadbeef', 'evt-1', 'captured', ?)",
            (datetime.now(UTC).isoformat(),),
        )
    await _assert_refused(
        ctx["reseat"],
        "cell-demo",
        str(SESSION_ID),
        database,
        "CUSTODY_PRESENT:candidate",
    )


@pytest.mark.asyncio
async def test_refuses_when_incumbent_is_not_capped(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    ctx = await _prepare_failed_launch(database, queue, profiles, tmp_path)
    fake_profiles: FakeReplacementSelector = ctx["fake_profiles"]  # type: ignore[assignment]
    fake_profiles._capped = frozenset()
    await _assert_refused(
        ctx["reseat"], "cell-demo", str(SESSION_ID), database, "INCUMBENT_NOT_CAPPED"
    )


@pytest.mark.asyncio
async def test_refuses_with_no_eligible_replacement(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    ctx = await _prepare_failed_launch(
        database, queue, profiles, tmp_path, eligible=()
    )
    error = await _assert_refused(
        ctx["reseat"], "cell-demo", str(SESSION_ID), database, "REPLACEMENT_INELIGIBLE"
    )
    assert "no configured candidates" in error.detail


@pytest.mark.asyncio
async def test_refuses_with_two_eligible_replacements(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    ctx = await _prepare_failed_launch(
        database,
        queue,
        profiles,
        tmp_path,
        eligible=("max-c", "max-d"),
        lease_others=False,
    )
    await _assert_refused(
        ctx["reseat"], "cell-demo", str(SESSION_ID), database, "REPLACEMENT_AMBIGUOUS"
    )


@pytest.mark.asyncio
async def test_refuses_with_explicit_wrong_replacement_alias(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    ctx = await _prepare_failed_launch(database, queue, profiles, tmp_path)
    await _assert_refused(
        ctx["reseat"],
        "cell-demo",
        str(SESSION_ID),
        database,
        "REPLACEMENT_MISMATCH",
        replacement_alias="max-b",
    )


@pytest.mark.asyncio
async def test_refuses_when_replacement_already_leased_elsewhere(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    ctx = await _prepare_failed_launch(database, queue, profiles, tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO profile_leases(profile_alias, project_key, state, "
            "acquired_at, lane_role) VALUES ('max-d', 'other-project', "
            "'active', ?, 'development')",
            (datetime.now(UTC).isoformat(),),
        )
    await _assert_refused(
        ctx["reseat"], "cell-demo", str(SESSION_ID), database, "REPLACEMENT_INELIGIBLE"
    )


@pytest.mark.asyncio
async def test_refuses_wrong_incumbent_session(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    ctx = await _prepare_failed_launch(database, queue, profiles, tmp_path)
    other = str(uuid.uuid4())
    await _assert_refused(
        ctx["reseat"], "cell-demo", other, database, "SESSION_MISMATCH"
    )


@pytest.mark.asyncio
async def test_refuses_when_rotation_queue_busy(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """Sol f43f4cad follow-up: ``ROTATION_BUSY`` fires only for a
    rotation that actually OWNS the live claim/recovery slot
    (``lead_rotation.live_rotation_owner_in``), proven the same way
    ``LeadRotation._claim_attempt`` proves it before refusing a foreign
    live claim -- an open, unclosed ``lead_rotation.attempt`` event
    within the liveness bound."""

    ctx = await _prepare_failed_launch(database, queue, profiles, tmp_path)
    events: EventStore = ctx["events"]  # type: ignore[assignment]
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO rotation_queue(cell_id, handoff_id, waiting_since) "
            "VALUES ('some-other-cell', 'handoff-other', ?)",
            (datetime.now(UTC).isoformat(),),
        )
        events.append(
            connection,
            EventInput(
                event_type="lead_rotation.attempt",
                aggregate_type="handoff",
                aggregate_id="handoff-other",
                payload={"cell_id": "some-other-cell", "claim_token": "tok-1"},
            ),
        )
    await _assert_refused(
        ctx["reseat"], "cell-demo", str(SESSION_ID), database, "ROTATION_BUSY"
    )


@pytest.mark.asyncio
async def test_rotation_queue_row_without_live_claim_proceeds(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """A cell merely PARKED in ``rotation_queue`` -- including a
    durable retry at ``waiting_for_capacity``/``waiting_for_reseat``,
    whose ``waiting_since`` is re-stamped forever but proves nothing --
    never appended an ownership event, so it never refuses the reseat.
    The rotation side's own admission path already defers any FRESH
    claim while this reseat is live, so no overlap is possible either
    way."""

    ctx = await _prepare_failed_launch(database, queue, profiles, tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO rotation_queue(cell_id, handoff_id, waiting_since) "
            "VALUES ('some-other-cell', 'handoff-other', ?)",
            (datetime.now(UTC).isoformat(),),
        )

    reseat: FailedLaunchReseat = ctx["reseat"]  # type: ignore[assignment]
    outcome = await reseat.run(
        cell_id="cell-demo", incumbent_session_id=str(SESSION_ID)
    )
    assert outcome.kind == "awaiting_ack"


@pytest.mark.asyncio
async def test_refuses_hold_naming_a_different_session(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    ctx = await _prepare_failed_launch(database, queue, profiles, tmp_path)
    other = str(uuid.uuid4())
    with database.transaction() as connection:
        connection.execute(
            "UPDATE assignment_replay_holds SET session_id = ? "
            "WHERE assignment_id = ?",
            (other, ctx["assignment_id"]),
        )
    await _assert_refused(
        ctx["reseat"], "cell-demo", str(SESSION_ID), database, "IDENTITY_DRIFT:hold"
    )


# --- 4. seat not proven ---------------------------------------------------


@pytest.mark.asyncio
async def test_seat_not_proven_leaves_state_staged(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """A ``bindings`` double that never recognizes the staged seat
    proves PHASE 2's ``SEAT_NOT_PROVEN`` branch directly: the seat call
    itself succeeds (a residual binding is created), but ``lead_seat_for``
    reports nothing, so the reseat stays ``staged`` and no transfer is
    attempted."""

    ctx = await _prepare_failed_launch(database, queue, profiles, tmp_path)
    never_proven_bindings = _NeverProvenBindings(
        database=database, events=ctx["events"]
    )
    seater: FakeReseatSeater = FakeReseatSeater(ctx["bindings"])  # type: ignore[assignment]
    reseat = FailedLaunchReseat(
        database,
        events=ctx["events"],  # type: ignore[arg-type]
        cells=ctx["service"],  # type: ignore[arg-type]
        profiles=ctx["fake_profiles"],  # type: ignore[arg-type]
        assignments=ctx["assignments"],  # type: ignore[arg-type]
        seater=seater,
        bindings=never_proven_bindings,
        runner=ctx["reseat_runner"],  # type: ignore[arg-type]
        replacement_session_ids=lambda: REPLACEMENT_SESSION,
    )

    outcome = await reseat.run(
        cell_id="cell-demo", incumbent_session_id=str(SESSION_ID)
    )
    assert outcome.kind == "staged"
    assert "SEAT_NOT_PROVEN" in outcome.detail
    assert seater.stage_calls
    assert (
        database.scalar(
            "SELECT state FROM failed_launch_reseats WHERE cell_id = 'cell-demo'"
        )
        == "staged"
    )
    assert (
        database.scalar(
            "SELECT state FROM project_cells WHERE cell_id = 'cell-demo'"
        )
        == "active"
    )
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(SESSION_ID)


# --- 5. no cross-project leakage ------------------------------------------


@pytest.mark.asyncio
async def test_no_cross_project_leakage_on_shared_replacement_alias(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    first = await _prepare_failed_launch(
        database,
        queue,
        profiles,
        tmp_path,
        project_key="demo",
        cell_id="cell-demo",
        issue_id="ENG-9",
        session_id=SESSION_ID,
        replacement_session_id=REPLACEMENT_SESSION,
        eligible=("max-d",),
        lease_others=False,
    )
    second = await _prepare_failed_launch(
        database,
        queue,
        profiles,
        tmp_path,
        project_key="demo2",
        cell_id="cell-demo2",
        issue_id="ENG-1",
        session_id=SESSION_ID_2,
        replacement_session_id=REPLACEMENT_SESSION_2,
        eligible=("max-d",),
        lease_others=False,
    )

    first_reseat: FailedLaunchReseat = first["reseat"]  # type: ignore[assignment]
    second_reseat: FailedLaunchReseat = second["reseat"]  # type: ignore[assignment]

    first_outcome = await first_reseat.run(
        cell_id="cell-demo", incumbent_session_id=str(SESSION_ID)
    )
    assert first_outcome.kind == "awaiting_ack"
    assert (
        database.scalar(
            "SELECT replacement_profile_alias FROM failed_launch_reseats "
            "WHERE cell_id = 'cell-demo'"
        )
        == "max-d"
    )

    before = _counts(database)
    with pytest.raises(ReseatRefused) as excinfo:
        await second_reseat.run(
            cell_id="cell-demo2", incumbent_session_id=str(SESSION_ID_2)
        )
    assert excinfo.value.reason_code == "REPLACEMENT_INELIGIBLE"
    assert _counts(database) == before

    # The first project's identities are exactly as they were.
    assert (
        database.scalar(
            "SELECT state FROM failed_launch_reseats WHERE cell_id = 'cell-demo'"
        )
        == "transferred"
    )
    assert (
        database.scalar(
            "SELECT replacement_profile_alias FROM failed_launch_reseats "
            "WHERE cell_id = 'cell-demo'"
        )
        == "max-d"
    )
    assert (
        database.scalar(
            "SELECT count(*) FROM failed_launch_reseats WHERE cell_id = 'cell-demo2'"
        )
        == 0
    )


# --- 6. Sol correction f43f4cad: re-proof at retry/transfer (P4) ----------


async def _staged_after_seat_failure(ctx: dict[str, object]) -> None:
    """Force ``run()`` to stop at ``staged`` after the row is durably
    inserted -- the seat-stage call itself fails once -- so a test can
    mutate durable state and prove the NEXT call's reprove (before it
    ever retries ``seater.stage``) catches the drift."""

    reseat: FailedLaunchReseat = ctx["reseat"]  # type: ignore[assignment]
    seater: FakeReseatSeater = ctx["seater"]  # type: ignore[assignment]
    seater.fail_stage_once = True
    staged = await reseat.run(
        cell_id=ctx["cell_id"], incumbent_session_id=str(ctx["session_id"])  # type: ignore[arg-type]
    )
    assert staged.kind == "staged"


@pytest.mark.asyncio
async def test_staged_retry_rejects_new_custody(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """Sol correction f43f4cad (P4), verbatim: a started child appearing
    AFTER staging must refuse the RETRY's reprove before ever
    re-attempting the seat stage or transferring ownership -- not only
    at fresh staging time."""

    ctx = await _prepare_failed_launch(database, queue, profiles, tmp_path)
    await _staged_after_seat_failure(ctx)

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_children(session_id, child_id, state, started_at) "
            "VALUES (?, 'child-1', 'started', ?)",
            (str(SESSION_ID), datetime.now(UTC).isoformat()),
        )

    before = _counts(database)
    await _assert_refused(
        ctx["reseat"],
        "cell-demo",
        str(SESSION_ID),
        database,
        "CUSTODY_PRESENT:children",
    )
    assert _counts(database) == before
    assert (
        database.scalar(
            "SELECT state FROM failed_launch_reseats WHERE cell_id = 'cell-demo'"
        )
        == "staged"
    )


@pytest.mark.asyncio
async def test_staged_retry_rejects_generation_drift(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """P4: a worker-binding generation bump after staging (a rebind
    underneath the reseat) is a live identity drift, re-proven on the
    retry before the seat is ever re-asked for."""

    ctx = await _prepare_failed_launch(database, queue, profiles, tmp_path)
    await _staged_after_seat_failure(ctx)

    with database.transaction() as connection:
        connection.execute(
            "UPDATE worker_bindings SET generation = generation + 1 "
            "WHERE cell_id = 'cell-demo' AND state = 'active'"
        )

    await _assert_refused(
        ctx["reseat"],
        "cell-demo",
        str(SESSION_ID),
        database,
        "IDENTITY_DRIFT:binding",
    )


@pytest.mark.asyncio
async def test_staged_retry_refuses_when_replacement_becomes_ineligible(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """P4: replacement capacity becoming capped (or otherwise
    ineligible) before a retry refuses -- no new launch/transfer."""

    ctx = await _prepare_failed_launch(database, queue, profiles, tmp_path)
    await _staged_after_seat_failure(ctx)

    fake_profiles: FakeReplacementSelector = ctx["fake_profiles"]  # type: ignore[assignment]
    fake_profiles._eligible = ()

    await _assert_refused(
        ctx["reseat"],
        "cell-demo",
        str(SESSION_ID),
        database,
        "REPLACEMENT_INELIGIBLE",
    )


@pytest.mark.asyncio
async def test_staged_retry_refuses_when_replacement_leased_elsewhere(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """P2: on retries the replacement alias is re-checked -- an
    ordinary lease committing first, after staging, refuses the retry
    exactly as it would have refused fresh staging."""

    ctx = await _prepare_failed_launch(database, queue, profiles, tmp_path)
    await _staged_after_seat_failure(ctx)

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO profile_leases(profile_alias, project_key, state, "
            "acquired_at, lane_role) VALUES ('max-d', 'other-project', "
            "'active', ?, 'development')",
            (datetime.now(UTC).isoformat(),),
        )

    await _assert_refused(
        ctx["reseat"],
        "cell-demo",
        str(SESSION_ID),
        database,
        "REPLACEMENT_INELIGIBLE",
    )


@pytest.mark.asyncio
async def test_staged_retry_converges_after_transient_seat_and_identity_hold(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """P4's fourth required case: an UNCHANGED staged retry (nothing
    drifted) still converges idempotently through the reprove -- the
    new predicate never refuses a clean resume."""

    ctx = await _prepare_failed_launch(database, queue, profiles, tmp_path)
    await _staged_after_seat_failure(ctx)

    reseat: FailedLaunchReseat = ctx["reseat"]  # type: ignore[assignment]
    converged = await reseat.run(
        cell_id="cell-demo", incumbent_session_id=str(SESSION_ID)
    )
    assert converged.kind == "awaiting_ack"
    assert (
        database.scalar(
            "SELECT state FROM failed_launch_reseats WHERE cell_id = 'cell-demo'"
        )
        == "transferred"
    )


# --- 7. Sol correction f43f4cad: rotation exclusion, both sides (P3) ------


@pytest.mark.asyncio
async def test_staged_retry_refuses_live_rotation_claim_then_converges_once_closed(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """P3: a rotation that starts OWNING the live claim/recovery slot
    AFTER staging refuses the retry with zero effects; once that
    ownership closes (``lead_rotation.completed``), the SAME staged
    reseat converges."""

    ctx = await _prepare_failed_launch(database, queue, profiles, tmp_path)
    await _staged_after_seat_failure(ctx)
    events: EventStore = ctx["events"]  # type: ignore[assignment]

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO rotation_queue(cell_id, handoff_id, waiting_since) "
            "VALUES ('some-other-cell', 'handoff-other', ?)",
            (datetime.now(UTC).isoformat(),),
        )
        events.append(
            connection,
            EventInput(
                event_type="lead_rotation.attempt",
                aggregate_type="handoff",
                aggregate_id="handoff-other",
                payload={"cell_id": "some-other-cell", "claim_token": "tok-2"},
            ),
        )

    before = _counts(database)
    await _assert_refused(
        ctx["reseat"], "cell-demo", str(SESSION_ID), database, "ROTATION_BUSY"
    )
    assert _counts(database) == before

    # The owner's rotation completes -- closing its ownership event --
    # and the same staged reseat converges without the queue row even
    # needing to be removed.
    with database.transaction() as connection:
        events.append(
            connection,
            EventInput(
                event_type="lead_rotation.completed",
                aggregate_type="handoff",
                aggregate_id="handoff-other",
                payload={"cell_id": "some-other-cell"},
            ),
        )

    reseat: FailedLaunchReseat = ctx["reseat"]  # type: ignore[assignment]
    converged = await reseat.run(
        cell_id="cell-demo", incumbent_session_id=str(SESSION_ID)
    )
    assert converged.kind == "awaiting_ack"
    assert (
        database.scalar(
            "SELECT state FROM failed_launch_reseats WHERE cell_id = 'cell-demo'"
        )
        == "transferred"
    )


@pytest.mark.asyncio
async def test_transfer_refuses_when_rotation_owns_the_claim(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """P3/P4: the transfer transaction's own re-proof catches a
    rotation that started owning the live claim/recovery slot AFTER
    the seat was proven but before the transfer -- zero writes, the
    row stays ``staged``."""

    ctx = await _prepare_failed_launch(database, queue, profiles, tmp_path)
    row = await _staged_and_proven(ctx)
    events: EventStore = ctx["events"]  # type: ignore[assignment]

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO rotation_queue(cell_id, handoff_id, waiting_since) "
            "VALUES ('some-other-cell', 'handoff-other', ?)",
            (datetime.now(UTC).isoformat(),),
        )
        events.append(
            connection,
            EventInput(
                event_type="lead_rotation.attempt",
                aggregate_type="handoff",
                aggregate_id="handoff-other",
                payload={"cell_id": "some-other-cell", "claim_token": "tok-3"},
            ),
        )

    reseat: FailedLaunchReseat = ctx["reseat"]  # type: ignore[assignment]
    before = _counts(database)
    with pytest.raises(ReseatRefused) as excinfo:
        reseat._transfer(row)
    assert excinfo.value.reason_code == "ROTATION_BUSY"
    assert _counts(database) == before
    assert (
        database.scalar(
            "SELECT state FROM failed_launch_reseats WHERE cell_id = 'cell-demo'"
        )
        == "staged"
    )


# --- 8. Sol correction f43f4cad: unconfirmed close is retryable (P5) -----


@pytest.mark.asyncio
async def test_unconfirmed_close_is_retryable(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """Sol correction f43f4cad (P5), verbatim: the real
    ``CmuxLeadSeater.close_retired`` catches ``CmuxError`` and returns
    ``False`` -- it never raises. An unconfirmed close must retain
    ``transferred`` and report a retryable outcome, never silently
    complete."""

    ctx = await _prepare_failed_launch(database, queue, profiles, tmp_path)
    reseat: FailedLaunchReseat = ctx["reseat"]  # type: ignore[assignment]
    assignments: LeadAssignments = ctx["assignments"]  # type: ignore[assignment]
    seater: FakeReseatSeater = ctx["seater"]  # type: ignore[assignment]
    reseat_runner: RecordingRunner = ctx["reseat_runner"]  # type: ignore[assignment]

    transferred = await reseat.run(
        cell_id="cell-demo", incumbent_session_id=str(SESSION_ID)
    )
    assert transferred.kind == "awaiting_ack"
    assignments.acknowledge(
        transferred.successor_assignment_id, session_id=str(REPLACEMENT_SESSION)
    )

    seater.fail_close_once = True
    pending = await reseat.run(
        cell_id="cell-demo", incumbent_session_id=str(SESSION_ID)
    )
    assert pending.kind == "retirement_pending"
    assert (
        database.scalar(
            "SELECT state FROM failed_launch_reseats WHERE cell_id = 'cell-demo'"
        )
        == "transferred"
    )
    assert (
        database.scalar(
            "SELECT count(*) FROM events "
            "WHERE event_type = 'project_cell.incumbent_retired'"
        )
        == 0
    )
    assert reseat_runner.retired == [SESSION_ID]

    completed = await reseat.run(
        cell_id="cell-demo", incumbent_session_id=str(SESSION_ID)
    )
    assert completed.kind == "completed"
    incumbent_binding = ctx["incumbent"]
    assert seater.close_calls == [
        incumbent_binding.binding_id,
        incumbent_binding.binding_id,
    ]
    assert (
        database.scalar(
            "SELECT count(*) FROM events "
            "WHERE event_type = 'project_cell.incumbent_retired'"
        )
        == 1
    )


@pytest.mark.asyncio
async def test_already_closed_incumbent_confirms_without_reclose(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """P5: authoritative proof the incumbent's lead cmux binding is
    already closed short-circuits ``close_retired`` entirely and still
    completes exactly once."""

    ctx = await _prepare_failed_launch(database, queue, profiles, tmp_path)
    reseat: FailedLaunchReseat = ctx["reseat"]  # type: ignore[assignment]
    assignments: LeadAssignments = ctx["assignments"]  # type: ignore[assignment]
    seater: FakeReseatSeater = ctx["seater"]  # type: ignore[assignment]
    bindings: CmuxSurfaceBindings = ctx["bindings"]  # type: ignore[assignment]
    incumbent_binding = ctx["incumbent"]

    transferred = await reseat.run(
        cell_id="cell-demo", incumbent_session_id=str(SESSION_ID)
    )
    assert transferred.kind == "awaiting_ack"
    assignments.acknowledge(
        transferred.successor_assignment_id, session_id=str(REPLACEMENT_SESSION)
    )

    bindings.mark_closed(incumbent_binding.binding_id, reason="test_already_closed")

    completed = await reseat.run(
        cell_id="cell-demo", incumbent_session_id=str(SESSION_ID)
    )
    assert completed.kind == "completed"
    assert seater.close_calls == []
    assert (
        database.scalar(
            "SELECT count(*) FROM events "
            "WHERE event_type = 'project_cell.incumbent_retired'"
        )
        == 1
    )


@pytest.mark.asyncio
async def test_concurrent_confirm_cas_does_not_duplicate_event(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """P5: the completion CAS is the single writer of
    ``project_cell.incumbent_retired`` -- a second confirm racing
    against (or replaying after) a completed CAS reports
    ``already_completed`` and journals nothing more."""

    ctx = await _prepare_failed_launch(database, queue, profiles, tmp_path)
    reseat: FailedLaunchReseat = ctx["reseat"]  # type: ignore[assignment]
    assignments: LeadAssignments = ctx["assignments"]  # type: ignore[assignment]

    transferred = await reseat.run(
        cell_id="cell-demo", incumbent_session_id=str(SESSION_ID)
    )
    assert transferred.kind == "awaiting_ack"
    assignments.acknowledge(
        transferred.successor_assignment_id, session_id=str(REPLACEMENT_SESSION)
    )

    stale_row = database.execute(
        "SELECT * FROM failed_launch_reseats WHERE cell_id = 'cell-demo'"
    ).fetchone()
    assert stale_row["state"] == "transferred"

    first = await reseat._confirm(stale_row)
    assert first.kind == "completed"

    second = await reseat._confirm(stale_row)
    assert second.kind == "already_completed"
    assert (
        database.scalar(
            "SELECT count(*) FROM events "
            "WHERE event_type = 'project_cell.incumbent_retired'"
        )
        == 1
    )


# --- 9. Sol correction f43f4cad: transfer re-proof + cells.py's own ------
# --- RotationBlocked/package contract (P1) --------------------------------


class _FakeTransferCells:
    """A minimal ``transfer_failed_launch_in`` double for P1: either
    raises ``RotationBlocked`` (the cells owner's contract: the
    development lane is package-managed and no frozen replacement
    package exists or could be bound) or returns a ``None`` package
    hash under a package-managed lane -- both must refuse the WHOLE
    transfer with zero writes, never silently downgrade to an
    unmanaged transfer."""

    def __init__(
        self,
        *,
        packages_managed: bool,
        raise_blocked: bool = False,
        package_hash: str | None = None,
    ) -> None:
        self.packages_managed = packages_managed
        self._raise_blocked = raise_blocked
        self._package_hash = package_hash
        self.calls = 0

    def transfer_failed_launch_in(
        self,
        connection: object,
        current: object,
        *,
        replacement_session: UUID,
        replacement_profile: str,
        staged_binding_id: str,
        reason: str,
    ) -> tuple[object, str | None]:
        self.calls += 1
        if self._raise_blocked:
            raise RotationBlocked(
                "no frozen replacement package could be bound"
            )
        return SimpleNamespace(generation=2), self._package_hash


async def _staged_and_proven(ctx: dict[str, object]) -> sqlite3.Row:
    """Drive a real ``FailedLaunchReseat`` through PHASE 1 only --
    staged, seated, and proven -- stopping just short of PHASE 2's
    ``_transfer`` so a test can swap in a different ``cells`` double
    and call ``_transfer`` directly."""

    reseat: FailedLaunchReseat = ctx["reseat"]  # type: ignore[assignment]
    row = reseat._stage_fresh(
        str(ctx["cell_id"]), str(ctx["session_id"]), None
    )
    binding = await reseat._call_seat_stage(row)
    assert binding is not None
    reseat._persist_staged_binding_id(row, binding.binding_id)
    row = reseat._read_row(str(ctx["cell_id"]))
    assert row is not None
    return row


@pytest.mark.asyncio
async def test_transfer_refuses_successor_incomplete_when_package_hash_missing(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """P1: a package-managed cell whose transfer returns no frozen
    package hash refuses ``SUCCESSOR_INCOMPLETE`` with zero writes."""

    ctx = await _prepare_failed_launch(database, queue, profiles, tmp_path)
    row = await _staged_and_proven(ctx)
    fake_cells = _FakeTransferCells(packages_managed=True, package_hash=None)
    reseat = FailedLaunchReseat(
        database,
        events=ctx["events"],  # type: ignore[arg-type]
        cells=fake_cells,  # type: ignore[arg-type]
        profiles=ctx["fake_profiles"],  # type: ignore[arg-type]
        assignments=ctx["assignments"],  # type: ignore[arg-type]
        seater=ctx["seater"],  # type: ignore[arg-type]
        bindings=ctx["bindings"],  # type: ignore[arg-type]
        runner=ctx["reseat_runner"],  # type: ignore[arg-type]
        replacement_session_ids=lambda: REPLACEMENT_SESSION,
    )

    before = _counts(database)
    with pytest.raises(ReseatRefused) as excinfo:
        reseat._transfer(row)
    assert excinfo.value.reason_code == "SUCCESSOR_INCOMPLETE"
    assert _counts(database) == before
    assert fake_cells.calls == 1
    assert (
        database.scalar(
            "SELECT state FROM failed_launch_reseats WHERE cell_id = 'cell-demo'"
        )
        == "staged"
    )
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(SESSION_ID)


@pytest.mark.asyncio
async def test_transfer_refuses_when_cells_raises_rotation_blocked(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """P1: ``cells.transfer_failed_launch_in`` raising ``RotationBlocked``
    refuses ``TRANSFER_REFUSED`` and rolls the whole transaction back --
    the incumbent's ownership, leases, and assignments stay untouched."""

    ctx = await _prepare_failed_launch(database, queue, profiles, tmp_path)
    row = await _staged_and_proven(ctx)
    fake_cells = _FakeTransferCells(packages_managed=True, raise_blocked=True)
    reseat = FailedLaunchReseat(
        database,
        events=ctx["events"],  # type: ignore[arg-type]
        cells=fake_cells,  # type: ignore[arg-type]
        profiles=ctx["fake_profiles"],  # type: ignore[arg-type]
        assignments=ctx["assignments"],  # type: ignore[arg-type]
        seater=ctx["seater"],  # type: ignore[arg-type]
        bindings=ctx["bindings"],  # type: ignore[arg-type]
        runner=ctx["reseat_runner"],  # type: ignore[arg-type]
        replacement_session_ids=lambda: REPLACEMENT_SESSION,
    )

    before = _counts(database)
    with pytest.raises(ReseatRefused) as excinfo:
        reseat._transfer(row)
    assert excinfo.value.reason_code == "TRANSFER_REFUSED"
    assert _counts(database) == before
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(SESSION_ID)


# --- INFRA-328: failed-incumbent reseat ---------------------------------


@pytest.mark.asyncio
async def test_failed_incumbent_reseats_stage_transfer_confirm(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """INFRA-328 live (INFRA-323) shape: a cell durably ``failed``
    (durable ``project_cell.start_failed`` reason ``subscription_limit``)
    before it ever confirmed, its unacknowledged first assignment still
    ``published`` under an unreleased hold, its work claim and
    worktree lease still live and attached to that cell, and its
    incumbent worker binding still ``active`` -- reseats exactly once:
    staged -> transferred -> ``awaiting_ack`` -> (after the
    replacement's ``acknowledge``) -> completed. Identity/provenance is
    preserved end to end, the fake runner's ``retire_session`` is NEVER
    called for the failed incumbent (there is no incumbent process to
    retire), and every phase is idempotent on a rerun."""

    ctx = await _prepare_failed_incumbent(database, queue, profiles, tmp_path)
    reseat: FailedLaunchReseat = ctx["reseat"]  # type: ignore[assignment]
    assignments: LeadAssignments = ctx["assignments"]  # type: ignore[assignment]
    reseat_runner: RecordingRunner = ctx["reseat_runner"]  # type: ignore[assignment]
    assert ctx["incumbent_profile"] == "max-a"

    predecessor = assignments.get(ctx["assignment_id"])
    predecessor_claim_id = predecessor.work_claim_id
    predecessor_lease_id = predecessor.worktree_lease_id
    assert predecessor_claim_id is not None
    assert predecessor_lease_id is not None

    transferred = await reseat.run(
        cell_id="cell-demo", incumbent_session_id=str(SESSION_ID)
    )
    assert transferred.kind == "awaiting_ack"
    assert transferred.successor_assignment_id is not None
    assert "incumbent_failed=true" in transferred.detail
    assert (
        database.scalar(
            "SELECT state FROM failed_launch_reseats WHERE cell_id = 'cell-demo'"
        )
        == "transferred"
    )

    # Rerun while 'transferred' and still unacknowledged is idempotent:
    # zero further writes to the identity rows, same outcome kind.
    before_rerun = _counts(database)
    again = await reseat.run(
        cell_id="cell-demo", incumbent_session_id=str(SESSION_ID)
    )
    assert again.kind == "awaiting_ack"
    assert _counts(database) == before_rerun
    assert reseat_runner.retired == []

    successor = assignments.get(transferred.successor_assignment_id)
    assert successor.work_claim_id == predecessor_claim_id
    assert successor.worktree_lease_id == predecessor_lease_id
    assert successor.session_id == str(REPLACEMENT_SESSION)
    assert successor.profile_alias == "max-d"
    assert successor.issue_id == ctx["issue_id"]
    assert successor.instruction_id == predecessor.instruction_id
    assert assignments.get(ctx["assignment_id"]).state == "superseded"

    hold_row = database.execute(
        "SELECT released_at, successor_assignment_id FROM "
        "assignment_replay_holds WHERE assignment_id = ?",
        (ctx["assignment_id"],),
    ).fetchone()
    assert hold_row["released_at"] is not None
    assert hold_row["successor_assignment_id"] == successor.assignment_id

    cell_row = database.execute(
        "SELECT state, profile_alias, session_id FROM project_cells "
        "WHERE cell_id = 'cell-demo'"
    ).fetchone()
    assert cell_row["state"] == "active"
    assert cell_row["profile_alias"] == "max-d"
    assert cell_row["session_id"] == str(REPLACEMENT_SESSION)

    assert (
        database.scalar(
            "SELECT count(*) FROM profile_leases WHERE profile_alias = 'max-a'"
        )
        == 0
    )
    assert (
        database.scalar(
            "SELECT project_key FROM profile_leases WHERE profile_alias = 'max-d'"
        )
        == "demo"
    )

    acked = assignments.acknowledge(
        successor.assignment_id, session_id=str(REPLACEMENT_SESSION)
    )
    assert acked

    completed = await reseat.run(
        cell_id="cell-demo", incumbent_session_id=str(SESSION_ID)
    )
    assert completed.kind == "completed"
    assert "incumbent_failed=true" in completed.detail
    # The failed incumbent never acquired process custody: there is no
    # runner-managed process to retire, so ``retire_session`` must
    # never be called for it.
    assert reseat_runner.retired == []
    assert (
        database.scalar(
            "SELECT count(*) FROM events "
            "WHERE event_type = 'project_cell.incumbent_retired'"
        )
        == 1
    )

    again_completed = await reseat.run(
        cell_id="cell-demo", incumbent_session_id=str(SESSION_ID)
    )
    assert again_completed.kind == "already_completed"
    assert reseat_runner.retired == []


@pytest.mark.asyncio
async def test_failed_incumbent_with_retired_binding_reseats(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """Same live shape, but the incumbent's worker binding is already
    ``retired`` -- as the reconciler the issue describes will leave it.
    The reseat still stages and transfers, and
    ``ProjectCellService._transfer_ownership_in``'s ``ClaimRefused`` ->
    ``bind_in`` fallback binds the replacement at the NEXT generation
    (2), never generation 1 again."""

    ctx = await _prepare_failed_incumbent(
        database, queue, profiles, tmp_path, retire_incumbent_binding=True
    )
    reseat: FailedLaunchReseat = ctx["reseat"]  # type: ignore[assignment]

    transferred = await reseat.run(
        cell_id="cell-demo", incumbent_session_id=str(SESSION_ID)
    )
    assert transferred.kind == "awaiting_ack"

    gen2 = database.execute(
        "SELECT generation, session_id, profile_alias, state FROM "
        "worker_bindings WHERE cell_id = 'cell-demo' AND state = 'active'"
    ).fetchone()
    assert gen2["generation"] == 2
    assert gen2["session_id"] == str(REPLACEMENT_SESSION)
    assert gen2["profile_alias"] == "max-d"

    retired_gen1 = database.execute(
        "SELECT state FROM worker_bindings WHERE cell_id = 'cell-demo' "
        "AND session_id = ?",
        (str(SESSION_ID),),
    ).fetchone()
    assert retired_gen1["state"] == "retired"


@pytest.mark.asyncio
async def test_failed_incumbent_refuses_when_assignment_already_acknowledged(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    ctx = await _prepare_failed_incumbent(database, queue, profiles, tmp_path)
    assignments: LeadAssignments = ctx["assignments"]  # type: ignore[assignment]
    assignments.acknowledge(ctx["assignment_id"], session_id=str(SESSION_ID))
    await _assert_refused(
        ctx["reseat"], "cell-demo", str(SESSION_ID), database, "ASSIGNMENT_ACKNOWLEDGED"
    )


@pytest.mark.asyncio
async def test_failed_incumbent_refuses_with_a_started_child(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    ctx = await _prepare_failed_incumbent(database, queue, profiles, tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_children(session_id, child_id, state, started_at) "
            "VALUES (?, 'child-1', 'started', ?)",
            (str(SESSION_ID), datetime.now(UTC).isoformat()),
        )
    await _assert_refused(
        ctx["reseat"],
        "cell-demo",
        str(SESSION_ID),
        database,
        "CUSTODY_PRESENT:children",
    )


@pytest.mark.asyncio
async def test_failed_incumbent_refuses_with_active_managed_launch_channel(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """Process custody: a ``managed_launches`` row for the incumbent's
    own (cell, session) whose session still carries an ACTIVE
    ``channel_registrations`` row is positive evidence a process is (or
    still claims to be) alive for it -- refuses even though every
    other predicate (no custody, capped, unique replacement) holds."""

    ctx = await _prepare_failed_incumbent(database, queue, profiles, tmp_path)
    stamp = datetime.now(UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO managed_launches(launch_id, cell_id, session_id, "
            "generation, seat_pid, settings_sha256, hooks_disabled_env, "
            "cmux_hook_bin_env, launched_at) VALUES ('launch-1', "
            "'cell-demo', ?, 1, NULL, NULL, '1', NULL, ?)",
            (str(SESSION_ID), stamp),
        )
        connection.execute(
            "INSERT INTO channel_registrations(registration_id, "
            "project_key, cell_id, session_id, profile_alias, "
            "generation, state, connected_at) VALUES ('reg-1', 'demo', "
            "'cell-demo', ?, 'max-a', 1, 'active', ?)",
            (str(SESSION_ID), stamp),
        )
    await _assert_refused(
        ctx["reseat"],
        "cell-demo",
        str(SESSION_ID),
        database,
        "CUSTODY_PRESENT:process",
    )


@pytest.mark.asyncio
async def test_failed_incumbent_refuses_with_active_lead_cmux_seat(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """Process custody: an ACTIVE lead cmux seat bound to the
    incumbent's own session means its visible workspace is still up --
    refuses even though the cell's own row is durably ``failed``."""

    ctx = await _prepare_failed_incumbent(database, queue, profiles, tmp_path)
    bindings: CmuxSurfaceBindings = ctx["bindings"]  # type: ignore[assignment]
    bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(SESSION_ID),
        profile_alias=ctx["incumbent_profile"],  # type: ignore[arg-type]
        ref=LEAD,
    )
    await _assert_refused(
        ctx["reseat"],
        "cell-demo",
        str(SESSION_ID),
        database,
        "CUSTODY_PRESENT:process",
    )


@pytest.mark.asyncio
async def test_failed_incumbent_refuses_claim_mismatch(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    ctx = await _prepare_failed_incumbent(database, queue, profiles, tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE work_claims SET state = 'closed', closed_at = ?, "
            "closed_reason = 'reassigned' WHERE issue_id = ? AND cell_id = ?",
            (datetime.now(UTC).isoformat(), ctx["issue_id"], "cell-demo"),
        )
    await _assert_refused(
        ctx["reseat"],
        "cell-demo",
        str(SESSION_ID),
        database,
        "IDENTITY_DRIFT:claim",
    )


@pytest.mark.asyncio
async def test_failed_incumbent_refuses_lease_mismatch(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    ctx = await _prepare_failed_incumbent(database, queue, profiles, tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET state = 'reclaimed' "
            "WHERE lease_id = ?",
            (ctx["worktree_lease_id"],),
        )
    await _assert_refused(
        ctx["reseat"],
        "cell-demo",
        str(SESSION_ID),
        database,
        "IDENTITY_DRIFT:lease",
    )


@pytest.mark.asyncio
async def test_failed_incumbent_refuses_when_different_session_holds_active_binding(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """The incumbent's own binding is already retired, but a DIFFERENT
    session's binding is (somehow) the cell's active one -- never this
    incumbent's own, so it always refuses rather than being silently
    adopted as its generation."""

    ctx = await _prepare_failed_incumbent(
        database, queue, profiles, tmp_path, retire_incumbent_binding=True
    )
    other_session = str(uuid.uuid4())
    stamp = datetime.now(UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
            "session_id, profile_alias, cmux_surface_uuid, state, "
            "bound_at) VALUES ('wb-foreign', 'cell-demo', 2, ?, 'max-a', "
            "NULL, 'active', ?)",
            (other_session, stamp),
        )
    await _assert_refused(
        ctx["reseat"],
        "cell-demo",
        str(SESSION_ID),
        database,
        "IDENTITY_DRIFT:binding",
    )


@pytest.mark.asyncio
async def test_failed_incumbent_refuses_with_no_start_failed_event(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """A cell that is merely ``failed`` -- with no durable
    ``project_cell.start_failed`` event proving it failed BEFORE it
    ever confirmed -- is refused exactly like today's plain
    ``IDENTITY_DRIFT:cell``-shaped case, never treated as an eligible
    failed incumbent."""

    ctx = await _prepare_failed_incumbent(
        database, queue, profiles, tmp_path, record_start_failed_event=False
    )
    await _assert_refused(
        ctx["reseat"],
        "cell-demo",
        str(SESSION_ID),
        database,
        "INCUMBENT_NOT_START_FAILED",
    )


@pytest.mark.asyncio
async def test_failed_incumbent_refuses_when_not_capped_and_reason_not_limit(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """A failed incumbent's capacity proof is EITHER a durable cap OR a
    ``subscription_limit`` start-failure reason -- neither holding
    (an ``unconfirmed`` retry-amplification failure on a profile with
    no durable cap) refuses ``INCUMBENT_NOT_CAPPED``."""

    ctx = await _prepare_failed_incumbent(
        database, queue, profiles, tmp_path, start_failed_reason="unconfirmed"
    )
    fake_profiles: FakeReplacementSelector = ctx["fake_profiles"]  # type: ignore[assignment]
    fake_profiles._capped = frozenset()
    await _assert_refused(
        ctx["reseat"], "cell-demo", str(SESSION_ID), database, "INCUMBENT_NOT_CAPPED"
    )


@pytest.mark.asyncio
async def test_failed_incumbent_reseats_on_unconfirmed_reason_when_durably_capped(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """The converse: an ``unconfirmed`` start-failure reason still
    reseats when the incumbent profile is INDEPENDENTLY durably capped
    -- the two capacity proofs are an OR, not a replacement for each
    other."""

    ctx = await _prepare_failed_incumbent(
        database, queue, profiles, tmp_path, start_failed_reason="unconfirmed"
    )
    reseat: FailedLaunchReseat = ctx["reseat"]  # type: ignore[assignment]
    outcome = await reseat.run(
        cell_id="cell-demo", incumbent_session_id=str(SESSION_ID)
    )
    assert outcome.kind == "awaiting_ack"


@pytest.mark.asyncio
async def test_failed_incumbent_refuses_with_two_eligible_replacements(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    ctx = await _prepare_failed_incumbent(
        database,
        queue,
        profiles,
        tmp_path,
        eligible=("max-c", "max-d"),
        lease_others=False,
    )
    await _assert_refused(
        ctx["reseat"], "cell-demo", str(SESSION_ID), database, "REPLACEMENT_AMBIGUOUS"
    )


@pytest.mark.asyncio
async def test_failed_incumbent_refuses_when_rotation_owns_the_claim(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    ctx = await _prepare_failed_incumbent(database, queue, profiles, tmp_path)
    events: EventStore = ctx["events"]  # type: ignore[assignment]
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO rotation_queue(cell_id, handoff_id, waiting_since) "
            "VALUES ('some-other-cell', 'handoff-other', ?)",
            (datetime.now(UTC).isoformat(),),
        )
        events.append(
            connection,
            EventInput(
                event_type="lead_rotation.attempt",
                aggregate_type="handoff",
                aggregate_id="handoff-other",
                payload={"cell_id": "some-other-cell", "claim_token": "tok-1"},
            ),
        )
    await _assert_refused(
        ctx["reseat"], "cell-demo", str(SESSION_ID), database, "ROTATION_BUSY"
    )


@pytest.mark.asyncio
async def test_failed_incumbent_concurrent_stage_reports_cleanly(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """Two callers racing ``_stage_fresh`` for the SAME failed incumbent
    -- neither has committed when the other reads ``_read_row`` as
    empty -- must not raise a raw ``sqlite3.IntegrityError`` off
    migration 0096's ``failed_launch_reseats_live_cell`` partial unique
    index: the loser reports a clean ``ReseatRefused``. The second
    attempt is given a DIFFERENT eligible replacement (``max-c``,
    unleased) so it passes ``_prove_authorized``'s own eligibility
    re-check (which would otherwise refuse ``REPLACEMENT_INELIGIBLE``
    first for the SAME alias) and reaches the INSERT itself."""

    # Both aliases get a fresh ``available`` capacity observation at
    # fixture-build time; ``fake_profiles._eligible`` is narrowed to one
    # candidate per call below so neither call itself sees two
    # candidates (``REPLACEMENT_AMBIGUOUS``).
    ctx = await _prepare_failed_incumbent(
        database,
        queue,
        profiles,
        tmp_path,
        eligible=("max-d", "max-c"),
        lease_others=False,
    )
    reseat: FailedLaunchReseat = ctx["reseat"]  # type: ignore[assignment]
    fake_profiles: FakeReplacementSelector = ctx["fake_profiles"]  # type: ignore[assignment]

    # The first caller's fresh stage commits normally, claiming max-d.
    fake_profiles._eligible = ("max-d",)
    first = reseat._stage_fresh("cell-demo", str(SESSION_ID), None)
    assert first["state"] == "staged"

    # A second, independent discovery attempt for the SAME cell -- with
    # its own, still-eligible replacement alias -- passes every
    # predicate up to the INSERT itself, exactly what a racing
    # concurrent ``run()`` call would also have computed before either
    # commits.
    fake_profiles._eligible = ("max-c",)
    with pytest.raises(ReseatRefused) as excinfo:
        reseat._stage_fresh("cell-demo", str(SESSION_ID), None)
    assert excinfo.value.reason_code == "RESEAT_ALREADY_LIVE"
    assert (
        database.scalar(
            "SELECT count(*) FROM failed_launch_reseats WHERE cell_id = 'cell-demo'"
        )
        == 1
    )


# --- INFRA-328: Sol correction 0b2b8c29 (reviewed commit cb06f21, ------
# --- packet C04) -- strict failed-incumbent identity proof -------------


@pytest.mark.asyncio
async def test_failed_incumbent_refuses_with_null_claim_and_lease_pointers(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """A failed incumbent's published first assignment with NULL claim
    AND lease pointers -- while the ORIGINAL work claim stays live and
    active on this cell -- refuses before staging, zero writes. A live
    incumbent's optional (NULL-permitted) claim/lease shape never
    applies to a failed one; the claim check runs first."""

    ctx = await _prepare_failed_incumbent(database, queue, profiles, tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_assignments SET work_claim_id = NULL, "
            "worktree_lease_id = NULL WHERE assignment_id = ?",
            (ctx["assignment_id"],),
        )
    assert (
        database.scalar(
            "SELECT count(*) FROM work_claims WHERE issue_id = ? "
            "AND cell_id = 'cell-demo' AND state = 'active'",
            (ctx["issue_id"],),
        )
        == 1
    )
    await _assert_refused(
        ctx["reseat"],
        "cell-demo",
        str(SESSION_ID),
        database,
        "IDENTITY_DRIFT:claim",
    )


@pytest.mark.asyncio
async def test_failed_incumbent_refuses_with_null_lease_pointer(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """The claim pointer alone stays intact; a NULL lease pointer on a
    failed incumbent's packet still refuses on its own, before staging,
    zero writes."""

    ctx = await _prepare_failed_incumbent(database, queue, profiles, tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_assignments SET worktree_lease_id = NULL "
            "WHERE assignment_id = ?",
            (ctx["assignment_id"],),
        )
    await _assert_refused(
        ctx["reseat"],
        "cell-demo",
        str(SESSION_ID),
        database,
        "IDENTITY_DRIFT:lease",
    )


@pytest.mark.asyncio
async def test_failed_incumbent_refuses_generation_drift_before_staging(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """The packet's OWN ``seat_generation`` (99) disagreeing with the
    incumbent's actually-proven worker-binding generation (1) refuses
    before staging, zero writes -- Sol's evidence scenario (a)."""

    ctx = await _prepare_failed_incumbent(database, queue, profiles, tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_assignments SET seat_generation = 99 "
            "WHERE assignment_id = ?",
            (ctx["assignment_id"],),
        )
    await _assert_refused(
        ctx["reseat"],
        "cell-demo",
        str(SESSION_ID),
        database,
        "IDENTITY_DRIFT:generation",
    )


@pytest.mark.asyncio
async def test_failed_incumbent_refuses_null_generation_before_staging(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """Sol correction a7fdf5ae (reviewed commit f34b268): a packet
    carrying NO ``seat_generation`` at all (NULL, not merely a
    mismatched value) refuses when the wired ``cells`` collaborator IS
    package-managed -- the equality check above used to run ONLY when
    the column was non-NULL, so a missing value bypassed it outright
    even though a package-managed dispatch always binds one. The
    incumbent's own proven worker-binding generation (1) is never
    consulted as a substitute; refusal is unconditional on the missing
    evidence. (An ordinary, non-package-managed cell's packet legally
    carries no generation at all -- see
    ``test_failed_incumbent_reseats_stage_transfer_confirm`` and every
    other happy-path test in this file, none of which set one.)"""

    ctx = await _prepare_failed_incumbent(database, queue, profiles, tmp_path)
    reseat: FailedLaunchReseat = ctx["reseat"]  # type: ignore[assignment]
    reseat._cells = SimpleNamespace(packages_managed=True)  # type: ignore[assignment]
    await _assert_refused(
        reseat,
        "cell-demo",
        str(SESSION_ID),
        database,
        "IDENTITY_DRIFT:generation",
    )


@pytest.mark.asyncio
async def test_failed_incumbent_refuses_foreign_package_before_staging(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """A packet naming a package hash that is NOT the content hash
    ``seat_package_bindings`` bound for (cell, the incumbent's proven
    generation) refuses before staging, zero writes -- Sol's evidence
    scenario (a)'s ``foreign-package`` half. This fixture's cell is not
    package-managed, so nothing is bound for generation 1 at all: any
    non-NULL packet package_hash is already foreign."""

    ctx = await _prepare_failed_incumbent(database, queue, profiles, tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_assignments SET package_hash = 'deadbeef' "
            "WHERE assignment_id = ?",
            (ctx["assignment_id"],),
        )
    await _assert_refused(
        ctx["reseat"],
        "cell-demo",
        str(SESSION_ID),
        database,
        "IDENTITY_DRIFT:package",
    )


@pytest.mark.asyncio
async def test_failed_incumbent_refuses_profile_mismatch_before_staging(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """The packet's own ``profile_alias`` must equal the failed cell's
    own bound profile -- a packet claiming a different profile refuses
    before staging, zero writes."""

    ctx = await _prepare_failed_incumbent(database, queue, profiles, tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_assignments SET profile_alias = 'max-b' "
            "WHERE assignment_id = ?",
            (ctx["assignment_id"],),
        )
    await _assert_refused(
        ctx["reseat"],
        "cell-demo",
        str(SESSION_ID),
        database,
        "IDENTITY_DRIFT:profile",
    )


@pytest.mark.asyncio
async def test_failed_incumbent_stage_retry_refuses_generation_drift(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """Sol evidence scenario (b): once staged, a packet's generation
    mutated to 99 (binding stays generation 1) refuses on the NEXT
    retry's re-proof -- BEFORE ``seater.stage`` is ever re-called --
    with zero writes, the staged row and incumbent/predecessor
    untouched."""

    ctx = await _prepare_failed_incumbent(database, queue, profiles, tmp_path)
    reseat: FailedLaunchReseat = ctx["reseat"]  # type: ignore[assignment]
    seater: FakeReseatSeater = ctx["seater"]  # type: ignore[assignment]

    # Force the FIRST call to land staged-but-not-yet-transferred (the
    # seat stage itself fails once), exactly as ``test_seat_stage_
    # failure_reports_and_retries`` does elsewhere in this file.
    seater.fail_stage_once = True
    first = await reseat.run(cell_id="cell-demo", incumbent_session_id=str(SESSION_ID))
    assert first.kind == "staged"
    assert (
        database.scalar(
            "SELECT state FROM failed_launch_reseats WHERE cell_id = 'cell-demo'"
        )
        == "staged"
    )

    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_assignments SET seat_generation = 99 "
            "WHERE assignment_id = ?",
            (ctx["assignment_id"],),
        )

    before = _counts(database)
    with pytest.raises(ReseatRefused) as excinfo:
        await reseat.run(cell_id="cell-demo", incumbent_session_id=str(SESSION_ID))
    assert excinfo.value.reason_code == "IDENTITY_DRIFT:generation"
    assert _counts(database) == before
    assert not seater.stage_calls[1:], "the retry must refuse before re-staging"
    assert (
        database.scalar(
            "SELECT state FROM failed_launch_reseats WHERE cell_id = 'cell-demo'"
        )
        == "staged"
    )
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(SESSION_ID)
    assert (
        database.scalar(
            "SELECT state FROM lead_assignments WHERE assignment_id = ?",
            (ctx["assignment_id"],),
        )
        == "published"
    )


@pytest.mark.asyncio
async def test_failed_incumbent_stage_retry_refuses_null_generation(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """Sol correction a7fdf5ae (reviewed commit f34b268): once staged
    with a genuine, matching recorded generation (1, mirroring a
    package-managed dispatch's own bound generation), that evidence
    LOST from the live packet (set to NULL, the binding itself stays
    generation 1) refuses on the NEXT retry's re-proof -- BEFORE
    ``seater.stage`` is ever re-called -- with zero writes, the staged
    row and incumbent/predecessor untouched. This is the drift-from-
    staged check (``expected.seat_generation != assignment_seat_
    generation``), independent of ``_packages_managed()`` -- once a
    reseat is staged against a proven generation, losing it always
    refuses, live-incumbent-vs-failed distinction aside. The recorded
    ``_Recorded.seat_generation`` from staging is never treated as
    sufficient on its own; the LIVE packet's own column is re-read and
    re-proved every time."""

    ctx = await _prepare_failed_incumbent(database, queue, profiles, tmp_path)
    reseat: FailedLaunchReseat = ctx["reseat"]  # type: ignore[assignment]
    seater: FakeReseatSeater = ctx["seater"]  # type: ignore[assignment]

    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_assignments SET seat_generation = 1 "
            "WHERE assignment_id = ?",
            (ctx["assignment_id"],),
        )

    seater.fail_stage_once = True
    first = await reseat.run(cell_id="cell-demo", incumbent_session_id=str(SESSION_ID))
    assert first.kind == "staged"
    assert (
        database.scalar(
            "SELECT state FROM failed_launch_reseats WHERE cell_id = 'cell-demo'"
        )
        == "staged"
    )

    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_assignments SET seat_generation = NULL "
            "WHERE assignment_id = ?",
            (ctx["assignment_id"],),
        )

    before = _counts(database)
    with pytest.raises(ReseatRefused) as excinfo:
        await reseat.run(cell_id="cell-demo", incumbent_session_id=str(SESSION_ID))
    assert excinfo.value.reason_code == "IDENTITY_DRIFT:generation"
    assert _counts(database) == before
    assert not seater.stage_calls[1:], "the retry must refuse before re-staging"
    assert (
        database.scalar(
            "SELECT state FROM failed_launch_reseats WHERE cell_id = 'cell-demo'"
        )
        == "staged"
    )
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(SESSION_ID)
    assert (
        database.scalar(
            "SELECT state FROM lead_assignments WHERE assignment_id = ?",
            (ctx["assignment_id"],),
        )
        == "published"
    )


@pytest.mark.asyncio
async def test_failed_incumbent_transfer_refuses_package_drift_after_staged(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """Sol evidence scenario (b), the transfer half: once staged AND
    the replacement's seat is proven, a packet's package mutated to a
    foreign hash refuses the transfer transaction's OWN first-statement
    re-proof, zero writes, the staged row and incumbent/predecessor
    untouched."""

    ctx = await _prepare_failed_incumbent(database, queue, profiles, tmp_path)
    reseat: FailedLaunchReseat = ctx["reseat"]  # type: ignore[assignment]
    row = await _staged_and_proven(ctx)

    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_assignments SET package_hash = 'foreign-hash' "
            "WHERE assignment_id = ?",
            (ctx["assignment_id"],),
        )

    before = _counts(database)
    with pytest.raises(ReseatRefused) as excinfo:
        reseat._transfer(row)
    assert excinfo.value.reason_code == "IDENTITY_DRIFT:package"
    assert _counts(database) == before
    assert (
        database.scalar(
            "SELECT state FROM failed_launch_reseats WHERE cell_id = 'cell-demo'"
        )
        == "staged"
    )
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(SESSION_ID)
    assert (
        database.scalar(
            "SELECT state FROM lead_assignments WHERE assignment_id = ?",
            (ctx["assignment_id"],),
        )
        == "published"
    )


@pytest.mark.asyncio
async def test_failed_incumbent_transfer_refuses_null_generation_after_staged(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """Sol correction a7fdf5ae (reviewed commit f34b268), the transfer
    half: once staged (with a genuine, matching recorded generation of
    1) AND the replacement's seat is proven, the predecessor packet's
    own recorded generation LOST (NULLed, not merely changed) refuses
    the transfer transaction's OWN first-statement re-proof, zero
    writes, the staged row and incumbent/predecessor untouched -- the
    successor must never proceed to ``awaiting_ack``/ACK on a
    missing-evidence predecessor."""

    ctx = await _prepare_failed_incumbent(database, queue, profiles, tmp_path)
    reseat: FailedLaunchReseat = ctx["reseat"]  # type: ignore[assignment]

    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_assignments SET seat_generation = 1 "
            "WHERE assignment_id = ?",
            (ctx["assignment_id"],),
        )

    row = await _staged_and_proven(ctx)

    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_assignments SET seat_generation = NULL "
            "WHERE assignment_id = ?",
            (ctx["assignment_id"],),
        )

    before = _counts(database)
    with pytest.raises(ReseatRefused) as excinfo:
        reseat._transfer(row)
    assert excinfo.value.reason_code == "IDENTITY_DRIFT:generation"
    assert _counts(database) == before
    assert (
        database.scalar(
            "SELECT state FROM failed_launch_reseats WHERE cell_id = 'cell-demo'"
        )
        == "staged"
    )
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(SESSION_ID)
    assert (
        database.scalar(
            "SELECT state FROM lead_assignments WHERE assignment_id = ?",
            (ctx["assignment_id"],),
        )
        == "published"
    )


@pytest.mark.asyncio
async def test_failed_incumbent_transfer_refuses_claim_and_lease_drift_after_staged(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """Sol evidence scenario (b)'s claim/lease half: once staged AND
    the replacement's seat is proven, the packet's claim/lease pointers
    NULLed out (the original claim stays active) refuses the transfer
    transaction's OWN first-statement re-proof, zero writes, the staged
    row and incumbent/predecessor untouched."""

    ctx = await _prepare_failed_incumbent(database, queue, profiles, tmp_path)
    reseat: FailedLaunchReseat = ctx["reseat"]  # type: ignore[assignment]
    row = await _staged_and_proven(ctx)

    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_assignments SET work_claim_id = NULL, "
            "worktree_lease_id = NULL WHERE assignment_id = ?",
            (ctx["assignment_id"],),
        )

    before = _counts(database)
    with pytest.raises(ReseatRefused) as excinfo:
        reseat._transfer(row)
    assert excinfo.value.reason_code == "IDENTITY_DRIFT:claim"
    assert _counts(database) == before
    assert (
        database.scalar(
            "SELECT state FROM failed_launch_reseats WHERE cell_id = 'cell-demo'"
        )
        == "staged"
    )
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(SESSION_ID)
    assert (
        database.scalar(
            "SELECT state FROM lead_assignments WHERE assignment_id = ?",
            (ctx["assignment_id"],),
        )
        == "published"
    )


@pytest.mark.asyncio
async def test_failed_incumbent_package_managed_null_package_refuses(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """When the wired ``cells`` collaborator IS package-managed, a
    failed incumbent's packet with a NULL ``package_hash`` refuses --
    the NULL-permitted shape only ever applied to a live incumbent."""

    ctx = await _prepare_failed_incumbent(database, queue, profiles, tmp_path)
    # This fixture's throwaway dispatch service is never package-
    # managed (matching every other test in this file), so the packet's
    # ``package_hash`` is already NULL from dispatch. Flip only the
    # REAL reseat's own ``cells`` collaborator's reported fact, exactly
    # as ``_prove_authorized``/``_transfer`` read it
    # (``_packages_managed``) -- no real ``SeatPackageBinder`` needed to
    # prove this refusal. Sol correction a7fdf5ae also requires a
    # package-managed packet to carry its generation -- give it the
    # incumbent's own proven one (1) so this test isolates the PACKAGE
    # evidence alone (see
    # ``test_failed_incumbent_refuses_null_generation_before_staging``
    # for the generation-only half of this same package-managed shape).
    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_assignments SET seat_generation = 1 "
            "WHERE assignment_id = ?",
            (ctx["assignment_id"],),
        )
    reseat: FailedLaunchReseat = ctx["reseat"]  # type: ignore[assignment]
    reseat._cells = SimpleNamespace(packages_managed=True)  # type: ignore[assignment]
    await _assert_refused(
        reseat,
        "cell-demo",
        str(SESSION_ID),
        database,
        "IDENTITY_DRIFT:package",
    )


# --- INFRA-382: the session capacity dimension is invisible here -------
# The lane gave ``session`` limits their OWN durable
# ``profile_capacity_observations`` slot
# (``profiles.capacity_model_for_limit_kind`` -> ``'fable:session'``)
# beside the long-standing base ``'fable'`` rows. Both of this module's
# readers of that table ask a WEEKLY-FABLE question -- "is the
# replacement's fable budget fresh?" and "when does the incumbent's
# fable outage clear?" -- so a session-dimension row, which says
# nothing about either, must not answer it.


@pytest.mark.asyncio
async def test_session_capacity_row_never_proves_replacement_eligibility(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """A replacement whose ONLY ``available`` row is the session
    dimension carries no fable capacity evidence at all: the reseat
    refuses. The SAME alias with the base ``'fable'`` row restored is
    admitted, so the refusal is the model scoping and nothing else."""

    ctx = await _prepare_failed_launch(database, queue, profiles, tmp_path)
    reseat: FailedLaunchReseat = ctx["reseat"]  # type: ignore[assignment]
    stamp = datetime.now(UTC).isoformat()

    with database.transaction() as connection:
        # Exactly what ``AccountSwitch._bind`` leaves behind for a
        # switch SOURCE alias: a fresh ``available`` row in the
        # ``'fable:session'`` slot, and nothing in the base slot.
        connection.execute(
            "DELETE FROM profile_capacity_observations "
            "WHERE profile_alias = 'max-d'"
        )
        connection.execute(
            "INSERT INTO profile_capacity_observations("
            "profile_alias, model, state, source, observed_at, "
            "resets_at, detail, limit_kind) VALUES ('max-d', "
            "'fable:session', 'available', 'provider_limit', ?, "
            "NULL, NULL, 'session')",
            (stamp,),
        )

    error = await _assert_refused(
        ctx["reseat"], "cell-demo", str(SESSION_ID), database, "REPLACEMENT_INELIGIBLE"
    )
    assert "no fresh available capacity observation" in error.detail

    # Positive control: the ONLY difference is the base-dimension row.
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO profile_capacity_observations("
            "profile_alias, model, state, source, observed_at, "
            "resets_at, detail, limit_kind) VALUES ('max-d', 'fable', "
            "'available', 'provider_limit', ?, NULL, NULL, NULL)",
            (stamp,),
        )

    transferred = await reseat.run(
        cell_id="cell-demo", incumbent_session_id=str(SESSION_ID)
    )
    assert transferred.kind == "awaiting_ack"
    assert (
        database.scalar(
            "SELECT profile_alias FROM project_cells WHERE cell_id = 'cell-demo'"
        )
        == "max-d"
    )


@pytest.mark.asyncio
async def test_capped_until_ignores_a_newer_session_capacity_row(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    """The recorded outage horizon is the incumbent's base weekly-Fable
    ``resets_at``, never a NEWER session cap clearing in an hour -- the
    session row is a different capacity dimension, and reporting its
    horizon would promise the profile back long before its real,
    durable weekly outage ends."""

    ctx = await _prepare_failed_launch(database, queue, profiles, tmp_path)
    reseat: FailedLaunchReseat = ctx["reseat"]  # type: ignore[assignment]
    fake_profiles: FakeReplacementSelector = ctx["fake_profiles"]  # type: ignore[assignment]
    now = datetime.now(UTC)
    session_resets_at = (now + timedelta(hours=1)).isoformat()

    with database.transaction() as connection:
        # Newer on BOTH ordering keys the query uses (``observed_at``
        # first, then ``observation_id``), so only the model scoping
        # can keep it out of the answer.
        connection.execute(
            "INSERT INTO profile_capacity_observations("
            "profile_alias, model, state, source, observed_at, "
            "resets_at, detail, limit_kind) VALUES (?, 'fable:session', "
            "'capped', 'provider_limit', ?, ?, ?, 'session')",
            (
                ctx["incumbent_profile"],
                (now + timedelta(minutes=1)).isoformat(),
                session_resets_at,
                "5-hour session limit reached",
            ),
        )

    transferred = await reseat.run(
        cell_id="cell-demo", incumbent_session_id=str(SESSION_ID)
    )
    assert transferred.kind == "awaiting_ack"

    capped_until = database.scalar(
        "SELECT capped_until FROM failed_launch_reseats WHERE cell_id = 'cell-demo'"
    )
    assert capped_until == INCUMBENT_WEEKLY_RESETS_AT
    assert capped_until != session_resets_at
    # And the horizon that actually reaches the pool's cooldown is that
    # same weekly one (``_transfer``'s ``set_cooldown`` call).
    assert fake_profiles.cooldowns[str(ctx["incumbent_profile"])] == (
        datetime.fromisoformat(INCUMBENT_WEEKLY_RESETS_AT)
    )
