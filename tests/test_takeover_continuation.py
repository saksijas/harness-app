"""INFRA-302: visible-takeover assignment/handoff continuation.

Packet 6's correction: ``prepare_takeover``/staged-binding ``rotate``
promote a fresh TUI to own a cell, but the incumbent's live
``lead_assignments`` packet stayed bound to the retired session and
the replacement's ``work_context`` fell back to provisional-only
access that ends the moment the transfer consumes the first-turn
permit. These tests reproduce the real continuation path end to end
-- real ``ProjectCellService.dispatch`` (classic seats, a real
worktree lease, a real assignment packet), real
``LeadAssignments.publish_in``-composed packet, real
``prepare_takeover``, real staged-binding ``rotate``, real
``work_context``, and real ``ChannelHub.publish_pending`` -- proving
the replacement receives and retains the SAME assignment id and the
acknowledged handoff, that channel delivery targets the replacement
exactly once and never the retired incumbent, that a restart delivers
nothing twice, and that a refused transfer leaves the assignment on
the incumbent.

Fixture shapes are adapted from ``tests.test_cells``'s
``_prepare_staged_takeover``/``test_visible_takeover_*`` (staged cmux
seat via ``record_intent``/``bind_intent``) and
``test_dispatch_refused_after_bind_leaves_no_lease_or_claim_and_retries``
(a classic-seat dispatch wired with a real ``WorktreeLeases`` and
``LeadAssignments`` so a genuine bound packet exists to carry across
the transfer), and from ``tests.test_channel_hub``'s read-only
``publish_pending`` usage -- this file only ever reads that module's
shapes, never edits it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest

from hermes_orchestrator.cells import ProjectCellService, RotationBlocked
from hermes_orchestrator.channel_hub import ChannelCapabilities, ChannelHub
from hermes_orchestrator.claude import ClaudeEvent, LeadTurnRequest
from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
from hermes_orchestrator.config import PolicyConfig, Settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest, IssueState
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.handoffs import HandoffDocument, HandoffService, HandoffTest
from hermes_orchestrator.lead_assignments import LeadAssignments
from hermes_orchestrator.linear import LinearProjection
from hermes_orchestrator.profiles import ProfileHealth, ProfilePool, ProfileRegistry
from hermes_orchestrator.provider_sessions import ProviderSessionReceipts
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.role_packages import RolePackageStore
from hermes_orchestrator.runtime import resolve_prompt_file
from hermes_orchestrator.seat_packages import SeatPackageBinder
from hermes_orchestrator.work_claims import WorkerBindings
from hermes_orchestrator.work_context import work_context
from hermes_orchestrator.worktrees import WorktreeLeases
from tests.test_cmux_surfaces import FRESH, LEAD

SESSION_ID = UUID("11111111-1111-4111-8111-111111111111")
REPLACEMENT_SESSION = UUID("22222222-2222-4222-8222-222222222222")


# --- shared fixtures (self-contained: this file's own copies, in the
# style every other ``test_*.py`` in this suite keeps locally rather
# than sharing through conftest) -------------------------------------


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def queue(database: Database) -> QueueService:
    return QueueService(database, EventStore(database), {"demo"})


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
    pool = ProfilePool(registry, now=lambda: datetime(2026, 8, 26, tzinfo=UTC))
    for profile in registry.profiles:
        pool.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=datetime(2026, 8, 26, tzinfo=UTC),
            )
        )
    return pool


def admit(queue: QueueService, issue_id: str) -> None:
    queue.admit(
        AdmissionRequest(
            issue_id=issue_id,
            project_key="demo",
            linear_priority=1,
            admitted_by="operator",
            instruction_id=f"chat-{issue_id}",
        )
    )


class RecordingRunner:
    """A ``LeadRunner`` double that asserts the classic-seat path never
    starts or resumes a runner-managed lead, and records retirement
    and thaw calls ``_finalize_transfer`` makes."""

    def __init__(self) -> None:
        self.retired_sessions: list[UUID] = []
        self.thaws: list[UUID] = []

    def start_lead(
        self, request: LeadTurnRequest
    ) -> AsyncIterator[ClaudeEvent]:  # pragma: no cover
        raise AssertionError("classic-seat dispatch must never start a lead")

    def resume_lead(
        self, session_id: UUID, request: LeadTurnRequest
    ) -> AsyncIterator[ClaudeEvent]:  # pragma: no cover
        raise AssertionError("classic-seat dispatch must never resume a lead")

    def thaw_assignments(self, session_id: UUID) -> None:
        self.thaws.append(session_id)

    async def retire_session(self, session_id: UUID) -> None:
        self.retired_sessions.append(session_id)


class RecordingLinear:
    def __init__(self) -> None:
        self.targets: list[tuple[str, str | None, str]] = []

    async def project(
        self, issue_id: str, target: LinearProjection, effect_id: str
    ) -> object:
        self.targets.append((issue_id, target.status, target.assignee_alias))
        return object()


class _IssueGit:
    """A minimal git fake -- just enough for ``_bind_issue_lane`` to
    materialize a first-assignment worktree lease without touching a
    real checkout (mirrors ``tests.test_cells._IssueLaneGit``)."""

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


def _handoff_document(cell_id: str) -> HandoffDocument:
    return HandoffDocument(
        cell_id=cell_id,
        objective="Hand off to the visible replacement.",
        status="Implementation is ready for transfer.",
        decisions=["Keep the existing public interface."],
        branch="feature/eng-9",
        commits=["abc123 feat: eng-9"],
        pull_request="https://github.example/pull/1",
        modified_files=["src/demo.py"],
        tests=[HandoffTest(command="pytest", outcome="all green")],
        blockers=[],
        remaining_steps=["Continue the remaining work."],
        commands=["pytest"],
        environment_notes=["n/a"],
        risks=[],
        next_action="Continue the remaining work.",
    )


def _hub(
    database: Database, bindings: CmuxSurfaceBindings, tmp_path: Path
) -> ChannelHub:
    """A real ``ChannelHub``, never ``start()``-ed: with no live socket
    connection, ``publish()`` durably records every packet as its
    exact durable ``channel_events`` row (deterministically 'pending',
    since ``self._connections`` stays empty) instead of live-pushing
    it -- exactly the deferred-delivery path this correction requires
    when no channel is registered yet. The durable row IS the
    evidence these tests assert on.
    """

    capabilities = ChannelCapabilities(database=database, state_dir=tmp_path / "ch")
    return ChannelHub(
        database=database,
        bindings=bindings,
        capabilities=capabilities,
        socket_path=tmp_path / "hub.sock",
    )


async def _prepare_visible_takeover(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    tmp_path: Path,
) -> dict[str, object]:
    """Dispatch ENG-9 onto a real classic-seat cell -- committing a
    real ``lead_assignments`` packet bound to a real worktree lease --
    bind the incumbent's cmux lead seat, submit and ``prepare_takeover``
    a handoff, then stage the replacement's cmux seat exactly as
    production does (``record_intent`` -> ``bind_intent``, left
    ``residual``, never activated directly). Returns every object a
    caller needs to complete or refuse the transfer and inspect its
    effects.
    """

    repo = tmp_path / "project"
    repo.mkdir()
    events = EventStore(database)
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    handoffs = HandoffService(database)
    runner = RecordingRunner()
    # INFRA-302 note (same as ``tests.test_cells._prepare_staged_takeover``):
    # ``_swap_seats_in`` builds its OWN ``CmuxSurfaceBindings`` without
    # threading a service clock through, so the staged-seat lookup
    # always reads real wall-clock time -- this service is left on the
    # real clock too (no ``now=`` override) to avoid a spurious expiry.
    service = ProjectCellService(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=RecordingLinear(),
        project_paths={"demo": repo},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        handoffs=handoffs,
        replacement_session_ids=lambda: REPLACEMENT_SESSION,
        worktree_leases=leases,
        issue_git=_IssueGit(),
        issue_repo_paths={"demo": repo},
        surfaces=_Seater(),
        classic_seats=True,
        assignments=assignments,
    )
    admit(queue, "ENG-9")
    dispatched = await service.dispatch("ENG-9")
    assert dispatched.status == "seated"

    [packet] = assignments.pending_for_session(str(SESSION_ID))
    [lease] = leases.active("demo")
    assert packet.worktree_lease_id == lease.lease_id

    bindings = CmuxSurfaceBindings(database=database, events=events)
    incumbent = bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(SESSION_ID),
        profile_alias="max-a",
        ref=LEAD,
    )

    record = handoffs.submit(_handoff_document("cell-demo"))
    replacement_session, replacement_profile = service.prepare_takeover(
        "cell-demo", record.handoff_id
    )
    assert replacement_session == REPLACEMENT_SESSION

    intent = bindings.record_intent(
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(replacement_session),
        profile_alias=replacement_profile,
    )
    staged = bindings.bind_intent(intent.intent_id, ref=FRESH)
    assert staged.state == "residual"

    return {
        "service": service,
        "handoffs": handoffs,
        "assignments": assignments,
        "leases": leases,
        "runner": runner,
        "bindings": bindings,
        "incumbent": incumbent,
        "staged": staged,
        "replacement_session": replacement_session,
        "replacement_profile": replacement_profile,
        "handoff_id": record.handoff_id,
        "assignment_id": packet.assignment_id,
        "worktree_lease_id": lease.lease_id,
    }


def _assignment_channel_events(
    database: Database, assignment_id: str
) -> dict[str, str]:
    rows = database.execute(
        "SELECT session_id, state FROM channel_events "
        "WHERE kind = 'HERMES_ASSIGNMENT_READY' AND packet_id = ?",
        (assignment_id,),
    ).fetchall()
    return {str(row["session_id"]): str(row["state"]) for row in rows}


@pytest.mark.asyncio
async def test_replacement_receives_the_same_assignment_and_handoff(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    tmp_path: Path,
) -> None:
    """Required test (1): before transfer the replacement's work-context
    sees the incumbent's assignment only provisionally; after the
    staged-binding transfer it sees the SAME assignment id and the
    acknowledged handoff durably, and ``publish_pending`` targets the
    replacement exactly once and never the retired incumbent."""

    ctx = await _prepare_visible_takeover(database, queue, profiles, tmp_path)
    service = ctx["service"]
    assignments = ctx["assignments"]
    runner = ctx["runner"]
    replacement_session = ctx["replacement_session"]
    assignment_id = ctx["assignment_id"]
    handoff_id = ctx["handoff_id"]

    # Before transfer: only the live first-turn permit gives the
    # replacement any access, and what it sees is the INCUMBENT's own
    # cell, reported provisionally -- one assignment, no durable handoff.
    before = work_context(database, str(replacement_session), cell_id=None)
    assert before is not None
    assert before["provisional_authority"] is not None
    assert before["provisional_authority"]["handoff_id"] == handoff_id
    assert before["cell_id"] == "cell-demo"
    [before_assignment] = before["assignments"]
    assert before_assignment["assignment_id"] == assignment_id
    # ``prepare_takeover`` already durably acknowledged the handoff
    # naming this exact session as replacement -- independent of cell
    # ownership -- so it is already visible here, ahead of the
    # transfer. What changes at the transfer is the ASSIGNMENT (below):
    # provisional-only before, durable after.
    assert before["handoff"] is not None
    assert before["handoff"]["handoff_id"] == handoff_id

    bindings = ctx["bindings"]
    hub = _hub(database, bindings, tmp_path)
    await hub.publish_pending()
    before_events = _assignment_channel_events(database, assignment_id)
    assert before_events == {str(SESSION_ID): "pending"}

    staged = ctx["staged"]
    rotated = await service.rotate(
        "cell-demo", handoff_id, staged_binding_id=staged.binding_id
    )
    assert rotated.session_id == replacement_session

    # After transfer: the cell's own session_id names the replacement
    # directly, so work_context resolves it WITHOUT the permit.
    after = work_context(database, str(replacement_session), cell_id="cell-demo")
    assert after is not None
    assert after["provisional_authority"] is None
    [after_assignment] = after["assignments"]
    assert after_assignment["assignment_id"] == assignment_id
    assert after_assignment["state"] == "published"
    assert after_assignment["worktree"] is not None
    assert after["handoff"] is not None
    assert after["handoff"]["handoff_id"] == handoff_id
    assert after["handoff"]["state"] == "acknowledged"

    # Every other identity field on the packet is preserved exactly --
    # same assignment id, issue, cell, worktree lease.
    row = assignments.get(assignment_id)
    assert row.assignment_id == assignment_id
    assert row.session_id == str(replacement_session)
    assert row.cell_id == "cell-demo"
    assert row.issue_id == "ENG-9"
    assert row.worktree_lease_id == ctx["worktree_lease_id"]
    assert database.scalar("SELECT COUNT(*) FROM lead_assignments") == 1

    # publish_pending now targets the replacement exactly once; the
    # incumbent's own stale event is superseded, never re-surfaced.
    await hub.publish_pending()
    after_events = _assignment_channel_events(database, assignment_id)
    assert after_events == {
        str(SESSION_ID): "superseded",
        str(replacement_session): "pending",
    }

    # The incumbent is retired only once its replacement's continuation
    # (the rebound assignment, durably committed above) already holds.
    assert runner.retired_sessions == [SESSION_ID]


@pytest.mark.asyncio
async def test_restart_preserves_identity_and_delivers_continuation_once(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    tmp_path: Path,
) -> None:
    """Required test (2): a restart (fresh services over the same
    database) never delivers the packet twice and preserves the exact
    assignment id and worktree lease; the incumbent is retired only
    once, on the original transfer."""

    ctx = await _prepare_visible_takeover(database, queue, profiles, tmp_path)
    service = ctx["service"]
    runner = ctx["runner"]
    replacement_session = ctx["replacement_session"]
    assignment_id = ctx["assignment_id"]
    handoff_id = ctx["handoff_id"]
    bindings = ctx["bindings"]
    staged = ctx["staged"]

    await service.rotate(
        "cell-demo", handoff_id, staged_binding_id=staged.binding_id
    )
    hub = _hub(database, bindings, tmp_path)
    await hub.publish_pending()
    first_pass = _assignment_channel_events(database, assignment_id)
    # No channel event was ever raised for the incumbent in THIS test
    # (that supersede-on-rebind path is covered by
    # ``test_replacement_receives_the_same_assignment_and_handoff``);
    # this test's focus is that a restart delivers the replacement's
    # packet at most once.
    assert first_pass == {str(replacement_session): "pending"}
    snapshot = database.execute(
        "SELECT session_id, state, updated_at, worktree_lease_id "
        "FROM lead_assignments WHERE assignment_id = ?",
        (assignment_id,),
    ).fetchone()
    assert snapshot is not None

    # A fresh set of services over the SAME database -- the daemon
    # restarted, or a retry landed after the first commit.
    events2 = EventStore(database)
    assignments2 = LeadAssignments(database, events=events2)
    handoffs2 = HandoffService(database)
    runner2 = RecordingRunner()
    repo = database.path.parent / "project"
    service2 = ProjectCellService(
        database=database,
        events=events2,
        queue=queue,
        profiles=profiles,
        runner=runner2,
        linear=RecordingLinear(),
        project_paths={"demo": repo},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        handoffs=handoffs2,
        replacement_session_ids=lambda: REPLACEMENT_SESSION,
        worktree_leases=WorktreeLeases(database, events2),
        issue_git=_IssueGit(),
        issue_repo_paths={"demo": repo},
        surfaces=_Seater(),
        classic_seats=True,
        assignments=assignments2,
    )

    # The retry names no ``staged_binding_id``: the seat was already
    # promoted durably, so recovery's fast path (identities already
    # match) must settle with zero writes -- never re-run the transfer.
    rotated_again = await service2.rotate("cell-demo", handoff_id)
    assert rotated_again.session_id == replacement_session

    resnapshot = database.execute(
        "SELECT session_id, state, updated_at, worktree_lease_id "
        "FROM lead_assignments WHERE assignment_id = ?",
        (assignment_id,),
    ).fetchone()
    assert resnapshot is not None
    assert str(resnapshot["session_id"]) == str(snapshot["session_id"])
    assert str(resnapshot["state"]) == str(snapshot["state"])
    assert str(resnapshot["updated_at"]) == str(snapshot["updated_at"])
    assert resnapshot["worktree_lease_id"] == snapshot["worktree_lease_id"]
    assert database.scalar("SELECT COUNT(*) FROM lead_assignments") == 1
    # The retry never retires anything again -- only the original
    # transfer did (captured on ``runner``, not ``runner2``).
    assert runner2.retired_sessions == []
    assert runner.retired_sessions == [SESSION_ID]

    hub2 = _hub(database, bindings, tmp_path)
    await hub2.publish_pending()
    second_pass = _assignment_channel_events(database, assignment_id)
    assert second_pass == first_pass
    # Exactly one durable channel event ever exists for this packet --
    # the restart's own ``publish_pending`` pass never mints a second.
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM channel_events "
            "WHERE kind = 'HERMES_ASSIGNMENT_READY' AND packet_id = ?",
            (assignment_id,),
        )
        == 1
    )


@pytest.mark.asyncio
async def test_refused_transfer_leaves_the_assignment_on_the_incumbent(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    tmp_path: Path,
) -> None:
    """Required test (2, refusal half): naming a staged binding that is
    not exactly the proven replacement seat refuses the WHOLE transfer
    -- the assignment stays bound to the incumbent, untouched, and the
    incumbent is never retired."""

    ctx = await _prepare_visible_takeover(database, queue, profiles, tmp_path)
    service = ctx["service"]
    runner = ctx["runner"]
    assignment_id = ctx["assignment_id"]
    handoff_id = ctx["handoff_id"]
    incumbent = ctx["incumbent"]

    before = dict(
        database.execute(
            "SELECT session_id, state, cell_id, worktree_lease_id "
            "FROM lead_assignments WHERE assignment_id = ?",
            (assignment_id,),
        ).fetchone()
    )

    with pytest.raises(RotationBlocked):
        # Naming the INCUMBENT's own binding id, never the staged
        # replacement's -- exactly the mismatch
        # ``test_visible_takeover_refuses_and_rolls_back_a_mismatched_
        # staged_id`` proves in ``tests.test_cells``.
        await service.rotate(
            "cell-demo",
            handoff_id,
            staged_binding_id=incumbent.binding_id,
        )

    after = dict(
        database.execute(
            "SELECT session_id, state, cell_id, worktree_lease_id "
            "FROM lead_assignments WHERE assignment_id = ?",
            (assignment_id,),
        ).fetchone()
    )
    assert after == before
    assert str(after["session_id"]) == str(SESSION_ID)
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(SESSION_ID)
    assert runner.retired_sessions == []

    # The assignment is still exactly what the incumbent's own
    # work-context (a direct, durable, non-provisional read) reports.
    context = work_context(database, str(SESSION_ID), cell_id="cell-demo")
    assert context is not None
    [assignment] = context["assignments"]
    assert assignment["assignment_id"] == assignment_id


# --- INFRA-302 rework (Packet 4, correction 9c9f9386 packet 6): the
# rebound packet's DELIVERY/ACTIVATION AUTHORITY -- seat_generation,
# profile, package -- must be recomposed to the replacement's own, so
# its real acknowledgment through the supported intake gates
# (``ChannelHub._acknowledge`` -> ``issue_targeting.
# acknowledge_target_in``) actually succeeds, never refuses against a
# stale, retired generation/profile. ---------------------------------


def _seat_package_binder(
    tmp_path: Path, database: Database
) -> tuple[SeatPackageBinder, RolePackageStore]:
    """A self-contained copy of ``tests.test_cells``'s helper of the
    same name (this file only ever reads that module's shapes, never
    imports it) -- a real ``SeatPackageBinder`` bound to a real prompt
    file, so a classic-seat dispatch and a visible-takeover rotation
    each bind a real, immutable role-package snapshot at their own
    seat generation."""

    prompts = tmp_path / "prompts"
    prompts.mkdir(exist_ok=True)
    (prompts / "claude-lead.md").write_text(
        "# claude-lead.md\n\nImplementer instructions.\n", encoding="utf-8"
    )
    settings = Settings(
        repo_root=tmp_path,
        state_dir=tmp_path / "seat-package-state",
        projects={},
        policy=PolicyConfig(),
    )
    store = RolePackageStore(database)
    binder = SeatPackageBinder(
        store, settings=settings, prompt_resolver=resolve_prompt_file
    )
    return binder, store


def _assignment_channel_event_id(
    database: Database, assignment_id: str, session_id: str
) -> str:
    row = database.execute(
        "SELECT event_id FROM channel_events WHERE "
        "kind = 'HERMES_ASSIGNMENT_READY' AND packet_id = ? "
        "AND session_id = ? AND state = 'pending'",
        (assignment_id, session_id),
    ).fetchone()
    assert row is not None, "no pending channel event for this packet/session"
    return str(row["event_id"])


async def _prepare_package_bearing_takeover(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    tmp_path: Path,
    *,
    provider_sessions: ProviderSessionReceipts | None = None,
) -> dict[str, object]:
    """Like ``_prepare_visible_takeover``, plus a real
    ``SeatPackageBinder`` so the composed packet also carries a real,
    immutable ``package_hash`` and ``seat_generation`` -- and the
    incumbent's real supported channel acknowledgment
    (``ChannelHub._acknowledge``) is driven BEFORE the takeover,
    reproducing packet 4's repro exactly: "the original assignment
    acknowledged successfully" under generation 1/profile max-a.

    ``provider_sessions`` (INFRA-302 packet 3), when given, is wired
    onto the service exactly as production does, so a real staged
    provider-session receipt reattributes onto the committed
    replacement generation at the transfer.
    """

    repo = tmp_path / "project"
    repo.mkdir()
    events = EventStore(database)
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    handoffs = HandoffService(database)
    runner = RecordingRunner()
    binder, store = _seat_package_binder(tmp_path, database)
    service = ProjectCellService(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=RecordingLinear(),
        project_paths={"demo": repo},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        handoffs=handoffs,
        replacement_session_ids=lambda: REPLACEMENT_SESSION,
        worktree_leases=leases,
        issue_git=_IssueGit(),
        issue_repo_paths={"demo": repo},
        surfaces=_Seater(),
        classic_seats=True,
        assignments=assignments,
        packages=binder,
        provider_sessions=provider_sessions,
    )
    admit(queue, "ENG-9")
    dispatched = await service.dispatch("ENG-9")
    assert dispatched.status == "seated"

    [packet] = assignments.pending_for_session(str(SESSION_ID))
    [lease] = leases.active("demo")
    assert packet.worktree_lease_id == lease.lease_id
    assert packet.seat_generation == 1
    assert packet.package_hash is not None
    incumbent_hash = packet.package_hash
    bound = store.bound("cell-demo", 1)
    assert bound is not None
    assert bound.content_hash == incumbent_hash

    bindings = CmuxSurfaceBindings(database=database, events=events)
    incumbent = bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(SESSION_ID),
        profile_alias="max-a",
        ref=LEAD,
    )

    # Acknowledge the ORIGINAL assignment as the incumbent through the
    # real supported channel path -- exactly packet 4's repro -- before
    # any takeover exists.
    hub = _hub(database, bindings, tmp_path)
    await hub.publish_pending()
    event_id = _assignment_channel_event_id(
        database, packet.assignment_id, str(SESSION_ID)
    )
    ack = hub._acknowledge(
        str(SESSION_ID),
        {
            "event_id": event_id,
            "packet_id": packet.assignment_id,
            "session_id": str(SESSION_ID),
        },
    )
    assert ack == {"op": "ack_ok", "event_id": event_id}
    assert assignments.get(packet.assignment_id).state == "acknowledged"
    issue_row = database.execute(
        "SELECT state FROM admitted_issues WHERE issue_id = 'ENG-9'"
    ).fetchone()
    assert str(issue_row["state"]) == IssueState.IN_DEVELOPMENT.value

    record = handoffs.submit(_handoff_document("cell-demo"))
    replacement_session, replacement_profile = service.prepare_takeover(
        "cell-demo", record.handoff_id
    )
    assert replacement_session == REPLACEMENT_SESSION

    intent = bindings.record_intent(
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(replacement_session),
        profile_alias=replacement_profile,
    )
    staged = bindings.bind_intent(intent.intent_id, ref=FRESH)
    assert staged.state == "residual"

    return {
        "service": service,
        "handoffs": handoffs,
        "assignments": assignments,
        "leases": leases,
        "runner": runner,
        "bindings": bindings,
        "incumbent": incumbent,
        "staged": staged,
        "replacement_session": replacement_session,
        "replacement_profile": replacement_profile,
        "handoff_id": record.handoff_id,
        "assignment_id": packet.assignment_id,
        "worktree_lease_id": lease.lease_id,
        "binder": binder,
        "store": store,
        "incumbent_hash": incumbent_hash,
    }


def _freeze_replacement_package(
    database: Database,
    *,
    cell_id: str,
    session_id: str,
    content_hash: str,
    tmp_path: Path,
) -> None:
    from hermes_orchestrator.launch_packages import (
        FrozenReplacementPackages,
        LaunchPackagePreview,
    )

    FrozenReplacementPackages(database).freeze(
        cell_id=cell_id,
        session_id=session_id,
        project_key="demo",
        role="implementer",
        preview=LaunchPackagePreview(
            content_hash=content_hash,
            role="implementer",
            runtime="classic",
            model="classic",
            instructions_path=(
                tmp_path / "packages" / content_hash / "instructions.md"
            ),
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("change_package", [False, True])
async def test_replacement_acknowledges_recomposed_assignment_after_takeover(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    tmp_path: Path,
    change_package: bool,
) -> None:
    """Required tests (1) and (2, package half): a real classic
    dispatch with a real package/worktree packet, acknowledged by the
    incumbent, survives a staged takeover to a NEW profile/generation
    -- with the replacement's package either UNCHANGED or CHANGED from
    the incumbent's -- and the replacement's real supported channel
    acknowledgment succeeds for the SAME assignment id and worktree
    lease. A restart (fresh services over the same database) neither
    duplicates the assignment nor loses the replacement's authority.
    """

    ctx = await _prepare_package_bearing_takeover(
        database, queue, profiles, tmp_path
    )
    service = ctx["service"]
    assignments: LeadAssignments = ctx["assignments"]
    bindings = ctx["bindings"]
    staged = ctx["staged"]
    handoff_id = ctx["handoff_id"]
    assignment_id = ctx["assignment_id"]
    worktree_lease_id = ctx["worktree_lease_id"]
    replacement_session = ctx["replacement_session"]
    replacement_profile = ctx["replacement_profile"]
    store = ctx["store"]
    incumbent_hash = ctx["incumbent_hash"]

    if change_package:
        from hermes_orchestrator.role_packages import (
            RolePackageSource,
            resolve_snapshot,
        )

        replacement_source = RolePackageSource(
            package_id="implementer",
            role="implementer",
            instructions=(
                "# claude-lead.md (frozen replacement)\n\n"
                "Frozen replacement instructions.\n"
            ),
            required_skills=(),
            optional_skills=(),
            goal="",
            policy={},
            binding={"runtime": "classic", "model": "frozen-model"},
        )
        replacement_snapshot = resolve_snapshot(replacement_source)
        expected_hash = replacement_snapshot.content_hash
        assert expected_hash != incumbent_hash
        store.store(replacement_snapshot)
    else:
        expected_hash = incumbent_hash

    _freeze_replacement_package(
        database,
        cell_id="cell-demo",
        session_id=str(replacement_session),
        content_hash=expected_hash,
        tmp_path=tmp_path,
    )

    rotated = await service.rotate(
        "cell-demo", handoff_id, staged_binding_id=staged.binding_id
    )
    assert rotated.session_id == replacement_session

    worker_bindings = WorkerBindings(database, events=EventStore(database))
    worker_binding = worker_bindings.active_for_cell("cell-demo")
    assert worker_binding is not None
    assert worker_binding.generation != 1

    bound = store.bound("cell-demo", worker_binding.generation)
    assert bound is not None
    assert bound.content_hash == expected_hash

    # The recomposed packet: same identity, replacement's OWN
    # authority, fresh and undelivered.
    row = assignments.get(assignment_id)
    assert row.assignment_id == assignment_id
    assert row.session_id == str(replacement_session)
    assert row.cell_id == "cell-demo"
    assert row.issue_id == "ENG-9"
    assert row.worktree_lease_id == worktree_lease_id
    assert row.state == "published"
    assert row.acknowledged_at is None
    assert row.profile_alias == replacement_profile
    assert row.seat_generation == worker_binding.generation
    assert row.package_hash == expected_hash
    assert database.scalar("SELECT COUNT(*) FROM lead_assignments") == 1

    # The replacement's REAL supported channel acknowledgment succeeds
    # for the SAME assignment id and worktree.
    hub = _hub(database, bindings, tmp_path)
    await hub.publish_pending()
    event_id = _assignment_channel_event_id(
        database, assignment_id, str(replacement_session)
    )
    ack = hub._acknowledge(
        str(replacement_session),
        {
            "event_id": event_id,
            "packet_id": assignment_id,
            "session_id": str(replacement_session),
        },
    )
    assert ack == {"op": "ack_ok", "event_id": event_id}

    acknowledged = assignments.get(assignment_id)
    assert acknowledged.state == "acknowledged"
    assert acknowledged.session_id == str(replacement_session)
    assert acknowledged.worktree_lease_id == worktree_lease_id

    # Restart: fresh services over the SAME database must never
    # duplicate the assignment or lose the replacement's authority,
    # and a retried acknowledgment changes nothing further.
    assignments2 = LeadAssignments(database, events=EventStore(database))
    replay = assignments2.get(assignment_id)
    assert replay.profile_alias == replacement_profile
    assert replay.seat_generation == worker_binding.generation
    assert replay.package_hash == expected_hash
    assert replay.state == "acknowledged"
    assert (
        assignments2.acknowledge(assignment_id, session_id=str(replacement_session))
        is False
    )
    assert database.scalar("SELECT COUNT(*) FROM lead_assignments") == 1


@pytest.mark.asyncio
async def test_stale_incumbent_acknowledgment_is_refused_after_takeover(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    tmp_path: Path,
) -> None:
    """Required test (2, refusal half): once the transfer has rebound
    the assignment to the replacement, the retired incumbent's own
    session can no longer acknowledge it -- neither the supported
    ledger CAS nor the real channel transport recognizes it as the
    packet's bound session any more."""

    ctx = await _prepare_package_bearing_takeover(
        database, queue, profiles, tmp_path
    )
    service = ctx["service"]
    assignments: LeadAssignments = ctx["assignments"]
    bindings = ctx["bindings"]
    staged = ctx["staged"]
    handoff_id = ctx["handoff_id"]
    assignment_id = ctx["assignment_id"]
    replacement_session = ctx["replacement_session"]
    replacement_profile = ctx["replacement_profile"]
    incumbent_hash = ctx["incumbent_hash"]

    _freeze_replacement_package(
        database,
        cell_id="cell-demo",
        session_id=str(replacement_session),
        content_hash=incumbent_hash,
        tmp_path=tmp_path,
    )

    await service.rotate("cell-demo", handoff_id, staged_binding_id=staged.binding_id)

    # The supported ledger CAS refuses the incumbent's own stale
    # session outright: the packet no longer names it.
    assert (
        assignments.acknowledge(assignment_id, session_id=str(SESSION_ID)) is False
    )
    row = assignments.get(assignment_id)
    assert row.session_id == str(replacement_session)
    assert row.state == "published"

    # The real channel transport has nothing acknowledgeable for the
    # incumbent's session either -- no pending event was ever
    # published to it for this packet after the rebind.
    hub = _hub(database, bindings, tmp_path)
    refused = hub._acknowledge(
        str(SESSION_ID),
        {
            "event_id": "stale-event",
            "packet_id": assignment_id,
            "session_id": str(SESSION_ID),
        },
    )
    assert refused["op"] == "ack_refused"

    row_after = assignments.get(assignment_id)
    assert row_after.session_id == str(replacement_session)
    assert row_after.state == "published"
    assert row_after.profile_alias == replacement_profile


# --- INFRA-302 packet 3 correction: package binding and staged provider
# receipt attribution are now committed ATOMICALLY, inside the transfer
# transaction itself (``ProjectCellService._finalize_transfer``), instead
# of as separate writes after that transaction already committed the
# cell/worker/seat/permit/assignment transition. A failure at either step
# now rolls the WHOLE transfer back -- the incumbent stays authoritative,
# nothing partially transferred -- and a retry through the supported
# takeover flow (the same ``rotate(..., staged_binding_id=...)`` a real
# operator or daemon would call) completes it from scratch. -------------


@pytest.mark.asyncio
async def test_bind_failure_rolls_back_the_whole_transfer_and_retry_completes_it(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Required test (1): a crash injected at ``bind_seat_in`` (a valid
    stored frozen replacement package already exists) rolls the WHOLE
    transfer back -- the incumbent keeps the cell and its assignment,
    nothing is bound at the would-be generation, nothing is retired. A
    retry through the supported takeover flow (the SAME staged binding
    id) then finishes the exact generation/package binding and the
    replacement's real ChannelHub acknowledgment succeeds, without ever
    duplicating the assignment."""

    ctx = await _prepare_package_bearing_takeover(database, queue, profiles, tmp_path)
    service = ctx["service"]
    assignments: LeadAssignments = ctx["assignments"]
    bindings = ctx["bindings"]
    staged = ctx["staged"]
    handoff_id = ctx["handoff_id"]
    assignment_id = ctx["assignment_id"]
    replacement_session = ctx["replacement_session"]
    store = ctx["store"]
    incumbent_hash = ctx["incumbent_hash"]
    runner = ctx["runner"]

    _freeze_replacement_package(
        database,
        cell_id="cell-demo",
        session_id=str(replacement_session),
        content_hash=incumbent_hash,
        tmp_path=tmp_path,
    )

    original_bind_seat_in = SeatPackageBinder.bind_seat_in
    calls = {"count": 0}

    def _raising_once(self: SeatPackageBinder, connection: object, *args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("simulated crash at bind_seat_in")
        return original_bind_seat_in(self, connection, *args, **kwargs)

    monkeypatch.setattr(SeatPackageBinder, "bind_seat_in", _raising_once)

    with pytest.raises(RuntimeError):
        await service.rotate(
            "cell-demo", handoff_id, staged_binding_id=staged.binding_id
        )
    assert calls["count"] == 1

    # Nothing transferred: the incumbent still owns the cell and its
    # assignment; nothing bound at the would-be replacement generation;
    # nothing retired.
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(SESSION_ID)
    row = assignments.get(assignment_id)
    assert row.session_id == str(SESSION_ID)
    assert row.state == "acknowledged"
    assert store.bound("cell-demo", 2) is None
    assert runner.retired_sessions == []
    assert database.scalar("SELECT COUNT(*) FROM lead_assignments") == 1

    # A retry through the supported flow -- same handoff, same staged
    # binding id -- completes cleanly this time.
    rotated = await service.rotate(
        "cell-demo", handoff_id, staged_binding_id=staged.binding_id
    )
    assert rotated.session_id == replacement_session
    assert calls["count"] == 2

    worker_bindings = WorkerBindings(database, events=EventStore(database))
    worker_binding = worker_bindings.active_for_cell("cell-demo")
    assert worker_binding is not None

    bound = store.bound("cell-demo", worker_binding.generation)
    assert bound is not None
    assert bound.content_hash == incumbent_hash

    # The same assignment, never duplicated, and its real supported
    # channel acknowledgment now succeeds for the replacement.
    assert database.scalar("SELECT COUNT(*) FROM lead_assignments") == 1
    hub = _hub(database, bindings, tmp_path)
    await hub.publish_pending()
    event_id = _assignment_channel_event_id(
        database, assignment_id, str(replacement_session)
    )
    ack = hub._acknowledge(
        str(replacement_session),
        {
            "event_id": event_id,
            "packet_id": assignment_id,
            "session_id": str(replacement_session),
        },
    )
    assert ack == {"op": "ack_ok", "event_id": event_id}
    assert assignments.get(assignment_id).state == "acknowledged"
    assert runner.retired_sessions == [SESSION_ID]


@pytest.mark.asyncio
async def test_receipt_attribution_failure_rolls_back_and_retry_completes_it(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Required test (2): a crash injected between the seat-package
    binding and the staged provider-session receipt reattribution --
    both inside the SAME transfer transaction -- rolls the WHOLE
    transfer back exactly like a bind failure (nothing partially
    committed). A retry through the supported takeover flow then
    yields a receipt, model/hash, and bound package that all identify
    the committed replacement generation, idempotently on a further
    repeat, with the incumbent retired exactly once."""

    from hermes_orchestrator.provider_sessions import (
        STAGED_TAKEOVER_GENERATION,
        staged_takeover_seat_id,
    )

    events = EventStore(database)
    receipts = ProviderSessionReceipts(database, events)
    ctx = await _prepare_package_bearing_takeover(
        database, queue, profiles, tmp_path, provider_sessions=receipts
    )
    service = ctx["service"]
    bindings = ctx["bindings"]
    staged = ctx["staged"]
    handoff_id = ctx["handoff_id"]
    assignment_id = ctx["assignment_id"]
    replacement_session = ctx["replacement_session"]
    store = ctx["store"]
    incumbent_hash = ctx["incumbent_hash"]
    runner = ctx["runner"]

    _freeze_replacement_package(
        database,
        cell_id="cell-demo",
        session_id=str(replacement_session),
        content_hash=incumbent_hash,
        tmp_path=tmp_path,
    )

    # The real staged provider-session receipt a genuine staged launch's
    # own acknowledgement would have recorded, before this transfer
    # ever commits.
    receipts.record(
        role="implementer",
        seat_id=staged_takeover_seat_id("cell-demo", str(replacement_session)),
        generation=STAGED_TAKEOVER_GENERATION,
        runtime="classic",
        provider=None,
        model="classic",
        software_revision="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
        experiment_id="ordinary",
        variant_id="baseline",
        session_ref=str(replacement_session),
        transport="cmux_classic",
        content_hash=incumbent_hash,
        package_id="implementer",
        policy_hash="1" * 64,
        goal_sha256="2" * 64,
        instructions_sha256="3" * 64,
    )

    original_reattribute_staged_in = ProviderSessionReceipts.reattribute_staged_in
    calls = {"count": 0}

    def _raising_once(self: ProviderSessionReceipts, connection: object, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("simulated crash between bind and receipt")
        return original_reattribute_staged_in(self, connection, **kwargs)

    monkeypatch.setattr(
        ProviderSessionReceipts, "reattribute_staged_in", _raising_once
    )

    with pytest.raises(RuntimeError):
        await service.rotate(
            "cell-demo", handoff_id, staged_binding_id=staged.binding_id
        )
    assert calls["count"] == 1

    # Nothing committed: the incumbent still owns the cell, nothing
    # bound at the would-be generation, nothing retired.
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(SESSION_ID)
    assert store.bound("cell-demo", 2) is None
    assert runner.retired_sessions == []

    rotated = await service.rotate(
        "cell-demo", handoff_id, staged_binding_id=staged.binding_id
    )
    assert rotated.session_id == replacement_session
    assert calls["count"] == 2

    worker_bindings = WorkerBindings(database, events=EventStore(database))
    worker_binding = worker_bindings.active_for_cell("cell-demo")
    assert worker_binding is not None

    bound = store.bound("cell-demo", worker_binding.generation)
    assert bound is not None
    assert bound.content_hash == incumbent_hash

    [receipt] = receipts.for_seat("cell-demo", worker_binding.generation)
    assert receipt.content_hash == incumbent_hash
    assert receipt.model == "classic"
    assert receipt.session_ref == str(replacement_session)

    # Idempotent on a further repeat through the already-transferred
    # fast path -- no duplicate receipt, no second retirement.
    again = await service.rotate("cell-demo", handoff_id)
    assert again.session_id == replacement_session
    assert len(receipts.for_seat("cell-demo", worker_binding.generation)) == 1
    assert runner.retired_sessions == [SESSION_ID]

    # The replacement's real supported channel acknowledgment succeeds
    # for the same, never-duplicated assignment.
    hub = _hub(database, bindings, tmp_path)
    await hub.publish_pending()
    event_id = _assignment_channel_event_id(
        database, assignment_id, str(replacement_session)
    )
    ack = hub._acknowledge(
        str(replacement_session),
        {
            "event_id": event_id,
            "packet_id": assignment_id,
            "session_id": str(replacement_session),
        },
    )
    assert ack == {"op": "ack_ok", "event_id": event_id}
    assert database.scalar("SELECT COUNT(*) FROM lead_assignments") == 1
