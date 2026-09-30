"""INFRA-445 slice C: ``aggregate-pr finalize`` + ``aggregate-pr land`` for
an INTEGRATION-authority designation, through the real CLI.

The whole Reviewer-owned lifecycle is driven through production entry
points, over production-shaped state:

- a REAL migrated ``Database`` shared by the CLI (``--state-dir``) and the
  real ``ReviewService`` / ``CiWindow`` / ``MergeSettlements`` /
  ``CandidateAdmission`` composition of the existing acceptance harness;
- a REAL bare ``origin`` with ``main`` and two member branches at distinct
  SHAs, and a REAL checkout as the project's ``repo_path``;
- ``aggregate-pr open`` (real seed commit, real push, the real
  ``PullRequestPublisher`` over the real journal), then each member
  admitted as a stack member by the real ``GitHubIntakeGate`` and approved
  through ``ReviewService.record_verdict``, then ``aggregate-pr integrate``
  for each (real ``git merge --no-ff`` and leased push), then ``aggregate-pr
  finalize`` and ``aggregate-pr land``;
- a GitHub double whose integration pull request head IS the origin's real
  ref, and whose ``merge`` performs a REAL squash of that exact head onto
  ``origin/main`` -- fronted, for the service, by the real
  ``MergeEffectJournal`` exactly as ``GitHubClient.merge`` fronts GitHub.

Nothing here touches the live database, the live worktrees or GitHub.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import types
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from io import StringIO
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator import cli
from hermes_orchestrator.ci_window import CircleCiIntakeGate
from hermes_orchestrator.circleci import CiCheck
from hermes_orchestrator.cli import main
from hermes_orchestrator.config import ProjectConfig
from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.git import GitVerifier
from hermes_orchestrator.github import (
    DiscoveredPull,
    GitHubError,
    GitHubRepositoryMismatch,
    MergeBlocked,
    MergeResult,
    PullPublicationJournal,
    PullRequest,
    PullRequestSummary,
)
from hermes_orchestrator.merge import (
    CUSTODY_REPAIR,
    AggregatePrCoordinator,
    CustodyTarget,
    GitHubIntakeGate,
    IntegrationMerge,
    custody_target_for_pull,
)
from hermes_orchestrator.pull_request_publication import (
    PullRequestPublisher,
    observe_custody_target,
)
from hermes_orchestrator.refusals import INTEGRATION_HEAD_GREEN_STEP
from hermes_orchestrator.review_intake import CandidateAdmission, CompositeIntakeGate
from hermes_orchestrator.reviews import AggregateLandRefused
from hermes_orchestrator.verdicts import VerdictBinding, parse_verdict
from tests.integration.test_codex_merge_acceptance import (
    NOW,
    REPOSITORY,
    Acceptance,
    JournalledGitHub,
)
from tests.pull_request_ownership_fixtures import every_pull_request_harness_opened
from tests.test_stacked_candidates import prepare_and_admit

PR_NUMBER = 3605
INTEGRATION_BRANCH = "integration/demo-1"
MEMBER_B_BRANCH = "feature/eng-2"
MEMBER_C_BRANCH = "feature/eng-3"
EFFECT_ID = f"merge:aggregate:demo:{PR_NUMBER}:1"

_GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "harness-test",
    "GIT_AUTHOR_EMAIL": "harness-test@example.com",
    "GIT_COMMITTER_NAME": "harness-test",
    "GIT_COMMITTER_EMAIL": "harness-test@example.com",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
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
class Fixture:
    origin: Path
    checkout: Path
    merger_clone: Path
    repo_root: Path
    state_dir: Path
    main_head: str
    member_b: str
    member_c: str

    def origin_head(self, branch: str) -> str:
        return _git(self.origin, "rev-parse", f"refs/heads/{branch}")


def build_fixture(tmp_path: Path) -> Fixture:
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare", "-b", "main")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    _git(checkout, "init", "-b", "main")
    _git(checkout, "remote", "add", "origin", str(origin))
    main_head = _commit(checkout, "README.md", "integrated base\n", "initial")
    _git(checkout, "push", "origin", "main")

    _git(checkout, "checkout", "-b", MEMBER_B_BRANCH)
    member_b = _commit(checkout, "b.py", "b = 1\n", "member B")
    _git(checkout, "push", "origin", MEMBER_B_BRANCH)
    _git(checkout, "checkout", "main")
    _git(checkout, "checkout", "-b", MEMBER_C_BRANCH)
    member_c = _commit(checkout, "c.py", "c = 1\n", "member C")
    _git(checkout, "push", "origin", MEMBER_C_BRANCH)
    _git(checkout, "checkout", "main")

    # GitHub's side of the merge: a separate clone, so the squash the
    # double performs never moves the project checkout's own HEAD.
    merger_clone = tmp_path / "github-merger"
    _git(tmp_path, "clone", "-q", str(origin), str(merger_clone))

    repo_root = tmp_path / "workspace"
    repo_root.mkdir()
    config = repo_root / "config"
    config.mkdir()
    (config / "projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {checkout}\n"
        "    integration_branch: main\n"
        f"    github_repo: {REPOSITORY}\n",
        encoding="utf-8",
    )
    (config / "policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n", encoding="utf-8"
    )
    prompts = repo_root / "prompts"
    prompts.mkdir()
    for name in (
        "claude-lead.md",
        "claude-harness.md",
        "codex-merger.md",
        "claude-merger.md",
    ):
        (prompts / name).write_text(f"# {name}\n", encoding="utf-8")
    state_dir = repo_root / "state"
    state_dir.mkdir()
    return Fixture(
        origin=origin,
        checkout=checkout,
        merger_clone=merger_clone,
        repo_root=repo_root,
        state_dir=state_dir,
        main_head=main_head,
        member_b=member_b,
        member_c=member_c,
    )


@dataclass
class OriginGitHub:
    """A GitHub double whose pull-request heads are the origin's real refs.

    An open pull request never holds a head of its own: every read
    resolves ``refs/heads/<head_ref>`` in the bare origin, so what GitHub
    reports and what was pushed cannot disagree. ``merge`` checks the
    exact expected head, then performs a REAL ``git merge --squash`` of it
    onto ``origin/main`` and pushes, exactly the relation GitHub produces.
    """

    fixture: Fixture
    pulls: dict[int, dict[str, Any]] = field(default_factory=dict)
    merge_calls: list[dict[str, Any]] = field(default_factory=list)
    create_calls: list[dict[str, Any]] = field(default_factory=list)
    #: Review correction (following c4adadb4): populated only when
    #: ``close_pull_request`` actually flips a pull request's state to
    #: ``'closed'`` -- never when it raises before reaching that line
    #: (a foreign-repository mismatch). A test asserts against this to
    #: prove no close/edit reached GitHub for a pull request this
    #: designation does not own.
    closed_prs: list[int] = field(default_factory=list)
    next_number: int = PR_NUMBER
    mergeable: bool = True
    #: Read by INFRA-403's ``JournalledGitHub`` (a ``MergeBlocked`` here is
    #: refused before the journal is claimed); never set by these tests.
    merge_error: Exception | None = None
    #: Review correction c4adadb4 packet 1: the real ``GitHubClient.
    #: get_pull_request`` raises ``GitHubRepositoryMismatch`` from its own
    #: parsing (``_parse_common_identity``, ``enforce_repository=True``)
    #: before a ``PullRequest`` is ever built -- a fake double has no
    #: parsing step to hook, so this field lets a test make
    #: ``get_pull_request`` raise it directly, exactly as the real client
    #: would for a foreign base repository. Scoped to ONE pull number
    #: (``foreign_repository_number``, defaulting to the fixture's
    #: original aggregate PR): the real endpoint would never misresolve
    #: an unrelated pull request GitHub itself just created, such as a
    #: fresh ``aggregate-pr open`` after this one is released.
    foreign_repository: str | None = None
    foreign_repository_number: int = PR_NUMBER

    def _pull(self, number: int) -> PullRequest:
        entry = self.pulls.get(number)
        if entry is None:
            raise GitHubError("GitHub pull-request read returned status 404")
        head = entry.get("frozen_head") or self.fixture.origin_head(entry["head_ref"])
        return PullRequest(
            repository=REPOSITORY,
            number=number,
            state=entry["state"],
            draft=False,
            merged=entry.get("merged", False),
            mergeable=self.mergeable,
            merge_commit_sha=entry.get("merge_sha"),
            head_sha=head,
            head_ref=entry["head_ref"],
            head_repository=REPOSITORY,
            base_ref="main",
            # INFRA-485 item 4: overridable so a test can inject a
            # base-repository mismatch without disturbing every other
            # field this double resolves from the real origin.
            base_repository=entry.get("base_repository", REPOSITORY),
        )

    def get_pull_request(self, repository: str, number: int) -> PullRequest:
        if (
            self.foreign_repository is not None
            and number == self.foreign_repository_number
        ):
            raise GitHubRepositoryMismatch(
                "stale GitHub response: pull request belongs to another "
                f"repository ({self.foreign_repository!r}, not the "
                f"requested {repository!r})"
            )
        return self._pull(number)

    def list_open_pulls(
        self, repository: str, *, base: str
    ) -> tuple[PullRequestSummary, ...]:
        summaries = []
        for number in sorted(self.pulls):
            if (
                self.foreign_repository is not None
                and number == self.foreign_repository_number
            ):
                # The real endpoint is scoped by repository path
                # (``/repos/{repository}/pulls``): a pull request GitHub
                # resolves to another repository never appears when
                # listing THIS repository's open pulls, unlike a plain
                # read of it by number (``get_pull_request``, above).
                # Mirrors that scoping so ``aggregate-pr open`` (which
                # lists open pulls to check the one-open-PR rule) is
                # unaffected by a foreign pull request this designation
                # no longer touches.
                continue
            pull = self._pull(number)
            if pull.state != "open" or pull.base_ref != base:
                continue
            summaries.append(
                PullRequestSummary(
                    repository=pull.repository,
                    number=pull.number,
                    state=pull.state,
                    draft=pull.draft,
                    head_sha=pull.head_sha,
                    head_ref=pull.head_ref,
                    head_repository=pull.head_repository,
                    base_ref=pull.base_ref,
                    base_repository=pull.base_repository,
                )
            )
        return tuple(summaries)

    def discover_pull_request(
        self,
        repository: str,
        *,
        branch: str,
        head_sha: str,
        prefer: Any = None,
    ) -> DiscoveredPull | None:
        for number in sorted(self.pulls):
            pull = self._pull(number)
            if pull.head_ref == branch and pull.head_sha == head_sha:
                return DiscoveredPull(
                    number=pull.number,
                    state=pull.state,
                    merged=pull.merged,
                    head_sha=pull.head_sha,
                    merge_sha=pull.merge_commit_sha,
                    repository=pull.repository,
                    head_repository=pull.head_repository,
                    base_ref=pull.base_ref,
                )
        return None

    def create_pull_request(
        self,
        repository: str,
        *,
        head_ref: str,
        base_ref: str,
        head_sha: str,
        title: str,
        body: str,
    ) -> PullRequest:
        self.create_calls.append({"head_ref": head_ref, "head_sha": head_sha})
        number = self.next_number
        self.next_number += 1
        self.pulls[number] = {"head_ref": head_ref, "state": "open"}
        return self._pull(number)

    def close_pull_request(
        self,
        repository: str,
        number: int,
        *,
        comment: str,
        expected_head_sha: str | None = None,
    ) -> str:
        if (
            self.foreign_repository is not None
            and number == self.foreign_repository_number
        ):
            # The real ``GitHubClient.close_pull_request`` reads the pull
            # request first (``get_pull_request``, ``github.py``), so a
            # persistent base-repository mismatch surfaces here exactly
            # as it does from a plain read -- before any comment or PATCH
            # is attempted, and before ``entry`` is touched.
            raise GitHubRepositoryMismatch(
                "stale GitHub response: pull request belongs to another "
                f"repository ({self.foreign_repository!r}, not the "
                f"requested {repository!r})"
            )
        entry = self.pulls[number]
        if entry["state"] != "open":
            return "already_closed"
        entry["state"] = "closed"
        self.closed_prs.append(number)
        return "closed"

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
                "number": number,
                "expected_head_sha": expected_head_sha,
                "expected_head_ref": expected_head_ref,
                "expected_base": expected_base,
                "effect_id": effect_id,
                "merge_method": merge_method,
            }
        )
        pull = self._pull(number)
        assert pull.state == "open" and not pull.merged
        assert pull.head_sha == expected_head_sha
        assert pull.head_ref == expected_head_ref
        clone = self.fixture.merger_clone
        _git(clone, "fetch", "-q", "origin")
        _git(clone, "checkout", "-q", "-B", "main", "origin/main")
        _git(clone, "merge", "--squash", expected_head_sha)
        _git(clone, "commit", "-q", "-m", f"squash merge #{number}")
        squash = _git(clone, "rev-parse", "HEAD")
        _git(clone, "push", "-q", "origin", "main")
        entry = self.pulls[number]
        entry.update(
            state="closed", merged=True, merge_sha=squash, frozen_head=pull.head_sha
        )
        return MergeResult(squash, already_merged=False)


class GuardedJournalledGitHub(JournalledGitHub):
    """``JournalledGitHub`` plus the pre-claim reads ``GitHubClient.merge``
    performs: a completed effect replays before anything is read, and an
    unmergeable pull request is ``MergeBlocked`` BEFORE any claim, so a
    refused merge leaves no journal row at all -- exactly as production.
    """

    def merge(self, repository: str, number: int, **kwargs: Any) -> MergeResult:
        existing = self.journal.get(kwargs["effect_id"])
        if existing is not None and existing.state == "completed":
            return MergeResult(str(existing.response["sha"]), already_merged=True)
        pull = self.inner.get_pull_request(repository, number)
        if pull.mergeable is not True:
            raise MergeBlocked("pull request is not cleanly mergeable")
        return super().merge(repository, number, **kwargs)


@dataclass(frozen=True)
class CliResult:
    exit_code: int
    stdout: str
    stderr: str

    @property
    def payload(self) -> dict[str, Any]:
        return json.loads(self.stdout)


def invoke(fixture: Fixture, *arguments: str) -> CliResult:
    stdout = StringIO()
    stderr = StringIO()
    try:
        with redirect_stdout(stdout), redirect_stderr(stderr):
            exit_code = main(
                [
                    "--repo-root",
                    str(fixture.repo_root),
                    "--state-dir",
                    str(fixture.state_dir),
                    *arguments,
                ]
            )
    except SystemExit as error:
        exit_code = int(error.code)
    return CliResult(exit_code, stdout.getvalue(), stderr.getvalue())


@dataclass
class World:
    fixture: Fixture
    github: OriginGitHub
    harness: Acceptance
    projects: dict[str, ProjectConfig]

    def rows(self, sql: str, parameters: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        return [
            tuple(row)
            for row in self.harness.database.execute(sql, parameters).fetchall()
        ]

    def aggregate(self) -> Any:
        return self.harness.database.execute(
            "SELECT * FROM aggregate_pull_requests WHERE project_key = 'demo'"
        ).fetchone()

    def snapshot(self) -> dict[str, list[tuple[Any, ...]]]:
        return {
            table: self.rows(f"SELECT * FROM {table} ORDER BY rowid")
            for table in (
                "aggregate_pull_requests",
                "aggregate_stack_members",
                "reviews",
                "merge_settlements",
                "ci_merge_ledger",
                "github_merge_effects",
                "aggregate_merge_intents",
                "control_operations",
            )
        }


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    fixture = build_fixture(tmp_path)
    github = OriginGitHub(fixture)
    projects = {
        "demo": ProjectConfig(
            linear_team="infrastructure",
            repo_path=fixture.checkout,
            integration_branch="main",
            github_repo=REPOSITORY,
        )
    }
    # The acceptance harness's real services, on the SAME database file
    # the CLI opens from ``--state-dir``.
    harness = Acceptance(fixture.state_dir)
    guarded = GuardedJournalledGitHub(github, harness.database)  # type: ignore[arg-type]
    service = harness.service
    service._github = guarded
    service._merge = IntegrationMerge(
        projects=projects, github=guarded, git=GitVerifier()
    )
    service._merge_journal = guarded.journal
    service._projects = dict(projects)
    # The terminal-outcome receipt sink, wired as production wires it;
    # the seat resolver answers the harness's one seated cell.
    harness.seat_cell()
    service.control_operations = ControlOperations(
        harness.database, events=harness.events, now=lambda: NOW
    )
    service.originating_seat = lambda project_key, issue_id, candidate_sha: (
        ("cell-demo", "11111111-1111-4111-8111-111111111111"),
        "project_cell",
    )

    def flow(settings: Any, runtime: Any) -> Any:
        publisher = PullRequestPublisher(
            github=github,
            journal=PullPublicationJournal(runtime.database),
            custody_resolver=(
                lambda project_key, *, repository, pr_number: observe_custody_target(
                    custody_target_for_pull(
                        runtime.database,
                        project_key,
                        repository=repository,
                        pr_number=pr_number,
                        aggregate_states=("accepting",),
                        repair_states=("accepting",),
                    )
                )
            ),
            harness_opened=every_pull_request_harness_opened,
        )
        return types.SimpleNamespace(reviews=service, publisher=publisher)

    monkeypatch.setattr(cli, "_open_merge_flow", flow)
    try:
        yield World(fixture, github, harness, projects)
    finally:
        harness.close()


# --- lifecycle helpers, each a production entry point ----------------------


def open_integration(world: World) -> dict[str, Any]:
    result = invoke(
        world.fixture, "aggregate-pr", "open", "--project", "demo", "--json"
    )
    assert result.exit_code == 0, result.stdout + result.stderr
    assert result.payload["pr_number"] == PR_NUMBER
    return result.payload


def admission(world: World) -> CandidateAdmission:
    """The stack-aware admission ``merge_flow`` composes in production."""

    harness = world.harness
    return CandidateAdmission(
        channels=harness.merger,
        manifest_root=harness.root,
        branch_head=lambda project_key, branch: harness.head,
        base_policy=lambda project_key, base_sha: True,
        intake_gate=CompositeIntakeGate(
            (
                CircleCiIntakeGate(harness.window),
                GitHubIntakeGate(
                    projects=world.projects,
                    github=world.github,
                    database=harness.database,
                    git=GitVerifier(),
                ),
            )
        ),
    )


def approve_member(world: World, *, issue_id: str, sha: str, branch: str) -> Any:
    """Admit ``sha`` as a stack member and record its approval, exactly as
    the Reviewer's submit-review path records it."""

    harness = world.harness

    async def run() -> Any:
        event, admitted = await prepare_and_admit(
            harness,
            admission(world),
            issue_id=issue_id,
            sha=sha,
            base_sha=world.fixture.main_head,
            branch=branch,
        )
        assert admitted.stack_binding is not None
        binding = VerdictBinding(repository=REPOSITORY, branch=branch, reviewed_sha=sha)
        verdict = parse_verdict(
            json.dumps(
                {
                    "verdict": "approved",
                    "repository": REPOSITORY,
                    "branch": branch,
                    "reviewed_sha": sha,
                    "packets": [],
                }
            ),
            expected=binding,
        ).with_pr_number(PR_NUMBER)
        record = await harness.service.record_verdict(admitted, issue_id, verdict)
        assert harness.merger.complete_admitted_wake("demo", event)
        return record

    record = asyncio.run(run())
    assert record.state == "approved"
    assert record.stack_state == "pending"
    assert record.aggregate_pr_number == PR_NUMBER
    return record


def integrate(world: World, sha: str) -> dict[str, Any]:
    revision = int(world.aggregate()["revision"])
    result = invoke(
        world.fixture,
        "aggregate-pr", "integrate", "--project", "demo", "--pr", str(PR_NUMBER),
        "--candidate", sha, "--expected-revision", str(revision), "--json",
    )
    assert result.exit_code == 0, result.stdout + result.stderr
    return result.payload


def finalize(world: World, *, revision: int | None = None) -> CliResult:
    current = int(world.aggregate()["revision"]) if revision is None else revision
    return invoke(
        world.fixture,
        "aggregate-pr", "finalize", "--project", "demo", "--pr", str(PR_NUMBER),
        "--expected-revision", str(current), "--json",
    )


def land(world: World, *, revision: int) -> CliResult:
    return invoke(
        world.fixture,
        "aggregate-pr", "land", "--project", "demo", "--pr", str(PR_NUMBER),
        "--expected-revision", str(revision), "--json",
    )


def prove_ci(world: World, head: str) -> None:
    """The harness's real CI status port answers green for ``head`` -- the
    evidence the exact-head merge gate observes."""

    world.harness.ci.results[head] = CiCheck(
        outcome="success", reason="every workflow succeeded"
    )


def two_members_finalized(world: World) -> tuple[Any, Any, str, int]:
    """open -> two approved members -> integrate each -> finalize."""

    open_integration(world)
    record_b = approve_member(
        world, issue_id="ENG-2", sha=world.fixture.member_b, branch=MEMBER_B_BRANCH
    )
    record_c = approve_member(
        world, issue_id="ENG-3", sha=world.fixture.member_c, branch=MEMBER_C_BRANCH
    )
    integrate(world, world.fixture.member_b)
    integrated = integrate(world, world.fixture.member_c)
    head = integrated["combined_head_sha"]
    assert world.fixture.origin_head(INTEGRATION_BRANCH) == head
    finalized = finalize(world)
    assert finalized.exit_code == 0, finalized.stdout + finalized.stderr
    assert finalized.payload["state"] == "finalizing"
    assert finalized.payload["finalized_head_sha"] == head
    assert finalized.payload["founding_review_id"] is None
    return record_b, record_c, head, int(finalized.payload["revision"])


# --- the whole lifecycle ---------------------------------------------------


def test_two_approved_members_land_under_one_merge_and_settle_individually(
    world: World,
) -> None:
    record_b, record_c, head, revision = two_members_finalized(world)

    # Refused before CI is green: typed, nothing merged, nothing written
    # beyond the gate's own observed evidence.
    before = world.snapshot()
    pending = land(world, revision=revision)
    assert pending.exit_code == 1
    assert pending.payload["error_type"] == "AggregateLandRefused"
    assert "exclude" in pending.payload["error"]
    assert world.github.merge_calls == []
    after = world.snapshot()
    for table in (
        "aggregate_pull_requests",
        "aggregate_stack_members",
        "reviews",
        "merge_settlements",
        "ci_merge_ledger",
        "github_merge_effects",
        "control_operations",
    ):
        assert after[table] == before[table], table

    prove_ci(world, head)
    landed = land(world, revision=revision)
    assert landed.exit_code == 0, landed.stdout + landed.stderr
    payload = landed.payload
    assert payload["action"] == "landed"
    assert payload["effect_id"] == EFFECT_ID
    assert payload["state"] == "closed"
    assert payload["combined_head_sha"] == head
    assert payload["landed_relation"] == "combined_tree_equivalent"
    squash = payload["merge_sha"]
    assert squash == world.fixture.origin_head("main")
    assert _git(world.fixture.origin, "rev-parse", f"{squash}^{{tree}}") == _git(
        world.fixture.origin, "rev-parse", f"{head}^{{tree}}"
    )

    # Exactly ONE GitHub merge, at the exact finalized head, under the
    # designation's own effect id.
    assert world.github.merge_calls == [
        {
            "number": PR_NUMBER,
            "expected_head_sha": head,
            "expected_head_ref": INTEGRATION_BRANCH,
            "expected_base": "main",
            "effect_id": EFFECT_ID,
            "merge_method": "squash",
        }
    ]
    effect = world.harness.database.execute(
        "SELECT state, head_sha, response_json FROM github_merge_effects "
        "WHERE effect_id = ?",
        (EFFECT_ID,),
    ).fetchone()
    assert effect["state"] == "completed"
    assert effect["head_sha"] == head
    assert json.loads(effect["response_json"])["sha"] == squash

    # Each member: its own review merged at the shared squash, its own
    # membership integrated, its own receipt, its own Linear effect.
    for record in (record_b, record_c):
        review = world.harness.database.execute(
            "SELECT reviewed_sha, branch, state, merge_sha, stack_state "
            "FROM reviews WHERE review_id = ?",
            (record.review_id,),
        ).fetchone()
        assert tuple(review) == (
            record.reviewed_sha, record.branch, "merged", squash, "integrated"
        )
        receipts = world.rows(
            "SELECT dedup_key FROM control_operations WHERE kind = "
            "'review.settled' AND dedup_key = ?",
            (f"review.settled:{record.review_id}",),
        )
        assert len(receipts) == 1
        assert world.rows(
            "SELECT count(*) FROM events WHERE event_type = 'merge.proven' "
            "AND aggregate_id = ?",
            (record.review_id,),
        ) == [(1,)]
    assert world.rows(
        "SELECT candidate_sha, state FROM aggregate_stack_members ORDER BY position"
    ) == [
        (world.fixture.member_b, "integrated"),
        (world.fixture.member_c, "integrated"),
    ]
    linear = world.harness.linear
    assert {target[0] for target in linear.targets} == {"ENG-2", "ENG-3"}
    assert sorted(eid for eid in linear.effect_ids if ":after-merge:" in eid) == sorted(
        [
            f"linear:ENG-2:after-merge:{record_b.review_id}",
            f"linear:ENG-3:after-merge:{record_c.review_id}",
        ]
    )

    # ONE ci_merge_ledger row, owned by the designation: the aggregate
    # pull request, its integration branch and the combined head -- and
    # resolved by the exact-head gate, with no CircleCI call after merge.
    assert world.rows(
        "SELECT merge_sha, pr_number, candidate_sha, candidate_branch, state "
        "FROM ci_merge_ledger"
    ) == [(squash, PR_NUMBER, head, INTEGRATION_BRANCH, "resolved")]

    aggregate = world.aggregate()
    assert aggregate["state"] == "closed"
    assert aggregate["founding_review_id"] is None
    assert aggregate["landed_merge_sha"] == squash
    assert aggregate["landed_combined_head_sha"] == head

    # Replay: a no-op, byte-identical state, still one merge.
    snapshot = world.snapshot()
    replay = land(world, revision=revision)
    assert replay.exit_code == 0, replay.stdout + replay.stderr
    assert replay.payload["action"] == "already_landed"
    assert replay.payload["merge_sha"] == squash
    assert world.snapshot() == snapshot
    assert len(world.github.merge_calls) == 1


class _Crash(Exception):
    """The process dying between the GitHub merge and the settlement."""


def test_a_crash_after_the_github_merge_converges_on_rerun_with_one_merge(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    record_b, record_c, head, revision = two_members_finalized(world)
    prove_ci(world, head)

    window = world.harness.service._window
    real_record_merge = window.record_merge
    crashes = {"left": 1}

    def crashing_record_merge(proven: Any) -> None:
        if crashes["left"]:
            crashes["left"] -= 1
            raise _Crash("killed after the GitHub merge")
        real_record_merge(proven)

    monkeypatch.setattr(window, "record_merge", crashing_record_merge)
    with pytest.raises(_Crash):
        land(world, revision=revision)

    # GitHub merged; nothing downstream was recorded.
    assert len(world.github.merge_calls) == 1
    assert world.aggregate()["state"] == "finalizing"
    assert world.aggregate()["landed_merge_sha"] is None
    assert world.rows("SELECT count(*) FROM ci_merge_ledger") == [(0,)]
    assert world.rows(
        "SELECT state FROM reviews WHERE review_id IN (?, ?)",
        (record_b.review_id, record_c.review_id),
    ) == [("approved",), ("approved",)]
    assert world.rows(
        "SELECT state FROM github_merge_effects WHERE effect_id = ?", (EFFECT_ID,)
    ) == [("completed",)]

    rerun = land(world, revision=revision)
    assert rerun.exit_code == 0, rerun.stdout + rerun.stderr
    assert rerun.payload["action"] == "landed"
    assert rerun.payload["state"] == "closed"
    squash = world.fixture.origin_head("main")
    assert rerun.payload["merge_sha"] == squash
    assert len(world.github.merge_calls) == 1
    assert world.rows(
        "SELECT state, merge_sha FROM reviews WHERE review_id IN (?, ?)",
        (record_b.review_id, record_c.review_id),
    ) == [("merged", squash), ("merged", squash)]
    assert world.rows(
        "SELECT merge_sha, candidate_branch, state FROM ci_merge_ledger"
    ) == [(squash, INTEGRATION_BRANCH, "resolved")]
    # The receipt is bound to the ONE intent that authorized the call.
    assert world.rows(
        "SELECT state, merge_sha FROM aggregate_merge_intents WHERE "
        "state IN ('merging', 'landed')"
    ) == [("landed", squash)]


@pytest.mark.parametrize("recovery", ["land", "cadence"])
def test_a_crash_after_the_landing_proof_is_resumed_from_settling(
    world: World, monkeypatch: pytest.MonkeyPatch, recovery: str
) -> None:
    """A crash inside the member fan-out leaves the row ``'settling'``
    with its landing recorded; the next ``land`` re-drives only the
    settlement, and so does the production reconciliation pass."""

    record_b, record_c, head, revision = two_members_finalized(world)
    prove_ci(world, head)
    service = world.harness.service
    real_settle = service.settle_stacked_members

    async def crashing_settle(*args: Any, **kwargs: Any) -> Any:
        raise _Crash("killed before the member fan-out")

    monkeypatch.setattr(service, "settle_stacked_members", crashing_settle)
    with pytest.raises(_Crash):
        land(world, revision=revision)
    assert world.aggregate()["state"] == "settling"
    assert world.aggregate()["landed_merge_sha"] is not None
    monkeypatch.setattr(service, "settle_stacked_members", real_settle)

    if recovery == "land":
        resumed = land(world, revision=revision)
        assert resumed.exit_code == 0, resumed.stdout + resumed.stderr
        assert resumed.payload["action"] == "resumed"
        assert resumed.payload["state"] == "closed"
    else:
        # The production cadence converges it with no command at all.
        asyncio.run(service.reconcile_stacked_candidates("demo"))
    assert world.aggregate()["state"] == "closed"
    assert world.rows(
        "SELECT state FROM reviews WHERE review_id IN (?, ?)",
        (record_b.review_id, record_c.review_id),
    ) == [("merged",), ("merged",)]
    assert len(world.github.merge_calls) == 1


def test_land_honours_expected_revision_while_resuming_from_settling(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-485 item 3. ``_settle_aggregate_stack`` writes ``'settling'``
    and ``landed_merge_sha`` in one UPDATE that never touches
    ``revision``, so the value ``finalizing`` left behind is still
    current once the row is ``settling``. ``land``'s settling-resume path
    must honour ``--expected-revision`` against it exactly as the
    finalizing branch does: refuse with a typed reason and zero writes
    when it is supplied and does not match, before ``_settle_aggregate_
    stack`` runs again.
    """

    record_b, record_c, head, revision = two_members_finalized(world)
    prove_ci(world, head)
    service = world.harness.service
    real_settle = service.settle_stacked_members

    async def crashing_settle(*args: Any, **kwargs: Any) -> Any:
        raise _Crash("killed before the member fan-out")

    monkeypatch.setattr(service, "settle_stacked_members", crashing_settle)
    with pytest.raises(_Crash):
        land(world, revision=revision)
    assert world.aggregate()["state"] == "settling"
    assert world.aggregate()["landed_merge_sha"] is not None
    monkeypatch.setattr(service, "settle_stacked_members", real_settle)

    before = world.snapshot()
    refused = land(world, revision=revision - 1)
    assert refused.exit_code == 1
    assert refused.payload["error_type"] == "AggregatePrRevisionStale"
    assert world.snapshot() == before
    assert world.aggregate()["state"] == "settling"
    assert world.rows(
        "SELECT state FROM reviews WHERE review_id IN (?, ?)",
        (record_b.review_id, record_c.review_id),
    ) == [("approved",), ("approved",)]
    # The merge already happened before the crash; the stale-revision
    # refusal made no second GitHub call.
    assert len(world.github.merge_calls) == 1

    # The identical command, with the correct revision, still resumes.
    resumed = land(world, revision=revision)
    assert resumed.exit_code == 0, resumed.stdout + resumed.stderr
    assert resumed.payload["action"] == "resumed"
    assert resumed.payload["state"] == "closed"


# --- refusals ----------------------------------------------------------------


def test_finalize_refuses_integration_authority_with_no_stacked_member(
    world: World,
) -> None:
    open_integration(world)
    before = world.snapshot()
    refused = finalize(world, revision=1)
    assert refused.exit_code == 1
    assert refused.payload["error_type"] == "AggregatePrNotFinalized"
    assert "no member is stacked" in refused.payload["error"]
    assert "aggregate-pr integrate" in refused.payload["error"]
    assert world.snapshot() == before


def test_finalize_refuses_a_stacked_member_whose_approval_was_retired(
    world: World,
) -> None:
    open_integration(world)
    record_b = approve_member(
        world, issue_id="ENG-2", sha=world.fixture.member_b, branch=MEMBER_B_BRANCH
    )
    integrate(world, world.fixture.member_b)
    with world.harness.database.transaction() as connection:
        connection.execute(
            "UPDATE reviews SET state = 'superseded' WHERE review_id = ?",
            (record_b.review_id,),
        )
    before = world.snapshot()
    refused = finalize(world)
    assert refused.exit_code == 1
    assert refused.payload["error_type"] == "AggregatePrNotFinalized"
    assert "'superseded'" in refused.payload["error"]
    assert "aggregate-pr exclude" in refused.payload["error"]
    assert world.snapshot() == before


def test_land_refuses_an_accepting_designation_with_zero_writes(world: World) -> None:
    open_integration(world)
    approve_member(
        world, issue_id="ENG-2", sha=world.fixture.member_b, branch=MEMBER_B_BRANCH
    )
    integrate(world, world.fixture.member_b)
    before = world.snapshot()
    refused = land(world, revision=int(world.aggregate()["revision"]))
    assert refused.exit_code == 1
    assert refused.payload["error_type"] == "AggregatePrNotFinalized"
    assert "aggregate-pr finalize" in refused.payload["error"]
    assert world.snapshot() == before
    assert world.github.merge_calls == []


def test_land_refuses_a_stale_revision_with_zero_writes(world: World) -> None:
    _record_b, _record_c, head, revision = two_members_finalized(world)
    prove_ci(world, head)
    before = world.snapshot()
    refused = land(world, revision=revision - 1)
    assert refused.exit_code == 1
    assert refused.payload["error_type"] == "AggregatePrRevisionStale"
    assert world.snapshot() == before
    assert world.github.merge_calls == []


def _gate_on_with_a_red_row(
    world: World, *, packet_json: str | None = None
) -> tuple[Any, str, str]:
    """Two finalized members, CI proven at the aggregate head, the gate on,
    and one ``failed`` merge on ``main``. Returns ``(record_b, revision,
    red merge sha)``."""

    record_b, _record_c, head, revision = two_members_finalized(world)
    prove_ci(world, head)
    world.harness.service._projects["demo"] = world.projects["demo"].model_copy(
        update={"ci": "circleci", "ci_pre_merge_gate": True}
    )
    red = "e0" + "578".ljust(38, "0")
    with world.harness.database.transaction() as connection:
        connection.execute(
            "INSERT INTO ci_merge_ledger (project_key, merge_sha, repository, "
            "pr_number, integration_branch, candidate_sha, candidate_branch, "
            "state, reason, packet_json, recorded_at, updated_at) "
            "VALUES ('demo', ?, ?, 3590, 'main', ?, ?, 'failed', "
            "'workflow CI failed', ?, ?, ?)",
            (red, REPOSITORY, "c0" + "578".ljust(38, "0"), MEMBER_B_BRANCH,
             packet_json, NOW.isoformat(), NOW.isoformat()),
        )  # fmt: skip
    return record_b, revision, red


def test_land_waits_on_a_red_integration_head_with_zero_writes(
    world: World,
) -> None:
    """INFRA-578: under ``ci_pre_merge_gate`` an open red run on the
    integration branch holds ``aggregate-pr land`` exactly as it holds an
    ordinary merge -- refused before the exact-head gate or the merge,
    nothing written, naming the registered ``integration_head_red`` next
    step -- and closing the row for its repair is not enough: the land goes
    through only once a later merge on the branch settles ``resolved``.
    The designation is founderless, so only the integration-head check
    applies (the gate proves the exact head's CI)."""

    _record_b, revision, red = _gate_on_with_a_red_row(world)
    before = world.snapshot()
    events_before = world.harness.database.scalar("SELECT COUNT(*) FROM events")

    refused = land(world, revision=revision)

    assert refused.exit_code == 1
    assert refused.payload["error_type"] == "AggregateLandRefused"
    assert "integration_head_red" in refused.payload["error"]
    assert f"merge {red} of pull request 3590 on main" in refused.payload["error"]
    assert INTEGRATION_HEAD_GREEN_STEP.format(project="demo") in (
        refused.payload["error"]
    )
    assert "ci-settle --project demo" in refused.payload["error"]
    assert "aggregate-pr land" in refused.payload["error"]
    assert world.snapshot() == before
    assert world.harness.database.scalar("SELECT COUNT(*) FROM events") == (
        events_before
    )
    assert world.github.merge_calls == []

    # Closed for its repair, but nothing after it is green: still held.
    world.harness.window.mark_corrected("demo", red)
    still = land(world, revision=revision)
    assert still.exit_code == 1
    assert "integration_head_red" in still.payload["error"]
    assert world.github.merge_calls == []

    # A later merge on main settles green: the red run is over.
    with world.harness.database.transaction() as connection:
        connection.execute(
            "INSERT INTO ci_merge_ledger (project_key, merge_sha, repository, "
            "pr_number, integration_branch, candidate_sha, candidate_branch, "
            "state, reason, packet_json, recorded_at, updated_at) "
            "VALUES ('demo', ?, ?, 3591, 'main', ?, 'feature/eng-1', "
            "'resolved', NULL, NULL, ?, ?)",
            ("e1" + "578".ljust(38, "1"), REPOSITORY, "c1" + "578".ljust(38, "1"),
             NOW.isoformat(), NOW.isoformat()),
        )  # fmt: skip
    landed = land(world, revision=revision)
    assert landed.exit_code == 0, landed.stdout + landed.stderr
    assert landed.payload["action"] == "landed"
    assert len(world.github.merge_calls) == 1


def test_an_aggregate_whose_member_is_the_fix_lands_through_the_red_run(
    world: World,
) -> None:
    """INFRA-578: a stacked member that implements the ``ci_failure``
    correction owning the red row's repair (the unbound-rework rule: the
    correction is pending, on the member's issue and branch, and the
    member is not the reviewed sha) exempts the aggregate from the hold,
    as it exempts the same candidate merged alone."""

    correction_id = "ci-correction-eng-2"
    record_b, revision, _red = _gate_on_with_a_red_row(
        world, packet_json=json.dumps({"correction_id": correction_id})
    )
    assert record_b.issue_id == "ENG-2"
    assert record_b.branch == MEMBER_B_BRANCH
    failed_sha = "c0" + "578".ljust(38, "0")
    assert record_b.reviewed_sha != failed_sha
    with world.harness.database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_corrections (correction_id, project_key, issue_id, "
            "source, repository, branch, pr_number, reviewed_sha, packets_json, "
            "state, created_at) VALUES (?, 'demo', 'ENG-2', 'ci_failure', ?, ?, "
            "3590, ?, '[]', 'pending', ?)",
            (correction_id, REPOSITORY, MEMBER_B_BRANCH, failed_sha,
             NOW.isoformat()),
        )  # fmt: skip

    landed = land(world, revision=revision)

    assert landed.exit_code == 0, landed.stdout + landed.stderr
    assert landed.payload["action"] == "landed"
    assert len(world.github.merge_calls) == 1


def test_a_github_merge_refusal_is_typed_and_names_the_next_command(
    world: World,
) -> None:
    _record_b, _record_c, head, revision = two_members_finalized(world)
    prove_ci(world, head)
    world.github.mergeable = False
    refused = land(world, revision=revision)
    assert refused.exit_code == 1
    assert refused.payload["error_type"] == "AggregateLandRefused"
    assert "aggregate-pr exclude" in refused.payload["error"]
    assert world.github.merge_calls == []
    assert world.aggregate()["state"] == "finalizing"
    assert world.rows("SELECT count(*) FROM github_merge_effects") == [(0,)]
    # Once mergeable, the same command lands.
    world.github.mergeable = True
    landed = land(world, revision=revision)
    assert landed.exit_code == 0, landed.stdout + landed.stderr
    assert landed.payload["state"] == "closed"
    assert len(world.github.merge_calls) == 1


def test_land_refuses_a_founder_designation(world: World) -> None:
    # A founder-shape designation on an ordinary candidate's pull request.
    world.github.pulls[PR_NUMBER] = {"head_ref": MEMBER_B_BRANCH, "state": "open"}
    designated = invoke(
        world.fixture,
        "aggregate-pr", "designate", "--project", "demo", "--pr", str(PR_NUMBER),
        "--json",
    )
    assert designated.exit_code == 0, designated.stdout + designated.stderr
    assert designated.payload["authority_kind"] == "founder"
    before = world.snapshot()
    refused = land(world, revision=int(designated.payload["revision"]))
    assert refused.exit_code == 1
    assert refused.payload["error_type"] == "AggregateLandRefused"
    assert "merge-settle" in refused.payload["error"]
    assert world.snapshot() == before
    assert world.github.merge_calls == []


def test_land_refuses_a_base_repository_mismatch_with_zero_writes(
    world: World,
) -> None:
    """INFRA-485 item 4. ``land``'s PR-binding check omitted
    ``base_repository``, which the INFRA-403 convergence check
    (``GitHubClient.merge``, github.py: ``pull.head_repository !=
    repository or pull.base_repository != repository``) already
    requires. A base-repository swap the existing head/head_repository/
    repository clauses cannot see must refuse here too, with the same
    ``AggregatePrHeadDrift`` and zero writes, before any GitHub call.

    Review correction c4adadb4 packet 2: this raise used to end "run
    `aggregate-pr reconcile`", but ``reconcile`` only ever resolves a
    PENDING combined-head intent and answers ``no_intent`` once the
    designation is ``finalizing`` -- exactly the state this refusal
    requires -- so it never rebinds a ref/repository mismatch. The
    message now names the two real recoveries instead: fix the binding
    on GitHub and rerun ``land``, or retire the designation through
    exclude/release/open.
    """

    _record_b, _record_c, head, revision = two_members_finalized(world)
    prove_ci(world, head)
    world.github.pulls[PR_NUMBER]["base_repository"] = "someone-else/demo"
    before = world.snapshot()

    refused = land(world, revision=revision)

    assert refused.exit_code == 1
    assert refused.payload["error_type"] == "AggregatePrHeadDrift"
    message = refused.payload["error"]
    assert "aggregate-pr reconcile" not in message
    assert "restore its base and head on GitHub" in message
    assert "rerun `aggregate-pr land`" in message
    assert "aggregate-pr exclude" in message
    assert "aggregate-pr release" in message
    assert "aggregate-pr open" in message
    assert "repository=" in message
    assert "head_repository=" in message
    assert "base_repository='someone-else/demo'" in message
    assert world.snapshot() == before
    assert world.github.merge_calls == []
    assert world.aggregate()["state"] == "finalizing"

    # The same command, with the mismatch gone, lands normally.
    world.github.pulls[PR_NUMBER]["base_repository"] = REPOSITORY
    landed = land(world, revision=revision)
    assert landed.exit_code == 0, landed.stdout + landed.stderr
    assert landed.payload["state"] == "closed"


def test_land_refuses_a_foreign_repository_pull_and_names_the_real_recovery(
    world: World,
) -> None:
    """Review correction c4adadb4 packet 1. ``get_pull_request``'s real
    parsing path (``GitHubClient._parse_common_identity``) raises
    ``GitHubRepositoryMismatch`` for a foreign base repository, which
    ``land_aggregate`` turns into ``AggregateLandRefused(code=
    "wrong_repository")``. That message used to say "release it with
    `aggregate-pr release`", but ``release`` itself refuses while any
    member is ``'stacked'`` (``_nonterminal_obligations`` with
    ``include_stacked=True``), and ``land`` only ever reaches this
    branch on a ``finalizing`` designation -- which requires a nonempty
    stack. The advice was a closed loop. It must instead name
    ``aggregate-pr exclude`` of every stacked member first.

    This drives the full real recovery through the CLI: exclude each
    stacked member, then release, then open. The mismatch is PERSISTENT
    by nature -- the stored ``pr_number`` durably resolves to a pull
    request whose base is another repository, so nothing clears it on
    its own -- and stays injected for the entire test, including through
    exclude, release and open, never reset mid-test.

    ``aggregate-pr exclude`` itself reads the live pull request too
    (``AggregatePrCoordinator.integration_pull_closed``, to decide
    whether a rebuild is even owed). A follow-up review correction fixed
    the closed loop this created: treating the identical
    ``GitHubRepositoryMismatch`` as a retryable ``GitHubError`` made
    ``exclude`` refuse forever, which made this refusal's own named
    recovery unreachable. ``integration_pull_closed`` now catches
    ``GitHubRepositoryMismatch`` specifically and treats the integration
    pull request as not open in this repository -- the same terminal
    outcome as an actually-closed one (see
    ``test_a_closed_integration_pull_clears_with_exclude_of_every_member_then_release``):
    the member leaves the ledger with no rebuild and no push, never
    touching the foreign pull request. ``release`` retires the
    designation in its own compare-and-set transaction and then, for
    the same reason, skips (rather than attempts and fails on) closing
    a pull request it does not own. ``open`` is unaffected -- it creates
    a fresh pull request in this project's real repository and never
    reads the old one.
    """

    _record_b, _record_c, _head, revision = two_members_finalized(world)
    assert world.rows(
        "SELECT state FROM aggregate_stack_members ORDER BY position"
    ) == [("stacked",), ("stacked",)]
    world.github.foreign_repository = "someone-else/demo"
    before = world.snapshot()

    # Through the real service (the exact object the CLI dispatches to):
    # the typed ``code`` land refuses with, with zero writes.
    with pytest.raises(AggregateLandRefused) as excinfo:
        asyncio.run(
            world.harness.service.land_aggregate(
                "demo", pr_number=PR_NUMBER, expected_revision=revision
            )
        )
    assert excinfo.value.code == "wrong_repository"
    message = str(excinfo.value)
    assert "someone-else/demo" in message
    assert "aggregate-pr exclude" in message
    assert world.fixture.member_b in message
    assert world.fixture.member_c in message
    assert "aggregate-pr release" in message
    assert "aggregate-pr open" in message
    assert world.snapshot() == before
    assert world.github.merge_calls == []
    assert world.aggregate()["state"] == "finalizing"

    # The same refusal, through the CLI.
    refused = land(world, revision=revision)
    assert refused.exit_code == 1
    assert refused.payload["error_type"] == "AggregateLandRefused"
    assert world.snapshot() == before

    # The named recovery runs in order, through the real service/CLI
    # path: exclude every stacked member, then release, then open --
    # with the mismatch STILL injected the entire time. Neither exclude
    # nor release attempts a rebuild, a push or a close/edit against the
    # foreign pull request.
    for sha in (world.fixture.member_c, world.fixture.member_b):
        excluded = exclude_cli(world, sha, "wrong repository binding")
        assert excluded.exit_code == 0, excluded.stdout + excluded.stderr
        assert excluded.payload["pushed"] is False
        assert excluded.payload["rebuilt_head_sha"] is None
    assert world.rows(
        "SELECT state FROM aggregate_stack_members ORDER BY position"
    ) == [("excluded",), ("excluded",)]

    released = invoke(
        world.fixture, "aggregate-pr", "release", "--project", "demo", "--json"
    )
    assert released.exit_code == 0, released.stdout + released.stderr
    assert world.aggregate()["state"] == "closed"
    assert world.aggregate()["landed_merge_sha"] is None
    # No close or edit ever reached GitHub for the foreign pull request:
    # ``release`` retired the designation in its own transaction and
    # skipped the close once it saw the same mismatch.
    assert world.github.closed_prs == []
    assert world.github.pulls[PR_NUMBER]["state"] == "open"

    # ``aggregate-pr open`` never reads the old, foreign pull request --
    # it opens a fresh one in this project's real repository -- so it is
    # unaffected by the still-injected mismatch.
    opened = invoke(
        world.fixture, "aggregate-pr", "open", "--project", "demo", "--json"
    )
    assert opened.exit_code == 0, opened.stdout + opened.stderr
    assert opened.payload["pr_number"] == PR_NUMBER + 1
    assert opened.payload["repository"] == REPOSITORY


def test_finalize_prints_a_ci_repair_custody_target_instead_of_a_traceback(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Diagnosis section 9.2: ``finalize`` on the live ci-repair custody
    pull request returns a ``CustodyTarget``; the CLI printed it through
    the aggregate dataclass's attributes and raised ``AttributeError``."""

    target = CustodyTarget(
        kind="repair",
        table=CUSTODY_REPAIR,
        row={
            "project_key": "demo",
            "pr_number": 77,
            "state": "finalizing",
            "finalized_head_sha": "a" * 40,
            "head_sha": "a" * 40,
            "revision": 3,
            "custody_revision": 1,
            "founding_review_id": None,
        },
    )
    monkeypatch.setattr(
        AggregatePrCoordinator,
        "finalize",
        lambda self, project_key, *, pr_number, expected_revision: target,
    )
    result = invoke(
        world.fixture,
        "aggregate-pr", "finalize", "--project", "demo", "--pr", "77",
        "--expected-revision", "2", "--json",
    )
    assert result.exit_code == 0, result.stdout + result.stderr
    assert result.payload == {
        "custody": "repair",
        "project_key": "demo",
        "pr_number": 77,
        "state": "finalizing",
        "finalized_head_sha": "a" * 40,
        "head_sha": "a" * 40,
        "revision": 3,
        "custody_revision": 1,
        "founding_review_id": None,
    }



def test_a_merge_made_outside_land_is_adopted_and_verified_after_landing(
    world: World,
) -> None:
    """The exact finalized head merged by someone else (no journal row):
    ``land`` proves it, journals it as an external effect with no second
    GitHub call, and the landing enters the existing postmerge
    verification before any member settles."""

    record_b, record_c, head, revision = two_members_finalized(world)
    world.github.merge(
        REPOSITORY,
        PR_NUMBER,
        expected_head_sha=head,
        expected_head_ref=INTEGRATION_BRANCH,
        expected_base="main",
        effect_id="outside",
    )
    squash = world.fixture.origin_head("main")
    # Postmerge verification observes the LANDED commit's CI.
    prove_ci(world, squash)
    adopted = land(world, revision=revision)
    assert adopted.exit_code == 0, adopted.stdout + adopted.stderr
    assert adopted.payload["action"] == "landed"
    assert adopted.payload["merge_sha"] == squash
    assert len(world.github.merge_calls) == 1
    effect = world.harness.database.execute(
        "SELECT state, response_json FROM github_merge_effects WHERE effect_id = ?",
        (EFFECT_ID,),
    ).fetchone()
    assert effect["state"] == "completed"
    assert json.loads(effect["response_json"])["external"] is True
    assert world.rows(
        "SELECT merge_sha, candidate_sha, candidate_branch FROM ci_merge_ledger"
    ) == [(squash, head, INTEGRATION_BRANCH)]
    assert world.aggregate()["landed_merge_sha"] == squash
    states = world.rows(
        "SELECT state FROM reviews WHERE review_id IN (?, ?)",
        (record_b.review_id, record_c.review_id),
    )
    # Verified green at the landed commit, so the members settle and the
    # designation closes; the ledger row carries the verification.
    assert adopted.payload["state"] == "closed"
    assert states == [("merged",), ("merged",)]
    assert world.rows(
        "SELECT state FROM aggregate_merge_intents WHERE merge_sha = ?", (squash,)
    ) == [("landed",)]


# --- critique of 453ff477: land composed with exclude, release ------------
#
# Regression tests copied from the critic's probes
# (``crit445_probe_test.py``). Each composed ``land`` with ``exclude`` /
# ``redesignate`` / ``release`` in ONE world; before the fixes every one of
# them ended in a state no supported command could clear.


def exclude_cli(world: World, sha: str, reason: str = "red combined run") -> CliResult:
    """``aggregate-pr exclude`` through the CLI.

    Production composes ``flow.reviews`` on the CLI's own ``Database``;
    this world's ``ReviewService`` sits on a second connection and its
    ``RecordingLead`` has no ``deliver_in``, so the Builder's correction is
    given the outbox production uses, on the CLI's database.
    """

    from hermes_orchestrator import aggregate_exclusion
    from hermes_orchestrator.lead_outbox import LeadCorrectionOutbox

    real_init = aggregate_exclusion.AggregateExcluder.__init__

    def init(self: Any, **kwargs: Any) -> None:
        kwargs["reviews"]._lead = LeadCorrectionOutbox(
            database=kwargs["database"],
            events=world.harness.events,
            project_for_issue=lambda issue: "demo",
        )
        real_init(self, **kwargs)

    aggregate_exclusion.AggregateExcluder.__init__ = init  # type: ignore[method-assign]
    try:
        return invoke(
            world.fixture,
            "aggregate-pr", "exclude", "--project", "demo", "--pr", str(PR_NUMBER),
            "--candidate", sha,
            "--expected-revision", str(int(world.aggregate()["revision"])),
            "--reason", reason, "--json",
        )
    finally:
        aggregate_exclusion.AggregateExcluder.__init__ = real_init  # type: ignore[method-assign]


def _request(repository: str, number: int, kwargs: dict[str, Any]) -> dict[str, Any]:
    return {
        "repository": repository,
        "number": number,
        "sha": kwargs["expected_head_sha"],
        "head_ref": kwargs["expected_head_ref"],
        "base": kwargs["expected_base"],
        "merge_method": kwargs.get("merge_method", "squash"),
    }


def test_a_github_405_at_land_is_cleared_by_exclude_and_the_rebuilt_head_lands(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Critique B1 (probe ``test_github_405_at_land_strands_the_designation``).

    ``GitHubClient.merge`` answers a 405 that names itself by claiming the
    effect, marking it attempted, and releasing it back to ``'pending'``
    before raising ``MergeBlocked``. Before: that row blocked exclude,
    redesignate and release for ever, and a land at a rebuilt head would
    have collided with its effect id. Now: land retires its consumed
    intent, the reopen deletes the provably unsent row, and the rebuilt
    head lands under the same effect id.
    """

    from hermes_orchestrator.github import MergeBlocked as Blocked

    _record_b, record_c, head, revision = two_members_finalized(world)
    prove_ci(world, head)
    guarded = world.harness.service._merge._github
    real_merge = guarded.merge
    refusals = {"left": 1}

    def merge_405(repository: str, number: int, **kwargs: Any) -> MergeResult:
        if not refusals["left"]:
            return real_merge(repository, number, **kwargs)
        refusals["left"] -= 1
        effect_id = kwargs["effect_id"]
        claim = guarded.journal.claim(
            effect_id, request=_request(repository, number, kwargs)
        )
        guarded.journal.mark_attempted(effect_id, token=claim.token)
        guarded.journal.release(effect_id, token=claim.token)
        raise Blocked("GitHub refused the merge with status 405")

    monkeypatch.setattr(guarded, "merge", merge_405)
    blocked = land(world, revision=revision)
    assert blocked.exit_code == 1
    assert blocked.payload["error_type"] == "AggregateLandRefused"
    assert world.rows(
        "SELECT state, claim_token FROM github_merge_effects WHERE effect_id = ?",
        (EFFECT_ID,),
    ) == [("pending", None)]
    assert world.rows(
        "SELECT state FROM aggregate_merge_intents"
    ) == [("superseded",)]

    excluded = exclude_cli(world, world.fixture.member_c)
    assert excluded.exit_code == 0, excluded.stdout + excluded.stderr
    assert excluded.payload["action"] == "excluded"
    assert world.rows("SELECT count(*) FROM github_merge_effects") == [(0,)]

    refinalized = finalize(world)
    assert refinalized.exit_code == 0, refinalized.stdout + refinalized.stderr
    rebuilt = world.aggregate()["head_sha"]
    assert rebuilt != head
    prove_ci(world, rebuilt)
    landed = land(world, revision=int(world.aggregate()["revision"]))
    assert landed.exit_code == 0, landed.stdout + landed.stderr
    assert landed.payload["state"] == "closed"
    assert len(world.github.merge_calls) == 1
    assert world.github.merge_calls[0]["expected_head_sha"] == rebuilt
    assert world.rows(
        "SELECT state, head_sha FROM github_merge_effects WHERE effect_id = ?",
        (EFFECT_ID,),
    ) == [("completed", rebuilt)]
    assert world.rows(
        "SELECT issue_id, state, stack_state FROM reviews ORDER BY issue_id"
    ) == [("ENG-2", "merged", "integrated"), ("ENG-3", "corrections_required", None)]
    assert record_c.issue_id == "ENG-3"


@pytest.mark.parametrize("status", [401, 403, 404])
def test_a_permission_refusal_at_land_names_the_credential_not_exclude(
    world: World, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    """INFRA-478 (critique F-agg-advice): a 401/403/404 means the
    credential cannot merge. The refusal names that fix and the land to
    rerun, never ``aggregate-pr exclude`` of a healthy member."""

    from hermes_orchestrator.command_names import CLI_LAUNCHER
    from hermes_orchestrator.github import MergeRefused

    _record_b, _record_c, head, revision = two_members_finalized(world)
    prove_ci(world, head)
    guarded = world.harness.service._merge._github
    real_merge = guarded.merge
    refusals = {"left": 1}

    def merge_refused(repository: str, number: int, **kwargs: Any) -> MergeResult:
        if not refusals["left"]:
            return real_merge(repository, number, **kwargs)
        refusals["left"] -= 1
        effect_id = kwargs["effect_id"]
        claim = guarded.journal.claim(
            effect_id, request=_request(repository, number, kwargs)
        )
        guarded.journal.mark_attempted(effect_id, token=claim.token)
        guarded.journal.release(effect_id, token=claim.token)
        raise MergeRefused(
            f"GitHub refused the merge with status {status}", status=status
        )

    monkeypatch.setattr(guarded, "merge", merge_refused)
    blocked = land(world, revision=revision)

    assert blocked.exit_code == 1
    assert blocked.payload["error_type"] == "AggregateLandRefused"
    message = blocked.stdout + blocked.stderr
    assert "credential cannot merge" in message
    assert "exclude" not in message
    rerun = f"{CLI_LAUNCHER} aggregate-pr land --project demo --pr {PR_NUMBER}"
    assert rerun in message
    assert world.rows(
        "SELECT state, claim_token FROM github_merge_effects WHERE effect_id = ?",
        (EFFECT_ID,),
    ) == [("pending", None)]

    # Access restored: the same land merges the same head.
    landed = land(world, revision=revision)
    assert landed.exit_code == 0, landed.stdout + landed.stderr
    assert world.github.merge_calls[-1]["expected_head_sha"] == head


def test_a_merge_whose_answer_was_lost_after_github_merged_converges_on_rerun(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Critique B2 (probe ``test_merge_timeout_after_github_merged``).

    The merge PUT reached GitHub, which merged, and the answer was lost:
    the effect stays ``'attempted'``. Before: every later land refused
    naming the read-only ``hermes reconcile``. Now: the next land
    completes the effect from GitHub's merged pull request (INFRA-403
    ``complete_observed_in``) and settles, with one merge call in total.
    """

    from hermes_orchestrator.github import MergeOutcomePending

    record_b, record_c, head, revision = two_members_finalized(world)
    prove_ci(world, head)
    guarded = world.harness.service._merge._github
    journal = guarded.journal

    def merge_then_lose_the_answer(
        repository: str, number: int, **kwargs: Any
    ) -> MergeResult:
        effect_id = kwargs["effect_id"]
        claim = journal.claim(effect_id, request=_request(repository, number, kwargs))
        if claim.token is None:
            return MergeResult(
                str(claim.completed_response["sha"]), already_merged=True
            )
        journal.mark_attempted(effect_id, token=claim.token)
        world.github.merge(repository, number, **kwargs)  # GitHub merged
        raise MergeOutcomePending("merge mutation outcome is unknown: transport failed")

    monkeypatch.setattr(guarded, "merge", merge_then_lose_the_answer)
    first = land(world, revision=revision)
    assert first.exit_code == 1
    assert first.payload["error_type"] == "AggregateLandRefused"
    assert "rerun `aggregate-pr land`" in first.payload["error"].lower()
    assert world.rows(
        "SELECT state FROM github_merge_effects WHERE effect_id = ?", (EFFECT_ID,)
    ) == [("attempted",)]
    # An exclude cannot reopen under a merge that may have crossed.
    refused = exclude_cli(world, world.fixture.member_c)
    assert refused.exit_code == 1
    assert "aggregate-pr land" in refused.payload["error"]

    rerun = land(world, revision=revision)
    assert rerun.exit_code == 0, rerun.stdout + rerun.stderr
    assert rerun.payload["state"] == "closed"
    squash = world.fixture.origin_head("main")
    assert rerun.payload["merge_sha"] == squash
    assert len(world.github.merge_calls) == 1
    effect = world.rows(
        "SELECT state, response_json FROM github_merge_effects WHERE effect_id = ?",
        (EFFECT_ID,),
    )
    assert effect[0][0] == "completed"
    assert json.loads(effect[0][1]) == {"merged": True, "sha": squash, "observed": True}
    assert world.rows(
        "SELECT state, merge_sha FROM reviews WHERE review_id IN (?, ?)",
        (record_b.review_id, record_c.review_id),
    ) == [("merged", squash), ("merged", squash)]
    assert world.rows(
        "SELECT state, merge_sha FROM aggregate_merge_intents"
    ) == [("landed", squash)]
    assert world.rows(
        "SELECT count(*) FROM events WHERE event_type = 'merge_effect.resolved' "
        "AND aggregate_id = ?",
        (EFFECT_ID,),
    ) == [(1,)]


@pytest.mark.parametrize("outcome", ["merged", "blocked"])
def test_exclude_refuses_while_land_is_in_flight_then_works(
    world: World, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """Critique M1 (probe ``test_land_races_exclude_merges_excluded_member``).

    An exclude run from its own process while land is inside its GitHub
    call. Before: it reopened and excluded ENG-3 and land then merged the
    old head, ENG-3's code with it. Now: the consumed gate intent fences
    it, naming ``aggregate-pr land``; once land merged, ENG-3 landed with
    the rest; once land recorded a no-merge, the exclude works.
    """

    from hermes_orchestrator.github import MergeBlocked as Blocked

    _record_b, _record_c, head, revision = two_members_finalized(world)
    prove_ci(world, head)
    guarded = world.harness.service._merge._github
    real_merge = guarded.merge
    raced: list[CliResult] = []

    def racing_merge(repository: str, number: int, **kwargs: Any) -> MergeResult:
        if not raced:
            raced.append(exclude_cli(world, world.fixture.member_c, "race"))
            if outcome == "blocked":
                raise Blocked("pull request head changed at merge time")
        return real_merge(repository, number, **kwargs)

    monkeypatch.setattr(guarded, "merge", racing_merge)
    result = land(world, revision=revision)

    assert raced[0].exit_code == 1
    assert raced[0].payload["error_type"] == "AggregateExclusionRefused"
    assert "aggregate-pr land" in raced[0].payload["error"]
    assert world.rows(
        "SELECT count(*) FROM events WHERE event_type = "
        "'aggregate_pr.member_excluded'"
    ) == [(0,)]
    if outcome == "merged":
        assert result.exit_code == 0, result.stdout + result.stderr
        assert result.payload["state"] == "closed"
        assert world.rows(
            "SELECT issue_id, state FROM reviews ORDER BY issue_id"
        ) == [("ENG-2", "merged"), ("ENG-3", "merged")]
        return
    assert result.exit_code == 1
    assert world.rows("SELECT state FROM aggregate_merge_intents") == [
        ("superseded",)
    ]
    excluded = exclude_cli(world, world.fixture.member_c)
    assert excluded.exit_code == 0, excluded.stdout + excluded.stderr
    assert world.aggregate()["state"] == "accepting"


def test_a_closed_integration_pull_clears_with_exclude_of_every_member_then_release(
    world: World,
) -> None:
    """Critique M2 (probe ``test_closed_integration_pull_while_finalizing``),
    lead decision option (b): a pull request closed unmerged cannot merge,
    so the reopen accepts it and exclude neither rebuilds nor pushes;
    excluding every member and then ``release`` retires the designation,
    and a new ``open`` designates again."""

    _record_b, _record_c, head, revision = two_members_finalized(world)
    prove_ci(world, head)
    world.github.pulls[PR_NUMBER]["state"] = "closed"

    refused = land(world, revision=revision)
    assert refused.exit_code == 1
    assert "aggregate-pr exclude" in refused.payload["error"]
    assert "aggregate-pr release" in refused.payload["error"]

    for sha in (world.fixture.member_c, world.fixture.member_b):
        excluded = exclude_cli(world, sha, "integration pull request closed")
        assert excluded.exit_code == 0, excluded.stdout + excluded.stderr
        assert excluded.payload["pushed"] is False
        assert excluded.payload["rebuilt_head_sha"] is None
    assert world.fixture.origin_head(INTEGRATION_BRANCH) == head
    assert world.rows(
        "SELECT state FROM aggregate_stack_members ORDER BY position"
    ) == [("excluded",), ("excluded",)]

    released = invoke(
        world.fixture, "aggregate-pr", "release", "--project", "demo", "--json"
    )
    assert released.exit_code == 0, released.stdout + released.stderr
    assert world.aggregate()["state"] == "closed"

    reopened = invoke(
        world.fixture, "aggregate-pr", "open", "--project", "demo", "--json"
    )
    assert reopened.exit_code == 0, reopened.stdout + reopened.stderr
    assert reopened.payload["pr_number"] == PR_NUMBER + 1


def test_release_retires_the_designation_before_it_closes_the_pull(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Critique M2, second route: ``release`` closed the pull request before
    its obligations check committed, so an ``integrate`` racing it could
    stack a member onto a closed pull request. The retirement is now one
    compare-and-set transaction that commits first: by the time the close
    is sent, nothing can bind to the designation."""

    open_integration(world)
    real_close = world.github.close_pull_request
    seen: list[str] = []

    def close(repository: str, number: int, **kwargs: Any) -> str:
        seen.append(str(world.aggregate()["state"]))
        return real_close(repository, number, **kwargs)

    monkeypatch.setattr(world.github, "close_pull_request", close)
    released = invoke(
        world.fixture, "aggregate-pr", "release", "--project", "demo", "--json"
    )
    assert released.exit_code == 0, released.stdout + released.stderr
    assert seen == ["closed"]
    assert world.github.pulls[PR_NUMBER]["state"] == "closed"
