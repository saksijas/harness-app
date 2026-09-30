"""INFRA-445 slice A: ``aggregate-pr open`` through the real CLI.

Every test drives ``cli.main([... "aggregate-pr", "open", ...])`` -- the
production entry point, its argument parsing and its refusal handler --
against production-shaped state:

- a REAL migrated ``Database``, opened by the CLI itself from
  ``--state-dir``;
- a REAL bare ``origin`` and a REAL checkout configured as the project's
  ``repo_path``. Every SHA asserted on is a real git object; the seed
  commit's emptiness and its parent are read back out of the bare origin,
  not out of the command's own report;
- the REAL ``PullRequestPublisher``, over the REAL
  ``PullPublicationJournal`` on that same database, composed with exactly
  the custody resolver ``merge_flow.build_merge_flow`` composes. So the
  one-open-PR rule, ``awaiting_integration_binding`` and the publication
  journal are the production ones, not stand-ins;
- a GitHub double used for four things: reading a pull request, listing
  open ones, exact-head discovery and CREATING one. It never holds a head
  SHA of its own for the integration branch -- the created pull request's
  head is whatever was really pushed to the bare origin -- so "what GitHub
  reports" and "what exists" cannot disagree by fixture construction.

Nothing here touches the live database, the live worktrees, GitHub, or
the configured live worktree root.
"""

from __future__ import annotations

import json
import os
import subprocess
import types
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field, replace
from io import StringIO
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator import cli
from hermes_orchestrator.cli import main
from hermes_orchestrator.db import Database
from hermes_orchestrator.github import (
    DiscoveredPull,
    GitHubError,
    PullPublicationJournal,
    PullRequest,
    PullRequestSummary,
)
from hermes_orchestrator.merge import custody_target_for_pull
from hermes_orchestrator.pull_request_publication import (
    PullRequestPublisher,
    observe_custody_target,
)
from tests.pull_request_ownership_fixtures import every_pull_request_harness_opened

REPOSITORY = "owner/demo"
OTHER_BRANCH = "feature/eng-9"
INTEGRATION_BRANCH = "integration/demo-1"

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
    """One disposable project: a bare origin, a checkout, a state dir."""

    origin: Path
    checkout: Path
    repo_root: Path
    state_dir: Path
    main_head: str
    other_head: str

    def origin_head(self, branch: str) -> str | None:
        result = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
            cwd=self.origin,
            capture_output=True,
            text=True,
            env=_GIT_ENV,
        )
        head = result.stdout.strip()
        return head or None

    def origin_branches(self) -> list[str]:
        listing = _git(self.origin, "for-each-ref", "--format=%(refname:short)")
        return sorted(line for line in listing.splitlines() if line)


def build_fixture(tmp_path: Path) -> Fixture:
    """A real repository with an integrated base and one unrelated branch."""

    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare", "-b", "main")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    _git(checkout, "init", "-b", "main")
    _git(checkout, "remote", "add", "origin", str(origin))

    main_head = _commit(checkout, "README.md", "integrated base\n", "initial")
    _git(checkout, "push", "origin", "main")

    # One unrelated candidate branch, so "another open pull request holds
    # the slot" can be modelled with a real ref rather than a fiction.
    _git(checkout, "checkout", "-b", OTHER_BRANCH)
    other_head = _commit(checkout, "a.py", "a = 1\n", "an ordinary candidate")
    _git(checkout, "push", "origin", OTHER_BRANCH)
    _git(checkout, "checkout", "main")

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

    return Fixture(
        origin=origin,
        checkout=checkout,
        repo_root=repo_root,
        state_dir=repo_root / "state",
        main_head=main_head,
        other_head=other_head,
    )


@dataclass
class FakeGitHub:
    """A GitHub double that CREATES pull requests and records the call."""

    pulls: dict[int, PullRequest] = field(default_factory=dict)
    create_calls: list[dict[str, Any]] = field(default_factory=list)
    close_calls: list[tuple[str, int, str]] = field(default_factory=list)
    create_error: Exception | None = None
    close_error: Exception | None = None
    next_number: int = 101

    # -- reads -----------------------------------------------------------

    def get_pull_request(self, repository: str, number: int) -> PullRequest:
        pull = self.pulls.get(number)
        if pull is None:
            raise GitHubError("GitHub pull-request read returned status 404")
        return pull

    def list_open_pulls(
        self, repository: str, *, base: str
    ) -> tuple[PullRequestSummary, ...]:
        return tuple(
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
            for pull in sorted(self.pulls.values(), key=lambda p: p.number)
            if pull.state == "open" and pull.base_ref == base
        )

    def discover_pull_request(
        self,
        repository: str,
        *,
        branch: str,
        head_sha: str,
        prefer: Any = None,
    ) -> DiscoveredPull | None:
        for pull in self.pulls.values():
            if pull.head_ref == branch and pull.head_sha == head_sha:
                return DiscoveredPull(
                    number=pull.number,
                    state=pull.state,
                    merged=pull.merged,
                    head_sha=pull.head_sha,
                    merge_sha=None,
                    repository=pull.repository,
                    head_repository=pull.head_repository,
                    base_ref=pull.base_ref,
                )
        return None

    # -- mutations -------------------------------------------------------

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
        self.create_calls.append(
            {
                "repository": repository,
                "head_ref": head_ref,
                "base_ref": base_ref,
                "head_sha": head_sha,
                "title": title,
                "body": body,
            }
        )
        if self.create_error is not None:
            error, self.create_error = self.create_error, None
            raise error
        number = self.next_number
        self.next_number += 1
        created = PullRequest(
            repository=repository,
            number=number,
            state="open",
            draft=False,
            merged=False,
            mergeable=True,
            merge_commit_sha=None,
            head_sha=head_sha,
            head_ref=head_ref,
            head_repository=repository,
            base_ref=base_ref,
            base_repository=repository,
        )
        self.pulls[number] = created
        return created

    def close_pull_request(
        self,
        repository: str,
        number: int,
        *,
        comment: str,
        expected_head_sha: str | None = None,
    ) -> str:
        self.close_calls.append((repository, number, comment))
        if self.close_error is not None:
            error, self.close_error = self.close_error, None
            raise error
        pull = self.get_pull_request(repository, number)
        if pull.state != "open":
            return "already_closed"
        if expected_head_sha is not None and pull.head_sha != expected_head_sha:
            return "head_moved"
        self.pulls[number] = replace(pull, state="closed")
        return "closed"


@dataclass(frozen=True)
class CliResult:
    exit_code: int
    stdout: str
    stderr: str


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


def _flow(github: FakeGitHub, runtime: Any) -> Any:
    """The MergeFlow-shaped object ``aggregate-pr`` reads.

    ``publisher`` is the REAL ``PullRequestPublisher`` over the REAL
    journal on the CLI's own database, composed with exactly the custody
    resolver ``merge_flow.build_merge_flow`` uses (a LIVE ``'accepting'``
    designation only).
    """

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
    return types.SimpleNamespace(
        reviews=types.SimpleNamespace(github_client=github),
        publisher=publisher,
    )


@pytest.fixture
def project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Fixture, FakeGitHub]:
    fixture = build_fixture(tmp_path)
    github = FakeGitHub()
    monkeypatch.setattr(
        cli,
        "_open_merge_flow",
        lambda settings, runtime: _flow(github, runtime),
    )
    return fixture, github


def open_integration(fixture: Fixture, *extra: str) -> CliResult:
    return invoke(
        fixture, "aggregate-pr", "open", "--project", "demo", "--json", *extra
    )


def rows(fixture: Fixture, sql: str, parameters: tuple[Any, ...] = ()) -> list[Any]:
    database = Database.open(fixture.state_dir / "state.db")
    try:
        return [tuple(row) for row in database.execute(sql, parameters).fetchall()]
    finally:
        database.close()


def snapshot(fixture: Fixture) -> dict[str, list[Any]]:
    """Every table this operation could write, for a whole-row zero-write
    assertion rather than a spot check."""

    return {
        "aggregate": rows(
            fixture, "SELECT * FROM aggregate_pull_requests ORDER BY project_key"
        ),
        "members": rows(
            fixture,
            "SELECT * FROM aggregate_stack_members ORDER BY project_key, "
            "pr_number, candidate_sha",
        ),
        "publications": rows(
            fixture, "SELECT * FROM candidate_pull_requests ORDER BY publication_id"
        ),
        "reviews": rows(fixture, "SELECT * FROM reviews ORDER BY review_id"),
    }


# --- open ------------------------------------------------------------------


def test_open_seeds_publishes_and_designates_with_integration_authority(
    project: tuple[Fixture, FakeGitHub],
) -> None:
    """The whole operation, proven against real git and the real journal.

    The branch exists at origin with exactly ONE commit on top of the
    base; that commit is EMPTY (its tree is the base's); exactly one pull
    request was created and its head is that branch at that seed; and the
    designation is ``authority_kind='integration'`` with
    ``founding_review_id`` NULL and ``integration_seed_sha`` the seed.
    """

    fixture, github = project
    result = open_integration(fixture)
    assert result.exit_code == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout)

    assert payload["branch"] == INTEGRATION_BRANCH
    assert payload["base_branch"] == "main"
    assert payload["base_head_sha"] == fixture.main_head
    assert payload["seed_action"] == "created"
    assert payload["authority_kind"] == "integration"
    assert payload["founding_review_id"] is None
    assert payload["state"] == "accepting"
    assert payload["designation_revision"] == 1
    seed = payload["seed_sha"]

    # The branch really exists at origin, at exactly the reported seed.
    assert fixture.origin_head(INTEGRATION_BRANCH) == seed
    assert fixture.origin_branches() == sorted(
        [INTEGRATION_BRANCH, OTHER_BRANCH, "main"]
    )
    # ONE commit on top of the base, and it is EMPTY.
    assert _git(fixture.origin, "rev-list", f"{fixture.main_head}..{seed}") == seed
    assert _git(fixture.origin, "rev-parse", f"{seed}^") == fixture.main_head
    assert _git(fixture.origin, "rev-parse", f"{seed}^{{tree}}") == _git(
        fixture.origin, "rev-parse", f"{fixture.main_head}^{{tree}}"
    )

    # Exactly one pull request, created for THAT head on THAT branch.
    assert len(github.create_calls) == 1
    call = github.create_calls[0]
    assert call["repository"] == REPOSITORY
    assert call["head_ref"] == INTEGRATION_BRANCH
    assert call["base_ref"] == "main"
    assert call["head_sha"] == seed
    assert payload["pr_number"] == 101

    # The durable designation, read straight out of the row.
    assert rows(
        fixture,
        "SELECT pr_number, branch, base_branch, head_sha, authority_kind, "
        "integration_seed_sha, founding_review_id, founding_candidate_sha, "
        "state, revision, designation_revision FROM "
        "aggregate_pull_requests WHERE project_key = 'demo'",
    ) == [
        (
            101,
            INTEGRATION_BRANCH,
            "main",
            seed,
            "integration",
            seed,
            None,
            seed,
            "accepting",
            1,
            1,
        )
    ]
    # The publication journal row is the ordinary published one.
    assert rows(
        fixture,
        "SELECT project_key, repository, head_ref, head_sha, base_ref, "
        "state, pr_number FROM candidate_pull_requests",
    ) == [("demo", REPOSITORY, INTEGRATION_BRANCH, seed, "main", "published", 101)]

    # No scratch worktree survives the call.
    listing = _git(fixture.checkout, "worktree", "list", "--porcelain")
    assert [
        line.split(" ", 1)[1]
        for line in listing.splitlines()
        if line.startswith("worktree ")
    ] == [str(fixture.checkout)]


def test_a_replay_while_the_designation_is_live_refuses_with_zero_writes(
    project: tuple[Fixture, FakeGitHub],
) -> None:
    """The one-open-PR rule, stated where it is still free.

    A second ``open`` against a live designation refuses BEFORE any git
    or GitHub mutation: no second seed commit, no second pull request, and
    the whole database byte-identical.
    """

    fixture, github = project
    first = open_integration(fixture)
    assert first.exit_code == 0, first.stdout + first.stderr
    seed = json.loads(first.stdout)["seed_sha"]

    before = snapshot(fixture)
    branches_before = fixture.origin_branches()

    replay = open_integration(fixture)
    assert replay.exit_code == 1
    refusal = json.loads(replay.stdout)
    assert refusal["error_type"] == "IntegrationBranchRefused"
    assert "already has a live integration aggregate pull request #101" in (
        refusal["error"]
    )
    assert "aggregate-pr release" in refusal["error"]

    assert len(github.create_calls) == 1
    assert snapshot(fixture) == before
    assert fixture.origin_branches() == branches_before
    assert fixture.origin_head(INTEGRATION_BRANCH) == seed


def test_open_refuses_while_another_pull_request_holds_the_slot(
    project: tuple[Fixture, FakeGitHub],
) -> None:
    """An unrelated open pull request occupies the single slot.

    The publisher's own ``open_pull_request_occupied`` decision is what
    refuses -- there is no live designation for its custody resolver to
    find -- so no aggregate row is written and no pull request is created.
    The seed IS pushed first (it is the publication's identity), and the
    refusal says so, so the retry after the slot frees is the same command
    with no new commit.
    """

    fixture, github = project
    github.pulls[7] = PullRequest(
        repository=REPOSITORY,
        number=7,
        state="open",
        draft=False,
        merged=False,
        mergeable=True,
        merge_commit_sha=None,
        head_sha=fixture.other_head,
        head_ref=OTHER_BRANCH,
        head_repository=REPOSITORY,
        base_ref="main",
        base_repository=REPOSITORY,
    )

    result = open_integration(fixture)
    assert result.exit_code == 1
    refusal = json.loads(result.stdout)
    assert refusal["error_type"] == "IntegrationBranchRefused"
    assert "open_pull_request_occupied" in refusal["error"]

    assert github.create_calls == []
    assert rows(fixture, "SELECT * FROM aggregate_pull_requests") == []
    # The seed exists; the publication row is the retryable 'pending'.
    assert fixture.origin_head(INTEGRATION_BRANCH) is not None
    assert rows(
        fixture, "SELECT state, reason FROM candidate_pull_requests"
    ) == [("pending", "open_pull_request_occupied")]


def test_a_crash_after_the_push_reuses_the_seed_instead_of_making_another(
    project: tuple[Fixture, FakeGitHub],
) -> None:
    """The push/publish crash window converges on re-run.

    The first ``open`` dies after the seed is pushed and before the pull
    request is created. The second finds the owned ref, PROVES it is an
    empty seed of this base, and adopts it -- one seed commit for the
    whole lifetime of the branch, and the pull request's head is that
    same commit.
    """

    fixture, github = project

    boom = RuntimeError("crash after push, before publish")

    def die(*arguments: Any, **keywords: Any) -> Any:
        raise boom

    # A nested context, never ``monkeypatch.undo()``: undo would also
    # unwind the fixture's own ``_open_merge_flow`` patch and send
    # the retry at the real production composition.
    with pytest.MonkeyPatch.context() as crash:
        crash.setattr(PullRequestPublisher, "ensure", die)
        with pytest.raises(RuntimeError):
            open_integration(fixture)

    seed = fixture.origin_head(INTEGRATION_BRANCH)
    assert seed is not None
    assert rows(fixture, "SELECT * FROM aggregate_pull_requests") == []

    result = open_integration(fixture)
    assert result.exit_code == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert payload["seed_action"] == "reused"
    assert payload["seed_sha"] == seed
    assert fixture.origin_head(INTEGRATION_BRANCH) == seed
    assert github.create_calls[0]["head_sha"] == seed
    assert rows(
        fixture,
        "SELECT integration_seed_sha, head_sha FROM aggregate_pull_requests",
    ) == [(seed, seed)]


def test_a_crash_after_publication_designates_the_already_created_pull(
    project: tuple[Fixture, FakeGitHub],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The publish/designate crash window converges on re-run.

    The pull request is created and the journal row completed, then the
    designation dies. Re-running adopts the published row (no second
    POST) and designates that exact pull request.
    """

    fixture, github = project
    from hermes_orchestrator.merge import AggregatePrCoordinator

    boom = RuntimeError("crash after publish, before designate")
    original = AggregatePrCoordinator.designate

    def die(*arguments: Any, **keywords: Any) -> Any:
        raise boom

    monkeypatch.setattr(AggregatePrCoordinator, "designate", die)
    with pytest.raises(RuntimeError):
        open_integration(fixture)
    monkeypatch.setattr(AggregatePrCoordinator, "designate", original)

    assert len(github.create_calls) == 1
    assert rows(fixture, "SELECT * FROM aggregate_pull_requests") == []
    assert rows(fixture, "SELECT state, pr_number FROM candidate_pull_requests") == [
        ("published", 101)
    ]

    result = open_integration(fixture)
    assert result.exit_code == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert payload["pr_number"] == 101
    assert payload["seed_action"] == "reused"
    # No second POST: the published journal row was adopted.
    assert len(github.create_calls) == 1
    assert rows(
        fixture, "SELECT pr_number, authority_kind FROM aggregate_pull_requests"
    ) == [(101, "integration")]


def test_open_refuses_a_base_that_is_not_the_integration_branch(
    project: tuple[Fixture, FakeGitHub],
) -> None:
    """``--base`` is an assertion, not a choice: refused before any write.

    ``designate`` refuses a pull request whose base is not the configured
    integration branch, so accepting a different one here would create a
    branch and a pull request that the very next step throws away.
    """

    fixture, github = project
    result = open_integration(fixture, "--base", OTHER_BRANCH)
    assert result.exit_code == 1
    refusal = json.loads(result.stdout)
    assert refusal["error_type"] == "IntegrationBranchRefused"
    assert (
        "is not the integration branch 'main' configured for project "
        "'demo'"
    ) in refusal["error"]

    assert github.create_calls == []
    assert fixture.origin_branches() == [OTHER_BRANCH, "main"]
    assert snapshot(fixture)["aggregate"] == []


def test_open_refuses_a_foreign_branch_occupying_the_owned_name(
    project: tuple[Fixture, FakeGitHub],
) -> None:
    """A non-empty commit on the owned ref is never adopted.

    Adopting it would designate a head nobody proved, so the refusal is
    typed and zero-write -- including no pull request.
    """

    fixture, github = project
    _git(fixture.checkout, "checkout", "-b", INTEGRATION_BRANCH, "main")
    _commit(fixture.checkout, "z.py", "z = 1\n", "not a seed")
    _git(fixture.checkout, "push", "origin", INTEGRATION_BRANCH)
    _git(fixture.checkout, "checkout", "main")
    foreign = fixture.origin_head(INTEGRATION_BRANCH)

    result = open_integration(fixture)
    assert result.exit_code == 1
    refusal = json.loads(result.stdout)
    assert refusal["error_type"] == "IntegrationBranchRefused"
    assert "not an empty seed commit" in refusal["error"]

    assert github.create_calls == []
    assert fixture.origin_head(INTEGRATION_BRANCH) == foreign
    assert snapshot(fixture)["aggregate"] == []


# --- release: the reversal -------------------------------------------------


def test_release_of_an_empty_ledger_integration_designation_closes_the_pull(
    project: tuple[Fixture, FakeGitHub],
) -> None:
    """``aggregate-pr open`` is genuinely reversible.

    ``release`` closes the Reviewer-owned pull request and retires the
    designation, advancing ``designation_revision``, so the single
    open-PR slot is freed and a later ``open`` gets its own branch name.
    """

    fixture, github = project
    opened = open_integration(fixture)
    assert opened.exit_code == 0, opened.stdout + opened.stderr

    released = invoke(
        fixture, "aggregate-pr", "release", "--project", "demo", "--json"
    )
    assert released.exit_code == 0, released.stdout + released.stderr
    assert json.loads(released.stdout)["state"] == "released"

    assert [(repository, number) for repository, number, _ in github.close_calls] == [
        (REPOSITORY, 101)
    ]
    assert github.pulls[101].state == "closed"
    assert rows(
        fixture,
        "SELECT state, designation_revision, authority_kind FROM "
        "aggregate_pull_requests WHERE project_key = 'demo'",
    ) == [("closed", 2, "integration")]

    # And the slot is genuinely free: a fresh open designates again,
    # under its OWN branch name. ``release`` advanced the designation
    # revision to 2 and the replacement designation advances it again,
    # so the successor is 3 -- the name and the row always agree, and
    # the retired branch name is never reused.
    again = open_integration(fixture)
    assert again.exit_code == 0, again.stdout + again.stderr
    successor = json.loads(again.stdout)
    assert successor["designation_revision"] == 3
    assert successor["branch"] == "integration/demo-3"
    assert rows(
        fixture,
        "SELECT branch, designation_revision, authority_kind FROM "
        "aggregate_pull_requests WHERE project_key = 'demo'",
    ) == [("integration/demo-3", 3, "integration")]


def test_a_failed_close_after_the_retirement_converges_on_rerun(
    project: tuple[Fixture, FakeGitHub],
) -> None:
    """The retirement commits BEFORE the close (critique M2 of 453ff477).

    Closing first let an ``integrate`` racing the release stack a member
    onto a pull request that had just been closed. Retired first, nothing
    can bind to the designation any more; a failed close is a typed
    refusal naming the retry, and re-running ``release`` closes the pull
    request of the retired, unlanded integration row.
    """

    fixture, github = project
    opened = open_integration(fixture)
    assert opened.exit_code == 0, opened.stdout + opened.stderr

    github.close_error = GitHubError("GitHub close returned status 503")
    refused = invoke(
        fixture, "aggregate-pr", "release", "--project", "demo", "--json"
    )
    assert refused.exit_code == 1
    payload = json.loads(refused.stdout)
    assert payload["error_type"] == "AggregatePrConflict"
    assert "could not be closed" in payload["error"]
    assert "aggregate-pr release" in payload["error"]
    assert github.pulls[101].state == "open"
    assert rows(
        fixture,
        "SELECT state, designation_revision FROM aggregate_pull_requests "
        "WHERE project_key = 'demo'",
    ) == [("closed", 2)]

    # Retrying converges, and a further replay is a no-op.
    github.close_error = None
    retried = invoke(
        fixture, "aggregate-pr", "release", "--project", "demo", "--json"
    )
    assert retried.exit_code == 0, retried.stdout + retried.stderr
    assert github.pulls[101].state == "closed"
    replayed = invoke(
        fixture, "aggregate-pr", "release", "--project", "demo", "--json"
    )
    assert replayed.exit_code == 0, replayed.stdout + replayed.stderr
    assert rows(
        fixture,
        "SELECT state, designation_revision FROM aggregate_pull_requests "
        "WHERE project_key = 'demo'",
    ) == [("closed", 2)]


def test_release_of_a_founder_designation_never_touches_github(
    project: tuple[Fixture, FakeGitHub],
) -> None:
    """``pr2-reboot``'s shape is untouched: no close, byte-for-byte.

    A founder designation's head branch belongs to a Builder, and closing
    it is not this command's business.
    """

    fixture, github = project
    github.pulls[14] = PullRequest(
        repository=REPOSITORY,
        number=14,
        state="open",
        draft=False,
        merged=False,
        mergeable=True,
        merge_commit_sha=None,
        head_sha=fixture.other_head,
        head_ref=OTHER_BRANCH,
        head_repository=REPOSITORY,
        base_ref="main",
        base_repository=REPOSITORY,
    )
    designated = invoke(
        fixture,
        "aggregate-pr",
        "designate",
        "--project",
        "demo",
        "--pr",
        "14",
        "--json",
    )
    assert designated.exit_code == 0, designated.stdout + designated.stderr
    assert json.loads(designated.stdout)["authority_kind"] == "founder"

    released = invoke(
        fixture, "aggregate-pr", "release", "--project", "demo", "--json"
    )
    assert released.exit_code == 0, released.stdout + released.stderr
    assert github.close_calls == []
    assert github.pulls[14].state == "open"


# --- the founder shape is unchanged ----------------------------------------


def test_a_founder_designation_round_trips_unchanged_through_the_migration(
    project: tuple[Fixture, FakeGitHub],
) -> None:
    """Migration 0131 changes no founder row's behaviour.

    The row a plain ``designate`` writes carries ``authority_kind =
    'founder'`` and ``integration_seed_sha`` NULL, and a replay of the
    identical designation still converges the founding review id exactly
    as it did before -- the one thing a founder replay may still do.
    """

    fixture, github = project
    github.pulls[14] = PullRequest(
        repository=REPOSITORY,
        number=14,
        state="open",
        draft=False,
        merged=False,
        mergeable=True,
        merge_commit_sha=None,
        head_sha=fixture.other_head,
        head_ref=OTHER_BRANCH,
        head_repository=REPOSITORY,
        base_ref="main",
        base_repository=REPOSITORY,
    )
    first = invoke(
        fixture,
        "aggregate-pr",
        "designate",
        "--project",
        "demo",
        "--pr",
        "14",
        "--json",
    )
    assert first.exit_code == 0, first.stdout + first.stderr
    assert rows(
        fixture,
        "SELECT authority_kind, integration_seed_sha, founding_review_id, "
        "founding_candidate_sha FROM aggregate_pull_requests",
    ) == [("founder", None, None, fixture.other_head)]

    database = Database.open(fixture.state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO reviews(review_id, project_key, issue_id, "
                "event_id, repository, branch, pr_number, reviewed_sha, "
                "state, merge_sha, reason, projection_json, created_at, "
                "updated_at) VALUES ('review:demo:founder', 'demo', "
                "'ENG-1', 'evt-founder', ?, ?, 14, ?, 'approved', NULL, "
                "NULL, NULL, '2026-09-22T00:00:00+00:00', "
                "'2026-09-22T00:00:00+00:00')",
                (REPOSITORY, OTHER_BRANCH, fixture.other_head),
            )
    finally:
        database.close()

    replay = invoke(
        fixture,
        "aggregate-pr",
        "designate",
        "--project",
        "demo",
        "--pr",
        "14",
        "--json",
    )
    assert replay.exit_code == 0, replay.stdout + replay.stderr
    assert rows(
        fixture,
        "SELECT authority_kind, integration_seed_sha, founding_review_id, "
        "revision, designation_revision FROM aggregate_pull_requests",
    ) == [("founder", None, "review:demo:founder", 1, 1)]


def test_designate_refuses_to_change_a_live_designations_authority(
    project: tuple[Fixture, FakeGitHub],
) -> None:
    """Authority is immutable for the life of a designation.

    Re-``designate``-ing the Reviewer-owned pull request as a FOUNDER
    designation would silently change who may authorize its combined head
    under every binding already taken against it.
    """

    fixture, _ = project
    opened = open_integration(fixture)
    assert opened.exit_code == 0, opened.stdout + opened.stderr
    before = snapshot(fixture)

    refused = invoke(
        fixture,
        "aggregate-pr",
        "designate",
        "--project",
        "demo",
        "--pr",
        "101",
        "--json",
    )
    assert refused.exit_code == 1
    payload = json.loads(refused.stdout)
    assert payload["error_type"] == "AggregatePrConflict"
    assert "'integration' authority, not 'founder'" in payload["error"]
    assert "aggregate-pr release" in payload["error"]
    assert snapshot(fixture) == before


def test_an_integration_designation_never_binds_a_founding_review(
    project: tuple[Fixture, FakeGitHub],
) -> None:
    """``founding_review_id`` stays NULL for ever.

    Even with a review row at the seed's exact sha on the owned branch --
    the row a founder replay WOULD adopt -- an integration designation
    binds nothing, because an owned branch is nobody's candidate branch
    and a founding authority bound here could never be exercised
    (``_founding_authority_refusal`` clause (e)).
    """

    fixture, _ = project
    opened = open_integration(fixture)
    assert opened.exit_code == 0, opened.stdout + opened.stderr
    seed = json.loads(opened.stdout)["seed_sha"]

    database = Database.open(fixture.state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO reviews(review_id, project_key, issue_id, "
                "event_id, repository, branch, pr_number, reviewed_sha, "
                "state, merge_sha, reason, projection_json, created_at, "
                "updated_at) VALUES ('review:demo:seed', 'demo', 'ENG-1', "
                "'evt-seed', ?, ?, 101, ?, 'approved', NULL, NULL, NULL, "
                "'2026-09-22T00:00:00+00:00', '2026-09-22T00:00:00+00:00')",
                (REPOSITORY, INTEGRATION_BRANCH, seed),
            )
    finally:
        database.close()

    # A replay of the SAME open refuses (one live designation), and the
    # founder-replay convergence it would otherwise reach is unreachable.
    replay = open_integration(fixture)
    assert replay.exit_code == 1
    assert rows(
        fixture, "SELECT founding_review_id FROM aggregate_pull_requests"
    ) == [(None,)]


def test_integration_open_prints_rendered_command_names(
    project: tuple[Fixture, FakeGitHub],
) -> None:
    """Printed commands use command_names.render, not hard-coded names.

    Both error messages that mention hermes commands should use the
    configured launcher name via command_names.render.
    """
    from hermes_orchestrator import command_names

    fixture, _ = project
    # First open succeeds
    first = open_integration(fixture)
    assert first.exit_code == 0, first.stdout + first.stderr

    # Second open (replay) should refuse with a message containing the
    # rendered command for "aggregate-pr release"
    replay = open_integration(fixture)
    assert replay.exit_code == 1
    refusal = json.loads(replay.stdout)
    expected_command = command_names.render("aggregate-pr", "release")
    assert expected_command in refusal["error"]
