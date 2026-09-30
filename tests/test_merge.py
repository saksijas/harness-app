"""Verify the approved-merge state machine and the GitHub intake gate."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.ci_repair_custody import CiRepairCustody
from hermes_orchestrator.ci_window import CiWindow
from hermes_orchestrator.circleci import CiCheck
from hermes_orchestrator.config import ProjectConfig
from hermes_orchestrator.db import Database
from hermes_orchestrator.git import AmbiguousHunkError, GitError
from hermes_orchestrator.github import (
    DiscoveredPull,
    GitHubError,
    MergeAmbiguous,
    MergeBlocked,
    MergeResult,
    PullRequest,
    PullRequestSummary,
)
from hermes_orchestrator.manifests import MANIFEST_VERSION, CandidateManifest
from hermes_orchestrator.merge import (
    STACK_BINDING_CUSTODY_REPLACED,
    AggregateFounderUnapproved,
    AggregateMergeGate,
    AggregatePrConflict,
    AggregatePrCoordinator,
    AggregatePrHeadDrift,
    AggregatePrNotCumulative,
    AggregatePrNotDesignated,
    AggregatePrNotFinalized,
    AggregatePrPushUnlanded,
    AggregatePrRevisionStale,
    AggregateReconciliationHold,
    CiStatusEvidence,
    CustodyTarget,
    GitHubIntakeGate,
    IntegrationMerge,
    MergeIntent,
    ProvenMerge,
    ReconciliationRequired,
    StackBindingUnavailable,
    StackMemberRejected,
    binding_for_target,
    consume_admitted_binding,
    prove_stack_admission,
)
from hermes_orchestrator.review_intake import (
    CandidateRejected,
    EnqueueWait,
    StackAdmissionBinding,
    StackBaseUnproven,
)
from hermes_orchestrator.verdicts import ReviewVerdict
from tests.pull_request_ownership_fixtures import every_pull_request_harness_opened

REPOSITORY = "j-paterson/demo"
CANDIDATE = "1" * 40
MERGE_SHA = "3" * 40
BASE = "4" * 40
TREE = "5" * 40
REPO_PATH = Path("/repo/demo")

PROJECTS = {
    "demo": ProjectConfig(
        linear_team="infrastructure",
        repo_path=REPO_PATH,
        integration_branch="main",
        github_repo=REPOSITORY,
    )
}


def approved_verdict(**overrides: Any) -> ReviewVerdict:
    arguments: dict[str, Any] = {
        "verdict": "approved",
        "repository": REPOSITORY,
        "branch": "feature/eng-9",
        "pr_number": 14,
        "reviewed_sha": CANDIDATE,
        "packets": (),
    }
    arguments.update(overrides)
    return ReviewVerdict(**arguments)


def open_pull(**overrides: Any) -> PullRequest:
    arguments: dict[str, Any] = {
        "repository": REPOSITORY,
        "number": 14,
        "state": "open",
        "draft": False,
        "merged": False,
        "mergeable": True,
        "merge_commit_sha": None,
        "head_sha": CANDIDATE,
        "head_ref": "feature/eng-9",
        "head_repository": REPOSITORY,
        "base_ref": "main",
        "base_repository": REPOSITORY,
    }
    arguments.update(overrides)
    return PullRequest(**arguments)


def open_summary(**overrides: Any) -> PullRequestSummary:
    arguments: dict[str, Any] = {
        "repository": REPOSITORY,
        "number": 14,
        "state": "open",
        "draft": False,
        "head_sha": CANDIDATE,
        "head_ref": "feature/eng-9",
        "head_repository": REPOSITORY,
        "base_ref": "main",
        "base_repository": REPOSITORY,
    }
    arguments.update(overrides)
    return PullRequestSummary(**arguments)


def _ours(database: Any, summaries: Any) -> None:
    """INFRA-532: every summary here is a Harness-opened pull request --
    seed the durable publication row that proves it, so the ownership
    filter keeps it visible exactly as before."""

    from tests.pull_request_ownership_fixtures import seed_harness_pull

    for summary in summaries:
        if database.execute(
            "SELECT 1 FROM candidate_pull_requests WHERE pr_number = ?",
            (summary.number,),
        ).fetchone():
            continue
        seed_harness_pull(
            database,
            project_key="demo",
            repository=summary.repository,
            pr_number=summary.number,
            head_ref=summary.head_ref,
            head_sha=summary.head_sha,
            base_ref=summary.base_ref,
        )



@dataclass
class FakeGitHub:
    """Recording stand-in for the deterministic GitHub client."""

    merge_result: MergeResult | None = None
    merge_error: Exception | None = None
    open_pulls: tuple[PullRequestSummary, ...] = ()
    full_pulls: dict[int, PullRequest] = field(default_factory=dict)
    merge_calls: list[dict[str, Any]] = field(default_factory=list)
    list_calls: list[tuple[str, str]] = field(default_factory=list)
    discover_calls: list[tuple[str, str, str]] = field(default_factory=list)
    # INFRA-217: when set, discovery returns/raises this instead of
    # deriving from open_pulls/full_pulls — lets a test model "no pull
    # request exists" while the harness's branch-head fake (which reads
    # open_pulls) still sees the staged branch head.
    discover_override: Any = None
    on_list: Any = None
    get_calls: list[tuple[str, int]] = field(default_factory=list)
    # INFRA-443: the publication-slot close. ``close_calls`` records
    # ``(repository, number, comment)`` per call; ``close_error``, when
    # set, is raised instead of closing (the GitHub-failure case).
    close_calls: list[tuple[str, int, str]] = field(default_factory=list)
    close_error: Exception | None = None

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
        self.merge_calls.append(
            {
                "repository": repository,
                "number": number,
                "expected_head_sha": expected_head_sha,
                "expected_head_ref": expected_head_ref,
                "expected_base": expected_base,
                "effect_id": effect_id,
                "merge_method": merge_method,
            }
        )
        if self.merge_error is not None:
            raise self.merge_error
        assert self.merge_result is not None
        return self.merge_result

    def list_open_pulls(
        self, repository: str, *, base: str
    ) -> tuple[PullRequestSummary, ...]:
        self.list_calls.append((repository, base))
        if self.on_list is not None:
            self.on_list(len(self.list_calls))
        return self.open_pulls

    def get_pull_request(self, repository: str, number: int) -> PullRequest:
        self.get_calls.append((repository, number))
        pull = self.full_pulls.get(number)
        if pull is None:
            raise GitHubError("GitHub pull-request read returned status 404")
        return pull

    def close_pull_request(
        self,
        repository: str,
        number: int,
        *,
        comment: str,
        expected_head_sha: str | None = None,
    ) -> str:
        # INFRA-443: models the real client -- the state and the head are
        # read from the fake's own pull request, an already-closed pull
        # request returns without commenting, a head that moved is
        # refused with zero writes, and the closed pull no longer appears
        # in ``open_pulls`` (the single-slot intake gate reads that list).
        self.close_calls.append((repository, number, comment))
        if self.close_error is not None:
            raise self.close_error
        # INFRA-443 (critique F7): the real client's FIRST step is the
        # state ``GET`` (``github.py`` ``close_pull_request`` ->
        # ``get_pull_request``), so record it the same way here.
        # ``get_calls`` is then the "one GitHub state read per row" the
        # correction promises; ``close_calls`` is appended BEFORE the
        # read and cannot express it.
        pull = self.get_pull_request(repository, number)
        if pull.state != "open":
            return "already_closed"
        if expected_head_sha is not None and pull.head_sha != expected_head_sha:
            return "head_moved"
        self.full_pulls[number] = replace(pull, state="closed")
        self.open_pulls = tuple(
            summary for summary in self.open_pulls if summary.number != number
        )
        return "closed"

    def discover_pull_request(
        self,
        repository: str,
        *,
        branch: str,
        head_sha: str,
        prefer: Callable[[int], bool] | None = None,
    ) -> DiscoveredPull | None:
        # INFRA-566: ``prefer`` (the real client's tie-break among open
        # matches) is accepted so the production publisher's call binds.
        # The fake does not apply it: its ambiguity still fails closed,
        # which the slot suites' "owner cannot publish" cases rely on.
        del prefer
        # INFRA-217: exact-head discovery over the fake's own state —
        # full pulls first (they carry merged/merge_sha truth), open
        # summaries as fallback; ambiguity fails closed like the real
        # client.
        self.discover_calls.append((repository, branch, head_sha))
        if self.discover_override is not None:
            result = self.discover_override(repository, branch, head_sha)
            if isinstance(result, Exception):
                raise result
            return result
        matches: dict[int, DiscoveredPull] = {}
        for number, pull in self.full_pulls.items():
            if pull.head_ref == branch and pull.head_sha == head_sha:
                matches[number] = DiscoveredPull(
                    number=number,
                    state=pull.state,
                    merged=pull.merged,
                    head_sha=pull.head_sha,
                    merge_sha=pull.merge_commit_sha if pull.merged else None,
                    # Sol correction 6e1bfe60 (INFRA-217): discovery
                    # carries the identity fields approval eligibility
                    # is judged on, so the fake must too.
                    repository=pull.repository,
                    head_repository=pull.head_repository,
                    base_ref=pull.base_ref,
                )
        for summary in self.open_pulls:
            if summary.head_ref == branch and summary.head_sha == head_sha:
                matches.setdefault(
                    summary.number,
                    DiscoveredPull(
                        number=summary.number,
                        state="open",
                        merged=False,
                        head_sha=summary.head_sha,
                        merge_sha=None,
                        repository=summary.repository,
                        head_repository=summary.head_repository,
                        base_ref=summary.base_ref,
                    ),
                )
        if len(matches) > 1:
            raise MergeAmbiguous(
                "multiple pull requests share the exact head identity"
            )
        if matches:
            (result,) = matches.values()
            return result
        return None


@dataclass
class FakeGit:
    """Recording ancestry verifier with programmable proof outcomes."""

    ancestor: dict[tuple[str, str], bool] = field(default_factory=dict)
    trees: dict[str, str] = field(default_factory=dict)
    fetch_error: GitError | None = None
    calls: list[tuple[str, ...]] = field(default_factory=list)
    parents: dict[str, str] = field(default_factory=dict)
    paths: dict[tuple[str, str], tuple[str, ...]] = field(default_factory=dict)
    applied_trees: dict[tuple[str, str, str], str] = field(default_factory=dict)
    first_parent_error: GitError | None = None
    changed_paths_error: GitError | None = None
    apply_to_tree_error: GitError | None = None

    def fetch(self, repo_path: Path, remote: str, branch: str) -> None:
        self.calls.append(("fetch", str(repo_path), remote, branch))
        if self.fetch_error is not None:
            raise self.fetch_error

    def is_ancestor(self, repo_path: Path, commit: str, ref: str) -> bool:
        self.calls.append(("is_ancestor", str(repo_path), commit, ref))
        return self.ancestor[(commit, ref)]

    def tree_of(self, repo_path: Path, commit: str) -> str:
        self.calls.append(("tree_of", str(repo_path), commit))
        return self.trees[commit]

    def first_parent(self, repo_path: Path, commit: str) -> str:
        self.calls.append(("first_parent", str(repo_path), commit))
        if self.first_parent_error is not None:
            raise self.first_parent_error
        return self.parents[commit]

    def changed_paths(
        self, repo_path: Path, base: str, head: str
    ) -> tuple[str, ...]:
        self.calls.append(("changed_paths", str(repo_path), base, head))
        if self.changed_paths_error is not None:
            raise self.changed_paths_error
        return self.paths[(base, head)]

    def apply_to_tree(
        self, repo_path: Path, base: str, head: str, parent: str
    ) -> str:
        self.calls.append(("apply_to_tree", str(repo_path), base, head, parent))
        if self.apply_to_tree_error is not None:
            raise self.apply_to_tree_error
        return self.applied_trees[(base, head, parent)]


@pytest.fixture
def github() -> FakeGitHub:
    return FakeGitHub(merge_result=MergeResult(MERGE_SHA, already_merged=False))


@pytest.fixture
def git() -> FakeGit:
    return FakeGit(
        ancestor={
            (MERGE_SHA, "origin/main"): True,
            (CANDIDATE, MERGE_SHA): True,
        }
    )


@pytest.fixture
def executor(github: FakeGitHub, git: FakeGit) -> IntegrationMerge:
    return IntegrationMerge(projects=PROJECTS, github=github, git=git)


def test_rejects_unknown_project(executor: IntegrationMerge) -> None:
    with pytest.raises(MergeBlocked, match="project"):
        executor.merge_approved("ghost", approved_verdict(), effect_id="effect-1")


def test_rejects_unapproved_verdict(
    executor: IntegrationMerge, github: FakeGitHub
) -> None:
    verdict = approved_verdict(verdict="corrections_required")
    with pytest.raises(MergeBlocked, match="approved"):
        executor.merge_approved("demo", verdict, effect_id="effect-1")
    assert github.merge_calls == []


def test_rejects_foreign_repository_approval(
    executor: IntegrationMerge, github: FakeGitHub
) -> None:
    verdict = approved_verdict(repository="someone/else")
    with pytest.raises(MergeBlocked, match="repository"):
        executor.merge_approved("demo", verdict, effect_id="effect-1")
    assert github.merge_calls == []


def test_merge_binds_exact_candidate_identity(
    executor: IntegrationMerge, github: FakeGitHub
) -> None:
    executor.merge_approved("demo", approved_verdict(), effect_id="effect-1")
    assert github.merge_calls == [
        {
            "repository": REPOSITORY,
            "number": 14,
            "expected_head_sha": CANDIDATE,
            "expected_head_ref": "feature/eng-9",
            "expected_base": "main",
            "effect_id": "effect-1",
            "merge_method": "squash",
        }
    ]


def test_proven_merge_fetches_before_ancestry(
    executor: IntegrationMerge, git: FakeGit
) -> None:
    outcome = executor.merge_approved("demo", approved_verdict(), effect_id="e-1")
    assert isinstance(outcome, ProvenMerge)
    assert outcome.merge_sha == MERGE_SHA
    assert outcome.candidate_branch == "feature/eng-9"
    assert outcome.relation == "candidate_reachable"
    assert git.calls == [
        ("fetch", str(REPO_PATH), "origin", "main"),
        ("is_ancestor", str(REPO_PATH), MERGE_SHA, "origin/main"),
        ("is_ancestor", str(REPO_PATH), CANDIDATE, MERGE_SHA),
    ]


def test_merge_commit_equal_to_candidate_is_exact(
    github: FakeGitHub, git: FakeGit
) -> None:
    github.merge_result = MergeResult(CANDIDATE, already_merged=False)
    git.ancestor = {(CANDIDATE, "origin/main"): True}
    executor = IntegrationMerge(projects=PROJECTS, github=github, git=git)
    outcome = executor.merge_approved("demo", approved_verdict(), effect_id="e-1")
    assert outcome.relation == "merge_commit_is_candidate"


def test_squash_merge_proves_reviewed_tree_equivalence(
    github: FakeGitHub, git: FakeGit
) -> None:
    git.ancestor = {
        (MERGE_SHA, "origin/main"): True,
        (CANDIDATE, MERGE_SHA): False,
    }
    git.trees = {MERGE_SHA: TREE, CANDIDATE: TREE}
    executor = IntegrationMerge(projects=PROJECTS, github=github, git=git)
    outcome = executor.merge_approved("demo", approved_verdict(), effect_id="e-1")
    assert outcome.relation == "reviewed_tree_equivalent"


@pytest.mark.parametrize(
    "method,ancestor,trees_equal,expected_relation",
    [
        ("merge", True, False, "candidate_reachable"),
        ("squash", True, False, "candidate_reachable"),
        ("rebase", True, False, "candidate_reachable"),
        ("squash", False, True, "reviewed_tree_equivalent"),
        ("rebase", False, True, "reviewed_tree_equivalent"),
        ("merge", False, True, None),
        ("merge", False, False, None),
        ("squash", False, False, None),
        ("rebase", False, False, None),
    ],
)
def test_proof_relation_is_bound_to_the_merge_method(
    github: FakeGitHub,
    git: FakeGit,
    method: str,
    ancestor: bool,
    trees_equal: bool,
    expected_relation: str | None,
) -> None:
    """Tree equivalence is proof only for squash/rebase, never for merge."""

    git.ancestor = {
        (MERGE_SHA, "origin/main"): True,
        (CANDIDATE, MERGE_SHA): ancestor,
    }
    git.trees = {MERGE_SHA: TREE, CANDIDATE: TREE if trees_equal else "6" * 40}
    executor = IntegrationMerge(projects=PROJECTS, github=github, git=git)
    if expected_relation is None:
        with pytest.raises(ReconciliationRequired):
            executor.merge_approved(
                "demo", approved_verdict(), effect_id="e-1", merge_method=method
            )
    else:
        outcome = executor.merge_approved(
            "demo", approved_verdict(), effect_id="e-1", merge_method=method
        )
        assert outcome.relation == expected_relation
    assert github.merge_calls[0]["merge_method"] == method


def test_merge_method_with_equal_tree_never_consults_trees(
    github: FakeGitHub, git: FakeGit
) -> None:
    """The exact review probe: method merge, equal tree, no ancestry."""

    git.ancestor = {
        (MERGE_SHA, "origin/main"): True,
        (CANDIDATE, MERGE_SHA): False,
    }
    git.trees = {MERGE_SHA: TREE, CANDIDATE: TREE}
    executor = IntegrationMerge(projects=PROJECTS, github=github, git=git)
    with pytest.raises(ReconciliationRequired, match="ancestry"):
        executor.merge_approved(
            "demo", approved_verdict(), effect_id="e-1", merge_method="merge"
        )
    assert all(call[0] != "tree_of" for call in git.calls)


def test_unrelated_merge_result_requires_reconciliation(
    github: FakeGitHub, git: FakeGit
) -> None:
    git.ancestor = {
        (MERGE_SHA, "origin/main"): True,
        (CANDIDATE, MERGE_SHA): False,
    }
    git.trees = {MERGE_SHA: TREE, CANDIDATE: "6" * 40}
    executor = IntegrationMerge(projects=PROJECTS, github=github, git=git)
    with pytest.raises(ReconciliationRequired, match="reviewed candidate"):
        executor.merge_approved("demo", approved_verdict(), effect_id="e-1")


def test_fetch_failure_requires_reconciliation(
    github: FakeGitHub, git: FakeGit
) -> None:
    git.fetch_error = GitError("git fetch failed")
    executor = IntegrationMerge(projects=PROJECTS, github=github, git=git)
    with pytest.raises(ReconciliationRequired, match="fetch"):
        executor.merge_approved("demo", approved_verdict(), effect_id="e-1")


def test_ancestry_failure_requires_reconciliation(
    github: FakeGitHub, git: FakeGit
) -> None:
    git.ancestor = {(MERGE_SHA, "origin/main"): False}
    executor = IntegrationMerge(projects=PROJECTS, github=github, git=git)
    with pytest.raises(ReconciliationRequired, match="not reachable"):
        executor.merge_approved("demo", approved_verdict(), effect_id="e-1")


def test_pre_merge_block_is_not_reconciliation(
    github: FakeGitHub, git: FakeGit
) -> None:
    """A refusal before the mutation must surface as MergeBlocked, not repair."""

    github.merge_error = MergeBlocked("pull request head changed")
    executor = IntegrationMerge(projects=PROJECTS, github=github, git=git)
    with pytest.raises(MergeBlocked, match="head changed"):
        executor.merge_approved("demo", approved_verdict(), effect_id="e-1")
    assert git.calls == []


def test_ambiguous_ownership_requires_reconciliation(
    github: FakeGitHub, git: FakeGit
) -> None:
    """Unprovable merge ownership must never look like a clean block."""

    github.merge_error = MergeAmbiguous(
        "reconciliation required: pending merge intent"
    )
    executor = IntegrationMerge(projects=PROJECTS, github=github, git=git)
    with pytest.raises(ReconciliationRequired, match="ambiguous"):
        executor.merge_approved("demo", approved_verdict(), effect_id="e-1")
    assert git.calls == []


PARENT = "7" * 40
CANDIDATE_PATHS = ("A\tsrc/new.py", "M\tsrc/app.py")


def _advanced_base_git(**overrides: Any) -> FakeGit:
    """A FakeGit wired so the three existing relations fail but the fourth,
    patch equivalence against an advanced base, succeeds."""

    arguments: dict[str, Any] = {
        "ancestor": {
            (MERGE_SHA, "origin/main"): True,
            (CANDIDATE, MERGE_SHA): False,
            (BASE, PARENT): True,
        },
        "trees": {MERGE_SHA: TREE, CANDIDATE: "6" * 40},
        "parents": {MERGE_SHA: PARENT},
        "paths": {
            (BASE, CANDIDATE): CANDIDATE_PATHS,
            (PARENT, MERGE_SHA): CANDIDATE_PATHS,
        },
        "applied_trees": {
            (BASE, CANDIDATE, PARENT): TREE,
        },
    }
    arguments.update(overrides)
    return FakeGit(**arguments)


def test_prove_landed_proves_advanced_base_patch_equivalence(
    github: FakeGitHub,
) -> None:
    git = _advanced_base_git()
    executor = IntegrationMerge(projects=PROJECTS, github=github, git=git)
    outcome = executor.prove_landed(
        "demo",
        candidate_sha=CANDIDATE,
        candidate_branch="feature/eng-9",
        pr_number=14,
        merge_sha=MERGE_SHA,
        base_sha=BASE,
        exact_pr_binding=False,
    )
    assert outcome.relation == "patch_equivalent"
    assert outcome.base_sha == BASE
    assert outcome.merge_parent_sha == PARENT
    assert outcome.applied_tree_sha == TREE
    assert outcome.merge_tree_sha == TREE
    assert outcome.changed_paths == CANDIDATE_PATHS


def test_merge_approved_uses_the_exact_github_pr_binding(
    github: FakeGitHub,
) -> None:
    git = _advanced_base_git()
    executor = IntegrationMerge(projects=PROJECTS, github=github, git=git)
    outcome = executor.merge_approved(
        "demo", approved_verdict(), effect_id="e-1", base_sha=BASE
    )
    assert outcome.relation == "exact_pr_binding"
    assert outcome.base_sha == BASE
    assert outcome.merge_parent_sha == PARENT
    assert outcome.applied_tree_sha is None
    assert outcome.merge_tree_sha == TREE
    assert outcome.changed_paths == CANDIDATE_PATHS


def test_merge_approved_does_not_reconstruct_an_exact_github_merge(
    github: FakeGitHub,
) -> None:
    git = _advanced_base_git(
        apply_to_tree_error=AmbiguousHunkError("duplicate preimage")
    )
    executor = IntegrationMerge(projects=PROJECTS, github=github, git=git)

    outcome = executor.merge_approved(
        "demo", approved_verdict(), effect_id="e-1", base_sha=BASE
    )

    assert outcome.relation == "exact_pr_binding"
    assert all(call[0] != "apply_to_tree" for call in git.calls)


def test_exact_pr_binding_ignores_already_integrated_candidate_paths(
    github: FakeGitHub,
) -> None:
    """A prior squash from the branch must not poison the next settlement."""

    merge_paths = ("M\tsrc/app.py",)
    git = _advanced_base_git(
        paths={
            (BASE, CANDIDATE): CANDIDATE_PATHS,
            (PARENT, MERGE_SHA): merge_paths,
        }
    )
    executor = IntegrationMerge(projects=PROJECTS, github=github, git=git)

    outcome = executor.prove_landed(
        "demo",
        candidate_sha=CANDIDATE,
        candidate_branch="feature/eng-9",
        pr_number=14,
        merge_sha=MERGE_SHA,
        base_sha=BASE,
        exact_pr_binding=True,
    )

    assert outcome.relation == "exact_pr_binding"
    assert outcome.changed_paths == merge_paths


def test_patch_equivalence_rejects_tree_mismatch(
    github: FakeGitHub,
) -> None:
    """Same changed paths, but applying the reviewed candidate delta to
    the merge parent does not reproduce the merge's own tree: one changed
    hunk, or two identical repeated blocks changed at different
    occurrences -- either way, the applied tree cannot match."""

    git = _advanced_base_git(
        applied_trees={(BASE, CANDIDATE, PARENT): "9" * 40},
    )
    executor = IntegrationMerge(projects=PROJECTS, github=github, git=git)
    with pytest.raises(
        ReconciliationRequired, match="does not reproduce the merge tree"
    ):
        executor.prove_landed(
            "demo",
            candidate_sha=CANDIDATE,
            candidate_branch="feature/eng-9",
            pr_number=14,
            merge_sha=MERGE_SHA,
            base_sha=BASE,
            exact_pr_binding=False,
        )


@pytest.mark.parametrize(
    "merge_paths",
    [
        ("A\tsrc/new.py", "A\tsrc/extra.py", "M\tsrc/app.py"),  # added path
        ("M\tsrc/app.py",),  # deleted path
        ("A\tsrc/new.py", "M\tsrc/app.py", "R100\told.py\tnew.py"),  # renamed path
    ],
    ids=["added", "deleted", "renamed"],
)
def test_patch_equivalence_rejects_changed_path_difference(
    github: FakeGitHub, merge_paths: tuple[str, ...]
) -> None:
    git = _advanced_base_git(
        paths={
            (BASE, CANDIDATE): CANDIDATE_PATHS,
            (PARENT, MERGE_SHA): merge_paths,
        }
    )
    executor = IntegrationMerge(projects=PROJECTS, github=github, git=git)
    with pytest.raises(ReconciliationRequired, match="changed paths differ"):
        executor.prove_landed(
            "demo",
            candidate_sha=CANDIDATE,
            candidate_branch="feature/eng-9",
            pr_number=14,
            merge_sha=MERGE_SHA,
            base_sha=BASE,
            exact_pr_binding=False,
        )
    assert all(call[0] != "apply_to_tree" for call in git.calls)


def test_patch_equivalence_rejects_base_not_ancestor_of_parent(
    github: FakeGitHub,
) -> None:
    git = _advanced_base_git(
        ancestor={
            (MERGE_SHA, "origin/main"): True,
            (CANDIDATE, MERGE_SHA): False,
            (BASE, PARENT): False,
        }
    )
    executor = IntegrationMerge(projects=PROJECTS, github=github, git=git)
    with pytest.raises(ReconciliationRequired, match="candidate base is not reachable"):
        executor.prove_landed(
            "demo",
            candidate_sha=CANDIDATE,
            candidate_branch="feature/eng-9",
            pr_number=14,
            merge_sha=MERGE_SHA,
            base_sha=BASE,
            exact_pr_binding=False,
        )
    assert all(call[0] not in ("changed_paths", "apply_to_tree") for call in git.calls)


def test_patch_equivalence_not_attempted_without_base_sha(
    github: FakeGitHub,
) -> None:
    """base_sha None preserves today's unrelated-merge behaviour exactly."""

    git = _advanced_base_git()
    executor = IntegrationMerge(projects=PROJECTS, github=github, git=git)
    with pytest.raises(ReconciliationRequired, match="unrelated"):
        executor.prove_landed(
            "demo",
            candidate_sha=CANDIDATE,
            candidate_branch="feature/eng-9",
            pr_number=14,
            merge_sha=MERGE_SHA,
        )
    assert all(
        call[0] not in ("first_parent", "changed_paths", "apply_to_tree")
        for call in git.calls
    )


def test_merge_method_merge_never_tries_patch_equivalence(
    github: FakeGitHub,
) -> None:
    git = _advanced_base_git()
    executor = IntegrationMerge(projects=PROJECTS, github=github, git=git)
    with pytest.raises(ReconciliationRequired, match="ancestry"):
        executor.prove_landed(
            "demo",
            candidate_sha=CANDIDATE,
            candidate_branch="feature/eng-9",
            pr_number=14,
            merge_sha=MERGE_SHA,
            merge_method="merge",
            base_sha=BASE,
        )
    assert all(
        call[0] not in ("first_parent", "changed_paths", "apply_to_tree")
        for call in git.calls
    )


@pytest.mark.parametrize(
    "error_field",
    ["first_parent_error", "changed_paths_error", "apply_to_tree_error"],
)
def test_git_error_in_patch_equivalence_primitive_requires_reconciliation(
    github: FakeGitHub, error_field: str
) -> None:
    git = _advanced_base_git(**{error_field: GitError("git invocation failed")})
    executor = IntegrationMerge(projects=PROJECTS, github=github, git=git)
    with pytest.raises(ReconciliationRequired, match="merge ancestry proof failed"):
        executor.prove_landed(
            "demo",
            candidate_sha=CANDIDATE,
            candidate_branch="feature/eng-9",
            pr_number=14,
            merge_sha=MERGE_SHA,
            base_sha=BASE,
            exact_pr_binding=False,
        )


def test_existing_relations_win_before_patch_equivalence_is_tried(
    github: FakeGitHub, git: FakeGit
) -> None:
    """The three existing proofs pre-empt the fourth even when a base is
    supplied: candidate_reachable here, with no first_parent/patch calls."""

    executor = IntegrationMerge(projects=PROJECTS, github=github, git=git)
    outcome = executor.prove_landed(
        "demo",
        candidate_sha=CANDIDATE,
        candidate_branch="feature/eng-9",
        pr_number=14,
        merge_sha=MERGE_SHA,
        base_sha=BASE,
    )
    assert outcome.relation == "candidate_reachable"
    assert outcome.base_sha is None
    assert all(
        call[0] not in ("first_parent", "changed_paths", "apply_to_tree")
        for call in git.calls
    )


def candidate_manifest(**overrides: Any) -> CandidateManifest:
    arguments: dict[str, Any] = {
        "manifest_version": MANIFEST_VERSION,
        "event_id": "evt-1",
        "status": "FABLE_READY",
        "candidate_sha": CANDIDATE,
        "base_sha": BASE,
        "branch": "feature/eng-9",
        "linear_issues": ("ENG-9",),
        "changed_files": ("src/app.py",),
        "verification": (("uv run pytest -q", "passed"),),
        "blockers": (),
        "created_at": "2026-08-28T00:00:00+00:00",
    }
    arguments.update(overrides)
    return CandidateManifest(**arguments)


@pytest.fixture
def gate(github: FakeGitHub) -> GitHubIntakeGate:
    return GitHubIntakeGate(
        projects=PROJECTS,
        github=github,
        harness_opened=every_pull_request_harness_opened,
    )


def test_gate_admits_single_matching_open_pull(
    gate: GitHubIntakeGate, github: FakeGitHub
) -> None:
    github.open_pulls = (open_summary(),)
    github.full_pulls = {14: open_pull()}
    gate.validate("demo", candidate_manifest())
    assert github.list_calls == [(REPOSITORY, "main")]
    assert github.get_calls == [(REPOSITORY, 14)]
    assert github.merge_calls == []


def test_gate_admits_a_clean_zero_pull_candidate(
    gate: GitHubIntakeGate, github: FakeGitHub
) -> None:
    """INFRA-202: Sol owns the sole PR, so a candidate pushed with no open
    pull request is admissible on the freeze gate's proof alone."""

    github.open_pulls = ()
    gate.validate("demo", candidate_manifest())
    assert github.list_calls == [(REPOSITORY, "main")]
    assert github.get_calls == []
    assert github.merge_calls == []


def test_gate_rejects_second_pull_toward_integration(
    gate: GitHubIntakeGate, github: FakeGitHub
) -> None:
    github.open_pulls = (
        open_summary(),
        open_summary(number=15, head_ref="feature/x"),
    )
    with pytest.raises(CandidateRejected, match="at most one open pull request"):
        gate.validate("demo", candidate_manifest())
    assert github.get_calls == []


def test_gate_rereads_full_pull_before_eligibility(
    gate: GitHubIntakeGate, github: FakeGitHub
) -> None:
    """A matching list summary is never enough: the full PR decides."""

    github.open_pulls = (open_summary(),)
    github.full_pulls = {14: open_pull(head_sha="9" * 40)}
    with pytest.raises(CandidateRejected, match="head"):
        gate.validate("demo", candidate_manifest())
    assert github.get_calls == [(REPOSITORY, 14)]


def test_gate_rejects_full_pull_no_longer_open(
    gate: GitHubIntakeGate, github: FakeGitHub
) -> None:
    github.open_pulls = (open_summary(),)
    github.full_pulls = {
        14: open_pull(state="closed", merged=True, merge_commit_sha=MERGE_SHA)
    }
    with pytest.raises(CandidateRejected, match="open"):
        gate.validate("demo", candidate_manifest())


def test_gate_rejects_stale_candidate_head(
    gate: GitHubIntakeGate, github: FakeGitHub
) -> None:
    github.open_pulls = (open_summary(head_sha="9" * 40),)
    github.full_pulls = {14: open_pull(head_sha="9" * 40)}
    with pytest.raises(CandidateRejected, match="head"):
        gate.validate("demo", candidate_manifest())


def test_gate_rejects_branch_mismatch(
    gate: GitHubIntakeGate, github: FakeGitHub
) -> None:
    github.open_pulls = (open_summary(head_ref="feature/other"),)
    github.full_pulls = {14: open_pull(head_ref="feature/other")}
    with pytest.raises(CandidateRejected, match="branch"):
        gate.validate("demo", candidate_manifest())


def test_gate_rejects_draft_pull(
    gate: GitHubIntakeGate, github: FakeGitHub
) -> None:
    github.open_pulls = (open_summary(),)
    github.full_pulls = {14: open_pull(draft=True)}
    with pytest.raises(CandidateRejected, match="draft"):
        gate.validate("demo", candidate_manifest())


def test_gate_admits_only_cleanly_mergeable_true(
    gate: GitHubIntakeGate, github: FakeGitHub
) -> None:
    github.open_pulls = (open_summary(),)
    github.full_pulls = {14: open_pull(mergeable=True)}
    gate.validate("demo", candidate_manifest())


def test_gate_rejects_unmergeable_full_pull(
    gate: GitHubIntakeGate, github: FakeGitHub
) -> None:
    github.open_pulls = (open_summary(),)
    github.full_pulls = {14: open_pull(mergeable=False)}
    with pytest.raises(CandidateRejected, match="mergeable"):
        gate.validate("demo", candidate_manifest())


def test_gate_rejects_unknown_mergeability(
    gate: GitHubIntakeGate, github: FakeGitHub
) -> None:
    """GitHub still computing mergeability is unknown, not eligible."""

    github.open_pulls = (open_summary(),)
    github.full_pulls = {14: open_pull(mergeable=None)}
    with pytest.raises(CandidateRejected, match="mergeable"):
        gate.validate("demo", candidate_manifest())


def test_gate_rejects_fork_head_repository(
    gate: GitHubIntakeGate, github: FakeGitHub
) -> None:
    github.open_pulls = (open_summary(),)
    github.full_pulls = {14: open_pull(head_repository="fork/demo")}
    with pytest.raises(CandidateRejected, match="repository"):
        gate.validate("demo", candidate_manifest())


def test_gate_fails_closed_when_full_read_fails(
    gate: GitHubIntakeGate, github: FakeGitHub
) -> None:
    github.open_pulls = (open_summary(),)
    github.full_pulls = {}
    with pytest.raises(CandidateRejected, match="pull request"):
        gate.validate("demo", candidate_manifest())


def test_gate_rejects_unknown_project(gate: GitHubIntakeGate) -> None:
    with pytest.raises(CandidateRejected, match="project"):
        gate.validate("ghost", candidate_manifest())


# --- INFRA-288: aggregate-PR stacking ---------------------------------------

AGGREGATE_BRANCH = "feature/1ALL-3276"
STACK_CANDIDATE = "6" * 40
STACK_BASE = "7" * 40
COMBINED_HEAD = "8" * 40


def _open_database(tmp_path: Path) -> Database:
    return Database.open(tmp_path / "state.db")


def _insert_review(
    database: Database,
    *,
    review_id: str = "review:demo:evt-stack",
    issue_id: str = "ENG-9",
    event_id: str = "evt-stack",
    branch: str = "feature/dscr-3148",
    pr_number: int = 0,
    reviewed_sha: str = STACK_CANDIDATE,
    state: str = "approved",
    merge_sha: str | None = None,
    base_sha: str | None = STACK_BASE,
    stack_state: str | None = None,
    aggregate_pr_number: int | None = None,
    aggregate_revision: int | None = None,
    repository: str = REPOSITORY,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviews(review_id, project_key, issue_id, "
            "event_id, repository, branch, pr_number, reviewed_sha, "
            "state, merge_sha, reason, projection_json, created_at, "
            "updated_at, stack_state, aggregate_pr_number, "
            "aggregate_revision) VALUES (?, 'demo', ?, ?, ?, ?, ?, ?, ?, "
            "?, NULL, NULL, '2026-09-10T00:00:00+00:00', "
            "'2026-09-10T00:00:00+00:00', ?, ?, ?)",
            (
                review_id,
                issue_id,
                event_id,
                repository,
                branch,
                pr_number,
                reviewed_sha,
                state,
                merge_sha,
                stack_state,
                aggregate_pr_number,
                aggregate_revision,
            ),
        )
        if base_sha is not None:
            # INFRA-288: ``AggregatePrCoordinator.stack``'s rebase-
            # equivalence proof looks up the candidate's own recorded
            # base directly from ``merge_settlements`` (settlement_id ==
            # review_id) -- exactly the row ``ReviewService.
            # record_verdict_in`` records alongside every approved
            # review in production.
            connection.execute(
                "INSERT INTO merge_settlements(settlement_id, project_key, "
                "issue_id, event_id, repository, branch, pr_number, "
                "base_sha, candidate_sha, thread_id, thread_generation, "
                "manifest_version, path, state, created_at, updated_at) "
                "VALUES (?, 'demo', ?, ?, ?, ?, ?, ?, ?, 'thr', 1, 1, "
                "'guarded', 'recorded', "
                "'2026-09-10T00:00:00+00:00', '2026-09-10T00:00:00+00:00')",
                (
                    review_id,
                    issue_id,
                    event_id,
                    REPOSITORY,
                    branch,
                    pr_number,
                    base_sha,
                    reviewed_sha,
                ),
            )


@pytest.fixture
def stack_git() -> FakeGit:
    return FakeGit(
        ancestor={
            (STACK_BASE, MERGE_SHA): False,
            (STACK_BASE, "main"): True,
            (STACK_CANDIDATE, COMBINED_HEAD): True,
            # Sol correction b0507ba1 packet 3: every publication is
            # CUMULATIVE -- the tracked prior aggregate head must be
            # preserved by the proposed combined head.
            (CANDIDATE, COMBINED_HEAD): True,
            # Sol correction 18c2b69e packet 1: a CORRECTED founding
            # candidate must be cumulative over the tracked head (and
            # over every stacked member's recorded combined head) too.
            (CANDIDATE, CORRECTED_FOUNDER): True,
            (COMBINED_HEAD, CORRECTED_FOUNDER): True,
        },
        trees={STACK_CANDIDATE: TREE, COMBINED_HEAD: TREE},
    )


def test_gate_admits_stack_member_when_base_is_ancestor(
    tmp_path: Path, github: FakeGitHub, stack_git: FakeGit
) -> None:
    database = _open_database(tmp_path)
    try:
        AggregatePrCoordinator(
            projects=PROJECTS, github=github, git=stack_git, database=database
        )
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO aggregate_pull_requests(project_key, "
                "repository, pr_number, branch, base_branch, head_sha, "
                "revision, designated_at, designated_by, state, "
                "updated_at) VALUES ('demo', ?, 14, ?, 'main', ?, 1, "
                "'2026-09-10T00:00:00+00:00', 'operator', 'accepting', "
                "'2026-09-10T00:00:00+00:00')",
                (REPOSITORY, "feature/eng-9", MERGE_SHA),
            )
        gate = GitHubIntakeGate(
            projects=PROJECTS, github=github, database=database, git=stack_git
        )
        github.open_pulls = (open_summary(head_sha=MERGE_SHA),)
        github.full_pulls = {14: open_pull(head_sha=MERGE_SHA)}
        manifest = candidate_manifest(
            candidate_sha=STACK_CANDIDATE,
            base_sha=STACK_BASE,
            branch="feature/dscr-3148",
        )
        gate.validate("demo", manifest)
    finally:
        database.close()


def test_gate_raises_stack_base_unproven_when_ancestry_fails(
    tmp_path: Path, github: FakeGitHub
) -> None:
    database = _open_database(tmp_path)
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO aggregate_pull_requests(project_key, "
                "repository, pr_number, branch, base_branch, head_sha, "
                "revision, designated_at, designated_by, state, "
                "updated_at) VALUES ('demo', ?, 14, ?, 'main', ?, 1, "
                "'2026-09-10T00:00:00+00:00', 'operator', 'accepting', "
                "'2026-09-10T00:00:00+00:00')",
                (REPOSITORY, "feature/eng-9", MERGE_SHA),
            )
        unproven_git = FakeGit(
            ancestor={
                (STACK_BASE, MERGE_SHA): False,
                (STACK_BASE, "main"): False,
            }
        )
        gate = GitHubIntakeGate(
            projects=PROJECTS, github=github, database=database, git=unproven_git
        )
        github.open_pulls = (open_summary(head_sha=MERGE_SHA),)
        github.full_pulls = {14: open_pull(head_sha=MERGE_SHA)}
        manifest = candidate_manifest(
            candidate_sha=STACK_CANDIDATE,
            base_sha=STACK_BASE,
            branch="feature/dscr-3148",
        )
        with pytest.raises(StackBaseUnproven):
            gate.validate("demo", manifest)
    finally:
        database.close()


def test_gate_without_git_port_refuses_stack_admission(
    tmp_path: Path, github: FakeGitHub
) -> None:
    """No ancestry verifier wired: a stack candidate is never silently
    admitted -- it fails closed with the typed, self-resolving outcome."""

    database = _open_database(tmp_path)
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO aggregate_pull_requests(project_key, "
                "repository, pr_number, branch, base_branch, head_sha, "
                "revision, designated_at, designated_by, state, "
                "updated_at) VALUES ('demo', ?, 14, ?, 'main', ?, 1, "
                "'2026-09-10T00:00:00+00:00', 'operator', 'accepting', "
                "'2026-09-10T00:00:00+00:00')",
                (REPOSITORY, "feature/eng-9", MERGE_SHA),
            )
        gate = GitHubIntakeGate(projects=PROJECTS, github=github, database=database)
        github.open_pulls = (open_summary(head_sha=MERGE_SHA),)
        github.full_pulls = {14: open_pull(head_sha=MERGE_SHA)}
        manifest = candidate_manifest(
            candidate_sha=STACK_CANDIDATE,
            base_sha=STACK_BASE,
            branch="feature/dscr-3148",
        )
        with pytest.raises(StackBaseUnproven):
            gate.validate("demo", manifest)
    finally:
        database.close()


def test_gate_without_database_keeps_legacy_occupied_behavior(
    github: FakeGitHub,
) -> None:
    """No knowledge of aggregate PRs at all: byte-for-byte prior behavior."""

    gate = GitHubIntakeGate(
        projects=PROJECTS,
        github=github,
        harness_opened=every_pull_request_harness_opened,
    )
    github.open_pulls = (open_summary(head_ref="feature/other"),)
    github.full_pulls = {14: open_pull(head_ref="feature/other")}
    from hermes_orchestrator.review_intake import OpenPullRequestOccupied

    with pytest.raises(OpenPullRequestOccupied):
        gate.validate("demo", candidate_manifest())


# --- INFRA-372: queue admission vs. INTEGRATION branch compatibility -------
#
# ``validate_enqueue`` is the narrower QUEUE ADMISSION boundary
# ``CandidateEmitter._intake`` calls at candidate submit. It must reuse
# every structural, genuinely-blocking check ``validate`` runs (at most
# one open pull request; a candidate's own-PR identity when it has one),
# but it must NEVER re-prove the full aggregate stack-member identity and
# base-ancestry ``validate``/``_validate_stack_member`` proves at
# INTEGRATION -- that is exactly what stranded 1ALL-3281, 1ALL-3387 and
# 1ALL-3355 behind PR2's aggregate #3629.


def _insert_aggregate(
    database: Database,
    *,
    pr_number: int = 14,
    branch: str = "feature/eng-9",
    head_sha: str = CANDIDATE,
    state: str = "accepting",
    repository: str = REPOSITORY,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO aggregate_pull_requests(project_key, repository, "
            "pr_number, branch, base_branch, head_sha, revision, "
            "designated_at, designated_by, state, updated_at) VALUES "
            "('demo', ?, ?, ?, 'main', ?, 1, '2026-09-10T00:00:00+00:00', "
            "'operator', ?, '2026-09-10T00:00:00+00:00')",
            (repository, pr_number, branch, head_sha, state),
        )


@pytest.mark.parametrize("state", ["accepting", "finalizing", "settling"])
def test_enqueue_admits_a_branch_mismatched_stack_candidate_while_live(
    tmp_path: Path, github: FakeGitHub, state: str
) -> None:
    """INFRA-372: the exact incident. 1ALL-3281/1ALL-3387/1ALL-3355 each
    submitted from their own branch while PR2's aggregate is open on
    ``feature/eng-9`` must be durably enqueued -- never refused -- whether
    the aggregate is currently 'accepting' new members or mid-publication
    ('finalizing'/'settling'). No git ancestry verifier is wired at all,
    proving this boundary never runs the base-ancestry probe that belongs
    at INTEGRATION."""

    database = _open_database(tmp_path)
    try:
        _insert_aggregate(database, state=state)
        gate = GitHubIntakeGate(projects=PROJECTS, github=github, database=database)
        github.open_pulls = (open_summary(),)
        github.full_pulls = {14: open_pull()}
        for issue_id, branch, candidate_sha in (
            ("1ALL-3281", "fable-ready-1all-3281", "b" * 40),
            ("1ALL-3387", "fable-ready-1all-3387", "c" * 40),
            ("1ALL-3355", "fable-ready-1all-3355", "d" * 40),
        ):
            manifest = candidate_manifest(
                event_id=f"evt-{issue_id}",
                linear_issues=(issue_id,),
                branch=branch,
                candidate_sha=candidate_sha,
                base_sha="9" * 40,
            )
            assert gate.validate_enqueue("demo", manifest) is None
        assert github.get_calls == [(REPOSITORY, 14)] * 3
    finally:
        database.close()


def test_enqueue_queues_a_branch_mismatch_with_no_live_aggregate(
    tmp_path: Path, github: FakeGitHub
) -> None:
    """INFRA-404: no aggregate designation names the open pull request --
    the slot is occupied by an unrelated candidate. That is a fact about
    the SLOT, so QUEUE ADMISSION returns a typed wait naming the
    occupying pull request (never raises); INTEGRATION (``validate``)
    still raises ``OpenPullRequestOccupied`` unweakened."""

    from hermes_orchestrator.review_intake import (
        ENQUEUE_WAIT_OPEN_PULL_REQUEST,
        EnqueueWait,
        OpenPullRequestOccupied,
    )

    database = _open_database(tmp_path)
    try:
        gate = GitHubIntakeGate(projects=PROJECTS, github=github, database=database)
        github.open_pulls = (open_summary(head_ref="feature/other"),)
        _ours(database, github.open_pulls)
        github.full_pulls = {14: open_pull(head_ref="feature/other")}

        waited = gate.validate_enqueue("demo", candidate_manifest())

        assert waited == EnqueueWait(
            code=ENQUEUE_WAIT_OPEN_PULL_REQUEST,
            detail="pull request slot occupied by #14 (feature/other)",
            pr_number=14,
        )
        assert waited.intake == "queued_open_pull_request"
        with pytest.raises(OpenPullRequestOccupied) as occupied:
            gate.validate("demo", candidate_manifest())
        assert occupied.value.pr_number == 14
    finally:
        database.close()


def test_enqueue_queues_a_branch_mismatch_against_a_closed_aggregate(
    tmp_path: Path, github: FakeGitHub
) -> None:
    """A CLOSED (terminal) aggregate row for this exact pull request is
    not live -- it can never accept a new member -- so this is the same
    occupied-slot wait as no aggregate at all (INFRA-404: queued)."""

    from hermes_orchestrator.review_intake import EnqueueWait

    database = _open_database(tmp_path)
    try:
        _insert_aggregate(database, state="closed")
        gate = GitHubIntakeGate(projects=PROJECTS, github=github, database=database)
        github.open_pulls = (open_summary(),)
        github.full_pulls = {14: open_pull()}

        waited = gate.validate_enqueue(
            "demo", candidate_manifest(branch="feature/dscr-3148")
        )

        assert isinstance(waited, EnqueueWait)
        assert waited.intake == "queued_open_pull_request"
        assert waited.pr_number == 14
    finally:
        database.close()


def test_enqueue_without_database_queues_an_occupied_slot(
    github: FakeGitHub,
) -> None:
    """No knowledge of aggregate PRs at all: ``validate`` keeps raising
    (:func:`test_gate_without_database_keeps_legacy_occupied_behavior`);
    enqueue returns the INFRA-404 wait."""

    from hermes_orchestrator.review_intake import EnqueueWait

    gate = GitHubIntakeGate(
        projects=PROJECTS,
        github=github,
        harness_opened=every_pull_request_harness_opened,
    )
    github.open_pulls = (open_summary(head_ref="feature/other"),)
    github.full_pulls = {14: open_pull(head_ref="feature/other")}

    waited = gate.validate_enqueue("demo", candidate_manifest())

    assert isinstance(waited, EnqueueWait)
    assert waited.pr_number == 14


def test_enqueue_queues_uncomputed_mergeability_of_the_own_pull_request(
    tmp_path: Path, github: FakeGitHub
) -> None:
    """INFRA-404: mergeability is an INTEGRATION-time fact. GitHub's
    recompute window right after a push queues the candidate at enqueue
    (typed wait naming its own pull request); ``validate`` still raises
    ``PullRequestMergeabilityUnknown``."""

    from hermes_orchestrator.review_intake import (
        ENQUEUE_WAIT_MERGEABILITY_UNKNOWN,
        EnqueueWait,
        PullRequestMergeabilityUnknown,
    )

    database = _open_database(tmp_path)
    try:
        gate = GitHubIntakeGate(projects=PROJECTS, github=github, database=database)
        github.open_pulls = (open_summary(),)
        _ours(database, github.open_pulls)
        github.full_pulls = {14: open_pull(mergeable=None)}

        waited = gate.validate_enqueue("demo", candidate_manifest())

        assert isinstance(waited, EnqueueWait)
        assert waited.code == ENQUEUE_WAIT_MERGEABILITY_UNKNOWN
        assert waited.intake == "queued_mergeability_unknown"
        assert waited.pr_number == 14
        with pytest.raises(PullRequestMergeabilityUnknown):
            gate.validate("demo", candidate_manifest())
    finally:
        database.close()


def test_enqueue_refuses_a_structural_own_pull_defect_before_the_mergeability_wait(
    tmp_path: Path, github: FakeGitHub
) -> None:
    """INFRA-404: the uncomputed-mergeability wait is decided LAST. A
    foreign-repository pull request whose mergeability is also
    uncomputed is the structural refusal, never a queued wait; a COMPUTED
    conflict stays a refusal too."""

    database = _open_database(tmp_path)
    try:
        gate = GitHubIntakeGate(projects=PROJECTS, github=github, database=database)
        github.open_pulls = (open_summary(),)
        _ours(database, github.open_pulls)
        github.full_pulls = {
            14: open_pull(mergeable=None, head_repository="fork/demo")
        }
        with pytest.raises(CandidateRejected, match="repository does not match"):
            gate.validate_enqueue("demo", candidate_manifest())
        github.full_pulls = {14: open_pull(mergeable=False)}
        with pytest.raises(CandidateRejected, match="not proven cleanly mergeable"):
            gate.validate_enqueue("demo", candidate_manifest())
    finally:
        database.close()


def test_two_open_pull_requests_refuse_integration_and_queue_at_enqueue(
    tmp_path: Path, github: FakeGitHub
) -> None:
    """Case 4 (INFRA-372), corrected by INFRA-404: two open pull requests
    toward the integration branch still refuse INTEGRATION; at enqueue
    they are the same slot wait as one (the submitter is innocent)."""

    database = _open_database(tmp_path)
    try:
        _insert_aggregate(database, state="accepting")
        gate = GitHubIntakeGate(projects=PROJECTS, github=github, database=database)
        github.open_pulls = (
            open_summary(),
            open_summary(number=15, head_ref="feature/x"),
        )
        _ours(database, github.open_pulls)
        with pytest.raises(CandidateRejected, match="at most one open pull request"):
            gate.validate("demo", candidate_manifest())
        waited = gate.validate_enqueue("demo", candidate_manifest())
        assert isinstance(waited, EnqueueWait)
        assert waited.intake == "queued_open_pull_request"
        assert github.get_calls == []
    finally:
        database.close()


def _all_rows(database: Database) -> dict[str, list[tuple[Any, ...]]]:
    """Every row of every table -- the whole-database zero-write proof."""

    tables = [
        str(row[0])
        for row in database.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    ]
    return {
        table: [
            tuple(row)
            for row in database.execute(f"SELECT * FROM {table}").fetchall()
        ]
        for table in tables
    }


def test_a_second_open_pull_request_queues_the_submitter_and_refuses_integration(
    tmp_path: Path, github: FakeGitHub
) -> None:
    """INFRA-404: a stray second pull request is a fact about the SLOT.
    QUEUE ADMISSION queues the innocent submitter (the same wait as one
    occupied slot) and names the stray pull request -- INFRA-532: a
    second Harness-opened one, never anyone else's -- for ONE coordinator
    action; INTEGRATION still refuses to approve or merge anything while
    two are open. Zero writes at either boundary."""

    database = _open_database(tmp_path)
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO candidate_pull_requests(publication_id, "
                "project_key, repository, head_ref, head_sha, base_ref, "
                "first_event_id, state, pr_number, request_json, created_at, "
                "updated_at) VALUES ('pub-14', 'demo', ?, 'feature/eng-9', ?, "
                "'main', 'evt-14', 'published', 14, '{}', "
                "'2026-09-20T00:00:00+00:00', '2026-09-20T00:00:00+00:00')",
                (REPOSITORY, CANDIDATE),
            )
        gate = GitHubIntakeGate(projects=PROJECTS, github=github, database=database)
        github.open_pulls = (
            open_summary(),
            open_summary(number=15, head_ref="builder/rogue", head_sha="7" * 40),
        )
        _ours(database, github.open_pulls)
        before = _all_rows(database)
        submitter = candidate_manifest(branch="feature/eng-10", candidate_sha="b" * 40)

        waited = gate.validate_enqueue("demo", submitter)

        assert isinstance(waited, EnqueueWait)
        assert waited.intake == "queued_open_pull_request"
        assert waited.stray_pr_numbers == (15,)
        assert "2 pull requests are open (#14, #15)" in waited.detail
        assert "gh pr close 15" in waited.detail

        with pytest.raises(CandidateRejected) as refused:
            gate.validate("demo", submitter)
        assert "found 2 (#14, #15)" in str(refused.value)
        assert "gh pr close" in str(refused.value)

        assert github.get_calls == []
        assert _all_rows(database) == before
    finally:
        database.close()


def test_enqueue_still_proves_the_candidates_own_pull_request_identity(
    tmp_path: Path, github: FakeGitHub
) -> None:
    """A candidate that already IS the open pull request's own branch is
    still fully proven at enqueue -- a stale head is a genuine defect,
    not a queueable wait."""

    database = _open_database(tmp_path)
    try:
        gate = GitHubIntakeGate(projects=PROJECTS, github=github, database=database)
        github.open_pulls = (open_summary(head_sha="9" * 40),)
        _ours(database, github.open_pulls)
        github.full_pulls = {14: open_pull(head_sha="9" * 40)}
        with pytest.raises(CandidateRejected, match="head"):
            gate.validate_enqueue("demo", candidate_manifest())
    finally:
        database.close()


def test_enqueue_admits_the_clean_own_pull_request_exactly_like_validate(
    tmp_path: Path, github: FakeGitHub
) -> None:
    database = _open_database(tmp_path)
    try:
        gate = GitHubIntakeGate(projects=PROJECTS, github=github, database=database)
        github.open_pulls = (open_summary(),)
        github.full_pulls = {14: open_pull()}
        assert gate.validate_enqueue("demo", candidate_manifest()) is None
    finally:
        database.close()


def test_enqueue_never_returns_a_stack_admission_binding(
    tmp_path: Path, github: FakeGitHub, stack_git: FakeGit
) -> None:
    """Even with a git port wired and full stack eligibility proven for
    ``validate``, ``validate_enqueue`` never produces a binding: enqueue
    proves eligibility to WAIT, never membership. The binding is only
    ever produced later, at INTEGRATION, by ``validate``."""

    database = _open_database(tmp_path)
    try:
        _insert_aggregate(database, head_sha=MERGE_SHA)
        github.open_pulls = (open_summary(head_sha=MERGE_SHA),)
        github.full_pulls = {14: open_pull(head_sha=MERGE_SHA)}
        manifest = candidate_manifest(
            candidate_sha=STACK_CANDIDATE,
            base_sha=STACK_BASE,
            branch="feature/dscr-3148",
        )
        enqueue_gate = GitHubIntakeGate(
            projects=PROJECTS, github=github, database=database
        )
        assert enqueue_gate.validate_enqueue("demo", manifest) is None
        assert enqueue_gate._git is None  # never wired for enqueue in production

        integration_gate = GitHubIntakeGate(
            projects=PROJECTS, github=github, database=database, git=stack_git
        )
        binding = integration_gate.validate("demo", manifest)
        assert binding is not None
        assert binding.aggregate_pr_number == 14
    finally:
        database.close()


@pytest.fixture
def coordinator(github: FakeGitHub, stack_git: FakeGit, tmp_path: Path) -> Any:
    database = _open_database(tmp_path)
    yield AggregatePrCoordinator(
        projects=PROJECTS, github=github, git=stack_git, database=database
    ), database
    database.close()


FOUNDING_REVIEW = "review:demo:evt-founding"


def _insert_founding_review(
    database: Database,
    *,
    pr_number: int = 14,
    review_id: str = FOUNDING_REVIEW,
    state: str = "approved",
    branch: str = "feature/eng-9",
    reviewed_sha: str = CANDIDATE,
    repository: str = REPOSITORY,
    issue_id: str = "ENG-1",
    event_id: str = "evt-founding",
) -> None:
    """The aggregate PR's OWN candidate review (``stack_state`` NULL).

    Sol correction 23a25779 packet 1: ``designate`` binds this review as
    the pull request's founding identity, and only a merge driven by it
    may substitute the tracked combined head.
    """

    _insert_review(
        database,
        review_id=review_id,
        issue_id=issue_id,
        event_id=event_id,
        branch=branch,
        pr_number=pr_number,
        reviewed_sha=reviewed_sha,
        state=state,
        base_sha=BASE,
        repository=repository,
    )


def _designated(agg: Any, database: Database, github: FakeGitHub) -> Any:
    github.full_pulls = {14: open_pull()}
    _insert_founding_review(database)
    return agg.designate("demo", 14, by="sol")


def _admitted_member(
    database: Database, *, designation_revision: int = 1, **overrides: Any
) -> None:
    """A review carrying the exact admission binding packet 2 requires."""

    overrides.setdefault("stack_state", "pending")
    overrides.setdefault("aggregate_pr_number", 14)
    overrides.setdefault("aggregate_revision", designation_revision)
    _insert_review(database, **overrides)


def _reviews_snapshot(database: Database) -> list[dict[str, Any]]:
    """Every review row, whole, for a zero-write proof (INFRA-445)."""

    return [
        dict(row)
        for row in database.execute(
            "SELECT * FROM reviews ORDER BY review_id"
        ).fetchall()
    ]


def _publish(
    agg: Any,
    github: FakeGitHub,
    *,
    candidate_sha: str = STACK_CANDIDATE,
    combined_head_sha: str = COMBINED_HEAD,
    expected_revision: int = 1,
    renewed_review_id: str | None = None,
) -> Any:
    """prepare -> push -> stack, the only supported publication order."""

    agg.prepare(
        "demo",
        pr_number=14,
        candidate_sha=candidate_sha,
        combined_head_sha=combined_head_sha,
        expected_revision=expected_revision,
        renewed_review_id=renewed_review_id,
    )
    github.full_pulls[14] = open_pull(head_sha=combined_head_sha)
    return agg.stack(
        "demo",
        pr_number=14,
        candidate_sha=candidate_sha,
        combined_head_sha=combined_head_sha,
    )


def test_designate_records_the_open_pull_request(
    coordinator: Any, github: FakeGitHub
) -> None:
    agg, database = coordinator
    row = _designated(agg, database, github)
    assert row.project_key == "demo"
    assert row.pr_number == 14
    assert row.branch == "feature/eng-9"
    assert row.base_branch == "main"
    # Sol correction b0507ba1 packet 1: the designation enters the
    # ACCEPTING phase, in which members may be admitted and stacked and
    # the founding merge is fenced.
    assert row.state == "accepting"
    assert row.finalized_head_sha is None
    assert row.revision == 1
    assert row.designation_revision == 1
    assert row.founding_review_id == FOUNDING_REVIEW
    # Sol correction ad0a8238 packet 1: the founding CANDIDATE SHA is now
    # recorded always, not only when no review row exists yet, so the two
    # durable spellings of the founding identity can never disagree -- and
    # the founding review must itself have reviewed exactly this head.
    assert row.founding_candidate_sha == CANDIDATE
    assert row.intent_state == "none"


def test_designate_binds_the_founding_candidate_before_any_review_exists(
    coordinator: Any, github: FakeGitHub
) -> None:
    """Sol correction b0507ba1 packet 1: designation runs BEFORE the
    founding review row exists.

    The corrected protocol is designate -> members submit-review ->
    prepare/push/stack -> finalize -> the founder's merge, and the real
    ``MergerTurnService.submit_review`` path records the founding approval
    and drives its merge in ONE call, leaving no window in which a review
    exists but has not yet been driven. So the founding identity is bound
    here as the pull request's own live head; ``record_verdict_in`` fills
    the review id atomically when the review row appears.
    """

    agg, _database = coordinator
    github.full_pulls = {14: open_pull()}
    row = agg.designate("demo", 14, by="sol")
    assert row.state == "accepting"
    assert row.founding_review_id is None
    assert row.founding_candidate_sha == CANDIDATE


def test_designate_replay_binds_a_founding_review_recorded_since(
    coordinator: Any, github: FakeGitHub
) -> None:
    """A replay converges the founding identity without mutating anything
    else -- the one thing an otherwise no-op replay may still do."""

    agg, database = coordinator
    github.full_pulls = {14: open_pull()}
    first = agg.designate("demo", 14, by="sol")
    assert first.founding_review_id is None
    _insert_founding_review(database)
    second = agg.designate("demo", 14, by="sol")
    assert second.founding_review_id == FOUNDING_REVIEW
    assert second.revision == first.revision
    assert second.designation_revision == first.designation_revision
    assert second.head_sha == first.head_sha


def test_designate_refuses_an_ambiguous_founding_review(
    coordinator: Any, github: FakeGitHub
) -> None:
    agg, database = coordinator
    github.full_pulls = {14: open_pull()}
    _insert_founding_review(database)
    _insert_review(
        database,
        review_id="review:demo:evt-founding-2",
        issue_id="ENG-2",
        event_id="evt-founding-2",
        branch="feature/eng-9",
        pr_number=14,
        reviewed_sha=CANDIDATE,
        state="blocked",
        base_sha=None,
    )
    with pytest.raises(AggregatePrConflict, match="ambiguous"):
        agg.designate("demo", 14, by="sol")


def test_designate_refuses_a_closed_pull_request(
    coordinator: Any, github: FakeGitHub
) -> None:
    agg, _database = coordinator
    github.full_pulls = {14: open_pull(state="closed", merged=True)}
    with pytest.raises(AggregatePrConflict, match="not open"):
        agg.designate("demo", 14, by="sol")


def test_designate_refuses_a_foreign_base_branch(
    coordinator: Any, github: FakeGitHub
) -> None:
    agg, _database = coordinator
    github.full_pulls = {14: open_pull(base_ref="develop")}
    with pytest.raises(AggregatePrConflict, match="integration branch"):
        agg.designate("demo", 14, by="sol")


def test_designate_replay_is_idempotent(coordinator: Any, github: FakeGitHub) -> None:
    agg, database = coordinator
    first = _designated(agg, database, github)
    second = agg.designate("demo", 14, by="sol")
    assert second.revision == first.revision
    assert second.designation_revision == first.designation_revision
    assert second.head_sha == first.head_sha
    assert second.pr_number == 14


def test_designate_replay_refuses_an_out_of_band_head_move(
    coordinator: Any, github: FakeGitHub
) -> None:
    """Packet 3: a replay must never bless unrecorded head movement."""

    agg, database = coordinator
    first = _designated(agg, database, github)
    moved = "9" * 40
    github.full_pulls[14] = open_pull(head_sha=moved)
    with pytest.raises(AggregatePrHeadDrift, match="unrecorded head movement"):
        agg.designate("demo", 14, by="sol")
    after = agg.get("demo")
    assert after.head_sha == first.head_sha
    assert after.revision == first.revision
    assert after.designation_revision == first.designation_revision


def test_designate_refuses_a_different_pr_while_one_is_open(
    coordinator: Any, github: FakeGitHub
) -> None:
    agg, database = coordinator
    _designated(agg, database, github)
    github.full_pulls[15] = open_pull(number=15)
    with pytest.raises(AggregatePrConflict, match="already has a live"):
        agg.designate("demo", 15, by="sol")


def test_release_refuses_when_no_pr_is_designated(coordinator: Any) -> None:
    agg, _database = coordinator
    with pytest.raises(AggregatePrNotDesignated):
        agg.release("demo")


def test_release_refuses_while_a_candidate_is_stacked(
    coordinator: Any, github: FakeGitHub
) -> None:
    agg, database = coordinator
    _designated(agg, database, github)
    _admitted_member(database)
    _publish(agg, github)
    with pytest.raises(AggregatePrConflict, match="stacked"):
        agg.release("demo")


def test_release_succeeds_once_no_candidate_is_stacked(
    coordinator: Any, github: FakeGitHub
) -> None:
    agg, database = coordinator
    _designated(agg, database, github)
    agg.release("demo")
    released = agg.get("demo")
    assert released.state == "closed"
    # Packet 2: a release invalidates every binding taken under it.
    assert released.designation_revision == 2


# -- INFRA-445 slice D: the ``reviews.stack_state`` mirror leak ----------
#
# An approved member carries ``stack_state='pending'``, and three writers
# can retire that review WITHOUT touching the mirror:
# ``reviews.record_verdict_in``'s supersede statement (the reachable live
# defect -- a reworked member), ``reviews.rework_approved_unmerged_in``,
# and the ``qa_rejected`` transitions. The ONE writer that can advance
# ``'pending'`` to ``'stacked'`` (``merge._bound_member_review``) requires
# ``state='approved' AND merge_sha IS NULL``, so any other state carrying
# the mirror is an obligation NOTHING can ever discharge -- it blocked
# ``finalize`` and ``release`` for ever, with no clearing command.
#
# The residue counters therefore read ``reviews.state`` as an ALLOW-list:
# only an approved, unmerged member's review is a live obligation. Each
# row below is constructed directly, so the counter is pinned for every
# non-approved state rather than only the ones reachable today.


@pytest.mark.parametrize(
    "leaked_state", ["corrections_required", "superseded", "qa_rejected"]
)
def test_finalize_ignores_a_non_approved_stack_pending_mirror(
    coordinator: Any, github: FakeGitHub, leaked_state: str
) -> None:
    """INFRA-445 slice D: the strand, at ``finalize``.

    Before the reader was narrowed, a member approved into
    ``stack_state='pending'`` and then reworked left a
    ``state='superseded'`` row with the mirror intact, and ``finalize``
    refused ``AggregatePrNotFinalized`` on it for ever -- no command
    clears ``stack_state`` and nothing can stack a non-approved review.
    """

    agg, database = coordinator
    _designated(agg, database, github)
    _admitted_member(database, state=leaked_state)
    before = _reviews_snapshot(database)

    row = agg.finalize("demo", pr_number=14, expected_revision=1)

    assert row.state == "finalizing"
    assert row.finalized_head_sha == CANDIDATE
    # The exit is unblocked by the READER. No compensating write touches
    # the leaked mirror, so nothing has to be replayed or repaired.
    assert _reviews_snapshot(database) == before
    # Replay-safe: the caller's own committed transition stays a no-op.
    assert agg.finalize("demo", pr_number=14, expected_revision=2).state == (
        "finalizing"
    )
    assert _reviews_snapshot(database) == before


@pytest.mark.parametrize(
    "leaked_state", ["corrections_required", "superseded", "qa_rejected"]
)
def test_release_ignores_a_non_approved_stack_pending_mirror(
    coordinator: Any, github: FakeGitHub, leaked_state: str
) -> None:
    """INFRA-445 slice D: the same strand, at ``release``.

    ``release`` is deliberately not a recovery path for a LIVE member --
    but a reworked, rejected or superseded review is not a live member,
    and holding the designation open for it left the project with one
    open pull request it could never close.
    """

    agg, database = coordinator
    _designated(agg, database, github)
    _admitted_member(database, state=leaked_state)
    before = _reviews_snapshot(database)

    agg.release("demo")

    released = agg.get("demo")
    assert released.state == "closed"
    assert released.designation_revision == 2
    assert _reviews_snapshot(database) == before


def test_finalize_and_release_still_refuse_an_approved_pending_member(
    coordinator: Any, github: FakeGitHub
) -> None:
    """The fence that MUST survive the narrowing.

    An approved, unmerged member is the one row that can still be stacked,
    so it is still a live obligation of this designation: neither exit may
    step around it, and neither may write anything while refusing.
    """

    agg, database = coordinator
    _designated(agg, database, github)
    _admitted_member(database, state="approved")
    before = _reviews_snapshot(database)
    aggregate_before = _aggregate_row(database)

    with pytest.raises(AggregatePrNotFinalized, match="stack_state='pending'"):
        agg.finalize("demo", pr_number=14, expected_revision=1)
    with pytest.raises(AggregatePrConflict, match="stack_state='pending'"):
        agg.release("demo")

    assert _reviews_snapshot(database) == before
    assert _aggregate_row(database) == aggregate_before
    assert agg.get("demo").state == "accepting"


def test_a_merged_member_is_never_double_counted_by_the_narrowed_reader(
    coordinator: Any, github: FakeGitHub
) -> None:
    """``merge_sha IS NULL`` and ``state = 'approved'`` are independent.

    A member that has already merged carries ``state='merged'`` AND a
    ``merge_sha``; neither term alone may be relied on, so pin that the
    pair still excludes it exactly as before.
    """

    agg, database = coordinator
    _designated(agg, database, github)
    _admitted_member(
        database, state="merged", merge_sha=MERGE_SHA, stack_state="pending"
    )
    assert agg.finalize("demo", pr_number=14, expected_revision=1).state == (
        "finalizing"
    )


def test_stack_records_ancestor_incorporation(
    coordinator: Any, github: FakeGitHub
) -> None:
    agg, database = coordinator
    _designated(agg, database, github)
    _admitted_member(database)
    member = _publish(agg, github)
    assert member.incorporation_kind == "ancestor"
    assert member.position == 1
    assert member.state == "stacked"
    review_row = database.execute(
        "SELECT stack_state, aggregate_pr_number FROM reviews WHERE review_id = ?",
        ("review:demo:evt-stack",),
    ).fetchone()
    assert review_row["stack_state"] == "stacked"
    assert review_row["aggregate_pr_number"] == 14
    updated = agg.get("demo")
    assert updated.revision == 2
    assert updated.head_sha == COMBINED_HEAD
    assert updated.intent_state == "none"


def test_stack_replay_with_the_same_combined_head_is_a_no_op(
    coordinator: Any, github: FakeGitHub
) -> None:
    agg, database = coordinator
    _designated(agg, database, github)
    _admitted_member(database)
    first = _publish(agg, github)
    second = agg.stack(
        "demo",
        pr_number=14,
        candidate_sha=STACK_CANDIDATE,
        combined_head_sha=COMBINED_HEAD,
    )
    assert second == first
    assert agg.get("demo").revision == 2  # no second bump on replay


def test_stack_refuses_a_different_combined_head_for_the_same_candidate(
    coordinator: Any, github: FakeGitHub
) -> None:
    agg, database = coordinator
    _designated(agg, database, github)
    _admitted_member(database)
    _publish(agg, github)
    other_head = "9" * 40
    github.full_pulls[14] = open_pull(head_sha=other_head)
    with pytest.raises(AggregatePrConflict, match="already stacked"):
        agg.stack(
            "demo",
            pr_number=14,
            candidate_sha=STACK_CANDIDATE,
            combined_head_sha=other_head,
        )


def test_prepare_refuses_a_stale_expected_revision(
    coordinator: Any, github: FakeGitHub
) -> None:
    agg, database = coordinator
    _designated(agg, database, github)
    _admitted_member(database)
    with pytest.raises(AggregatePrRevisionStale):
        agg.prepare(
            "demo",
            pr_number=14,
            candidate_sha=STACK_CANDIDATE,
            combined_head_sha=COMBINED_HEAD,
            expected_revision=99,
        )
    assert agg.get("demo").intent_state == "none"


def test_prepare_refuses_an_unapproved_review(
    coordinator: Any, github: FakeGitHub
) -> None:
    agg, database = coordinator
    _designated(agg, database, github)
    _admitted_member(database, state="corrections_required")
    with pytest.raises(StackMemberRejected, match="approved"):
        agg.prepare(
            "demo",
            pr_number=14,
            candidate_sha=STACK_CANDIDATE,
            combined_head_sha=COMBINED_HEAD,
            expected_revision=1,
        )


def test_prepare_refuses_when_no_review_exists(
    coordinator: Any, github: FakeGitHub
) -> None:
    agg, database = coordinator
    _designated(agg, database, github)
    with pytest.raises(StackMemberRejected, match="no review"):
        agg.prepare(
            "demo",
            pr_number=14,
            candidate_sha=STACK_CANDIDATE,
            combined_head_sha=COMBINED_HEAD,
            expected_revision=1,
        )


def test_prepare_refuses_an_ordinary_or_founding_approved_review(
    coordinator: Any, github: FakeGitHub
) -> None:
    """Packet 2: ``stack_state IS NULL`` can never become a member."""

    agg, database = coordinator
    _designated(agg, database, github)
    _insert_review(database)  # no stack binding at all
    with pytest.raises(StackMemberRejected, match="not admitted as a stack member"):
        agg.prepare(
            "demo",
            pr_number=14,
            candidate_sha=STACK_CANDIDATE,
            combined_head_sha=COMBINED_HEAD,
            expected_revision=1,
        )
    assert agg.members("demo", 14) == ()
    assert agg.get("demo").intent_state == "none"


def test_prepare_refuses_a_binding_to_another_pull_request(
    coordinator: Any, github: FakeGitHub
) -> None:
    agg, database = coordinator
    _designated(agg, database, github)
    _admitted_member(database, aggregate_pr_number=99)
    with pytest.raises(StackMemberRejected, match="is bound to aggregate"):
        agg.prepare(
            "demo",
            pr_number=14,
            candidate_sha=STACK_CANDIDATE,
            combined_head_sha=COMBINED_HEAD,
            expected_revision=1,
        )


def test_prepare_refuses_a_stale_designation_binding(
    coordinator: Any, github: FakeGitHub
) -> None:
    """Packet 2: released/re-designated between admission and verdict."""

    agg, database = coordinator
    _designated(agg, database, github)
    # Sol correction b0507ba1 packet 2: a release is now REFUSED while any
    # nonterminal obligation is bound to the designation, so the stale
    # binding this test needs is taken the way production would produce
    # it -- the designation turns over first, and the candidate's binding
    # names the designation revision it was admitted under.
    agg.release("demo")
    github.full_pulls[14] = open_pull()
    agg.designate("demo", 14, by="sol")
    assert agg.get("demo").designation_revision == 3
    _admitted_member(database, designation_revision=1)
    with pytest.raises(StackMemberRejected, match="designation revision"):
        agg.prepare(
            "demo",
            pr_number=14,
            candidate_sha=STACK_CANDIDATE,
            combined_head_sha=COMBINED_HEAD,
            expected_revision=agg.get("demo").revision,
        )
    assert agg.members("demo", 14) == ()


def test_prepare_refuses_a_retargeted_or_draft_aggregate_pull_request(
    coordinator: Any, github: FakeGitHub
) -> None:
    agg, database = coordinator
    _designated(agg, database, github)
    _admitted_member(database)
    github.full_pulls[14] = open_pull(base_ref="develop")
    with pytest.raises(StackMemberRejected, match="not the integration branch"):
        agg.prepare(
            "demo", pr_number=14, candidate_sha=STACK_CANDIDATE,
            combined_head_sha=COMBINED_HEAD, expected_revision=1,
        )
    github.full_pulls[14] = open_pull(draft=True)
    with pytest.raises(StackMemberRejected, match="draft"):
        agg.prepare(
            "demo", pr_number=14, candidate_sha=STACK_CANDIDATE,
            combined_head_sha=COMBINED_HEAD, expected_revision=1,
        )
    github.full_pulls[14] = open_pull(head_repository="someone/fork")
    with pytest.raises(StackMemberRejected, match="repository"):
        agg.prepare(
            "demo", pr_number=14, candidate_sha=STACK_CANDIDATE,
            combined_head_sha=COMBINED_HEAD, expected_revision=1,
        )
    github.full_pulls[14] = open_pull(state="closed")
    with pytest.raises(StackMemberRejected, match="no longer open"):
        agg.prepare(
            "demo", pr_number=14, candidate_sha=STACK_CANDIDATE,
            combined_head_sha=COMBINED_HEAD, expected_revision=1,
        )
    github.full_pulls[14] = open_pull(head_ref="feature/moved")
    with pytest.raises(StackMemberRejected, match="head branch moved"):
        agg.prepare(
            "demo", pr_number=14, candidate_sha=STACK_CANDIDATE,
            combined_head_sha=COMBINED_HEAD, expected_revision=1,
        )
    assert agg.get("demo").intent_state == "none"
    assert agg.members("demo", 14) == ()


def test_stack_refuses_without_a_pending_intent(
    coordinator: Any, github: FakeGitHub
) -> None:
    """Packet 3: the head is never published without a journalled intent."""

    agg, database = coordinator
    _designated(agg, database, github)
    _admitted_member(database)
    github.full_pulls[14] = open_pull(head_sha=COMBINED_HEAD)
    with pytest.raises(AggregatePrConflict, match="no combined-head publication"):
        agg.stack(
            "demo",
            pr_number=14,
            candidate_sha=STACK_CANDIDATE,
            combined_head_sha=COMBINED_HEAD,
        )
    assert agg.members("demo", 14) == ()


def test_two_prepares_from_one_revision_serialize(
    coordinator: Any, github: FakeGitHub
) -> None:
    """Packet 3: the loser of the revision race writes nothing at all."""

    agg, database = coordinator
    _designated(agg, database, github)
    _admitted_member(database)
    other_candidate = "c" * 40
    _admitted_member(
        database,
        review_id="review:demo:evt-stack-2",
        issue_id="ENG-10",
        event_id="evt-stack-2",
        reviewed_sha=other_candidate,
    )
    agg.prepare(
        "demo",
        pr_number=14,
        candidate_sha=STACK_CANDIDATE,
        combined_head_sha=COMBINED_HEAD,
        expected_revision=1,
    )
    with pytest.raises(AggregatePrConflict, match="already pending"):
        agg.prepare(
            "demo",
            pr_number=14,
            candidate_sha=other_candidate,
            combined_head_sha="d" * 40,
            expected_revision=1,
        )
    intent = agg.intent("demo")
    assert intent is not None
    assert intent.candidate_sha == STACK_CANDIDATE
    assert intent.head_sha == COMBINED_HEAD


def test_prepare_replay_is_a_no_op(coordinator: Any, github: FakeGitHub) -> None:
    agg, database = coordinator
    _designated(agg, database, github)
    _admitted_member(database)
    first = agg.prepare(
        "demo",
        pr_number=14,
        candidate_sha=STACK_CANDIDATE,
        combined_head_sha=COMBINED_HEAD,
        expected_revision=1,
    )
    second = agg.prepare(
        "demo",
        pr_number=14,
        candidate_sha=STACK_CANDIDATE,
        combined_head_sha=COMBINED_HEAD,
        expected_revision=1,
    )
    assert second == first


def test_stack_keeps_the_intent_when_the_push_never_landed(
    coordinator: Any, github: FakeGitHub
) -> None:
    """Crash window: prepared, but the push did not happen."""

    agg, database = coordinator
    _designated(agg, database, github)
    _admitted_member(database)
    agg.prepare(
        "demo",
        pr_number=14,
        candidate_sha=STACK_CANDIDATE,
        combined_head_sha=COMBINED_HEAD,
        expected_revision=1,
    )
    with pytest.raises(AggregatePrPushUnlanded):
        agg.stack(
            "demo",
            pr_number=14,
            candidate_sha=STACK_CANDIDATE,
            combined_head_sha=COMBINED_HEAD,
        )
    assert agg.get("demo").intent_state == "pending"
    assert agg.get("demo").head_sha == CANDIDATE
    assert agg.members("demo", 14) == ()


def test_stack_refuses_a_drifted_live_head_with_no_mutation(
    coordinator: Any, github: FakeGitHub
) -> None:
    agg, database = coordinator
    _designated(agg, database, github)
    _admitted_member(database)
    agg.prepare(
        "demo",
        pr_number=14,
        candidate_sha=STACK_CANDIDATE,
        combined_head_sha=COMBINED_HEAD,
        expected_revision=1,
    )
    github.full_pulls[14] = open_pull(head_sha="f" * 40)
    with pytest.raises(AggregatePrHeadDrift):
        agg.stack(
            "demo",
            pr_number=14,
            candidate_sha=STACK_CANDIDATE,
            combined_head_sha=COMBINED_HEAD,
        )
    assert agg.get("demo").head_sha == CANDIDATE
    assert agg.get("demo").intent_state == "pending"
    assert agg.members("demo", 14) == ()


def test_reconcile_clears_an_intent_whose_push_never_landed(
    coordinator: Any, github: FakeGitHub
) -> None:
    agg, database = coordinator
    _designated(agg, database, github)
    _admitted_member(database)
    agg.prepare(
        "demo",
        pr_number=14,
        candidate_sha=STACK_CANDIDATE,
        combined_head_sha=COMBINED_HEAD,
        expected_revision=1,
    )
    report = agg.reconcile("demo")
    assert report.action == "intent_cleared"
    row = agg.get("demo")
    assert row.intent_state == "none"
    assert row.head_sha == CANDIDATE
    assert row.revision == 1
    assert agg.reconcile("demo").action == "no_intent"


def test_reconcile_completes_a_landed_push(
    coordinator: Any, github: FakeGitHub
) -> None:
    agg, database = coordinator
    _designated(agg, database, github)
    _admitted_member(database)
    agg.prepare(
        "demo",
        pr_number=14,
        candidate_sha=STACK_CANDIDATE,
        combined_head_sha=COMBINED_HEAD,
        expected_revision=1,
    )
    github.full_pulls[14] = open_pull(head_sha=COMBINED_HEAD)
    report = agg.reconcile("demo")
    assert report.action == "intent_completed"
    assert report.member is not None
    assert report.member.candidate_sha == STACK_CANDIDATE
    row = agg.get("demo")
    assert row.head_sha == COMBINED_HEAD
    assert row.revision == 2
    assert row.intent_state == "none"
    # Idempotent: a second pass writes nothing more.
    assert agg.reconcile("demo").action == "no_intent"
    assert len(agg.members("demo", 14)) == 1


def test_reconcile_supersedes_a_drifted_intent(
    coordinator: Any, github: FakeGitHub
) -> None:
    """INFRA-445: a live head that is neither the intended nor the prior
    head means the push leased against the prior head can never land, so
    the intent is superseded (never left pending with no clearing command)
    and the tracked head, revision and member ledger are untouched."""
    agg, database = coordinator
    _designated(agg, database, github)
    _admitted_member(database)
    agg.prepare(
        "demo",
        pr_number=14,
        candidate_sha=STACK_CANDIDATE,
        combined_head_sha=COMBINED_HEAD,
        expected_revision=1,
    )
    github.full_pulls[14] = open_pull(head_sha="f" * 40)
    report = agg.reconcile("demo")
    assert report.action == "intent_superseded"
    assert "aggregate-pr redesignate" in report.detail
    assert agg.get("demo").intent_state == "none"
    assert agg.get("demo").head_sha == CANDIDATE
    assert agg.get("demo").revision == 1
    assert agg.members("demo", 14) == ()
    assert agg.reconcile("demo").action == "no_intent"


REWRITTEN_CANDIDATE = "b" * 40


def test_rewritten_incorporation_refuses_without_a_renewed_review(
    coordinator: Any, github: FakeGitHub
) -> None:
    """Packet 3: rework failure leaves zero stackable/integrable state."""

    agg, database = coordinator
    _designated(agg, database, github)
    _admitted_member(database)
    agg._git = FakeGit(
        ancestor={
            (STACK_CANDIDATE, COMBINED_HEAD): False,
            # packet 3: the prior head is still preserved -- what this
            # test refuses is the rewritten CONTENT, not the ancestry.
            (CANDIDATE, COMBINED_HEAD): True,
        }
    )
    with pytest.raises(StackMemberRejected, match="requires --renewed-review"):
        agg.prepare(
            "demo",
            pr_number=14,
            candidate_sha=STACK_CANDIDATE,
            combined_head_sha=COMBINED_HEAD,
            expected_revision=1,
        )
    assert agg.get("demo").intent_state == "none"
    assert agg.members("demo", 14) == ()


def test_rewritten_incorporation_refuses_an_unbound_renewed_review(
    coordinator: Any, github: FakeGitHub
) -> None:
    agg, database = coordinator
    _designated(agg, database, github)
    _admitted_member(database)
    # The renewed review exists but was never admitted as a stack member.
    _insert_review(
        database,
        review_id="review:demo:evt-renewed",
        issue_id="ENG-9",
        event_id="evt-renewed",
        reviewed_sha=REWRITTEN_CANDIDATE,
    )
    agg._git = FakeGit(
        ancestor={
            (STACK_CANDIDATE, COMBINED_HEAD): False,
            (REWRITTEN_CANDIDATE, COMBINED_HEAD): True,
            (CANDIDATE, COMBINED_HEAD): True,
        }
    )
    with pytest.raises(StackMemberRejected, match="not admitted as a stack member"):
        agg.prepare(
            "demo",
            pr_number=14,
            candidate_sha=STACK_CANDIDATE,
            combined_head_sha=COMBINED_HEAD,
            expected_revision=1,
            renewed_review_id="review:demo:evt-renewed",
        )
    assert agg.get("demo").intent_state == "none"
    assert agg.members("demo", 14) == ()


def test_renewed_review_supersedes_the_old_member_exactly_once(
    coordinator: Any, github: FakeGitHub
) -> None:
    agg, database = coordinator
    _designated(agg, database, github)
    _admitted_member(database)
    # First, an ordinary ancestor incorporation of the original candidate.
    _publish(agg, github)
    assert agg.members("demo", 14)[0].state == "stacked"
    # Then a conflict-resolved rewrite: the original is no longer
    # contained; the rewritten candidate, independently re-reviewed, is.
    rewritten_head = "e" * 40
    _admitted_member(
        database,
        review_id="review:demo:evt-renewed",
        issue_id="ENG-9",
        event_id="evt-renewed",
        reviewed_sha=REWRITTEN_CANDIDATE,
    )
    agg._git = FakeGit(
        ancestor={
            (STACK_CANDIDATE, rewritten_head): False,
            (REWRITTEN_CANDIDATE, rewritten_head): True,
            # packet 3: a RENEWED incorporation is held to the same
            # cumulative standard -- the head it replaces one member's
            # content on must still preserve the tracked prior head.
            (COMBINED_HEAD, rewritten_head): True,
        }
    )
    member = _publish(
        agg,
        github,
        combined_head_sha=rewritten_head,
        expected_revision=2,
        renewed_review_id="review:demo:evt-renewed",
    )
    assert member.candidate_sha == REWRITTEN_CANDIDATE
    assert member.incorporation_kind == "rewritten"
    superseded = [m for m in agg.members("demo", 14) if m.state == "superseded"]
    assert len(superseded) == 1
    assert superseded[0].candidate_sha == STACK_CANDIDATE
    assert superseded[0].superseded_by_candidate_sha == REWRITTEN_CANDIDATE
    # The original approved review is no longer integrable.
    original = database.execute(
        "SELECT state, stack_state FROM reviews WHERE review_id = ?",
        ("review:demo:evt-stack",),
    ).fetchone()
    assert original["state"] == "superseded"
    assert original["stack_state"] == "superseded"


# --- INFRA-288, Sol correction ad0a8238 packet 1: aggregate identity is
# authoritative on the aggregate pull request's OWN branch too, and the
# founding successor has exactly one supported path.


CORRECTED_FOUNDER = "9" * 40


def test_own_branch_candidate_is_refused_when_the_live_head_drifted(
    github: FakeGitHub, tmp_path: Path
) -> None:
    """The aggregate PR's own branch moved out of band: the new head is
    never admitted as an ordinary exact-head review."""

    from hermes_orchestrator.review_intake import AggregatePrHeadDrifted

    database = _open_database(tmp_path)
    try:
        _insert_founding_review(database)
        agg = AggregatePrCoordinator(
            projects=PROJECTS, github=github, git=FakeGit(), database=database
        )
        github.full_pulls = {14: open_pull()}
        agg.designate("demo", 14, by="sol")

        github.open_pulls = (open_summary(head_sha=CORRECTED_FOUNDER),)
        github.full_pulls = {14: open_pull(head_sha=CORRECTED_FOUNDER)}
        gate = GitHubIntakeGate(projects=PROJECTS, github=github, database=database)
        with pytest.raises(AggregatePrHeadDrifted, match="tracked authorized head"):
            gate.validate(
                "demo",
                candidate_manifest(
                    candidate_sha=CORRECTED_FOUNDER, branch="feature/eng-9"
                ),
            )
        # Zero durable writes: neither the head nor either revision moved.
        row = agg.get("demo")
        assert (row.head_sha, row.revision, row.designation_revision) == (
            CANDIDATE, 1, 1,
        )
    finally:
        database.close()


def test_own_branch_head_that_is_not_the_founding_candidate_is_refused(
    github: FakeGitHub, tmp_path: Path
) -> None:
    """The live head IS the tracked head, but it is not the founding
    candidate -- the refusal names ``aggregate-pr redesignate``."""

    from hermes_orchestrator.review_intake import (
        AggregateFoundingSuccessorRequired,
    )

    database = _open_database(tmp_path)
    try:
        _insert_founding_review(database)
        agg = AggregatePrCoordinator(
            projects=PROJECTS, github=github, git=FakeGit(), database=database
        )
        github.full_pulls = {14: open_pull()}
        agg.designate("demo", 14, by="sol")
        # A member was stacked, so the tracked head is now a combined head
        # that is no longer the founding candidate.
        with database.transaction() as connection:
            connection.execute(
                "UPDATE aggregate_pull_requests SET head_sha = ? "
                "WHERE project_key = 'demo'",
                (COMBINED_HEAD,),
            )
        github.open_pulls = (open_summary(head_sha=COMBINED_HEAD),)
        github.full_pulls = {14: open_pull(head_sha=COMBINED_HEAD)}
        gate = GitHubIntakeGate(projects=PROJECTS, github=github, database=database)
        with pytest.raises(AggregateFoundingSuccessorRequired, match="redesignate"):
            gate.validate(
                "demo",
                candidate_manifest(
                    candidate_sha=COMBINED_HEAD, branch="feature/eng-9"
                ),
            )
    finally:
        database.close()


def _refoundable(coordinator: Any, github: FakeGitHub) -> Any:
    """A designated aggregate whose founding review was CORRECTED."""

    agg, database = coordinator
    _insert_founding_review(database, state="corrections_required")
    github.full_pulls = {14: open_pull()}
    agg.designate("demo", 14, by="sol")
    github.full_pulls = {14: open_pull(head_sha=CORRECTED_FOUNDER)}
    return agg


def test_redesignate_transfers_the_founding_identity_to_the_corrected_head(
    coordinator: Any, github: FakeGitHub
) -> None:
    agg, _database = coordinator
    _refoundable(coordinator, github)
    row = agg.redesignate_founder(
        "demo", pr_number=14, candidate_sha=CORRECTED_FOUNDER,
        expected_revision=1, by="sol",
    )
    assert row.state == "accepting"
    assert row.founding_candidate_sha == CORRECTED_FOUNDER
    assert row.founding_review_id is None
    assert row.head_sha == CORRECTED_FOUNDER
    assert row.finalized_head_sha is None
    assert row.revision == 2
    # Sol correction 18c2b69e packet 1: the DESIGNATION is unchanged --
    # same pull request, same branch, same member ledger -- so every
    # admitted wake, pending review and stacked member bound to it stays
    # valid. Only the head-publication ``revision`` advances.
    assert row.designation_revision == 1
    # Idempotent: an identical replay is a true no-op.
    replay = agg.redesignate_founder(
        "demo", pr_number=14, candidate_sha=CORRECTED_FOUNDER,
        expected_revision=99, by="sol",
    )
    assert (replay.revision, replay.designation_revision) == (2, 1)


def test_redesignate_refuses_an_approved_founding_review(
    coordinator: Any, github: FakeGitHub
) -> None:
    """An approved founder is merely FENCED pending finalize; the
    founding identity is never transferred out from under it."""

    agg, database = coordinator
    _insert_founding_review(database)
    github.full_pulls = {14: open_pull()}
    agg.designate("demo", 14, by="sol")
    github.full_pulls = {14: open_pull(head_sha=CORRECTED_FOUNDER)}
    with pytest.raises(AggregatePrConflict, match="is 'approved'"):
        agg.redesignate_founder(
            "demo", pr_number=14, candidate_sha=CORRECTED_FOUNDER,
            expected_revision=1,
        )
    unchanged = agg.get("demo")
    assert unchanged.founding_candidate_sha == CANDIDATE
    assert (unchanged.revision, unchanged.designation_revision) == (1, 1)


def test_redesignate_refuses_a_stale_revision_and_a_live_head_mismatch(
    coordinator: Any, github: FakeGitHub
) -> None:
    agg, _database = coordinator
    _refoundable(coordinator, github)
    with pytest.raises(AggregatePrRevisionStale):
        agg.redesignate_founder(
            "demo", pr_number=14, candidate_sha=CORRECTED_FOUNDER,
            expected_revision=7,
        )
    # The live head is not the corrected candidate at all.
    github.full_pulls = {14: open_pull(head_sha=COMBINED_HEAD)}
    with pytest.raises(AggregatePrHeadDrift, match="corrected founding candidate"):
        agg.redesignate_founder(
            "demo", pr_number=14, candidate_sha=CORRECTED_FOUNDER,
            expected_revision=1,
        )
    unchanged = agg.get("demo")
    assert (unchanged.revision, unchanged.designation_revision) == (1, 1)
    assert unchanged.founding_candidate_sha == CANDIDATE


def test_redesignate_retains_an_approved_pending_member(
    coordinator: Any, github: FakeGitHub
) -> None:
    """Sol correction 18c2b69e packet 1.

    An approved ``stack_state='pending'`` member is a RETAINED obligation
    of the same designation, not a reason to refuse: ``redesignate`` keeps
    ``designation_revision``, so that member's binding stays consumable
    and it can still be published against the corrected head.
    """

    agg, database = coordinator
    _refoundable(coordinator, github)
    _admitted_member(database)
    row = agg.redesignate_founder(
        "demo", pr_number=14, candidate_sha=CORRECTED_FOUNDER,
        expected_revision=1,
    )
    assert row.head_sha == CORRECTED_FOUNDER
    assert (row.revision, row.designation_revision) == (2, 1)
    # The member's binding still names the LIVE designation revision.
    member = database.execute(
        "SELECT stack_state, aggregate_revision FROM reviews WHERE "
        "reviewed_sha = ?",
        (STACK_CANDIDATE,),
    ).fetchone()
    assert member["stack_state"] == "pending"
    assert member["aggregate_revision"] == row.designation_revision


def test_redesignate_refuses_while_a_publication_intent_is_pending(
    coordinator: Any, github: FakeGitHub
) -> None:
    """The ONE remaining obligation refusal, and it is RETRYABLE: the
    Merger may be pushing that head to this very branch, so reconcile
    must resolve it first."""

    agg, database = coordinator
    _refoundable(coordinator, github)
    _admitted_member(database)
    github.full_pulls = {14: open_pull()}
    agg.prepare(
        "demo",
        pr_number=14,
        candidate_sha=STACK_CANDIDATE,
        combined_head_sha=COMBINED_HEAD,
        expected_revision=1,
    )
    github.full_pulls = {14: open_pull(head_sha=CORRECTED_FOUNDER)}
    with pytest.raises(AggregatePrConflict, match="aggregate-pr reconcile"):
        agg.redesignate_founder(
            "demo", pr_number=14, candidate_sha=CORRECTED_FOUNDER,
            expected_revision=1,
        )
    unchanged = agg.get("demo")
    assert (unchanged.revision, unchanged.designation_revision) == (1, 1)
    assert unchanged.founding_candidate_sha == CANDIDATE


def test_redesignate_refuses_a_corrected_head_that_drops_a_stacked_member(
    coordinator: Any, github: FakeGitHub, stack_git: FakeGit
) -> None:
    """A non-cumulative corrected head is refused with ZERO writes: the
    member ledger is retained, so it must also be re-proven."""

    agg, database = coordinator
    _refoundable(coordinator, github)
    _admitted_member(database)
    github.full_pulls = {14: open_pull()}
    _publish(agg, github, expected_revision=1)
    assert agg.get("demo").head_sha == COMBINED_HEAD
    github.full_pulls = {14: open_pull(head_sha=CORRECTED_FOUNDER)}

    # (a) the TRACKED head -- which already carries the founder and every
    #     member -- is not preserved.
    stack_git.ancestor[(COMBINED_HEAD, CORRECTED_FOUNDER)] = False
    with pytest.raises(
        AggregatePrNotCumulative, match="drops the tracked aggregate head"
    ):
        agg.redesignate_founder(
            "demo", pr_number=14, candidate_sha=CORRECTED_FOUNDER,
            expected_revision=2,
        )

    # (b) the tracked head IS preserved, but a member's own recorded
    #     combined head is not -- the independent, defence-in-depth proof.
    member_head = "c" * 40
    with database.transaction() as connection:
        connection.execute(
            "UPDATE aggregate_stack_members SET stacked_head_sha = ? "
            "WHERE project_key = 'demo'",
            (member_head,),
        )
    stack_git.ancestor[(COMBINED_HEAD, CORRECTED_FOUNDER)] = True
    stack_git.ancestor[(member_head, CORRECTED_FOUNDER)] = False
    with pytest.raises(AggregatePrNotCumulative, match="drops stacked member"):
        agg.redesignate_founder(
            "demo", pr_number=14, candidate_sha=CORRECTED_FOUNDER,
            expected_revision=2,
        )

    unchanged = agg.get("demo")
    assert unchanged.head_sha == COMBINED_HEAD
    assert (unchanged.revision, unchanged.designation_revision) == (2, 1)
    assert unchanged.founding_candidate_sha == CANDIDATE
    assert [member.state for member in agg.members("demo", 14)] == ["stacked"]


def test_redesignate_retains_and_reproves_a_stacked_member(
    coordinator: Any, github: FakeGitHub
) -> None:
    """The cumulative corrected head KEEPS the member ledger, and
    ``release`` still refuses -- redesignate is the recovery path."""

    agg, database = coordinator
    _refoundable(coordinator, github)
    _admitted_member(database)
    github.full_pulls = {14: open_pull()}
    _publish(agg, github, expected_revision=1)
    github.full_pulls = {14: open_pull(head_sha=CORRECTED_FOUNDER)}
    # ``release`` is NOT the recovery path: a reviewed member is never
    # dropped.
    with pytest.raises(AggregatePrConflict, match="stacked but unmerged"):
        agg.release("demo")
    row = agg.redesignate_founder(
        "demo", pr_number=14, candidate_sha=CORRECTED_FOUNDER,
        expected_revision=2,
    )
    assert row.head_sha == CORRECTED_FOUNDER
    assert row.founding_candidate_sha == CORRECTED_FOUNDER
    assert row.founding_review_id is None
    assert (row.revision, row.designation_revision) == (3, 1)
    assert [member.state for member in agg.members("demo", 14)] == ["stacked"]
    journalled = database.execute(
        "SELECT payload_json FROM events WHERE "
        "event_type = 'aggregate_pr.refounded'"
    ).fetchone()
    payload = json.loads(journalled["payload_json"])
    assert payload["prior_founding_candidate_sha"] == CANDIDATE
    assert payload["founding_candidate_sha"] == CORRECTED_FOUNDER
    assert payload["prior_head_sha"] == COMBINED_HEAD
    assert payload["head_sha"] == CORRECTED_FOUNDER
    assert payload["retained_member_shas"] == [STACK_CANDIDATE]
    assert payload["retained_member_head_shas"] == [COMBINED_HEAD]


# --- Sol correction d3b8d453 packet 1: ``finalize``'s founding-authority
# fence, axis by axis. The production-shaped proofs of the reachable
# shapes live in tests/test_merger_turns.py; these pin every OTHER shape
# of the binding, including the ones only a corrupted or hand-edited row
# could produce, so the fence fails closed on all of them.


def _bind_founder(database: Database, review_id: str | None) -> None:
    """Point the designation's ``founding_review_id`` at ``review_id``."""

    with database.transaction() as connection:
        connection.execute(
            "UPDATE aggregate_pull_requests SET founding_review_id = ? "
            "WHERE project_key = 'demo'",
            (review_id,),
        )


def _aggregate_row(database: Database) -> tuple[Any, ...]:
    row = database.execute(
        "SELECT * FROM aggregate_pull_requests WHERE project_key = 'demo'"
    ).fetchone()
    return tuple(dict(row).items())


def test_finalize_authorizes_the_tracked_head_for_the_exact_approved_founder(
    coordinator: Any, github: FakeGitHub
) -> None:
    agg, database = coordinator
    _designated(agg, database, github)
    row = agg.finalize("demo", pr_number=14, expected_revision=1)
    assert row.state == "finalizing"
    assert row.finalized_head_sha == CANDIDATE
    assert row.founding_review_id == FOUNDING_REVIEW
    # The replay of the caller's own committed transition stays a no-op.
    assert agg.finalize("demo", pr_number=14, expected_revision=2).state == (
        "finalizing"
    )


def test_finalize_refuses_a_designation_with_no_founding_review(
    coordinator: Any, github: FakeGitHub
) -> None:
    """Sol correction d3b8d453: the exact shape Sol's reproduction
    finalized -- a designation whose founder has never been reviewed."""

    agg, database = coordinator
    github.full_pulls = {14: open_pull()}
    agg.designate("demo", 14, by="sol")
    assert agg.get("demo").founding_review_id is None
    before = _aggregate_row(database)
    with pytest.raises(AggregateFounderUnapproved, match="no founding review"):
        agg.finalize("demo", pr_number=14, expected_revision=1)
    assert _aggregate_row(database) == before
    assert agg.get("demo").state == "accepting"


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"state": "corrections_required"}, "corrections_required"),
        ({"state": "blocked"}, "'blocked'"),
        ({"state": "superseded"}, "'superseded'"),
        ({"state": "reconciliation_required"}, "reconciliation_required"),
        ({"reviewed_sha": CORRECTED_FOUNDER}, "not the current founding"),
        ({"repository": "someone-else/demo"}, "not this aggregate"),
        ({"pr_number": 15}, "not this aggregate"),
        ({"branch": "feature/somewhere-else"}, "not this aggregate"),
    ],
)
def test_finalize_refuses_every_founding_binding_that_cannot_authorize(
    coordinator: Any,
    github: FakeGitHub,
    overrides: dict[str, Any],
    expected: str,
) -> None:
    """A stale SHA, a foreign repository / pull request / branch, and
    every non-approved state each refuse with ZERO writes."""

    agg, database = coordinator
    _designated(agg, database, github)
    _insert_founding_review(
        database,
        review_id="review:demo:evt-other",
        issue_id="ENG-2",
        event_id="evt-other",
        **overrides,
    )
    _bind_founder(database, "review:demo:evt-other")
    before = _aggregate_row(database)
    with pytest.raises(AggregateFounderUnapproved, match=expected):
        agg.finalize("demo", pr_number=14, expected_revision=1)
    assert _aggregate_row(database) == before
    assert agg.get("demo").state == "accepting"


def test_finalize_refuses_a_missing_and_a_stack_member_founding_review(
    coordinator: Any, github: FakeGitHub
) -> None:
    agg, database = coordinator
    _designated(agg, database, github)

    _bind_founder(database, "review:demo:evt-nonexistent")
    before = _aggregate_row(database)
    with pytest.raises(AggregateFounderUnapproved, match="does not exist"):
        agg.finalize("demo", pr_number=14, expected_revision=1)
    assert _aggregate_row(database) == before

    # A STACK MEMBER of this same aggregate integrates THROUGH the
    # founding merge; it can never be the review that authorizes it.
    _admitted_member(database, stack_state="stacked")
    _bind_founder(database, "review:demo:evt-stack")
    before = _aggregate_row(database)
    with pytest.raises(AggregateFounderUnapproved, match="stack member"):
        agg.finalize("demo", pr_number=14, expected_revision=1)
    assert _aggregate_row(database) == before
    assert agg.get("demo").state == "accepting"


def test_redesignate_returns_a_finalizing_aggregate_with_no_founder_to_accepting(
    coordinator: Any, github: FakeGitHub
) -> None:
    """Sol correction d3b8d453 packet 2, at the coordinator boundary.

    A row that reached ``'finalizing'`` without an approved founder --
    which only a designation finalized BEFORE the fence existed can be --
    is returned to ``'accepting'`` by ``redesignate_founder`` with its
    member ledger retained, instead of being stranded between a
    ``release`` and a ``redesignate`` that both refuse.
    """

    agg, database = coordinator
    _refoundable(coordinator, github)
    _admitted_member(database)
    github.full_pulls = {14: open_pull()}
    _publish(agg, github, expected_revision=1)
    # Reach the escaped state the way it escaped: straight into
    # ``'finalizing'`` with no approved founder bound.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE aggregate_pull_requests SET state = 'finalizing', "
            "finalized_head_sha = head_sha WHERE project_key = 'demo'"
        )
    with pytest.raises(AggregatePrConflict, match="stacked but unmerged"):
        agg.release("demo")

    github.full_pulls = {14: open_pull(head_sha=CORRECTED_FOUNDER)}
    row = agg.redesignate_founder(
        "demo", pr_number=14, candidate_sha=CORRECTED_FOUNDER,
        expected_revision=2, by="sol",
    )
    assert row.state == "accepting"
    assert row.finalized_head_sha is None
    assert row.founding_candidate_sha == CORRECTED_FOUNDER
    assert row.founding_review_id is None
    assert row.head_sha == CORRECTED_FOUNDER
    assert (row.revision, row.designation_revision) == (3, 1)
    assert [member.state for member in agg.members("demo", 14)] == ["stacked"]
    payload = json.loads(
        database.execute(
            "SELECT payload_json FROM events WHERE "
            "event_type = 'aggregate_pr.refounded'"
        ).fetchone()["payload_json"]
    )
    assert payload["prior_state"] == "finalizing"


def test_redesignate_refuses_a_finalizing_aggregate_with_an_approved_founder(
    coordinator: Any, github: FakeGitHub
) -> None:
    """The other half: an APPROVED bound founder in ``'finalizing'``
    authorized an exact head, so it is released, never re-founded."""

    agg, database = coordinator
    _designated(agg, database, github)
    agg.finalize("demo", pr_number=14, expected_revision=1)
    github.full_pulls = {14: open_pull(head_sha=CORRECTED_FOUNDER)}
    before = _aggregate_row(database)
    with pytest.raises(AggregatePrConflict, match="approved founding review"):
        agg.redesignate_founder(
            "demo", pr_number=14, candidate_sha=CORRECTED_FOUNDER,
            expected_revision=2, by="sol",
        )
    assert _aggregate_row(database) == before
    assert agg.get("demo").state == "finalizing"


# --- Sol correction d68e2f38: the founding-state MATRIX. ``stale`` -- the
# state the supported post-finalize head-drift path produces -- is
# recoverable in BOTH the accepting and the finalizing branch, an
# actually approved finalizing founder stays protected, and the
# operator-only reconciliation holds are refused with their own type and
# their own named operator verb rather than the generic conflict.


def _matrix_case(
    agg: Any,
    database: Database,
    github: FakeGitHub,
    *,
    review_state: str | None,
    aggregate_state: str,
) -> None:
    """A designated aggregate with ONE stacked member, forced into
    ``aggregate_state`` with a founding review in ``review_state``.

    The member is published through the real ``prepare``/``stack`` pair,
    so the ledger, the tracked head and both revisions are exactly what
    production would hold; only the lifecycle state is forced, which is
    the one thing no supported verb can reach directly for every row of
    the matrix.
    """

    if review_state is not None:
        _insert_founding_review(database, state=review_state)
    github.full_pulls = {14: open_pull()}
    agg.designate("demo", 14, by="sol")
    if review_state is not None:
        # ``designate`` binds the id only for the states its own open-
        # review query admits; production's ``record_verdict_in`` binds it
        # for every founder, and the verdict moves the row afterwards.
        _bind_founder(database, FOUNDING_REVIEW)
    _admitted_member(database)
    _publish(agg, github, expected_revision=1)
    if aggregate_state != "accepting":
        with database.transaction() as connection:
            connection.execute(
                "UPDATE aggregate_pull_requests SET state = ?, "
                "finalized_head_sha = CASE WHEN ? = 'accepting' THEN NULL "
                "ELSE head_sha END WHERE project_key = 'demo'",
                (aggregate_state, aggregate_state),
            )
    github.full_pulls = {14: open_pull(head_sha=CORRECTED_FOUNDER)}


#: (aggregate state, founding review state) -> the refusal type and the
#: substring its message must name, or ``None`` for "recovers".
FOUNDING_STATE_MATRIX: tuple[tuple[str, str | None, Any, str], ...] = (
    ("accepting", None, None, ""),
    ("accepting", "corrections_required", None, ""),
    ("accepting", "superseded", None, ""),
    ("accepting", "blocked", None, ""),
    # Sol correction d68e2f38: the new row.
    ("accepting", "stale", None, ""),
    ("accepting", "approved", AggregatePrConflict, "is 'approved'"),
    ("accepting", "merged", AggregatePrConflict, "is 'merged'"),
    (
        "accepting",
        "externally_integrated",
        AggregatePrConflict,
        "is 'externally_integrated'",
    ),
    (
        "accepting",
        "reconciliation_required",
        AggregateReconciliationHold,
        "integration-reconcile",
    ),
    ("finalizing", None, None, ""),
    ("finalizing", "corrections_required", None, ""),
    ("finalizing", "blocked", None, ""),
    ("finalizing", "superseded", None, ""),
    # Sol correction d68e2f38: the row Sol's reproduction ended on.
    ("finalizing", "stale", None, ""),
    (
        "finalizing",
        "approved",
        AggregatePrConflict,
        "approved founding review",
    ),
    (
        "finalizing",
        "reconciliation_required",
        AggregateReconciliationHold,
        "integration-reconcile",
    ),
    (
        "settling",
        "corrections_required",
        AggregateReconciliationHold,
        "merge-settle",
    ),
    (
        "settling",
        "stale",
        AggregateReconciliationHold,
        "merge-settle",
    ),
    ("closed", "stale", AggregatePrNotDesignated, "no live aggregate PR"),
)


@pytest.mark.parametrize(
    ("aggregate_state", "review_state", "error", "names"),
    FOUNDING_STATE_MATRIX,
    ids=[
        f"{aggregate}-{review}" for aggregate, review, _e, _n in FOUNDING_STATE_MATRIX
    ],
)
def test_redesignate_founding_state_matrix(
    coordinator: Any,
    github: FakeGitHub,
    aggregate_state: str,
    review_state: str | None,
    error: Any,
    names: str,
) -> None:
    """Sol correction d68e2f38, required test (c).

    Every aggregate/founding-review combination, at the coordinator
    boundary, with a stacked member present throughout:

    - ``stale`` recovers from BOTH ``'accepting'`` and ``'finalizing'``,
      back to ``'accepting'`` with the member ledger retained,
      ``finalized_head_sha`` cleared, ``founding_review_id`` cleared for
      the corrected review to fill, and ``designation_revision``
      unchanged;
    - an actually approved founder is refused in both states;
    - the OPERATOR-ONLY reconciliation holds -- a
      ``reconciliation_required`` founder, whose merge attempt crossed
      the mutation boundary with an unknown outcome, and a ``'settling'``
      aggregate, whose founding merge already landed -- are refused with
      the distinct :class:`AggregateReconciliationHold` naming their own
      supported operator verb, never the generic "only a ... may be
      succeeded" message;
    - every refusal is byte-for-byte zero-write.
    """

    agg, database = coordinator
    _matrix_case(
        agg,
        database,
        github,
        review_state=review_state,
        aggregate_state=aggregate_state,
    )
    before = _aggregate_row(database)
    events_before = database.execute(
        "SELECT count(*) AS n FROM events"
    ).fetchone()["n"]

    if error is not None:
        with pytest.raises(error, match=names):
            agg.redesignate_founder(
                "demo", pr_number=14, candidate_sha=CORRECTED_FOUNDER,
                expected_revision=2, by="sol",
            )
        assert _aggregate_row(database) == before
        assert database.execute(
            "SELECT count(*) AS n FROM events"
        ).fetchone()["n"] == events_before
        assert [m.state for m in agg.members("demo", 14)] == ["stacked"]
        # A reconciliation hold is never reported as the ordinary
        # "succeedable founding state" refusal.
        return

    row = agg.redesignate_founder(
        "demo", pr_number=14, candidate_sha=CORRECTED_FOUNDER,
        expected_revision=2, by="sol",
    )
    assert row.state == "accepting"
    assert row.finalized_head_sha is None
    assert row.founding_review_id is None
    assert row.founding_candidate_sha == CORRECTED_FOUNDER
    assert row.head_sha == CORRECTED_FOUNDER
    assert (row.revision, row.designation_revision) == (3, 1)
    assert [m.state for m in agg.members("demo", 14)] == ["stacked"]
    payload = json.loads(
        database.execute(
            "SELECT payload_json FROM events WHERE "
            "event_type = 'aggregate_pr.refounded'"
        ).fetchone()["payload_json"]
    )
    assert payload["prior_state"] == aggregate_state
    assert payload["retained_member_shas"] == [STACK_CANDIDATE]
    assert payload["retained_member_head_shas"] == [COMBINED_HEAD]
    # And the member's own admission binding still names the LIVE
    # designation revision, so nothing bound to it was stranded.
    member = database.execute(
        "SELECT stack_state, aggregate_revision FROM reviews WHERE "
        "reviewed_sha = ?",
        (STACK_CANDIDATE,),
    ).fetchone()
    assert member["aggregate_revision"] == row.designation_revision


def test_a_reconciliation_hold_is_a_typed_aggregate_conflict(
    coordinator: Any, github: FakeGitHub
) -> None:
    """The distinct type still flows through every existing caller.

    ``AggregateReconciliationHold`` subclasses ``AggregatePrConflict``, so
    the CLI's refusal handler keeps exiting non-zero and reporting it --
    while ``error_type`` names the hold exactly, which is what tells an
    operator to reach for ``integration-reconcile`` instead of retrying.
    """

    agg, database = coordinator
    _matrix_case(
        agg,
        database,
        github,
        review_state="reconciliation_required",
        aggregate_state="finalizing",
    )
    with pytest.raises(AggregatePrConflict) as caught:
        agg.redesignate_founder(
            "demo", pr_number=14, candidate_sha=CORRECTED_FOUNDER,
            expected_revision=2, by="sol",
        )
    assert type(caught.value) is AggregateReconciliationHold
    assert "operator-only reconciliation hold" in str(caught.value)
    assert "only a" not in str(caught.value)


# --- INFRA-364: ci-repair custody as a target for the SAME primitives ------
#
# PR2's aggregate #3605 is ``settling`` with three stacked members and its
# lineage follows a ``successful_successor`` binding to a terminal that is
# still ``unresolved``. Corrective pull request #3615 is opened and bound
# through the REAL ``CiRepairCustody.begin`` (see
# ``tests/test_ci_repair_custody.py`` for its own contract); everything
# below proves the EXISTING intake/prepare/stack/finalize primitives can
# admit, publish and finalize a reviewed candidate onto THAT custody row
# without ever touching the aggregate row, its members, or its designation
# revision.

REPAIR_NOW = datetime(2026, 9, 17, tzinfo=UTC)
REPAIR_AGGREGATE_PR = 3605
REPAIR_PR = 3615
REPAIR_AGGREGATE_BRANCH = "feature/1ALL-3276"
REPAIR_BRANCH = "feature/1all-3283"
REPAIR_STACK_BRANCH = "feature/dscr-repair-member"
REPAIR_DESIGNATION_REV = 4


def _repair_sha(prefix: str) -> str:
    return (prefix + "0" * 40)[:40]


REPAIR_ORIGIN_SHA = _repair_sha("rorigin")
REPAIR_SUCCESSOR_SHA = _repair_sha("rsuccessor")
REPAIR_HEAD = _repair_sha("rhead")
REPAIR_MEMBER_BASE = _repair_sha("rmemberbase")
REPAIR_MEMBER_CANDIDATE = _repair_sha("rmembercand")
REPAIR_COMBINED_HEAD = _repair_sha("rcombined")

#: Coordinator clarification (mandatory acceptance boundary): the live
#: Merger identity (``reviewer_channels``, 0003/0009) every ``begin`` call
#: now proves against.
REPAIR_MERGER_THREAD_ID = "thread-repair-merger"
REPAIR_MERGER_GENERATION = 3
#: The independent review ``begin`` now REQUIRES to already exist,
#: approved, at the corrective PR's live head -- bound as
#: ``founding_review_id`` atomically, never left NULL for a repair row.
REPAIR_FOUNDING_REVIEW_ID = "review:demo:evt-repair-founding"


class _NeverCalledStatus:
    """A CI status port: ``ci_repair_custody`` must never consult CI."""

    def check(self, project_slug: str, branch: str, merge_sha: str) -> Any:
        raise AssertionError("ci_repair_custody must never query CI")


def _seed_settling_aggregate_with_repair_lineage(database: Database) -> None:
    """The PR2 shape: a settling #3605 with three stacked members, and a
    ledger whose lineage follows a ``successful_successor`` to an
    ``unresolved`` terminal -- exactly what ``CiRepairCustody.begin``
    requires before it will bind a corrective pull request.
    """

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO aggregate_pull_requests(project_key, repository, "
            "pr_number, branch, base_branch, head_sha, revision, "
            "designation_revision, designated_at, designated_by, state, "
            "updated_at, landed_merge_sha, landed_combined_head_sha, "
            "landed_relation) VALUES ('demo', ?, ?, ?, 'main', ?, 1, ?, "
            "'2026-09-10T00:00:00+00:00', 'operator', 'settling', "
            "'2026-09-10T00:00:00+00:00', ?, ?, 'reviewed_tree_equivalent')",
            (
                REPOSITORY,
                REPAIR_AGGREGATE_PR,
                REPAIR_AGGREGATE_BRANCH,
                REPAIR_ORIGIN_SHA,
                REPAIR_DESIGNATION_REV,
                REPAIR_ORIGIN_SHA,
                REPAIR_ORIGIN_SHA,
            ),
        )
        for index in range(3):
            connection.execute(
                "INSERT INTO aggregate_stack_members(project_key, pr_number, "
                "candidate_sha, issue_id, review_id, stacked_head_sha, "
                "position, incorporation_kind, state, "
                "stacked_at, updated_at) VALUES ('demo', ?, ?, ?, ?, ?, ?, "
                "'ancestor', 'stacked', '2026-09-10T00:00:00+00:00', "
                "'2026-09-10T00:00:00+00:00')",
                (
                    REPAIR_AGGREGATE_PR,
                    _repair_sha(f"aggmember{index}"),
                    f"ENG-{index}",
                    f"review:demo:evt-aggmember-{index}",
                    _repair_sha("aggcombined"),
                    index,
                ),
            )
        binding = json.dumps(
            {"kind": "successful_successor", "merge_sha": REPAIR_SUCCESSOR_SHA},
            sort_keys=True,
            separators=(",", ":"),
        )
        connection.execute(
            "INSERT INTO ci_merge_ledger(project_key, merge_sha, "
            "repository, pr_number, integration_branch, candidate_sha, "
            "candidate_branch, state, reason, packet_json, "
            "correction_json, recorded_at, updated_at) VALUES (?, ?, ?, "
            "?, ?, ?, ?, 'corrected', NULL, NULL, ?, ?, ?)",
            (
                "demo",
                REPAIR_ORIGIN_SHA,
                REPOSITORY,
                REPAIR_AGGREGATE_PR,
                "main",
                _repair_sha("rorigincand"),
                REPAIR_AGGREGATE_BRANCH,
                binding,
                REPAIR_NOW.isoformat(),
                REPAIR_NOW.isoformat(),
            ),
        )
        connection.execute(
            "INSERT INTO ci_merge_ledger(project_key, merge_sha, "
            "repository, pr_number, integration_branch, candidate_sha, "
            "candidate_branch, state, reason, packet_json, "
            "correction_json, recorded_at, updated_at) VALUES (?, ?, ?, "
            "?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?)",
            (
                "demo",
                REPAIR_SUCCESSOR_SHA,
                REPOSITORY,
                9999,
                "main",
                _repair_sha("rsuccessorcand"),
                "feature/repair-successor-attempt",
                "unresolved",
                REPAIR_NOW.isoformat(),
                REPAIR_NOW.isoformat(),
            ),
        )


def _seed_repair_reviewer_channel(
    database: Database,
    *,
    thread_id: str = REPAIR_MERGER_THREAD_ID,
    generation: int = REPAIR_MERGER_GENERATION,
    state: str = "ready",
) -> None:
    """The durable, live Merger identity ``begin`` now proves against --
    ``reviewer_channels`` (migrations 0003/0009)."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviewer_channels(project_key, thread_id, "
            "generation, state, integration_branch, heartbeat_enabled, "
            "created_at, updated_at) VALUES ('demo', ?, ?, ?, 'main', 0, "
            "?, ?)",
            (
                thread_id,
                generation,
                state,
                REPAIR_NOW.isoformat(),
                REPAIR_NOW.isoformat(),
            ),
        )


def _seed_repair_founding_review(
    database: Database,
    *,
    review_id: str = REPAIR_FOUNDING_REVIEW_ID,
    reviewed_sha: str = REPAIR_HEAD,
    state: str = "approved",
    merge_sha: str | None = None,
) -> None:
    """The independent review ``begin`` now REQUIRES to exist and be
    ``approved`` at the corrective PR's live head before it will bind
    anything -- the durable vocabulary
    ``AggregatePrCoordinator._bound_member_review`` also reads."""

    _insert_review(
        database,
        review_id=review_id,
        issue_id="ENG-363",
        event_id="evt-repair-founding",
        branch=REPAIR_BRANCH,
        pr_number=REPAIR_PR,
        reviewed_sha=reviewed_sha,
        state=state,
        merge_sha=merge_sha,
        base_sha=None,
    )


def _begin_repair_custody(
    database: Database,
    github: FakeGitHub,
    *,
    expected_merger_thread_id: str = REPAIR_MERGER_THREAD_ID,
    expected_merger_generation: int = REPAIR_MERGER_GENERATION,
) -> Any:
    """Bind #3615 through the REAL ``CiRepairCustody.begin``.

    Coordinator clarification (mandatory acceptance boundary): ``begin``
    now also proves (a) a ready ``reviewer_channels`` row matching the
    given Merger identity and (b) the most recent ``reviews`` row for
    this pull request is ``approved``, unmerged, and reviews the live
    head -- both seeded here, BEFORE ``begin`` runs, so it binds that
    review as ``founding_review_id`` atomically (never NULL for a repair
    row after a successful ``begin``).
    """

    github.full_pulls[REPAIR_PR] = open_pull(
        number=REPAIR_PR, head_sha=REPAIR_HEAD, head_ref=REPAIR_BRANCH
    )
    _seed_repair_reviewer_channel(
        database,
        thread_id=expected_merger_thread_id,
        generation=expected_merger_generation,
    )
    _seed_repair_founding_review(database)
    window = CiWindow(
        database=database, status=_NeverCalledStatus(), now=lambda: REPAIR_NOW
    )
    service = CiRepairCustody(
        projects=PROJECTS, github=github, database=database, window=window,
        now=lambda: REPAIR_NOW,
    )
    return service.begin(
        "demo",
        REPAIR_PR,
        expected_head=REPAIR_HEAD,
        aggregate_pr_number=REPAIR_AGGREGATE_PR,
        expected_aggregate_designation_revision=REPAIR_DESIGNATION_REV,
        unresolved_merge_sha=REPAIR_SUCCESSOR_SHA,
        expected_merger_thread_id=expected_merger_thread_id,
        expected_merger_generation=expected_merger_generation,
        by="merger",
    )


def _repair_git() -> FakeGit:
    return FakeGit(
        ancestor={
            (REPAIR_MEMBER_BASE, REPAIR_HEAD): True,
            (REPAIR_MEMBER_CANDIDATE, REPAIR_COMBINED_HEAD): True,
            (REPAIR_HEAD, REPAIR_COMBINED_HEAD): True,
        },
    )


def _aggregate_row_snapshot(database: Database) -> dict[str, Any]:
    row = database.execute(
        "SELECT * FROM aggregate_pull_requests WHERE project_key = 'demo' "
        "AND pr_number = ?",
        (REPAIR_AGGREGATE_PR,),
    ).fetchone()
    assert row is not None
    return dict(row)


@pytest.fixture
def repair_scenario(tmp_path: Path, github: FakeGitHub) -> Any:
    """A settling #3605 (three members) plus a bound custody #3615, with a
    real ``AggregatePrCoordinator``/``GitHubIntakeGate`` wired against the
    SAME database the custody was bound in.
    """

    database = _open_database(tmp_path)
    _seed_settling_aggregate_with_repair_lineage(database)
    record = _begin_repair_custody(database, github)
    assert record.state == "accepting"
    assert record.custody_revision == 1
    git = _repair_git()
    agg = AggregatePrCoordinator(
        projects=PROJECTS, github=github, git=git, database=database,
        now=lambda: REPAIR_NOW,
    )
    gate = GitHubIntakeGate(
        projects=PROJECTS, github=github, database=database, git=git
    )
    yield agg, database, github, git, gate, record
    database.close()


def test_intake_admits_a_repair_custody_stack_member(repair_scenario: Any) -> None:
    """(1) A candidate whose branch differs from #3615 is admitted as a
    stack member of #3615, with a binding revision equal to the custody's
    own ``custody_revision`` -- and the aggregate row stays byte-identical.
    """

    _agg, database, github, _git, gate, record = repair_scenario
    before = _aggregate_row_snapshot(database)
    github.open_pulls = (
        open_summary(number=REPAIR_PR, head_sha=REPAIR_HEAD, head_ref=REPAIR_BRANCH),
    )
    manifest = candidate_manifest(
        candidate_sha=REPAIR_MEMBER_CANDIDATE,
        base_sha=REPAIR_MEMBER_BASE,
        branch=REPAIR_STACK_BRANCH,
    )
    binding = gate.validate("demo", manifest)
    assert binding is not None
    assert binding.aggregate_pr_number == REPAIR_PR
    assert binding.aggregate_revision == record.custody_revision
    assert binding.aggregate_head_sha == REPAIR_HEAD
    assert binding.repository == REPOSITORY
    assert binding.branch == REPAIR_BRANCH
    # Sol correction 558fe7f6 packet 1: the binding also carries the
    # exact durable custody ATTEMPT identity, not merely its revision.
    assert binding.custody_id == record.custody_id
    assert _aggregate_row_snapshot(database) == before


def test_own_branch_repair_candidate_proves_founding_authority(
    repair_scenario: Any,
) -> None:
    """The own-branch path re-proves founding authority against the LIVE
    repair row too, exactly as it does for the aggregate.
    """

    _agg, _database, github, _git, gate, _record = repair_scenario
    github.open_pulls = (
        open_summary(number=REPAIR_PR, head_sha=REPAIR_HEAD, head_ref=REPAIR_BRANCH),
    )
    manifest = candidate_manifest(
        candidate_sha=REPAIR_HEAD, base_sha=REPAIR_MEMBER_BASE, branch=REPAIR_BRANCH
    )
    # The repair custody's founding candidate IS its live head (seeded by
    # ``CiRepairCustody.begin``), so founding authority does NOT refuse it
    # and the ordinary own-PR checks admit it as the founding review
    # (``validate`` returns ``None``: not a stack member, an ordinary
    # own-PR review of the repair PR's own branch).
    assert gate.validate("demo", manifest) is None

    # A DIFFERENT head on that same branch is refused -- head drift, not
    # silently admitted as an ordinary review.
    github.full_pulls[REPAIR_PR] = open_pull(
        number=REPAIR_PR, head_sha=_repair_sha("rmoved"), head_ref=REPAIR_BRANCH
    )
    github.open_pulls = (
        open_summary(
            number=REPAIR_PR, head_sha=_repair_sha("rmoved"), head_ref=REPAIR_BRANCH
        ),
    )
    drifted_manifest = candidate_manifest(
        candidate_sha=_repair_sha("rmoved"),
        base_sha=REPAIR_MEMBER_BASE,
        branch=REPAIR_BRANCH,
    )
    from hermes_orchestrator.review_intake import AggregatePrHeadDrifted

    with pytest.raises(AggregatePrHeadDrifted):
        gate.validate("demo", drifted_manifest)


def _admit_repair_member(
    database: Database,
    *,
    custody_revision: int = 1,
    custody_id: str | None = None,
) -> None:
    """Seed the review row a repair-custody stack member's incorporation
    consumes.

    Sol correction 558fe7f6 packet 1: ``custody_id``, when given, is
    persisted onto the review row's own ``custody_id`` column exactly as
    ``ReviewService.record_verdict_in`` would at real admission -- every
    caller with a live ``ci_repair_custody`` row in scope passes its own
    ``custody_id`` here, so ``_bound_member_review``'s narrowed identity
    check is satisfied. ``None`` (the default) reproduces a pre-0118
    admission -- exercised deliberately by the abandoned-custody refusal
    tests below, which admit the member UNDER the abandoned row's own
    identity and must therefore never pass the LIVE row's id here.
    """

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviews(review_id, project_key, issue_id, "
            "event_id, repository, branch, pr_number, reviewed_sha, "
            "state, merge_sha, reason, projection_json, created_at, "
            "updated_at, stack_state, aggregate_pr_number, "
            "aggregate_revision, custody_id) VALUES "
            "('review:demo:evt-repair-member', "
            "'demo', 'ENG-364', 'evt-repair-member', ?, ?, ?, ?, "
            "'approved', NULL, NULL, NULL, '2026-09-17T00:00:00+00:00', "
            "'2026-09-17T00:00:00+00:00', 'pending', ?, ?, ?)",
            (
                REPOSITORY,
                REPAIR_STACK_BRANCH,
                REPAIR_PR,
                REPAIR_MEMBER_CANDIDATE,
                REPAIR_PR,
                custody_revision,
                custody_id,
            ),
        )
        connection.execute(
            "INSERT INTO merge_settlements(settlement_id, project_key, "
            "issue_id, event_id, repository, branch, pr_number, base_sha, "
            "candidate_sha, thread_id, thread_generation, "
            "manifest_version, path, state, created_at, updated_at) "
            "VALUES ('review:demo:evt-repair-member', 'demo', 'ENG-364', "
            "'evt-repair-member', ?, ?, ?, ?, ?, 'thr', 1, 1, 'guarded', "
            "'recorded', '2026-09-17T00:00:00+00:00', "
            "'2026-09-17T00:00:00+00:00')",
            (
                REPOSITORY,
                REPAIR_STACK_BRANCH,
                REPAIR_PR,
                REPAIR_MEMBER_BASE,
                REPAIR_MEMBER_CANDIDATE,
            ),
        )


def test_prepare_push_stack_records_the_repair_member(repair_scenario: Any) -> None:
    """(2) prepare -> push -> stack records the member under pr_number
    3615 and advances the repair row's head/revision; the aggregate row
    is untouched.
    """

    agg, database, github, _git, _gate, _record = repair_scenario
    _admit_repair_member(database, custody_id=_record.custody_id)
    before = _aggregate_row_snapshot(database)

    intent = agg.prepare(
        "demo",
        pr_number=REPAIR_PR,
        candidate_sha=REPAIR_MEMBER_CANDIDATE,
        combined_head_sha=REPAIR_COMBINED_HEAD,
        expected_revision=1,
    )
    assert intent.pr_number == REPAIR_PR
    assert intent.state == "pending"

    github.full_pulls[REPAIR_PR] = open_pull(
        number=REPAIR_PR, head_sha=REPAIR_COMBINED_HEAD, head_ref=REPAIR_BRANCH
    )
    member = agg.stack(
        "demo",
        pr_number=REPAIR_PR,
        candidate_sha=REPAIR_MEMBER_CANDIDATE,
        combined_head_sha=REPAIR_COMBINED_HEAD,
    )
    assert member.pr_number == REPAIR_PR
    assert member.candidate_sha == REPAIR_MEMBER_CANDIDATE
    assert member.stacked_head_sha == REPAIR_COMBINED_HEAD
    assert member.state == "stacked"

    row = database.execute(
        "SELECT * FROM ci_repair_custody WHERE project_key = 'demo' AND "
        "pr_number = ?",
        (REPAIR_PR,),
    ).fetchone()
    assert row["head_sha"] == REPAIR_COMBINED_HEAD
    assert row["revision"] == 2
    assert row["intent_state"] == "none"
    assert _aggregate_row_snapshot(database) == before
    assert [m.pr_number for m in agg.members("demo", REPAIR_PR)] == [REPAIR_PR]
    # The aggregate's own three seeded members are untouched -- stacking
    # onto the repair PR recorded nothing under #3605.
    assert len(agg.members("demo", REPAIR_AGGREGATE_PR)) == 3


def test_prepare_push_stack_records_a_pre_118_member_with_null_custody_id(
    repair_scenario: Any,
) -> None:
    """G1: a review row admitted before migration 0118 (``custody_id``
    NULL, the ``_admit_repair_member`` default) prepares and stacks onto
    the LIVE repair custody exactly as it did before this correction --
    zero fabricated ``STACK_BINDING_CUSTODY_REPLACED`` refusals for a
    legacy row that was never actually replaced. Byte-for-byte the same
    assertions as ``test_prepare_push_stack_records_the_repair_member``,
    only the persisted ``custody_id`` differs.
    """

    agg, database, github, _git, _gate, _record = repair_scenario
    _admit_repair_member(database, custody_id=None)
    before = _aggregate_row_snapshot(database)

    intent = agg.prepare(
        "demo",
        pr_number=REPAIR_PR,
        candidate_sha=REPAIR_MEMBER_CANDIDATE,
        combined_head_sha=REPAIR_COMBINED_HEAD,
        expected_revision=1,
    )
    assert intent.pr_number == REPAIR_PR
    assert intent.state == "pending"

    github.full_pulls[REPAIR_PR] = open_pull(
        number=REPAIR_PR, head_sha=REPAIR_COMBINED_HEAD, head_ref=REPAIR_BRANCH
    )
    member = agg.stack(
        "demo",
        pr_number=REPAIR_PR,
        candidate_sha=REPAIR_MEMBER_CANDIDATE,
        combined_head_sha=REPAIR_COMBINED_HEAD,
    )
    assert member.pr_number == REPAIR_PR
    assert member.candidate_sha == REPAIR_MEMBER_CANDIDATE
    assert member.stacked_head_sha == REPAIR_COMBINED_HEAD
    assert member.state == "stacked"

    row = database.execute(
        "SELECT * FROM ci_repair_custody WHERE project_key = 'demo' AND "
        "pr_number = ?",
        (REPAIR_PR,),
    ).fetchone()
    assert row["head_sha"] == REPAIR_COMBINED_HEAD
    assert row["revision"] == 2
    assert row["intent_state"] == "none"
    assert _aggregate_row_snapshot(database) == before
    assert [m.pr_number for m in agg.members("demo", REPAIR_PR)] == [REPAIR_PR]


def test_stale_custody_revision_refuses_with_zero_writes(repair_scenario: Any) -> None:
    """(3a) A stale custody revision refuses ``prepare`` with zero writes."""

    agg, database, _github, _git, _gate, _record = repair_scenario
    _admit_repair_member(database, custody_id=_record.custody_id)
    before = database.execute(
        "SELECT * FROM ci_repair_custody WHERE project_key = 'demo' AND "
        "pr_number = ?",
        (REPAIR_PR,),
    ).fetchone()
    before = dict(before)
    with pytest.raises(AggregatePrRevisionStale):
        agg.prepare(
            "demo",
            pr_number=REPAIR_PR,
            candidate_sha=REPAIR_MEMBER_CANDIDATE,
            combined_head_sha=REPAIR_COMBINED_HEAD,
            expected_revision=99,
        )
    after = database.execute(
        "SELECT * FROM ci_repair_custody WHERE project_key = 'demo' AND "
        "pr_number = ?",
        (REPAIR_PR,),
    ).fetchone()
    assert dict(after) == before


def test_repair_head_drift_refuses_with_zero_writes(repair_scenario: Any) -> None:
    """(3b) A drifted live head refuses ``prepare`` with zero writes."""

    agg, database, github, _git, _gate, _record = repair_scenario
    _admit_repair_member(database, custody_id=_record.custody_id)
    github.full_pulls[REPAIR_PR] = open_pull(
        number=REPAIR_PR, head_sha=_repair_sha("rdrifted"), head_ref=REPAIR_BRANCH
    )
    before = dict(
        database.execute(
            "SELECT * FROM ci_repair_custody WHERE project_key = 'demo' AND "
            "pr_number = ?",
            (REPAIR_PR,),
        ).fetchone()
    )
    with pytest.raises(StackMemberRejected):
        agg.prepare(
            "demo",
            pr_number=REPAIR_PR,
            candidate_sha=REPAIR_MEMBER_CANDIDATE,
            combined_head_sha=REPAIR_COMBINED_HEAD,
            expected_revision=1,
        )
    after = dict(
        database.execute(
            "SELECT * FROM ci_repair_custody WHERE project_key = 'demo' AND "
            "pr_number = ?",
            (REPAIR_PR,),
        ).fetchone()
    )
    assert after == before


def _real_git_moved_branch_head(root: Path) -> str:
    """INFRA-480: move the repair PR's branch on a REAL bare remote and
    return the live tip, exactly as ``git ls-remote`` would report it --
    the head a Builder's deliberate force-push (or anyone's push) leaves,
    which is neither the tracked prior head nor the intended combined
    head.
    """

    import subprocess

    def git(*args: str, cwd: Path) -> str:
        return subprocess.run(
            ["git", *args], cwd=cwd, check=True, capture_output=True,
            text=True,
        ).stdout.strip()

    remote = root / "origin.git"
    clone = root / "clone"
    remote.mkdir(parents=True)
    git("init", "--bare", "-q", cwd=remote)
    git("clone", "-q", str(remote), str(clone), cwd=root)
    git("config", "user.email", "t@example.invalid", cwd=clone)
    git("config", "user.name", "t", cwd=clone)
    git("checkout", "-q", "-b", REPAIR_BRANCH, cwd=clone)
    (clone / "fix.txt").write_text("moved by someone else\n")
    git("add", "fix.txt", cwd=clone)
    git("commit", "-q", "-m", "moved", cwd=clone)
    git("push", "-q", "origin", REPAIR_BRANCH, cwd=clone)
    line = git("ls-remote", str(remote), f"refs/heads/{REPAIR_BRANCH}", cwd=root)
    return line.split()[0]


def test_repair_reconcile_supersedes_a_drifted_intent_so_abandon_succeeds(
    repair_scenario: Any, tmp_path: Path
) -> None:
    """INFRA-480: the previously stranded pair. A pending ci-repair
    publication intent whose live head is neither the prior nor the
    intended head used to stay pending (``head_drift``), and
    ``CiRepairCustody.abandon`` refuses while an intent is live -- no
    supported command cleared it. ``reconcile`` now supersedes it by the
    SAME rule as the aggregate path (INFRA-445), names the commands that
    clear what remains, and ``abandon`` is then accepted.
    """

    agg, database, github, _git, _gate, record = repair_scenario
    _admit_repair_member(database, custody_id=record.custody_id)
    agg.prepare(
        "demo", pr_number=REPAIR_PR, candidate_sha=REPAIR_MEMBER_CANDIDATE,
        combined_head_sha=REPAIR_COMBINED_HEAD, expected_revision=1,
    )
    moved = _real_git_moved_branch_head(tmp_path / "remote")
    assert moved not in (REPAIR_HEAD, REPAIR_COMBINED_HEAD)
    github.full_pulls[REPAIR_PR] = open_pull(
        number=REPAIR_PR, head_sha=moved, head_ref=REPAIR_BRANCH
    )
    before = _repair_row_by_custody_id(database, record.custody_id)
    assert before["intent_state"] == "pending"

    report = agg.reconcile("demo", pr_number=REPAIR_PR)
    assert report.action == "intent_superseded"
    assert moved in report.detail
    # Every command the report names must be one that clears the state.
    assert "ci-repair-abandon" in report.detail
    assert f"restore {REPAIR_BRANCH!r} to the tracked head {REPAIR_HEAD}" in (
        report.detail
    )

    after = _repair_row_by_custody_id(database, record.custody_id)
    intent_columns = {
        "intent_state": "none",
        "intent_prior_head_sha": None,
        "intent_head_sha": None,
        "intent_candidate_sha": None,
        "intent_review_id": None,
        "intent_renewed_review_id": None,
        "intent_created_at": None,
    }
    assert {k: after[k] for k in intent_columns} == intent_columns
    # Only the intent is cleared: tracked head, revisions and state are
    # exactly as they were.
    unchanged = {k: v for k, v in before.items() if k not in intent_columns}
    unchanged.pop("updated_at")
    assert {k: after[k] for k in unchanged} == unchanged
    assert agg.members("demo", REPAIR_PR) == ()

    # A second reconcile is idempotent.
    assert agg.reconcile("demo", pr_number=REPAIR_PR).action == "no_intent"

    service = CiRepairCustody(
        projects=PROJECTS, github=github, database=database,
        window=CiWindow(
            database=database, status=_NeverCalledStatus(),
            now=lambda: REPAIR_NOW,
        ),
        now=lambda: REPAIR_NOW,
    )
    abandoned = service.abandon(
        "demo", REPAIR_PR,
        expected_custody_revision=int(after["custody_revision"]),
        expected_merger_thread_id=REPAIR_MERGER_THREAD_ID,
        expected_merger_generation=REPAIR_MERGER_GENERATION,
        reason="branch moved", by="merger",
    )
    assert abandoned.state == "abandoned"


def test_binding_taken_under_the_aggregate_refuses_onto_the_repair_pr(
    repair_scenario: Any,
) -> None:
    """(3c) A review admitted under the AGGREGATE (#3605) never
    incorporates onto the repair custody's pull request (#3615): the
    binding compare-and-set is keyed by ``(pr_number, designation
    revision)`` and refuses with zero writes.
    """

    agg, database, _github, _git, _gate, _record = repair_scenario
    _insert_review(
        database,
        review_id="review:demo:evt-wrong-target",
        issue_id="ENG-365",
        event_id="evt-wrong-target",
        branch=REPAIR_STACK_BRANCH,
        pr_number=REPAIR_AGGREGATE_PR,
        reviewed_sha=REPAIR_MEMBER_CANDIDATE,
        state="approved",
        stack_state="pending",
        aggregate_pr_number=REPAIR_AGGREGATE_PR,
        aggregate_revision=REPAIR_DESIGNATION_REV,
        base_sha=REPAIR_MEMBER_BASE,
    )
    before = dict(
        database.execute(
            "SELECT * FROM ci_repair_custody WHERE project_key = 'demo' AND "
            "pr_number = ?",
            (REPAIR_PR,),
        ).fetchone()
    )
    with pytest.raises(StackMemberRejected):
        agg.prepare(
            "demo",
            pr_number=REPAIR_PR,
            candidate_sha=REPAIR_MEMBER_CANDIDATE,
            combined_head_sha=REPAIR_COMBINED_HEAD,
            expected_revision=1,
        )
    after = dict(
        database.execute(
            "SELECT * FROM ci_repair_custody WHERE project_key = 'demo' AND "
            "pr_number = ?",
            (REPAIR_PR,),
        ).fetchone()
    )
    assert after == before


def test_finalize_requires_founder_approval_then_authorizes_the_head(
    repair_scenario: Any,
) -> None:
    """(4) finalize on the repair PR requires the founding review's
    approval and no pending intent, then sets state 'finalizing' with
    ``finalized_head_sha``.
    """

    agg, database, _github, _git, _gate, record = repair_scenario

    # Coordinator clarification (mandatory acceptance boundary): ``begin``
    # now REQUIRES the founding review to already exist and be approved,
    # and binds it as ``founding_review_id`` atomically -- there is no
    # NULL window for a repair row to observe here. The fixture's
    # ``_begin_repair_custody`` already seeded and bound it.
    assert record.founding_review_id == REPAIR_FOUNDING_REVIEW_ID

    # A founder that stops being approved (a real, expected transition --
    # e.g. corrected or superseded) still refuses finalize, exactly as
    # the aggregate's own founding-authority fence does.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE reviews SET state = 'corrections_required' WHERE "
            "review_id = ?",
            (REPAIR_FOUNDING_REVIEW_ID,),
        )
    with pytest.raises(AggregateFounderUnapproved):
        agg.finalize("demo", pr_number=REPAIR_PR, expected_revision=1)

    # Restore the approval.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE reviews SET state = 'approved' WHERE review_id = ?",
            (REPAIR_FOUNDING_REVIEW_ID,),
        )

    target = agg.finalize("demo", pr_number=REPAIR_PR, expected_revision=1)
    assert isinstance(target, CustodyTarget)
    assert target.kind == "repair"
    assert target.pr_number == REPAIR_PR
    assert target.row["state"] == "finalizing"
    assert target.row["finalized_head_sha"] == REPAIR_HEAD

    # A replay at the same head/revision is a no-op.
    replay = agg.finalize("demo", pr_number=REPAIR_PR, expected_revision=2)
    assert replay.row["state"] == "finalizing"

    # A DIFFERENT (stale) expected revision against an already-finalizing
    # row is not a replay -- it is refused, never a silent second
    # authorization.
    with pytest.raises(AggregatePrNotFinalized):
        agg.finalize("demo", pr_number=REPAIR_PR, expected_revision=1)

    row = database.execute(
        "SELECT * FROM ci_repair_custody WHERE project_key = 'demo' AND "
        "pr_number = ?",
        (REPAIR_PR,),
    ).fetchone()
    assert row["state"] == "finalizing"
    assert row["finalized_head_sha"] == REPAIR_HEAD


def test_release_and_designate_still_refuse_around_the_repair_custody(
    repair_scenario: Any,
) -> None:
    """(5) After all of the above, ``release('demo')`` still refuses (the
    aggregate's own three members are stacked) and
    ``designate('demo', 3615)`` still raises ``AggregatePrConflict`` (the
    aggregate designation is still live) -- the repair custody never
    substitutes for, or is confused with, the aggregate designation.
    """

    agg, _database, _github, _git, _gate, _record = repair_scenario
    with pytest.raises(AggregatePrConflict):
        agg.release("demo")
    with pytest.raises(AggregatePrConflict):
        agg.designate("demo", REPAIR_PR, by="operator")


def test_repair_custody_finalize_refuses_stale_and_wrong_state(
    repair_scenario: Any,
) -> None:
    """Finalize also refuses a stale expected revision, and refuses when
    the custody is not in a finalizable state at all.
    """

    agg, _database, _github, _git, _gate, _record = repair_scenario
    with pytest.raises(AggregatePrRevisionStale):
        agg.finalize("demo", pr_number=REPAIR_PR, expected_revision=99)
    # A pr_number naming neither the live repair row nor the live
    # aggregate designation falls through to the aggregate's own
    # pr_number compare-and-set, which refuses it as a conflict -- see
    # the caveat about this fallback in the final report.
    with pytest.raises(AggregatePrConflict):
        agg.finalize("demo", pr_number=424242, expected_revision=1)


# --- INFRA-364: prove_stack_admission / consume_admitted_binding as a ------
# --- custody target (MergerTurnService's approval-path admission gate) ----
#
# ``merger_turns.py`` calls these two module-level functions verbatim at
# its three admission chokepoints (submit-review prevalidation and
# settlement-resume binding consumption); neither function's SIGNATURE
# changes here, so ``merger_turns.py`` needs no edit.


def _repair_row_snapshot(database: Database) -> dict[str, Any]:
    row = database.execute(
        "SELECT * FROM ci_repair_custody WHERE project_key = 'demo' AND "
        "pr_number = ?",
        (REPAIR_PR,),
    ).fetchone()
    assert row is not None
    return dict(row)


def test_prove_stack_admission_admits_a_repair_stack_candidate(
    repair_scenario: Any,
) -> None:
    """``prove_stack_admission`` proves the repair binding exactly as it
    proves the aggregate one -- same identity checks, same translated
    self-resolving/structural vocabulary -- and never writes (it is
    read-only regardless of outcome)."""

    _agg, database, github, _git, _gate, record = repair_scenario
    before = _repair_row_snapshot(database)
    binding = prove_stack_admission(
        database=database, github=github, project=PROJECTS["demo"],
        project_key="demo", candidate_branch=REPAIR_STACK_BRANCH,
    )
    assert binding is not None
    assert binding.aggregate_pr_number == REPAIR_PR
    assert binding.aggregate_revision == record.custody_revision
    assert binding.aggregate_head_sha == REPAIR_HEAD
    assert binding.repository == REPOSITORY
    assert binding.branch == REPAIR_BRANCH
    assert _repair_row_snapshot(database) == before


def test_prove_stack_admission_is_none_for_the_repair_prs_own_branch(
    repair_scenario: Any,
) -> None:
    """Zero GitHub reads for the founding candidate's own branch."""

    _agg, database, github, _git, _gate, _record = repair_scenario
    calls_before = len(github.get_calls)
    binding = prove_stack_admission(
        database=database, github=github, project=PROJECTS["demo"],
        project_key="demo", candidate_branch=REPAIR_BRANCH,
    )
    assert binding is None
    assert len(github.get_calls) == calls_before


def test_prove_stack_admission_refuses_a_drifted_repair_head(
    repair_scenario: Any,
) -> None:
    """A live head that has moved out of band from the tracked repair
    row is the self-resolving window, not a structural refusal."""

    _agg, database, github, _git, _gate, _record = repair_scenario
    github.full_pulls[REPAIR_PR] = open_pull(
        number=REPAIR_PR, head_sha=_repair_sha("rdrifted-prove"),
        head_ref=REPAIR_BRANCH,
    )
    with pytest.raises(StackBaseUnproven):
        prove_stack_admission(
            database=database, github=github, project=PROJECTS["demo"],
            project_key="demo", candidate_branch=REPAIR_STACK_BRANCH,
        )


def test_consume_admitted_binding_consumes_a_repair_binding(
    repair_scenario: Any,
) -> None:
    """The durable binding recorded at admission is returned verbatim
    (never re-proved, never written) once it matches the LIVE repair
    custody's own revision."""

    _agg, database, _github, _git, _gate, record = repair_scenario
    before = _repair_row_snapshot(database)
    durable = StackAdmissionBinding(
        aggregate_pr_number=REPAIR_PR,
        aggregate_revision=record.custody_revision,
        aggregate_head_sha=REPAIR_HEAD,
        repository=REPOSITORY,
        branch=REPAIR_BRANCH,
    )
    consumed = consume_admitted_binding(
        database=database, project_key="demo",
        candidate_branch=REPAIR_STACK_BRANCH, durable=durable,
    )
    assert consumed == durable
    assert _repair_row_snapshot(database) == before


def test_consume_admitted_binding_refuses_a_stale_custody_revision(
    repair_scenario: Any,
) -> None:
    """A binding admitted under a custody revision the repair row has
    since moved past refuses, retained, with zero writes."""

    _agg, database, _github, _git, _gate, record = repair_scenario
    before = _repair_row_snapshot(database)
    durable = StackAdmissionBinding(
        aggregate_pr_number=REPAIR_PR,
        aggregate_revision=record.custody_revision + 1,
        aggregate_head_sha=REPAIR_HEAD,
        repository=REPOSITORY,
        branch=REPAIR_BRANCH,
    )
    with pytest.raises(StackBindingUnavailable, match="retained and refused"):
        consume_admitted_binding(
            database=database, project_key="demo",
            candidate_branch=REPAIR_STACK_BRANCH, durable=durable,
        )
    assert _repair_row_snapshot(database) == before


def test_consume_admitted_binding_refuses_a_binding_naming_the_aggregate(
    repair_scenario: Any,
) -> None:
    """A binding naming the AGGREGATE pull request while only the repair
    custody is live (the aggregate is ``settling``, not an OPEN state)
    refuses -- retained, zero writes -- exactly the "no live aggregate
    designation" wording the pure-aggregate path has always used."""

    _agg, database, _github, _git, _gate, _record = repair_scenario
    before_repair = _repair_row_snapshot(database)
    before_aggregate = _aggregate_row_snapshot(database)
    durable = StackAdmissionBinding(
        aggregate_pr_number=REPAIR_AGGREGATE_PR,
        aggregate_revision=REPAIR_DESIGNATION_REV,
        aggregate_head_sha=REPAIR_ORIGIN_SHA,
        repository=REPOSITORY,
        branch=REPAIR_AGGREGATE_BRANCH,
    )
    with pytest.raises(
        StackBindingUnavailable, match="no live aggregate designation"
    ):
        consume_admitted_binding(
            database=database, project_key="demo",
            candidate_branch="feature/unrelated", durable=durable,
        )
    assert _repair_row_snapshot(database) == before_repair
    assert _aggregate_row_snapshot(database) == before_aggregate


def test_consume_admitted_binding_refuses_a_binding_naming_a_missing_repair_pr(
    coordinator: Any, github: FakeGitHub
) -> None:
    """The vice versa: a binding names a pull request that is neither the
    live ACCEPTING aggregate's own number nor any live repair custody --
    the fallback reproduces the aggregate path's exact prior "a DIFFERENT
    pull request is live" wording, byte-for-byte, naming the real live
    aggregate designation instead."""

    agg, database = coordinator
    _designated(agg, database, github)
    durable = StackAdmissionBinding(
        aggregate_pr_number=3615,
        aggregate_revision=1,
        aggregate_head_sha=CANDIDATE,
        repository=REPOSITORY,
        branch="feature/some-repair-branch",
    )
    with pytest.raises(
        StackBindingUnavailable, match=r"the live designation is #14"
    ):
        consume_admitted_binding(
            database=database, project_key="demo",
            candidate_branch="feature/unrelated", durable=durable,
        )


def test_consume_admitted_binding_refuses_an_abandoned_repair_custody(
    repair_scenario: Any,
) -> None:
    """A binding admitted while the repair custody was live still refuses
    once that custody has been abandoned (or consumed) -- retained, zero
    writes, never silently rebound onto whatever comes next."""

    _agg, database, _github, _git, _gate, record = repair_scenario
    with database.transaction() as connection:
        connection.execute(
            "UPDATE ci_repair_custody SET state = 'abandoned', "
            "custody_revision = custody_revision + 1 WHERE project_key = "
            "'demo' AND pr_number = ?",
            (REPAIR_PR,),
        )
    before = _repair_row_snapshot(database)
    durable = StackAdmissionBinding(
        aggregate_pr_number=REPAIR_PR,
        aggregate_revision=record.custody_revision,
        aggregate_head_sha=REPAIR_HEAD,
        repository=REPOSITORY,
        branch=REPAIR_BRANCH,
    )
    with pytest.raises(
        StackBindingUnavailable, match="no live aggregate designation"
    ):
        consume_admitted_binding(
            database=database, project_key="demo",
            candidate_branch="feature/unrelated", durable=durable,
        )
    assert _repair_row_snapshot(database) == before


def test_prove_and_consume_still_serve_the_pure_aggregate_path(
    coordinator: Any, github: FakeGitHub
) -> None:
    """Baseline: routing through ``custody_target_for_pull`` changes
    nothing observable for the classic (no repair custody ever bound)
    aggregate path -- success, and the stale-revision refusal."""

    agg, database = coordinator
    designation = _designated(agg, database, github)
    binding = prove_stack_admission(
        database=database, github=github, project=PROJECTS["demo"],
        project_key="demo", candidate_branch="feature/dscr-3148",
    )
    assert binding is not None
    assert binding.aggregate_pr_number == 14
    assert binding.aggregate_revision == designation.designation_revision
    consumed = consume_admitted_binding(
        database=database, project_key="demo",
        candidate_branch="feature/dscr-3148", durable=binding,
    )
    assert consumed == binding
    stale = StackAdmissionBinding(
        aggregate_pr_number=14,
        aggregate_revision=designation.designation_revision + 1,
        aggregate_head_sha=CANDIDATE,
        repository=REPOSITORY,
        branch="feature/eng-9",
    )
    with pytest.raises(StackBindingUnavailable, match="retained and refused"):
        consume_admitted_binding(
            database=database, project_key="demo",
            candidate_branch="feature/dscr-3148", durable=stale,
        )


# --- INFRA-364: ci_repair_custody's ``(project_key, pr_number, custody_id)``
# --- primary key -- a terminal (abandoned/consumed) row for the SAME pull
# --- request is retained as durable history beside a freshly re-bound live
# --- one, so every repair operation must resolve the LIVE row by its own
# --- ``custody_id`` and never read or write a history row that merely
# --- shares the ``pr_number``. ----------------------------------------------


class _AlwaysSuccessStatus:
    """A CI status port answering ``success`` for every exact head."""

    def check(self, project_slug: str, branch: str, merge_sha: str) -> CiCheck:
        return CiCheck(outcome="success", reason="every workflow succeeded")


def _rebegin_repair_custody(database: Database, github: FakeGitHub) -> Any:
    """A FRESH ``begin`` for the SAME pull request, reusing the still-
    approved founding review and ready reviewer channel -- the legitimate
    abandon-then-rebind recovery path ``begin`` documents."""

    window = CiWindow(
        database=database, status=_NeverCalledStatus(), now=lambda: REPAIR_NOW
    )
    service = CiRepairCustody(
        projects=PROJECTS, github=github, database=database, window=window,
        now=lambda: REPAIR_NOW,
    )
    return service.begin(
        "demo",
        REPAIR_PR,
        expected_head=REPAIR_HEAD,
        aggregate_pr_number=REPAIR_AGGREGATE_PR,
        expected_aggregate_designation_revision=REPAIR_DESIGNATION_REV,
        unresolved_merge_sha=REPAIR_SUCCESSOR_SHA,
        expected_merger_thread_id=REPAIR_MERGER_THREAD_ID,
        expected_merger_generation=REPAIR_MERGER_GENERATION,
        by="merger",
    )


def _repair_row_by_custody_id(database: Database, custody_id: str) -> dict[str, Any]:
    row = database.execute(
        "SELECT * FROM ci_repair_custody WHERE project_key = 'demo' AND "
        "pr_number = ? AND custody_id = ?",
        (REPAIR_PR, custody_id),
    ).fetchone()
    assert row is not None
    return dict(row)


def _assert_abandoned_untouched(
    database: Database, abandoned_custody_id: str, abandoned_snapshot: dict[str, Any]
) -> None:
    assert (
        _repair_row_by_custody_id(database, abandoned_custody_id)
        == abandoned_snapshot
    )


@pytest.fixture
def abandoned_and_live_repair_scenario(tmp_path: Path, github: FakeGitHub) -> Any:
    """A settling #3605 plus TWO ``ci_repair_custody`` rows for the SAME
    #3615: an ABANDONED one (durable history) and a freshly re-bound LIVE
    one, both starting at ``revision=1``/``custody_revision=1`` and the
    SAME tracked head -- indistinguishable by anything except
    ``custody_id`` and ``state`` -- so any operation that resolves "the
    custody for #3615" without binding ``custody_id`` could silently read
    or write the WRONG one.
    """

    database = _open_database(tmp_path)
    _seed_settling_aggregate_with_repair_lineage(database)
    first = _begin_repair_custody(database, github)
    assert first.state == "accepting"

    service = CiRepairCustody(
        projects=PROJECTS, github=github, database=database,
        window=CiWindow(
            database=database, status=_NeverCalledStatus(), now=lambda: REPAIR_NOW
        ),
        now=lambda: REPAIR_NOW,
    )
    abandoned = service.abandon(
        "demo", REPAIR_PR, expected_custody_revision=first.custody_revision,
        expected_merger_thread_id=REPAIR_MERGER_THREAD_ID,
        expected_merger_generation=REPAIR_MERGER_GENERATION,
        reason="superseded for the fixture", by="operator",
    )
    assert abandoned.state == "abandoned"
    abandoned_custody_id = str(abandoned.custody_id)
    abandoned_snapshot = _repair_row_by_custody_id(database, abandoned_custody_id)

    live = _rebegin_repair_custody(database, github)
    assert live.state == "accepting"
    assert live.custody_id != abandoned_custody_id
    assert live.revision == 1
    assert live.custody_revision == 1
    assert live.head_sha == abandoned_snapshot["head_sha"]

    git = _repair_git()
    agg = AggregatePrCoordinator(
        projects=PROJECTS, github=github, git=git, database=database,
        now=lambda: REPAIR_NOW,
    )
    gate = GitHubIntakeGate(
        projects=PROJECTS, github=github, database=database, git=git
    )
    yield (
        agg, database, github, git, gate, live, abandoned_custody_id,
        abandoned_snapshot,
    )
    database.close()


def test_prepare_stack_finalize_and_gate_operate_only_on_the_live_repair_row(
    abandoned_and_live_repair_scenario: Any,
) -> None:
    """The full prepare -> push -> stack -> finalize -> gate prove/consume
    cycle runs against the LIVE repair custody while an ABANDONED history
    row for the SAME pull request, at the SAME identity, sits beside it --
    and never reads or writes it, at any step.
    """

    (
        agg, database, github, _git, _gate, live, abandoned_id, abandoned_before,
    ) = abandoned_and_live_repair_scenario

    _admit_repair_member(database, custody_id=live.custody_id)
    _assert_abandoned_untouched(database, abandoned_id, abandoned_before)

    intent = agg.prepare(
        "demo", pr_number=REPAIR_PR, candidate_sha=REPAIR_MEMBER_CANDIDATE,
        combined_head_sha=REPAIR_COMBINED_HEAD, expected_revision=1,
    )
    assert intent.pr_number == REPAIR_PR
    _assert_abandoned_untouched(database, abandoned_id, abandoned_before)

    github.full_pulls[REPAIR_PR] = open_pull(
        number=REPAIR_PR, head_sha=REPAIR_COMBINED_HEAD, head_ref=REPAIR_BRANCH
    )
    member = agg.stack(
        "demo", pr_number=REPAIR_PR, candidate_sha=REPAIR_MEMBER_CANDIDATE,
        combined_head_sha=REPAIR_COMBINED_HEAD,
    )
    assert member.state == "stacked"
    _assert_abandoned_untouched(database, abandoned_id, abandoned_before)
    live_row = _repair_row_by_custody_id(database, live.custody_id)
    assert live_row["head_sha"] == REPAIR_COMBINED_HEAD
    assert live_row["revision"] == 2

    finalized = agg.finalize("demo", pr_number=REPAIR_PR, expected_revision=2)
    assert finalized.row["state"] == "finalizing"
    assert finalized.row["finalized_head_sha"] == REPAIR_COMBINED_HEAD
    assert finalized.row["custody_id"] == live.custody_id
    _assert_abandoned_untouched(database, abandoned_id, abandoned_before)

    gate = AggregateMergeGate(
        database=database, obligations=lambda _pk: ("ci",),
        evidence=lambda: CiStatusEvidence(_AlwaysSuccessStatus()),
    )
    proven = gate.prove(
        "demo", repository=REPOSITORY, pr_number=REPAIR_PR, branch=REPAIR_BRANCH,
        combined_head_sha=REPAIR_COMBINED_HEAD,
        founding_review_id=REPAIR_FOUNDING_REVIEW_ID,
        founding_candidate_sha=REPAIR_HEAD,
    )
    assert isinstance(proven, MergeIntent)
    assert proven.pr_number == REPAIR_PR
    assert proven.designation_revision == live.custody_revision
    _assert_abandoned_untouched(database, abandoned_id, abandoned_before)

    consumed = gate.consume(proven)
    assert isinstance(consumed, MergeIntent)
    assert consumed.state == "merging"
    _assert_abandoned_untouched(database, abandoned_id, abandoned_before)


def test_prepare_refuses_a_revision_matching_only_the_abandoned_row(
    abandoned_and_live_repair_scenario: Any,
) -> None:
    """Once the live row has advanced (a member stacked, revision -> 2),
    an ``expected_revision=1`` -- which happens to be the ABANDONED row's
    own revision too, since both started fresh at 1 -- still refuses
    against the LIVE row's CURRENT revision, with zero writes. The
    operation is proven to compare against the live row's own state, never
    an incidentally-matching value on the history row beside it.
    """

    (
        agg, database, github, _git, _gate, live, abandoned_id, abandoned_before,
    ) = abandoned_and_live_repair_scenario

    _admit_repair_member(database, custody_id=live.custody_id)
    agg.prepare(
        "demo", pr_number=REPAIR_PR, candidate_sha=REPAIR_MEMBER_CANDIDATE,
        combined_head_sha=REPAIR_COMBINED_HEAD, expected_revision=1,
    )
    github.full_pulls[REPAIR_PR] = open_pull(
        number=REPAIR_PR, head_sha=REPAIR_COMBINED_HEAD, head_ref=REPAIR_BRANCH
    )
    agg.stack(
        "demo", pr_number=REPAIR_PR, candidate_sha=REPAIR_MEMBER_CANDIDATE,
        combined_head_sha=REPAIR_COMBINED_HEAD,
    )
    live_before = _repair_row_by_custody_id(database, live.custody_id)
    assert live_before["revision"] == 2
    assert abandoned_before["revision"] == 1

    with pytest.raises(AggregatePrRevisionStale):
        agg.finalize("demo", pr_number=REPAIR_PR, expected_revision=1)
    assert _repair_row_by_custody_id(database, live.custody_id) == live_before
    _assert_abandoned_untouched(database, abandoned_id, abandoned_before)


def test_finalize_refuses_a_drifted_head_beside_an_abandoned_row(
    abandoned_and_live_repair_scenario: Any,
) -> None:
    """A live head that has moved out of band refuses ``finalize`` with
    zero writes, and the check is proven to run against the LIVE row --
    never the abandoned one beside it, whose own tracked head is
    identical to the live row's PRIOR (undrifted) head."""

    (
        agg, database, github, _git, _gate, live, abandoned_id, abandoned_before,
    ) = abandoned_and_live_repair_scenario

    github.full_pulls[REPAIR_PR] = open_pull(
        number=REPAIR_PR, head_sha=_repair_sha("rdrifted-abandon-test"),
        head_ref=REPAIR_BRANCH,
    )
    with pytest.raises(AggregatePrHeadDrift):
        agg.finalize("demo", pr_number=REPAIR_PR, expected_revision=1)
    live_row = _repair_row_by_custody_id(database, live.custody_id)
    assert live_row["state"] == "accepting"
    assert live_row["revision"] == 1
    _assert_abandoned_untouched(database, abandoned_id, abandoned_before)


def test_reconcile_clears_only_the_live_rows_pending_intent(
    abandoned_and_live_repair_scenario: Any,
) -> None:
    """``reconcile``'s intent-clear UPDATE was safe only BY INVARIANT
    (``abandon`` refuses while an intent is pending, so a terminal row's
    own ``intent_state`` is always ``'none'``). This seeds a pending
    intent directly onto the ABANDONED row -- something the real
    ``CiRepairCustody`` API can never produce, deliberately violating
    that invariant -- to prove the fix holds on its own durable identity
    (``custody_id``), not merely on an invariant elsewhere in the system.
    """

    (
        agg, database, github, _git, _gate, live, abandoned_id, _abandoned_before,
    ) = abandoned_and_live_repair_scenario

    # Directly violate the invariant: the abandoned row gets its own
    # (never-real) pending intent, at the SAME prior/target heads the
    # live row's own intent will use below.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE ci_repair_custody SET intent_state = 'pending', "
            "intent_prior_head_sha = ?, intent_head_sha = ?, "
            "intent_candidate_sha = ?, intent_review_id = ?, "
            "intent_created_at = ? WHERE project_key = 'demo' AND "
            "pr_number = ? AND custody_id = ?",
            (
                REPAIR_HEAD, REPAIR_COMBINED_HEAD, REPAIR_MEMBER_CANDIDATE,
                REPAIR_FOUNDING_REVIEW_ID, REPAIR_NOW.isoformat(), REPAIR_PR,
                abandoned_id,
            ),
        )
    abandoned_with_pending_intent = _repair_row_by_custody_id(database, abandoned_id)
    assert abandoned_with_pending_intent["intent_state"] == "pending"

    # The LIVE row gets a REAL pending intent through ``prepare``.
    _admit_repair_member(database, custody_id=live.custody_id)
    agg.prepare(
        "demo", pr_number=REPAIR_PR, candidate_sha=REPAIR_MEMBER_CANDIDATE,
        combined_head_sha=REPAIR_COMBINED_HEAD, expected_revision=1,
    )
    live_prepared = _repair_row_by_custody_id(database, live.custody_id)
    assert live_prepared["intent_state"] == "pending"

    # The push never landed: the live pull request head is still the
    # prior head, so ``reconcile`` takes the "never pushed" branch --
    # exactly the UPDATE this follow-up scopes by ``custody_id``.
    github.full_pulls[REPAIR_PR] = open_pull(
        number=REPAIR_PR, head_sha=REPAIR_HEAD, head_ref=REPAIR_BRANCH
    )
    report = agg.reconcile("demo", pr_number=REPAIR_PR)
    assert report.action == "intent_cleared"

    live_after = _repair_row_by_custody_id(database, live.custody_id)
    assert live_after["intent_state"] == "none"
    assert live_after["intent_prior_head_sha"] is None

    # The abandoned row's (invariant-violating) pending intent is
    # UNTOUCHED -- the clear ran against the live row's own custody_id.
    assert (
        _repair_row_by_custody_id(database, abandoned_id)
        == abandoned_with_pending_intent
    )


def test_stack_refuses_a_member_admitted_under_an_abandoned_and_replaced_custody(
    abandoned_and_live_repair_scenario: Any,
) -> None:
    """Defense in depth, at the STACKING boundary: ``prepare``'s own new
    ``_bound_member_review`` guard (proven above by
    ``test_prepare_...``-style tests via ``_admit_repair_member``'s
    ``custody_id``) means a real pending intent can no longer be created
    for a review admitted under a replaced custody attempt. This proves
    ``_record_member_in``'s OWN re-proof at record time refuses on its
    own, independent of ``prepare`` -- by seeding the pending intent
    directly (never through ``prepare``, exactly as
    ``test_reconcile_clears_only_the_live_rows_pending_intent`` seeds its
    own invariant-violating intent), for a review whose persisted
    ``custody_id`` names the ABANDONED row while the intent lives on the
    LIVE one.
    """

    (
        agg, database, github, _git, _gate, live, abandoned_id, abandoned_before,
    ) = abandoned_and_live_repair_scenario

    _admit_repair_member(database, custody_id=abandoned_id)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE ci_repair_custody SET intent_state = 'pending', "
            "intent_prior_head_sha = ?, intent_head_sha = ?, "
            "intent_candidate_sha = ?, intent_review_id = ?, "
            "intent_created_at = ? WHERE project_key = 'demo' AND "
            "pr_number = ? AND custody_id = ?",
            (
                REPAIR_HEAD, REPAIR_COMBINED_HEAD, REPAIR_MEMBER_CANDIDATE,
                "review:demo:evt-repair-member", REPAIR_NOW.isoformat(),
                REPAIR_PR, live.custody_id,
            ),
        )
    live_before = _repair_row_by_custody_id(database, live.custody_id)
    github.full_pulls[REPAIR_PR] = open_pull(
        number=REPAIR_PR, head_sha=REPAIR_COMBINED_HEAD, head_ref=REPAIR_BRANCH
    )

    with pytest.raises(StackMemberRejected, match="custody") as excinfo:
        agg.stack(
            "demo", pr_number=REPAIR_PR, candidate_sha=REPAIR_MEMBER_CANDIDATE,
            combined_head_sha=REPAIR_COMBINED_HEAD,
        )
    assert excinfo.value.code == STACK_BINDING_CUSTODY_REPLACED
    # Zero writes: the live row's pending intent is exactly as seeded,
    # and the abandoned row beside it is untouched.
    assert _repair_row_by_custody_id(database, live.custody_id) == live_before
    _assert_abandoned_untouched(database, abandoned_id, abandoned_before)


def test_reconcile_refuses_completing_a_landed_push_for_a_replaced_custody(
    abandoned_and_live_repair_scenario: Any,
) -> None:
    """The identical defense in depth at the REPLAY/recovery boundary:
    ``reconcile``'s own crash-recovery completion (the ``'intent_
    completed'`` branch, sharing ``_record_member_in`` with ``stack``)
    refuses the same replaced-custody review rather than completing the
    member on resume, with zero writes anywhere.
    """

    (
        agg, database, github, _git, _gate, live, abandoned_id, abandoned_before,
    ) = abandoned_and_live_repair_scenario

    _admit_repair_member(database, custody_id=abandoned_id)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE ci_repair_custody SET intent_state = 'pending', "
            "intent_prior_head_sha = ?, intent_head_sha = ?, "
            "intent_candidate_sha = ?, intent_review_id = ?, "
            "intent_created_at = ? WHERE project_key = 'demo' AND "
            "pr_number = ? AND custody_id = ?",
            (
                REPAIR_HEAD, REPAIR_COMBINED_HEAD, REPAIR_MEMBER_CANDIDATE,
                "review:demo:evt-repair-member", REPAIR_NOW.isoformat(),
                REPAIR_PR, live.custody_id,
            ),
        )
    live_before = _repair_row_by_custody_id(database, live.custody_id)
    # The combined head is already live -- ``reconcile`` takes the
    # "pushed but not yet recorded" branch straight into
    # ``_record_member_in``, exactly as a resumed crash between the push
    # and ``stack`` would.
    github.full_pulls[REPAIR_PR] = open_pull(
        number=REPAIR_PR, head_sha=REPAIR_COMBINED_HEAD, head_ref=REPAIR_BRANCH
    )

    with pytest.raises(StackMemberRejected, match="custody") as excinfo:
        agg.reconcile("demo", pr_number=REPAIR_PR)
    assert excinfo.value.code == STACK_BINDING_CUSTODY_REPLACED
    assert _repair_row_by_custody_id(database, live.custody_id) == live_before
    _assert_abandoned_untouched(database, abandoned_id, abandoned_before)


def test_reconcile_completes_a_pre_118_member_with_null_custody_id(
    abandoned_and_live_repair_scenario: Any,
) -> None:
    """G1: the identical scenario as
    ``test_reconcile_refuses_completing_a_landed_push_for_a_replaced_
    custody`` -- an ABANDONED history row for the same pull request sits
    beside the LIVE one -- except the review's own persisted
    ``custody_id`` is NULL (a pre-118 admission), never the abandoned
    row's id. ``reconcile`` completes the member onto the LIVE custody
    exactly as before this correction; the presence of a same-identity-
    shaped abandoned row does not fabricate a replaced-custody refusal
    for a legacy row.
    """

    (
        agg, database, github, _git, _gate, live, abandoned_id, abandoned_before,
    ) = abandoned_and_live_repair_scenario

    _admit_repair_member(database, custody_id=None)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE ci_repair_custody SET intent_state = 'pending', "
            "intent_prior_head_sha = ?, intent_head_sha = ?, "
            "intent_candidate_sha = ?, intent_review_id = ?, "
            "intent_created_at = ? WHERE project_key = 'demo' AND "
            "pr_number = ? AND custody_id = ?",
            (
                REPAIR_HEAD, REPAIR_COMBINED_HEAD, REPAIR_MEMBER_CANDIDATE,
                "review:demo:evt-repair-member", REPAIR_NOW.isoformat(),
                REPAIR_PR, live.custody_id,
            ),
        )
    github.full_pulls[REPAIR_PR] = open_pull(
        number=REPAIR_PR, head_sha=REPAIR_COMBINED_HEAD, head_ref=REPAIR_BRANCH
    )

    report = agg.reconcile("demo", pr_number=REPAIR_PR)
    assert report.action == "intent_completed"
    assert report.member is not None
    assert report.member.candidate_sha == REPAIR_MEMBER_CANDIDATE
    live_after = _repair_row_by_custody_id(database, live.custody_id)
    assert live_after["head_sha"] == REPAIR_COMBINED_HEAD
    assert live_after["intent_state"] == "none"
    # The abandoned row beside it is completely untouched.
    _assert_abandoned_untouched(database, abandoned_id, abandoned_before)


# --- Sol correction 558fe7f6 packet 1: the repair-custody ATTEMPT identity
# --- (``custody_id``), not merely its revision, is what a settlement-time
# --- binding must be consumed against -- ``custody_revision`` resets to 1
# --- on every fresh ``begin``, so revision alone cannot tell an abandoned
# --- attempt from its numerically-identical replacement.


def test_consume_admitted_binding_refuses_a_binding_admitted_under_an_abandoned_custody(
    abandoned_and_live_repair_scenario: Any,
) -> None:
    """The exact reproduction Sol's correction names: a candidate is
    admitted as a stack member of custody A (revision 1); A is abandoned;
    a fresh custody B for the SAME pull request/head is begun (also
    revision 1, a DIFFERENT ``custody_id``). ``A``'s binding must refuse
    -- typed, zero writes on both rows -- rather than being silently
    consumed against B because the numeric revision happens to match.
    """

    (
        _agg, database, _github, _git, _gate, live, abandoned_id, abandoned_before,
    ) = abandoned_and_live_repair_scenario

    # The binding a candidate was admitted under while custody A (now
    # ``abandoned_id``) was still ``accepting`` at ITS OWN revision 1 --
    # captured with ITS OWN ``custody_id``, exactly as
    # ``merge.binding_for_target`` would have constructed it at admission
    # time, BEFORE ``abandon`` advanced the (now-terminal) row's own
    # ``custody_revision`` to 2 (``abandoned_before["custody_revision"]``
    # below is that POST-abandon value, never the admitted one).
    durable = StackAdmissionBinding(
        aggregate_pr_number=REPAIR_PR,
        aggregate_revision=1,
        aggregate_head_sha=REPAIR_HEAD,
        repository=REPOSITORY,
        branch=REPAIR_BRANCH,
        custody_id=abandoned_id,
    )
    assert abandoned_before["custody_revision"] == 2
    assert live.custody_revision == 1
    assert live.custody_id != abandoned_id

    live_before = _repair_row_by_custody_id(database, live.custody_id)
    with pytest.raises(StackBindingUnavailable, match="custody") as excinfo:
        consume_admitted_binding(
            database=database, project_key="demo",
            candidate_branch=REPAIR_STACK_BRANCH, durable=durable,
        )
    assert excinfo.value.code == STACK_BINDING_CUSTODY_REPLACED
    # Zero writes: BOTH the live and the abandoned rows are byte-for-byte
    # what they were before the refused consumption was attempted.
    assert _repair_row_by_custody_id(database, live.custody_id) == live_before
    _assert_abandoned_untouched(database, abandoned_id, abandoned_before)


def test_consume_admitted_binding_consumes_a_repair_binding_with_matching_custody_id(
    repair_scenario: Any,
) -> None:
    """The normal case: a binding's ``custody_id`` names the exact LIVE
    repair row -- consumed verbatim, custody_id included, zero writes."""

    _agg, database, github, _git, gate, record = repair_scenario
    before = _repair_row_snapshot(database)
    github.open_pulls = (
        open_summary(number=REPAIR_PR, head_sha=REPAIR_HEAD, head_ref=REPAIR_BRANCH),
    )
    manifest = candidate_manifest(
        candidate_sha=REPAIR_MEMBER_CANDIDATE,
        base_sha=REPAIR_MEMBER_BASE,
        branch=REPAIR_STACK_BRANCH,
    )
    binding = gate.validate("demo", manifest)
    assert binding is not None
    assert binding.custody_id == record.custody_id

    consumed = consume_admitted_binding(
        database=database, project_key="demo",
        candidate_branch=REPAIR_STACK_BRANCH, durable=binding,
    )
    assert consumed == binding
    assert consumed is not None
    assert consumed.custody_id == record.custody_id
    assert _repair_row_snapshot(database) == before


def test_consume_admitted_binding_refuses_a_stale_revision_with_matching_custody_id(
    repair_scenario: Any,
) -> None:
    """Defense in depth: a binding's ``custody_id`` still names the LIVE
    row, but its recorded revision is stale (the row has since moved on
    under the SAME attempt) -- still refuses, zero writes. ``custody_id``
    narrows WHICH attempt; it never substitutes for the revision CAS."""

    _agg, database, _github, _git, _gate, record = repair_scenario
    before = _repair_row_snapshot(database)
    durable = StackAdmissionBinding(
        aggregate_pr_number=REPAIR_PR,
        aggregate_revision=record.custody_revision + 1,
        aggregate_head_sha=REPAIR_HEAD,
        repository=REPOSITORY,
        branch=REPAIR_BRANCH,
        custody_id=record.custody_id,
    )
    with pytest.raises(
        StackBindingUnavailable, match="retained and refused"
    ) as excinfo:
        consume_admitted_binding(
            database=database, project_key="demo",
            candidate_branch=REPAIR_STACK_BRANCH, durable=durable,
        )
    assert excinfo.value.code is None
    assert _repair_row_snapshot(database) == before


def test_binding_for_target_leaves_custody_id_none_for_an_aggregate_designation(
    coordinator: Any, github: FakeGitHub
) -> None:
    """Sol correction 558fe7f6 packet 1: an aggregate-designation binding
    never carries a ``custody_id`` -- only a repair-custody target does --
    so its existing revision-only compare-and-set in
    ``consume_admitted_binding`` is provably unchanged. Constructed
    directly through :func:`binding_for_target` against the live
    aggregate row, exactly as :func:`prove_stack_admission`'s own
    aggregate branch does not (it uses ``binding_for_row`` instead) --
    this proves BOTH constructors agree that an aggregate target never
    carries a custody attempt identity.
    """

    agg, database = coordinator
    _designated(agg, database, github)
    row = database.execute(
        "SELECT * FROM aggregate_pull_requests WHERE project_key = 'demo'",
    ).fetchone()
    assert row is not None
    target = CustodyTarget(
        kind="aggregate", table="aggregate_pull_requests", row=dict(row)
    )
    binding = binding_for_target(target)
    assert binding.custody_id is None

    prove_binding = prove_stack_admission(
        database=database, github=github, project=PROJECTS["demo"],
        project_key="demo", candidate_branch="feature/dscr-3148",
    )
    assert prove_binding is not None
    assert prove_binding.custody_id is None
