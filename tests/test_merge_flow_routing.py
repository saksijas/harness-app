"""INFRA-393 critique C1/M5/I4: the multi-runtime merger-stack routers.

Every test here builds the REAL ``build_merge_flow`` composition over a
real migrated SQLite database, with one project on codex (``demo``) and
one on claude-code (``claude-proj``), and drives the production entry
points (``CandidateEmitter.emit``, ``MergerTurnService.submit_review``,
``MergerTurnService.retry_stalled_wakes_for_issue``,
``MergeFlow.record_ci_repair_merged``) through the routed objects. Only
process/network seams are swapped for doubles -- the wiring under test
is exactly what ``build_merge_flow`` constructed.

The two projects use DISTINCT identities throughout (thread ids, cell
ids, sessions, issue ids, shas), so a call that reached the wrong stack
cannot pass by coincidence.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.claude_merger_delivery import ClaudeMergerDelivery
from hermes_orchestrator.codex_merger import CodexMerger, ContractAwareDelivery
from hermes_orchestrator.codex_queue import CodexQueueDelivery
from hermes_orchestrator.codex_rpc import MISSING_OWNER_ADAPTER, RpcNotification
from hermes_orchestrator.config import load_settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.merge import ProvenMerge
from hermes_orchestrator.merge_flow import (
    MergeFlow,
    MergerStackRoutingRefused,
    RoutedChannels,
    RoutedDelivery,
    RoutedReports,
    RoutedRpcUnavailable,
    build_merge_flow,
)
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.reviewer_channel_store import (
    SeatReviewerChannels,
    SeatRuntimeUnsupported,
)
from hermes_orchestrator.verdicts import CorrectionPacket
from hermes_orchestrator.worktrees import WorktreeLeaseInput
from tests.test_codex_merger import FakeRpc
from tests.test_codex_queue import FakeQueueProcessFactory
from tests.test_emission import HEAD, _non_trivial_git
from tests.test_merge_flow import (
    _bind_implementer_seat,
    _FakeKeychain,
    _merged_corrective_pull,
    _NullLinear,
    _RepairFakeGithub,
    _RepairFakeMergeProver,
    _sha40,
    _two_runtime_repo,
)

CODEX_PROJECT = "demo"
CODEX_REPOSITORY = "owner/demo"
CODEX_THREAD = "thr-codex-demo"
CLAUDE_PROJECT = "claude-proj"
CLAUDE_REPOSITORY = "owner/claude-proj"
CLAUDE_CELL = "cell-claude-reviewer"
CLAUDE_SESSION = "sess-claude-reviewer"
_STAMP = "2026-09-20T00:00:00+00:00"


class _QueueRpc:
    """The bounded queue/start connection double: reports the last
    queued envelope as the idle head, created AFTER dispatch."""

    def __init__(self, processes: FakeQueueProcessFactory) -> None:
        self._processes = processes

    async def start(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        if method == "thread/queue/list":
            messages = self._processes.messages()
            return {
                "items": [
                    {
                        "id": "queue-item-1",
                        "text": messages[-1] if messages else "",
                        "createdAt": (
                            datetime.now(UTC) + timedelta(seconds=5)
                        ).isoformat(),
                    }
                ]
            }
        if method in ("thread/turns/list", "thread/items/list"):
            return {"data": []}
        return {}


class _ReportsRpc:
    """The Codex report source's RPC seam: records every thread it is
    asked about and answers with one completed agent report."""

    def __init__(self) -> None:
        self.threads: list[str] = []

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        assert params is not None
        self.threads.append(str(params["threadId"]))
        if method == "thread/read":
            return {"thread": {"id": params["threadId"]}}
        if method == "thread/turns/list":
            return {"data": [{"id": "turn-1", "status": "completed"}]}
        return {
            "data": [{"item": {"type": "agentMessage", "text": "codex report"}}]
        }


@dataclass
class _Spy:
    """Records which STACK's store served each call, then calls through."""

    calls: list[tuple[str, str, str]] = field(default_factory=list)

    def watch(self, label: str, store: Any, name: str, *, key_index: int) -> None:
        original = getattr(store, name)

        def _recorded(*args: Any, **kwargs: Any) -> Any:
            self.calls.append((label, name, str(args[key_index])))
            return original(*args, **kwargs)

        setattr(store, name, _recorded)


@dataclass
class _TwoRuntime:
    flow: MergeFlow
    database: Database
    events: EventStore
    queue: QueueService
    root: Path
    codex_store: CodexMerger
    claude_store: SeatReviewerChannels
    codex_delivery: CodexQueueDelivery
    claude_delivery: ClaudeMergerDelivery
    codex_rpc: FakeRpc
    reports_rpc: _ReportsRpc
    processes: FakeQueueProcessFactory


def _seed_channel(
    database: Database, project_key: str, thread_id: str, generation: int = 1
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviewer_channels(project_key, thread_id, generation, "
            "state, integration_branch, heartbeat_enabled, created_at, "
            "updated_at) VALUES (?, ?, ?, 'ready', 'main', 0, ?, ?)",
            (project_key, thread_id, generation, _STAMP, _STAMP),
        )


def _seed_ready_team(
    database: Database, project_key: str, root: Path, thread_id: str
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_teams(project_key, generation, state, "
            "repo_path, integration_branch, fable_cell_id, fable_session_id, "
            "fable_profile_alias, fable_generation, sol_thread_id, "
            "sol_generation, sol_model, sol_provider, created_at, updated_at) "
            "VALUES (?, 1, 'ready', ?, 'main', 'cell-1', 'sess-cell-1', "
            "'alias-1', 1, ?, 1, 'gpt-5.6-sol', 'openai', ?, ?)",
            (project_key, str(root), thread_id, _STAMP, _STAMP),
        )


def _seed_seat_binding(database: Database, cell_id: str, session_id: str) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
            "session_id, profile_alias, state, bound_at) "
            "VALUES (?, ?, 1, ?, 'max-r', 'active', ?)",
            (f"wb-{cell_id}-1", cell_id, session_id, _STAMP),
        )


def _build_two_runtime(tmp_path: Path) -> _TwoRuntime:
    repo_root, state_dir = _two_runtime_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    database = Database.open(settings.state_dir / "state.db")
    events = EventStore(database)
    queue = QueueService(database, events, settings.projects)
    flow = build_merge_flow(
        settings,
        database=database,
        events=events,
        queue=queue,
        linear=_NullLinear(),
        keychain=_FakeKeychain(),
        base_env={},
    )
    assert isinstance(flow.merger, RoutedChannels)
    assert isinstance(flow.delivery, RoutedDelivery)
    codex_stack = flow.merger._router.for_project(CODEX_PROJECT)
    claude_stack = flow.merger._router.for_project(CLAUDE_PROJECT)
    assert codex_stack is not claude_stack
    codex_store = codex_stack.merger
    claude_store = claude_stack.merger
    codex_delivery = codex_stack.delivery
    claude_delivery = claude_stack.delivery
    assert isinstance(codex_store, CodexMerger)
    assert isinstance(claude_store, SeatReviewerChannels)
    assert isinstance(codex_delivery, CodexQueueDelivery)
    assert isinstance(claude_delivery, ClaudeMergerDelivery)

    # Process/network seams ONLY (never the routing under test): no real
    # App Server, no real desktop owner socket, no real ``codex queue``
    # subprocess, no GitHub publication call.
    codex_rpc = FakeRpc()
    codex_store._rpc = codex_rpc
    reports_rpc = _ReportsRpc()
    codex_stack.reports._rpc = reports_rpc
    processes = FakeQueueProcessFactory()
    codex_delivery._process_factory = processes
    codex_delivery._rpc_factory = lambda: _QueueRpc(processes)
    codex_delivery._owner_start = None
    codex_delivery._publisher = None
    claude_delivery._publisher = None
    flow.emitter._git = _non_trivial_git()
    flow.emitter._intake_gate = None

    _seed_channel(database, CODEX_PROJECT, CODEX_THREAD)
    _seed_ready_team(database, CODEX_PROJECT, tmp_path, CODEX_THREAD)
    _seed_channel(database, CLAUDE_PROJECT, CLAUDE_CELL)
    _seed_seat_binding(database, CLAUDE_CELL, CLAUDE_SESSION)
    return _TwoRuntime(
        flow=flow,
        database=database,
        events=events,
        queue=queue,
        root=tmp_path,
        codex_store=codex_store,
        claude_store=claude_store,
        codex_delivery=codex_delivery,
        claude_delivery=claude_delivery,
        codex_rpc=codex_rpc,
        reports_rpc=reports_rpc,
        processes=processes,
    )


@pytest.fixture
def two(tmp_path: Path) -> Any:
    harness = _build_two_runtime(tmp_path)
    try:
        yield harness
    finally:
        harness.database.close()


def _corrections_document(branch: str) -> str:
    return json.dumps(
        {
            "verdict": "corrections_required",
            "repository": CODEX_REPOSITORY,
            "branch": branch,
            "reviewed_sha": HEAD,
            "packets": [
                {
                    "severity": "Important",
                    "repository": CODEX_REPOSITORY,
                    "branch": branch,
                    "reviewed_sha": HEAD,
                    "evidence": "no regression test for the stale replay",
                    "acceptance_criterion": "replay is covered",
                    "required_correction": "add the regression test",
                    "required_tests": ["test_stale_replay"],
                }
            ],
        }
    )


async def _emit_codex_candidate(two: _TwoRuntime, issue_id: str) -> Any:
    _bind_implementer_seat(two.database, two.events, two.queue, issue_id=issue_id)
    emitted = await two.flow.emitter.emit(
        CODEX_PROJECT, issue_id, verification=(("pytest", "ok"),)
    )
    assert emitted.blocker is None
    assert emitted.delivery.delivered is True
    assert emitted.delivery.thread_id == CODEX_THREAD
    return emitted


def _hand_lease_to_sol(two: _TwoRuntime, issue_id: str, branch: str) -> None:
    leases = two.flow.reviews.lease_transfer
    assert leases is not None
    lane = two.root / f"lane-{issue_id.lower()}"
    lane.mkdir()
    lease = leases.register(
        WorktreeLeaseInput(
            project_key=CODEX_PROJECT,
            issue_id=issue_id,
            repo_path=str(two.root),
            path=str(lane),
            branch=branch,
            remote="origin",
        )
    )
    leases.transfer_writer(
        lease.lease_id,
        expected_writer_role="fable",
        expected_writer_ref=None,
        to_writer_role="sol",
        to_writer_ref=f"{CODEX_THREAD}:1",
        observed_head=HEAD,
        tree_clean=True,
        submitted_candidate_sha=HEAD,
    )


def _table_counts(database: Database) -> dict[str, int]:
    return {
        table: int(database.scalar(f"SELECT COUNT(*) FROM {table}") or 0)
        for table in (
            "wake_deliveries",
            "submitted_verdicts",
            "reviews",
            "lead_corrections",
            "events",
        )
    }


# -- (1) corrections_required settles on the Codex project ------------------


@pytest.mark.asyncio
async def test_corrections_required_settles_on_the_codex_project_with_both_stacks(
    two: _TwoRuntime,
) -> None:
    """Critique C1: ``_settle_wake`` calls the CONNECTION-first
    ``complete_admitted_wake_in`` inside its settlement transaction.
    The old proxy read the connection as a project key, raised
    ``KeyError`` and rolled the settle back on every retry -- for the
    Codex project too. Entry points: ``CandidateEmitter.emit`` then
    ``MergerTurnService.submit_review``."""

    spy = _Spy()
    for label, store in (("codex", two.codex_store), ("claude", two.claude_store)):
        spy.watch(label, store, "complete_admitted_wake_in", key_index=1)
    emitted = await _emit_codex_candidate(two, "ENG-9")
    # The git double's frozen candidate branch (``tests.test_emission.clean_git``).
    branch = "feature/eng-9"
    _hand_lease_to_sol(two, "ENG-9", branch)
    document = _corrections_document(branch)
    submission = {
        "issue_id": "ENG-9",
        "event_id": emitted.event.event_id,
        "candidate_sha": HEAD,
        "reviewed_thread_id": CODEX_THREAD,
        "reviewed_generation": 1,
        "verdict_json": document,
    }

    outcome = await two.flow.turns.submit_review(CODEX_PROJECT, **submission)

    assert outcome.kind == "corrections_required", outcome
    assert outcome.event_id == emitted.event.event_id
    # Exactly the Codex stack's store completed the wake, inside the
    # caller's transaction; the Claude stack was never touched.
    assert spy.calls == [("codex", "complete_admitted_wake_in", CODEX_PROJECT)]
    wake = two.database.execute(
        "SELECT project_key, state, thread_id, generation FROM wake_deliveries"
    ).fetchall()
    assert [tuple(row) for row in wake] == [
        (CODEX_PROJECT, "completed", CODEX_THREAD, 1)
    ]
    verdicts = two.database.execute(
        "SELECT project_key, event_id, state FROM submitted_verdicts"
    ).fetchall()
    assert [tuple(row) for row in verdicts] == [
        (CODEX_PROJECT, emitted.event.event_id, "settled")
    ]
    pending = two.flow.outbox.pending(CODEX_PROJECT)
    assert [(item.issue_id, item.reviewed_sha, item.source) for item in pending] == [
        ("ENG-9", HEAD, "codex_review")
    ]
    assert two.flow.outbox.pending(CLAUDE_PROJECT) == ()
    assert two.flow.turns.outstanding_wake(CODEX_PROJECT) is None

    # Duplicate/replay: the identical submission returns the recorded
    # outcome and writes nothing new.
    before = _table_counts(two.database)
    replayed = await two.flow.turns.submit_review(CODEX_PROJECT, **submission)
    assert replayed.kind == "corrections_required"
    assert replayed.review_id == outcome.review_id
    assert _table_counts(two.database) == before
    assert len(spy.calls) == 1


# -- (2) CI-repair landing hits only the owning project's stack -------------


def _seed_failed_repair(
    two: _TwoRuntime, project_key: str, repository: str, *, pr_number: int
) -> str:
    failed_sha = _sha40(f"{project_key}-failed-origin-{pr_number}")
    candidate_sha = _sha40(f"{project_key}-failed-candidate-{pr_number}")
    candidate_branch = f"feature/{project_key}-failed-{pr_number}"
    with two.database.transaction() as connection:
        connection.execute(
            "INSERT INTO ci_merge_ledger(project_key, merge_sha, repository, "
            "pr_number, integration_branch, candidate_sha, candidate_branch, "
            "state, reason, packet_json, correction_json, recorded_at, "
            "updated_at) VALUES (?, ?, ?, ?, 'main', ?, ?, 'failed', NULL, "
            "NULL, NULL, ?, ?)",
            (
                project_key,
                failed_sha,
                repository,
                pr_number,
                candidate_sha,
                candidate_branch,
                _STAMP,
                _STAMP,
            ),
        )
    two.flow.merger.register_ci_repair(
        project_key,
        merge_sha=failed_sha,
        repository=repository,
        pr_number=pr_number,
        candidate_branch=candidate_branch,
        candidate_sha=candidate_sha,
        packet=CorrectionPacket(
            severity="Critical",
            repository=repository,
            branch=candidate_branch,
            pr_number=pr_number,
            reviewed_sha=candidate_sha,
            evidence="job unit-tests: failed",
            acceptance_criterion="CI must be green",
            required_correction="fix the failing job",
            required_tests=("unit-tests",),
        ),
    )
    return failed_sha


_REPAIR_IN_METHODS = (
    "mark_ci_repair_repaired_in",
    "mark_ci_repair_escalated_wake_recovered_in",
    "mark_ci_repair_escalated_in",
    "complete_admitted_wake_in",
    "complete_delivered_wake_in",
)


def _watch_in_methods(two: _TwoRuntime) -> _Spy:
    spy = _Spy()
    for label, store in (("codex", two.codex_store), ("claude", two.claude_store)):
        for name in _REPAIR_IN_METHODS:
            spy.watch(label, store, name, key_index=1)
    return spy


@pytest.mark.parametrize(
    ("project_key", "repository", "owner", "other_project", "other_repository"),
    [
        (CODEX_PROJECT, CODEX_REPOSITORY, "codex", CLAUDE_PROJECT, CLAUDE_REPOSITORY),
        (CLAUDE_PROJECT, CLAUDE_REPOSITORY, "claude", CODEX_PROJECT, CODEX_REPOSITORY),
    ],
)
def test_ci_repair_merged_marks_only_the_owning_projects_stack(
    two: _TwoRuntime,
    project_key: str,
    repository: str,
    owner: str,
    other_project: str,
    other_repository: str,
) -> None:
    """Critique C1: ``MergeFlow.record_ci_repair_merged`` (the ``ci-
    repair-merged`` entry point) calls the connection-first ``mark_ci_
    repair_repaired_in`` inside its one transaction. Both projects have
    a live failed wake; landing one project's corrective repairs ONLY
    that project's wake, through ONLY that project's stack."""

    failed_sha = _seed_failed_repair(two, project_key, repository, pr_number=200)
    other_sha = _seed_failed_repair(
        two, other_project, other_repository, pr_number=300
    )
    corrective_branch = f"feature/{project_key}-corrective-201"
    corrective_head = _sha40(f"{project_key}-corrective-head-201")
    corrective_merge_sha = _sha40(f"{project_key}-corrective-merge-201")
    github = _RepairFakeGithub()
    pull = _merged_corrective_pull(
        number=201,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )
    github.full_pulls[201] = type(pull)(
        **{
            **{name: getattr(pull, name) for name in pull.__dataclass_fields__},
            "repository": repository,
            "head_repository": repository,
            "base_repository": repository,
        }
    )
    two.flow.reviews._github = github
    two.flow.reviews._merge = _RepairFakeMergeProver(
        proven=ProvenMerge(
            project_key=project_key,
            repository=repository,
            pr_number=201,
            candidate_sha=corrective_head,
            candidate_branch=corrective_branch,
            merge_sha=corrective_merge_sha,
            integration_branch="main",
            relation="reviewed_tree_equivalent",
        )
    )
    spy = _watch_in_methods(two)

    receipt = two.flow.record_ci_repair_merged(
        project_key,
        failed_merge_sha=failed_sha,
        corrective_merge_sha=corrective_merge_sha,
        corrective_head=corrective_head,
        pr_number=201,
        branch=corrective_branch,
    )

    assert receipt.path == "failed_wake"
    assert spy.calls == [(owner, "mark_ci_repair_repaired_in", project_key)]
    states = {
        (str(row["project_key"]), str(row["merge_sha"])): str(row["state"])
        for row in two.database.execute(
            "SELECT project_key, merge_sha, state FROM ci_repair_wakes"
        ).fetchall()
    }
    assert states == {
        (project_key, failed_sha): "repaired",
        (other_project, other_sha): "pending",
    }
    assert two.flow.merger.ci_repair_wake(project_key, failed_sha).state == "repaired"
    assert two.flow.merger.ci_repair_wake(other_project, other_sha).state == "pending"


@pytest.mark.parametrize(
    ("project_key", "repository", "owner"),
    [
        (CODEX_PROJECT, CODEX_REPOSITORY, "codex"),
        (CLAUDE_PROJECT, CLAUDE_REPOSITORY, "claude"),
    ],
)
def test_every_connection_first_method_routes_by_its_project_argument(
    two: _TwoRuntime, project_key: str, repository: str, owner: str
) -> None:
    """The remaining ``*_in`` callers compose on a caller-owned
    connection exactly like this: ``ci-repair-escalate`` (``mark_ci_
    repair_escalated_in``), ``ReviewService`` (``complete_delivered_
    wake_in``), ``MergerTurnService`` (``complete_admitted_wake_in``)
    and the escalated-origin landing (``mark_ci_repair_escalated_wake_
    recovered_in``). Each must reach the stack of its SECOND argument
    with the connection untouched."""

    failed_sha = _seed_failed_repair(two, project_key, repository, pr_number=400)
    spy = _watch_in_methods(two)

    with two.database.transaction() as connection:
        assert two.flow.merger.mark_ci_repair_escalated_in(
            connection, project_key, failed_sha, reason="delivery exhausted"
        )
        # No wake of these identities exists: a routed, honest False --
        # never a KeyError on the connection object.
        assert not two.flow.merger.mark_ci_repair_escalated_wake_recovered_in(
            connection,
            project_key,
            _sha40("no-such-origin"),
            corrective_merge_sha=_sha40("no-such-corrective"),
        )
        assert not two.flow.merger.complete_admitted_wake_in(
            connection, project_key, "evt-none"
        )
        assert not two.flow.merger.complete_delivered_wake_in(
            connection, project_key, "evt-none"
        )

    assert spy.calls == [
        (owner, "mark_ci_repair_escalated_in", project_key),
        (owner, "mark_ci_repair_escalated_wake_recovered_in", project_key),
        (owner, "complete_admitted_wake_in", project_key),
        (owner, "complete_delivered_wake_in", project_key),
    ]
    assert two.flow.merger.ci_repair_wake(project_key, failed_sha).state == "escalated"


# -- (3) ``_owner_start`` is honest and per project ---------------------------


class _RecordingOwner:
    """A desktop-owner double that reports the thread busy, so a probe
    is observable but never starts anything."""

    def __init__(self) -> None:
        self.probed: list[str] = []

    async def thread_activity(self, thread_id: str, **_: Any) -> Any:
        from hermes_orchestrator.codex_desktop_ipc import ThreadActivity

        self.probed.append(thread_id)
        return ThreadActivity(owner_client_id="window-1", active=True)


def _claude_only_flow(tmp_path: Path) -> MergeFlow:
    config = tmp_path / "config"
    config.mkdir()
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts/codex-merger.md").write_text("# merger\n", encoding="utf-8")
    (config / "projects.yaml").write_text(
        "projects:\n"
        f"  {CLAUDE_PROJECT}:\n"
        "    linear_team: engineering\n"
        f"    repo_path: {tmp_path}\n"
        "    integration_branch: main\n"
        f"    github_repo: {CLAUDE_REPOSITORY}\n"
        "    ci: none\n",
        encoding="utf-8",
    )
    (config / "policies.yaml").write_text("mode: observe\n", encoding="utf-8")
    (config / "roles.yaml").write_text(
        "projects:\n"
        f"  {CLAUDE_PROJECT}:\n"
        "    merger:\n"
        "      runtime: claude-code\n"
        "      model: claude-fable-5-1\n",
        encoding="utf-8",
    )
    settings = load_settings(tmp_path, tmp_path / "state")
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    database = Database.open(settings.state_dir / "state.db")
    events = EventStore(database)
    return build_merge_flow(
        settings,
        database=database,
        events=events,
        queue=QueueService(database, events, settings.projects),
        linear=_NullLinear(),
        keychain=_FakeKeychain(),
        base_env={},
    )


def test_owner_start_reads_are_honest_and_unknown_names_raise(
    two: _TwoRuntime, tmp_path: Path
) -> None:
    owner = _RecordingOwner()
    # No owner adapter anywhere: exactly a single-runtime Codex flow
    # with no desktop socket -- ``None``, so every ``NO_OWNER_ADAPTER``
    # guard fires instead of receiving a bogus callable.
    assert getattr(two.flow.delivery, "_owner_start", None) is None
    assert two.flow.delivery.owner_start_for(CODEX_PROJECT) is None

    two.codex_delivery._owner_start = owner
    assert getattr(two.flow.delivery, "_owner_start", None) is owner
    assert two.flow.delivery.owner_start_for(CODEX_PROJECT) is owner
    # The Claude project never sees another project's desktop owner.
    assert two.flow.delivery.owner_start_for(CLAUDE_PROJECT) is None

    # Unknown names raise -- no catch-all proxy on any router.
    for routed in (two.flow.merger, two.flow.delivery, two.flow.turns._reports):
        with pytest.raises(AttributeError):
            routed.no_such_method  # noqa: B018
        assert getattr(routed, "no_such_method", None) is None
    assert isinstance(two.flow.turns._reports, RoutedReports)
    with pytest.raises(KeyError):
        two.flow.merger.read_channel("no-such-project")
    with pytest.raises(KeyError):
        two.flow.delivery.owner_start_for("no-such-project")

    # A pure claude-code deployment wires its sole stack directly and
    # has no owner starter at all.
    (tmp_path / "claude-only").mkdir()
    solo = _claude_only_flow(tmp_path / "claude-only")
    try:
        assert isinstance(solo.delivery, ClaudeMergerDelivery)
        assert isinstance(solo.merger, SeatReviewerChannels)
        assert solo.rpc is None
        assert getattr(solo.delivery, "_owner_start", None) is None
    finally:
        assert solo.database is not None
        solo.database.close()


def test_the_owner_of_an_open_pull_request_is_read_from_each_projects_stack(
    two: _TwoRuntime,
) -> None:
    """INFRA-447: the release pass asks the routed merger which pending
    wake is AT the open pull request's head. The name must EXIST on the
    router (there is no catch-all proxy, so a missing forward is an
    AttributeError in production) and must reach the stack of its own
    project -- never another project's wake on an identically named
    branch."""

    for project_key in (CODEX_PROJECT, CLAUDE_PROJECT):
        _insert_pending_wake(
            two.database,
            project_key,
            event_id=f"evt-own-{project_key}",
            issue_id=f"ENG-{project_key}",
            sha=_sha40(project_key),
            branch="feature/shared-name",
        )

    merger = two.flow.merger
    for project_key in (CODEX_PROJECT, CLAUDE_PROJECT):
        assert merger.pending_wake_owning_head(
            project_key, "feature/shared-name", _sha40(project_key)
        ) == f"evt-own-{project_key}"
    # Each project's wake is reached by its OWN head, never the other's,
    # even though both sit on an identically named branch.
    assert (
        merger.pending_wake_owning_head(
            CODEX_PROJECT, "feature/shared-name", _sha40(CLAUDE_PROJECT)
        )
        is None
    )
    # A pull request nothing pending is at: the caller falls back to
    # INFRA-404's bounded walk.
    assert (
        merger.pending_wake_owning_head(
            CODEX_PROJECT, "feature/by-hand", _sha40(CODEX_PROJECT)
        )
        is None
    )
    with pytest.raises(KeyError):
        merger.pending_wake_owning_head(
            "no-such-project", "feature/shared-name", _sha40(CODEX_PROJECT)
        )


def _insert_pending_wake(
    database: Database,
    project_key: str,
    *,
    event_id: str,
    issue_id: str,
    sha: str,
    branch: str,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO wake_deliveries(project_key, event_id, status, "
            "issue_id, candidate_sha, base_sha, branch, manifest_path, "
            "manifest_digest, manifest_device, manifest_inode, manifest_size, "
            "manifest_mtime_ns, manifest_mode, state, thread_id, generation, "
            "claim_token, claim_expires_at, attempts, created_at, updated_at) "
            "VALUES (?, ?, 'FABLE_READY', ?, ?, ?, ?, ?, ?, 1, 1, 1, 1, 420, "
            "'pending', NULL, NULL, NULL, NULL, 0, ?, ?)",
            (
                project_key,
                event_id,
                issue_id,
                sha,
                "4" * 40,
                branch,
                f"{event_id}.json",
                _sha40(event_id) + _sha40(event_id)[:24],
                _STAMP,
                _STAMP,
            ),
        )


def _insert_delivered_wake(
    database: Database,
    project_key: str,
    *,
    event_id: str,
    issue_id: str,
    sha: str,
    thread_id: str,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO wake_deliveries(project_key, event_id, status, "
            "issue_id, candidate_sha, base_sha, branch, manifest_path, "
            "manifest_digest, manifest_device, manifest_inode, manifest_size, "
            "manifest_mtime_ns, manifest_mode, state, thread_id, generation, "
            "claim_token, claim_expires_at, attempts, created_at, updated_at) "
            "VALUES (?, ?, 'FABLE_READY', ?, ?, ?, ?, ?, ?, 1, 1, 1, 1, 420, "
            "'delivered', ?, 1, NULL, NULL, 1, ?, ?)",
            (
                project_key,
                event_id,
                issue_id,
                sha,
                "4" * 40,
                f"feature/{issue_id.lower()}",
                f"{event_id}.json",
                _sha40(event_id) + _sha40(event_id)[:24],
                thread_id,
                _STAMP,
                _STAMP,
            ),
        )


@pytest.mark.asyncio
async def test_the_legacy_retry_probes_the_desktop_owner_only_for_its_own_project(
    two: _TwoRuntime,
) -> None:
    """Entry point: ``retry_stalled_wakes_for_issue`` (the ``retry``
    operator command). With a live Codex desktop owner configured, the
    Codex project's delivered wake is proven through that owner exactly
    as in a single-runtime flow; the Claude project's delivered wake
    never reaches the Codex desktop (its cell id is not an App-Server
    thread) and is judged from its own stack's durable activity."""

    owner = _RecordingOwner()
    two.codex_delivery._owner_start = owner
    _insert_delivered_wake(
        two.database,
        CODEX_PROJECT,
        event_id="evt-codex-legacy",
        issue_id="ENG-31",
        sha=_sha40("codex-legacy"),
        thread_id=CODEX_THREAD,
    )
    _insert_delivered_wake(
        two.database,
        CLAUDE_PROJECT,
        event_id="evt-claude-legacy",
        issue_id="ENG-32",
        sha=_sha40("claude-legacy"),
        thread_id=CLAUDE_CELL,
    )
    before = _table_counts(two.database)

    assert await two.flow.turns.retry_stalled_wakes_for_issue(
        CLAUDE_PROJECT, "ENG-32"
    ) == ()
    assert owner.probed == []
    assert two.codex_rpc.methods == []

    assert await two.flow.turns.retry_stalled_wakes_for_issue(
        CODEX_PROJECT, "ENG-31"
    ) == ()
    assert owner.probed == [CODEX_THREAD]
    # The owner path never falls through to the standalone App-Server
    # re-probe the Codex flow forbids when a desktop owner exists.
    assert two.codex_rpc.methods == []
    assert _table_counts(two.database) == before


class _StartableRpc:
    def __init__(self) -> None:
        self.started = 0

    async def start(self) -> None:
        self.started += 1

    async def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_start_merge_flow_probes_the_desktop_owner_only_for_a_codex_project(
    two: _TwoRuntime,
) -> None:
    """Entry point: ``cli._start_merge_flow`` (every bounded operator
    command's transport start). The ready Codex channel is observed
    through its desktop owner and never re-probed standalone -- the
    single-runtime rule -- while the Claude project's cell id is never
    sent to that desktop."""

    from hermes_orchestrator import cli
    from hermes_orchestrator.merge_flow import owner_start_for

    owner = _RecordingOwner()
    two.codex_delivery._owner_start = owner
    two.flow.rpc = _StartableRpc()  # type: ignore[assignment]
    before = _table_counts(two.database)

    assert await cli._start_merge_flow(two.flow, [CLAUDE_PROJECT]) is True
    assert owner.probed == []
    assert await cli._start_merge_flow(two.flow, [CODEX_PROJECT]) is True
    assert owner.probed == [CODEX_THREAD]
    assert two.codex_rpc.methods == []
    assert _table_counts(two.database) == before

    # The helper reads a single-runtime delivery exactly as the call
    # sites always did.
    assert owner_start_for(two.codex_delivery, CODEX_PROJECT) is owner
    assert owner_start_for(two.claude_delivery, CLAUDE_PROJECT) is None
    assert owner_start_for(None, CODEX_PROJECT) is None


# -- (4) retry_stalled_wake is gated per project -----------------------------


@pytest.mark.asyncio
async def test_a_stalled_codex_wake_retries_even_though_a_claude_project_exists(
    two: _TwoRuntime,
) -> None:
    """Critique C1: ``RoutedDelivery.owner_endpoint_available`` was
    ``all(...)`` across stacks and the Claude delivery is always
    ``False``, so every Codex stalled-wake retry refused ``blocked:
    MISSING_OWNER_ADAPTER`` once one Claude project existed."""

    emitted = await _emit_codex_candidate(two, "ENG-17")
    event_id = emitted.event.event_id
    await two.flow.turns.on_notification(
        RpcNotification(
            method="turn/completed",
            params={"threadId": CODEX_THREAD, "turnId": "turn-1"},
        )
    )
    assert two.database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = ?", (event_id,)
    ) == "stalled"
    assert two.flow.delivery.owner_endpoint_available_for(CODEX_PROJECT) is True
    assert two.flow.delivery.owner_endpoint_available_for(CLAUDE_PROJECT) is False
    queued_before = len(two.processes.messages())

    results = await two.flow.turns.retry_stalled_wakes_for_issue(
        CODEX_PROJECT, "ENG-17"
    )

    assert [(r.event_id, r.retried, r.delivered, r.reason) for r in results] == [
        (event_id, True, True, "delivered")
    ]
    assert len(two.processes.messages()) == queued_before + 1
    assert two.database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = ?", (event_id,)
    ) == "delivered"


@pytest.mark.asyncio
async def test_a_codex_project_without_an_owner_endpoint_still_refuses_with_zero_writes(
    two: _TwoRuntime,
) -> None:
    """Single-runtime parity in the other direction: the per-project
    gate is the Codex stack's OWN answer, so a Codex project with no
    desktop-owned endpoint refuses before any CAS exactly as before."""

    emitted = await _emit_codex_candidate(two, "ENG-18")
    event_id = emitted.event.event_id
    await two.flow.turns.on_notification(
        RpcNotification(
            method="turn/completed",
            params={"threadId": CODEX_THREAD, "turnId": "turn-1"},
        )
    )
    two.codex_delivery._rpc_factory = None
    assert two.flow.delivery.owner_endpoint_available_for(CODEX_PROJECT) is False
    before = _table_counts(two.database)
    queued_before = len(two.processes.messages())

    result = await two.flow.turns.retry_stalled_wake(CODEX_PROJECT, event_id)

    assert (result.retried, result.delivered, result.reason) == (
        False,
        False,
        f"blocked: {MISSING_OWNER_ADAPTER}",
    )
    assert _table_counts(two.database) == before
    assert len(two.processes.messages()) == queued_before
    assert two.database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = ?", (event_id,)
    ) == "stalled"


# -- (5) key-less and thread-keyed RPC-only methods ---------------------------


@pytest.mark.asyncio
async def test_rpc_only_methods_reach_the_codex_stack_and_refuse_typed_without_one(
    two: _TwoRuntime, tmp_path: Path
) -> None:
    two.codex_rpc.respond(
        "account/read",
        {"account": {"type": "chatgpt"}, "requiresOpenaiAuth": False},
    )
    health = await two.flow.merger.verify_chatgpt_auth()
    assert health.eligible is True

    # The project's live Codex thread, and an App-Server thread no
    # durable row names (a duplicate task being retired), both archive
    # through the Codex RPC.
    await two.flow.merger.archive_task(CODEX_THREAD)
    await two.flow.merger.archive_task("thr-duplicate-task")
    assert two.codex_rpc.archived_thread_ids == [CODEX_THREAD, "thr-duplicate-task"]

    # A claude-code cell id is never sent to the Codex App Server:
    # bound as a channel it reaches its own stack's typed refusal, and
    # as a bare seat identity the router's.
    requests_before = list(two.codex_rpc.methods)
    with pytest.raises(SeatRuntimeUnsupported) as bound:
        await two.flow.merger.archive_task(CLAUDE_CELL)
    assert bound.value.method_name == "archive_task"
    _seed_seat_binding(two.database, "cell-unbound-seat", "sess-unbound-seat")
    with pytest.raises(RoutedRpcUnavailable) as unbound:
        await two.flow.merger.archive_task("cell-unbound-seat")
    assert unbound.value.method_name == "archive_task"
    assert two.codex_rpc.methods == requests_before

    # No routed stack has an RPC transport: typed refusal, never a
    # ``TypeError``/``KeyError`` -- and the same type a single-runtime
    # claude-code flow raises.
    claude_stack = two.flow.merger._router.for_project(CLAUDE_PROJECT)
    no_rpc = RoutedChannels({CLAUDE_PROJECT: claude_stack}, two.database)
    with pytest.raises(RoutedRpcUnavailable) as refused:
        await no_rpc.verify_chatgpt_auth()
    assert refused.value.method_name == "verify_chatgpt_auth"
    assert isinstance(refused.value, SeatRuntimeUnsupported)
    with pytest.raises(RoutedRpcUnavailable):
        await no_rpc.archive_task("thr-duplicate-task")
    assert await no_rpc.thread_status("thr-duplicate-task") is None

    (tmp_path / "claude-only").mkdir()
    solo = _claude_only_flow(tmp_path / "claude-only")
    try:
        with pytest.raises(SeatRuntimeUnsupported):
            await solo.merger.verify_chatgpt_auth()
    finally:
        assert solo.database is not None
        solo.database.close()


@pytest.mark.asyncio
async def test_thread_keyed_reads_go_to_the_owning_projects_stack(
    two: _TwoRuntime,
) -> None:
    """``thread_status`` and ``latest_report`` (critique M5) resolve the
    owning project from the durable ``reviewer_channels`` row: a Claude
    cell id never reaches the Codex App-Server RPC, and a Codex thread
    never reaches the seat store."""

    two.codex_rpc.respond(
        "thread/read",
        {"thread": {"id": CODEX_THREAD, "status": {"type": "idle"}, "turns": []}},
    )

    assert await two.flow.merger.thread_status(CLAUDE_CELL) == "idle"
    assert await two.flow.turns._reports.latest_report(CLAUDE_CELL) is None
    assert two.codex_rpc.methods == []
    assert two.reports_rpc.threads == []

    assert await two.flow.merger.thread_status(CODEX_THREAD) == "idle"
    assert await two.flow.turns._reports.latest_report(CODEX_THREAD) == "codex report"
    assert set(two.codex_rpc.methods) == {"thread/read"}
    assert set(two.reports_rpc.threads) == {CODEX_THREAD}

    # One thread id as the live channel of projects on DIFFERENT stacks
    # has no honest owner: typed refusal, nothing invoked.
    with two.database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET thread_id = ? WHERE project_key = ?",
            (CODEX_THREAD, CLAUDE_PROJECT),
        )
    requests_before = list(two.codex_rpc.methods)
    with pytest.raises(MergerStackRoutingRefused) as ambiguous:
        await two.flow.merger.thread_status(CODEX_THREAD)
    assert ambiguous.value.reason == "thread_ambiguous"
    assert two.codex_rpc.methods == requests_before


# -- (6) single-runtime flows stay proxy-free; (I4) shared gates ---------------


def test_single_runtime_flows_wire_the_sole_stack_directly(tmp_path: Path) -> None:
    from tests.test_merge_flow import _flow_over

    (tmp_path / "codex-only").mkdir()
    codex = _flow_over(tmp_path / "codex-only", _FakeKeychain())
    (tmp_path / "claude-only").mkdir()
    claude = _claude_only_flow(tmp_path / "claude-only")
    try:
        assert type(codex.merger) is CodexMerger
        assert type(codex.delivery) is CodexQueueDelivery
        assert type(codex.turns._delivery) is ContractAwareDelivery
        assert codex.turns._merger is codex.merger
        assert codex.ci_settlement._repairs is codex.merger
        assert codex.rpc is not None

        assert type(claude.merger) is SeatReviewerChannels
        assert type(claude.delivery) is ClaudeMergerDelivery
        assert claude.turns._delivery is claude.delivery
        assert claude.turns._merger is claude.merger
        assert claude.rpc is None
        for flow in (codex, claude):
            for collaborator in (
                flow.merger,
                flow.delivery,
                flow.turns._delivery,
                flow.turns._reports,
                flow.emitter._delivery,
            ):
                assert not isinstance(
                    collaborator, RoutedChannels | RoutedDelivery | RoutedReports
                )
    finally:
        for flow in (codex, claude):
            assert flow.database is not None
            flow.database.close()


def test_the_claude_stack_is_built_with_the_same_intake_gates_as_codex(
    two: _TwoRuntime,
) -> None:
    """Critique I4 (composition half): both stacks' deliveries carry
    the provenance gate, the coordinator-action hook and the pending-
    coordinator-action reader, under the same attribute names."""

    for delivery in (two.codex_delivery, two.claude_delivery):
        assert delivery._provenance_gate is not None
        assert callable(delivery._coordinator_action)
        assert callable(delivery._pending_coordinator_action)
        assert delivery._pending_coordinator_action("p", "ENG-0", "evt-0") is None
    # The SAME store method over the SAME database, never a Codex-only
    # property.
    assert (
        two.claude_delivery._provenance_gate.__func__
        is two.codex_delivery._provenance_gate.__func__
    )


def test_project_merger_rpc_answers_each_projects_own_transport(
    two: _TwoRuntime,
) -> None:
    """``candidate submit`` starts an App Server only for a project whose
    own reviewer runs on one: the Claude-seat project's transport is
    ``None`` even though the flow as a whole carries the Codex client."""

    from hermes_orchestrator.merge_flow import project_merger_rpc

    assert project_merger_rpc(two.flow, CODEX_PROJECT) is two.flow.rpc
    assert two.flow.rpc is not None
    assert project_merger_rpc(two.flow, CLAUDE_PROJECT) is None


# -- (6) the session's owner probe is per project, not key-less ---------------


class _MissingOwner:
    """The live 2026-09-20 desktop: reachable as an object, but no owner
    is running, so the identity probe resolves nothing. MISSING evidence
    -- ``ensure_thread_owner_aware`` raises and leaves the row alone."""

    def __init__(self) -> None:
        self.identity_calls: list[str] = []

    async def thread_identity(self, thread_id: str) -> Any:
        from hermes_orchestrator.codex_desktop_ipc import OwnerThreadIdentity

        self.identity_calls.append(thread_id)
        return OwnerThreadIdentity(None, None, None, None, None)


class _RefusingAppServer:
    """A standalone App Server that starts and then refuses every
    request -- the only way ``_resume_current`` reaches
    ``_mark_uncertain``."""

    def __init__(self) -> None:
        self.methods: list[str] = []

    async def start(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def request(self, method: str, *args: Any, **kwargs: Any) -> Any:
        from hermes_orchestrator.codex_rpc import CodexRequestFailed

        self.methods.append(method)
        raise CodexRequestFailed(method, -32603, "usage limit reached")

    async def notifications(self) -> Any:
        return
        yield  # pragma: no cover


@pytest.mark.asyncio
async def test_the_session_probes_the_owner_of_each_project_it_opens(
    two: _TwoRuntime,
) -> None:
    """INFRA-401: ``MergerSession.open`` read the KEY-LESS
    ``flow.delivery._owner_start``, which a routed delivery answers
    ``None`` whenever more than one distinct desktop starter exists --
    there is no honest key-less answer. A ``None`` probe sends
    ``ensure_thread_owner_aware`` down the standalone ``ensure_thread``
    -> ``_resume_current`` path, which DOES still flip the channel to
    ``uncertain`` on an unreadable thread: the every-tick break this
    work exists to stop, in a topology that has a perfectly good owner
    for the project being opened."""

    from hermes_orchestrator.merger_session import MergerSession

    owner = _MissingOwner()
    two.codex_delivery._owner_start = owner
    # A second, DIFFERENT starter elsewhere in the routed flow: the
    # key-less read now has no honest answer and returns None, while the
    # project-scoped read still resolves this project's own owner.
    two.claude_delivery._owner_start = _MissingOwner()
    assert getattr(two.flow.delivery, "_owner_start", None) is None
    assert two.flow.delivery.owner_start_for(CODEX_PROJECT) is owner

    app_server = _RefusingAppServer()
    two.flow.rpc = app_server  # type: ignore[assignment]
    two.codex_store._rpc = app_server
    session = MergerSession(
        two.flow,
        (CODEX_PROJECT,),
        events=two.events,
        database=two.database,
    )

    assert await session.open("maintenance") is True
    await session.release("done")

    assert owner.identity_calls == [CODEX_THREAD]
    # The owner answered "no owner is running" -- missing evidence -- so
    # the channel is untouched, and the standalone thread read that
    # would have flipped it was never reached.
    assert two.codex_store.read_channel(CODEX_PROJECT).state == "ready"
    assert app_server.methods == []


# -- (10) INFRA-397: the re-offer must survive the routed delivery ----------


CLAUDE_SESSION_2 = "sess-claude-reviewer-2"


def _seed_admitted_claude_wake(
    two: _TwoRuntime, *, event_id: str, issue_id: str, sha: str
) -> None:
    """The durable shape a settlement in flight leaves behind: the wake
    ``admitted`` at ``(cell, channel generation 1)`` with its
    ``submitted_verdicts`` row still ``submitted`` at the same binding.

    That this state is REACHED through production -- ``candidate-ready``
    -> ``reviewer-seat rotate`` -> tick -> ``packet-fetch`` ->
    ``submit-review`` with the settlement's next external step failing
    once -- is proved by ``tests/test_reviewer_seat_flip.py::
    _admit_through_production``. Here it is the precondition, and the
    subject is ROUTING, exactly as ``_insert_delivered_wake`` is for the
    stalled-retry tests above.
    """

    _insert_delivered_wake(
        two.database,
        CLAUDE_PROJECT,
        event_id=event_id,
        issue_id=issue_id,
        sha=sha,
        thread_id=CLAUDE_CELL,
    )
    with two.database.transaction() as connection:
        connection.execute(
            "UPDATE wake_deliveries SET state = 'admitted' WHERE event_id = ?",
            (event_id,),
        )
        connection.execute(
            "INSERT INTO submitted_verdicts(event_id, project_key, issue_id, "
            "candidate_sha, reviewed_thread_id, reviewed_generation, "
            "verdict_json, state, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 1, '{}', 'submitted', ?, ?)",
            (event_id, CLAUDE_PROJECT, issue_id, sha, CLAUDE_CELL, _STAMP, _STAMP),
        )


def _rotate_claude_seat(two: _TwoRuntime) -> None:
    """``reviewer-seat rotate``'s own production entry point: the new
    seat's active ``worker_bindings`` row (what ``reviewer-seat
    register`` writes) and ``SeatReviewerChannels.rotate_seat``, which
    moves the channel to generation 2 and journals the bound seat."""

    from hermes_orchestrator.agent_seat_port import SeatRef

    with two.database.transaction() as connection:
        connection.execute(
            "UPDATE worker_bindings SET state = 'retired' WHERE cell_id = ?",
            (CLAUDE_CELL,),
        )
        connection.execute(
            "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
            "session_id, profile_alias, state, bound_at) "
            "VALUES (?, ?, 2, ?, 'max-r', 'active', ?)",
            (f"wb-{CLAUDE_CELL}-2", CLAUDE_CELL, CLAUDE_SESSION_2, _STAMP),
        )
    rotated = two.claude_store.rotate_seat(
        CLAUDE_PROJECT,
        expected_thread_id=CLAUDE_CELL,
        expected_generation=1,
        seat_ref=SeatRef(
            runtime="claude-code",
            project_key=CLAUDE_PROJECT,
            role="merger",
            seat_id=CLAUDE_CELL,
            generation=2,
            session_id=CLAUDE_SESSION_2,
        ),
    )
    assert (rotated.thread_id, rotated.generation, rotated.state) == (
        CLAUDE_CELL,
        2,
        "ready",
    )


def _seat_packets(two: _TwoRuntime) -> list[tuple[str, str, str]]:
    return [
        (str(row["state"]), str(row["seat_id"]), str(row["session_id"]))
        for row in two.database.execute(
            "SELECT state, seat_id, session_id FROM seat_packets ORDER BY rowid"
        ).fetchall()
    ]


def test_the_stale_admitted_re_offer_reaches_the_claude_stack_with_both_runtimes(
    two: _TwoRuntime,
) -> None:
    """INFRA-397 critique 2 C-1: ``MergerTurnService.
    reoffer_stale_admitted_wake`` duck-types ``redispatch_review_wake``
    on ``self._delivery``, which is ``flow.contract_delivery`` -- the
    RAW ``ClaudeMergerDelivery`` when claude-code is the ONLY runtime,
    but :class:`RoutedDelivery` the moment a second runtime exists.
    ``RoutedDelivery`` is explicit-methods-only (INFRA-393 critique C1),
    so without an explicit forward the ``getattr`` answers ``None`` and
    the whole re-offer goes silently inert -- in exactly the mixed
    topology (a Claude Reviewer seat beside Codex projects) INFRA-393..
    400 exist to produce.
    """

    event_id = "evt-claude-397"
    _seed_admitted_claude_wake(
        two, event_id=event_id, issue_id="ENG-20", sha=_sha40("eng-20")
    )
    # The service reads the ROUTED delivery, not any one stack's.
    assert two.flow.turns._delivery is two.flow.delivery
    assert isinstance(two.flow.delivery, RoutedDelivery)
    outstanding = two.flow.turns.outstanding_wake(CLAUDE_PROJECT)
    assert outstanding is not None
    assert (outstanding[0].event_id, outstanding[1]) == (event_id, "admitted")
    assert _seat_packets(two) == []

    # The seat that submitted the verdict is replaced mid-settlement.
    _rotate_claude_seat(two)

    dispatched = two.flow.turns.reoffer_stale_admitted_wake(
        CLAUDE_PROJECT, outstanding[0], outstanding[1]
    )

    assert dispatched is not None
    assert _seat_packets(two) == [("published", CLAUDE_CELL, CLAUDE_SESSION_2)]
    assert two.database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = ?", (event_id,)
    ) == "admitted"

    # The Codex project routes to a stack whose delivery has no such
    # method at all: a typed ``no_seat_transport`` result, no
    # AttributeError, and no write anywhere.
    before = _table_counts(two.database)
    packets_before = _seat_packets(two)
    codex = two.flow.delivery.redispatch_review_wake(
        CODEX_PROJECT,
        outstanding[0],
        thread_id=CODEX_THREAD,
        generation=1,
    )
    assert (codex.dispatch_key, codex.reason) == (None, "no_seat_transport")
    assert _table_counts(two.database) == before
    assert _seat_packets(two) == packets_before
