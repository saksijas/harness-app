"""INFRA-566: a pull request the Harness's refused create opened stays ours.

1ALL-3025 (2026-09-25): the publication of candidate b37203887aa1 created
PR #3830, then was refused ``pull_request_publication_mismatch`` because
the branch had moved, and no ``candidate_pull_requests`` row kept #3830.
The resubmitted candidate then waited 3.5h on
``foreign_pull_request_at_head: #3830`` -- the INFRA-532 rule treating the
Harness's own pull request as foreign -- and ``explain`` said "ask the
Coordinator".

Every test drives the real ``PullRequestPublisher.ensure`` over a real
migrated database and the real ``PullPublicationJournal``; the create POST
runs through the real ``GitHubClient.create_pull_request`` over a recording
HTTP transport, so the mismatch is GitHub's own response and not a raised
test double. ``explain`` is driven through the CLI.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.cli import main
from hermes_orchestrator.db import Database
from hermes_orchestrator.github import (
    GitHubClient,
    GitHubResponse,
    MergeEffectJournal,
    PullPublicationJournal,
    PullRequest,
)
from hermes_orchestrator.pull_request_ownership import harness_opened_pull_request
from hermes_orchestrator.pull_request_publication import (
    FOREIGN_PULL_REQUEST_AT_HEAD,
)
from hermes_orchestrator.refusals import REFUSALS
from tests.pull_request_ownership_fixtures import seed_harness_pull
from tests.test_github import FakeTransport
from tests.test_pull_request_ownership import (
    AO,
    CANDIDATE_REF,
    CANDIDATE_SHA,
    SHAPES,
    Shape,
    _ensure,
    _publisher,
    _pull,
    _summary,
)
from tests.test_pull_request_publication import FakeGitHubPort, make_discovered

#: The head the lease branch had moved to when GitHub opened the pull
#: request (the resubmitted candidate, 7b3d0e50 in the incident).
MOVED_SHA = "7b" * 20
OWN_PR = 3830
OTHER_PR = 3831
LEASE_ID = "lease-demo-566"


class CreatingPort(FakeGitHubPort):
    """``FakeGitHubPort`` for the reads; the create POST goes through the
    real ``GitHubClient`` over a recording transport."""

    def __init__(self, database: Database, shape: Shape) -> None:
        super().__init__()
        self.transport = FakeTransport()
        self._client = GitHubClient(
            transport=self.transport, journal=MergeEffectJournal(database)
        )
        self._path = f"/repos/{shape.repository}/pulls"

    def github_creates(self, payload: dict[str, Any]) -> None:
        self.transport.queue("POST", self._path, GitHubResponse(201, payload))

    def posts(self) -> int:
        return sum(1 for call in self.transport.calls if call[0] == "POST")

    def create_pull_request(self, repository: str, **arguments: Any) -> PullRequest:
        self.create_calls.append({"repository": repository, **arguments})
        return self._client.create_pull_request(repository, **arguments)


def _created_payload(shape: Shape, number: int, head_sha: str) -> dict[str, Any]:
    return {
        "number": number,
        "state": "open",
        "draft": False,
        "merged": False,
        "mergeable": None,
        "merge_commit_sha": None,
        "head": {
            "sha": head_sha,
            "ref": CANDIDATE_REF,
            "repo": {"full_name": shape.repository},
        },
        "base": {"ref": shape.base_ref, "repo": {"full_name": shape.repository}},
    }


def _row(database: Database, shape: Shape, head_sha: str) -> Any:
    return database.execute(
        "SELECT publication_id, state, pr_number, reason, response_json "
        "FROM candidate_pull_requests WHERE project_key = ? AND head_sha = ?",
        (shape.project_key, head_sha),
    ).fetchone()


def _refuse_on_moved_branch(database: Database, shape: Shape) -> CreatingPort:
    """Candidate CANDIDATE_SHA is published, but GitHub opens OWN_PR at
    MOVED_SHA: the branch moved between submission and the POST."""

    github = CreatingPort(database, shape)
    github.github_creates(_created_payload(shape, OWN_PR, MOVED_SHA))
    refused = _ensure(_publisher(database, github), shape)
    assert (refused.state, refused.reason) == (
        "refused",
        "pull_request_publication_mismatch",
    )
    assert github.posts() == 1
    return github


@SHAPES
def test_a_refused_create_keeps_its_pull_request_and_the_newer_head_adopts_it(
    database: Database, shape: Shape
) -> None:
    github = _refuse_on_moved_branch(database, shape)

    # Recorded as owned+refused, in the refusal's own transaction.
    row = _row(database, shape, CANDIDATE_SHA)
    assert (row["state"], row["pr_number"], row["reason"]) == (
        "refused",
        None,
        "pull_request_publication_mismatch",
    )
    response = json.loads(row["response_json"])
    assert response["number"] == OWN_PR
    assert response["head_sha"] == MOVED_SHA
    assert response["refused_after_create"] is True
    assert harness_opened_pull_request(
        database, shape.project_key, repository=shape.repository, pr_number=OWN_PR
    )
    [event] = database.execute(
        "SELECT payload_json FROM events WHERE aggregate_id = ? "
        "AND event_type = 'candidate.publication_refused'",
        (row["publication_id"],),
    ).fetchall()
    assert json.loads(event["payload_json"])["reason"] == (
        "pull_request_publication_mismatch"
    )

    # Replay of the refused publication: adopted as refused, no second POST.
    publisher = _publisher(database, github)
    replay = _ensure(publisher, shape, first_event_id="evt-replay")
    assert (replay.state, replay.reason) == (
        "refused",
        "pull_request_publication_mismatch",
    )
    assert github.posts() == 1
    assert tuple(_row(database, shape, CANDIDATE_SHA)) == tuple(row)

    # The newer candidate at the branch's head finds OWN_PR there and
    # adopts it: no foreign wait, no create.
    github.discover_result = make_discovered(
        number=OWN_PR,
        head_sha=MOVED_SHA,
        repository=shape.repository,
        head_repository=shape.repository,
        base_ref=shape.base_ref,
        author="j-paterson",
    )
    github.open_pulls = (_summary(shape, OWN_PR, CANDIDATE_REF, MOVED_SHA),)
    newer = _ensure(publisher, shape, head_sha=MOVED_SHA, first_event_id="evt-7b3d0e50")
    assert (newer.state, newer.pr_number, newer.reason) == ("reused", OWN_PR, None)
    assert github.posts() == 1
    adopted = _row(database, shape, MOVED_SHA)
    assert (adopted["state"], adopted["pr_number"]) == ("published", OWN_PR)


@SHAPES
def test_the_raw_response_identity_check_records_ownership_too(
    database: Database, shape: Shape
) -> None:
    """The publisher's own defense-in-depth identity check (a port that
    returns rather than raises) journals the same ownership record."""

    github = FakeGitHubPort(
        create_result=_pull(shape, OWN_PR, CANDIDATE_REF, MOVED_SHA)
    )

    refused = _ensure(_publisher(database, github), shape)

    assert refused.state == "refused"
    assert (
        json.loads(_row(database, shape, CANDIDATE_SHA)["response_json"])["number"]
        == OWN_PR
    )
    assert harness_opened_pull_request(
        database, shape.project_key, repository=shape.repository, pr_number=OWN_PR
    )


def test_a_pull_request_in_another_repository_confers_no_ownership(
    database: Database,
) -> None:
    """Ownership is keyed on (repository, number): a created pull request
    whose base is another repository names nothing in this one."""

    github = FakeGitHubPort(
        create_result=replace(
            _pull(AO, OWN_PR, CANDIDATE_REF, CANDIDATE_SHA),
            base_repository="someone/fork",
        )
    )

    assert _ensure(_publisher(database, github), AO).state == "refused"

    response = json.loads(_row(database, AO, CANDIDATE_SHA)["response_json"])
    assert "number" not in response
    assert response["foreign_number"] == OWN_PR
    assert not harness_opened_pull_request(
        database, AO.project_key, repository=AO.repository, pr_number=OWN_PR
    )


@SHAPES
def test_a_genuinely_foreign_pull_request_at_the_head_still_blocks(
    database: Database, shape: Shape
) -> None:
    github = _refuse_on_moved_branch(database, shape)
    github.discover_result = make_discovered(
        number=OTHER_PR,
        head_sha=MOVED_SHA,
        repository=shape.repository,
        head_repository=shape.repository,
        base_ref=shape.base_ref,
        author="ddong",
    )

    newer = _ensure(
        _publisher(database, github),
        shape,
        head_sha=MOVED_SHA,
        first_event_id="evt-7b3d0e50",
    )

    assert newer.state == "pending"
    assert newer.reason.startswith(
        f"{FOREIGN_PULL_REQUEST_AT_HEAD}: #{OTHER_PR} (open, by ddong) "
    )
    assert github.posts() == 1


# -- exact-head discovery preference (operator comment 2026-09-25 14:29Z) ----
#
# After the Coordinator closed the orphan #3830, 1ALL-3025's candidate
# 7b3d0e50 sat ``publication_pending: more than one pull request has head``
# because the closed, unmerged #3830 and the open, published #3834 shared
# its exact head. Discovery AND the create run through the real
# ``GitHubClient``; only its HTTP transport is faked.

SUCCESSOR_PR = 3834
STRAY_PR = 3840
MERGE_SHA = "3" * 40


class HeadDiscovery:
    """The real ``GitHubClient`` over a recording transport."""

    def __init__(self, database: Database, shape: Shape) -> None:
        self.transport = FakeTransport()
        self.client = GitHubClient(
            transport=self.transport, journal=MergeEffectJournal(database)
        )
        self.now = datetime(2026, 9, 25, 14, 29, tzinfo=UTC)
        self.publications = PullPublicationJournal(database, now=lambda: self.now)
        self._shape = shape
        self._path = f"/repos/{shape.repository}/pulls"

    def lists(self, *entries: tuple[int, str]) -> None:
        """Queue the ``state=all`` head listing: ``(number, state)`` pull
        requests, all at ``CANDIDATE_REF@MOVED_SHA``."""

        payload = []
        for number, state in entries:
            entry = _created_payload(self._shape, number, MOVED_SHA)
            entry.update(
                state=state, user={"login": "j-paterson"}, title=f"PR {number}"
            )
            payload.append(entry)
        self.transport.queue("GET", self._path, GitHubResponse(200, payload))

    def reads_closed(self, number: int, *, merged: bool) -> None:
        entry = _created_payload(self._shape, number, MOVED_SHA)
        entry.update(
            state="closed",
            merged=merged,
            merge_commit_sha=MERGE_SHA if merged else None,
        )
        self.transport.queue(
            "GET", f"{self._path}/{number}", GitHubResponse(200, entry)
        )

    def posts(self) -> int:
        return sum(1 for call in self.transport.calls if call[0] == "POST")


def _successor_published(database: Database, shape: Shape) -> None:
    """#3834: the Harness's publication of 7b3d0e50, ``published``."""

    seed_harness_pull(
        database,
        project_key=shape.project_key,
        repository=shape.repository,
        pr_number=SUCCESSOR_PR,
        head_ref=CANDIDATE_REF,
        head_sha=MOVED_SHA,
        base_ref=shape.base_ref,
    )


def _ensure_successor(database: Database, github: HeadDiscovery, shape: Shape) -> Any:
    return _ensure(
        _publisher(database, github.client, github.publications),
        shape,
        head_sha=MOVED_SHA,
        first_event_id=f"evt-{shape.project_key}-{SUCCESSOR_PR}",
    )


def _attempted(database: Database, github: HeadDiscovery, shape: Shape) -> None:
    """A fresh publication of 7b3d0e50 whose create POST lost its
    response: the row is ``'attempted'`` and the next ``ensure``
    reconciles it by discovery alone."""

    github.lists()
    github.transport.queue(
        "GET", f"/repos/{shape.repository}/pulls", GitHubResponse(200, [])
    )
    github.transport.queue(
        "POST",
        f"/repos/{shape.repository}/pulls",
        RuntimeError("connection reset"),
    )
    lost = _ensure_successor(database, github, shape)
    assert lost.state == "pending"
    assert _row(database, shape, MOVED_SHA)["state"] == "attempted"
    # The lost create's lease expires; the next delivery reconciles.
    github.now += timedelta(minutes=10)


@SHAPES
def test_a_closed_orphan_beside_the_open_published_pull_request_resolves_to_it(
    database: Database, shape: Shape
) -> None:
    """The #3830/#3834 shape: both recorded as ours (INFRA-566 journals the
    refused create's #3830), #3830 closed unmerged, #3834 open. The
    published row is re-proven against #3834, not held pending."""

    _refuse_on_moved_branch(database, shape)
    _successor_published(database, shape)
    github = HeadDiscovery(database, shape)
    before = tuple(_row(database, shape, MOVED_SHA))

    for _replay in range(2):
        github.lists((OWN_PR, "closed"), (SUCCESSOR_PR, "open"))
        outcome = _ensure_successor(database, github, shape)
        assert (outcome.state, outcome.pr_number, outcome.reason) == (
            "reused",
            SUCCESSOR_PR,
            None,
        )

    # Discovery changed nothing, posted nothing, re-read nothing.
    assert tuple(_row(database, shape, MOVED_SHA)) == before
    assert github.posts() == 0
    assert [call[0] for call in github.transport.calls] == ["GET", "GET"]


@SHAPES
def test_an_attempted_create_adopts_the_open_pull_request_beside_a_closed_one(
    database: Database, shape: Shape
) -> None:
    """No ownership record for either (the pre-INFRA-566 orphan): a single
    open match still wins over the closed-unmerged one, and the lost
    create resolves to it instead of ``publication_pending``."""

    github = HeadDiscovery(database, shape)
    _attempted(database, github, shape)

    github.lists((OWN_PR, "closed"), (SUCCESSOR_PR, "open"))
    github.reads_closed(OWN_PR, merged=False)
    outcome = _ensure_successor(database, github, shape)

    assert outcome.state != "pending"
    assert outcome.pr_number == SUCCESSOR_PR
    row = _row(database, shape, MOVED_SHA)
    assert (row["state"], row["pr_number"]) == ("published", SUCCESSOR_PR)
    assert github.posts() == 1


@SHAPES
@pytest.mark.parametrize("recorded", [True, False], ids=["recorded", "unrecorded"])
def test_a_closed_match_never_outranks_an_unrecorded_open_one(
    database: Database, shape: Shape, recorded: bool
) -> None:
    """Critique I1: a fresh claim finds a closed, unmerged #3830 (recorded
    as ours by the refused create, or not recorded at all) beside an open
    #3834 nobody recorded. The closed one never competes, so the open one
    is the answer and, being foreign, a typed wait naming it -- never a
    terminal refusal of this publication and never a create."""

    if recorded:
        _refuse_on_moved_branch(database, shape)
    github = HeadDiscovery(database, shape)
    github.lists((OWN_PR, "closed"), (SUCCESSOR_PR, "open"))
    github.reads_closed(OWN_PR, merged=False)

    outcome = _ensure_successor(database, github, shape)

    assert outcome.state == "pending"
    assert outcome.reason.startswith(
        f"{FOREIGN_PULL_REQUEST_AT_HEAD}: #{SUCCESSOR_PR} (open, "
    )
    row = _row(database, shape, MOVED_SHA)
    assert (row["state"], row["pr_number"]) == ("pending", None)
    assert row["reason"] == outcome.reason
    assert (
        database.execute(
            "SELECT COUNT(*) FROM events WHERE aggregate_id = ? "
            "AND event_type = 'candidate.publication_refused'",
            (row["publication_id"],),
        ).fetchone()[0]
        == 0
    )
    assert github.posts() == 0


@SHAPES
def test_the_recorded_pull_request_is_preferred_over_another_open_match(
    database: Database, shape: Shape
) -> None:
    """Two open matches at the head are ambiguous by state alone; the one
    ``candidate_pull_requests`` records as ours is chosen."""

    _successor_published(database, shape)
    github = HeadDiscovery(database, shape)
    github.lists((STRAY_PR, "open"), (SUCCESSOR_PR, "open"))

    outcome = _ensure_successor(database, github, shape)

    assert (outcome.state, outcome.pr_number) == ("reused", SUCCESSOR_PR)
    assert _row(database, shape, MOVED_SHA)["pr_number"] == SUCCESSOR_PR


@SHAPES
@pytest.mark.parametrize("merged", [False, True], ids=["two-open", "two-merged"])
def test_two_open_or_two_merged_matches_stay_ambiguous(
    database: Database, shape: Shape, merged: bool
) -> None:
    github = HeadDiscovery(database, shape)
    _attempted(database, github, shape)
    state = "closed" if merged else "open"
    github.lists((SUCCESSOR_PR, state), (STRAY_PR, state))
    github.reads_closed(SUCCESSOR_PR, merged=merged)
    github.reads_closed(STRAY_PR, merged=merged)

    outcome = _ensure_successor(database, github, shape)

    assert outcome.state == "pending"
    assert outcome.reason.startswith(
        f"more than one pull request has head {CANDIDATE_REF}@{MOVED_SHA}"
    )
    assert _row(database, shape, MOVED_SHA)["state"] == "attempted"
    assert github.posts() == 1


# -- explain names the supported command -------------------------------------


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    handle = Database.open(tmp_path / "publication.db")
    yield handle
    handle.close()


@pytest.fixture
def state(configured_repo: tuple[Path, Path]) -> Iterator[tuple[Path, Path]]:
    repo, state_dir = configured_repo
    handle = Database.open(state_dir / "state.db")
    handle.close()
    yield repo, state_dir


DEMO = Shape("demo", "owner/demo", "main")
STAMP = "2026-09-25T10:39:00+00:00"


def _seed_issue(
    database: Database,
    issue_id: str,
    candidate_sha: str,
    *,
    wake_state: str = "pending",
) -> str:
    event_id = f"event-{issue_id}"
    database.execute(
        "INSERT INTO admitted_issues(issue_id, project_key, priority, state, "
        "instruction_id, dependency_ready, overlap_risk, admitted_at, updated_at) "
        "VALUES (?, 'demo', 2, 'review', ?, 1, 0, ?, ?)",
        (issue_id, f"instr-{issue_id}", STAMP, STAMP),
    )
    database.execute(
        "INSERT INTO worktree_leases(lease_id, project_key, issue_id, repo_path, "
        "path, branch, remote, state, acquired_at, updated_at, "
        "submitted_candidate_sha) VALUES (?, 'demo', ?, '/repo', ?, ?, "
        "'origin', 'active', ?, ?, ?)",
        (
            LEASE_ID,
            issue_id,
            f"/wt/{issue_id}",
            CANDIDATE_REF,
            STAMP,
            STAMP,
            candidate_sha,
        ),
    )
    database.execute(
        "INSERT INTO wake_deliveries(project_key, event_id, status, issue_id, "
        "candidate_sha, base_sha, branch, manifest_path, manifest_digest, "
        "manifest_device, manifest_inode, manifest_size, manifest_mtime_ns, "
        "manifest_mode, state, attempts, created_at, updated_at) VALUES "
        "('demo', ?, 'CANDIDATE_READY', ?, ?, ?, ?, '/m.json', 'digest', 0, 0, "
        "0, 0, 0, ?, 0, ?, ?)",
        (
            event_id,
            issue_id,
            candidate_sha,
            "b" * 40,
            CANDIDATE_REF,
            wake_state,
            STAMP,
            STAMP,
        ),
    )
    return event_id


def _explain(state: tuple[Path, Path], capsys: Any, issue_id: str) -> dict[str, Any]:
    repo, state_dir = state
    code = main(
        [
            "--repo-root",
            str(repo),
            "--state-dir",
            str(state_dir),
            "explain",
            "issue",
            issue_id,
            "--json",
        ]
    )
    out, err = capsys.readouterr()
    assert code == 0, err
    return json.loads(out)


def test_explain_names_candidate_submit_after_a_refused_create(
    state: tuple[Path, Path], capsys: Any
) -> None:
    database = Database.open(state[1] / "state.db")
    try:
        _seed_issue(
            database, "DEMO-566", CANDIDATE_SHA, wake_state="publication_refused"
        )
        github = CreatingPort(database, DEMO)
        github.github_creates(_created_payload(DEMO, OWN_PR, MOVED_SHA))
        assert _ensure(_publisher(database, github), DEMO).state == "refused"
    finally:
        database.close()

    payload = _explain(state, capsys, "DEMO-566")

    nxt = payload["next"]
    assert nxt["stage"] == "blocked"
    assert nxt["code"] == "pull_request_publication_mismatch"
    assert f"#{OWN_PR}" in nxt["reason"] and "Harness-owned" in nxt["reason"]
    assert nxt["command"] == "hermes-orchestrator candidate submit DEMO-566"
    assert nxt["line"] == nxt["command"]
    [pr] = payload["pull_requests"]
    assert (pr["state"], pr["pr_number"]) == ("refused", OWN_PR)


def test_explain_names_closing_it_for_an_open_foreign_pull_request_at_head(
    state: tuple[Path, Path], capsys: Any
) -> None:
    """An OPEN foreign pull request follows the lease branch, so
    ``candidate-withdraw`` never removes it and the block returns on the
    next submit (critic follow-up to INFRA-566): the clear is closing it,
    not a Harness command, so ``explain`` offers none."""

    database = Database.open(state[1] / "state.db")
    try:
        _seed_issue(database, "DEMO-567", CANDIDATE_SHA)
        github = FakeGitHubPort(
            discover_result=make_discovered(
                number=OTHER_PR,
                head_sha=CANDIDATE_SHA,
                repository=DEMO.repository,
                head_repository=DEMO.repository,
                base_ref=DEMO.base_ref,
                author="ddong",
            )
        )
        waiting = _ensure(_publisher(database, github), DEMO)
        assert waiting.reason.startswith(FOREIGN_PULL_REQUEST_AT_HEAD)
    finally:
        database.close()

    nxt = _explain(state, capsys, "DEMO-567")["next"]

    assert nxt["stage"] == "blocked"
    assert nxt["code"] == FOREIGN_PULL_REQUEST_AT_HEAD
    assert f"#{OTHER_PR} (open, by ddong)" in nxt["reason"]
    assert nxt["command"] is None
    assert "Coordinator decision" in nxt["reason"]
    assert "gh pr close" in nxt["reason"]
    # No command means `.line` falls back to the generic prompt -- the
    # detail lives in `reason` (INFRA-566 critic follow-up deliberately
    # leaves `operator_action` unset here, so `_stuck_item()` never nulls
    # out the legitimate MERGED-case candidate-withdraw command).
    assert nxt["line"] == "no supported command; ask the Coordinator"
    assert FOREIGN_PULL_REQUEST_AT_HEAD in REFUSALS
    assert REFUSALS[FOREIGN_PULL_REQUEST_AT_HEAD].decider == "Coordinator"


def test_explain_names_candidate_withdraw_for_a_merged_foreign_pull_request_at_head(
    state: tuple[Path, Path], capsys: Any
) -> None:
    """A MERGED foreign pull request has nothing left to close, so
    ``candidate-withdraw`` is the clear (critic follow-up to INFRA-566)."""

    database = Database.open(state[1] / "state.db")
    try:
        event_id = _seed_issue(database, "DEMO-568", CANDIDATE_SHA)
        github = FakeGitHubPort(
            discover_result=make_discovered(
                number=OTHER_PR,
                head_sha=CANDIDATE_SHA,
                repository=DEMO.repository,
                head_repository=DEMO.repository,
                base_ref=DEMO.base_ref,
                author="ddong",
                state="closed",
                merged=True,
                merge_sha="c" * 40,
            )
        )
        waiting = _ensure(_publisher(database, github), DEMO)
        assert waiting.reason.startswith(FOREIGN_PULL_REQUEST_AT_HEAD)
    finally:
        database.close()

    nxt = _explain(state, capsys, "DEMO-568")["next"]

    assert nxt["stage"] == "blocked"
    assert nxt["code"] == FOREIGN_PULL_REQUEST_AT_HEAD
    assert f"#{OTHER_PR} (merged, by ddong)" in nxt["reason"]
    assert nxt["command"].startswith(
        "hermes-orchestrator review withdraw --project demo --issue DEMO-568 "
        f"--event {event_id} --sha {CANDIDATE_SHA} --lease {LEASE_ID} "
    )
    assert "MERGED" in nxt["command"]
