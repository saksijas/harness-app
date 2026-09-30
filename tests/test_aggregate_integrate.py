"""INFRA-445 slice B: ``aggregate-pr integrate`` through the real CLI.

Every test here drives ``cli.main([... "aggregate-pr", "integrate", ...])``
-- the production entry point, with the production argument parsing and
the production refusal handler -- against production-shaped state:

- a REAL migrated ``Database``, opened by the CLI itself from
  ``--state-dir``;
- a REAL bare ``origin`` repository and a REAL checkout configured as the
  project's ``repo_path``, with the founder's branch and each member's
  branch at genuinely distinct commits. Every SHA asserted on is a real
  git object, and every ancestry assertion is answered by real git;
- a designated FOUNDER-shape aggregate (``aggregate-pr designate``, run
  through the same CLI) whose branch is the founding candidate's own
  branch, exactly as production binds it;
- members admitted the way the schema records them: an ``approved``,
  unmerged review at the member's exact reviewed SHA, carrying the
  member's OWN branch, ``stack_state='pending'`` and the aggregate pull
  request and designation revision it was admitted under -- the exact
  tuple ``_bound_member_review`` compares against;
- a GitHub double used for ONE thing only: reading the live pull request.
  It does not hold a head SHA of its own -- it reads the bare origin's
  real ref, so "what GitHub reports" and "what was pushed" can never
  disagree by fixture construction, which is precisely the agreement the
  ``prepare``/push/``stack`` sequence depends on.

Nothing here touches the live database, the live worktrees, GitHub, or
the configured live worktree root; the scratch worktrees ``integrate``
creates are asserted to be gone afterwards.
"""

from __future__ import annotations

import json
import os
import subprocess
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator import cli
from hermes_orchestrator.cli import main
from hermes_orchestrator.db import Database
from hermes_orchestrator.github import PullRequest, PullRequestSummary

PR_NUMBER = 14
REPOSITORY = "owner/demo"
FOUNDER_BRANCH = "feature/eng-1"
MEMBER_B_BRANCH = "feature/eng-2"
MEMBER_C_BRANCH = "feature/eng-3"
CONFLICT_BRANCH = "feature/eng-4"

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
    founder: str
    member_b: str
    member_c: str
    conflicting: str

    def origin_head(self, branch: str) -> str:
        return _git(self.origin, "rev-parse", f"refs/heads/{branch}")


def build_fixture(tmp_path: Path) -> Fixture:
    """A real founder-shape aggregate repository.

    ``main`` carries the integrated base. The FOUNDER branch (the
    aggregate pull request's own branch, which is how ``designate``
    binds it today) and three independent member branches each branch
    from it with their own commit. ``CONFLICT_BRANCH`` deliberately
    writes the SAME file the founder's own commit added, with different
    content, so merging it into the founder's head is a real add/add
    conflict -- not a staged one.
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

    _git(checkout, "checkout", "-b", FOUNDER_BRANCH)
    founder = _commit(checkout, "a.py", "a = 1\n", "founding candidate")
    _git(checkout, "push", "origin", FOUNDER_BRANCH)

    _git(checkout, "checkout", "main")
    _git(checkout, "checkout", "-b", MEMBER_B_BRANCH)
    member_b = _commit(checkout, "b.py", "b = 1\n", "member B")
    _git(checkout, "push", "origin", MEMBER_B_BRANCH)

    _git(checkout, "checkout", "main")
    _git(checkout, "checkout", "-b", MEMBER_C_BRANCH)
    member_c = _commit(checkout, "c.py", "c = 1\n", "member C")
    _git(checkout, "push", "origin", MEMBER_C_BRANCH)

    _git(checkout, "checkout", "main")
    _git(checkout, "checkout", "-b", CONFLICT_BRANCH)
    conflicting = _commit(checkout, "a.py", "a = 99\n", "member X (conflicts)")
    _git(checkout, "push", "origin", CONFLICT_BRANCH)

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
        founder=founder,
        member_b=member_b,
        member_c=member_c,
        conflicting=conflicting,
    )


class LiveOriginGitHub:
    """A GitHub double whose pull-request head IS the real origin ref.

    The only GitHub fact ``integrate`` consumes is the aggregate pull
    request's live head, read by ``prepare`` before the push and by
    ``stack`` after it. Holding that as a settable fixture field would
    let the double agree with a push that never happened, which is the
    exact failure ``stack``'s live-head probe exists to catch. So it is
    not held at all: every read resolves the bare origin's real
    ``refs/heads/<branch>``.
    """

    def __init__(self, fixture: Fixture, *, branch: str = FOUNDER_BRANCH) -> None:
        self._fixture = fixture
        self._branch = branch
        self.get_calls: list[tuple[str, int]] = []
        self.mergeable: bool | None = True
        self.state = "open"

    def _head(self) -> str:
        return self._fixture.origin_head(self._branch)

    def get_pull_request(self, repository: str, number: int) -> PullRequest:
        self.get_calls.append((repository, number))
        return PullRequest(
            repository=REPOSITORY,
            number=number,
            state=self.state,
            draft=False,
            merged=False,
            mergeable=self.mergeable,
            merge_commit_sha=None,
            head_sha=self._head(),
            head_ref=self._branch,
            head_repository=REPOSITORY,
            base_ref="main",
            base_repository=REPOSITORY,
        )

    def list_open_pulls(
        self, repository: str, *, base: str
    ) -> tuple[PullRequestSummary, ...]:
        return (
            PullRequestSummary(
                repository=REPOSITORY,
                number=PR_NUMBER,
                state=self.state,
                draft=False,
                head_sha=self._head(),
                head_ref=self._branch,
                head_repository=REPOSITORY,
                base_ref="main",
                base_repository=REPOSITORY,
            ),
        )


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


def seed_review(
    fixture: Fixture,
    *,
    review_id: str,
    issue_id: str,
    branch: str,
    reviewed_sha: str,
    stack_state: str | None = None,
    aggregate_pr_number: int | None = None,
    aggregate_revision: int | None = None,
    state: str = "approved",
) -> None:
    """Insert one review row exactly as the schema records it.

    A stack member's ``pr_number`` is the AGGREGATE's while its
    ``branch`` stays its own -- the identity asymmetry
    ``_bound_member_review`` and ``member_review`` both read.
    """

    database = Database.open(fixture.state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO reviews(review_id, project_key, issue_id, "
                "event_id, repository, branch, pr_number, reviewed_sha, "
                "state, merge_sha, reason, projection_json, created_at, "
                "updated_at, stack_state, aggregate_pr_number, "
                "aggregate_revision) VALUES (?, 'demo', ?, ?, ?, ?, ?, ?, "
                "?, NULL, NULL, NULL, '2026-09-22T00:00:00+00:00', "
                "'2026-09-22T00:00:00+00:00', ?, ?, ?)",
                (
                    review_id,
                    issue_id,
                    f"evt-{review_id}",
                    REPOSITORY,
                    branch,
                    PR_NUMBER,
                    reviewed_sha,
                    state,
                    stack_state,
                    aggregate_pr_number,
                    aggregate_revision,
                ),
            )
    finally:
        database.close()


def rows(fixture: Fixture, sql: str, parameters: tuple[Any, ...] = ()) -> list[Any]:
    database = Database.open(fixture.state_dir / "state.db")
    try:
        return [tuple(row) for row in database.execute(sql, parameters).fetchall()]
    finally:
        database.close()


def aggregate_row(fixture: Fixture) -> Any:
    return rows(
        fixture,
        "SELECT revision, designation_revision, head_sha, state, "
        "intent_state FROM aggregate_pull_requests WHERE project_key = 'demo'",
    )[0]


def snapshot(fixture: Fixture) -> dict[str, list[Any]]:
    """Every row this operation could possibly write, for a zero-write
    assertion that is a whole-table compare rather than a spot check."""

    return {
        "aggregate": rows(
            fixture, "SELECT * FROM aggregate_pull_requests ORDER BY project_key"
        ),
        "members": rows(
            fixture,
            "SELECT * FROM aggregate_stack_members ORDER BY project_key, "
            "pr_number, candidate_sha",
        ),
        "reviews": rows(fixture, "SELECT * FROM reviews ORDER BY review_id"),
    }


def designate(fixture: Fixture) -> None:
    result = invoke(
        fixture,
        "aggregate-pr",
        "designate",
        "--project",
        "demo",
        "--pr",
        str(PR_NUMBER),
        "--json",
    )
    assert result.exit_code == 0, result.stdout + result.stderr


@pytest.fixture
def aggregate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Fixture, LiveOriginGitHub]:
    """A designated founder-shape aggregate with member B admitted."""

    fixture = build_fixture(tmp_path)
    github = LiveOriginGitHub(fixture)
    import types

    monkeypatch.setattr(
        cli,
        "_open_merge_flow",
        lambda settings, runtime: types.SimpleNamespace(
            reviews=types.SimpleNamespace(github_client=github)
        ),
    )
    designate(fixture)
    seed_review(
        fixture,
        review_id="review:demo:founder",
        issue_id="ENG-1",
        branch=FOUNDER_BRANCH,
        reviewed_sha=fixture.founder,
    )
    seed_review(
        fixture,
        review_id="review:demo:member-b",
        issue_id="ENG-2",
        branch=MEMBER_B_BRANCH,
        reviewed_sha=fixture.member_b,
        stack_state="pending",
        aggregate_pr_number=PR_NUMBER,
        aggregate_revision=1,
    )
    return fixture, github


def integrate(
    fixture: Fixture, *, candidate: str, revision: int
) -> CliResult:
    return invoke(
        fixture,
        "aggregate-pr",
        "integrate",
        "--project",
        "demo",
        "--pr",
        str(PR_NUMBER),
        "--candidate",
        candidate,
        "--expected-revision",
        str(revision),
        "--json",
    )


def worktrees_of(fixture: Fixture) -> list[str]:
    listing = _git(fixture.checkout, "worktree", "list", "--porcelain")
    return [
        line.split(" ", 1)[1]
        for line in listing.splitlines()
        if line.startswith("worktree ")
    ]


# --- normal success ---------------------------------------------------------


def test_integrate_builds_pushes_and_stacks_one_member(
    aggregate: tuple[Fixture, LiveOriginGitHub]
) -> None:
    """The whole missing step, in one supported command.

    The combined head is really pushed, the member's exact reviewed SHA
    is a true ANCESTOR of it (which is what every later proof reads
    back), the member is recorded ``'stacked'``, its review mirror
    advances exactly as ``stack`` advances it today, the tracked head and
    revision move once, and the scratch worktree is gone.
    """

    fixture, _ = aggregate
    before = aggregate_row(fixture)
    assert before == (1, 1, fixture.founder, "accepting", "none")

    result = integrate(fixture, candidate=fixture.member_b, revision=1)
    assert result.exit_code == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    combined = payload["combined_head_sha"]

    assert payload["action"] == "integrated"
    assert payload["pushed"] is True
    assert payload["reconcile_action"] == "no_intent"
    assert payload["incorporation_kind"] == "ancestor"
    assert payload["state"] == "stacked"
    assert payload["position"] == 1
    assert payload["issue_id"] == "ENG-2"

    # The push really happened, onto the aggregate's own branch.
    assert fixture.origin_head(FOUNDER_BRANCH) == combined
    assert combined != fixture.founder

    # --no-ff: BOTH the tracked prior head and the member's exact
    # reviewed SHA are ancestors of the combined head. That is the
    # relation _prove_cumulative, _classify_incorporation and
    # settle_stacked_members all read.
    for sha in (fixture.founder, fixture.member_b):
        assert (
            subprocess.run(
                ["git", "merge-base", "--is-ancestor", sha, combined],
                cwd=fixture.checkout,
                env=_GIT_ENV,
            ).returncode
            == 0
        ), sha
    parents = _git(fixture.checkout, "rev-list", "--parents", "-n", "1", combined)
    assert parents.split()[1:] == [fixture.founder, fixture.member_b]

    # Exactly what ``stack`` journals, and nothing else.
    assert aggregate_row(fixture) == (2, 1, combined, "accepting", "none")
    assert rows(
        fixture,
        "SELECT candidate_sha, issue_id, review_id, stacked_head_sha, "
        "position, incorporation_kind, state FROM aggregate_stack_members",
    ) == [
        (
            fixture.member_b,
            "ENG-2",
            "review:demo:member-b",
            combined,
            1,
            "ancestor",
            "stacked",
        )
    ]
    assert rows(
        fixture,
        "SELECT stack_state, aggregate_pr_number FROM reviews "
        "WHERE review_id = 'review:demo:member-b'",
    ) == [("stacked", PR_NUMBER)]
    # The founding review is untouched: it is not a member.
    assert rows(
        fixture,
        "SELECT stack_state, merge_sha FROM reviews "
        "WHERE review_id = 'review:demo:founder'",
    ) == [(None, None)]

    # The Reviewer's scratch worktree is always removed.
    assert worktrees_of(fixture) == [str(fixture.checkout)]


def test_two_members_land_on_one_combined_head(
    aggregate: tuple[Fixture, LiveOriginGitHub]
) -> None:
    """The point of the ticket: several approved candidates under one head.

    Each ``integrate`` is cumulative over the previous one -- the second
    combined head contains the first member as well as the second -- which
    is what lets one CI run and one merge carry both.
    """

    fixture, _ = aggregate
    seed_review(
        fixture,
        review_id="review:demo:member-c",
        issue_id="ENG-3",
        branch=MEMBER_C_BRANCH,
        reviewed_sha=fixture.member_c,
        stack_state="pending",
        aggregate_pr_number=PR_NUMBER,
        aggregate_revision=1,
    )

    first = integrate(fixture, candidate=fixture.member_b, revision=1)
    assert first.exit_code == 0, first.stdout + first.stderr
    second = integrate(fixture, candidate=fixture.member_c, revision=2)
    assert second.exit_code == 0, second.stdout + second.stderr
    head = json.loads(second.stdout)["combined_head_sha"]

    for sha in (fixture.founder, fixture.member_b, fixture.member_c):
        assert (
            subprocess.run(
                ["git", "merge-base", "--is-ancestor", sha, head],
                cwd=fixture.checkout,
                env=_GIT_ENV,
            ).returncode
            == 0
        ), sha
    assert fixture.origin_head(FOUNDER_BRANCH) == head
    assert aggregate_row(fixture) == (3, 1, head, "accepting", "none")
    assert rows(
        fixture,
        "SELECT candidate_sha, position, state FROM aggregate_stack_members "
        "ORDER BY position",
    ) == [(fixture.member_b, 1, "stacked"), (fixture.member_c, 2, "stacked")]
    assert sorted(
        rows(
            fixture,
            "SELECT review_id, stack_state FROM reviews WHERE "
            "stack_state IS NOT NULL",
        )
    ) == [
        ("review:demo:member-b", "stacked"),
        ("review:demo:member-c", "stacked"),
    ]


# --- replay -----------------------------------------------------------------


def test_replaying_the_identical_command_is_a_no_op(
    aggregate: tuple[Fixture, LiveOriginGitHub]
) -> None:
    """An identical replay carries the revision the first call consumed.

    It must therefore NOT be answered with a stale-revision refusal: an
    already-recorded member is the answer, returned as a success with
    nothing pushed and no row changed.
    """

    fixture, _ = aggregate
    first = integrate(fixture, candidate=fixture.member_b, revision=1)
    assert first.exit_code == 0, first.stdout + first.stderr
    combined = json.loads(first.stdout)["combined_head_sha"]
    after_first = snapshot(fixture)

    replay = integrate(fixture, candidate=fixture.member_b, revision=1)
    assert replay.exit_code == 0, replay.stdout + replay.stderr
    payload = json.loads(replay.stdout)
    assert payload["action"] == "already_stacked"
    assert payload["pushed"] is False
    assert payload["combined_head_sha"] == combined

    assert snapshot(fixture) == after_first
    assert fixture.origin_head(FOUNDER_BRANCH) == combined
    assert worktrees_of(fixture) == [str(fixture.checkout)]


# --- refusals, all with zero writes -----------------------------------------


def test_a_conflicting_member_refuses_before_prepare_with_zero_writes(
    aggregate: tuple[Fixture, LiveOriginGitHub]
) -> None:
    """A real add/add conflict, refused before any journal row exists.

    The publication intent is the durable boundary; this refusal happens
    on the near side of it, so the whole aggregate, member and review
    state is byte-identical afterwards and the founder's branch never
    moves.
    """

    fixture, _ = aggregate
    seed_review(
        fixture,
        review_id="review:demo:member-x",
        issue_id="ENG-4",
        branch=CONFLICT_BRANCH,
        reviewed_sha=fixture.conflicting,
        stack_state="pending",
        aggregate_pr_number=PR_NUMBER,
        aggregate_revision=1,
    )
    before = snapshot(fixture)

    result = integrate(fixture, candidate=fixture.conflicting, revision=1)
    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["error_type"] == "AggregateMemberConflicts"
    assert "does not compose with the aggregate's tracked head" in payload["error"]
    assert "every other member still integrates" in payload["error"]

    assert snapshot(fixture) == before
    assert aggregate_row(fixture)[4] == "none"
    assert fixture.origin_head(FOUNDER_BRANCH) == fixture.founder
    assert worktrees_of(fixture) == [str(fixture.checkout)]

    # And the rest still land: the clean member integrates afterwards.
    clean = integrate(fixture, candidate=fixture.member_b, revision=1)
    assert clean.exit_code == 0, clean.stdout + clean.stderr


def test_a_moved_branch_refuses_the_lease_and_names_redesignate(
    aggregate: tuple[Fixture, LiveOriginGitHub]
) -> None:
    """The aggregate's branch moved underneath the designation.

    The leased push could only lose, so it is never attempted: the
    remote tip is read first and the refusal names ``aggregate-pr
    reconcile``. Zero journal writes, and the branch stays where whoever
    moved it left it.
    """

    fixture, github = aggregate
    # Someone moved the aggregate's branch: a real force-push of another
    # commit onto it. The GitHub double reads the same real ref, so the
    # designation's tracked head is now stale on both sides.
    _git(
        fixture.checkout,
        "push",
        "--force",
        "origin",
        f"{fixture.member_c}:refs/heads/{FOUNDER_BRANCH}",
    )
    assert fixture.origin_head(FOUNDER_BRANCH) == fixture.member_c
    before = snapshot(fixture)
    reads_before = len(github.get_calls)

    result = integrate(fixture, candidate=fixture.member_b, revision=1)
    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["error_type"] == "AggregateLeaseLost"
    assert "aggregate-pr redesignate" in payload["error"]
    assert fixture.member_c in payload["error"]

    assert snapshot(fixture) == before
    assert fixture.origin_head(FOUNDER_BRANCH) == fixture.member_c
    assert worktrees_of(fixture) == [str(fixture.checkout)]
    # The remote ref is read with git, before any pull-request read and
    # long before the push would have been attempted.
    assert github.get_calls[reads_before:] == []


def test_an_unfetchable_member_sha_refuses_with_zero_writes(
    aggregate: tuple[Fixture, LiveOriginGitHub]
) -> None:
    """The remote no longer carries the exact commit that was reviewed.

    A force-push over a reviewed candidate does this. The combined head
    would contain a commit no remote branch carries, so it is refused
    before anything is built or journalled.
    """

    fixture, _ = aggregate
    _git(
        fixture.checkout,
        "push",
        "--force",
        "origin",
        f"{fixture.member_c}:refs/heads/{MEMBER_B_BRANCH}",
    )
    before = snapshot(fixture)

    result = integrate(fixture, candidate=fixture.member_b, revision=1)
    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["error_type"] == "AggregateMemberUnfetchable"
    assert "is not reachable from origin/" in payload["error"]

    assert snapshot(fixture) == before
    assert fixture.origin_head(FOUNDER_BRANCH) == fixture.founder
    assert worktrees_of(fixture) == [str(fixture.checkout)]


def test_a_review_that_is_not_a_bound_member_refuses(
    aggregate: tuple[Fixture, LiveOriginGitHub]
) -> None:
    """The member proof is ``_bound_member_review``'s, not a second one.

    An approved review with no ``stack_state`` -- an ordinary or founding
    approval -- is never a member, and ``integrate`` refuses it with the
    coordinator's own words before any git work runs.
    """

    fixture, _ = aggregate
    seed_review(
        fixture,
        review_id="review:demo:member-c",
        issue_id="ENG-3",
        branch=MEMBER_C_BRANCH,
        reviewed_sha=fixture.member_c,
    )
    before = snapshot(fixture)

    result = integrate(fixture, candidate=fixture.member_c, revision=1)
    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["error_type"] == "StackMemberRejected"
    assert "was not admitted as a stack member" in payload["error"]
    assert snapshot(fixture) == before

    # The founding review is refused for the same one reason.
    founder = integrate(fixture, candidate=fixture.founder, revision=1)
    assert founder.exit_code == 1
    assert (
        "was not admitted as a stack member"
        in json.loads(founder.stdout)["error"]
    )


def test_a_stale_revision_refuses(
    aggregate: tuple[Fixture, LiveOriginGitHub]
) -> None:
    fixture, _ = aggregate
    before = snapshot(fixture)
    result = integrate(fixture, candidate=fixture.member_b, revision=7)
    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["error_type"] == "AggregatePrRevisionStale"
    assert "expected revision 7, current revision is 1" in payload["error"]
    assert snapshot(fixture) == before


def test_integrate_refuses_a_pull_request_that_is_not_the_designation(
    aggregate: tuple[Fixture, LiveOriginGitHub]
) -> None:
    """The founder shape is the only shape, and it is proven by number.

    A pull request that is not this project's aggregate designation -- a
    ci-repair custody pull request above all, which by construction can
    never share the aggregate's number -- is refused before the opening
    ``reconcile`` is handed that number at all.
    """

    fixture, _ = aggregate
    before = snapshot(fixture)
    result = invoke(
        fixture,
        "aggregate-pr",
        "integrate",
        "--project",
        "demo",
        "--pr",
        "99",
        "--candidate",
        fixture.member_b,
        "--expected-revision",
        "1",
        "--json",
    )
    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["error_type"] == "AggregatePrConflict"
    assert "does not match the designated aggregate PR #14" in payload["error"]
    assert snapshot(fixture) == before


def test_integrate_refuses_an_undesignated_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = build_fixture(tmp_path)
    import types

    github = LiveOriginGitHub(fixture)
    monkeypatch.setattr(
        cli,
        "_open_merge_flow",
        lambda settings, runtime: types.SimpleNamespace(
            reviews=types.SimpleNamespace(github_client=github)
        ),
    )
    result = integrate(fixture, candidate=fixture.member_b, revision=1)
    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["error_type"] == "AggregatePrNotDesignated"
    assert "aggregate-pr designate" in payload["error"]


# --- crash recovery ---------------------------------------------------------


def test_a_crash_between_push_and_stack_converges_on_the_next_integrate(
    aggregate: tuple[Fixture, LiveOriginGitHub],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The crash window the missing step always had, now self-healing.

    ``prepare`` journals the intent, the push lands, and the process dies
    before ``stack`` records it. Because ``integrate`` runs ``aggregate-pr
    reconcile`` FIRST, the very next ``integrate`` -- the identical
    command, with the revision the crashed call carried -- completes the
    interrupted publication and reports it as already stacked, with no
    second push and no second merge commit.
    """

    fixture, _ = aggregate

    from hermes_orchestrator.merge import AggregatePrCoordinator

    class Interrupted(RuntimeError):
        pass

    armed = {"value": True}
    real_stack = AggregatePrCoordinator.stack

    def maybe_die(self: Any, *args: Any, **kwargs: Any) -> Any:
        if armed["value"]:
            raise Interrupted("process died after the push")
        return real_stack(self, *args, **kwargs)

    monkeypatch.setattr(AggregatePrCoordinator, "stack", maybe_die)
    with pytest.raises(Interrupted):
        integrate(fixture, candidate=fixture.member_b, revision=1)

    # The durable evidence of the crash: the intent is pending, the
    # remote head moved, and no member row exists.
    revision, _, head, _, intent_state = aggregate_row(fixture)
    assert (revision, head, intent_state) == (1, fixture.founder, "pending")
    pushed = fixture.origin_head(FOUNDER_BRANCH)
    assert pushed != fixture.founder
    assert rows(fixture, "SELECT * FROM aggregate_stack_members") == []
    assert worktrees_of(fixture) == [str(fixture.checkout)]

    armed["value"] = False
    recovered = integrate(fixture, candidate=fixture.member_b, revision=1)
    assert recovered.exit_code == 0, recovered.stdout + recovered.stderr
    payload = json.loads(recovered.stdout)
    assert payload["action"] == "already_stacked"
    assert payload["reconcile_action"] == "intent_completed"
    assert payload["combined_head_sha"] == pushed
    assert payload["pushed"] is False

    # Converged onto the head that was already pushed: no second merge
    # commit, no second push, one member.
    assert fixture.origin_head(FOUNDER_BRANCH) == pushed
    assert aggregate_row(fixture) == (2, 1, pushed, "accepting", "none")
    assert rows(
        fixture,
        "SELECT candidate_sha, state FROM aggregate_stack_members",
    ) == [(fixture.member_b, "stacked")]
    assert rows(
        fixture,
        "SELECT stack_state FROM reviews WHERE review_id = "
        "'review:demo:member-b'",
    ) == [("stacked",)]


def test_a_crash_before_the_push_leaves_the_intent_and_reconcile_clears_it(
    aggregate: tuple[Fixture, LiveOriginGitHub],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The other half of the same window: prepared, never pushed.

    ``reconcile`` clears the intent (the remote is still the prior head)
    and the next ``integrate`` runs normally from the unchanged revision.
    """

    fixture, _ = aggregate
    from hermes_orchestrator.git import WorktreeGit

    class Interrupted(RuntimeError):
        pass

    armed = {"value": True}
    real_push = WorktreeGit.push_with_lease

    def maybe_die(self: Any, *args: Any, **kwargs: Any) -> Any:
        if armed["value"]:
            raise Interrupted("died before the push")
        return real_push(self, *args, **kwargs)

    monkeypatch.setattr(WorktreeGit, "push_with_lease", maybe_die)
    with pytest.raises(Interrupted):
        integrate(fixture, candidate=fixture.member_b, revision=1)
    assert aggregate_row(fixture)[4] == "pending"
    assert fixture.origin_head(FOUNDER_BRANCH) == fixture.founder
    assert worktrees_of(fixture) == [str(fixture.checkout)]

    armed["value"] = False
    recovered = integrate(fixture, candidate=fixture.member_b, revision=1)
    assert recovered.exit_code == 0, recovered.stdout + recovered.stderr
    payload = json.loads(recovered.stdout)
    assert payload["action"] == "integrated"
    assert payload["reconcile_action"] == "intent_cleared"
    assert fixture.origin_head(FOUNDER_BRANCH) == payload["combined_head_sha"]
    assert aggregate_row(fixture)[:2] == (2, 1)


# --- INFRA-445 Reviewer correction: the branch moves between prepare and push


def _corrected_founder(fixture: Fixture) -> str:
    """A real corrected founding commit on top of the founder, not pushed.

    It descends from the tracked head, so ``redesignate``'s cumulative
    proof holds -- exactly what a founding Builder's correction is.
    """

    _git(fixture.checkout, "checkout", "--detach", fixture.founder)
    corrected = _commit(fixture.checkout, "a2.py", "a2 = 1\n", "founder fix")
    _git(fixture.checkout, "checkout", "main")
    return corrected


def _move_branch_before_push(
    fixture: Fixture, monkeypatch: pytest.MonkeyPatch, target: str, *, die: bool
) -> Any:
    """Force-move the aggregate's branch after ``prepare``, right before
    the leased push -- the real race, with real git on both sides."""

    from hermes_orchestrator.git import WorktreeGit

    real_push = WorktreeGit.push_with_lease

    def moved_then_push(self: Any, *args: Any, **kwargs: Any) -> Any:
        _git(
            fixture.checkout,
            "push",
            "--force",
            "origin",
            f"{target}:refs/heads/{FOUNDER_BRANCH}",
        )
        if die:
            raise RuntimeError("died after the branch moved")
        return real_push(self, *args, **kwargs)

    monkeypatch.setattr(WorktreeGit, "push_with_lease", moved_then_push)
    return lambda: monkeypatch.setattr(WorktreeGit, "push_with_lease", real_push)


def test_a_branch_moved_before_the_push_supersedes_the_intent_and_lands(
    aggregate: tuple[Fixture, LiveOriginGitHub],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lease is lost AFTER ``prepare`` journalled the intent.

    ``integrate`` refuses lease-lost, but its own ``reconcile`` has
    already superseded the intent (the live head is neither the intended
    nor the prior head, so the leased push can never land), so nothing is
    left pending. The refusal names ``aggregate-pr redesignate``; running
    it for the live head and then ``integrate`` lands the combined head on
    the live head with the member binding intact.
    """

    fixture, _ = aggregate
    corrected = _corrected_founder(fixture)
    restore = _move_branch_before_push(fixture, monkeypatch, corrected, die=False)

    refused = integrate(fixture, candidate=fixture.member_b, revision=1)
    assert refused.exit_code == 1, refused.stdout + refused.stderr
    payload = json.loads(refused.stdout)
    assert payload["error_type"] == "AggregateLeaseLost"
    assert "intent_superseded" in payload["error"]
    assert "aggregate-pr redesignate" in payload["error"]
    assert fixture.origin_head(FOUNDER_BRANCH) == corrected
    # Settled, not stranded: no intent, tracked head and revision as they
    # were, no member recorded, the member's binding untouched.
    assert aggregate_row(fixture) == (1, 1, fixture.founder, "accepting", "none")
    assert rows(fixture, "SELECT * FROM aggregate_stack_members") == []
    assert rows(
        fixture,
        "SELECT stack_state, aggregate_pr_number, aggregate_revision FROM "
        "reviews WHERE review_id = 'review:demo:member-b'",
    ) == [("pending", PR_NUMBER, 1)]
    assert worktrees_of(fixture) == [str(fixture.checkout)]

    # The move was a founding correction; the founder review says so.
    database = Database.open(fixture.state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE reviews SET state = 'corrections_required' "
                "WHERE review_id = 'review:demo:founder'"
            )
    finally:
        database.close()
    redesignated = invoke(
        fixture,
        "aggregate-pr",
        "redesignate",
        "--project",
        "demo",
        "--pr",
        str(PR_NUMBER),
        "--candidate",
        corrected,
        "--expected-revision",
        "1",
        "--json",
    )
    assert redesignated.exit_code == 0, redesignated.stdout + redesignated.stderr
    assert aggregate_row(fixture) == (2, 1, corrected, "accepting", "none")

    restore()
    landed = integrate(fixture, candidate=fixture.member_b, revision=2)
    assert landed.exit_code == 0, landed.stdout + landed.stderr
    result = json.loads(landed.stdout)
    combined = result["combined_head_sha"]
    assert result["action"] == "integrated"
    assert result["reconcile_action"] == "no_intent"
    assert fixture.origin_head(FOUNDER_BRANCH) == combined
    parents = _git(fixture.checkout, "rev-list", "--parents", "-n", "1", combined)
    assert parents.split()[1:] == [corrected, fixture.member_b]
    assert aggregate_row(fixture) == (3, 1, combined, "accepting", "none")
    assert worktrees_of(fixture) == [str(fixture.checkout)]


def test_reconcile_supersedes_an_intent_left_pending_by_a_moved_branch(
    aggregate: tuple[Fixture, LiveOriginGitHub],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same race, but the process dies before its own ``reconcile``.

    The intent is left pending with the live head at a third commit --
    the state the Reviewer reproduced. ``aggregate-pr reconcile`` now
    clears it (exit 0, ``intent_superseded``), writing nothing but the
    intent columns, and names ``aggregate-pr redesignate``.
    """

    fixture, _ = aggregate
    corrected = _corrected_founder(fixture)
    restore = _move_branch_before_push(fixture, monkeypatch, corrected, die=True)
    with pytest.raises(RuntimeError):
        integrate(fixture, candidate=fixture.member_b, revision=1)
    assert aggregate_row(fixture)[4] == "pending"
    assert fixture.origin_head(FOUNDER_BRANCH) == corrected
    before = snapshot(fixture)

    reconciled = invoke(
        fixture, "aggregate-pr", "reconcile", "--project", "demo", "--json"
    )
    assert reconciled.exit_code == 0, reconciled.stdout + reconciled.stderr
    report = json.loads(reconciled.stdout)
    assert report["action"] == "intent_superseded"
    assert "aggregate-pr redesignate" in report["detail"]
    assert aggregate_row(fixture) == (1, 1, fixture.founder, "accepting", "none")
    after = snapshot(fixture)
    assert after["members"] == before["members"] == []
    assert after["reviews"] == before["reviews"]

    # Idempotent, and integrate is no longer held on the intent: it now
    # refuses only on the moved branch, naming redesignate.
    again = invoke(
        fixture, "aggregate-pr", "reconcile", "--project", "demo", "--json"
    )
    assert json.loads(again.stdout)["action"] == "no_intent"
    restore()
    held = integrate(fixture, candidate=fixture.member_b, revision=1)
    assert json.loads(held.stdout)["error_type"] == "AggregateLeaseLost"
    assert "aggregate-pr redesignate" in json.loads(held.stdout)["error"]


def _land_then_build_on_and_redesignate(
    fixture: Fixture, monkeypatch: pytest.MonkeyPatch
) -> str:
    """Push member-b, move the branch on top of the combined head, see
    ``integrate`` refuse lease-lost with the intent superseded, and
    redesignate the live head. Returns that head, which already contains
    member-b's reviewed commit.
    """

    from hermes_orchestrator.git import WorktreeGit

    real_push = WorktreeGit.push_with_lease
    built_on: dict[str, str] = {}

    def push_then_build_on(self: Any, *args: Any, **kwargs: Any) -> Any:
        real_push(self, *args, **kwargs)
        combined = fixture.origin_head(FOUNDER_BRANCH)
        _git(fixture.checkout, "fetch", "origin", FOUNDER_BRANCH)
        _git(fixture.checkout, "checkout", "--detach", combined)
        built_on["sha"] = _commit(
            fixture.checkout, "a3.py", "a3 = 1\n", "founder fix on top"
        )
        _git(fixture.checkout, "checkout", "main")
        _git(
            fixture.checkout,
            "push",
            "origin",
            f"{built_on['sha']}:refs/heads/{FOUNDER_BRANCH}",
        )
        built_on["combined"] = combined

    monkeypatch.setattr(WorktreeGit, "push_with_lease", push_then_build_on)
    refused = integrate(fixture, candidate=fixture.member_b, revision=1)
    assert refused.exit_code == 1, refused.stdout + refused.stderr
    payload = json.loads(refused.stdout)
    assert payload["error_type"] == "AggregateLeaseLost"
    assert "intent_superseded" in payload["error"]
    assert "aggregate-pr redesignate" in payload["error"]
    # INFRA-480: the push-path refusal names the branch-restore remedy too,
    # the same text as the ls-remote refusal (``moved_branch_next_step``).
    assert "otherwise restore the branch to the tracked head" in payload["error"]
    on_top = built_on["sha"]
    assert fixture.origin_head(FOUNDER_BRANCH) == on_top
    assert aggregate_row(fixture) == (1, 1, fixture.founder, "accepting", "none")
    assert rows(fixture, "SELECT * FROM aggregate_stack_members") == []
    monkeypatch.setattr(WorktreeGit, "push_with_lease", real_push)

    database = Database.open(fixture.state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE reviews SET state = 'corrections_required' "
                "WHERE review_id = 'review:demo:founder'"
            )
    finally:
        database.close()
    redesignated = invoke(
        fixture,
        "aggregate-pr",
        "redesignate",
        "--project",
        "demo",
        "--pr",
        str(PR_NUMBER),
        "--candidate",
        on_top,
        "--expected-revision",
        "1",
        "--json",
    )
    assert redesignated.exit_code == 0, redesignated.stdout + redesignated.stderr
    assert aggregate_row(fixture) == (2, 1, on_top, "accepting", "none")

    return on_top


def test_a_push_that_landed_then_was_built_on_records_the_contained_member(
    aggregate: tuple[Fixture, LiveOriginGitHub],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The push lands, then the branch moves ON TOP of the combined head.

    ``stack`` sees a live head that is neither the intended nor the prior
    head; ``integrate`` supersedes the intent through ``reconcile`` and
    refuses naming ``aggregate-pr redesignate``. After it, the member's
    reviewed commit is already in the tracked head, so ``integrate``
    records the membership at that head (``already_contained``) with
    nothing pushed -- instead of refusing with no clearing command.
    """

    fixture, _ = aggregate
    on_top = _land_then_build_on_and_redesignate(fixture, monkeypatch)

    recorded = integrate(fixture, candidate=fixture.member_b, revision=2)
    assert recorded.exit_code == 0, recorded.stdout + recorded.stderr
    result = json.loads(recorded.stdout)
    assert result["action"] == "already_contained"
    assert result["pushed"] is False
    assert result["combined_head_sha"] == on_top
    assert fixture.origin_head(FOUNDER_BRANCH) == on_top
    assert aggregate_row(fixture) == (3, 1, on_top, "accepting", "none")
    assert rows(
        fixture,
        "SELECT candidate_sha, stacked_head_sha, incorporation_kind, state "
        "FROM aggregate_stack_members",
    ) == [(fixture.member_b, on_top, "ancestor", "stacked")]
    assert rows(
        fixture,
        "SELECT stack_state FROM reviews "
        "WHERE review_id = 'review:demo:member-b'",
    ) == [("stacked",)]
    assert worktrees_of(fixture) == [str(fixture.checkout)]

    # An identical replay is the ordinary no-op.
    replay = integrate(fixture, candidate=fixture.member_b, revision=3)
    assert json.loads(replay.stdout)["action"] == "already_stacked"


def test_already_contained_human_output_says_membership_was_recorded(
    aggregate: tuple[Fixture, LiveOriginGitHub],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INFRA-480: the non-``--json`` rendering of ``already_contained``.

    This call DID record the membership (at the tracked head, with
    nothing pushed); the text used to say "already stacked ... nothing
    was pushed", as if the call had been a no-op replay.
    """

    fixture, _ = aggregate
    on_top = _land_then_build_on_and_redesignate(fixture, monkeypatch)

    recorded = invoke(
        fixture,
        "aggregate-pr",
        "integrate",
        "--project",
        "demo",
        "--pr",
        str(PR_NUMBER),
        "--candidate",
        fixture.member_b,
        "--expected-revision",
        "2",
    )
    assert recorded.exit_code == 0, recorded.stdout + recorded.stderr
    assert "already stacked" not in recorded.stdout
    assert (
        f"candidate {fixture.member_b} was already contained in the tracked "
        f"head of demo#{PR_NUMBER}; its membership was recorded at combined "
        f"head {on_top} (position 1, revision 3); nothing needed pushing"
    ) in recorded.stdout
    assert rows(
        fixture,
        "SELECT candidate_sha, stacked_head_sha, state "
        "FROM aggregate_stack_members",
    ) == [(fixture.member_b, on_top, "stacked")]


# --- INFRA-490: where the combined-head checkout lives ----------------------


def test_integrate_builds_its_combined_head_under_the_state_dir_root(
    aggregate: tuple[Fixture, LiveOriginGitHub], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Operator decision on INFRA-490 (critique D-2/C-8): ``integrate``
    uses the SAME ``state_dir/integration-worktrees`` root as its two
    siblings (the branch opener and the excluder) -- protected by the
    state_dir rule and invisible to the untracked sweep -- never the
    system temp dir and never the project scratch root."""

    import tempfile

    from hermes_orchestrator import aggregate_integration

    fixture, _ = aggregate
    seen: list[str | None] = []
    real = tempfile.mkdtemp

    def recording(*args: Any, **kwargs: Any) -> str:
        seen.append(kwargs.get("dir"))
        return real(*args, **kwargs)

    monkeypatch.setattr(aggregate_integration.tempfile, "mkdtemp", recording)

    result = integrate(fixture, candidate=fixture.member_b, revision=1)

    assert result.exit_code == 0, result.stdout + result.stderr
    assert seen == [str(fixture.state_dir / "integration-worktrees")]


def test_integrate_refuses_when_its_scratch_root_cannot_be_created(
    aggregate: tuple[Fixture, LiveOriginGitHub]
) -> None:
    """INFRA-490 C-5: a scratch root that cannot be made is the ordinary
    typed refusal (non-zero exit, a clearing step), not a traceback, and
    nothing about the aggregate moves."""

    fixture, _ = aggregate
    (fixture.state_dir / "integration-worktrees").write_text("not a folder\n")
    before = snapshot(fixture)

    result = integrate(fixture, candidate=fixture.member_b, revision=1)

    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["error_type"] == "AggregatePrConflict"
    assert "cannot be created" in payload["error"]
    assert snapshot(fixture) == before
    assert fixture.origin_head(FOUNDER_BRANCH) == fixture.founder
    assert worktrees_of(fixture) == [str(fixture.checkout)]
