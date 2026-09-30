"""Verify freeze-boundary candidate emission: manifest plus queue wake."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.codex_merger import CodexMerger
from hermes_orchestrator.codex_queue import CANDIDATE_QUEUED, QueueDeliveryResult
from hermes_orchestrator.config import ProjectConfig
from hermes_orchestrator.db import Database
from hermes_orchestrator.emission import (
    CandidateEmitter,
    EmissionBlocked,
    ResolvedLane,
    wake_event_with_drift_hint,
)
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.git import GitResult
from hermes_orchestrator.lead_outbox import (
    RESOLVED_CORRECTION_STATE,
    LeadCorrectionOutbox,
    correction_reservation_event_id,
)
from hermes_orchestrator.manifests import (
    WakeEvent,
    read_manifest,
    read_manifest_snapshot,
)
from hermes_orchestrator.merge_flow import DatabaseDurableWakeReader
from hermes_orchestrator.review_drift import DriftVerdict
from hermes_orchestrator.role_packages import (
    PROVENANCE_MISSING,
    PROVENANCE_PARTIAL,
    REQUIRED_IMPLEMENTER_PROVENANCE,
    AttributionContext,
    AttributionContextResolver,
    RolePackageSource,
    RolePackageStore,
    implementer_provenance_blocker,
    policy_hash,
    resolve_snapshot,
)
from hermes_orchestrator.verdicts import CorrectionPacket
from hermes_orchestrator.worktrees import WorktreeLeaseInput, WorktreeLeases
from tests.test_review_intake import NullRpc, stored_channel

HEAD = "1" * 40
BASE = "4" * 40
NOW = datetime(2026, 8, 28, 12, tzinfo=UTC)


@dataclass
class FakeGitRunner:
    """Argv-keyed git fake; unknown invocations fail like a broken clone."""

    responses: dict[tuple[str, ...], str] = field(default_factory=dict)
    calls: list[tuple[str, ...]] = field(default_factory=list)
    cwds: list[Path] = field(default_factory=list)
    common_dirs: dict[Path, str] = field(default_factory=dict)

    def run(self, args: tuple[str, ...], cwd: Path) -> GitResult:
        self.calls.append(args)
        self.cwds.append(cwd)
        key = args[1:]
        if key == (
            "rev-parse",
            "--path-format=absolute",
            "--git-common-dir",
        ) and cwd in self.common_dirs:
            return GitResult(0, self.common_dirs[cwd] + "\n", "")
        if key not in self.responses:
            return GitResult(128, "", "fatal")
        return GitResult(0, self.responses[key], "")


@dataclass
class FakeDeliverer:
    events: list[tuple[str, WakeEvent]] = field(default_factory=list)

    async def deliver(self, project_key: str, event: WakeEvent) -> QueueDeliveryResult:
        self.events.append((project_key, event))
        return QueueDeliveryResult(
            delivered=True,
            attempts=1,
            thread_id="thr_demo",
            generation=1,
            reason="delivered",
        )


class RegisteringDeliverer:
    """Durably registers each wake through the REAL ``CodexMerger.
    register_wake`` (INFRA-372 packet 2): the fix must reach actual
    durable enqueue and correction retirement, never a stubbed delivery
    double that always reports ``delivered=True``. Every registration
    outcome is kept (keyed by event id) so a test can prove which
    candidate actually won the one-candidate-at-a-time reviewer gate.

    ``CodexQueueDelivery.deliver`` reports a ``"queued"`` registration
    (INFRA-221: another candidate holds the reviewer with an unsettled
    verdict) as ``delivered=False``/``reason=candidate_queued`` -- see
    ``CodexQueueDelivery._deliver_bounded``'s ``registration.state ==
    "queued"`` branch -- never ``delivered=True``. This adapter
    reproduces that exact mapping instead of treating every non-conflict
    registration as delivered.
    """

    def __init__(self, merger: CodexMerger, manifest_root: Path) -> None:
        self.merger = merger
        self.manifest_root = manifest_root
        self.registrations: dict[str, Any] = {}

    async def deliver(self, project_key: str, event: Any) -> QueueDeliveryResult:
        snapshot = read_manifest_snapshot(
            Path(event.manifest_path),
            root=self.manifest_root,
            expected_digest=event.manifest_digest,
        )
        registration = self.merger.register_wake(
            project_key, event, manifest=snapshot
        )
        self.registrations[event.event_id] = registration
        if registration.state == "queued":
            return QueueDeliveryResult(
                delivered=False,
                attempts=0,
                thread_id=None,
                generation=None,
                reason=CANDIDATE_QUEUED,
            )
        return QueueDeliveryResult(
            delivered=registration.state not in ("conflict", "binding_mismatch"),
            attempts=1,
            thread_id=registration.thread_id,
            generation=registration.generation,
            reason=registration.state,
        )


def clean_git(head: str = HEAD, branch: str = "feature/eng-9") -> FakeGitRunner:
    return FakeGitRunner(
        responses={
            ("status", "--porcelain"): "",
            ("rev-parse", "HEAD"): head + "\n",
            ("rev-parse", "--abbrev-ref", "HEAD"): branch + "\n",
            ("fetch", "--", "origin", "main"): "",
            ("fetch", "--", "origin", branch): "",
            ("rev-parse", f"origin/{branch}"): head + "\n",
            ("merge-base", "HEAD", "origin/main"): BASE + "\n",
            ("diff", "--name-only", BASE, head): "src/app.py\ntests/test_app.py\n",
        }
    )


@pytest.fixture
def emitter_parts(
    tmp_path: Path,
) -> tuple[CandidateEmitter, FakeGitRunner, FakeDeliverer]:
    git = clean_git()
    deliverer = FakeDeliverer()
    root = tmp_path / "manifests"
    root.mkdir()
    emitter = CandidateEmitter(
        projects={
            "demo": ProjectConfig(
                linear_team="infrastructure",
                repo_path=tmp_path,
                integration_branch="main",
                github_repo="j-paterson/demo",
            )
        },
        git=git,
        manifest_root=root,
        delivery=deliverer,
        now=lambda: NOW,
    )
    return emitter, git, deliverer


@pytest.mark.asyncio
async def test_emits_immutable_manifest_and_delivers_typed_wake(
    emitter_parts: tuple[CandidateEmitter, FakeGitRunner, FakeDeliverer],
    tmp_path: Path,
) -> None:
    emitter, git, deliverer = emitter_parts
    result = await emitter.emit(
        "demo", "ENG-9", verification=(("uv run pytest -q", "564 passed"),)
    )
    assert result.delivery.delivered is True
    assert result.reused_manifest is False
    assert result.event.status == "CANDIDATE_READY"
    assert result.event.issue_id == "ENG-9"
    assert result.event.candidate_sha == HEAD
    assert result.event.base_sha == BASE
    # INFRA-400: a fresh mint names the role-neutral wake kind.
    assert result.event.event_id == (
        f"candidate_ready-eng-9-{HEAD[:12]}-20260828T120000"
    )
    manifest = read_manifest(result.manifest_path, root=tmp_path / "manifests")
    assert manifest.branch == "feature/eng-9"
    assert manifest.changed_files == ("src/app.py", "tests/test_app.py")
    assert manifest.verification == (("uv run pytest -q", "564 passed"),)
    assert deliverer.events == [("demo", result.event)]
    assert ("git", "fetch", "--", "origin", "feature/eng-9") in git.calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("requested", "written", "prefix"),
    [
        ("CANDIDATE_READY", "CANDIDATE_READY", "candidate_ready"),
        ("FABLE_READY", "CANDIDATE_READY", "candidate_ready"),
        ("REWORK_READY", "REWORK_READY", "rework_ready"),
        ("FABLE_REWORK_READY", "REWORK_READY", "rework_ready"),
        ("CANDIDATE_BLOCKED", "CANDIDATE_BLOCKED", "candidate_blocked"),
        ("FABLE_BLOCKED", "CANDIDATE_BLOCKED", "candidate_blocked"),
        ("CANDIDATE_COMPLETE", "CANDIDATE_COMPLETE", "complete"),
        ("FABLE_COMPLETE", "CANDIDATE_COMPLETE", "complete"),
    ],
)
async def test_either_status_spelling_is_accepted_and_state_b_writes_role_names(
    emitter_parts: tuple[CandidateEmitter, FakeGitRunner, FakeDeliverer],
    tmp_path: Path,
    requested: str,
    written: str,
    prefix: str,
) -> None:
    """INFRA-400 slice 2, rollout state B (INFRA-523): the caller
    (``candidate --status``) may name either spelling; the fresh manifest
    and wake carry the role-named spelling, and the event id carries the
    role-named prefix (slice 1)."""

    emitter, _, deliverer = emitter_parts
    result = await emitter.emit(
        "demo",
        "ENG-9",
        verification=(("uv run pytest -q", "564 passed"),),
        blockers=("sandbox denies network",),
        status=requested,
    )
    assert result.event.status == written
    assert result.event.event_id.startswith(f"{prefix}-eng-9-")
    manifest = read_manifest(result.manifest_path, root=tmp_path / "manifests")
    assert manifest.status == written
    assert deliverer.events == [("demo", result.event)]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["SOL_READY", "candidate_ready", ""])
async def test_an_unknown_status_spelling_is_refused_before_any_write(
    emitter_parts: tuple[CandidateEmitter, FakeGitRunner, FakeDeliverer],
    tmp_path: Path,
    status: str,
) -> None:
    emitter, git, deliverer = emitter_parts
    with pytest.raises(EmissionBlocked, match="unknown wake status"):
        await emitter.emit(
            "demo", "ENG-9", verification=(("pytest", "ok"),), status=status
        )
    assert list((tmp_path / "manifests").iterdir()) == []
    assert deliverer.events == []
    assert git.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("requested", ["CANDIDATE_READY", "FABLE_READY"])
async def test_state_b_replay_of_a_legacy_sealed_manifest_keeps_its_spelling(
    emitter_parts: tuple[CandidateEmitter, FakeGitRunner, FakeDeliverer],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    requested: str,
) -> None:
    """INFRA-523: a manifest sealed by a state-A runtime (``FABLE_READY``)
    and replayed by this state-B runtime is the same identity: the replay
    compares canonical statuses, reuses the sealed file byte for byte and
    keeps its stored spelling; nothing is re-minted."""

    import hermes_orchestrator.manifests as manifests_module

    emitter, _, deliverer = emitter_parts
    with monkeypatch.context() as state_a:
        state_a.setattr(
            manifests_module,
            "MINTED_WAKE_STATUSES",
            {
                canonical: legacy
                for legacy, canonical in (
                    manifests_module.LEGACY_WAKE_STATUSES.items()
                )
            },
        )
        first = await emitter.emit(
            "demo", "ENG-9", verification=(("pytest", "ok"),)
        )
    assert first.event.status == "FABLE_READY"
    sealed = first.manifest_path.read_bytes()

    again = await emitter.emit(
        "demo", "ENG-9", verification=(("pytest", "ok"),), status=requested
    )

    assert again.reused_manifest is True
    assert again.event == first.event
    assert again.event.status == "FABLE_READY"
    assert again.manifest_path.read_bytes() == sealed
    assert sorted(p.name for p in (tmp_path / "manifests").iterdir()) == [
        first.manifest_path.name
    ]
    assert [event.status for _, event in deliverer.events] == [
        "FABLE_READY",
        "FABLE_READY",
    ]


@pytest.mark.asyncio
async def test_re_emission_reuses_the_immutable_manifest(
    emitter_parts: tuple[CandidateEmitter, FakeGitRunner, FakeDeliverer],
) -> None:
    emitter, _, deliverer = emitter_parts
    first = await emitter.emit("demo", "ENG-9", verification=(("pytest", "ok"),))
    second = await emitter.emit("demo", "ENG-9", verification=(("pytest", "ok"),))
    assert second.reused_manifest is True
    assert second.event == first.event
    assert len(deliverer.events) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({("status", "--porcelain"): " M src/app.py\n"}, "not clean"),
        ({("rev-parse", "origin/feature/eng-9"): "2" * 40 + "\n"}, "pushed branch"),
        ({("rev-parse", "--abbrev-ref", "HEAD"): "main\n"}, "feature branch"),
        ({("diff", "--name-only", BASE, HEAD): "\n"}, "no changes"),
    ],
)
async def test_invalid_freeze_boundaries_fail_closed(
    emitter_parts: tuple[CandidateEmitter, FakeGitRunner, FakeDeliverer],
    override: dict[tuple[str, ...], str],
    message: str,
) -> None:
    emitter, git, deliverer = emitter_parts
    git.responses.update(override)
    with pytest.raises(EmissionBlocked, match=message):
        await emitter.emit("demo", "ENG-9", verification=(("pytest", "ok"),))
    assert deliverer.events == []


@pytest.mark.asyncio
async def test_git_failure_and_missing_verification_fail_closed(
    emitter_parts: tuple[CandidateEmitter, FakeGitRunner, FakeDeliverer],
) -> None:
    emitter, git, deliverer = emitter_parts
    with pytest.raises(EmissionBlocked, match="verification"):
        await emitter.emit("demo", "ENG-9", verification=())
    del git.responses[("fetch", "--", "origin", "main")]
    with pytest.raises(EmissionBlocked, match="git fetch failed"):
        await emitter.emit("demo", "ENG-9", verification=(("pytest", "ok"),))
    with pytest.raises(EmissionBlocked, match="unknown project"):
        await emitter.emit("nope", "ENG-9", verification=(("pytest", "ok"),))
    assert deliverer.events == []


# --- pre-delivery intake boundary -------------------------------------------


class GateRaising:
    def __init__(self, error: Exception | None) -> None:
        self.error = error
        self.calls: list[str] = []

    def validate(self, project_key: str, candidate: object) -> None:
        self.calls.append(getattr(candidate, "event_id", ""))
        if self.error is not None:
            raise self.error


class RecordingLead:
    def __init__(self) -> None:
        self.deliveries: list[tuple[str, str]] = []

    def deliver(self, issue_id: str, packets: tuple, *, source: str = "x") -> None:
        self.deliveries.append((issue_id, source))


def gated_emitter(
    tmp_path: Path, gate: GateRaising, lead: RecordingLead | None = None
) -> tuple[CandidateEmitter, FakeDeliverer]:
    deliverer = FakeDeliverer()
    root = tmp_path / "manifests"
    root.mkdir(exist_ok=True)
    emitter = CandidateEmitter(
        projects={
            "demo": ProjectConfig(
                linear_team="infrastructure",
                repo_path=tmp_path,
                integration_branch="main",
                github_repo="j-paterson/demo",
            )
        },
        git=clean_git(),
        manifest_root=root,
        delivery=deliverer,
        now=lambda: NOW,
        intake_gate=gate,
        lead=lead,
        issue_for_failure=lambda project_key, sha: "ENG-1",
    )
    return emitter, deliverer


@pytest.mark.asyncio
async def test_intake_gate_runs_before_the_merger_is_woken(tmp_path: Path) -> None:
    from hermes_orchestrator.ci_window import MergeWindowExhausted

    gate = GateRaising(MergeWindowExhausted("full", unresolved=("m1", "m2")))
    emitter, deliverer = gated_emitter(tmp_path, gate)
    result = await emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    assert result.intake == "deferred"
    assert result.intake_reason == "full"
    assert (result.delivery.delivered, result.delivery.reason) == (
        False,
        "intake_deferred",
    )
    assert deliverer.events == []
    assert gate.calls == [result.event.event_id]


@pytest.mark.asyncio
async def test_prior_failure_at_emission_returns_packet_without_waking(
    tmp_path: Path,
) -> None:
    from hermes_orchestrator.ci_window import PriorMergeFailed
    from hermes_orchestrator.verdicts import CorrectionPacket

    packet = CorrectionPacket(
        severity="Critical",
        repository="j-paterson/demo",
        branch="feature/eng-1",
        pr_number=3,
        reviewed_sha="9" * 40,
        evidence="ci failed",
        acceptance_criterion="ci green",
        required_correction="fix",
        required_tests=(),
    )
    lead = RecordingLead()
    gate = GateRaising(PriorMergeFailed("blocked", packet=packet))
    emitter, deliverer = gated_emitter(tmp_path, gate, lead)
    result = await emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    assert result.intake == "blocked_prior_failure"
    assert deliverer.events == []
    # INFRA-249 Part A: CI custody -- the prior failure is the Reviewer's
    # to repair; nothing is routed to the Fable lead at intake.
    assert lead.deliveries == []


@pytest.mark.asyncio
async def test_clear_intake_delivers(tmp_path: Path) -> None:
    gate = GateRaising(None)
    emitter, deliverer = gated_emitter(tmp_path, gate)
    result = await emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    assert result.intake == "clear"
    assert result.delivery.delivered is True
    assert len(deliverer.events) == 1


@pytest.mark.asyncio
async def test_rejected_intake_reports_the_bounded_reason(tmp_path: Path) -> None:
    from hermes_orchestrator.review_intake import CandidateRejected

    gate = GateRaising(
        CandidateRejected("the open pull request is not proven cleanly mergeable")
    )
    emitter, deliverer = gated_emitter(tmp_path, gate)
    result = await emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    assert result.intake == "rejected"
    assert result.intake_reason == (
        "the open pull request is not proven cleanly mergeable"
    )
    assert result.delivery.reason == "intake_rejected"
    assert deliverer.events == []


@pytest.mark.asyncio
async def test_open_pull_request_mismatch_queues_the_candidate(
    tmp_path: Path,
) -> None:
    """INFRA-404 (supersedes INFRA-340's ``blocked_open_pull_request``): an
    unrelated candidate's open pull request holding the one-PR-at-a-time
    slot is NOT a blocking outcome. The candidate is handed to delivery
    exactly as a clear one is, under the typed
    ``queued_open_pull_request`` outcome naming the occupying pull
    request. Live defect: ``candidate submit INFRA-313`` printed
    ``intake_blocked_open_pull_request`` while #316 was open and wrote no
    wake, so the lead had to resubmit by hand."""

    from hermes_orchestrator.review_intake import OpenPullRequestOccupied

    gate = GateRaising(
        OpenPullRequestOccupied(
            "the open pull request branch does not match the candidate",
            pr_number=316,
        )
    )
    emitter, deliverer = gated_emitter(tmp_path, gate)
    result = await emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    assert result.intake == "queued_open_pull_request"
    assert result.intake_reason == (
        "the open pull request branch does not match the candidate"
    )
    assert result.intake_pr_number == 316
    assert [event.event_id for _, event in deliverer.events] == [
        result.event.event_id
    ]
    assert not (result.delivery.reason or "").startswith("intake_")


@pytest.mark.asyncio
async def test_uncomputed_mergeability_queues_the_candidate(
    tmp_path: Path,
) -> None:
    """INFRA-404: GitHub's mergeability recompute window right after a
    push (``pull.mergeable is None``) is the same class of wait --
    mergeability is re-proven at INTEGRATION, so the candidate is
    registered (``queued_mergeability_unknown``) instead of the lead
    polling and resubmitting by hand for minutes."""

    from hermes_orchestrator.review_intake import PullRequestMergeabilityUnknown

    gate = GateRaising(
        PullRequestMergeabilityUnknown(
            "the open pull request is not yet proven mergeable "
            "(mergeability uncomputed)",
            pr_number=14,
        )
    )
    emitter, deliverer = gated_emitter(tmp_path, gate)
    result = await emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    assert result.intake == "queued_mergeability_unknown"
    assert result.intake_pr_number == 14
    assert len(deliverer.events) == 1


class EnqueueWaitingGate:
    """A gate whose QUEUE ADMISSION boundary RETURNS the typed wait, as
    production's ``CompositeIntakeGate`` does."""

    def __init__(self, waited: object) -> None:
        self.waited = waited

    def validate(self, project_key: str, candidate: object) -> None:
        raise AssertionError("intake must ask validate_enqueue")

    def validate_enqueue(self, project_key: str, candidate: object) -> object:
        return self.waited


@pytest.mark.asyncio
async def test_a_returned_enqueue_wait_queues_the_candidate(tmp_path: Path) -> None:
    from hermes_orchestrator.review_intake import EnqueueWait

    gate = EnqueueWaitingGate(
        EnqueueWait(
            code="open_pull_request",
            detail="pull request slot occupied by #316 (feature/infra-372)",
            pr_number=316,
        )
    )
    emitter, deliverer = gated_emitter(tmp_path, gate)
    result = await emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    assert result.intake == "queued_open_pull_request"
    assert result.intake_reason == (
        "pull request slot occupied by #316 (feature/infra-372)"
    )
    assert result.intake_pr_number == 316
    assert len(deliverer.events) == 1


@pytest.mark.asyncio
async def test_stack_base_unproven_is_an_ordinary_blocked_outcome(
    tmp_path: Path,
) -> None:
    """INFRA-288: a candidate that qualifies for independent review as an
    aggregate-PR stack member, but whose base commit is not yet proven
    an ancestor of the aggregate PR head (``merge.GitHubIntakeGate.
    validate``'s ``StackBaseUnproven``), is a typed
    ``blocked_stack_base_unproven`` outcome -- an ordinary, self-resolving
    wait (a rebase, or the aggregate PR catching up), never the generic
    ``rejected``."""

    from hermes_orchestrator.review_intake import StackBaseUnproven

    gate = GateRaising(
        StackBaseUnproven(
            "the candidate's base commit is not yet an ancestor of the "
            "aggregate pull request head or the integration branch"
        )
    )
    emitter, deliverer = gated_emitter(tmp_path, gate)
    result = await emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    assert result.intake == "blocked_stack_base_unproven"
    assert result.intake_reason == (
        "the candidate's base commit is not yet an ancestor of the "
        "aggregate pull request head or the integration branch"
    )
    assert result.delivery.reason == "intake_blocked_stack_base_unproven"
    assert deliverer.events == []


# --- INFRA-372: queue admission is narrower than INTEGRATION ----------------


class EnqueueAwareGate:
    """Models the production ``review_intake.CompositeIntakeGate`` wrapping
    ``merge.GitHubIntakeGate``: a ``validate`` that still refuses (the
    INTEGRATION judgement) and a ``validate_enqueue`` that admits (the
    QUEUE ADMISSION judgement)."""

    def __init__(self, error: Exception) -> None:
        self.error = error
        self.validate_calls: list[str] = []
        self.validate_enqueue_calls: list[str] = []

    def validate(self, project_key: str, candidate: object) -> None:
        self.validate_calls.append(getattr(candidate, "event_id", ""))
        raise self.error

    def validate_enqueue(self, project_key: str, candidate: object) -> None:
        self.validate_enqueue_calls.append(getattr(candidate, "event_id", ""))
        return None


@pytest.mark.asyncio
async def test_intake_prefers_the_gates_narrower_enqueue_method(
    tmp_path: Path,
) -> None:
    """INFRA-372: when the wired gate exposes ``validate_enqueue``,
    ``CandidateEmitter._intake`` calls THAT -- never the stricter
    ``validate`` -- so a candidate a full INTEGRATION judgement would
    refuse (branch mismatch against the open aggregate PR) is still
    durably enqueued at candidate submit."""

    from hermes_orchestrator.review_intake import OpenPullRequestOccupied

    gate = EnqueueAwareGate(
        OpenPullRequestOccupied(
            "the open pull request branch does not match the candidate"
        )
    )
    emitter, deliverer = gated_emitter(tmp_path, gate)
    result = await emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    assert result.intake == "clear"
    assert result.delivery.delivered is True
    assert len(deliverer.events) == 1
    assert gate.validate_enqueue_calls == [result.event.event_id]
    assert gate.validate_calls == []


@pytest.mark.asyncio
async def test_intake_falls_back_to_validate_when_enqueue_is_unsupported(
    tmp_path: Path,
) -> None:
    """A gate with no ``validate_enqueue`` (every plain test double) is
    still asked ``validate``: a genuine refusal it raises still blocks
    with nothing delivered, and -- INFRA-404 -- the typed occupied-slot
    wait it raises queues the candidate
    (``test_open_pull_request_mismatch_queues_the_candidate`` above)."""

    from hermes_orchestrator.review_intake import CandidateRejected

    gate = GateRaising(CandidateRejected("the open pull request is a draft"))
    emitter, deliverer = gated_emitter(tmp_path, gate)
    result = await emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    assert result.intake == "rejected"
    assert result.delivery.reason == "intake_rejected"
    assert deliverer.events == []


def _open_intake_database(tmp_path: Path) -> Database:
    return Database.open(tmp_path / "intake-state.db")


def _github_pull_request(**overrides: Any) -> Any:
    from hermes_orchestrator.github import PullRequest

    arguments: dict[str, Any] = {
        "repository": "j-paterson/demo",
        "number": 3629,
        "state": "open",
        "draft": False,
        "merged": False,
        "mergeable": True,
        "merge_commit_sha": None,
        "head_sha": "e" * 40,
        "head_ref": "feature/1all-3276",
        "head_repository": "j-paterson/demo",
        "base_ref": "main",
        "base_repository": "j-paterson/demo",
    }
    arguments.update(overrides)
    return PullRequest(**arguments)


@dataclass
class RecordingFakeGitHub:
    """The minimal deterministic GitHub surface ``GitHubIntakeGate`` reads,
    local to this file so the emission-level wiring test needs no import
    from ``test_merge.py``."""

    open_pulls: tuple[Any, ...]
    full_pulls: dict[int, Any]

    def list_open_pulls(self, repository: str, *, base: str) -> tuple[Any, ...]:
        return self.open_pulls

    def get_pull_request(self, repository: str, number: int) -> Any:
        return self.full_pulls[number]


#: INFRA-372 incident identities: (issue, branch, candidate sha, real
#: correction id from the incident's own PR2 corrections).
INFRA372_CORRECTED_CANDIDATES = (
    (
        "1ALL-3281",
        "fable-ready-1all-3281-b58e93d689d2",
        "b58e93d689d2c0af668d3f3d0ec729ab41803263",
        "60d2e0e09c1f44c99f7ce433dda20cfb",
    ),
    (
        "1ALL-3387",
        "fable-ready-1all-3387-1cc710f1ed9d",
        "1cc710f1ed9d0deeb427e6b793c27f58f8847a3f",
        "a433a87f81454c399d917acede97ed63",
    ),
    (
        "1ALL-3355",
        "fable-ready-1all-3355-5d8072439baa",
        "5d8072439baa1dac8202ed3ddc8727098646ec3e",
        "364a30ad1c4c4df0a3e78189cf4e7908",
    ),
)
#: Every corrected candidate's shared reviewed parent (an invented, but
#: real-shaped, 40-hex sha each candidate's branch is proven a descendant
#: of by the fake ``is_ancestor`` probe below).
INFRA372_REVIEWED_SHA = "0" * 40


def _infra372_projects(tmp_path: Path) -> dict[str, Any]:
    return {
        "demo": ProjectConfig(
            linear_team="infrastructure",
            repo_path=tmp_path,
            integration_branch="main",
            github_repo="j-paterson/demo",
        )
    }


def _infra372_intake_gate(tmp_path: Path, github: Any, database: Database) -> Any:
    from hermes_orchestrator.merge import GitHubIntakeGate
    from hermes_orchestrator.review_intake import CompositeIntakeGate

    return CompositeIntakeGate(
        (
            GitHubIntakeGate(
                projects=_infra372_projects(tmp_path),
                github=github,
                database=database,
                # No git ancestry port wired -- proving enqueue never
                # needs one; only INTEGRATION does.
            ),
        )
    )


def _infra372_github(pr_number: int = 3629, branch: str = "feature/1all-3276") -> Any:
    from hermes_orchestrator.github import PullRequestSummary

    return RecordingFakeGitHub(
        open_pulls=(
            PullRequestSummary(
                repository="j-paterson/demo",
                number=pr_number,
                state="open",
                draft=False,
                head_sha="e" * 40,
                head_ref=branch,
                head_repository="j-paterson/demo",
                base_ref="main",
                base_repository="j-paterson/demo",
            ),
        ),
        full_pulls={pr_number: _github_pull_request(number=pr_number, head_ref=branch)},
    )


def _infra372_insert_aggregate(database: Database, *, state: str = "accepting") -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO aggregate_pull_requests(project_key, "
            "repository, pr_number, branch, base_branch, head_sha, "
            "revision, designated_at, designated_by, state, "
            "updated_at) VALUES ('demo', 'j-paterson/demo', 3629, "
            "'feature/1all-3276', 'main', ?, 1, "
            "'2026-09-17T00:00:00+00:00', 'operator', ?, "
            "'2026-09-17T00:00:00+00:00')",
            ("e" * 40, state),
        )


async def _infra372_deliver_corrected_candidates(
    tmp_path: Path,
    database: Database,
    *,
    manifest_root: Path,
    intake_gate: Any,
    deliverer: RegisteringDeliverer,
    candidates: tuple[tuple[str, str, str, str], ...] = INFRA372_CORRECTED_CANDIDATES,
    seed: bool = True,
) -> list[Any]:
    """Seed one REAL ``lead_corrections`` row per candidate (the
    production writer, ``LeadCorrectionOutbox.deliver_in``, with the
    exact incident correction id) and submit each candidate through the
    REAL ``CandidateEmitter`` composed exactly as
    ``merge_flow.build_merge_flow`` wires the INFRA-358 correction
    proof/reservation/transaction-local-reproof/custody collaborators:
    ``lead_outbox.prove_correction_binding`` /
    ``reserve_correction_binding_in`` / ``active_correction_reservation_in``
    for proof+reservation+reproof, and a real ``WorktreeLeases`` fable ->
    sol writer hand-over for custody. Returns, per candidate, its
    ``EmissionResult``."""

    from hermes_orchestrator.lead_outbox import (
        CorrectionReservation,
        active_correction_reservation_in,
        prove_correction_binding,
        reserve_correction_binding_in,
    )
    from hermes_orchestrator.verdicts import CorrectionPacket
    from hermes_orchestrator.worktrees import WorktreeLeaseInput, WorktreeLeases

    events = EventStore(database)
    leases = WorktreeLeases(database, events)
    ancestry: dict[str, set[str]] = {}

    def is_ancestor(commit: str, descendant: str) -> bool:
        return descendant in ancestry.get(commit, set())

    def prove_binding(
        project_key: str,
        issue_id: str,
        branch: str,
        candidate_sha: str,
        correction_id: str | None,
    ) -> dict[str, str] | None:
        with database.transaction() as connection:
            return prove_correction_binding(
                connection,
                project_key=project_key,
                issue_id=issue_id,
                branch=branch,
                candidate_sha=candidate_sha,
                correction_id=correction_id,
                is_ancestor=is_ancestor,
            )

    def reserve_binding(
        binding: dict[str, str], candidate_sha: str, replacement_event_id: str
    ) -> str | CorrectionReservation:
        with database.transaction() as connection:
            return reserve_correction_binding_in(
                connection,
                events,
                binding=binding,
                candidate_sha=candidate_sha,
                replacement_event_id=replacement_event_id,
                now=NOW,
            )

    def reservation_held_in(
        connection: Any,
        binding: dict[str, str],
        candidate_sha: str,
        replacement_event_id: str,
        reservation_event_id: str | None,
    ) -> bool:
        current = active_correction_reservation_in(
            connection,
            project_key=str(binding["projectKey"]),
            correction_id=str(binding["correctionId"]),
        )
        if current is None:
            return False
        if (
            reservation_event_id is not None
            and current.event_id != reservation_event_id
        ):
            return False
        return (
            current.candidate_sha == candidate_sha
            and current.replacement_event_id == replacement_event_id
        )

    def reservation_held(
        binding: dict[str, str], candidate_sha: str, replacement_event_id: str
    ) -> bool:
        return reservation_held_in(
            database, binding, candidate_sha, replacement_event_id, None
        )

    results: list[Any] = []
    for issue_id, branch, sha, correction_id in candidates:
        ancestry.setdefault(INFRA372_REVIEWED_SHA, set()).add(sha)
        lane_path = tmp_path / f"lane-{issue_id.lower()}"
        if seed:
            outbox = LeadCorrectionOutbox(
                database=database,
                events=events,
                project_for_issue=lambda _issue: "demo",
                now=lambda: NOW,
                ids=iter([correction_id]).__next__,
            )
            packet = CorrectionPacket(
                severity="Critical",
                repository="j-paterson/demo",
                branch=branch,
                pr_number=9100,
                reviewed_sha=INFRA372_REVIEWED_SHA,
                evidence="PR2 incident: candidate stranded behind the open "
                "aggregate pull request",
                acceptance_criterion="a regression covers the queue-admission "
                "boundary",
                required_correction="submit the corrected candidate with its "
                "exact correction id",
                required_tests=("test_regression",),
            )
            with database.transaction() as connection:
                created = outbox.deliver_in(connection, issue_id, (packet,))
            assert created.correction_id == correction_id

            lane_path.mkdir(parents=True, exist_ok=True)
            lease = leases.register(
                WorktreeLeaseInput(
                    project_key="demo",
                    issue_id=issue_id,
                    repo_path=str(tmp_path),
                    path=str(lane_path),
                    branch=branch,
                    remote="origin",
                )
            )
            lease_id = lease.lease_id
        else:
            # A replay/restart resubmission of an ALREADY-seeded
            # candidate: reuse its existing correction row and worktree
            # lease rather than re-registering (both are keyed
            # uniquely and durable across the restart this proves).
            row = database.execute(
                "SELECT lease_id FROM worktree_leases WHERE project_key = "
                "'demo' AND issue_id = ? AND state = 'active' ORDER BY "
                "acquired_at DESC, rowid DESC LIMIT 1",
                (issue_id,),
            ).fetchone()
            assert row is not None, f"no existing lease for {issue_id!r}"
            lease_id = str(row["lease_id"])
        lane = ResolvedLane(
            lease_id=lease_id,
            project_key="demo",
            issue_id=issue_id,
            path=lane_path,
            branch=branch,
            expected_head=None,
        )
        git = clean_git(head=sha, branch=branch)
        git.common_dirs[tmp_path] = str(tmp_path / ".git")
        git.common_dirs[lane_path] = str(tmp_path / ".git")
        git.responses[("rev-parse", "--path-format=absolute", "--show-toplevel")] = (
            str(lane_path) + "\n"
        )
        emitter = CandidateEmitter(
            projects=_infra372_projects(tmp_path),
            git=git,
            manifest_root=manifest_root,
            delivery=deliverer,
            now=lambda: NOW,
            intake_gate=intake_gate,
            lease_transfer=leases,
            reviewer_ref=lambda project_key: "thr_sol:1",
            correction_binding=prove_binding,
            reserve_correction=reserve_binding,
            reservation_held=reservation_held,
            reservation_held_in=reservation_held_in,
            # Sol correction 110ed759 (INFRA-219 R3): production wires the
            # durable-wake reader alongside the correction collaborators
            # (see ``merge_flow.build_merge_flow``) so the stale-manifest
            # gate binds exactly as it does in production.
            durable_wake=DatabaseDurableWakeReader(database),
        )
        result = await emitter.emit(
            "demo",
            issue_id,
            verification=(("uv run pytest -q", "ok"),),
            correction_id=correction_id,
            resolved_lane=lane,
        )
        assert result.intake == "clear", (issue_id, result.intake_reason)
        results.append(result)
    return results


@pytest.mark.asyncio
async def test_production_wiring_durably_enqueues_the_three_stranded_candidates(
    tmp_path: Path,
) -> None:
    """INFRA-372 end to end, with the REAL ``merge.GitHubIntakeGate`` and
    ``review_intake.CompositeIntakeGate`` wired exactly as
    ``merge_flow.build_merge_flow`` composes them (the same ``intake_gate``
    instance for both ``CandidateEmitter`` and turn-time admission): PR2's
    sole aggregate pull request #3629 is open on ``feature/1all-3276``,
    and each of the three independent, corrected candidates (1ALL-3281,
    1ALL-3387, 1ALL-3355 -- their own real branch and correction
    identities from the incident) is on its own branch.

    Sol correction f9299b6e packet 2: this now drives the enqueue path
    with the REAL INFRA-358 correction proof/reservation/transaction-
    local-reproof/custody collaborators wired exactly as
    ``merge_flow.build_merge_flow`` composes them (see
    ``_infra372_deliver_corrected_candidates``) and passes each
    candidate's EXACT ``correction_id`` instead of discarding it, so the
    one-candidate-at-a-time reviewer gate (INFRA-221) is exercised
    through the REAL ``CodexMerger.register_wake`` rather than a fake
    that always reports ``delivered=True``: the FIRST candidate is
    dispatched, and the second and third are durably enqueued with
    production's own ``delivered=False``/``candidate_queued`` semantics.
    A replay of the same corrected candidate is a zero-write, zero-
    second-delivery, zero-second-retirement no-op (the immutable
    manifest is reused)."""

    database = _open_intake_database(tmp_path)
    try:
        _infra372_insert_aggregate(database, state="accepting")
        stored_channel(database)
        github = _infra372_github()
        intake_gate = _infra372_intake_gate(tmp_path, github, database)
        merger = CodexMerger(
            rpc=NullRpc(),
            database=database,
            projects=_infra372_projects(tmp_path),
            prompt_file=Path(__file__).parent.parent / "prompts" / "codex-merger.md",
            now=lambda: NOW,
        )
        root = tmp_path / "manifests"
        root.mkdir()
        deliverer = RegisteringDeliverer(merger, root)

        results = await _infra372_deliver_corrected_candidates(
            tmp_path, database, manifest_root=root, intake_gate=intake_gate,
            deliverer=deliverer,
        )

        # The FIRST candidate wins the one-candidate-at-a-time reviewer
        # gate; the second and third are durably queued behind it --
        # production's own semantics, never a stub's.
        assert results[0].delivery.delivered is True
        assert results[1].delivery.delivered is False
        assert results[1].delivery.reason == CANDIDATE_QUEUED
        assert results[2].delivery.delivered is False
        assert results[2].delivery.reason == CANDIDATE_QUEUED
        assert len(deliverer.registrations) == 3

        # Every candidate's manifest seals its OWN named correction and
        # reservation identity -- never dropped, never cross-wired.
        for (issue_id, branch, sha, correction_id), result in zip(
            INFRA372_CORRECTED_CANDIDATES, results, strict=True
        ):
            manifest = read_manifest(result.manifest_path, root=root)
            assert manifest.correction_binding is not None
            assert manifest.correction_binding["correctionId"] == correction_id
            assert (
                manifest.correction_binding["replacementCandidateSha"] == sha
            )
            assert manifest.correction_binding["branch"] == branch
            assert manifest.correction_binding["issueId"] == issue_id
            # The sealed wake names the reservation's OWN deterministic
            # compare-and-set identity (epoch 0: no correction here has
            # ever been released) -- never a foreign or invented one.
            assert result.event.reservation_event_id == (
                correction_reservation_event_id("demo", correction_id, epoch=0)
            )

        # Durable registration retires EXACTLY the named correction for
        # every one of the three candidates (whether dispatched or
        # queued -- retirement happens at durable registration, not at
        # delivery), and leaves an unrelated correction untouched.
        for _issue_id, _branch, _sha, correction_id in INFRA372_CORRECTED_CANDIDATES:
            row = database.execute(
                "SELECT state FROM lead_corrections WHERE correction_id = ?",
                (correction_id,),
            ).fetchone()
            assert row["state"] == RESOLVED_CORRECTION_STATE
            resolved = database.execute(
                "SELECT count(*) AS n FROM events WHERE event_type = "
                "'lead_correction.resolved' AND aggregate_id = ?",
                (correction_id,),
            ).fetchone()["n"]
            assert resolved == 1

        unrelated_events = EventStore(database)
        unrelated_outbox = LeadCorrectionOutbox(
            database=database, events=unrelated_events,
            project_for_issue=lambda _issue: "demo", now=lambda: NOW,
            ids=iter(["deadbeefdeadbeefdeadbeefdeadbeef"]).__next__,
        )
        with database.transaction() as connection:
            unrelated = unrelated_outbox.deliver_in(
                connection, "1ALL-9999",
                (CorrectionPacket(
                    severity="Important", repository="j-paterson/demo",
                    branch="feature/1all-9999", pr_number=9200,
                    reviewed_sha="8" * 40, evidence="unrelated",
                    acceptance_criterion="unrelated",
                    required_correction="unrelated",
                    required_tests=("test_unrelated",),
                ),),
            )
        assert database.execute(
            "SELECT state FROM lead_corrections WHERE correction_id = ?",
            (unrelated.correction_id,),
        ).fetchone()["state"] == "pending"

        # Replay: the SAME second (queued) candidate resubmitted is a
        # zero-write, zero-duplicate no-op -- one manifest, one wake row,
        # one retirement.
        _, _, _, replay_correction = INFRA372_CORRECTED_CANDIDATES[1]
        replay_results = await _infra372_deliver_corrected_candidates(
            tmp_path, database, manifest_root=root, intake_gate=intake_gate,
            deliverer=deliverer,
            candidates=(INFRA372_CORRECTED_CANDIDATES[1],),
            seed=False,
        )
        assert replay_results[0].reused_manifest is True
        wake_rows = database.execute(
            "SELECT count(*) AS n FROM wake_deliveries WHERE "
            "project_key = 'demo'"
        ).fetchone()["n"]
        assert wake_rows == 3
        replay_resolved = database.execute(
            "SELECT count(*) AS n FROM events WHERE event_type = "
            "'lead_correction.resolved' AND aggregate_id = ?",
            (replay_correction,),
        ).fetchone()["n"]
        assert replay_resolved == 1
        # No second pull request is ever listed or created: the fake
        # GitHub double exposes no ``create_pull_request`` at all, and
        # ``list_open_pulls``/``get_pull_request`` were the only reads.
    finally:
        database.close()

    # Restart: reopen the database and replay the SAME corrected
    # candidate again -- still one manifest, one wake, one retirement,
    # and the unrelated correction's row is byte-for-byte unchanged.
    db_path = tmp_path / "intake-state.db"
    reopened = Database.open(db_path)
    try:
        github = _infra372_github()
        intake_gate = _infra372_intake_gate(tmp_path, github, reopened)
        merger = CodexMerger(
            rpc=NullRpc(),
            database=reopened,
            projects=_infra372_projects(tmp_path),
            prompt_file=Path(__file__).parent.parent / "prompts" / "codex-merger.md",
            now=lambda: NOW,
        )
        root = tmp_path / "manifests"
        deliverer = RegisteringDeliverer(merger, root)
        restart_results = await _infra372_deliver_corrected_candidates(
            tmp_path, reopened, manifest_root=root, intake_gate=intake_gate,
            deliverer=deliverer,
            candidates=(INFRA372_CORRECTED_CANDIDATES[1],),
            seed=False,
        )
        assert restart_results[0].reused_manifest is True
        wake_rows_after_restart = reopened.execute(
            "SELECT count(*) AS n FROM wake_deliveries WHERE "
            "project_key = 'demo'"
        ).fetchone()["n"]
        assert wake_rows_after_restart == 3
        replay_resolved_after_restart = reopened.execute(
            "SELECT count(*) AS n FROM events WHERE event_type = "
            "'lead_correction.resolved' AND aggregate_id = ?",
            (replay_correction,),
        ).fetchone()["n"]
        assert replay_resolved_after_restart == 1
        for _issue_id, _branch, _sha, correction_id in INFRA372_CORRECTED_CANDIDATES:
            row = reopened.execute(
                "SELECT state FROM lead_corrections WHERE correction_id = ?",
                (correction_id,),
            ).fetchone()
            assert row["state"] == RESOLVED_CORRECTION_STATE
        assert reopened.execute(
            "SELECT state FROM lead_corrections WHERE correction_id = ?",
            (unrelated.correction_id,),
        ).fetchone()["state"] == "pending"
    finally:
        reopened.close()


def _infra372_correction_ports(
    database: Database, *, ancestry: dict[str, set[str]] | None = None
) -> dict[str, Any]:
    """The REAL INFRA-358 correction collaborators (proof/reservation/
    reproof), wired exactly as
    ``_infra372_deliver_corrected_candidates`` wires them into
    ``CandidateEmitter`` -- factored out so the stale/foreign/already-
    resolved refusal tests below can wire the SAME production
    composition without duplicating it three times."""

    from hermes_orchestrator.lead_outbox import (
        CorrectionReservation,
        active_correction_reservation_in,
        prove_correction_binding,
        reserve_correction_binding_in,
    )

    events = EventStore(database)
    known = ancestry if ancestry is not None else {}

    def is_ancestor(commit: str, descendant: str) -> bool:
        return descendant in known.get(commit, set())

    def prove_binding(
        project_key: str,
        issue_id: str,
        branch: str,
        candidate_sha: str,
        correction_id: str | None,
    ) -> dict[str, str] | None:
        with database.transaction() as connection:
            return prove_correction_binding(
                connection,
                project_key=project_key,
                issue_id=issue_id,
                branch=branch,
                candidate_sha=candidate_sha,
                correction_id=correction_id,
                is_ancestor=is_ancestor,
            )

    def reserve_binding(
        binding: dict[str, str], candidate_sha: str, replacement_event_id: str
    ) -> str | CorrectionReservation:
        with database.transaction() as connection:
            return reserve_correction_binding_in(
                connection,
                events,
                binding=binding,
                candidate_sha=candidate_sha,
                replacement_event_id=replacement_event_id,
                now=NOW,
            )

    def reservation_held_in(
        connection: Any,
        binding: dict[str, str],
        candidate_sha: str,
        replacement_event_id: str,
        reservation_event_id: str | None,
    ) -> bool:
        current = active_correction_reservation_in(
            connection,
            project_key=str(binding["projectKey"]),
            correction_id=str(binding["correctionId"]),
        )
        if current is None:
            return False
        if (
            reservation_event_id is not None
            and current.event_id != reservation_event_id
        ):
            return False
        return (
            current.candidate_sha == candidate_sha
            and current.replacement_event_id == replacement_event_id
        )

    def reservation_held(
        binding: dict[str, str], candidate_sha: str, replacement_event_id: str
    ) -> bool:
        return reservation_held_in(
            database, binding, candidate_sha, replacement_event_id, None
        )

    return {
        "correction_binding": prove_binding,
        "reserve_correction": reserve_binding,
        "reservation_held": reservation_held,
        "reservation_held_in": reservation_held_in,
    }


def _infra372_lane(
    database: Database,
    tmp_path: Path,
    git: FakeGitRunner,
    *,
    issue_id: str,
    branch: str,
    lane_name: str,
) -> tuple[WorktreeLeases, ResolvedLane]:
    leases = WorktreeLeases(database, EventStore(database))
    lane_path = tmp_path / lane_name
    lane_path.mkdir()
    lease = leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id=issue_id,
            repo_path=str(tmp_path),
            path=str(lane_path),
            branch=branch,
            remote="origin",
        )
    )
    git.common_dirs[tmp_path] = str(tmp_path / ".git")
    git.common_dirs[lane_path] = str(tmp_path / ".git")
    git.responses[("rev-parse", "--path-format=absolute", "--show-toplevel")] = (
        str(lane_path) + "\n"
    )
    lane = ResolvedLane(
        lease_id=lease.lease_id,
        project_key="demo",
        issue_id=issue_id,
        path=lane_path,
        branch=branch,
        expected_head=None,
    )
    return leases, lane


@pytest.mark.asyncio
async def test_a_stale_correction_binding_refuses_with_zero_writes(
    tmp_path: Path,
) -> None:
    """INFRA-372 correction packet 2, required test 3: a named
    correction whose ``reviewed_sha`` IS this very candidate's own head
    does not supersede anything. ``CorrectionBindingRefused``
    (``correction_binding_stale``) refuses before any manifest,
    reservation, wake, or retirement write -- through the SAME real
    ``CandidateEmitter``/production correction-port composition the
    happy path above drives."""

    from hermes_orchestrator.lead_outbox import (
        CORRECTION_BINDING_STALE,
        CorrectionBindingRefused,
        LeadCorrectionOutbox,
    )
    from hermes_orchestrator.verdicts import CorrectionPacket

    issue_id, branch, head, correction_id = INFRA372_CORRECTED_CANDIDATES[0]
    database = _open_intake_database(tmp_path)
    try:
        _infra372_insert_aggregate(database, state="accepting")
        github = _infra372_github()
        intake_gate = _infra372_intake_gate(tmp_path, github, database)
        root = tmp_path / "manifests"
        root.mkdir()
        outbox = LeadCorrectionOutbox(
            database=database,
            events=EventStore(database),
            project_for_issue=lambda _issue: "demo",
            now=lambda: NOW,
            ids=iter([correction_id]).__next__,
        )
        with database.transaction() as connection:
            # The reviewed sha IS this candidate's own head: nothing to
            # supersede.
            outbox.deliver_in(
                connection,
                issue_id,
                (
                    CorrectionPacket(
                        severity="Critical",
                        repository="j-paterson/demo",
                        branch=branch,
                        pr_number=9100,
                        reviewed_sha=head,
                        evidence="stale binding",
                        acceptance_criterion="stale binding",
                        required_correction="stale binding",
                        required_tests=("test_stale",),
                    ),
                ),
            )
        git = clean_git(head=head, branch=branch)
        leases, lane = _infra372_lane(
            database, tmp_path, git,
            issue_id=issue_id, branch=branch, lane_name="lane",
        )
        emitter = CandidateEmitter(
            projects=_infra372_projects(tmp_path),
            git=git,
            manifest_root=root,
            delivery=FakeDeliverer(),
            now=lambda: NOW,
            intake_gate=intake_gate,
            lease_transfer=leases,
            **_infra372_correction_ports(database),
        )
        with pytest.raises(CorrectionBindingRefused) as excinfo:
            await emitter.emit(
                "demo",
                issue_id,
                verification=(("uv run pytest -q", "ok"),),
                correction_id=correction_id,
                resolved_lane=lane,
            )
        assert excinfo.value.code == CORRECTION_BINDING_STALE
        assert list(root.glob("*.json")) == []
        assert database.execute(
            "SELECT count(*) AS n FROM wake_deliveries"
        ).fetchone()["n"] == 0
        assert database.execute(
            "SELECT state FROM lead_corrections WHERE correction_id = ?",
            (correction_id,),
        ).fetchone()["state"] == "pending"
        assert leases.get(lane.lease_id).writer_role == "builder"
    finally:
        database.close()


@pytest.mark.asyncio
async def test_a_foreign_correction_binding_refuses_with_zero_writes(
    tmp_path: Path,
) -> None:
    """INFRA-372 correction packet 2, required test 3: a named
    correction that genuinely exists but was recorded for a DIFFERENT
    issue/branch than this submission refuses
    ``correction_binding_foreign`` with zero manifest, reservation, wake
    or retirement writes."""

    from hermes_orchestrator.lead_outbox import (
        CORRECTION_BINDING_FOREIGN,
        CorrectionBindingRefused,
        LeadCorrectionOutbox,
    )
    from hermes_orchestrator.verdicts import CorrectionPacket

    issue_id, branch, head, correction_id = INFRA372_CORRECTED_CANDIDATES[0]
    database = _open_intake_database(tmp_path)
    try:
        _infra372_insert_aggregate(database, state="accepting")
        github = _infra372_github()
        intake_gate = _infra372_intake_gate(tmp_path, github, database)
        root = tmp_path / "manifests"
        root.mkdir()
        outbox = LeadCorrectionOutbox(
            database=database,
            events=EventStore(database),
            project_for_issue=lambda _issue: "demo",
            now=lambda: NOW,
            ids=iter([correction_id]).__next__,
        )
        with database.transaction() as connection:
            # The correction is real, but recorded for a DIFFERENT issue.
            outbox.deliver_in(
                connection,
                "1ALL-9999",
                (
                    CorrectionPacket(
                        severity="Critical",
                        repository="j-paterson/demo",
                        branch=branch,
                        pr_number=9100,
                        reviewed_sha=INFRA372_REVIEWED_SHA,
                        evidence="foreign binding",
                        acceptance_criterion="foreign binding",
                        required_correction="foreign binding",
                        required_tests=("test_foreign",),
                    ),
                ),
            )
        git = clean_git(head=head, branch=branch)
        leases, lane = _infra372_lane(
            database, tmp_path, git,
            issue_id=issue_id, branch=branch, lane_name="lane",
        )
        emitter = CandidateEmitter(
            projects=_infra372_projects(tmp_path),
            git=git,
            manifest_root=root,
            delivery=FakeDeliverer(),
            now=lambda: NOW,
            intake_gate=intake_gate,
            lease_transfer=leases,
            **_infra372_correction_ports(database),
        )
        with pytest.raises(CorrectionBindingRefused) as excinfo:
            await emitter.emit(
                "demo",
                issue_id,
                verification=(("uv run pytest -q", "ok"),),
                correction_id=correction_id,
                resolved_lane=lane,
            )
        assert excinfo.value.code == CORRECTION_BINDING_FOREIGN
        assert list(root.glob("*.json")) == []
        assert database.execute(
            "SELECT count(*) AS n FROM wake_deliveries"
        ).fetchone()["n"] == 0
        assert database.execute(
            "SELECT state FROM lead_corrections WHERE correction_id = ?",
            (correction_id,),
        ).fetchone()["state"] == "pending"
        assert leases.get(lane.lease_id).writer_role == "builder"
    finally:
        database.close()


@pytest.mark.asyncio
async def test_an_already_resolved_correction_refuses_a_foreign_candidate(
    tmp_path: Path,
) -> None:
    """INFRA-372 correction packet 2, required test 3 (the "withdrawn"/
    no-longer-claimable shape): once a correction is durably RETIRED by
    the candidate that actually implemented it, a DIFFERENT candidate
    naming the same correction id is refused
    ``correction_not_active`` with zero further provenance, custody,
    wake or retirement writes -- the correction is no longer outstanding
    for anyone else to claim."""

    from hermes_orchestrator.lead_outbox import (
        CORRECTION_NOT_ACTIVE,
        RESOLVED_CORRECTION_STATE,
        CorrectionBindingRefused,
    )

    issue_id, branch, _head, correction_id = INFRA372_CORRECTED_CANDIDATES[0]
    database = _open_intake_database(tmp_path)
    try:
        _infra372_insert_aggregate(database, state="accepting")
        github = _infra372_github()
        intake_gate = _infra372_intake_gate(tmp_path, github, database)
        root = tmp_path / "manifests"
        root.mkdir()
        merger = CodexMerger(
            rpc=NullRpc(),
            database=database,
            projects=_infra372_projects(tmp_path),
            prompt_file=Path(__file__).parent.parent / "prompts" / "codex-merger.md",
            now=lambda: NOW,
        )
        stored_channel(database)
        deliverer = RegisteringDeliverer(merger, root)
        won = await _infra372_deliver_corrected_candidates(
            tmp_path, database, manifest_root=root, intake_gate=intake_gate,
            deliverer=deliverer, candidates=(INFRA372_CORRECTED_CANDIDATES[0],),
        )
        assert won[0].delivery.delivered is True
        assert database.execute(
            "SELECT state FROM lead_corrections WHERE correction_id = ?",
            (correction_id,),
        ).fetchone()["state"] == RESOLVED_CORRECTION_STATE

        # A DIFFERENT candidate sha, on the SAME issue/branch the
        # correction names, now claims the SAME (already-resolved)
        # correction id -- a different branch would hit
        # ``correction_binding_foreign`` first, which is covered by its
        # own focused test above.
        rival_head = "c" * 40
        rival_git = clean_git(head=rival_head, branch=branch)
        rival_leases, rival_lane = _infra372_lane(
            database, tmp_path, rival_git,
            issue_id=issue_id, branch=branch, lane_name="lane-rival",
        )
        rival = CandidateEmitter(
            projects=_infra372_projects(tmp_path),
            git=rival_git,
            manifest_root=root,
            delivery=deliverer,
            now=lambda: NOW,
            intake_gate=intake_gate,
            lease_transfer=rival_leases,
            **_infra372_correction_ports(database),
        )
        wake_count_before = database.execute(
            "SELECT count(*) AS n FROM wake_deliveries"
        ).fetchone()["n"]
        with pytest.raises(CorrectionBindingRefused) as excinfo:
            await rival.emit(
                "demo",
                issue_id,
                verification=(("uv run pytest -q", "ok"),),
                correction_id=correction_id,
                resolved_lane=rival_lane,
            )
        assert excinfo.value.code == CORRECTION_NOT_ACTIVE
        assert database.execute(
            "SELECT count(*) AS n FROM wake_deliveries"
        ).fetchone()["n"] == wake_count_before
        assert database.execute(
            "SELECT state FROM lead_corrections WHERE correction_id = ?",
            (correction_id,),
        ).fetchone()["state"] == RESOLVED_CORRECTION_STATE
        assert rival_leases.get(rival_lane.lease_id).writer_role == "builder"
    finally:
        database.close()


@pytest.mark.asyncio
async def test_lead_worktree_checkout_is_validated_and_used(
    emitter_parts: tuple[CandidateEmitter, FakeGitRunner, FakeDeliverer],
    tmp_path: Path,
) -> None:
    emitter, git, deliverer = emitter_parts
    worktree = tmp_path / "issue-worktree"
    worktree.mkdir()
    # Both checkouts share one git common dir: the same repository.
    git.common_dirs[worktree] = str(tmp_path / ".git")
    git.common_dirs[tmp_path] = str(tmp_path / ".git")

    result = await emitter.emit(
        "demo",
        "ENG-9",
        verification=(("uv run pytest -q", "12 passed"),),
        lead_checkout=worktree,
    )

    assert result.event.candidate_sha == HEAD
    assert deliverer.events
    # Every freeze-boundary git check after the repository-identity
    # probes ran against the lead's own checkout, where the candidate
    # branch actually lives — never the stable anchor's working tree.
    assert set(git.cwds[2:]) == {worktree}


@pytest.mark.asyncio
async def test_foreign_checkout_is_refused_before_any_freeze_check(
    emitter_parts: tuple[CandidateEmitter, FakeGitRunner, FakeDeliverer],
    tmp_path: Path,
) -> None:
    emitter, git, deliverer = emitter_parts
    foreign = tmp_path / "somewhere-else"
    foreign.mkdir()
    git.common_dirs[foreign] = "/other/repository/.git"
    git.common_dirs[tmp_path] = str(tmp_path / ".git")

    with pytest.raises(
        EmissionBlocked, match="does not belong to the project repository"
    ):
        await emitter.emit(
            "demo",
            "ENG-9",
            verification=(("uv run pytest -q", "12 passed"),),
            lead_checkout=foreign,
        )

    assert deliverer.events == []
    # Nothing beyond the two identity probes ran against the foreign path.
    assert git.calls[-1][1:] == (
        "rev-parse",
        "--path-format=absolute",
        "--git-common-dir",
    )


# --- operator-directed admission contract (2026-08-30) ----------------------
#
# Candidate admission requires ONLY a clean pushed sha (the freeze gate),
# an immutable manifest, and Sol intake. There is no delegation-evidence
# accounting and no mandatory verifier receipt: verification entries are
# pure advisory pass-through, and Sol and CI own verification.


def _non_trivial_git() -> FakeGitRunner:
    """A clean freeze boundary whose diff is large enough that the
    retired delegation-evidence gate would have demanded accepted
    packet coverage — kept as the canonical 'no special treatment'
    fixture for the relaxed admission contract."""

    git = clean_git()
    git.responses[("diff", "--numstat", BASE, HEAD)] = (
        "20\t15\tsrc/app.py\n5\t4\ttests/test_app.py\n"
    )
    return git


@pytest.mark.asyncio
async def test_non_trivial_candidate_admits_with_no_packet_or_verifier_wiring(
    tmp_path: Path,
) -> None:
    # The emitter is constructed with only its base seams — the
    # constructor accepts no packets/verifier/session-chain wiring at
    # all — and a non-trivial diff with zero delegation evidence and no
    # receipt is admitted: manifest written, delivery attempted, and
    # the supplied verification recorded verbatim as advisory data.
    git = _non_trivial_git()
    deliverer = FakeDeliverer()
    root = tmp_path / "manifests"
    root.mkdir()
    emitter = CandidateEmitter(
        projects={
            "demo": ProjectConfig(
                linear_team="infrastructure",
                repo_path=tmp_path,
                integration_branch="main",
                github_repo="j-paterson/demo",
            )
        },
        git=git,
        manifest_root=root,
        delivery=deliverer,
        now=lambda: NOW,
    )

    result = await emitter.emit(
        "demo", "ENG-9", verification=(("pytest", "advisory only"),)
    )

    assert result.delivery.delivered is True
    assert result.manifest_path.exists()
    assert deliverer.events == [("demo", result.event)]
    manifest = read_manifest(result.manifest_path, root=root)
    # Pure advisory pass-through: exactly what was supplied, nothing
    # appended by admission.
    assert manifest.verification == (("pytest", "advisory only"),)


@dataclass
class FakeLease:
    """One ``worktree_leases`` row, shaped like ``WorktreeLease``."""

    lease_id: str
    project_key: str
    issue_id: str
    path: str
    branch: str
    checkpoint_sha: str | None = None


@dataclass
class FakeLeases:
    """``WorktreeLeases.active``-shaped read port for INFRA-219 L5."""

    rows: tuple[FakeLease, ...] = ()

    def active(self, project_key: str | None = None) -> tuple[FakeLease, ...]:
        if project_key is None:
            return self.rows
        return tuple(row for row in self.rows if row.project_key == project_key)


def _lane_emitter(
    tmp_path: Path,
    git: FakeGitRunner,
    lane_path: Path,
    *,
    lease_transfer: object | None = None,
    reviewer_ref: Callable[[str], str | None] | None = None,
) -> tuple[CandidateEmitter, FakeDeliverer]:
    """An emitter whose project anchor is NOT the lane's own worktree."""

    deliverer = FakeDeliverer()
    root = tmp_path / "manifests"
    root.mkdir(exist_ok=True)
    git.common_dirs[lane_path] = str(tmp_path / ".git")
    git.common_dirs[tmp_path] = str(tmp_path / ".git")
    git.responses[("rev-parse", "--path-format=absolute", "--show-toplevel")] = (
        str(lane_path) + "\n"
    )
    emitter = CandidateEmitter(
        projects={
            "demo": ProjectConfig(
                linear_team="infrastructure",
                repo_path=tmp_path,
                integration_branch="main",
                github_repo="j-paterson/demo",
            )
        },
        git=git,
        manifest_root=root,
        delivery=deliverer,
        now=lambda: NOW,
        lease_transfer=lease_transfer,  # type: ignore[arg-type]
        reviewer_ref=reviewer_ref,
    )
    return emitter, deliverer


def test_resolve_lane_refuses_an_unbound_or_ambiguous_issue(
    tmp_path: Path,
) -> None:
    # INFRA-219 L5: an unresolvable lane is the hazard this closes, so
    # it fails closed before anything is written — never a guess.
    from hermes_orchestrator.emission import resolve_lane

    empty = FakeLeases()
    with pytest.raises(EmissionBlocked, match="no live worktree lease"):
        resolve_lane(empty, "demo", "ENG-9")

    duplicated = FakeLeases(
        rows=(
            FakeLease("l1", "demo", "ENG-9", str(tmp_path / "a"), "feature/eng-9"),
            FakeLease("l2", "demo", "ENG-9", str(tmp_path / "b"), "feature/eng-9"),
        )
    )
    with pytest.raises(EmissionBlocked, match="live worktree leases"):
        resolve_lane(duplicated, "demo", "ENG-9")


@pytest.mark.asyncio
async def test_publication_freezes_the_requested_issue_lane_not_the_current_checkout(
    tmp_path: Path,
) -> None:
    # THE reproduced defect (INFRA-219 L5): candidate-ready for one issue
    # froze whichever checkout the lead occupied — live, an INFRA-218
    # manifest was bound to feature/infra-217's head. A resolved lane now
    # wins outright and the lane's own worktree is what gets frozen.
    from hermes_orchestrator.emission import resolve_lane

    lane_path = tmp_path / "lane-eng-9"
    lane_path.mkdir()
    git = clean_git()
    emitter, _deliverer = _lane_emitter(tmp_path, git, lane_path)
    leases = FakeLeases(
        rows=(
            FakeLease("l1", "demo", "ENG-9", str(lane_path), "feature/eng-9"),
        )
    )

    lane = resolve_lane(leases, "demo", "ENG-9")
    result = await emitter.emit(
        "demo",
        "ENG-9",
        verification=(("uv run pytest -q", "ok"),),
        resolved_lane=lane,
    )

    assert result.event.issue_id == "ENG-9"
    # Every FREEZE read — working-tree state, HEAD, base, changed files —
    # ran in the lane's own worktree. The project anchor is still read
    # once, but only for the git-common-dir foreign-checkout check.
    freeze_cwds = {
        cwd
        for args, cwd in zip(git.calls, git.cwds, strict=True)
        if args[1:]
        in (
            ("status", "--porcelain"),
            ("rev-parse", "HEAD"),
            ("merge-base", "HEAD", "origin/main"),
        )
    }
    assert freeze_cwds == {lane_path}


@pytest.mark.asyncio
async def test_publication_refuses_a_lane_identity_that_is_not_the_request(
    tmp_path: Path,
) -> None:
    # A lane resolved for a DIFFERENT issue can never publish this
    # candidate, and nothing durable is written.
    lane_path = tmp_path / "lane-other"
    lane_path.mkdir()
    git = clean_git()
    emitter, deliverer = _lane_emitter(tmp_path, git, lane_path)
    from hermes_orchestrator.emission import ResolvedLane

    foreign = ResolvedLane(
        lease_id="l9",
        project_key="demo",
        issue_id="ENG-11",
        path=lane_path,
        branch="feature/eng-11",
        expected_head=None,
    )

    with pytest.raises(EmissionBlocked, match="resolved lane identity"):
        await emitter.emit(
            "demo",
            "ENG-9",
            verification=(("t", "ok"),),
            resolved_lane=foreign,
        )

    assert deliverer.events == []


@pytest.mark.asyncio
async def test_publication_refuses_a_lease_branch_or_head_that_disagrees(
    tmp_path: Path,
) -> None:
    # The lease row is a durable claim, not proof: a branch or HEAD that
    # disagrees with what was actually frozen fails closed.
    lane_path = tmp_path / "lane-eng-9"
    lane_path.mkdir()
    git = clean_git()
    emitter, deliverer = _lane_emitter(tmp_path, git, lane_path)
    from hermes_orchestrator.emission import ResolvedLane

    wrong_branch = ResolvedLane(
        lease_id="l1",
        project_key="demo",
        issue_id="ENG-9",
        path=lane_path,
        branch="feature/somewhere-else",
        expected_head=None,
    )
    with pytest.raises(EmissionBlocked, match="disagrees with the frozen branch"):
        await emitter.emit(
            "demo", "ENG-9", verification=(("t", "ok"),),
            resolved_lane=wrong_branch,
        )

    wrong_head = ResolvedLane(
        lease_id="l1",
        project_key="demo",
        issue_id="ENG-9",
        path=lane_path,
        branch="feature/eng-9",
        expected_head="f" * 40,
    )
    with pytest.raises(EmissionBlocked, match="expected head"):
        await emitter.emit(
            "demo", "ENG-9", verification=(("t", "ok"),),
            resolved_lane=wrong_head,
        )

    assert deliverer.events == []


# --- INFRA-200 follow-up B: administrative-drift hint --------------------


@pytest.mark.asyncio
async def test_administrative_drift_hint_is_appended_without_changing_identity(
    emitter_parts: tuple[CandidateEmitter, FakeGitRunner, FakeDeliverer],
) -> None:
    emitter, _, _ = emitter_parts
    result = await emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    event = result.event
    drift = DriftVerdict(
        kind="administrative",
        reason="only administrative paths changed",
        changed_paths=("README.md",),
    )

    hinted = wake_event_with_drift_hint(event, drift)

    # Every field a delivery or admission path reads is byte-identical --
    # the manifest hash and candidate identity stored in durable state
    # are unchanged whether or not the hint is attached.
    assert hinted.manifest_digest == event.manifest_digest
    assert hinted.event_id == event.event_id
    assert hinted.candidate_sha == event.candidate_sha
    assert hinted.base_sha == event.base_sha
    assert hinted.status == event.status
    assert hinted.issue_id == event.issue_id
    assert hinted.manifest_path == event.manifest_path
    # Only the rendered text differs: the plain render, plus one
    # trailing advisory line.
    plain = event.render(1)
    rendered = hinted.render(1)
    assert rendered.startswith(plain)
    assert rendered != plain
    assert "drift: administrative" in rendered
    assert "only administrative paths changed" in rendered


@pytest.mark.asyncio
async def test_semantic_drift_delivers_the_plain_event(
    emitter_parts: tuple[CandidateEmitter, FakeGitRunner, FakeDeliverer],
) -> None:
    emitter, _, _ = emitter_parts
    result = await emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    event = result.event

    # No drift source configured (None) and a "semantic" verdict both
    # deliver the exact, unwrapped event -- Sol gets no scoping hint.
    assert wake_event_with_drift_hint(event, None) is event
    semantic = DriftVerdict(
        kind="semantic",
        reason="semantic paths changed",
        changed_paths=("src/app.py",),
    )
    assert wake_event_with_drift_hint(event, semantic) is event


# --- INFRA-222: fable -> sol worktree-lease writer hand-over ----------------


@pytest.fixture
def leased_lane(tmp_path: Path) -> Iterator[tuple[WorktreeLeases, ResolvedLane]]:
    """A real ``WorktreeLeases`` row for ENG-9, bound to a lane directory."""

    database = Database.open(tmp_path / "leases.db")
    leases = WorktreeLeases(database, EventStore(database))
    lane_path = tmp_path / "lane-eng-9"
    lane_path.mkdir()
    lease = leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id="ENG-9",
            repo_path=str(tmp_path),
            path=str(lane_path),
            branch="feature/eng-9",
            remote="origin",
        )
    )
    lane = ResolvedLane(
        lease_id=lease.lease_id,
        project_key="demo",
        issue_id="ENG-9",
        path=lane_path,
        branch="feature/eng-9",
        expected_head=None,
    )
    try:
        yield leases, lane
    finally:
        database.close()


def test_fresh_lease_starts_writer_fable(
    leased_lane: tuple[WorktreeLeases, ResolvedLane],
) -> None:
    leases, lane = leased_lane
    assert leases.get(lane.lease_id).writer_role == "builder"


@pytest.mark.asyncio
async def test_emit_transfers_writer_to_sol_bumping_generation(
    tmp_path: Path, leased_lane: tuple[WorktreeLeases, ResolvedLane]
) -> None:
    leases, lane = leased_lane
    git = clean_git()
    emitter, deliverer = _lane_emitter(
        tmp_path,
        git,
        lane.path,
        lease_transfer=leases,
        reviewer_ref=lambda project_key: "thr_sol:1",
    )

    result = await emitter.emit(
        "demo",
        "ENG-9",
        verification=(("pytest", "ok"),),
        resolved_lane=lane,
    )

    assert result.delivery.delivered is True
    assert deliverer.events
    updated = leases.get(lane.lease_id)
    assert updated.writer_role == "reviewer"
    assert updated.writer_ref == "thr_sol:1"
    assert updated.writer_generation == 2
    assert updated.submitted_candidate_sha == HEAD


class RefusingLeaseTransfer:
    """A lease-transfer port that always refuses the hand-over."""

    def __init__(self) -> None:
        self.transfer_calls: list[dict[str, object]] = []

    def active(self, project_key: str | None = None) -> tuple[object, ...]:
        return ()

    def get(self, lease_id: str) -> object:
        @dataclass
        class Snapshot:
            writer_role: str = "fable"
            writer_ref: str | None = None
            writer_generation: int = 1
            submitted_candidate_sha: str | None = None

        return Snapshot()

    def transfer_writer(self, lease_id: str, **kwargs: object) -> object:
        self.transfer_calls.append(kwargs)
        raise RuntimeError("refused: dirty tree")


@pytest.mark.asyncio
async def test_refused_writer_transfer_blocks_emission_before_delivery(
    tmp_path: Path, leased_lane: tuple[WorktreeLeases, ResolvedLane]
) -> None:
    leases, lane = leased_lane
    git = clean_git()
    refusing = RefusingLeaseTransfer()
    emitter, deliverer = _lane_emitter(
        tmp_path, git, lane.path, lease_transfer=refusing
    )

    with pytest.raises(EmissionBlocked, match="writer transfer to sol was refused"):
        await emitter.emit(
            "demo",
            "ENG-9",
            verification=(("pytest", "ok"),),
            resolved_lane=lane,
        )

    assert deliverer.events == []
    assert len(refusing.transfer_calls) == 1
    # The lease actually bound to this issue was left completely
    # untouched by the refusal -- no manifest-reuse side effect leaked
    # a wake.
    assert leases.get(lane.lease_id).writer_role == "builder"


@pytest.mark.asyncio
async def test_emitter_without_lease_transfer_port_leaves_writer_untouched(
    tmp_path: Path, leased_lane: tuple[WorktreeLeases, ResolvedLane]
) -> None:
    leases, lane = leased_lane
    git = clean_git()
    emitter, _deliverer = _lane_emitter(tmp_path, git, lane.path)

    result = await emitter.emit(
        "demo",
        "ENG-9",
        verification=(("pytest", "ok"),),
        resolved_lane=lane,
    )

    assert result.delivery.delivered is True
    assert leases.get(lane.lease_id).writer_role == "builder"


@pytest.mark.asyncio
async def test_reemission_when_already_sol_owned_with_same_sha_is_a_noop(
    tmp_path: Path, leased_lane: tuple[WorktreeLeases, ResolvedLane]
) -> None:
    leases, lane = leased_lane
    git = clean_git()
    emitter, deliverer = _lane_emitter(
        tmp_path,
        git,
        lane.path,
        lease_transfer=leases,
        reviewer_ref=lambda project_key: "thr_sol:1",
    )

    first = await emitter.emit(
        "demo",
        "ENG-9",
        verification=(("pytest", "ok"),),
        resolved_lane=lane,
    )
    after_first = leases.get(lane.lease_id)
    assert after_first.writer_role == "reviewer"
    assert after_first.writer_generation == 2

    second = await emitter.emit(
        "demo",
        "ENG-9",
        verification=(("pytest", "ok"),),
        resolved_lane=lane,
    )
    after_second = leases.get(lane.lease_id)

    assert first.event.event_id == second.event.event_id
    assert second.reused_manifest is True
    # A no-op: still sol-owned, at the identical generation and sha --
    # not refused, and not bumped again.
    assert after_second.writer_role == "reviewer"
    assert after_second.writer_generation == 2
    assert after_second.submitted_candidate_sha == HEAD
    assert len(deliverer.events) == 2


# --- INFRA-215: prospective provenance capture at emission ------------------


def _package_snapshot(package_id: str) -> object:
    return resolve_snapshot(
        RolePackageSource(
            package_id=package_id,
            role="implementer",
            instructions="do the work",
            required_skills=(),
            optional_skills=(),
            goal="ship it",
            policy={},
            binding={},
        )
    )


@pytest.fixture
def provenance_database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "provenance.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def provenance_store(provenance_database: Database) -> RolePackageStore:
    return RolePackageStore(provenance_database)


def _full_context(project_key: str) -> AttributionContext:
    """A fixed, non-project-aware :class:`AttributionContext` -- takes
    ``project_key`` only to satisfy :type:`AttributionContextResolver`
    (INFRA-215 integration fix: the callback is ALWAYS invoked with the
    candidate's project_key), and ignores it."""

    return AttributionContext(
        software_revision="a1b2c3d",
        policy={"max_slices": 6},
        experiment_id="exp-1",
        variant_id="variant-a",
    )


def _provenance_emitter(
    tmp_path: Path,
    *,
    provenance_store: RolePackageStore | None,
    implementer_seat: Callable[[str, str], tuple[str, int] | None] | None = None,
    reviewer_ref: Callable[[str], str | None] | None = None,
    attribution_context: AttributionContextResolver | None = None,
    delivery: FakeDeliverer | None = None,
) -> tuple[CandidateEmitter, FakeDeliverer]:
    deliverer = delivery or FakeDeliverer()
    root = tmp_path / "manifests"
    root.mkdir(exist_ok=True)
    emitter = CandidateEmitter(
        projects={
            "demo": ProjectConfig(
                linear_team="infrastructure",
                repo_path=tmp_path,
                integration_branch="main",
                github_repo="j-paterson/demo",
            )
        },
        git=clean_git(),
        manifest_root=root,
        delivery=deliverer,
        now=lambda: NOW,
        provenance_store=provenance_store,
        implementer_seat=implementer_seat,
        reviewer_ref=reviewer_ref,
        attribution_context=attribution_context,
    )
    return emitter, deliverer


@pytest.mark.asyncio
async def test_emit_captures_a_captured_provenance_row_when_everything_resolves(
    tmp_path: Path, provenance_store: RolePackageStore
) -> None:
    """``'captured'`` requires EVERY one of the ten fields -- both
    package bindings AND the full attribution context (software
    revision, policy, experiment cohort)."""

    implementer_snapshot = _package_snapshot("implementer-v1")
    merger_snapshot = _package_snapshot("merger-v1")
    provenance_store.bind("cell-1", 1, implementer_snapshot)
    provenance_store.bind("thr_sol", 1, merger_snapshot)

    emitter, deliverer = _provenance_emitter(
        tmp_path,
        provenance_store=provenance_store,
        implementer_seat=lambda project_key, issue_id: ("cell-1", 1),
        reviewer_ref=lambda project_key: "thr_sol:1",
        attribution_context=_full_context,
    )

    result = await emitter.emit(
        "demo", "ENG-9", verification=(("pytest", "ok"),)
    )

    assert result.delivery.delivered is True
    recorded = provenance_store.provenance(HEAD, "demo", "ENG-9")
    assert recorded is not None
    assert recorded.capture_state == "captured"
    assert recorded.event_id == result.event.event_id
    assert recorded.implementer_seat_id == "cell-1"
    assert recorded.implementer_generation == 1
    assert recorded.implementer_package_hash == implementer_snapshot.content_hash
    assert recorded.merger_thread_id == "thr_sol"
    assert recorded.merger_generation == 1
    assert recorded.merger_package_hash == merger_snapshot.content_hash
    assert recorded.software_revision == "a1b2c3d"
    assert recorded.policy_hash == policy_hash({"max_slices": 6})
    assert recorded.experiment_id == "exp-1"
    assert recorded.variant_id == "variant-a"
    assert deliverer.events  # the wake was still delivered, unaffected


def _legacy_context_with_unrelated_default(
    unrelated: str = "untouched",
) -> AttributionContext:
    """A legacy attribution source shaped as a plain function that
    happens to carry its OWN unrelated optional/default parameter --
    e.g. a fixture seed -- unrelated to ``project_key`` entirely.

    INFRA-215 integration fix: an earlier version of this wiring used
    ``inspect.signature`` to GUESS whether a callback wanted
    ``project_key`` -- unsafe, since a callable shaped exactly like
    this one has a positional/default parameter that has NOTHING to do
    with ``project_key``, and the guess would have silently bound
    ``project_key`` into ``unrelated`` instead. That guessing was
    removed outright: ``CandidateEmitter`` always calls
    ``attribution_context(project_key)`` positionally, and a caller
    with a genuinely project-less legacy source like this one must
    adapt it EXPLICITLY at construction with a closure that ignores
    the argument -- never pass this function directly.
    """

    return AttributionContext(
        software_revision="legacy-sha",
        policy={"unrelated": unrelated},
        experiment_id="exp-legacy",
        variant_id="variant-legacy",
    )


class _LegacyContextCallableObject:
    """A legacy attribution source implemented as a callable OBJECT
    (``__call__``), not a plain function -- proving the same explicit-
    closure adaptation works identically for this shape."""

    def __init__(self, variant_id: str = "variant-object") -> None:
        self._variant_id = variant_id

    def __call__(self) -> AttributionContext:
        return AttributionContext(
            software_revision="object-sha",
            policy={"max_slices": 2},
            experiment_id="exp-object",
            variant_id=self._variant_id,
        )


@pytest.mark.asyncio
async def test_emit_adapts_a_legacy_function_with_an_unrelated_default_parameter(
    tmp_path: Path, provenance_store: RolePackageStore
) -> None:
    """Adapted EXPLICITLY at construction (``lambda project_key:
    _legacy_context_with_unrelated_default()``), never passed directly
    and never dispatched by inspecting its signature: the captured
    provenance carries the legacy source's OWN default value for
    ``unrelated``, untouched -- proving ``project_key`` was never
    accidentally routed into that unrelated parameter."""

    emitter, _deliverer = _provenance_emitter(
        tmp_path,
        provenance_store=provenance_store,
        attribution_context=lambda project_key: (
            _legacy_context_with_unrelated_default()
        ),
    )

    await emitter.emit("demo", "ENG-9", verification=(("pytest", "ok"),))

    recorded = provenance_store.provenance(HEAD, "demo", "ENG-9")
    assert recorded is not None
    assert recorded.software_revision == "legacy-sha"
    assert recorded.policy_hash == policy_hash({"unrelated": "untouched"})
    assert recorded.experiment_id == "exp-legacy"
    assert recorded.variant_id == "variant-legacy"


@pytest.mark.asyncio
async def test_emit_adapts_a_legacy_callable_object_via_explicit_closure(
    tmp_path: Path, provenance_store: RolePackageStore
) -> None:
    """The same explicit-closure adaptation, for a callable OBJECT
    (``__call__``) rather than a plain function -- the wrapping
    closure ignores ``project_key`` identically regardless of what
    kind of callable it wraps, since there is no signature inspection
    left to trip over either shape."""

    source = _LegacyContextCallableObject()
    emitter, _deliverer = _provenance_emitter(
        tmp_path,
        provenance_store=provenance_store,
        attribution_context=lambda project_key: source(),
    )

    await emitter.emit("demo", "ENG-9", verification=(("pytest", "ok"),))

    recorded = provenance_store.provenance(HEAD, "demo", "ENG-9")
    assert recorded is not None
    assert recorded.software_revision == "object-sha"
    assert recorded.experiment_id == "exp-object"
    assert recorded.variant_id == "variant-object"


@pytest.mark.asyncio
async def test_emit_captures_partial_when_the_merger_binding_is_missing(
    tmp_path: Path, provenance_store: RolePackageStore
) -> None:
    implementer_snapshot = _package_snapshot("implementer-v1")
    provenance_store.bind("cell-1", 1, implementer_snapshot)

    emitter, _deliverer = _provenance_emitter(
        tmp_path,
        provenance_store=provenance_store,
        implementer_seat=lambda project_key, issue_id: ("cell-1", 1),
        # A reviewer channel is bound, but no seat_package_bindings row
        # exists yet for it -- the merger binding "may not exist yet",
        # exactly the documented partial case.
        reviewer_ref=lambda project_key: "thr_sol:1",
        attribution_context=_full_context,
    )

    await emitter.emit("demo", "ENG-9", verification=(("pytest", "ok"),))

    recorded = provenance_store.provenance(HEAD, "demo", "ENG-9")
    assert recorded is not None
    assert recorded.capture_state == "partial"
    assert recorded.implementer_package_hash == implementer_snapshot.content_hash
    assert recorded.merger_thread_id == "thr_sol"
    assert recorded.merger_generation == 1
    assert recorded.merger_package_hash is None


@pytest.mark.asyncio
async def test_emit_captures_partial_when_no_attribution_context_is_wired(
    tmp_path: Path, provenance_store: RolePackageStore
) -> None:
    """No backfill: with both package bindings resolved but no
    ``attribution_context`` wired at all (today's default, before the
    dependent merge_flow packet wires one), the row is still
    ``'partial'`` -- software_revision/policy/experiment/variant are
    never fabricated."""

    implementer_snapshot = _package_snapshot("implementer-v1")
    merger_snapshot = _package_snapshot("merger-v1")
    provenance_store.bind("cell-1", 1, implementer_snapshot)
    provenance_store.bind("thr_sol", 1, merger_snapshot)

    emitter, _deliverer = _provenance_emitter(
        tmp_path,
        provenance_store=provenance_store,
        implementer_seat=lambda project_key, issue_id: ("cell-1", 1),
        reviewer_ref=lambda project_key: "thr_sol:1",
    )

    await emitter.emit("demo", "ENG-9", verification=(("pytest", "ok"),))

    recorded = provenance_store.provenance(HEAD, "demo", "ENG-9")
    assert recorded is not None
    assert recorded.capture_state == "partial"
    assert recorded.implementer_package_hash == implementer_snapshot.content_hash
    assert recorded.merger_package_hash == merger_snapshot.content_hash
    assert recorded.software_revision is None
    assert recorded.policy_hash is None
    assert recorded.experiment_id is None
    assert recorded.variant_id is None


@pytest.mark.asyncio
async def test_emit_blocks_admission_when_the_seat_resolver_raises(
    tmp_path: Path,
    provenance_store: RolePackageStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def _raising(project_key: str, issue_id: str) -> tuple[str, int] | None:
        raise RuntimeError("worker binding lookup failed")

    emitter, deliverer = _provenance_emitter(
        tmp_path,
        provenance_store=provenance_store,
        implementer_seat=_raising,
    )

    result = await emitter.emit(
        "demo", "ENG-9", verification=(("pytest", "ok"),)
    )

    # Emission itself never raises for a provenance failure, but INFRA-293
    # makes ADMISSION fail closed on it: the row is recorded partial (the
    # seat could not be resolved) and the candidate is not woken.
    assert result.delivery.delivered is False
    assert result.delivery.reason == PROVENANCE_PARTIAL
    assert result.blocker is not None
    assert result.blocker.missing_fields == REQUIRED_IMPLEMENTER_PROVENANCE
    assert deliverer.events == []

    recorded = provenance_store.provenance(HEAD, "demo", "ENG-9")
    # Row absent or partial are both acceptable outcomes of a raising
    # resolver; this implementation still records a partial row (every
    # other input -- no reviewer_ref wired here either -- is also
    # unresolved) rather than leaving the key with no row at all.
    assert recorded is None or recorded.capture_state == "partial"
    stderr = capsys.readouterr().err
    assert "implementer seat resolution failed" in stderr


@pytest.mark.asyncio
async def test_emit_never_raises_when_provenance_recording_itself_fails(
    tmp_path: Path,
    provenance_store: RolePackageStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A genuine storage failure while recording provenance -- unlike a
    resolver merely returning nothing -- is the one case that can leave
    the key with no row at all. Emission never raises for it, but
    INFRA-293 makes ADMISSION fail closed on the result: with no row the
    candidate is a typed ``provenance_missing`` blocker, and no wake is
    delivered."""

    class RefusingStore:
        def bound(self, seat_id: str, generation: int) -> object | None:
            return None

        def record_provenance(self, **kwargs: object) -> None:
            raise RuntimeError("disk full")

        def implementer_blocker(self, **kwargs: object) -> object | None:
            return implementer_provenance_blocker(
                provenance_store._database,  # the real gate over the real db
                **kwargs,  # type: ignore[arg-type]
            )

    emitter, deliverer = _provenance_emitter(
        tmp_path,
        provenance_store=RefusingStore(),  # type: ignore[arg-type]
        implementer_seat=lambda project_key, issue_id: ("cell-1", 1),
    )

    result = await emitter.emit(
        "demo", "ENG-9", verification=(("pytest", "ok"),)
    )

    assert result.delivery.delivered is False
    assert result.delivery.reason == PROVENANCE_MISSING
    assert result.intake == "blocked_provenance"
    assert result.blocker is not None
    assert result.blocker.reason_code == PROVENANCE_MISSING
    assert deliverer.events == []
    stderr = capsys.readouterr().err
    assert "not recorded" in stderr


_ORIGINAL_CONTEXT = AttributionContext(
    software_revision="orig-sha",
    policy={"max_slices": 6},
    experiment_id="exp-orig",
    variant_id="variant-orig",
)
_DRIFTED_CONTEXT = AttributionContext(
    software_revision="drifted-sha",
    policy={"max_slices": 99},
    experiment_id="exp-drifted",
    variant_id="variant-drifted",
)


class _MutatingDeliverer:
    """A deliverer that mutates EVERY shared resolver input DURING its
    await -- seat rotation, reviewer-channel rebind, software revision,
    policy, and experiment cohort -- simulating a full configuration
    drift racing the delivery call. Used to prove provenance is
    resolved and persisted BEFORE this await, never after."""

    def __init__(self, state: dict[str, object]) -> None:
        self.state = state
        self.events: list[tuple[str, WakeEvent]] = []

    async def deliver(self, project_key: str, event: WakeEvent) -> QueueDeliveryResult:
        self.events.append((project_key, event))
        # The race: by the time this returns, every "live" input --
        # seat, reviewer identity, software revision, policy, and
        # experiment cohort -- has moved on to something else entirely.
        self.state["seat"] = ("cell-2", 9)
        self.state["ref"] = "thr_new:5"
        self.state["context"] = _DRIFTED_CONTEXT
        return QueueDeliveryResult(
            delivered=True,
            attempts=1,
            thread_id="thr_demo",
            generation=1,
            reason="delivered",
        )


@pytest.mark.asyncio
async def test_provenance_is_frozen_before_the_delivery_await_not_after(
    tmp_path: Path,
    provenance_database: Database,
    provenance_store: RolePackageStore,
) -> None:
    """Regression: provenance must reflect the candidate's ACTUAL
    producer/reviewer/software/policy/cohort identity at the moment it
    was frozen, never whatever became true a moment later while
    ``deliver`` was in-flight -- and a later review-time attribution
    must retain those exact frozen values too, never whatever drifted
    state review time supplies instead."""

    original_implementer = _package_snapshot("implementer-original")
    original_merger = _package_snapshot("merger-original")
    rotated_implementer = _package_snapshot("implementer-rotated")
    rotated_merger = _package_snapshot("merger-rotated")
    provenance_store.bind("cell-1", 1, original_implementer)
    provenance_store.bind("thr_sol", 1, original_merger)
    provenance_store.bind("cell-2", 9, rotated_implementer)
    provenance_store.bind("thr_new", 5, rotated_merger)

    state: dict[str, object] = {
        "seat": ("cell-1", 1),
        "ref": "thr_sol:1",
        "context": _ORIGINAL_CONTEXT,
    }
    deliverer = _MutatingDeliverer(state)

    emitter, _ = _provenance_emitter(
        tmp_path,
        provenance_store=provenance_store,
        implementer_seat=lambda project_key, issue_id: state["seat"],
        reviewer_ref=lambda project_key: state["ref"],
        attribution_context=lambda project_key: state["context"],
        delivery=deliverer,
    )

    result = await emitter.emit(
        "demo", "ENG-9", verification=(("pytest", "ok"),)
    )

    assert result.delivery.delivered is True
    # The mutation genuinely took effect -- proving this is a real race,
    # not a no-op -- but AFTER delivery, so the callables would answer
    # differently now.
    assert state["seat"] == ("cell-2", 9)
    assert state["ref"] == "thr_new:5"
    assert state["context"] is _DRIFTED_CONTEXT

    recorded = provenance_store.provenance(HEAD, "demo", "ENG-9")
    assert recorded is not None
    assert recorded.capture_state == "captured"
    assert recorded.implementer_seat_id == "cell-1"
    assert recorded.implementer_generation == 1
    assert recorded.implementer_package_hash == original_implementer.content_hash
    assert recorded.merger_thread_id == "thr_sol"
    assert recorded.merger_generation == 1
    assert recorded.merger_package_hash == original_merger.content_hash
    assert recorded.software_revision == "orig-sha"
    assert recorded.policy_hash == policy_hash({"max_slices": 6})
    assert recorded.experiment_id == "exp-orig"
    assert recorded.variant_id == "variant-orig"

    # Review time: even a full drifted context AND the post-rotation
    # seats supplied directly are ignored outright -- the recorded
    # attribution retains exactly what emission froze.
    with provenance_database.transaction() as connection:
        attribution = provenance_store.record_attribution(
            connection,
            candidate_sha=HEAD,
            project_key="demo",
            issue_id="ENG-9",
            context=_DRIFTED_CONTEXT,
            implementer_seat=("cell-2", 9),
            merger_seat=("thr_new", 5),
        )
    assert attribution.attribution_source == "provenance"
    assert attribution.implementer_package_hash == original_implementer.content_hash
    assert attribution.merger_package_hash == original_merger.content_hash
    assert attribution.software_revision == "orig-sha"
    assert attribution.policy_hash == policy_hash({"max_slices": 6})
    assert attribution.experiment_id == "exp-orig"
    assert attribution.variant_id == "variant-orig"


# --- INFRA-293: admission fails closed on partial implementer provenance ----


@pytest.mark.asyncio
async def test_emit_refuses_admission_when_implementer_provenance_is_partial(
    tmp_path: Path, provenance_store: RolePackageStore
) -> None:
    """The INFRA-276 shape: the implementer seat cannot be resolved at
    emission, so the captured row is ``partial`` with NULL implementer
    identity. The row is still recorded (evidence, never backfilled), but
    the candidate is NOT admitted: a typed ``provenance_partial`` blocker
    naming the missing fields comes back, and the Merger is never woken."""

    provenance_store.bind("thr_sol", 1, _package_snapshot("bounded-merger-v1"))
    emitter, deliverer = _provenance_emitter(
        tmp_path,
        provenance_store=provenance_store,
        implementer_seat=lambda project_key, issue_id: None,
        reviewer_ref=lambda project_key: "thr_sol:1",
        attribution_context=_full_context,
    )

    result = await emitter.emit("demo", "ENG-9", verification=(("pytest", "ok"),))

    assert result.delivery.delivered is False
    assert result.delivery.attempts == 0
    assert result.delivery.reason == PROVENANCE_PARTIAL
    assert result.intake == "blocked_provenance"
    assert result.blocker is not None
    assert result.blocker.reason_code == PROVENANCE_PARTIAL
    assert result.blocker.missing_fields == REQUIRED_IMPLEMENTER_PROVENANCE
    assert result.blocker.candidate_sha == HEAD
    assert "successor candidate" in result.blocker.recovery
    assert "provenance partial" in result.intake_reason
    assert deliverer.events == []
    recorded = provenance_store.provenance(HEAD, "demo", "ENG-9")
    assert recorded is not None
    assert recorded.capture_state == "partial"
    assert recorded.implementer_seat_id is None
    assert recorded.merger_package_hash is not None


@pytest.mark.asyncio
async def test_emit_refuses_admission_when_only_the_package_binding_is_missing(
    tmp_path: Path, provenance_store: RolePackageStore
) -> None:
    """A seat and generation resolved but no ``seat_package_bindings`` row
    for that exact pair -- the ``lead_assignments.package_hash = NULL``
    shape of the incident -- is still a partial implementer identity."""

    emitter, deliverer = _provenance_emitter(
        tmp_path,
        provenance_store=provenance_store,
        implementer_seat=lambda project_key, issue_id: ("cell-1", 1),
        attribution_context=_full_context,
    )

    result = await emitter.emit("demo", "ENG-9", verification=(("pytest", "ok"),))

    assert result.delivery.delivered is False
    assert result.blocker is not None
    assert result.blocker.missing_fields == ("implementer_package_hash",)
    assert deliverer.events == []


@pytest.mark.asyncio
async def test_emit_blocked_on_provenance_keeps_the_worktree_lease_with_fable(
    tmp_path: Path,
    provenance_store: RolePackageStore,
    leased_lane: tuple[WorktreeLeases, ResolvedLane],
) -> None:
    """The gate runs BEFORE the writer hand-over: a refused candidate never
    transfers the issue's worktree lease to Sol, so the lead keeps custody
    and can submit the successor without any lease repair."""

    leases, lane = leased_lane
    git = clean_git()
    root = tmp_path / "manifests"
    root.mkdir(exist_ok=True)
    git.common_dirs[lane.path] = str(tmp_path / ".git")
    git.common_dirs[tmp_path] = str(tmp_path / ".git")
    git.responses[("rev-parse", "--path-format=absolute", "--show-toplevel")] = (
        str(lane.path) + "\n"
    )
    deliverer = FakeDeliverer()
    emitter = CandidateEmitter(
        projects={
            "demo": ProjectConfig(
                linear_team="infrastructure",
                repo_path=tmp_path,
                integration_branch="main",
                github_repo="j-paterson/demo",
            )
        },
        git=git,
        manifest_root=root,
        delivery=deliverer,
        now=lambda: NOW,
        lease_transfer=leases,  # type: ignore[arg-type]
        reviewer_ref=lambda project_key: "thr_sol:1",
        provenance_store=provenance_store,
        implementer_seat=lambda project_key, issue_id: None,
    )

    result = await emitter.emit(
        "demo", "ENG-9", verification=(("pytest", "ok"),), resolved_lane=lane
    )

    assert result.blocker is not None
    assert deliverer.events == []
    lease = leases.get(lane.lease_id)
    assert lease.writer_role == "builder"
    assert lease.submitted_candidate_sha is None


@pytest.mark.asyncio
async def test_emit_admits_a_complete_successor_after_a_partial_candidate(
    tmp_path: Path, provenance_store: RolePackageStore
) -> None:
    """Recovery is append-only: the partial candidate's row is untouched,
    and a successor sha whose implementer identity resolves completely is
    admitted and woken through the ordinary path."""

    implementer_snapshot = _package_snapshot("implementer-v1")
    provenance_store.bind("cell-1", 1, implementer_snapshot)
    provenance_store.bind("thr_sol", 1, _package_snapshot("bounded-merger-v1"))
    seat: dict[str, tuple[str, int] | None] = {"value": None}
    git = clean_git()
    deliverer = FakeDeliverer()
    root = tmp_path / "manifests"
    root.mkdir(exist_ok=True)
    emitter = CandidateEmitter(
        projects={
            "demo": ProjectConfig(
                linear_team="infrastructure",
                repo_path=tmp_path,
                integration_branch="main",
                github_repo="j-paterson/demo",
            )
        },
        git=git,
        manifest_root=root,
        delivery=deliverer,
        now=lambda: NOW,
        reviewer_ref=lambda project_key: "thr_sol:1",
        provenance_store=provenance_store,
        implementer_seat=lambda project_key, issue_id: seat["value"],
        attribution_context=_full_context,
    )

    partial = await emitter.emit("demo", "ENG-9", verification=(("pytest", "ok"),))
    assert partial.blocker is not None
    assert deliverer.events == []

    successor = "2" * 40
    seat["value"] = ("cell-1", 1)
    git.responses[("rev-parse", "HEAD")] = successor + "\n"
    git.responses[("rev-parse", "origin/feature/eng-9")] = successor + "\n"
    git.responses[("diff", "--name-only", BASE, successor)] = "src/app.py\n"

    admitted = await emitter.emit("demo", "ENG-9", verification=(("pytest", "ok"),))

    assert admitted.blocker is None
    assert admitted.delivery.delivered is True
    assert [event.candidate_sha for _, event in deliverer.events] == [successor]
    first = provenance_store.provenance(HEAD, "demo", "ENG-9")
    second = provenance_store.provenance(successor, "demo", "ENG-9")
    assert first is not None and first.capture_state == "partial"
    assert first.implementer_seat_id is None
    assert second is not None
    assert second.implementer_seat_id == "cell-1"
    assert second.implementer_package_hash == implementer_snapshot.content_hash


@pytest.mark.asyncio
async def test_emit_without_a_provenance_store_keeps_legacy_admission(
    tmp_path: Path,
) -> None:
    """A composition that cannot capture at all (no store wired) is not
    held to the gate: it never wrote a row and admits as before."""

    emitter, deliverer = _provenance_emitter(tmp_path, provenance_store=None)

    result = await emitter.emit("demo", "ENG-9", verification=(("pytest", "ok"),))

    assert result.blocker is None
    assert result.delivery.delivered is True
    assert len(deliverer.events) == 1

