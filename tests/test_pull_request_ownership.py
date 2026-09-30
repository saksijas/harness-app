"""INFRA-532: the Harness only sees pull requests it opened.

One test per pull-request-aware path, each through its real entry point,
for both project shapes the Harness runs today -- the agent-orchestration
project (base ``main``) and PR2 (``jo-loans`` into
``polysizer-refactor-2``, where a human pull request, jo-loans #3807,
blocked every candidate). Every fixture is a real schema-migrated SQLite
database with distinct ids; only the GitHub HTTP boundary is faked.

A "foreign" pull request is one no durable Harness record names: a
human's, and -- the case the author list could never tell apart -- the
operator's own, opened under the same ``j-paterson`` login the Harness
publishes with.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.codex_merger import github_administrative_reproof
from hermes_orchestrator.config import ProjectConfig
from hermes_orchestrator.db import Database
from hermes_orchestrator.github import (
    PullPublicationJournal,
    PullRequestAlreadyExists,
)
from hermes_orchestrator.merge import (
    CandidateRejected,
    GitHubIntakeGate,
    custody_target_for_pull,
)
from hermes_orchestrator.pull_request_ownership import (
    harness_opened_pull_request,
    harness_opened_pulls,
    harness_ownership,
)
from hermes_orchestrator.pull_request_publication import (
    FOREIGN_PULL_REQUEST_AT_HEAD,
    PullRequestPublisher,
    observe_custody_target,
    publication_wait_counts_no_attempt,
)
from hermes_orchestrator.review_intake import OpenPullRequestOccupied
from tests.pull_request_ownership_fixtures import seed_harness_pull
from tests.test_merge import FakeGitHub, candidate_manifest, open_pull, open_summary
from tests.test_pull_request_publication import FakeGitHubPort, make_discovered


@dataclass(frozen=True)
class Shape:
    project_key: str
    repository: str
    base_ref: str


AO = Shape("agent-orchestration", "Jo-Solutions-Engineering/harness", "main")
PR2 = Shape("pr2", "Jo-Solutions-Engineering/jo-loans", "polysizer-refactor-2")
SHAPES = pytest.mark.parametrize("shape", [AO, PR2], ids=["ao", "pr2"])

CANDIDATE_REF = "feature/eng-9"
CANDIDATE_SHA = "1" * 40
HARNESS_PR = 501
HARNESS_REF = "feature/eng-8"
HARNESS_SHA = "8" * 40
# A second Harness-opened pull request (a rogue candidate publication,
# never a Builder's own choice) -- distinct id from HARNESS_PR, so the
# two-harness-PRs-are-still-a-stray case is never confused with the
# single-harness-PR wait case above.
SECOND_HARNESS_PR = 502
SECOND_HARNESS_REF = "builder/rogue"
SECOND_HARNESS_SHA = "9" * 40
# jo-loans #3807 (David Dong) and an operator pull request under the
# Harness's own login: neither was opened by the Harness.
HUMAN_PR = 3807
OPERATOR_PR = 3808


@pytest.fixture
def database(tmp_path: Path) -> Any:
    handle = Database.open(tmp_path / "state.db")
    yield handle
    handle.close()


def _projects(shape: Shape) -> dict[str, ProjectConfig]:
    return {
        shape.project_key: ProjectConfig(
            linear_team="infrastructure",
            repo_path=Path(f"/repo/{shape.project_key}"),
            integration_branch=shape.base_ref,
            github_repo=shape.repository,
        )
    }


def _summary(shape: Shape, number: int, head_ref: str, head_sha: str) -> Any:
    return open_summary(
        repository=shape.repository,
        number=number,
        head_ref=head_ref,
        head_sha=head_sha,
        head_repository=shape.repository,
        base_ref=shape.base_ref,
        base_repository=shape.repository,
    )


def _pull(shape: Shape, number: int, head_ref: str, head_sha: str) -> Any:
    return open_pull(
        repository=shape.repository,
        number=number,
        head_ref=head_ref,
        head_sha=head_sha,
        head_repository=shape.repository,
        base_ref=shape.base_ref,
        base_repository=shape.repository,
    )


def _foreign(shape: Shape) -> tuple[Any, ...]:
    return (
        _summary(shape, HUMAN_PR, "ddong/polysizer-fix", "d" * 40),
        _summary(shape, OPERATOR_PR, "jpaterson/scratch", "e" * 40),
    )


def _seed_harness(database: Any, shape: Shape, **overrides: Any) -> None:
    arguments: dict[str, Any] = {
        "project_key": shape.project_key,
        "repository": shape.repository,
        "pr_number": HARNESS_PR,
        "head_ref": HARNESS_REF,
        "head_sha": HARNESS_SHA,
        "base_ref": shape.base_ref,
    }
    arguments.update(overrides)
    seed_harness_pull(database, **arguments)


def _publisher(
    database: Any, github: Any, journal: Any = None
) -> PullRequestPublisher:
    """Wired exactly as ``merge_flow.build_merge_flow`` wires it."""

    return PullRequestPublisher(
        github=github,
        journal=journal or PullPublicationJournal(database),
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
        harness_opened=harness_ownership(database),
    )


def _ensure(publisher: PullRequestPublisher, shape: Shape, **overrides: Any) -> Any:
    arguments: dict[str, Any] = {
        "repository": shape.repository,
        "head_ref": CANDIDATE_REF,
        "head_sha": CANDIDATE_SHA,
        "base_ref": shape.base_ref,
        "first_event_id": f"evt-{shape.project_key}-eng-9",
        "title": "ENG-9",
        "body": "candidate",
    }
    arguments.update(overrides)
    return publisher.ensure(shape.project_key, **arguments)


def _candidate(shape: Shape) -> Any:
    return candidate_manifest(branch=CANDIDATE_REF, candidate_sha=CANDIDATE_SHA)


# -- the one predicate --------------------------------------------------


@SHAPES
def test_only_durable_harness_records_make_a_pull_request_ours(
    database: Any, shape: Shape
) -> None:
    _seed_harness(database, shape)
    other = AO if shape is PR2 else PR2

    def ours(number: int, *, project: Shape = shape) -> bool:
        return harness_opened_pull_request(
            database,
            project.project_key,
            repository=project.repository,
            pr_number=number,
        )

    assert ours(HARNESS_PR) is True
    assert ours(HUMAN_PR) is False
    assert ours(OPERATOR_PR) is False
    # The same number in another project/repository proves nothing.
    assert ours(HARNESS_PR, project=other) is False

    # A published row later refused keeps its number in the audit trail:
    # the Harness still opened that pull request.
    PullPublicationJournal(database).refuse_published(
        f"pub-{shape.project_key}-{HARNESS_PR}",
        project_key=shape.project_key,
        repository=shape.repository,
        head_ref=HARNESS_REF,
        head_sha=HARNESS_SHA,
        base_ref=shape.base_ref,
        pr_number=HARNESS_PR,
        reason="pull_request_head_mismatch",
    )
    assert ours(HARNESS_PR) is True

    listed = (*_foreign(shape), _summary(shape, HARNESS_PR, HARNESS_REF, HARNESS_SHA))
    assert [
        pull.number
        for pull in harness_opened_pulls(
            harness_ownership(database), shape.project_key, listed
        )
    ] == [HARNESS_PR]


@SHAPES
def test_an_aggregate_designation_makes_its_pull_request_ours(
    database: Any, shape: Shape
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO aggregate_pull_requests(project_key, repository, "
            "pr_number, branch, base_branch, head_sha, revision, "
            "designated_at, designated_by, state, updated_at) VALUES "
            "(?, ?, 3605, 'aggregate/pr2', ?, ?, 1, "
            "'2026-09-10T00:00:00+00:00', 'operator', 'accepting', "
            "'2026-09-10T00:00:00+00:00')",
            (shape.project_key, shape.repository, shape.base_ref, "a" * 40),
        )

    assert harness_opened_pull_request(
        database, shape.project_key, repository=shape.repository, pr_number=3605
    )


# -- (a) publication slot occupancy, (c) release-walk slot-holder heads --


@SHAPES
def test_foreign_pull_requests_never_occupy_the_publication_slot(
    database: Any, shape: Shape
) -> None:
    github = FakeGitHubPort(
        open_pulls=_foreign(shape),
        create_result=_pull(shape, 9001, CANDIDATE_REF, CANDIDATE_SHA),
    )

    outcome = _ensure(_publisher(database, github), shape)

    assert (outcome.state, outcome.pr_number) == ("published", 9001)
    assert outcome.occupied_heads == ()
    assert [call["head_ref"] for call in github.create_calls] == [CANDIDATE_REF]


@SHAPES
def test_a_harness_pull_request_still_occupies_the_slot_beside_foreign_ones(
    database: Any, shape: Shape
) -> None:
    _seed_harness(database, shape)
    github = FakeGitHubPort(
        open_pulls=(
            *_foreign(shape),
            _summary(shape, HARNESS_PR, HARNESS_REF, HARNESS_SHA),
        )
    )

    outcome = _ensure(_publisher(database, github), shape)

    assert outcome.state == "pending"
    assert outcome.reason == "open_pull_request_occupied"
    # The release walk is handed the Harness's head only (INFRA-447).
    assert outcome.occupied_heads == ((HARNESS_REF, HARNESS_SHA),)
    assert github.create_calls == []


# -- (b) stacking behind an open pull request -----------------------------


@SHAPES
def test_a_foreign_pull_request_is_never_stacked_behind(
    database: Any, shape: Shape
) -> None:
    """Only a pull request the Harness opened can be a custody target:
    a foreign pull request on another branch is neither stacked behind
    (no ``awaiting_integration_binding``) nor waited on."""

    github = FakeGitHubPort(
        open_pulls=(_summary(shape, HUMAN_PR, "ddong/polysizer-fix", "d" * 40),),
        create_result=_pull(shape, 9002, CANDIDATE_REF, CANDIDATE_SHA),
    )

    outcome = _ensure(_publisher(database, github), shape)

    assert outcome.state == "published"
    assert outcome.pr_number == 9002


# -- (e) discovery-based adoption --------------------------------------------


def _journal(database: Any, shape: Shape) -> Any:
    return database.execute(
        "SELECT state, pr_number, reason, response_json "
        "FROM candidate_pull_requests WHERE project_key = ?",
        (shape.project_key,),
    ).fetchone()


def _foreign_at_head(shape: Shape, **overrides: Any) -> Any:
    arguments: dict[str, Any] = {
        "number": OPERATOR_PR,
        "head_sha": CANDIDATE_SHA,
        "repository": shape.repository,
        "head_repository": shape.repository,
        "base_ref": shape.base_ref,
        "author": "j-paterson",
    }
    arguments.update(overrides)
    return make_discovered(**arguments)


@SHAPES
def test_a_foreign_pull_request_at_the_exact_head_is_never_adopted(
    database: Any, shape: Shape
) -> None:
    """B1: a pull request the Harness did not open sits at the exact
    candidate head and base -- under the Harness's own login. It is never
    adopted, and since GitHub would 422 any create there no create is
    POSTed: the candidate is one typed wait naming the pull request, its
    author and the step that clears it; replay changes nothing."""

    github = FakeGitHubPort(
        discover_result=_foreign_at_head(shape),
        open_pulls=(_summary(shape, OPERATOR_PR, CANDIDATE_REF, CANDIDATE_SHA),),
    )
    publisher = _publisher(database, github)

    outcome = _ensure(publisher, shape)

    assert outcome.state == "pending"
    assert outcome.pr_number is None
    assert outcome.reason == (
        f"{FOREIGN_PULL_REQUEST_AT_HEAD}: #{OPERATOR_PR} (open, by j-paterson) "
        "is at this exact head and base but the Harness did not open it; "
        f"clear: close #{OPERATOR_PR} on GitHub, or candidate-withdraw this "
        "candidate"
    )
    assert publication_wait_counts_no_attempt(outcome.reason)
    assert github.create_calls == []
    row = _journal(database, shape)
    assert (str(row["state"]), row["pr_number"]) == ("pending", None)
    assert str(row["reason"]) == outcome.reason
    assert row["response_json"] is None or (
        json.loads(row["response_json"]).get("number") != OPERATOR_PR
    )

    before = tuple(_journal(database, shape))
    again = _ensure(publisher, shape)
    assert (again.state, again.reason, again.pr_number) == (
        "pending",
        outcome.reason,
        None,
    )
    assert github.create_calls == []
    assert tuple(_journal(database, shape)) == before

    # Cleared on GitHub (closed, unmerged): the next tick creates its own.
    github.discover_result = None
    github.open_pulls = ()
    github.create_result = _pull(shape, 9003, CANDIDATE_REF, CANDIDATE_SHA)
    cleared = _ensure(publisher, shape)
    assert (cleared.state, cleared.pr_number) == ("published", 9003)
    assert len(github.create_calls) == 1


@SHAPES
def test_own_pull_request_authors_confers_no_ownership_on_the_publication_slot(
    database: Any, shape: Shape
) -> None:
    """INFRA-532 correction eca56ce7: ``ProjectConfig.own_pull_request_
    authors`` is kept, accepted and completely ignored. Build the
    project's config with the field naming the exact login GitHub
    reports for a pull request discovered at the candidate's exact head
    (``_foreign_at_head``'s default ``author="j-paterson"``) that no
    ``candidate_pull_requests``/``aggregate_pull_requests``/
    ``ci_repair_custody`` row names -- the publication slot still never
    adopts it as ours (B1, same fixtures as
    ``test_a_foreign_pull_request_at_the_exact_head_is_never_adopted``),
    and the one ownership predicate behind every pull-request-aware path
    still says ``False``."""

    project = ProjectConfig(
        linear_team="infrastructure",
        repo_path=Path(f"/repo/{shape.project_key}"),
        integration_branch=shape.base_ref,
        github_repo=shape.repository,
        own_pull_request_authors=("j-paterson",),
    )
    assert project.own_pull_request_authors == ("j-paterson",)

    github = FakeGitHubPort(
        discover_result=_foreign_at_head(shape),
        open_pulls=(_summary(shape, OPERATOR_PR, CANDIDATE_REF, CANDIDATE_SHA),),
    )
    publisher = _publisher(database, github)

    outcome = _ensure(publisher, shape)

    assert outcome.state == "pending"
    assert outcome.pr_number is None
    assert outcome.reason.startswith(f"{FOREIGN_PULL_REQUEST_AT_HEAD}: ")
    assert github.create_calls == []
    row = _journal(database, shape)
    assert (str(row["state"]), row["pr_number"]) == ("pending", None)
    assert not harness_opened_pull_request(
        database,
        shape.project_key,
        repository=shape.repository,
        pr_number=OPERATOR_PR,
    )


@SHAPES
def test_a_foreign_merged_pull_request_at_the_head_names_candidate_withdraw(
    database: Any, shape: Shape
) -> None:
    github = FakeGitHubPort(
        discover_result=_foreign_at_head(
            shape, state="closed", merged=True, merge_sha="9" * 40, author=None
        ),
    )

    outcome = _ensure(_publisher(database, github), shape)

    assert outcome.state == "pending"
    assert outcome.reason == (
        f"{FOREIGN_PULL_REQUEST_AT_HEAD}: #{OPERATOR_PR} (merged, by an unknown "
        "author) is at this exact head and base but the Harness did not open "
        "it; clear: candidate-withdraw this candidate"
    )
    assert github.create_calls == []


@SHAPES
def test_a_foreign_pull_request_racing_the_create_names_itself(
    database: Any, shape: Shape
) -> None:
    """The foreign pull request appears between discovery and the create:
    GitHub's 422 is resolved by re-discovery to the same named wait."""

    github = FakeGitHubPort(
        create_error=PullRequestAlreadyExists("a pull request already exists"),
    )

    def appear() -> None:
        github.discover_result = _foreign_at_head(shape, author="ddong")

    github.create_hook = appear

    outcome = _ensure(_publisher(database, github), shape)

    assert outcome.state == "pending"
    assert outcome.reason.startswith(
        f"{FOREIGN_PULL_REQUEST_AT_HEAD}: #{OPERATOR_PR} (open, by ddong) "
    )
    assert len(github.create_calls) == 1
    row = _journal(database, shape)
    assert (str(row["state"]), row["pr_number"]) == ("pending", None)


@pytest.mark.parametrize(
    "discovered",
    [
        {"state": "closed", "merged": False},
        {"base_ref": "some-other-base"},
        {"head_repository": "someone/fork"},
    ],
    ids=["closed-unmerged", "other-base", "fork"],
)
def test_an_ineligible_foreign_pull_request_does_not_block_the_create(
    database: Any, discovered: dict[str, Any]
) -> None:
    github = FakeGitHubPort(
        discover_result=_foreign_at_head(AO, **discovered),
        create_result=_pull(AO, 9004, CANDIDATE_REF, CANDIDATE_SHA),
    )

    outcome = _ensure(_publisher(database, github), AO)

    assert (outcome.state, outcome.pr_number) == ("published", 9004)
    assert len(github.create_calls) == 1


def test_only_the_non_attempt_waits_are_exempt_from_attempt_counting() -> None:
    assert publication_wait_counts_no_attempt("open_pull_request_occupied")
    assert publication_wait_counts_no_attempt(
        f"{FOREIGN_PULL_REQUEST_AT_HEAD}: #1 (open, by x) ..."
    )
    assert not publication_wait_counts_no_attempt(
        "pull_request_already_exists_unresolved"
    )
    assert not publication_wait_counts_no_attempt("create_failed")
    assert not publication_wait_counts_no_attempt(None)


def test_ownership_is_required_at_every_consumer(database: Any) -> None:
    with pytest.raises(TypeError, match="INFRA-532"):
        GitHubIntakeGate(projects=_projects(AO), github=FakeGitHub())  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        PullRequestPublisher(  # type: ignore[call-arg]
            github=FakeGitHubPort(), journal=PullPublicationJournal(database)
        )
    with pytest.raises(TypeError):
        github_administrative_reproof(  # type: ignore[call-arg]
            projects=_projects(AO), github=FakeGitHub()
        )


@SHAPES
def test_the_harness_pull_request_is_still_adopted_after_its_head_moved(
    database: Any, shape: Shape
) -> None:
    """The ownership proof is the pull request NUMBER, not its head: a
    correction pushed to the Harness's own pull request is re-adopted."""

    _seed_harness(database, shape, head_ref=CANDIDATE_REF, head_sha="7" * 40)
    github = FakeGitHubPort(
        discover_result=make_discovered(
            number=HARNESS_PR,
            head_sha=CANDIDATE_SHA,
            repository=shape.repository,
            head_repository=shape.repository,
            base_ref=shape.base_ref,
        )
    )

    outcome = _ensure(_publisher(database, github), shape)

    assert (outcome.state, outcome.pr_number) == ("reused", HARNESS_PR)
    assert github.create_calls == []


# -- (d) the intake gate's open-pull-request count ---------------------------


@SHAPES
def test_foreign_pull_requests_never_count_toward_the_intake_gate(
    database: Any, shape: Shape
) -> None:
    github = FakeGitHub()
    github.open_pulls = _foreign(shape)
    gate = GitHubIntakeGate(projects=_projects(shape), github=github, database=database)

    assert gate.validate_enqueue(shape.project_key, _candidate(shape)) is None
    assert gate.validate(shape.project_key, _candidate(shape)) is None
    assert {number for _, number in github.get_calls} == set()


@SHAPES
def test_the_intake_gate_waits_on_the_harness_pull_request_and_names_no_stray(
    database: Any, shape: Shape
) -> None:
    _seed_harness(database, shape)
    github = FakeGitHub()
    github.open_pulls = (
        *_foreign(shape),
        _summary(shape, HARNESS_PR, HARNESS_REF, HARNESS_SHA),
    )
    github.full_pulls = {HARNESS_PR: _pull(shape, HARNESS_PR, HARNESS_REF, HARNESS_SHA)}
    gate = GitHubIntakeGate(projects=_projects(shape), github=github, database=database)

    waited = gate.validate_enqueue(shape.project_key, _candidate(shape))

    assert waited is not None
    assert waited.intake == "queued_open_pull_request"
    assert waited.pr_number == HARNESS_PR
    assert waited.stray_pr_numbers == ()
    with pytest.raises(OpenPullRequestOccupied) as occupied:
        gate.validate(shape.project_key, _candidate(shape))
    assert occupied.value.pr_number == HARNESS_PR


@SHAPES
def test_a_second_harness_pull_request_still_blocks_beside_foreign_ones(
    database: Any, shape: Shape
) -> None:
    """INFRA-607 (2026-09-29 live incident): a teammate's pull request
    (jo-loans #3807-shaped here) held a finished approval even though it
    never occupied the slot. Foreign pull requests are invisible in
    EITHER direction -- they never let a real stray go uncounted, and
    they never get counted themselves. Two HARNESS-opened pull requests
    beside two foreign ones still refuse INTEGRATION and name exactly
    the one HARNESS stray for QUEUE ADMISSION."""

    _seed_harness(database, shape)
    _seed_harness(
        database,
        shape,
        pr_number=SECOND_HARNESS_PR,
        head_ref=SECOND_HARNESS_REF,
        head_sha=SECOND_HARNESS_SHA,
    )
    github = FakeGitHub()
    github.open_pulls = (
        *_foreign(shape),
        _summary(shape, HARNESS_PR, HARNESS_REF, HARNESS_SHA),
        _summary(shape, SECOND_HARNESS_PR, SECOND_HARNESS_REF, SECOND_HARNESS_SHA),
    )
    gate = GitHubIntakeGate(projects=_projects(shape), github=github, database=database)

    with pytest.raises(CandidateRejected, match="at most one open pull request"):
        gate.validate(shape.project_key, _candidate(shape))

    waited = gate.validate_enqueue(shape.project_key, _candidate(shape))

    assert waited is not None
    assert waited.intake == "queued_open_pull_request"
    assert waited.stray_pr_numbers == (SECOND_HARNESS_PR,)
    assert HUMAN_PR not in waited.stray_pr_numbers
    assert OPERATOR_PR not in waited.stray_pr_numbers
    assert str(HUMAN_PR) not in waited.detail
    assert str(OPERATOR_PR) not in waited.detail
    assert github.get_calls == []


# -- the administrative re-proof -----------------------------------------------


@SHAPES
def test_the_administrative_reproof_ignores_foreign_pull_requests(
    database: Any, shape: Shape
) -> None:
    _seed_harness(database, shape, head_ref=CANDIDATE_REF, head_sha=CANDIDATE_SHA)
    github = FakeGitHub()
    github.open_pulls = (
        *_foreign(shape),
        _summary(shape, HARNESS_PR, CANDIDATE_REF, CANDIDATE_SHA),
    )
    github.full_pulls = {
        HARNESS_PR: _pull(shape, HARNESS_PR, CANDIDATE_REF, CANDIDATE_SHA)
    }

    reproof = github_administrative_reproof(
        projects=_projects(shape),
        github=github,
        harness_opened=harness_ownership(database),
    )

    assert reproof(shape.project_key, _candidate(shape)) is True

    # Foreign pull requests alone are not "a pull request now exists".
    github.open_pulls = _foreign(shape)
    assert reproof(shape.project_key, _candidate(shape)) is False
