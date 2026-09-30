"""INFRA-393: a dispatched, not-yet-admitted seat wake holds the reviewer.

A seat-routed (claude-code) reviewer wake is dispatched -- receipt
recorded, ``seat_packets`` row published -- and then returned to
``pending`` until the seat fetches the packet and a later redelivery
commits the ``channel_receipt`` admission. That ``pending`` row used to
be invisible to the one-review-at-a-time gate, so a burst of candidates
was dispatched all at once. ``codex_merger._seat_dispatch_holder`` is the
fence; these tests drive it through the production entry points
(``CandidateEmitter.emit``, the delivery owner's ``deliver``,
``MergerTurnService.release_next_candidate``, the real ``packet-fetch``
and ``reviewer-seat`` CLIs, ``MergerTurnService.submit_review``) over a
real migrated SQLite with distinct identities.

The Claude harness below is the Claude half of the S5 parity harness
(``tests/integration/test_reviewer_flow_runtime_parity.py``): the real
``merge_flow.build_claude_merger_stack`` from a real ``config/`` tree,
with only the external world (GitHub, git, CI, Linear, the channel push)
doubled.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hermes_orchestrator import merge_flow as merge_flow_module
from hermes_orchestrator.attribution_source import LiveAttributionSource
from hermes_orchestrator.ci_window import CircleCiIntakeGate, CiWindow
from hermes_orchestrator.codex_merger import _seat_dispatch_holder
from hermes_orchestrator.config import Settings, load_settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest
from hermes_orchestrator.emission import CandidateEmitter
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.github import MergeResult
from hermes_orchestrator.lead_outbox import LeadCorrectionOutbox
from hermes_orchestrator.manifests import (
    MANIFEST_VERSION,
    CandidateManifest,
    WakeEvent,
    read_manifest_snapshot,
    wake_event_for,
    write_manifest,
)
from hermes_orchestrator.merge import GitHubIntakeGate, IntegrationMerge
from hermes_orchestrator.merge_flow import _merged_candidate_proof
from hermes_orchestrator.merger_turns import MergerTurnService, TurnOutcome
from hermes_orchestrator.pull_request_publication import PublicationOutcome
from hermes_orchestrator.qa import QaRouter
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.review_intake import CandidateAdmission, CompositeIntakeGate
from hermes_orchestrator.reviews import ReviewService
from hermes_orchestrator.role_packages import (
    RolePackageSource,
    RolePackageStore,
    resolve_snapshot,
)
from hermes_orchestrator.settlement import MergeSettlements
from hermes_orchestrator.worktrees import WorktreeLeaseInput, WorktreeLeases
from tests.integration.test_fable_ready_acceptance import (
    FakeStatusPort,
    RecordingLinear,
)
from tests.pull_request_ownership_fixtures import every_pull_request_harness_opened
from tests.test_cli import invoke
from tests.test_codex_merger import (
    FakeRpc,
    _admission_merger,
    _seed_admission_channel,
)
from tests.test_emission import FakeGitRunner
from tests.test_merge import FakeGit, FakeGitHub, open_pull, open_summary

PROJECT = "alpha"
BASE = "4" * 40
CLAUDE_MODEL = "claude-fable-5-1"
ISSUES = (("ALP-101", 41), ("ALP-102", 42), ("ALP-103", 43))

#: Every table a reviewer-flow operation may touch, snapshotted WHOLE.
FLOW_TABLES = (
    "reviewer_channels",
    "wake_deliveries",
    "seat_packets",
    "channel_events",
    "lead_intake_deliveries",
    "submitted_verdicts",
    "reviews",
    "merge_settlements",
    "lead_corrections",
    "ci_merge_ledger",
    "candidate_provenance",
    "worker_bindings",
    "worktree_leases",
    "admitted_issues",
)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def candidate_sha(issue_index: int) -> str:
    return f"a{issue_index:02d}01".ljust(40, "c")


def merge_sha_for(candidate: str) -> str:
    return "e" + candidate[1:]


class ClaudeSeatDouble:
    """The channel hub's push to the reviewer seat and the seat's
    reaction: it sees exactly what ``ChannelHub.publish_pending`` would
    push, then runs the REAL ``packet-fetch`` CLI on its own connection."""

    def __init__(self, state_dir: Path) -> None:
        self._state_dir = state_dir
        self.fetches: list[dict[str, Any]] = []

    def pushed(self, session_id: str) -> list[str]:
        connection = sqlite3.connect(self._state_dir / "state.db")
        try:
            rows = connection.execute(
                "SELECT packet_id FROM seat_packets WHERE state = 'published' "
                "AND session_id = ? AND EXISTS (SELECT 1 FROM channel_events AS e "
                "WHERE e.kind = 'HARNESS_PACKET_READY' "
                "AND e.packet_id = seat_packets.packet_id "
                "AND e.session_id = seat_packets.session_id "
                "AND e.state = 'pending') ORDER BY created_at ASC, rowid ASC",
                (session_id,),
            ).fetchall()
        finally:
            connection.close()
        return [str(row[0]) for row in rows]

    def packet_fetch(self, session_id: str, packet_id: str) -> dict[str, Any]:
        result = invoke(
            [
                "--state-dir",
                str(self._state_dir),
                "packet-fetch",
                "--session",
                session_id,
                "--packet",
                packet_id,
                "--json",
            ]
        )
        payload = json.loads(result.stdout)
        payload["exit_code"] = result.exit_code
        self.fetches.append(payload)
        return payload

    def fetch_pushed(self, session_id: str) -> list[dict[str, Any]]:
        return [
            self.packet_fetch(session_id, packet_id)
            for packet_id in self.pushed(session_id)
        ]


class _AlreadyPublished:
    """GitHub publication double: the candidate's pull request already
    exists at the exact head, so publication is satisfied by reuse.
    ``while_claim_held`` fires once from inside the next ``ensure`` --
    i.e. while the calling deliverer HOLDS the wake's delivery claim."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []
        self.while_claim_held: Any = None

    def ensure(self, project_key: str, **request: Any) -> PublicationOutcome:
        self.calls.append(
            (project_key, str(request["head_ref"]), str(request["head_sha"]))
        )
        hook, self.while_claim_held = self.while_claim_held, None
        if hook is not None:
            hook(str(request["first_event_id"]))
        return PublicationOutcome(
            state="reused", pr_number=None, reason=None, publication_id=None
        )


@dataclass
class ExternalWorld:
    """Everything OUTSIDE the daemon; shared by every process over it."""

    seat: ClaudeSeatDouble
    github: FakeGitHub = field(default_factory=FakeGitHub)
    git: FakeGit = field(default_factory=FakeGit)
    git_runner: FakeGitRunner = field(default_factory=FakeGitRunner)
    ci: FakeStatusPort = field(default_factory=FakeStatusPort)
    linear: RecordingLinear = field(default_factory=RecordingLinear)
    publisher: _AlreadyPublished = field(default_factory=_AlreadyPublished)


@dataclass(frozen=True)
class Seat:
    cell_id: str
    generation: int
    session_id: str
    profile_alias: str
    lane_role: str


@dataclass(frozen=True)
class Candidate:
    issue_id: str
    sha: str
    branch: str
    pr_number: int
    event: WakeEvent
    delivery: Any


BUILDER = Seat("cell-builder-alpha", 3, "sess-builder-alpha", "max-b", "development")
REVIEWER = Seat("cell-reviewer-alpha", 2, "sess-reviewer-alpha", "max-r", "harness")
NEXT_SESSION = "sess-reviewer-alpha-next"


class SeatReviewerFlow:
    """The real Claude reviewer flow for one project over one migrated
    state database. A second instance over the same ``root`` is a second
    process: new service objects, a new connection, the same durable
    state and the same external world."""

    def __init__(self, root: Path, *, world: ExternalWorld | None = None) -> None:
        self.root = root
        self.state_dir = root / "state"
        first_boot = world is None
        if first_boot:
            self._write_config()
        self.world = world or ExternalWorld(seat=ClaudeSeatDouble(self.state_dir))
        self.settings: Settings = load_settings(root, self.state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.manifest_root = self.state_dir / "manifests"
        self.manifest_root.mkdir(parents=True, exist_ok=True)
        self.database = Database.open(self.state_dir / "state.db")
        self.events = EventStore(self.database)
        self.queue = QueueService(self.database, self.events, self.settings.projects)
        self.provenance_store = RolePackageStore(self.database)
        self.leases = WorktreeLeases(self.database, self.events)
        self._compose()
        if first_boot:
            self._seed_project()

    def _write_config(self) -> None:
        config = self.root / "config"
        config.mkdir(parents=True)
        prompts = self.root / "prompts"
        prompts.mkdir()
        for name in ("claude-merger.md", "claude-lead.md", "review-contract.md"):
            (prompts / name).write_text(f"# {name}\n", encoding="utf-8")
        repo = self.root / "repos" / PROJECT
        repo.mkdir(parents=True)
        (config / "projects.yaml").write_text(
            "\n".join(
                [
                    "projects:",
                    f"  {PROJECT}:",
                    "    linear_team: engineering",
                    f"    repo_path: {repo}",
                    "    integration_branch: main",
                    f"    github_repo: acme/{PROJECT}",
                    "    ci: none",
                ]
            )
            + "\n",
            "utf-8",
        )
        (config / "policies.yaml").write_text("mode: observe\n", "utf-8")
        (config / "roles.yaml").write_text(
            "\n".join(
                [
                    "projects:",
                    f"  {PROJECT}:",
                    "    merger:",
                    "      runtime: claude-code",
                    f"      model: {CLAUDE_MODEL}",
                ]
            )
            + "\n",
            "utf-8",
        )

    def _compose(self) -> None:
        def publication_target(project_key: str) -> tuple[str, str]:
            project = self.settings.projects[project_key]
            return project.github_repo, project.integration_branch

        world = self.world
        stack = merge_flow_module.build_claude_merger_stack(
            settings=self.settings,
            database=self.database,
            events=self.events,
            manifest_root=self.manifest_root,
            attribution_source=LiveAttributionSource(
                self.database, self.settings, events=self.events
            ),
            github=world.github,
            publisher=world.publisher,
            publication_target=publication_target,
            project_keys=[PROJECT],
            provenance_store=self.provenance_store,
        )
        self.merger: Any = stack.merger
        self.delivery: Any = stack.delivery
        self.contract_delivery: Any = stack.contract_delivery
        projects = self.settings.projects
        self.window = CiWindow(
            database=self.database, status=world.ci, max_unresolved=50
        )
        self.outbox = LeadCorrectionOutbox(
            database=self.database,
            events=self.events,
            project_for_issue=lambda issue_id: self.queue.get(issue_id).project_key,
        )
        self.admission = CandidateAdmission(
            channels=self.merger,
            manifest_root=self.manifest_root,
            branch_head=self._branch_head,
            base_policy=lambda project_key, base_sha: base_sha == BASE,
            intake_gate=CompositeIntakeGate(
                (
                    CircleCiIntakeGate(self.window, corrections=self.outbox),
                    GitHubIntakeGate(
                        projects=projects,
                        github=world.github,
                        harness_opened=every_pull_request_harness_opened,
                    ),
                )
            ),
            provenance_gate=self.provenance_store.implementer_blocker,
            merged_candidate_proof=_merged_candidate_proof(
                SimpleNamespace(projects=projects), world.github
            ),
        )
        self.reviews = ReviewService(
            database=self.database,
            events=self.events,
            projects=projects,
            queue=self.queue,
            github=world.github,
            merge=IntegrationMerge(
                projects=projects, github=world.github, git=world.git
            ),
            window=self.window,
            linear=world.linear,
            qa=QaRouter(database=self.database, events=self.events),
            lead=self.outbox,
            settlements=MergeSettlements(self.database, self.events),
            merger_runtime=lambda project_key: (
                self.settings.roles.resolve(project_key, "merger").runtime
            ),
        )
        self.emitter = CandidateEmitter(
            projects=projects,
            git=world.git_runner,
            manifest_root=self.manifest_root,
            delivery=self.contract_delivery,
            provenance_store=self.provenance_store,
            implementer_seat=lambda project_key, issue_id: (
                BUILDER.cell_id,
                BUILDER.generation,
            ),
        )
        self.turns = MergerTurnService(
            database=self.database,
            projects=projects,
            merger=self.merger,
            admission=self.admission,
            reviews=self.reviews,
            reports=stack.reports,
            github=world.github,
            lead=self.outbox,
            window=self.window,
            manifest_root=self.manifest_root,
            delivery=self.contract_delivery,
        )

    def _branch_head(self, project_key: str, branch: str) -> str:
        for summary in self.world.github.open_pulls:
            if summary.head_ref == branch:
                return summary.head_sha
        return ""

    def _seed_seat(self, seat: Seat) -> None:
        stamp = _now()
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO project_cells(cell_id, project_key, state, "
                "profile_alias, session_id, created_at, updated_at, lane_role) "
                "VALUES (?, ?, 'active', ?, ?, ?, ?, ?)",
                (
                    seat.cell_id,
                    PROJECT,
                    seat.profile_alias,
                    seat.session_id,
                    stamp,
                    stamp,
                    seat.lane_role,
                ),
            )
            connection.execute(
                "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
                "session_id, profile_alias, state, bound_at) "
                "VALUES (?, ?, ?, ?, ?, 'active', ?)",
                (
                    f"wb-{seat.cell_id}-{seat.generation}",
                    seat.cell_id,
                    seat.generation,
                    seat.session_id,
                    seat.profile_alias,
                    stamp,
                ),
            )
            connection.execute(
                "INSERT INTO channel_registrations(registration_id, project_key, "
                "cell_id, session_id, profile_alias, generation, state, "
                "connected_at) VALUES (?, ?, ?, ?, ?, ?, 'active', ?)",
                (
                    f"reg-{seat.cell_id}-{seat.generation}",
                    PROJECT,
                    seat.cell_id,
                    seat.session_id,
                    seat.profile_alias,
                    seat.generation,
                    stamp,
                ),
            )

    def _seed_project(self) -> None:
        self._seed_seat(BUILDER)
        self.provenance_store.bind(
            BUILDER.cell_id,
            BUILDER.generation,
            resolve_snapshot(
                RolePackageSource(
                    package_id=f"{PROJECT}-implementer-v1",
                    role="implementer",
                    instructions="do the work",
                    required_skills=(),
                    optional_skills=(),
                    goal="ship it",
                    policy={},
                    binding={},
                )
            ),
        )
        self._seed_seat(REVIEWER)

    def reviewer_seat_cli(self, action: str, session_id: str, generation: int) -> Any:
        """The real ``hermes-orchestrator reviewer-seat bind|rotate``."""

        result = invoke(
            [
                "--repo-root",
                str(self.root),
                "--state-dir",
                str(self.state_dir),
                "reviewer-seat",
                action,
                "--project",
                PROJECT,
                "--session",
                session_id,
                "--expected-generation",
                str(generation),
                "--json",
            ]
        )
        return SimpleNamespace(
            exit_code=result.exit_code, payload=json.loads(result.stdout)
        )

    def rotate_reviewer_seat(self) -> None:
        """The seat's worker binding rotates to a new session at the next
        generation, then the real ``reviewer-seat rotate`` moves the
        channel onto it (generation bumped by exactly one)."""

        stamp = _now()
        with self.database.transaction() as connection:
            connection.execute(
                "UPDATE worker_bindings SET state = 'retired', retired_at = ?, "
                "retired_reason = 'rotated' WHERE cell_id = ? AND generation = ?",
                (stamp, REVIEWER.cell_id, REVIEWER.generation),
            )
            connection.execute(
                "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
                "session_id, profile_alias, state, bound_at) "
                "VALUES (?, ?, ?, ?, ?, 'active', ?)",
                (
                    f"wb-{REVIEWER.cell_id}-{REVIEWER.generation + 1}",
                    REVIEWER.cell_id,
                    REVIEWER.generation + 1,
                    NEXT_SESSION,
                    REVIEWER.profile_alias,
                    stamp,
                ),
            )
        rotated = self.reviewer_seat_cli(
            "rotate", NEXT_SESSION, REVIEWER.generation + 1
        )
        assert rotated.exit_code == 0, rotated.payload
        assert rotated.payload["generation"] == REVIEWER.generation + 1
        assert rotated.payload["state"] == "ready"

    def channel(self) -> Any:
        channel = self.merger.read_channel(PROJECT)
        assert channel is not None
        return channel

    def stage(self, issue_id: str, sha: str, *, pr_number: int) -> str:
        """Point the external git/GitHub world at this candidate."""

        branch = f"feature/{issue_id.lower()}"
        repository = self.settings.projects[PROJECT].github_repo
        try:
            self.queue.get(issue_id)
        except KeyError:
            self.queue.admit(
                AdmissionRequest(
                    issue_id=issue_id,
                    project_key=PROJECT,
                    linear_priority=1,
                    admitted_by="operator",
                    instruction_id=f"chat-{issue_id}",
                )
            )
            (self.root / "worktrees" / issue_id).mkdir(parents=True, exist_ok=True)
            self.leases.register(
                WorktreeLeaseInput(
                    project_key=PROJECT,
                    issue_id=issue_id,
                    repo_path=str(self.settings.projects[PROJECT].repo_path),
                    path=str(self.root / "worktrees" / issue_id),
                    branch=branch,
                    remote="origin",
                )
            )
        world = self.world
        world.git_runner.responses = {
            ("status", "--porcelain"): "",
            ("rev-parse", "HEAD"): sha + "\n",
            ("rev-parse", "--abbrev-ref", "HEAD"): branch + "\n",
            ("fetch", "--", "origin", "main"): "",
            ("fetch", "--", "origin", branch): "",
            ("rev-parse", f"origin/{branch}"): sha + "\n",
            ("merge-base", "HEAD", "origin/main"): BASE + "\n",
            ("diff", "--name-only", BASE, sha): "src/app.py\n",
        }
        pull = {
            "number": pr_number,
            "head_sha": sha,
            "head_ref": branch,
            "repository": repository,
            "head_repository": repository,
            "base_repository": repository,
        }
        world.github.open_pulls = (open_summary(**pull),)
        world.github.full_pulls = {pr_number: open_pull(**pull)}
        merge_sha = merge_sha_for(sha)
        world.github.merge_result = MergeResult(merge_sha, already_merged=False)
        world.git.ancestor[(merge_sha, "origin/main")] = True
        world.git.ancestor[(sha, merge_sha)] = False
        world.git.trees[merge_sha] = "tree-" + sha
        world.git.trees[sha] = "tree-" + sha
        return branch

    def emit(self, issue_id: str, sha: str, *, pr_number: int) -> Candidate:
        """``candidate submit``'s owner: freeze the manifest, register the
        wake, and hand it to the project's delivery owner."""

        branch = self.stage(issue_id, sha, pr_number=pr_number)
        emitted = asyncio.run(
            self.emitter.emit(
                PROJECT, issue_id, verification=(("uv run pytest -q", "passed"),)
            )
        )
        return Candidate(
            issue_id=issue_id,
            sha=sha,
            branch=branch,
            pr_number=pr_number,
            event=emitted.event,
            delivery=emitted.delivery,
        )

    def deliver(self, event: WakeEvent) -> Any:
        """The delivery owner, (re)delivering this exact wake."""

        return asyncio.run(self.contract_delivery.deliver(PROJECT, event))

    def tick(self) -> Any:
        """The daemon tick: release the next releasable candidate."""

        return asyncio.run(self.turns.release_next_candidate(PROJECT))

    def seat_receives(self, session_id: str = REVIEWER.session_id) -> list[Any]:
        return self.world.seat.fetch_pushed(session_id)

    def submit(self, candidate: Candidate) -> TurnOutcome:
        """The ``submit-review`` handler's own sequence: inline admission
        reconcile, then ``MergerTurnService.submit_review``."""

        channel = self.channel()
        self.stage(candidate.issue_id, candidate.sha, pr_number=candidate.pr_number)
        verdict = json.dumps(
            {
                "verdict": "approved",
                "repository": self.settings.projects[PROJECT].github_repo,
                "branch": candidate.branch,
                "reviewed_sha": candidate.sha,
                "packets": [],
            }
        )

        async def _reconcile_then_submit() -> TurnOutcome:
            with suppress(AttributeError):
                await self.delivery.reconcile_dispatched_admission(
                    PROJECT, candidate.event.event_id
                )
            return await self.turns.submit_review(
                PROJECT,
                issue_id=candidate.issue_id,
                event_id=candidate.event.event_id,
                candidate_sha=candidate.sha,
                reviewed_thread_id=channel.thread_id,
                reviewed_generation=channel.generation,
                verdict_json=verdict,
            )

        return asyncio.run(_reconcile_then_submit())

    # -- observation ----------------------------------------------------------

    def rows(
        self, table: str, where: str = "", params: tuple[Any, ...] = ()
    ) -> list[dict[str, Any]]:
        cursor = self.database.execute(
            f"SELECT * FROM {table} {where} ORDER BY rowid", params
        )
        return [dict(row) for row in cursor.fetchall()]

    def wake(self, candidate: Candidate) -> dict[str, Any]:
        (row,) = self.rows(
            "wake_deliveries", "WHERE event_id = ?", (candidate.event.event_id,)
        )
        return row

    def packets_for(self, candidate: Candidate) -> list[dict[str, Any]]:
        return self.rows(
            "seat_packets",
            "WHERE body LIKE ?",
            (f"% event={candidate.event.event_id} %",),
        )

    def event_types(self, candidate: Candidate, prefix: str = "") -> list[str]:
        rows = self.database.execute(
            "SELECT event_type FROM events WHERE correlation_id = ? "
            "AND event_type LIKE ? ORDER BY sequence",
            (candidate.event.event_id, prefix + "%"),
        ).fetchall()
        return [str(row["event_type"]) for row in rows]

    def events_after(self, sequence: int) -> list[tuple[str, str | None]]:
        rows = self.database.execute(
            "SELECT event_type, correlation_id FROM events WHERE sequence > ? "
            "ORDER BY sequence",
            (sequence,),
        ).fetchall()
        return [(str(row["event_type"]), row["correlation_id"]) for row in rows]

    def last_sequence(self) -> int:
        return int(
            self.database.execute(
                "SELECT COALESCE(MAX(sequence), 0) FROM events"
            ).fetchone()[0]
        )

    def snapshot(self) -> dict[str, Any]:
        """Every row of every flow table, plus the events total."""

        state: dict[str, Any] = {table: self.rows(table) for table in FLOW_TABLES}
        state["events"] = int(
            self.database.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        )
        return state

    def holder(self) -> str | None:
        with self.database.transaction() as connection:
            return _seat_dispatch_holder(connection, PROJECT)

    def close(self) -> None:
        self.database.close()


def _receipt(row: dict[str, Any]) -> tuple[Any, ...]:
    return (
        row["dispatch_key"],
        row["dispatch_thread_id"],
        row["dispatch_generation"],
        row["dispatched_at"],
        row["input_digest"],
    )


NO_RECEIPT = (None, None, None, None, None)


def _counts(snapshot: dict[str, Any]) -> dict[str, int]:
    return {
        table: len(rows) if isinstance(rows, list) else rows
        for table, rows in snapshot.items()
    }


def _without(rows: list[dict[str, Any]], *columns: str) -> list[dict[str, Any]]:
    return [
        {key: value for key, value in row.items() if key not in columns} for row in rows
    ]


@pytest.fixture
def flow(tmp_path: Path) -> Any:
    harness = SeatReviewerFlow(tmp_path)
    bound = harness.reviewer_seat_cli("bind", REVIEWER.session_id, REVIEWER.generation)
    assert bound.exit_code == 0, bound.payload
    try:
        yield harness
    finally:
        harness.close()


def _emit_burst(flow: SeatReviewerFlow) -> list[Candidate]:
    return [
        flow.emit(issue_id, candidate_sha(index), pr_number=pr_number)
        for index, (issue_id, pr_number) in enumerate(ISSUES, start=1)
    ]


# ---------------------------------------------------------------------------
# 1. normal success + follow-on lifecycle: burst arrival drains one at a time
# ---------------------------------------------------------------------------


def test_burst_arrival_dispatches_one_packet_and_drains_in_fifo_order(
    flow: SeatReviewerFlow,
) -> None:
    channel = flow.channel()
    burst = _emit_burst(flow)
    head, second, third = burst

    # Exactly one packet is out: the head's, to the current seat.
    assert (head.delivery.delivered, head.delivery.reason) == (
        False,
        "seat_receipt_pending",
    )
    for queued in (second, third):
        assert (queued.delivery.delivered, queued.delivery.reason) == (
            False,
            "candidate_queued",
        )
    (packet,) = flow.rows("seat_packets")
    head_wake = flow.wake(head)
    assert packet["state"] == "published"
    assert packet["dispatch_key"] == head_wake["dispatch_key"]
    assert (packet["seat_id"], packet["seat_generation"]) == (
        channel.thread_id,
        channel.generation,
    )
    assert head_wake["state"] == "pending"
    assert (head_wake["dispatch_thread_id"], head_wake["dispatch_generation"]) == (
        channel.thread_id,
        channel.generation,
    )
    for queued in (second, third):
        row = flow.wake(queued)
        assert (row["state"], row["claim_token"]) == ("pending", None)
        assert _receipt(row) == NO_RECEIPT
        assert flow.packets_for(queued) == []
        assert flow.event_types(queued, "wake_admission.") == []
    assert len(flow.rows("channel_events")) == 1
    assert flow.holder() == head.event.event_id

    admitted_order: list[str] = []
    for position, candidate in enumerate(burst):
        behind = burst[position + 1 :]
        # The seat has exactly this candidate's packet to fetch.
        (fetched,) = flow.seat_receives()
        assert fetched["exit_code"] == 0
        assert fetched["packet_id"] == flow.wake(candidate)["dispatch_key"][:32]
        # Fetched but not yet admitted: still ``pending``, still holding.
        assert flow.wake(candidate)["state"] == "pending"
        assert flow.holder() == candidate.event.event_id
        for queued in behind:
            refused = flow.deliver(queued.event)
            assert (refused.delivered, refused.reason) == (False, "candidate_queued")
            assert _receipt(flow.wake(queued)) == NO_RECEIPT

        released = flow.tick()
        assert released is not None
        assert released.event_id == candidate.event.event_id
        assert (released.delivered, released.reason) == (
            True,
            "channel_receipt_admitted",
        )
        assert flow.wake(candidate)["state"] == "delivered"
        admitted_order.append(candidate.event.event_id)
        # Admitted and unsettled: the per-row gate holds; nothing moves.
        assert flow.tick() is None
        for queued in behind:
            assert _receipt(flow.wake(queued)) == NO_RECEIPT

        assert flow.submit(candidate).kind == "merged"
        assert flow.wake(candidate)["state"] == "completed"

        # Settled: the next one, and only the next one, goes out.
        if behind:
            if _receipt(flow.wake(behind[0])) == NO_RECEIPT:
                released = flow.tick()
                assert released is not None
                assert released.event_id == behind[0].event.event_id
                assert (released.delivered, released.reason) == (
                    False,
                    "seat_receipt_pending",
                )
            assert flow.holder() == behind[0].event.event_id
            assert len(flow.packets_for(behind[0])) == 1
            for queued in behind[1:]:
                assert _receipt(flow.wake(queued)) == NO_RECEIPT
                assert flow.packets_for(queued) == []
            assert len(flow.rows("seat_packets", "WHERE state = 'published'")) == 1

    wakes = flow.rows("wake_deliveries")
    assert [row["event_id"] for row in wakes] == [c.event.event_id for c in burst]
    assert {row["state"] for row in wakes} == {"completed"}
    assert [
        row["event_id"] for row in sorted(wakes, key=lambda row: row["admitted_at"])
    ] == admitted_order
    assert admitted_order == [c.event.event_id for c in burst]
    packets = flow.rows("seat_packets")
    assert [p["state"] for p in packets] == ["received"] * 3
    assert [p["dispatch_key"] for p in packets] == [w["dispatch_key"] for w in wakes]
    assert len(flow.world.seat.fetches) == 3
    for candidate in burst:
        assert flow.event_types(candidate, "wake_admission.dispatched") == [
            "wake_admission.dispatched"
        ]
        assert flow.event_types(candidate, "wake_admission.requested") == [
            "wake_admission.requested"
        ]
        assert flow.event_types(candidate, "wake_admission.receipt_cleared") == []
    assert len(flow.world.github.merge_calls) == 3
    assert flow.holder() is None
    assert flow.tick() is None


# ---------------------------------------------------------------------------
# 2. duplicate / replay while held
# ---------------------------------------------------------------------------


def test_redelivery_while_held_is_idempotent(flow: SeatReviewerFlow) -> None:
    head, second, third = _emit_burst(flow)
    before = flow.snapshot()
    sequence = flow.last_sequence()

    # The head is never blocked by its own receipt: both the delivery
    # owner and the tick reach it again, and neither re-sends anything.
    replay = flow.deliver(head.event)
    assert (replay.delivered, replay.reason) == (False, "seat_receipt_pending")
    released = flow.tick()
    assert released is not None
    assert released.event_id == head.event.event_id
    assert (released.delivered, released.reason) == (False, "seat_receipt_pending")

    after = flow.snapshot()
    assert {k: v for k, v in _counts(after).items() if k != "events"} == {
        k: v for k, v in _counts(before).items() if k != "events"
    }
    # The only journal growth is the delivery owner's own diagnostic, one
    # per redelivery of the HEAD: no dispatch, no request, no clear.
    assert (
        flow.events_after(sequence)
        == [("wake_admission.retry_pending", head.event.event_id)] * 2
    )
    for table in FLOW_TABLES:
        if table in ("wake_deliveries", "reviewer_channels"):
            continue
        assert after[table] == before[table], table
    # The head's claim was taken and released: only its attempt counter
    # and stamp move. Its receipt is the FIRST dispatch's, untouched.
    assert _without(after["wake_deliveries"], "attempts", "updated_at") == _without(
        before["wake_deliveries"], "attempts", "updated_at"
    )
    assert after["wake_deliveries"][1:] == before["wake_deliveries"][1:]
    assert _without(after["reviewer_channels"], "updated_at") == _without(
        before["reviewer_channels"], "updated_at"
    )

    # A QUEUED wake redelivered while held is refused before any claim:
    # zero events, and nothing but the channel's heartbeat stamp moves.
    held = flow.snapshot()
    for queued in (second, third):
        refused = flow.deliver(queued.event)
        assert (refused.delivered, refused.reason) == (False, "candidate_queued")
    assert flow.merger.releasable_exact_candidate(PROJECT, third.event.event_id) is None
    exact = flow.merger.releasable_exact_candidate(PROJECT, head.event.event_id)
    assert exact is not None and exact.event_id == head.event.event_id
    refused_state = flow.snapshot()
    assert refused_state["events"] == held["events"]
    for table in FLOW_TABLES:
        if table == "reviewer_channels":
            continue
        assert refused_state[table] == held[table], table
    assert _without(refused_state["reviewer_channels"], "updated_at") == _without(
        held["reviewer_channels"], "updated_at"
    )
    assert len(flow.rows("seat_packets")) == 1


# ---------------------------------------------------------------------------
# 3. stale receipt: never a permanent hold
# ---------------------------------------------------------------------------


def test_stale_generation_receipt_is_cleared_and_head_redispatched_once(
    flow: SeatReviewerFlow,
) -> None:
    head, second, third = _emit_burst(flow)
    stale = flow.wake(head)
    assert flow.holder() == head.event.event_id

    flow.rotate_reviewer_seat()

    # The receipt named the retired generation: the rotation's own
    # transaction cleared it, superseded its orphan packet and journaled
    # the hand-back, so it holds nothing and the wake is a clean
    # ``pending`` row again.
    channel = flow.channel()
    assert (channel.thread_id, channel.generation) == (
        REVIEWER.cell_id,
        REVIEWER.generation + 1,
    )
    assert stale["dispatch_generation"] == REVIEWER.generation
    requeued = flow.wake(head)
    assert requeued["state"] == "pending"
    assert _receipt(requeued) == NO_RECEIPT
    (orphan,) = flow.packets_for(head)
    assert (orphan["dispatch_key"], orphan["state"]) == (
        stale["dispatch_key"],
        "superseded",
    )
    assert flow.event_types(head, "wake.requeued_for_seat_rotation") == [
        "wake.requeued_for_seat_rotation"
    ]
    assert flow.holder() is None

    # The ordinary release dispatches the HEAD to the current seat.
    released = flow.tick()
    assert released is not None
    assert released.event_id == head.event.event_id
    assert (released.delivered, released.reason) == (False, "seat_receipt_pending")
    fresh = flow.wake(head)
    assert fresh["dispatch_key"] != stale["dispatch_key"]
    assert (fresh["dispatch_thread_id"], fresh["dispatch_generation"]) == (
        REVIEWER.cell_id,
        REVIEWER.generation + 1,
    )
    old_packet, new_packet = flow.packets_for(head)
    assert (old_packet["dispatch_key"], old_packet["state"]) == (
        stale["dispatch_key"],
        "superseded",
    )
    assert (
        new_packet["dispatch_key"],
        new_packet["state"],
        new_packet["seat_generation"],
        new_packet["session_id"],
    ) == (fresh["dispatch_key"], "published", REVIEWER.generation + 1, NEXT_SESSION)
    # The rotation already cleared the receipt: the deliverer's own
    # moved-binding branch had nothing left to clear.
    assert flow.event_types(head, "wake_admission.receipt_cleared") == []
    assert flow.holder() == head.event.event_id

    # Exactly once: every further release reaches the same packet.
    for _ in range(2):
        again = flow.tick()
        assert again is not None and again.event_id == head.event.event_id
        assert again.reason == "seat_receipt_pending"
    assert len(flow.packets_for(head)) == 2
    assert (
        flow.event_types(head, "wake_admission.dispatched")
        == ["wake_admission.dispatched"] * 2
    )
    assert flow.event_types(head, "wake_admission.receipt_cleared") == []
    assert flow.event_types(head, "wake.requeued_for_seat_rotation") == [
        "wake.requeued_for_seat_rotation"
    ]
    for queued in (second, third):
        assert _receipt(flow.wake(queued)) == NO_RECEIPT
        assert flow.packets_for(queued) == []

    # And the queue still drains in order on the rotated seat.
    for candidate in (head, second, third):
        (fetched,) = flow.seat_receives(NEXT_SESSION)
        assert fetched["exit_code"] == 0
        released = flow.tick()
        assert released is not None
        assert released.event_id == candidate.event.event_id
        assert released.reason == "channel_receipt_admitted"
        assert flow.submit(candidate).kind == "merged"
        if flow.holder() is None:
            flow.tick()
    assert {row["state"] for row in flow.rows("wake_deliveries")} == {"completed"}
    assert [p["state"] for p in flow.rows("seat_packets")] == [
        "superseded",
        "received",
        "received",
        "received",
    ]


def test_stale_generation_receipt_does_not_fence_another_wake(
    flow: SeatReviewerFlow,
) -> None:
    head, second, _third = _emit_burst(flow)
    assert flow.deliver(second.event).reason == "candidate_queued"

    flow.rotate_reviewer_seat()

    # Delivered directly (not through the FIFO release), the second wake
    # is no longer fenced by the head's receipt: that receipt is bound to
    # a generation that no longer exists.
    result = flow.deliver(second.event)
    assert (result.delivered, result.reason) == (False, "seat_receipt_pending")
    (packet,) = flow.packets_for(second)
    assert (packet["state"], packet["seat_generation"]) == (
        "published",
        REVIEWER.generation + 1,
    )
    assert flow.holder() == second.event.event_id
    # The live dispatch now holds the head in turn -- never two out.
    refused = flow.deliver(head.event)
    assert (refused.delivered, refused.reason) == (False, "candidate_queued")
    assert len(flow.rows("seat_packets", "WHERE seat_generation = ?", (3,))) == 1
    # The release offers the HOLDER itself, not the older pending head.
    released = flow.tick()
    assert released is not None and released.event_id == second.event.event_id


# ---------------------------------------------------------------------------
# 4. competing mutation: two connections, two different wakes
# ---------------------------------------------------------------------------


@pytest.fixture
def unbound_flow(tmp_path: Path) -> Any:
    harness = SeatReviewerFlow(tmp_path)
    try:
        yield harness
    finally:
        harness.close()


def _two_undispatched_wakes(flow: SeatReviewerFlow) -> tuple[Candidate, Candidate]:
    """Two wakes registered while no reviewer channel exists: both durably
    ``pending``, neither dispatched. Binding the seat afterwards leaves
    two different wakes equally free to be claimed."""

    first = flow.emit("ALP-101", candidate_sha(1), pr_number=41)
    second = flow.emit("ALP-102", candidate_sha(2), pr_number=42)
    for candidate in (first, second):
        assert candidate.delivery.delivered is False
        row = flow.wake(candidate)
        assert (row["state"], row["claim_token"]) == ("pending", None)
        assert _receipt(row) == NO_RECEIPT
    assert flow.rows("seat_packets") == []
    bound = flow.reviewer_seat_cli("bind", REVIEWER.session_id, REVIEWER.generation)
    assert bound.exit_code == 0, bound.payload
    return first, second


def test_two_connections_racing_two_wakes_dispatch_exactly_one(
    unbound_flow: SeatReviewerFlow,
) -> None:
    flow = unbound_flow
    first, second = _two_undispatched_wakes(flow)
    before = {c.event.event_id: flow.wake(c) for c in (first, second)}
    sequence = flow.last_sequence()

    barrier = threading.Barrier(2)
    results: dict[str, Any] = {}
    errors: list[BaseException] = []

    def process(candidate: Candidate) -> None:
        try:
            rival = SeatReviewerFlow(flow.root, world=flow.world)
            try:
                barrier.wait(timeout=30)
                results[candidate.event.event_id] = rival.deliver(candidate.event)
            finally:
                rival.close()
        except BaseException as error:  # surfaced by the assertion below
            errors.append(error)

    threads = [threading.Thread(target=process, args=(c,)) for c in (first, second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
        assert not thread.is_alive()
    assert errors == []

    reasons = {event_id: result.reason for event_id, result in results.items()}
    assert sorted(reasons.values()) == ["candidate_queued", "seat_receipt_pending"]
    (winner_id,) = [e for e, r in reasons.items() if r == "seat_receipt_pending"]
    (loser_id,) = [e for e, r in reasons.items() if r == "candidate_queued"]

    # One dispatch, one packet, one push.
    (packet,) = flow.rows("seat_packets")
    (winner_row,) = flow.rows("wake_deliveries", "WHERE event_id = ?", (winner_id,))
    assert packet["dispatch_key"] == winner_row["dispatch_key"]
    assert packet["state"] == "published"
    assert len(flow.rows("channel_events")) == 1
    assert flow.holder() == winner_id
    # The loser wrote nothing: its row is byte-for-byte what it was, and
    # no event anywhere names it.
    (loser_row,) = flow.rows("wake_deliveries", "WHERE event_id = ?", (loser_id,))
    assert loser_row == before[loser_id]
    written = flow.events_after(sequence)
    assert [kind for kind, correlation in written if correlation == loser_id] == []
    assert [kind for kind, _ in written if kind == "wake_admission.dispatched"] == [
        "wake_admission.dispatched"
    ]


def test_rival_connection_is_refused_inside_and_after_the_winners_claim(
    unbound_flow: SeatReviewerFlow,
) -> None:
    """Deterministic interleaving: a second process reaches for a
    DIFFERENT wake (a) at the exact moment the winner holds its delivery
    claim and (b) right after the winner released it back to ``pending``
    with its packet out. There is no gap between the two fences."""

    flow = unbound_flow
    first, second = _two_undispatched_wakes(flow)
    observed: list[Any] = []
    errors: list[BaseException] = []

    def rival_delivers_second(label: str) -> None:
        def run() -> None:
            try:
                rival = SeatReviewerFlow(flow.root, world=flow.world)
                try:
                    (row,) = rival.rows(
                        "wake_deliveries",
                        "WHERE event_id = ?",
                        (first.event.event_id,),
                    )
                    before = rival.snapshot()
                    result = rival.deliver(second.event)
                    after = rival.snapshot()
                    observed.append((label, row["state"], result, before, after))
                finally:
                    rival.close()
            except BaseException as error:  # surfaced by the assertion below
                errors.append(error)

        thread = threading.Thread(target=run)
        thread.start()
        thread.join(timeout=60)
        assert not thread.is_alive()

    flow.world.publisher.while_claim_held = lambda _event_id: rival_delivers_second(
        "inside_claim"
    )
    winner = flow.deliver(first.event)
    assert (winner.delivered, winner.reason) == (False, "seat_receipt_pending")
    rival_delivers_second("after_release")

    assert errors == []
    inside, after_release = observed
    assert (inside[0], inside[1]) == ("inside_claim", "claimed")
    assert (after_release[0], after_release[1]) == ("after_release", "pending")
    for _label, _state, result, before, after in observed:
        assert (result.delivered, result.reason) == (False, "candidate_queued")
        # Zero writes but the channel's heartbeat stamp.
        assert after["events"] == before["events"]
        for table in FLOW_TABLES:
            if table == "reviewer_channels":
                continue
            assert after[table] == before[table], table
        assert _without(after["reviewer_channels"], "updated_at") == _without(
            before["reviewer_channels"], "updated_at"
        )
    assert len(flow.rows("seat_packets")) == 1
    assert _receipt(flow.wake(second)) == NO_RECEIPT
    assert flow.holder() == first.event.event_id


# ---------------------------------------------------------------------------
# 5. Codex-routed projects: the new fence never applies
# ---------------------------------------------------------------------------


def _codex_wake(root: Path, index: int) -> tuple[WakeEvent, Any]:
    root.mkdir(exist_ok=True)
    manifest = CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id=f"evt-codex-{index}",
        status="FABLE_READY",
        candidate_sha=str(index) * 40,
        base_sha="f" * 40,
        branch=f"feature/eng-{index}",
        linear_issues=(f"ENG-{index}",),
        changed_files=("src/app.py",),
        verification=(("uv run pytest -q", "142 passed"),),
        blockers=(),
        created_at="2026-08-27T12:00:00+00:00",
    )
    write_manifest(root, manifest, head_sha=str(index) * 40)
    event = wake_event_for(manifest, root / f"evt-codex-{index}.json")
    snapshot = read_manifest_snapshot(
        Path(event.manifest_path), root=root, expected_digest=event.manifest_digest
    )
    return event, snapshot


def test_codex_pending_receipt_on_the_current_channel_holds_nothing(
    tmp_path: Path,
) -> None:
    """A Codex wake keeps its receipt across a failed attempt, bound to
    the CURRENT thread and generation. No ``seat_packets`` row exists for
    it, so it is not a seat dispatch and the Codex release behavior is
    exactly what it was: a second wake is claimed, the oldest pending
    wake is the next releasable one, and a targeted retry passes it."""

    project_key = "agent-orchestration"
    database = Database.open(tmp_path / "state.db")
    try:
        merger = _admission_merger(database, FakeRpc(), project_key)
        _seed_admission_channel(
            database, project_key, thread_id="thr_codex", generation=4
        )
        first_event, first_snapshot = _codex_wake(tmp_path / "manifests", 1)
        second_event, second_snapshot = _codex_wake(tmp_path / "manifests", 2)

        first = merger.register_wake(project_key, first_event, manifest=first_snapshot)
        assert first.claim_token is not None
        dispatch = merger.record_wake_dispatch(
            project_key,
            first_event.event_id,
            claim_token=first.claim_token,
            thread_id="thr_codex",
            generation=4,
            input_digest="digest-codex",
        )
        assert dispatch is not None
        merger.record_wake_attempt_failed(
            project_key, first_event.event_id, claim_token=first.claim_token
        )
        row = database.execute(
            "SELECT state, dispatch_key, dispatch_thread_id, dispatch_generation "
            "FROM wake_deliveries WHERE event_id = ?",
            (first_event.event_id,),
        ).fetchone()
        assert tuple(row) == ("pending", dispatch.dispatch_key, "thr_codex", 4)
        assert database.execute("SELECT COUNT(*) FROM seat_packets").fetchone()[0] == 0

        with database.transaction() as connection:
            assert _seat_dispatch_holder(connection, project_key) is None
        exact = merger.releasable_exact_candidate(project_key, second_event.event_id)
        assert exact is None  # not registered yet
        second = merger.register_wake(
            project_key, second_event, manifest=second_snapshot
        )
        assert (second.state, second.claim_token is not None) == ("pending", True)
        assert second.claim_token is not None
        merger.record_wake_attempt_failed(
            project_key, second_event.event_id, claim_token=second.claim_token
        )
        head = merger.next_releasable_candidate(project_key)
        assert head is not None and head.event_id == first_event.event_id
        exact = merger.releasable_exact_candidate(project_key, second_event.event_id)
        assert exact is not None and exact.event_id == second_event.event_id
    finally:
        database.close()
