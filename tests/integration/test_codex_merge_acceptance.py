"""End-to-end Codex merge acceptance: intake, review, merge, CI window, Linear.

Every external boundary is a local fake and every durable state lives in a
temporary SQLite database. No network, no CircleCI polling, no sleeping.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.acceptance import AcceptanceGates
from hermes_orchestrator.ci_window import CircleCiIntakeGate, CiWindow
from hermes_orchestrator.circleci import CiCheck
from hermes_orchestrator.codex_merger import CodexMerger
from hermes_orchestrator.config import ProjectConfig
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest, IssueState
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.git import WorktreeStatus
from hermes_orchestrator.github import (
    MergeBlocked,
    MergeEffectJournal,
    MergeResult,
    PullPublicationJournal,
)
from hermes_orchestrator.lead_assignments import LeadAssignments
from hermes_orchestrator.linear import LinearProjection
from hermes_orchestrator.manifests import (
    MANIFEST_VERSION,
    CandidateManifest,
    read_manifest_snapshot,
    wake_event_for,
    write_manifest,
)
from hermes_orchestrator.merge import GitHubIntakeGate, IntegrationMerge
from hermes_orchestrator.qa import QaOrigin, QaRouter
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.review_intake import (
    CandidateAdmission,
    CandidateRejected,
    CompositeIntakeGate,
)
from hermes_orchestrator.reviews import ReviewService
from hermes_orchestrator.role_packages import (
    AttributionContext,
    RolePackageConflict,
    RolePackageSource,
    RolePackageStore,
    policy_hash,
    resolve_snapshot,
)
from hermes_orchestrator.settlement import MergeSettlements
from hermes_orchestrator.verdicts import CorrectionPacket, VerdictBinding, parse_verdict
from hermes_orchestrator.worktrees import (
    WorktreeCustodian,
    WorktreeLeaseInput,
    WorktreeLeases,
)
from tests.pull_request_ownership_fixtures import every_pull_request_harness_opened
from tests.test_merge import FakeGit, FakeGitHub, open_pull, open_summary
from tests.test_review_intake import NullRpc, stored_channel

REPOSITORY = "j-paterson/demo"
BASE = "4" * 40
BAD = "bad111".ljust(40, "a")
GOOD = "00d222".ljust(40, "b")
THIRD = "333".ljust(40, "c")
FOURTH = "444".ljust(40, "d")
NOW = datetime(2026, 8, 28, 12, tzinfo=UTC)
PROJECTS = {
    "demo": ProjectConfig(
        linear_team="infrastructure",
        repo_path=Path("/repo/demo"),
        integration_branch="main",
        github_repo=REPOSITORY,
    )
}


def merge_sha_for(candidate: str) -> str:
    return ("m" + candidate[1:]).replace("m", "e", 1)


@dataclass
class RecordingLinear:
    targets: list[tuple[str, str | None, str]] = field(default_factory=list)
    effect_ids: list[str] = field(default_factory=list)

    @property
    def last_target(self) -> tuple[str, str | None, str] | None:
        return self.targets[-1] if self.targets else None

    async def project(
        self, issue_id: str, target: LinearProjection, effect_id: str
    ) -> object:
        if effect_id in self.effect_ids:
            return object()
        self.effect_ids.append(effect_id)
        self.targets.append((issue_id, target.status, target.assignee_alias))
        return object()


@dataclass
class RecordingLead:
    deliveries: list[tuple[str, tuple[CorrectionPacket, ...]]] = field(
        default_factory=list
    )
    sources: list[str] = field(default_factory=list)

    @property
    def last_packet(self) -> CorrectionPacket:
        return self.deliveries[-1][1][0]

    def deliver(
        self,
        issue_id: str,
        packets: tuple[CorrectionPacket, ...],
        *,
        source: str = "codex_review",
    ) -> None:
        self.deliveries.append((issue_id, packets))
        self.sources.append(source)


@dataclass
class FakeStatusPort:
    results: dict[str, CiCheck] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)

    def check(self, project_slug: str, branch: str, merge_sha: str) -> CiCheck:
        self.calls.append(merge_sha)
        return self.results.get(
            merge_sha, CiCheck(outcome="nonterminal", reason="no pipeline yet")
        )


class JournalledGitHub:
    """The fake transport fronted by the real merge-effect journal.

    Mirrors ``GitHubClient.merge``'s fence exactly — claim, attempted,
    mutate, complete — so a replayed effect id returns the completed
    response without a second transport call, just like production.
    Reads delegate untouched.
    """

    def __init__(self, inner: FakeGitHub, database: Database) -> None:
        self.inner = inner
        self.journal = MergeEffectJournal(database)

    def merge(
        self,
        repository: str,
        number: int,
        *,
        expected_head_sha: str,
        expected_head_ref: str,
        expected_base: str,
        effect_id: str,
        merge_method: str = "squash",
    ) -> MergeResult:
        if isinstance(self.inner.merge_error, MergeBlocked):
            # INFRA-403: production refuses a blocked precondition on the
            # pull-request READ, before the journal is ever claimed, so no
            # effect row outlives it. Mirror that ordering here: a row
            # this double left `attempted` would claim a mutation that
            # never happened -- and the settle path reads the row, not the
            # exception, to decide whether the Reviewer is still owed.
            return self.inner.merge(
                repository,
                number,
                expected_head_sha=expected_head_sha,
                expected_head_ref=expected_head_ref,
                expected_base=expected_base,
                effect_id=effect_id,
                merge_method=merge_method,
            )
        claim = self.journal.claim(
            effect_id,
            request={
                "repository": repository,
                "number": number,
                "sha": expected_head_sha,
                "head_ref": expected_head_ref,
                "base": expected_base,
                "merge_method": merge_method,
            },
        )
        if claim.completed_response is not None:
            return MergeResult(
                str(claim.completed_response["sha"]), already_merged=True
            )
        assert claim.token is not None
        self.journal.mark_attempted(effect_id, token=claim.token)
        result = self.inner.merge(
            repository,
            number,
            expected_head_sha=expected_head_sha,
            expected_head_ref=expected_head_ref,
            expected_base=expected_base,
            effect_id=effect_id,
            merge_method=merge_method,
        )
        self.journal.complete(
            effect_id,
            {"merged": True, "sha": result.merge_sha},
            token=claim.token,
        )
        return result

    def get_pull_request(self, repository: str, number: int) -> Any:
        return self.inner.get_pull_request(repository, number)

    def list_open_pulls(self, repository: str, *, base: str) -> Any:
        return self.inner.list_open_pulls(repository, base=base)

    def discover_pull_request(
        self, repository: str, *, branch: str, head_sha: str
    ) -> Any:
        return self.inner.discover_pull_request(
            repository, branch=branch, head_sha=head_sha
        )

    def close_pull_request(
        self,
        repository: str,
        number: int,
        *,
        comment: str,
        expected_head_sha: str | None = None,
    ) -> str:
        # INFRA-443: the publication-slot close journals nothing of its
        # own (the review's ``review.pr_closed`` marker is its
        # exactly-once fence), so this proxy delegates it untouched, the
        # same way the reads above delegate.
        return self.inner.close_pull_request(
            repository,
            number,
            comment=comment,
            expected_head_sha=expected_head_sha,
        )


def implementer_snapshot(store: RolePackageStore) -> Any:
    """The harness's implementer package snapshot (idempotent)."""

    del store
    return resolve_snapshot(
        RolePackageSource(
            package_id="harness-implementer-v1",
            role="implementer",
            instructions="do the work",
            required_skills=(),
            optional_skills=(),
            goal="ship it",
            policy={},
            binding={},
        )
    )


#: INFRA-293: the harness's own bound producing seat, its session, and its
#: reviewer identity for default (fully captured) provenance.
HARNESS_SEAT = "cell-harness-provenance"
HARNESS_SESSION = "22222222-2222-4222-8222-222222222222"
HARNESS_MERGER = "thr-harness"


class Acceptance:
    """Local composition of the full merge flow with recording fakes."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path
        self.database = Database.open(tmp_path / "state.db")
        self.events = EventStore(self.database)
        self.queue = QueueService(
            self.database, self.events, {"demo"}, now=lambda: NOW
        )
        self.merger = CodexMerger(
            rpc=NullRpc(),
            database=self.database,
            projects=PROJECTS,
            prompt_file=Path(__file__).parent.parent.parent
            / "prompts"
            / "codex-merger.md",
            now=lambda: NOW,
        )
        stored_channel(self.database)
        # INFRA-443: the INFRA-381 publication journal, composed here
        # exactly as production composes it, so ``prepare`` can record a
        # published candidate pull request through the REAL writer
        # rather than hand-inserting a row.
        self.publications = PullPublicationJournal(self.database, now=lambda: NOW)
        self.github = FakeGitHub()
        self.git = FakeGit()
        self.ci = FakeStatusPort()
        self.window = CiWindow(
            database=self.database,
            status=self.ci,
            max_unresolved=2,
            now=lambda: NOW,
        )
        self.linear = RecordingLinear()
        self.claude = RecordingLead()
        self.qa = QaRouter(database=self.database, events=self.events)
        self.head = ""
        self.admission = CandidateAdmission(
            channels=self.merger,
            manifest_root=tmp_path,
            branch_head=lambda project_key, branch: self.head,
            base_policy=lambda project_key, base_sha: True,
            intake_gate=CompositeIntakeGate(
                (
                    CircleCiIntakeGate(self.window),
                    GitHubIntakeGate(
                        projects=PROJECTS,
                        github=self.github,
                        harness_opened=every_pull_request_harness_opened,
                    ),
                )
            ),
        )
        self.settlements = MergeSettlements(
            self.database, self.events, now=lambda: NOW
        )
        self.gates = AcceptanceGates(
            self.database, events=self.events, now=lambda: NOW
        )
        self.assignments = LeadAssignments(
            self.database, events=self.events, now=lambda: NOW
        )
        self.guarded_github = JournalledGitHub(self.github, self.database)
        self.service = ReviewService(
            database=self.database,
            events=self.events,
            projects=PROJECTS,
            queue=self.queue,
            github=self.guarded_github,
            merge=IntegrationMerge(
                projects=PROJECTS, github=self.guarded_github, git=self.git
            ),
            window=self.window,
            linear=self.linear,
            qa=self.qa,
            lead=self.claude,
            settlements=self.settlements,
            merge_journal=self.guarded_github.journal,
            acceptance=self.gates,
            assignments=self.assignments,
            now=lambda: NOW,
        )
        self._events = 0

    def close(self) -> None:
        self.database.close()

    def seat_cell(
        self,
        *,
        cell_id: str = "cell-demo",
        session_id: str = "11111111-1111-4111-8111-111111111111",
        profile_alias: str = "max-a",
    ) -> None:
        """Insert the project's live cell so acceptance can dispatch to it."""

        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO project_cells("
                "cell_id, project_key, state, profile_alias, session_id, "
                "created_at, updated_at"
                ") VALUES (?, 'demo', 'active', ?, ?, ?, ?)",
                (
                    cell_id,
                    profile_alias,
                    session_id,
                    NOW.isoformat(),
                    NOW.isoformat(),
                ),
            )

    def seed_provenance(
        self, issue_id: str, sha: str, *, captured: bool = True
    ) -> None:
        """Record complete, fully captured provenance for ``sha`` on the
        harness's own producing seat -- the durable ``project_cells`` /
        ``worker_bindings`` identity origin binding resolves through --
        unless a row already exists. Mirrors what production's emission
        captures for every candidate."""

        store = RolePackageStore(self.database)
        if store.provenance(sha, "demo", issue_id) is not None:
            return
        if store.bound(HARNESS_SEAT, 1) is None:
            store.bind(
                HARNESS_SEAT,
                1,
                resolve_snapshot(
                    RolePackageSource(
                        package_id="harness-implementer-v1",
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
        if store.bound(HARNESS_MERGER, 1) is None:
            store.bind(
                HARNESS_MERGER,
                1,
                resolve_snapshot(
                    RolePackageSource(
                        package_id="harness-merger-v1",
                        role="merger",
                        instructions="review the work",
                        required_skills=(),
                        optional_skills=(),
                        goal="merge it",
                        policy={},
                        binding={},
                    )
                ),
            )
        implementer = store.bound(HARNESS_SEAT, 1)
        merger = store.bound(HARNESS_MERGER, 1)
        assert implementer is not None and merger is not None
        # The producing seat is the one that actually holds the issue --
        # its latest assignment, else the project's active development
        # cell -- bound durably in ``worker_bindings`` exactly as production
        # binds a seat, so origin resolution (INFRA-252, provenance-first)
        # reaches the same session the assignment names. With no live
        # cell at all the row names the harness seat with NO binding, so
        # origin resolution withholds, as it does for an unbound seat.
        seat_id = HARNESS_SEAT
        session_id: str | None = None
        latest = self.assignments.latest_for_issue("demo", issue_id)
        if latest is not None:
            seat_id, session_id = latest.cell_id, latest.session_id
        else:
            cell = self.database.execute(
                "SELECT cell_id, session_id FROM project_cells "
                "WHERE project_key = 'demo' AND state = 'active' "
                "AND lane_role = 'development' AND session_id IS NOT NULL "
                "ORDER BY updated_at DESC, rowid DESC LIMIT 1"
            ).fetchone()
            if cell is not None:
                seat_id, session_id = str(cell["cell_id"]), str(cell["session_id"])
        generation = 1
        if session_id is not None:
            with self.database.transaction() as connection:
                # Origin resolution joins the binding back to the cell's
                # project and lane; an assigned seat that no test seated as
                # a live cell gets a retired development-lane cell row so
                # the join proves the project without creating a live cell.
                connection.execute(
                    "INSERT OR IGNORE INTO project_cells("
                    "cell_id, project_key, state, profile_alias, session_id, "
                    "lane_role, created_at, updated_at"
                    ") VALUES (?, 'demo', 'retired', 'max-a', ?, 'development', "
                    "?, ?)",
                    (seat_id, session_id, NOW.isoformat(), NOW.isoformat()),
                )
                bound_row = connection.execute(
                    "SELECT generation FROM worker_bindings WHERE cell_id = ? "
                    "AND session_id = ? ORDER BY generation DESC LIMIT 1",
                    (seat_id, session_id),
                ).fetchone()
                if bound_row is not None:
                    generation = int(bound_row["generation"])
                else:
                    top = connection.execute(
                        "SELECT COALESCE(MAX(generation), 0) AS top FROM "
                        "worker_bindings WHERE cell_id = ?",
                        (seat_id,),
                    ).fetchone()
                    generation = int(top["top"]) + 1
                    connection.execute(
                        "INSERT INTO worker_bindings("
                        "binding_id, cell_id, generation, session_id, "
                        "profile_alias, cmux_surface_uuid, state, bound_at, "
                        "retired_at, retired_reason) VALUES "
                        "(?, ?, ?, ?, 'max-a', NULL, 'retired', ?, ?, NULL)",
                        (
                            f"binding-{seat_id}-{generation}",
                            seat_id,
                            generation,
                            session_id,
                            NOW.isoformat(),
                            NOW.isoformat(),
                        ),
                    )
            if store.bound(seat_id, generation) is None:
                store.bind(seat_id, generation, implementer_snapshot(store))
            bound = store.bound(seat_id, generation)
            assert bound is not None
            implementer = bound
        store.record_provenance(
            candidate_sha=sha,
            project_key="demo",
            issue_id=issue_id,
            event_id=f"evt-provenance-{sha[:8]}",
            implementer_seat_id=seat_id,
            implementer_generation=generation,
            implementer_package_hash=implementer.content_hash,
            merger_thread_id=HARNESS_MERGER if captured else None,
            merger_generation=1 if captured else None,
            merger_package_hash=merger.content_hash if captured else None,
            software_revision="harness-sha" if captured else None,
            policy_hash=policy_hash({}) if captured else None,
            experiment_id="exp-harness" if captured else None,
            variant_id="variant-harness" if captured else None,
        )

    def publish(
        self,
        issue_id: str,
        sha: str,
        *,
        pr_number: int = 14,
        branch: str | None = None,
    ) -> None:
        """Record a PUBLISHED candidate pull request the way production does.

        INFRA-443: ``reviews.pr_number`` is 0 for every corrections
        verdict (``merger_turns`` only discovers a number for an
        ``approved`` one), so the number a corrections close acts on
        comes from this INFRA-381 row and nowhere else. Driven through
        the real journal -- claim, attempt, complete -- so the row a test
        reads is byte-identical in shape to the live one.
        """

        head_ref = branch if branch is not None else f"feature/{issue_id.lower()}"
        claim = self.publications.claim(
            "demo",
            REPOSITORY,
            head_ref,
            sha,
            base_ref="main",
            first_event_id=f"evt-publish-{issue_id}-{sha[:6]}",
            request={
                "head_ref": head_ref,
                "base_ref": "main",
                "head_sha": sha,
                "title": f"{issue_id} candidate",
                "body": "candidate",
            },
        )
        if claim.publication.state == "published":
            return
        self.publications.mark_attempted(
            claim.publication.publication_id, token=claim.token
        )
        self.publications.complete(
            claim.publication.publication_id,
            token=claim.token,
            pr_number=pr_number,
            response={"number": pr_number},
        )

    def prepare(
        self,
        issue_id: str,
        sha: str,
        *,
        qa_origin: str | None = None,
        pr_number: int = 14,
        provenance: bool = True,
        publish: bool = True,
    ) -> Any:
        branch = f"feature/{issue_id.lower()}"
        # INFRA-293: production captures complete implementer provenance
        # at emission for every candidate, so this harness does too unless
        # a test explicitly stages a rowless candidate (``provenance=False``)
        # or already recorded its own row for ``sha``.
        if provenance:
            self.seed_provenance(issue_id, sha)
        try:
            self.queue.get(issue_id)
        except KeyError:
            self.queue.admit(
                AdmissionRequest(
                    issue_id=issue_id,
                    project_key="demo",
                    linear_priority=1,
                    admitted_by="operator",
                    instruction_id=f"chat-{issue_id}",
                )
            )
        if qa_origin is not None:
            self.qa.record_origin(issue_id, QaOrigin(qa_origin))
        self.github.open_pulls = (
            open_summary(number=pr_number, head_sha=sha, head_ref=branch),
        )
        self.github.full_pulls = {
            pr_number: open_pull(number=pr_number, head_sha=sha, head_ref=branch)
        }
        if publish:
            self.publish(issue_id, sha, pr_number=pr_number, branch=branch)
        merge_sha = merge_sha_for(sha)
        self.github.merge_result = MergeResult(merge_sha, already_merged=False)
        self.git.ancestor[(merge_sha, "origin/main")] = True
        self.git.ancestor[(sha, merge_sha)] = False
        self.git.trees[merge_sha] = "tree-" + sha
        self.git.trees[sha] = "tree-" + sha
        self.head = sha
        self._events += 1
        manifest = CandidateManifest(
            manifest_version=MANIFEST_VERSION,
            event_id=f"evt-{self._events}",
            status="FABLE_READY",
            candidate_sha=sha,
            base_sha=BASE,
            branch=branch,
            linear_issues=(issue_id,),
            changed_files=("src/app.py",),
            verification=(("uv run pytest -q", "passed"),),
            blockers=(),
            created_at=NOW.isoformat(),
        )
        path = write_manifest(self.root, manifest, head_sha=sha)
        snapshot = read_manifest_snapshot(path, root=self.root)
        event = wake_event_for(manifest, path)
        registration = self.merger.register_wake("demo", event, manifest=snapshot)
        assert registration.state == "pending"
        assert self.merger.record_wake_delivery_success(
            "demo",
            thread_id=registration.thread_id,
            generation=registration.generation,
            event_id=event.event_id,
            claim_token=registration.claim_token,
            candidate_sha=sha,
        )
        return event, branch, pr_number

    async def submit(
        self,
        issue_id: str,
        sha: str,
        *,
        qa_origin: str | None = None,
        defect: bool = False,
        pr_number: int = 14,
        provenance: bool = True,
        publish: bool = True,
    ) -> Any:
        event, branch, number = self.prepare(
            issue_id,
            sha,
            qa_origin=qa_origin,
            pr_number=pr_number,
            provenance=provenance,
            publish=publish,
        )
        admitted = self.admission.admit("demo", event, received_generation=1)
        binding = VerdictBinding(
            repository=REPOSITORY, branch=branch, reviewed_sha=sha
        )
        document: dict[str, Any] = {
            "verdict": "corrections_required" if defect else "approved",
            "repository": REPOSITORY,
            "branch": branch,
            "reviewed_sha": sha,
            "packets": [],
        }
        if defect:
            document["packets"] = [
                {
                    "severity": "Critical",
                    "repository": REPOSITORY,
                    "branch": branch,
                            "reviewed_sha": sha,
                    "evidence": "merge proof accepts an unrelated tree",
                    "acceptance_criterion": "proof binds the reviewed tree",
                    "required_correction": "compare trees before proving",
                    "required_tests": ["test_unrelated_tree_is_rejected"],
                }
            ]
        # INFRA-443: the PRODUCTION shape. ``MergerTurnService`` sets
        # ``needs_external`` only for an ``approved`` verdict, so GitHub
        # discovery never runs for ``corrections_required`` and the
        # verdict is stamped ``with_pr_number(0)`` -- which is why every
        # ``corrections_required`` row in the live database carries
        # ``pr_number = 0``. Staging a real number here would make the
        # close's tests pass on data production never produces.
        verdict = parse_verdict(
            json.dumps(document), expected=binding
        ).with_pr_number(0 if defect else number)
        try:
            return await self.service.complete_review(admitted, issue_id, verdict)
        finally:
            assert self.merger.complete_admitted_wake("demo", event.event_id)


@pytest.fixture
def acceptance(tmp_path: Path) -> Any:
    harness = Acceptance(tmp_path)
    try:
        yield harness
    finally:
        harness.close()


@pytest.mark.asyncio
async def test_codex_defect_then_corrected_merge(acceptance: Acceptance) -> None:
    first = await acceptance.submit(
        "ENG-10", sha=BAD, qa_origin="ryan_assigned", defect=True
    )
    assert first.state == "corrections_required"
    assert acceptance.claude.last_packet.reviewed_sha == BAD
    assert acceptance.claude.last_packet.severity == "Critical"
    assert acceptance.github.merge_calls == []
    # INFRA-212: the correction is returned durably with no credential;
    # its Linear projection is journaled and applied at the next
    # recovery boundary.
    assert acceptance.linear.last_target is None
    await acceptance.service.resume_settlements("demo")
    assert acceptance.linear.last_target == ("ENG-10", "In Development", "operator")
    assert acceptance.queue.get("ENG-10").state is IssueState.IN_DEVELOPMENT

    second = await acceptance.submit("ENG-10", sha=GOOD)
    assert second.state == "merged"
    assert second.merge_sha == merge_sha_for(GOOD)
    assert acceptance.linear.last_target == ("ENG-10", "QA", "ryan")
    assert acceptance.queue.get("ENG-10").state is IssueState.QA
    assert ("is_ancestor", "/repo/demo", merge_sha_for(GOOD), "origin/main") in (
        acceptance.git.calls
    )
    assert acceptance.github.merge_calls[-1]["expected_head_sha"] == GOOD
    assert [item.merge_sha for item in acceptance.window.unresolved_items("demo")] == [
        merge_sha_for(GOOD)
    ]
    assert acceptance.ci.calls == []


@pytest.mark.asyncio
async def test_ordinary_merge_completes_done(acceptance: Acceptance) -> None:
    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"
    assert acceptance.linear.targets == [
        ("ENG-9", "Review", "operator"),
        ("ENG-9", "Done", "operator"),
    ]
    assert acceptance.queue.get("ENG-9").state is IssueState.DONE


# ---------------------------------------------------------------------------
# INFRA-215 (role-packages plan Task 2, narrowed): candidate attribution
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_submitted_candidate_is_attributed_by_its_sha(
    acceptance: Acceptance,
) -> None:
    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"

    recorded = acceptance.service._role_packages.attribution(GOOD, "demo", "ENG-9")
    assert recorded is not None
    assert recorded.as_dict()["candidate_sha"] == GOOD
    # INFRA-293: every reviewed candidate carries captured provenance, so
    # attribution is always derived from that frozen row.
    assert recorded.attribution_source == "provenance"


@pytest.mark.asyncio
async def test_no_attribution_context_still_attributes_from_the_captured_row(
    acceptance: Acceptance,
) -> None:
    """INFRA-293: with no live review-time context wired at all, the
    attribution is still complete -- it comes from the candidate's own
    frozen provenance row, never from a legacy ``'unknown'`` fill."""

    assert acceptance.service.attribution is None
    await acceptance.submit("ENG-9", sha=GOOD)

    recorded = acceptance.service._role_packages.attribution(GOOD, "demo", "ENG-9")
    assert recorded is not None
    assert recorded.attribution_source == "provenance"
    assert recorded.software_revision == "harness-sha"
    assert recorded.experiment_id == "exp-harness"
    assert recorded.variant_id == "variant-harness"


@pytest.mark.asyncio
async def test_a_rowless_candidate_is_never_attributed_from_live_context(
    acceptance: Acceptance,
) -> None:
    """INFRA-215 established that a candidate with no prospectively
    captured ``candidate_provenance`` row must never be attributed from
    whatever context is live at review time. INFRA-293 (Sol fdcbbeb4
    C01) closes the remaining gap: such a candidate is not reviewed at
    all -- refused with the typed ``provenance_missing`` blocker -- so
    the live context can never reach attribution and nothing is
    recorded."""

    from hermes_orchestrator.role_packages import (
        PROVENANCE_MISSING,
        ProvenanceIncomplete,
    )

    policy = {"experiment": "pr2-throughput", "max_slices": 6}
    calls: list[str] = []

    def live_context(project_key: str) -> AttributionContext:
        calls.append(project_key)
        return AttributionContext(
            software_revision="a1b2c3d",
            policy=policy,
            experiment_id="exp-pr2-throughput",
            variant_id="variant-b",
        )

    acceptance.service.attribution = live_context

    with pytest.raises(ProvenanceIncomplete) as raised:
        await acceptance.submit("ENG-9", sha=GOOD, provenance=False)

    assert raised.value.reason_code == PROVENANCE_MISSING
    assert calls == []
    assert acceptance.service._role_packages.attribution(GOOD, "demo", "ENG-9") is None
    assert acceptance.github.merge_calls == []


@pytest.mark.asyncio
async def test_attribution_records_the_captured_provenance_row_verbatim(
    acceptance: Acceptance,
) -> None:
    """A candidate WITH a prospectively captured ``candidate_provenance``
    row (see ``record_provenance``/``record_provenance_in``,
    ``role_packages.py``) is attributed from that frozen row --
    ``attribution_source == 'provenance'`` -- with exactly the values
    captured at emission, regardless of what
    ``ReviewService.attribution`` resolves live at review time (unset
    here, to prove the provenance row alone is sufficient)."""

    policy = {"experiment": "pr2-throughput", "max_slices": 6}
    store = RolePackageStore(acceptance.database)
    implementer_snapshot = resolve_snapshot(
        RolePackageSource(
            package_id="implementer-v1",
            role="implementer",
            instructions="do the work",
            required_skills=(),
            optional_skills=(),
            goal="ship it",
            policy={},
            binding={},
        )
    )
    merger_snapshot = resolve_snapshot(
        RolePackageSource(
            package_id="merger-v1",
            role="merger",
            instructions="review the work",
            required_skills=(),
            optional_skills=(),
            goal="merge it",
            policy={},
            binding={},
        )
    )
    store.bind("cell-demo", 1, implementer_snapshot)
    store.bind("thr_demo", 1, merger_snapshot)
    store.record_provenance(
        candidate_sha=GOOD,
        project_key="demo",
        issue_id="ENG-9",
        event_id="evt-provenance-seed",
        implementer_seat_id="cell-demo",
        implementer_generation=1,
        implementer_package_hash=implementer_snapshot.content_hash,
        merger_thread_id="thr_demo",
        merger_generation=1,
        merger_package_hash=merger_snapshot.content_hash,
        software_revision="a1b2c3d",
        policy_hash=policy_hash(policy),
        experiment_id="exp-pr2-throughput",
        variant_id="variant-b",
    )

    await acceptance.submit("ENG-9", sha=GOOD)

    recorded = acceptance.service._role_packages.attribution(GOOD, "demo", "ENG-9")
    assert recorded is not None
    assert recorded.attribution_source == "provenance"
    assert recorded.implementer_package_hash == implementer_snapshot.content_hash
    assert recorded.merger_package_hash == merger_snapshot.content_hash
    assert recorded.software_revision == "a1b2c3d"
    assert recorded.policy_hash == policy_hash(policy)
    assert recorded.experiment_id == "exp-pr2-throughput"
    assert recorded.variant_id == "variant-b"


@pytest.mark.asyncio
async def test_attribution_failure_does_not_prevent_candidate_recording(
    acceptance: Acceptance,
) -> None:
    class FailingStore:
        def record_attribution(self, *args: Any, **kwargs: Any) -> Any:
            raise RolePackageConflict("boom")

    acceptance.service._role_packages = FailingStore()

    outcome = await acceptance.submit("ENG-9", sha=GOOD)

    # The candidate is durably recorded and merged exactly as if
    # attribution had never been wired at all -- attribution is derived
    # metadata, never a gate on the durable candidate fact.
    assert outcome.state == "merged"
    assert acceptance.queue.get("ENG-9").state is IssueState.DONE


@pytest.mark.asyncio
async def test_gated_merge_holds_for_operator_acceptance(
    acceptance: Acceptance,
) -> None:
    """INFRA-198 J1: a merge records implementation completion, not
    operator acceptance — the gated canonical flow holds short of Done,
    returns Linear to the operator, and dispatches the acceptance
    action as one durable assignment bound to the live project cell."""

    acceptance.seat_cell()
    acceptance.gates.require(
        "ENG-9",
        instruction_id="chat-accept-eng-9",
        predicates=("live_smoke", "operator_signoff"),
    )

    outcome = await acceptance.submit("ENG-9", sha=GOOD)

    assert outcome.state == "merged"
    assert acceptance.linear.targets == [
        ("ENG-9", "Review", "operator"),
        ("ENG-9", "In Development", "operator"),
    ]
    assert acceptance.queue.get("ENG-9").state is IssueState.POST_MERGE_ACCEPTANCE
    rows = acceptance.database.execute(
        "SELECT * FROM lead_assignments WHERE issue_id = 'ENG-9'"
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["state"] == "published"
    assert rows[0]["instruction_id"] == "chat-accept-eng-9"
    assert rows[0]["queue_transition"] == "review->post_merge_acceptance"
    assert rows[0]["cell_id"] == "cell-demo"
    assert rows[0]["session_id"] == "11111111-1111-4111-8111-111111111111"
    # The gate itself is untouched by the merge: still pending.
    assert acceptance.gates.pending("ENG-9") is True


@pytest.mark.asyncio
async def test_satisfied_gate_completes_exactly_like_today(
    acceptance: Acceptance,
) -> None:
    """A satisfied gate restores the ordinary Done path byte-for-byte."""

    acceptance.gates.require(
        "ENG-9", instruction_id="chat-accept-eng-9", predicates=("live_smoke",)
    )
    acceptance.gates.satisfy("ENG-9", evidence={"live_smoke": "receipt-1"})

    outcome = await acceptance.submit("ENG-9", sha=GOOD)

    assert outcome.state == "merged"
    assert acceptance.linear.targets == [
        ("ENG-9", "Review", "operator"),
        ("ENG-9", "Done", "operator"),
    ]
    assert acceptance.queue.get("ENG-9").state is IssueState.DONE


@pytest.mark.asyncio
async def test_next_intake_reconciles_prior_merge_exactly_once(
    acceptance: Acceptance,
) -> None:
    await acceptance.submit("ENG-9", sha=GOOD)
    acceptance.ci.results[merge_sha_for(GOOD)] = CiCheck(
        outcome="success", reason="all workflows succeeded"
    )
    outcome = await acceptance.submit("ENG-11", sha=THIRD, pr_number=15)
    assert outcome.state == "merged"
    assert acceptance.ci.calls == [merge_sha_for(GOOD)]
    assert [item.merge_sha for item in acceptance.window.unresolved_items("demo")] == [
        merge_sha_for(THIRD)
    ]


def _ledger_row(acceptance: Acceptance, merge_sha: str) -> dict[str, Any]:
    row = acceptance.database.execute(
        "SELECT * FROM ci_merge_ledger WHERE merge_sha = ?", (merge_sha,)
    ).fetchone()
    return dict(row)


@pytest.mark.asyncio
async def test_prior_ci_failure_blocks_intake_with_critical_packet(
    acceptance: Acceptance,
) -> None:
    """INFRA-249 (PR #176, commit 01a829ac): ``CircleCiIntakeGate.validate``
    (``ci_window.py``) owns a failed merge to its OWN source branch only --
    ``if packet is not None and candidate.branch != packet.branch: return``
    keeps an unrelated issue's lane moving while that branch awaits repair.
    A same-branch retry on ENG-9 is still blocked with the durable Critical
    packet; ENG-11's unrelated branch is then admitted and merged without
    ever closing, consuming, or superseding that repair identity."""

    await acceptance.submit("ENG-9", sha=GOOD)
    acceptance.ci.results[merge_sha_for(GOOD)] = CiCheck(
        outcome="failure", reason="workflow build failed", evidence=("build: failed",)
    )

    # ``acceptance.admission.admit`` is called directly (not through
    # ``acceptance.submit``'s full review/merge wrapper), exactly
    # mirroring ``merger_turns.py``'s own settlement-time handling of
    # ``PriorMergeFailed`` (INFRA-249 Part A): the blocked wake is
    # released ``deferred`` (recoverable), never left dangling.
    event, _branch, _number = acceptance.prepare("ENG-9", sha=FOURTH, pr_number=17)
    with pytest.raises(CandidateRejected) as rejected:
        acceptance.admission.admit("demo", event, received_generation=1)
    assert acceptance.merger.release_delivered_wake(
        "demo", event.event_id, outcome="deferred"
    )
    packet = rejected.value.packet
    assert packet.severity == "Critical"
    assert packet.reviewed_sha == GOOD
    assert packet.branch == "feature/eng-9"
    assert acceptance.ci.calls == [merge_sha_for(GOOD)]
    assert len(acceptance.github.merge_calls) == 1
    ledger_before_unrelated_merge = _ledger_row(acceptance, merge_sha_for(GOOD))
    assert ledger_before_unrelated_merge["state"] == "failed"

    outcome = await acceptance.submit("ENG-11", sha=THIRD, pr_number=15)

    # The unrelated branch is admitted and merged -- CI is never queried
    # again for it, since the durable failure short-circuits ENG-9's own
    # lane and ENG-11's own lane never touches it.
    assert outcome.state == "merged"
    assert acceptance.ci.calls == [merge_sha_for(GOOD)]
    assert acceptance.github.merge_calls[-2]["expected_head_sha"] == GOOD
    assert acceptance.github.merge_calls[-1]["expected_head_sha"] == THIRD
    assert len(acceptance.github.merge_calls) == 2

    # The unrelated merge neither closed, consumed, nor superseded ENG-9's
    # repair identity: the ledger row and stored packet are byte-identical
    # to what the same-branch block itself produced.
    assert _ledger_row(acceptance, merge_sha_for(GOOD)) == ledger_before_unrelated_merge
    repair_identity = acceptance.window.stored_failure("demo")
    assert repair_identity == packet


@pytest.mark.asyncio
async def test_two_unresolved_merges_defer_a_third(acceptance: Acceptance) -> None:
    await acceptance.submit("ENG-9", sha=GOOD)
    await acceptance.submit("ENG-11", sha=THIRD, pr_number=15)
    assert len(acceptance.window.unresolved_items("demo")) == 2
    with pytest.raises(CandidateRejected, match="deferred"):
        await acceptance.submit("ENG-12", sha=FOURTH, pr_number=16)
    assert len(acceptance.github.merge_calls) == 2
    assert len(acceptance.window.unresolved_items("demo")) == 2


@pytest.mark.asyncio
async def test_stale_head_after_approval_never_merges(
    acceptance: Acceptance,
) -> None:
    event, branch, number = acceptance.prepare("ENG-9", GOOD)
    admitted = acceptance.admission.admit("demo", event, received_generation=1)
    verdict = parse_verdict(
        json.dumps(
            {
                "verdict": "approved",
                "repository": REPOSITORY,
                "branch": branch,
                    "reviewed_sha": GOOD,
                "packets": [],
            }
        ),
        expected=VerdictBinding(REPOSITORY, branch, GOOD),
    ).with_pr_number(number)
    review = await acceptance.service.record_verdict(admitted, "ENG-9", verdict)
    # The lead pushes again before the merge runs.
    acceptance.github.full_pulls[number] = open_pull(
        number=number, head_sha=THIRD, head_ref=branch
    )
    outcome = await acceptance.service.merge_approved(review.review_id)
    assert outcome.state == "stale"
    assert acceptance.github.merge_calls == []
    assert acceptance.linear.targets == [("ENG-9", "Review", "operator")]
    assert acceptance.queue.get("ENG-9").state is IssueState.REVIEW


@pytest.mark.asyncio
async def test_merge_block_leaves_review_open(acceptance: Acceptance) -> None:
    acceptance.github.merge_error = MergeBlocked("base moved")
    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "blocked"
    assert acceptance.linear.targets == [("ENG-9", "Review", "operator")]
    assert acceptance.window.unresolved_items("demo") == ()
    assert acceptance.queue.get("ENG-9").state is IssueState.REVIEW


@pytest.mark.asyncio
async def test_proof_failure_requires_reconciliation_not_done(
    acceptance: Acceptance,
) -> None:
    event, branch, number = acceptance.prepare("ENG-9", GOOD)
    acceptance.git.ancestor[(merge_sha_for(GOOD), "origin/main")] = False
    admitted = acceptance.admission.admit("demo", event, received_generation=1)
    verdict = parse_verdict(
        json.dumps(
            {
                "verdict": "approved",
                "repository": REPOSITORY,
                "branch": branch,
                    "reviewed_sha": GOOD,
                "packets": [],
            }
        ),
        expected=VerdictBinding(REPOSITORY, branch, GOOD),
    ).with_pr_number(number)
    outcome = await acceptance.service.complete_review(admitted, "ENG-9", verdict)
    assert outcome.state == "reconciliation_required"
    assert acceptance.linear.targets == [("ENG-9", "Review", "operator")]
    assert acceptance.window.unresolved_items("demo") == ()


@pytest.mark.asyncio
async def test_merge_approved_is_idempotent_after_restart(
    acceptance: Acceptance,
) -> None:
    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    replay = await acceptance.service.merge_approved(outcome.review_id)
    assert replay == outcome
    assert len(acceptance.github.merge_calls) == 1
    assert len(acceptance.linear.targets) == 2


@pytest.mark.asyncio
async def test_qa_rejection_returns_work_to_the_lead(acceptance: Acceptance) -> None:
    outcome = await acceptance.submit("ENG-10", sha=GOOD, qa_origin="ryan_assigned")
    assert acceptance.linear.last_target == ("ENG-10", "QA", "ryan")

    rejection = await acceptance.service.reject_from_qa(
        "ENG-10", reason="settings page still 500s", evidence="QA-run-42"
    )
    assert rejection.state == "qa_rejected"
    assert rejection.review_id == outcome.review_id
    assert acceptance.linear.last_target == ("ENG-10", "In Development", "operator")
    assert acceptance.claude.last_packet.reviewed_sha == GOOD
    assert acceptance.claude.last_packet.evidence == "settings page still 500s"
    assert acceptance.queue.get("ENG-10").state is IssueState.IN_DEVELOPMENT
    assert acceptance.service.current_review("ENG-10") is None

    corrected = await acceptance.submit("ENG-10", sha=THIRD, pr_number=15)
    assert corrected.state == "merged"
    assert acceptance.linear.last_target == ("ENG-10", "QA", "ryan")


@pytest.mark.asyncio
async def test_rejecting_unmerged_work_fails_closed(acceptance: Acceptance) -> None:
    with pytest.raises(ValueError, match="merged"):
        await acceptance.service.reject_from_qa(
            "ENG-9", reason="nothing merged", evidence="none"
        )


# -- INFRA-198: post-merge settlement releases the development lane --------


class LaneGit:
    """Clean, pushed worktree: the shape merged work always leaves."""

    def __init__(self, *, contains: bool = True) -> None:
        self.contains = contains
        self.head = "c" * 40

    def status_of(self, path: Path) -> WorktreeStatus:
        return WorktreeStatus(modified=(), untracked=())

    def head_sha(self, path: Path) -> str:
        return self.head

    def branch(self, path: Path) -> str | None:
        return "feature/eng-9"

    def head_message(self, path: Path) -> str:
        return "merged work"

    def ahead(self, path: Path) -> int | None:
        return 0

    def add_all(self, path: Path) -> None:  # pragma: no cover - clean tree
        raise AssertionError("a clean worktree is never committed")

    def commit(self, path: Path, message: str) -> str:  # pragma: no cover
        raise AssertionError("a clean worktree is never committed")

    def push(self, path: Path, remote: str, branch: str) -> None:
        return None

    def fetch(self, path: Path, remote: str, branch: str) -> None:
        return None

    def remote_contains(
        self, path: Path, sha: str, remote: str, branch: str
    ) -> bool:
        return self.contains

    def worktree_remove(self, repo_path: Path, path: Path) -> None:
        return None

    def worktree_prune(self, repo_path: Path) -> None:
        return None

    def worktree_list(self, repo_path: Path) -> tuple[str, ...]:
        return ()


class LaneRegistry:
    def active(self, project_key: str | None = None) -> tuple[Any, ...]:
        return ()

    def request_stop(self, lease_id: str, checkpoint_id: str) -> Any:
        raise AssertionError("no process lease is bound in this lane")


def lease_lane(acceptance: Acceptance, *, contains: bool = True) -> str:
    """Give ENG-9 the development-lane lease its merged work occupied."""

    leases = WorktreeLeases(acceptance.database, acceptance.events)
    acceptance.service.worktrees = leases
    acceptance.service.custodian = WorktreeCustodian(
        leases, LaneRegistry(), LaneGit(contains=contains)
    )
    return leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id="ENG-9",
            repo_path="/repo/demo",
            path="/repo/demo-issue-ENG-9",
            branch="feature/eng-9",
            remote="origin",
        )
    ).lease_id


def lane_states(acceptance: Acceptance) -> list[str]:
    return [
        str(row["state"])
        for row in acceptance.database.execute(
            "SELECT state FROM worktree_leases WHERE issue_id = 'ENG-9'"
        ).fetchall()
    ]


def lane_row(acceptance: Acceptance) -> Any:
    rows = acceptance.database.execute(
        "SELECT * FROM worktree_leases WHERE issue_id = 'ENG-9'"
    ).fetchall()
    assert len(rows) == 1
    return rows[0]


def settle_pending_wake(acceptance: Acceptance, *, issue_id: str = "ENG-9") -> None:
    """Clear the merge's own ``wake_deliveries`` obligation out of band,
    exactly as the lead's ordinary wake-processing turn eventually would
    -- so a later best-effort ``reclaim_requested`` attempt (the daemon
    tick, sibling S3) is no longer blocked by it."""

    with acceptance.database.transaction() as connection:
        connection.execute(
            "UPDATE wake_deliveries SET state = 'completed' "
            "WHERE project_key = 'demo' AND issue_id = ?",
            (issue_id,),
        )


@pytest.mark.asyncio
async def test_gated_merge_settles_out_of_the_development_lane(
    acceptance: Acceptance,
) -> None:
    """INFRA-198/INFRA-386: merged, held work durably enqueues a lane
    cleanup request the moment it settles. The immediate best-effort
    reclaim attempt legitimately defers behind the merge's own still-
    pending wake obligation -- nothing is lost or force-released; it
    drains once that clears (the daemon tick, sibling S3)."""

    acceptance.seat_cell()
    acceptance.gates.require(
        "ENG-9",
        instruction_id="chat-accept-eng-9",
        predicates=("operator_signoff",),
    )
    lease_lane(acceptance)

    outcome = await acceptance.submit("ENG-9", sha=GOOD)

    assert outcome.state == "merged"
    assert acceptance.queue.get("ENG-9").state is IssueState.POST_MERGE_ACCEPTANCE
    row = lane_row(acceptance)
    assert row["state"] == "active"
    assert row["cleanup_requested_at"] is not None
    assert acceptance.gates.pending("ENG-9") is True


@pytest.mark.asyncio
async def test_settlement_replay_settles_the_lane_exactly_once(
    acceptance: Acceptance,
) -> None:
    """Replaying settlement for settled work is a durable no-op: the
    cleanup request is enqueued exactly once (a replay's CAS misses and
    writes nothing), and the still-deferred lease is left exactly as
    found."""

    acceptance.seat_cell()
    acceptance.gates.require(
        "ENG-9",
        instruction_id="chat-accept-eng-9",
        predicates=("operator_signoff",),
    )
    lease_lane(acceptance)
    await acceptance.submit("ENG-9", sha=GOOD)
    before = lane_row(acceptance)

    repairs = await acceptance.service.reconcile_acceptance("demo")

    assert [repair.action for repair in repairs] == ["held"]
    after = lane_row(acceptance)
    assert after["state"] == before["state"] == "active"
    assert after["cleanup_requested_at"] == before["cleanup_requested_at"]
    rows = acceptance.database.execute(
        "SELECT * FROM lead_assignments WHERE issue_id = 'ENG-9' "
        "AND state != 'superseded'"
    ).fetchall()
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_unprovable_lease_is_left_active_not_force_released(
    acceptance: Acceptance,
) -> None:
    """No remote proof and an acceptance gate still pending: the merge's
    own immediate best-effort reclaim attempt defers -- the lease stays
    exactly as found, never force-released, regardless of which
    obligation (an unproven HEAD or the pending gate) it reports first.
    ``WorktreeCustodian``'s own suite (``tests/test_worktrees.py``)
    proves the ``no_retention_evidence`` outcome in isolation; this only
    proves ``_settle_development_lane`` never forces a release through
    it."""

    acceptance.seat_cell()
    acceptance.gates.require(
        "ENG-9",
        instruction_id="chat-accept-eng-9",
        predicates=("operator_signoff",),
    )
    lease_lane(acceptance, contains=False)

    outcome = await acceptance.submit("ENG-9", sha=GOOD)

    assert outcome.state == "merged"
    assert lane_states(acceptance) == ["active"]
    row = lane_row(acceptance)
    assert row["cleanup_requested_at"] is not None
    assert acceptance.queue.get("ENG-9").state is IssueState.POST_MERGE_ACCEPTANCE


@pytest.mark.asyncio
async def test_ordinary_merge_also_settles_the_lane(
    acceptance: Acceptance,
) -> None:
    """Ungated merged work enqueues the lane's cleanup on the Done path
    too, and reclaims it for real once the merge's own wake obligation
    clears."""

    lease_lane(acceptance)

    await acceptance.submit("ENG-9", sha=GOOD)

    assert acceptance.queue.get("ENG-9").state is IssueState.DONE
    row = lane_row(acceptance)
    assert row["state"] == "active"
    assert row["cleanup_requested_at"] is not None

    settle_pending_wake(acceptance)
    result = acceptance.service.custodian.reclaim_requested(
        "demo",
        limit=1,
        # Past the 1-minute backoff the earlier deferred attempt
        # recorded (INFRA-386: the drain skips a row until its own
        # ``cleanup_next_after``); the daemon tick would simply run
        # again later -- this just fast-forwards past that wait.
        now=datetime.now(UTC) + timedelta(minutes=5),
        integration_branch="main",
    )

    assert [item["lease_id"] for item in result["reclaimed"]] == [row["lease_id"]]
    assert lane_states(acceptance) == ["reclaimed"]
