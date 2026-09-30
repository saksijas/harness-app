"""INFRA-445 slice D: ``aggregate-pr exclude`` through the real CLI.

Every test drives ``cli.main([... "aggregate-pr", ...])`` -- ``open``,
``integrate``, ``exclude`` and ``reconcile`` are all the production
entry points, parsing and refusal handler -- against production-shaped
state:

- a REAL migrated ``Database`` opened by the CLI from ``--state-dir``;
- a REAL bare ``origin`` and a REAL checkout configured as the project's
  ``repo_path``. The integration branch is created by ``aggregate-pr
  open`` (one empty seed commit) and every combined head is built by
  ``aggregate-pr integrate``; every ancestry assertion is answered by
  real git against the bare origin;
- the REAL ``ReviewService`` over the CLI's own database (queue, outbox,
  settlements, events), so the rework is the production INFRA-249
  transition and the Builder's correction is a real ``lead_corrections``
  row; the REAL ``PullRequestPublisher`` over the real journal;
- members recorded the way production records an approved stack member:
  an ``approved`` review with the AGGREGATE's ``pr_number`` and the
  member's OWN branch, ``stack_state='pending'`` at the designation
  revision it was admitted under, and the ``recorded`` settlement the
  same approval writes;
- a GitHub double whose pull-request head is the bare origin's real ref,
  so "what GitHub reports" and "what was pushed" cannot disagree.

Nothing here touches the live database, live worktrees or GitHub.
"""

from __future__ import annotations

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
from hermes_orchestrator.ci_window import CiWindow
from hermes_orchestrator.cli import main
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.git import GitMergeConflict, GitVerifier, WorktreeGit
from hermes_orchestrator.github import (
    DiscoveredPull,
    GitHubError,
    PullPublicationJournal,
    PullRequest,
    PullRequestSummary,
)
from hermes_orchestrator.lead_outbox import LeadCorrectionOutbox
from hermes_orchestrator.merge import (
    AggregatePrCoordinator,
    IntegrationMerge,
    custody_target_for_pull,
)
from hermes_orchestrator.pull_request_publication import (
    PullRequestPublisher,
    observe_custody_target,
)
from hermes_orchestrator.qa import QaRouter
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.reviews import ReviewService
from hermes_orchestrator.settlement import MergeSettlements, SettlementBinding
from tests.pull_request_ownership_fixtures import every_pull_request_harness_opened

REPOSITORY = "owner/demo"
PR = 101
INTEGRATION = "integration/demo-1"
FOUNDER_PR = 7
FOUNDER_BRANCH = "feature/eng-1"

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
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        env=_GIT_ENV,
        check=True,
    ).stdout.strip()


def _is_ancestor(repo: Path, commit: str, ref: str) -> bool:
    return (
        subprocess.run(
            ["git", "merge-base", "--is-ancestor", commit, ref],
            cwd=repo,
            env=_GIT_ENV,
            capture_output=True,
        ).returncode
        == 0
    )


def _commit(repo: Path, path: str, content: str, message: str) -> str:
    (repo / path).write_text(content, encoding="utf-8")
    _git(repo, "add", path)
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


@dataclass(frozen=True, slots=True)
class Fixture:
    origin: Path
    checkout: Path
    repo_root: Path
    state_dir: Path
    main_head: str
    founder: str
    #: issue id -> (branch, sha). ENG-5 is built ON TOP of ENG-3, so it
    #: carries ENG-3's commit in its own history.
    members: dict[str, tuple[str, str]]

    def origin_head(self, branch: str) -> str:
        return _git(self.origin, "rev-parse", f"refs/heads/{branch}")

    def sha(self, issue: str) -> str:
        return self.members[issue][1]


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

    members: dict[str, tuple[str, str]] = {}
    for issue, name in (("ENG-2", "b"), ("ENG-3", "c"), ("ENG-4", "d"), ("ENG-6", "f")):
        branch = f"feature/{issue.lower()}"
        _git(checkout, "checkout", "-b", branch, "main")
        members[issue] = (
            branch,
            _commit(checkout, f"{name}.py", f"{name} = 1\n", f"member {issue}"),
        )
        _git(checkout, "push", "origin", branch)
    # ENG-5: a member whose own branch was built on ENG-3's candidate.
    _git(checkout, "checkout", "-b", "feature/eng-5", members["ENG-3"][1])
    members["ENG-5"] = (
        "feature/eng-5",
        _commit(checkout, "e.py", "e = 1\n", "member ENG-5 on ENG-3"),
    )
    _git(checkout, "push", "origin", "feature/eng-5")
    # A founder-shape candidate branch, for the founder refusal.
    _git(checkout, "checkout", "-b", FOUNDER_BRANCH, "main")
    founder = _commit(checkout, "a.py", "a = 1\n", "founding candidate")
    _git(checkout, "push", "origin", FOUNDER_BRANCH)
    _git(checkout, "checkout", "main")

    repo_root = tmp_path / "workspace"
    (repo_root / "config").mkdir(parents=True)
    (repo_root / "config" / "projects.yaml").write_text(
        "projects:\n  demo:\n    linear_team: ENG\n"
        f"    repo_path: {checkout}\n    integration_branch: main\n"
        f"    github_repo: {REPOSITORY}\n",
        encoding="utf-8",
    )
    (repo_root / "config" / "policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n", encoding="utf-8"
    )
    (repo_root / "prompts").mkdir()
    for name in (
        "claude-lead.md",
        "claude-harness.md",
        "codex-merger.md",
        "claude-merger.md",
    ):
        (repo_root / "prompts" / name).write_text(f"# {name}\n", encoding="utf-8")
    return Fixture(
        origin=origin,
        checkout=checkout,
        repo_root=repo_root,
        state_dir=repo_root / "state",
        main_head=main_head,
        founder=founder,
        members=members,
    )


@dataclass
class LiveGitHub:
    """Pull requests whose head is always the bare origin's real ref."""

    fixture: Fixture
    pulls: dict[int, dict[str, Any]] = field(default_factory=dict)
    next_number: int = PR
    closed: list[int] = field(default_factory=list)

    def _pull(self, number: int) -> PullRequest:
        meta = self.pulls.get(number)
        if meta is None:
            raise GitHubError("GitHub pull-request read returned status 404")
        return PullRequest(
            repository=REPOSITORY,
            number=number,
            state=meta["state"],
            draft=False,
            merged=False,
            mergeable=True,
            merge_commit_sha=None,
            head_sha=self.fixture.origin_head(meta["head_ref"]),
            head_ref=meta["head_ref"],
            head_repository=REPOSITORY,
            base_ref="main",
            base_repository=REPOSITORY,
        )

    def get_pull_request(self, repository: str, number: int) -> PullRequest:
        return self._pull(number)

    def list_open_pulls(
        self, repository: str, *, base: str
    ) -> tuple[PullRequestSummary, ...]:
        summaries = []
        for number in sorted(self.pulls):
            pull = self._pull(number)
            if pull.state == "open" and pull.base_ref == base:
                summaries.append(
                    PullRequestSummary(
                        repository=REPOSITORY,
                        number=number,
                        state="open",
                        draft=False,
                        head_sha=pull.head_sha,
                        head_ref=pull.head_ref,
                        head_repository=REPOSITORY,
                        base_ref="main",
                        base_repository=REPOSITORY,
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
        for number in self.pulls:
            pull = self._pull(number)
            if pull.head_ref == branch and pull.head_sha == head_sha:
                return DiscoveredPull(
                    number=number,
                    state=pull.state,
                    merged=False,
                    head_sha=head_sha,
                    merge_sha=None,
                    repository=REPOSITORY,
                    head_repository=REPOSITORY,
                    base_ref="main",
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
        self.closed.append(number)
        meta = self.pulls[number]
        if meta["state"] != "open":
            return "already_closed"
        meta["state"] = "closed"
        return "closed"


@dataclass
class RecordingLinear:
    effect_ids: list[str] = field(default_factory=list)

    async def project(self, issue_id: str, target: Any, effect_id: str) -> object:
        self.effect_ids.append(effect_id)
        return object()


class NoCi:
    def check(self, project_slug: str, branch: str, merge_sha: str) -> Any:
        raise AssertionError("CI is never read by aggregate-pr exclude")


def _flow(github: LiveGitHub, settings: Any, runtime: Any) -> Any:
    """The production MergeFlow members ``aggregate-pr`` reads, real."""

    database = runtime.database
    events = EventStore(database)
    outbox = LeadCorrectionOutbox(
        database=database, events=events, project_for_issue=lambda issue: "demo"
    )
    settlements = MergeSettlements(database, events)
    queue = QueueService(database, events, {"demo"})
    reviews = ReviewService(
        database=database,
        events=events,
        projects=settings.projects,
        queue=queue,
        github=github,
        merge=IntegrationMerge(
            projects=settings.projects, github=github, git=GitVerifier()
        ),
        window=CiWindow(database=database, status=NoCi(), max_unresolved=2),
        linear=RecordingLinear(),
        qa=QaRouter(database=database, events=events),
        lead=outbox,
        settlements=settlements,
    )
    publisher = PullRequestPublisher(
        github=github,
        journal=PullPublicationJournal(database),
        custody_resolver=(
            lambda project_key, *, repository, pr_number: observe_custody_target(
                custody_target_for_pull(
                    database,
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
    return types.SimpleNamespace(reviews=reviews, publisher=publisher, outbox=outbox)


@dataclass(frozen=True)
class CliResult:
    exit_code: int
    stdout: str
    stderr: str

    @property
    def json(self) -> dict[str, Any]:
        return json.loads(self.stdout)


def invoke(fixture: Fixture, *arguments: str) -> CliResult:
    stdout, stderr = StringIO(), StringIO()
    try:
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(
                [
                    "--repo-root",
                    str(fixture.repo_root),
                    "--state-dir",
                    str(fixture.state_dir),
                    *arguments,
                ]
            )
    except SystemExit as error:
        code = int(error.code)
    return CliResult(code, stdout.getvalue(), stderr.getvalue())


def db(fixture: Fixture) -> Database:
    return Database.open(fixture.state_dir / "state.db")


def rows(fixture: Fixture, sql: str, parameters: tuple[Any, ...] = ()) -> list[Any]:
    database = db(fixture)
    try:
        return [tuple(r) for r in database.execute(sql, parameters).fetchall()]
    finally:
        database.close()


def one(fixture: Fixture, sql: str, parameters: tuple[Any, ...] = ()) -> Any:
    found = rows(fixture, sql, parameters)
    assert len(found) == 1, found
    return found[0]


def snapshot(fixture: Fixture) -> dict[str, list[Any]]:
    """Every table ``exclude`` could write, whole-row."""

    return {
        table: rows(fixture, f"SELECT * FROM {table} ORDER BY rowid")
        for table in (
            "aggregate_pull_requests",
            "aggregate_stack_members",
            "reviews",
            "merge_settlements",
            "lead_corrections",
            "admitted_issues",
            "events",
            "github_merge_effects",
            "aggregate_merge_intents",
        )
    }


def admit_member(
    fixture: Fixture,
    issue: str,
    *,
    state: str = "approved",
    stack_state: str | None = "pending",
    pr_number: int = PR,
    created_at: str = "2026-09-22T00:00:00+00:00",
) -> str:
    """One approved stack member exactly as production records it."""

    branch, sha = fixture.members[issue]
    review_id = f"review:demo:evt-{issue}"
    database = db(fixture)
    try:
        events = EventStore(database)
        queue = QueueService(database, events, {"demo"})
        queue.admit(AdmissionRequest(issue, "demo", 2, "operator", f"i-{issue}"))
        with database.transaction() as connection:
            connection.execute(
                "UPDATE admitted_issues SET state = 'review' WHERE issue_id = ?",
                (issue,),
            )
            # INFRA-293: every candidate that reaches review carries its
            # write-once implementer provenance; settlement refuses one
            # that does not.
            connection.execute(
                "INSERT OR IGNORE INTO role_package_snapshots(content_hash, "
                "package_id, role, canonical_json, created_at) VALUES "
                "('sha256:pkg', 'builder', 'implementer', '{}', ?)",
                (created_at,),
            )
            connection.execute(
                "INSERT INTO candidate_provenance(project_key, issue_id, "
                "candidate_sha, event_id, implementer_seat_id, "
                "implementer_generation, implementer_package_hash, "
                "capture_state, captured_at) VALUES ('demo', ?, ?, ?, "
                "'seat-builder', 1, 'sha256:pkg', 'partial', ?)",
                (issue, sha, f"evt-{issue}", created_at),
            )
            connection.execute(
                "INSERT INTO reviews(review_id, project_key, issue_id, event_id, "
                "repository, branch, pr_number, reviewed_sha, state, merge_sha, "
                "reason, projection_json, created_at, updated_at, stack_state, "
                "aggregate_pr_number, aggregate_revision) VALUES (?, 'demo', ?, "
                "?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?, ?, ?, 1)",
                (
                    review_id,
                    issue,
                    f"evt-{issue}",
                    REPOSITORY,
                    branch,
                    pr_number,
                    sha,
                    state,
                    created_at,
                    created_at,
                    stack_state,
                    pr_number,
                ),
            )
            MergeSettlements(database, events).record_in(
                connection,
                SettlementBinding(
                    settlement_id=review_id,
                    project_key="demo",
                    issue_id=issue,
                    event_id=f"evt-{issue}",
                    repository=REPOSITORY,
                    branch=branch,
                    pr_number=pr_number,
                    base_sha=fixture.main_head,
                    candidate_sha=sha,
                    thread_id="thr-merger",
                    thread_generation=1,
                    manifest_version=1,
                ),
            )
    finally:
        database.close()
    return review_id


def revision(fixture: Fixture) -> int:
    return int(one(fixture, "SELECT revision FROM aggregate_pull_requests")[0])


def integrate(fixture: Fixture, issue: str) -> CliResult:
    result = invoke(
        fixture,
        "aggregate-pr",
        "integrate",
        "--project",
        "demo",
        "--pr",
        str(PR),
        "--candidate",
        fixture.sha(issue),
        "--expected-revision",
        str(revision(fixture)),
        "--json",
    )
    assert result.exit_code == 0, result.stdout + result.stderr
    return result


def exclude(
    fixture: Fixture, issue: str, *, rev: int | None = None, **extra: str
) -> CliResult:
    arguments = [
        "aggregate-pr",
        "exclude",
        "--project",
        "demo",
        "--pr",
        str(PR),
        "--candidate",
        fixture.sha(issue),
        "--expected-revision",
        str(revision(fixture) if rev is None else rev),
        "--json",
    ]
    for key, value in extra.items():
        arguments += [f"--{key}", value]
    return invoke(fixture, *arguments)


def worktrees_of(fixture: Fixture) -> list[str]:
    listing = _git(fixture.checkout, "worktree", "list", "--porcelain")
    return [
        line.split(" ", 1)[1]
        for line in listing.splitlines()
        if line.startswith("worktree ")
    ]


@pytest.fixture
def project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Fixture, LiveGitHub]:
    fixture = build_fixture(tmp_path)
    github = LiveGitHub(fixture)
    monkeypatch.setattr(
        cli,
        "_open_merge_flow",
        lambda settings, runtime: _flow(github, settings, runtime),
    )
    return fixture, github


@pytest.fixture
def opened(project: tuple[Fixture, LiveGitHub]) -> tuple[Fixture, LiveGitHub, str]:
    """``aggregate-pr open``: the Reviewer-owned branch, its seed, its PR."""

    fixture, github = project
    result = invoke(fixture, "aggregate-pr", "open", "--project", "demo", "--json")
    assert result.exit_code == 0, result.stdout + result.stderr
    assert result.json["pr_number"] == PR and result.json["branch"] == INTEGRATION
    return fixture, github, result.json["seed_sha"]


@pytest.fixture
def three(opened: tuple[Fixture, LiveGitHub, str]) -> tuple[Fixture, LiveGitHub, str]:
    """ENG-2, ENG-3, ENG-4 integrated, in that order, through the CLI."""

    fixture, github, seed = opened
    for issue in ("ENG-2", "ENG-3", "ENG-4"):
        admit_member(fixture, issue)
        integrate(fixture, issue)
    assert revision(fixture) == 4
    return fixture, github, seed


# --- normal success -----------------------------------------------------------


def test_excluding_the_middle_member_rebuilds_the_head_and_returns_a_correction(
    three: tuple[Fixture, LiveGitHub, str],
) -> None:
    fixture, _github, seed = three
    b, c, d = fixture.sha("ENG-2"), fixture.sha("ENG-3"), fixture.sha("ENG-4")
    prior_head = fixture.origin_head(INTEGRATION)
    assert all(_is_ancestor(fixture.origin, sha, prior_head) for sha in (b, c, d))
    before_worktrees = worktrees_of(fixture)

    result = exclude(fixture, "ENG-3", reason="combined CI run 88 red in c.py")

    assert result.exit_code == 0, result.stdout + result.stderr
    payload = result.json
    assert payload["action"] == "excluded"
    assert payload["reworked"] is True and payload["pushed"] is True
    assert payload["reconcile_action"] == "exclusion_completed"
    assert payload["remaining_member_shas"] == [b, d]
    assert payload["returned_to_lead"] is True, payload["return_detail"]

    # The Reviewer-owned branch was rewritten: seed + the other two, and the
    # excluded candidate is no longer in the history at all.
    head = fixture.origin_head(INTEGRATION)
    assert head == payload["rebuilt_head_sha"] == payload["head_sha"]
    for sha in (seed, b, d):
        assert _is_ancestor(fixture.origin, sha, head)
    assert not _is_ancestor(fixture.origin, c, head)
    assert not _is_ancestor(fixture.origin, prior_head, head)

    # The designation: the new tracked head, revision advanced exactly once,
    # designation_revision unchanged, no intent left behind.
    assert one(
        fixture,
        "SELECT head_sha, revision, designation_revision, state, intent_state, "
        "authority_kind FROM aggregate_pull_requests",
    ) == (head, 5, 1, "accepting", "none", "integration")
    # The ledger: the excluded member row moved, the other two untouched.
    assert rows(
        fixture,
        "SELECT candidate_sha, state, position FROM aggregate_stack_members "
        "ORDER BY position",
    ) == [(b, "stacked", 1), (c, "excluded", 2), (d, "stacked", 3)]
    # Its review: an ordinary correction, the mirror cleared.
    assert one(
        fixture,
        "SELECT state, stack_state, aggregate_pr_number, merge_sha FROM reviews "
        "WHERE reviewed_sha = ?",
        (c,),
    ) == ("corrections_required", None, PR, None)
    assert rows(
        fixture,
        "SELECT state, stack_state FROM reviews WHERE reviewed_sha IN (?, ?) "
        "ORDER BY issue_id",
        (b, d),
    ) == [("approved", "stacked"), ("approved", "stacked")]
    correction = one(
        fixture,
        "SELECT correction_id, issue_id, reviewed_sha, branch, pr_number, state, "
        "packets_json FROM lead_corrections",
    )
    assert correction[0] == payload["correction_id"]
    assert correction[1:6] == ("ENG-3", c, "feature/eng-3", PR, "pending")
    assert "combined CI run 88 red in c.py" in correction[6]
    settlement = one(
        fixture,
        "SELECT state, reason FROM merge_settlements WHERE candidate_sha = ?",
        (c,),
    )
    assert settlement[0] == "failed"
    assert settlement[1] == f"revoked_for_rework:{payload['correction_id']}"
    assert one(
        fixture, "SELECT state FROM admitted_issues WHERE issue_id = 'ENG-3'"
    ) == ("in_development",)
    reopened = json.loads(
        one(
            fixture,
            "SELECT payload_json FROM events WHERE "
            "event_type = 'review.rework_reopened'",
        )[0]
    )
    assert reopened["failed_check"] == f"aggregate-pr exclude #{PR}"
    receipt = json.loads(
        one(
            fixture,
            "SELECT payload_json FROM events WHERE event_type = "
            "'aggregate_pr.member_excluded'",
        )[0]
    )
    assert receipt["candidate_sha"] == c and receipt["rebuilt_head_sha"] == head
    assert receipt["remaining_member_shas"] == [b, d]
    assert worktrees_of(fixture) == before_worktrees

    # Follow-on: the rest still land on the rebuilt head -- the next member
    # integrates against it with the ordinary cumulative rule.
    admit_member(fixture, "ENG-6")
    integrate(fixture, "ENG-6")
    final = fixture.origin_head(INTEGRATION)
    assert _is_ancestor(fixture.origin, head, final)
    assert not _is_ancestor(fixture.origin, c, final)
    assert revision(fixture) == 6


def test_replaying_the_identical_exclude_is_a_no_op(
    three: tuple[Fixture, LiveGitHub, str],
) -> None:
    fixture, _github, _seed = three
    assert exclude(fixture, "ENG-3", rev=4).exit_code == 0
    before, head = snapshot(fixture), fixture.origin_head(INTEGRATION)

    replay = exclude(fixture, "ENG-3", rev=4)

    assert replay.exit_code == 0, replay.stdout + replay.stderr
    assert replay.json["action"] == "already_excluded"
    assert replay.json["pushed"] is False and replay.json["reworked"] is False
    assert snapshot(fixture) == before
    assert fixture.origin_head(INTEGRATION) == head


def test_excluding_a_pending_member_rebuilds_nothing(
    opened: tuple[Fixture, LiveGitHub, str],
) -> None:
    fixture, _github, _seed = opened
    for issue in ("ENG-2", "ENG-3"):
        admit_member(fixture, issue)
        integrate(fixture, issue)
    admit_member(fixture, "ENG-4")  # approved, never integrated
    head, rev = fixture.origin_head(INTEGRATION), revision(fixture)
    aggregate_before = rows(fixture, "SELECT * FROM aggregate_pull_requests")
    ledger_before = rows(
        fixture, "SELECT * FROM aggregate_stack_members ORDER BY position"
    )

    result = exclude(fixture, "ENG-4")

    assert result.exit_code == 0, result.stdout + result.stderr
    assert result.json["action"] == "excluded" and result.json["reworked"] is True
    assert result.json["pushed"] is False and result.json["rebuilt_head_sha"] is None
    assert fixture.origin_head(INTEGRATION) == head
    assert revision(fixture) == rev
    assert rows(fixture, "SELECT * FROM aggregate_pull_requests") == aggregate_before
    assert (
        rows(fixture, "SELECT * FROM aggregate_stack_members ORDER BY position")
        == ledger_before
    )
    assert one(
        fixture, "SELECT state, stack_state FROM reviews WHERE issue_id = 'ENG-4'"
    ) == ("corrections_required", None)
    assert one(fixture, "SELECT issue_id, reviewed_sha FROM lead_corrections") == (
        "ENG-4",
        fixture.sha("ENG-4"),
    )


def test_a_superseded_review_with_a_leftover_pending_mirror_is_excludable(
    opened: tuple[Fixture, LiveGitHub, str],
) -> None:
    """§3.1(b): the Builder resubmitted, the approval was superseded, its
    ``stack_state='pending'`` mirror stayed. Excluding it clears the mirror
    and sends NO second correction -- the Builder already moved on."""

    fixture, _github, _seed = opened
    admit_member(fixture, "ENG-2", state="superseded")
    head = fixture.origin_head(INTEGRATION)

    result = exclude(fixture, "ENG-2")

    assert result.exit_code == 0, result.stdout + result.stderr
    assert result.json["action"] == "excluded"
    assert result.json["reworked"] is False and result.json["correction_id"] is None
    assert one(
        fixture, "SELECT state, stack_state FROM reviews WHERE issue_id = 'ENG-2'"
    ) == ("superseded", None)
    assert rows(fixture, "SELECT * FROM lead_corrections") == []
    assert one(
        fixture, "SELECT state FROM merge_settlements WHERE issue_id = 'ENG-2'"
    ) == ("recorded",)
    assert fixture.origin_head(INTEGRATION) == head
    assert one(
        fixture,
        "SELECT count(*) FROM events WHERE event_type = 'aggregate_pr.member_excluded'",
    ) == (1,)


# --- refusals, zero writes ------------------------------------------------------


def test_exclude_refuses_a_founder_designation_with_zero_writes(
    project: tuple[Fixture, LiveGitHub],
) -> None:
    fixture, github = project
    github.pulls[FOUNDER_PR] = {"head_ref": FOUNDER_BRANCH, "state": "open"}
    designated = invoke(
        fixture,
        "aggregate-pr",
        "designate",
        "--project",
        "demo",
        "--pr",
        str(FOUNDER_PR),
        "--json",
    )
    assert designated.exit_code == 0, designated.stdout + designated.stderr
    admit_member(fixture, "ENG-2", pr_number=FOUNDER_PR)
    before = snapshot(fixture)

    result = invoke(
        fixture,
        "aggregate-pr",
        "exclude",
        "--project",
        "demo",
        "--pr",
        str(FOUNDER_PR),
        "--candidate",
        fixture.sha("ENG-2"),
        "--expected-revision",
        "1",
        "--json",
    )

    assert result.exit_code == 1
    assert result.json["error_type"] == "AggregateExclusionRefused"
    assert "founder authority" in result.json["error"]
    assert "aggregate-pr release" in result.json["error"]
    assert snapshot(fixture) == before
    assert fixture.origin_head(FOUNDER_BRANCH) == fixture.founder


def test_a_remaining_member_carrying_the_excluded_one_refuses_with_zero_writes(
    opened: tuple[Fixture, LiveGitHub, str],
) -> None:
    fixture, _github, _seed = opened
    for issue in ("ENG-2", "ENG-3", "ENG-5"):
        admit_member(fixture, issue)
        integrate(fixture, issue)
    before, head = snapshot(fixture), fixture.origin_head(INTEGRATION)
    before_worktrees = worktrees_of(fixture)

    result = exclude(fixture, "ENG-3")

    assert result.exit_code == 1
    assert result.json["error_type"] == "AggregateExclusionRefused"
    assert fixture.sha("ENG-5") in result.json["error"]
    assert "exclude that member" in result.json["error"]
    assert snapshot(fixture) == before
    assert fixture.origin_head(INTEGRATION) == head
    assert worktrees_of(fixture) == before_worktrees


def test_a_remaining_member_that_no_longer_merges_refuses_naming_it(
    three: tuple[Fixture, LiveGitHub, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fault injected at the git boundary: members branched from the base
    cannot start conflicting when one is REMOVED (three-way merges only
    lose hunks), so a real conflict here needs a member history this
    fixture cannot produce honestly. The refusal path is still the
    production one, end to end."""

    fixture, _github, _seed = three
    d = fixture.sha("ENG-4")
    real_merge = WorktreeGit.merge_no_ff

    def merge(self: WorktreeGit, path: Path, sha: str, message: str) -> str:
        if sha == d:
            raise GitMergeConflict("CONFLICT (content): Merge conflict in d.py")
        return real_merge(self, path, sha, message)

    monkeypatch.setattr(WorktreeGit, "merge_no_ff", merge)
    before, head = snapshot(fixture), fixture.origin_head(INTEGRATION)

    result = exclude(fixture, "ENG-3")

    assert result.exit_code == 1
    assert result.json["error_type"] == "AggregateExclusionRefused"
    assert d in result.json["error"] and "ENG-4" in result.json["error"]
    assert snapshot(fixture) == before
    assert fixture.origin_head(INTEGRATION) == head


def test_a_stale_revision_and_a_non_member_refuse_with_zero_writes(
    three: tuple[Fixture, LiveGitHub, str],
) -> None:
    fixture, _github, _seed = three
    admit_member(fixture, "ENG-6", stack_state=None)  # an ordinary review
    before = snapshot(fixture)

    stale = exclude(fixture, "ENG-3", rev=3)
    stranger = exclude(fixture, "ENG-6")

    assert (stale.exit_code, stale.json["error_type"]) == (
        1,
        "AggregatePrRevisionStale",
    )
    assert (stranger.exit_code, stranger.json["error_type"]) == (
        1,
        "AggregateExclusionRefused",
    )
    assert "not a member" in stranger.json["error"]
    assert snapshot(fixture) == before


# --- interrupted external action ------------------------------------------------


class Crash(Exception):
    """The process dying at an exact point, for a crash-window test."""


def test_a_crash_between_the_transaction_and_the_push_converges_on_rerun(
    three: tuple[Fixture, LiveGitHub, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture, _github, seed = three
    b, c, d = fixture.sha("ENG-2"), fixture.sha("ENG-3"), fixture.sha("ENG-4")
    prior_head = fixture.origin_head(INTEGRATION)
    real_push = WorktreeGit.push_with_lease

    def crashing_push(self: WorktreeGit, *args: Any, **kwargs: Any) -> None:
        raise Crash("killed before the push")

    monkeypatch.setattr(WorktreeGit, "push_with_lease", crashing_push)
    with pytest.raises(Crash):
        exclude(fixture, "ENG-3", rev=4)

    # Committed: the ledger and the correction. Not published: the head.
    assert fixture.origin_head(INTEGRATION) == prior_head
    assert one(
        fixture,
        "SELECT head_sha, revision, intent_state, intent_candidate_sha "
        "FROM aggregate_pull_requests",
    ) == (prior_head, 4, "pending", c)
    assert one(
        fixture,
        "SELECT state FROM aggregate_stack_members WHERE candidate_sha = ?",
        (c,),
    ) == ("excluded",)
    # The pending rebuild is a fence, reported as such, never cleared.
    held = invoke(fixture, "aggregate-pr", "reconcile", "--project", "demo", "--json")
    assert held.exit_code == 1 and held.json["action"] == "exclusion_unpushed"
    assert "aggregate-pr exclude" in held.json["detail"]
    blocked = invoke(
        fixture,
        "aggregate-pr",
        "integrate",
        "--project",
        "demo",
        "--pr",
        str(PR),
        "--candidate",
        fixture.sha("ENG-6"),
        "--expected-revision",
        "4",
        "--json",
    )
    assert blocked.exit_code == 1
    assert blocked.json["error_type"] == "AggregateIntegrationHold"

    monkeypatch.setattr(WorktreeGit, "push_with_lease", real_push)
    rerun = exclude(fixture, "ENG-3", rev=4)

    assert rerun.exit_code == 0, rerun.stdout + rerun.stderr
    assert rerun.json["action"] == "republished" and rerun.json["pushed"] is True
    head = fixture.origin_head(INTEGRATION)
    assert all(_is_ancestor(fixture.origin, sha, head) for sha in (seed, b, d))
    assert not _is_ancestor(fixture.origin, c, head)
    assert one(
        fixture, "SELECT head_sha, revision, intent_state FROM aggregate_pull_requests"
    ) == (head, 5, "none")
    # Exactly one correction and one receipt across both runs.
    assert one(fixture, "SELECT count(*) FROM lead_corrections") == (1,)
    assert one(
        fixture,
        "SELECT count(*) FROM events WHERE event_type = 'aggregate_pr.member_excluded'",
    ) == (1,)


def test_a_replay_rebuild_conflict_names_the_real_state_and_clears_on_rerun(
    three: tuple[Fixture, LiveGitHub, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-485 item 2. ``c`` (ENG-3) is excluded and committed, but its
    rebuild push never landed (same crash window as the test above); the
    rebuild is then RETRIED and hits a merge conflict against a remaining
    member. The refusal must say what the code actually has -- ``c`` is
    already excluded, its rebuild is pending -- never "exclude c first"
    (already done): the pending intent for ``c`` refuses a first
    exclusion of ``d`` too (``_refuse_unexcludable``), so that advice is
    not even achievable, only a dead end.

    The pre-critique wording told the operator to re-run "once d composes
    without it" -- a condition that can never become true by itself: the
    rebuild is deterministic from the committing run's own fixed seed and
    member set, which already composed cleanly (that is how the
    exclusion got committed). The fix says so and names the conflict as
    coming from this worktree or git state, not the members, with no
    typed escalation beyond re-running the identical command today."""

    fixture, _github, seed = three
    b, c, d = fixture.sha("ENG-2"), fixture.sha("ENG-3"), fixture.sha("ENG-4")
    prior_head = fixture.origin_head(INTEGRATION)
    real_push = WorktreeGit.push_with_lease

    def crashing_push(self: WorktreeGit, *args: Any, **kwargs: Any) -> None:
        raise Crash("killed before the push")

    monkeypatch.setattr(WorktreeGit, "push_with_lease", crashing_push)
    with pytest.raises(Crash):
        exclude(fixture, "ENG-3", rev=4)

    # Committed: c is already excluded. Not published: the rebuild.
    assert one(
        fixture,
        "SELECT state FROM aggregate_stack_members WHERE candidate_sha = ?",
        (c,),
    ) == ("excluded",)
    assert one(
        fixture,
        "SELECT intent_state, intent_candidate_sha FROM aggregate_pull_requests",
    ) == ("pending", c)

    monkeypatch.setattr(WorktreeGit, "push_with_lease", real_push)
    real_merge = WorktreeGit.merge_no_ff

    def conflicting_merge(self: WorktreeGit, path: Path, sha: str, message: str) -> str:
        if sha == d:
            raise GitMergeConflict("CONFLICT (content): Merge conflict in d.py")
        return real_merge(self, path, sha, message)

    monkeypatch.setattr(WorktreeGit, "merge_no_ff", conflicting_merge)
    before = snapshot(fixture)

    refused = exclude(fixture, "ENG-3", rev=4)

    assert refused.exit_code == 1
    assert refused.json["error_type"] == "AggregateExclusionRefused"
    # The real state: c is already excluded, its rebuild is pending --
    # never the old "exclude c first" (c needs no excluding, it is done).
    assert f"{c} is already excluded" in refused.json["error"]
    assert "rebuild" in refused.json["error"] and "pending" in refused.json["error"]
    assert f"exclude {c} first" not in refused.json["error"]
    assert "exclude that member as well" not in refused.json["error"]
    # The carrier named, and the real next step: re-running THIS command.
    assert d in refused.json["error"] and "ENG-4" in refused.json["error"]
    assert f"exclude --candidate {c}" in refused.json["error"]
    # INFRA-485 item 2: the corrected wording -- the committing run
    # already composed these exact members on this seed, so a replay
    # conflict is the environment, not the members -- and never the old,
    # unachievable "once d composes without it" condition.
    assert "already composed" in refused.json["error"]
    assert "worktree or git state" in refused.json["error"]
    assert f"once {d} composes" not in refused.json["error"]
    assert snapshot(fixture) == before
    assert fixture.origin_head(INTEGRATION) == prior_head

    # Clear the INJECTED test fault (the monkeypatch above), not any real
    # environment or member state -- this models nothing an agent does;
    # it only proves the named recovery ("re-run the identical command")
    # actually converges once whatever transient condition caused the
    # conflict is gone.
    monkeypatch.setattr(WorktreeGit, "merge_no_ff", real_merge)
    rerun = exclude(fixture, "ENG-3", rev=4)

    assert rerun.exit_code == 0, rerun.stdout + rerun.stderr
    assert rerun.json["action"] == "republished" and rerun.json["pushed"] is True
    head = fixture.origin_head(INTEGRATION)
    assert all(_is_ancestor(fixture.origin, sha, head) for sha in (seed, b, d))
    assert not _is_ancestor(fixture.origin, c, head)
    assert one(
        fixture, "SELECT intent_state FROM aggregate_pull_requests"
    ) == ("none",)


def test_a_foreign_push_over_a_pending_exclusion_is_cleared_by_the_replay(
    three: tuple[Fixture, LiveGitHub, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Critique m2 of 453ff477: the journalled rebuild met a live head that
    is neither the prior nor the rebuilt head (a foreign push to the
    Reviewer-owned branch). ``reconcile`` reports ``head_drift`` naming the
    replay, and the replay rebuilds from the ledger and publishes under a
    lease on the live head instead of holding for ever."""

    fixture, _github, seed = three
    b, c, d = fixture.sha("ENG-2"), fixture.sha("ENG-3"), fixture.sha("ENG-4")
    real_push = WorktreeGit.push_with_lease

    def crashing_push(self: WorktreeGit, *args: Any, **kwargs: Any) -> None:
        raise Crash("killed before the push")

    monkeypatch.setattr(WorktreeGit, "push_with_lease", crashing_push)
    with pytest.raises(Crash):
        exclude(fixture, "ENG-3", rev=4)
    monkeypatch.setattr(WorktreeGit, "push_with_lease", real_push)

    foreign = fixture.main_head
    _git(fixture.origin, "update-ref", f"refs/heads/{INTEGRATION}", foreign)
    drift = invoke(fixture, "aggregate-pr", "reconcile", "--project", "demo", "--json")
    assert drift.exit_code == 1 and drift.json["action"] == "head_drift"
    assert "aggregate-pr exclude" in drift.json["detail"]

    rerun = exclude(fixture, "ENG-3", rev=4)

    assert rerun.exit_code == 0, rerun.stdout + rerun.stderr
    assert rerun.json["action"] == "republished" and rerun.json["pushed"] is True
    head = fixture.origin_head(INTEGRATION)
    assert head != foreign
    assert all(_is_ancestor(fixture.origin, sha, head) for sha in (seed, b, d))
    assert not _is_ancestor(fixture.origin, c, head)
    assert one(
        fixture, "SELECT head_sha, revision, intent_state FROM aggregate_pull_requests"
    ) == (head, 5, "none")


def test_a_crash_after_the_push_is_recorded_by_the_next_run(
    three: tuple[Fixture, LiveGitHub, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture, _github, _seed = three
    c = fixture.sha("ENG-3")
    real_reconcile = AggregatePrCoordinator.reconcile
    calls = {"n": 0}

    def reconcile(self: AggregatePrCoordinator, *args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 2:  # the post-push recording pass
            raise Crash("killed after the push")
        return real_reconcile(self, *args, **kwargs)

    monkeypatch.setattr(AggregatePrCoordinator, "reconcile", reconcile)
    with pytest.raises(Crash):
        exclude(fixture, "ENG-3", rev=4)
    pushed = fixture.origin_head(INTEGRATION)
    assert not _is_ancestor(fixture.origin, c, pushed)
    assert one(
        fixture,
        "SELECT revision, intent_state, intent_head_sha FROM aggregate_pull_requests",
    ) == (4, "pending", pushed)

    monkeypatch.setattr(AggregatePrCoordinator, "reconcile", real_reconcile)
    rerun = exclude(fixture, "ENG-3", rev=4)

    assert rerun.exit_code == 0, rerun.stdout + rerun.stderr
    assert rerun.json["action"] == "already_excluded"
    assert rerun.json["reconcile_action"] == "exclusion_completed"
    assert rerun.json["pushed"] is False
    assert fixture.origin_head(INTEGRATION) == pushed
    assert one(
        fixture, "SELECT head_sha, revision, intent_state FROM aggregate_pull_requests"
    ) == (pushed, 5, "none")


def test_a_superseded_incorporation_names_the_step_that_clears_it(
    three: tuple[Fixture, LiveGitHub, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The founder-shape supersede report, read on a Reviewer-owned branch.

    INFRA-445's founder-shape slice made ``reconcile`` SUPERSEDE an
    incorporation intent whose live head is neither of its two, rather
    than leave it pending, and told the reader to run ``aggregate-pr
    redesignate`` for the live head. That is right for a founder
    designation, whose head branch is a Builder's. It is not right here:
    ``_redesignate_integration_in`` refuses any ``--candidate`` that is
    not already the tracked head, so on an integration designation that
    text would name a command that cannot clear the state it is
    reporting. The report names the branch, the head to restore it to,
    and ``integrate`` instead -- the same words
    ``AggregateIntegrator``'s own lease-lost refusals use, because it is
    the same fact about the same branch.
    """

    fixture, _github, _seed = three
    tracked = fixture.origin_head(INTEGRATION)
    admit_member(fixture, "ENG-6")
    real_push = WorktreeGit.push_with_lease

    def crashing_push(self: WorktreeGit, *args: Any, **kwargs: Any) -> None:
        raise Crash("killed before the push")

    monkeypatch.setattr(WorktreeGit, "push_with_lease", crashing_push)
    with pytest.raises(Crash):
        integrate(fixture, "ENG-6")
    monkeypatch.setattr(WorktreeGit, "push_with_lease", real_push)
    assert one(
        fixture, "SELECT intent_state, intent_candidate_sha FROM "
        "aggregate_pull_requests"
    ) == ("pending", fixture.sha("ENG-6"))

    # A third commit on the Reviewer-owned branch: neither the intent's
    # head nor its prior head, so the leased push can never land.
    foreign = fixture.main_head
    _git(fixture.origin, "update-ref", f"refs/heads/{INTEGRATION}", foreign)

    report = invoke(fixture, "aggregate-pr", "reconcile", "--project", "demo", "--json")

    assert report.exit_code == 0, report.stdout + report.stderr
    assert report.json["action"] == "intent_superseded"
    detail = report.json["detail"]
    assert f"restore '{INTEGRATION}' to the tracked head {tracked}" in detail
    assert "aggregate-pr redesignate never moves it" in detail
    assert "run aggregate-pr integrate again" in detail
    assert "redesignate for the live head" not in detail
    # Superseded, not acted on: the ledger, head and revision are as they
    # were, and the member was never recorded.
    assert one(
        fixture, "SELECT head_sha, revision, intent_state FROM aggregate_pull_requests"
    ) == (tracked, 4, "none")
    assert rows(
        fixture,
        "SELECT candidate_sha FROM aggregate_stack_members WHERE candidate_sha = ?",
        (fixture.sha("ENG-6"),),
    ) == []


# --- INFRA-484: the exclusion rebuild's two writes are checked CAS ----------
#
# ``Database.transaction`` is ``BEGIN IMMEDIATE``: while ``exclude`` or
# ``reconcile`` holds it, a second connection cannot commit at all (it is
# refused ``database is locked``). The competing mutation therefore has to
# run INSIDE the holder's transaction, between its read and its write --
# as a trigger a second connection installed (exclude), or on the
# transaction's own connection at the last call before the write
# (reconcile). Either way it moves the exact column the write is guarded
# on, which is the one state in which these UPDATEs used to miss silently.


def test_an_exclusion_journal_that_misses_refuses_with_zero_writes(
    three: tuple[Fixture, LiveGitHub, str],
) -> None:
    fixture, _github, _seed = three
    prior_head = fixture.origin_head(INTEGRATION)
    before = snapshot(fixture)
    before_worktrees = worktrees_of(fixture)
    competitor = db(fixture)
    try:
        # Fires on ``exclude_in``'s mirror clear -- AFTER its designation
        # read, BEFORE the intent journal -- and advances the revision the
        # journal is compare-and-set on.
        competitor.execute(
            "CREATE TRIGGER infra484_compete AFTER UPDATE OF stack_state ON "
            "reviews WHEN OLD.stack_state IS NOT NULL AND NEW.stack_state IS "
            "NULL BEGIN UPDATE aggregate_pull_requests SET revision = "
            "revision + 1; END"
        )
    finally:
        competitor.close()

    refused = exclude(fixture, "ENG-3", rev=4)

    competitor = db(fixture)
    try:
        competitor.execute("DROP TRIGGER infra484_compete")
    finally:
        competitor.close()
    assert (refused.exit_code, refused.json["error_type"]) == (
        1,
        "AggregatePrRevisionStale",
    ), refused.stdout + refused.stderr
    assert "could be journalled; nothing was written" in refused.json["error"]
    # Zero writes: the competitor's own bump rolled back with the refusal,
    # nothing was pushed and no scratch worktree survived.
    assert snapshot(fixture) == before
    assert fixture.origin_head(INTEGRATION) == prior_head
    assert worktrees_of(fixture) == before_worktrees

    # Nothing is stranded: the identical command, uncontested, succeeds.
    rerun = exclude(fixture, "ENG-3", rev=4)
    assert rerun.exit_code == 0, rerun.stdout + rerun.stderr
    assert rerun.json["action"] == "excluded"


def test_an_exclusion_record_that_misses_refuses_with_zero_writes(
    three: tuple[Fixture, LiveGitHub, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture, _github, _seed = three
    c = fixture.sha("ENG-3")
    real_reconcile = AggregatePrCoordinator.reconcile
    calls = {"n": 0}

    def crash_after_push(
        self: AggregatePrCoordinator, *args: Any, **kwargs: Any
    ) -> Any:
        calls["n"] += 1
        if calls["n"] == 2:  # the post-push recording pass
            raise Crash("killed after the push")
        return real_reconcile(self, *args, **kwargs)

    monkeypatch.setattr(AggregatePrCoordinator, "reconcile", crash_after_push)
    with pytest.raises(Crash):
        exclude(fixture, "ENG-3", rev=4)
    monkeypatch.setattr(AggregatePrCoordinator, "reconcile", real_reconcile)
    pushed = fixture.origin_head(INTEGRATION)
    assert not _is_ancestor(fixture.origin, c, pushed)
    before = snapshot(fixture)

    real_prove = AggregatePrCoordinator._prove_remaining_ledger

    def prove_then_compete(
        self: AggregatePrCoordinator, connection: Any, *args: Any, **kwargs: Any
    ) -> None:
        real_prove(self, connection, *args, **kwargs)
        # A competing re-journal of the pending rebuild lands between the
        # proof and the record: the guarded ``intent_head_sha`` moves.
        connection.execute(
            "UPDATE aggregate_pull_requests SET intent_head_sha = ? "
            "WHERE intent_state = 'pending'",
            (fixture.main_head,),
        )

    monkeypatch.setattr(
        AggregatePrCoordinator, "_prove_remaining_ledger", prove_then_compete
    )
    refused = invoke(
        fixture, "aggregate-pr", "reconcile", "--project", "demo", "--json"
    )
    monkeypatch.setattr(
        AggregatePrCoordinator, "_prove_remaining_ledger", real_prove
    )

    assert (refused.exit_code, refused.json["error_type"]) == (
        1,
        "AggregatePrRevisionStale",
    ), refused.stdout + refused.stderr
    assert "could be recorded; nothing was written" in refused.json["error"]
    assert snapshot(fixture) == before
    assert one(
        fixture,
        "SELECT revision, intent_state, intent_head_sha FROM "
        "aggregate_pull_requests",
    ) == (4, "pending", pushed)

    # Nothing is stranded: the next uncontested reconcile records it.
    recorded = invoke(
        fixture, "aggregate-pr", "reconcile", "--project", "demo", "--json"
    )
    assert recorded.exit_code == 0, recorded.stdout + recorded.stderr
    assert recorded.json["action"] == "exclusion_completed"
    assert one(
        fixture, "SELECT head_sha, revision, intent_state FROM aggregate_pull_requests"
    ) == (pushed, 5, "none")


# --- a finalized integration designation (diagnosis section 9.1 item 8) --------


def finalize(fixture: Fixture) -> CliResult:
    return invoke(
        fixture,
        "aggregate-pr",
        "finalize",
        "--project",
        "demo",
        "--pr",
        str(PR),
        "--expected-revision",
        str(revision(fixture)),
        "--json",
    )


def test_excluding_from_a_finalized_designation_reopens_it_then_finalizes_again(
    three: tuple[Fixture, LiveGitHub, str],
) -> None:
    """A red combined run found after ``finalize``: ``exclude`` returns the
    designation to ``'accepting'`` in its own transaction, excludes and
    rebuilds, and the remaining members finalize again on the new head."""

    fixture, _github, seed = three
    b, c, d = fixture.sha("ENG-2"), fixture.sha("ENG-3"), fixture.sha("ENG-4")
    finalized = finalize(fixture)
    assert finalized.exit_code == 0, finalized.stdout + finalized.stderr
    prior_head = fixture.origin_head(INTEGRATION)
    assert one(
        fixture,
        "SELECT state, finalized_head_sha, revision FROM aggregate_pull_requests",
    ) == ("finalizing", prior_head, 5)

    result = exclude(fixture, "ENG-3", reason="combined CI red after finalize")

    assert result.exit_code == 0, result.stdout + result.stderr
    assert result.json["action"] == "excluded" and result.json["reworked"] is True
    head = fixture.origin_head(INTEGRATION)
    assert head == result.json["head_sha"] != prior_head
    for sha in (seed, b, d):
        assert _is_ancestor(fixture.origin, sha, head)
    assert not _is_ancestor(fixture.origin, c, head)
    # Reopened (revision +1) and the rebuild recorded (revision +1).
    assert one(
        fixture,
        "SELECT state, finalized_head_sha, head_sha, revision, "
        "designation_revision, intent_state FROM aggregate_pull_requests",
    ) == ("accepting", None, head, 7, 1, "none")
    assert rows(
        fixture,
        "SELECT candidate_sha, state FROM aggregate_stack_members ORDER BY position",
    ) == [(b, "stacked"), (c, "excluded"), (d, "stacked")]
    assert one(
        fixture,
        "SELECT count(*) FROM events WHERE event_type = 'aggregate_pr.reopened'",
    ) == (1,)

    again = finalize(fixture)

    assert again.exit_code == 0, again.stdout + again.stderr
    assert one(
        fixture, "SELECT state, finalized_head_sha FROM aggregate_pull_requests"
    ) == ("finalizing", head)


def test_redesignate_returns_a_finalized_integration_designation_to_accepting(
    three: tuple[Fixture, LiveGitHub, str],
) -> None:
    fixture, _github, _seed = three
    assert finalize(fixture).exit_code == 0
    head = fixture.origin_head(INTEGRATION)
    ledger = rows(fixture, "SELECT * FROM aggregate_stack_members ORDER BY position")

    moved = invoke(
        fixture,
        "aggregate-pr",
        "redesignate",
        "--project",
        "demo",
        "--pr",
        str(PR),
        "--candidate",
        fixture.sha("ENG-2"),
        "--expected-revision",
        "5",
        "--json",
    )
    reopened = invoke(
        fixture,
        "aggregate-pr",
        "redesignate",
        "--project",
        "demo",
        "--pr",
        str(PR),
        "--candidate",
        head,
        "--expected-revision",
        "5",
        "--json",
    )

    assert moved.exit_code == 1
    assert moved.json["error_type"] == "AggregatePrHeadDrift"
    assert reopened.exit_code == 0, reopened.stdout + reopened.stderr
    assert one(
        fixture,
        "SELECT state, finalized_head_sha, head_sha, revision, "
        "founding_review_id FROM aggregate_pull_requests",
    ) == ("accepting", None, head, 6, None)
    assert rows(fixture, "SELECT * FROM aggregate_stack_members ORDER BY position") == (
        ledger
    )
    assert fixture.origin_head(INTEGRATION) == head


@pytest.mark.parametrize(
    ("state", "claim_token", "claim_expires_at"),
    [
        # A land may have crossed the boundary: ``land`` converges it.
        ("attempted", "token", "2999-01-01T00:00:00+00:00"),
        ("completed", None, None),
        # A land between its claim and ``mark_attempted``.
        ("pending", "token", "2999-01-01T00:00:00+00:00"),
    ],
)
def test_a_land_effect_that_may_have_crossed_blocks_the_reopen_with_zero_writes(
    three: tuple[Fixture, LiveGitHub, str],
    state: str,
    claim_token: str | None,
    claim_expires_at: str | None,
) -> None:
    fixture, _github, _seed = three
    assert finalize(fixture).exit_code == 0
    head = fixture.origin_head(INTEGRATION)
    database = db(fixture)
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO github_merge_effects(effect_id, repository, "
                "pr_number, head_sha, head_ref, base_ref, merge_method, state, "
                "request_json, response_json, claim_token, claim_expires_at, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'main', "
                "'squash', ?, '{}', ?, ?, ?, 'now', 'now')",
                (
                    f"merge:aggregate:demo:{PR}:1", REPOSITORY, PR, head,
                    INTEGRATION, state,
                    '{"merged":true}' if state == "completed" else None,
                    claim_token, claim_expires_at,
                ),
            )
    finally:
        database.close()
    before = snapshot(fixture)

    result = exclude(fixture, "ENG-3")

    assert result.exit_code == 1
    assert result.json["error_type"] == "AggregateExclusionRefused"
    assert "land effect" in result.json["error"]
    assert "aggregate-pr land" in result.json["error"]
    assert snapshot(fixture) == before
    assert fixture.origin_head(INTEGRATION) == head


def test_a_released_pending_land_effect_is_discarded_by_the_reopen(
    three: tuple[Fixture, LiveGitHub, str],
) -> None:
    """Critique B1 of 453ff477: a ``'pending'`` row with no live claim is
    provably unsent (``mark_attempted`` precedes the PUT), so the reopen
    deletes it in its own transaction and the exclusion proceeds."""

    fixture, _github, _seed = three
    assert finalize(fixture).exit_code == 0
    head = fixture.origin_head(INTEGRATION)
    effect_id = f"merge:aggregate:demo:{PR}:1"
    database = db(fixture)
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO github_merge_effects(effect_id, repository, "
                "pr_number, head_sha, head_ref, base_ref, merge_method, state, "
                "request_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, "
                "'main', 'squash', 'pending', '{}', 'now', 'now')",
                (effect_id, REPOSITORY, PR, head, INTEGRATION),
            )
    finally:
        database.close()

    result = exclude(fixture, "ENG-3")

    assert result.exit_code == 0, result.stdout + result.stderr
    assert rows(
        fixture, "SELECT count(*) FROM github_merge_effects WHERE effect_id = ?",
        (effect_id,),
    ) == [(0,)]
    reopened = rows(
        fixture,
        "SELECT payload_json FROM events WHERE event_type = "
        "'aggregate_pr.reopened'",
    )
    assert len(reopened) == 1
    assert json.loads(reopened[0][0])["discarded_land_effect"]["effect_id"] == (
        effect_id
    )


def test_a_merging_gate_intent_fences_the_reopen_with_zero_writes(
    three: tuple[Fixture, LiveGitHub, str],
) -> None:
    """Critique M1 of 453ff477: ``land`` consumed its gate intent and may
    be inside its GitHub call before any effect row exists; exclude and
    redesignate refuse, naming ``aggregate-pr land``."""

    fixture, _github, _seed = three
    assert finalize(fixture).exit_code == 0
    head = fixture.origin_head(INTEGRATION)
    database = db(fixture)
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO aggregate_merge_intents(project_key, pr_number, "
                "intent_id, repository, combined_head_sha, "
                "designation_revision, aggregate_revision, candidate_digest, "
                "evidence_digest, binding_json, state, created_at, "
                "updated_at) VALUES ('demo', ?, 'intent-1', ?, ?, 1, 5, "
                "'c', 'e', '[]', 'merging', 'now', 'now')",
                (PR, REPOSITORY, head),
            )
    finally:
        database.close()
    before = snapshot(fixture)

    result = exclude(fixture, "ENG-3")

    assert result.exit_code == 1
    assert result.json["error_type"] == "AggregateExclusionRefused"
    assert "aggregate-pr land" in result.json["error"]
    assert snapshot(fixture) == before
    assert fixture.origin_head(INTEGRATION) == head


def test_excluding_a_pending_member_leaves_a_finalized_designation_finalized(
    three: tuple[Fixture, LiveGitHub, str],
) -> None:
    """Critique m3 of 453ff477: a pending member is not in the finalized
    head, so excluding it neither reopens the designation nor costs a
    revision."""

    fixture, _github, _seed = three
    assert finalize(fixture).exit_code == 0
    admit_member(fixture, "ENG-6")  # approved after finalize, never integrated
    before = one(
        fixture,
        "SELECT state, revision, finalized_head_sha, head_sha FROM "
        "aggregate_pull_requests",
    )

    result = exclude(fixture, "ENG-6", rev=int(before[1]))

    assert result.exit_code == 0, result.stdout + result.stderr
    assert result.json["pushed"] is False and result.json["rebuilt_head_sha"] is None
    assert one(
        fixture,
        "SELECT state, revision, finalized_head_sha, head_sha FROM "
        "aggregate_pull_requests",
    ) == before
    assert rows(
        fixture,
        "SELECT count(*) FROM events WHERE event_type = 'aggregate_pr.reopened'",
    ) == [(0,)]


def test_exclude_prints_rendered_command_names(
    opened: tuple[Fixture, LiveGitHub, str],
) -> None:
    """Printed commands use command_names.render, not hard-coded names.

    Error messages that mention hermes commands should use the
    configured launcher name via command_names.render.
    """
    from hermes_orchestrator import command_names

    fixture, _github, _seed = opened
    # Admit and integrate members
    for issue in ("ENG-2", "ENG-3"):
        admit_member(fixture, issue)
        integrate(fixture, issue)

    # Create a situation where exclusion is refused due to merge settlement
    # state by directly manipulating the database
    database = db(fixture)
    try:
        # Update the settlement to claimed state to trigger the refusal
        with database.transaction() as connection:
            # Find review details from the integrated member
            (review_id,) = one(
                fixture,
                "SELECT r.review_id FROM aggregate_stack_members m "
                "JOIN reviews r ON r.review_id = m.review_id "
                "WHERE m.issue_id = 'ENG-2'",
            )
            # Update the existing settlement to have an owner_token
            connection.execute(
                "UPDATE merge_settlements SET owner_token = 'token:xyz' "
                "WHERE settlement_id = ?",
                (review_id,),
            )
    finally:
        database.close()

    result = exclude(fixture, "ENG-2")

    assert result.exit_code == 1
    assert result.json["error_type"] == "AggregateExclusionRefused"
    expected_command = command_names.render("merge-settle")
    assert expected_command in result.json["error"]
