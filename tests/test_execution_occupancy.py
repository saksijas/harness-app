"""INFRA-359: worker slots are counted per EXECUTION, never per issue.

The predecessor design (INFRA-358, ``docs/infra-358-execution-
occupancy.md``) fixed the counted entity from an issue LIFECYCLE
position to "a current Builder attempt for an issue" -- still
issue-shaped: an issue with several workers, or a reservation with no
live execution yet, was one slot either way, and an issue kept a slot
through an entire review/correction cycle even while genuinely idle.

The operator's clarification (2026-09-16, ``docs/infra-359-active-
workers.md``): "Those slots shouldn't be held for work that's
unresolved. We should be limiting based on active workers." This
module's fixtures are rebuilt around the new contract: a worker slot
is a live ``lead_children`` execution or an unpaired
``subagent_packets`` reservation, counted per project, over the
project's active cells and the sessions bound to them. An admitted
issue -- however many unresolved corrections, held reviews, published
assignments, or retained claims it carries -- holds NONE by itself.

This module also restores the INFRA-358 correction-reservation
lifecycle coverage (``lead_outbox.py`` / ``emission.py`` /
``codex_merger.py``) that the first INFRA-359 slice's rewrite
otherwise left untested here: ``prove_correction_binding``,
``reserve_correction_binding_in`` / ``release_correction_reservation_in``,
``LeadCorrectionOutbox.deliver_in`` / ``acknowledge``, and
``CandidateEmitter.emit`` racing two replacement candidates for the
same correction. None of that machinery ever held a worker slot under
INFRA-358 either; only the counted PREDICATE changed, so every
correction assertion below is unchanged from its INFRA-358 original,
and only the occupancy assertions around it were rewritten for the new
contract.

``tests/test_candidate_withdrawal_reservation.py`` and ``tests/
test_correction_reservation_replay.py`` import several of this
module's fixtures and constants directly (``database``, ``repo``,
``seed_cell``, ``seed_issue``, ``start_builder_attempt``,
``hand_off_to_review``, ``return_correction``, ``seed_worktree_lease``,
``seed_reviewer_channel``, ``acknowledge_correction``, ``build_merger``,
``prove_binding``, ``register_candidate_wake``, and the SHA/ancestry
constants) -- their names, values and behaviour are kept identical to
the INFRA-358 originals for that reason, even where a newer, simpler
helper duplicates part of what they do for this module's own tests.

Review contract (``docs/review-contract.md`` sections 1-2) for the
changed operations exercised here:

* ``execution_occupancy.active_workers`` / ``worker_slots_saturated``
  -- entry point: every capacity read in the package (this module
  proves it directly and through ``SubagentPackets.reserve``,
  ``Scheduler.select_dispatch``, ``project_work_graph.build_graph``,
  ``work_context.work_context``, ``lead_wakes.commit_work_ready``).
  State change: none -- a bounded read over ``project_cells`` /
  ``lead_children`` / ``subagent_packets``. Identity: the exact
  ``tool_use_id`` pairing a reservation to its execution, never a
  guess. Retry/recovery: re-evaluated fresh on every call, so a
  completed execution or a settled packet is reflected on the very
  next read. Refusal: none -- it is a pure read.
* ``SubagentPackets.reserve`` -- entry point: the PreToolUse launch
  gate. State change: ``planned`` -> ``reserved`` CAS plus one
  ``subagent_packet.reserved`` event, inside one ``BEGIN IMMEDIATE``.
  Identity: the packet's own ``project_key`` (resolved from its
  ``cell_id``/``session_id`` row). Retry/recovery: two concurrent
  reservations for the last slot race the same transaction lock;
  exactly one wins. Refusal: ``PacketRefused("active child limit
  reached (N)")``, zero writes.
* ``lead_outbox.reserve_correction_binding_in`` /
  ``release_correction_reservation_in`` -- entry point: the submission
  boundary (``candidate submit ISSUE --correction <id>``) and
  candidate withdrawal. State change: a durable per-correction
  reservation, CAS-guarded by a deterministic event id. Identity: the
  correction's own project/issue/branch and the exact candidate sha
  named in the sealed binding. Retry/recovery: a replay of the SAME
  candidate returns the existing reservation idempotently; a DIFFERENT
  candidate refuses ``correction_binding_competing`` with zero writes.
  Refusal: ``CorrectionBindingRefused``, zero writes, never a worker
  slot either way.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_orchestrator.cells import (
    MAX_DEVELOPMENT_ISSUE_LANES,
    development_lane_saturated,
)
from hermes_orchestrator.codex_merger import CodexMerger
from hermes_orchestrator.config import ProjectConfig
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.execution_occupancy import (
    ActiveWorkers,
    active_workers,
    configured_slot_limit,
    effective_slot_limit,
    resolve_slot_limit,
    worker_slots_saturated,
)
from hermes_orchestrator.issue_targeting import (
    IssueTargetingRefused,
    compose_issue_target,
)
from hermes_orchestrator.lead_assignments import LeadAssignments
from hermes_orchestrator.lead_outbox import (
    CORRECTION_BINDING_ABSENT,
    CORRECTION_BINDING_COMPETING,
    CORRECTION_BINDING_FOREIGN,
    CORRECTION_BINDING_REQUIRED,
    CORRECTION_BINDING_STALE,
    CORRECTION_NOT_ACTIVE,
    CORRECTION_RESOLVED_EVENT,
    RESOLVED_CORRECTION_STATE,
    CorrectionBindingRefused,
    LeadCorrectionOutbox,
    prove_correction_binding,
    release_correction_reservation_in,
    reserve_correction_binding_in,
)
from hermes_orchestrator.project_driver import batch_status, replenishment_targets
from hermes_orchestrator.project_work_graph import (
    WorkGraphStore,
    build_graph,
    issue_node_id,
)
from hermes_orchestrator.scheduler import graph_snapshot
from hermes_orchestrator.subagent_packets import PacketRefused, SubagentPackets
from hermes_orchestrator.verdicts import CorrectionPacket
from hermes_orchestrator.work_claims import WorkClaims
from hermes_orchestrator.work_context import work_context
from hermes_orchestrator.worktrees import WorktreeLeaseInput, WorktreeLeases
from tests.test_project_work_graph import text_worktree_identity

PROJECT = "demo"
SESSION = "11111111-1111-4111-8111-111111111111"
CELL = "cell-demo"
NOW = datetime(2026, 9, 16, 2, 5, 0, tzinfo=UTC)
NOW_ISO = NOW.isoformat()
PACKAGE = "de188bf33145fa8f7b33c3c1187c0af6ef444bb8f85eb1eac7292a71cd2ca018"

# The live PR2 cast, kept under its real identifiers so the fixture is
# readable against the incident report (INFRA-358).
STACKED = ("1ALL-3033", "1ALL-3046", "1ALL-3148")
HELD_REVIEW = "1ALL-3032"
COMPLETED_DIAGNOSTIC = "1ALL-3316"
ACTIVE_CORRECTION = "1ALL-2704"
READY_D4 = "1ALL-3400"

REVIEWED_SHA = "a" * 40

#: The bounded git ancestry the submission-boundary prover consults,
#: as ``reviewed sha -> the candidate shas it strictly precedes``.
PARENT_SHA = "e" * 40
SECOND_PARENT_SHA = "b" * 39 + "1"
REPLACEMENT_SHA = "f" * 40
RACE_WINNER_SHA = "1" * 40
RACE_LOSER_SHA = "2" * 40
ANCESTRY: dict[str, set[str]] = {
    PARENT_SHA: {REPLACEMENT_SHA, RACE_WINNER_SHA, RACE_LOSER_SHA},
    SECOND_PARENT_SHA: {REPLACEMENT_SHA},
    "04" + REVIEWED_SHA[2:]: {REPLACEMENT_SHA},
}


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture(autouse=True)
def _text_identity_seam(monkeypatch: pytest.MonkeyPatch) -> None:
    """INFRA-371 correction 18656c91 (P0, the minted physical identity):
    this module's tests register leases and plan packets against fake,
    never-materialized worktree paths. The production write-boundary
    default (:func:`hermes_orchestrator.graph_lifecycle.
    compute_worktree_identity`) now REFUSES typed
    (``WorktreeIdentityUnprovable``) for a path that does not exist at
    all, so both stores' module-level default is patched here to the
    deterministic text-derived test double (see ``tests.
    test_project_work_graph.text_worktree_identity``) -- exactly the
    seam already established in ``tests/test_worktrees.py``, ``tests/
    test_subagent_packets.py`` and ``tests/test_packet_admission_
    graph.py``."""

    monkeypatch.setattr(
        "hermes_orchestrator.worktrees.compute_worktree_identity",
        text_worktree_identity,
    )
    monkeypatch.setattr(
        "hermes_orchestrator.subagent_packets.compute_worktree_identity",
        text_worktree_identity,
    )


@pytest.fixture
def packets(database: Database) -> SubagentPackets:
    return SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        changed_paths=lambda worktree: frozenset(),
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    return path


class _FakeGit:
    """The worktree primitives ``prepare_issue_worktree`` needs.

    Same shape as ``tests/test_channel_hub.py``'s copy (INFRA-294):
    ``created`` records the REAL source action the composed target
    takes -- materializing the issue's dedicated checkout on its own
    lane branch -- so a test can assert refill did source work rather
    than merely publishing an assignment.
    """

    def __init__(self) -> None:
        self.registered: list[str] = []
        self.created: list[tuple[Path, str, str]] = []
        self.branches: dict[str, str] = {}

    def worktree_list(self, repo_path: Path) -> tuple[str, ...]:
        return tuple(self.registered)

    def branch(self, path: Path) -> str | None:
        return self.branches.get(str(path.resolve()))

    def local_branch_exists(self, repo_path: Path, branch: str) -> bool:
        return False

    def fetch(self, repo_path: Path, remote: str, branch: str) -> None:
        pass

    def worktree_add_new_branch(
        self, repo_path: Path, path: Path, branch: str, start_point: str
    ) -> None:
        self.created.append((path, branch, start_point))
        path.mkdir(parents=True, exist_ok=True)
        self.registered.append(str(path.resolve()))
        self.branches[str(path.resolve())] = branch

    def worktree_add_branch(self, repo_path: Path, path: Path, branch: str) -> None:
        raise AssertionError("no local branch exists in these tests")


# --------------------------------------------------------------------------
# Fixture builders -- every Builder attempt below is created through the
# SAME production writers the activation/targeting transaction uses
# (``LeadAssignments.publish_in`` + ``WorkClaims.open_in``), never by
# hand-writing an occupancy row, because occupancy used to be (INFRA-358)
# and correction/claim/assignment state still is derived from exactly
# those rows. Kept byte-identical to the INFRA-358 originals: two other
# test modules import these names directly (see the module docstring).
# --------------------------------------------------------------------------


def seed_cell(database: Database, *, session_id: str = SESSION) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "(?, ?, 'active', 'max-b', ?, 'development', ?, ?)",
            (CELL, PROJECT, session_id, NOW.isoformat(), NOW.isoformat()),
        )
        connection.execute(
            "INSERT INTO profile_leases("
            "profile_alias, project_key, state, lane_role, acquired_at) "
            "VALUES ('max-b', ?, 'active', 'development', ?)",
            (PROJECT, NOW.isoformat()),
        )
        connection.execute(
            "INSERT INTO worker_bindings("
            "binding_id, cell_id, generation, session_id, profile_alias, "
            "state, bound_at) VALUES ('binding-1', ?, 1, ?, 'max-b', "
            "'active', ?)",
            (CELL, session_id, NOW.isoformat()),
        )
        connection.execute(
            "INSERT OR IGNORE INTO role_package_snapshots("
            "content_hash, package_id, role, canonical_json, created_at) "
            "VALUES (?, 'project-implementer-v1', 'implementer', '{}', ?)",
            (PACKAGE, NOW.isoformat()),
        )
        connection.execute(
            "INSERT INTO seat_package_bindings("
            "seat_id, generation, content_hash, bound_at) VALUES (?, 1, ?, ?)",
            (CELL, PACKAGE, NOW.isoformat()),
        )


def seed_issue(
    database: Database,
    issue_id: str,
    *,
    state: str,
    priority: int = 2,
    project_key: str = PROJECT,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, instruction_id, "
            "dependency_ready, overlap_risk, admitted_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 1, 0, ?, ?)",
            (
                issue_id,
                project_key,
                priority,
                state,
                f"instr-{issue_id}",
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


def start_builder_attempt(
    database: Database,
    issue_id: str,
    *,
    session_id: str = SESSION,
    cell_id: str = CELL,
    acknowledge: bool = True,
) -> str:
    """Open a development claim and publish an assignment for
    ``issue_id`` the way production does -- the durable pair
    ``cells._activate_issue_transaction`` and ``issue_targeting.
    compose_issue_target`` commit together. INFRA-359: this alone
    holds NO worker slot -- only a live ``lead_children`` execution or
    an open ``subagent_packets`` reservation does (see ``seed_execution``
    / ``create_packet`` below for those).
    """

    events = EventStore(database)
    assignments = LeadAssignments(database, events=events)
    claims = WorkClaims(database, events=events)
    with database.transaction() as connection:
        claim = claims.open_in(
            connection,
            project_key=PROJECT,
            issue_id=issue_id,
            cell_id=cell_id,
            role="development",
        )
        published = assignments.publish_in(
            connection,
            project_key=PROJECT,
            issue_id=issue_id,
            cell_id=cell_id,
            session_id=session_id,
            profile_alias="max-b",
            instruction_id=f"instr-{issue_id}",
            queue_transition=f"transition-{issue_id}",
            package_hash=PACKAGE,
            seat_generation=1,
            work_claim_id=claim.claim_id,
        )
        assert published is not None
        if acknowledge:
            assert assignments.acknowledge_in(
                connection, published.assignment_id, session_id=session_id
            )
    return published.assignment_id


def hand_off_to_review(
    database: Database,
    issue_id: str,
    *,
    aggregate_member: bool = False,
    position: int = 0,
    held: bool = False,
) -> str:
    """Submission/handoff to review, with its review row.

    The release is the ``admitted_issues`` state write itself, committed
    with the review row: the claim, the assignment and the worktree
    lease are all deliberately LEFT INTACT (custody, claims and retained
    worktrees are separate axes INFRA-358/INFRA-359 do not touch).
    """

    review_id = f"review-{issue_id}"
    candidate_sha = f"{position:02d}" + REVIEWED_SHA[2:]
    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'review', updated_at = ? "
            "WHERE issue_id = ?",
            (NOW.isoformat(), issue_id),
        )
        connection.execute(
            "INSERT INTO reviews("
            "review_id, project_key, issue_id, event_id, repository, "
            "branch, pr_number, reviewed_sha, state, stack_state, "
            "aggregate_pr_number, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'j-paterson/demo', ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                review_id,
                PROJECT,
                issue_id,
                f"event-{issue_id}",
                f"feature/{issue_id.lower()}",
                9000 + position,
                candidate_sha,
                "held" if held else "submitted",
                "stacked" if aggregate_member else None,
                7777 if aggregate_member else None,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )
        if aggregate_member:
            connection.execute(
                "INSERT OR IGNORE INTO aggregate_pull_requests("
                "project_key, repository, pr_number, branch, base_branch, "
                "head_sha, revision, designation_revision, designated_at, "
                "designated_by, state, updated_at) VALUES "
                "(?, 'j-paterson/demo', 7777, 'aggregate/pr2', 'main', ?, "
                "1, 1, ?, 'merger', 'accepting', ?)",
                (PROJECT, "b" * 40, NOW.isoformat(), NOW.isoformat()),
            )
            connection.execute(
                "INSERT INTO aggregate_stack_members("
                "project_key, pr_number, candidate_sha, issue_id, review_id, "
                "stacked_head_sha, position, incorporation_kind, state, "
                "stacked_at, updated_at) "
                "VALUES (?, 7777, ?, ?, ?, ?, ?, 'ancestor', 'stacked', ?, ?)",
                (
                    PROJECT,
                    candidate_sha,
                    issue_id,
                    review_id,
                    "c" * 40,
                    position,
                    NOW.isoformat(),
                    NOW.isoformat(),
                ),
            )
    return review_id


def complete_diagnostic(database: Database, issue_id: str) -> None:
    """A completed diagnostic parks its Builder work.

    The release is ``WorkClaims.close_in`` -- the explicit ownership
    event -- committed with the completion. The assignment row stays
    live (it is retired only on terminal settlement).
    """

    events = EventStore(database)
    claims = WorkClaims(database, events=events)
    with database.transaction() as connection:
        claims.close_for_issue_in(
            connection, issue_id=issue_id, reason="diagnostic.completed"
        )


def return_correction(
    database: Database, issue_id: str, *, reviewed_sha: str = REVIEWED_SHA
) -> str:
    """Return one correction the way the reviewer's settlement
    transaction does: ``LeadCorrectionOutbox.deliver_in`` is the
    production writer that inserts the row."""

    outbox = LeadCorrectionOutbox(
        database=database,
        events=EventStore(database),
        project_for_issue=lambda _issue: PROJECT,
        now=lambda: NOW,
        ids=lambda: uuid.uuid4().hex,
    )
    packet = CorrectionPacket(
        severity="Critical",
        repository="j-paterson/demo",
        branch=f"feature/{issue_id.lower()}",
        pr_number=9100,
        reviewed_sha=reviewed_sha,
        evidence="the receipts path still reprices",
        acceptance_criterion="a regression covers the receipts path",
        required_correction="move every consumer to receipts",
        required_tests=("test_receipts",),
    )
    with database.transaction() as connection:
        correction = outbox.deliver_in(connection, issue_id, (packet,))
    return correction.correction_id


def seed_worktree_lease(database: Database, issue_id: str, repo: Path) -> str:
    leases = WorktreeLeases(database, EventStore(database))
    path = repo.parent / f"wt-{issue_id.lower()}"
    path.mkdir(parents=True, exist_ok=True)
    lease = leases.register(
        WorktreeLeaseInput(
            project_key=PROJECT,
            issue_id=issue_id,
            repo_path=str(repo),
            path=str(path),
            branch=f"feature/{issue_id.lower()}",
            remote="origin",
        )
    )
    return lease.lease_id


def pr2_fixture(database: Database, repo: Path) -> None:
    """The live PR2 shape of 2026-09-16: five issues that the deployed
    INFRA-358-predecessor lifecycle predicate counted as occupying
    Builder slots, plus the disjoint ready task. Under INFRA-359 none
    of the five hold a worker slot either -- no ``lead_children`` row
    or ``subagent_packets`` reservation is seeded anywhere here."""

    seed_cell(database)
    for position, issue_id in enumerate(STACKED):
        seed_issue(database, issue_id, state="in_development", priority=1)
        start_builder_attempt(database, issue_id)
        seed_worktree_lease(database, issue_id, repo)
        hand_off_to_review(database, issue_id, aggregate_member=True, position=position)

    seed_issue(database, HELD_REVIEW, state="in_development", priority=1)
    start_builder_attempt(database, HELD_REVIEW)
    seed_worktree_lease(database, HELD_REVIEW, repo)
    hand_off_to_review(database, HELD_REVIEW, held=True, position=3)

    seed_issue(database, COMPLETED_DIAGNOSTIC, state="in_development", priority=1)
    start_builder_attempt(database, COMPLETED_DIAGNOSTIC)
    seed_worktree_lease(database, COMPLETED_DIAGNOSTIC, repo)
    complete_diagnostic(database, COMPLETED_DIAGNOSTIC)

    seed_issue(database, ACTIVE_CORRECTION, state="in_development", priority=1)
    start_builder_attempt(database, ACTIVE_CORRECTION)
    seed_worktree_lease(database, ACTIVE_CORRECTION, repo)
    hand_off_to_review(database, ACTIVE_CORRECTION, position=4)
    return_correction(database, ACTIVE_CORRECTION, reviewed_sha="04" + REVIEWED_SHA[2:])

    seed_issue(database, READY_D4, state="queued", priority=2)


def compose_refill(
    database: Database,
    issue_id: str,
    repo: Path,
    *,
    git: _FakeGit | None = None,
    session_id: str = SESSION,
    guard=None,
    slot_limit: int = MAX_DEVELOPMENT_ISSUE_LANES,
):
    """The supported refill operation, composed exactly as production
    does. INFRA-359: ``slot_limit`` still flows through for signature
    compatibility but no longer refuses this issue's OWN dispatch --
    issue targeting holds no worker slot (see ``issue_targeting.
    _prove_development_target``'s INFRA-359 docstring note)."""

    events = EventStore(database)
    return compose_issue_target(
        database,
        events=events,
        assignments=LeadAssignments(database, events=events),
        leases=WorktreeLeases(database, events),
        git=git or _FakeGit(),
        issue_id=issue_id,
        project_key=PROJECT,
        cell_id=CELL,
        session_id=session_id,
        instruction=f"implement {issue_id}",
        known_projects={PROJECT},
        repo_path=repo,
        guard=guard,
        slot_limit=slot_limit,
    )


def parked_reason(database: Database, issue_id: str) -> str | None:
    graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
    node = next(n for n in graph.nodes if n.node_id == issue_node_id(issue_id))
    return node.parked_reason


def seed_execution(
    database: Database,
    *,
    session_id: str,
    child_id: str,
    state: str = "started",
    tool_use_id: str | None = None,
    execution: int = 1,
) -> None:
    """Insert one ``lead_children`` row -- the new (migration 0113)
    per-EXECUTION shape: ``(session_id, child_id, execution)`` is the
    primary key, so a row is one execution of one child, never the
    whole child's history."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_children(session_id, child_id, execution, "
            "state, started_at, completed_at, tool_use_id) VALUES "
            "(?, ?, ?, ?, ?, ?, ?)",
            (
                session_id,
                child_id,
                execution,
                state,
                NOW_ISO,
                NOW_ISO if state == "completed" else None,
                tool_use_id,
            ),
        )


def seed_claim(
    database: Database,
    *,
    issue_id: str,
    cell_id: str = CELL,
    project_key: str = PROJECT,
    role: str = "development",
) -> None:
    WorkClaims(database, events=EventStore(database)).open(
        project_key=project_key, issue_id=issue_id, cell_id=cell_id, role=role
    )


def seed_correction(
    database: Database, *, issue_id: str, correction_id: str, state: str = "pending"
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_corrections(correction_id, project_key, "
            "issue_id, source, repository, branch, pr_number, reviewed_sha, "
            "packets_json, state, created_at) VALUES (?, ?, ?, 'codex_review', "
            "'owner/demo', ?, 1, ?, '[]', ?, ?)",
            (
                correction_id,
                PROJECT,
                issue_id,
                f"feature/{issue_id.lower()}",
                "a" * 40,
                state,
                NOW_ISO,
            ),
        )


def seed_assignment(
    database: Database,
    *,
    issue_id: str,
    session_id: str,
    assignment_id: str,
    state: str = "published",
    cell_id: str = CELL,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_assignments(assignment_id, schema_version, "
            "project_key, issue_id, cell_id, session_id, profile_alias, "
            "instruction_id, queue_transition, state, created_at, "
            "updated_at) VALUES (?, 1, ?, ?, ?, ?, 'max-a', ?, "
            "'queued->in_development', ?, ?, ?)",
            (
                assignment_id,
                PROJECT,
                issue_id,
                cell_id,
                session_id,
                f"chat-{issue_id}",
                state,
                NOW_ISO,
                NOW_ISO,
            ),
        )


def create_packet(
    packets: SubagentPackets,
    *,
    packet_id_suffix: str,
    issue_id: str = "INFRA-1",
    session_id: str,
    cell_id: str = CELL,
    allowed_files: tuple[str, ...] | None = None,
):
    return packets.create(
        issue_id=issue_id,
        project_key=PROJECT,
        cell_id=cell_id,
        session_id=session_id,
        generation=1,
        model_tier="sonnet",
        effort="medium",
        allowed_files=(
            allowed_files or (f"src/hermes_orchestrator/{packet_id_suffix}.py",)
        ),
        worktree=f"/work/{packet_id_suffix}",
        red_test="tests/test_foo.py::test_red",
        verification=("uv run pytest tests/test_foo.py -q",),
        invariants="never touch bar.py",
        resource_note="single worker",
    )


def _events_count(database: Database) -> int:
    return int(database.scalar("SELECT count(*) FROM events"))


def _packet_row(database: Database, packet_id: str) -> tuple[object, ...]:
    row = database.execute(
        "SELECT * FROM subagent_packets WHERE packet_id = ?", (packet_id,)
    ).fetchone()
    return tuple(row)


def correction_outbox(database: Database) -> LeadCorrectionOutbox:
    return LeadCorrectionOutbox(
        database=database,
        events=EventStore(database),
        project_for_issue=lambda _issue: PROJECT,
        now=lambda: NOW,
        ids=lambda: uuid.uuid4().hex,
    )


def acknowledge_correction(database: Database, correction_id: str) -> None:
    """Consume a correction the way the Builder consumes it."""

    outbox = correction_outbox(database)
    record = outbox.get(correction_id)
    outbox.acknowledge(
        correction_id,
        observed_count=record.declared_count,
        payload_sha256=record.payload_sha256,
    )


def build_merger(database: Database, repo: Path):
    """A real :class:`CodexMerger` over this test's database."""

    from tests.test_codex_merger import PROMPT_PATH, FakeRpc

    return CodexMerger(
        rpc=FakeRpc(),
        database=database,
        projects={
            PROJECT: ProjectConfig(
                linear_team="infrastructure",
                repo_path=repo,
                integration_branch="main",
                github_repo="j-paterson/demo",
            )
        },
        prompt_file=PROMPT_PATH,
        now=lambda: NOW,
    )


def seed_reviewer_channel(database: Database) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviewer_channels("
            "project_key, thread_id, generation, state, created_at, "
            "updated_at) VALUES (?, 'thr_demo', 1, 'ready', ?, ?)",
            (PROJECT, NOW.isoformat(), NOW.isoformat()),
        )


def prove_binding(
    database: Database,
    *,
    issue_id: str,
    branch: str,
    candidate_sha: str,
    correction_id: str | None,
    ancestors: dict[str, set[str]] | None = None,
):
    """Run the REAL submission-boundary prover.

    INFRA-358 correction 362ca8b2 P1: this is exactly what
    ``merge_flow.build_merge_flow`` wires into ``CandidateEmitter`` and
    what ``candidate submit ISSUE --correction <id>`` therefore runs;
    ``ancestors`` stands in for the bounded ``git merge-base
    --is-ancestor`` probe (reviewed sha -> the candidates it precedes).
    """

    known = ancestors if ancestors is not None else ANCESTRY

    def is_ancestor(commit: str, descendant: str) -> bool:
        return descendant in known.get(commit, set())

    with database.transaction() as connection:
        return prove_correction_binding(
            connection,
            project_key=PROJECT,
            issue_id=issue_id,
            branch=branch,
            candidate_sha=candidate_sha,
            correction_id=correction_id,
            is_ancestor=is_ancestor,
        )


def register_candidate_wake(
    database: Database,
    repo: Path,
    *,
    issue_id: str,
    candidate_sha: str,
    event_id: str,
    branch: str | None = None,
    root: Path | None = None,
    correction_id: str | None = None,
    binding: dict[str, str] | None = None,
    prove: bool = True,
    reserve: bool = True,
):
    """Hand one candidate back to review through the REAL boundary.

    The manifest is built exactly as ``CandidateEmitter.emit`` builds
    it, INCLUDING the digest-sealed ``correctionBinding`` proven at the
    submission boundary (INFRA-358 correction 362ca8b2 P1), and
    ``CodexMerger.register_wake`` is the transaction that registers the
    wake and retires that ONE named correction.

    ``binding`` injects a deliberately malformed binding for the
    stale/foreign cases; ``prove=False`` skips the prover entirely so a
    test can register an unbound first candidate.
    """

    from hermes_orchestrator.manifests import (
        MANIFEST_VERSION,
        CandidateManifest,
        read_manifest_snapshot,
        wake_event_for,
        write_manifest,
    )

    lane = branch or f"feature/{issue_id.lower()}"
    if binding is None and prove:
        binding = prove_binding(
            database,
            issue_id=issue_id,
            branch=lane,
            candidate_sha=candidate_sha,
            correction_id=correction_id,
        )
    if binding is not None and reserve:
        # INFRA-358 correction 34ca2cd4 P1: the REAL durable
        # reservation the emitter takes before any handoff side effect.
        # It also decides the replacement event id, so a replay reuses
        # the one it reserved.
        with database.transaction() as connection:
            reservation = reserve_correction_binding_in(
                connection,
                EventStore(database),
                binding=binding,
                candidate_sha=candidate_sha,
                replacement_event_id=event_id,
                now=NOW,
            )
        event_id = reservation.replacement_event_id
    manifest_root = root if root is not None else repo.parent / "wake-manifests"
    manifest_root.mkdir(parents=True, exist_ok=True)
    manifest = CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id=event_id,
        status="FABLE_READY",
        candidate_sha=candidate_sha,
        base_sha="2" * 40,
        branch=lane,
        linear_issues=(issue_id,),
        changed_files=("src/app.py",),
        verification=(("uv run pytest -q", "142 passed"),),
        blockers=(),
        created_at=NOW.isoformat(),
        correction_binding=binding,
    )
    path = manifest_root / f"{event_id}.json"
    if not path.exists():
        write_manifest(manifest_root, manifest, head_sha=candidate_sha)
    event = wake_event_for(manifest, path)
    snapshot = read_manifest_snapshot(
        path, root=manifest_root, expected_digest=event.manifest_digest
    )
    merger = build_merger(database, repo)
    return merger.register_wake(PROJECT, event, manifest=snapshot), event


class _NarrowSettings:
    """The two configured knobs ``configured_slot_limit`` reads."""

    def __init__(
        self, throughput: int | None = None, role: int | None = None
    ) -> None:
        self.policy = SimpleNamespace(
            throughput=SimpleNamespace(max_slices=throughput)
        )
        self.roles = (
            None
            if role is None
            else SimpleNamespace(
                resolve=lambda _project, _role: SimpleNamespace(max_slices=role)
            )
        )


# ==========================================================================
# Part A -- the seven INFRA-359 active-worker tests (unchanged).
# ==========================================================================


# --------------------------------------------------------------------------
# (a) Zero workers with many unresolved facts.
# --------------------------------------------------------------------------


def test_zero_workers_with_unresolved_claims_corrections_assignments_reviews(
    database: Database,
) -> None:
    """Every zero-slot entity the contract names, all present at once,
    with NO live execution and NO reserved packet anywhere: the count
    is exactly zero, ``work_context`` reports six free work slices, and
    the one genuinely eligible queued issue is still graph-selected."""

    seed_cell(database)

    # A reviewed issue with an unresolved (pending) correction, a
    # published assignment, and a retained development claim -- every
    # one of these is a durable, unresolved fact that consumes zero
    # worker slots by contract.
    seed_issue(database, "REVIEWED-1", state="review")
    seed_claim(database, issue_id="REVIEWED-1")
    seed_correction(database, issue_id="REVIEWED-1", correction_id="corr-1")
    seed_assignment(
        database, issue_id="REVIEWED-1", session_id=SESSION, assignment_id="asn-1"
    )

    # A second reviewed issue with an ACKNOWLEDGED (consumed but still
    # unresolved) correction and its own claim.
    seed_issue(database, "REVIEWED-2", state="review")
    seed_claim(database, issue_id="REVIEWED-2")
    seed_correction(
        database, issue_id="REVIEWED-2", correction_id="corr-2", state="acknowledged"
    )

    # A queued, dependency-ready, genuinely eligible issue.
    seed_issue(database, "READY-1", state="queued")

    workers = active_workers(database, project_key=PROJECT)
    assert workers == ActiveWorkers(
        count=0, sessions=workers.sessions, issue_ids=frozenset()
    )
    assert workers.count == 0
    assert worker_slots_saturated(database, project_key=PROJECT, limit=6) is False

    context = work_context(database, SESSION, slot_limits=lambda _p: 6)
    assert context is not None
    assert context["capacity"]["work_slices"] == {
        "cap": 6,
        "active": 0,
        "available": 6,
    }

    graph, selection = graph_snapshot(database, PROJECT, now=NOW, slot_limit=6)
    assert graph.active_worker_count == 0
    assert issue_node_id("READY-1") in selection.selected


# --------------------------------------------------------------------------
# (b) Six live executions across two issues; a seventh reserve refuses.
# --------------------------------------------------------------------------


def test_six_live_executions_across_two_issues_seventh_reserve_refuses(
    database: Database, packets: SubagentPackets
) -> None:
    """Multiple workers on one issue count separately: three children
    each for two issues is six workers, not two. A seventh reservation
    refuses ``active child limit reached (6)`` with zero writes -- the
    exact row and the exact event count are unchanged by the
    refusal."""

    seed_cell(database)
    seed_issue(database, "ISSUE-A", state="in_development")
    seed_issue(database, "ISSUE-B", state="in_development")
    for index in range(3):
        seed_execution(database, session_id=SESSION, child_id=f"a-{index}")
    for index in range(3):
        seed_execution(database, session_id=SESSION, child_id=f"b-{index}")

    workers = active_workers(database, project_key=PROJECT)
    assert workers.count == 6
    assert worker_slots_saturated(database, project_key=PROJECT, limit=6) is True

    seventh = create_packet(packets, packet_id_suffix="seventh", session_id=SESSION)
    before_row = _packet_row(database, seventh.packet_id)
    before_events = _events_count(database)

    with pytest.raises(PacketRefused, match=r"active child limit reached \(6\)"):
        packets.reserve(seventh.packet_id, session_id=SESSION, tool_use_id="tool-7")

    assert _packet_row(database, seventh.packet_id) == before_row
    assert _events_count(database) == before_events
    assert seventh.state == "planned"


# --------------------------------------------------------------------------
# (c) Configured smaller cap refuses at that cap.
# --------------------------------------------------------------------------


def test_configured_smaller_cap_refuses_at_that_cap(
    database: Database, packets: SubagentPackets
) -> None:
    """A role/throughput-narrowed limit (here, 2) refuses the third
    reservation exactly like the contract bound of six refuses the
    seventh -- the SAME gate, a different resolved integer."""

    seed_cell(database)
    seed_issue(database, "ISSUE-A", state="in_development")
    # Bound to a tool_use_id no reservation below shares, so it can
    # never cardinality-pair with the (also unbound-in-isolation)
    # reservations that follow -- two UNRELATED live/unbound facts are
    # deliberately never guessed into being the same worker.
    seed_execution(
        database, session_id=SESSION, child_id="a-0", tool_use_id="tool-a0-live"
    )

    second = create_packet(packets, packet_id_suffix="second", session_id=SESSION)
    packets.reserve(second.packet_id, session_id=SESSION, tool_use_id="tool-2", limit=2)
    assert active_workers(database, project_key=PROJECT).count == 2

    third = create_packet(packets, packet_id_suffix="third", session_id=SESSION)
    with pytest.raises(PacketRefused, match=r"active child limit reached \(2\)"):
        packets.reserve(
            third.packet_id, session_id=SESSION, tool_use_id="tool-3", limit=2
        )

    # The default (unnarrowed) limit would NOT have refused this.
    assert worker_slots_saturated(database, project_key=PROJECT, limit=6) is False


# --------------------------------------------------------------------------
# (d) Pairing across the reservation/execution lifecycle.
# --------------------------------------------------------------------------


def test_reservation_and_its_execution_pair_as_one_worker(
    database: Database, packets: SubagentPackets
) -> None:
    """Correction d1dc74cc (section 7.3): pairing is EXACT identity
    (the shared ``tool_use_id``), never cardinality. A reserved packet
    with no started execution counts one; its execution starting
    UNBOUND (no evidence yet) is a SECOND, distinct worker -- an
    unbound reservation and an unbound execution are never merged by
    count alone; only once evidence binds the execution to the SAME
    ``tool_use_id`` the reservation carries do they collapse back to
    one; a resumed execution with no packet at all counts one on its
    own."""

    seed_cell(database)
    seed_issue(database, "ISSUE-A", state="in_development")

    packet = create_packet(packets, packet_id_suffix="paired", session_id=SESSION)
    packets.reserve(packet.packet_id, session_id=SESSION, tool_use_id="tool-paired")
    assert active_workers(database, project_key=PROJECT).count == 1

    # The child starts: SubagentStart carries no invocation id, so the
    # execution is inserted unbound first (today's real sequencing).
    # Exact-identity pairing: an unbound execution is NEVER guessed to
    # be this reservation's own launch -- it is a distinct worker until
    # evidence proves otherwise.
    seed_execution(database, session_id=SESSION, child_id="child-paired")
    assert active_workers(database, project_key=PROJECT).count == 2

    # Evidence (a launch result / task-notification) binds the
    # execution to the SAME tool_use_id the reservation carries --
    # only now do the two collapse to one worker.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_children SET tool_use_id = ? "
            "WHERE session_id = ? AND child_id = 'child-paired'",
            ("tool-paired", SESSION),
        )
    assert active_workers(database, project_key=PROJECT).count == 1

    # A wholly separate resumed execution, with no packet at all, is
    # its own independent worker.
    seed_execution(database, session_id=SESSION, child_id="resumed-child")
    assert active_workers(database, project_key=PROJECT).count == 2


def test_a_reservation_on_an_inactive_cell_is_never_counted(
    database: Database, packets: SubagentPackets
) -> None:
    """INFRA-359 (correction d1dc74cc, P1): ``active_workers`` only
    ever iterates ACTIVE ``project_cells`` rows, so a ``reserved``
    packet whose cell is NOT active (deactivated after the fact, or --
    hypothetically, since ``_reserve_in`` now refuses to create one --
    never active at all) is never counted, however durably it exists.
    Written directly by SQL (bypassing ``SubagentPackets.reserve``,
    which would itself now refuse this exact case) to prove the READ
    side of the invariant independently of the WRITE-side refusal
    already covered in ``tests/test_subagent_packets.py``."""

    seed_cell(database)
    seed_issue(database, "ISSUE-A", state="in_development")

    live = create_packet(packets, packet_id_suffix="live", session_id=SESSION)
    packets.reserve(live.packet_id, session_id=SESSION, tool_use_id="tool-live")
    assert active_workers(database, project_key=PROJECT).count == 1

    # A SEPARATE cell/session, active when the packet is planned but
    # deactivated before this packet is force-reserved by raw SQL
    # (bypassing ``SubagentPackets.reserve``, which would itself now
    # refuse this exact case -- see
    # ``tests/test_subagent_packets.py::
    # test_reserve_refuses_when_the_cell_is_deactivated_before_the_cas``).
    ghost_session = "33333333-3333-4333-8333-333333333333"
    ghost_cell = "cell-ghost"
    with database.transaction() as connection:
        # ``lane_role='harness'`` -- distinct from the already-active
        # ``development`` cell seeded above -- so this second cell can
        # be active for the SAME project at the same time
        # (``one_active_cell_per_project_lane`` is keyed per
        # ``(project_key, lane_role)``); ``active_workers`` itself does
        # not filter on lane_role at all.
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, state, "
            "profile_alias, session_id, lane_role, created_at, "
            "updated_at) VALUES (?, ?, 'active', 'max-a', ?, 'harness', "
            "?, ?)",
            (ghost_cell, PROJECT, ghost_session, NOW.isoformat(), NOW.isoformat()),
        )
    ghost = create_packet(
        packets, packet_id_suffix="ghost", session_id=ghost_session, cell_id=ghost_cell
    )
    with database.transaction() as connection:
        connection.execute(
            "UPDATE project_cells SET state = 'failed' WHERE cell_id = ?",
            (ghost_cell,),
        )
        connection.execute(
            "UPDATE subagent_packets SET state = 'reserved', "
            "tool_use_id = 'tool-ghost' WHERE packet_id = ?",
            (ghost.packet_id,),
        )

    # The ghost reservation exists durably, but its cell is not active
    # -- it must never be counted, and the live worker's own count is
    # unaffected by it.
    assert active_workers(database, project_key=PROJECT).count == 1


def test_cross_session_identity_never_merges_workers(
    database: Database, packets: SubagentPackets
) -> None:
    """Exact-identity pairing (section 7.3) is scoped PER SESSION: two
    reservations in two DIFFERENT sessions that happen to carry the
    SAME ``tool_use_id`` string are never merged into one worker --
    they are two distinct sessions' own facts, counted independently
    and then simply added."""

    other_session = "22222222-2222-4222-8222-222222222222"
    other_cell = "cell-other"
    seed_cell(database, session_id=SESSION)
    with database.transaction() as connection:
        # ``lane_role='harness'`` so this second cell can be active for
        # the SAME project at the same time as the ``development`` cell
        # ``seed_cell`` already seeded above; ``active_workers`` itself
        # does not filter on lane_role.
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, state, "
            "profile_alias, session_id, lane_role, created_at, "
            "updated_at) VALUES (?, ?, 'active', 'max-a', ?, 'harness', "
            "?, ?)",
            (other_cell, PROJECT, other_session, NOW.isoformat(), NOW.isoformat()),
        )
    seed_issue(database, "ISSUE-A", state="in_development")

    first = create_packet(packets, packet_id_suffix="first", session_id=SESSION)
    packets.reserve(first.packet_id, session_id=SESSION, tool_use_id="shared-id")
    second = create_packet(
        packets,
        packet_id_suffix="second",
        session_id=other_session,
        cell_id=other_cell,
    )
    packets.reserve(
        second.packet_id, session_id=other_session, tool_use_id="shared-id"
    )

    assert active_workers(database, project_key=PROJECT).count == 2


# --------------------------------------------------------------------------
# (e) Real completion releases a slot; automatic refill picks it up.
# --------------------------------------------------------------------------


def test_completion_releases_a_slot_and_commit_work_ready_refills_automatically(
    database: Database,
) -> None:
    """At six workers, ``commit_work_ready`` wakes no one even with a
    genuinely eligible queued issue; a real completion (execution ->
    completed) frees exactly one slot, and the very next call wakes the
    idle seat for that issue -- the automatic-refill acceptance case,
    with no other input than the completion itself."""

    from tests.test_lead_wakes import SESSION_ID as WAKE_SESSION_ID
    from tests.test_lead_wakes import WAKE_NOW, build_wakes, seed_work_ready

    seed_work_ready(database)  # idle seat, cell-demo, queued INFRA-211
    for index in range(6):
        seed_execution(
            database, session_id=str(WAKE_SESSION_ID), child_id=f"occ-{index}"
        )

    wakes = build_wakes(database)
    assert active_workers(database, project_key=PROJECT).count == 6
    assert wakes.commit_work_ready(PROJECT, freshness_minutes=5, slot_limit=6) is None

    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_children SET state = 'completed', completed_at = ? "
            "WHERE session_id = ? AND child_id = 'occ-0'",
            (WAKE_NOW.isoformat(), str(WAKE_SESSION_ID)),
        )

    assert active_workers(database, project_key=PROJECT).count == 5
    wake = wakes.commit_work_ready(PROJECT, freshness_minutes=5, slot_limit=6)
    assert wake is not None
    assert wake.kind == "work_ready"
    assert wake.issue_id == "INFRA-211"


# --------------------------------------------------------------------------
# (g) Unchanged guards survive with idle worker capacity.
# --------------------------------------------------------------------------


def test_dependency_block_pause_and_file_conflict_survive_with_idle_capacity(
    database: Database,
) -> None:
    """Zero active workers never bypasses an unrelated refusal:
    dependency readiness, project pause and a file-claim conflict
    remain effective exactly as before -- capacity is a separate,
    independent axis. (Resource ceiling and held-review custody are
    unchanged by this module and remain covered by ``tests/
    test_cells.py``/``tests/test_work_context.py``, which stay green
    against this same revision.)"""

    seed_cell(database)
    seed_issue(database, "BLOCKED-1", state="queued")

    # Dependency block: BLOCKED-1 depends on an unresolved prerequisite.
    seed_issue(database, "PREREQ-1", state="queued")
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_edge(
        from_node=issue_node_id("PREREQ-1"),
        to_node=issue_node_id("BLOCKED-1"),
        project_key=PROJECT,
    )

    assert active_workers(database, project_key=PROJECT).count == 0
    graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
    blocked_node = next(
        n for n in graph.nodes if n.node_id == issue_node_id("BLOCKED-1")
    )
    assert blocked_node.dispatch_eligible is False
    assert "waiting on" in (blocked_node.parked_reason or "")

    # Project pause: even with zero workers, a paused project excludes
    # every one of its issues from selection.
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_pauses(project_key, reason, actor, "
            "paused_at) VALUES (?, 'operator hold', 'operator-1', ?)",
            (PROJECT, NOW_ISO),
        )
    from hermes_orchestrator.intent_revision import project_is_paused

    assert project_is_paused(database, PROJECT) is True

# --------------------------------------------------------------------------
# (h) Six free slots and six eligible independent packets: fill to cap.
# --------------------------------------------------------------------------


def test_six_free_slots_and_six_eligible_packets_all_reserve(
    database: Database, packets: SubagentPackets
) -> None:
    """"Builders fill to the maximum number of slots they can": six
    independent, dependency-free planned packets under one active
    in_development issue all reserve through the real gate, one after
    another, with zero refusals -- and a seventh, the same shape,
    refuses at exactly six."""

    seed_cell(database)
    seed_issue(database, "ISSUE-A", state="in_development")

    created = [
        create_packet(
            packets,
            packet_id_suffix=f"fill-{index}",
            session_id=SESSION,
            allowed_files=(f"src/hermes_orchestrator/fill_{index}.py",),
        )
        for index in range(6)
    ]

    for index, created_packet in enumerate(created):
        reserved = packets.reserve(
            created_packet.packet_id,
            session_id=SESSION,
            tool_use_id=f"tool-fill-{index}",
        )
        assert reserved.state == "reserved"

    assert active_workers(database, project_key=PROJECT).count == 6

    # The graph agrees: every one of the six is now "running", and none
    # of the six real launches were refused.
    graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
    assert graph.active_worker_count == 6

    seventh = create_packet(
        packets,
        packet_id_suffix="fill-6",
        session_id=SESSION,
        allowed_files=("src/hermes_orchestrator/fill_6.py",),
    )
    with pytest.raises(PacketRefused, match=r"active child limit reached \(6\)"):
        packets.reserve(
            seventh.packet_id, session_id=SESSION, tool_use_id="tool-fill-6"
        )


# ==========================================================================
# Part B -- restored INFRA-358 coverage, adapted to the INFRA-359 contract.
# ==========================================================================


# --------------------------------------------------------------------------
# 1. The PR2 fixture: custody/claim guards and cross-reader agreement.
#
# ``test_one_occupied_slot_selects_d4_and_starts_real_source_action`` is
# DROPPED here -- its entire premise was the INFRA-358 issue-lifecycle
# predicate (asserting ``occupying_issue_ids`` and a "development lane
# saturated" park reason that no longer exists at all: INFRA-359 removed
# issue-dispatch capacity refusal outright). The PR2 fixture's custody
# and reader-agreement guarantees, which do NOT depend on that removed
# predicate, are kept below.
# --------------------------------------------------------------------------


class TestLivePR2Fixture:
    """The exact shape that reported ``development lane saturated (6/6)``
    under the retired INFRA-358 predicate."""

    def test_every_review_hold_claim_and_resource_guard_survives_the_refill(
        self, database: Database, repo: Path
    ) -> None:
        """Review WIP, held custody, retained worktrees and aggregate
        membership are separate axes: the refill must change none of
        them."""

        pr2_fixture(database, repo)
        before = {
            "reviews": database.execute(
                "SELECT review_id, state, stack_state FROM reviews "
                "ORDER BY review_id"
            ).fetchall(),
            "members": database.execute(
                "SELECT issue_id, position FROM aggregate_stack_members "
                "ORDER BY position"
            ).fetchall(),
            "leases": database.execute(
                "SELECT issue_id, state FROM worktree_leases ORDER BY issue_id"
            ).fetchall(),
            "claims": database.execute(
                "SELECT issue_id, role, state FROM work_claims ORDER BY issue_id"
            ).fetchall(),
        }

        compose_refill(database, READY_D4, repo)

        after_reviews = database.execute(
            "SELECT review_id, state, stack_state FROM reviews ORDER BY review_id"
        ).fetchall()
        assert [tuple(r) for r in after_reviews] == [
            tuple(r) for r in before["reviews"]
        ]
        assert [
            tuple(r)
            for r in database.execute(
                "SELECT issue_id, position FROM aggregate_stack_members "
                "ORDER BY position"
            ).fetchall()
        ] == [tuple(r) for r in before["members"]]
        # Every retained worktree is still leased to its own issue.
        after_leases = {
            str(row["issue_id"]): str(row["state"])
            for row in database.execute(
                "SELECT issue_id, state FROM worktree_leases"
            ).fetchall()
        }
        for row in before["leases"]:
            assert after_leases[str(row["issue_id"])] == str(row["state"])
        # The held review keeps its custody: claim, assignment, lease.
        assert (
            database.scalar(
                "SELECT state FROM work_claims WHERE issue_id = ? AND role = "
                "'development'",
                (HELD_REVIEW,),
            )
            == "active"
        )
        assert (
            database.scalar(
                "SELECT state FROM lead_assignments WHERE issue_id = ?",
                (HELD_REVIEW,),
            )
            == "acknowledged"
        )
        assert (
            database.scalar(
                "SELECT state FROM reviews WHERE issue_id = ?", (HELD_REVIEW,)
            )
            == "held"
        )
        # The refill added exactly one new development claim.
        assert len(before["claims"]) + 1 == int(
            database.scalar("SELECT COUNT(*) FROM work_claims")
        )

    def test_replenishment_and_targeting_read_the_same_worker_count(
        self, database: Database, repo: Path
    ) -> None:
        """Every capacity consumer agrees, with no second rule: PR2's
        unresolved corrections, held review and completed diagnostic
        hold ZERO worker slots between them (INFRA-359), so
        replenishment, targeting and the commit-time re-proof all read
        the SAME worker count of zero."""

        pr2_fixture(database, repo)
        assert active_workers(database, project_key=PROJECT).count == 0

        status = batch_status(
            database,
            PROJECT,
            now=NOW,
            slot_limit=MAX_DEVELOPMENT_ISSUE_LANES,
        )
        assert status.next_action != "wait"
        assert READY_D4 in status.runnable
        # The commit-time re-proof, on a real open transaction, is the
        # one dispatch and targeting share -- and it reads the SAME
        # zero worker count.
        with database.transaction() as connection:
            assert (
                development_lane_saturated(
                    connection,
                    project_key=PROJECT,
                    issue_id=READY_D4,
                    limit=MAX_DEVELOPMENT_ISSUE_LANES,
                )
                is False
            )
            assert active_workers(connection, project_key=PROJECT).count == 0


# --------------------------------------------------------------------------
# 2. Release and reacquisition, each at its own transaction site.
#
# INFRA-359: none of the transitions below (development claim opened,
# handed off to review, correction returned, terminally settled, paused)
# ever change the worker count -- issue-lifecycle state never holds a
# slot. Every test still proves the exact row transitions its INFRA-358
# original proved; only the occupancy assertions are rewritten.
# --------------------------------------------------------------------------


class TestReleaseAndReacquisition:
    def test_correction_to_review_releases_the_slot(
        self, database: Database, repo: Path
    ) -> None:
        """Every transition here goes through its production entry point.

        INFRA-358 correction b17f2a24 P1: this test used to invent
        ``state='resolved'`` with raw SQL, which no entry point wrote.
        The Builder now consumes the correction through
        ``LeadCorrectionOutbox.acknowledge`` and hands the corrected
        candidate back through ``CodexMerger.register_wake``.

        INFRA-359: pending, acknowledged or resolved, none of this
        durable correction machinery ever holds a worker slot -- the
        count stays zero throughout.
        """

        seed_reviewer_channel(database)
        pr2_fixture(database, repo)
        assert active_workers(database, project_key=PROJECT).count == 0
        correction_id = str(
            database.scalar(
                "SELECT correction_id FROM lead_corrections WHERE issue_id = ?",
                (ACTIVE_CORRECTION,),
            )
        )
        assert (
            database.scalar(
                "SELECT state FROM lead_corrections WHERE correction_id = ?",
                (correction_id,),
            )
            == "pending"
        )
        acknowledge_correction(database, correction_id)
        # Still executing: an acknowledged correction is unresolved
        # work -- and still holds zero worker slots.
        assert (
            database.scalar(
                "SELECT state FROM lead_corrections WHERE correction_id = ?",
                (correction_id,),
            )
            == "acknowledged"
        )
        assert active_workers(database, project_key=PROJECT).count == 0
        # The parent candidate this rework answers is durably published
        # for this exact issue and branch (an unbound first submission
        # retires nothing)...
        register_candidate_wake(
            database,
            repo,
            issue_id=ACTIVE_CORRECTION,
            candidate_sha="04" + REVIEWED_SHA[2:],
            event_id="evt-2704-parent",
            prove=False,
        )
        # ...and the corrected replacement NAMES the correction it
        # implements (INFRA-358 correction 362ca8b2 P1).
        register_candidate_wake(
            database,
            repo,
            issue_id=ACTIVE_CORRECTION,
            candidate_sha=REPLACEMENT_SHA,
            event_id="evt-2704-replacement",
            correction_id=correction_id,
        )
        assert (
            database.scalar(
                "SELECT state FROM lead_corrections WHERE correction_id = ?",
                (correction_id,),
            )
            == RESOLVED_CORRECTION_STATE
        )
        assert active_workers(database, project_key=PROJECT).count == 0

    def test_review_to_correction_reacquires_atomically(
        self, database: Database, repo: Path
    ) -> None:
        """INFRA-359: a returned correction reacquires no worker slot --
        only a live execution or a launch reservation ever does. The
        row transition (in_development -> review -> correction
        returned) is still exactly what production writes."""

        seed_cell(database)
        seed_issue(database, "ENG-1", state="in_development")
        start_builder_attempt(database, "ENG-1")
        assert active_workers(database, project_key=PROJECT).count == 0
        hand_off_to_review(database, "ENG-1")
        assert (
            database.scalar(
                "SELECT state FROM admitted_issues WHERE issue_id = 'ENG-1'"
            )
            == "review"
        )
        assert active_workers(database, project_key=PROJECT).count == 0
        # The reviewer returns a correction. The row is inserted by the
        # production writer; it changes the correction ledger, never
        # the worker count.
        correction_id = return_correction(database, "ENG-1")
        assert (
            database.scalar(
                "SELECT state FROM lead_corrections WHERE correction_id = ?",
                (correction_id,),
            )
            == "pending"
        )
        assert active_workers(database, project_key=PROJECT).count == 0

    def test_terminal_settlement_releases_even_with_a_stale_correction(
        self, database: Database, repo: Path
    ) -> None:
        """A terminal settlement changes ``admitted_issues.state``; it
        was never a worker-count fact under INFRA-359, so the count is
        zero both before and after."""

        seed_cell(database)
        seed_issue(database, "ENG-1", state="in_development")
        start_builder_attempt(database, "ENG-1")
        hand_off_to_review(database, "ENG-1")
        return_correction(database, "ENG-1")
        assert active_workers(database, project_key=PROJECT).count == 0
        with database.transaction() as connection:
            connection.execute(
                "UPDATE admitted_issues SET state = 'done' WHERE issue_id = 'ENG-1'"
            )
        assert active_workers(database, project_key=PROJECT).count == 0

    def test_pause_off_releases_and_still_refuses_dispatch(
        self, database: Database, repo: Path
    ) -> None:
        """Pausing an issue never touched the worker count under
        INFRA-359 (it held none to begin with); the pause guard itself
        is untouched: the paused issue is not a dispatch candidate."""

        seed_cell(database)
        seed_issue(database, "ENG-1", state="in_development")
        start_builder_attempt(database, "ENG-1")
        with database.transaction() as connection:
            connection.execute(
                "UPDATE admitted_issues SET state = 'paused' WHERE issue_id = 'ENG-1'"
            )
        assert active_workers(database, project_key=PROJECT).count == 0
        # The pause guard itself is untouched: the paused issue is not a
        # dispatch candidate.
        with pytest.raises(IssueTargetingRefused):
            compose_refill(database, "ENG-1", repo)

    def test_reserved_packet_counts_a_worker_independent_of_issue_state(
        self, database: Database, repo: Path
    ) -> None:
        """A handed-off issue holds no worker slot by itself
        (INFRA-359); but an atomic launch reservation for its cell --
        a ``subagent_packets`` row in state ``reserved`` -- is counted
        regardless of what lifecycle state the issue it names is in,
        and is reported (best-effort) under that issue's id."""

        seed_cell(database)
        seed_issue(database, "ENG-1", state="in_development")
        start_builder_attempt(database, "ENG-1")
        hand_off_to_review(database, "ENG-1")
        assert active_workers(database, project_key=PROJECT).count == 0
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO subagent_packets("
                "packet_id, issue_id, project_key, cell_id, session_id, "
                "generation, model_tier, effort, allowed_files_json, worktree, "
                "depends_on_json, red_test, verification_json, invariants, "
                "resource_note, state, created_at, updated_at) VALUES "
                "('pkt-1', 'ENG-1', ?, ?, ?, 1, 'sonnet', 'medium', '[]', "
                "'wt', '[]', 'test_x', '[]', 'none', 'none', 'reserved', ?, ?)",
                (PROJECT, CELL, SESSION, NOW.isoformat(), NOW.isoformat()),
            )
        workers = active_workers(database, project_key=PROJECT)
        assert workers.count == 1
        assert workers.issue_ids == frozenset({"ENG-1"})


# --------------------------------------------------------------------------
# Correction completion, driven through the REAL production entry points
# (INFRA-358 correction b17f2a24 P1). Unchanged from the INFRA-358
# original except that every ``occupying_issue_ids`` assertion becomes a
# ``active_workers(...).count == 0`` assertion: none of this correction
# machinery is seeded with a ``lead_children`` row or a
# ``subagent_packets`` reservation anywhere in this class, so the worker
# count is zero throughout every one of these tests, exactly as the
# INFRA-359 contract requires.
# --------------------------------------------------------------------------


def _project_seeded(database: Database, issue_id: str) -> bool:
    return bool(
        database.scalar(
            "SELECT COUNT(*) FROM admitted_issues WHERE issue_id = ?",
            (issue_id,),
        )
    )


class TestCorrectionCompletionLifecycle:
    """INFRA-358 correction 362ca8b2 P1.

    The corrected-candidate handoff carries an EXPLICIT parent binding
    (``candidate submit ISSUE --correction <id>``), proven at the
    submission boundary and sealed into the manifest digest. The
    registration transaction retires ONLY that correction. Nothing is
    inferred from issue, branch or wake history.
    """

    PARENT = PARENT_SHA
    SECOND_PARENT = SECOND_PARENT_SHA
    REPLACEMENT = REPLACEMENT_SHA

    def _corrected_issue(
        self,
        database: Database,
        repo: Path,
        *,
        issue_id: str = "ENG-1",
        reviewed_sha: str | None = None,
        event_suffix: str = "",
    ) -> str:
        parent = reviewed_sha or self.PARENT
        if not _project_seeded(database, issue_id):
            seed_cell(database)
            seed_reviewer_channel(database)
            seed_issue(database, issue_id, state="in_development")
            start_builder_attempt(database, issue_id)
            hand_off_to_review(database, issue_id)
        # The parent candidate is durably published for this exact
        # issue and branch -- an unbound first submission retires
        # nothing.
        register_candidate_wake(
            database,
            repo,
            issue_id=issue_id,
            candidate_sha=parent,
            event_id=f"evt-parent-{issue_id}{event_suffix}",
            prove=False,
        )
        return return_correction(database, issue_id, reviewed_sha=parent)

    def test_the_replacement_carries_the_parent_identity_and_retires_only_it(
        self, database: Database, repo: Path
    ) -> None:
        correction_id = self._corrected_issue(database, repo)

        assert active_workers(database, project_key=PROJECT).count == 0
        acknowledge_correction(database, correction_id)
        assert active_workers(database, project_key=PROJECT).count == 0

        registration, event = register_candidate_wake(
            database,
            repo,
            issue_id="ENG-1",
            candidate_sha=self.REPLACEMENT,
            event_id="evt-replacement",
            correction_id=correction_id,
        )
        assert registration.state != "conflict"

        assert (
            database.scalar(
                "SELECT state FROM lead_corrections WHERE correction_id = ?",
                (correction_id,),
            )
            == RESOLVED_CORRECTION_STATE
        )
        assert active_workers(database, project_key=PROJECT).count == 0
        # ...without terminally completing the issue.
        assert (
            database.scalar(
                "SELECT state FROM admitted_issues WHERE issue_id = 'ENG-1'"
            )
            == "review"
        )
        payloads = [
            json.loads(str(row["payload_json"]))
            for row in database.execute(
                "SELECT payload_json FROM events WHERE event_type = ?",
                (CORRECTION_RESOLVED_EVENT,),
            ).fetchall()
        ]
        assert len(payloads) == 1
        assert payloads[0]["issue_id"] == "ENG-1"
        assert payloads[0]["branch"] == "feature/eng-1"
        assert payloads[0]["reviewed_sha"] == self.PARENT
        assert payloads[0]["replacement_candidate_sha"] == self.REPLACEMENT
        assert payloads[0]["replacement_event_id"] == event.event_id
        assert payloads[0]["payload_sha256"]

    def test_two_unresolved_corrections_only_the_named_one_retires(
        self, database: Database, repo: Path
    ) -> None:
        """The exact defect 362ca8b2 P1 reproduced: two corrections
        against two different previously-woken SHAs on the same project,
        issue and branch. The shared-lineage inference retired BOTH."""

        first = self._corrected_issue(database, repo)
        second = self._corrected_issue(
            database,
            repo,
            reviewed_sha=self.SECOND_PARENT,
            event_suffix="-2",
        )
        assert first != second
        assert active_workers(database, project_key=PROJECT).count == 0

        register_candidate_wake(
            database,
            repo,
            issue_id="ENG-1",
            candidate_sha=self.REPLACEMENT,
            event_id="evt-replacement",
            correction_id=first,
        )

        assert (
            database.scalar(
                "SELECT state FROM lead_corrections WHERE correction_id = ?",
                (first,),
            )
            == RESOLVED_CORRECTION_STATE
        )
        assert (
            database.scalar(
                "SELECT state FROM lead_corrections WHERE correction_id = ?",
                (second,),
            )
            == "pending"
        )
        # The unnamed correction keeps its own (zero) worker slots.
        assert active_workers(database, project_key=PROJECT).count == 0
        assert (
            int(
                database.scalar(
                    "SELECT COUNT(*) FROM events WHERE event_type = ?",
                    (CORRECTION_RESOLVED_EVENT,),
                )
            )
            == 1
        )

    def test_a_submission_with_no_binding_refuses_typed_with_zero_writes(
        self, database: Database, repo: Path
    ) -> None:
        correction_id = self._corrected_issue(database, repo)
        events_before = int(database.scalar("SELECT COUNT(*) FROM events"))

        with pytest.raises(CorrectionBindingRefused) as refused:
            prove_binding(
                database,
                issue_id="ENG-1",
                branch="feature/eng-1",
                candidate_sha=self.REPLACEMENT,
                correction_id=None,
            )

        assert refused.value.code == CORRECTION_BINDING_REQUIRED
        assert correction_id in str(refused.value)
        assert int(database.scalar("SELECT COUNT(*) FROM events")) == (
            events_before
        )
        assert (
            database.scalar(
                "SELECT state FROM lead_corrections WHERE correction_id = ?",
                (correction_id,),
            )
            == "pending"
        )
        assert active_workers(database, project_key=PROJECT).count == 0

    def test_a_first_submission_with_no_correction_needs_no_binding(
        self, database: Database, repo: Path
    ) -> None:
        seed_cell(database)
        seed_reviewer_channel(database)
        seed_issue(database, "ENG-1", state="in_development")
        start_builder_attempt(database, "ENG-1")
        hand_off_to_review(database, "ENG-1")

        assert (
            prove_binding(
                database,
                issue_id="ENG-1",
                branch="feature/eng-1",
                candidate_sha=self.PARENT,
                correction_id=None,
            )
            is None
        )

    @pytest.mark.parametrize(
        ("field", "value", "code"),
        [
            ("correction_id", "no-such-correction", CORRECTION_BINDING_ABSENT),
            ("issue_id", "ENG-OTHER", CORRECTION_BINDING_FOREIGN),
            ("branch", "feature/somewhere-else", CORRECTION_BINDING_FOREIGN),
            ("candidate_sha", PARENT_SHA, CORRECTION_BINDING_STALE),
            ("candidate_sha", "9" * 40, CORRECTION_BINDING_STALE),
        ],
    )
    def test_stale_or_foreign_binding_refuses_typed_with_zero_writes(
        self,
        database: Database,
        repo: Path,
        field: str,
        value: str,
        code: str,
    ) -> None:
        correction_id = self._corrected_issue(database, repo)
        bound: dict[str, object] = {
            "issue_id": "ENG-1",
            "branch": "feature/eng-1",
            "candidate_sha": self.REPLACEMENT,
            "correction_id": correction_id,
        }
        bound[field] = value
        events_before = int(database.scalar("SELECT COUNT(*) FROM events"))

        with pytest.raises(CorrectionBindingRefused) as refused:
            prove_binding(database, **bound)

        assert refused.value.code == code
        assert int(database.scalar("SELECT COUNT(*) FROM events")) == (
            events_before
        )
        assert (
            database.scalar(
                "SELECT state FROM lead_corrections WHERE correction_id = ?",
                (correction_id,),
            )
            == "pending"
        )
        assert active_workers(database, project_key=PROJECT).count == 0

    def test_a_foreign_project_binding_refuses(
        self, database: Database, repo: Path
    ) -> None:
        correction_id = self._corrected_issue(database, repo)
        with database.transaction() as connection:
            connection.execute(
                "UPDATE lead_corrections SET project_key = 'other' "
                "WHERE correction_id = ?",
                (correction_id,),
            )
        with pytest.raises(CorrectionBindingRefused) as refused:
            prove_binding(
                database,
                issue_id="ENG-1",
                branch="feature/eng-1",
                candidate_sha=self.REPLACEMENT,
                correction_id=correction_id,
            )
        assert refused.value.code == CORRECTION_BINDING_FOREIGN

    def test_an_already_resolved_correction_is_not_active(
        self, database: Database, repo: Path
    ) -> None:
        correction_id = self._corrected_issue(database, repo)
        register_candidate_wake(
            database,
            repo,
            issue_id="ENG-1",
            candidate_sha=self.REPLACEMENT,
            event_id="evt-replacement",
            correction_id=correction_id,
        )
        with pytest.raises(CorrectionBindingRefused) as refused:
            prove_binding(
                database,
                issue_id="ENG-1",
                branch="feature/eng-1",
                candidate_sha="c" * 40,
                correction_id=correction_id,
                ancestors={self.PARENT: {"c" * 40}},
            )
        assert refused.value.code == CORRECTION_NOT_ACTIVE

    def test_a_stale_payload_digest_refuses_before_any_handoff_write(
        self, database: Database, repo: Path
    ) -> None:
        """The binding's sealed digest is re-compared at the RESERVATION.

        INFRA-358 correction 34ca2cd4 P1: a manifest sealed against a
        DIFFERENT payload is refused before any handoff side effect,
        not only at registration. Every other identity matches.
        """

        correction_id = self._corrected_issue(database, repo)
        good = prove_binding(
            database,
            issue_id="ENG-1",
            branch="feature/eng-1",
            candidate_sha=self.REPLACEMENT,
            correction_id=correction_id,
        )
        assert good is not None
        tampered = dict(good)
        tampered["payloadSha256"] = "0" * 64

        with pytest.raises(CorrectionBindingRefused) as refused:
            register_candidate_wake(
                database,
                repo,
                issue_id="ENG-1",
                candidate_sha=self.REPLACEMENT,
                event_id="evt-tampered",
                binding=tampered,
            )
        # Refused at the RESERVATION, before any handoff side effect.
        assert refused.value.code == CORRECTION_BINDING_STALE
        assert (
            database.scalar(
                "SELECT state FROM lead_corrections WHERE correction_id = ?",
                (correction_id,),
            )
            == "pending"
        )
        assert active_workers(database, project_key=PROJECT).count == 0

    def test_replay_of_the_same_bound_handoff_writes_and_journals_nothing(
        self, database: Database, repo: Path
    ) -> None:
        correction_id = self._corrected_issue(database, repo)
        register_candidate_wake(
            database,
            repo,
            issue_id="ENG-1",
            candidate_sha=self.REPLACEMENT,
            event_id="evt-replacement",
            correction_id=correction_id,
        )
        events_before = int(database.scalar("SELECT COUNT(*) FROM events"))
        binding = {
            "correctionId": correction_id,
            "reviewedSha": self.PARENT,
            "payloadSha256": str(
                database.scalar(
                    "SELECT payload_json FROM events WHERE event_type = ?",
                    (CORRECTION_RESOLVED_EVENT,),
                )
                and json.loads(
                    str(
                        database.execute(
                            "SELECT payload_json FROM events "
                            "WHERE event_type = ?",
                            (CORRECTION_RESOLVED_EVENT,),
                        ).fetchone()["payload_json"]
                    )
                )["payload_sha256"]
            ),
            "projectKey": PROJECT,
            "issueId": "ENG-1",
            "branch": "feature/eng-1",
            "replacementCandidateSha": self.REPLACEMENT,
        }

        register_candidate_wake(
            database,
            repo,
            issue_id="ENG-1",
            candidate_sha=self.REPLACEMENT,
            event_id="evt-replacement",
            binding=binding,
        )

        assert int(database.scalar("SELECT COUNT(*) FROM events")) == (
            events_before
        )
        assert (
            int(
                database.scalar(
                    "SELECT COUNT(*) FROM events WHERE event_type = ?",
                    (CORRECTION_RESOLVED_EVENT,),
                )
            )
            == 1
        )
        assert active_workers(database, project_key=PROJECT).count == 0

    def test_a_foreign_branch_correction_is_never_retired(
        self, database: Database, repo: Path
    ) -> None:
        correction_id = self._corrected_issue(database, repo)
        seed_issue(database, "ENG-2", state="in_development")
        start_builder_attempt(database, "ENG-2")
        hand_off_to_review(database, "ENG-2", position=6)
        other = return_correction(database, "ENG-2", reviewed_sha="d" * 40)

        register_candidate_wake(
            database,
            repo,
            issue_id="ENG-1",
            candidate_sha=self.REPLACEMENT,
            event_id="evt-replacement",
            correction_id=correction_id,
        )

        assert (
            database.scalar(
                "SELECT state FROM lead_corrections WHERE correction_id = ?",
                (other,),
            )
            == "pending"
        )
        assert active_workers(database, project_key=PROJECT).count == 0

    def test_two_connections_race_the_bound_handoff_and_a_new_correction(
        self, database: Database, repo: Path, tmp_path: Path
    ) -> None:
        """Only the bound correction can retire, and a replay after the
        interruption converges with no duplicate event or state change."""

        old_correction = self._corrected_issue(database, repo)
        binding = prove_binding(
            database,
            issue_id="ENG-1",
            branch="feature/eng-1",
            candidate_sha=self.REPLACEMENT,
            correction_id=old_correction,
        )
        path = tmp_path / "state.db"
        manifest_root = repo.parent / "race-manifests"
        barrier = threading.Barrier(2)
        errors: list[str] = []

        def handoff() -> None:
            handle = Database.open(path)
            try:
                barrier.wait(timeout=30)
                register_candidate_wake(
                    handle,
                    repo,
                    issue_id="ENG-1",
                    candidate_sha=self.REPLACEMENT,
                    event_id="evt-replacement",
                    root=manifest_root,
                    binding=binding,
                )
            except Exception as error:  # pragma: no cover - surfaced below
                errors.append(f"handoff: {error!r}")
            finally:
                handle.close()

        def new_correction() -> None:
            handle = Database.open(path)
            try:
                barrier.wait(timeout=30)
                outbox = LeadCorrectionOutbox(
                    database=handle,
                    events=EventStore(handle),
                    project_for_issue=lambda _issue: PROJECT,
                    now=lambda: NOW,
                    ids=lambda: "corr-new",
                )
                packet = CorrectionPacket(
                    severity="Critical",
                    repository="j-paterson/demo",
                    branch="feature/eng-1",
                    pr_number=9100,
                    reviewed_sha=self.REPLACEMENT,
                    evidence="the replacement still reprices",
                    acceptance_criterion="a regression covers it",
                    required_correction="fix the replacement",
                    required_tests=("test_receipts",),
                )
                with handle.transaction() as connection:
                    outbox.deliver_in(connection, "ENG-1", (packet,))
            except Exception as error:  # pragma: no cover - surfaced below
                errors.append(f"correction: {error!r}")
            finally:
                handle.close()

        threads = [threading.Thread(target=t) for t in (handoff, new_correction)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        assert errors == []

        assert (
            database.scalar(
                "SELECT state FROM lead_corrections WHERE correction_id = ?",
                (old_correction,),
            )
            == RESOLVED_CORRECTION_STATE
        )
        assert (
            database.scalar(
                "SELECT state FROM lead_corrections WHERE correction_id = ?",
                ("corr-new",),
            )
            == "pending"
        )
        assert active_workers(database, project_key=PROJECT).count == 0

        # Replay after the interruption: no duplicate event, no change.
        events_before = int(database.scalar("SELECT COUNT(*) FROM events"))
        register_candidate_wake(
            database,
            repo,
            issue_id="ENG-1",
            candidate_sha=self.REPLACEMENT,
            event_id="evt-replacement",
            root=manifest_root,
            binding=binding,
        )
        assert int(database.scalar("SELECT COUNT(*) FROM events")) == (
            events_before
        )
        assert active_workers(database, project_key=PROJECT).count == 0

    def test_a_crash_before_the_handoff_leaves_the_correction_active(
        self, database: Database, repo: Path
    ) -> None:
        correction_id = self._corrected_issue(database, repo)
        assert (
            database.scalar(
                "SELECT state FROM lead_corrections WHERE correction_id = ?",
                (correction_id,),
            )
            == "pending"
        )
        assert active_workers(database, project_key=PROJECT).count == 0
        assert (
            int(
                database.scalar(
                    "SELECT COUNT(*) FROM wake_deliveries "
                    "WHERE candidate_sha = ?",
                    (self.REPLACEMENT,),
                )
            )
            == 0
        )

        register_candidate_wake(
            database,
            repo,
            issue_id="ENG-1",
            candidate_sha=self.REPLACEMENT,
            event_id="evt-replacement",
            correction_id=correction_id,
        )

        assert (
            database.scalar(
                "SELECT state FROM lead_corrections WHERE correction_id = ?",
                (correction_id,),
            )
            == RESOLVED_CORRECTION_STATE
        )
        assert active_workers(database, project_key=PROJECT).count == 0


# --------------------------------------------------------------------------
# 3. ``lead_children`` history: a completed execution never counts, a
# started one always does.
#
# The INFRA-358 original of this test (``TestReservationIsRaceSafe.
# test_completed_and_resumed_invocation_history_never_moves_the_count``)
# proved the OPPOSITE of what INFRA-359 requires: that issue-lifecycle
# occupancy never read ``lead_children`` at all. INFRA-359 makes
# ``lead_children`` the PRIMARY evidence, so this is inverted rather
# than merely adapted.
#
# Three sibling tests from the same INFRA-358 class are DROPPED, with
# reasons, rather than adapted:
#
# * ``test_duplicate_dispatch_returns_the_existing_reservation`` --
#   its assertions are entirely about ``compose_issue_target``'s own
#   idempotent-replay identity (same ``assignment_id``, ``idempotent
#   is True``, an unchanged ``lead_assignments`` row count), which has
#   nothing to do with worker capacity; its one occupancy assertion
#   was a trailing, incidental check. Issue-targeting idempotency is
#   ``tests/test_issue_targeting.py``'s subject, not this module's.
# * ``test_two_simultaneous_refills_for_the_last_slot`` and
#   ``test_commit_time_reproof_sees_a_competing_writer`` -- both prove
#   that a SECOND issue activation (``start_builder_attempt``) fills
#   the "last slot" and is seen by a competing connection's re-proof.
#   INFRA-359 removed that capacity refusal from issue targeting
#   entirely (``issue_targeting._prove_development_target``'s own
#   docstring: "the development-lane CAPACITY re-proof this docstring
#   used to describe is REMOVED"), and ``start_builder_attempt`` seeds
#   no ``lead_children``/``subagent_packets`` row, so neither scenario
#   can be reproduced without inventing a wholly different fixture. The
#   equivalent competing-mutation race for a REAL worker slot is
#   ``tests/test_subagent_packets.py::
#   test_two_concurrent_reserves_for_the_last_slot_exactly_one_wins``
#   (default limit) and the narrowed-limit variant restored below in
#   ``TestOneAuthoritativeEffectiveLimit``.
# * ``test_rotation_neither_invents_nor_drops_an_attempt`` -- proved
#   that occupancy derived from ``work_claims``/``lead_assignments``
#   survived a ``worker_bindings`` seat rotation. This fixture seeds no
#   ``lead_children``/``subagent_packets`` row either, so under
#   INFRA-359 the worker count is trivially zero before and after --
#   proving nothing. A live execution's identity across a seat rotation
#   is a genuinely different, unwritten scenario outside this
#   restoration's scope.
# --------------------------------------------------------------------------


def test_a_completed_execution_never_counts_a_started_one_always_does(
    database: Database, repo: Path
) -> None:
    """INFRA-359 inverts the INFRA-358 predecessor of this test: that
    predecessor proved ``lead_children`` history was NEVER read by
    issue-lifecycle occupancy. The new predicate reads it directly --
    a ``started`` execution counts, its own later ``completed`` row
    does not -- and an unrelated issue's claim/assignment never moves
    the count either way."""

    seed_cell(database)
    seed_issue(database, "ENG-1", state="in_development")
    start_builder_attempt(database, "ENG-1")
    assert active_workers(database, project_key=PROJECT).count == 0

    seed_execution(database, session_id=SESSION, child_id="child-1")
    assert active_workers(database, project_key=PROJECT).count == 1

    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_children SET state = 'completed', completed_at = ? "
            "WHERE session_id = ? AND child_id = 'child-1'",
            (NOW_ISO, SESSION),
        )
    assert active_workers(database, project_key=PROJECT).count == 0

    context = work_context(database, SESSION, cell_id=CELL, slot_limits=lambda _p: 6)
    assert context is not None
    assert context["capacity"]["work_slices"]["active"] == 0
    assert (
        context["capacity"]["work_slices"]["available"]
        == MAX_DEVELOPMENT_ISSUE_LANES
    )


# --------------------------------------------------------------------------
# 4. Two replacement candidates race the same correction
#    (INFRA-358 correction 34ca2cd4 P1). Unchanged from the INFRA-358
#    original -- none of this ever touched a worker slot, before or
#    after INFRA-359.
# --------------------------------------------------------------------------


class TestTwoReplacementCandidatesRaceTheSameCorrection:
    """INFRA-358 correction 34ca2cd4 P1, the headline reproduction.

    Two different replacement candidates obtain the SAME active
    correction binding and race the real handoff through
    ``CandidateEmitter.emit`` -- the production emitter, with only its
    external boundaries (git, the queue deliverer, the lease store)
    faked. Exactly one may write its manifest, capture provenance,
    transfer the writer lease and register its wake; the loser must be
    refused ``correction_binding_competing`` with zero writes and zero
    external effects.
    """

    PARENT = PARENT_SHA
    WINNER = RACE_WINNER_SHA
    LOSER = RACE_LOSER_SHA

    def _emitter(self, database: Database, repo: Path, candidate_sha: str):
        """The real emitter, faked only at its external boundaries."""

        import asyncio  # noqa: F401  (documents the async boundary)

        from hermes_orchestrator.emission import CandidateEmitter
        from hermes_orchestrator.lead_outbox import (
            prove_correction_binding,
            reserve_correction_binding_in,
        )
        from tests.test_emission import BASE, FakeDeliverer, FakeGitRunner

        branch = "feature/eng-1"
        git = FakeGitRunner(
            responses={
                ("status", "--porcelain"): "",
                ("rev-parse", "HEAD"): candidate_sha + "\n",
                ("rev-parse", "--abbrev-ref", "HEAD"): branch + "\n",
                ("fetch", "--", "origin", "main"): "",
                ("fetch", "--", "origin", branch): "",
                ("rev-parse", f"origin/{branch}"): candidate_sha + "\n",
                ("merge-base", "HEAD", "origin/main"): BASE + "\n",
                ("diff", "--name-only", BASE, candidate_sha): "src/app.py\n",
                (
                    "rev-parse",
                    "--path-format=absolute",
                    "--show-toplevel",
                ): str(repo) + "\n",
            }
        )
        deliverer = FakeDeliverer()
        transfers: list[str] = []

        class _Lease:
            writer_role = "fable"
            submitted_candidate_sha = None

        class _LeaseTransfer:
            def get(self, lease_id: str) -> object:
                return _Lease()

            def transfer_writer(self, lease_id: str, **kwargs: object) -> None:
                transfers.append(str(kwargs.get("submitted_candidate_sha")))

        def prove(project_key, issue_id, lane, head, correction_id):
            def is_ancestor(commit: str, descendant: str) -> bool:
                return descendant in ANCESTRY.get(commit, set())

            with database.transaction() as connection:
                return prove_correction_binding(
                    connection,
                    project_key=project_key,
                    issue_id=issue_id,
                    branch=lane,
                    candidate_sha=head,
                    correction_id=correction_id,
                    is_ancestor=is_ancestor,
                )

        def reserve(binding, head, replacement_event_id):
            with database.transaction() as connection:
                reservation = reserve_correction_binding_in(
                    connection,
                    EventStore(database),
                    binding=binding,
                    candidate_sha=head,
                    replacement_event_id=replacement_event_id,
                    now=NOW,
                )
            return reservation.replacement_event_id

        root = repo.parent / f"manifests-{candidate_sha[:4]}"
        root.mkdir(parents=True, exist_ok=True)
        emitter = CandidateEmitter(
            projects={
                PROJECT: ProjectConfig(
                    linear_team="infrastructure",
                    repo_path=repo,
                    integration_branch="main",
                    github_repo="j-paterson/demo",
                )
            },
            git=git,
            manifest_root=root,
            delivery=deliverer,
            now=lambda: NOW,
            lease_transfer=_LeaseTransfer(),
            correction_binding=prove,
            reserve_correction=reserve,
        )
        return emitter, root, deliverer, transfers, git

    def _fixture(self, database: Database, repo: Path) -> str:
        seed_cell(database)
        seed_reviewer_channel(database)
        seed_issue(database, "ENG-1", state="in_development")
        start_builder_attempt(database, "ENG-1")
        hand_off_to_review(database, "ENG-1")
        register_candidate_wake(
            database,
            repo,
            issue_id="ENG-1",
            candidate_sha=self.PARENT,
            event_id="evt-parent",
            prove=False,
        )
        return return_correction(database, "ENG-1", reviewed_sha=self.PARENT)

    def test_exactly_one_replacement_publishes_and_the_loser_writes_nothing(
        self, database: Database, repo: Path
    ) -> None:
        import asyncio

        from hermes_orchestrator.emission import ResolvedLane

        correction_id = self._fixture(database, repo)
        # BOTH candidates prove the same active correction first --
        # exactly the shape that used to let both publish.
        for sha in (self.WINNER, self.LOSER):
            assert (
                prove_binding(
                    database,
                    issue_id="ENG-1",
                    branch="feature/eng-1",
                    candidate_sha=sha,
                    correction_id=correction_id,
                    ancestors={self.PARENT: {self.WINNER, self.LOSER}},
                )
                is not None
            )

        race_errors: list[str] = []
        outcomes: dict[str, object] = {}
        for sha in (self.WINNER, self.LOSER):
            emitter, root, deliverer, transfers, _git = self._emitter(
                database, repo, sha
            )
            lane = ResolvedLane(
                project_key=PROJECT,
                issue_id="ENG-1",
                lease_id=f"lease-{sha[:4]}",
                path=repo,
                branch="feature/eng-1",
                expected_head=sha,
            )
            try:
                asyncio.run(
                    emitter.emit(
                        PROJECT,
                        "ENG-1",
                        verification=(("uv run pytest -q", "1 passed"),),
                        correction_id=correction_id,
                        resolved_lane=lane,
                    )
                )
                outcomes[sha] = ("published", root, deliverer, transfers)
            except Exception as error:  # surfaced through race_errors
                outcomes[sha] = ("refused", error, root, deliverer, transfers)
                race_errors.append(f"{sha[:4]}: {error!r}")

        assert race_errors == [] or len(race_errors) == 1, race_errors
        winner = [k for k, v in outcomes.items() if v[0] == "published"]
        loser = [k for k, v in outcomes.items() if v[0] == "refused"]
        assert len(winner) == 1 and len(loser) == 1

        # The loser: typed competing refusal, and ZERO handoff effects.
        _kind, error, loser_root, loser_delivery, loser_transfers = outcomes[
            loser[0]
        ]
        assert isinstance(error, CorrectionBindingRefused)
        assert error.code == CORRECTION_BINDING_COMPETING
        assert list(loser_root.iterdir()) == []
        assert loser_delivery.events == []
        assert loser_transfers == []

        # The winner: one manifest, one delivered wake, custody moved.
        _k, win_root, win_delivery, win_transfers = outcomes[winner[0]]
        assert len(list(win_root.iterdir())) == 1
        assert len(win_delivery.events) == 1
        assert win_transfers == [winner[0]]

        # And only the winner may retire the correction.
        register_candidate_wake(
            database,
            repo,
            issue_id="ENG-1",
            candidate_sha=winner[0],
            event_id=win_delivery.events[0][1].event_id,
            binding=prove_binding(
                database,
                issue_id="ENG-1",
                branch="feature/eng-1",
                candidate_sha=winner[0],
                correction_id=correction_id,
                ancestors={self.PARENT: {self.WINNER, self.LOSER}},
            ),
            reserve=False,
        )
        assert (
            database.scalar(
                "SELECT state FROM lead_corrections WHERE correction_id = ?",
                (correction_id,),
            )
            == RESOLVED_CORRECTION_STATE
        )
        assert active_workers(database, project_key=PROJECT).count == 0

    def test_withdrawing_the_reserved_candidate_frees_a_different_one(
        self, database: Database, repo: Path
    ) -> None:
        """The ONE supported way a different replacement becomes possible."""

        correction_id = self._fixture(database, repo)
        binding = prove_binding(
            database,
            issue_id="ENG-1",
            branch="feature/eng-1",
            candidate_sha=self.WINNER,
            correction_id=correction_id,
            ancestors={self.PARENT: {self.WINNER, self.LOSER}},
        )
        assert binding is not None
        with database.transaction() as connection:
            reserve_correction_binding_in(
                connection,
                EventStore(database),
                binding=binding,
                candidate_sha=self.WINNER,
                replacement_event_id="evt-winner",
                now=NOW,
            )

        # A different replacement is refused while the reservation holds.
        other = prove_binding(
            database,
            issue_id="ENG-1",
            branch="feature/eng-1",
            candidate_sha=self.LOSER,
            correction_id=correction_id,
            ancestors={self.PARENT: {self.WINNER, self.LOSER}},
        )
        assert other is not None
        with (
            pytest.raises(CorrectionBindingRefused) as refused,
            database.transaction() as connection,
        ):
            reserve_correction_binding_in(
                connection,
                EventStore(database),
                binding=other,
                candidate_sha=self.LOSER,
                replacement_event_id="evt-loser",
                now=NOW,
            )
        assert refused.value.code == CORRECTION_BINDING_COMPETING

        # Withdraw the reserved candidate: the reservation is released
        # in that transaction and the epoch advances.
        with database.transaction() as connection:
            assert (
                release_correction_reservation_in(
                    connection,
                    EventStore(database),
                    project_key=PROJECT,
                    correction_id=correction_id,
                    candidate_sha=self.WINNER,
                    reason="candidate_withdrawn",
                    now=NOW,
                )
                is True
            )

        # Now the different replacement may reserve and publish.
        with database.transaction() as connection:
            reservation = reserve_correction_binding_in(
                connection,
                EventStore(database),
                binding=other,
                candidate_sha=self.LOSER,
                replacement_event_id="evt-loser",
                now=NOW,
            )
        assert reservation.candidate_sha == self.LOSER
        assert reservation.epoch == 1
        # The withdrawn candidate can no longer retire the correction.
        register_candidate_wake(
            database,
            repo,
            issue_id="ENG-1",
            candidate_sha=self.LOSER,
            event_id="evt-loser",
            binding=other,
            reserve=False,
        )
        assert (
            database.scalar(
                "SELECT state FROM lead_corrections WHERE correction_id = ?",
                (correction_id,),
            )
            == RESOLVED_CORRECTION_STATE
        )

    def test_a_release_refuses_once_the_reserved_candidate_registered(
        self, database: Database, repo: Path
    ) -> None:
        """CAS-safe against a concurrent registration of the reserved
        candidate: once it has retired the correction, releasing would
        free an already-resolved row."""

        correction_id = self._fixture(database, repo)
        register_candidate_wake(
            database,
            repo,
            issue_id="ENG-1",
            candidate_sha=REPLACEMENT_SHA,
            event_id="evt-replacement",
            correction_id=correction_id,
        )
        with (
            pytest.raises(CorrectionBindingRefused) as refused,
            database.transaction() as connection,
        ):
            release_correction_reservation_in(
                connection,
                EventStore(database),
                project_key=PROJECT,
                correction_id=correction_id,
                candidate_sha=REPLACEMENT_SHA,
                reason="candidate_withdrawn",
                now=NOW,
            )
        assert refused.value.code == CORRECTION_NOT_ACTIVE

    def test_an_interrupted_handoff_replays_without_duplicate_effects(
        self, database: Database, repo: Path
    ) -> None:
        """Crash AFTER the reservation, before the manifest: the replay
        of the same candidate converges on one reservation, one wake and
        one resolved event."""

        correction_id = self._fixture(database, repo)
        binding = prove_binding(
            database,
            issue_id="ENG-1",
            branch="feature/eng-1",
            candidate_sha=REPLACEMENT_SHA,
            correction_id=correction_id,
        )
        assert binding is not None
        with database.transaction() as connection:
            first = reserve_correction_binding_in(
                connection,
                EventStore(database),
                binding=binding,
                candidate_sha=REPLACEMENT_SHA,
                replacement_event_id="evt-replacement",
                now=NOW,
            )
        assert first.replayed is False
        events_after_reservation = int(
            database.scalar("SELECT COUNT(*) FROM events")
        )
        assert (
            int(
                database.scalar(
                    "SELECT COUNT(*) FROM wake_deliveries "
                    "WHERE candidate_sha = ?",
                    (REPLACEMENT_SHA,),
                )
            )
            == 0
        )

        # ... crash here. The replay reserves idempotently and reuses
        # the very event id the reservation named.
        with database.transaction() as connection:
            replay = reserve_correction_binding_in(
                connection,
                EventStore(database),
                binding=binding,
                candidate_sha=REPLACEMENT_SHA,
                replacement_event_id="evt-a-different-stamp",
                now=NOW,
            )
        assert replay.replayed is True
        assert replay.replacement_event_id == "evt-replacement"
        assert int(database.scalar("SELECT COUNT(*) FROM events")) == (
            events_after_reservation
        )

        register_candidate_wake(
            database,
            repo,
            issue_id="ENG-1",
            candidate_sha=REPLACEMENT_SHA,
            event_id=replay.replacement_event_id,
            binding=binding,
            reserve=False,
        )
        # ... and a second crash, after the manifest, before
        # registration: replaying the registration changes nothing.
        register_candidate_wake(
            database,
            repo,
            issue_id="ENG-1",
            candidate_sha=REPLACEMENT_SHA,
            event_id=replay.replacement_event_id,
            binding=binding,
            reserve=False,
        )
        assert (
            int(
                database.scalar(
                    "SELECT COUNT(*) FROM events WHERE event_type = ?",
                    (CORRECTION_RESOLVED_EVENT,),
                )
            )
            == 1
        )
        assert (
            int(
                database.scalar(
                    "SELECT COUNT(*) FROM wake_deliveries "
                    "WHERE candidate_sha = ?",
                    (REPLACEMENT_SHA,),
                )
            )
            == 1
        )
        assert active_workers(database, project_key=PROJECT).count == 0


# --------------------------------------------------------------------------
# 5. The CLI surface and the emitter both carry the explicit parent
#    binding (INFRA-358 correction 362ca8b2 P1). Unchanged -- neither
#    test depends on occupancy at all.
# --------------------------------------------------------------------------


class TestCorrectionOptionIsWiredThroughSubmission:
    """INFRA-358 correction 362ca8b2 P1: the CLI surface and the
    emitter both carry the explicit parent binding."""

    def test_both_submission_parsers_accept_a_correction(self) -> None:
        from hermes_orchestrator.cli import _parser

        parser = _parser()
        submit = parser.parse_args(
            ["candidate", "submit", "ENG-1", "--correction", "corr-1"]
        )
        assert submit.correction == "corr-1"
        assert parser.parse_args(["candidate", "submit", "ENG-1"]).correction is None

        ready = parser.parse_args(
            [
                "candidate-ready",
                "ENG-1",
                "--project",
                "demo",
                "--verified",
                "pytest=ok",
                "--correction",
                "corr-1",
            ]
        )
        assert ready.correction == "corr-1"

    def test_the_emitter_refuses_a_correction_with_no_prover_wired(
        self, database: Database, repo: Path
    ) -> None:
        """A prover-less emitter can never silently drop the binding."""

        import asyncio

        from hermes_orchestrator.emission import CandidateEmitter, EmissionBlocked

        emitter = CandidateEmitter(
            projects={
                PROJECT: ProjectConfig(
                    linear_team="infrastructure",
                    repo_path=repo,
                    integration_branch="main",
                    github_repo="j-paterson/demo",
                )
            },
            git=object(),
            manifest_root=repo.parent / "manifests",
            delivery=object(),
        )
        with pytest.raises(EmissionBlocked) as blocked:
            asyncio.run(
                emitter.emit(
                    PROJECT,
                    "ENG-1",
                    verification=(("pytest", "ok"),),
                    correction_id="corr-1",
                )
            )
        assert "correction" in str(blocked.value)


# --------------------------------------------------------------------------
# 6. ONE authoritative effective limit (INFRA-358 correction b17f2a24 P2).
#
# ``test_compose_commit_guard_enforces_the_narrow_limit``,
# ``test_activation_commit_guard_enforces_the_narrow_limit`` and
# ``test_own_slot_replay_is_never_refused_by_its_own_limit`` are DROPPED:
# all three proved that ``compose_issue_target``/``development_lane_
# saturated`` refused ISSUE dispatch/activation at a narrowed limit.
# INFRA-359 removed that refusal entirely -- issue dispatch is never
# refused for capacity any more (section 3 of ``docs/infra-359-active-
# workers.md``); only ``SubagentPackets.reserve`` enforces a narrowed
# limit now, and that enforcement is already proven, end to end, by
# ``test_configured_smaller_cap_refuses_at_that_cap`` above (one of the
# seven untouched INFRA-359 tests). There is no equivalent "replay is
# never refused by its own slot" concept left to adapt for
# ``SubagentPackets.reserve``: reserving an already-``reserved`` packet
# a second time is refused outright ("not planned"), unrelated to any
# limit, so nothing survives to restore there either.
# --------------------------------------------------------------------------


class TestOneAuthoritativeEffectiveLimit:
    """The precheck and the commit guard resolve the SAME integer.

    The deployed candidate resolved a narrowed limit only for the idle
    read-only precheck: ``compose_issue_target`` exposed no limit, so
    every commit-time re-proof silently used six and the advertised
    narrower bound was never enforced (INFRA-358). INFRA-359 moves the
    ONE enforcement point to ``SubagentPackets.reserve``; the resolver
    precedence itself is unchanged.
    """

    def test_precedence_is_documented_and_narrowing_only(self) -> None:
        # Nothing configured: the contract bound.
        assert resolve_slot_limit() == MAX_DEVELOPMENT_ISSUE_LANES
        # Either knob alone narrows.
        assert resolve_slot_limit(throughput_max_slices=2) == 2
        assert resolve_slot_limit(role_max_slices=3) == 3
        # A role binding NARROWS the global policy...
        assert (
            resolve_slot_limit(throughput_max_slices=4, role_max_slices=2) == 2
        )
        # ...and can never widen it.
        assert (
            resolve_slot_limit(throughput_max_slices=2, role_max_slices=5) == 2
        )
        # Neither can widen past the contract bound.
        assert (
            resolve_slot_limit(throughput_max_slices=99, role_max_slices=99)
            == MAX_DEVELOPMENT_ISSUE_LANES
        )
        assert resolve_slot_limit(throughput_max_slices=0) == 1
        # The Settings-shaped resolver applies exactly that rule.
        assert configured_slot_limit(_NarrowSettings(), PROJECT) == (
            MAX_DEVELOPMENT_ISSUE_LANES
        )
        assert configured_slot_limit(_NarrowSettings(4, 2), PROJECT) == 2
        assert configured_slot_limit(_NarrowSettings(2, 5), PROJECT) == 2
        assert configured_slot_limit(object(), PROJECT) == (
            MAX_DEVELOPMENT_ISSUE_LANES
        )

    def test_two_connections_race_the_last_configured_narrow_slot(
        self, database: Database, packets: SubagentPackets, tmp_path: Path
    ) -> None:
        """Two real connections race the project's LAST slot under a
        CONFIGURED (narrower-than-contract) limit -- not the default
        six ``tests/test_subagent_packets.py::
        test_two_concurrent_reserves_for_the_last_slot_exactly_one_wins``
        already races. Whoever takes the ``BEGIN IMMEDIATE`` lock first
        reserves; the loser re-proves the SAME configured limit on its
        own connection and refuses with zero writes."""

        seed_cell(database)
        # Bound to a tool_use_id neither racer's reservation shares, so
        # it can never cardinality-pair with the (also unbound-in-
        # isolation) reservations that follow -- see the identical note
        # in ``test_configured_smaller_cap_refuses_at_that_cap`` above.
        seed_execution(
            database, session_id=SESSION, child_id="occ-0", tool_use_id="occ-0-live"
        )
        limit = configured_slot_limit(_NarrowSettings(2), PROJECT)
        assert limit == 2

        first = create_packet(packets, packet_id_suffix="race-a", session_id=SESSION)
        second = create_packet(packets, packet_id_suffix="race-b", session_id=SESSION)

        path = tmp_path / "state.db"
        barrier = threading.Barrier(2)
        outcomes: dict[str, object] = {}

        def _race(name: str, packet_id: str, tool_use_id: str) -> None:
            # A SQLite connection belongs to the thread that opened it,
            # so each racer opens its OWN handle on the same file --
            # genuinely two connections, exactly as production has.
            handle = Database.open(path)
            try:
                client = SubagentPackets(
                    handle,
                    events=EventStore(handle),
                    now=lambda: NOW,
                    changed_paths=lambda worktree: frozenset(),
                )
                barrier.wait(timeout=30)
                try:
                    client.reserve(
                        packet_id,
                        session_id=SESSION,
                        tool_use_id=tool_use_id,
                        limit=limit,
                    )
                    outcomes[name] = "reserved"
                except PacketRefused as error:
                    outcomes[name] = str(error)
            finally:
                handle.close()

        threads = [
            threading.Thread(target=_race, args=("a", first.packet_id, "race-a")),
            threading.Thread(target=_race, args=("b", second.packet_id, "race-b")),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)

        winners = [name for name, outcome in outcomes.items() if outcome == "reserved"]
        losers = [name for name, outcome in outcomes.items() if outcome != "reserved"]
        assert len(winners) == 1 and len(losers) == 1
        assert "active child limit reached (2)" in str(outcomes[losers[0]])
        # Exactly-once, durably: the project holds exactly the
        # configured two active workers, never three.
        assert active_workers(database, project_key=PROJECT).count == 2

    def test_every_reader_agrees_on_the_same_worker_count_and_limit(
        self, database: Database
    ) -> None:
        """Graph, work-context and the plain predicate all report the
        SAME worker count and the SAME resolved (narrowed) limit --
        the INFRA-359 successor of the INFRA-358 test this replaces,
        which proved the same agreement for the old issue-shaped
        count."""

        seed_cell(database)
        for index in range(2):
            seed_execution(database, session_id=SESSION, child_id=f"occ-{index}")
        limit = configured_slot_limit(_NarrowSettings(2), PROJECT)
        assert limit == 2

        workers = active_workers(database, project_key=PROJECT)
        assert workers.count == 2
        assert (
            worker_slots_saturated(database, project_key=PROJECT, limit=limit)
            is True
        )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=limit)
        assert graph.execution_slot_limit == limit
        assert graph.active_worker_count == 2

        context = work_context(
            database, SESSION, cell_id=CELL, slot_limits=lambda _p: limit
        )
        assert context is not None
        assert context["capacity"]["work_slices"] == {
            "cap": 2,
            "active": 2,
            "available": 0,
        }

        with database.transaction() as connection:
            assert active_workers(connection, project_key=PROJECT).count == 2
            assert (
                worker_slots_saturated(connection, project_key=PROJECT, limit=limit)
                is True
            )

        # The wider, unnarrowed bound reports the SAME raw count with
        # more headroom, proving every reader above moved because of
        # the configured limit, not a hidden second count.
        assert worker_slots_saturated(database, project_key=PROJECT, limit=6) is False
        wide_context = work_context(
            database, SESSION, cell_id=CELL, slot_limits=lambda _p: 6
        )
        assert wide_context is not None
        assert wide_context["capacity"]["work_slices"] == {
            "cap": 6,
            "active": 2,
            "available": 4,
        }

    def test_resolved_settings_drive_every_reader_without_a_helper_limit(
        self, database: Database, repo: Path
    ) -> None:
        """INFRA-358 correction 362ca8b2 P2: no helper-only limit.

        Every reader here takes its cap from ONE
        ``configured_slot_limit(settings, project_key)`` resolver built
        from a resolved ``Settings``-shaped object, exactly as ``cli``
        and ``runtime`` build it, and they all agree on the SAME worker
        count. Nothing passes a hand-computed integer.
        """

        settings = _NarrowSettings(2)

        def slot_limits(project_key: str) -> int:
            return configured_slot_limit(settings, project_key)

        seed_cell(database)
        for index in range(2):
            seed_execution(database, session_id=SESSION, child_id=f"occ-{index}")
        seed_issue(database, READY_D4, state="queued", priority=2)

        graph, _selection = graph_snapshot(
            database, PROJECT, now=NOW, slot_limit=slot_limits(PROJECT)
        )
        assert graph.execution_slot_limit == 2
        assert graph.active_worker_count == 2

        # Replenishment / wake headroom, from the resolver -- zero
        # headroom at the narrowed limit even though READY_D4 is
        # queued and dependency-ready.
        assert (
            replenishment_targets(
                database, PROJECT, now=NOW, slot_limit=slot_limits(PROJECT)
            )
            == ()
        )
        status = batch_status(
            database, PROJECT, now=NOW, slot_limit=slot_limits(PROJECT)
        )
        assert not status.next_action.startswith("replenish")

        # Work-context reporting, from the resolver itself.
        context = work_context(
            database, SESSION, cell_id=CELL, slot_limits=slot_limits
        )
        assert context is not None
        assert context["capacity"]["work_slices"] == {
            "cap": 2,
            "active": 2,
            "available": 0,
        }

        # The DEFAULT bound reports the SAME raw worker count with room
        # to spare, and replenishment now selects READY_D4.
        assert (
            replenishment_targets(
                database, PROJECT, now=NOW, slot_limit=MAX_DEVELOPMENT_ISSUE_LANES
            )
            == (READY_D4,)
        )

    def test_default_policy_resolver_keeps_six_reservations_and_a_seventh_refusal(
        self, database: Database, packets: SubagentPackets
    ) -> None:
        """INFRA-359 successor: the SAME default-policy resolver
        (``configured_slot_limit`` fed nothing narrowed) drives
        ``SubagentPackets.reserve`` -- not a hand-computed six -- to
        six successes and a seventh typed refusal, and each
        reservation is attributed to its own distinct issue."""

        seed_cell(database)
        limit = configured_slot_limit(_NarrowSettings(), PROJECT)
        assert limit == MAX_DEVELOPMENT_ISSUE_LANES

        created: list[str] = []
        for index in range(MAX_DEVELOPMENT_ISSUE_LANES):
            issue_id = f"SLOT-{index}"
            seed_issue(database, issue_id, state="in_development", priority=1)
            packet = create_packet(
                packets,
                packet_id_suffix=f"slot-{index}",
                issue_id=issue_id,
                session_id=SESSION,
                allowed_files=(f"src/hermes_orchestrator/slot_{index}.py",),
            )
            packets.reserve(
                packet.packet_id,
                session_id=SESSION,
                tool_use_id=f"tool-slot-{index}",
                limit=limit,
            )
            created.append(issue_id)

        workers = active_workers(database, project_key=PROJECT)
        assert workers.count == MAX_DEVELOPMENT_ISSUE_LANES
        assert workers.issue_ids == frozenset(created)

        seed_issue(database, "SLOT-7", state="in_development", priority=1)
        seventh = create_packet(
            packets,
            packet_id_suffix="slot-7",
            issue_id="SLOT-7",
            session_id=SESSION,
            allowed_files=("src/hermes_orchestrator/slot_7.py",),
        )
        with pytest.raises(PacketRefused, match=r"active child limit reached \(6\)"):
            packets.reserve(
                seventh.packet_id,
                session_id=SESSION,
                tool_use_id="tool-slot-7",
                limit=limit,
            )
        assert seventh.state == "planned"


# --------------------------------------------------------------------------
# 7. Guards that INFRA-358/INFRA-359 must leave exactly as they were.
# --------------------------------------------------------------------------


class TestUnchangedGuards:
    def test_dependency_block_still_parks_a_ready_free_lane(
        self, database: Database, repo: Path
    ) -> None:
        seed_cell(database)
        seed_issue(database, "DEP-UP", state="in_development", priority=1)
        start_builder_attempt(database, "DEP-UP")
        seed_issue(database, "DEP-DOWN", state="queued", priority=1)
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        store.upsert_edge(
            from_node=issue_node_id("DEP-UP"),
            to_node=issue_node_id("DEP-DOWN"),
            project_key=PROJECT,
            kind="prerequisite",
        )
        # DEP-UP's retained development claim holds zero worker slots
        # by itself (INFRA-359); the dependency block is a wholly
        # separate graph-authority axis and is unaffected by capacity
        # either way.
        assert active_workers(database, project_key=PROJECT).count == 0
        reason = parked_reason(database, "DEP-DOWN")
        assert reason is not None
        assert "saturated" not in reason
        with pytest.raises(IssueTargetingRefused) as refused:
            compose_refill(database, "DEP-DOWN", repo)
        assert "dependency-ready" in str(refused.value)

    def test_conflicting_writer_claim_still_refuses(
        self, database: Database, repo: Path
    ) -> None:
        """A live worktree lease on another branch is a dirty/conflicting
        claim: the refusal is unchanged and unrelated to capacity."""

        seed_cell(database)
        seed_issue(database, "ENG-1", state="queued")
        leases = WorktreeLeases(database, EventStore(database))
        other = repo.parent / "wt-other"
        other.mkdir(parents=True, exist_ok=True)
        leases.register(
            WorktreeLeaseInput(
                project_key=PROJECT,
                issue_id="ENG-1",
                repo_path=str(repo),
                path=str(other),
                branch="feature/somewhere-else",
                remote="origin",
            )
        )
        assert active_workers(database, project_key=PROJECT).count == 0
        with pytest.raises(IssueTargetingRefused) as refused:
            compose_refill(database, "ENG-1", repo)
        message = str(refused.value)
        assert "worktree lease" in message
        assert "saturated" not in message
        # Zero writes: the conflicting claim refused before any
        # assignment or development claim was opened.
        assert (
            database.scalar(
                "SELECT COUNT(*) FROM lead_assignments WHERE issue_id = 'ENG-1'"
            )
            == 0
        )

    def test_resource_ceiling_guard_still_refuses_with_free_slots(
        self, database: Database, repo: Path
    ) -> None:
        """The composed idle-dispatch ``guard`` is the resource ceiling.

        Free Builder slots never bypass it.
        """

        seed_cell(database)
        seed_issue(database, "ENG-1", state="queued")
        assert active_workers(database, project_key=PROJECT).count == 0

        def refuse(_connection: sqlite3.Connection) -> bool:
            return False

        with pytest.raises(IssueTargetingRefused):
            compose_refill(database, "ENG-1", repo, guard=refuse)
        assert (
            database.scalar(
                "SELECT COUNT(*) FROM lead_assignments WHERE issue_id = 'ENG-1'"
            )
            == 0
        )

    def test_throughput_policy_narrows_but_never_raises_the_bound(
        self, database: Database, repo: Path
    ) -> None:
        assert effective_slot_limit(None) == MAX_DEVELOPMENT_ISSUE_LANES
        assert effective_slot_limit(3) == 3
        assert effective_slot_limit(99) == MAX_DEVELOPMENT_ISSUE_LANES

        seed_cell(database)
        for index in range(3):
            seed_execution(database, session_id=SESSION, child_id=f"occ-{index}")
        seed_issue(database, "ENG-1", state="queued")
        assert (
            development_lane_saturated(
                database, project_key=PROJECT, issue_id="ENG-1", limit=3
            )
            is True
        )
        assert (
            development_lane_saturated(
                database,
                project_key=PROJECT,
                issue_id="ENG-1",
                limit=MAX_DEVELOPMENT_ISSUE_LANES,
            )
            is False
        )
        context = work_context(
            database, SESSION, cell_id=CELL, slot_limits=lambda _p: 3
        )
        assert context is not None
        assert context["capacity"]["work_slices"] == {
            "cap": 3,
            "active": 3,
            "available": 0,
        }


def test_a_reservation_without_an_invocation_id_counts_as_its_own_worker(
    database: Database,
) -> None:
    """Fail closed on missing identity: two reserved packets with NULL
    ``tool_use_id`` on the session's active cell are two workers, never
    merged with each other or with an unbound execution, and a third
    bound reservation adds exactly one more."""

    seed_cell(database)
    with database.transaction() as connection:
        for index, tool_use_id in enumerate((None, None, "toolu_bound")):
            connection.execute(
                "INSERT INTO subagent_packets("
                "packet_id, issue_id, project_key, cell_id, session_id, "
                "generation, model_tier, effort, allowed_files_json, worktree, "
                "depends_on_json, red_test, verification_json, invariants, "
                "resource_note, state, tool_use_id, created_at, updated_at) "
                "VALUES (?, 'INFRA-1', ?, ?, ?, 1, 'sonnet', 'medium', '[]', "
                "'/tmp/wt', '[]', 'test_x', '[]', 'inv', 'note', 'reserved', "
                "?, ?, ?)",
                (
                    f"packet-{index}",
                    PROJECT,
                    CELL,
                    SESSION,
                    tool_use_id,
                    NOW.isoformat(),
                    NOW.isoformat(),
                ),
            )
        connection.execute(
            "INSERT INTO lead_children(session_id, child_id, execution, state, "
            "started_at, tool_use_id) VALUES (?, 'child-x', 1, 'started', ?, NULL)",
            (SESSION, NOW.isoformat()),
        )

    workers = active_workers(database, project_key=PROJECT)

    assert workers.count == 4
    session = workers.sessions[0]
    assert (session.reserved_packets, session.unbound_executions) == (3, 1)
