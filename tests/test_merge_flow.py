"""Verify live merge-flow composition helpers."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.attribution_source import (
    ORDINARY_EXPERIMENT_ID,
    ORDINARY_VARIANT_ID,
)
from hermes_orchestrator.ci_repair_custody import (
    CODE_CONSUME_AUTHORIZATION_MISMATCH,
    CODE_CONSUME_CONFLICT,
    CODE_CONSUME_NO_AUTHORIZATION,
    CODE_CONSUME_NOT_FINALIZED,
    CiRepairCustodyRefused,
)
from hermes_orchestrator.config import load_settings
from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.git import GitError, GitResult
from hermes_orchestrator.github import GitHubError, PullRequest
from hermes_orchestrator.lead_outbox import (
    LeadCorrectionOutbox,
    active_correction_reservation_in,
    reserve_correction_binding_in,
)
from hermes_orchestrator.manifests import read_manifest
from hermes_orchestrator.merge import AggregatePrCoordinator, ProvenMerge, _digest
from hermes_orchestrator.merge_flow import (
    DatabaseDurableWakeReader,
    _branch_head,
    _merged_candidate_proof,
    build_merge_flow,
    merger_contract_path,
)
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.review_intake import AdmittedCandidate, BranchHeadUnknown
from hermes_orchestrator.role_packages import (
    PROVENANCE_PARTIAL,
    REQUIRED_IMPLEMENTER_PROVENANCE,
    ProvenanceIncomplete,
    RolePackageSource,
    RolePackageStore,
    resolve_snapshot,
)
from hermes_orchestrator.role_packages import (
    policy_hash as role_package_policy_hash,
)
from hermes_orchestrator.verdicts import CorrectionPacket, ReviewVerdict
from hermes_orchestrator.work_claims import WorkClaims, WorkerBindings
from hermes_orchestrator.worktrees import (
    CleanupBlocked,
    WorktreeLeaseInput,
    WorktreeLeases,
)


def test_contract_prefers_the_configuration_root(tmp_path: Path) -> None:
    (tmp_path / "prompts").mkdir()
    contract = tmp_path / "prompts" / "codex-merger.md"
    contract.write_text("# contract\n", encoding="utf-8")
    assert merger_contract_path(tmp_path, package_prompts=tmp_path / "none") == (
        contract
    )


def test_contract_falls_back_to_the_running_package_tree(tmp_path: Path) -> None:
    package = tmp_path / "pkg-prompts"
    package.mkdir()
    (package / "codex-merger.md").write_text("# contract\n", encoding="utf-8")
    resolved = merger_contract_path(tmp_path / "stale-config", package_prompts=package)
    assert resolved == package / "codex-merger.md"


def test_missing_contract_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=r"codex-merger\.md"):
        merger_contract_path(tmp_path, package_prompts=tmp_path / "none")


def test_running_package_ships_the_contract() -> None:
    resolved = merger_contract_path(Path("/nonexistent-config-root"))
    assert resolved.name == "codex-merger.md"
    assert "Reviewer merge lead" in resolved.read_text(encoding="utf-8")


class _FakeKeychain:
    """A keychain stub returning a fixed token for any (service, account)."""

    def read(self, service: str, account: str) -> str:
        return "fake-token"


class _NullLinear:
    """A no-op ``LinearProjector`` collaborator; never invoked in this test."""

    async def project(self, issue_id: str, target: object, effect_id: str) -> object:
        raise AssertionError("not exercised by this test")


def _minimal_repo(tmp_path: Path) -> tuple[Path, Path]:
    """A live-flow-eligible repo/config tree with no CircleCI dependency."""

    config = tmp_path / "config"
    config.mkdir()
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts/codex-merger.md").write_text("# merger\n", encoding="utf-8")
    (config / "projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: engineering\n"
        f"    repo_path: {tmp_path}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n"
        "    ci: none\n",
        encoding="utf-8",
    )
    (config / "policies.yaml").write_text("mode: observe\n", encoding="utf-8")
    return tmp_path, tmp_path / "state"


@pytest.mark.asyncio
async def test_built_flow_admits_zero_coverage_candidate_with_no_receipt(
    tmp_path: Path,
) -> None:
    """Operator-directed admission contract (2026-08-30 directive): a
    candidate with a clean pushed feature-branch head is admitted by the
    PRODUCTION-wired emitter even when zero accepted packets cover its
    diff and no verifier receipt exists — the manifest is written and
    delivery is attempted. Test results are advisory; Sol and CI own
    verification."""

    from tests.test_emission import FakeDeliverer, _non_trivial_git

    repo_root, state_dir = _minimal_repo(tmp_path)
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
    # Swap ONLY the process/network seams for fakes — the admission
    # wiring under test is exactly what build_merge_flow constructed.
    git = _non_trivial_git()
    deliverer = FakeDeliverer()
    flow.emitter._git = git
    flow.emitter._delivery = deliverer
    flow.emitter._intake_gate = None
    # INFRA-293: admission requires the candidate's immutable implementer
    # identity, so the producing development seat is durably bound here
    # exactly as production binds it -- a work claim, its worker binding,
    # and the seat's package snapshot.
    _bind_implementer_seat(database, events, queue, issue_id="ENG-9")

    result = await flow.emitter.emit(
        "demo", "ENG-9", verification=(("pytest", "ok"),)
    )

    assert result.blocker is None
    assert result.delivery.delivered is True
    assert result.manifest_path.exists()
    assert deliverer.events == [("demo", result.event)]


@pytest.mark.asyncio
async def test_built_flow_admits_an_authentic_harness_lane_producer(
    tmp_path: Path,
) -> None:
    """INFRA-293 (Sol fdcbbeb4 C04): the production-wired emitter derives
    the implementer identity from the one authentic producing claim. A
    single supported HARNESS-lane claim with its active worker binding
    and bound implementer package captures complete provenance and is
    admitted -- without inventing a development claim, choosing another
    seat, or relaxing the completeness gate."""

    from tests.test_emission import HEAD, FakeDeliverer, _non_trivial_git

    repo_root, state_dir = _minimal_repo(tmp_path)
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
    flow.emitter._git = _non_trivial_git()
    deliverer = FakeDeliverer()
    flow.emitter._delivery = deliverer
    flow.emitter._intake_gate = None
    _bind_implementer_seat(
        database, events, queue, issue_id="ENG-9", cell_id="cell-h", role="harness"
    )

    result = await flow.emitter.emit(
        "demo", "ENG-9", verification=(("pytest", "ok"),)
    )

    assert result.blocker is None
    assert result.delivery.delivered is True
    provenance = RolePackageStore(database).provenance(HEAD, "demo", "ENG-9")
    assert provenance is not None
    assert provenance.implementer_seat_id == "cell-h"
    assert provenance.implementer_package_hash is not None


@pytest.mark.asyncio
async def test_built_flow_refuses_an_ambiguous_or_review_only_producer(
    tmp_path: Path,
) -> None:
    """The other half of C04: two producing claims (ambiguous) or only a
    review claim still leave the implementer identity unproven, and
    admission fails closed without duplicating ownership."""

    from tests.test_emission import FakeDeliverer, _non_trivial_git

    repo_root, state_dir = _minimal_repo(tmp_path)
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
    flow.emitter._git = _non_trivial_git()
    deliverer = FakeDeliverer()
    flow.emitter._delivery = deliverer
    flow.emitter._intake_gate = None
    _bind_implementer_seat(
        database, events, queue, issue_id="ENG-9", cell_id="cell-1", role="development"
    )
    _bind_implementer_seat(
        database, events, queue, issue_id="ENG-9", cell_id="cell-h", role="harness"
    )

    result = await flow.emitter.emit(
        "demo", "ENG-9", verification=(("pytest", "ok"),)
    )

    assert result.blocker is not None
    assert result.blocker.reason_code == PROVENANCE_PARTIAL
    assert result.delivery.delivered is False
    assert deliverer.events == []


def test_build_merge_flow_wires_no_admission_enforcement_seams(
    tmp_path: Path,
) -> None:
    # Operator directive (2026-08-30): the production emitter carries no
    # delegation-packet ledger, no verifier, and no rotation-chain
    # lookup — those constructor seams no longer exist at all.
    repo_root, state_dir = _minimal_repo(tmp_path)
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

    for seam in ("_packets", "_verifier", "_session_chain", "_grandfather_binding"):
        assert not hasattr(flow.emitter, seam)


def test_build_merge_flow_wires_configured_merger_binding_and_package_infra(
    tmp_path: Path,
) -> None:
    """INFRA-215: ``build_merge_flow`` wires the merger's role binding,
    seat-package binder, and role-package store -- verified without any
    RPC, since the composed ``CodexRpcClient`` is never started here
    (INFRA-212). A per-project prompt/package override is consumed
    entirely through the BOUND seat package at runtime (see
    ``test_codex_merger.py``'s ``_resolve_bound_contract`` coverage),
    never routed through ``merger_contract_path`` -- so the composed
    ``CodexMerger``'s legacy source-file fallback (used ONLY for a
    genuinely unbound channel) stays the plain repo-root default
    regardless of any configured ``prompt_file`` override."""

    repo_root, state_dir = _minimal_repo(tmp_path)
    (repo_root / "config" / "roles.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    merger:\n"
        "      model: gpt-5.7-custom\n",
        encoding="utf-8",
    )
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

    assert flow.merger._configured_identity("demo") == ("gpt-5.7-custom", "openai")
    assert flow.merger._package_binder is not None
    assert flow.merger._package_store is not None
    assert flow.merger._contract == "# merger\n"


def _two_runtime_repo(tmp_path: Path) -> tuple[Path, Path]:
    """A live-flow-eligible repo/config tree with TWO projects: ``demo``
    on the legacy default (codex) and ``claude-proj`` bound to
    claude-code through ``config/roles.yaml`` -- the exact per-project
    override shape ``RoleBindingsConfig`` already validates (mirrors
    ``test_build_merge_flow_wires_configured_merger_binding_and_package_
    infra``'s own ``roles.yaml`` above)."""

    config = tmp_path / "config"
    config.mkdir()
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts/codex-merger.md").write_text("# merger\n", encoding="utf-8")
    (config / "projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: engineering\n"
        f"    repo_path: {tmp_path}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n"
        "    ci: none\n"
        "  claude-proj:\n"
        "    linear_team: engineering\n"
        f"    repo_path: {tmp_path}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/claude-proj\n"
        "    ci: none\n",
        encoding="utf-8",
    )
    (config / "policies.yaml").write_text("mode: observe\n", encoding="utf-8")
    (config / "roles.yaml").write_text(
        "projects:\n"
        "  claude-proj:\n"
        "    merger:\n"
        "      runtime: claude-code\n"
        "      model: claude-fable-5-1\n",
        encoding="utf-8",
    )
    return tmp_path, tmp_path / "state"


def test_build_merge_flow_routes_each_projects_own_merger_stack(
    tmp_path: Path,
) -> None:
    """INFRA-393 S4 ("composition and CLI"): two projects in the SAME
    settings, one bound to codex (the legacy default) and one to
    claude-code -- each routes to its own runtime's collaborators, and
    the shared ``flow.rpc`` stays the codex stack's live client (there
    is at most one codex stack no matter how many codex projects share
    it)."""

    from hermes_orchestrator.claude_merger_delivery import ClaudeMergerDelivery
    from hermes_orchestrator.codex_merger import CodexMerger, ContractAwareDelivery
    from hermes_orchestrator.codex_queue import CodexQueueDelivery
    from hermes_orchestrator.merge_flow import RoutedChannels, RoutedDelivery
    from hermes_orchestrator.reviewer_channel_store import SeatReviewerChannels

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

    # The codex project's live RPC client is exposed at the top level --
    # never ``None`` merely because a SECOND runtime is also in use.
    assert flow.rpc is not None

    assert isinstance(flow.merger, RoutedChannels)
    assert isinstance(flow.delivery, RoutedDelivery)

    # Each project resolves to the exact collaborator its OWN configured
    # runtime builds -- never the other project's, and never a shared
    # fallback.
    assert isinstance(flow.merger._channels_for("demo"), CodexMerger)
    assert isinstance(flow.merger._channels_for("claude-proj"), SeatReviewerChannels)
    # ``RoutedDelivery`` always routes through each stack's OWN
    # ``contract_delivery`` -- the collaborator every real delivery
    # actually goes through (see its own docstring).
    assert isinstance(flow.delivery._delivery_for("demo"), ContractAwareDelivery)
    assert isinstance(
        flow.delivery._delivery_for("claude-proj"), ClaudeMergerDelivery
    )

    # A project outside the routing table refuses cleanly rather than
    # silently reaching some other project's stack.
    with pytest.raises(KeyError):
        flow.merger._channels_for("no-such-project")
    with pytest.raises(KeyError):
        flow.delivery._delivery_for("no-such-project")

    # A Codex-only deployment (every existing test in this module) never
    # sees a routing wrapper at all -- proven directly, not merely
    # inferred from this test's own two-project case.
    (tmp_path / "solo").mkdir()
    solo_root, solo_state = _minimal_repo(tmp_path / "solo")
    solo_settings = load_settings(solo_root, solo_state)
    solo_settings.state_dir.mkdir(parents=True, exist_ok=True)
    solo_database = Database.open(solo_settings.state_dir / "state.db")
    solo_events = EventStore(solo_database)
    solo_queue = QueueService(solo_database, solo_events, solo_settings.projects)
    solo_flow = build_merge_flow(
        solo_settings,
        database=solo_database,
        events=solo_events,
        queue=solo_queue,
        linear=_NullLinear(),
        keychain=_FakeKeychain(),
        base_env={},
    )
    assert isinstance(solo_flow.merger, CodexMerger)
    assert not isinstance(solo_flow.merger, RoutedChannels)
    assert isinstance(solo_flow.delivery, CodexQueueDelivery)
    assert not isinstance(solo_flow.delivery, RoutedDelivery)


def test_build_merge_flow_wires_provider_sessions_and_live_attribution(
    tmp_path: Path,
) -> None:
    """INFRA-215 Slice A wiring: ``build_merge_flow`` composes the
    merger with a live ``ProviderSessionReceipts`` store over the SAME
    ``database``/``events`` the rest of the flow shares, the immutable
    pre-launch software revision (the active runtime activation's git
    sha, evaluated once at build time -- never re-sampled per project
    or per call), and the merger's per-project experiment cohort
    resolved through the SAME ``LiveAttributionSource.experiment_for``
    ``merge_flow`` already uses for candidate provenance."""

    from hermes_orchestrator.attribution_source import LiveAttributionSource
    from hermes_orchestrator.provider_sessions import ProviderSessionReceipts

    repo_root, state_dir = _minimal_repo(tmp_path)
    (repo_root / "config" / "policies.yaml").write_text(
        "mode: observe\n"
        "experiments:\n"
        "  demo:\n"
        "    experiment_id: pr2-throughput\n"
        "    variant_id: variant-a\n",
        encoding="utf-8",
    )
    settings = load_settings(repo_root, state_dir)
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    database = Database.open(settings.state_dir / "state.db")
    _activate(database, git_sha="deadbeef01", generation=1)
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

    assert isinstance(flow.merger._provider_sessions, ProviderSessionReceipts)
    assert flow.merger._software_revision == "deadbeef01"
    assert flow.merger._cohort is not None
    assert flow.merger._cohort("demo") == ("pr2-throughput", "variant-a")

    # Sanity: byte-identical to a fresh ``LiveAttributionSource`` reading
    # the same durable state, so this is genuinely the live source and
    # not some independently-derived value.
    live = LiveAttributionSource(database, settings, events=events)
    live_revision = live.attribution_context().software_revision
    assert flow.merger._software_revision == live_revision
    assert flow.merger._cohort("demo") == live.experiment_for("demo")


def test_build_merge_flow_defaults_to_legacy_merger_identity_and_contract(
    tmp_path: Path,
) -> None:
    """INFRA-215: with no ``config/roles.yaml``, composition is
    byte-for-byte today's behavior."""

    from hermes_orchestrator.codex_merger import MERGER_MODEL, MERGER_PROVIDER

    repo_root, state_dir = _minimal_repo(tmp_path)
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

    assert flow.merger._configured_identity("demo") == (MERGER_MODEL, MERGER_PROVIDER)
    assert flow.merger._contract == "# merger\n"


class _RefusingKeychain:
    """A credential reader that RECORDS then REFUSES every read."""

    def __init__(self) -> None:
        self.reads: list[tuple[str, str]] = []

    def read(self, service: str, account: str) -> str:
        self.reads.append((service, account))
        raise RuntimeError(f"security exited 44 reading {service}")


def _circleci_repo(tmp_path: Path) -> tuple[Path, Path]:
    """The same tree as ``_minimal_repo`` but with a CircleCI project."""

    repo_root, state_dir = _minimal_repo(tmp_path)
    projects = repo_root / "config" / "projects.yaml"
    projects.write_text(
        projects.read_text(encoding="utf-8").replace("ci: none", "ci: circleci"),
        encoding="utf-8",
    )
    return repo_root, state_dir


def _flow_over(
    tmp_path: Path,
    keychain: object,
    *,
    circleci: bool = False,
    two_runtime: bool = False,
) -> object:
    if two_runtime:
        # INFRA-393 critique C1: the SAME ``demo`` codex project, plus a
        # second project on claude-code -- so ``flow.merger``/
        # ``flow.delivery`` are the multi-runtime routers.
        repo_root, state_dir = _two_runtime_repo(tmp_path)
    else:
        repo_root, state_dir = (
            _circleci_repo(tmp_path) if circleci else _minimal_repo(tmp_path)
        )
    settings = load_settings(repo_root, state_dir)
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    database = Database.open(settings.state_dir / "state.db")
    events = EventStore(database)
    queue = QueueService(database, events, settings.projects)
    return build_merge_flow(
        settings,
        database=database,
        events=events,
        queue=queue,
        linear=_NullLinear(),
        keychain=keychain,
        base_env={},
    )


@pytest.mark.parametrize("circleci", [False, True])
def test_build_merge_flow_reads_no_credential(
    tmp_path: Path, circleci: bool
) -> None:
    """INFRA-212: composing the graph must read nothing.

    The observed live failure was exactly this: ``submit-review`` inside
    the Codex workspace composed the full merge graph, that composition
    read the macOS Keychain, ``security`` exited 44, and a valid verdict
    could not be submitted at all. Building the flow over a keychain
    that refuses every read must now succeed, with zero reads --
    including for a deployment that DOES use CircleCI, whose token was
    the second eager read.
    """

    keychain = _RefusingKeychain()

    flow = _flow_over(tmp_path, keychain, circleci=circleci)

    assert flow is not None
    assert keychain.reads == []


def test_a_credentialed_call_still_fails_closed_at_its_point_of_use(
    tmp_path: Path,
) -> None:
    """INFRA-212: deferring is not skipping.

    A path that genuinely needs GitHub still reads the credential and
    still fails closed with the same error -- merely at the point of use
    instead of at composition. Nothing silently proceeds without the
    external effect.
    """

    keychain = _RefusingKeychain()
    flow = _flow_over(tmp_path, keychain)

    with pytest.raises(RuntimeError, match="security exited 44"):
        flow.turns._github.discover_pull_request(
            "owner/demo", branch="feature/x", head_sha="a" * 40
        )

    assert keychain.reads == [("hermes-orchestrator-github", "default")]


def test_build_merge_flow_wires_a_durable_wake_reader_into_the_emitter(
    tmp_path: Path,
) -> None:
    """Sol correction 110ed759 (INFRA-219 R3): packet L5 added the
    ``durable_wake`` port to ``CandidateEmitter`` so a manifest file
    surviving on disk is never adopted for reuse without a matching
    durable wake row for the exact event -- but the port was left
    optional and ``build_merge_flow`` composed the production emitter
    without it, so the gate never bound. This proves the emitter built by
    ``build_merge_flow`` carries a real (non-None) durable-wake reader,
    and that the reader answers correctly for a known-present and a
    known-absent event id against the SAME database the flow was built
    with -- not a fake."""

    repo_root, state_dir = _minimal_repo(tmp_path)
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

    reader = flow.emitter._durable_wake
    assert reader is not None
    assert isinstance(reader, DatabaseDurableWakeReader)

    assert reader.exists("demo", "unknown-event") is False

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO wake_deliveries("
            "project_key, event_id, status, issue_id, candidate_sha, "
            "base_sha, branch, manifest_path, manifest_digest, "
            "manifest_device, manifest_inode, manifest_size, "
            "manifest_mtime_ns, manifest_mode, state, created_at, "
            "updated_at) VALUES "
            "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "demo",
                "known-event",
                "FABLE_READY",
                "ENG-9",
                "a" * 40,
                "b" * 40,
                "feature/eng-9",
                "/tmp/manifest.json",
                "digest",
                1,
                1,
                1,
                1,
                0o100644,
                "pending",
                "2026-08-30T00:00:00+00:00",
                "2026-08-30T00:00:00+00:00",
            ),
        )

    assert reader.exists("demo", "known-event") is True
    assert reader.exists("demo", "unknown-event") is False


def test_build_merge_flow_wires_the_lease_transfer_port(tmp_path: Path) -> None:
    """INFRA-222: the same durable ``WorktreeLeases`` store is wired into
    BOTH the emitter (fable -> sol hand-over) and ``reviews`` (sol ->
    fable rework return, run inside ``record_verdict_in``'s own
    settlement transaction), backed by the SAME database the flow was
    built with -- not a fake, and not two independent stores that could
    ever disagree. INFRA-222 reopen (Sol correction): the turn service
    carries no duplicate lease-transfer ownership of its own any more --
    ``reviews`` is the single writer-return owner."""

    from hermes_orchestrator.worktrees import WorktreeLeaseInput, WorktreeLeases

    repo_root, state_dir = _minimal_repo(tmp_path)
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

    emitter_leases = flow.emitter._lease_transfer
    turns_leases = flow.reviews.lease_transfer
    assert emitter_leases is not None
    assert turns_leases is not None
    assert isinstance(emitter_leases, WorktreeLeases)
    assert isinstance(turns_leases, WorktreeLeases)
    assert not hasattr(flow.turns, "_lease_transfer")

    # Both wired instances read and write the SAME durable table: a
    # lease registered through one is visible, and transferable, through
    # the other.
    lease = emitter_leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id="ENG-9",
            repo_path=str(repo_root),
            path=str(tmp_path / "lane-eng-9"),
            branch="feature/eng-9",
            remote="origin",
        )
    )
    assert turns_leases.get(lease.lease_id).writer_role == "builder"

    assert callable(flow.emitter._reviewer_ref)
    assert flow.emitter._reviewer_ref("demo") is None


def test_build_merge_flow_wires_control_operations_and_originating_seat(
    tmp_path: Path,
) -> None:
    """INFRA-252: ``control_operations``, when supplied, is threaded
    straight into ``ReviewService`` -- the same instance, not a fake --
    alongside an ``originating_seat`` resolver built here over
    ``assignments`` and the flow's own ``database``, so a proven
    merge's terminal outcome reaches the exact seat that submitted the
    candidate."""

    from hermes_orchestrator.control_operations import ControlOperations
    from hermes_orchestrator.lead_assignments import LeadAssignments

    repo_root, state_dir = _minimal_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    database = Database.open(settings.state_dir / "state.db")
    events = EventStore(database)
    queue = QueueService(database, events, settings.projects)
    assignments = LeadAssignments(database, events=events)
    control_operations = ControlOperations(database, events=events)

    flow = build_merge_flow(
        settings,
        database=database,
        events=events,
        queue=queue,
        linear=_NullLinear(),
        keychain=_FakeKeychain(),
        base_env={},
        assignments=assignments,
        control_operations=control_operations,
    )

    assert flow.reviews.control_operations is control_operations
    assert callable(flow.reviews.originating_seat)

    with database.transaction() as connection:
        assignments.publish_in(
            connection,
            project_key="demo",
            issue_id="ENG-9",
            cell_id="cell-demo",
            session_id="11111111-1111-4111-8111-111111111111",
            profile_alias="max-a",
            instruction_id="chat-1",
            queue_transition="queued->in_development",
        )

    assert flow.reviews.originating_seat("demo", "ENG-9", "a" * 40) == (
        ("cell-demo", "11111111-1111-4111-8111-111111111111"),
        "legacy_assignment",
    )
    assert flow.reviews.originating_seat("demo", "ENG-404", "a" * 40) is None


def test_build_merge_flow_defaults_control_operations_to_none(
    tmp_path: Path,
) -> None:
    """``control_operations`` stays optional -- an existing caller that
    supplies none keeps ``ReviewService.control_operations`` ``None``,
    which itself makes every INFRA-252 receipt a no-op."""

    repo_root, state_dir = _minimal_repo(tmp_path)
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

    assert flow.reviews.control_operations is None
    # An ``originating_seat`` resolver is still wired (built over a
    # fresh ``LeadAssignments`` instance) -- harmless with no
    # ``control_operations`` to record into, and falls back cleanly.
    assert callable(flow.reviews.originating_seat)
    assert flow.reviews.originating_seat("demo", "ENG-9", "a" * 40) is None


def test_build_merge_flow_composes_sol_owned_lane_cwd_for_owner_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-223: when a desktop IPC socket is present, the delivery's
    exact-lane resolver is wired and resolves through
    ``sol_owned_lane_cwd`` against the SAME database the flow was built
    with -- not a fake, and not a resolver that only ever returns the
    generic project checkout."""

    from hermes_orchestrator.manifests import WakeEvent

    repo_root, state_dir = _minimal_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    database = Database.open(settings.state_dir / "state.db")
    events = EventStore(database)
    queue = QueueService(database, events, settings.projects)

    monkeypatch.setattr(
        "hermes_orchestrator.merge_flow.desktop_ipc_socket",
        lambda: tmp_path / "desktop.sock",
    )

    flow = build_merge_flow(
        settings,
        database=database,
        events=events,
        queue=queue,
        linear=_NullLinear(),
        keychain=_FakeKeychain(),
        base_env={},
    )

    cwd_for_event = flow.delivery._cwd_for_event
    assert cwd_for_event is not None

    event = WakeEvent(
        status="FABLE_READY",
        issue_id="ENG-9",
        candidate_sha="1" * 40,
        base_sha="2" * 40,
        manifest_path="irrelevant.json",
        event_id="evt-1",
        manifest_digest="0" * 64,
    )

    # No matching lease yet: falls back (returns None so the caller's
    # cwd_for_project applies).
    assert cwd_for_event("demo", event) is None

    lane = tmp_path / "lane-eng-9"
    lane.mkdir()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO worktree_leases("
            "lease_id, project_key, issue_id, repo_path, path, branch, "
            "remote, state, writer_role, submitted_candidate_sha, "
            "acquired_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, 'active', 'sol', ?, ?, ?)",
            (
                "lease-eng-9",
                "demo",
                "ENG-9",
                str(repo_root),
                str(lane),
                "feature/eng-9",
                "origin",
                event.candidate_sha,
                "2026-08-28T00:00:00+00:00",
                "2026-08-28T00:00:00+00:00",
            ),
        )

    # The exact Sol-owned lane now resolves through the SAME database.
    assert cwd_for_event("demo", event) == str(lane)


@dataclass
class FakeBranchHeadGit:
    """Recording fake standing in for GitVerifier's typed ``remote_head``.

    INFRA-217, Sol correction 43152bf8: ``_branch_head`` now calls the
    single typed remote-ref query rather than fetch-plus-local-rev-parse,
    so this fake exposes exactly that one seam.
    """

    heads: dict[str, str] = field(default_factory=dict)
    error: Exception | None = None
    calls: list[tuple[str, ...]] = field(default_factory=list)

    def remote_head(self, repo_path: Path, remote: str, branch: str) -> str | None:
        self.calls.append(("remote_head", str(repo_path), remote, branch))
        if self.error is not None:
            raise self.error
        return self.heads.get(f"{remote}/{branch}")


def test_branch_head_resolves_the_queried_remote_ref_sha(
    tmp_path: Path,
) -> None:
    """INFRA-202/INFRA-217: admission's branch head comes from a typed
    remote-ref query, never from the open-PR list and never from a
    fetch-plus-local-resolve pair — no GitHub call is made to resolve
    it."""

    repo_root, _ = _minimal_repo(tmp_path)
    settings = load_settings(repo_root)
    git = FakeBranchHeadGit(heads={"origin/feature/eng-9": "1" * 40})

    head = _branch_head(settings, git)

    assert head("demo", "feature/eng-9") == "1" * 40
    assert git.calls == [
        ("remote_head", str(repo_root), "origin", "feature/eng-9"),
    ]


def test_branch_head_raises_unknown_on_every_non_authoritative_failure(
    tmp_path: Path,
) -> None:
    """INFRA-217, Sol correction 43152bf8: any failure out of the typed
    remote-ref query -- transport, authentication, invocation, malformed
    output, or a local-repository error -- is NEVER authoritative branch
    absence. It must raise :class:`BranchHeadUnknown` rather than
    collapsing to the same "" that a genuinely absent branch returns, so
    ``review_intake`` cannot mistake a transient failure for proof the
    branch is gone.
    """

    repo_root, _ = _minimal_repo(tmp_path)
    settings = load_settings(repo_root)

    for error in (
        GitError("git ls-remote failed with exit code 128"),
        GitError("git ls-remote returned malformed output"),
        OSError("local git corrupt"),
    ):
        git = FakeBranchHeadGit(error=error)
        head = _branch_head(settings, git)
        with pytest.raises(BranchHeadUnknown):
            head("demo", "feature/eng-9")


def test_branch_head_returns_empty_string_on_authoritative_no_match(
    tmp_path: Path,
) -> None:
    """AUTHORITATIVE ABSENCE: the typed remote query itself succeeds with
    zero matching refs -- the remote was reachable and its ref namespace
    is authoritative. This is the normal post-merge state (GitHub deletes
    the branch) and is represented by returning "" exactly as before
    INFRA-217, but now sourced from one typed query instead of a fetch
    whose 128 exit is indistinguishable from a transport failure.
    """

    repo_root, _ = _minimal_repo(tmp_path)
    settings = load_settings(repo_root)
    git = FakeBranchHeadGit(heads={})

    head = _branch_head(settings, git)

    assert head("demo", "feature/eng-9") == ""
    assert git.calls == [
        ("remote_head", str(repo_root), "origin", "feature/eng-9"),
    ]


@dataclass
class FakeDiscoveryGitHub:
    """Records discovery calls and answers with a canned pull."""

    pull: object | None = None
    error: Exception | None = None
    calls: list[tuple[str, str, str]] = field(default_factory=list)

    def discover_pull_request(
        self,
        repository: str,
        *,
        branch: str,
        head_sha: str,
        prefer: Any = None,
    ) -> object | None:
        self.calls.append((repository, branch, head_sha))
        if self.error is not None:
            raise self.error
        return self.pull


def _discovered(**overrides: object) -> object:
    from hermes_orchestrator.github import DiscoveredPull

    arguments: dict[str, object] = {
        "number": 14,
        "state": "closed",
        "merged": True,
        "head_sha": "1" * 40,
        "merge_sha": "2" * 40,
        "repository": "owner/demo",
        "head_repository": "owner/demo",
        "base_ref": "main",
    }
    arguments.update(overrides)
    return DiscoveredPull(**arguments)  # type: ignore[arg-type]


def test_merged_candidate_proof_accepts_only_an_exact_merged_same_repo_pull(
    tmp_path: Path,
) -> None:
    """INFRA-217: the only thing that may excuse a deleted branch.

    A merged, same-repository pull at the exact reviewed head targeting
    the integration branch proves the candidate landed; every other
    shape answers False so admission keeps failing closed.
    """

    repo_root, _ = _minimal_repo(tmp_path)
    settings = load_settings(repo_root)
    github = FakeDiscoveryGitHub(pull=_discovered())

    proof = _merged_candidate_proof(settings, github)

    assert proof("demo", "feature/eng-9", "1" * 40) is True
    assert github.calls == [("owner/demo", "feature/eng-9", "1" * 40)]


@pytest.mark.parametrize(
    "override",
    [
        {"merged": False},
        {"repository": "someone-else/demo"},
        {"head_repository": "someone-else/demo"},
        {"base_ref": "release/next"},
    ],
)
def test_merged_candidate_proof_refuses_every_other_shape(
    tmp_path: Path, override: dict[str, object]
) -> None:
    repo_root, _ = _minimal_repo(tmp_path)
    settings = load_settings(repo_root)
    github = FakeDiscoveryGitHub(pull=_discovered(**override))

    proof = _merged_candidate_proof(settings, github)

    assert proof("demo", "feature/eng-9", "1" * 40) is False


def test_merged_candidate_proof_fails_closed_on_no_match_or_github_error(
    tmp_path: Path,
) -> None:
    repo_root, _ = _minimal_repo(tmp_path)
    settings = load_settings(repo_root)

    assert _merged_candidate_proof(settings, FakeDiscoveryGitHub(pull=None))(
        "demo", "feature/eng-9", "1" * 40
    ) is False
    assert _merged_candidate_proof(
        settings, FakeDiscoveryGitHub(error=RuntimeError("github down"))
    )("demo", "feature/eng-9", "1" * 40) is False
    # An unknown project never reaches GitHub at all.
    unknown = FakeDiscoveryGitHub(pull=_discovered())
    assert _merged_candidate_proof(settings, unknown)(
        "nope", "feature/eng-9", "1" * 40
    ) is False
    assert unknown.calls == []


# --- INFRA-200 follow-up B: describe_candidate wired from git --------------


@dataclass
class FakeDescribeGitRunner:
    """Argv-keyed git fake for the tree/diff lookups behind
    ``describe_candidate`` (INFRA-200); unknown invocations fail like a
    broken clone."""

    responses: dict[tuple[str, ...], str] = field(default_factory=dict)
    calls: list[tuple[str, ...]] = field(default_factory=list)

    def run(
        self,
        args: tuple[str, ...],
        cwd: Path,
        *,
        input: str | None = None,
        env: dict[str, str] | None = None,
    ) -> GitResult:
        self.calls.append(args)
        if args not in self.responses:
            return GitResult(128, "", "fatal: not found")
        return GitResult(0, self.responses[args], "")


def test_describe_candidate_is_wired_from_git(tmp_path: Path) -> None:
    """INFRA-200: ``build_merge_flow`` wires a real ``describe_candidate``
    into ``CandidateAdmission``, built from read-only git evidence --
    ``git rev-parse <sha>^{tree}`` for the tree identity and ``git diff
    --name-only <sha>^ <sha>`` for the changed paths -- via the same
    argv-safe ``GitRunner`` idiom ``_branch_head``/``_base_policy`` use,
    never a shell and never a new ``git.py`` helper."""

    repo_root, state_dir = _minimal_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    database = Database.open(settings.state_dir / "state.db")
    events = EventStore(database)
    queue = QueueService(database, events, settings.projects)

    sha = "1" * 40
    tree = "2" * 40
    git = FakeDescribeGitRunner(
        responses={
            ("git", "rev-parse", "--verify", f"{sha}^{{tree}}"): tree + "\n",
            (
                "git",
                "diff",
                "--name-only",
                f"{sha}^",
                sha,
            ): "docs/readme.md\nsrc/app.py\n",
        }
    )

    flow = build_merge_flow(
        settings,
        database=database,
        events=events,
        queue=queue,
        linear=_NullLinear(),
        keychain=_FakeKeychain(),
        base_env={},
        git_runner=git,
    )

    describe = flow.admission._describe_candidate
    assert describe is not None

    tree_sha, changed = describe(sha)

    assert tree_sha == tree
    assert changed == ("docs/readme.md", "src/app.py")
    assert ("git", "rev-parse", "--verify", f"{sha}^{{tree}}") in git.calls
    assert ("git", "diff", "--name-only", f"{sha}^", sha) in git.calls


def test_describe_candidate_never_raises_on_a_local_git_failure(
    tmp_path: Path,
) -> None:
    """INFRA-200: ``CandidateAdmission._drift_verdict`` calls
    ``describe_candidate`` unconditionally, for every admission, and
    never defends against it raising -- the hint must stay purely
    advisory and never break a real admission. A local git failure (an
    unresolvable SHA here) must therefore degrade to a sentinel result,
    never propagate."""

    repo_root, state_dir = _minimal_repo(tmp_path)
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
        git_runner=FakeDescribeGitRunner(),
    )

    describe = flow.admission._describe_candidate
    assert describe is not None

    tree_sha, changed = describe("1" * 40)

    assert changed == ("<drift-hint-lookup-failed>",)
    assert tree_sha != ""


# --- INFRA-215: LiveAttributionSource wired end to end through the built
# flow -------------------------------------------------------------------


def _package(package_id: str, role: str) -> object:
    return resolve_snapshot(
        RolePackageSource(
            package_id=package_id,
            role=role,
            instructions="do the work",
            required_skills=(),
            optional_skills=(),
            goal="ship it",
            policy={},
            binding={},
        )
    )


def _bind_implementer_seat(
    database: Database,
    events: EventStore,
    queue: QueueService,
    *,
    issue_id: str,
    cell_id: str = "cell-1",
    role: str = "development",
) -> None:
    """Durably bind the seat producing ``issue_id`` (a development- or
    harness-lane claim) so ``LiveAttributionSource.implementer_seat``
    resolves a complete implementer identity (INFRA-293 admission requires
    it)."""

    try:
        queue.get(issue_id)
    except KeyError:
        queue.admit(
            AdmissionRequest(
                issue_id=issue_id,
                project_key="demo",
                linear_priority=1,
                admitted_by="operator",
                instruction_id=f"instr-{issue_id.lower()}",
            )
        )
    claims = WorkClaims(database, events=events)
    bindings = WorkerBindings(database, events=events)
    claims.open(project_key="demo", issue_id=issue_id, cell_id=cell_id, role=role)
    seat_binding = bindings.bind(
        cell_id=cell_id, session_id=f"sess-{cell_id}", profile_alias="alias-1"
    )
    RolePackageStore(database).bind(
        cell_id,
        seat_binding.generation,
        _package(f"pr2-implementer-{cell_id}", "implementer"),
    )


def _activate(database: Database, *, git_sha: str, generation: int) -> None:
    """Seed one durable 'active' ``runtime_activations`` row, superseding
    whatever was active before -- the exact table
    ``LiveAttributionSource`` reads. Seeded directly rather than through
    ``RuntimeActivator.activate`` -- this composition test has no real
    checkout for that ceremony to validate."""

    stamp = "2026-09-07T00:00:00+00:00"
    with database.transaction() as connection:
        connection.execute(
            "UPDATE runtime_activations SET state = 'superseded', "
            "updated_at = ? WHERE state = 'active'",
            (stamp,),
        )
        connection.execute(
            "INSERT INTO runtime_activations("
            "activation_id, schema_version, generation, binary_path, "
            "checkout_root, git_sha, database_schema, state, reason, "
            "activated_at, updated_at) VALUES "
            "(?, ?, ?, ?, ?, ?, ?, 'active', NULL, ?, ?)",
            (
                f"activation-{generation}",
                1,
                generation,
                "/bin/hermes",
                "/repo",
                git_sha,
                database.schema_version(),
                stamp,
                stamp,
            ),
        )


def _seed_sol_owned_lease(
    leases: WorktreeLeases,
    *,
    project_key: str,
    issue_id: str,
    repo_path: Path,
    lane_path: Path,
    branch: str,
    candidate_sha: str,
) -> None:
    """Register one worktree lease and hand its writer to sol at
    ``candidate_sha`` -- exactly what ``CandidateEmitter._hand_over_to_sol``
    does at emission when a ``resolved_lane`` is supplied. This
    composition test emits with no ``resolved_lane`` (its provenance
    capture does not depend on one), so the lease
    ``ReviewService.record_verdict_in``'s sol -> fable rework return
    requires is seeded directly here instead."""

    lease = leases.register(
        WorktreeLeaseInput(
            project_key=project_key,
            issue_id=issue_id,
            repo_path=str(repo_path),
            path=str(lane_path),
            branch=branch,
            remote="origin",
        )
    )
    leases.transfer_writer(
        lease.lease_id,
        expected_writer_role="fable",
        expected_writer_ref=None,
        to_writer_role="sol",
        to_writer_ref="thr_stored:1",
        observed_head=candidate_sha,
        tree_clean=True,
        submitted_candidate_sha=candidate_sha,
    )


def _corrections_verdict(*, branch: str, sha: str) -> ReviewVerdict:
    packet = CorrectionPacket(
        severity="Important",
        repository="owner/demo",
        branch=branch,
        pr_number=0,
        reviewed_sha=sha,
        evidence="evidence",
        acceptance_criterion="ac",
        required_correction="fix it",
        required_tests=("pytest tests/test_app.py",),
    )
    return ReviewVerdict(
        verdict="corrections_required",
        repository="owner/demo",
        branch=branch,
        pr_number=0,
        reviewed_sha=sha,
        packets=(packet,),
    )


@pytest.mark.asyncio
async def test_built_flow_captures_provenance_and_attribution_survives_live_drift(
    tmp_path: Path,
) -> None:
    """INFRA-215 wiring: ``build_merge_flow`` wires ONE
    ``LiveAttributionSource`` into both the emitter's prospective
    provenance capture and ``reviews``'s review-time attribution, so a
    candidate whose implementer seat, merger channel, and activation are
    all durably resolvable at emission captures a 'captured'
    ``candidate_provenance`` row -- and that frozen row, not whatever
    happens to be live by review time, is what a later verdict is
    attributed from."""

    from tests.test_emission import HEAD, FakeDeliverer, _non_trivial_git
    from tests.test_review_intake import stored_channel

    repo_root, state_dir = _minimal_repo(tmp_path)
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
    # Swap ONLY the process/network seams for fakes, exactly like
    # ``test_built_flow_admits_zero_coverage_candidate_with_no_receipt`` --
    # the provenance/attribution wiring under test is exactly what
    # ``build_merge_flow`` constructed.
    flow.emitter._git = _non_trivial_git()
    deliverer = FakeDeliverer()
    flow.emitter._delivery = deliverer
    flow.emitter._intake_gate = None

    queue.admit(
        AdmissionRequest(
            issue_id="ENG-9",
            project_key="demo",
            linear_priority=1,
            admitted_by="operator",
            instruction_id="instr-eng-9",
        )
    )

    claims = WorkClaims(database, events=events)
    bindings = WorkerBindings(database, events=events)
    claims.open(
        project_key="demo", issue_id="ENG-9", cell_id="cell-1", role="development"
    )
    seat_binding = bindings.bind(
        cell_id="cell-1", session_id="sess-1", profile_alias="alias-1"
    )

    stored_channel(database, generation=1)

    store = RolePackageStore(database)
    implementer_snapshot = _package("pr2-implementer-v1", "implementer")
    merger_snapshot = _package("codex-merger-v1", "merger")
    store.bind("cell-1", seat_binding.generation, implementer_snapshot)
    store.bind("thr_stored", 1, merger_snapshot)

    _activate(database, git_sha="a" * 40, generation=1)

    result = await flow.emitter.emit(
        "demo", "ENG-9", verification=(("pytest", "ok"),)
    )
    assert result.delivery.delivered is True
    assert result.event.candidate_sha == HEAD

    expected_policy_hash = role_package_policy_hash(
        settings.policy.throughput.model_dump()
    )

    provenance = store.provenance(HEAD, "demo", "ENG-9")
    assert provenance is not None
    assert provenance.capture_state == "captured"
    assert provenance.implementer_seat_id == "cell-1"
    assert provenance.implementer_generation == seat_binding.generation
    assert provenance.implementer_package_hash == implementer_snapshot.content_hash
    assert provenance.merger_thread_id == "thr_stored"
    assert provenance.merger_generation == 1
    assert provenance.merger_package_hash == merger_snapshot.content_hash
    assert provenance.software_revision == "a" * 40
    assert provenance.policy_hash == expected_policy_hash
    assert provenance.experiment_id == ORDINARY_EXPERIMENT_ID
    assert provenance.variant_id == ORDINARY_VARIANT_ID

    # Mutate the live runtime out from under the already-frozen
    # candidate: a new throughput policy, a new activation, and a new
    # package generation bound to the same cell.
    settings.policy.throughput.max_slices = 3
    _activate(database, git_sha="b" * 40, generation=2)
    rotated_binding = bindings.swap(
        cell_id="cell-1",
        expected_session_id="sess-1",
        session_id="sess-2",
        profile_alias="alias-2",
        reason="rotation",
    )
    store.bind(
        "cell-1",
        rotated_binding.generation,
        _package("pr2-implementer-v2", "implementer"),
    )
    # Sanity: the live seat really has drifted -- proves the assertions
    # below exercise provenance-first attribution, not a value that
    # happens to still match.
    assert flow.emitter._implementer_seat("demo", "ENG-9") == (
        "cell-1",
        rotated_binding.generation,
    )
    assert rotated_binding.generation != seat_binding.generation

    manifest = read_manifest(result.manifest_path, root=flow.manifest_root)
    admitted = AdmittedCandidate(
        project_key="demo", manifest=manifest, thread_id="thr_stored", generation=1
    )
    verdict = _corrections_verdict(branch=manifest.branch, sha=HEAD)

    assert flow.reviews.lease_transfer is not None
    _seed_sol_owned_lease(
        flow.reviews.lease_transfer,
        project_key="demo",
        issue_id="ENG-9",
        repo_path=repo_root,
        lane_path=tmp_path / "lane-eng-9",
        branch=manifest.branch,
        candidate_sha=HEAD,
    )

    record = await flow.reviews.record_verdict(admitted, "ENG-9", verdict)
    assert record.state == "corrections_required"

    attribution = flow.reviews._role_packages.attribution(HEAD, "demo", "ENG-9")
    assert attribution is not None
    assert attribution.attribution_source == "provenance"
    assert attribution.implementer_package_hash == implementer_snapshot.content_hash
    assert attribution.merger_package_hash == merger_snapshot.content_hash
    assert attribution.software_revision == "a" * 40
    assert attribution.policy_hash == expected_policy_hash
    assert attribution.experiment_id == ORDINARY_EXPERIMENT_ID
    assert attribution.variant_id == ORDINARY_VARIANT_ID


@pytest.mark.asyncio
async def test_built_flow_partial_provenance_blocks_admission_and_review(
    tmp_path: Path,
) -> None:
    """INFRA-215 wiring under INFRA-293: when the implementer seat cannot
    be resolved at emission (no active development-lane work claim for
    the issue), the captured ``candidate_provenance`` row is 'partial'
    -- durable evidence, never fabricated -- and the production-wired
    flow fails closed on it at admission AND at review, with the typed
    ``provenance_partial`` reason and zero durable review writes."""

    from tests.test_emission import HEAD, FakeDeliverer, _non_trivial_git
    from tests.test_review_intake import stored_channel

    repo_root, state_dir = _minimal_repo(tmp_path)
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
    flow.emitter._git = _non_trivial_git()
    deliverer = FakeDeliverer()
    flow.emitter._delivery = deliverer
    flow.emitter._intake_gate = None

    queue.admit(
        AdmissionRequest(
            issue_id="ENG-10",
            project_key="demo",
            linear_priority=1,
            admitted_by="operator",
            instruction_id="instr-eng-10",
        )
    )

    # Deliberately no development-lane work claim/binding at all: the
    # implementer seat can never resolve for this issue.
    stored_channel(database, generation=1)
    store = RolePackageStore(database)
    store.bind("thr_stored", 1, _package("codex-merger-v1", "merger"))
    _activate(database, git_sha="a" * 40, generation=1)

    result = await flow.emitter.emit(
        "demo", "ENG-10", verification=(("pytest", "ok"),)
    )

    # INFRA-293: the partial capture is durable evidence, and admission
    # fails closed on it -- no wake is delivered and the typed blocker
    # names the missing implementer identity.
    assert result.delivery.delivered is False
    assert result.delivery.reason == PROVENANCE_PARTIAL
    assert result.intake == "blocked_provenance"
    assert result.blocker is not None
    assert result.blocker.missing_fields == REQUIRED_IMPLEMENTER_PROVENANCE
    assert deliverer.events == []

    provenance = store.provenance(HEAD, "demo", "ENG-10")
    assert provenance is not None
    assert provenance.capture_state == "partial"
    assert provenance.implementer_seat_id is None
    assert provenance.implementer_package_hash is None

    # And no review -- not even corrections -- can be recorded for it:
    # the production-wired review service re-proves the same gate inside
    # its own transaction and refuses with the typed reason, writing
    # nothing.
    manifest = read_manifest(result.manifest_path, root=flow.manifest_root)
    admitted = AdmittedCandidate(
        project_key="demo", manifest=manifest, thread_id="thr_stored", generation=1
    )
    verdict = _corrections_verdict(branch=manifest.branch, sha=HEAD)

    assert flow.reviews.lease_transfer is not None
    _seed_sol_owned_lease(
        flow.reviews.lease_transfer,
        project_key="demo",
        issue_id="ENG-10",
        repo_path=repo_root,
        lane_path=tmp_path / "lane-eng-10",
        branch=manifest.branch,
        candidate_sha=HEAD,
    )

    with pytest.raises(ProvenanceIncomplete) as raised:
        await flow.reviews.record_verdict(admitted, "ENG-10", verdict)

    assert raised.value.reason_code == PROVENANCE_PARTIAL
    assert database.execute("SELECT COUNT(*) FROM reviews").fetchone()[0] == 0
    assert flow.reviews._role_packages.attribution(HEAD, "demo", "ENG-10") is None


def _multi_project_repo(tmp_path: Path) -> tuple[Path, Path]:
    """Three registered projects, live-flow-eligible: two carrying their
    OWN configured experiment cohort, one left unconfigured -- proving a
    shared, once-built emitter/review service still resolves each
    project's OWN cohort rather than one project's leaking into
    another's (INFRA-215)."""

    config = tmp_path / "config"
    config.mkdir()
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts/codex-merger.md").write_text("# merger\n", encoding="utf-8")
    (config / "projects.yaml").write_text(
        "projects:\n"
        "  alpha:\n"
        "    linear_team: engineering\n"
        f"    repo_path: {tmp_path / 'alpha'}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/alpha\n"
        "    ci: none\n"
        "  beta:\n"
        "    linear_team: engineering\n"
        f"    repo_path: {tmp_path / 'beta'}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/beta\n"
        "    ci: none\n"
        "  gamma:\n"
        "    linear_team: engineering\n"
        f"    repo_path: {tmp_path / 'gamma'}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/gamma\n"
        "    ci: none\n",
        encoding="utf-8",
    )
    (config / "policies.yaml").write_text(
        "mode: observe\n"
        "experiments:\n"
        "  alpha:\n"
        "    experiment_id: pr2-throughput\n"
        "    variant_id: variant-a\n"
        "  beta:\n"
        "    experiment_id: pr2-throughput\n"
        "    variant_id: variant-b\n",
        encoding="utf-8",
    )
    return tmp_path, tmp_path / "state"


@pytest.mark.asyncio
async def test_build_merge_flow_binds_each_projects_own_experiment_cohort(
    tmp_path: Path,
) -> None:
    """INFRA-215 fix: ``CandidateEmitter``/``ReviewService`` are built
    ONCE and shared across every configured project, so their
    ``attribution_context``/``attribution`` callbacks must be invoked
    WITH the candidate's own ``project_key`` -- never the legacy
    zero-argument resolution, which would always fall back to the
    ordinary cohort regardless of which project actually emitted.
    ``alpha`` and ``beta`` each carry their own configured experiment
    cohort; ``gamma`` is registered but left unconfigured. Each
    project's ``candidate_provenance`` row must carry exactly its own
    project's cohort."""

    from tests.test_emission import FakeDeliverer, _non_trivial_git

    repo_root, state_dir = _multi_project_repo(tmp_path)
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
    flow.emitter._git = _non_trivial_git()
    flow.emitter._delivery = FakeDeliverer()
    flow.emitter._intake_gate = None

    store = RolePackageStore(database)

    # INFRA-215: distinct issue ids -- the manifest event id is derived
    # from ``issue_id``/``candidate_sha``/timestamp alone (no
    # ``project_key`` component), so three same-second emissions for
    # the same issue id would collide on one immutable manifest file.
    expected = (
        ("alpha", "ENG-1", "pr2-throughput", "variant-a"),
        ("beta", "ENG-2", "pr2-throughput", "variant-b"),
        ("gamma", "ENG-3", ORDINARY_EXPERIMENT_ID, ORDINARY_VARIANT_ID),
    )
    for project_key, issue_id, expected_experiment_id, expected_variant_id in expected:
        result = await flow.emitter.emit(
            project_key, issue_id, verification=(("pytest", "ok"),)
        )
        # INFRA-293: no implementer seat is bound for these issues, so
        # admission fails closed -- but the cohort is captured on the
        # (partial) provenance row BEFORE the gate, which is what this
        # per-project wiring test proves.
        assert result.delivery.delivered is False
        assert result.blocker is not None

        provenance = store.provenance(
            result.event.candidate_sha, project_key, issue_id
        )
        assert provenance is not None
        assert provenance.experiment_id == expected_experiment_id
        assert provenance.variant_id == expected_variant_id
        # Sanity for the configured projects: never the legacy
        # project-less fallback -- had ``merge_flow`` still invoked
        # ``attribution_context`` with zero arguments, EVERY project
        # (configured or not) would have recorded the ordinary cohort.
        if expected_experiment_id != ORDINARY_EXPERIMENT_ID:
            assert provenance.experiment_id != ORDINARY_EXPERIMENT_ID


def test_attribution_wiring_never_reintroduces_runtime_signature_inspection() -> None:
    """A static guard (INFRA-215 integration fix): an earlier version of
    the per-project attribution wiring in ``emission.py``/``reviews.py``
    used ``inspect.signature`` and a ``_accepts_project_key`` helper to
    GUESS whether a callback wanted ``project_key`` -- unsafe, since any
    callable with an unrelated positional/default parameter could be
    silently misrouted. That approach was replaced outright with an
    explicit, typed contract (``role_packages.AttributionContextResolver``,
    ``Callable[[str], AttributionContext | None]``) always invoked with
    ``project_key``. This asserts the removed helper/inspection never
    creeps back into any of the three files it touched."""

    import hermes_orchestrator.emission as emission_module
    import hermes_orchestrator.merge_flow as merge_flow_module
    import hermes_orchestrator.reviews as reviews_module

    for module in (emission_module, reviews_module, merge_flow_module):
        source = Path(module.__file__).read_text(encoding="utf-8")
        assert "inspect.signature" not in source, module.__name__
        assert "_accepts_project_key" not in source, module.__name__


def test_build_merge_flow_wires_the_wake_admission_journal(tmp_path: Path) -> None:
    """INFRA-301: the production delivery adapter's admission journal sink
    is wired to the durable event store -- every reported transition lands
    as one ``wake_admission.*`` event correlated to the exact wake, with the
    same aggregate keying the merger's own wake events use."""

    import json

    repo_root, state_dir = _minimal_repo(tmp_path)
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

    journal = flow.delivery._journal
    assert journal is not None
    journal(
        "demo",
        "wake_admission.requested",
        "fable_ready-eng-9-abc",
        {"dispatch_key": "k1", "thread_id": "thr", "generation": 1},
    )

    rows = database.execute(
        "SELECT event_type, aggregate_type, aggregate_id, correlation_id, actor, "
        "payload_json FROM events WHERE event_type LIKE 'wake_admission.%'"
    ).fetchall()
    # Reviewer correction f4ed8004 (INFRA-521); flipped by INFRA-528
    # (INFRA-400 state B): the real writer at merge_flow.py's
    # ``wake_admission_journal`` mints through
    # ``minted_actor("review_queue")``, not a raw ``"codex_queue"``
    # literal -- now the role-named spelling.
    from hermes_orchestrator.events import minted_actor

    assert minted_actor("review_queue") == "review_queue"
    assert [tuple(row)[:5] for row in rows] == [
        (
            "wake_admission.requested",
            "wake_delivery",
            "wake:demo:fable_ready-eng-9-abc",
            "fable_ready-eng-9-abc",
            minted_actor("review_queue"),
        )
    ]
    assert json.loads(rows[0]["payload_json"]) == {
        "dispatch_key": "k1",
        "generation": 1,
        "project_key": "demo",
        "thread_id": "thr",
    }


def test_build_merge_flow_wires_administrative_reproof_into_the_merger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-340 (Sol correction 84e37f30, packet 1): the PRODUCTION merge
    flow -- not only hand-built test instances -- must inject the live
    GitHub administrative re-proof into the composed ``CodexMerger``.

    First proves the exact composition call itself: a spy on
    ``CodexMerger.__init__`` captures the kwargs ``build_merge_flow``
    actually passes, so this test fails the moment that call ever stops
    passing ``administrative_reproof`` (rather than merely checking the
    resulting attribute, which a differently-wired caller could also
    satisfy by accident).

    Then drives the injected port end to end through the SAME composed
    ``flow.merger``: a completed wake plus a typed administrative
    ``corrections_required`` review already exist for one candidate
    (the live INFRA-347 shape); a fresh same-sha event registers, is
    re-proven live against a fake GitHub returning the exact open pull
    request, and reaches ``pending`` (with a claim token) and then
    ``claimed`` -- never merely re-confirming a hand-built
    ``CodexMerger`` the way ``test_same_sha_retry.py`` already does.
    """

    from hermes_orchestrator.codex_merger import CodexMerger
    from hermes_orchestrator.manifests import (
        MANIFEST_VERSION,
        CandidateManifest,
        read_manifest_snapshot,
        wake_event_for,
        write_manifest,
    )
    from tests.pull_request_ownership_fixtures import seed_harness_pull
    from tests.test_merge import FakeGitHub, open_pull, open_summary
    from tests.test_review_intake import stored_channel

    repo_root, state_dir = _minimal_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    database = Database.open(settings.state_dir / "state.db")
    events = EventStore(database)
    queue = QueueService(database, events, settings.projects)

    captured_kwargs: dict[str, Any] = {}
    real_init = CodexMerger.__init__

    def _spy_init(self: CodexMerger, **kwargs: Any) -> None:
        captured_kwargs.update(kwargs)
        real_init(self, **kwargs)

    monkeypatch.setattr(CodexMerger, "__init__", _spy_init)

    fake_github = FakeGitHub()
    monkeypatch.setattr(
        "hermes_orchestrator.merge_flow.GitHubClient",
        lambda *, transport, journal, merge_transport=None: fake_github,
    )

    flow = build_merge_flow(
        settings,
        database=database,
        events=events,
        queue=queue,
        linear=_NullLinear(),
        keychain=_FakeKeychain(),
        base_env={},
    )

    assert "administrative_reproof" in captured_kwargs
    assert captured_kwargs["administrative_reproof"] is not None
    assert (
        flow.merger._administrative_reproof
        is captured_kwargs["administrative_reproof"]
    )

    stored_channel(database)

    project_key = "demo"
    issue_id = "ENG-9"
    candidate = ("42722c586891" * 4)[:40]
    branch = "feature/eng-9"
    repository = "owner/demo"
    original_event_id = "fable_ready-eng-9-original-20260915"
    stamp = "2026-09-15T00:00:00+00:00"

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO wake_deliveries("
            "project_key, event_id, status, issue_id, candidate_sha, "
            "base_sha, branch, manifest_path, manifest_digest, "
            "manifest_device, manifest_inode, manifest_size, "
            "manifest_mtime_ns, manifest_mode, state, attempts, "
            "created_at, updated_at"
            ") VALUES (?, ?, 'FABLE_READY', ?, ?, ?, ?, "
            "'/none/manifest.json', 'digest-original', 1, 1, 1, 1, 0, "
            "'completed', 1, ?, ?)",
            (
                project_key,
                original_event_id,
                issue_id,
                candidate,
                "0" * 40,
                branch,
                stamp,
                stamp,
            ),
        )
        connection.execute(
            "INSERT INTO reviews("
            "review_id, project_key, issue_id, event_id, repository, "
            "branch, pr_number, reviewed_sha, state, reason, created_at, "
            "updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'corrections_required', "
            "'administrative_condition:missing_pull_request', ?, ?)",
            (
                f"review:{project_key}:{original_event_id}",
                project_key,
                issue_id,
                original_event_id,
                repository,
                branch,
                265,
                candidate,
                stamp,
                stamp,
            ),
        )

    # INFRA-532: #265 is the Harness's own pull request; its durable
    # publication row is what makes the re-proof see it at all.
    seed_harness_pull(
        database,
        project_key=project_key,
        repository=repository,
        pr_number=265,
        head_ref=branch,
        head_sha=candidate,
    )

    # The live re-proof: an exact open pull request at the fresh
    # candidate's head, base = the project's integration branch --
    # the SAME fake GitHub the DeferredCollaborator built inside
    # build_merge_flow resolves to (GitHubClient monkeypatched above).
    fake_github.open_pulls = (
        open_summary(
            repository=repository,
            number=265,
            head_sha=candidate,
            head_ref=branch,
            base_ref="main",
            head_repository=repository,
            base_repository=repository,
        ),
    )
    fake_github.full_pulls = {
        265: open_pull(
            repository=repository,
            number=265,
            head_sha=candidate,
            head_ref=branch,
            base_ref="main",
            head_repository=repository,
            base_repository=repository,
            mergeable=True,
        ),
    }

    fresh_manifest = CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id="fable_ready-eng-9-retry-20260915",
        status="FABLE_READY",
        candidate_sha=candidate,
        base_sha="0" * 40,
        branch=branch,
        linear_issues=(issue_id,),
        changed_files=("src/app.py",),
        verification=(("pytest", "passed"),),
        blockers=(),
        created_at=stamp,
    )
    manifest_path = write_manifest(
        flow.manifest_root, fresh_manifest, head_sha=candidate
    )
    fresh_snapshot = read_manifest_snapshot(manifest_path, root=flow.manifest_root)
    fresh_event = wake_event_for(fresh_manifest, manifest_path)

    registration = flow.merger.register_wake(
        project_key, fresh_event, manifest=fresh_snapshot
    )

    assert registration.state == "pending"
    assert registration.claim_token is not None

    assert flow.merger.record_wake_delivery_success(
        project_key,
        thread_id=registration.thread_id,
        generation=registration.generation,
        event_id=fresh_event.event_id,
        claim_token=registration.claim_token,
        candidate_sha=candidate,
    )

    claimed_row = database.execute(
        "SELECT state FROM wake_deliveries WHERE project_key = ? "
        "AND event_id = ?",
        (project_key, fresh_event.event_id),
    ).fetchone()
    assert claimed_row["state"] == "delivered"


def test_build_merge_flow_wires_stacking_collaborators_into_the_github_gate(
    tmp_path: Path,
) -> None:
    """INFRA-288: the live intake composition hands the GitHub gate the
    durable database (aggregate_pull_requests) and read-only git ancestry
    proof, so a designated aggregate PR admits stack members in
    production, not only through the ``aggregate-pr`` CLI and tests."""

    from hermes_orchestrator.merge import GitHubIntakeGate
    from hermes_orchestrator.review_intake import CompositeIntakeGate

    repo_root, state_dir = _minimal_repo(tmp_path)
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

    composite = next(
        value
        for value in vars(flow.admission).values()
        if isinstance(value, CompositeIntakeGate)
    )
    github_gate = next(
        gate for gate in composite._gates if isinstance(gate, GitHubIntakeGate)
    )
    assert github_gate._database is database
    assert github_gate._git is not None
    assert hasattr(github_gate._git, "is_ancestor")


class _RecordingGitHubTransport:
    """GitHub's HTTP boundary, scripted -- the ONLY seam faked here."""

    def __init__(self) -> None:
        self.deployments: list[dict[str, Any]] = []
        self.statuses: dict[int, list[dict[str, Any]]] = {}
        self.combined: dict[str, Any] | None = None
        self.status_code = 200
        self.requests: list[tuple[str, str, dict[str, str]]] = []

    def request(
        self,
        method: str,
        path: str,
        *,
        query: Any = None,
        body: Any = None,
    ) -> Any:
        from hermes_orchestrator.github import GitHubResponse

        self.requests.append((method, path, dict(query or {})))
        if self.status_code != 200:
            return GitHubResponse(self.status_code, {"message": "unavailable"})
        if path.endswith("/deployments"):
            return GitHubResponse(200, self.deployments)
        if path.endswith("/statuses"):
            identifier = int(path.rsplit("/", 2)[-2])
            return GitHubResponse(200, self.statuses.get(identifier, []))
        if path.endswith("/status"):
            return GitHubResponse(200, self.combined)
        raise AssertionError(f"unexpected GitHub request {method} {path}")


def _preview_repo(tmp_path: Path, block: str) -> tuple[Path, Path]:
    """A live-flow-eligible tree whose project configures CI AND preview."""

    config = tmp_path / "config"
    config.mkdir(exist_ok=True)
    (tmp_path / "prompts").mkdir(exist_ok=True)
    (tmp_path / "prompts/codex-merger.md").write_text("# merger\n", encoding="utf-8")
    (config / "projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: engineering\n"
        f"    repo_path: {tmp_path}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n"
        "    ci: circleci\n"
        f"{block}",
        encoding="utf-8",
    )
    (config / "policies.yaml").write_text("mode: observe\n", encoding="utf-8")
    return tmp_path, tmp_path / "state"


def _preview_flow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    transport: _RecordingGitHubTransport,
    block: str,
) -> Any:
    from hermes_orchestrator import merge_flow

    repo_root, state_dir = _preview_repo(tmp_path, block)
    settings = load_settings(repo_root, state_dir)
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    database = Database.open(settings.state_dir / "state.db")
    events = EventStore(database)
    queue = QueueService(database, events, settings.projects)
    monkeypatch.setattr(
        merge_flow, "HttpxGitHubTransport", lambda token, **kwargs: transport
    )
    return merge_flow.build_merge_flow(
        settings,
        database=database,
        events=events,
        queue=queue,
        linear=_NullLinear(),
        keychain=_FakeKeychain(),
        base_env={},
    )


def test_build_merge_flow_composes_a_real_preview_evidence_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-361 (Sol correction e2327a29 packet 1).

    The founding merge gate's preview obligation had no production
    provider at all: ``ReviewService`` initialized ``merge_evidence`` to
    ``CiStatusEvidence`` alone, ``build_merge_flow`` never replaced it,
    and every project that declared the obligation was permanently
    ``unavailable``. Both halves are now composed HERE, from resolved
    Settings, and handed to the CONSTRUCTOR -- no caller mutates the
    service afterwards.
    """

    from hermes_orchestrator.merge import (
        CiStatusEvidence,
        PreviewDeploymentEvidence,
        RoutedMergeEvidence,
    )

    transport = _RecordingGitHubTransport()
    flow = _preview_flow(
        tmp_path,
        monkeypatch,
        transport,
        "    preview:\n"
        "      provider: github_deployment\n"
        "      environment: preview\n",
    )
    evidence = flow.reviews.merge_evidence
    assert isinstance(evidence, RoutedMergeEvidence)
    assert isinstance(evidence._ports["ci"], CiStatusEvidence)
    assert isinstance(evidence._ports["preview"], PreviewDeploymentEvidence)
    # And the obligation the gate proves is derived from that SAME
    # configuration, so the declaration and the provider cannot diverge.
    assert flow.reviews._merge_gate.configured("demo") == ("ci", "preview")


def test_build_merge_flow_routes_no_preview_port_without_a_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A project that declares no preview provider owes no preview
    obligation, reads no GitHub credential for one, and keeps the
    pre-gate behavior byte-for-byte."""

    from hermes_orchestrator.merge import RoutedMergeEvidence

    transport = _RecordingGitHubTransport()
    flow = _preview_flow(tmp_path, monkeypatch, transport, "")
    evidence = flow.reviews.merge_evidence
    assert isinstance(evidence, RoutedMergeEvidence)
    assert "preview" not in evidence._ports
    assert flow.reviews._merge_gate.configured("demo") == ("ci",)
    assert evidence.observe(
        "demo",
        obligation="preview",
        repository="owner/demo",
        pr_number=7,
        branch="feature/x",
        head_sha="a" * 40,
    ) is None
    assert transport.requests == []


@pytest.mark.parametrize(
    ("case", "state", "expected", "revision"),
    [
        ("success", "success", "success", "deployment:41:status:77"),
        ("pending", "in_progress", "pending", "deployment:41:status:77"),
        ("failure", "error", "failure", "deployment:41:status:77"),
        ("inactive", "inactive", "pending", "deployment:41:status:77"),
    ],
)
def test_the_composed_deployment_provider_classifies_the_exact_head(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    state: str,
    expected: str,
    revision: str,
) -> None:
    """The PRODUCTION-composed port answers about the exact head, reports
    the provider's own head identity and evidence revision, and never
    infers success from an absence."""

    head = "b" * 40
    transport = _RecordingGitHubTransport()
    transport.deployments = [{"id": 41, "sha": head, "environment": "preview"}]
    transport.statuses = {41: [{"id": 77, "state": state, "environment": "preview"}]}
    flow = _preview_flow(
        tmp_path,
        monkeypatch,
        transport,
        "    preview:\n"
        "      provider: github_deployment\n"
        "      environment: preview\n",
    )
    evidence = flow.reviews.merge_evidence.observe(
        "demo",
        obligation="preview",
        repository="owner/demo",
        pr_number=7,
        branch="feature/x",
        head_sha=head,
    )
    assert evidence is not None
    assert evidence.obligation == "preview"
    assert evidence.head_sha == head
    assert evidence.state == expected
    assert evidence.revision == revision
    assert f"[revision={revision}]" in evidence.ledger_detail
    # The exact head and environment were the filter, and the read is
    # bounded: two fixed requests, no polling, no pagination.
    assert [entry[0] for entry in transport.requests] == ["GET", "GET"]
    assert transport.requests[0][2]["sha"] == head
    assert transport.requests[0][2]["environment"] == "preview"


def test_the_composed_deployment_provider_reports_a_foreign_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A GitHub that answers with the branch's newest preview rather than
    the exact head is reported AS SUCH -- its own head identity, never the
    one that was asked for -- so the gate refuses ``wrong_head``."""

    head = "b" * 40
    other = "c" * 40
    transport = _RecordingGitHubTransport()
    transport.deployments = [{"id": 41, "sha": other, "environment": "preview"}]
    transport.statuses = {
        41: [{"id": 77, "state": "success", "environment": "preview"}]
    }
    flow = _preview_flow(
        tmp_path,
        monkeypatch,
        transport,
        "    preview:\n"
        "      provider: github_deployment\n"
        "      environment: preview\n",
    )
    evidence = flow.reviews.merge_evidence.observe(
        "demo",
        obligation="preview",
        repository="owner/demo",
        pr_number=7,
        branch="feature/x",
        head_sha=head,
    )
    assert evidence is not None
    assert evidence.head_sha == other
    assert evidence.state != "success"


def test_the_composed_provider_is_unavailable_not_successful_when_github_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transport failure is a raised ``GitHubError`` -- which the gate
    classifies as ``unavailable``. Absence is never success."""

    from hermes_orchestrator.github import GitHubError

    transport = _RecordingGitHubTransport()
    transport.status_code = 503
    flow = _preview_flow(
        tmp_path,
        monkeypatch,
        transport,
        "    preview:\n"
        "      provider: github_deployment\n"
        "      environment: preview\n",
    )
    with pytest.raises(GitHubError):
        flow.reviews.merge_evidence.observe(
            "demo",
            obligation="preview",
            repository="owner/demo",
            pr_number=7,
            branch="feature/x",
            head_sha="b" * 40,
        )


def test_the_composed_commit_status_provider_binds_its_own_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ``github_status`` provider reads ONE combined status, matches
    the configured context exactly, and carries the status id and
    ``updated_at`` as its evidence revision. A context nobody published
    is pending, never success."""

    head = "b" * 40
    transport = _RecordingGitHubTransport()
    transport.combined = {
        "sha": head,
        "statuses": [
            {
                "id": 5,
                "context": "ci/unrelated",
                "state": "failure",
                "updated_at": "2026-09-01T10:00:00Z",
            },
            {
                "id": 6,
                "context": "preview/vercel",
                "state": "success",
                "updated_at": "2026-09-01T11:00:00Z",
            },
        ],
    }
    flow = _preview_flow(
        tmp_path,
        monkeypatch,
        transport,
        "    preview:\n"
        "      provider: github_status\n"
        "      context: preview/vercel\n",
    )
    evidence = flow.reviews.merge_evidence.observe(
        "demo",
        obligation="preview",
        repository="owner/demo",
        pr_number=7,
        branch="feature/x",
        head_sha=head,
    )
    assert evidence is not None
    assert evidence.head_sha == head
    assert evidence.state == "success"
    assert evidence.revision == "status:6:2026-09-01T11:00:00Z"
    assert len(transport.requests) == 1

    transport.combined = {"sha": head, "statuses": []}
    unpublished = flow.reviews.merge_evidence.observe(
        "demo",
        obligation="preview",
        repository="owner/demo",
        pr_number=7,
        branch="feature/x",
        head_sha=head,
    )
    assert unpublished is not None
    assert unpublished.state == "pending"
    assert unpublished.revision == ""


# --- INFRA-364: MergeFlow.record_ci_repair_merged --------------------------
#
# Verifies the composition that moves the ``ci-repair-merged`` operator
# command's body out of the CLI handler into ``MergeFlow`` itself, so the
# CLI becomes a one-line delegation, and adds the custody-aware branch
# (INFRA-364): an origin that stayed ``unresolved`` and never reached
# ``failed`` has no ``ci_repair_wakes`` row at all, and is instead repaired
# through the durable, Merger-owned ``ci_repair_custody`` row.


def _sha40(label: str) -> str:
    """A deterministic, genuinely 40-character-hex sha for ``label`` --
    unlike a hand-truncated prefix, this always satisfies the strict
    ``[0-9a-f]{40}`` shape ``record_ci_repair_merged`` itself enforces."""

    return hashlib.sha1(label.encode()).hexdigest()


# INFRA-375 correction 40365d03: a REAL git checkout for the escalated
# recovery's own real ``observe_head``/``observe_clean`` proof -- copies
# ``tests/test_worktrees.py``'s own ``_run_git``/``_real_commit`` pattern
# (read-only reference; not imported across test modules).
def _run_git(args: tuple[str, ...], cwd: Path) -> str:
    result = subprocess.run(
        ("git", *args), cwd=cwd, capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


def _real_commit(path: Path, *, message: str) -> str:
    """Create (or continue) a real git repository at ``path`` and commit
    one change, returning the new commit's actual, content-derived SHA --
    never a fixed literal, since git will not let a caller choose one."""

    path.mkdir(parents=True, exist_ok=True)
    if not (path / ".git").is_dir():
        _run_git(("init", "-q"), path)
        _run_git(("config", "user.email", "sol@example.com"), path)
        _run_git(("config", "user.name", "Sol"), path)
    (path / "NOTES.md").write_text(message, encoding="utf-8")
    _run_git(("add", "-A"), path)
    _run_git(("commit", "-q", "-m", message), path)
    return _run_git(("rev-parse", "HEAD"), path)


REPAIR_PROJECT = "demo"
REPAIR_REPOSITORY = "owner/demo"
REPAIR_INTEGRATION_BRANCH = "main"
_REPAIR_STAMP = "2026-09-17T00:00:00+00:00"

#: The live Merger identity (``reviewer_channels``, 0003/0009) every
#: ``CiRepairCustody.begin`` call now proves against -- copied from
#: ``tests/test_ci_repair_custody.py``'s own constants.
REPAIR_MERGER_THREAD_ID = "thread-repair-merger"
REPAIR_MERGER_GENERATION = 1


@dataclass
class _RepairFakeGithub:
    """Recording stand-in exposing only the read both ``CiRepairCustody``
    and ``ReviewService.prove_reviewer_repair_merge`` depend on -- the
    SAME instance is wired to both collaborators below, exactly as
    ``build_merge_flow`` wires the SAME production GitHub client to
    each."""

    full_pulls: dict[int, PullRequest] = field(default_factory=dict)

    def get_pull_request(self, repository: str, number: int) -> PullRequest:
        pull = self.full_pulls.get(number)
        if pull is None:
            raise GitHubError(f"GitHub pull request read returned status 404 "
                               f"for #{number}")
        return pull


def _open_corrective_pull(*, number: int, branch: str, head_sha: str) -> PullRequest:
    return PullRequest(
        repository=REPAIR_REPOSITORY,
        number=number,
        state="open",
        draft=False,
        merged=False,
        mergeable=True,
        merge_commit_sha=None,
        head_sha=head_sha,
        head_ref=branch,
        head_repository=REPAIR_REPOSITORY,
        base_ref=REPAIR_INTEGRATION_BRANCH,
        base_repository=REPAIR_REPOSITORY,
    )


def _merged_corrective_pull(
    *, number: int, branch: str, head_sha: str, merge_sha: str
) -> PullRequest:
    return PullRequest(
        repository=REPAIR_REPOSITORY,
        number=number,
        state="closed",
        draft=False,
        merged=True,
        mergeable=None,
        merge_commit_sha=merge_sha,
        head_sha=head_sha,
        head_ref=branch,
        head_repository=REPAIR_REPOSITORY,
        base_ref=REPAIR_INTEGRATION_BRANCH,
        base_repository=REPAIR_REPOSITORY,
    )


@dataclass
class _RepairFakeMergeProver:
    """Stands in for ``IntegrationMerge.prove_landed`` -- returns one
    canned ``ProvenMerge`` for the exact corrective identity a test
    seeds, recording every call so a test can assert what the review
    service actually asked it to prove."""

    proven: ProvenMerge
    calls: list[dict[str, Any]] = field(default_factory=list)

    def prove_landed(
        self,
        project_key: str,
        *,
        candidate_sha: str,
        candidate_branch: str,
        pr_number: int,
        merge_sha: str,
        merge_method: str = "squash",
        base_sha: str | None = None,
        exact_pr_binding: bool = False,
    ) -> ProvenMerge:
        self.calls.append(
            {
                "project_key": project_key,
                "candidate_sha": candidate_sha,
                "candidate_branch": candidate_branch,
                "pr_number": pr_number,
                "merge_sha": merge_sha,
                "exact_pr_binding": exact_pr_binding,
            }
        )
        return self.proven


def _seed_settling_aggregate(
    database: Database,
    *,
    pr_number: int,
    branch: str,
    designation_revision: int,
    landed_merge_sha: str,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO aggregate_pull_requests(project_key, repository, "
            "pr_number, branch, base_branch, head_sha, revision, "
            "designation_revision, designated_at, designated_by, state, "
            "updated_at, landed_merge_sha, landed_combined_head_sha, "
            "landed_relation) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, "
            "'settling', ?, ?, ?, ?)",
            (
                REPAIR_PROJECT,
                REPAIR_REPOSITORY,
                pr_number,
                branch,
                REPAIR_INTEGRATION_BRANCH,
                landed_merge_sha,
                designation_revision,
                _REPAIR_STAMP,
                "operator",
                _REPAIR_STAMP,
                landed_merge_sha,
                landed_merge_sha,
                "reviewed_tree_equivalent",
            ),
        )


def _seed_ci_ledger_row(
    database: Database,
    *,
    merge_sha: str,
    pr_number: int,
    candidate_sha: str,
    candidate_branch: str,
    state: str,
    correction_json: str | None = None,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO ci_merge_ledger(project_key, merge_sha, "
            "repository, pr_number, integration_branch, candidate_sha, "
            "candidate_branch, state, reason, packet_json, "
            "correction_json, recorded_at, updated_at) VALUES (?, ?, ?, "
            "?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?)",
            (
                REPAIR_PROJECT,
                merge_sha,
                REPAIR_REPOSITORY,
                pr_number,
                REPAIR_INTEGRATION_BRANCH,
                candidate_sha,
                candidate_branch,
                state,
                correction_json,
                _REPAIR_STAMP,
                _REPAIR_STAMP,
            ),
        )


def _seed_successor_lineage(
    database: Database,
    *,
    aggregate_pr_number: int,
    aggregate_branch: str,
    origin_sha: str,
    successor_sha: str,
) -> None:
    """The exact PR2 shape: an aggregate's founding merge is ``corrected``
    with a ``successful_successor`` binding to a terminal that is still
    ``unresolved``."""

    binding = json.dumps(
        {"kind": "successful_successor", "merge_sha": successor_sha},
        sort_keys=True,
        separators=(",", ":"),
    )
    _seed_ci_ledger_row(
        database,
        merge_sha=origin_sha,
        pr_number=aggregate_pr_number,
        candidate_sha=_sha40(f"{origin_sha}-candidate"),
        candidate_branch=aggregate_branch,
        state="corrected",
        correction_json=binding,
    )
    _seed_ci_ledger_row(
        database,
        merge_sha=successor_sha,
        pr_number=9999,
        candidate_sha=_sha40(f"{successor_sha}-candidate"),
        candidate_branch="feature/successor-attempt",
        state="unresolved",
    )


def _repair_dump(database: Database) -> dict[str, Any]:
    def rows(table: str) -> list[tuple[Any, ...]]:
        return [
            tuple(row)
            for row in database.execute(
                f"SELECT * FROM {table} ORDER BY rowid"
            ).fetchall()
        ]

    return {
        "ci_merge_ledger": rows("ci_merge_ledger"),
        "ci_repair_wakes": rows("ci_repair_wakes"),
        "ci_repair_custody": rows("ci_repair_custody"),
        "events": rows("events"),
    }


def _escalated_repair_dump(database: Database) -> dict[str, Any]:
    """INFRA-375 correction, finding B: the WHOLE durable shape a
    ``record_ci_repair_merged`` escalated-origin custody call can touch
    -- every table its own transaction writes to, plus the reviews and
    issue rows :meth:`ReviewService.restore_escalated_ci_repair_founder_in`
    restores, and the total event count (never just the ``ci_repair_*``
    aggregate types)."""

    def rows(table: str) -> list[tuple[Any, ...]]:
        return [
            tuple(row)
            for row in database.execute(
                f"SELECT * FROM {table} ORDER BY rowid"
            ).fetchall()
        ]

    return {
        "ci_merge_ledger": rows("ci_merge_ledger"),
        "ci_repair_wakes": rows("ci_repair_wakes"),
        "ci_repair_custody": rows("ci_repair_custody"),
        "reviews": rows("reviews"),
        "admitted_issues": rows("admitted_issues"),
        "external_effects": rows("external_effects"),
        "event_count": int(
            database.scalar("SELECT COUNT(*) FROM events")
        ),
    }


def _begin_escalated_custody(
    tmp_path: Path,
    *,
    aggregate_pr_number: int = 200,
    corrective_pr_number: int = 201,
    finalize: bool = True,
    two_runtime: bool = False,
) -> tuple[
    Any, Database, str, str, str, str, str, _RepairFakeGithub, str, Path, str
]:
    """A real ``build_merge_flow`` composition whose settling aggregate's
    OWN founding merge is a FAILED, ESCALATED CI item -- a zero-hop
    lineage (the aggregate's founding merge IS the failed item), the
    live PR #3605 shape -- with a live ``ci_repair_custody`` row bound to
    it, naming the failed origin directly, through the REAL
    ``CiRepairCustody.begin``. The founding review is ``qa_rejected``
    with a matching ``review.ci_escalated`` event, and the issue is
    durably ``in_development``, exactly the state
    :meth:`ReviewService.escalate_ci_failure_in` leaves behind.

    The Fable-owned worktree lease escalation left behind is registered
    at a REAL git repository (``lease_path``) whose real, content-derived
    HEAD is ``origin_candidate_sha`` -- never a synthetic ``_sha40``
    label -- so :meth:`ReviewService.restore_escalated_ci_repair_founder_in`'s
    real ``observe_head``/``observe_clean`` checkout proof (INFRA-375
    correction 40365d03) has a genuine checkout to observe.

    Returns ``(flow, database, aggregate_branch, corrective_branch,
    origin_sha, corrective_head, corrective_merge_sha, github,
    founding_review_id, lease_path, correction_id)`` -- the corrective
    pull request is left OPEN.
    """

    flow = _flow_over(tmp_path, _FakeKeychain(), two_runtime=two_runtime)
    database = flow.database
    assert database is not None

    aggregate_branch = f"feature/escalated-aggregate-{aggregate_pr_number}"
    corrective_branch = f"feature/escalated-corrective-{corrective_pr_number}"
    origin_sha = _sha40(f"escalated-origin-{aggregate_pr_number}")
    issue_id = f"ENG-{aggregate_pr_number}"
    # INFRA-375 correction 40365d03: the Fable-owned lease this recovery
    # transfers back to Sol is now proven against a REAL git checkout
    # (``ReviewService.observe_head``/``observe_clean``, real
    # ``git rev-parse HEAD``/``git status --porcelain``) rather than the
    # fabricated ``observed_head=record.reviewed_sha, tree_clean=True``
    # the pre-correction code asserted. So the founder's own candidate
    # sha is the checkout's ACTUAL, real-git HEAD -- never a synthetic
    # ``_sha40`` label a real repository could never produce -- and the
    # lease is registered at that real repository's path.
    lease_path = tmp_path / f"{REPAIR_PROJECT}-{issue_id.lower()}"
    origin_candidate_sha = _real_commit(lease_path, message="founding candidate")
    corrective_head = _sha40(f"escalated-corrective-head-{corrective_pr_number}")
    corrective_merge_sha = _sha40(f"escalated-corrective-merge-{corrective_pr_number}")
    founding_review_id = (
        f"review:{REPAIR_PROJECT}:evt-escalated-founder-{aggregate_pr_number}"
    )

    _seed_ci_ledger_row(
        database,
        merge_sha=origin_sha,
        pr_number=aggregate_pr_number,
        candidate_sha=origin_candidate_sha,
        candidate_branch=aggregate_branch,
        state="failed",
    )
    events = EventStore(database)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO ci_repair_wakes(project_key, merge_sha, "
            "repository, pr_number, candidate_branch, candidate_sha, "
            "packet_json, state, reason, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, '{}', 'escalated', ?, ?, ?)",
            (
                REPAIR_PROJECT,
                origin_sha,
                REPAIR_REPOSITORY,
                aggregate_pr_number,
                aggregate_branch,
                origin_candidate_sha,
                "automatic repair delivery exhausted",
                _REPAIR_STAMP,
                _REPAIR_STAMP,
            ),
        )
        connection.execute(
            "INSERT INTO admitted_issues(issue_id, project_key, priority, "
            "state, admitted_at, updated_at) VALUES (?, ?, 1, "
            "'in_development', ?, ?)",
            (issue_id, REPAIR_PROJECT, _REPAIR_STAMP, _REPAIR_STAMP),
        )
        connection.execute(
            "INSERT INTO reviews(review_id, project_key, issue_id, "
            "event_id, repository, branch, pr_number, reviewed_sha, "
            "state, merge_sha, reason, projection_json, created_at, "
            "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'qa_rejected', "
            "?, ?, NULL, ?, ?)",
            (
                founding_review_id,
                REPAIR_PROJECT,
                issue_id,
                f"evt-escalated-founder-{aggregate_pr_number}",
                REPAIR_REPOSITORY,
                aggregate_branch,
                aggregate_pr_number,
                origin_candidate_sha,
                origin_sha,
                "ci_escalated: automatic repair delivery exhausted",
                _REPAIR_STAMP,
                _REPAIR_STAMP,
            ),
        )
        events.append(
            connection,
            EventInput(
                event_type="review.ci_escalated",
                aggregate_type="review",
                aggregate_id=founding_review_id,
                payload={
                    "issue_id": issue_id,
                    "merge_sha": origin_sha,
                    "origin_merge_sha": origin_sha,
                    "reviewed_sha": origin_candidate_sha,
                    "reason": "automatic repair delivery exhausted",
                },
            ),
        )

    # INFRA-375 correction fa0aa94f: the two outstanding rework
    # authorities ``escalate_ci_failure_in`` actually leaves behind --
    # the pending ``ci_failure`` correction and the fable-owned writer
    # lease -- so the escalated-origin recovery's own identity proofs
    # (a real ``lead_corrections`` row, a real live lease) have
    # something real to find and resolve/transfer.
    outbox = LeadCorrectionOutbox(
        database=database,
        events=events,
        project_for_issue=lambda _issue_id: REPAIR_PROJECT,
    )
    with database.transaction() as connection:
        correction = outbox.deliver_in(
            connection,
            issue_id,
            (
                CorrectionPacket(
                    severity="Critical",
                    repository=REPAIR_REPOSITORY,
                    branch=aggregate_branch,
                    pr_number=aggregate_pr_number,
                    reviewed_sha=origin_candidate_sha,
                    evidence="job a",
                    acceptance_criterion="CI green",
                    required_correction="fix the build",
                    required_tests=("pytest -q",),
                ),
            ),
            source="ci_failure",
        )
    leases = WorktreeLeases(database, events)
    leases.register(
        WorktreeLeaseInput(
            project_key=REPAIR_PROJECT,
            issue_id=issue_id,
            repo_path=f"/repo/{REPAIR_PROJECT}",
            path=str(lease_path),
            branch=aggregate_branch,
            remote="origin",
        )
    )

    _seed_settling_aggregate(
        database,
        pr_number=aggregate_pr_number,
        branch=aggregate_branch,
        designation_revision=1,
        landed_merge_sha=origin_sha,
    )
    _seed_reviewer_channel(database)
    _seed_corrective_review(
        database,
        review_id=(
            f"review:{REPAIR_PROJECT}:evt-escalated-corrective-"
            f"{corrective_pr_number}"
        ),
        reviewed_sha=corrective_head,
        pr_number=corrective_pr_number,
        branch=corrective_branch,
    )

    github = _RepairFakeGithub()
    flow.custody._github = github
    flow.reviews._github = github
    github.full_pulls[corrective_pr_number] = _open_corrective_pull(
        number=corrective_pr_number, branch=corrective_branch, head_sha=corrective_head
    )

    flow.custody.begin(
        REPAIR_PROJECT,
        corrective_pr_number,
        expected_head=corrective_head,
        aggregate_pr_number=aggregate_pr_number,
        expected_aggregate_designation_revision=1,
        unresolved_merge_sha=origin_sha,
        expected_merger_thread_id=REPAIR_MERGER_THREAD_ID,
        expected_merger_generation=REPAIR_MERGER_GENERATION,
        by="merger",
    )
    if finalize:
        _finalize_and_land_repair_custody(
            flow,
            github,
            pr_number=corrective_pr_number,
            head_sha=corrective_head,
            merge_sha=corrective_merge_sha,
        )

    return (
        flow,
        database,
        aggregate_branch,
        corrective_branch,
        origin_sha,
        corrective_head,
        corrective_merge_sha,
        github,
        founding_review_id,
        lease_path,
        correction.correction_id,
    )


def _seed_reviewer_channel(
    database: Database,
    *,
    thread_id: str = REPAIR_MERGER_THREAD_ID,
    generation: int = REPAIR_MERGER_GENERATION,
    state: str = "ready",
) -> None:
    """The durable, live Merger identity ``CiRepairCustody.begin`` proves
    against -- ``reviewer_channels`` (migrations 0003/0009), copying the
    pattern of ``tests/test_ci_repair_custody.py``'s own
    ``_seed_reviewer_channel`` (read-only reference)."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviewer_channels(project_key, thread_id, "
            "generation, state, integration_branch, heartbeat_enabled, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, 0, ?, ?)",
            (
                REPAIR_PROJECT,
                thread_id,
                generation,
                state,
                REPAIR_INTEGRATION_BRANCH,
                _REPAIR_STAMP,
                _REPAIR_STAMP,
            ),
        )


def _seed_corrective_review(
    database: Database,
    *,
    review_id: str,
    reviewed_sha: str,
    pr_number: int,
    branch: str,
    state: str = "approved",
    merge_sha: str | None = None,
    repository: str = REPAIR_REPOSITORY,
) -> None:
    """The independent review authorizing the corrective PR's exact head
    -- ``state == 'approved'`` with ``merge_sha IS NULL`` -- copying the
    pattern of ``tests/test_ci_repair_custody.py``'s own
    ``_seed_corrective_review`` (read-only reference)."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviews(review_id, project_key, issue_id, "
            "event_id, repository, branch, pr_number, reviewed_sha, "
            "state, merge_sha, reason, projection_json, created_at, "
            "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, "
            "NULL, ?, ?)",
            (
                review_id,
                REPAIR_PROJECT,
                f"ENG-{pr_number}",
                f"evt-corrective-{pr_number}",
                repository,
                branch,
                pr_number,
                reviewed_sha,
                state,
                merge_sha,
                _REPAIR_STAMP,
                _REPAIR_STAMP,
            ),
        )


class _UnusedRepairGit:
    """An ``AncestryVerifier`` double ``AggregatePrCoordinator.finalize``
    never calls -- read-only reference to
    ``tests/test_ci_repair_custody.py``'s own ``_UnusedGit``."""


def _finalize_repair_custody(
    flow: Any,
    github: _RepairFakeGithub,
    *,
    pr_number: int,
    expected_revision: int = 1,
) -> None:
    """Bring the LIVE repair custody row to ``'finalizing'`` through the
    real production transition (``AggregatePrCoordinator.finalize``),
    exactly what the founder's own review settlement requires before its
    merge may be gated or landed (INFRA-375 packet 3)."""

    database = flow.database
    assert database is not None
    coordinator = AggregatePrCoordinator(
        projects=flow.custody._projects,
        github=github,
        git=_UnusedRepairGit(),
        database=database,
    )
    coordinator.finalize(
        REPAIR_PROJECT, pr_number=pr_number, expected_revision=expected_revision
    )


def _record_repair_landing(
    flow: Any,
    *,
    pr_number: int,
    merge_sha: str,
    combined_head_sha: str,
    relation: str = "reviewed_tree_equivalent",
) -> None:
    """The durable landing fact ``ReviewService._record_repair_landing``
    writes once the founder's own review settlement PROVES the merge --
    guarded, exactly as that production write is, on ``state =
    'finalizing'`` (INFRA-375 packet 3)."""

    database = flow.database
    assert database is not None
    with database.transaction() as connection:
        connection.execute(
            "UPDATE ci_repair_custody SET landed_merge_sha = ?, "
            "landed_combined_head_sha = ?, landed_relation = ?, "
            "updated_at = ? WHERE project_key = ? AND pr_number = ? AND "
            "state = 'finalizing'",
            (
                merge_sha,
                combined_head_sha,
                relation,
                _REPAIR_STAMP,
                REPAIR_PROJECT,
                pr_number,
            ),
        )


_UNSET = object()


def _seed_matching_merge_intent(
    flow: Any,
    *,
    pr_number: int,
    merge_sha: str | None,
    combined_head_sha: str,
    state: str = "landed",
    intent_suffix: str = "",
    founding_review_id: str | Any = _UNSET,
    founding_candidate_sha: str | Any = _UNSET,
    custody_id: str | Any = _UNSET,
    designation_revision: int | Any = _UNSET,
    aggregate_revision: int | Any = _UNSET,
    receipt_merge_sha: str | Any = _UNSET,
) -> None:
    """INFRA-375 correction 183f12dd (packet 1), extended by correction
    da7d3bf4: the durable ``aggregate_merge_intents`` row (``merge.
    AggregateMergeGate``) ``consume_landed_in``/``record_ci_repair_
    merged`` now require before they may consume custody -- bound to
    THIS EXACT live custody attempt by default (read fresh off the row
    itself, so it always agrees with whatever ``custody_id``/
    ``founding_review_id``/``founding_candidate_sha``/
    ``custody_revision``/``revision`` the row actually carries after
    ``_finalize_repair_custody`` ran). This is exactly what
    ``ReviewService._drive_merge``'s ``AggregateMergeGate.prove``/
    ``.consume``/``.record_receipt`` cycle leaves behind in production
    for a gated project's founding repair merge before
    ``ci-repair-merged`` ever runs. Passing any identity field
    explicitly seeds a MISMATCHED authorization instead.
    ``candidate_digest`` is always computed the SAME way
    ``AggregateMergeGate._candidate_set_in`` does (a repair PR has no
    ``aggregate_stack_members`` rows under its own ``pr_number`` in
    production, so this is just the resolved founding candidate alone),
    never a placeholder literal. ``receipt_merge_sha`` defaults to
    ``merge_sha`` (what ``record_receipt``/``verify_landed`` always
    write together)."""

    database = flow.database
    assert database is not None
    with database.transaction() as connection:
        row = connection.execute(
            "SELECT custody_id, repository, founding_review_id, "
            "founding_candidate_sha, custody_revision, revision FROM "
            "ci_repair_custody WHERE project_key = ? AND pr_number = ? "
            "AND state IN ('accepting', 'finalizing')",
            (REPAIR_PROJECT, pr_number),
        ).fetchone()
        assert row is not None
        resolved_custody_id = (
            str(row["custody_id"]) if custody_id is _UNSET else custody_id
        )
        resolved_review_id = (
            row["founding_review_id"]
            if founding_review_id is _UNSET
            else founding_review_id
        )
        resolved_founding_candidate_sha = (
            row["founding_candidate_sha"]
            if founding_candidate_sha is _UNSET
            else founding_candidate_sha
        )
        resolved_designation_revision = (
            int(row["custody_revision"])
            if designation_revision is _UNSET
            else designation_revision
        )
        resolved_aggregate_revision = (
            int(row["revision"]) if aggregate_revision is _UNSET else aggregate_revision
        )
        resolved_receipt_merge_sha = (
            merge_sha if receipt_merge_sha is _UNSET else receipt_merge_sha
        )
        candidates = (
            {resolved_founding_candidate_sha}
            if resolved_founding_candidate_sha
            else set()
        )
        candidate_digest = _digest("candidates", sorted(candidates))
        connection.execute(
            "INSERT INTO aggregate_merge_intents(project_key, pr_number, "
            "intent_id, repository, founding_review_id, "
            "founding_candidate_sha, combined_head_sha, "
            "designation_revision, aggregate_revision, candidate_digest, "
            "evidence_digest, binding_json, state, merge_sha, "
            "receipt_json, custody_id, created_at, updated_at) VALUES "
            "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'digest', '[]', ?, ?, ?, ?, "
            "?, ?)",
            (
                REPAIR_PROJECT,
                pr_number,
                f"intent-{pr_number}-{intent_suffix or merge_sha or state}",
                str(row["repository"]),
                resolved_review_id,
                resolved_founding_candidate_sha,
                combined_head_sha,
                resolved_designation_revision,
                resolved_aggregate_revision,
                candidate_digest,
                state,
                merge_sha,
                json.dumps({"merge_sha": resolved_receipt_merge_sha}),
                resolved_custody_id,
                _REPAIR_STAMP,
                _REPAIR_STAMP,
            ),
        )


def _finalize_and_land_repair_custody(
    flow: Any,
    github: _RepairFakeGithub,
    *,
    pr_number: int,
    head_sha: str,
    merge_sha: str,
    expected_revision: int = 1,
) -> None:
    """The three durable facts ``consume_landed_in``/``record_ci_repair_
    merged`` now require before they may consume custody -- finalize
    (authorizes ``head_sha`` as the exact combined head), a proven
    landing at ``merge_sha`` for that same head (INFRA-375 packet 3),
    and the matching ``aggregate_merge_intents`` authorization for this
    exact custody attempt (INFRA-375 correction 183f12dd, packet 1)."""

    _finalize_repair_custody(
        flow, github, pr_number=pr_number, expected_revision=expected_revision
    )
    _record_repair_landing(
        flow, pr_number=pr_number, merge_sha=merge_sha, combined_head_sha=head_sha
    )
    _seed_matching_merge_intent(
        flow, pr_number=pr_number, merge_sha=merge_sha, combined_head_sha=head_sha
    )


def _begin_custody(
    tmp_path: Path,
    *,
    aggregate_pr_number: int = 100,
    corrective_pr_number: int = 101,
    finalize: bool = True,
) -> tuple[Any, Database, str, str, str, str, str, _RepairFakeGithub]:
    """A real ``build_merge_flow`` composition with a settling aggregate
    whose lineage follows a ``successful_successor`` binding to a still-
    ``unresolved`` terminal, and a live ``ci_repair_custody`` row bound to
    that terminal through the REAL ``CiRepairCustody.begin`` -- exactly
    ``begin``'s own reproduction of the PR2 shape
    (``tests/test_ci_repair_custody.py``), but reached through the
    composed ``flow.custody`` this slice wires.

    INFRA-375 packet 3: by default (``finalize=True``) this ALSO drives
    the row through ``AggregatePrCoordinator.finalize`` and records its
    proven landing at the deterministic ``corrective_merge_sha`` this
    function returns -- the two durable facts ``consume_landed_in``/
    ``record_ci_repair_merged`` now require before they may consume
    custody, and exactly what the founder's own review settlement
    (finalize, then ``ReviewService._record_repair_landing``) leaves
    behind in production before an operator ever runs ``ci-repair-
    merged``. Pass ``finalize=False`` for a scenario that must exercise
    the row while it is still genuinely ``'accepting'``.

    Returns ``(flow, database, aggregate_branch, corrective_branch,
    successor_sha, corrective_head, corrective_merge_sha, github)`` --
    the corrective pull request is left OPEN (not yet merged) on
    ``github``; callers that want the merged shape update
    ``github.full_pulls[corrective_pr_number]`` themselves.
    """

    flow = _flow_over(tmp_path, _FakeKeychain())
    database = flow.database
    assert database is not None

    aggregate_branch = f"feature/aggregate-{aggregate_pr_number}"
    corrective_branch = f"feature/corrective-{corrective_pr_number}"
    origin_sha = _sha40(f"origin-{aggregate_pr_number}")
    successor_sha = _sha40(f"successor-{aggregate_pr_number}")
    corrective_head = _sha40(f"corrective-head-{corrective_pr_number}")
    corrective_merge_sha = _sha40(f"corrective-merge-{corrective_pr_number}")

    _seed_settling_aggregate(
        database,
        pr_number=aggregate_pr_number,
        branch=aggregate_branch,
        designation_revision=1,
        landed_merge_sha=origin_sha,
    )
    _seed_successor_lineage(
        database,
        aggregate_pr_number=aggregate_pr_number,
        aggregate_branch=aggregate_branch,
        origin_sha=origin_sha,
        successor_sha=successor_sha,
    )

    _seed_reviewer_channel(database)
    _seed_corrective_review(
        database,
        review_id=f"review:{REPAIR_PROJECT}:evt-corrective-{corrective_pr_number}",
        reviewed_sha=corrective_head,
        pr_number=corrective_pr_number,
        branch=corrective_branch,
    )

    github = _RepairFakeGithub()
    flow.custody._github = github
    flow.reviews._github = github
    github.full_pulls[corrective_pr_number] = _open_corrective_pull(
        number=corrective_pr_number, branch=corrective_branch, head_sha=corrective_head
    )

    flow.custody.begin(
        REPAIR_PROJECT,
        corrective_pr_number,
        expected_head=corrective_head,
        aggregate_pr_number=aggregate_pr_number,
        expected_aggregate_designation_revision=1,
        unresolved_merge_sha=successor_sha,
        expected_merger_thread_id=REPAIR_MERGER_THREAD_ID,
        expected_merger_generation=REPAIR_MERGER_GENERATION,
        by="merger",
    )
    if finalize:
        _finalize_and_land_repair_custody(
            flow,
            github,
            pr_number=corrective_pr_number,
            head_sha=corrective_head,
            merge_sha=corrective_merge_sha,
        )

    return (
        flow,
        database,
        aggregate_branch,
        corrective_branch,
        successor_sha,
        corrective_head,
        corrective_merge_sha,
        github,
    )


def _prove_corrective_merged(
    flow: Any,
    github: _RepairFakeGithub,
    *,
    pr_number: int,
    branch: str,
    head_sha: str,
    merge_sha: str,
) -> None:
    """Move the corrective PR to merged on ``github`` and wire the review
    service's merge prover to the matching ``ProvenMerge`` -- the two
    facts ``ReviewService.prove_reviewer_repair_merge`` combines."""

    github.full_pulls[pr_number] = _merged_corrective_pull(
        number=pr_number, branch=branch, head_sha=head_sha, merge_sha=merge_sha
    )
    flow.reviews._merge = _RepairFakeMergeProver(
        proven=ProvenMerge(
            project_key=REPAIR_PROJECT,
            repository=REPAIR_REPOSITORY,
            pr_number=pr_number,
            candidate_sha=head_sha,
            candidate_branch=branch,
            merge_sha=merge_sha,
            integration_branch=REPAIR_INTEGRATION_BRANCH,
            relation="reviewed_tree_equivalent",
        )
    )


# --- (1) custody path end to end --------------------------------------


def test_record_ci_repair_merged_custody_path_end_to_end(tmp_path: Path) -> None:
    (
        flow,
        database,
        _aggregate_branch,
        corrective_branch,
        successor_sha,
        corrective_head,
        corrective_merge_sha,
        github,
    ) = _begin_custody(tmp_path)
    _prove_corrective_merged(
        flow,
        github,
        pr_number=101,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )

    receipt = flow.record_ci_repair_merged(
        REPAIR_PROJECT,
        failed_merge_sha=successor_sha,
        corrective_merge_sha=corrective_merge_sha,
        corrective_head=corrective_head,
        pr_number=101,
        branch=corrective_branch,
    )

    assert receipt.path == "custody"
    assert receipt.state == "repaired"
    assert receipt.origin_merge_sha == successor_sha
    assert receipt.custody_record is not None
    assert receipt.custody_record.state == "consumed"
    assert receipt.custody_record.consumed_corrective_merge_sha == corrective_merge_sha

    origin_row = database.execute(
        "SELECT state, correction_json FROM ci_merge_ledger "
        "WHERE project_key = ? AND merge_sha = ?",
        (REPAIR_PROJECT, successor_sha),
    ).fetchone()
    assert origin_row["state"] == "corrected"
    binding = json.loads(origin_row["correction_json"])
    assert binding["kind"] == "reviewer_ci_repair"
    assert binding["corrective_merge_sha"] == corrective_merge_sha
    assert binding["custody"] == {
        "pr_number": 101,
        "head_sha": corrective_head,
        "origin_state": "unresolved",
    }

    corrective_row = database.execute(
        "SELECT state, candidate_sha, candidate_branch, pr_number "
        "FROM ci_merge_ledger WHERE project_key = ? AND merge_sha = ?",
        (REPAIR_PROJECT, corrective_merge_sha),
    ).fetchone()
    assert tuple(corrective_row) == (
        "unresolved",
        corrective_head,
        corrective_branch,
        101,
    )

    custody_row = database.execute(
        "SELECT state, consumed_corrective_merge_sha FROM ci_repair_custody "
        "WHERE project_key = ? AND pr_number = ?",
        (REPAIR_PROJECT, 101),
    ).fetchone()
    assert custody_row["state"] == "consumed"
    assert custody_row["consumed_corrective_merge_sha"] == corrective_merge_sha

    wakes = int(
        database.scalar(
            "SELECT COUNT(*) FROM ci_repair_wakes WHERE project_key = ?",
            (REPAIR_PROJECT,),
        )
    )
    assert wakes == 0

    custody_events = [
        row["event_type"]
        for row in database.execute(
            "SELECT event_type FROM events WHERE aggregate_type = "
            "'ci_repair_custody' ORDER BY sequence"
        ).fetchall()
    ]
    assert custody_events == ["ci_repair_custody.bound", "ci_repair_custody.consumed"]
    consumed_events = int(
        database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = "
            "'ci_repair_custody.consumed'"
        )
    )
    assert consumed_events == 1


def _repair_dump_with_reviews_and_members(database: Database) -> dict[str, Any]:
    """``_repair_dump`` extended with ``reviews`` and
    ``aggregate_stack_members`` -- the fuller zero-write proof INFRA-375
    packet 3's never-finalized refusal requires ("no ledger, wake,
    review, member or custody mutation")."""

    dump = _repair_dump(database)
    dump["reviews"] = [
        tuple(row)
        for row in database.execute("SELECT * FROM reviews ORDER BY rowid").fetchall()
    ]
    dump["aggregate_stack_members"] = [
        tuple(row)
        for row in database.execute(
            "SELECT * FROM aggregate_stack_members ORDER BY rowid"
        ).fetchall()
    ]
    return dump


def test_record_ci_repair_merged_refuses_an_accepting_never_finalized_custody(
    tmp_path: Path,
) -> None:
    """INFRA-375 packet 3: a live custody row that
    ``AggregatePrCoordinator.finalize`` has never authorized (still
    ``'accepting'``) has no durable authorized head at all. Before this
    fix, ``consume_landed_in`` fell back to the row's bare ``head_sha``
    and ``record_ci_repair_merged`` would happily consume it on the
    strength of an externally-reported merge sha alone -- with no
    prepare/finalize or aggregate merge intent ever authorizing it, and
    bypassing any admitted member. The custody legitimately stays
    ``'accepting'`` here because an ADMITTED member is still pending
    review -- an ordinary, real reason finalize has not run, not
    synthesized custody state -- and the corrective PR's head is then
    reported as externally merged, exactly the ``ci-repair-merged`` CLI
    call shape. Every table the operation could touch is asserted
    byte-identical: no ledger, wake, review, member or custody
    mutation."""

    (
        flow,
        database,
        _aggregate_branch,
        corrective_branch,
        successor_sha,
        corrective_head,
        corrective_merge_sha,
        github,
    ) = _begin_custody(tmp_path, finalize=False)

    live = database.execute(
        "SELECT state, finalized_head_sha FROM ci_repair_custody WHERE "
        "project_key = ? AND pr_number = 101",
        (REPAIR_PROJECT,),
    ).fetchone()
    assert live["state"] == "accepting"
    assert live["finalized_head_sha"] is None

    # An admitted, still-pending member -- the ordinary reason this
    # custody legitimately has not finalized yet.
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO aggregate_stack_members(project_key, pr_number, "
            "candidate_sha, issue_id, review_id, stacked_head_sha, "
            "position, incorporation_kind, state, "
            "stacked_at, updated_at) VALUES (?, 101, ?, ?, ?, ?, 0, "
            "'ancestor', 'stacked', ?, ?)",
            (
                REPAIR_PROJECT,
                _sha40("pending-member-candidate"),
                "ENG-pending-101",
                f"review:{REPAIR_PROJECT}:evt-pending-101",
                corrective_head,
                _REPAIR_STAMP,
                _REPAIR_STAMP,
            ),
        )

    _prove_corrective_merged(
        flow,
        github,
        pr_number=101,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )
    before = _repair_dump_with_reviews_and_members(database)

    with pytest.raises(CiRepairCustodyRefused) as excinfo:
        flow.record_ci_repair_merged(
            REPAIR_PROJECT,
            failed_merge_sha=successor_sha,
            corrective_merge_sha=corrective_merge_sha,
            corrective_head=corrective_head,
            pr_number=101,
            branch=corrective_branch,
        )

    assert excinfo.value.code == CODE_CONSUME_NOT_FINALIZED
    assert _repair_dump_with_reviews_and_members(database) == before


def test_record_ci_repair_merged_custody_path_refuses_with_no_matching_merge_intent(
    tmp_path: Path,
) -> None:
    """INFRA-375 correction 183f12dd (packet 1): the live custody row IS
    finalized at the corrective's exact head, and its ``landed_merge_sha``/
    ``landed_combined_head_sha`` columns DO agree with the reported
    merge -- but no ``aggregate_merge_intents`` row (``merge.
    AggregateMergeGate``) authorizes this pull request at all. The
    mutable landing-summary columns alone are never a substitute for
    the durable merge-authorization identity that actually crossed the
    GitHub merge boundary for this custody's own founding review. Every
    table the operation could touch is asserted byte-identical: no
    ledger, wake, review, member, intent or custody mutation."""

    (
        flow,
        database,
        _aggregate_branch,
        corrective_branch,
        successor_sha,
        corrective_head,
        corrective_merge_sha,
        github,
    ) = _begin_custody(tmp_path, finalize=False)

    _finalize_repair_custody(flow, github, pr_number=101)
    _record_repair_landing(
        flow,
        pr_number=101,
        merge_sha=corrective_merge_sha,
        combined_head_sha=corrective_head,
    )
    _prove_corrective_merged(
        flow,
        github,
        pr_number=101,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )
    assert (
        int(
            database.scalar(
                "SELECT COUNT(*) FROM aggregate_merge_intents WHERE "
                "project_key = ? AND pr_number = 101",
                (REPAIR_PROJECT,),
            )
        )
        == 0
    )
    before = _repair_dump_with_reviews_and_members(database)

    with pytest.raises(CiRepairCustodyRefused) as excinfo:
        flow.record_ci_repair_merged(
            REPAIR_PROJECT,
            failed_merge_sha=successor_sha,
            corrective_merge_sha=corrective_merge_sha,
            corrective_head=corrective_head,
            pr_number=101,
            branch=corrective_branch,
        )

    assert excinfo.value.code == CODE_CONSUME_NO_AUTHORIZATION
    assert _repair_dump_with_reviews_and_members(database) == before


def test_record_ci_repair_merged_custody_path_refuses_with_a_mismatched_merge_intent(
    tmp_path: Path,
) -> None:
    """The same shape as the no-intent-at-all refusal above, but a
    ``'landed'`` ``aggregate_merge_intents`` row DOES exist for this
    pull request and head -- bound to a DIFFERENT founding review than
    the one THIS live custody attempt is actually bound to (a stale
    intent a prior ``begin``/``abandon``/``begin`` cycle for the same PR
    left behind). A foreign custody attempt's authorization never
    proves THIS attempt's landing."""

    (
        flow,
        database,
        _aggregate_branch,
        corrective_branch,
        successor_sha,
        corrective_head,
        corrective_merge_sha,
        github,
    ) = _begin_custody(tmp_path, finalize=False)

    _finalize_repair_custody(flow, github, pr_number=101)
    _record_repair_landing(
        flow,
        pr_number=101,
        merge_sha=corrective_merge_sha,
        combined_head_sha=corrective_head,
    )
    _seed_matching_merge_intent(
        flow,
        pr_number=101,
        merge_sha=corrective_merge_sha,
        combined_head_sha=corrective_head,
        founding_review_id=f"review:{REPAIR_PROJECT}:evt-a-foreign-founding-review",
        intent_suffix="foreign",
    )
    _prove_corrective_merged(
        flow,
        github,
        pr_number=101,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )
    before = _repair_dump_with_reviews_and_members(database)

    with pytest.raises(CiRepairCustodyRefused) as excinfo:
        flow.record_ci_repair_merged(
            REPAIR_PROJECT,
            failed_merge_sha=successor_sha,
            corrective_merge_sha=corrective_merge_sha,
            corrective_head=corrective_head,
            pr_number=101,
            branch=corrective_branch,
        )

    assert excinfo.value.code == CODE_CONSUME_AUTHORIZATION_MISMATCH
    assert _repair_dump_with_reviews_and_members(database) == before


def test_record_ci_repair_merged_custody_path_refuses_a_foreign_custody_id(
    tmp_path: Path,
) -> None:
    """INFRA-375 correction da7d3bf4: the defense-in-depth re-check
    inside ``MergeFlow._record_ci_repair_merged_transaction`` (BEFORE
    ``bind_custody_repair_in`` or any recovery write) refuses a
    ``'landed'`` intent that matches every OTHER identity this custody
    attempt would authorize -- founding review, candidate, head,
    revisions, reported merge -- but whose ``custody_id`` names a
    foreign attempt, exactly what an abandon-then-rebegin under the
    identical approved review leaves behind."""

    (
        flow,
        database,
        _aggregate_branch,
        corrective_branch,
        successor_sha,
        corrective_head,
        corrective_merge_sha,
        github,
    ) = _begin_custody(tmp_path, finalize=False)

    _finalize_repair_custody(flow, github, pr_number=101)
    _record_repair_landing(
        flow,
        pr_number=101,
        merge_sha=corrective_merge_sha,
        combined_head_sha=corrective_head,
    )
    _seed_matching_merge_intent(
        flow,
        pr_number=101,
        merge_sha=corrective_merge_sha,
        combined_head_sha=corrective_head,
        custody_id="a-foreign-custody-attempt-id",
        intent_suffix="foreign-custody-id",
    )
    _prove_corrective_merged(
        flow,
        github,
        pr_number=101,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )
    before = _repair_dump_with_reviews_and_members(database)

    with pytest.raises(CiRepairCustodyRefused) as excinfo:
        flow.record_ci_repair_merged(
            REPAIR_PROJECT,
            failed_merge_sha=successor_sha,
            corrective_merge_sha=corrective_merge_sha,
            corrective_head=corrective_head,
            pr_number=101,
            branch=corrective_branch,
        )

    assert excinfo.value.code == CODE_CONSUME_AUTHORIZATION_MISMATCH
    assert _repair_dump_with_reviews_and_members(database) == before


def test_record_ci_repair_merged_custody_path_refuses_a_foreign_founding_candidate(
    tmp_path: Path,
) -> None:
    """The same defense-in-depth re-check, this time with a matching
    ``custody_id``/``founding_review_id`` but a ``founding_candidate_sha``
    (and so ``candidate_digest``) naming a different pull request head."""

    (
        flow,
        database,
        _aggregate_branch,
        corrective_branch,
        successor_sha,
        corrective_head,
        corrective_merge_sha,
        github,
    ) = _begin_custody(tmp_path, finalize=False)

    _finalize_repair_custody(flow, github, pr_number=101)
    _record_repair_landing(
        flow,
        pr_number=101,
        merge_sha=corrective_merge_sha,
        combined_head_sha=corrective_head,
    )
    _seed_matching_merge_intent(
        flow,
        pr_number=101,
        merge_sha=corrective_merge_sha,
        combined_head_sha=corrective_head,
        founding_candidate_sha=_sha40("a-foreign-founding-candidate"),
        intent_suffix="foreign-candidate",
    )
    _prove_corrective_merged(
        flow,
        github,
        pr_number=101,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )
    before = _repair_dump_with_reviews_and_members(database)

    with pytest.raises(CiRepairCustodyRefused) as excinfo:
        flow.record_ci_repair_merged(
            REPAIR_PROJECT,
            failed_merge_sha=successor_sha,
            corrective_merge_sha=corrective_merge_sha,
            corrective_head=corrective_head,
            pr_number=101,
            branch=corrective_branch,
        )

    assert excinfo.value.code == CODE_CONSUME_AUTHORIZATION_MISMATCH
    assert _repair_dump_with_reviews_and_members(database) == before


def test_record_ci_repair_merged_custody_path_refuses_while_the_merge_intent_is_still_merging(  # noqa: E501
    tmp_path: Path,
) -> None:
    """INFRA-375 correction 183f12dd (packet 1): the intent bound to
    THIS custody attempt, at the right head, is still ``'merging'`` --
    an external merge that may already have crossed the GitHub boundary
    before ``AggregateMergeGate.record_receipt`` ran (a crash between
    ``.consume`` and ``.record_receipt``). ``ci-repair-merged`` refuses
    typed, with zero writes, exactly like any other unauthorized
    landing -- never a silent success. The supported recovery is the
    ORDINARY review-settlement reconciliation path
    (``ReviewService._reconcile_landed_founding_merge``), never a blind
    retry of this same command: once that path records the receipt, a
    fresh ``ci-repair-merged`` call finds a genuinely ``'landed'``
    intent and succeeds."""

    (
        flow,
        database,
        _aggregate_branch,
        corrective_branch,
        successor_sha,
        corrective_head,
        corrective_merge_sha,
        github,
    ) = _begin_custody(tmp_path, finalize=False)

    _finalize_repair_custody(flow, github, pr_number=101)
    _record_repair_landing(
        flow,
        pr_number=101,
        merge_sha=corrective_merge_sha,
        combined_head_sha=corrective_head,
    )
    _seed_matching_merge_intent(
        flow,
        pr_number=101,
        merge_sha=None,
        combined_head_sha=corrective_head,
        state="merging",
        intent_suffix="merging-no-receipt",
    )
    _prove_corrective_merged(
        flow,
        github,
        pr_number=101,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )
    before = _repair_dump_with_reviews_and_members(database)

    with pytest.raises(CiRepairCustodyRefused) as excinfo:
        flow.record_ci_repair_merged(
            REPAIR_PROJECT,
            failed_merge_sha=successor_sha,
            corrective_merge_sha=corrective_merge_sha,
            corrective_head=corrective_head,
            pr_number=101,
            branch=corrective_branch,
        )

    assert excinfo.value.code == CODE_CONSUME_AUTHORIZATION_MISMATCH
    assert _repair_dump_with_reviews_and_members(database) == before


def test_record_ci_repair_merged_escalated_origin_refuses_with_no_matching_merge_intent(
    tmp_path: Path,
) -> None:
    """The escalated-origin shape of the no-matching-intent refusal
    above: the SAME durable authorization check runs BEFORE
    ``bind_custody_repair_in``, the escalated wake's own recovery CAS
    (``mark_ci_repair_escalated_wake_recovered_in``) and the founder's
    restoration (``restore_escalated_ci_repair_founder_in``) -- so a
    missing authorization refuses before ANY of those run, not only
    once ``consume_landed_in`` is finally reached. Every table the
    whole escalated recovery could touch -- ledger, wake, the founding
    review, the issue, external effects (the correction resolution and
    writer-lease transfer) and the total event count -- is asserted
    byte-identical."""

    (
        flow,
        database,
        _aggregate_branch,
        corrective_branch,
        origin_sha,
        corrective_head,
        corrective_merge_sha,
        github,
        _founding_review_id,
        _lease_path,
        _correction_id,
    ) = _begin_escalated_custody(
        tmp_path, aggregate_pr_number=270, corrective_pr_number=271, finalize=False
    )

    _finalize_repair_custody(flow, github, pr_number=271)
    _record_repair_landing(
        flow,
        pr_number=271,
        merge_sha=corrective_merge_sha,
        combined_head_sha=corrective_head,
    )
    _prove_corrective_merged(
        flow,
        github,
        pr_number=271,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )
    assert (
        int(
            database.scalar(
                "SELECT COUNT(*) FROM aggregate_merge_intents WHERE "
                "project_key = ? AND pr_number = 271",
                (REPAIR_PROJECT,),
            )
        )
        == 0
    )
    before = _escalated_repair_dump(database)

    with pytest.raises(CiRepairCustodyRefused) as excinfo:
        flow.record_ci_repair_merged(
            REPAIR_PROJECT,
            failed_merge_sha=origin_sha,
            corrective_merge_sha=corrective_merge_sha,
            corrective_head=corrective_head,
            pr_number=271,
            branch=corrective_branch,
        )

    assert excinfo.value.code == CODE_CONSUME_NO_AUTHORIZATION
    assert _escalated_repair_dump(database) == before


def test_record_ci_repair_merged_escalated_accepting_custody_with_recovered_wake_refuses_not_finalized(  # noqa: E501
    tmp_path: Path,
) -> None:
    """INFRA-375 correction 558fe7f6 (finding F3): the live custody row
    is 'accepting' (never finalized -- ``AggregatePrCoordinator.
    finalize`` has not authorized a combined head) AND its origin is
    ESCALATED. Before the fix, ``custody_head = finalized_head_sha or
    head_sha`` fell back to the bare ``head_sha``, so
    ``bind_custody_repair_in``, ``mark_ci_repair_escalated_wake_
    recovered_in`` and ``restore_escalated_ci_repair_founder_in`` all
    ran BEFORE ``consume_landed_in`` ever got a chance to refuse
    ``consume_not_finalized`` -- and if the wake had ALREADY been
    recovered by an earlier cycle (so the wake-recovery CAS finds
    nothing left to transition and returns ``False``), the surfaced
    refusal was the unrelated ``missing_wake`` instead of the true
    defect. The fix refuses ``consume_not_finalized`` BEFORE any of
    those three calls -- proven here by making each one raise if
    reached at all -- with zero writes across the whole transaction."""

    (
        flow,
        database,
        _aggregate_branch,
        corrective_branch,
        origin_sha,
        corrective_head,
        corrective_merge_sha,
        github,
        _founding_review_id,
        _lease_path,
        _correction_id,
    ) = _begin_escalated_custody(
        tmp_path, aggregate_pr_number=297, corrective_pr_number=298, finalize=False
    )
    live = database.execute(
        "SELECT state, finalized_head_sha, escalated_wake_merge_sha "
        "FROM ci_repair_custody WHERE project_key = ? AND pr_number = ?",
        (REPAIR_PROJECT, 298),
    ).fetchone()
    assert live["state"] == "accepting"
    assert live["finalized_head_sha"] is None
    assert live["escalated_wake_merge_sha"] is not None

    _prove_corrective_merged(
        flow,
        github,
        pr_number=298,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )
    before = _escalated_repair_dump(database)

    def _unreached(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(
            "must not run before the unfinalized-custody refusal"
        )

    real_bind = flow.window.bind_custody_repair_in
    real_mark = flow.merger.mark_ci_repair_escalated_wake_recovered_in
    real_restore = flow.reviews.restore_escalated_ci_repair_founder_in
    flow.window.bind_custody_repair_in = _unreached  # type: ignore[method-assign]
    flow.merger.mark_ci_repair_escalated_wake_recovered_in = (  # type: ignore[method-assign]
        _unreached
    )
    flow.reviews.restore_escalated_ci_repair_founder_in = (  # type: ignore[method-assign]
        _unreached
    )
    try:
        with pytest.raises(CiRepairCustodyRefused) as excinfo:
            flow.record_ci_repair_merged(
                REPAIR_PROJECT,
                failed_merge_sha=origin_sha,
                corrective_merge_sha=corrective_merge_sha,
                corrective_head=corrective_head,
                pr_number=298,
                branch=corrective_branch,
            )
    finally:
        flow.window.bind_custody_repair_in = real_bind  # type: ignore[method-assign]
        flow.merger.mark_ci_repair_escalated_wake_recovered_in = (  # type: ignore[method-assign]
            real_mark
        )
        flow.reviews.restore_escalated_ci_repair_founder_in = (  # type: ignore[method-assign]
            real_restore
        )

    assert excinfo.value.code == CODE_CONSUME_NOT_FINALIZED
    assert "298" in str(excinfo.value)
    assert "accepting" in str(excinfo.value)
    assert _escalated_repair_dump(database) == before


def test_record_ci_repair_merged_custody_path_replay_refuses_with_zero_writes(
    tmp_path: Path,
) -> None:
    (
        flow,
        database,
        _aggregate_branch,
        corrective_branch,
        successor_sha,
        corrective_head,
        corrective_merge_sha,
        github,
    ) = _begin_custody(tmp_path)
    _prove_corrective_merged(
        flow,
        github,
        pr_number=101,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )
    original = flow.record_ci_repair_merged(
        REPAIR_PROJECT,
        failed_merge_sha=successor_sha,
        corrective_merge_sha=corrective_merge_sha,
        corrective_head=corrective_head,
        pr_number=101,
        branch=corrective_branch,
    )
    before = _repair_dump(database)

    # INFRA-375: the composed operation is now idempotent. The consumed
    # custody row is no longer LIVE, but ``record_ci_repair_merged``'s
    # own top-of-transaction replay check recognizes the ledger's
    # already-``corrected`` row naming this EXACT corrective identity
    # and returns the identical receipt with ZERO new writes, rather
    # than falling through to the ordinary path's stale-origin refusal.
    replayed = flow.record_ci_repair_merged(
        REPAIR_PROJECT,
        failed_merge_sha=successor_sha,
        corrective_merge_sha=corrective_merge_sha,
        corrective_head=corrective_head,
        pr_number=101,
        branch=corrective_branch,
    )

    assert replayed.project_key == original.project_key
    assert replayed.origin_merge_sha == original.origin_merge_sha
    assert replayed.corrective_merge_sha == original.corrective_merge_sha
    assert replayed.corrective_head == original.corrective_head
    assert replayed.pr_number == original.pr_number
    assert replayed.branch == original.branch
    assert replayed.path == original.path == "custody"
    assert replayed.custody_record is not None
    assert original.custody_record is not None
    assert replayed.custody_record.replayed is True
    assert original.custody_record.replayed is False
    assert (
        replayed.custody_record.custody_id == original.custody_record.custody_id
    )
    assert _repair_dump(database) == before


# --- (2) ordinary failed/wake path unchanged ----------------------------


def _seed_failed_wake(
    flow: Any,
    database: Database,
    *,
    failed_sha: str,
    failed_pr_number: int,
) -> None:
    candidate_sha = _sha40(f"{failed_sha}-candidate")
    candidate_branch = f"feature/failed-{failed_pr_number}"
    _seed_ci_ledger_row(
        database,
        merge_sha=failed_sha,
        pr_number=failed_pr_number,
        candidate_sha=candidate_sha,
        candidate_branch=candidate_branch,
        state="failed",
    )
    flow.merger.register_ci_repair(
        REPAIR_PROJECT,
        merge_sha=failed_sha,
        repository=REPAIR_REPOSITORY,
        pr_number=failed_pr_number,
        candidate_branch=candidate_branch,
        candidate_sha=candidate_sha,
        packet=CorrectionPacket(
            severity="Critical",
            repository=REPAIR_REPOSITORY,
            branch=candidate_branch,
            pr_number=failed_pr_number,
            reviewed_sha=candidate_sha,
            evidence="job unit-tests: failed",
            acceptance_criterion="CI must be green",
            required_correction="fix the failing job",
            required_tests=("unit-tests",),
        ),
    )


def test_record_ci_repair_merged_ordinary_failed_wake_path_unchanged(
    tmp_path: Path,
) -> None:
    flow = _flow_over(tmp_path, _FakeKeychain())
    database = flow.database
    assert database is not None

    failed_sha = _sha40("failed-origin-200")
    _seed_failed_wake(flow, database, failed_sha=failed_sha, failed_pr_number=200)

    corrective_pr = 201
    corrective_branch = "feature/corrective-201"
    corrective_head = _sha40("corrective-head-201")
    corrective_merge_sha = _sha40("corrective-merge-201")
    github = _RepairFakeGithub()
    flow.reviews._github = github
    _prove_corrective_merged(
        flow,
        github,
        pr_number=corrective_pr,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )

    receipt = flow.record_ci_repair_merged(
        REPAIR_PROJECT,
        failed_merge_sha=failed_sha,
        corrective_merge_sha=corrective_merge_sha,
        corrective_head=corrective_head,
        pr_number=corrective_pr,
        branch=corrective_branch,
    )

    assert receipt.path == "failed_wake"
    assert receipt.custody_record is None
    assert flow.merger.ci_repair_wake(REPAIR_PROJECT, failed_sha).state == "repaired"

    origin_row = database.execute(
        "SELECT state, correction_json FROM ci_merge_ledger "
        "WHERE project_key = ? AND merge_sha = ?",
        (REPAIR_PROJECT, failed_sha),
    ).fetchone()
    assert origin_row["state"] == "corrected"
    binding = json.loads(origin_row["correction_json"])
    assert binding["kind"] == "reviewer_ci_repair"
    assert binding["corrective_merge_sha"] == corrective_merge_sha
    assert "custody" not in binding

    corrective_row = database.execute(
        "SELECT state FROM ci_merge_ledger WHERE project_key = ? AND merge_sha = ?",
        (REPAIR_PROJECT, corrective_merge_sha),
    ).fetchone()
    assert corrective_row["state"] == "unresolved"

    custody_rows = int(
        database.scalar(
            "SELECT COUNT(*) FROM ci_repair_custody WHERE project_key = ? "
            "AND pr_number = ?",
            (REPAIR_PROJECT, corrective_pr),
        )
    )
    assert custody_rows == 0


def test_record_ci_repair_merged_ordinary_path_replay_refuses_with_zero_writes(
    tmp_path: Path,
) -> None:
    flow = _flow_over(tmp_path, _FakeKeychain())
    database = flow.database
    assert database is not None

    failed_sha = _sha40("failed-origin-300")
    _seed_failed_wake(flow, database, failed_sha=failed_sha, failed_pr_number=300)

    corrective_pr = 301
    corrective_branch = "feature/corrective-301"
    corrective_head = _sha40("corrective-head-301")
    corrective_merge_sha = _sha40("corrective-merge-301")
    github = _RepairFakeGithub()
    flow.reviews._github = github
    _prove_corrective_merged(
        flow,
        github,
        pr_number=corrective_pr,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )
    original = flow.record_ci_repair_merged(
        REPAIR_PROJECT,
        failed_merge_sha=failed_sha,
        corrective_merge_sha=corrective_merge_sha,
        corrective_head=corrective_head,
        pr_number=corrective_pr,
        branch=corrective_branch,
    )
    before = _repair_dump(database)

    # INFRA-375: an identical replay of the ordinary failed_wake path is
    # now a zero-write success too, recognized by the same top-of-
    # transaction ledger check the custody path uses.
    replayed = flow.record_ci_repair_merged(
        REPAIR_PROJECT,
        failed_merge_sha=failed_sha,
        corrective_merge_sha=corrective_merge_sha,
        corrective_head=corrective_head,
        pr_number=corrective_pr,
        branch=corrective_branch,
    )

    assert replayed.path == original.path == "failed_wake"
    assert replayed.custody_record is None
    assert replayed.origin_merge_sha == original.origin_merge_sha
    assert replayed.corrective_merge_sha == original.corrective_merge_sha
    assert _repair_dump(database) == before


def test_record_ci_repair_merged_ordinary_path_a_different_corrective_after_success_refuses(  # noqa: E501
    tmp_path: Path,
) -> None:
    """INFRA-375: once ``failed_sha`` is durably 'corrected' under
    corrective A, a DIFFERENT, independently valid corrective B for the
    SAME origin is never treated as a replay (the ledger's
    ``correction_json`` names A, not B) -- it falls through to the
    ordinary refusal (the origin is no longer 'failed'), zero writes."""

    flow = _flow_over(tmp_path, _FakeKeychain())
    database = flow.database
    assert database is not None

    failed_sha = _sha40("failed-origin-310")
    _seed_failed_wake(flow, database, failed_sha=failed_sha, failed_pr_number=310)

    github = _RepairFakeGithub()
    flow.reviews._github = github
    corrective_a_pr, corrective_a_branch = 311, "feature/corrective-311"
    corrective_a_head = _sha40("corrective-head-311")
    corrective_a_merge_sha = _sha40("corrective-merge-311")
    _prove_corrective_merged(
        flow, github, pr_number=corrective_a_pr, branch=corrective_a_branch,
        head_sha=corrective_a_head, merge_sha=corrective_a_merge_sha,
    )
    flow.record_ci_repair_merged(
        REPAIR_PROJECT,
        failed_merge_sha=failed_sha,
        corrective_merge_sha=corrective_a_merge_sha,
        corrective_head=corrective_a_head,
        pr_number=corrective_a_pr,
        branch=corrective_a_branch,
    )
    before = _repair_dump(database)

    corrective_b_pr, corrective_b_branch = 312, "feature/corrective-312"
    corrective_b_head = _sha40("corrective-head-312")
    corrective_b_merge_sha = _sha40("corrective-merge-312")
    _prove_corrective_merged(
        flow, github, pr_number=corrective_b_pr, branch=corrective_b_branch,
        head_sha=corrective_b_head, merge_sha=corrective_b_merge_sha,
    )
    with pytest.raises(ValueError, match="not a failed CI item"):
        flow.record_ci_repair_merged(
            REPAIR_PROJECT,
            failed_merge_sha=failed_sha,
            corrective_merge_sha=corrective_b_merge_sha,
            corrective_head=corrective_b_head,
            pr_number=corrective_b_pr,
            branch=corrective_b_branch,
        )

    assert _repair_dump(database) == before


def test_record_ci_repair_merged_custody_path_a_different_corrective_after_success_refuses(  # noqa: E501
    tmp_path: Path,
) -> None:
    (
        flow,
        database,
        _aggregate_branch,
        corrective_branch,
        successor_sha,
        corrective_head,
        corrective_merge_sha,
        github,
    ) = _begin_custody(tmp_path, aggregate_pr_number=120, corrective_pr_number=121)
    _prove_corrective_merged(
        flow, github, pr_number=121, branch=corrective_branch,
        head_sha=corrective_head, merge_sha=corrective_merge_sha,
    )
    flow.record_ci_repair_merged(
        REPAIR_PROJECT,
        failed_merge_sha=successor_sha,
        corrective_merge_sha=corrective_merge_sha,
        corrective_head=corrective_head,
        pr_number=121,
        branch=corrective_branch,
    )
    before = _repair_dump(database)

    other_pr, other_branch = 122, "feature/corrective-122"
    other_head = _sha40("corrective-head-122")
    other_merge_sha = _sha40("corrective-merge-122")
    _prove_corrective_merged(
        flow, github, pr_number=other_pr, branch=other_branch,
        head_sha=other_head, merge_sha=other_merge_sha,
    )
    # The consumed custody row is no longer LIVE, so this falls through
    # to the ORDINARY path -- which refuses because the origin is now
    # 'corrected', not 'failed'. Either refusal wording is the correct
    # outcome for a different corrective after success; what matters is
    # zero writes.
    with pytest.raises(ValueError, match="not a failed CI item"):
        flow.record_ci_repair_merged(
            REPAIR_PROJECT,
            failed_merge_sha=successor_sha,
            corrective_merge_sha=other_merge_sha,
            corrective_head=other_head,
            pr_number=other_pr,
            branch=other_branch,
        )

    assert _repair_dump(database) == before


def test_record_ci_repair_merged_interruption_before_commit_persists_nothing(
    tmp_path: Path,
) -> None:
    """INFRA-375 (review-contract "interrupted external action"): a crash
    INSIDE the composed transaction -- after the ledger CAS but before
    the wake CAS commits -- leaves nothing durable at all (SQLite rolls
    the whole ``BEGIN IMMEDIATE`` back), and the identical real call
    afterward succeeds exactly as a first attempt would."""

    flow = _flow_over(tmp_path, _FakeKeychain())
    database = flow.database
    assert database is not None

    failed_sha = _sha40("failed-origin-320")
    _seed_failed_wake(flow, database, failed_sha=failed_sha, failed_pr_number=320)

    corrective_pr = 321
    corrective_branch = "feature/corrective-321"
    corrective_head = _sha40("corrective-head-321")
    corrective_merge_sha = _sha40("corrective-merge-321")
    github = _RepairFakeGithub()
    flow.reviews._github = github
    _prove_corrective_merged(
        flow, github, pr_number=corrective_pr, branch=corrective_branch,
        head_sha=corrective_head, merge_sha=corrective_merge_sha,
    )

    before = _repair_dump(database)
    original_mark = flow.merger.mark_ci_repair_repaired_in

    def _boom(*args: Any, **kwargs: Any) -> bool:
        raise RuntimeError("simulated crash between the ledger CAS and the wake CAS")

    flow.merger.mark_ci_repair_repaired_in = _boom  # type: ignore[method-assign]
    try:
        with pytest.raises(RuntimeError, match="simulated crash"):
            flow.record_ci_repair_merged(
                REPAIR_PROJECT,
                failed_merge_sha=failed_sha,
                corrective_merge_sha=corrective_merge_sha,
                corrective_head=corrective_head,
                pr_number=corrective_pr,
                branch=corrective_branch,
            )
    finally:
        flow.merger.mark_ci_repair_repaired_in = original_mark  # type: ignore[method-assign]

    # Nothing persisted: the ledger CAS that ran before the simulated
    # crash was rolled back with everything else in the same transaction.
    assert _repair_dump(database) == before

    # The identical real call now succeeds exactly as a first attempt.
    receipt = flow.record_ci_repair_merged(
        REPAIR_PROJECT,
        failed_merge_sha=failed_sha,
        corrective_merge_sha=corrective_merge_sha,
        corrective_head=corrective_head,
        pr_number=corrective_pr,
        branch=corrective_branch,
    )
    assert receipt.path == "failed_wake"
    ledger_row = database.execute(
        "SELECT state FROM ci_merge_ledger WHERE project_key = ? AND "
        "merge_sha = ?",
        (REPAIR_PROJECT, failed_sha),
    ).fetchone()
    assert ledger_row["state"] == "corrected"
    wake_row = database.execute(
        "SELECT state FROM ci_repair_wakes WHERE project_key = ? AND "
        "merge_sha = ?",
        (REPAIR_PROJECT, failed_sha),
    ).fetchone()
    assert wake_row["state"] == "repaired"


# --- (3) refusals, zero writes -------------------------------------------


@pytest.mark.parametrize(
    "field", ["failed_merge_sha", "corrective_merge_sha", "corrective_head"]
)
def test_record_ci_repair_merged_refuses_malformed_shas(
    tmp_path: Path, field: str
) -> None:
    flow = _flow_over(tmp_path, _FakeKeychain())
    database = flow.database
    assert database is not None
    kwargs: dict[str, Any] = {
        "failed_merge_sha": _sha40("failed"),
        "corrective_merge_sha": _sha40("corrective-merge"),
        "corrective_head": _sha40("corrective-head"),
        "pr_number": 1,
        "branch": "feature/x",
    }
    kwargs[field] = "not-a-valid-sha"
    before = _repair_dump(database)

    with pytest.raises(ValueError, match="40-hex"):
        flow.record_ci_repair_merged(REPAIR_PROJECT, **kwargs)

    assert _repair_dump(database) == before


def test_record_ci_repair_merged_refuses_when_the_corrective_pr_is_unproven(
    tmp_path: Path,
) -> None:
    flow = _flow_over(tmp_path, _FakeKeychain())
    database = flow.database
    assert database is not None
    flow.reviews._github = _RepairFakeGithub()
    before = _repair_dump(database)

    with pytest.raises(ValueError):
        flow.record_ci_repair_merged(
            REPAIR_PROJECT,
            failed_merge_sha=_sha40("failed"),
            corrective_merge_sha=_sha40("corrective-merge"),
            corrective_head=_sha40("corrective-head"),
            pr_number=1,
            branch="feature/x",
        )

    assert _repair_dump(database) == before


def test_record_ci_repair_merged_refuses_live_custody_naming_a_different_pr(
    tmp_path: Path,
) -> None:
    (
        flow,
        database,
        _aggregate_branch,
        _corrective_branch,
        successor_sha,
        _corrective_head,
        _corrective_merge_sha,
        github,
    ) = _begin_custody(tmp_path)

    other_pr = 102
    other_branch = "feature/other-corrective-102"
    other_head = _sha40("other-corrective-head-102")
    other_merge_sha = _sha40("other-corrective-merge-102")
    _prove_corrective_merged(
        flow,
        github,
        pr_number=other_pr,
        branch=other_branch,
        head_sha=other_head,
        merge_sha=other_merge_sha,
    )
    before = _repair_dump(database)

    with pytest.raises(ValueError, match=r"#102.*#101|#101.*#102"):
        flow.record_ci_repair_merged(
            REPAIR_PROJECT,
            failed_merge_sha=successor_sha,
            corrective_merge_sha=other_merge_sha,
            corrective_head=other_head,
            pr_number=other_pr,
            branch=other_branch,
        )

    assert _repair_dump(database) == before


def test_record_ci_repair_merged_refuses_live_custody_naming_a_different_origin(
    tmp_path: Path,
) -> None:
    (
        flow,
        database,
        _aggregate_branch,
        corrective_branch,
        _successor_sha,
        corrective_head,
        corrective_merge_sha,
        github,
    ) = _begin_custody(tmp_path)
    _prove_corrective_merged(
        flow,
        github,
        pr_number=101,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )
    different_origin = _sha40("a-different-origin-merge")
    before = _repair_dump(database)

    with pytest.raises(ValueError, match="custody"):
        flow.record_ci_repair_merged(
            REPAIR_PROJECT,
            failed_merge_sha=different_origin,
            corrective_merge_sha=corrective_merge_sha,
            corrective_head=corrective_head,
            pr_number=101,
            branch=corrective_branch,
        )

    assert _repair_dump(database) == before


# --- (3b) an unrelated PR's live custody never blocks, nor is consumed
# by, a genuinely different origin (INFRA-364 review finding) ------------


def _custody_row(database: Database, *, pr_number: int) -> tuple[Any, ...]:
    row = database.execute(
        "SELECT * FROM ci_repair_custody WHERE project_key = ? "
        "AND pr_number = ?",
        (REPAIR_PROJECT, pr_number),
    ).fetchone()
    assert row is not None
    return tuple(row)


def test_record_ci_repair_merged_unrelated_pr_and_origin_takes_ordinary_path(
    tmp_path: Path,
) -> None:
    """A live custody for PR A / origin X must never block, nor be
    touched by, an ordinary ``ci-repair-merged`` for an unrelated PR B
    whose own lineage is genuinely ``failed`` -- the custody row shares
    NEITHER identity column with this call."""

    (
        flow,
        database,
        _aggregate_branch,
        _corrective_branch,
        _successor_sha,
        _corrective_head,
        _corrective_merge_sha,
        github,
    ) = _begin_custody(tmp_path)
    custody_before = _custody_row(database, pr_number=101)

    failed_sha = _sha40("unrelated-failed-origin-500")
    _seed_failed_wake(flow, database, failed_sha=failed_sha, failed_pr_number=500)

    other_pr = 501
    other_branch = "feature/unrelated-corrective-501"
    other_head = _sha40("unrelated-corrective-head-501")
    other_merge_sha = _sha40("unrelated-corrective-merge-501")
    _prove_corrective_merged(
        flow,
        github,
        pr_number=other_pr,
        branch=other_branch,
        head_sha=other_head,
        merge_sha=other_merge_sha,
    )

    receipt = flow.record_ci_repair_merged(
        REPAIR_PROJECT,
        failed_merge_sha=failed_sha,
        corrective_merge_sha=other_merge_sha,
        corrective_head=other_head,
        pr_number=other_pr,
        branch=other_branch,
    )

    assert receipt.path == "failed_wake"
    assert receipt.custody_record is None

    # The unrelated live custody row is untouched -- whole-row equality,
    # not just its state column.
    assert _custody_row(database, pr_number=101) == custody_before

    # The ordinary failed_wake effects landed exactly as they would with
    # no custody row anywhere in the project.
    assert flow.merger.ci_repair_wake(REPAIR_PROJECT, failed_sha).state == "repaired"
    origin_row = database.execute(
        "SELECT state, correction_json FROM ci_merge_ledger "
        "WHERE project_key = ? AND merge_sha = ?",
        (REPAIR_PROJECT, failed_sha),
    ).fetchone()
    assert origin_row["state"] == "corrected"
    binding = json.loads(origin_row["correction_json"])
    assert binding["kind"] == "reviewer_ci_repair"
    assert binding["corrective_merge_sha"] == other_merge_sha
    assert "custody" not in binding
    corrective_row = database.execute(
        "SELECT state FROM ci_merge_ledger WHERE project_key = ? AND merge_sha = ?",
        (REPAIR_PROJECT, other_merge_sha),
    ).fetchone()
    assert corrective_row["state"] == "unresolved"


def test_record_ci_repair_merged_refuses_same_pr_different_failed_origin(
    tmp_path: Path,
) -> None:
    """Sharing the live custody's ``pr_number`` alone (a genuinely
    ``failed`` origin that is NOT the custody's own bound origin) is the
    real sidestep shape and still refuses, with zero writes."""

    (
        flow,
        database,
        _aggregate_branch,
        corrective_branch,
        _successor_sha,
        corrective_head,
        corrective_merge_sha,
        github,
    ) = _begin_custody(tmp_path)

    other_failed_origin = _sha40("a-different-failed-origin-600")
    _seed_ci_ledger_row(
        database,
        merge_sha=other_failed_origin,
        pr_number=600,
        candidate_sha=_sha40("a-different-failed-origin-600-candidate"),
        candidate_branch="feature/unrelated-failed-600",
        state="failed",
    )
    _prove_corrective_merged(
        flow,
        github,
        pr_number=101,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )
    before = _repair_dump(database)

    with pytest.raises(ValueError, match="custody"):
        flow.record_ci_repair_merged(
            REPAIR_PROJECT,
            failed_merge_sha=other_failed_origin,
            corrective_merge_sha=corrective_merge_sha,
            corrective_head=corrective_head,
            pr_number=101,
            branch=corrective_branch,
        )

    assert _repair_dump(database) == before


def test_record_ci_repair_merged_refuses_different_pr_same_origin(
    tmp_path: Path,
) -> None:
    """Sharing the live custody's origin alone (a different pull request
    naming the SAME bound ``unresolved_merge_sha``) is also a sidestep
    shape and refuses, with zero writes."""

    (
        flow,
        database,
        _aggregate_branch,
        _corrective_branch,
        successor_sha,
        _corrective_head,
        _corrective_merge_sha,
        github,
    ) = _begin_custody(tmp_path)

    other_pr = 700
    other_branch = "feature/other-corrective-700"
    other_head = _sha40("other-corrective-head-700")
    other_merge_sha = _sha40("other-corrective-merge-700")
    _prove_corrective_merged(
        flow,
        github,
        pr_number=other_pr,
        branch=other_branch,
        head_sha=other_head,
        merge_sha=other_merge_sha,
    )
    before = _repair_dump(database)

    with pytest.raises(ValueError, match="custody"):
        flow.record_ci_repair_merged(
            REPAIR_PROJECT,
            failed_merge_sha=successor_sha,
            corrective_merge_sha=other_merge_sha,
            corrective_head=other_head,
            pr_number=other_pr,
            branch=other_branch,
        )

    assert _repair_dump(database) == before


def test_record_ci_repair_merged_custody_path_refuses_when_origin_is_failed(
    tmp_path: Path,
) -> None:
    (
        flow,
        database,
        _aggregate_branch,
        corrective_branch,
        successor_sha,
        corrective_head,
        corrective_merge_sha,
        github,
    ) = _begin_custody(tmp_path)
    _prove_corrective_merged(
        flow,
        github,
        pr_number=101,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )
    # The CI adapter classifies the same terminal FAILED after custody
    # was already bound to it -- the live custody row still names this
    # exact (pr_number, unresolved_merge_sha) pair, so the custody branch
    # is taken, but ``bind_custody_repair_in`` itself refuses a ``failed``
    # origin (use the ordinary wake path for that shape instead).
    with database.transaction() as connection:
        connection.execute(
            "UPDATE ci_merge_ledger SET state = 'failed' "
            "WHERE project_key = ? AND merge_sha = ?",
            (REPAIR_PROJECT, successor_sha),
        )
    before = _repair_dump(database)

    with pytest.raises(ValueError, match="failed CI item"):
        flow.record_ci_repair_merged(
            REPAIR_PROJECT,
            failed_merge_sha=successor_sha,
            corrective_merge_sha=corrective_merge_sha,
            corrective_head=corrective_head,
            pr_number=101,
            branch=corrective_branch,
        )

    assert _repair_dump(database) == before


def test_record_ci_repair_merged_ordinary_path_refuses_unresolved_no_custody(
    tmp_path: Path,
) -> None:
    flow = _flow_over(tmp_path, _FakeKeychain())
    database = flow.database
    assert database is not None

    unresolved_sha = _sha40("unresolved-origin-400")
    _seed_ci_ledger_row(
        database,
        merge_sha=unresolved_sha,
        pr_number=400,
        candidate_sha=_sha40("unresolved-candidate-400"),
        candidate_branch="feature/unresolved-400",
        state="unresolved",
    )

    corrective_pr = 401
    corrective_branch = "feature/corrective-401"
    corrective_head = _sha40("corrective-head-401")
    corrective_merge_sha = _sha40("corrective-merge-401")
    github = _RepairFakeGithub()
    flow.reviews._github = github
    _prove_corrective_merged(
        flow,
        github,
        pr_number=corrective_pr,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )
    before = _repair_dump(database)

    with pytest.raises(ValueError, match="not a failed CI item"):
        flow.record_ci_repair_merged(
            REPAIR_PROJECT,
            failed_merge_sha=unresolved_sha,
            corrective_merge_sha=corrective_merge_sha,
            corrective_head=corrective_head,
            pr_number=corrective_pr,
            branch=corrective_branch,
        )

    assert _repair_dump(database) == before


# --- INFRA-375 pre-submission critique, finding B: the escalated-origin
# custody shape's own idempotence/interruption/ordering/identity cases,
# driven directly through ``MergeFlow.record_ci_repair_merged``.


def test_record_ci_repair_merged_escalated_origin_replay_is_a_zero_write_no_op(
    tmp_path: Path,
) -> None:
    (
        flow,
        database,
        _aggregate_branch,
        corrective_branch,
        origin_sha,
        corrective_head,
        corrective_merge_sha,
        github,
        founding_review_id,
        _lease_path,
        _correction_id,
    ) = _begin_escalated_custody(tmp_path)
    _prove_corrective_merged(
        flow,
        github,
        pr_number=201,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )

    first = flow.record_ci_repair_merged(
        REPAIR_PROJECT,
        failed_merge_sha=origin_sha,
        corrective_merge_sha=corrective_merge_sha,
        corrective_head=corrective_head,
        pr_number=201,
        branch=corrective_branch,
    )
    assert first.path == "custody"
    founder_row = database.execute(
        "SELECT state, merge_sha FROM reviews WHERE review_id = ?",
        (founding_review_id,),
    ).fetchone()
    assert founder_row["state"] == "merged"
    assert founder_row["merge_sha"] == origin_sha

    after_first = _escalated_repair_dump(database)

    second = flow.record_ci_repair_merged(
        REPAIR_PROJECT,
        failed_merge_sha=origin_sha,
        corrective_merge_sha=corrective_merge_sha,
        corrective_head=corrective_head,
        pr_number=201,
        branch=corrective_branch,
    )
    # Same receipt in every field EXCEPT ``custody_record.replayed`` --
    # correctly ``True`` on the second call's own zero-write replay
    # branch inside ``consume_landed_in`` (its own "already consumed"
    # read), ``False`` on the first call's fresh write.
    assert second.custody_record is not None
    assert first.custody_record is not None
    assert second.custody_record.replayed is True
    assert first.custody_record.replayed is False
    assert dataclasses.replace(second, custody_record=None) == dataclasses.replace(
        first, custody_record=None
    )
    assert dataclasses.replace(
        second.custody_record, replayed=False
    ) == dataclasses.replace(first.custody_record, replayed=False)
    after_second = _escalated_repair_dump(database)
    assert after_second == after_first


def test_record_ci_repair_merged_escalated_origin_interruption_before_commit(
    tmp_path: Path,
) -> None:
    (
        flow,
        database,
        _aggregate_branch,
        corrective_branch,
        origin_sha,
        corrective_head,
        corrective_merge_sha,
        github,
        founding_review_id,
        _lease_path,
        _correction_id,
    ) = _begin_escalated_custody(
        tmp_path, aggregate_pr_number=210, corrective_pr_number=211
    )
    _prove_corrective_merged(
        flow,
        github,
        pr_number=211,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )
    before = _escalated_repair_dump(database)

    real_consume = flow.custody.consume_landed_in

    def _boom(*args: Any, **kwargs: Any) -> Any:
        # The LAST write of the transaction (custody consumption) is
        # where the crash lands -- every earlier write in this same
        # transaction (ledger CAS, wake CAS, founder restoration) must
        # roll back with it.
        raise RuntimeError("simulated crash before commit")

    flow.custody.consume_landed_in = _boom  # type: ignore[method-assign]
    try:
        with pytest.raises(RuntimeError, match="simulated crash before commit"):
            flow.record_ci_repair_merged(
                REPAIR_PROJECT,
                failed_merge_sha=origin_sha,
                corrective_merge_sha=corrective_merge_sha,
                corrective_head=corrective_head,
                pr_number=211,
                branch=corrective_branch,
            )
    finally:
        flow.custody.consume_landed_in = real_consume  # type: ignore[method-assign]

    assert _escalated_repair_dump(database) == before

    receipt = flow.record_ci_repair_merged(
        REPAIR_PROJECT,
        failed_merge_sha=origin_sha,
        corrective_merge_sha=corrective_merge_sha,
        corrective_head=corrective_head,
        pr_number=211,
        branch=corrective_branch,
    )
    assert receipt.path == "custody"
    founder_row = database.execute(
        "SELECT state FROM reviews WHERE review_id = ?", (founding_review_id,)
    ).fetchone()
    assert founder_row["state"] == "merged"


# --- INFRA-375 correction 40365d03: reservation and real-checkout proof ----


def test_record_ci_repair_merged_escalated_origin_refuses_when_correction_is_reserved(
    tmp_path: Path,
) -> None:
    """A DIFFERENT replacement candidate durably reserved this EXACT
    correction (``lead_outbox.reserve_correction_binding_in``, the same
    entry point a real corrected-candidate submission uses, BEFORE its
    own manifest publication and writer handoff) before this escalated
    recovery ever ran. ``restore_escalated_ci_repair_founder_in`` must
    prove ``active_correction_reservation_in`` finds nothing before it
    writes -- here it finds the live reservation and the WHOLE recovery
    refuses with zero writes: the correction, the reservation, the
    review, the issue and the Fable lease are all left exactly as
    found. Replaying the same refused call changes nothing further."""

    (
        flow,
        database,
        _aggregate_branch,
        corrective_branch,
        origin_sha,
        corrective_head,
        corrective_merge_sha,
        github,
        founding_review_id,
        lease_path,
        correction_id,
    ) = _begin_escalated_custody(
        tmp_path, aggregate_pr_number=260, corrective_pr_number=261
    )
    _prove_corrective_merged(
        flow,
        github,
        pr_number=261,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )

    events = EventStore(database)
    outbox = LeadCorrectionOutbox(
        database=database,
        events=events,
        project_for_issue=lambda _issue_id: REPAIR_PROJECT,
    )
    correction = outbox.get(correction_id)
    replacement_sha = _sha40("replacement-candidate-260")
    binding = {
        "correctionId": correction.correction_id,
        "reviewedSha": correction.reviewed_sha,
        "payloadSha256": correction.payload_sha256,
        "projectKey": correction.project_key,
        "issueId": correction.issue_id,
        "branch": correction.branch,
        "replacementCandidateSha": replacement_sha,
    }
    with database.transaction() as connection:
        reservation = reserve_correction_binding_in(
            connection,
            events,
            binding=binding,
            candidate_sha=replacement_sha,
            replacement_event_id="evt-replacement-reservation-260",
            now=datetime.now(UTC),
        )
    assert reservation.replayed is False

    before = _escalated_repair_dump(database)

    for _ in range(2):
        with pytest.raises(ValueError, match="is reserved by replacement candidate"):
            flow.record_ci_repair_merged(
                REPAIR_PROJECT,
                failed_merge_sha=origin_sha,
                corrective_merge_sha=corrective_merge_sha,
                corrective_head=corrective_head,
                pr_number=261,
                branch=corrective_branch,
            )
        assert _escalated_repair_dump(database) == before

    founder_row = database.execute(
        "SELECT state, merge_sha FROM reviews WHERE review_id = ?",
        (founding_review_id,),
    ).fetchone()
    assert founder_row["state"] == "qa_rejected"
    assert founder_row["merge_sha"] == origin_sha
    lease_row = database.execute(
        "SELECT writer_role FROM worktree_leases WHERE path = ?",
        (str(lease_path),),
    ).fetchone()
    assert lease_row["writer_role"] == "builder"
    still_reserved = active_correction_reservation_in(
        database, project_key=REPAIR_PROJECT, correction_id=correction_id
    )
    assert still_reserved is not None
    assert still_reserved.candidate_sha == replacement_sha


def test_record_ci_repair_merged_escalated_origin_refuses_when_checkout_is_dirty(
    tmp_path: Path,
) -> None:
    """No reservation is active, but the Fable-owned checkout at the
    lease's REAL path carries uncommitted work -- Fable rework may
    already be under way. ``observe_clean`` (real ``git status
    --porcelain``) proves this and the whole recovery refuses with zero
    writes, exactly like the reservation case above. Replaying the
    refused call is equally a zero-write no-op."""

    (
        flow,
        database,
        _aggregate_branch,
        corrective_branch,
        origin_sha,
        corrective_head,
        corrective_merge_sha,
        github,
        founding_review_id,
        lease_path,
        _correction_id,
    ) = _begin_escalated_custody(
        tmp_path, aggregate_pr_number=262, corrective_pr_number=263
    )
    _prove_corrective_merged(
        flow,
        github,
        pr_number=263,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )

    (lease_path / "WIP.md").write_text("uncommitted rework", encoding="utf-8")

    before = _escalated_repair_dump(database)
    for _ in range(2):
        with pytest.raises(
            ValueError, match="escalated ci-repair recovery was refused"
        ):
            flow.record_ci_repair_merged(
                REPAIR_PROJECT,
                failed_merge_sha=origin_sha,
                corrective_merge_sha=corrective_merge_sha,
                corrective_head=corrective_head,
                pr_number=263,
                branch=corrective_branch,
            )
        assert _escalated_repair_dump(database) == before

    founder_row = database.execute(
        "SELECT state FROM reviews WHERE review_id = ?", (founding_review_id,)
    ).fetchone()
    assert founder_row["state"] == "qa_rejected"
    lease_row = database.execute(
        "SELECT writer_role FROM worktree_leases WHERE path = ?",
        (str(lease_path),),
    ).fetchone()
    assert lease_row["writer_role"] == "builder"
    # The dirty file is real, uncommitted evidence -- never cleaned up by
    # a refused recovery.
    assert (lease_path / "WIP.md").exists()


def test_record_ci_repair_merged_escalated_origin_refuses_when_checkout_head_moved(
    tmp_path: Path,
) -> None:
    """No reservation is active and the tree is clean, but the
    Fable-owned checkout's REAL HEAD has moved past the original
    candidate -- Fable committed rework of its own. ``observe_head``
    (real ``git rev-parse HEAD``) proves this and the whole recovery
    refuses with zero writes; replay is equally a zero-write no-op."""

    (
        flow,
        database,
        _aggregate_branch,
        corrective_branch,
        origin_sha,
        corrective_head,
        corrective_merge_sha,
        github,
        founding_review_id,
        lease_path,
        _correction_id,
    ) = _begin_escalated_custody(
        tmp_path, aggregate_pr_number=264, corrective_pr_number=265
    )
    _prove_corrective_merged(
        flow,
        github,
        pr_number=265,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )

    moved_head = _real_commit(lease_path, message="fable rework in progress")
    assert moved_head != _run_git(("rev-parse", "HEAD~1"), lease_path)

    before = _escalated_repair_dump(database)
    for _ in range(2):
        with pytest.raises(
            ValueError, match="escalated ci-repair recovery was refused"
        ):
            flow.record_ci_repair_merged(
                REPAIR_PROJECT,
                failed_merge_sha=origin_sha,
                corrective_merge_sha=corrective_merge_sha,
                corrective_head=corrective_head,
                pr_number=265,
                branch=corrective_branch,
            )
        assert _escalated_repair_dump(database) == before

    founder_row = database.execute(
        "SELECT state FROM reviews WHERE review_id = ?", (founding_review_id,)
    ).fetchone()
    assert founder_row["state"] == "qa_rejected"
    lease_row = database.execute(
        "SELECT writer_role FROM worktree_leases WHERE path = ?",
        (str(lease_path),),
    ).fetchone()
    assert lease_row["writer_role"] == "builder"
    assert _run_git(("rev-parse", "HEAD"), lease_path) == moved_head


def test_record_ci_repair_merged_escalation_first_then_landing_converges(
    tmp_path: Path,
) -> None:
    """Ordering (a): the escalation is already durable BEFORE the
    corrective lands -- the shape ``_begin_escalated_custody`` always
    builds -- converges on the ordinary custody success."""

    (
        flow,
        _database,
        _aggregate_branch,
        corrective_branch,
        origin_sha,
        corrective_head,
        corrective_merge_sha,
        github,
        _founding_review_id,
        _lease_path,
        _correction_id,
    ) = _begin_escalated_custody(
        tmp_path, aggregate_pr_number=220, corrective_pr_number=221
    )
    _prove_corrective_merged(
        flow,
        github,
        pr_number=221,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )

    receipt = flow.record_ci_repair_merged(
        REPAIR_PROJECT,
        failed_merge_sha=origin_sha,
        corrective_merge_sha=corrective_merge_sha,
        corrective_head=corrective_head,
        pr_number=221,
        branch=corrective_branch,
    )
    assert receipt.path == "custody"
    assert receipt.custody_record is not None
    assert receipt.custody_record.state == "consumed"


def test_record_ci_repair_merged_escalated_origin_converges_on_a_two_runtime_flow(
    tmp_path: Path,
) -> None:
    """INFRA-393 critique C1: the escalated-origin landing calls the
    CONNECTION-first ``mark_ci_repair_escalated_wake_recovered_in``
    inside ``record_ci_repair_merged``'s one transaction. With a second
    project on claude-code, ``flow.merger`` is the multi-runtime router
    -- which must route that call by its ``project_key`` argument to
    the Codex stack, exactly as the single-runtime flow above does."""

    from hermes_orchestrator.codex_merger import CodexMerger
    from hermes_orchestrator.merge_flow import RoutedChannels

    (
        flow,
        database,
        _aggregate_branch,
        corrective_branch,
        origin_sha,
        corrective_head,
        corrective_merge_sha,
        github,
        _founding_review_id,
        _lease_path,
        _correction_id,
    ) = _begin_escalated_custody(
        tmp_path, aggregate_pr_number=230, corrective_pr_number=231, two_runtime=True
    )
    assert isinstance(flow.merger, RoutedChannels)
    codex_store = flow.merger._channels_for(REPAIR_PROJECT)
    claude_store = flow.merger._channels_for("claude-proj")
    assert isinstance(codex_store, CodexMerger)
    served: list[str] = []
    for label, store in (("codex", codex_store), ("claude", claude_store)):
        original = store.mark_ci_repair_escalated_wake_recovered_in

        def _recorded(
            *args: Any, _label: str = label, _original: Any = original, **kwargs: Any
        ) -> Any:
            served.append(_label)
            return _original(*args, **kwargs)

        store.mark_ci_repair_escalated_wake_recovered_in = _recorded
    _prove_corrective_merged(
        flow,
        github,
        pr_number=231,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )

    receipt = flow.record_ci_repair_merged(
        REPAIR_PROJECT,
        failed_merge_sha=origin_sha,
        corrective_merge_sha=corrective_merge_sha,
        corrective_head=corrective_head,
        pr_number=231,
        branch=corrective_branch,
    )

    assert receipt.path == "custody"
    assert receipt.custody_record is not None
    assert receipt.custody_record.state == "consumed"
    assert served == ["codex"]
    assert database.scalar(
        "SELECT state FROM ci_repair_wakes WHERE project_key = ? AND merge_sha = ?",
        (REPAIR_PROJECT, origin_sha),
    ) == "repaired"
    assert database.scalar(
        "SELECT COUNT(*) FROM ci_repair_wakes WHERE project_key = 'claude-proj'"
    ) == 0


def test_record_ci_repair_merged_repair_first_then_late_escalate_refuses(
    tmp_path: Path,
) -> None:
    """Ordering (b): an ORDINARY landing on a failed, NEVER-escalated
    origin corrects the ledger through the failed_wake path; escalating
    that same origin AFTERWARD refuses (its ledger row is no longer
    'failed') with zero writes -- ``escalate_ci_failure_in``'s own
    identity check (reviews.py ~9788-9797)."""

    flow = _flow_over(tmp_path, _FakeKeychain())
    database = flow.database
    assert database is not None

    origin_sha = _sha40("repair-first-origin-230")
    origin_candidate_sha = _sha40(f"{origin_sha}-candidate")
    _seed_ci_ledger_row(
        database,
        merge_sha=origin_sha,
        pr_number=230,
        candidate_sha=origin_candidate_sha,
        candidate_branch="feature/repair-first-230",
        state="failed",
    )
    with database.transaction() as connection:
        # A stored CircleCI failure packet -- ``escalate_ci_failure_in``
        # checks this BEFORE the ledger state itself, so the test's own
        # "not a failed CI item" assertion below actually reaches that
        # check rather than refusing earlier on a missing packet.
        connection.execute(
            "UPDATE ci_merge_ledger SET packet_json = ? WHERE "
            "project_key = ? AND merge_sha = ?",
            (
                json.dumps(
                    {
                        "severity": "critical",
                        "repository": REPAIR_REPOSITORY,
                        "branch": "feature/repair-first-230",
                        "pr_number": 230,
                        "reviewed_sha": origin_candidate_sha,
                        "evidence": "job a",
                        "acceptance_criterion": "CI green",
                        "required_correction": "fix the build",
                        "required_tests": ["pytest -q"],
                    }
                ),
                REPAIR_PROJECT,
                origin_sha,
            ),
        )
        connection.execute(
            "INSERT INTO ci_repair_wakes(project_key, merge_sha, "
            "repository, pr_number, candidate_branch, candidate_sha, "
            "packet_json, state, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, '{}', 'pending', ?, ?)",
            (
                REPAIR_PROJECT,
                origin_sha,
                REPAIR_REPOSITORY,
                230,
                "feature/repair-first-230",
                origin_candidate_sha,
                _REPAIR_STAMP,
                _REPAIR_STAMP,
            ),
        )

    corrective_pr = 231
    corrective_branch = "feature/repair-first-corrective-231"
    corrective_head = _sha40("repair-first-corrective-head-231")
    corrective_merge_sha = _sha40("repair-first-corrective-merge-231")
    github = _RepairFakeGithub()
    flow.reviews._github = github
    _prove_corrective_merged(
        flow,
        github,
        pr_number=corrective_pr,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )

    receipt = flow.record_ci_repair_merged(
        REPAIR_PROJECT,
        failed_merge_sha=origin_sha,
        corrective_merge_sha=corrective_merge_sha,
        corrective_head=corrective_head,
        pr_number=corrective_pr,
        branch=corrective_branch,
    )
    assert receipt.path == "failed_wake"
    ledger_row = database.execute(
        "SELECT state FROM ci_merge_ledger WHERE project_key = ? AND "
        "merge_sha = ?",
        (REPAIR_PROJECT, origin_sha),
    ).fetchone()
    assert ledger_row["state"] == "corrected"

    before = _repair_dump(database)
    with (
        pytest.raises(ValueError, match="not a failed CI item"),
        database.transaction() as connection,
    ):
        flow.reviews.escalate_ci_failure_in(
            connection, REPAIR_PROJECT, origin_sha, reason="too late"
        )
    assert _repair_dump(database) == before


@pytest.mark.parametrize(
    "field, value",
    [
        ("failed_merge_sha", _sha40("wrong-origin-drift")),
        ("corrective_merge_sha", _sha40("wrong-corrective-merge-drift")),
        ("corrective_head", _sha40("wrong-corrective-head-drift")),
        ("pr_number", 9999),
        ("branch", "feature/wrong-branch-drift"),
    ],
)
def test_record_ci_repair_merged_escalated_origin_drift_after_success_refuses(
    tmp_path: Path, field: str, value: Any
) -> None:
    """Finding B(4): after a successful escalated-origin landing, varying
    any ONE identity on a replay call refuses typed with zero writes --
    never silently reinterpreted as a fresh call or a replay."""

    (
        flow,
        database,
        _aggregate_branch,
        corrective_branch,
        origin_sha,
        corrective_head,
        corrective_merge_sha,
        github,
        _founding_review_id,
        _lease_path,
        _correction_id,
    ) = _begin_escalated_custody(
        tmp_path, aggregate_pr_number=240, corrective_pr_number=241
    )
    _prove_corrective_merged(
        flow,
        github,
        pr_number=241,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )
    receipt = flow.record_ci_repair_merged(
        REPAIR_PROJECT,
        failed_merge_sha=origin_sha,
        corrective_merge_sha=corrective_merge_sha,
        corrective_head=corrective_head,
        pr_number=241,
        branch=corrective_branch,
    )
    assert receipt.path == "custody"
    before = _escalated_repair_dump(database)

    kwargs: dict[str, Any] = {
        "failed_merge_sha": origin_sha,
        "corrective_merge_sha": corrective_merge_sha,
        "corrective_head": corrective_head,
        "pr_number": 241,
        "branch": corrective_branch,
    }
    kwargs[field] = value
    # A drifted corrective identity (sha/head/pr/branch) fails proof
    # before the transaction opens at all (``prove_reviewer_repair_merge``
    # / malformed sha); a drifted origin sha instead reaches the ordinary
    # typed ledger refusal. Either way: some exception, zero writes.
    with pytest.raises((ValueError, GitHubError)):
        flow.record_ci_repair_merged(REPAIR_PROJECT, **kwargs)
    assert _escalated_repair_dump(database) == before


# --- INFRA-375 pre-submission critique, finding E: only "no custody to
# replay against" may be absorbed by the replay check; any other typed
# custody refusal (e.g. an ambiguous consumed history) must propagate.


def test_record_ci_repair_merged_replay_propagates_a_non_no_custody_refusal(
    tmp_path: Path,
) -> None:
    (
        flow,
        database,
        _aggregate_branch,
        corrective_branch,
        origin_sha,
        corrective_head,
        corrective_merge_sha,
        github,
        _founding_review_id,
        _lease_path,
        _correction_id,
    ) = _begin_escalated_custody(
        tmp_path, aggregate_pr_number=250, corrective_pr_number=251
    )
    _prove_corrective_merged(
        flow,
        github,
        pr_number=251,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )
    receipt = flow.record_ci_repair_merged(
        REPAIR_PROJECT,
        failed_merge_sha=origin_sha,
        corrective_merge_sha=corrective_merge_sha,
        corrective_head=corrective_head,
        pr_number=251,
        branch=corrective_branch,
    )
    assert receipt.path == "custody"

    # A second, AMBIGUOUS ``consumed`` custody row for the exact same
    # replay identity (project, pr_number, merge_sha) -- constructed
    # directly since ``consume_landed_in`` itself can never durably
    # produce two through its own CAS. This is exactly the
    # ``CODE_CONSUME_CONFLICT`` shape ``consume_landed_in`` refuses on
    # when more than one ``consumed`` row matches a replay's identity.
    with database.transaction() as connection:
        original = connection.execute(
            "SELECT * FROM ci_repair_custody WHERE project_key = ? AND "
            "pr_number = ?",
            (REPAIR_PROJECT, 251),
        ).fetchone()
        assert original is not None
        # ``original`` is a ``sqlite3.Row``, not a real mapping: it has
        # no ``__contains__`` and iterating it yields VALUES, not keys,
        # so ``.keys()`` is required here, not the plain-dict shortcut.
        columns = [key for key in original.keys() if key != "custody_id"]  # noqa: SIM118
        placeholders = ", ".join("?" for _ in columns)
        column_list = ", ".join(columns)
        connection.execute(
            f"INSERT INTO ci_repair_custody(custody_id, {column_list}) "
            f"VALUES (?, {placeholders})",
            ("duplicate-consumed-id", *[original[c] for c in columns]),
        )

    before = _escalated_repair_dump(database)
    with pytest.raises(CiRepairCustodyRefused) as excinfo:
        flow.record_ci_repair_merged(
            REPAIR_PROJECT,
            failed_merge_sha=origin_sha,
            corrective_merge_sha=corrective_merge_sha,
            corrective_head=corrective_head,
            pr_number=251,
            branch=corrective_branch,
        )
    assert excinfo.value.code == CODE_CONSUME_CONFLICT
    assert _escalated_repair_dump(database) == before


# --- Sol correction 92680fed: one fenced custody transition -----------


def test_record_ci_repair_merged_escalated_origin_fences_writer_transfer_against_a_racing_submission(  # noqa: E501
    tmp_path: Path,
) -> None:
    """Sol correction 92680fed: the no-rework proof and the writer
    transfer are one fenced custody transition, not a snapshot proof
    followed by a later, unguarded hand-over. Paused exactly after the
    fence CAS (fable -> sol) but before the checkout is observed, a
    competing submission's own ``WorktreeLeases.transfer_writer`` --
    the SAME supported writer path ``CandidateEmitter.emit`` composes
    through its ``lease_transfer`` port -- races in over a SECOND
    connection to the same sqlite file, exactly as a real second
    process submitting a fresh candidate for this issue would.

    Sqlite's own write lock (this recovery's ``BEGIN IMMEDIATE``, held
    since ``record_ci_repair_merged`` opened its transaction) means the
    racing submission's own CAS can only run once this transaction
    resolves. The checkout stays clean throughout, so recovery commits
    first; the racing submission -- unblocked only after that commit --
    then reads Sol custody already in place and refuses typed. Exactly
    one side wins, and no double writer-transfer or duplicate custody
    effect exists in the durable history either way."""

    (
        flow,
        database,
        _aggregate_branch,
        corrective_branch,
        origin_sha,
        corrective_head,
        corrective_merge_sha,
        github,
        founding_review_id,
        lease_path,
        _correction_id,
    ) = _begin_escalated_custody(
        tmp_path, aggregate_pr_number=270, corrective_pr_number=271
    )
    _prove_corrective_merged(
        flow,
        github,
        pr_number=271,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )
    expected_candidate_sha = _run_git(("rev-parse", "HEAD"), lease_path)

    lease_id = str(
        database.execute(
            "SELECT lease_id FROM worktree_leases WHERE path = ?",
            (str(lease_path),),
        ).fetchone()["lease_id"]
    )
    database_path = database.path
    racer_candidate_sha = _sha40("racing-submission-270")

    fenced = threading.Event()
    racer_started = threading.Event()
    racer_result: dict[str, Any] = {}
    real_observe_head = flow.reviews.observe_head

    def _paused_observe_head(path: Path) -> str | None:
        fenced.set()
        # Give the racer a genuine window to issue its own ``BEGIN
        # IMMEDIATE`` and enter sqlite's busy-wait against the lock
        # this transaction is still holding -- not a retry loop, a
        # one-shot handoff to a thread already signaled ready.
        racer_started.wait(timeout=5.0)
        time.sleep(0.2)
        return real_observe_head(path)

    def _race() -> None:
        # A sqlite connection is thread-affine (INFRA-359 correction
        # 9ed4d43f's own same-thread guard), so the second, independent
        # connection to the SAME file is opened HERE, on this thread --
        # exactly as a real second process's own connection would be.
        second_database = Database.open(database_path)
        second_leases = WorktreeLeases(second_database, EventStore(second_database))
        fenced.wait(timeout=5.0)
        racer_started.set()
        try:
            second_leases.transfer_writer(
                lease_id,
                expected_writer_role="fable",
                expected_writer_ref=None,
                to_writer_role="sol",
                to_writer_ref="thread-racer:1",
                observed_head=racer_candidate_sha,
                tree_clean=True,
                submitted_candidate_sha=racer_candidate_sha,
            )
            racer_result["outcome"] = "won"
        except Exception as error:  # captured for assertion below
            racer_result["outcome"] = "refused"
            racer_result["error"] = error

    racer = threading.Thread(target=_race)
    flow.reviews.observe_head = _paused_observe_head  # type: ignore[method-assign]
    try:
        racer.start()
        receipt = flow.record_ci_repair_merged(
            REPAIR_PROJECT,
            failed_merge_sha=origin_sha,
            corrective_merge_sha=corrective_merge_sha,
            corrective_head=corrective_head,
            pr_number=271,
            branch=corrective_branch,
        )
    finally:
        flow.reviews.observe_head = real_observe_head  # type: ignore[method-assign]
        racer.join(timeout=5.0)

    assert not racer.is_alive()
    assert receipt.path == "custody"
    founder_row = database.execute(
        "SELECT state, merge_sha FROM reviews WHERE review_id = ?",
        (founding_review_id,),
    ).fetchone()
    assert founder_row["state"] == "merged"
    assert founder_row["merge_sha"] == origin_sha
    lease_row = database.execute(
        "SELECT writer_role, submitted_candidate_sha, writer_generation "
        "FROM worktree_leases WHERE lease_id = ?",
        (lease_id,),
    ).fetchone()
    assert lease_row["writer_role"] == "reviewer"
    assert lease_row["submitted_candidate_sha"] == expected_candidate_sha
    # Exactly one writer transfer landed durably -- the fence's, never
    # the racer's on top of it (leases register at generation 1).
    assert lease_row["writer_generation"] == 2
    transfers = database.execute(
        "SELECT COUNT(*) FROM events WHERE event_type = "
        "'worktree.writer_transferred' AND aggregate_id = ?",
        (lease_id,),
    ).fetchone()[0]
    assert transfers == 1

    assert racer_result["outcome"] == "refused"
    assert isinstance(racer_result["error"], CleanupBlocked)
    assert "not the expected 'fable'" in str(racer_result["error"])


def test_record_ci_repair_merged_escalated_origin_refuses_a_raw_write_between_fence_and_observation(  # noqa: E501
    tmp_path: Path,
) -> None:
    """Sol correction 92680fed: even with no active reservation and no
    competing sqlite writer, a RAW filesystem mutation landing in the
    exact window between the fence CAS and the checkout observation --
    Fable still actively writing to what is, for one moment, a
    Sol-owned-but-unobserved lease -- must still be caught. The
    checkout starts genuinely clean; a file is written into it from
    inside the ``observe_head`` seam itself, i.e. strictly AFTER the
    fence CAS and strictly BEFORE the real observation reads it.
    Recovery refuses with zero durable writes and Fable custody
    retained -- the fence CAS itself unwinds with everything else."""

    (
        flow,
        database,
        _aggregate_branch,
        corrective_branch,
        origin_sha,
        corrective_head,
        corrective_merge_sha,
        github,
        founding_review_id,
        lease_path,
        correction_id,
    ) = _begin_escalated_custody(
        tmp_path, aggregate_pr_number=272, corrective_pr_number=273
    )
    _prove_corrective_merged(
        flow,
        github,
        pr_number=273,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )

    before = _escalated_repair_dump(database)
    real_observe_head = flow.reviews.observe_head

    def _dirtying_observe_head(path: Path) -> str | None:
        (lease_path / "WIP.md").write_text("fable still writing", encoding="utf-8")
        return real_observe_head(path)

    flow.reviews.observe_head = _dirtying_observe_head  # type: ignore[method-assign]
    try:
        for _ in range(2):
            with pytest.raises(
                ValueError, match="escalated ci-repair recovery was refused"
            ):
                flow.record_ci_repair_merged(
                    REPAIR_PROJECT,
                    failed_merge_sha=origin_sha,
                    corrective_merge_sha=corrective_merge_sha,
                    corrective_head=corrective_head,
                    pr_number=273,
                    branch=corrective_branch,
                )
    finally:
        flow.reviews.observe_head = real_observe_head  # type: ignore[method-assign]

    assert _escalated_repair_dump(database) == before
    founder_row = database.execute(
        "SELECT state FROM reviews WHERE review_id = ?", (founding_review_id,)
    ).fetchone()
    assert founder_row["state"] == "qa_rejected"
    lease_row = database.execute(
        "SELECT writer_role, writer_generation FROM worktree_leases "
        "WHERE path = ?",
        (str(lease_path),),
    ).fetchone()
    assert lease_row["writer_role"] == "builder"
    # Unchanged from registration -- the fence CAS rolled back with
    # everything else, never landing durably.
    assert lease_row["writer_generation"] == 1
    # The dirty file is real, uncommitted evidence -- never cleaned up
    # by a refused recovery.
    assert (lease_path / "WIP.md").exists()
    still_pending = database.execute(
        "SELECT state FROM lead_corrections WHERE correction_id = ?",
        (correction_id,),
    ).fetchone()
    assert still_pending["state"] == "pending"
    assert (
        active_correction_reservation_in(
            database, project_key=REPAIR_PROJECT, correction_id=correction_id
        )
        is None
    )


# --- INFRA-375 correction f7b36ebc: a lease CAS alone never stops a ---
# --- live Fable process from writing -- real exclusion (a provably ----
# --- stopped incumbent, or a durable relinquishment) is required -----
# --- before the fence, and a final re-check closes the residual ------
# --- window up to this transaction's own commit. -----------------------


def _seed_live_fable_seat(
    database: Database,
    events: EventStore,
    *,
    project_key: str,
    issue_id: str,
    cell_id: str,
    session_id: str,
) -> None:
    """A live development cell/worker-binding for ``issue_id`` -- the
    exact durable chain (``work_claims`` -> ``project_cells`` ->
    ``worker_bindings``) ``ReviewService._fable_writer_live_seat_in``
    proves before it will treat the incumbent Fable writer as provably
    stopped."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, state, "
            "profile_alias, session_id, created_at, updated_at) "
            "VALUES (?, ?, 'active', 'max-a', ?, ?, ?)",
            (cell_id, project_key, session_id, _REPAIR_STAMP, _REPAIR_STAMP),
        )
    WorkClaims(database, events=events).open(
        project_key=project_key,
        issue_id=issue_id,
        cell_id=cell_id,
        role="development",
    )
    WorkerBindings(database, events=events).bind(
        cell_id=cell_id, session_id=session_id, profile_alias="max-a"
    )


def test_record_ci_repair_merged_escalated_origin_refuses_fable_writer_live_before_observing(  # noqa: E501
    tmp_path: Path,
) -> None:
    """INFRA-375 correction f7b36ebc, exclusion rule (a): a live
    seat/worker binding for the issue's development work (the durable
    chain ``work_claims`` -> ``project_cells`` -> ``worker_bindings``)
    means the incumbent Fable writer is NOT provably stopped and no
    durable relinquishment exists either. Recovery refuses typed
    ``fable_writer_live`` BEFORE ``observe_head``/``observe_clean`` ever
    run -- the fence CAS never runs either, so the Fable-owned lease is
    completely untouched -- and journals exactly ONE durable quiesce
    request, addressed to the live seat, deduplicated by
    ``(lease_id, writer_generation)``: a replayed refusal adds none."""

    (
        flow,
        database,
        _aggregate_branch,
        corrective_branch,
        origin_sha,
        corrective_head,
        corrective_merge_sha,
        github,
        founding_review_id,
        lease_path,
        correction_id,
    ) = _begin_escalated_custody(
        tmp_path, aggregate_pr_number=280, corrective_pr_number=281
    )
    _prove_corrective_merged(
        flow,
        github,
        pr_number=281,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )
    issue_id = "ENG-280"
    cell_id = "cell-live-280"
    session_id = "77777777-7777-4777-8777-777777777777"
    _seed_live_fable_seat(
        database,
        EventStore(database),
        project_key=REPAIR_PROJECT,
        issue_id=issue_id,
        cell_id=cell_id,
        session_id=session_id,
    )
    flow.reviews.control_operations = ControlOperations(
        database, events=EventStore(database)
    )
    lease_id = str(
        database.execute(
            "SELECT lease_id FROM worktree_leases WHERE path = ?",
            (str(lease_path),),
        ).fetchone()["lease_id"]
    )

    before = _escalated_repair_dump(database)

    def _unreached(path: Path) -> Any:
        raise AssertionError(
            "observe_head/observe_clean must not run while the writer "
            "is provably live"
        )

    flow.reviews.observe_head = _unreached  # type: ignore[method-assign]
    flow.reviews.observe_clean = _unreached  # type: ignore[method-assign]
    try:
        for _ in range(2):
            with pytest.raises(ValueError, match="fable_writer_live"):
                flow.record_ci_repair_merged(
                    REPAIR_PROJECT,
                    failed_merge_sha=origin_sha,
                    corrective_merge_sha=corrective_merge_sha,
                    corrective_head=corrective_head,
                    pr_number=281,
                    branch=corrective_branch,
                )
    finally:
        del flow.reviews.observe_head
        del flow.reviews.observe_clean

    # Zero RECOVERY writes on every table the recovery itself could
    # touch -- the only durable change anywhere is the ONE quiesce
    # control operation and its own journal entry (asserted below),
    # never a duplicate for the replay.
    after = _escalated_repair_dump(database)
    before_recovery_tables = {k: v for k, v in before.items() if k != "event_count"}
    after_recovery_tables = {k: v for k, v in after.items() if k != "event_count"}
    assert after_recovery_tables == before_recovery_tables
    assert after["event_count"] == before["event_count"] + 1
    founder_row = database.execute(
        "SELECT state FROM reviews WHERE review_id = ?", (founding_review_id,)
    ).fetchone()
    assert founder_row["state"] == "qa_rejected"
    lease_row = database.execute(
        "SELECT writer_role, writer_generation FROM worktree_leases "
        "WHERE lease_id = ?",
        (lease_id,),
    ).fetchone()
    assert lease_row["writer_role"] == "builder"
    assert lease_row["writer_generation"] == 1
    still_pending = database.execute(
        "SELECT state FROM lead_corrections WHERE correction_id = ?",
        (correction_id,),
    ).fetchone()
    assert still_pending["state"] == "pending"

    ops = database.execute(
        "SELECT kind, project_key, cell_id, session_id, dedup_key, "
        "state, result_json FROM control_operations"
    ).fetchall()
    assert len(ops) == 1
    op = ops[0]
    assert op["kind"] == "worktree.writer_quiesce_requested"
    assert op["project_key"] == REPAIR_PROJECT
    assert op["cell_id"] == cell_id
    assert op["session_id"] == session_id
    # INFRA-375 packet 4: the dedup key now also names the addressed
    # SESSION -- a rotated seat's retry must publish its OWN request
    # rather than deduplicate against one addressed to a retired
    # session (see the dedicated rotation test below).
    assert (
        op["dedup_key"]
        == f"worktree.writer_quiesce_requested:{lease_id}:1:{session_id}"
    )
    assert op["state"] == "published"
    result = json.loads(op["result_json"])
    assert result["lease_id"] == lease_id
    assert result["writer_generation"] == 1
    assert result["requested_command"] == {
        "intent": "relinquish_worktree_writer",
        "lease_id": lease_id,
        "writer_generation": 1,
        "session_id": session_id,
    }


def test_record_ci_repair_merged_quiesce_request_follows_a_rotated_seat(
    tmp_path: Path,
) -> None:
    """INFRA-375 packet 4 (Sol correction 558fe7f6): the Fable seat
    rotates to a NEW session (B) on the SAME cell -- an ordinary
    ``WorkerBindings.swap`` -- while the worktree lease's own
    ``writer_generation`` is entirely untouched (rotation and the
    lease's generation are different counters). Session A's own
    quiesce request is already durably ``published`` and
    unacknowledged when the retry observes B: dedup must not silently
    match A's request, B must receive its OWN actionable request, A's
    now-obsolete request must be superseded (never left live for a
    session that can no longer act on it), and a further exact replay
    for B must write no second event or duplicate published row."""

    (
        flow,
        database,
        _aggregate_branch,
        corrective_branch,
        origin_sha,
        corrective_head,
        corrective_merge_sha,
        github,
        _founding_review_id,
        lease_path,
        _correction_id,
    ) = _begin_escalated_custody(
        tmp_path, aggregate_pr_number=290, corrective_pr_number=291
    )
    _prove_corrective_merged(
        flow,
        github,
        pr_number=291,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )
    issue_id = "ENG-290"
    cell_id = "cell-live-290"
    session_a = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    session_b = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    events = EventStore(database)
    _seed_live_fable_seat(
        database,
        events,
        project_key=REPAIR_PROJECT,
        issue_id=issue_id,
        cell_id=cell_id,
        session_id=session_a,
    )
    flow.reviews.control_operations = ControlOperations(database, events=events)
    lease_id = str(
        database.execute(
            "SELECT lease_id FROM worktree_leases WHERE path = ?",
            (str(lease_path),),
        ).fetchone()["lease_id"]
    )

    def _unreached(path: Path) -> Any:
        raise AssertionError(
            "observe_head/observe_clean must not run while the writer "
            "is provably live"
        )

    flow.reviews.observe_head = _unreached  # type: ignore[method-assign]
    flow.reviews.observe_clean = _unreached  # type: ignore[method-assign]
    try:
        with pytest.raises(ValueError, match="fable_writer_live"):
            flow.record_ci_repair_merged(
                REPAIR_PROJECT,
                failed_merge_sha=origin_sha,
                corrective_merge_sha=corrective_merge_sha,
                corrective_head=corrective_head,
                pr_number=291,
                branch=corrective_branch,
            )
        session_a_ops = database.execute(
            "SELECT session_id, state, dedup_key FROM control_operations "
            "WHERE kind = 'worktree.writer_quiesce_requested'"
        ).fetchall()
        assert [tuple(row) for row in session_a_ops] == [
            (
                session_a,
                "published",
                f"worktree.writer_quiesce_requested:{lease_id}:1:{session_a}",
            )
        ]
        lease_row = database.execute(
            "SELECT writer_generation FROM worktree_leases WHERE "
            "lease_id = ?",
            (lease_id,),
        ).fetchone()
        assert lease_row["writer_generation"] == 1

        # The seat rotates: cell ``cell-live-290`` swaps to a fresh
        # worker generation addressed by a NEW session, with no change
        # at all to the worktree lease's own writer_generation.
        WorkerBindings(database, events=events).swap(
            cell_id=cell_id,
            expected_session_id=session_a,
            session_id=session_b,
            profile_alias="max-a",
            reason="fable seat rotated",
        )
        with database.transaction() as connection:
            connection.execute(
                "UPDATE project_cells SET session_id = ? WHERE cell_id = ?",
                (session_b, cell_id),
            )
        lease_row = database.execute(
            "SELECT writer_generation FROM worktree_leases WHERE "
            "lease_id = ?",
            (lease_id,),
        ).fetchone()
        assert lease_row["writer_generation"] == 1

        events_before_retry = int(
            database.scalar(
                "SELECT COUNT(*) FROM events WHERE event_type = "
                "'control_operation.published'"
            )
        )
        with pytest.raises(ValueError, match="fable_writer_live"):
            flow.record_ci_repair_merged(
                REPAIR_PROJECT,
                failed_merge_sha=origin_sha,
                corrective_merge_sha=corrective_merge_sha,
                corrective_head=corrective_head,
                pr_number=291,
                branch=corrective_branch,
            )
        events_after_retry = int(
            database.scalar(
                "SELECT COUNT(*) FROM events WHERE event_type = "
                "'control_operation.published'"
            )
        )
        assert events_after_retry == events_before_retry + 1

        ops_after_rotation = {
            str(row["session_id"]): (row["state"], row["dedup_key"])
            for row in database.execute(
                "SELECT session_id, state, dedup_key FROM "
                "control_operations WHERE kind = "
                "'worktree.writer_quiesce_requested'"
            ).fetchall()
        }
        assert ops_after_rotation[session_a][0] == "superseded"
        assert ops_after_rotation[session_b] == (
            "published",
            f"worktree.writer_quiesce_requested:{lease_id}:1:{session_b}",
        )
        published = [
            str(row["session_id"])
            for row in database.execute(
                "SELECT session_id FROM control_operations WHERE kind = "
                "'worktree.writer_quiesce_requested' AND state = "
                "'published'"
            ).fetchall()
        ]
        assert published == [session_b]

        # Exact replay for the ROTATED session B: zero new events, no
        # second published row, A stays superseded (never resurrected).
        events_before_replay = events_after_retry
        with pytest.raises(ValueError, match="fable_writer_live"):
            flow.record_ci_repair_merged(
                REPAIR_PROJECT,
                failed_merge_sha=origin_sha,
                corrective_merge_sha=corrective_merge_sha,
                corrective_head=corrective_head,
                pr_number=291,
                branch=corrective_branch,
            )
        events_after_replay = int(
            database.scalar(
                "SELECT COUNT(*) FROM events WHERE event_type = "
                "'control_operation.published'"
            )
        )
        assert events_after_replay == events_before_replay
        ops_after_replay = {
            str(row["session_id"]): row["state"]
            for row in database.execute(
                "SELECT session_id, state FROM control_operations WHERE "
                "kind = 'worktree.writer_quiesce_requested'"
            ).fetchall()
        }
        assert ops_after_replay == {session_a: "superseded", session_b: "published"}
    finally:
        del flow.reviews.observe_head
        del flow.reviews.observe_clean


def test_record_ci_repair_merged_quiesce_supersession_is_scoped_to_the_lease(
    tmp_path: Path,
) -> None:
    """INFRA-375 correction 558fe7f6 (finding F6): the pre-fix code
    superseded every still-``published`` ``worktree.writer_quiesce_
    requested`` row for the obsolete SESSION alone
    (``supersede_published(kind=..., session_id=...)``), with no
    lease/generation scope at all, and in a transaction separate from
    the record it made way for. A session that happens to ALSO hold a
    live, unrelated quiesce request for a DIFFERENT lease must keep
    it, and repeated retries observing the same rotated session must
    converge on exactly ONE published request for it -- never a
    duplicate -- because the whole supersede-then-record sequence now
    commits atomically on one connection."""

    (
        flow,
        database,
        _aggregate_branch,
        corrective_branch,
        origin_sha,
        corrective_head,
        corrective_merge_sha,
        github,
        _founding_review_id,
        lease_path,
        _correction_id,
    ) = _begin_escalated_custody(
        tmp_path, aggregate_pr_number=295, corrective_pr_number=296
    )
    _prove_corrective_merged(
        flow,
        github,
        pr_number=296,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )
    issue_id = "ENG-295"
    cell_id = "cell-live-295"
    session_a = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaab"
    session_b = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbc"
    events = EventStore(database)
    _seed_live_fable_seat(
        database,
        events,
        project_key=REPAIR_PROJECT,
        issue_id=issue_id,
        cell_id=cell_id,
        session_id=session_a,
    )
    control_operations = ControlOperations(database, events=events)
    flow.reviews.control_operations = control_operations
    lease_id = str(
        database.execute(
            "SELECT lease_id FROM worktree_leases WHERE path = ?",
            (str(lease_path),),
        ).fetchone()["lease_id"]
    )

    def _unreached(path: Path) -> Any:
        raise AssertionError(
            "observe_head/observe_clean must not run while the writer "
            "is provably live"
        )

    flow.reviews.observe_head = _unreached  # type: ignore[method-assign]
    flow.reviews.observe_clean = _unreached  # type: ignore[method-assign]
    try:
        with pytest.raises(ValueError, match="fable_writer_live"):
            flow.record_ci_repair_merged(
                REPAIR_PROJECT,
                failed_merge_sha=origin_sha,
                corrective_merge_sha=corrective_merge_sha,
                corrective_head=corrective_head,
                pr_number=296,
                branch=corrective_branch,
            )

        # Session A ALSO holds a live, published quiesce request for a
        # totally unrelated lease -- the exact shape a session that is
        # the Fable seat for two DIFFERENT issues/leases at once could
        # durably hold. The pre-fix session-scoped-only supersede would
        # have wiped this out purely because it shares session A with
        # the obsolete request this retry clears; the fix's
        # lease/generation scope must leave it untouched.
        unrelated_lease_id = "lease-unrelated-9999"
        unrelated_dedup_key = (
            f"worktree.writer_quiesce_requested:{unrelated_lease_id}:1:"
            f"{session_a}"
        )
        control_operations.record(
            kind="worktree.writer_quiesce_requested",
            project_key=REPAIR_PROJECT,
            cell_id="cell-unrelated",
            session_id=session_a,
            result={
                "lease_id": unrelated_lease_id,
                "writer_generation": 1,
                "project_key": REPAIR_PROJECT,
                "issue_id": "ENG-UNRELATED",
                "reason": "unrelated recovery pending",
                "requested_command": {
                    "intent": "relinquish_worktree_writer",
                    "lease_id": unrelated_lease_id,
                    "writer_generation": 1,
                    "session_id": session_a,
                },
            },
            dedup_key=unrelated_dedup_key,
        )

        # The seat rotates A -> B on the SAME cell, exactly as the
        # rotated-seat test above.
        WorkerBindings(database, events=events).swap(
            cell_id=cell_id,
            expected_session_id=session_a,
            session_id=session_b,
            profile_alias="max-a",
            reason="fable seat rotated",
        )
        with database.transaction() as connection:
            connection.execute(
                "UPDATE project_cells SET session_id = ? WHERE cell_id = ?",
                (session_b, cell_id),
            )

        with pytest.raises(ValueError, match="fable_writer_live"):
            flow.record_ci_repair_merged(
                REPAIR_PROJECT,
                failed_merge_sha=origin_sha,
                corrective_merge_sha=corrective_merge_sha,
                corrective_head=corrective_head,
                pr_number=296,
                branch=corrective_branch,
            )

        rows_by_dedup_key = {
            str(row["dedup_key"]): str(row["state"])
            for row in database.execute(
                "SELECT dedup_key, state FROM control_operations WHERE "
                "kind = 'worktree.writer_quiesce_requested'"
            ).fetchall()
        }
        assert (
            rows_by_dedup_key[
                f"worktree.writer_quiesce_requested:{lease_id}:1:{session_a}"
            ]
            == "superseded"
        )
        assert (
            rows_by_dedup_key[
                f"worktree.writer_quiesce_requested:{lease_id}:1:{session_b}"
            ]
            == "published"
        )
        # The UNRELATED lease's request, also under session A, is
        # UNTOUCHED -- never superseded merely for sharing a session
        # with the obsolete request this retry cleared.
        assert rows_by_dedup_key[unrelated_dedup_key] == "published"

        # Two further retries for the SAME rotated session B converge
        # on exactly one published request for it -- no duplicate row
        # -- and the unrelated lease's request is still untouched.
        for _ in range(2):
            with pytest.raises(ValueError, match="fable_writer_live"):
                flow.record_ci_repair_merged(
                    REPAIR_PROJECT,
                    failed_merge_sha=origin_sha,
                    corrective_merge_sha=corrective_merge_sha,
                    corrective_head=corrective_head,
                    pr_number=296,
                    branch=corrective_branch,
                )

        published_for_main_lease = database.execute(
            "SELECT COUNT(*) AS n FROM control_operations WHERE "
            "kind = 'worktree.writer_quiesce_requested' AND state = "
            "'published' AND json_extract(result_json, '$.lease_id') = ?",
            (lease_id,),
        ).fetchone()["n"]
        assert published_for_main_lease == 1
        unrelated_row = database.execute(
            "SELECT state FROM control_operations WHERE dedup_key = ?",
            (unrelated_dedup_key,),
        ).fetchone()
        assert unrelated_row["state"] == "published"
    finally:
        del flow.reviews.observe_head
        del flow.reviews.observe_clean


def test_record_ci_repair_merged_escalated_origin_session_provably_stopped_proceeds(
    tmp_path: Path,
) -> None:
    """INFRA-375 correction f7b36ebc, exclusion rule (a), the positive
    case: a ``work_claims`` row can still exist for the issue's
    development lane, but its cell is ``'retired'`` -- NOT one of the
    live-cell states the rotation/liveness code elsewhere already
    trusts. The incumbent Fable writer is provably stopped, so recovery
    proceeds straight through the fence exactly as it always has, and
    journals no quiesce request."""

    (
        flow,
        database,
        _aggregate_branch,
        corrective_branch,
        origin_sha,
        corrective_head,
        corrective_merge_sha,
        github,
        founding_review_id,
        _lease_path,
        _correction_id,
    ) = _begin_escalated_custody(
        tmp_path, aggregate_pr_number=282, corrective_pr_number=283
    )
    _prove_corrective_merged(
        flow,
        github,
        pr_number=283,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )
    issue_id = "ENG-282"
    cell_id = "cell-stopped-282"
    session_id = "88888888-8888-4888-8888-888888888888"
    events = EventStore(database)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, state, "
            "profile_alias, session_id, created_at, updated_at) "
            "VALUES (?, ?, 'retired', 'max-a', ?, ?, ?)",
            (cell_id, REPAIR_PROJECT, session_id, _REPAIR_STAMP, _REPAIR_STAMP),
        )
    WorkClaims(database, events=events).open(
        project_key=REPAIR_PROJECT,
        issue_id=issue_id,
        cell_id=cell_id,
        role="development",
    )

    receipt = flow.record_ci_repair_merged(
        REPAIR_PROJECT,
        failed_merge_sha=origin_sha,
        corrective_merge_sha=corrective_merge_sha,
        corrective_head=corrective_head,
        pr_number=283,
        branch=corrective_branch,
    )

    assert receipt.path == "custody"
    founder_row = database.execute(
        "SELECT state, merge_sha FROM reviews WHERE review_id = ?",
        (founding_review_id,),
    ).fetchone()
    assert founder_row["state"] == "merged"
    assert founder_row["merge_sha"] == origin_sha
    assert database.scalar("SELECT count(*) FROM control_operations") == 0


def test_record_ci_repair_merged_escalated_origin_relinquished_writer_fences_and_succeeds(  # noqa: E501
    tmp_path: Path,
) -> None:
    """INFRA-375 correction f7b36ebc, exclusion rule (b): once the
    lease-owning Fable session has durably relinquished the writer
    (``WorktreeLeases.relinquish_writer`` -- the exact production entry
    point the ``relinquish_worktree_writer`` hermes-command intent
    calls, itself proven end to end through the strict command boundary
    in ``test_cli.py``), the escalated recovery finds exclusion already
    proven -- even though the seat/worker binding still looks live --
    fences FROM ``"relinquished"`` at the relinquishing session's own
    identity, and proceeds to a normal, successful custody recovery
    without ever refusing ``fable_writer_live`` or journaling a quiesce
    request. A Fable session that then tried to resume writing through
    the ordinary ``expected_writer_role='fable'`` path is refused at
    that CAS -- it no longer names the current role."""

    (
        flow,
        database,
        _aggregate_branch,
        corrective_branch,
        origin_sha,
        corrective_head,
        corrective_merge_sha,
        github,
        founding_review_id,
        lease_path,
        _correction_id,
    ) = _begin_escalated_custody(
        tmp_path, aggregate_pr_number=284, corrective_pr_number=285
    )
    _prove_corrective_merged(
        flow,
        github,
        pr_number=285,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )
    issue_id = "ENG-284"
    cell_id = "cell-relinquished-284"
    session_id = "99999999-9999-4999-8999-999999999999"
    _seed_live_fable_seat(
        database,
        EventStore(database),
        project_key=REPAIR_PROJECT,
        issue_id=issue_id,
        cell_id=cell_id,
        session_id=session_id,
    )
    lease_id = str(
        database.execute(
            "SELECT lease_id FROM worktree_leases WHERE path = ?",
            (str(lease_path),),
        ).fetchone()["lease_id"]
    )
    assert flow.reviews.lease_transfer is not None
    relinquished = flow.reviews.lease_transfer.relinquish_writer(
        lease_id, expected_writer_generation=1, session_id=session_id
    )
    assert relinquished.writer_role == "relinquished"
    assert relinquished.writer_ref == session_id
    assert relinquished.writer_generation == 2

    real_head = _run_git(("rev-parse", "HEAD"), lease_path)
    with pytest.raises(CleanupBlocked, match="not the expected 'fable'"):
        flow.reviews.lease_transfer.transfer_writer(
            lease_id,
            expected_writer_role="fable",
            expected_writer_ref=None,
            to_writer_role="sol",
            to_writer_ref="thread-resumed-fable:1",
            observed_head=real_head,
            tree_clean=True,
            submitted_candidate_sha=real_head,
        )

    receipt = flow.record_ci_repair_merged(
        REPAIR_PROJECT,
        failed_merge_sha=origin_sha,
        corrective_merge_sha=corrective_merge_sha,
        corrective_head=corrective_head,
        pr_number=285,
        branch=corrective_branch,
    )

    assert receipt.path == "custody"
    founder_row = database.execute(
        "SELECT state, merge_sha FROM reviews WHERE review_id = ?",
        (founding_review_id,),
    ).fetchone()
    assert founder_row["state"] == "merged"
    assert founder_row["merge_sha"] == origin_sha
    lease_row = database.execute(
        "SELECT writer_role, writer_generation FROM worktree_leases "
        "WHERE lease_id = ?",
        (lease_id,),
    ).fetchone()
    assert lease_row["writer_role"] == "reviewer"
    # generation 1 (registered) -> 2 (relinquished) -> 3 (fenced to sol).
    assert lease_row["writer_generation"] == 3
    assert database.scalar("SELECT count(*) FROM control_operations") == 0


def test_record_ci_repair_merged_escalated_origin_final_recheck_catches_a_post_observation_write(  # noqa: E501
    tmp_path: Path,
) -> None:
    """INFRA-375 correction f7b36ebc: the deterministic reproduction the
    correction's own evidence describes -- ``observe_clean`` returns
    genuinely clean, and only THEN does ``LATE_WIP.md`` appear, strictly
    after that observation and strictly before this transaction commits
    -- caught by the FINAL re-check added as the last statement of the
    recovery before it returns. Exclusion is already proven (the writer
    was durably relinquished) and the post-fence observation itself was
    genuinely clean; only this later, second write is what the final
    re-check exists for. Every write this recovery made -- the fence
    included -- unwinds with it."""

    (
        flow,
        database,
        _aggregate_branch,
        corrective_branch,
        origin_sha,
        corrective_head,
        corrective_merge_sha,
        github,
        founding_review_id,
        lease_path,
        correction_id,
    ) = _begin_escalated_custody(
        tmp_path, aggregate_pr_number=286, corrective_pr_number=287
    )
    _prove_corrective_merged(
        flow,
        github,
        pr_number=287,
        branch=corrective_branch,
        head_sha=corrective_head,
        merge_sha=corrective_merge_sha,
    )
    issue_id = "ENG-286"
    cell_id = "cell-late-286"
    session_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    _seed_live_fable_seat(
        database,
        EventStore(database),
        project_key=REPAIR_PROJECT,
        issue_id=issue_id,
        cell_id=cell_id,
        session_id=session_id,
    )
    lease_id = str(
        database.execute(
            "SELECT lease_id FROM worktree_leases WHERE path = ?",
            (str(lease_path),),
        ).fetchone()["lease_id"]
    )
    flow.reviews.lease_transfer.relinquish_writer(
        lease_id, expected_writer_generation=1, session_id=session_id
    )

    before = _escalated_repair_dump(database)
    real_observe_clean = flow.reviews.observe_clean
    calls = {"n": 0}

    def _racing_observe_clean(path: Path) -> bool:
        calls["n"] += 1
        result = real_observe_clean(path)
        if calls["n"] == 1:
            (lease_path / "LATE_WIP.md").write_text(
                "still-running fable writer", encoding="utf-8"
            )
        return result

    flow.reviews.observe_clean = _racing_observe_clean  # type: ignore[method-assign]
    try:
        with pytest.raises(
            ValueError, match="checkout changed after the fenced observation"
        ):
            flow.record_ci_repair_merged(
                REPAIR_PROJECT,
                failed_merge_sha=origin_sha,
                corrective_merge_sha=corrective_merge_sha,
                corrective_head=corrective_head,
                pr_number=287,
                branch=corrective_branch,
            )
    finally:
        flow.reviews.observe_clean = real_observe_clean  # type: ignore[method-assign]

    # The post-fence proof (once), then the final re-check (twice).
    assert calls["n"] == 2
    assert _escalated_repair_dump(database) == before
    founder_row = database.execute(
        "SELECT state FROM reviews WHERE review_id = ?", (founding_review_id,)
    ).fetchone()
    assert founder_row["state"] == "qa_rejected"
    # The fence CAS rolled back too: still exactly what ``relinquish``
    # left it as -- never advanced to 'sol'.
    lease_row = database.execute(
        "SELECT writer_role, writer_generation FROM worktree_leases "
        "WHERE lease_id = ?",
        (lease_id,),
    ).fetchone()
    assert lease_row["writer_role"] == "relinquished"
    assert lease_row["writer_generation"] == 2
    assert (lease_path / "LATE_WIP.md").exists()
    still_pending = database.execute(
        "SELECT state FROM lead_corrections WHERE correction_id = ?",
        (correction_id,),
    ).fetchone()
    assert still_pending["state"] == "pending"


# -- INFRA-532 B2: the PRODUCTION ownership wiring ---------------------------


def _production_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_github: Any
) -> Any:
    """``build_merge_flow`` exactly as production composes it, with ONLY
    the GitHub HTTP client swapped for ``fake_github``."""

    repo_root, state_dir = _minimal_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    database = Database.open(settings.state_dir / "state.db")
    events = EventStore(database)
    queue = QueueService(database, events, settings.projects)
    monkeypatch.setattr(
        "hermes_orchestrator.merge_flow.GitHubClient",
        lambda *, transport, journal, merge_transport=None: fake_github,
    )
    return build_merge_flow(
        settings,
        database=database,
        events=events,
        queue=queue,
        linear=_NullLinear(),
        keychain=_FakeKeychain(),
        base_env={},
    )


def test_production_publication_proceeds_past_a_foreign_open_pull_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The jo-loans #3807 shape through the real ``build_merge_flow``: a
    human's pull request is open toward the integration branch and no
    durable record names it. The production publisher does not treat it
    as the one occupied slot -- it publishes the candidate."""

    from tests.test_pull_request_publication import (
        FakeGitHubPort,
        make_pull_request,
        make_summary,
    )

    repository = "owner/demo"
    candidate = "4" * 40
    fake_github = FakeGitHubPort(
        open_pulls=(
            make_summary(
                repository=repository,
                number=3807,
                head_sha="d" * 40,
                head_ref="ddong/polysizer-fix",
                head_repository=repository,
                base_ref="main",
                base_repository=repository,
            ),
        ),
        create_result=make_pull_request(
            repository=repository,
            number=9101,
            head_sha=candidate,
            head_ref="feature/eng-9",
            head_repository=repository,
            base_ref="main",
            base_repository=repository,
        ),
    )
    flow = _production_flow(tmp_path, monkeypatch, fake_github)
    assert flow.publisher is not None

    outcome = flow.publisher.ensure(
        "demo",
        repository=repository,
        head_ref="feature/eng-9",
        head_sha=candidate,
        base_ref="main",
        first_event_id="evt-demo-eng-9",
        title="ENG-9",
        body="candidate",
    )

    assert (outcome.state, outcome.pr_number) == ("published", 9101), outcome
    assert [call["head_ref"] for call in fake_github.create_calls] == [
        "feature/eng-9"
    ]


def test_production_reproof_ignores_a_foreign_pull_request_at_the_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The re-proof the production merger was built with: the ONLY open
    pull request sits at the exact candidate head and base, cleanly
    mergeable, but the Harness did not open it -- so it proves nothing."""

    from tests.test_merge import FakeGitHub, candidate_manifest, open_pull, open_summary

    repository = "owner/demo"
    candidate = "5" * 40
    branch = "feature/eng-9"
    fake_github = FakeGitHub()
    fake_github.open_pulls = (
        open_summary(
            repository=repository,
            number=3808,
            head_sha=candidate,
            head_ref=branch,
            base_ref="main",
            head_repository=repository,
            base_repository=repository,
        ),
    )
    fake_github.full_pulls = {
        3808: open_pull(
            repository=repository,
            number=3808,
            head_sha=candidate,
            head_ref=branch,
            base_ref="main",
            head_repository=repository,
            base_repository=repository,
            mergeable=True,
        ),
    }
    flow = _production_flow(tmp_path, monkeypatch, fake_github)
    reproof = flow.merger._administrative_reproof
    assert reproof is not None

    assert (
        reproof("demo", candidate_manifest(branch=branch, candidate_sha=candidate))
        is False
    )


def test_built_flow_wires_ci_group_checkouts_to_the_project_scratch_root(
    tmp_path: Path,
) -> None:
    """INFRA-384: ``build_merge_flow`` names each CI failure group's
    checkout under the project's own scratch root. INFRA-585: the
    settlement tick no longer creates it; the first reservation does,
    through ``group_checkout_provisioner`` over the SAME database and
    project map."""

    from hermes_orchestrator.git import WorktreeGit
    from hermes_orchestrator.scratch_worktrees import (
        GroupCheckoutProvisioner,
        group_checkout_provisioner,
    )

    repo_root, state_dir = _minimal_repo(tmp_path)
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

    scratch_root = flow.outbox._scratch_root
    assert scratch_root is not None
    assert scratch_root("demo") == settings.projects["demo"].scratch_worktree_root
    assert flow.ci_settlement is not None
    assert not hasattr(flow.ci_settlement, "_materialize_group_checkout")
    provisioner = group_checkout_provisioner(settings, database)
    assert isinstance(provisioner, GroupCheckoutProvisioner)
    assert provisioner._scratch_root("demo") == scratch_root("demo")
    materializer = provisioner._materializer
    assert materializer._database is database
    assert materializer._projects is settings.projects
    assert isinstance(materializer._git, WorktreeGit)
    # The tick asks the same outbox the planner writes through.
    assert flow.ci_settlement._reviews is flow.reviews
    assert flow.reviews._lead is flow.outbox


def test_built_flow_intake_gate_settles_red_base_folds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-601 (critique I1), composition half: the production intake
    gate's CircleCI reconciliation settles red-base folds through the
    flow's own ``ReviewService.settle_folded_red_base_corrections`` -- the
    SAME function the ci-settle tick runs."""

    from hermes_orchestrator.ci_window import CircleCiIntakeGate
    from hermes_orchestrator.reviews import ReviewService

    repo_root, state_dir = _minimal_repo(tmp_path)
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
    calls: list[tuple[object, str]] = []

    def settle(self: ReviewService, project_key: str) -> tuple[tuple[()], tuple[()]]:
        calls.append((self, project_key))
        return (), ()

    monkeypatch.setattr(ReviewService, "settle_folded_red_base_corrections", settle)
    [gate] = [
        gate
        for gate in flow.emitter._intake_gate._gates
        if isinstance(gate, CircleCiIntakeGate)
    ]
    assert gate._settle_folds is not None
    gate._settle_folds("demo")
    assert calls == [(flow.reviews, "demo")]
