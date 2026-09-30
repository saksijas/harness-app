"""INFRA-288: end-to-end aggregate-PR stacking (Sol correction 23a25779).

Exercises the operator's chosen "one open integration PR with Merger-owned
stacking" path against the PR2 production fixture shape: PR 3605 on
``feature/1ALL-3276`` is open, and DSCR 3148's candidate is independently
pushed from the same integrated base on its own branch and cannot enter
normal (own-PR) review.

The corrected protocol these tests pin, end to end:

``designate`` (binds the pull request AND its founding review) ->
candidate admission (binds {pull request, designation revision, head}
onto the stack candidate's own review) -> independent review -> ``prepare``
(revision + prior-head compare-and-set, journalled publication intent) ->
the Merger's external push -> ``stack`` (live-head probe, member recorded,
head and revision advanced, intent cleared, one transaction) -> the
FOUNDING review's merge (with its real landing proof) -> member settlement
-> ``reconcile`` (idempotent convergence of every crash window).

Every piece is real and disposable: a real, migrated ``Database``, the real
``ReviewService``/``CiWindow``/``CandidateAdmission``/``GitHubIntakeGate``/
``AggregatePrCoordinator`` composed as production wires them (via the
existing ``tests.integration.test_codex_merge_acceptance.Acceptance``
harness), a FAKE GitHub client (no network), and a REAL temporary git
repository on disk -- including a REAL ``git merge --squash`` commit whose
tree equals the combined head but whose ancestry does not contain it, which
is the exact relation packet 4 requires the landing proof to handle.
Nothing here is committed, stashed, or pushed to the surrounding checkout.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import pytest

from hermes_orchestrator.aggregate_exclusion import AggregateExcluder
from hermes_orchestrator.ci_repair_custody import CiRepairCustody
from hermes_orchestrator.ci_settlement import CiSettlementTick
from hermes_orchestrator.ci_window import CircleCiIntakeGate
from hermes_orchestrator.circleci import CiCheck, CircleCiError
from hermes_orchestrator.codex_merger import CodexMerger
from hermes_orchestrator.codex_queue import CANDIDATE_QUEUED, QueueDeliveryResult
from hermes_orchestrator.config import ProjectConfig
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest, IssueState
from hermes_orchestrator.emission import CandidateEmitter
from hermes_orchestrator.git import GitVerifier, WorktreeGit
from hermes_orchestrator.github import MergeResult
from hermes_orchestrator.lead_outbox import LeadCorrectionOutbox
from hermes_orchestrator.manifests import (
    MANIFEST_VERSION,
    CandidateManifest,
    read_manifest_snapshot,
    wake_event_for,
    write_manifest,
)
from hermes_orchestrator.merge import (
    AUTHORITY_INTEGRATION,
    GATE_FAILING,
    GATE_PENDING,
    GATE_WRONG_HEAD,
    STACK_BINDING_CUSTODY_REPLACED,
    AggregatePrConflict,
    AggregatePrCoordinator,
    AggregatePrHeadDrift,
    AggregatePrPushUnlanded,
    AggregatePrRevisionStale,
    GitHubIntakeGate,
    IntegrationMerge,
    MergeEvidence,
    MergeGateRefusal,
    MergeIntent,
    PreviewDeploymentEvidence,
    ProvenMerge,
    RoutedMergeEvidence,
    StackBindingUnavailable,
    StackMemberRejected,
    _digest,
    consume_admitted_binding,
    prove_stack_admission,
)
from hermes_orchestrator.merge_flow import MergeFlow
from hermes_orchestrator.review_intake import (
    CandidateAdmission,
    CandidateRejected,
    CompositeIntakeGate,
    OpenPullRequestOccupied,
    StackBaseUnproven,
)
from hermes_orchestrator.reviews import (
    ADMINISTRATIVE_STALE_REASON,
    MEMBER_REFUSAL_EQUALS_COMBINED_HEAD,
    MEMBER_REFUSAL_MEMBERSHIP_UNRECORDED,
    MEMBER_REFUSAL_MERGE_SHA_RECORDED,
    MEMBER_REFUSAL_NO_RECORDED_APPROVAL,
    MEMBER_REFUSAL_NOT_ADMINISTRATIVE,
    MEMBER_REFUSAL_SETTLEMENT_UNAVAILABLE,
    STACK_MEMBER_RECORDED,
)
from hermes_orchestrator.settlement import REVOKED_FOR_REWORK
from hermes_orchestrator.verdicts import VerdictBinding, parse_verdict
from hermes_orchestrator.worktrees import WorktreeLeaseInput, WorktreeLeases
from tests.integration.test_codex_merge_acceptance import (
    NOW,
    REPOSITORY,
    Acceptance,
)
from tests.pull_request_ownership_fixtures import seed_harness_pull
from tests.test_emission import clean_git
from tests.test_merge import FakeGit, open_pull, open_summary
from tests.test_review_intake import NullRpc, stored_channel

PR_NUMBER = 3605
FOUNDING_BRANCH = "feature/1ALL-3276"
STACK_BRANCH = "feature/dscr-3148"
SECOND_STACK_BRANCH = "feature/dscr-3149"
#: INFRA-361: the PR2 incident had THREE members on one aggregate
#: (1ALL-3148, 1ALL-3046, 1ALL-3033), so the settlement tests need a real
#: third independent candidate and a real cumulative head containing all
#: three.
THIRD_STACK_BRANCH = "feature/dscr-3046"
RENEWED_BRANCH = "feature/dscr-3148-renewed"

_GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "hermes-test",
    "GIT_AUTHOR_EMAIL": "hermes-test@example.com",
    "GIT_COMMITTER_NAME": "hermes-test",
    "GIT_COMMITTER_EMAIL": "hermes-test@example.com",
}


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        env=_GIT_ENV,
        check=True,
    )
    return result.stdout.strip()


def _commit(repo: Path, path: str, content: str, message: str) -> str:
    (repo / path).write_text(content, encoding="utf-8")
    _git(repo, "add", path)
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


@dataclass(frozen=True, slots=True)
class RealRepo:
    """A real, disposable git checkout with the PR2 fixture's shape."""

    checkout: Path
    main_head: str
    candidate_a: str
    candidate_b: str
    ancestor_combined_head: str
    squash_sha: str
    renewed_candidate: str
    rewritten_combined_head: str
    #: Sol correction b0507ba1 packet 3: a SECOND independent member, the
    #: cumulative head that adds it on top of the tracked prior head, and
    #: the non-cumulative head that adds it while DROPPING the first
    #: member (and therefore the tracked prior head) entirely.
    candidate_c: str
    cumulative_second_head: str
    dropped_first_member_head: str
    cumulative_squash_sha: str
    #: INFRA-361: a THIRD independent member, the cumulative head that adds
    #: it on top of the two-member head, and a REAL squash landing of that
    #: three-member head (same tree, integration base as its only parent).
    candidate_d: str = ""
    cumulative_third_head: str = ""
    cumulative_third_squash_sha: str = ""


def build_real_repo(tmp_path: Path) -> RealRepo:
    """Build the PR2 fixture's git shape for real, on disk.

    ``main`` has one commit (the "3160e331"-equivalent integrated base);
    ``FOUNDING_BRANCH`` (PR 3605) and ``STACK_BRANCH`` (DSCR 3148) each
    branch from it independently with their own commit; a real ``git merge
    --no-ff`` produces the "ancestor" combined head a clean stack
    incorporates as.

    Two further real objects exist for the correction's own proofs:

    - ``squash_sha`` -- a REAL ``git merge --squash`` commit on ``main``
      whose tree is byte-identical to the combined head's but whose only
      parent is the integration base, so the combined head is NOT its
      ancestor. This is the relation GitHub produces for every squash
      merge, and the relation the old member proof made unsatisfiable.
    - ``renewed_candidate`` / ``rewritten_combined_head`` -- a
      conflict-resolved REWRITE: a different commit for the same work, and
      a combined head built from the founding commit plus that rewrite, so
      the ORIGINAL candidate is genuinely not contained in it.
    """

    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare", "-b", "main")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    _git(checkout, "init", "-b", "main")
    _git(checkout, "remote", "add", "origin", str(origin))

    main_head = _commit(checkout, "README.md", "integrated base\n", "initial")
    _git(checkout, "push", "origin", "main")

    _git(checkout, "checkout", "-b", FOUNDING_BRANCH)
    candidate_a = _commit(checkout, "a.py", "a = 1\n", "candidate A (PR 3605)")
    _git(checkout, "push", "origin", FOUNDING_BRANCH)

    _git(checkout, "checkout", "main")
    _git(checkout, "checkout", "-b", STACK_BRANCH)
    candidate_b = _commit(checkout, "b.py", "b = 1\n", "candidate B (DSCR 3148)")
    _git(checkout, "push", "origin", STACK_BRANCH)

    _git(checkout, "checkout", "main")
    _git(checkout, "checkout", "-b", SECOND_STACK_BRANCH)
    candidate_c = _commit(checkout, "c.py", "c = 1\n", "candidate C (DSCR 3149)")
    _git(checkout, "push", "origin", SECOND_STACK_BRANCH)

    _git(checkout, "checkout", "main")
    _git(checkout, "checkout", "-b", THIRD_STACK_BRANCH)
    candidate_d = _commit(checkout, "d.py", "d = 1\n", "candidate D (DSCR 3046)")
    _git(checkout, "push", "origin", THIRD_STACK_BRANCH)

    _git(checkout, "checkout", "main")
    _git(checkout, "checkout", "-b", RENEWED_BRANCH)
    renewed_candidate = _commit(
        checkout, "b.py", "b = 2\n", "candidate B2 (DSCR 3148, conflict-resolved)"
    )
    _git(checkout, "push", "origin", RENEWED_BRANCH)

    _git(checkout, "checkout", FOUNDING_BRANCH)
    _git(checkout, "merge", "--no-ff", "-m", "stack DSCR 3148", STACK_BRANCH)
    combined = _git(checkout, "rev-parse", "HEAD")
    _git(checkout, "push", "origin", FOUNDING_BRANCH)

    # Packet 3's CUMULATIVE second publication: the tracked prior head
    # (``combined``) with candidate C merged on top of it.
    _git(checkout, "checkout", "-b", "cumulative-second", combined)
    _git(checkout, "merge", "--no-ff", "-m", "stack DSCR 3149",
         SECOND_STACK_BRANCH)
    cumulative_second_head = _git(checkout, "rev-parse", "HEAD")

    # INFRA-361's THREE-member cumulative head: the two-member head with
    # candidate D merged on top of it.
    _git(checkout, "checkout", "-b", "cumulative-third", cumulative_second_head)
    _git(checkout, "merge", "--no-ff", "-m", "stack DSCR 3046",
         THIRD_STACK_BRANCH)
    cumulative_third_head = _git(checkout, "rev-parse", "HEAD")

    # Packet 3's counter-example: candidate C on the FOUNDING commit
    # alone, so the tracked prior head -- and with it candidate B -- is
    # dropped outright.
    _git(checkout, "checkout", "-b", "dropped-first", candidate_a)
    _git(checkout, "merge", "--no-ff", "-m", "drop DSCR 3148",
         SECOND_STACK_BRANCH)
    dropped_first_member_head = _git(checkout, "rev-parse", "HEAD")

    # The conflict-resolved rewrite: founding commit + the RENEWED
    # candidate, deliberately NOT containing the original candidate B.
    _git(checkout, "checkout", "-b", "rewritten-head", candidate_a)
    _git(checkout, "merge", "--no-ff", "-m", "stack DSCR 3148 (rewritten)",
         RENEWED_BRANCH)
    rewritten_combined_head = _git(checkout, "rev-parse", "HEAD")

    # A REAL squash landing of the combined head onto main: same tree,
    # different ancestry (its only parent is the integration base).
    _git(checkout, "checkout", "-b", "squash-one", "main")
    _git(checkout, "merge", "--squash", combined)
    _git(checkout, "commit", "-m", "squash merge PR 3605")
    squash_sha = _git(checkout, "rev-parse", "HEAD")

    # The same, for the two-member cumulative head.
    _git(checkout, "checkout", "-b", "squash-two", "main")
    _git(checkout, "merge", "--squash", cumulative_second_head)
    _git(checkout, "commit", "-m", "squash merge PR 3605 (two members)")
    cumulative_squash_sha = _git(checkout, "rev-parse", "HEAD")

    # The same, for the THREE-member cumulative head (INFRA-361).
    _git(checkout, "checkout", "-b", "squash-three", "main")
    _git(checkout, "merge", "--squash", cumulative_third_head)
    _git(checkout, "commit", "-m", "squash merge PR 3605 (three members)")
    cumulative_third_squash_sha = _git(checkout, "rev-parse", "HEAD")

    _git(checkout, "checkout", "main")
    _git(checkout, "merge", "--ff-only", "squash-one")
    _git(checkout, "push", "origin", "main")
    _git(checkout, "checkout", FOUNDING_BRANCH)

    assert (
        _git(checkout, "rev-parse", f"{combined}^{{tree}}")
        == _git(checkout, "rev-parse", f"{squash_sha}^{{tree}}")
    )
    assert subprocess.run(
        ["git", "merge-base", "--is-ancestor", combined, squash_sha],
        cwd=checkout, env=_GIT_ENV,
    ).returncode != 0

    return RealRepo(
        checkout,
        main_head,
        candidate_a,
        candidate_b,
        combined,
        squash_sha,
        renewed_candidate,
        rewritten_combined_head,
        candidate_c,
        cumulative_second_head,
        dropped_first_member_head,
        cumulative_squash_sha,
        candidate_d,
        cumulative_third_head,
        cumulative_third_squash_sha,
    )


def real_projects(repo: RealRepo) -> dict[str, ProjectConfig]:
    return {
        "demo": ProjectConfig(
            linear_team="infrastructure",
            repo_path=repo.checkout,
            integration_branch="main",
            github_repo=REPOSITORY,
        )
    }


def use_real_git(harness: Acceptance, repo: RealRepo) -> None:
    """Point the harness's merge prover at the REAL repository.

    Packet 4 requires the landing proof to be exercised against a real
    squash commit, not a fake whose ancestry dictionary can be told to
    report an impossible relation.
    """

    harness.service._merge = IntegrationMerge(
        projects=real_projects(repo),
        github=harness.guarded_github,
        git=GitVerifier(),
    )


def set_live_pull(harness: Acceptance, head_sha: str, **overrides: Any) -> None:
    """Point the fake GitHub at one open aggregate pull request.

    INFRA-532: the founding pull request is one the Harness published, so
    its durable ``candidate_pull_requests`` row is seeded (once) -- without
    it the ownership filter would hide it from every gate."""

    if (
        harness.database.execute(
            "SELECT 1 FROM candidate_pull_requests WHERE pr_number = ?",
            (PR_NUMBER,),
        ).fetchone()
        is None
    ):
        seed_harness_pull(
            harness.database,
            project_key="demo",
            repository=open_summary().repository,
            pr_number=PR_NUMBER,
            head_ref=overrides.get("head_ref", FOUNDING_BRANCH),
            head_sha=head_sha,
        )
    harness.github.open_pulls = (
        open_summary(
            number=PR_NUMBER,
            head_sha=head_sha,
            head_ref=overrides.get("head_ref", FOUNDING_BRANCH),
        ),
    )
    harness.github.full_pulls = {
        PR_NUMBER: open_pull(
            number=PR_NUMBER,
            head_sha=head_sha,
            head_ref=overrides.pop("head_ref", FOUNDING_BRANCH),
            **overrides,
        )
    }


async def prepare_and_admit(
    harness: Acceptance,
    admission: CandidateAdmission,
    *,
    issue_id: str,
    sha: str,
    base_sha: str,
    branch: str,
    event_id: str | None = None,
) -> tuple[str, Any]:
    """Prepare one candidate's provenance/queue/manifest and admit it,
    WITHOUT recording a verdict -- the caller records and (for the
    founding candidate only) drives the merge on its own schedule."""

    harness.seed_provenance(issue_id, sha)
    try:
        harness.queue.get(issue_id)
    except KeyError:
        harness.queue.admit(
            AdmissionRequest(
                issue_id=issue_id,
                project_key="demo",
                linear_priority=1,
                admitted_by="operator",
                instruction_id=f"chat-{issue_id}",
            )
        )
    harness.head = sha
    manifest = CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id=event_id or f"evt-{issue_id}",
        status="FABLE_READY",
        candidate_sha=sha,
        base_sha=base_sha,
        branch=branch,
        linear_issues=(issue_id,),
        changed_files=("src/app.py",),
        verification=(("uv run pytest -q", "passed"),),
        blockers=(),
        created_at=NOW.isoformat(),
    )
    path = write_manifest(harness.root, manifest, head_sha=sha)
    snapshot = read_manifest_snapshot(path, root=harness.root)
    event = wake_event_for(manifest, path)
    registration = harness.merger.register_wake("demo", event, manifest=snapshot)
    assert registration.state == "pending"
    assert harness.merger.record_wake_delivery_success(
        "demo",
        thread_id=registration.thread_id,
        generation=registration.generation,
        event_id=event.event_id,
        claim_token=registration.claim_token,
        candidate_sha=sha,
    )
    admitted = admission.admit("demo", event, received_generation=1)
    return event.event_id, admitted


async def record_approved(
    harness: Acceptance, admitted: Any, *, issue_id: str, sha: str, branch: str
) -> Any:
    binding = VerdictBinding(repository=REPOSITORY, branch=branch, reviewed_sha=sha)
    document: dict[str, Any] = {
        "verdict": "approved",
        "repository": REPOSITORY,
        "branch": branch,
        "reviewed_sha": sha,
        "packets": [],
    }
    verdict = parse_verdict(json.dumps(document), expected=binding).with_pr_number(
        PR_NUMBER
    )
    return await harness.service.record_verdict(admitted, issue_id, verdict)


def stack_admission(
    harness: Acceptance, repo: RealRepo, *, git: GitVerifier
) -> CandidateAdmission:
    """A SECOND, properly-wired ``CandidateAdmission`` sharing the
    harness's channels/database but composing a ``GitHubIntakeGate`` that
    knows about aggregate PRs (``database``/``git`` wired) and proves
    ancestry against the REAL repo -- exactly as ``merge_flow`` composes
    it in production."""

    return CandidateAdmission(
        channels=harness.merger,
        manifest_root=harness.root,
        branch_head=lambda project_key, branch: harness.head,
        base_policy=lambda project_key, base_sha: True,
        intake_gate=CompositeIntakeGate(
            (
                CircleCiIntakeGate(harness.window),
                GitHubIntakeGate(
                    projects=real_projects(repo),
                    github=harness.github,
                    database=harness.database,
                    git=git,
                ),
            )
        ),
    )


def coordinator_for(harness: Acceptance, repo: RealRepo, git: GitVerifier) -> Any:
    return AggregatePrCoordinator(
        projects=real_projects(repo),
        github=harness.github,
        git=git,
        database=harness.database,
        now=lambda: NOW,
    )


async def founding_review(harness: Acceptance, repo: RealRepo) -> Any:
    """Admit and approve the aggregate PR's OWN candidate, ordinarily."""

    set_live_pull(harness, repo.candidate_a)
    event_a, admitted_a = await prepare_and_admit(
        harness,
        harness.admission,
        issue_id="ENG-201",
        sha=repo.candidate_a,
        base_sha=repo.main_head,
        branch=FOUNDING_BRANCH,
    )
    record_a = await record_approved(
        harness,
        admitted_a,
        issue_id="ENG-201",
        sha=repo.candidate_a,
        branch=FOUNDING_BRANCH,
    )
    assert harness.merger.complete_admitted_wake("demo", event_a)
    assert record_a.state == "approved"
    assert record_a.stack_state is None  # not itself a stack member
    return record_a


async def admit_and_approve_member(
    harness: Acceptance,
    repo: RealRepo,
    git: GitVerifier,
    *,
    issue_id: str,
    sha: str,
    branch: str,
    event_id: str | None = None,
) -> Any:
    event, admitted = await prepare_and_admit(
        harness,
        stack_admission(harness, repo, git=git),
        issue_id=issue_id,
        sha=sha,
        base_sha=repo.main_head,
        branch=branch,
        event_id=event_id,
    )
    assert admitted.stack_binding is not None
    record = await record_approved(
        harness, admitted, issue_id=issue_id, sha=sha, branch=branch
    )
    assert harness.merger.complete_admitted_wake("demo", event)
    return record


def publish(
    coordinator: Any,
    harness: Acceptance,
    *,
    candidate_sha: str,
    combined_head_sha: str,
    expected_revision: int,
    renewed_review_id: str | None = None,
) -> Any:
    """prepare -> push -> stack: the only supported publication order."""

    coordinator.prepare(
        "demo",
        pr_number=PR_NUMBER,
        candidate_sha=candidate_sha,
        combined_head_sha=combined_head_sha,
        expected_revision=expected_revision,
        renewed_review_id=renewed_review_id,
    )
    set_live_pull(harness, combined_head_sha)
    return coordinator.stack(
        "demo",
        pr_number=PR_NUMBER,
        candidate_sha=candidate_sha,
        combined_head_sha=combined_head_sha,
    )


def prove_obligation(
    harness: Acceptance,
    head_sha: str,
    *,
    outcome: str = "success",
    reason: str = "every workflow succeeded",
) -> None:
    """Record the harness's REAL CI status port answer for one exact head.

    INFRA-361 (Sol correction 0d222b2c packet 1): the founding aggregate
    merge now refuses unless the project's configured exact-head
    obligations are durably successful. ``harness.ci`` is the same
    ``FakeStatusPort`` the merge window already reconciles through, and
    the gate's default evidence port reads it, so seeding an outcome here
    drives the REAL gate rather than bypassing it. Its default answer for
    an unseeded sha is ``nonterminal`` -- which the gate classifies as
    ``pending`` and refuses on.
    """

    harness.ci.results[head_sha] = CiCheck(outcome=outcome, reason=reason)


def finalize(
    coordinator: Any,
    harness: Acceptance | None = None,
    *,
    expected_revision: int | None = None,
    prove_ci: bool = True,
) -> Any:
    """``aggregate-pr finalize``: the ONE durable transition that ends the
    accepting phase and authorizes the tracked combined head.

    Sol correction b0507ba1 packet 1. Until this runs, the founding
    review's approval is recorded but its merge settlement is fenced
    through every entry in the system, so nothing merges and the
    aggregate cannot close.
    """

    row = coordinator.get("demo")
    finalized = coordinator.finalize(
        "demo",
        pr_number=PR_NUMBER,
        expected_revision=(
            row.revision if expected_revision is None else expected_revision
        ),
    )
    if harness is not None and prove_ci and finalized.finalized_head_sha:
        # INFRA-361: finalization authorizes the combined head; the
        # exact-head CI obligation for THAT head is what the merge gate
        # then requires. Tests that want a different gate outcome pass
        # ``prove_ci=False`` and seed their own.
        prove_obligation(harness, str(finalized.finalized_head_sha))
    return finalized


# --- packet 1 + packet 4: the whole protocol, with a REAL squash -----------


@pytest.mark.asyncio
async def test_two_reviewed_candidates_stack_and_integrate_with_distinct_gates(
    tmp_path: Path,
) -> None:
    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        use_real_git(harness, repo)
        record_a = await founding_review(harness, repo)

        coordinator = coordinator_for(harness, repo, git)
        designation = coordinator.designate("demo", PR_NUMBER, by="operator")
        assert designation.branch == FOUNDING_BRANCH
        assert designation.revision == 1
        assert designation.designation_revision == 1
        # Packet 1: the founding identity is EXPLICIT, never inferred.
        assert designation.founding_review_id == record_a.review_id

        record_b = await admit_and_approve_member(
            harness, repo, git,
            issue_id="ENG-202", sha=repo.candidate_b, branch=STACK_BRANCH,
        )
        assert record_b.state == "approved"
        assert record_b.stack_state == "pending"
        assert record_b.aggregate_pr_number == PR_NUMBER
        assert record_b.aggregate_revision == 1

        # Packet 1: a pending member never merges through ANY entry.
        deferred = await harness.service.merge_approved(record_b.review_id)
        assert deferred.state == "deferred"
        assert harness.github.merge_calls == []

        combined_head = repo.ancestor_combined_head
        member = publish(
            coordinator, harness,
            candidate_sha=repo.candidate_b,
            combined_head_sha=combined_head,
            expected_revision=designation.revision,
        )
        assert member.incorporation_kind == "ancestor"
        assert member.state == "stacked"
        assert harness.database.execute(
            "SELECT stack_state FROM reviews WHERE review_id = ?",
            (record_b.review_id,),
        ).fetchone()["stack_state"] == "stacked"

        # Packet 1: a STACKED member still never merges -- neither
        # through the direct drive nor through any settlement entry.
        assert (
            await harness.service.merge_approved(record_b.review_id)
        ).state == "deferred"
        assert (
            await harness.service._drive_merge(record_b.review_id)
        ).state == "deferred"
        assert harness.github.merge_calls == []

        # A replay of stack with the identical combined head is a no-op.
        replay = coordinator.stack(
            "demo", pr_number=PR_NUMBER, candidate_sha=repo.candidate_b,
            combined_head_sha=combined_head,
        )
        assert replay == member
        assert len(coordinator.members("demo", PR_NUMBER)) == 1

        # --- Sol correction b0507ba1 packet 1: nothing merges until the
        # aggregate is explicitly FINALIZED, and finalization records the
        # exact combined head it authorized.
        assert coordinator.get("demo").state == "accepting"
        assert (
            await harness.service.merge_approved(record_a.review_id)
        ).state == "deferred"
        assert harness.github.merge_calls == []
        finalized = finalize(coordinator, harness)
        assert finalized.state == "finalizing"
        assert finalized.finalized_head_sha == combined_head

        # --- the FOUNDING review merges the exact combined head, and
        # GitHub squashes it: the merge commit's tree equals the combined
        # head's tree, and the combined head is NOT its ancestor.
        harness.github.merge_result = MergeResult(repo.squash_sha, already_merged=False)
        outcome = await harness.service.merge_approved(record_a.review_id)
        assert outcome.state == "merged"
        assert outcome.merge_sha == repo.squash_sha
        assert harness.github.merge_calls[-1]["expected_head_sha"] == combined_head

        aggregate_after = harness.database.execute(
            "SELECT state, landed_merge_sha, landed_combined_head_sha, "
            "landed_relation FROM aggregate_pull_requests WHERE "
            "project_key = 'demo'"
        ).fetchone()
        assert aggregate_after["landed_merge_sha"] == repo.squash_sha
        assert aggregate_after["landed_combined_head_sha"] == combined_head
        assert aggregate_after["landed_relation"] == "combined_tree_equivalent"
        assert aggregate_after["state"] == "closed"

        # Both issues settle through their OWN completion gate, exactly
        # once, and each review keeps its own immutable identity.
        issue_ids = {target[0] for target in harness.linear.targets}
        assert issue_ids == {"ENG-201", "ENG-202"}
        review_a_after = harness.database.execute(
            "SELECT reviewed_sha, state, merge_sha FROM reviews WHERE review_id = ?",
            (record_a.review_id,),
        ).fetchone()
        review_b_after = harness.database.execute(
            "SELECT reviewed_sha, state, merge_sha, stack_state FROM reviews "
            "WHERE review_id = ?",
            (record_b.review_id,),
        ).fetchone()
        assert review_a_after["reviewed_sha"] == repo.candidate_a
        assert review_a_after["state"] == "merged"
        assert review_a_after["merge_sha"] == repo.squash_sha
        assert review_b_after["reviewed_sha"] == repo.candidate_b
        assert review_b_after["state"] == "merged"
        assert review_b_after["merge_sha"] == repo.squash_sha
        assert review_b_after["stack_state"] == "integrated"
        assert coordinator.members("demo", PR_NUMBER)[0].state == "integrated"

        # Exactly once: replaying the settlement pass adds no second
        # ``merge.proven`` event for either review.
        for review_id in (record_a.review_id, record_b.review_id):
            assert harness.database.execute(
                "SELECT count(*) AS n FROM events WHERE "
                "event_type = 'merge.proven' AND aggregate_id = ?",
                (review_id,),
            ).fetchone()["n"] == 1
        assert await harness.service.settle_stacked_members(
            "demo", PR_NUMBER, merge_sha=repo.squash_sha,
            combined_head_sha=combined_head, repository=REPOSITORY,
            integration_branch="main",
        ) == ()
        # Exactly one GitHub merge happened at all, and it was made
        # under the FOUNDING review's own effect id.
        assert len(harness.github.merge_calls) == 1
        assert harness.github.merge_calls[0]["effect_id"] == (
            f"merge:{record_a.review_id}"
        )
    finally:
        harness.close()


@pytest.mark.asyncio
async def test_resume_and_merge_settle_never_merge_under_a_member_review(
    tmp_path: Path,
) -> None:
    """Packet 1: run the settlement-resume entries -- the same method
    daemon startup, every intake boundary and ``merge-settle --project``
    all converge on -- while the member is PENDING, then while it is
    STACKED, and prove no GitHub merge is ever made under the member
    review's own identity."""

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        use_real_git(harness, repo)
        record_a = await founding_review(harness, repo)
        coordinator = coordinator_for(harness, repo, git)
        coordinator.designate("demo", PR_NUMBER, by="operator")
        record_b = await admit_and_approve_member(
            harness, repo, git,
            issue_id="ENG-202", sha=repo.candidate_b, branch=STACK_BRANCH,
        )

        # --- while PENDING. The founding review is itself resumable and
        # merges (correctly); the MEMBER never does.
        harness.github.merge_result = MergeResult(repo.squash_sha, already_merged=False)
        outcomes = {
            outcome.review_id: outcome
            for outcome in await harness.service.resume_settlements("demo")
        }
        assert outcomes[record_b.review_id].state == "deferred"
        assert all(
            call["effect_id"] == f"merge:{record_a.review_id}"
            for call in harness.github.merge_calls
        )
        member_row = harness.database.execute(
            "SELECT state, merge_sha, stack_state FROM reviews WHERE review_id = ?",
            (record_b.review_id,),
        ).fetchone()
        assert member_row["state"] == "approved"
        assert member_row["merge_sha"] is None
        assert member_row["stack_state"] == "pending"
    finally:
        harness.close()


@pytest.mark.asyncio
async def test_a_stale_head_result_never_authorizes_the_merge(
    tmp_path: Path,
) -> None:
    """The founding review binds to the TRACKED combined head only: a
    live head that has moved past it goes ``stale``, never merged."""

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        use_real_git(harness, repo)
        record_a = await founding_review(harness, repo)
        coordinator = coordinator_for(harness, repo, git)
        coordinator.designate("demo", PR_NUMBER, by="operator")
        record_b = await admit_and_approve_member(
            harness, repo, git,
            issue_id="ENG-202", sha=repo.candidate_b, branch=STACK_BRANCH,
        )
        assert record_b.stack_state == "pending"
        publish(
            coordinator, harness,
            candidate_sha=repo.candidate_b,
            combined_head_sha=repo.ancestor_combined_head,
            expected_revision=1,
        )
        finalize(coordinator, harness)
        # An out-of-band push moves the live head past the tracked one.
        set_live_pull(harness, repo.rewritten_combined_head)
        outcome = await harness.service.merge_approved(record_a.review_id)
        assert outcome.state == "stale"
        assert harness.github.merge_calls == []
    finally:
        harness.close()


# --- packet 2: admission binding ------------------------------------------


@pytest.mark.asyncio
async def test_intake_refuses_every_ineligible_aggregate_pull_request(
    tmp_path: Path,
) -> None:
    """Packet 2: the aggregate branch re-proves the FULL live identity at
    the real composed intake boundary -- closed, draft, retargeted base,
    moved branch, foreign head/base repository, unknown mergeability and
    head drift are all refused, each in its own vocabulary."""

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        await founding_review(harness, repo)
        coordinator = coordinator_for(harness, repo, git)
        coordinator.designate("demo", PR_NUMBER, by="operator")
        admission = stack_admission(harness, repo, git=git)
        harness.head = repo.candidate_b
        manifest = CandidateManifest(
            manifest_version=MANIFEST_VERSION,
            event_id="evt-ENG-202",
            status="FABLE_READY",
            candidate_sha=repo.candidate_b,
            base_sha=repo.main_head,
            branch=STACK_BRANCH,
            linear_issues=("ENG-202",),
            changed_files=("src/app.py",),
            verification=(("uv run pytest -q", "passed"),),
            blockers=(),
            created_at=NOW.isoformat(),
        )
        gate = admission._intake_gate

        def validate(**overrides: Any) -> None:
            set_live_pull(harness, overrides.pop("head_sha", repo.candidate_a),
                          **overrides)
            gate.validate("demo", manifest)

        # Structural refusals (never a self-resolving wait).
        for overrides, expected in (
            ({"draft": True}, "draft"),
            ({"base_ref": "develop"}, "integration branch"),
            ({"head_repository": "someone/fork"}, "repository"),
            ({"base_repository": "someone/fork"}, "repository"),
        ):
            with pytest.raises(CandidateRejected, match=expected):
                validate(**overrides)
        # A retargeted/renamed head branch stops matching the candidate's
        # own branch check AND the tracked designation.
        with pytest.raises(CandidateRejected):
            validate(head_ref="feature/moved")
        # A closed pull request never even reaches the aggregate branch.
        with pytest.raises(CandidateRejected, match="no longer open"):
            validate(state="closed")
        # Self-resolving windows keep their typed, non-defect outcomes.
        from hermes_orchestrator.review_intake import PullRequestMergeabilityUnknown

        with pytest.raises(PullRequestMergeabilityUnknown):
            validate(mergeable=None)
        with pytest.raises(StackBaseUnproven, match="tracked head"):
            validate(head_sha=repo.ancestor_combined_head)
        # And the clean case still admits, returning the exact binding.
        set_live_pull(harness, repo.candidate_a)
        binding = gate.validate("demo", manifest)
        assert binding is not None
        assert binding.aggregate_pr_number == PR_NUMBER
        assert binding.aggregate_revision == 1
        assert binding.aggregate_head_sha == repo.candidate_a
    finally:
        harness.close()


@pytest.mark.asyncio
async def test_a_redesignated_aggregate_refuses_the_earlier_binding(
    tmp_path: Path,
) -> None:
    """Packet 2: the designation is RELEASED and re-designated between
    the candidate's admission and its verdict -- the candidate carries
    the binding it was admitted under and must not silently bind to the
    replacement."""

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        await founding_review(harness, repo)
        coordinator = coordinator_for(harness, repo, git)
        coordinator.designate("demo", PR_NUMBER, by="operator")

        # Admission binds {pull request, designation revision, head}...
        event_b, admitted_b = await prepare_and_admit(
            harness,
            stack_admission(harness, repo, git=git),
            issue_id="ENG-202",
            sha=repo.candidate_b,
            base_sha=repo.main_head,
            branch=STACK_BRANCH,
        )
        assert admitted_b.stack_binding is not None
        assert admitted_b.stack_binding.aggregate_revision == 1

        # Sol correction b0507ba1 packet 2: while that admitted wake is
        # still bound to the designation, release REFUSES -- it would
        # strand an independently admitted candidate with no aggregate
        # incorporation path and no own-PR merge.
        with pytest.raises(AggregatePrConflict, match="admitted stack wake"):
            coordinator.release("demo")
        assert coordinator.get("demo").designation_revision == 1

        # The supported way out is to finish that wake's turn first; the
        # DURABLE binding on the wake row is retained either way.
        assert harness.merger.complete_admitted_wake("demo", event_b)
        binding_after = harness.merger.admitted_stack_binding("demo", event_b)
        assert binding_after is not None
        assert binding_after.aggregate_revision == 1
        assert binding_after.aggregate_head_sha == repo.candidate_a

        # ...and the designation changes BEFORE the verdict is recorded.
        coordinator.release("demo")
        set_live_pull(harness, repo.candidate_a)
        redesignated = coordinator.designate("demo", PR_NUMBER, by="operator")
        assert redesignated.designation_revision == 3

        record_b = await record_approved(
            harness, admitted_b, issue_id="ENG-202",
            sha=repo.candidate_b, branch=STACK_BRANCH,
        )
        # The review persists the binding it was ADMITTED under, not the
        # replacement designation that happens to be open now.
        assert record_b.aggregate_revision == 1

        with pytest.raises(StackMemberRejected, match="designation revision"):
            coordinator.prepare(
                "demo",
                pr_number=PR_NUMBER,
                candidate_sha=repo.candidate_b,
                combined_head_sha=repo.ancestor_combined_head,
                expected_revision=redesignated.revision,
            )
        assert coordinator.members("demo", PR_NUMBER) == ()
        assert coordinator.get("demo").intent_state == "none"
    finally:
        harness.close()


@pytest.mark.asyncio
async def test_prepare_refuses_the_founding_review_with_zero_writes(
    tmp_path: Path,
) -> None:
    """Packet 2: an ordinary/founding approved review (``stack_state``
    NULL) can never be attached as a stack member."""

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        record_a = await founding_review(harness, repo)
        coordinator = coordinator_for(harness, repo, git)
        coordinator.designate("demo", PR_NUMBER, by="operator")
        with pytest.raises(StackMemberRejected, match="not admitted as a stack"):
            coordinator.prepare(
                "demo",
                pr_number=PR_NUMBER,
                candidate_sha=repo.candidate_a,
                combined_head_sha=repo.ancestor_combined_head,
                expected_revision=1,
            )
        assert coordinator.members("demo", PR_NUMBER) == ()
        row = coordinator.get("demo")
        assert row.intent_state == "none"
        assert row.revision == 1
        assert harness.database.execute(
            "SELECT stack_state FROM reviews WHERE review_id = ?",
            (record_a.review_id,),
        ).fetchone()["stack_state"] is None
    finally:
        harness.close()


# --- packet 3: durable publication intent ---------------------------------


@pytest.mark.asyncio
async def test_crash_windows_before_push_after_push_and_after_record(
    tmp_path: Path,
) -> None:
    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        await founding_review(harness, repo)
        coordinator = coordinator_for(harness, repo, git)
        coordinator.designate("demo", PR_NUMBER, by="operator")
        await admit_and_approve_member(
            harness, repo, git,
            issue_id="ENG-202", sha=repo.candidate_b, branch=STACK_BRANCH,
        )

        # (a) crash BEFORE the push: the intent is journalled, the remote
        # head is still the prior head. stack fails closed and KEEPS the
        # intent; reconcile clears it and nothing was ever authorized.
        coordinator.prepare(
            "demo", pr_number=PR_NUMBER, candidate_sha=repo.candidate_b,
            combined_head_sha=repo.ancestor_combined_head, expected_revision=1,
        )
        with pytest.raises(AggregatePrPushUnlanded):
            coordinator.stack(
                "demo", pr_number=PR_NUMBER, candidate_sha=repo.candidate_b,
                combined_head_sha=repo.ancestor_combined_head,
            )
        assert coordinator.get("demo").intent_state == "pending"
        assert coordinator.reconcile("demo").action == "intent_cleared"
        row = coordinator.get("demo")
        assert row.intent_state == "none"
        assert row.head_sha == repo.candidate_a
        assert row.revision == 1
        assert coordinator.members("demo", PR_NUMBER) == ()

        # (b) crash AFTER the push, BEFORE the record: reconcile probes
        # the live head and completes exactly what stack would have.
        coordinator.prepare(
            "demo", pr_number=PR_NUMBER, candidate_sha=repo.candidate_b,
            combined_head_sha=repo.ancestor_combined_head, expected_revision=1,
        )
        set_live_pull(harness, repo.ancestor_combined_head)
        report = coordinator.reconcile("demo")
        assert report.action == "intent_completed"
        assert report.member is not None
        row = coordinator.get("demo")
        assert row.head_sha == repo.ancestor_combined_head
        assert row.revision == 2
        assert row.intent_state == "none"

        # (c) crash AFTER the record: every recovery entry is a no-op.
        assert coordinator.reconcile("demo").action == "no_intent"
        assert coordinator.stack(
            "demo", pr_number=PR_NUMBER, candidate_sha=repo.candidate_b,
            combined_head_sha=repo.ancestor_combined_head,
        ) == report.member
        assert len(coordinator.members("demo", PR_NUMBER)) == 1
        assert coordinator.get("demo").revision == 2
    finally:
        harness.close()


@pytest.mark.asyncio
async def test_two_prepares_from_one_revision_serialize_before_any_push(
    tmp_path: Path,
) -> None:
    """Packet 3: publication is serialized BEFORE the remote mutation, so
    the loser of the race never gets to overwrite the remote head."""

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        await founding_review(harness, repo)
        coordinator = coordinator_for(harness, repo, git)
        coordinator.designate("demo", PR_NUMBER, by="operator")
        await admit_and_approve_member(
            harness, repo, git,
            issue_id="ENG-202", sha=repo.candidate_b, branch=STACK_BRANCH,
        )
        await admit_and_approve_member(
            harness, repo, git,
            issue_id="ENG-203", sha=repo.renewed_candidate, branch=RENEWED_BRANCH,
        )
        coordinator.prepare(
            "demo", pr_number=PR_NUMBER, candidate_sha=repo.candidate_b,
            combined_head_sha=repo.ancestor_combined_head, expected_revision=1,
        )
        with pytest.raises(AggregatePrConflict, match="already pending"):
            coordinator.prepare(
                "demo", pr_number=PR_NUMBER,
                candidate_sha=repo.renewed_candidate,
                combined_head_sha=repo.rewritten_combined_head,
                expected_revision=1,
            )
        intent = coordinator.intent("demo")
        assert intent is not None
        assert intent.candidate_sha == repo.candidate_b
        # The loser never touched the remote head: it is still the prior
        # head, and only the winner's publication may advance it.
        assert coordinator.get("demo").head_sha == repo.candidate_a
        set_live_pull(harness, repo.ancestor_combined_head)
        coordinator.stack(
            "demo", pr_number=PR_NUMBER, candidate_sha=repo.candidate_b,
            combined_head_sha=repo.ancestor_combined_head,
        )
        with pytest.raises(AggregatePrRevisionStale):
            coordinator.prepare(
                "demo", pr_number=PR_NUMBER,
                candidate_sha=repo.renewed_candidate,
                combined_head_sha=repo.rewritten_combined_head,
                expected_revision=1,
            )
    finally:
        harness.close()


@dataclass(frozen=True, slots=True)
class _IntegrationExclusionFixture:
    """A real ``authority_kind='integration'`` designation with candidate
    B admitted, approved and stacked -- the common setup for the two
    INFRA-485 item 4 tests below. Not the founding-PR fixture the rest
    of this file uses: ``aggregate-pr exclude`` refuses every
    founder-authority designation by name (diagnosis §8.3), so exercising
    it for real needs a Reviewer-owned branch of its own."""

    harness: Acceptance
    repo: RealRepo
    git: GitVerifier
    coordinator: Any
    pr_number: int
    branch: str
    combined_head: str
    revision: int


def _set_pull_at(
    harness: Acceptance, pr_number: int, branch: str, head_sha: str
) -> None:
    """``set_live_pull``, for an aggregate PR number other than
    ``PR_NUMBER`` -- that helper hardcodes ``PR_NUMBER``/``FOUNDING_BRANCH``
    throughout."""

    if (
        harness.database.execute(
            "SELECT 1 FROM candidate_pull_requests WHERE pr_number = ?",
            (pr_number,),
        ).fetchone()
        is None
    ):
        seed_harness_pull(
            harness.database,
            project_key="demo",
            repository=open_summary().repository,
            pr_number=pr_number,
            head_ref=branch,
            head_sha=head_sha,
        )
    harness.github.open_pulls = (
        open_summary(number=pr_number, head_sha=head_sha, head_ref=branch),
    )
    harness.github.full_pulls = {
        pr_number: open_pull(number=pr_number, head_sha=head_sha, head_ref=branch)
    }


async def _admit_approve_stack_member_at(
    harness: Acceptance,
    repo: RealRepo,
    git: GitVerifier,
    *,
    pr_number: int,
    issue_id: str,
    sha: str,
    branch: str,
    event_id: str,
) -> Any:
    """``admit_and_approve_member``, for an aggregate PR number other
    than ``PR_NUMBER`` -- ``record_approved`` hardcodes ``PR_NUMBER``."""

    event, admitted = await prepare_and_admit(
        harness, stack_admission(harness, repo, git=git),
        issue_id=issue_id, sha=sha, base_sha=repo.main_head,
        branch=branch, event_id=event_id,
    )
    assert admitted.stack_binding is not None
    binding = VerdictBinding(repository=REPOSITORY, branch=branch, reviewed_sha=sha)
    document: dict[str, Any] = {
        "verdict": "approved",
        "repository": REPOSITORY,
        "branch": branch,
        "reviewed_sha": sha,
        "packets": [],
    }
    verdict = parse_verdict(json.dumps(document), expected=binding).with_pr_number(
        pr_number
    )
    record = await harness.service.record_verdict(admitted, issue_id, verdict)
    assert harness.merger.complete_admitted_wake("demo", event)
    return record


async def _build_integration_exclusion_fixture(
    tmp_path: Path,
) -> _IntegrationExclusionFixture:
    """A real integration-authority designation with candidate B admitted,
    approved and stacked onto it -- real git, real ``designate``, real
    ``prepare``/``stack``, no raw SQL anywhere in this setup."""

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    pr_number = 9001
    branch = "integration/demo-exclude-test"
    seed_sha = repo.main_head

    # The seed branch: a real ref on the real origin, at the project's
    # own integration base. ``designate(authority_kind='integration')``
    # requires the seed to be the pull request's own live head, and
    # ``AggregateExcluder._rebuild`` later fetches this exact branch for
    # real from ``origin`` to prove the tracked head has not moved out
    # of band before rebuilding onto it.
    _git(repo.checkout, "push", "origin", f"{seed_sha}:refs/heads/{branch}")
    _set_pull_at(harness, pr_number, branch, seed_sha)

    coordinator = coordinator_for(harness, repo, git)
    coordinator.designate(
        "demo", pr_number, by="operator",
        authority_kind=AUTHORITY_INTEGRATION, integration_seed_sha=seed_sha,
    )

    # A real combined head: the seed plus candidate B, the same
    # ``git merge --no-ff`` shape ``build_real_repo`` uses throughout.
    _git(repo.checkout, "checkout", "-b", "integration-combined-b", seed_sha)
    _git(repo.checkout, "merge", "--no-ff", "-m", "stack candidate B", STACK_BRANCH)
    combined_head = _git(repo.checkout, "rev-parse", "HEAD")
    _git(repo.checkout, "push", "origin", f"{combined_head}:refs/heads/{branch}")

    await _admit_approve_stack_member_at(
        harness, repo, git,
        pr_number=pr_number, issue_id="ENG-202", sha=repo.candidate_b,
        branch=STACK_BRANCH, event_id="evt-ENG-202",
    )
    revision = coordinator.get("demo").revision
    coordinator.prepare(
        "demo", pr_number=pr_number, candidate_sha=repo.candidate_b,
        combined_head_sha=combined_head, expected_revision=revision,
    )
    _set_pull_at(harness, pr_number, branch, combined_head)
    member = coordinator.stack(
        "demo", pr_number=pr_number, candidate_sha=repo.candidate_b,
        combined_head_sha=combined_head,
    )
    assert member.state == "stacked"

    return _IntegrationExclusionFixture(
        harness=harness, repo=repo, git=git, coordinator=coordinator,
        pr_number=pr_number, branch=branch, combined_head=combined_head,
        revision=coordinator.get("demo").revision,
    )


@pytest.mark.asyncio
async def test_prepare_reports_an_excluded_candidate_state_not_a_dead_stacked_head(
    tmp_path: Path,
) -> None:
    """INFRA-485 item 2 / item 4. Once excluded, a member's ledger row
    moves to ``'excluded'`` but ``AggregatePrCoordinator.exclude_in``
    (merge.py, the ``'stacked' -> 'excluded'`` UPDATE) never touches
    ``stacked_head_sha`` -- it is left at whatever combined head the
    member had while still ``'stacked'``, a head a later rebuild moves
    past. ``prepare`` (the real service method ``aggregate-pr prepare``
    and ``aggregate-pr integrate`` both call) must never report that
    dead head as live, and must never fabricate a re-inclusion path for
    the same sha that does not exist.

    INFRA-485 critique: the previous version of this test wrote the
    excluded row with raw SQL, fabricating the exact shape ``exclude_in``
    leaves rather than proving the real ``aggregate-pr exclude`` command
    leaves it. This drives the real ``AggregateExcluder.exclude`` (the
    same object ``aggregate-pr exclude`` composes) against a real
    integration-authority designation instead, and then proves there is
    no real way back to ``prepare``'s ``existing_member`` check
    (``merge.py`` ~4497-4514, the dead-``stacked_head_sha`` guard this
    test is named for) for this exact sha: a fresh admission for the
    SAME (issue, sha) is itself refused at the wake-registration layer
    (``wake_deliveries_candidate_unique`` is one wake per candidate, and
    the rework reason ``AggregateExcluder``/``rework_approved_unmerged_in``
    leaves is never in the narrow administrative reopen vocabulary), so
    the only review ``prepare`` can see for this sha afterwards is the
    original one -- now ``corrections_required`` with ``stack_state``
    cleared -- which ``_bound_member_review`` refuses FIRST, safely,
    before ``prepare`` ever reaches the dead head it used to report.
    (``_bound_member_review``'s own excluded-aware ``stack_state``
    refusal -- the exact "was excluded ... cannot be re-included under
    the same sha" wording -- is proven directly by the test below,
    where the excluded ledger row and a still-``'approved'`` review can
    legitimately coexist.)
    """

    fixture = await _build_integration_exclusion_fixture(tmp_path)
    harness, repo, git = fixture.harness, fixture.repo, fixture.git
    coordinator = fixture.coordinator
    try:
        dead_head = fixture.combined_head

        # ``AggregateExcluder.exclude`` composes
        # ``reviews.rework_approved_unmerged_in``, which calls
        # ``lead.deliver_in`` unconditionally (a Protocol-required
        # method the harness's recording fake lead does not implement)
        # -- swap in the REAL durable outbox, exactly as the CI-repair
        # escalation test above does for the identical composition.
        outbox = LeadCorrectionOutbox(
            database=harness.database,
            events=harness.events,
            project_for_issue=lambda issue_id: harness.queue.get(
                issue_id
            ).project_key,
            now=lambda: NOW,
        )
        harness.service._lead = outbox
        harness.service.lead_supports_transactional_delivery = True

        excluder = AggregateExcluder(
            coordinator=coordinator,
            reviews=harness.service,
            database=harness.database,
            projects=real_projects(repo),
            git=git,
            worktrees=WorktreeGit(),
            scratch_root=tmp_path / "exclude-scratch",
        )
        # Zero members remain, so the rebuild is deterministic: exactly
        # the seed. Point the fake GitHub at it now -- the exclude's own
        # closing ``reconcile`` reads the live pull (not real git) to
        # confirm the push it is about to make actually landed.
        _set_pull_at(harness, fixture.pr_number, fixture.branch, repo.main_head)
        result = excluder.exclude(
            "demo", pr_number=fixture.pr_number, candidate_sha=repo.candidate_b,
            expected_revision=fixture.revision, by="operator",
        )
        assert result.action == "excluded"
        assert result.rebuilt_head_sha == repo.main_head

        # A fresh admission for the SAME sha cannot happen either:
        # ``wake_deliveries_candidate_unique`` is one wake per (project,
        # status, candidate) -- not per issue -- and once it reaches
        # ``'completed'`` (this sha's original approval already drove it
        # there), ``register_wake``'s ONLY reopen is a fixed,
        # administrative reason vocabulary
        # (``ADMINISTRATIVE_CONDITIONS = ("missing_pull_request",)``) a
        # rework reason never matches. Prove that structurally, on the
        # exact (issue, sha) the fixture originally admitted -- this is
        # WHY a stale review binding can never reach ``prepare``'s
        # ``existing_member`` check again for this sha: there is no real
        # sequence that leaves a fresh, ``stack_state='pending'`` review
        # for it.
        harness.head = repo.candidate_b
        reincluded_manifest = CandidateManifest(
            manifest_version=MANIFEST_VERSION,
            event_id="evt-ENG-202-reincluded",
            status="FABLE_READY",
            candidate_sha=repo.candidate_b,
            base_sha=repo.main_head,
            branch=STACK_BRANCH,
            linear_issues=("ENG-202",),
            changed_files=("src/app.py",),
            verification=(("uv run pytest -q", "passed"),),
            blockers=(),
            created_at=NOW.isoformat(),
        )
        reincluded_path = write_manifest(
            harness.root, reincluded_manifest, head_sha=repo.candidate_b
        )
        reincluded_snapshot = read_manifest_snapshot(
            reincluded_path, root=harness.root
        )
        reincluded_event = wake_event_for(reincluded_manifest, reincluded_path)
        reincluded_registration = harness.merger.register_wake(
            "demo", reincluded_event, manifest=reincluded_snapshot
        )
        assert reincluded_registration.state != "pending"

        # With no fresh binding possible, the ORIGINAL review -- now
        # ``corrections_required`` (the rework the exclude above
        # triggered) with ``stack_state`` cleared -- is what ``prepare``
        # sees for this sha. It is refused safely, before ``prepare``
        # ever reaches its own ``existing_member`` lookup (the dead
        # ``stacked_head_sha`` this test guards against): never a crash,
        # and never a fabricated "already stacked" report naming the
        # dead combined head.
        revision = coordinator.get("demo").revision

        with pytest.raises(StackMemberRejected) as excinfo:
            coordinator.prepare(
                "demo",
                pr_number=fixture.pr_number,
                candidate_sha=repo.candidate_b,
                combined_head_sha=fixture.combined_head,
                expected_revision=revision,
            )
        message = str(excinfo.value)
        assert dead_head not in message
        assert "already stacked at" not in message
        assert dead_head not in message
        assert "already stacked at" not in message

        # Zero writes: the excluded row and the aggregate row are exactly
        # as the real exclude above left them.
        assert coordinator.get("demo").revision == revision
        assert coordinator.get("demo").intent_state == "none"
        (only,) = coordinator.members("demo", fixture.pr_number)
        assert only.candidate_sha == repo.candidate_b
        assert only.state == "excluded"
    finally:
        harness.close()


@pytest.mark.asyncio
async def test_bound_member_review_names_the_excluded_state_not_a_generic_refusal(
    tmp_path: Path,
) -> None:
    """INFRA-485 item 4. ``_bound_member_review`` (merge.py) refuses any
    review whose ``stack_state`` is not ``'pending'`` with one generic
    message ("was not admitted as a stack member"), which is actively
    wrong for a candidate that WAS admitted and was then excluded:
    ``AggregatePrCoordinator.exclude_in`` clears ``reviews.stack_state``
    to NULL in the SAME transaction that moves its
    ``aggregate_stack_members`` row to ``'excluded'``.

    Drives ``exclusion_plan``/``exclude_in`` directly -- the exact
    transaction under test -- WITHOUT the rework
    ``AggregateExcluder``/``aggregate-pr exclude`` also composes on the
    same connection: reworking the review moves its ``state`` off
    ``'approved'``, which refuses one check EARLIER
    (``_bound_member_review``'s own ``state != 'approved'`` guard) and
    this branch would never be reached. This is still real, production
    code -- the identical compare-and-set the full command runs -- just
    without the sibling write that would mask what is under test here.
    """

    fixture = await _build_integration_exclusion_fixture(tmp_path)
    harness, repo, coordinator = fixture.harness, fixture.repo, fixture.coordinator
    try:
        plan = coordinator.exclusion_plan(
            "demo", pr_number=fixture.pr_number, candidate_sha=repo.candidate_b,
            expected_revision=fixture.revision,
        )
        with harness.database.transaction() as connection:
            coordinator.exclude_in(
                connection, plan, rebuilt_head_sha=None,
                reason="test: isolate _bound_member_review", by="operator",
            )
        assert coordinator.get("demo").revision == fixture.revision
        assert coordinator.get("demo").intent_state == "none"

        with pytest.raises(StackMemberRejected) as excinfo:
            coordinator.prepare(
                "demo",
                pr_number=fixture.pr_number,
                candidate_sha=repo.candidate_b,
                combined_head_sha=fixture.combined_head,
                expected_revision=fixture.revision,
            )
        message = str(excinfo.value)
        assert f"{repo.candidate_b} was excluded" in message
        assert "cannot be re-included under the same sha" in message
        assert "was not admitted as a stack member" not in message
    finally:
        harness.close()


@pytest.mark.asyncio
async def test_out_of_band_head_move_then_designate_replay_refuses(
    tmp_path: Path,
) -> None:
    """Packet 3: replaying designate must never bless an unrecorded push
    or let it become the merge-authorized target."""

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        use_real_git(harness, repo)
        record_a = await founding_review(harness, repo)
        coordinator = coordinator_for(harness, repo, git)
        first = coordinator.designate("demo", PR_NUMBER, by="operator")
        # The aggregate is finalized at the tracked head, BEFORE the
        # out-of-band push -- so what follows tests the authorization, not
        # finalization's own (separately proven) head-drift refusal.
        finalized = finalize(coordinator, harness)
        assert finalized.finalized_head_sha == repo.candidate_a

        set_live_pull(harness, repo.ancestor_combined_head)
        with pytest.raises(AggregatePrHeadDrift, match="unrecorded head movement"):
            coordinator.designate("demo", PR_NUMBER, by="operator")
        after = coordinator.get("demo")
        assert after.head_sha == first.head_sha == repo.candidate_a
        assert after.designation_revision == first.designation_revision

        # And the moved head authorizes no merge either: the founding
        # review binds to the TRACKED head, which has not changed.
        outcome = await harness.service.merge_approved(record_a.review_id)
        assert outcome.state == "stale"
        assert harness.github.merge_calls == []
    finally:
        harness.close()


@pytest.mark.asyncio
async def test_rewritten_incorporation_fails_closed_then_renewal_supersedes(
    tmp_path: Path,
) -> None:
    """Packet 3: a rework failure leaves ZERO falsely stackable state, and
    the completed renewed review supersedes the old approval exactly once.

    Sol correction b0507ba1 packet 3 makes the cumulative rule STRICT for
    a renewed incorporation too: the tracked prior aggregate head must
    remain an ancestor of the rewritten combined head. That is why the
    rewrite here happens for a member that is bound and approved but NOT
    yet stacked -- a candidate already contained in the tracked head can
    only ever be re-proposed cumulatively, so its own rewrite is refused
    outright rather than superseded (see the ``already stacked`` conflict
    in ``prepare``). What a renewal replaces is the APPROVAL, and that
    approval is never left integrable.
    """

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        await founding_review(harness, repo)
        coordinator = coordinator_for(harness, repo, git)
        coordinator.designate("demo", PR_NUMBER, by="operator")
        record_b = await admit_and_approve_member(
            harness, repo, git,
            issue_id="ENG-202", sha=repo.candidate_b, branch=STACK_BRANCH,
        )
        # The Merger conflict-resolves: the head it can actually build
        # preserves the tracked prior head (packet 3's cumulative rule)
        # but no longer replays the reviewed commit. With no renewed
        # review named, the incorporation is refused -- nothing is
        # prepared, nothing is stacked, and the head is not advanced.
        with pytest.raises(StackMemberRejected, match="requires --renewed-review"):
            coordinator.prepare(
                "demo", pr_number=PR_NUMBER, candidate_sha=repo.candidate_b,
                combined_head_sha=repo.rewritten_combined_head,
                expected_revision=1,
            )
        row = coordinator.get("demo")
        assert row.intent_state == "none"
        assert row.head_sha == repo.candidate_a
        assert row.revision == 1
        assert coordinator.members("demo", PR_NUMBER) == ()

        # A renewed review that is not itself an admitted stack member is
        # equally refused.
        with pytest.raises(StackMemberRejected):
            coordinator.prepare(
                "demo", pr_number=PR_NUMBER, candidate_sha=repo.candidate_b,
                combined_head_sha=repo.rewritten_combined_head,
                expected_revision=1,
                renewed_review_id="review:demo:nonexistent",
            )
        assert coordinator.get("demo").intent_state == "none"

        # Now the rewritten candidate passes its OWN independent review.
        renewed = await admit_and_approve_member(
            harness, repo, git,
            issue_id="ENG-202", sha=repo.renewed_candidate, branch=RENEWED_BRANCH,
            event_id="evt-ENG-202-renewed",
        )
        member = publish(
            coordinator, harness,
            candidate_sha=repo.candidate_b,
            combined_head_sha=repo.rewritten_combined_head,
            expected_revision=1,
            renewed_review_id=renewed.review_id,
        )
        assert member.candidate_sha == repo.renewed_candidate
        assert member.incorporation_kind == "rewritten"
        assert member.review_id == renewed.review_id
        # Exactly one member row exists -- the RENEWED candidate's. The
        # rewritten original was never stacked, so there is no member row
        # to supersede; what is retired is its approval.
        assert [m.candidate_sha for m in coordinator.members("demo", PR_NUMBER)] == [
            repo.renewed_candidate
        ]
        # The ORIGINAL approved review is no longer integrable.
        original = harness.database.execute(
            "SELECT state, stack_state FROM reviews WHERE review_id = ?",
            (record_b.review_id,),
        ).fetchone()
        assert original["state"] == "superseded"
        assert original["stack_state"] == "superseded"
    finally:
        harness.close()


# --- packet 4: settlement and recovery ------------------------------------


@pytest.mark.asyncio
async def test_crash_after_the_founding_settle_is_recovered_by_production(
    tmp_path: Path,
) -> None:
    """Packet 4: the founding review settles, the member tail never runs.
    The REAL production recovery boundary -- ``resume_settlements``, which
    daemon startup, every intake boundary and ``merge-settle`` all
    converge on -- completes every distinct task gate on its own."""

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        use_real_git(harness, repo)
        record_a = await founding_review(harness, repo)
        coordinator = coordinator_for(harness, repo, git)
        coordinator.designate("demo", PR_NUMBER, by="operator")
        record_b = await admit_and_approve_member(
            harness, repo, git,
            issue_id="ENG-202", sha=repo.candidate_b, branch=STACK_BRANCH,
        )
        publish(
            coordinator, harness,
            candidate_sha=repo.candidate_b,
            combined_head_sha=repo.ancestor_combined_head,
            expected_revision=1,
        )

        # The crash: the founding merge proves and settles, but the
        # stacked-member tail never runs at all.
        crashed: list[str] = []

        async def _crash(*args: Any, **kwargs: Any) -> tuple[Any, ...]:
            crashed.append("settle")
            return ()

        original_settle = harness.service.settle_stacked_members
        harness.service.settle_stacked_members = _crash  # type: ignore[method-assign]
        finalize(coordinator, harness)
        harness.github.merge_result = MergeResult(repo.squash_sha, already_merged=False)
        outcome = await harness.service.merge_approved(record_a.review_id)
        assert outcome.state == "merged"
        assert crashed == ["settle"]
        harness.service.settle_stacked_members = original_settle  # type: ignore[method-assign]

        member_mid = coordinator.members("demo", PR_NUMBER)[0]
        assert member_mid.state == "stacked"
        assert coordinator.get("demo").state == "settling"
        assert harness.database.execute(
            "SELECT state FROM reviews WHERE review_id = ?", (record_b.review_id,)
        ).fetchone()["state"] == "approved"

        # The production recovery entry -- no direct call to the
        # reconciliation method itself.
        await harness.service.resume_settlements("demo")

        assert coordinator.members("demo", PR_NUMBER)[0].state == "integrated"
        assert coordinator.get("demo").state == "closed"
        member_after = harness.database.execute(
            "SELECT state, merge_sha, stack_state FROM reviews WHERE review_id = ?",
            (record_b.review_id,),
        ).fetchone()
        assert member_after["state"] == "merged"
        assert member_after["merge_sha"] == repo.squash_sha
        assert member_after["stack_state"] == "integrated"
        assert {target[0] for target in harness.linear.targets} == {
            "ENG-201", "ENG-202",
        }
        # Idempotent: a second recovery pass changes nothing.
        await harness.service.resume_settlements("demo")
        assert harness.database.execute(
            "SELECT count(*) AS n FROM events WHERE event_type = 'merge.proven' "
            "AND aggregate_id = ?",
            (record_b.review_id,),
        ).fetchone()["n"] == 1
    finally:
        harness.close()


@pytest.mark.asyncio
async def test_an_unproven_member_keeps_the_aggregate_open(
    tmp_path: Path,
) -> None:
    """Packet 4: the designation may close only once every non-superseded
    member is terminally integrated."""

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        use_real_git(harness, repo)
        record_a = await founding_review(harness, repo)
        coordinator = coordinator_for(harness, repo, git)
        coordinator.designate("demo", PR_NUMBER, by="operator")
        record_b = await admit_and_approve_member(
            harness, repo, git,
            issue_id="ENG-202", sha=repo.candidate_b, branch=STACK_BRANCH,
        )
        publish(
            coordinator, harness,
            candidate_sha=repo.candidate_b,
            combined_head_sha=repo.ancestor_combined_head,
            expected_revision=1,
        )
        # Rewrite the member's recorded head to a commit the landed
        # combined head genuinely does NOT contain, proven with real git.
        with harness.database.transaction() as connection:
            connection.execute(
                "UPDATE aggregate_stack_members SET stacked_head_sha = ? "
                "WHERE project_key = 'demo' AND candidate_sha = ?",
                (repo.rewritten_combined_head, repo.candidate_b),
            )
        finalize(coordinator, harness)
        harness.github.merge_result = MergeResult(repo.squash_sha, already_merged=False)
        assert (
            await harness.service.merge_approved(record_a.review_id)
        ).state == "merged"
        assert coordinator.get("demo").state == "settling"
        assert coordinator.members("demo", PR_NUMBER)[0].state == "stacked"
        assert harness.database.execute(
            "SELECT state FROM reviews WHERE review_id = ?", (record_b.review_id,)
        ).fetchone()["state"] == "approved"

        # Recoverable: once the member's head is the proven one again,
        # the ordinary recovery boundary converges it and closes the row.
        with harness.database.transaction() as connection:
            connection.execute(
                "UPDATE aggregate_stack_members SET stacked_head_sha = ? "
                "WHERE project_key = 'demo' AND candidate_sha = ?",
                (repo.ancestor_combined_head, repo.candidate_b),
            )
        await harness.service.resume_settlements("demo")
        assert coordinator.members("demo", PR_NUMBER)[0].state == "integrated"
        assert coordinator.get("demo").state == "closed"
    finally:
        harness.close()


# --- unchanged behaviour ---------------------------------------------------


@pytest.mark.asyncio
async def test_the_one_pr_rule_still_applies_with_no_aggregate_pr_designated(
    tmp_path: Path,
) -> None:
    """Without any aggregate PR designated, a second candidate on a
    different branch toward the same open PR is refused exactly as
    before INFRA-288 -- the one-PR-at-a-time invariant is unchanged."""

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        await founding_review(harness, repo)

        # No aggregate PR designated. The properly-wired stack-aware
        # gate (database + git present) still refuses: with no
        # designated aggregate PR, a branch mismatch is exactly the
        # ordinary ``OpenPullRequestOccupied`` capacity wait.
        stacking_admission = stack_admission(harness, repo, git=git)
        harness.head = repo.candidate_b
        manifest = CandidateManifest(
            manifest_version=MANIFEST_VERSION,
            event_id="evt-ENG-202",
            status="FABLE_READY",
            candidate_sha=repo.candidate_b,
            base_sha=repo.main_head,
            branch=STACK_BRANCH,
            linear_issues=("ENG-202",),
            changed_files=("src/app.py",),
            verification=(("uv run pytest -q", "passed"),),
            blockers=(),
            created_at=NOW.isoformat(),
        )
        path = write_manifest(harness.root, manifest, head_sha=repo.candidate_b)
        snapshot = read_manifest_snapshot(path, root=harness.root)
        event = wake_event_for(manifest, path)
        harness.queue.admit(
            AdmissionRequest(
                issue_id="ENG-202",
                project_key="demo",
                linear_priority=1,
                admitted_by="operator",
                instruction_id="chat-ENG-202",
            )
        )
        registration = harness.merger.register_wake("demo", event, manifest=snapshot)
        assert registration.state == "pending"
        assert harness.merger.record_wake_delivery_success(
            "demo",
            thread_id=registration.thread_id,
            generation=registration.generation,
            event_id=event.event_id,
            claim_token=registration.claim_token,
            candidate_sha=repo.candidate_b,
        )
        with pytest.raises(OpenPullRequestOccupied):
            stacking_admission.admit("demo", event, received_generation=1)
    finally:
        harness.close()


@pytest.mark.asyncio
async def test_designate_refuses_without_a_real_open_pull_request(
    tmp_path: Path,
) -> None:
    """``designate``'s own preconditions: a real, open pull request based
    on the integration branch, and at most ONE open founding review.

    Sol correction b0507ba1 packet 1: "no founding review yet" is no
    longer a refusal -- the corrected protocol designates BEFORE the
    founding verdict is submitted, and binds the pull request's own live
    head as the founding CANDIDATE until its review row exists.
    """

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        coordinator = coordinator_for(harness, repo, git)
        set_live_pull(harness, repo.candidate_a, base_ref="develop")
        with pytest.raises(AggregatePrConflict, match="integration branch"):
            coordinator.designate("demo", PR_NUMBER, by="operator")

        # Designated with the founding candidate's PR open and its wake
        # not yet reviewed: the founding CANDIDATE is bound.
        set_live_pull(harness, repo.candidate_a)
        early = coordinator.designate("demo", PR_NUMBER, by="operator")
        assert early.state == "accepting"
        assert early.founding_review_id is None
        assert early.founding_candidate_sha == repo.candidate_a

        # And the review id converges the moment the review row exists,
        # with nothing else about the designation mutated.
        await founding_review(harness, repo)
        row = coordinator.designate("demo", PR_NUMBER, by="operator")
        assert row.state == "accepting"
        assert row.founding_review_id is not None
        assert row.revision == early.revision
        assert row.designation_revision == early.designation_revision
    finally:
        harness.close()


# --- Sol correction b0507ba1 packet 3: cumulative combined heads ----------


@pytest.mark.asyncio
async def test_prepare_refuses_a_head_that_omits_the_tracked_prior_head(
    tmp_path: Path,
) -> None:
    """Packet 3, required test (a).

    A REAL combined-head candidate that contains the newly reviewed member
    but OMITS the tracked prior aggregate head is refused at ``prepare``
    -- before any publication intent is recorded, and therefore before the
    Merger is ever told to push. The remote is not mutated, because the
    Merger never gets that far.
    """

    from hermes_orchestrator.merge import AggregatePrNotCumulative

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        use_real_git(harness, repo)
        await founding_review(harness, repo)
        coordinator = coordinator_for(harness, repo, git)
        coordinator.designate("demo", PR_NUMBER, by="operator")
        record_b = await admit_and_approve_member(
            harness, repo, git,
            issue_id="ENG-202", sha=repo.candidate_b, branch=STACK_BRANCH,
        )

        # ``candidate_b`` itself contains the reviewed candidate (it IS
        # it) but is branched from the integration base, so the founding
        # head is genuinely not in its history -- proven with real git.
        assert git.is_ancestor(repo.checkout, repo.candidate_b, repo.candidate_b)
        assert not git.is_ancestor(
            repo.checkout, repo.candidate_a, repo.candidate_b
        )

        before = dict(
            harness.database.execute(
                "SELECT * FROM aggregate_pull_requests WHERE project_key = 'demo'"
            ).fetchone()
        )
        with pytest.raises(AggregatePrNotCumulative, match="must be cumulative"):
            coordinator.prepare(
                "demo",
                pr_number=PR_NUMBER,
                candidate_sha=repo.candidate_b,
                combined_head_sha=repo.candidate_b,
                expected_revision=1,
            )

        after = dict(
            harness.database.execute(
                "SELECT * FROM aggregate_pull_requests WHERE project_key = 'demo'"
            ).fetchone()
        )
        assert after == before
        assert coordinator.intent("demo") is None
        assert coordinator.members("demo", PR_NUMBER) == ()
        # The member's own review is untouched and still incorporable.
        assert harness.database.execute(
            "SELECT stack_state FROM reviews WHERE review_id = ?",
            (record_b.review_id,),
        ).fetchone()["stack_state"] == "pending"
        # And the live pull request head never moved.
        assert harness.github.full_pulls[PR_NUMBER].head_sha == repo.candidate_a
    finally:
        harness.close()


@pytest.mark.asyncio
async def test_a_second_head_dropping_the_first_member_refuses_unchanged(
    tmp_path: Path,
) -> None:
    """Packet 3, required test (b).

    One member is stacked; a second head is then proposed that carries the
    new member but DROPS the first one. Both ``prepare`` and ``stack``
    refuse, and the tracked head, the revision, every review row and every
    member row are exactly what they were.
    """

    from hermes_orchestrator.merge import AggregatePrNotCumulative

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        use_real_git(harness, repo)
        await founding_review(harness, repo)
        coordinator = coordinator_for(harness, repo, git)
        coordinator.designate("demo", PR_NUMBER, by="operator")
        record_b = await admit_and_approve_member(
            harness, repo, git,
            issue_id="ENG-202", sha=repo.candidate_b, branch=STACK_BRANCH,
        )
        publish(
            coordinator, harness,
            candidate_sha=repo.candidate_b,
            combined_head_sha=repo.ancestor_combined_head,
            expected_revision=1,
        )
        record_c = await admit_and_approve_member(
            harness, repo, git,
            issue_id="ENG-203", sha=repo.candidate_c,
            branch=SECOND_STACK_BRANCH,
        )

        # The proposed head really does contain the new member and really
        # does drop the first one -- proven against the real repository.
        assert git.is_ancestor(
            repo.checkout, repo.candidate_c, repo.dropped_first_member_head
        )
        assert not git.is_ancestor(
            repo.checkout, repo.candidate_b, repo.dropped_first_member_head
        )
        assert not git.is_ancestor(
            repo.checkout,
            repo.ancestor_combined_head,
            repo.dropped_first_member_head,
        )

        def snapshot() -> tuple[Any, ...]:
            return (
                dict(
                    harness.database.execute(
                        "SELECT * FROM aggregate_pull_requests WHERE "
                        "project_key = 'demo'"
                    ).fetchone()
                ),
                [
                    dict(row)
                    for row in harness.database.execute(
                        "SELECT * FROM reviews ORDER BY review_id"
                    ).fetchall()
                ],
                [
                    dict(row)
                    for row in harness.database.execute(
                        "SELECT * FROM aggregate_stack_members ORDER BY position"
                    ).fetchall()
                ],
            )

        before = snapshot()
        with pytest.raises(AggregatePrNotCumulative, match="must be cumulative"):
            coordinator.prepare(
                "demo",
                pr_number=PR_NUMBER,
                candidate_sha=repo.candidate_c,
                combined_head_sha=repo.dropped_first_member_head,
                expected_revision=2,
            )
        assert snapshot() == before

        # And ``stack`` refuses too: publication is never reachable
        # without an intent, so the truncated head can never be recorded.
        with pytest.raises(AggregatePrConflict, match="no combined-head"):
            coordinator.stack(
                "demo",
                pr_number=PR_NUMBER,
                candidate_sha=repo.candidate_c,
                combined_head_sha=repo.dropped_first_member_head,
            )
        assert snapshot() == before

        row = coordinator.get("demo")
        assert row.head_sha == repo.ancestor_combined_head
        assert row.revision == 2
        assert row.intent_state == "none"
        assert [m.candidate_sha for m in coordinator.members("demo", PR_NUMBER)] == [
            repo.candidate_b
        ]
        assert harness.database.execute(
            "SELECT stack_state FROM reviews WHERE review_id = ?",
            (record_b.review_id,),
        ).fetchone()["stack_state"] == "stacked"
        assert harness.database.execute(
            "SELECT stack_state FROM reviews WHERE review_id = ?",
            (record_c.review_id,),
        ).fetchone()["stack_state"] == "pending"
    finally:
        harness.close()


@pytest.mark.asyncio
async def test_the_valid_cumulative_chain_holds_through_replay_and_recovery(
    tmp_path: Path,
) -> None:
    """Packet 3, required test (c).

    Exercise the valid cumulative chain and prove, with real git, that the
    prior head plus EVERY reviewed member are ancestors of each published
    combined head -- through an exact ``stack`` replay and through the
    crash-window ``reconcile`` recovery path, which re-proves the very
    same relation before it advances the tracked head.
    """

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        use_real_git(harness, repo)
        record_a = await founding_review(harness, repo)
        coordinator = coordinator_for(harness, repo, git)
        coordinator.designate("demo", PR_NUMBER, by="operator")

        record_b = await admit_and_approve_member(
            harness, repo, git,
            issue_id="ENG-202", sha=repo.candidate_b, branch=STACK_BRANCH,
        )
        first = publish(
            coordinator, harness,
            candidate_sha=repo.candidate_b,
            combined_head_sha=repo.ancestor_combined_head,
            expected_revision=1,
        )
        assert first.stacked_head_sha == repo.ancestor_combined_head
        # Published head #1 preserves the prior (founding) head and
        # contains the member it was published for.
        for ancestor in (repo.candidate_a, repo.candidate_b):
            assert git.is_ancestor(
                repo.checkout, ancestor, repo.ancestor_combined_head
            )

        # An exact replay of ``stack`` is a no-op that re-proves nothing
        # away: the tracked head and revision are untouched.
        replayed = coordinator.stack(
            "demo", pr_number=PR_NUMBER, candidate_sha=repo.candidate_b,
            combined_head_sha=repo.ancestor_combined_head,
        )
        assert replayed == first
        assert coordinator.get("demo").head_sha == repo.ancestor_combined_head
        assert coordinator.get("demo").revision == 2

        # --- the second, CUMULATIVE publication, recovered from the
        # crash window between the push and ``stack``.
        record_c = await admit_and_approve_member(
            harness, repo, git,
            issue_id="ENG-203", sha=repo.candidate_c,
            branch=SECOND_STACK_BRANCH,
        )
        coordinator.prepare(
            "demo",
            pr_number=PR_NUMBER,
            candidate_sha=repo.candidate_c,
            combined_head_sha=repo.cumulative_second_head,
            expected_revision=2,
        )
        intent = coordinator.intent("demo")
        assert intent is not None
        assert intent.prior_head_sha == repo.ancestor_combined_head
        # The push lands; the process dies before ``stack`` runs.
        set_live_pull(harness, repo.cumulative_second_head)
        report = coordinator.reconcile("demo")
        assert report.action == "intent_completed"
        assert report.member is not None
        assert report.member.candidate_sha == repo.candidate_c

        row = coordinator.get("demo")
        assert row.head_sha == repo.cumulative_second_head
        assert row.intent_state == "none"
        # Published head #2 preserves the prior head AND every reviewed
        # member recorded so far.
        for ancestor in (
            repo.candidate_a,
            repo.candidate_b,
            repo.candidate_c,
            repo.ancestor_combined_head,
        ):
            assert git.is_ancestor(
                repo.checkout, ancestor, repo.cumulative_second_head
            )
        for member in coordinator.members("demo", PR_NUMBER):
            assert git.is_ancestor(
                repo.checkout,
                member.stacked_head_sha,
                repo.cumulative_second_head,
            ) or member.stacked_head_sha == repo.cumulative_second_head

        # And the whole cumulative chain settles: the founder and both
        # members integrate against the landed combined head.
        finalized = finalize(coordinator, harness)
        assert finalized.finalized_head_sha == repo.cumulative_second_head
        # GitHub squashes the two-member combined head onto the real
        # integration branch: same tree, single integration-base parent.
        _git(
            repo.checkout, "push", "--force", "origin",
            f"{repo.cumulative_squash_sha}:refs/heads/main",
        )
        harness.github.merge_result = MergeResult(
            repo.cumulative_squash_sha, already_merged=False
        )
        outcome = await harness.service.merge_approved(record_a.review_id)
        assert outcome.state == "merged"
        assert coordinator.get("demo").state == "closed"
        for review_id in (record_a.review_id, record_b.review_id, record_c.review_id):
            assert harness.database.execute(
                "SELECT state, merge_sha FROM reviews WHERE review_id = ?",
                (review_id,),
            ).fetchone()["merge_sha"] == repo.cumulative_squash_sha
    finally:
        harness.close()


# --- Sol correction ad0a8238 packet 2: wake admission and the aggregate
# designation that authorizes it are ONE database compare-and-set.


class RacingChannels:
    """A transaction hook between the read-only admission proof and the
    durable admission compare-and-set.

    ``CandidateAdmission._run_checks`` proves the binding, then
    ``CandidateAdmission.admit`` calls ``admit_wake``. ``hook`` runs in
    that exact gap and commits its own transaction on a SECOND database
    connection over the same file, so the race is genuine SQLite
    serialization rather than an in-process monkeypatch.
    """

    def __init__(self, inner: Any, hook: Any) -> None:
        self._inner = inner
        self._hook = hook
        self.fired = False

    def read_channel(self, project_key: str) -> Any:
        return self._inner.read_channel(project_key)

    def admitted_stack_binding(self, project_key: str, event_id: str) -> Any:
        return self._inner.admitted_stack_binding(project_key, event_id)

    def admit_wake(self, project_key: str, event: Any, **kwargs: Any) -> bool:
        if not self.fired:
            self.fired = True
            self._hook()
        return self._inner.admit_wake(project_key, event, **kwargs)


def racing_admission(
    harness: Acceptance, repo: RealRepo, *, git: GitVerifier, hook: Any
) -> tuple[CandidateAdmission, RacingChannels]:
    """The production-shaped stack admission, with ``hook`` interposed
    between its read-only proof and its durable compare-and-set."""

    channels = RacingChannels(harness.merger, hook)
    return (
        CandidateAdmission(
            channels=channels,
            manifest_root=harness.root,
            branch_head=lambda project_key, branch: harness.head,
            base_policy=lambda project_key, base_sha: True,
            intake_gate=CompositeIntakeGate(
                (
                    CircleCiIntakeGate(harness.window),
                    GitHubIntakeGate(
                        projects=real_projects(repo),
                        github=harness.github,
                        database=harness.database,
                        git=git,
                    ),
                )
            ),
        ),
        channels,
    )


def wake_row(harness: Acceptance, event_id: str) -> Any:
    return harness.database.execute(
        "SELECT state, stack_aggregate_pr_number AS pr, "
        "stack_aggregate_revision AS rev, stack_aggregate_head_sha AS head "
        "FROM wake_deliveries WHERE project_key = 'demo' AND event_id = ?",
        (event_id,),
    ).fetchone()


async def _stage_member_wake(harness: Acceptance, repo: RealRepo, *, issue_id: str,
                             sha: str, branch: str) -> Any:
    """Everything ``prepare_and_admit`` does EXCEPT the admission itself."""

    harness.seed_provenance(issue_id, sha)
    try:
        harness.queue.get(issue_id)
    except KeyError:
        harness.queue.admit(
            AdmissionRequest(
                issue_id=issue_id,
                project_key="demo",
                linear_priority=1,
                admitted_by="operator",
                instruction_id=f"chat-{issue_id}",
            )
        )
    harness.head = sha
    manifest = CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id=f"evt-{issue_id}",
        status="FABLE_READY",
        candidate_sha=sha,
        base_sha=repo.main_head,
        branch=branch,
        linear_issues=(issue_id,),
        changed_files=("src/app.py",),
        verification=(("uv run pytest -q", "passed"),),
        blockers=(),
        created_at=NOW.isoformat(),
    )
    path = write_manifest(harness.root, manifest, head_sha=sha)
    event = wake_event_for(manifest, path)
    snapshot = read_manifest_snapshot(path, root=harness.root)
    registration = harness.merger.register_wake("demo", event, manifest=snapshot)
    assert harness.merger.record_wake_delivery_success(
        "demo",
        thread_id=registration.thread_id,
        generation=registration.generation,
        event_id=event.event_id,
        claim_token=registration.claim_token,
        candidate_sha=sha,
    )
    return event


@pytest.mark.asyncio
async def test_release_committed_between_proof_and_admission_loses(
    tmp_path: Path,
) -> None:
    """Packet 2, required test (a).

    ``release`` commits on a SECOND connection between
    ``CandidateAdmission._run_checks`` and ``CodexMerger.admit_wake``. The
    admission must LOSE: zero stack columns, no state transition, and the
    wake still delivered and retryable.
    """

    from hermes_orchestrator.db import Database
    from hermes_orchestrator.review_intake import StackDesignationChanged

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    other = Database.open(harness.database.path)
    try:
        use_real_git(harness, repo)
        await founding_review(harness, repo)
        coordinator = coordinator_for(harness, repo, git)
        designation = coordinator.designate("demo", PR_NUMBER, by="operator")

        racing = AggregatePrCoordinator(
            projects=real_projects(repo),
            github=harness.github,
            git=git,
            database=other,
            now=lambda: NOW,
        )
        admission, channels = racing_admission(
            harness, repo, git=git, hook=lambda: racing.release("demo")
        )
        event = await _stage_member_wake(
            harness, repo,
            issue_id="ENG-202", sha=repo.candidate_b, branch=STACK_BRANCH,
        )
        with pytest.raises(StackDesignationChanged, match="no longer live"):
            admission.admit("demo", event, received_generation=1)
        assert channels.fired is True

        row = wake_row(harness, event.event_id)
        # Nothing at all was written by the losing admission.
        assert row["state"] == "delivered"
        assert (row["pr"], row["rev"], row["head"]) == (None, None, None)
        assert harness.merger.admitted_stack_binding("demo", event.event_id) is None
        # And the release -- the winner -- committed exactly once.
        released = coordinator.get("demo")
        assert released.state == "closed"
        assert released.designation_revision == (
            designation.designation_revision + 1
        )
        # The wake is genuinely RETRYABLE: it is still delivered, so the
        # identical candidate -- same event, same manifest, same SHA -- is
        # admitted unchanged the moment a designation is live again.
        set_live_pull(harness, repo.candidate_a)
        renewed = coordinator.designate("demo", PR_NUMBER, by="operator")
        harness.head = repo.candidate_b
        readmitted = stack_admission(harness, repo, git=git).admit(
            "demo", event, received_generation=1
        )
        assert readmitted.stack_binding is not None
        assert readmitted.stack_binding.aggregate_revision == (
            renewed.designation_revision
        )
        after = wake_row(harness, event.event_id)
        assert after["state"] == "admitted"
        assert (after["pr"], after["rev"], after["head"]) == (
            PR_NUMBER, renewed.designation_revision, repo.candidate_a,
        )
    finally:
        other.close()
        harness.close()


@pytest.mark.asyncio
async def test_redesignation_raced_against_admission_never_commits_the_old_binding(
    tmp_path: Path,
) -> None:
    """Packet 2, required test (b).

    A re-designation (release + designate, which advances
    ``designation_revision``) commits between the proof and the admission.
    The OLD binding is never newly committed, and the candidate is not
    rebound to the replacement designation.
    """

    from hermes_orchestrator.db import Database
    from hermes_orchestrator.review_intake import StackDesignationChanged

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    other = Database.open(harness.database.path)
    try:
        use_real_git(harness, repo)
        await founding_review(harness, repo)
        coordinator = coordinator_for(harness, repo, git)
        designation = coordinator.designate("demo", PR_NUMBER, by="operator")

        racing = AggregatePrCoordinator(
            projects=real_projects(repo),
            github=harness.github,
            git=git,
            database=other,
            now=lambda: NOW,
        )

        def redesignate() -> None:
            racing.release("demo")
            racing.designate("demo", PR_NUMBER, by="operator")

        admission, channels = racing_admission(
            harness, repo, git=git, hook=redesignate
        )
        event = await _stage_member_wake(
            harness, repo,
            issue_id="ENG-202", sha=repo.candidate_b, branch=STACK_BRANCH,
        )
        with pytest.raises(StackDesignationChanged):
            admission.admit("demo", event, received_generation=1)
        assert channels.fired is True

        row = wake_row(harness, event.event_id)
        assert row["state"] == "delivered"
        assert (row["pr"], row["rev"], row["head"]) == (None, None, None)
        assert harness.merger.admitted_stack_binding("demo", event.event_id) is None

        # The replacement designation is live and UNTOUCHED by the losing
        # admission: the candidate is bound to neither designation.
        replacement = coordinator.get("demo")
        assert replacement.state == "accepting"
        assert replacement.designation_revision == (
            designation.designation_revision + 2
        )
        assert harness.database.execute(
            "SELECT count(*) AS n FROM reviews WHERE reviewed_sha = ?",
            (repo.candidate_b,),
        ).fetchone()["n"] == 0
    finally:
        other.close()
        harness.close()


@pytest.mark.asyncio
async def test_admission_committed_first_makes_release_refuse(
    tmp_path: Path,
) -> None:
    """Packet 2, required test (c) -- the INVERSE ordering.

    The admission wins the compare-and-set. ``release`` must then observe
    the admitted obligation and refuse with ZERO designation change.
    """

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        use_real_git(harness, repo)
        await founding_review(harness, repo)
        coordinator = coordinator_for(harness, repo, git)
        designation = coordinator.designate("demo", PR_NUMBER, by="operator")

        event, admitted = await prepare_and_admit(
            harness,
            stack_admission(harness, repo, git=git),
            issue_id="ENG-202",
            sha=repo.candidate_b,
            base_sha=repo.main_head,
            branch=STACK_BRANCH,
        )
        assert admitted.stack_binding is not None
        row = wake_row(harness, event)
        assert row["state"] == "admitted"
        assert (row["pr"], row["rev"], row["head"]) == (
            PR_NUMBER, designation.designation_revision, repo.candidate_a,
        )

        with pytest.raises(AggregatePrConflict, match="admitted stack wake"):
            coordinator.release("demo")
        unchanged = coordinator.get("demo")
        assert unchanged.state == "accepting"
        assert unchanged.designation_revision == designation.designation_revision
        assert unchanged.head_sha == repo.candidate_a
        assert unchanged.revision == designation.revision
    finally:
        harness.close()


# --- INFRA-361: settle merged aggregate members ---------------------------
#
# The PR2 incident of September 16 on runtime adb8329a30f0: aggregate PR
# 3605's founder merged as a real squash, the ledger recorded the reviewed
# combined head and its ``combined_tree_equivalent`` landing proof, and
# three recorded members stayed ``'stacked'`` with their reviews ``'stale'``
# and no merge sha -- all three staled by the ORDINARY drive path BEFORE the
# external merge, with reason "pull request no longer matches the approved
# candidate". See ``docs/infra-361-aggregate-member-settlement.md``.


THIRD_ISSUE = "ENG-204"

#: Every typed refusal ``settle_stacked_members`` itself may report,
#: distinct from the ordinary drive-path fences a resume pass also emits.
MEMBER_REFUSALS = frozenset(
    {
        MEMBER_REFUSAL_EQUALS_COMBINED_HEAD,
        MEMBER_REFUSAL_MEMBERSHIP_UNRECORDED,
        MEMBER_REFUSAL_MERGE_SHA_RECORDED,
        MEMBER_REFUSAL_NO_RECORDED_APPROVAL,
        MEMBER_REFUSAL_NOT_ADMINISTRATIVE,
        MEMBER_REFUSAL_SETTLEMENT_UNAVAILABLE,
    }
)


class _NoRepairs:
    """The CI-repair port, with nothing to repair: this project's CI policy
    is 'none', so the tick only ever drives the stacked-candidate
    reconciliation."""

    def ci_repair_wake(self, project_key: str, merge_sha: str) -> None:
        return None

    def register_ci_repair(self, *args: Any, **kwargs: Any) -> None:
        raise AssertionError("no CI repair is expected")

    def pending_ci_repairs(self, project_key: str) -> tuple[Any, ...]:
        return ()

    def delivered_ci_repairs(self, project_key: str) -> tuple[Any, ...]:
        return ()

    def transfer_ci_repair_binding(self, *args: Any, **kwargs: Any) -> bool:
        return False

    def retire_ci_repair(self, *args: Any, **kwargs: Any) -> bool:
        return False


class _NoDelivery:
    async def deliver_ci_repair(self, project_key: str, wake: object) -> object:
        raise AssertionError("no CI repair delivery is expected")


async def three_member_aggregate(
    harness: Acceptance, repo: RealRepo, git: GitVerifier
) -> tuple[Any, Any, list[Any]]:
    """The PR2 shape: a founder and THREE independently reviewed members,
    each stacked onto one real cumulative combined head."""

    record_a = await founding_review(harness, repo)
    coordinator = coordinator_for(harness, repo, git)
    coordinator.designate("demo", PR_NUMBER, by="operator")
    members: list[Any] = []
    for issue_id, sha, branch, head in (
        ("ENG-202", repo.candidate_b, STACK_BRANCH, repo.ancestor_combined_head),
        (
            "ENG-203",
            repo.candidate_c,
            SECOND_STACK_BRANCH,
            repo.cumulative_second_head,
        ),
        (
            THIRD_ISSUE,
            repo.candidate_d,
            THIRD_STACK_BRANCH,
            repo.cumulative_third_head,
        ),
    ):
        record = await admit_and_approve_member(
            harness, repo, git, issue_id=issue_id, sha=sha, branch=branch
        )
        assert record.stack_state == "pending"
        member = publish(
            coordinator,
            harness,
            candidate_sha=sha,
            combined_head_sha=head,
            expected_revision=coordinator.get("demo").revision,
        )
        assert member.state == "stacked"
        members.append(record)
    # The founding merge lands the THREE-member combined head as a real
    # squash on a real integration branch.
    land_on_main(repo, repo.cumulative_third_squash_sha)
    return record_a, coordinator, members


def review_row(harness: Acceptance, review_id: str) -> Any:
    return harness.database.execute(
        "SELECT state, reason, merge_sha, stack_state FROM reviews "
        "WHERE review_id = ?",
        (review_id,),
    ).fetchone()


def member_state(harness: Acceptance, review_id: str) -> str:
    return str(
        harness.database.execute(
            "SELECT state FROM aggregate_stack_members WHERE review_id = ?",
            (review_id,),
        ).fetchone()["state"]
    )


def set_mirror(harness: Acceptance, review_id: str, value: str | None) -> None:
    """Diverge the ``reviews.stack_state`` MIRROR from the durable
    ``aggregate_stack_members`` ledger, exactly as the two halves can
    diverge in production (they are written by different transactions and
    the mirror carries values the old fence never covered)."""

    with harness.database.transaction() as connection:
        connection.execute(
            "UPDATE reviews SET stack_state = ? WHERE review_id = ?",
            (value, review_id),
        )


def land_on_main(repo: RealRepo, sha: str) -> None:
    """Make ``sha`` the REAL integration-branch head, locally and on the
    fixture's origin, so the founding merge's own reachability proof runs
    against a real ``main`` that actually contains the squash."""

    _git(repo.checkout, "branch", "-f", "main", sha)
    _git(repo.checkout, "push", "--force", "origin", "main")


def event_count(harness: Acceptance, event_type: str, review_id: str) -> int:
    return int(
        harness.database.execute(
            "SELECT count(*) AS n FROM events WHERE event_type = ? "
            "AND aggregate_id = ?",
            (event_type, review_id),
        ).fetchone()["n"]
    )


async def stale_through_the_pre_fix_drive(
    harness: Acceptance, record: Any, *, mirror: str = "integrated"
) -> Any:
    """Reproduce the incident residue through the REAL production drive.

    The pre-INFRA-361 fence read ONLY the ``reviews.stack_state`` mirror,
    so a durably recorded member whose mirror had diverged fell through to
    ``_drive_merge``'s ordinary exact-head binding check, compared the
    aggregate pull request's combined head against its own candidate SHA
    and was transitioned to ``'stale'``. Suppressing the new membership
    lookup for the duration of one drive reproduces exactly that path --
    the real ``merge_approved`` entry, the real transition, the real
    ``review.stale`` event and the real ``failed`` settlement -- so the
    recovery below runs against genuine residue, not a hand-written row.
    """

    set_mirror(harness, record.review_id, mirror)
    original = harness.service._recorded_member_row
    harness.service._recorded_member_row = lambda *args, **kwargs: None
    try:
        outcome = await harness.service.merge_approved(record.review_id)
    finally:
        harness.service._recorded_member_row = original
        set_mirror(harness, record.review_id, "stacked")
    return outcome


@pytest.mark.asyncio
async def test_three_members_settle_with_one_administratively_stale_member(
    tmp_path: Path,
) -> None:
    """The whole incident, through the real resume entry point: three
    recorded members on one real squash-landed combined head, one of them
    administratively stale, all three settling their OWN completion gate
    exactly once, and the aggregate closing only once every obligation is
    settled."""

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        use_real_git(harness, repo)
        record_a, coordinator, members = await three_member_aggregate(
            harness, repo, git
        )
        stale_member = members[1]

        staled = await stale_through_the_pre_fix_drive(harness, stale_member)
        assert staled.state == "stale"
        residue = review_row(harness, stale_member.review_id)
        assert residue["state"] == "stale"
        assert residue["reason"] == ADMINISTRATIVE_STALE_REASON
        assert residue["merge_sha"] is None
        assert member_state(harness, stale_member.review_id) == "stacked"
        assert (
            harness.settlements.get(stale_member.review_id).state == "failed"
        )
        assert harness.github.merge_calls == []

        finalize(coordinator, harness)
        harness.github.merge_result = MergeResult(
            repo.cumulative_third_squash_sha, already_merged=False
        )
        # THE real resume entry point: daemon startup, every intake
        # boundary and ``hermes merge-settle --project`` all converge here.
        outcomes = await harness.service.resume_settlements("demo")
        assert {outcome.state for outcome in outcomes} <= {"merged", "deferred"}

        aggregate = harness.database.execute(
            "SELECT state, landed_merge_sha, landed_combined_head_sha, "
            "landed_relation FROM aggregate_pull_requests WHERE "
            "project_key = 'demo'"
        ).fetchone()
        assert aggregate["landed_merge_sha"] == repo.cumulative_third_squash_sha
        assert aggregate["landed_combined_head_sha"] == repo.cumulative_third_head
        assert aggregate["landed_relation"] == "combined_tree_equivalent"
        assert aggregate["state"] == "closed"

        for record in (record_a, *members):
            row = review_row(harness, record.review_id)
            assert row["state"] == "merged", record.review_id
            assert row["merge_sha"] == repo.cumulative_third_squash_sha
            assert event_count(harness, "merge.proven", record.review_id) == 1
            assert event_count(harness, "review.merged", record.review_id) == 1
        for record in members:
            assert review_row(harness, record.review_id)["stack_state"] == (
                "integrated"
            )
            assert member_state(harness, record.review_id) == "integrated"

        # Each stacked issue completed through its OWN gate exactly once.
        completed = [
            issue
            for issue, status, _alias in harness.linear.targets
            if status == "Done"
        ]
        assert sorted(completed) == ["ENG-201", "ENG-202", "ENG-203", THIRD_ISSUE]
        projections = len(harness.linear.targets)

        # Exactly one GitHub merge happened at all, under the FOUNDING
        # review's own effect id.
        assert len(harness.github.merge_calls) == 1
        assert harness.github.merge_calls[0]["effect_id"] == (
            f"merge:{record_a.review_id}"
        )

        # Repeated settlement is a no-op: no duplicate receipts or events.
        assert await harness.service.resume_settlements("demo") == ()
        assert await harness.service.reconcile_stacked_candidates("demo") == ()
        for record in (record_a, *members):
            assert event_count(harness, "merge.proven", record.review_id) == 1
            assert event_count(harness, "review.merged", record.review_id) == 1
        assert len(harness.linear.targets) == projections
        assert len(harness.github.merge_calls) == 1
    finally:
        harness.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mirror", [None, "superseded", "integrated"])
@pytest.mark.parametrize("close_aggregate", [False, True])
async def test_the_ordinary_drive_path_never_stales_a_recorded_member(
    tmp_path: Path, mirror: str | None, close_aggregate: bool
) -> None:
    """Regression, INFRA-361: whatever the ``reviews.stack_state`` mirror
    reads, and whether or not the aggregate designation is still live, a
    DURABLY RECORDED member is refused by the ordinary drive path with the
    typed reason and zero writes -- it is never staled."""

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        use_real_git(harness, repo)
        await founding_review(harness, repo)
        coordinator = coordinator_for(harness, repo, git)
        coordinator.designate("demo", PR_NUMBER, by="operator")
        record_b = await admit_and_approve_member(
            harness, repo, git,
            issue_id="ENG-202", sha=repo.candidate_b, branch=STACK_BRANCH,
        )
        publish(
            coordinator, harness,
            candidate_sha=repo.candidate_b,
            combined_head_sha=repo.ancestor_combined_head,
            expected_revision=1,
        )
        set_mirror(harness, record_b.review_id, mirror)
        if close_aggregate:
            with harness.database.transaction() as connection:
                connection.execute(
                    "UPDATE aggregate_pull_requests SET state = 'closed' "
                    "WHERE project_key = 'demo'"
                )

        approved_outcome = await harness.service.merge_approved(record_b.review_id)
        assert approved_outcome.state == "deferred"
        assert approved_outcome.reason == STACK_MEMBER_RECORDED
        driven = await harness.service._drive_merge(record_b.review_id)
        assert driven.state == "deferred"
        assert driven.reason == STACK_MEMBER_RECORDED
        await harness.service.resume_settlements("demo")

        row = review_row(harness, record_b.review_id)
        assert row["state"] == "approved"
        assert row["reason"] is None
        assert row["merge_sha"] is None
        assert row["stack_state"] == mirror
        assert member_state(harness, record_b.review_id) == "stacked"
        assert event_count(harness, "review.stale", record_b.review_id) == 0
        assert harness.github.merge_calls == []
    finally:
        harness.close()


@pytest.mark.asyncio
async def test_a_member_recorded_during_the_drive_refuses_inside_the_cas(
    tmp_path: Path,
) -> None:
    """The exact race the incident hint names: the membership is recorded
    AFTER the review entered the drive path. Every check before the stale
    write runs against a snapshot taken before an ``await`` on GitHub, so
    the membership fence is re-proven INSIDE the transition's own
    transaction -- and the refusal is byte-for-byte zero-write."""

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        use_real_git(harness, repo)
        await founding_review(harness, repo)
        coordinator = coordinator_for(harness, repo, git)
        coordinator.designate("demo", PR_NUMBER, by="operator")
        record_b = await admit_and_approve_member(
            harness, repo, git,
            issue_id="ENG-202", sha=repo.candidate_b, branch=STACK_BRANCH,
        )
        publish(
            coordinator, harness,
            candidate_sha=repo.candidate_b,
            combined_head_sha=repo.ancestor_combined_head,
            expected_revision=1,
        )
        set_mirror(harness, record_b.review_id, "integrated")

        original = harness.service._recorded_member_row

        def only_inside_the_transaction(
            record: Any, connection: Any | None = None
        ) -> Any:
            # No membership visible to any snapshot read; the membership
            # lands exactly when the transition's own transaction looks.
            return None if connection is None else original(record, connection)

        harness.service._recorded_member_row = only_inside_the_transaction
        try:
            outcome = await harness.service._drive_merge(record_b.review_id)
        finally:
            harness.service._recorded_member_row = original

        assert outcome.state == "deferred"
        assert outcome.reason == STACK_MEMBER_RECORDED
        row = review_row(harness, record_b.review_id)
        assert row["state"] == "approved"
        assert row["reason"] is None
        assert event_count(harness, "review.stale", record_b.review_id) == 0
        assert harness.github.merge_calls == []
    finally:
        harness.close()


@pytest.mark.asyncio
async def test_an_interrupted_member_settlement_converges_exactly_once(
    tmp_path: Path,
) -> None:
    """Interrupted settlement: the member's review write, its receipt, its
    membership promotion and its mirror all commit together, and the crash
    lands between that transaction and the settlement-ledger/projection
    tail. The repeated settlement converges through the ordinary resume
    entry with no duplicate receipts, events or projections."""

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        use_real_git(harness, repo)
        record_a, coordinator, members = await three_member_aggregate(
            harness, repo, git
        )
        stale_member = members[1]
        assert (
            await stale_through_the_pre_fix_drive(harness, stale_member)
        ).state == "stale"
        finalize(coordinator, harness)
        harness.github.merge_result = MergeResult(
            repo.cumulative_third_squash_sha, already_merged=False
        )

        crashed: list[str] = []
        original_mark_settled = harness.settlements.mark_settled

        def crash_once(settlement_id: str, *, token: str) -> None:
            if settlement_id == stale_member.review_id and not crashed:
                crashed.append(settlement_id)
                raise RuntimeError("process died before the settlement tail")
            original_mark_settled(settlement_id, token=token)

        harness.settlements.mark_settled = crash_once
        with pytest.raises(RuntimeError, match="process died"):
            await harness.service.resume_settlements("demo")
        harness.settlements.mark_settled = original_mark_settled
        assert crashed == [stale_member.review_id]

        # The review, its receipt, its membership row and its mirror all
        # committed together -- the settlement tail did not.
        interrupted = review_row(harness, stale_member.review_id)
        assert interrupted["state"] == "merged"
        assert interrupted["merge_sha"] == repo.cumulative_third_squash_sha
        assert interrupted["stack_state"] == "integrated"
        assert member_state(harness, stale_member.review_id) == "integrated"
        assert harness.settlements.get(stale_member.review_id).state == "merged"

        await harness.service.resume_settlements("demo")
        await harness.service.resume_settlements("demo")

        assert harness.settlements.get(stale_member.review_id).state == "settled"
        for record in (record_a, *members):
            row = review_row(harness, record.review_id)
            assert row["state"] == "merged", record.review_id
            assert row["merge_sha"] == repo.cumulative_third_squash_sha
            assert event_count(harness, "merge.proven", record.review_id) == 1
            assert event_count(harness, "review.merged", record.review_id) == 1
        completed = [
            issue
            for issue, status, _alias in harness.linear.targets
            if status == "Done"
        ]
        assert sorted(completed) == ["ENG-201", "ENG-202", "ENG-203", THIRD_ISSUE]
        assert len(harness.github.merge_calls) == 1
        assert harness.database.execute(
            "SELECT state FROM aggregate_pull_requests WHERE project_key = 'demo'"
        ).fetchone()["state"] == "closed"
    finally:
        harness.close()


@pytest.mark.asyncio
async def test_the_maintenance_cadence_recovers_the_incident_shape(
    tmp_path: Path,
) -> None:
    """The replay through the REAL maintenance entry point: the periodic
    ``CiSettlementTick`` drives ``reconcile_stacked_candidates`` on its own
    cadence, so the residue converges without any startup, intake boundary
    or operator command at all."""

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        use_real_git(harness, repo)
        record_a, coordinator, members = await three_member_aggregate(
            harness, repo, git
        )
        stale_member = members[1]
        assert (
            await stale_through_the_pre_fix_drive(harness, stale_member)
        ).state == "stale"
        finalize(coordinator, harness)
        harness.github.merge_result = MergeResult(
            repo.cumulative_third_squash_sha, already_merged=False
        )
        # The founding merge lands; the member tail is left to the cadence.
        assert (
            await harness.service.merge_approved(record_a.review_id)
        ).state == "merged"

        tick = CiSettlementTick(
            projects=real_projects(repo),
            window=harness.window,
            reviews=harness.service,
            repairs=_NoRepairs(),
            delivery=_NoDelivery(),
            ci_policy=lambda project_key: "none",
            now=lambda: NOW,
        )
        for _ in range(2):
            reports = await tick.tick()
            assert [report.project_key for report in reports] == ["demo"]

        for record in (record_a, *members):
            row = review_row(harness, record.review_id)
            assert row["state"] == "merged", record.review_id
            assert row["merge_sha"] == repo.cumulative_third_squash_sha
            assert event_count(harness, "merge.proven", record.review_id) == 1
        assert member_state(harness, stale_member.review_id) == "integrated"
        assert harness.database.execute(
            "SELECT state FROM aggregate_pull_requests WHERE project_key = 'demo'"
        ).fetchone()["state"] == "closed"
    finally:
        harness.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind",
    [
        "different_reason",
        "corrections_required",
        "superseded",
        "withdrawn",
        "no_recorded_approval",
        "equals_combined_head",
        "revoked_for_rework",
    ],
)
async def test_a_genuinely_invalidated_member_stays_a_typed_refusal(
    tmp_path: Path, kind: str
) -> None:
    """Every ineligible member is refused with its own typed reason and
    ZERO writes: it keeps its recorded membership, its review is left
    exactly as found, no merge sha is invented, and the aggregate
    designation stays open because an obligation is still outstanding."""

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        use_real_git(harness, repo)
        record_a, coordinator, members = await three_member_aggregate(
            harness, repo, git
        )
        blocked = members[1]
        if kind == "equals_combined_head":
            # No member may individually equal the aggregate PR head.
            with harness.database.transaction() as connection:
                connection.execute(
                    "UPDATE reviews SET reviewed_sha = ? WHERE review_id = ?",
                    (repo.cumulative_third_head, blocked.review_id),
                )
                connection.execute(
                    "UPDATE aggregate_stack_members SET candidate_sha = ? "
                    "WHERE review_id = ?",
                    (repo.cumulative_third_head, blocked.review_id),
                )
            expected = MEMBER_REFUSAL_EQUALS_COMBINED_HEAD
        elif kind in ("corrections_required", "superseded", "withdrawn"):
            with harness.database.transaction() as connection:
                connection.execute(
                    "UPDATE reviews SET state = ? WHERE review_id = ?",
                    (kind, blocked.review_id),
                )
            expected = None  # silently skipped, never settled
        else:
            assert (
                await stale_through_the_pre_fix_drive(harness, blocked)
            ).state == "stale"
            if kind == "different_reason":
                with harness.database.transaction() as connection:
                    connection.execute(
                        "UPDATE reviews SET reason = ? WHERE review_id = ?",
                        ("the reviewer withdrew the approval", blocked.review_id),
                    )
                expected = MEMBER_REFUSAL_NOT_ADMINISTRATIVE
            elif kind == "no_recorded_approval":
                with harness.database.transaction() as connection:
                    connection.execute(
                        "DELETE FROM events WHERE aggregate_id = ? AND "
                        "event_type = 'review.recorded'",
                        (blocked.review_id,),
                    )
                expected = MEMBER_REFUSAL_NO_RECORDED_APPROVAL
            else:
                with harness.database.transaction() as connection:
                    connection.execute(
                        "UPDATE merge_settlements SET reason = ? "
                        "WHERE settlement_id = ?",
                        (
                            f"{REVOKED_FOR_REWORK}: returned to the lead",
                            blocked.review_id,
                        ),
                    )
                expected = MEMBER_REFUSAL_SETTLEMENT_UNAVAILABLE
        before = dict(review_row(harness, blocked.review_id))

        finalize(coordinator, harness)
        harness.github.merge_result = MergeResult(
            repo.cumulative_third_squash_sha, already_merged=False
        )
        outcomes = await harness.service.resume_settlements("demo")
        refusals = [
            outcome.reason
            for outcome in outcomes
            if outcome.review_id == blocked.review_id
            and outcome.state == "deferred"
            and outcome.reason in MEMBER_REFUSALS
        ]
        if expected is None:
            assert refusals == []
        else:
            assert refusals == [expected]

        assert dict(review_row(harness, blocked.review_id)) == before
        assert member_state(harness, blocked.review_id) == "stacked"
        # The aggregate closes only when every member obligation is settled.
        assert harness.database.execute(
            "SELECT state FROM aggregate_pull_requests WHERE project_key = 'demo'"
        ).fetchone()["state"] == "settling"
        # ... while every ELIGIBLE member still settled its own gate.
        for record in (record_a, members[0], members[2]):
            assert review_row(harness, record.review_id)["state"] == "merged"
    finally:
        harness.close()


@pytest.mark.asyncio
async def test_a_stale_member_outside_the_proven_combined_tree_is_never_settled(
    tmp_path: Path,
) -> None:
    """A member not included in the proven combined tree, and an aggregate
    with no landing proof for the reviewed combined head, both stay
    outstanding: nothing is settled, nothing is closed, and the residue is
    still recoverable on a later pass."""

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        use_real_git(harness, repo)
        record_a, coordinator, members = await three_member_aggregate(
            harness, repo, git
        )
        stale_member = members[1]
        assert (
            await stale_through_the_pre_fix_drive(harness, stale_member)
        ).state == "stale"
        # Neither the recorded incorporation head nor its candidate is
        # supported by this substituted incorporation: the rewrite contains
        # B2, not this member C. Candidate fallback must refuse it too.
        with harness.database.transaction() as connection:
            connection.execute(
                "UPDATE aggregate_stack_members SET stacked_head_sha = ? "
                "WHERE review_id = ?",
                (repo.rewritten_combined_head, stale_member.review_id),
            )
        finalize(coordinator, harness)

        # A merge sha that does not land the reviewed combined head has NO
        # landing proof at all, so ``_settle_aggregate_stack`` settles and
        # closes nothing whatsoever.
        assert harness.service._prove_landing(
            "demo",
            combined_head_sha=repo.cumulative_third_head,
            merge_sha=repo.squash_sha,
        ) is None
        assert await harness.service._settle_aggregate_stack(
            dict(
                harness.database.execute(
                    "SELECT * FROM aggregate_pull_requests WHERE "
                    "project_key = 'demo'"
                ).fetchone()
            ),
            merge_sha=repo.squash_sha,
        ) == ()
        for record in (record_a, *members):
            assert review_row(harness, record.review_id)["state"] != "merged"

        harness.github.merge_result = MergeResult(
            repo.cumulative_third_squash_sha, already_merged=False
        )
        await harness.service.resume_settlements("demo")
        assert review_row(harness, stale_member.review_id)["state"] == "stale"
        assert review_row(harness, stale_member.review_id)["merge_sha"] is None
        assert member_state(harness, stale_member.review_id) == "stacked"
        assert harness.database.execute(
            "SELECT state FROM aggregate_pull_requests WHERE project_key = 'demo'"
        ).fetchone()["state"] == "settling"
        assert review_row(harness, record_a.review_id)["state"] == "merged"
    finally:
        harness.close()


# --- INFRA-361 Sol correction 0d222b2c packet 1: the exact-head pre-merge gate


#: The durable tables a refused founding merge must leave byte-for-byte
#: untouched: review, member, aggregate and settlement state, the CI
#: ledger, and the gate's own evidence/intent ledgers.
GATED_STATE_TABLES = (
    "reviews",
    "aggregate_stack_members",
    "aggregate_pull_requests",
    "merge_settlements",
    "ci_merge_ledger",
    "aggregate_merge_evidence",
    "aggregate_merge_intents",
)


def state_snapshot(harness: Acceptance) -> dict[str, list[tuple[Any, ...]]]:
    return {
        table: [
            tuple(row)
            for row in harness.database.execute(
                f"SELECT * FROM {table} ORDER BY rowid"
            ).fetchall()
        ]
        for table in GATED_STATE_TABLES
    }


def event_types(harness: Acceptance) -> list[str]:
    return [
        str(row["event_type"])
        for row in harness.database.execute(
            "SELECT event_type FROM events ORDER BY rowid"
        ).fetchall()
    ]


class ScriptedEvidence:
    """The production ``ReviewService.merge_evidence`` seam, scripted.

    The DEFAULT port is :class:`CiStatusEvidence` over the harness's own
    ``FakeStatusPort`` -- the same CI fake the merge window reconciles
    through -- which is what the ordinary tests drive. This one exists for
    the three outcomes a real evidence provider can produce that a status
    fake keyed by sha cannot express:

    - ``unavailable``: the provider raises, or serves no such obligation.
    - ``wrong_head``: the provider answers about a DIFFERENT head (a CI
      API returning the branch's newest pipeline rather than the exact
      revision that was asked for).
    - a competing mutation that lands DURING the observation, which is how
      the ``stale_revision`` refusal is reached through the real entry
      point (``on_observe``).
    """

    def __init__(
        self,
        *,
        states: dict[str, str] | None = None,
        head_override: str | None = None,
        raises: bool = False,
        on_observe: Any = None,
    ) -> None:
        self.states = dict(states or {})
        self.head_override = head_override
        self.raises = raises
        self.on_observe = on_observe
        self.calls: list[tuple[str, str]] = []

    def observe(
        self,
        project_key: str,
        *,
        obligation: str,
        repository: str,
        pr_number: int,
        branch: str,
        head_sha: str,
    ) -> MergeEvidence | None:
        self.calls.append((obligation, head_sha))
        if self.on_observe is not None:
            self.on_observe()
        if self.raises:
            raise CircleCiError("the evidence provider is unreachable")
        state = self.states.get(obligation)
        if state is None:
            return None
        return MergeEvidence(
            obligation=obligation,
            head_sha=self.head_override or head_sha,
            state=state,
            detail=f"{obligation} is {state}",
        )


async def finalized_aggregate(
    harness: Acceptance, repo: RealRepo, git: GitVerifier
) -> tuple[Any, Any, Any, str]:
    """A founder plus one stacked member, FINALIZED and ready to merge,
    with NO evidence seeded: the gate decides everything from here."""

    record_a = await founding_review(harness, repo)
    coordinator = coordinator_for(harness, repo, git)
    coordinator.designate("demo", PR_NUMBER, by="operator")
    record_b = await admit_and_approve_member(
        harness, repo, git,
        issue_id="ENG-202", sha=repo.candidate_b, branch=STACK_BRANCH,
    )
    combined_head = repo.ancestor_combined_head
    publish(
        coordinator, harness,
        candidate_sha=repo.candidate_b,
        combined_head_sha=combined_head,
        expected_revision=coordinator.get("demo").revision,
    )
    finalized = finalize(coordinator, harness, prove_ci=False)
    assert finalized.finalized_head_sha == combined_head
    harness.github.merge_result = MergeResult(repo.squash_sha, already_merged=False)
    return record_a, record_b, coordinator, combined_head


def expire_merge_lease(harness: Acceptance, review_id: str) -> None:
    """Expire the crashed owner's merge lease, as real time would.

    The harness clock is fixed, so an interrupted ``merging`` settlement
    would otherwise hold its lease forever and every resume entry would
    refuse with "the exclusive merge claim is held elsewhere". Expiring
    the lease is exactly the production recovery ``MergeSettlements.claim``
    already implements for a crashed mid-boundary owner.
    """

    with harness.database.transaction() as connection:
        connection.execute(
            "UPDATE merge_settlements SET lease_expires_at = ? WHERE "
            "settlement_id = ?",
            ("2000-01-01T00:00:00+00:00", review_id),
        )


def bump_designation(harness: Acceptance) -> None:
    """A competing ``release``/``redesignate``-shaped mutation."""

    with harness.database.transaction() as connection:
        connection.execute(
            "UPDATE aggregate_pull_requests SET designation_revision = "
            "designation_revision + 1 WHERE project_key = 'demo'"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    ["success", "pending", "failure", "unavailable", "wrong_head", "stale_revision"],
)
async def test_the_exact_head_ci_gate_decides_the_founding_merge(
    tmp_path: Path, case: str
) -> None:
    """Sol correction 0d222b2c packet 1, required test 1.

    Through the REAL founding merge entry point (``merge_approved``), the
    configured exact-head CI obligation decides whether the aggregate pull
    request may cross the GitHub merge boundary at all. ONLY success
    merges, and it merges exactly once; every other outcome is a typed
    refusal that calls GitHub zero times and leaves review, member,
    aggregate, settlement, CI-ledger and gate state byte-for-byte as
    found.
    """

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        use_real_git(harness, repo)
        record_a, record_b, _coordinator, combined_head = await finalized_aggregate(
            harness, repo, git
        )
        assert harness.service._merge_gate.configured("demo") == ("ci",)

        expected_code: str | None = None
        if case == "success":
            prove_obligation(harness, combined_head)
        elif case == "pending":
            # The harness CI fake's own default for an unseeded sha.
            expected_code = "pending"
        elif case == "failure":
            prove_obligation(
                harness, combined_head, outcome="failure", reason="build failed"
            )
            expected_code = "failing"
        elif case == "unavailable":
            harness.service.merge_evidence = ScriptedEvidence(raises=True)
            expected_code = "unavailable"
        elif case == "wrong_head":
            harness.service.merge_evidence = ScriptedEvidence(
                states={"ci": "success"}, head_override=repo.candidate_a
            )
            expected_code = "wrong_head"
        else:
            harness.service.merge_evidence = ScriptedEvidence(
                states={"ci": "success"}, on_observe=lambda: bump_designation(harness)
            )
            expected_code = "stale_revision"

        before = state_snapshot(harness)
        before_events = event_types(harness)
        outcome = await harness.service.merge_approved(record_a.review_id)

        if case == "success":
            assert outcome.state == "merged"
            assert outcome.merge_sha == repo.squash_sha
            assert len(harness.github.merge_calls) == 1
            assert harness.github.merge_calls[0]["expected_head_sha"] == (
                combined_head
            )
            # The receipt is bound to the intent that authorized it, and
            # the CI obligation it proved is durable.
            intent = harness.database.execute(
                "SELECT * FROM aggregate_merge_intents WHERE project_key = 'demo'"
            ).fetchone()
            assert intent["state"] == "landed"
            assert intent["merge_sha"] == repo.squash_sha
            assert intent["combined_head_sha"] == combined_head
            assert intent["designation_revision"] == 1
            evidence = harness.database.execute(
                "SELECT * FROM aggregate_merge_evidence WHERE project_key = 'demo'"
            ).fetchall()
            assert [
                (row["obligation"], row["head_sha"], row["state"]) for row in evidence
            ] == [("ci", combined_head, "success")]
            # A GATED founding merge owes no post-merge CI custody: the
            # receipt records at merge time and no ``review.ci_pending``
            # is ever written for it.
            assert event_count(harness, "review.ci_pending", record_a.review_id) == 0
            ledger = harness.database.execute(
                "SELECT state, reason FROM ci_merge_ledger WHERE merge_sha = ?",
                (repo.squash_sha,),
            ).fetchone()
            assert ledger["state"] == "resolved"
            assert ledger["reason"] == "ci_proven_by_exact_head_pre_merge_gate"
            # And the member settles under the same proven evidence.
            assert review_row(harness, record_b.review_id)["state"] == "merged"
            assert member_state(harness, record_b.review_id) == "integrated"
            assert harness.database.execute(
                "SELECT state FROM aggregate_pull_requests WHERE "
                "project_key = 'demo'"
            ).fetchone()["state"] == "closed"
            return

        assert outcome.state == "deferred"
        assert expected_code is not None
        assert expected_code in outcome.reason
        assert outcome.reason.startswith("aggregate merge gate:")
        assert harness.github.merge_calls == []
        after = state_snapshot(harness)
        if case == "stale_revision":
            # The ONE deliberate competing mutation is the designation
            # bump the racing writer committed; nothing else moved.
            assert after["aggregate_pull_requests"] != (
                before["aggregate_pull_requests"]
            )
            for table in GATED_STATE_TABLES:
                if table != "aggregate_pull_requests":
                    assert after[table] == before[table], table
        else:
            assert after == before
        # Nothing but the settlement claim/release lifecycle was journaled.
        new_events = event_types(harness)[len(before_events):]
        assert set(new_events) <= {"settlement.claimed", "settlement.released"}
        assert review_row(harness, record_a.review_id)["state"] == "approved"
        assert review_row(harness, record_b.review_id)["merge_sha"] is None
        assert member_state(harness, record_b.review_id) == "stacked"
    finally:
        harness.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    ["success", "pending", "failure", "unavailable", "wrong_head", "stale_revision"],
)
async def test_the_preview_gate_decides_the_founding_merge_alongside_ci(
    tmp_path: Path, case: str
) -> None:
    """Sol correction 0d222b2c packet 1, required test 2.

    A project that configures BOTH obligations must prove both. CI is held
    successful throughout, so the decision here is the preview/deployment
    evidence alone -- and the same six outcomes apply to it, through the
    same production entry point.
    """

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        use_real_git(harness, repo)
        # The project configures a preview/deployment obligation as well.
        harness.service.merge_obligations = lambda _project: ("ci", "preview")
        record_a, record_b, _coordinator, combined_head = await finalized_aggregate(
            harness, repo, git
        )
        assert harness.service._merge_gate.configured("demo") == ("ci", "preview")

        preview_states = {"ci": "success", "preview": "success"}
        head_override = None
        raises = False
        on_observe = None
        expected_code: str | None = None
        expected_obligation = "preview"
        if case == "pending":
            preview_states["preview"] = "pending"
            expected_code = "pending"
        elif case == "failure":
            preview_states["preview"] = "failure"
            expected_code = "failing"
        elif case == "unavailable":
            del preview_states["preview"]
            expected_code = "unavailable"
        elif case == "wrong_head":
            head_override = repo.candidate_a
            expected_code = "wrong_head"
            expected_obligation = "ci"  # the first obligation observed
        elif case == "stale_revision":
            on_observe = lambda: bump_designation(harness)  # noqa: E731
            expected_code = "stale_revision"
            expected_obligation = "aggregate"

        evidence_port = ScriptedEvidence(
            states=preview_states,
            head_override=head_override,
            raises=raises,
            on_observe=on_observe,
        )
        harness.service.merge_evidence = evidence_port

        before = state_snapshot(harness)
        outcome = await harness.service.merge_approved(record_a.review_id)

        if case == "success":
            assert outcome.state == "merged"
            assert len(harness.github.merge_calls) == 1
            # BOTH obligations were observed for the exact combined head
            # and both are durably successful and bound to the intent.
            assert sorted(evidence_port.calls) == [
                ("ci", combined_head),
                ("preview", combined_head),
            ]
            rows = harness.database.execute(
                "SELECT obligation, head_sha, state FROM "
                "aggregate_merge_evidence WHERE project_key = 'demo' "
                "ORDER BY obligation"
            ).fetchall()
            assert [tuple(row) for row in rows] == [
                ("ci", combined_head, "success"),
                ("preview", combined_head, "success"),
            ]
            binding = json.loads(
                str(
                    harness.database.execute(
                        "SELECT binding_json FROM aggregate_merge_intents "
                        "WHERE project_key = 'demo'"
                    ).fetchone()["binding_json"]
                )
            )
            assert [item["obligation"] for item in binding] == ["ci", "preview"]
            assert event_count(harness, "review.ci_pending", record_a.review_id) == 0
            return

        assert outcome.state == "deferred"
        assert expected_code is not None
        assert expected_code in outcome.reason
        assert f"gate: {expected_obligation} evidence" in outcome.reason
        assert harness.github.merge_calls == []
        after = state_snapshot(harness)
        if case == "stale_revision":
            for table in GATED_STATE_TABLES:
                if table != "aggregate_pull_requests":
                    assert after[table] == before[table], table
        else:
            assert after == before
        assert review_row(harness, record_a.review_id)["state"] == "approved"
        assert member_state(harness, record_b.review_id) == "stacked"
    finally:
        harness.close()


@pytest.mark.asyncio
async def test_a_competing_writer_wins_or_loses_the_gate_by_compare_and_set(
    tmp_path: Path,
) -> None:
    """Sol correction 0d222b2c packet 1, required test 3.

    TWO connections to the same database, with barriers around the FINAL
    gate observation and around the GitHub call, prove the binding is
    atomic with the exact designation revision and combined head:

    - a competing designation/head mutation that commits while the gate is
      observing makes the INTENT transaction lose -- no intent is bound,
      nothing is written, GitHub is never called;
    - a competing EVIDENCE mutation that commits between the bound intent
      and the merge boundary makes the CONSUME compare-and-set lose -- the
      intent stays unconsumed, GitHub is never called.

    Neither is a check-then-act: in both cases the loser's own write is
    the thing that fails, and the aggregate is left exactly as the winner
    left it.
    """

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    rival = Database.open(harness.root / "state.db")
    try:
        use_real_git(harness, repo)
        record_a, record_b, _coordinator, combined_head = await finalized_aggregate(
            harness, repo, git
        )
        prove_obligation(harness, combined_head)

        # --- (a) the competing DESIGNATION mutation, on the rival
        # connection, committed inside the gate's observation window.
        observed: list[str] = []

        def _race_designation() -> None:
            observed.append("observed")
            with rival.transaction() as connection:
                connection.execute(
                    "UPDATE aggregate_pull_requests SET revision = "
                    "revision + 1, updated_at = ? WHERE project_key = 'demo'",
                    (NOW.isoformat(),),
                )

        harness.service.merge_evidence = ScriptedEvidence(
            states={"ci": "success"}, on_observe=_race_designation
        )
        before = state_snapshot(harness)
        outcome = await harness.service.merge_approved(record_a.review_id)
        assert observed == ["observed"]
        assert outcome.state == "deferred"
        assert "stale_revision" in outcome.reason
        assert harness.github.merge_calls == []
        assert harness.database.execute(
            "SELECT count(*) AS n FROM aggregate_merge_intents"
        ).fetchone()["n"] == 0
        after = state_snapshot(harness)
        for table in GATED_STATE_TABLES:
            if table != "aggregate_pull_requests":
                assert after[table] == before[table], table

        # Put the rival's mutation back so the gate can bind again.
        with rival.transaction() as connection:
            connection.execute(
                "UPDATE aggregate_pull_requests SET revision = revision - 1 "
                "WHERE project_key = 'demo'"
            )

        # --- (b) the competing EVIDENCE mutation, committed on the rival
        # connection between the bound intent and the merge boundary.
        harness.service.merge_evidence = ScriptedEvidence(states={"ci": "success"})
        real_consume = harness.service._merge_gate.consume

        def _race_evidence(intent: Any) -> Any:
            # A newer exact-head observation for the SAME head, recorded by
            # a competing worker: still successful, but a different
            # ``evidence_revision`` than the one this intent was bound to.
            # The intent must lose at the compare-and-set even though the
            # obligation still reads success -- it was authorized against
            # a revision that is no longer the live one.
            with rival.transaction() as connection:
                connection.execute(
                    "UPDATE aggregate_merge_evidence SET "
                    "detail = 'a newer pipeline for the same head', "
                    "evidence_revision = evidence_revision + 1 "
                    "WHERE project_key = 'demo'"
                )
            return real_consume(intent)

        harness.service._merge_gate.consume = _race_evidence
        outcome = await harness.service.merge_approved(record_a.review_id)
        assert outcome.state == "deferred"
        assert "stale_revision" in outcome.reason
        assert "evidence" in outcome.reason
        assert harness.github.merge_calls == []
        intent_row = harness.database.execute(
            "SELECT intent_id, state FROM aggregate_merge_intents WHERE "
            "project_key = 'demo'"
        ).fetchone()
        assert intent_row["state"] == "observed"
        assert review_row(harness, record_a.review_id)["state"] == "approved"
        assert member_state(harness, record_b.review_id) == "stacked"

        losing_intent = str(intent_row["intent_id"])

        # --- and the winner: the loser's binding is superseded, a FRESH
        # intent is bound against the live evidence revision, and the SAME
        # entry point merges exactly once.
        harness.service._merge_gate.consume = real_consume
        outcome = await harness.service.merge_approved(record_a.review_id)
        assert outcome.state == "merged"
        assert len(harness.github.merge_calls) == 1
        rows = {
            str(row["intent_id"]): str(row["state"])
            for row in harness.database.execute(
                "SELECT intent_id, state FROM aggregate_merge_intents WHERE "
                "project_key = 'demo'"
            ).fetchall()
        }
        assert rows[losing_intent] == "superseded"
        landed = harness.database.execute(
            "SELECT intent_id, merge_sha FROM aggregate_merge_intents WHERE "
            "project_key = 'demo' AND state = 'landed'"
        ).fetchone()
        assert str(landed["intent_id"]) != losing_intent
        assert landed["merge_sha"] == repo.squash_sha
    finally:
        rival.close()
        harness.close()


@pytest.mark.asyncio
async def test_a_crash_between_the_intent_and_the_github_call_replays_once(
    tmp_path: Path,
) -> None:
    """Sol correction 0d222b2c packet 1, required test 4 (first half).

    The process dies after the durable merge intent is bound and before
    the GitHub call. Replay through the real entry point re-proves the
    gate, REUSES the same intent (one durable authorization, not two) and
    performs exactly one merge.
    """

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        use_real_git(harness, repo)
        record_a, record_b, _coordinator, combined_head = await finalized_aggregate(
            harness, repo, git
        )
        prove_obligation(harness, combined_head)

        class _Crash(RuntimeError):
            pass

        original = harness.service._merge.merge_approved

        def _die(*args: Any, **kwargs: Any) -> Any:
            raise _Crash("the process died before the GitHub call")

        harness.service._merge.merge_approved = _die
        with pytest.raises(_Crash):
            await harness.service.merge_approved(record_a.review_id)
        crashed = harness.database.execute(
            "SELECT * FROM aggregate_merge_intents WHERE project_key = 'demo'"
        ).fetchall()
        assert len(crashed) == 1
        assert crashed[0]["state"] == "merging"
        assert crashed[0]["merge_sha"] is None
        assert harness.github.merge_calls == []
        intent_id = str(crashed[0]["intent_id"])

        # Replay: the SAME intent id converges; no second authorization.
        harness.service._merge.merge_approved = original
        expire_merge_lease(harness, record_a.review_id)
        outcome = await harness.service.merge_approved(record_a.review_id)
        assert outcome.state == "merged"
        assert len(harness.github.merge_calls) == 1
        rows = harness.database.execute(
            "SELECT intent_id, state, merge_sha FROM aggregate_merge_intents "
            "WHERE project_key = 'demo'"
        ).fetchall()
        assert len(rows) == 1
        assert str(rows[0]["intent_id"]) == intent_id
        assert rows[0]["state"] == "landed"
        assert rows[0]["merge_sha"] == repo.squash_sha
        # Exactly ONE exact-head CI read for the combined head across both
        # passes: the successful evidence is durable, not re-queried.
        assert harness.ci.calls.count(combined_head) == 1
        assert event_count(harness, "review.ci_pending", record_a.review_id) == 0
        assert member_state(harness, record_b.review_id) == "integrated"
    finally:
        harness.close()


@pytest.mark.asyncio
async def test_a_crash_after_the_call_before_the_receipt_records_the_receipt(
    tmp_path: Path,
) -> None:
    """Sol correction 0d222b2c packet 1, required test 4 (second half).

    The GitHub merge lands and the process dies before its receipt.
    Replay detects the landed merge by EXACT head, records the receipt
    against the intent that authorized it, and issues NO duplicate merge.
    """

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        use_real_git(harness, repo)
        record_a, record_b, _coordinator, combined_head = await finalized_aggregate(
            harness, repo, git
        )
        prove_obligation(harness, combined_head)

        class _Crash(RuntimeError):
            pass

        real_receipt = harness.service._merge_gate.record_receipt

        def _die(*args: Any, **kwargs: Any) -> bool:
            raise _Crash("the process died before the receipt")

        harness.service._merge_gate.record_receipt = _die
        with pytest.raises(_Crash):
            await harness.service.merge_approved(record_a.review_id)
        assert len(harness.github.merge_calls) == 1
        landed = harness.database.execute(
            "SELECT * FROM aggregate_merge_intents WHERE project_key = 'demo'"
        ).fetchone()
        assert landed["state"] == "merging"
        assert landed["merge_sha"] is None
        assert review_row(harness, record_a.review_id)["state"] == "approved"

        # The pull request is now MERGED at the exact combined head, which
        # is what replay sees.
        land_on_main(repo, repo.squash_sha)
        set_live_pull(
            harness, combined_head, merged=True, state="closed",
            merge_commit_sha=repo.squash_sha,
        )
        harness.service._merge_gate.record_receipt = real_receipt
        expire_merge_lease(harness, record_a.review_id)
        outcome = await harness.service.merge_approved(record_a.review_id)
        assert outcome.state == "merged"
        assert outcome.merge_sha == repo.squash_sha
        # NO duplicate merge.
        assert len(harness.github.merge_calls) == 1
        rows = harness.database.execute(
            "SELECT intent_id, state, merge_sha FROM aggregate_merge_intents "
            "WHERE project_key = 'demo'"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["state"] == "landed"
        assert rows[0]["merge_sha"] == repo.squash_sha
        assert event_count(harness, "review.ci_pending", record_a.review_id) == 0
        assert member_state(harness, record_b.review_id) == "integrated"
    finally:
        harness.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("verified", [True, False])
async def test_an_already_landed_premature_merge_enters_postmerge_custody(
    tmp_path: Path, verified: bool
) -> None:
    """Sol correction 0d222b2c packet 1, required test 4 (third half).

    A founding merge that landed WITHOUT a successful gate -- the exact
    PR2 incident shape -- is never treated as cleanly settled. The EXACT
    landed commit is verified:

    - verified success records a landed intent and settles the aggregate
      exactly as a gated merge would;
    - anything else opens the EXISTING CI repair/escalation custody
      (``ci_merge_ledger`` 'failed' -> ``CiSettlementTick`` ->
      ``ci_repair_wakes``) with the CI failure visible, promotes no
      member, closes no aggregate, and issues NO duplicate merge.
    """

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        use_real_git(harness, repo)
        record_a, record_b, _coordinator, combined_head = await finalized_aggregate(
            harness, repo, git
        )
        # The premature landing: the aggregate PR is already merged at the
        # exact combined head with no gate, no evidence and no intent.
        land_on_main(repo, repo.squash_sha)
        set_live_pull(
            harness, combined_head, merged=True, state="closed",
            merge_commit_sha=repo.squash_sha,
        )
        assert harness.database.execute(
            "SELECT count(*) AS n FROM aggregate_merge_intents"
        ).fetchone()["n"] == 0
        # Postmerge verification reads the EXACT LANDED COMMIT, never the
        # combined head: seeding the combined head proves nothing here.
        prove_obligation(harness, combined_head)
        prove_obligation(
            harness,
            repo.squash_sha,
            outcome="success" if verified else "failure",
            reason="post-merge pipeline " + ("succeeded" if verified else "failed"),
        )

        outcome = await harness.service.merge_approved(record_a.review_id)
        assert outcome.state == "merged"
        assert outcome.merge_sha == repo.squash_sha
        # No duplicate merge was ever issued.
        assert harness.github.merge_calls == []

        verification_events = [
            json.loads(str(row["payload_json"]))
            for row in harness.database.execute(
                "SELECT payload_json FROM events WHERE event_type = "
                "'aggregate.postmerge_verified'"
            ).fetchall()
        ]
        assert len(verification_events) == 1
        assert verification_events[0]["merge_sha"] == repo.squash_sha
        assert verification_events[0]["verified"] is verified

        if verified:
            intent = harness.database.execute(
                "SELECT * FROM aggregate_merge_intents WHERE project_key = 'demo'"
            ).fetchone()
            assert intent["state"] == "landed"
            assert intent["merge_sha"] == repo.squash_sha
            assert event_count(harness, "review.ci_pending", record_a.review_id) == 0
            assert member_state(harness, record_b.review_id) == "integrated"
            assert harness.database.execute(
                "SELECT state FROM aggregate_pull_requests WHERE "
                "project_key = 'demo'"
            ).fetchone()["state"] == "closed"
            return

        # Not verified: the EXISTING repair custody takes it over.
        assert harness.database.execute(
            "SELECT count(*) AS n FROM aggregate_merge_intents"
        ).fetchone()["n"] == 0
        ledger = harness.database.execute(
            "SELECT state, reason, packet_json FROM ci_merge_ledger WHERE "
            "merge_sha = ?",
            (repo.squash_sha,),
        ).fetchone()
        assert ledger["state"] == "failed"
        assert "without a successful exact-head gate" in str(ledger["reason"])
        assert "failure" in str(ledger["packet_json"])
        # The unproven landing settles nothing: no receipt, no member
        # promotion, no closure -- and the CI/preview failure is visible.
        assert event_count(harness, "review.ci_pending", record_a.review_id) == 1
        assert member_state(harness, record_b.review_id) == "stacked"
        assert review_row(harness, record_b.review_id)["merge_sha"] is None
        assert harness.database.execute(
            "SELECT state FROM aggregate_pull_requests WHERE project_key = 'demo'"
        ).fetchone()["state"] == "settling"
        assert harness.service._merge_gate.unresolved_obligations(
            "demo", PR_NUMBER, merge_sha=repo.squash_sha
        ) == ("ci",)

        # And the EXISTING CI repair wake opens on it, with the failure.
        repairs = _RecordingRepairs()
        tick = CiSettlementTick(
            reviews=harness.service,
            window=harness.window,
            repairs=repairs,
            delivery=_NoDelivery(),
            projects={"demo": real_projects(repo)["demo"]},
            ci_policy=lambda _project_key: "circleci",
            now=lambda: NOW,
        )
        await tick.tick_project("demo")
        assert [wake["merge_sha"] for wake in repairs.registered] == [repo.squash_sha]
        packet = repairs.registered[0]["packet"]
        assert repo.squash_sha in packet.evidence
        assert "ci failure" in packet.evidence
        assert "post-merge pipeline failed" in packet.evidence
        # A replayed reconciliation still promotes nothing and merges
        # nothing while the obligation is unresolved.
        assert await harness.service.reconcile_stacked_candidates("demo") == ()
        assert member_state(harness, record_b.review_id) == "stacked"
        assert harness.github.merge_calls == []
    finally:
        harness.close()


class _RecordingRepairs(_NoRepairs):
    """The existing CI-repair port, recording what custody it is handed."""

    def __init__(self) -> None:
        self.registered: list[dict[str, Any]] = []

    def register_ci_repair(
        self, project_key: str, **kwargs: Any
    ) -> dict[str, Any]:
        row = {"project_key": project_key, **kwargs}
        self.registered.append(row)
        return row

    def ready_binding(self, project_key: str) -> tuple[str, int] | None:
        return None

    def ci_repair_wake(self, project_key: str, merge_sha: str) -> Any:
        return next(
            (
                row
                for row in self.registered
                if row["merge_sha"] == merge_sha
            ),
            None,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("verified", [True, False])
async def test_a_pre_gate_landing_is_verified_by_the_reconciliation_pass(
    tmp_path: Path, verified: bool
) -> None:
    """Sol correction 0d222b2c packet 1: the recovery for a landing that
    happened before this gate existed.

    An aggregate whose founding review is ALREADY ``merged`` never
    re-enters ``_drive_merge`` (it returns on the replay branch), so the
    ordinary ``reconcile_stacked_candidates`` cadence is where every
    pre-gate landing -- the exact PR2 residue -- converges. Here the
    founder merges with NO obligation configured (the pre-gate system) and
    its member tail never runs, leaving the incident shape: merged founder,
    no intent, a ``'stacked'`` member and a ``'settling'`` designation.

    The pass then verifies the EXACT landed commit exactly once: verified
    success settles and closes; otherwise the existing repair custody
    opens, nothing is promoted, and a second pass issues no further CI
    query at all.
    """

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        use_real_git(harness, repo)
        record_a, record_b, _coordinator, _head = await finalized_aggregate(
            harness, repo, git
        )
        # The pre-gate system: no obligation was configured at all, and
        # the member-integration tail never ran.
        harness.service.merge_obligations = lambda _project: ()
        original_settle = harness.service.settle_stacked_members

        async def _never_ran(*args: Any, **kwargs: Any) -> tuple[Any, ...]:
            return ()

        harness.service.settle_stacked_members = _never_ran  # type: ignore[method-assign]
        try:
            outcome = await harness.service.merge_approved(record_a.review_id)
        finally:
            harness.service.settle_stacked_members = original_settle
        assert outcome.state == "merged"
        assert harness.database.execute(
            "SELECT count(*) AS n FROM aggregate_merge_intents"
        ).fetchone()["n"] == 0
        assert member_state(harness, record_b.review_id) == "stacked"
        assert harness.database.execute(
            "SELECT state FROM aggregate_pull_requests WHERE project_key = 'demo'"
        ).fetchone()["state"] == "settling"

        # The gate is configured again, and the landed commit's own CI is
        # what the reconciliation pass verifies -- never the combined head.
        harness.service.merge_obligations = (
            harness.service._default_merge_obligations
        )
        land_on_main(repo, repo.squash_sha)
        prove_obligation(
            harness,
            repo.squash_sha,
            outcome="success" if verified else "failure",
            reason="post-merge pipeline " + ("succeeded" if verified else "failed"),
        )
        await harness.service.reconcile_stacked_candidates("demo")
        queries = harness.ci.calls.count(repo.squash_sha)
        assert queries == 1

        if verified:
            assert harness.service._merge_gate.unresolved_obligations(
                "demo", PR_NUMBER, merge_sha=repo.squash_sha
            ) == ()
            assert member_state(harness, record_b.review_id) == "integrated"
            assert harness.database.execute(
                "SELECT state FROM aggregate_pull_requests WHERE "
                "project_key = 'demo'"
            ).fetchone()["state"] == "closed"
            return

        assert harness.service._merge_gate.unresolved_obligations(
            "demo", PR_NUMBER, merge_sha=repo.squash_sha
        ) == ("ci",)
        assert harness.database.execute(
            "SELECT state FROM ci_merge_ledger WHERE merge_sha = ?",
            (repo.squash_sha,),
        ).fetchone()["state"] == "failed"
        assert member_state(harness, record_b.review_id) == "stacked"
        assert harness.database.execute(
            "SELECT state FROM aggregate_pull_requests WHERE project_key = 'demo'"
        ).fetchone()["state"] == "settling"
        # Bounded: a second pass verifies nothing again and promotes
        # nothing -- the custody it already opened owns the repair.
        await harness.service.reconcile_stacked_candidates("demo")
        assert harness.ci.calls.count(repo.squash_sha) == queries
        assert member_state(harness, record_b.review_id) == "stacked"
        assert harness.github.merge_calls == [harness.github.merge_calls[0]]
        assert len(harness.github.merge_calls) == 1
    finally:
        harness.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("with_preview", [False, True])
async def test_pre_gate_ci_correction_lineage_settles_only_the_ci_obligation(
    tmp_path: Path, with_preview: bool
) -> None:
    """The live PR #3605 shape: CI failed, then a successor proved green.

    The aggregate landed before gate intents existed. Its exact merge is
    already durably bound through ``successful_successor`` to a resolved
    integration merge, so the old CI custody is complete. That proof may
    satisfy the new gate's ``ci`` obligation, but it must never satisfy a
    separately configured preview/deployment obligation.
    """

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        use_real_git(harness, repo)
        record_a, record_b, _coordinator, _head = await finalized_aggregate(
            harness, repo, git
        )
        harness.service.merge_obligations = lambda _project: ()
        original_settle = harness.service.settle_stacked_members

        async def _never_ran(*args: Any, **kwargs: Any) -> tuple[Any, ...]:
            return ()

        harness.service.settle_stacked_members = _never_ran  # type: ignore[method-assign]
        try:
            outcome = await harness.service.merge_approved(record_a.review_id)
        finally:
            harness.service.settle_stacked_members = original_settle
        assert outcome.merge_sha == repo.squash_sha
        land_on_main(repo, repo.squash_sha)

        # The landed merge fails, then a newer integration merge succeeds.
        prove_obligation(harness, repo.squash_sha, outcome="failure")
        assert (
            harness.window.reconcile_at_intake("demo").kind
            == "blocked_prior_failure"
        )
        successor = "9" * 40
        harness.window.record_merge(
            ProvenMerge(
                project_key="demo",
                repository=REPOSITORY,
                pr_number=PR_NUMBER + 1,
                candidate_sha="8" * 40,
                candidate_branch="feature/ci-successor",
                merge_sha=successor,
                integration_branch="main",
                relation="exact",
            )
        )
        prove_obligation(harness, successor)
        assert harness.window.reconcile_at_intake("demo").kind == "clear"
        lineage = harness.window.resolve_lineage("demo", repo.squash_sha)
        assert lineage.terminal == successor
        assert lineage.terminal_state == "resolved"

        harness.service.merge_obligations = (
            (lambda _project: ("ci", "preview"))
            if with_preview
            else harness.service._default_merge_obligations
        )
        before = member_state(harness, record_b.review_id)
        outcomes = await harness.service.reconcile_stacked_candidates("demo")

        if with_preview:
            assert outcomes == ()
            assert member_state(harness, record_b.review_id) == before == "stacked"
            assert harness.database.execute(
                "SELECT state FROM aggregate_pull_requests WHERE project_key = 'demo'"
            ).fetchone()["state"] == "settling"
            assert harness.service._aggregate_unresolved_obligations(
                "demo", PR_NUMBER, merge_sha=repo.squash_sha
            ) == ("preview",)
        else:
            assert [item.review_id for item in outcomes] == [record_b.review_id]
            assert member_state(harness, record_b.review_id) == "integrated"
            assert harness.database.execute(
                "SELECT state FROM aggregate_pull_requests WHERE project_key = 'demo'"
            ).fetchone()["state"] == "closed"
            assert harness.service._aggregate_unresolved_obligations(
                "demo", PR_NUMBER, merge_sha=repo.squash_sha
            ) == ()
    finally:
        harness.close()


# --- INFRA-361 Sol correction e2327a29 packet 1: the REAL preview provider


class FakeGitHubHttp:
    """GitHub's HTTP boundary, scripted -- and nothing above it.

    Sol correction e2327a29 packet 1 rejected the predecessor tests
    because they replaced ``ReviewService.merge_evidence`` wholesale, so
    the production composition was never exercised at all. Here the ONLY
    fake is the transport: the real ``GitHubClient``, the real
    ``MergeEffectJournal``, the real ``GitHubHeadEvidenceClient``, the
    real ``PreviewDeploymentEvidence``, the real ``RoutedMergeEvidence``,
    the real ``ReviewService`` and the real ``AggregateMergeGate`` are all
    exactly the objects ``merge_flow.build_merge_flow`` composed from
    resolved ``Settings``.
    """

    #: A syntactically valid placeholder head/base identity, replaced by
    #: the fixture's real shas before any test drives the transport.
    PLACEHOLDER_SHA = "4" * 40

    def __init__(self, *, repository: str, pr_number: int) -> None:
        self.repository = repository
        self.pr_number = pr_number
        self.head_sha = self.PLACEHOLDER_SHA
        self.head_ref = FOUNDING_BRANCH
        self.base_ref = "main"
        self.state = "open"
        self.merged = False
        self.mergeable: bool | None = True
        self.merge_commit_sha: str | None = None
        self.merge_sha = ""
        #: The deployments GitHub holds, newest first, as the Deployments
        #: API serves them.
        self.deployments: list[dict[str, Any]] = []
        self.deployment_statuses: dict[int, list[dict[str, Any]]] = {}
        self.combined_statuses: dict[str, Any] = {}
        #: Paths that answer 5xx -- the ``unavailable`` outcome.
        self.offline: set[str] = set()
        #: A GitHub that ignores the ``sha`` filter and answers with the
        #: branch's newest deployment -- the ``wrong_head`` outcome.
        self.ignore_sha_filter = False
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.merge_calls: list[dict[str, Any]] = []
        #: Runs immediately after every evidence read, so a competing
        #: writer can commit inside the observation window.
        self.on_evidence: Any = None
        # --- INFRA-381: additional pull requests + create scripting ----
        #: Raw pull-request payloads BESIDES the primary
        #: ``pr_number``/``head_ref``/``base_ref`` one above, for tests
        #: that need more than one pull request live at once (e.g. an
        #: independent candidate branch alongside the aggregate PR).
        #: Added via :meth:`add_pull`.
        self.other_pulls: list[dict[str, Any]] = []
        #: Recorded ``POST /repos/{repo}/pulls`` request bodies.
        self.create_calls: list[dict[str, Any]] = []
        #: The next auto-assigned pull-request number a create receives.
        self.next_pull_number = 9001
        #: The head SHA a create's response reports for the requested
        #: branch (GitHub's create-PR request never carries a SHA; it is
        #: whatever the branch currently points to on GitHub's side).
        self.create_head_sha = self.PLACEHOLDER_SHA
        #: (status, payload) to answer the NEXT create with instead of
        #: succeeding -- e.g. ``(422, {...})`` for "already exists".
        self.create_reject: tuple[int, dict[str, Any]] | None = None
        #: Raised (consumed once) on the NEXT create call, AFTER the
        #: pull request is still recorded in ``other_pulls`` -- simulates
        #: GitHub processing the create while the caller loses the
        #: response.
        self.create_raise_once: Exception | None = None
        #: A raw 201 payload to answer the NEXT create with instead of
        #: the default derived one -- lets a test simulate GitHub
        #: accepting a POST but returning a mismatched identity.
        self.create_response_override: dict[str, Any] | None = None

    # -- scripting ------------------------------------------------------

    def set_pull(self, **overrides: Any) -> None:
        for name, value in overrides.items():
            setattr(self, name, value)

    def add_pull(
        self,
        *,
        number: int,
        head_ref: str,
        head_sha: str,
        base_ref: str = "main",
        state: str = "open",
        merged: bool = False,
        repository: str | None = None,
    ) -> None:
        """Register one ADDITIONAL open/closed pull request (INFRA-381),
        independent of the primary ``pr_number`` one above."""

        repo = repository or self.repository
        self.other_pulls.append(
            {
                "number": number,
                "state": state,
                "draft": False,
                "merged": merged,
                "mergeable": None,
                "merge_commit_sha": None,
                "head": {
                    "ref": head_ref,
                    "sha": head_sha,
                    "repo": {"full_name": repo},
                },
                "base": {
                    "ref": base_ref,
                    "sha": self.PLACEHOLDER_SHA,
                    "repo": {"full_name": repo},
                },
            }
        )

    def publish_deployment(
        self,
        head_sha: str,
        *,
        state: str = "success",
        environment: str = "preview",
        deployment_id: int = 8801,
        status_id: int = 9901,
    ) -> None:
        """Publish ONE deployment plus its newest status for ``head_sha``."""

        self.deployments = [
            {"id": deployment_id, "sha": head_sha, "environment": environment}
        ]
        self.deployment_statuses = {
            deployment_id: (
                []
                if state == "unpublished"
                else [{"id": status_id, "state": state, "environment": environment}]
            )
        }

    def publish_commit_status(
        self,
        head_sha: str,
        *,
        context: str = "preview/vercel",
        state: str = "success",
        status_id: int = 7701,
        updated_at: str = "2026-08-28T12:00:00Z",
    ) -> None:
        self.combined_statuses[head_sha] = {
            "sha": head_sha,
            "statuses": [
                {
                    "id": status_id,
                    "context": context,
                    "state": state,
                    "updated_at": updated_at,
                }
            ],
        }

    # -- the transport --------------------------------------------------

    def _pull_payload(self) -> dict[str, Any]:
        return {
            "number": self.pr_number,
            "state": self.state,
            "draft": False,
            "merged": self.merged,
            "mergeable": self.mergeable,
            "merge_commit_sha": self.merge_commit_sha,
            "head": {
                "ref": self.head_ref,
                "sha": self.head_sha,
                "repo": {"full_name": self.repository},
            },
            "base": {
                "ref": self.base_ref,
                "sha": self.PLACEHOLDER_SHA,
                "repo": {"full_name": self.repository},
            },
        }

    def _matching_pulls(self, parameters: dict[str, str]) -> list[dict[str, Any]]:
        """INFRA-381: real ``state``/``base``/``head`` filtering across
        the primary pull request AND ``other_pulls`` -- a strict
        superset of the pre-INFRA-381 behavior (which returned the
        primary pull unconditionally, filtered only by ``state``): every
        existing caller queries with exactly its own configured pull
        request's own base/head, so the added filters never change what
        they see, while a query for a DIFFERENT branch (as
        ``discover_pull_request``'s own client-side revalidation
        requires) now correctly sees nothing instead of a spurious
        mismatched match.
        """

        candidates = [self._pull_payload(), *self.other_pulls]
        state = parameters.get("state")
        base = parameters.get("base")
        head = parameters.get("head")
        head_branch = head.split(":", 1)[-1] if head is not None else None
        matched = []
        for candidate in candidates:
            if state == "open" and candidate["state"] != "open":
                continue
            if base is not None and candidate["base"]["ref"] != base:
                continue
            if head_branch is not None and candidate["head"]["ref"] != head_branch:
                continue
            matched.append(candidate)
        return matched

    def _create(self, body: Any) -> Any:
        from hermes_orchestrator.github import GitHubResponse

        request_body = dict(body or {})
        self.create_calls.append(request_body)
        if self.create_reject is not None:
            status, payload = self.create_reject
            self.create_reject = None
            return GitHubResponse(status, payload)
        number = self.next_pull_number
        self.next_pull_number += 1
        created = self.create_response_override or {
            "number": number,
            "state": "open",
            "draft": False,
            "merged": False,
            "mergeable": None,
            "merge_commit_sha": None,
            "head": {
                "ref": request_body.get("head", ""),
                "sha": self.create_head_sha,
                "repo": {"full_name": self.repository},
            },
            "base": {
                "ref": request_body.get("base", ""),
                "sha": self.PLACEHOLDER_SHA,
                "repo": {"full_name": self.repository},
            },
        }
        self.create_response_override = None
        self.other_pulls.append(created)
        if self.create_raise_once is not None:
            error, self.create_raise_once = self.create_raise_once, None
            raise error
        return GitHubResponse(201, created)

    def request(
        self,
        method: str,
        path: str,
        *,
        query: Any = None,
        body: Any = None,
    ) -> Any:
        from hermes_orchestrator.github import GitHubResponse

        parameters = dict(query or {})
        self.requests.append((method, path, parameters))
        if path in self.offline:
            return GitHubResponse(503, {"message": "unavailable"})
        repo = self.repository
        if method == "GET" and path == f"/repos/{repo}/pulls":
            return GitHubResponse(200, self._matching_pulls(parameters))
        if method == "POST" and path == f"/repos/{repo}/pulls":
            return self._create(body)
        single_pull = re.match(rf"^/repos/{re.escape(repo)}/pulls/(\d+)$", path)
        if method == "GET" and single_pull is not None:
            number = int(single_pull.group(1))
            if number == self.pr_number:
                return GitHubResponse(200, self._pull_payload())
            for entry in self.other_pulls:
                if entry["number"] == number:
                    return GitHubResponse(200, entry)
            return GitHubResponse(404, {"message": "not found"})
        if method == "PUT" and path == f"/repos/{repo}/pulls/{self.pr_number}/merge":
            self.merge_calls.append(dict(body or {}))
            if dict(body or {}).get("sha") != self.head_sha:
                return GitHubResponse(409, {"message": "head changed"})
            self.merged = True
            self.state = "closed"
            self.merge_commit_sha = self.merge_sha
            return GitHubResponse(200, {"merged": True, "sha": self.merge_sha})
        if method == "GET" and path == f"/repos/{repo}/deployments":
            matched = [
                entry
                for entry in self.deployments
                if (
                    self.ignore_sha_filter
                    or entry["sha"] == parameters.get("sha")
                )
                and entry["environment"] == parameters.get("environment")
            ]
            if self.on_evidence is not None:
                self.on_evidence()
            return GitHubResponse(200, matched[:1])
        deployment_statuses = re.match(
            rf"^/repos/{re.escape(repo)}/deployments/(\d+)/statuses$", path
        )
        if method == "GET" and deployment_statuses is not None:
            entries = self.deployment_statuses.get(
                int(deployment_statuses.group(1)), []
            )
            return GitHubResponse(200, entries[:1])
        combined = re.match(
            rf"^/repos/{re.escape(repo)}/commits/([0-9a-f]{{40}})/status$", path
        )
        if method == "GET" and combined is not None:
            if self.on_evidence is not None:
                self.on_evidence()
            payload = self.combined_statuses.get(
                combined.group(1),
                {"sha": combined.group(1), "statuses": []},
            )
            return GitHubResponse(200, payload)
        return GitHubResponse(404, {"message": "not found"})


class _FakeKeychain:
    """A keychain returning a fixed token; no Keychain item is ever read."""

    def read(self, service: str, account: str) -> str:
        return "fake-token"


def production_flow(
    tmp_path: Path,
    repo: RealRepo,
    harness: Acceptance,
    transport: FakeGitHubHttp,
    monkeypatch: pytest.MonkeyPatch,
    *,
    preview: str,
    ci: str = "circleci",
) -> Any:
    """Build the REAL merge flow from resolved ``Settings``.

    Sol correction e2327a29 packet 1 requires the founding merge to be
    driven through the production composition, not through a service a
    test mutated afterwards. So this writes a real project configuration
    naming a real preview provider, loads it with the real
    ``load_settings``, and calls the real ``build_merge_flow`` over the
    SAME database/events/queue the fixtures seeded -- swapping only the
    two credentialed HTTP transports for fakes:

    - GitHub's transport is :class:`FakeGitHubHttp`, which is the boundary
      the preview provider under test actually crosses;
    - CircleCI's status adapter is the harness's own ``FakeStatusPort``,
      the same one every existing gate test drives the CI half through.
    """

    from hermes_orchestrator import merge_flow
    from hermes_orchestrator.config import load_settings

    root = tmp_path / "prod-config"
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "config" / "projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: infrastructure\n"
        f"    repo_path: {repo.checkout}\n"
        "    integration_branch: main\n"
        f"    github_repo: {REPOSITORY}\n"
        f"    ci: {ci}\n"
        f"{preview}",
        encoding="utf-8",
    )
    (root / "config" / "policies.yaml").write_text("mode: observe\n", encoding="utf-8")
    settings = load_settings(root, tmp_path / "prod-state")
    settings.state_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(
        merge_flow, "HttpxGitHubTransport", lambda token, **kwargs: transport
    )
    monkeypatch.setattr(merge_flow, "HttpxCircleCiTransport", lambda token: object())
    monkeypatch.setattr(merge_flow, "CircleCiClient", lambda transport: object())
    monkeypatch.setattr(merge_flow, "CircleCiStatusAdapter", lambda client: harness.ci)

    return merge_flow.build_merge_flow(
        settings,
        database=harness.database,
        events=harness.events,
        queue=harness.queue,
        linear=harness.linear,
        keychain=_FakeKeychain(),
        base_env={},
    )


PREVIEW_DEPLOYMENT = (
    "    preview:\n"
    "      provider: github_deployment\n"
    "      environment: preview\n"
)
PREVIEW_STATUS = (
    "    preview:\n"
    "      provider: github_status\n"
    "      context: preview/vercel\n"
)




#: The settlement row's exclusive-claim bookkeeping: the owner token, its
#: lease, and the row's own ``updated_at``. Claiming and releasing the
#: settlement is exactly the lifecycle the CI gate's own refusal tests
#: already permit (``settlement.claimed`` / ``settlement.released``); the
#: Acceptance harness's frozen clock hides the column writes, while the
#: production flow's real clock does not. Every DECISION column of the
#: row -- its state, merge sha and reason -- is compared byte-for-byte.
SETTLEMENT_CLAIM_COLUMNS = ("owner_token", "lease_expires_at", "updated_at")


def decision_snapshot(harness: Acceptance) -> dict[str, list[tuple[Any, ...]]]:
    """:func:`state_snapshot` with the settlement claim lease excluded."""

    snapshot = state_snapshot(harness)
    columns = [
        str(row["name"])
        for row in harness.database.execute(
            "PRAGMA table_info(merge_settlements)"
        ).fetchall()
    ]
    keep = [
        index
        for index, name in enumerate(columns)
        if name not in SETTLEMENT_CLAIM_COLUMNS
    ]
    snapshot["merge_settlements"] = [
        tuple(row[index] for index in keep)
        for row in snapshot["merge_settlements"]
    ]
    return snapshot


#: The exact-head outcome each production preview script drives, and the
#: typed gate refusal it must produce (``None`` merges).
PREVIEW_OUTCOMES = {
    "success": None,
    "pending": "pending",
    "failure": "failing",
    "unavailable": "unavailable",
    "wrong_head": "wrong_head",
    "stale_revision": "stale_revision",
}


def script_preview(
    transport: FakeGitHubHttp,
    provider: str,
    case: str,
    *,
    head: str,
    other_head: str,
) -> None:
    """Script GitHub's HTTP boundary for ONE production preview outcome.

    Nothing above the wire is scripted: the provider, its head identity,
    its evidence revision and its classification are all derived by the
    real ``GitHubHeadEvidenceClient`` from these bytes.
    """

    if provider == "github_deployment":
        if case == "unavailable":
            transport.offline.add(f"/repos/{REPOSITORY}/deployments")
            return
        if case == "wrong_head":
            # A GitHub that answers with the branch's newest preview
            # deployment rather than the exact head that was asked for.
            transport.ignore_sha_filter = True
            transport.publish_deployment(other_head)
            return
        transport.publish_deployment(
            head,
            state={
                "success": "success",
                "stale_revision": "success",
                "pending": "in_progress",
                "failure": "error",
            }[case],
        )
        return
    if case == "unavailable":
        transport.offline.add(f"/repos/{REPOSITORY}/commits/{head}/status")
        return
    if case == "wrong_head":
        transport.combined_statuses[head] = {"sha": other_head, "statuses": []}
        return
    transport.publish_commit_status(
        head,
        state={
            "success": "success",
            "stale_revision": "success",
            "pending": "pending",
            "failure": "failure",
        }[case],
    )


async def gated_production_flow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    harness: Acceptance,
    *,
    preview: str,
    prove_ci: bool = True,
) -> tuple[Any, Any, RealRepo, FakeGitHubHttp, str, Any, Any]:
    """A finalized aggregate whose founding merge is driven by the REAL flow.

    The setup (designation, admission, approval, publication,
    finalization) uses the existing fixtures; the founding merge itself is
    driven through ``flow.reviews`` -- the ``ReviewService``
    ``build_merge_flow`` composed from resolved ``Settings``, whose
    ``merge_evidence`` is the production ``RoutedMergeEvidence`` over the
    project's CI status port and the real GitHub preview provider.
    """

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    use_real_git(harness, repo)
    record_a, record_b, coordinator, combined_head = await finalized_aggregate(
        harness, repo, git
    )
    transport = FakeGitHubHttp(repository=REPOSITORY, pr_number=PR_NUMBER)
    transport.head_sha = combined_head
    transport.merge_sha = repo.squash_sha
    flow = production_flow(
        tmp_path, repo, harness, transport, monkeypatch, preview=preview
    )
    if prove_ci:
        prove_obligation(harness, combined_head)
    return flow, coordinator, repo, transport, combined_head, record_a, record_b


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["github_deployment", "github_status"])
@pytest.mark.parametrize("case", sorted(PREVIEW_OUTCOMES))
async def test_the_production_preview_provider_decides_the_founding_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: str, case: str
) -> None:
    """Sol correction e2327a29 packet 1, required tests 1 and 2.

    The merge flow is built by the REAL ``build_merge_flow`` from resolved
    ``Settings`` for a project that configures BOTH obligations -- CI, and
    a real preview provider naming where its exact-head evidence is read
    from. CI is held successful throughout, so the decision here is the
    production preview provider alone, and the ONLY fake below the
    ``ReviewService`` is GitHub's HTTP transport.

    Exact-head success permits the merge and binds BOTH obligations'
    evidence revisions into the durable intent. Every other outcome --
    pending, failure, unavailable, wrong head, and a provider revision
    that moved between the gate's observation and the merge boundary --
    is a typed refusal that calls the GitHub merge endpoint zero times and
    leaves review, member, aggregate, settlement, CI-ledger and gate state
    byte-for-byte as found.
    """

    harness = Acceptance(tmp_path / "harness")
    rival = Database.open(harness.root / "state.db")
    try:
        preview = (
            PREVIEW_DEPLOYMENT
            if provider == "github_deployment"
            else PREVIEW_STATUS
        )
        (
            flow, _coordinator, repo, transport, combined_head, record_a, record_b
        ) = await gated_production_flow(
            tmp_path, monkeypatch, harness, preview=preview
        )
        # The obligations come from the REAL parsed configuration, not
        # from a test lambda, and the preview port is the REAL provider.
        assert flow.reviews._merge_gate.configured("demo") == ("ci", "preview")
        assert isinstance(flow.reviews.merge_evidence, RoutedMergeEvidence)
        assert isinstance(
            flow.reviews.merge_evidence._ports["preview"], PreviewDeploymentEvidence
        )
        script_preview(
            transport,
            provider,
            case,
            head=combined_head,
            other_head=repo.candidate_a,
        )

        if case == "stale_revision":
            real_consume = flow.reviews._merge_gate.consume

            def _redeploy(intent: Any) -> Any:
                """The preview was re-deployed for the SAME immutable head
                between the gate's observation and the merge boundary, and
                a competing worker recorded the new answer. It is still
                successful -- but the provider's own evidence revision is
                no longer the one this intent was authorized against, so
                the consume compare-and-set must lose."""

                if provider == "github_deployment":
                    transport.publish_deployment(combined_head, status_id=9902)
                else:
                    transport.publish_commit_status(
                        combined_head,
                        status_id=7702,
                        updated_at="2026-08-28T13:00:00Z",
                    )
                observed = flow.reviews.merge_evidence.observe(
                    "demo",
                    obligation="preview",
                    repository=REPOSITORY,
                    pr_number=PR_NUMBER,
                    branch=FOUNDING_BRANCH,
                    head_sha=combined_head,
                )
                assert observed is not None
                assert observed.state == "success"
                with rival.transaction() as connection:
                    connection.execute(
                        "UPDATE aggregate_merge_evidence SET detail = ?, "
                        "evidence_revision = evidence_revision + 1 WHERE "
                        "project_key = 'demo' AND obligation = 'preview'",
                        (observed.ledger_detail,),
                    )
                return real_consume(intent)

            flow.reviews._merge_gate.consume = _redeploy

        before = decision_snapshot(harness)
        before_events = event_types(harness)
        outcome = await flow.reviews.merge_approved(record_a.review_id)
        expected_code = PREVIEW_OUTCOMES[case]

        if expected_code is None:
            assert outcome.state == "merged"
            assert outcome.merge_sha == repo.squash_sha
            assert len(transport.merge_calls) == 1
            assert transport.merge_calls[0]["sha"] == combined_head
            rows = harness.database.execute(
                "SELECT obligation, head_sha, state, detail FROM "
                "aggregate_merge_evidence WHERE project_key = 'demo' "
                "ORDER BY obligation"
            ).fetchall()
            assert [
                (row["obligation"], row["head_sha"], row["state"]) for row in rows
            ] == [
                ("ci", combined_head, "success"),
                ("preview", combined_head, "success"),
            ]
            # The provider's OWN evidence revision is durable, and it is
            # the real identity GitHub published -- a deployment status id
            # or a commit status id and timestamp.
            preview_detail = str(rows[1]["detail"])
            assert (
                "[revision=deployment:8801:status:9901]" in preview_detail
                if provider == "github_deployment"
                else "[revision=status:7701:2026-08-28T12:00:00Z]" in preview_detail
            )
            binding = json.loads(
                str(
                    harness.database.execute(
                        "SELECT binding_json FROM aggregate_merge_intents "
                        "WHERE project_key = 'demo' AND state = 'landed'"
                    ).fetchone()["binding_json"]
                )
            )
            assert [item["obligation"] for item in binding] == ["ci", "preview"]
            assert all(item["head_sha"] == combined_head for item in binding)
            assert all(item["evidence_revision"] >= 1 for item in binding)
            assert event_count(harness, "review.ci_pending", record_a.review_id) == 0
            assert member_state(harness, record_b.review_id) == "integrated"
            assert harness.database.execute(
                "SELECT state FROM aggregate_pull_requests WHERE "
                "project_key = 'demo'"
            ).fetchone()["state"] == "closed"
            return

        assert outcome.state == "deferred"
        assert expected_code in outcome.reason
        # The four observation refusals name the preview obligation; the
        # stale-revision refusal is raised by the consume CAS over the
        # bound evidence digest, which names ``evidence``.
        assert (
            "gate: evidence evidence" in outcome.reason
            if case == "stale_revision"
            else "gate: preview evidence" in outcome.reason
        )
        # GitHub's MERGE endpoint was never reached -- only the bounded
        # evidence read was.
        assert transport.merge_calls == []
        after = decision_snapshot(harness)
        if case == "stale_revision":
            # The ONE deliberate competing write is the newer preview
            # revision the racing worker recorded; nothing else moved.
            assert after["aggregate_merge_evidence"] != (
                before["aggregate_merge_evidence"]
            )
            for table in GATED_STATE_TABLES:
                if table not in ("aggregate_merge_evidence", "aggregate_merge_intents"):
                    assert after[table] == before[table], table
            intent = harness.database.execute(
                "SELECT state FROM aggregate_merge_intents WHERE "
                "project_key = 'demo'"
            ).fetchone()
            assert intent["state"] == "observed"
        else:
            assert after == before
        new_events = event_types(harness)[len(before_events):]
        assert set(new_events) <= {"settlement.claimed", "settlement.released"}
        assert review_row(harness, record_a.review_id)["state"] == "approved"
        assert review_row(harness, record_b.review_id)["merge_sha"] is None
        assert member_state(harness, record_b.review_id) == "stacked"
    finally:
        rival.close()
        harness.close()


@pytest.mark.asyncio
async def test_a_crash_before_the_preview_gated_call_replays_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sol correction e2327a29 packet 1, required test 3 (first third).

    With the PRODUCTION preview adapter configured, the process dies
    after the durable merge intent is bound and before the GitHub merge
    call. Replay through the real entry point re-proves the gate, reuses
    the SAME intent and merges exactly once -- and re-reads neither the
    CI nor the preview provider, because an already-successful row for
    the exact head and revision is never re-observed.
    """

    harness = Acceptance(tmp_path / "harness")
    try:
        (
            flow, _coordinator, repo, transport, combined_head, record_a, record_b
        ) = await gated_production_flow(
            tmp_path, monkeypatch, harness, preview=PREVIEW_DEPLOYMENT
        )
        transport.publish_deployment(combined_head)

        class _Crash(RuntimeError):
            pass

        original = flow.reviews._merge.merge_approved

        def _die(*args: Any, **kwargs: Any) -> Any:
            raise _Crash("the process died before the GitHub call")

        flow.reviews._merge.merge_approved = _die
        with pytest.raises(_Crash):
            await flow.reviews.merge_approved(record_a.review_id)
        crashed = harness.database.execute(
            "SELECT * FROM aggregate_merge_intents WHERE project_key = 'demo'"
        ).fetchall()
        assert len(crashed) == 1
        assert crashed[0]["state"] == "merging"
        assert crashed[0]["merge_sha"] is None
        assert transport.merge_calls == []
        intent_id = str(crashed[0]["intent_id"])
        deployment_reads = [
            entry for entry in transport.requests if entry[1].endswith("/deployments")
        ]
        assert len(deployment_reads) == 1

        flow.reviews._merge.merge_approved = original
        expire_merge_lease(harness, record_a.review_id)
        outcome = await flow.reviews.merge_approved(record_a.review_id)
        assert outcome.state == "merged"
        assert len(transport.merge_calls) == 1
        rows = harness.database.execute(
            "SELECT intent_id, state, merge_sha FROM aggregate_merge_intents "
            "WHERE project_key = 'demo'"
        ).fetchall()
        assert len(rows) == 1
        assert str(rows[0]["intent_id"]) == intent_id
        assert rows[0]["state"] == "landed"
        assert rows[0]["merge_sha"] == repo.squash_sha
        # Exactly ONE bounded read per obligation across BOTH passes.
        assert harness.ci.calls.count(combined_head) == 1
        assert len(
            [entry for entry in transport.requests if entry[1].endswith("/deployments")]
        ) == 1
        assert event_count(harness, "review.ci_pending", record_a.review_id) == 0
        assert member_state(harness, record_b.review_id) == "integrated"
    finally:
        harness.close()


@pytest.mark.asyncio
async def test_a_crash_after_the_preview_gated_call_records_the_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sol correction e2327a29 packet 1, required test 3 (second third).

    With the PRODUCTION preview adapter configured, the GitHub merge
    lands and the process dies before its receipt. Replay detects the
    landed merge by EXACT head, records the receipt against the intent
    that authorized it, and issues NO duplicate merge.
    """

    harness = Acceptance(tmp_path / "harness")
    try:
        (
            flow, _coordinator, repo, transport, combined_head, record_a, record_b
        ) = await gated_production_flow(
            tmp_path, monkeypatch, harness, preview=PREVIEW_DEPLOYMENT
        )
        transport.publish_deployment(combined_head)

        class _Crash(RuntimeError):
            pass

        real_receipt = flow.reviews._merge_gate.record_receipt

        def _die(*args: Any, **kwargs: Any) -> bool:
            raise _Crash("the process died before the receipt")

        flow.reviews._merge_gate.record_receipt = _die
        with pytest.raises(_Crash):
            await flow.reviews.merge_approved(record_a.review_id)
        assert len(transport.merge_calls) == 1
        landed = harness.database.execute(
            "SELECT * FROM aggregate_merge_intents WHERE project_key = 'demo'"
        ).fetchone()
        assert landed["state"] == "merging"
        assert landed["merge_sha"] is None
        assert review_row(harness, record_a.review_id)["state"] == "approved"

        # The pull request is now merged at the exact combined head --
        # which is what the fake transport already reports, exactly as
        # GitHub would after the mutation it just served.
        land_on_main(repo, repo.squash_sha)
        flow.reviews._merge_gate.record_receipt = real_receipt
        expire_merge_lease(harness, record_a.review_id)
        outcome = await flow.reviews.merge_approved(record_a.review_id)
        assert outcome.state == "merged"
        assert outcome.merge_sha == repo.squash_sha
        assert len(transport.merge_calls) == 1
        rows = harness.database.execute(
            "SELECT intent_id, state, merge_sha FROM aggregate_merge_intents "
            "WHERE project_key = 'demo'"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["state"] == "landed"
        assert rows[0]["merge_sha"] == repo.squash_sha
        assert event_count(harness, "review.ci_pending", record_a.review_id) == 0
        assert member_state(harness, record_b.review_id) == "integrated"
    finally:
        harness.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("preview_verified", [True, False])
async def test_a_premature_landing_is_verified_against_the_preview_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, preview_verified: bool
) -> None:
    """Sol correction e2327a29 packet 1, required test 3 (final third).

    A founding merge that landed WITHOUT a successful gate is verified at
    the EXACT landed commit through the PRODUCTION preview adapter, never
    at the combined head. While the preview obligation is unresolved
    there, no duplicate merge is issued, no member is promoted and the
    aggregate does not close -- even though CI at the landed commit is
    successful.
    """

    harness = Acceptance(tmp_path / "harness")
    try:
        (
            flow, _coordinator, repo, transport, combined_head, record_a, record_b
        ) = await gated_production_flow(
            tmp_path, monkeypatch, harness, preview=PREVIEW_DEPLOYMENT,
            prove_ci=False,
        )
        # The premature landing: merged at the exact combined head with no
        # gate, no evidence and no intent.
        land_on_main(repo, repo.squash_sha)
        transport.set_pull(
            merged=True, state="closed", merge_commit_sha=repo.squash_sha
        )
        assert harness.database.execute(
            "SELECT count(*) AS n FROM aggregate_merge_intents"
        ).fetchone()["n"] == 0
        # Seeding the COMBINED head proves nothing: verification reads the
        # landed commit.
        prove_obligation(harness, combined_head)
        transport.publish_deployment(combined_head)
        prove_obligation(harness, repo.squash_sha)
        if preview_verified:
            transport.publish_deployment(
                repo.squash_sha, deployment_id=8802, status_id=9902
            )

        outcome = await flow.reviews.merge_approved(record_a.review_id)
        assert outcome.state == "merged"
        assert outcome.merge_sha == repo.squash_sha
        # No duplicate merge was ever issued.
        assert transport.merge_calls == []
        verification = json.loads(
            str(
                harness.database.execute(
                    "SELECT payload_json FROM events WHERE event_type = "
                    "'aggregate.postmerge_verified'"
                ).fetchone()["payload_json"]
            )
        )
        assert verification["merge_sha"] == repo.squash_sha
        assert verification["verified"] is preview_verified
        observed = {
            item["obligation"]: item["state"] for item in verification["obligations"]
        }
        assert observed["ci"] == "success"

        if preview_verified:
            intent = harness.database.execute(
                "SELECT state, merge_sha FROM aggregate_merge_intents WHERE "
                "project_key = 'demo'"
            ).fetchone()
            assert intent["state"] == "landed"
            assert intent["merge_sha"] == repo.squash_sha
            assert flow.reviews._merge_gate.unresolved_obligations(
                "demo", PR_NUMBER, merge_sha=repo.squash_sha
            ) == ()
            assert member_state(harness, record_b.review_id) == "integrated"
            return

        # The preview obligation is unresolved at the landed commit: the
        # aggregate settles nothing around it.
        assert observed["preview"] == "pending"
        # Verification failed, so NO landed intent was bound at all and
        # nothing is resolved -- not even the CI half that did succeed.
        assert flow.reviews._merge_gate.unresolved_obligations(
            "demo", PR_NUMBER, merge_sha=repo.squash_sha
        ) == ("ci", "preview")
        assert harness.database.execute(
            "SELECT count(*) AS n FROM aggregate_merge_intents"
        ).fetchone()["n"] == 0
        ledger = harness.database.execute(
            "SELECT state, reason FROM ci_merge_ledger WHERE merge_sha = ?",
            (repo.squash_sha,),
        ).fetchone()
        assert ledger["state"] == "failed"
        assert member_state(harness, record_b.review_id) == "stacked"
        assert review_row(harness, record_b.review_id)["merge_sha"] is None
        assert harness.database.execute(
            "SELECT state FROM aggregate_pull_requests WHERE project_key = 'demo'"
        ).fetchone()["state"] == "settling"
        # A replayed reconciliation still promotes nothing and merges
        # nothing while the preview obligation is unresolved.
        assert await flow.reviews.reconcile_stacked_candidates("demo") == ()
        assert member_state(harness, record_b.review_id) == "stacked"
        assert transport.merge_calls == []

    finally:
        harness.close()


@pytest.mark.asyncio
async def test_stale_members_with_rewritten_stack_heads_use_original_candidate_ancestry(
    tmp_path: Path,
) -> None:
    """PR3605: intermediate heads were rewritten; approved commits survived."""
    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        use_real_git(harness, repo)
        _, coordinator, members = await three_member_aggregate(harness, repo, git)
        for member in members:
            staled = await stale_through_the_pre_fix_drive(harness, member)
            assert staled.state == "stale"
            # A real, abandoned merge head contains the approved candidate,
            # but is not an ancestor of the final cumulative head.
            abandoned_head = _git(
                repo.checkout, "commit-tree",
                f"{repo.cumulative_third_head}^{{tree}}",
                "-p", member.reviewed_sha, "-m", "abandoned intermediate stack",
            )
            assert not git.is_ancestor(
                repo.checkout, abandoned_head, repo.cumulative_third_head
            )
            assert git.is_ancestor(
                repo.checkout, member.reviewed_sha, repo.cumulative_third_head
            )
            with harness.database.transaction() as connection:
                connection.execute(
                    "UPDATE aggregate_stack_members SET stacked_head_sha = ? "
                    "WHERE review_id = ?",
                    (abandoned_head, member.review_id),
                )
        finalize(coordinator, harness)
        harness.github.merge_result = MergeResult(
            repo.cumulative_third_squash_sha, already_merged=False
        )
        await harness.service.resume_settlements("demo")
        await harness.service.resume_settlements("demo")
        for member in members:
            assert review_row(harness, member.review_id)["state"] == "merged"
            assert member_state(harness, member.review_id) == "integrated"
            assert event_count(harness, "merge.proven", member.review_id) == 1
            assert event_count(harness, "review.merged", member.review_id) == 1
        assert harness.database.execute(
            "SELECT state FROM aggregate_pull_requests WHERE project_key = 'demo'"
        ).fetchone()["state"] == "closed"
        assert len(harness.github.merge_calls) == 1
    finally:
        harness.close()


# --- INFRA-372: queue admission behind the open aggregate PR ---------------
#
# The exact incident: PR2's sole aggregate pull request (#3629 in
# production; #3629 here too) is open on its own branch, and three
# independent, already-corrected candidates on their own issue branches
# (1ALL-3281, 1ALL-3387, 1ALL-3355) are submitted while it is live. Before
# this correction, ``CandidateEmitter._intake`` ran the SAME full
# INTEGRATION judgement (``merge.GitHubIntakeGate.validate``) at candidate
# submit, so a candidate that could not yet prove full stack membership
# (or whose aggregate was merely 'settling', not 'accepting') was refused
# with ``intake_blocked_open_pull_request`` and never durably enqueued at
# all -- no ``wake_deliveries`` row, nothing to release once the aggregate
# resumed accepting. These tests exercise the REAL ``CandidateEmitter``
# (the queue-admission boundary) end to end against a REAL, durable
# ``CodexMerger``-backed wake registration, and the REAL, unmodified
# turn-time ``CandidateAdmission``/``GitHubIntakeGate.validate`` (the
# INTEGRATION boundary) once the aggregate becomes accepting again.

INFRA372_AGGREGATE_PR = 3629
INFRA372_AGGREGATE_BRANCH = "feature/1all-3276-live"
INFRA372_AGGREGATE_HEAD = "e" * 40

INFRA372_CANDIDATES = (
    # (issue_id, branch, candidate_sha, base_sha)
    ("1ALL-3281", "fable-ready-1all-3281", "b58e93d689d2c0af668d3f3d0ec729ab41803263",
     "9" * 40),
    ("1ALL-3387", "fable-ready-1all-3387", "1cc710f1ed9d0deeb427e6b793c27f58f8847a3f",
     "9" * 40),
    ("1ALL-3355", "fable-ready-1all-3355", "5d8072439baa1dac8202ed3ddc8727098646ec3e",
     "9" * 40),
)


class _RegisteringDeliverer:
    """Durably registers each wake through the REAL ``CodexMerger.
    register_wake`` (INFRA-372): the fix must reach actual durable
    enqueue, never a stubbed delivery double. Every registration outcome
    is kept (keyed by event id) so a test can later prove/claim the one
    candidate that actually won the reviewer, exactly as production's
    ``CodexQueueDelivery``/``MergerTurnService`` would.

    Merger correction (INFRA-372 packet 1): a ``"queued"`` registration
    is durably held behind the one-candidate-at-a-time reviewer gate
    (INFRA-221) -- it was never rendered into Sol's thread. Production's
    ``codex_queue.CodexQueueDelivery.deliver`` reports that as
    ``delivered=False``/``reason=candidate_queued`` (see
    ``CodexQueueDelivery._deliver_bounded``'s ``registration.state ==
    "queued"`` branch), never ``delivered=True``. This adapter now
    reproduces that exact mapping instead of treating every non-conflict
    registration as delivered. A ``"pending"`` registration whose claim
    did not actually win the channel (``claim_token is None`` -- the
    channel was not ready) is likewise never delivered, matching
    ``CodexQueueDelivery``'s own ``claim_token is None ->
    channel_unavailable`` fallback.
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
        if registration.state not in ("conflict", "binding_mismatch") and (
            registration.claim_token is None
        ):
            return QueueDeliveryResult(
                delivered=False,
                attempts=0,
                thread_id=None,
                generation=None,
                reason="channel_unavailable",
            )
        return QueueDeliveryResult(
            delivered=registration.state not in ("conflict", "binding_mismatch"),
            attempts=1,
            thread_id=registration.thread_id,
            generation=registration.generation,
            reason=registration.state,
        )


def _infra372_projects(repo_path: Path) -> dict[str, ProjectConfig]:
    return {
        "demo": ProjectConfig(
            linear_team="infrastructure",
            repo_path=repo_path,
            integration_branch="main",
            github_repo=REPOSITORY,
        )
    }


def _infra372_insert_aggregate(database: Database, *, state: str) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO aggregate_pull_requests(project_key, repository, "
            "pr_number, branch, base_branch, head_sha, revision, "
            "designated_at, designated_by, state, updated_at) VALUES "
            "('demo', ?, ?, ?, 'main', ?, 1, '2026-09-17T17:00:00+00:00', "
            "'operator', ?, '2026-09-17T17:00:00+00:00')",
            (
                REPOSITORY,
                INFRA372_AGGREGATE_PR,
                INFRA372_AGGREGATE_BRANCH,
                INFRA372_AGGREGATE_HEAD,
                state,
            ),
        )


def _infra372_wake_rows(database: Database) -> list[dict[str, Any]]:
    # ``rowid`` (SQLite's implicit insertion order), never ``created_at``:
    # every registration in these tests shares one frozen clock, so tied
    # timestamps would otherwise hide the real submission order this
    # boundary must preserve.
    rows = database.execute(
        "SELECT rowid, event_id, issue_id, candidate_sha, state, "
        "claim_token, thread_id, generation "
        "FROM wake_deliveries WHERE project_key = 'demo' ORDER BY rowid"
    ).fetchall()
    return [dict(row) for row in rows]


class _Infra372Github:
    """The minimal deterministic GitHub surface ``GitHubIntakeGate`` reads:
    the aggregate's own pull request is the ONE open pull request toward
    the integration branch throughout, exactly as PR2's incident
    describes."""

    def __init__(self) -> None:
        self.open_pulls = (
            open_summary(
                number=INFRA372_AGGREGATE_PR,
                head_ref=INFRA372_AGGREGATE_BRANCH,
                head_sha=INFRA372_AGGREGATE_HEAD,
            ),
        )
        self.full_pulls = {
            INFRA372_AGGREGATE_PR: open_pull(
                number=INFRA372_AGGREGATE_PR,
                head_ref=INFRA372_AGGREGATE_BRANCH,
                head_sha=INFRA372_AGGREGATE_HEAD,
            )
        }

    def list_open_pulls(self, repository: str, *, base: str) -> tuple[Any, ...]:
        return self.open_pulls

    def get_pull_request(self, repository: str, number: int) -> Any:
        return self.full_pulls[number]


def _infra372_designate_accepting(
    database: Database,
    projects: dict[str, ProjectConfig],
    github: Any,
    *,
    git: Any = None,
) -> AggregatePrCoordinator:
    """The supported entry point for "an aggregate that is genuinely
    accepting" (Merger correction, INFRA-372 packet 1): ``designate``,
    never a hand-written row. ``_Infra372Github`` already lists the
    aggregate's own pull request as the one open pull request, so this
    is exactly what an operator's ``aggregate-pr designate`` does."""

    coordinator = AggregatePrCoordinator(
        projects=projects, github=github, git=git, database=database,
        now=lambda: NOW,
    )
    designation = coordinator.designate(
        "demo", INFRA372_AGGREGATE_PR, by="operator"
    )
    assert designation.state == "accepting"
    return coordinator


@pytest.mark.asyncio
async def test_stranded_candidates_durably_enqueue_and_later_stack(
    tmp_path: Path,
) -> None:
    """INFRA-372 required test 1: three independent corrected candidates
    durably enqueue behind PR2's open, genuinely ACCEPTING aggregate
    (cases 1 and 4), a replay is a zero-duplicate no-op (case 1), and a
    restart preserves the queue order and states with no duplicate
    manifests, wakes or deliveries (case 5). The aggregate is brought to
    'accepting' through the REAL ``AggregatePrCoordinator.designate`` --
    never a hand-written row -- and no lifecycle column is ever updated
    directly. Turn-time admission into the stack (submit-review /
    ``CandidateAdmission.admit`` / ``prepare``/``push``/``stack``) is
    covered separately, in
    ``test_queued_candidates_admit_approve_and_stack_in_serialized_order``."""

    db_path = tmp_path / "state.db"
    manifest_root = tmp_path / "manifests"
    manifest_root.mkdir()
    projects = _infra372_projects(tmp_path)
    github = _Infra372Github()

    database = Database.open(db_path)
    try:
        stored_channel(database)
        _infra372_designate_accepting(database, projects, github)
        merger = CodexMerger(
            rpc=NullRpc(),
            database=database,
            projects=projects,
            prompt_file=Path(__file__).parent.parent / "prompts" / "codex-merger.md",
            now=lambda: NOW,
        )
        intake_gate = CompositeIntakeGate(
            (GitHubIntakeGate(projects=projects, github=github, database=database),)
        )
        deliverer = _RegisteringDeliverer(merger, manifest_root)

        first_event = None
        deliveries: list[Any] = []
        for issue_id, branch, sha, base_sha in INFRA372_CANDIDATES:
            git = clean_git(head=sha, branch=branch)
            git.responses[("merge-base", "HEAD", "origin/main")] = base_sha + "\n"
            git.responses[("diff", "--name-only", base_sha, sha)] = "src/app.py\n"
            emitter = CandidateEmitter(
                projects=projects,
                git=git,
                manifest_root=manifest_root,
                delivery=deliverer,
                now=lambda: NOW,
                intake_gate=intake_gate,
            )
            result = await emitter.emit(
                "demo", issue_id, verification=(("uv run pytest -q", "ok"),)
            )
            assert result.intake == "clear", (issue_id, result.intake_reason)
            deliveries.append(result.delivery)
            if first_event is None:
                first_event = result.event

        # Case 1 + 4: three durable rows, none refused, no second pull
        # request ever discovered or created.
        rows = _infra372_wake_rows(database)
        assert [row["issue_id"] for row in rows] == [
            item[0] for item in INFRA372_CANDIDATES
        ]
        assert [row["candidate_sha"] for row in rows] == [
            item[2] for item in INFRA372_CANDIDATES
        ]
        assert all(row["state"] != "rejected" for row in rows)

        # Merger correction: exactly ONE candidate is actually dispatched
        # (delivered=True); the other two are held behind the
        # one-at-a-time reviewer gate and report the SAME
        # delivered=False/candidate_queued outcome production's
        # ``CodexQueueDelivery`` reports for a "queued" registration.
        assert [delivery.delivered for delivery in deliveries] == [
            True, False, False,
        ]
        assert deliveries[1].reason == CANDIDATE_QUEUED
        assert deliveries[2].reason == CANDIDATE_QUEUED

        # Case 1: replay of the same candidate is a zero-duplicate no-op,
        # and still reports the durable candidate_queued outcome, never a
        # false "delivered".
        replay_branch, replay_sha = (
            INFRA372_CANDIDATES[1][1],
            INFRA372_CANDIDATES[1][2],
        )
        replay_base = INFRA372_CANDIDATES[1][3]
        replay_git = clean_git(head=replay_sha, branch=replay_branch)
        replay_git.responses[("merge-base", "HEAD", "origin/main")] = (
            replay_base + "\n"
        )
        replay_git.responses[("diff", "--name-only", replay_base, replay_sha)] = (
            "src/app.py\n"
        )
        replay_emitter = CandidateEmitter(
            projects=projects,
            git=replay_git,
            manifest_root=manifest_root,
            delivery=deliverer,
            now=lambda: NOW,
            intake_gate=intake_gate,
        )
        replay_result = await replay_emitter.emit(
            "demo", INFRA372_CANDIDATES[1][0],
            verification=(("uv run pytest -q", "ok"),),
        )
        assert replay_result.intake == "clear"
        assert replay_result.reused_manifest is True
        assert replay_result.delivery.delivered is False
        assert replay_result.delivery.reason == CANDIDATE_QUEUED
        assert len(_infra372_wake_rows(database)) == 3

        # The FIRST submitted candidate is the one the one-candidate-at-
        # a-time reviewer gate (INFRA-221) actually claimed -- capture its
        # durable dispatch receipt now, before the restart below, exactly
        # as ``CodexQueueDelivery``/``MergerTurnService`` would have.
        first_registration = deliverer.registrations[first_event.event_id]
        assert first_registration.claim_token is not None
    finally:
        database.close()

    # Case 5: restart -- reopen the database and prove the queue order,
    # states and identities are unchanged, with no duplicate rows.
    reopened = Database.open(db_path)
    try:
        restarted_rows = _infra372_wake_rows(reopened)
        assert restarted_rows == rows
        assert len(restarted_rows) == 3
        assert (
            reopened.scalar("SELECT COUNT(*) FROM wake_deliveries") == 3
        )
        assert len(list(manifest_root.glob("*.json"))) == 3
    finally:
        reopened.close()


@pytest.mark.asyncio
async def test_queued_candidates_admit_approve_and_stack_in_serialized_order(
    tmp_path: Path,
) -> None:
    """INFRA-372 required test 2: each of the three durably-queued
    candidates is driven through the REAL approval admission
    (``CandidateAdmission.admit``) and the aggregate's real
    ``prepare``/push/``stack`` sequence, IN ORDER -- never by updating
    ``aggregate_pull_requests`` directly. Each stack binding is durable
    (``aggregate_stack_members``), and at no point does a second pull
    request exist: ``_Infra372Github`` (and every ``set_live_pull``-style
    assignment below) names exactly one open pull request throughout.

    Candidates 2 and 3 durably register ``queued`` (the reviewer is held
    by whichever candidate precedes them); once that candidate's verdict
    is recorded, production's own release path redelivers the next
    queued wake -- reproduced here by re-invoking the SAME production
    ``deliver`` entry point immediately before each candidate's
    admission, exactly as ``MergerTurnService``'s settlement-driven
    redelivery would."""

    manifest_root = tmp_path / "manifests"
    manifest_root.mkdir()
    projects = _infra372_projects(tmp_path)
    github = _Infra372Github()
    harness = Acceptance(tmp_path / "harness")
    try:
        harness.github.open_pulls = github.open_pulls
        harness.github.full_pulls = github.full_pulls
        # Every base commit is an ancestor of the integration branch --
        # exactly the PR2 fixture shape (all three independently pushed
        # from the already-integrated base). ``_validate_stack_member``
        # probes the LIVE aggregate head first (``or`` short-circuits
        # only on a truthy first probe, not on a KeyError), so every
        # combined head this test will ever present as the live
        # pull-request head is mapped too -- ``False`` is fine there,
        # since the base-is-ancestor-of-``main`` probe is what actually
        # proves eligibility. ``prepare`` separately proves each new
        # combined head preserves the prior one (Sol correction
        # b0507ba1 packet 3): that cumulative chain is mapped ``True``.
        aggregate_heads = (
            INFRA372_AGGREGATE_HEAD,
            *(f"{position + 1:02d}" + "c" * 38 for position in range(3)),
        )
        stack_git = FakeGit(
            ancestor={
                **{(item[3], "main"): True for item in INFRA372_CANDIDATES},
                **{
                    (item[3], head): False
                    for item in INFRA372_CANDIDATES
                    for head in aggregate_heads
                },
                **{
                    (aggregate_heads[index], aggregate_heads[index + 1]): True
                    for index in range(len(aggregate_heads) - 1)
                },
                # ``prepare``'s incorporation classifier separately proves
                # THIS candidate's own sha is contained in the combined
                # head it is about to publish.
                **{
                    (item[2], aggregate_heads[index + 1]): True
                    for index, item in enumerate(INFRA372_CANDIDATES)
                },
            }
        )
        coordinator = _infra372_designate_accepting(
            harness.database, projects, harness.github, git=stack_git
        )
        intake_gate = CompositeIntakeGate(
            (
                GitHubIntakeGate(
                    projects=projects, github=harness.github,
                    database=harness.database,
                ),
            )
        )
        deliverer = _RegisteringDeliverer(harness.merger, manifest_root)

        events: dict[str, Any] = {}
        for issue_id, branch, sha, base_sha in INFRA372_CANDIDATES:
            git = clean_git(head=sha, branch=branch)
            git.responses[("merge-base", "HEAD", "origin/main")] = base_sha + "\n"
            git.responses[("diff", "--name-only", base_sha, sha)] = "src/app.py\n"
            emitter = CandidateEmitter(
                projects=projects,
                git=git,
                manifest_root=manifest_root,
                delivery=deliverer,
                now=lambda: NOW,
                intake_gate=intake_gate,
            )
            result = await emitter.emit(
                "demo", issue_id, verification=(("uv run pytest -q", "ok"),)
            )
            assert result.intake == "clear", (issue_id, result.intake_reason)
            events[issue_id] = result.event

        # The first candidate wins the reviewer slot outright; the other
        # two are durably queued behind it.
        assert deliverer.registrations[events["1ALL-3281"].event_id].state == (
            "pending"
        )
        assert deliverer.registrations[events["1ALL-3387"].event_id].state == (
            "queued"
        )
        assert deliverer.registrations[events["1ALL-3355"].event_id].state == (
            "queued"
        )

        combined_head = INFRA372_AGGREGATE_HEAD
        for position, (issue_id, branch, sha, _base_sha) in enumerate(
            INFRA372_CANDIDATES
        ):
            harness.github.open_pulls = (
                open_summary(
                    number=INFRA372_AGGREGATE_PR,
                    head_ref=INFRA372_AGGREGATE_BRANCH,
                    head_sha=combined_head,
                ),
            )
            harness.github.full_pulls = {
                INFRA372_AGGREGATE_PR: open_pull(
                    number=INFRA372_AGGREGATE_PR,
                    head_ref=INFRA372_AGGREGATE_BRANCH,
                    head_sha=combined_head,
                )
            }
            harness.seed_provenance(issue_id, sha)
            try:
                harness.queue.get(issue_id)
            except KeyError:
                harness.queue.admit(
                    AdmissionRequest(
                        issue_id=issue_id,
                        project_key="demo",
                        linear_priority=1,
                        admitted_by="operator",
                        instruction_id=f"chat-{issue_id}",
                    )
                )
            # The first candidate already won its claim at enqueue time
            # (its ``claim_token`` is already live); the second and
            # third were durably ``queued`` instead. Only for THOSE is a
            # redelivery attempted, exactly production's own release
            # path once the prior candidate's just-recorded verdict has
            # freed the one-candidate-at-a-time reviewer -- re-claiming
            # an ALREADY-claimed, unexpired row would itself report
            # ``in_flight``, never a fresh win.
            initial = deliverer.registrations[events[issue_id].event_id]
            if initial.claim_token is None:
                release = await deliverer.deliver("demo", events[issue_id])
                assert release.delivered is True, (issue_id, release.reason)
            released = deliverer.registrations[events[issue_id].event_id]
            assert harness.merger.record_wake_delivery_success(
                "demo",
                thread_id=released.thread_id,
                generation=released.generation,
                event_id=events[issue_id].event_id,
                claim_token=released.claim_token,
                candidate_sha=sha,
            )
            def _branch_head(
                project_key: str,
                branch: str,
                *,
                _sha: str = sha,
                _branch: str = branch,
                _head: str = combined_head,
            ) -> str:
                return _sha if branch == _branch else _head

            admission = CandidateAdmission(
                channels=harness.merger,
                manifest_root=manifest_root,
                branch_head=_branch_head,
                base_policy=lambda project_key, base_sha: True,
                intake_gate=CompositeIntakeGate(
                    (
                        GitHubIntakeGate(
                            projects=projects,
                            github=harness.github,
                            database=harness.database,
                            git=stack_git,
                        ),
                    )
                ),
            )
            admitted = admission.admit(
                "demo", events[issue_id], received_generation=1,
                external_gates=True,
            )
            assert admitted.stack_binding is not None
            assert admitted.stack_binding.aggregate_pr_number == (
                INFRA372_AGGREGATE_PR
            )
            assert admitted.stack_binding.aggregate_head_sha == combined_head

            record = await record_approved(
                harness, admitted, issue_id=issue_id, sha=sha, branch=branch
            )
            assert record.state == "approved"
            assert record.stack_state == "pending"
            # Release the one-candidate-at-a-time reviewer slot this
            # candidate's admitted wake held, exactly as production does
            # once a turn's verdict is durably recorded -- otherwise the
            # NEXT queued candidate's redelivery attempt above would
            # still find the reviewer held and stay ``queued`` forever.
            assert harness.merger.complete_admitted_wake(
                "demo", events[issue_id].event_id
            )

            next_combined_head = f"{position + 1:02d}" + "c" * 38
            coordinator.prepare(
                "demo",
                pr_number=INFRA372_AGGREGATE_PR,
                candidate_sha=sha,
                combined_head_sha=next_combined_head,
                expected_revision=coordinator.get("demo").revision,
            )
            harness.github.open_pulls = (
                open_summary(
                    number=INFRA372_AGGREGATE_PR,
                    head_ref=INFRA372_AGGREGATE_BRANCH,
                    head_sha=next_combined_head,
                ),
            )
            harness.github.full_pulls = {
                INFRA372_AGGREGATE_PR: open_pull(
                    number=INFRA372_AGGREGATE_PR,
                    head_ref=INFRA372_AGGREGATE_BRANCH,
                    head_sha=next_combined_head,
                )
            }
            member = coordinator.stack(
                "demo",
                pr_number=INFRA372_AGGREGATE_PR,
                candidate_sha=sha,
                combined_head_sha=next_combined_head,
            )
            assert member.state == "stacked"
            combined_head = next_combined_head

        members = coordinator.members("demo", INFRA372_AGGREGATE_PR)
        assert [member.candidate_sha for member in members] == [
            item[2] for item in INFRA372_CANDIDATES
        ]
        assert len(members) == 3
        # Sole-PR authority: the fake GitHub double was NEVER told about
        # a second pull request at any point above -- ``open_pulls``
        # always names exactly one.
        assert coordinator.get("demo").state == "accepting"
    finally:
        harness.close()


@pytest.mark.asyncio
async def test_candidate_queued_during_finalizing_and_settling_reaches_admissible_fate(
    tmp_path: Path,
) -> None:
    """INFRA-372 required test 3: a fourth, independent candidate is
    durably enqueued while the aggregate is 'finalizing' and, later,
    genuinely 'settling' -- both reached through real, supported
    transitions (``finalize``, then the founding merge landing while the
    member tail is deferred, exactly as
    ``test_crash_after_the_founding_settle_is_recovered_by_production``
    reaches 'settling'), never by updating ``aggregate_pull_requests``
    directly. Turn-time admission of the queued candidate is refused
    typed (``OpenPullRequestOccupied``) with zero durable writes while
    the aggregate cannot admit members -- ``GitHubIntakeGate._designated_
    aggregate_pr`` only recognizes 'accepting' (merge.py ~2215-2229 makes
    the same distinction for ``redesignate``). Once the founding merge's
    real recovery (``resume_settlements``) closes the aggregate and its
    pull request is genuinely no longer open, the SAME queued candidate
    reaches its supported admissible fate: an ordinary own-branch
    review."""

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    manifest_root = tmp_path / "manifests"
    manifest_root.mkdir()
    try:
        use_real_git(harness, repo)
        record_a = await founding_review(harness, repo)
        coordinator = coordinator_for(harness, repo, git)
        coordinator.designate("demo", PR_NUMBER, by="operator")
        await admit_and_approve_member(
            harness, repo, git,
            issue_id="ENG-202", sha=repo.candidate_b, branch=STACK_BRANCH,
        )
        publish(
            coordinator, harness,
            candidate_sha=repo.candidate_b,
            combined_head_sha=repo.ancestor_combined_head,
            expected_revision=1,
        )

        # --- finalizing: the founder's combined head is authorized but
        # not yet landed. A fourth, independent candidate is durably
        # enqueued behind it -- 'finalizing' IS a live aggregate state
        # (``AGGREGATE_LIVE_STATES``), so ``validate_enqueue`` admits it.
        finalize(coordinator, harness)
        assert coordinator.get("demo").state == "finalizing"

        queued_issue_id = "1ALL-3281"
        queued_branch = "fable-ready-1all-3281"
        queued_sha = "b58e93d689d2c0af668d3f3d0ec729ab41803263"
        queued_base = repo.main_head

        enqueue_gate = CompositeIntakeGate(
            (
                GitHubIntakeGate(
                    projects=real_projects(repo), github=harness.github,
                    database=harness.database,
                ),
            )
        )
        queued_git = clean_git(head=queued_sha, branch=queued_branch)
        queued_git.responses[("merge-base", "HEAD", "origin/main")] = (
            queued_base + "\n"
        )
        queued_git.responses[
            ("diff", "--name-only", queued_base, queued_sha)
        ] = "src/app.py\n"
        queue_deliverer = _RegisteringDeliverer(harness.merger, manifest_root)
        queue_emitter = CandidateEmitter(
            projects=real_projects(repo),
            git=queued_git,
            manifest_root=manifest_root,
            delivery=queue_deliverer,
            now=lambda: NOW,
            intake_gate=enqueue_gate,
        )
        queued_result = await queue_emitter.emit(
            "demo", queued_issue_id, verification=(("uv run pytest -q", "ok"),)
        )
        assert queued_result.intake == "clear", queued_result.intake_reason
        queued_event = queued_result.event
        queued_registration = queue_deliverer.registrations[queued_event.event_id]
        # The founder's and member's wakes have already had their
        # verdicts recorded (approved), so the reviewer channel is free
        # and this fourth, independent candidate's queue-admission claim
        # wins outright -- it is durably registered and claimed even
        # though the AGGREGATE cannot yet admit it as a member.
        if queued_registration.claim_token is not None:
            assert harness.merger.record_wake_delivery_success(
                "demo",
                thread_id=queued_registration.thread_id,
                generation=queued_registration.generation,
                event_id=queued_event.event_id,
                claim_token=queued_registration.claim_token,
                candidate_sha=queued_sha,
            )

        def _admission_for(github: Any, *, git: Any = None) -> CandidateAdmission:
            return CandidateAdmission(
                channels=harness.merger,
                manifest_root=manifest_root,
                branch_head=lambda project_key, branch: queued_sha,
                base_policy=lambda project_key, base_sha: True,
                intake_gate=CompositeIntakeGate(
                    (
                        GitHubIntakeGate(
                            projects=real_projects(repo), github=github,
                            database=harness.database, git=git,
                        ),
                    )
                ),
            )

        # Turn-time admission is a DIFFERENT boundary from enqueue: while
        # the aggregate is finalizing (not accepting), the SAME shared
        # ``GitHubIntakeGate.validate`` still refuses it typed, with zero
        # durable writes -- queueing is not membership.
        reviews_before = harness.database.scalar("SELECT COUNT(*) FROM reviews")
        with pytest.raises(OpenPullRequestOccupied):
            _admission_for(harness.github).admit(
                "demo", queued_event, received_generation=1,
                external_gates=True,
            )
        assert (
            harness.database.scalar("SELECT COUNT(*) FROM reviews")
            == reviews_before
        )

        # --- settling: the founding merge lands, but (a real, supported
        # crash window production's own recovery converges) the member
        # tail is deferred -- exactly
        # ``test_crash_after_the_founding_settle_is_recovered_by_production``'s
        # recipe, never a hand-written 'settling' row.
        crashed: list[str] = []

        async def _crash(*args: Any, **kwargs: Any) -> tuple[Any, ...]:
            crashed.append("settle")
            return ()

        original_settle = harness.service.settle_stacked_members
        harness.service.settle_stacked_members = _crash  # type: ignore[method-assign]
        harness.github.merge_result = MergeResult(
            repo.squash_sha, already_merged=False
        )
        outcome = await harness.service.merge_approved(record_a.review_id)
        assert outcome.state == "merged"
        assert crashed == ["settle"]
        harness.service.settle_stacked_members = original_settle  # type: ignore[method-assign]
        assert coordinator.get("demo").state == "settling"

        # The SAME queued candidate is still durably enqueued (never
        # re-enqueued, never refused) and still refuses at turn-time
        # admission with zero writes while a member remains unsettled.
        reviews_before = harness.database.scalar("SELECT COUNT(*) FROM reviews")
        with pytest.raises(OpenPullRequestOccupied):
            _admission_for(harness.github).admit(
                "demo", queued_event, received_generation=1,
                external_gates=True,
            )
        assert (
            harness.database.scalar("SELECT COUNT(*) FROM reviews")
            == reviews_before
        )

        # --- the real production recovery entry converges member
        # settlement and closes the aggregate.
        await harness.service.resume_settlements("demo")
        assert coordinator.get("demo").state == "closed"

        # The founding merge really landed: its pull request is no
        # longer open on GitHub (FakeGitHub does not simulate this on
        # its own -- ``merge()`` never mutates ``open_pulls``, exactly
        # like every other test in this file that models a landed merge
        # via ``set_live_pull``/direct assignment).
        harness.github.open_pulls = ()

        if queued_registration.claim_token is None:
            # The founder still held the reviewer at enqueue time: the
            # slot has since freed, so production's own release path
            # redelivers the queued wake before it can be admitted.
            released_claim_token = harness.database.scalar(
                "SELECT claim_token FROM wake_deliveries WHERE project_key = "
                "'demo' AND event_id = ? AND state = 'claimed'",
                (queued_event.event_id,),
            )
            assert released_claim_token is not None
            assert harness.merger.record_wake_delivery_success(
                "demo",
                thread_id="thr_stored",
                generation=1,
                event_id=queued_event.event_id,
                claim_token=released_claim_token,
                candidate_sha=queued_sha,
            )

        # The queued candidate's eventual admissible fate: with the
        # aggregate closed and no pull request open, it is admitted as
        # an ORDINARY own-branch candidate -- never a stack member.
        admitted = _admission_for(harness.github).admit(
            "demo", queued_event, received_generation=1, external_gates=True
        )
        assert admitted.stack_binding is None
        assert admitted.manifest.linear_issues == (queued_issue_id,)
    finally:
        harness.close()


@pytest.mark.asyncio
async def test_two_open_pull_requests_queue_the_submitter_and_name_the_stray(
    tmp_path: Path,
) -> None:
    """Case 4, through ``CandidateEmitter`` itself. INFRA-404: a real
    repository anomaly (two open pull requests toward the integration
    branch) is a fact about the SLOT, never about this submitter -- the
    Builder is durably ENQUEUED exactly as it is behind one open pull
    request (publication already waits on the identical fact and never
    creates a pull request while another is open), and only the Harness
    pull request no live custody accounts for is named as the stray the
    Coordinator closes (INFRA-532: nobody else's is ever named). The
    LIVE aggregate the Reviewer is stacking into is never named.
    INTEGRATION still refuses, unweakened."""

    manifest_root = tmp_path / "manifests"
    manifest_root.mkdir()
    projects = _infra372_projects(tmp_path)
    database = Database.open(tmp_path / "state.db")
    try:
        _infra372_insert_aggregate(database, state="accepting")
        github = _Infra372Github()
        github.open_pulls = (
            *github.open_pulls,
            open_summary(number=9999, head_ref="feature/unrelated"),
        )
        # INFRA-532: a stray is only ever one of the Harness's OWN pull
        # requests (anyone else's is invisible), so #9999 is seeded as
        # a Harness publication.
        seed_harness_pull(
            database,
            project_key="demo",
            repository=open_summary().repository,
            pr_number=9999,
            head_ref="feature/unrelated",
            head_sha=open_summary().head_sha,
        )
        intake_gate = CompositeIntakeGate(
            (GitHubIntakeGate(projects=projects, github=github, database=database),)
        )
        merger = CodexMerger(
            rpc=NullRpc(),
            database=database,
            projects=projects,
            prompt_file=Path(__file__).parent.parent / "prompts" / "codex-merger.md",
            now=lambda: NOW,
        )
        deliverer = _RegisteringDeliverer(merger, manifest_root)
        issue_id, branch, sha, base_sha = INFRA372_CANDIDATES[0]
        git = clean_git(head=sha, branch=branch)
        git.responses[("merge-base", "HEAD", "origin/main")] = base_sha + "\n"
        git.responses[("diff", "--name-only", base_sha, sha)] = "src/app.py\n"
        emitter = CandidateEmitter(
            projects=projects,
            git=git,
            manifest_root=manifest_root,
            delivery=deliverer,
            now=lambda: NOW,
            intake_gate=intake_gate,
        )
        result = await emitter.emit(
            "demo", issue_id, verification=(("uv run pytest -q", "ok"),)
        )
        assert result.intake == "queued_open_pull_request"
        assert "2 pull requests are open" in result.intake_reason
        assert "gh pr close 9999" in result.intake_reason
        # ONLY the unaccounted-for pull request, never the live aggregate.
        assert result.stray_pr_numbers == (9999,)
        # Durably enqueued: one pending wake, no claim, nothing delivered.
        rows = _infra372_wake_rows(database)
        assert [
            (row["issue_id"], row["state"], row["claim_token"]) for row in rows
        ] == [(issue_id, "pending", None)]
        # INTEGRATION is unweakened: the same GitHub state still refuses.
        with pytest.raises(CandidateRejected, match="at most one open pull request"):
            GitHubIntakeGate(
                projects=projects, github=github, database=database
            ).validate(
                "demo",
                read_manifest_snapshot(
                    result.manifest_path,
                    root=manifest_root,
                    expected_digest=result.event.manifest_digest,
                ).manifest,
            )
    finally:
        database.close()


def _run_ci_repair_escalate(
    harness: Acceptance, *, project_key: str, merge_sha: str, reason: str
) -> tuple[Any, Any]:
    """Mirrors cli.py's ``ci-repair-escalate`` command body (cli.py
    ~19307-19349) as the real entry point drives it: both service calls
    compose on ONE transaction, in this order."""

    with harness.database.transaction() as connection:
        record, correction = harness.service.escalate_ci_failure_in(
            connection, project_key, merge_sha, reason=reason
        )
        assert harness.merger.mark_ci_repair_escalated_in(
            connection, project_key, merge_sha, reason=reason
        )
    return record, correction


def _finalize_ci_repair_custody(
    coordinator: Any, *, pr_number: int, expected_revision: int = 1
) -> None:
    """Bring the LIVE ``ci_repair_custody`` row to ``'finalizing'``
    through the real production transition
    (``AggregatePrCoordinator.finalize``), exactly what the founder's own
    review settlement requires before its merge may be gated or landed
    (INFRA-375 packet 3, ``0bb2863``).

    ``AggregatePrCoordinator.finalize`` re-proves the pull request is
    still OPEN (``_live_aggregate_pull``), so this must run BEFORE the
    corrective is closed on the fake GitHub -- exactly the production
    order (finalize authorizes the head first; the founding merge that
    closes the pull request happens after). ``pr_number`` naming the
    LIVE ``ci_repair_custody`` row (rather than the aggregate's own
    designation) makes ``finalize`` dispatch to its repair-row path
    (``merge.py``'s ``_finalize_repair``), so the SAME ``coordinator``
    already wired for this test's aggregate finalization works here
    unchanged.

    Local port, scoped to this file's own real ``coordinator``, of
    ``tests/test_cli.py``'s own ``_finalize_ci_repair_custody`` (read-only
    reference; not imported across test modules)."""

    coordinator.finalize(
        "demo", pr_number=pr_number, expected_revision=expected_revision
    )


def _land_ci_repair_custody(
    harness: Acceptance,
    *,
    pr_number: int,
    head_sha: str,
    merge_sha: str,
    relation: str = "reviewed_tree_equivalent",
) -> None:
    """The durable landing fact ``ReviewService._record_repair_landing``
    writes once the founder's own review settlement PROVES the merge --
    guarded, exactly as that production write is, on ``state =
    'finalizing'`` (INFRA-375 packet 3). Called AFTER the custody row is
    finalized (``_finalize_ci_repair_custody``) and the corrective is
    closed on the fake GitHub.

    Local port, scoped to this file's ``demo`` project, of
    ``tests/test_cli.py``'s own ``_land_ci_repair_custody`` (read-only
    reference; not imported across test modules)."""

    with harness.database.transaction() as connection:
        row = connection.execute(
            "SELECT custody_id, repository, founding_review_id, "
            "founding_candidate_sha, custody_revision, revision FROM "
            "ci_repair_custody WHERE project_key = 'demo' AND "
            "pr_number = ? AND state = 'finalizing'",
            (pr_number,),
        ).fetchone()
        assert row is not None
        connection.execute(
            "UPDATE ci_repair_custody SET landed_merge_sha = ?, "
            "landed_combined_head_sha = ?, landed_relation = ?, "
            "updated_at = ? WHERE project_key = 'demo' AND pr_number = ? "
            "AND state = 'finalizing'",
            (
                merge_sha,
                head_sha,
                relation,
                NOW.isoformat(),
                pr_number,
            ),
        )
        # INFRA-375 correction 183f12dd (packet 1), extended by
        # correction da7d3bf4: the landed ``aggregate_merge_intents``
        # authorization bound to THIS exact custody attempt --
        # ``custody_id`` (its own immutable identity, migration 0119),
        # ``founding_candidate_sha`` (and the ``candidate_digest``
        # independently recomputed from it, exactly as
        # ``AggregateMergeGate._candidate_set_in`` would -- a repair PR
        # has no ``aggregate_stack_members`` rows under its own
        # ``pr_number``), the founding review and the custody's own
        # revisions -- which ``consume_landed_in`` /
        # ``record_ci_repair_merged`` now require before consuming
        # custody. This is what ``AggregateMergeGate.prove``/``consume``/
        # ``record_receipt`` leaves behind for the founder's merge.
        stamp = NOW.isoformat()
        founding_candidate_sha = row["founding_candidate_sha"]
        candidates = {founding_candidate_sha} if founding_candidate_sha else set()
        candidate_digest = _digest("candidates", sorted(candidates))
        connection.execute(
            "INSERT INTO aggregate_merge_intents(project_key, pr_number, "
            "intent_id, repository, founding_review_id, "
            "founding_candidate_sha, combined_head_sha, "
            "designation_revision, aggregate_revision, candidate_digest, "
            "evidence_digest, binding_json, state, merge_sha, "
            "receipt_json, custody_id, created_at, updated_at) VALUES "
            "('demo', ?, ?, ?, ?, ?, ?, ?, ?, ?, 'digest', '[]', 'landed', "
            "?, ?, ?, ?, ?)",
            (
                pr_number,
                f"intent-{pr_number}-{merge_sha}",
                str(row["repository"]),
                row["founding_review_id"],
                founding_candidate_sha,
                head_sha,
                int(row["custody_revision"]),
                int(row["revision"]),
                candidate_digest,
                merge_sha,
                json.dumps({"merge_sha": merge_sha}),
                str(row["custody_id"]),
                stamp,
                stamp,
            ),
        )


@pytest.mark.asyncio
async def test_ci_repair_merged_settles_an_escalated_wake_and_reopens_the_aggregate(
    tmp_path: Path,
) -> None:
    """INFRA-375 (Sol correction 0ceb8633), the live PR #3605 shape,
    corrected: an escalated CI-repair wake is closed ONLY through the
    escalated-origin CUSTODY recovery -- ``CiRepairCustody.begin``
    accepting a failed-plus-escalated origin, ``CiWindow.
    bind_custody_repair_in``'s failed-origin CAS,
    ``CodexMerger.mark_ci_repair_escalated_wake_recovered_in``'s wake
    CAS, and ``ReviewService.restore_escalated_ci_repair_founder_in``'s
    founding-review/issue/effect restoration -- all composed the way
    ``MergeFlow.record_ci_repair_merged``'s custody path runs them, one
    transaction. That composed recovery is what finally lets
    ``reconcile_stacked_candidates`` promote the stacked member, close
    the aggregate, and free the project for a new aggregate PR and fresh
    stack admission.

    88a66f7's original (defective) fix let ``mark_ci_repair_repaired_in``
    flip the wake straight to 'repaired' through the ORDINARY
    ``ci-repair-merged`` failed_wake path -- closing the ledger and the
    wake without ever touching the review escalation had already
    returned to the Fable lead, so ``reconcile_stacked_candidates`` (which
    requires the founding review 'merged') left the aggregate stuck
    'settling' forever. INFRA-375 restricts ``mark_ci_repair_repaired_in``
    back to 'pending'/'delivered' and moves the escalated-wake recovery
    to the dedicated custody path exercised below.

    Escalation itself runs through the exact one-transaction composition
    cli.py's ``ci-repair-escalate`` drives (``_run_ci_repair_escalate``).
    """

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        use_real_git(harness, repo)
        record_a, record_b, coordinator, _combined_head = await finalized_aggregate(
            harness, repo, git
        )
        # INFRA-375 correction fa0aa94f: the escalated-origin recovery
        # now proves and returns the founder's OWN worktree lease, so
        # this test needs a real one -- registered sol-owned at record
        # A's own reviewed candidate, exactly what a live implementation
        # lane looks like at merge time -- for ``escalate_ci_failure_in``
        # to legitimately hand to fable, and for the recovery to prove
        # and hand back to sol.
        #
        # INFRA-375 correction (fixture sequencing): the recovery's own
        # ``observe_head``/``observe_clean`` proof now runs against the
        # lease's REAL checkout, so that checkout must stay put at the
        # founder's reviewed sha for the rest of the test -- but the
        # corrective PR below lands its own commits on ``repo.checkout``
        # (``checkout main`` / ``checkout -b corrective_branch``), which
        # would otherwise move this same tree's HEAD out from under the
        # lease. Register the lease at a SEPARATE real checkout instead:
        # a linked ``git worktree`` off the SAME repository, detached at
        # ``record_a.reviewed_sha``, untouched by anything the corrective
        # PR does on ``repo.checkout``.
        fable_checkout = tmp_path / "demo-fable-checkout"
        _git(
            repo.checkout, "worktree", "add", "--detach",
            str(fable_checkout), record_a.reviewed_sha,
        )
        leases = WorktreeLeases(harness.database, harness.events)
        harness.service.lease_transfer = leases
        founder_lease = leases.register(
            WorktreeLeaseInput(
                project_key="demo",
                issue_id=record_a.issue_id,
                repo_path=str(repo.checkout),
                path=str(fable_checkout),
                branch=FOUNDING_BRANCH,
                remote="origin",
            )
        )
        with harness.database.transaction() as connection:
            connection.execute(
                "UPDATE worktree_leases SET writer_role = 'sol', "
                "submitted_candidate_sha = ? WHERE lease_id = ?",
                (record_a.reviewed_sha, founder_lease.lease_id),
            )
        harness.service.merge_obligations = lambda _project: ()
        original_settle = harness.service.settle_stacked_members

        async def _never_ran(*args: Any, **kwargs: Any) -> tuple[Any, ...]:
            return ()

        harness.service.settle_stacked_members = _never_ran  # type: ignore[method-assign]
        try:
            outcome = await harness.service.merge_approved(record_a.review_id)
        finally:
            harness.service.settle_stacked_members = original_settle
        assert outcome.merge_sha == repo.squash_sha
        land_on_main(repo, repo.squash_sha)
        aggregate_before = coordinator.get("demo")
        assert aggregate_before.state == "settling"

        # The landed merge fails CI, an automatic CI-repair wake is
        # registered for it, and it is escalated through the EXACT
        # one-transaction composition cli.py's ``ci-repair-escalate``
        # runs -- the founding review returns to the Fable lead, the
        # issue returns to development, and only THEN is the wake
        # 'escalated' -- exactly the state the live #3605 aggregate was
        # diagnosed in.
        prove_obligation(
            harness, repo.squash_sha, outcome="failure", reason="build failed"
        )
        assert (
            harness.window.reconcile_at_intake("demo").kind
            == "blocked_prior_failure"
        )
        (failed,) = harness.window.failed_items("demo")
        packet = harness.window.failure_packet("demo", repo.squash_sha)
        assert packet is not None
        harness.merger.register_ci_repair(
            "demo",
            merge_sha=repo.squash_sha,
            repository=failed.repository,
            pr_number=failed.pr_number,
            candidate_branch=failed.candidate_branch,
            candidate_sha=failed.candidate_sha,
            packet=packet,
        )

        # ``escalate_ci_failure_in`` calls ``lead.deliver_in``
        # unconditionally (a Protocol-required method the harness's
        # recording fake lead does not implement) -- swap in the REAL
        # durable outbox, exactly as ``test_reviews.py``'s
        # ``_wire_real_lead_outbox`` does for the identical composition.
        outbox = LeadCorrectionOutbox(
            database=harness.database,
            events=harness.events,
            project_for_issue=lambda issue_id: harness.queue.get(
                issue_id
            ).project_key,
            now=lambda: NOW,
        )
        harness.service._lead = outbox
        harness.service.lead_supports_transactional_delivery = True

        escalated_review, correction = _run_ci_repair_escalate(
            harness,
            project_key="demo",
            merge_sha=repo.squash_sha,
            reason="automatic repair delivery exhausted",
        )
        assert escalated_review.review_id == record_a.review_id
        assert escalated_review.state == "qa_rejected"
        assert correction.source == "ci_failure"
        assert (
            harness.queue.get(record_a.issue_id).state is IssueState.IN_DEVELOPMENT
        )
        escalated = harness.merger.ci_repair_wake("demo", repo.squash_sha)
        assert escalated.state == "escalated"
        assert escalated.reason == "automatic repair delivery exhausted"
        # Escalation never touches the ledger: the origin item is still
        # durably 'failed', exactly the identity ``CiRepairCustody.begin``
        # re-proves before it will bind against it.
        assert harness.window.failed_items("demo") == (failed,)

        # INFRA-375 correction fa0aa94f: escalation left exactly the
        # hybrid this correction removes -- a pending ci_failure
        # correction and a fable-owned writer lease -- captured here so
        # the recovery's convergence can be proven against it below.
        fable_lease = harness.database.execute(
            "SELECT lease_id, writer_role, writer_generation FROM "
            "worktree_leases WHERE issue_id = ?",
            (record_a.issue_id,),
        ).fetchone()
        assert fable_lease["writer_role"] == "builder"
        fable_generation = int(fable_lease["writer_generation"])
        correction_row_before = harness.database.execute(
            "SELECT state FROM lead_corrections WHERE correction_id = ?",
            (correction.correction_id,),
        ).fetchone()
        assert correction_row_before["state"] == "pending"

        # An independently reviewed corrective pull request is admitted
        # and approved through the PRODUCTION intake gate -- an ordinary
        # own-PR review, unrelated to the stacking machinery -- on a
        # branch distinct from the failed item's own, so the intake
        # gate's "a failed merge owns its source branch" rule never
        # blocks it.
        corrective_branch = "fix/1all-3355"
        _git(repo.checkout, "checkout", "main")
        _git(repo.checkout, "checkout", "-b", corrective_branch)
        corrective_head = _commit(
            repo.checkout, "fix.py", "fix = 1\n", "fix CI for PR 3605"
        )
        _git(repo.checkout, "push", "origin", corrective_branch)
        harness.github.full_pulls[REPAIR_PR] = open_pull(
            number=REPAIR_PR, head_sha=corrective_head, head_ref=corrective_branch,
        )
        admission = stack_admission(harness, repo, git=git)
        harness.github.open_pulls = (
            open_summary(
                number=REPAIR_PR, head_sha=corrective_head,
                head_ref=corrective_branch,
            ),
        )
        event_c, admitted_c = await prepare_and_admit(
            harness, admission, issue_id="ENG-363", sha=corrective_head,
            base_sha=repo.squash_sha, branch=corrective_branch,
        )
        assert admitted_c.stack_binding is None  # the founding review, not a member
        founding_c = await _record_approved_for_pr(
            harness, admitted_c, issue_id="ENG-363", sha=corrective_head,
            branch=corrective_branch, pr_number=REPAIR_PR,
        )
        assert harness.merger.complete_admitted_wake("demo", event_c)
        assert founding_c.state == "approved"

        # Bind the corrective pull request through the REAL
        # ``CiRepairCustody.begin`` -- INFRA-375's failed-plus-escalated
        # acceptance -- naming the failed, escalated origin directly (a
        # zero-hop lineage: the aggregate's own founding merge IS the
        # failed item).
        channel = harness.database.execute(
            "SELECT thread_id, generation FROM reviewer_channels WHERE "
            "project_key = 'demo' AND state = 'ready'",
        ).fetchone()
        assert channel is not None
        repair_service = CiRepairCustody(
            projects=real_projects(repo), github=harness.github,
            database=harness.database, window=harness.window, now=lambda: NOW,
        )
        custody = repair_service.begin(
            "demo", REPAIR_PR,
            expected_head=corrective_head,
            aggregate_pr_number=PR_NUMBER,
            expected_aggregate_designation_revision=(
                aggregate_before.designation_revision
            ),
            unresolved_merge_sha=repo.squash_sha,
            expected_merger_thread_id=str(channel["thread_id"]),
            expected_merger_generation=int(channel["generation"]),
            by="merger",
        )
        assert custody.state == "accepting"
        assert custody.escalated_wake_merge_sha == repo.squash_sha
        assert custody.founding_review_id == founding_c.review_id
        # A merely-failed, never-escalated lineage still refuses (the
        # ordinary path owns it) -- proven directly against this same
        # failed row's OWN identity, since a second live custody can
        # never coexist to demonstrate it end-to-end here.
        assert (
            harness.window.resolve_lineage("demo", repo.squash_sha).terminal_state
            == "failed"
        )

        # INFRA-375 packet 3 (``0bb2863``): ``consume_landed_in`` now
        # requires the live custody row to be FINALIZED at exactly the
        # corrective's head AND to carry a proven landing at exactly the
        # corrective's merge sha -- exactly what the founder's own review
        # settlement (``AggregatePrCoordinator.finalize``, then
        # ``ReviewService._record_repair_landing``) leaves behind before
        # an operator ever runs ``ci-repair-merged``. Finalize while the
        # corrective is still OPEN (production order), then close it on
        # the fake GitHub, then record its proven landing.
        _finalize_ci_repair_custody(coordinator, pr_number=REPAIR_PR)

        # The corrective lands -- a single commit off the current
        # integration head IS its own merge commit (an ordinary
        # fast-forward landing), so ``corrective_merge_sha`` is the same
        # sha as the reviewed head.
        land_on_main(repo, corrective_head)
        harness.github.full_pulls[REPAIR_PR] = open_pull(
            number=REPAIR_PR,
            state="closed",
            merged=True,
            mergeable=None,
            merge_commit_sha=corrective_head,
            head_sha=corrective_head,
            head_ref=corrective_branch,
            base_ref="main",
        )
        _land_ci_repair_custody(
            harness,
            pr_number=REPAIR_PR,
            head_sha=corrective_head,
            merge_sha=corrective_head,
        )
        # The exact composed landing runs through the PRODUCTION
        # ``MergeFlow.record_ci_repair_merged`` entry point itself -- the
        # escalated-origin custody branch (``merge_flow.py`` ~680-716) --
        # wired over the harness's own real collaborators, rather than
        # hand-assembling ``bind_custody_repair_in`` /
        # ``mark_ci_repair_escalated_wake_recovered_in`` /
        # ``restore_escalated_ci_repair_founder_in`` /
        # ``consume_landed_in`` calls: this is the one transaction the
        # ``ci-repair-merged`` operator command actually runs.
        flow = MergeFlow(
            rpc=cast(Any, None),
            merger=harness.merger,
            delivery=cast(Any, None),
            emitter=cast(Any, None),
            admission=cast(Any, None),
            window=harness.window,
            custody=repair_service,
            reviews=harness.service,
            turns=cast(Any, None),
            outbox=cast(Any, None),
            qa=harness.qa,
            manifest_root=harness.root,
            database=harness.database,
        )
        receipt = flow.record_ci_repair_merged(
            "demo",
            failed_merge_sha=repo.squash_sha,
            corrective_merge_sha=corrective_head,
            corrective_head=corrective_head,
            pr_number=REPAIR_PR,
            branch=corrective_branch,
        )
        assert receipt.path == "custody"
        assert receipt.state == "repaired"
        consumed = receipt.custody_record
        assert consumed is not None

        # Whole-row postconditions: the founding review is restored
        # 'merged' under its ORIGINAL merge sha; the issue returns toward
        # development; the ledger's failed row is 'corrected' and the
        # corrective is a fresh 'unresolved' row; the wake is 'repaired';
        # the custody row is 'consumed'.
        restored_row = review_row(harness, record_a.review_id)
        assert restored_row["state"] == "merged"
        assert restored_row["merge_sha"] == repo.squash_sha
        assert harness.queue.get(record_a.issue_id).state is (
            IssueState.POST_MERGE_ACCEPTANCE
        )
        repaired = harness.merger.ci_repair_wake("demo", repo.squash_sha)
        assert repaired.state == "repaired"
        assert repaired.corrective_merge_sha == corrective_head
        failed_ledger_row = harness.database.execute(
            "SELECT state FROM ci_merge_ledger WHERE project_key = 'demo' "
            "AND merge_sha = ?",
            (repo.squash_sha,),
        ).fetchone()
        assert failed_ledger_row["state"] == "corrected"
        corrective_ledger_row = harness.database.execute(
            "SELECT state FROM ci_merge_ledger WHERE project_key = 'demo' "
            "AND merge_sha = ?",
            (corrective_head,),
        ).fetchone()
        assert corrective_ledger_row["state"] == "unresolved"
        assert consumed.state == "consumed"
        assert consumed.consumed_corrective_merge_sha == corrective_head
        # INFRA-375 packet 3: the consumed row carries the finalized head
        # ``consume_landed_in`` required before it could be consumed.
        assert consumed.finalized_head_sha == corrective_head

        # INFRA-375 correction fa0aa94f: in the SAME transaction as the
        # recovery, the pending ci_failure correction resolves with
        # recovery provenance and the writer lease returns fable -> sol
        # at a single generation bump -- never left live alongside the
        # closed aggregate.
        resolved_correction = harness.database.execute(
            "SELECT state FROM lead_corrections WHERE correction_id = ?",
            (correction.correction_id,),
        ).fetchone()
        assert resolved_correction["state"] == "resolved"
        resolution_events = harness.database.execute(
            "SELECT payload_json FROM events WHERE "
            "event_type = 'lead_correction.resolved' AND aggregate_id = ?",
            (correction.correction_id,),
        ).fetchall()
        assert len(resolution_events) == 1
        resolution_payload = json.loads(resolution_events[0]["payload_json"])
        assert resolution_payload["resolution_reason"] == "ci_repair_recovered"
        assert resolution_payload["corrective_merge_sha"] == corrective_head
        assert resolution_payload["custody_id"] == consumed.custody_id
        returned_lease = harness.database.execute(
            "SELECT writer_role, writer_generation, submitted_candidate_sha "
            "FROM worktree_leases WHERE lease_id = ?",
            (fable_lease["lease_id"],),
        ).fetchone()
        assert returned_lease["writer_role"] == "sol"
        assert int(returned_lease["writer_generation"]) == fable_generation + 1
        assert returned_lease["submitted_candidate_sha"] == record_a.reviewed_sha

        recovered_events = harness.database.execute(
            "SELECT payload_json FROM events WHERE "
            "event_type = 'review.ci_recovered' AND aggregate_id = ?",
            (record_a.review_id,),
        ).fetchall()
        assert len(recovered_events) == 1
        recovered_payload = json.loads(recovered_events[0]["payload_json"])
        assert recovered_payload["failed_merge_sha"] == repo.squash_sha
        assert recovered_payload["corrective_merge_sha"] == corrective_head
        pending_effect = harness.database.execute(
            "SELECT state FROM external_effects WHERE effect_id = ?",
            (f"linear:{record_a.issue_id}:ci-recovered:{record_a.review_id}",),
        ).fetchone()
        assert pending_effect is not None and pending_effect["state"] == "pending"

        # The corrective merge itself now resolves green, so the CI
        # obligation the original failure blocked is fully settled.
        prove_obligation(harness, corrective_head)
        assert harness.window.reconcile_at_intake("demo").kind == "clear"
        lineage = harness.window.resolve_lineage("demo", repo.squash_sha)
        assert lineage.terminal == corrective_head
        assert lineage.terminal_state == "resolved"

        # Only NOW can the stacked member settle and the aggregate close.
        harness.service.merge_obligations = (
            harness.service._default_merge_obligations
        )
        outcomes = await harness.service.reconcile_stacked_candidates("demo")
        assert [item.review_id for item in outcomes] == [record_b.review_id]
        assert member_state(harness, record_b.review_id) == "integrated"
        assert harness.database.execute(
            "SELECT state FROM aggregate_pull_requests WHERE project_key = 'demo'"
        ).fetchone()["state"] == "closed"
        assert len(harness.github.merge_calls) == 1

        # INFRA-375 correction fa0aa94f: the aggregate closes with NO
        # pending correction and NO fable custody left live for the
        # already-recovered failure.
        assert harness.database.scalar(
            "SELECT COUNT(*) FROM lead_corrections WHERE issue_id = ? "
            "AND source = 'ci_failure' AND state IN ('pending', "
            "'acknowledged')",
            (record_a.issue_id,),
        ) == 0
        assert harness.database.scalar(
            "SELECT COUNT(*) FROM worktree_leases WHERE issue_id = ? "
            "AND writer_role = 'fable' AND state IN ('active', "
            "'checkpointed')",
            (record_a.issue_id,),
        ) == 0

        # The project is free for a brand-new aggregate PR.
        _git(repo.checkout, "checkout", "main")
        _git(repo.checkout, "checkout", "-b", "feature/1all-9001")
        new_founder_sha = _commit(
            repo.checkout, "e.py", "e = 1\n", "candidate E (new aggregate founder)"
        )
        _git(repo.checkout, "push", "origin", "feature/1all-9001")
        new_pr = 3631
        harness.github.full_pulls[new_pr] = open_pull(
            number=new_pr,
            state="open",
            merged=False,
            draft=False,
            mergeable=True,
            merge_commit_sha=None,
            head_sha=new_founder_sha,
            head_ref="feature/1all-9001",
            base_ref="main",
        )
        harness.github.open_pulls = (
            open_summary(
                number=new_pr, head_sha=new_founder_sha, head_ref="feature/1all-9001"
            ),
        )
        designation = coordinator.designate("demo", new_pr, by="operator")
        assert designation.state == "accepting"
        assert designation.pr_number == new_pr

        # A branch-mismatched candidate is proven a stack member of the
        # NEW aggregate directly through ``prove_stack_admission`` --
        # confirming the gate's own boundary function accepts it, not
        # only the composite admission path below.
        proven_binding = prove_stack_admission(
            database=harness.database,
            github=harness.guarded_github,
            project=real_projects(repo)["demo"],
            project_key="demo",
            candidate_branch="feature/dscr-9002",
        )
        assert proven_binding is not None
        assert proven_binding.aggregate_pr_number == new_pr

        # And a delivered wake for that same branch-mismatched candidate
        # is admitted as a stack member through the full production
        # admission path -- WITHOUT recording any approval/review row.
        reviews_before = int(harness.database.scalar("SELECT count(*) FROM reviews"))
        merge_calls_before = len(harness.github.merge_calls)
        event_new, admitted_new = await prepare_and_admit(
            harness,
            stack_admission(harness, repo, git=git),
            issue_id="ENG-9002",
            sha="9" * 39 + "9",
            base_sha=corrective_head,
            branch="feature/dscr-9002",
        )
        assert admitted_new.stack_binding is not None
        assert admitted_new.stack_binding.aggregate_pr_number == new_pr
        assert event_new is not None
        assert int(
            harness.database.scalar("SELECT count(*) FROM reviews")
        ) == reviews_before
        assert len(harness.github.merge_calls) == merge_calls_before
        # No second aggregate PR was opened -- still exactly the one live
        # designation, still #3631.
        assert tuple(
            harness.database.execute(
                "SELECT pr_number, state FROM aggregate_pull_requests "
                "WHERE project_key = 'demo'"
            ).fetchone()
        ) == (new_pr, "accepting")
    finally:
        harness.close()


# --- INFRA-364: ci-repair custody as a target through production wiring ----


REPAIR_PR = 3615


def _repair_ledger_counts(harness: Acceptance) -> tuple[int, int]:
    evidence = harness.database.execute(
        "SELECT count(*) AS n FROM aggregate_merge_evidence WHERE "
        "project_key = 'demo' AND pr_number = ?",
        (REPAIR_PR,),
    ).fetchone()["n"]
    intents = harness.database.execute(
        "SELECT count(*) AS n FROM aggregate_merge_intents WHERE "
        "project_key = 'demo' AND pr_number = ?",
        (REPAIR_PR,),
    ).fetchone()["n"]
    return int(evidence), int(intents)


async def _record_approved_for_pr(
    harness: Acceptance,
    admitted: Any,
    *,
    issue_id: str,
    sha: str,
    branch: str,
    pr_number: int,
) -> Any:
    """The repair analogue of ``record_approved``: names ``pr_number``
    explicitly rather than the module's aggregate ``PR_NUMBER``."""

    binding = VerdictBinding(repository=REPOSITORY, branch=branch, reviewed_sha=sha)
    document: dict[str, Any] = {
        "verdict": "approved",
        "repository": REPOSITORY,
        "branch": branch,
        "reviewed_sha": sha,
        "packets": [],
    }
    verdict = parse_verdict(json.dumps(document), expected=binding).with_pr_number(
        pr_number
    )
    return await harness.service.record_verdict(admitted, issue_id, verdict)


async def _settling_aggregate_with_repair_custody(
    harness: Acceptance, repo: RealRepo, git: GitVerifier
) -> dict[str, Any]:
    """Everything ``test_repair_custody_admits_publishes_finalizes_and_gates_a_member``
    needs BEFORE the stack-member admission it exercises: the aggregate
    (#3605) settling with its founding merge, an independent repair
    attempt's own successor merge still an unresolved CircleCI terminal,
    and corrective pull request #3615 bound through the REAL
    ``CiRepairCustody.begin`` -- ``state == 'accepting'``,
    ``custody_revision == 1``. Shared by the admission-success test and
    every wake-admission refusal test below it so each one starts from
    the identical live repair custody row rather than re-deriving it.

    Returns a mapping (never a dataclass, so each caller reads only the
    fields it needs): ``coordinator``, ``aggregate_before``, ``record``
    (the live ``CiRepairCustodyRecord``), ``founding_c`` (the repair PR's
    own approved founding review) and ``channel`` (the live Merger
    identity row).
    """

    use_real_git(harness, repo)

    # -- settle the aggregate (#3605) with its founding merge --------
    # One independently reviewed member (candidate_b) is admitted,
    # published and stacked -- the SAME proven recipe
    # ``test_crash_after_the_founding_settle_is_recovered_by_production``
    # uses -- so ``_settle_aggregate_stack``'s own landing proof (the
    # REAL squash ``repo.squash_sha``, distinct from and stricter than
    # ``merge_approved``'s own exact-PR-binding proof) succeeds and
    # durably records ``landed_merge_sha``. The member tail is forced
    # to crash (same technique as that test) so the row stays
    # ``'settling'`` -- with one member still merely ``'stacked'`` --
    # instead of racing to ``'closed'``: exactly the shape
    # ``CiRepairCustody.begin`` requires, without this test depending
    # on the unrelated member-settlement recovery path at all.
    record_a = await founding_review(harness, repo)
    coordinator = coordinator_for(harness, repo, git)
    coordinator.designate("demo", PR_NUMBER, by="operator")
    await admit_and_approve_member(
        harness, repo, git,
        issue_id="ENG-202", sha=repo.candidate_b, branch=STACK_BRANCH,
    )
    publish(
        coordinator, harness,
        candidate_sha=repo.candidate_b,
        combined_head_sha=repo.ancestor_combined_head,
        expected_revision=1,
    )
    finalize(coordinator, harness)

    async def _crash(*args: Any, **kwargs: Any) -> tuple[Any, ...]:
        return ()

    harness.service.settle_stacked_members = _crash  # type: ignore[method-assign]
    harness.github.merge_result = MergeResult(repo.squash_sha, already_merged=False)
    outcome = await harness.service.merge_approved(record_a.review_id)
    assert outcome.state == "merged"
    aggregate_before = coordinator.get("demo")
    assert aggregate_before.state == "settling"
    origin_merge_sha = aggregate_before.landed_merge_sha
    assert origin_merge_sha == repo.squash_sha

    # -- an independent repair attempt already ran; its own successor
    # merge is still an unresolved CircleCI terminal ------------------
    successor_sha = repo.cumulative_squash_sha
    binding = json.dumps(
        {"kind": "successful_successor", "merge_sha": successor_sha},
        sort_keys=True, separators=(",", ":"),
    )
    with harness.database.transaction() as connection:
        connection.execute(
            "UPDATE ci_merge_ledger SET state = 'corrected', "
            "correction_json = ? WHERE project_key = 'demo' AND "
            "merge_sha = ?",
            (binding, origin_merge_sha),
        )
        connection.execute(
            "INSERT INTO ci_merge_ledger(project_key, merge_sha, "
            "repository, pr_number, integration_branch, candidate_sha, "
            "candidate_branch, state, reason, packet_json, "
            "correction_json, recorded_at, updated_at) VALUES "
            "('demo', ?, ?, 9999, 'main', ?, "
            "'feature/repair-successor-attempt', 'unresolved', NULL, "
            "NULL, NULL, ?, ?)",
            (
                successor_sha, REPOSITORY, repo.candidate_d,
                NOW.isoformat(), NOW.isoformat(),
            ),
        )

    # -- the repair PR's OWN founding candidate is admitted and
    # approved through the PRODUCTION intake gate FIRST -- an ordinary
    # own-PR review (no repair custody is live yet to be aware of).
    # Coordinator clarification (mandatory acceptance boundary):
    # ``CiRepairCustody.begin`` now REQUIRES this approved review to
    # already exist at the live head before it will bind anything, and
    # binds it as ``founding_review_id`` atomically -- exactly the
    # order ``designate`` supports for the aggregate (founding review
    # may be recorded before or after the designation exists), except
    # ``begin`` requires the review FIRST rather than tolerating either
    # order. ------------------------------------------------------------
    harness.github.full_pulls[REPAIR_PR] = open_pull(
        number=REPAIR_PR, head_sha=repo.candidate_c, head_ref=SECOND_STACK_BRANCH,
    )
    admission = stack_admission(harness, repo, git=git)
    harness.github.open_pulls = (
        open_summary(
            number=REPAIR_PR, head_sha=repo.candidate_c,
            head_ref=SECOND_STACK_BRANCH,
        ),
    )
    event_c, admitted_c = await prepare_and_admit(
        harness, admission, issue_id="ENG-363", sha=repo.candidate_c,
        base_sha=repo.main_head, branch=SECOND_STACK_BRANCH,
    )
    assert admitted_c.stack_binding is None  # the founding review, not a member
    founding_c = await _record_approved_for_pr(
        harness, admitted_c, issue_id="ENG-363", sha=repo.candidate_c,
        branch=SECOND_STACK_BRANCH, pr_number=REPAIR_PR,
    )
    assert harness.merger.complete_admitted_wake("demo", event_c)
    assert founding_c.state == "approved"
    assert founding_c.stack_state is None

    # -- bind the corrective pull request #3615, proving the LIVE
    # Merger identity (``reviewer_channels``) the admission above just
    # drove through, and the now-approved founding review. -------------
    channel = harness.database.execute(
        "SELECT thread_id, generation FROM reviewer_channels WHERE "
        "project_key = 'demo' AND state = 'ready'",
    ).fetchone()
    assert channel is not None
    repair_service = CiRepairCustody(
        projects=real_projects(repo), github=harness.github,
        database=harness.database, window=harness.window, now=lambda: NOW,
    )
    record = repair_service.begin(
        "demo", REPAIR_PR,
        expected_head=repo.candidate_c,
        aggregate_pr_number=PR_NUMBER,
        expected_aggregate_designation_revision=aggregate_before.designation_revision,
        unresolved_merge_sha=successor_sha,
        expected_merger_thread_id=str(channel["thread_id"]),
        expected_merger_generation=int(channel["generation"]),
        by="merger",
    )
    assert record.state == "accepting"
    assert record.custody_revision == 1
    assert record.founding_review_id == founding_c.review_id

    return {
        "coordinator": coordinator,
        "aggregate_before": aggregate_before,
        "record": record,
        "founding_c": founding_c,
        "channel": channel,
    }


@pytest.mark.asyncio
async def test_repair_custody_admits_publishes_finalizes_and_gates_a_member(
    tmp_path: Path,
) -> None:
    """INFRA-364: PR2's aggregate #3605 settles with its founding merge,
    an independent repair effort's own successor merge is still an
    unresolved CircleCI terminal, and corrective pull request #3615 is
    bound through the REAL ``CiRepairCustody.begin``
    (:func:`_settling_aggregate_with_repair_custody`). From there, the
    EXISTING production intake gate, coordinator and merge gate admit
    (through the FULL wake pipeline -- ``CandidateAdmission.admit`` ->
    ``CodexMerger.admit_wake``'s now two-table compare-and-set), publish,
    and finalize an independently reviewed candidate onto #3615 -- never
    touching the aggregate row, its members, or its designation revision
    -- and the merge gate proves ``('ci',)`` at the exact finalized head
    through the same doubles ``harness.ci`` already drives the
    aggregate's own gate through.
    """

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        opened = await _settling_aggregate_with_repair_custody(harness, repo, git)
        coordinator = opened["coordinator"]
        aggregate_before = opened["aggregate_before"]
        record = opened["record"]
        founding_c = opened["founding_c"]

        # -- an independently reviewed candidate is admitted as a stack
        # member of #3615 through the FULL production wake pipeline --
        # ``CandidateAdmission.admit`` -> ``CodexMerger.admit_wake`` --
        # exactly as ``admit_and_approve_member`` drives it for an
        # aggregate member. The intake gate proves the repair binding
        # (``GitHubIntakeGate.validate`` -> ``merge.prove_stack_admission``
        # -> ``merge.custody_target_for_pull``), and ``admit_wake``'s own
        # two-table compare-and-set now durably admits it under the SAME
        # binding, recording it verbatim on the wake row rather than
        # refusing ``StackDesignationChanged`` against a binding the
        # aggregate table never held in the first place.
        event_d, admitted_d = await prepare_and_admit(
            harness, stack_admission(harness, repo, git=git),
            issue_id="ENG-364", sha=repo.candidate_d,
            base_sha=repo.main_head, branch=THIRD_STACK_BRANCH,
        )
        assert admitted_d.stack_binding is not None
        assert admitted_d.stack_binding.aggregate_pr_number == REPAIR_PR
        assert admitted_d.stack_binding.aggregate_revision == record.custody_revision
        assert admitted_d.stack_binding.aggregate_head_sha == repo.candidate_c
        # Sol correction 558fe7f6 packet 1: the intake gate's binding also
        # carries the exact durable custody ATTEMPT identity.
        assert admitted_d.stack_binding.custody_id == record.custody_id
        wake_after_admission = wake_row(harness, event_d)
        assert wake_after_admission["state"] == "admitted"
        assert (
            wake_after_admission["pr"],
            wake_after_admission["rev"],
            wake_after_admission["head"],
        ) == (REPAIR_PR, record.custody_revision, repo.candidate_c)
        # ``admit_wake`` persists ``custody_id`` on the SAME wake row, in
        # the SAME compare-and-swap that admits it -- read back here
        # directly (``wake_row`` above is shared by every other test in
        # this file and deliberately not widened).
        assert (
            harness.database.execute(
                "SELECT stack_aggregate_custody_id FROM wake_deliveries "
                "WHERE project_key = 'demo' AND event_id = ?",
                (event_d,),
            ).fetchone()["stack_aggregate_custody_id"]
            == record.custody_id
        )
        # ``admitted_stack_binding`` reads the SAME persisted identity
        # back verbatim -- the read-back the settlement boundary
        # (``consume_admitted_binding``) actually consumes.
        readback = harness.merger.admitted_stack_binding("demo", event_d)
        assert readback is not None
        assert readback.custody_id == record.custody_id
        assert readback.repository == REPOSITORY
        assert readback.branch == SECOND_STACK_BRANCH

        record_d = await _record_approved_for_pr(
            harness, admitted_d, issue_id="ENG-364", sha=repo.candidate_d,
            branch=THIRD_STACK_BRANCH, pr_number=REPAIR_PR,
        )
        assert harness.merger.complete_admitted_wake("demo", event_d)
        assert record_d.state == "approved"
        assert record_d.stack_state == "pending"
        assert record_d.aggregate_pr_number == REPAIR_PR
        assert record_d.aggregate_revision == record.custody_revision
        # Sol correction 558fe7f6 packet 1: ``record_verdict_in`` persists
        # the binding's ``custody_id`` verbatim onto the review row, in
        # the SAME transaction as the insert above -- read back here
        # through the real production entry point, never reconstructed.
        assert record_d.custody_id == record.custody_id

        # -- the real combined head: SECOND_STACK_BRANCH + THIRD_STACK_BRANCH
        _git(repo.checkout, "checkout", SECOND_STACK_BRANCH)
        _git(
            repo.checkout, "merge", "--no-ff", "-m", "stack ENG-364 onto #3615",
            THIRD_STACK_BRANCH,
        )
        repair_combined_head = _git(repo.checkout, "rev-parse", "HEAD")
        _git(repo.checkout, "push", "origin", SECOND_STACK_BRANCH)
        _git(repo.checkout, "checkout", FOUNDING_BRANCH)

        coordinator.prepare(
            "demo", pr_number=REPAIR_PR, candidate_sha=repo.candidate_d,
            combined_head_sha=repair_combined_head, expected_revision=1,
        )
        harness.github.full_pulls[REPAIR_PR] = open_pull(
            number=REPAIR_PR, head_sha=repair_combined_head,
            head_ref=SECOND_STACK_BRANCH,
        )
        member = coordinator.stack(
            "demo", pr_number=REPAIR_PR, candidate_sha=repo.candidate_d,
            combined_head_sha=repair_combined_head,
        )
        assert member.state == "stacked"
        assert member.pr_number == REPAIR_PR
        assert member.candidate_sha == repo.candidate_d

        # The aggregate designation is untouched throughout.
        assert coordinator.get("demo") == aggregate_before

        # -- finalize the repair PR --------------------------------------
        finalized = coordinator.finalize(
            "demo", pr_number=REPAIR_PR, expected_revision=2,
        )
        assert finalized.row["state"] == "finalizing"
        assert finalized.row["finalized_head_sha"] == repair_combined_head

        # -- the merge gate proves ``('ci',)`` at the exact finalized head,
        # through the SAME production-composed gate the aggregate's own
        # founding merge already went through above. ----------------------
        gate = harness.service._merge_gate
        assert gate.configured("demo") == ("ci",)

        before_counts = _repair_ledger_counts(harness)
        pending = gate.prove(
            "demo", repository=REPOSITORY, pr_number=REPAIR_PR,
            branch=SECOND_STACK_BRANCH, combined_head_sha=repair_combined_head,
            founding_review_id=founding_c.review_id,
            founding_candidate_sha=repo.candidate_c,
        )
        assert isinstance(pending, MergeGateRefusal)
        assert pending.code == GATE_PENDING
        assert _repair_ledger_counts(harness) == before_counts

        harness.ci.results[repair_combined_head] = CiCheck(
            outcome="failure", reason="a real CircleCI failure"
        )
        failing = gate.prove(
            "demo", repository=REPOSITORY, pr_number=REPAIR_PR,
            branch=SECOND_STACK_BRANCH, combined_head_sha=repair_combined_head,
            founding_review_id=founding_c.review_id,
            founding_candidate_sha=repo.candidate_c,
        )
        assert isinstance(failing, MergeGateRefusal)
        assert failing.code == GATE_FAILING
        assert _repair_ledger_counts(harness) == before_counts

        wrong_head = gate.prove(
            "demo", repository=REPOSITORY, pr_number=REPAIR_PR,
            branch=SECOND_STACK_BRANCH, combined_head_sha=repo.candidate_c,
            founding_review_id=founding_c.review_id,
            founding_candidate_sha=repo.candidate_c,
        )
        assert isinstance(wrong_head, MergeGateRefusal)
        assert wrong_head.code == GATE_WRONG_HEAD
        assert wrong_head.obligation == "repair"
        assert _repair_ledger_counts(harness) == before_counts

        harness.ci.results[repair_combined_head] = CiCheck(
            outcome="success", reason="every workflow succeeded"
        )
        intent = gate.prove(
            "demo", repository=REPOSITORY, pr_number=REPAIR_PR,
            branch=SECOND_STACK_BRANCH, combined_head_sha=repair_combined_head,
            founding_review_id=founding_c.review_id,
            founding_candidate_sha=repo.candidate_c,
        )
        assert isinstance(intent, MergeIntent)
        assert intent.pr_number == REPAIR_PR
        assert intent.designation_revision == record.custody_revision
        assert intent.combined_head_sha == repair_combined_head

        consumed = gate.consume(intent)
        assert isinstance(consumed, MergeIntent)
        assert consumed.state == "merging"

        # The aggregate designation and its members are STILL untouched.
        assert coordinator.get("demo") == aggregate_before
        assert [m.state for m in coordinator.members("demo", PR_NUMBER)] == ["stacked"]
    finally:
        harness.close()


def _repair_and_aggregate_snapshot(harness: Acceptance) -> tuple[Any, Any]:
    """Whole-row snapshots of the project's aggregate designation and its
    live-or-terminal repair custody row, for a zero-writes proof: taken
    once right after a racing mutation commits and again after the
    losing ``admit_wake`` attempt, the two must compare equal -- the
    losing compare-and-set wrote NOTHING beyond what the race itself
    already committed.
    """

    aggregate = harness.database.execute(
        "SELECT * FROM aggregate_pull_requests WHERE project_key = 'demo'"
    ).fetchone()
    repair = harness.database.execute(
        "SELECT * FROM ci_repair_custody WHERE project_key = 'demo' "
        "AND pr_number = ?",
        (REPAIR_PR,),
    ).fetchone()
    return (
        None if aggregate is None else dict(aggregate),
        None if repair is None else dict(repair),
    )


@pytest.mark.asyncio
async def test_wake_admission_refuses_when_repair_custody_revision_moves(
    tmp_path: Path,
) -> None:
    """INFRA-364 repair analogue of ``test_release_committed_between_proof_
    and_admission_loses``: the REAL ``CiRepairCustody.abandon`` commits on
    a SECOND connection between the read-only admission proof and
    ``CodexMerger.admit_wake``'s durable two-table compare-and-set --
    advancing ``custody_revision`` and moving the row out of
    ``'accepting'`` in the SAME transition, exactly as the production
    operation does. The admission must LOSE exactly as an aggregate
    release race does: zero stack columns, no state transition, the wake
    left delivered and retryable, and the losing attempt writes nothing
    beyond what ``abandon`` itself committed.
    """

    from hermes_orchestrator.db import Database
    from hermes_orchestrator.review_intake import StackDesignationChanged

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    other = Database.open(harness.database.path)
    try:
        opened = await _settling_aggregate_with_repair_custody(harness, repo, git)
        record = opened["record"]
        channel = opened["channel"]

        racing = CiRepairCustody(
            projects=real_projects(repo), github=harness.github,
            database=other, window=harness.window, now=lambda: NOW,
        )
        snapshot_holder: dict[str, Any] = {}

        def _abandon() -> None:
            racing.abandon(
                "demo", REPAIR_PR,
                expected_custody_revision=record.custody_revision,
                expected_merger_thread_id=str(channel["thread_id"]),
                expected_merger_generation=int(channel["generation"]),
                reason="operator withdrawal", by="operator",
            )
            snapshot_holder["after_race"] = _repair_and_aggregate_snapshot(harness)

        admission, channels = racing_admission(harness, repo, git=git, hook=_abandon)
        event = await _stage_member_wake(
            harness, repo,
            issue_id="ENG-364", sha=repo.candidate_d, branch=THIRD_STACK_BRANCH,
        )
        with pytest.raises(StackDesignationChanged, match="no longer live"):
            admission.admit("demo", event, received_generation=1)
        assert channels.fired is True

        row = wake_row(harness, event.event_id)
        assert row["state"] == "delivered"
        assert (row["pr"], row["rev"], row["head"]) == (None, None, None)
        assert harness.merger.admitted_stack_binding("demo", event.event_id) is None

        # Zero writes from the LOSING admission: identical whole-row
        # snapshots before and after the failed attempt.
        assert _repair_and_aggregate_snapshot(harness) == snapshot_holder["after_race"]

        # And the abandon -- the winner -- committed exactly once.
        abandoned = harness.database.execute(
            "SELECT state, custody_revision FROM ci_repair_custody WHERE "
            "project_key = 'demo' AND pr_number = ?",
            (REPAIR_PR,),
        ).fetchone()
        assert abandoned["state"] == "abandoned"
        assert abandoned["custody_revision"] == record.custody_revision + 1
    finally:
        other.close()
        harness.close()


@pytest.mark.asyncio
async def test_wake_admission_refuses_when_repair_head_moves(
    tmp_path: Path,
) -> None:
    """INFRA-364: the repair custody row's own tracked ``head_sha`` moves
    (modeling a later slice's stack primitive publishing a new combined
    head onto #3615, exactly as ``coordinator.stack`` already does for
    THIS same table once a member is admitted) between the read-only
    admission proof and ``CodexMerger.admit_wake``'s durable
    compare-and-set -- WITHOUT ``custody_revision`` moving and WITHOUT
    the row leaving ``'accepting'``. The two-table CAS's own ``head_sha``
    fence must still catch it: the admission loses exactly as a
    designation-revision race does, and writes nothing beyond the head
    move itself.
    """

    from hermes_orchestrator.db import Database
    from hermes_orchestrator.review_intake import StackDesignationChanged

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    other = Database.open(harness.database.path)
    try:
        opened = await _settling_aggregate_with_repair_custody(harness, repo, git)
        record = opened["record"]
        snapshot_holder: dict[str, Any] = {}

        def _move_head() -> None:
            with other.transaction() as connection:
                cursor = connection.execute(
                    "UPDATE ci_repair_custody SET head_sha = ?, "
                    "revision = revision + 1, updated_at = ? WHERE "
                    "project_key = 'demo' AND pr_number = ? AND state = "
                    "'accepting' AND custody_revision = ? AND head_sha = ?",
                    (
                        repo.ancestor_combined_head, NOW.isoformat(), REPAIR_PR,
                        record.custody_revision, repo.candidate_c,
                    ),
                )
                assert cursor.rowcount == 1
            snapshot_holder["after_race"] = _repair_and_aggregate_snapshot(harness)

        admission, channels = racing_admission(harness, repo, git=git, hook=_move_head)
        event = await _stage_member_wake(
            harness, repo,
            issue_id="ENG-364", sha=repo.candidate_d, branch=THIRD_STACK_BRANCH,
        )
        with pytest.raises(StackDesignationChanged, match="no longer live"):
            admission.admit("demo", event, received_generation=1)
        assert channels.fired is True

        row = wake_row(harness, event.event_id)
        assert row["state"] == "delivered"
        assert (row["pr"], row["rev"], row["head"]) == (None, None, None)
        assert harness.merger.admitted_stack_binding("demo", event.event_id) is None

        assert _repair_and_aggregate_snapshot(harness) == snapshot_holder["after_race"]

        moved = harness.database.execute(
            "SELECT head_sha, custody_revision, state FROM ci_repair_custody "
            "WHERE project_key = 'demo' AND pr_number = ?",
            (REPAIR_PR,),
        ).fetchone()
        assert moved["head_sha"] == repo.ancestor_combined_head
        assert moved["custody_revision"] == record.custody_revision
        assert moved["state"] == "accepting"
    finally:
        other.close()
        harness.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("target_state", ["finalizing", "consumed", "abandoned"])
async def test_wake_admission_refuses_when_repair_row_is_not_accepting(
    tmp_path: Path, target_state: str,
) -> None:
    """INFRA-364: the repair custody row leaves ``'accepting'`` (moving on
    to ``'finalizing'``, ``'consumed'`` or ``'abandoned'``, each a
    reachable terminal or next phase of the row's own lifecycle) between
    the read-only admission proof and ``CodexMerger.admit_wake``'s
    durable compare-and-set. Every one of the three refuses identically:
    the two-table CAS requires ``state = 'accepting'`` in the repair
    EXISTS clause, so none of them can ever admit a wake against a row
    that has moved on -- regardless of whether ``custody_revision``
    itself also advanced.
    """

    from hermes_orchestrator.db import Database
    from hermes_orchestrator.review_intake import StackDesignationChanged

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    other = Database.open(harness.database.path)
    try:
        opened = await _settling_aggregate_with_repair_custody(harness, repo, git)
        record = opened["record"]
        snapshot_holder: dict[str, Any] = {}

        def _move_state() -> None:
            with other.transaction() as connection:
                cursor = connection.execute(
                    "UPDATE ci_repair_custody SET state = ?, "
                    "custody_revision = custody_revision + 1, "
                    "updated_at = ? WHERE project_key = 'demo' AND "
                    "pr_number = ? AND state = 'accepting' AND "
                    "custody_revision = ?",
                    (
                        target_state, NOW.isoformat(), REPAIR_PR,
                        record.custody_revision,
                    ),
                )
                assert cursor.rowcount == 1
            snapshot_holder["after_race"] = _repair_and_aggregate_snapshot(harness)

        admission, channels = racing_admission(harness, repo, git=git, hook=_move_state)
        event = await _stage_member_wake(
            harness, repo,
            issue_id="ENG-364", sha=repo.candidate_d, branch=THIRD_STACK_BRANCH,
        )
        with pytest.raises(StackDesignationChanged, match="no longer live"):
            admission.admit("demo", event, received_generation=1)
        assert channels.fired is True

        row = wake_row(harness, event.event_id)
        assert row["state"] == "delivered"
        assert (row["pr"], row["rev"], row["head"]) == (None, None, None)
        assert harness.merger.admitted_stack_binding("demo", event.event_id) is None

        assert _repair_and_aggregate_snapshot(harness) == snapshot_holder["after_race"]

        moved = harness.database.execute(
            "SELECT state, custody_revision FROM ci_repair_custody WHERE "
            "project_key = 'demo' AND pr_number = ?",
            (REPAIR_PR,),
        ).fetchone()
        assert moved["state"] == target_state
        assert moved["custody_revision"] == record.custody_revision + 1
    finally:
        other.close()
        harness.close()


def _repair_row_snapshot_by_id(harness: Acceptance, custody_id: str) -> Any:
    row = harness.database.execute(
        "SELECT * FROM ci_repair_custody WHERE project_key = 'demo' AND "
        "pr_number = ? AND custody_id = ?",
        (REPAIR_PR, custody_id),
    ).fetchone()
    assert row is not None
    return dict(row)


def _review_row_snapshot(harness: Acceptance, review_id: str) -> Any:
    row = harness.database.execute(
        "SELECT * FROM reviews WHERE review_id = ?", (review_id,)
    ).fetchone()
    assert row is not None
    return dict(row)


@pytest.mark.asyncio
async def test_settlement_refuses_a_binding_from_an_abandoned_and_replaced_custody(
    tmp_path: Path,
) -> None:
    """Sol correction 558fe7f6 packet 1 -- the exact gap slice B's own
    report to Hermes named, now closed by migration 0118: a candidate is
    admitted as a stack member of repair custody A through the FULL
    production wake pipeline (``GitHubIntakeGate.validate`` ->
    ``CodexMerger.admit_wake``), A is abandoned through the REAL
    ``CiRepairCustody.abandon``, and a fresh custody B for the SAME pull
    request/head is begun through the REAL ``CiRepairCustody.begin`` --
    restarting ``custody_revision`` at the SAME numeric value (1) A
    started at, under a brand-new ``custody_id``. The settlement boundary
    (``CodexMerger.admitted_stack_binding`` -> ``merge.
    consume_admitted_binding``) must refuse the durable A binding, typed
    and with zero writes to either custody row, rather than silently
    consuming it against B because the numeric revision happens to
    match -- and the binding it refuses is read back from the PERSISTED
    ``wake_deliveries.stack_aggregate_custody_id`` column, never
    reconstructed from whichever custody row happens to be live now.
    """

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        opened = await _settling_aggregate_with_repair_custody(harness, repo, git)
        record = opened["record"]
        channel = opened["channel"]

        # -- admit a stack member of custody A through the full
        # production wake pipeline. ----------------------------------
        event_d, admitted_d = await prepare_and_admit(
            harness, stack_admission(harness, repo, git=git),
            issue_id="ENG-364", sha=repo.candidate_d,
            base_sha=repo.main_head, branch=THIRD_STACK_BRANCH,
        )
        assert admitted_d.stack_binding is not None
        assert admitted_d.stack_binding.custody_id == record.custody_id

        # The durable, PERSISTED binding a real settlement resume reads
        # back -- never the in-memory ``admitted_d.stack_binding`` above.
        durable = harness.merger.admitted_stack_binding("demo", event_d)
        assert durable is not None
        assert durable.custody_id == record.custody_id
        assert durable.repository == REPOSITORY
        assert durable.branch == SECOND_STACK_BRANCH

        # -- abandon custody A through the REAL production operation. --
        repair_service = CiRepairCustody(
            projects=real_projects(repo), github=harness.github,
            database=harness.database, window=harness.window, now=lambda: NOW,
        )
        abandoned = repair_service.abandon(
            "demo", REPAIR_PR, expected_custody_revision=record.custody_revision,
            expected_merger_thread_id=str(channel["thread_id"]),
            expected_merger_generation=int(channel["generation"]),
            reason="operator withdrawal", by="operator",
        )
        assert abandoned.state == "abandoned"
        assert abandoned.custody_id == record.custody_id

        # -- begin a fresh custody B for the SAME pull request/head,
        # restarting custody_revision at the SAME numeric value (1) A
        # started at, under a brand-new custody_id. --------------------
        replacement = repair_service.begin(
            "demo", REPAIR_PR,
            expected_head=repo.candidate_c,
            aggregate_pr_number=PR_NUMBER,
            expected_aggregate_designation_revision=(
                opened["aggregate_before"].designation_revision
            ),
            unresolved_merge_sha=record.unresolved_merge_sha,
            expected_merger_thread_id=str(channel["thread_id"]),
            expected_merger_generation=int(channel["generation"]),
            by="merger",
        )
        assert replacement.state == "accepting"
        assert replacement.custody_revision == record.custody_revision
        assert replacement.custody_id != record.custody_id

        abandoned_before = _repair_row_snapshot_by_id(harness, abandoned.custody_id)
        live_before = _repair_row_snapshot_by_id(harness, replacement.custody_id)
        wake_before = dict(
            harness.database.execute(
                "SELECT * FROM wake_deliveries WHERE project_key = 'demo' "
                "AND event_id = ?",
                (event_d,),
            ).fetchone()
        )

        with pytest.raises(StackBindingUnavailable, match="custody") as excinfo:
            consume_admitted_binding(
                database=harness.database, project_key="demo",
                candidate_branch=THIRD_STACK_BRANCH, durable=durable,
            )
        assert excinfo.value.code == STACK_BINDING_CUSTODY_REPLACED

        # Zero writes: both custody rows and the wake row are exactly
        # what they were before the refused settlement attempt.
        assert (
            _repair_row_snapshot_by_id(harness, abandoned.custody_id)
            == abandoned_before
        )
        assert (
            _repair_row_snapshot_by_id(harness, replacement.custody_id)
            == live_before
        )
        assert (
            dict(
                harness.database.execute(
                    "SELECT * FROM wake_deliveries WHERE project_key = 'demo' "
                    "AND event_id = ?",
                    (event_d,),
                ).fetchone()
            )
            == wake_before
        )
    finally:
        harness.close()


@pytest.mark.asyncio
async def test_prepare_refuses_a_member_from_an_abandoned_and_replaced_custody(
    tmp_path: Path,
) -> None:
    """The identical replaced-custody defect, proven at the PREPARATION
    boundary through the full production path: the candidate's verdict is
    recorded (``ReviewService.record_verdict_in`` persists ``custody_id``
    onto the review row, in the same transaction as the insert), custody
    A is then abandoned and replaced by a fresh custody B at the SAME
    revision, and ``AggregatePrCoordinator.prepare`` -- the real
    production entry point a Merger turn drives -- refuses the review's
    persisted binding rather than incorporating it into B's stack, with
    zero writes to the review row or either custody row.
    """

    repo = build_real_repo(tmp_path)
    git = GitVerifier()
    harness = Acceptance(tmp_path / "harness")
    try:
        opened = await _settling_aggregate_with_repair_custody(harness, repo, git)
        coordinator = opened["coordinator"]
        record = opened["record"]
        channel = opened["channel"]

        event_d, admitted_d = await prepare_and_admit(
            harness, stack_admission(harness, repo, git=git),
            issue_id="ENG-364", sha=repo.candidate_d,
            base_sha=repo.main_head, branch=THIRD_STACK_BRANCH,
        )
        assert admitted_d.stack_binding is not None
        record_d = await _record_approved_for_pr(
            harness, admitted_d, issue_id="ENG-364", sha=repo.candidate_d,
            branch=THIRD_STACK_BRANCH, pr_number=REPAIR_PR,
        )
        assert harness.merger.complete_admitted_wake("demo", event_d)
        assert record_d.stack_state == "pending"
        assert record_d.custody_id == record.custody_id

        repair_service = CiRepairCustody(
            projects=real_projects(repo), github=harness.github,
            database=harness.database, window=harness.window, now=lambda: NOW,
        )
        abandoned = repair_service.abandon(
            "demo", REPAIR_PR, expected_custody_revision=record.custody_revision,
            expected_merger_thread_id=str(channel["thread_id"]),
            expected_merger_generation=int(channel["generation"]),
            reason="operator withdrawal", by="operator",
        )
        replacement = repair_service.begin(
            "demo", REPAIR_PR,
            expected_head=repo.candidate_c,
            aggregate_pr_number=PR_NUMBER,
            expected_aggregate_designation_revision=(
                opened["aggregate_before"].designation_revision
            ),
            unresolved_merge_sha=record.unresolved_merge_sha,
            expected_merger_thread_id=str(channel["thread_id"]),
            expected_merger_generation=int(channel["generation"]),
            by="merger",
        )
        assert replacement.custody_revision == record.custody_revision
        assert replacement.custody_id != record.custody_id

        review_before = _review_row_snapshot(harness, record_d.review_id)
        abandoned_before = _repair_row_snapshot_by_id(harness, abandoned.custody_id)
        live_before = _repair_row_snapshot_by_id(harness, replacement.custody_id)

        # The real combined head candidate_d would have been stacked
        # onto -- irrelevant to the refusal below, which fires before any
        # git or GitHub proof, but supplied for a realistic call shape.
        _git(repo.checkout, "checkout", SECOND_STACK_BRANCH)
        _git(
            repo.checkout, "merge", "--no-ff", "-m", "stack ENG-364 onto #3615",
            THIRD_STACK_BRANCH,
        )
        repair_combined_head = _git(repo.checkout, "rev-parse", "HEAD")
        _git(repo.checkout, "checkout", FOUNDING_BRANCH)
        harness.github.full_pulls[REPAIR_PR] = open_pull(
            number=REPAIR_PR, head_sha=repo.candidate_c, head_ref=SECOND_STACK_BRANCH,
        )

        with pytest.raises(StackMemberRejected, match="custody") as excinfo:
            coordinator.prepare(
                "demo", pr_number=REPAIR_PR, candidate_sha=repo.candidate_d,
                combined_head_sha=repair_combined_head, expected_revision=1,
            )
        assert excinfo.value.code == STACK_BINDING_CUSTODY_REPLACED

        assert _review_row_snapshot(harness, record_d.review_id) == review_before
        assert (
            _repair_row_snapshot_by_id(harness, abandoned.custody_id)
            == abandoned_before
        )
        assert (
            _repair_row_snapshot_by_id(harness, replacement.custody_id)
            == live_before
        )
    finally:
        harness.close()


# --- INFRA-381: candidate PR publication, real build_merge_flow ------------


@pytest.mark.asyncio
async def test_infra_381_finalizing_aggregate_never_admits_a_new_member_and_is_occupied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INFRA-381 P3 correction: new-member stack resolution is restricted
    to a LIVE 'accepting' designation only. A brand-new, otherwise-
    unrelated candidate publication, run against the REAL
    ``build_merge_flow``-composed ``PullRequestPublisher`` while the sole
    open pull request toward ``main`` is the live, FINALIZED (not yet
    merged) aggregate from ``gated_production_flow``, must NOT stack --
    a finalizing aggregate is closed to new members, exactly like any
    other unrelated open pull request (``open_pull_request_occupied``).
    Before this correction, the resolver's broader default states
    (``AGGREGATE_LIVE_STATES``, which include 'finalizing'/'settling')
    let a new candidate falsely stack behind a designation that was
    already past accepting new members. Every aggregate/member row this
    file's ``state_snapshot`` tracks stays untouched either way.
    """

    harness = Acceptance(tmp_path / "harness")
    try:
        (
            flow, _coordinator, _repo, transport, _combined_head, _record_a,
            _record_b,
        ) = await gated_production_flow(tmp_path, monkeypatch, harness, preview="")

        assert flow.publisher is not None
        assert transport.state == "open"
        before = state_snapshot(harness)

        outcome = flow.publisher.ensure(
            "demo",
            repository=REPOSITORY,
            head_ref="feature/infra-381-new-candidate",
            head_sha="c" * 40,
            base_ref="main",
            first_event_id="evt-infra-381",
            title="New candidate",
            body="body",
        )

        assert outcome.state == "pending"
        assert outcome.reason == "open_pull_request_occupied"
        assert outcome.pr_number is None
        assert transport.create_calls == []
        assert state_snapshot(harness) == before

        from hermes_orchestrator.github import PullPublicationJournal

        row = PullPublicationJournal(harness.database).get_by_identity(
            "demo",
            REPOSITORY,
            "feature/infra-381-new-candidate",
            "c" * 40,
            "main",
        )
        assert row is not None
        assert row.state == "pending"
        assert row.pr_number is None
        assert row.custody_kind is None
    finally:
        harness.close()


@pytest.mark.asyncio
async def test_infra_381_accepting_aggregate_awaits_binding_with_persisted_custody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The counterpart of the finalizing case above: while the aggregate
    designation is still LIVE ('accepting'), a new candidate's
    publication DOES stack behind it, through the exact same REAL
    ``build_merge_flow``-composed ``PullRequestPublisher`` and custody
    resolver -- and the exact live custody binding (kind, table,
    pr_number, designation_revision) is persisted on the publication
    row, proven by ``record_awaiting_integration_binding``'s own
    compare-and-set against the SAME ``aggregate_pull_requests`` row this
    test designated.
    """

    harness = Acceptance(tmp_path / "harness")
    try:
        repo = build_real_repo(tmp_path)
        git = GitVerifier()
        use_real_git(harness, repo)
        await founding_review(harness, repo)
        coordinator = coordinator_for(harness, repo, git)
        coordinator.designate("demo", PR_NUMBER, by="operator")
        assert coordinator.get("demo").state == "accepting"

        transport = FakeGitHubHttp(repository=REPOSITORY, pr_number=PR_NUMBER)
        flow = production_flow(
            tmp_path, repo, harness, transport, monkeypatch, preview=""
        )

        assert flow.publisher is not None
        before = state_snapshot(harness)

        outcome = flow.publisher.ensure(
            "demo",
            repository=REPOSITORY,
            head_ref="feature/infra-381-accepting-candidate",
            head_sha="d" * 40,
            base_ref="main",
            first_event_id="evt-infra-381-accepting",
            title="New candidate",
            body="body",
        )

        assert outcome.state == "awaiting_integration_binding"
        assert outcome.pr_number is None
        assert outcome.reason is None
        assert transport.create_calls == []
        assert state_snapshot(harness) == before

        from hermes_orchestrator.github import PullPublicationJournal

        row = PullPublicationJournal(harness.database).get_by_identity(
            "demo",
            REPOSITORY,
            "feature/infra-381-accepting-candidate",
            "d" * 40,
            "main",
        )
        assert row is not None
        assert row.state == "awaiting_integration_binding"
        assert row.pr_number is None
        assert row.custody_kind == "aggregate"
        assert row.custody_table == "aggregate_pull_requests"
        assert row.custody_pr_number == PR_NUMBER
        assert row.custody_designation_revision == 1
        assert row.custody_branch == FOUNDING_BRANCH
    finally:
        harness.close()
