"""Verify per-candidate GitHub pull-request publication (INFRA-381 S2).

Every test drives :meth:`PullRequestPublisher.ensure`, the production
entry point ``codex_queue.py``'s ``deliver`` calls. The GitHub port and
the publication journal are both self-contained in-memory doubles
defined in this file; the journal double enforces the same state-machine
discipline as the real ``github.PullPublicationJournal`` (``complete``
and ``release`` only from ``'attempted'``, ``record_awaiting_integration_binding``
only from ``'pending'``) so a production code path that fences in the
wrong order fails loudly here, not only against the real database. A
custody resolution is injected as a plain callable per
:class:`~hermes_orchestrator.pull_request_publication.CustodyResolver`.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.github import (
    DiscoveredPull,
    GitHubError,
    GitHubMalformedPublicationResponse,
    GitHubTransportFailure,
    PublicationCustodyStale,
    PublicationInFlight,
    PullPublicationJournal,
    PullRequest,
    PullRequestAlreadyExists,
    PullRequestPublicationMismatch,
    PullRequestSummary,
)
from hermes_orchestrator.pull_request_publication import (
    ObservedCustody,
    PublicationOutcome,
    PullRequestPublisher,
    observe_custody_target,
)
from tests.pull_request_ownership_fixtures import every_pull_request_harness_opened

PROJECT = "acme/widgets"
REPOSITORY = "acme/widgets"
BASE_REF = "polysizer-refactor-2"
HEAD_REF = "candidate/eng-9"
HEAD_SHA = "a" * 40
OTHER_SHA = "b" * 40

REQUEST_TITLE = "Candidate eng-9"
REQUEST_BODY = "body"


def make_pull_request(**overrides: Any) -> PullRequest:
    arguments: dict[str, Any] = {
        "repository": REPOSITORY,
        "number": 101,
        "state": "open",
        "draft": False,
        "merged": False,
        "mergeable": None,
        "merge_commit_sha": None,
        "head_sha": HEAD_SHA,
        "head_ref": HEAD_REF,
        "head_repository": REPOSITORY,
        "base_ref": BASE_REF,
        "base_repository": REPOSITORY,
    }
    arguments.update(overrides)
    return PullRequest(**arguments)


def make_discovered(**overrides: Any) -> DiscoveredPull:
    arguments: dict[str, Any] = {
        "number": 101,
        "state": "open",
        "merged": False,
        "head_sha": HEAD_SHA,
        "merge_sha": None,
        "repository": REPOSITORY,
        "head_repository": REPOSITORY,
        "base_ref": BASE_REF,
    }
    arguments.update(overrides)
    return DiscoveredPull(**arguments)


def make_summary(**overrides: Any) -> PullRequestSummary:
    arguments: dict[str, Any] = {
        "repository": REPOSITORY,
        "number": 55,
        "state": "open",
        "draft": False,
        "head_sha": OTHER_SHA,
        "head_ref": "some/other-branch",
        "head_repository": REPOSITORY,
        "base_ref": BASE_REF,
        "base_repository": REPOSITORY,
    }
    arguments.update(overrides)
    return PullRequestSummary(**arguments)


@dataclass
class FakeGitHubPort:
    """Recording, single-shot-error double for the GitHub read/write port.

    ``*_error`` fields are consumed (raised once, then cleared) so a test
    can script "this call fails, the next one succeeds" without a queue.
    ``create_hook``, when set, runs before ``create_pull_request`` returns.
    """

    discover_result: DiscoveredPull | None = None
    discover_error: Exception | None = None
    open_pulls: tuple[PullRequestSummary, ...] = ()
    list_error: Exception | None = None
    create_result: PullRequest | None = None
    create_error: Exception | None = None
    create_hook: Any = None

    discover_calls: list[tuple[str, str, str]] = field(default_factory=list)
    list_calls: list[tuple[str, str]] = field(default_factory=list)
    create_calls: list[dict[str, Any]] = field(default_factory=list)

    def discover_pull_request(
        self,
        repository: str,
        *,
        branch: str,
        head_sha: str,
        prefer: Any = None,
    ) -> DiscoveredPull | None:
        self.discover_calls.append((repository, branch, head_sha))
        if self.discover_error is not None:
            error, self.discover_error = self.discover_error, None
            raise error
        return self.discover_result

    def list_open_pulls(
        self, repository: str, *, base: str
    ) -> tuple[PullRequestSummary, ...]:
        self.list_calls.append((repository, base))
        if self.list_error is not None:
            error, self.list_error = self.list_error, None
            raise error
        return self.open_pulls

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
        if self.create_hook is not None:
            hook, self.create_hook = self.create_hook, None
            hook()
        if self.create_error is not None:
            error, self.create_error = self.create_error, None
            raise error
        assert self.create_result is not None
        return self.create_result


@dataclass
class _Row:
    publication_id: str
    # pending | attempted | published | awaiting_integration_binding | refused
    state: str
    token: str | None = None
    pr_number: int | None = None
    reason: str | None = None
    custody_kind: str | None = None
    custody_table: str | None = None
    custody_pr_number: int | None = None
    custody_designation_revision: int | None = None
    custody_repository: str | None = None
    custody_branch: str | None = None
    custody_tracked_head: str | None = None
    custody_id: str | None = None


@dataclass(frozen=True)
class _Claim:
    publication: Any
    token: str | None


@dataclass
class FakePublicationJournal:
    """In-memory double for ``github.PullPublicationJournal`` (S1).

    Keyed by the exact candidate identity
    ``(project_key, repository, head_ref, head_sha, base_ref)`` (INFRA-381
    P5), matching the real table's unique key. ``claim`` raises
    :class:`PublicationInFlight` only for a still-``'pending'`` row whose
    lease is already held by another live claim (the real race window);
    a row already ``'attempted'``, ``'published'``,
    ``'awaiting_integration_binding'`` or ``'refused'`` is instead
    returned for adoption/reconciliation with ``token=None``, exactly
    like the real journal.

    ``raise_custody_stale``, when set, makes the NEXT
    ``record_awaiting_integration_binding`` call raise
    :class:`PublicationCustodyStale` (INFRA-381 P3) instead of writing --
    simulating a real journal's own compare-and-set losing to a
    concurrent custody transition, without a real database.
    """

    rows: dict[tuple[str, str, str, str, str], _Row] = field(default_factory=dict)
    _next_id: int = 0
    raise_custody_stale: bool = False

    claim_calls: list[dict[str, Any]] = field(default_factory=list)
    mark_attempted_calls: list[tuple[str, str | None]] = field(default_factory=list)
    complete_calls: list[dict[str, Any]] = field(default_factory=list)
    release_calls: list[dict[str, Any]] = field(default_factory=list)
    refuse_calls: list[dict[str, Any]] = field(default_factory=list)
    refuse_published_calls: list[dict[str, Any]] = field(default_factory=list)
    awaiting_calls: list[dict[str, Any]] = field(default_factory=list)

    def _new_id(self) -> str:
        self._next_id += 1
        return f"pub-{self._next_id}"

    def _new_token(self, publication_id: str) -> str:
        self._next_id += 1
        return f"token-{publication_id}-{self._next_id}"

    def _view(self, row: _Row) -> Any:
        return SimpleNamespace(
            publication_id=row.publication_id,
            state=row.state,
            pr_number=row.pr_number,
            reason=row.reason,
            claim_token=row.token,
        )

    def seed_published(
        self,
        project_key: str,
        repository: str,
        head_ref: str,
        head_sha: str,
        *,
        pr_number: int,
        base_ref: str = BASE_REF,
    ) -> None:
        publication_id = self._new_id()
        key = (project_key, repository, head_ref, head_sha, base_ref)
        self.rows[key] = _Row(
            publication_id=publication_id,
            state="published",
            token=None,
            pr_number=pr_number,
        )

    def claim(
        self,
        project_key: str,
        repository: str,
        head_ref: str,
        head_sha: str,
        *,
        base_ref: str,
        first_event_id: str,
        request: dict[str, Any],
    ) -> _Claim:
        self.claim_calls.append(
            {
                "project_key": project_key,
                "repository": repository,
                "head_ref": head_ref,
                "head_sha": head_sha,
                "base_ref": base_ref,
                "first_event_id": first_event_id,
                "request": request,
            }
        )
        key = (project_key, repository, head_ref, head_sha, base_ref)
        row = self.rows.get(key)
        if row is None:
            row = _Row(publication_id=self._new_id(), state="pending", token=None)
            self.rows[key] = row
        terminal_states = (
            "published",
            "awaiting_integration_binding",
            "refused",
            "attempted",
        )
        if row.state in terminal_states:
            return _Claim(publication=self._view(row), token=None)
        # row.state == "pending"
        if row.token is not None:
            raise PublicationInFlight(
                f"publication for {key!r} is already claimed"
            )
        row.token = self._new_token(row.publication_id)
        return _Claim(publication=self._view(row), token=row.token)

    def _row_by_id(self, publication_id: str) -> _Row:
        for row in self.rows.values():
            if row.publication_id == publication_id:
                return row
        raise AssertionError(f"unknown publication id {publication_id!r}")

    def mark_attempted(self, publication_id: str, *, token: str | None) -> None:
        self.mark_attempted_calls.append((publication_id, token))
        row = self._row_by_id(publication_id)
        assert row.state == "pending", (
            f"mark_attempted from non-pending state {row.state!r}"
        )
        assert row.token == token, "mark_attempted with a stale/foreign token"
        row.state = "attempted"

    def complete(
        self,
        publication_id: str,
        *,
        token: str | None,
        pr_number: int,
        response: dict[str, Any],
    ) -> Any:
        self.complete_calls.append(
            {
                "publication_id": publication_id,
                "token": token,
                "pr_number": pr_number,
                "response": response,
            }
        )
        row = self._row_by_id(publication_id)
        assert row.state == "attempted", (
            f"complete from non-attempted state {row.state!r}"
        )
        assert row.token == token, "complete with a stale/foreign token"
        row.state = "published"
        row.pr_number = pr_number
        row.reason = None
        row.token = None
        return self._view(row)

    def release(self, publication_id: str, *, token: str | None, reason: str) -> None:
        self.release_calls.append(
            {"publication_id": publication_id, "token": token, "reason": reason}
        )
        row = self._row_by_id(publication_id)
        assert row.state == "attempted", (
            f"release from non-attempted state {row.state!r}"
        )
        assert row.token == token, "release with a stale/foreign token"
        row.state = "pending"
        row.reason = reason
        row.token = None

    def refuse(
        self,
        publication_id: str,
        *,
        token: str | None,
        reason: str,
        response: dict[str, Any] | None = None,
    ) -> Any:
        self.refuse_calls.append(
            {
                "publication_id": publication_id,
                "token": token,
                "reason": reason,
                "response": response,
            }
        )
        row = self._row_by_id(publication_id)
        assert row.state == "attempted", (
            f"refuse from non-attempted state {row.state!r}"
        )
        assert row.token == token, "refuse with a stale/foreign token"
        row.state = "refused"
        row.reason = reason
        row.token = None
        return self._view(row)

    def refuse_published(
        self,
        publication_id: str,
        *,
        project_key: str,
        repository: str,
        head_ref: str,
        head_sha: str,
        base_ref: str,
        pr_number: int,
        reason: str,
    ) -> Any:
        """The exact-row compare-and-set of the real journal (INFRA-381
        correction af0d84c0 packet 2): only a still-'published' row under
        exactly this identity and recorded pull number transitions."""

        self.refuse_published_calls.append(
            {
                "publication_id": publication_id,
                "project_key": project_key,
                "repository": repository,
                "head_ref": head_ref,
                "head_sha": head_sha,
                "base_ref": base_ref,
                "pr_number": pr_number,
                "reason": reason,
            }
        )
        key = (project_key, repository, head_ref, head_sha, base_ref)
        row = self.rows.get(key)
        if (
            row is None
            or row.publication_id != publication_id
            or row.state != "published"
            or row.pr_number != pr_number
        ):
            raise GitHubError(
                "published row changed under replay: a competing transition "
                "already moved it"
            )
        row.state = "refused"
        row.reason = reason
        row.pr_number = None
        return self._view(row)

    def record_awaiting_integration_binding(
        self,
        publication_id: str,
        *,
        token: str | None,
        reason: str,
        custody_table: str,
        custody_pr_number: int,
        custody_repository: str,
        custody_designation_revision: int,
        custody_branch: str,
        custody_head_sha: str,
        custody_id: str | None,
    ) -> Any:
        self.awaiting_calls.append(
            {
                "publication_id": publication_id,
                "token": token,
                "reason": reason,
                "custody_table": custody_table,
                "custody_pr_number": custody_pr_number,
                "custody_repository": custody_repository,
                "custody_designation_revision": custody_designation_revision,
                "custody_branch": custody_branch,
                "custody_head_sha": custody_head_sha,
                "custody_id": custody_id,
            }
        )
        kinds = {"aggregate_pull_requests": "aggregate", "ci_repair_custody": "repair"}
        assert custody_table in kinds, f"unknown custody table {custody_table!r}"
        if custody_table == "ci_repair_custody":
            assert custody_id is not None, "repair binding without custody_id"
        else:
            assert custody_id is None, "aggregate binding with a custody_id"
        row = self._row_by_id(publication_id)
        # Token ownership is established BEFORE custody drift is classified
        # (packet 3), exactly like the real journal.
        assert row.state == "pending", (
            f"awaiting-binding from non-pending state {row.state!r}"
        )
        assert row.token == token, "awaiting-binding with a stale/foreign token"
        if self.raise_custody_stale:
            self.raise_custody_stale = False
            raise PublicationCustodyStale(
                "custody binding is no longer the live accepting designation"
            )
        row.state = "awaiting_integration_binding"
        row.reason = reason
        row.custody_kind = kinds[custody_table]
        row.custody_table = custody_table
        row.custody_pr_number = custody_pr_number
        row.custody_repository = custody_repository
        row.custody_designation_revision = custody_designation_revision
        row.custody_branch = custody_branch
        row.custody_tracked_head = custody_head_sha
        row.custody_id = custody_id
        row.token = None
        return self._view(row)

    def get(self, publication_id: str) -> Any:
        for row in self.rows.values():
            if row.publication_id == publication_id:
                return self._view(row)
        return None

    def get_by_identity(
        self,
        project_key: str,
        repository: str,
        head_ref: str,
        head_sha: str,
        base_ref: str,
    ) -> Any:
        row = self.rows.get((project_key, repository, head_ref, head_sha, base_ref))
        return None if row is None else self._view(row)


def deny_custody(_project_key: str, **_: Any) -> None:
    return None


def make_publisher(
    github: FakeGitHubPort,
    journal: FakePublicationJournal,
    custody: Any = deny_custody,
) -> PullRequestPublisher:
    return PullRequestPublisher(
        github=github, journal=journal, custody_resolver=custody,
        harness_opened=every_pull_request_harness_opened,
    )


def make_request() -> dict[str, Any]:
    return {
        "head_ref": HEAD_REF,
        "base_ref": BASE_REF,
        "head_sha": HEAD_SHA,
        "title": REQUEST_TITLE,
        "body": REQUEST_BODY,
    }


def ensure(
    publisher: PullRequestPublisher, *, event: str = "evt-1"
) -> PublicationOutcome:
    return publisher.ensure(
        PROJECT,
        repository=REPOSITORY,
        head_ref=HEAD_REF,
        head_sha=HEAD_SHA,
        base_ref=BASE_REF,
        first_event_id=event,
        title=REQUEST_TITLE,
        body=REQUEST_BODY,
    )


# --- Normal success --------------------------------------------------------


def test_missing_pull_request_creates_and_publishes() -> None:
    github = FakeGitHubPort(create_result=make_pull_request(number=202))
    journal = FakePublicationJournal()
    publisher = make_publisher(github, journal)

    outcome = ensure(publisher)

    assert outcome == PublicationOutcome(
        state="published",
        pr_number=202,
        reason=None,
        publication_id=outcome.publication_id,
    )
    assert len(github.create_calls) == 1
    assert github.create_calls[0] == {
        "repository": REPOSITORY,
        "head_ref": HEAD_REF,
        "base_ref": BASE_REF,
        "head_sha": HEAD_SHA,
        "title": REQUEST_TITLE,
        "body": REQUEST_BODY,
    }
    assert len(journal.mark_attempted_calls) == 1
    assert journal.complete_calls == [
        {
            "publication_id": outcome.publication_id,
            "token": journal.mark_attempted_calls[0][1],
            "pr_number": 202,
            "response": {
                "number": 202,
                "head_sha": HEAD_SHA,
                "base_ref": BASE_REF,
            },
        }
    ]
    assert journal.release_calls == []


def test_matching_pull_request_is_reused_with_zero_creates() -> None:
    github = FakeGitHubPort(discover_result=make_discovered(number=77))
    journal = FakePublicationJournal()
    publisher = make_publisher(github, journal)

    outcome = ensure(publisher)

    assert outcome.state == "reused"
    assert outcome.pr_number == 77
    assert outcome.reason is None
    assert github.create_calls == []
    # Discovery-adopt fences (mark_attempted) before completing, since
    # `complete` requires the row to already be 'attempted'.
    assert len(journal.mark_attempted_calls) == 1
    assert len(journal.complete_calls) == 1
    completed = journal.complete_calls[0]
    assert completed["publication_id"] == outcome.publication_id
    assert isinstance(completed["token"], str) and completed["token"]
    assert completed["pr_number"] == 77
    assert completed["response"] == {
        "adopted": True,
        "number": 77,
        "head_sha": HEAD_SHA,
        "base_ref": BASE_REF,
        "merged": False,
    }


# --- Stale / conflicting identity ------------------------------------------


def test_head_mismatch_is_released_pending_with_zero_creates() -> None:
    """INFRA-381 correction af0d84c0 packet 2: a list-derived head
    mismatch is retryable -- the journal only ever ``release``s it -- so
    the outcome is ``pending`` (the row's own durable disposition), never
    an overloaded ``refused`` label the caller would have to re-read the
    journal to disambiguate."""

    github = FakeGitHubPort(
        discover_result=None,
        open_pulls=(make_summary(head_ref=HEAD_REF, head_sha=OTHER_SHA, number=9),),
    )
    journal = FakePublicationJournal()
    publisher = make_publisher(github, journal)

    outcome = ensure(publisher)

    assert outcome.state == "pending"
    assert outcome.reason == "pull_request_head_mismatch"
    assert outcome.pr_number is None
    assert github.create_calls == []
    assert journal.refuse_calls == []
    assert len(journal.release_calls) == 1
    released = journal.release_calls[0]
    assert released["publication_id"] == outcome.publication_id
    assert isinstance(released["token"], str) and released["token"]
    assert released["reason"] == "pull_request_head_mismatch"
    row = journal.rows[(PROJECT, REPOSITORY, HEAD_REF, HEAD_SHA, BASE_REF)]
    assert row.state == "pending"


def test_own_branch_summary_with_the_exact_head_sha_is_never_a_mismatch() -> None:
    """INFRA-381 F4: a list-summary entry for this exact head SHA can
    only be the candidate's own pull request (discovery above already
    ruled out an adoptable exact match with a stricter same-repository,
    no-fork check) -- never a genuine mismatch."""

    github = FakeGitHubPort(
        discover_result=None,
        open_pulls=(make_summary(head_ref=HEAD_REF, head_sha=HEAD_SHA, number=55),),
        create_result=make_pull_request(number=606),
    )
    journal = FakePublicationJournal()
    publisher = make_publisher(github, journal)

    outcome = ensure(publisher)

    assert outcome.state == "published"
    assert outcome.pr_number == 606
    assert len(github.create_calls) == 1


def test_base_mismatch_refuses_with_zero_creates() -> None:
    github = FakeGitHubPort(
        discover_result=make_discovered(number=8, base_ref="some-other-base")
    )
    journal = FakePublicationJournal()
    publisher = make_publisher(github, journal)

    outcome = ensure(publisher)

    assert outcome.state == "refused"
    assert outcome.reason == "pull_request_base_mismatch"
    assert outcome.pr_number is None
    assert github.create_calls == []
    # INFRA-381 F4: a discovery-proven base mismatch is durably
    # 'refused' (never a retryable 'pending' release).
    assert journal.release_calls == []
    assert len(journal.refuse_calls) == 1
    assert journal.refuse_calls[0]["reason"] == "pull_request_base_mismatch"


def test_already_published_row_whose_pull_request_closed_is_durably_refused() -> (
    None
):
    """INFRA-381 correction af0d84c0 packet 2: published replay of a
    closed-unmerged exact-head pull is refused DURABLY through the
    exact-row ``refuse_published`` compare-and-set (identity + recorded
    pull number), so the row, ``status()`` and the outcome agree; the
    next replay adopts the refused row with zero GitHub reads."""

    github = FakeGitHubPort(
        discover_result=make_discovered(state="closed", merged=False)
    )
    journal = FakePublicationJournal()
    journal.seed_published(PROJECT, REPOSITORY, HEAD_REF, HEAD_SHA, pr_number=101)
    publisher = make_publisher(github, journal)

    outcome = ensure(publisher)

    assert outcome.state == "refused"
    assert outcome.reason == "pull_request_closed"
    assert outcome.pr_number is None
    assert github.create_calls == []
    assert journal.refuse_published_calls == [
        {
            "publication_id": outcome.publication_id,
            "project_key": PROJECT,
            "repository": REPOSITORY,
            "head_ref": HEAD_REF,
            "head_sha": HEAD_SHA,
            "base_ref": BASE_REF,
            "pr_number": 101,
            "reason": "pull_request_closed",
        }
    ]
    row = journal.rows[(PROJECT, REPOSITORY, HEAD_REF, HEAD_SHA, BASE_REF)]
    assert row.state == "refused"
    assert row.reason == "pull_request_closed"
    status = publisher.status(
        PROJECT, repository=REPOSITORY, head_ref=HEAD_REF, head_sha=HEAD_SHA,
        base_ref=BASE_REF,
    )
    assert status == outcome

    discover_calls = len(github.discover_calls)
    replay = ensure(publisher, event="evt-2")
    assert replay == outcome
    assert len(github.discover_calls) == discover_calls
    assert len(journal.refuse_published_calls) == 1


def test_published_row_whose_head_moved_off_every_pull_is_pending_not_refused() -> (
    None
):
    """A discovery MISS on a published row (the branch was force-pushed,
    so no pull request at it carries this head any more) is list-derived
    and possibly transient -- ``pending``/``pull_request_head_moved``
    with zero writes, never a terminal refusal."""

    github = FakeGitHubPort(discover_result=None)
    journal = FakePublicationJournal()
    journal.seed_published(PROJECT, REPOSITORY, HEAD_REF, HEAD_SHA, pr_number=101)
    publisher = make_publisher(github, journal)

    outcome = ensure(publisher)

    assert outcome.state == "pending"
    assert outcome.reason == "pull_request_head_moved"
    assert journal.refuse_published_calls == []
    assert journal.refuse_calls == []
    row = journal.rows[(PROJECT, REPOSITORY, HEAD_REF, HEAD_SHA, BASE_REF)]
    assert row.state == "published"
    assert row.pr_number == 101


def test_already_published_row_still_open_is_reused() -> None:
    github = FakeGitHubPort(discover_result=make_discovered(number=101))
    journal = FakePublicationJournal()
    journal.seed_published(PROJECT, REPOSITORY, HEAD_REF, HEAD_SHA, pr_number=101)
    publisher = make_publisher(github, journal)

    outcome = ensure(publisher)

    assert outcome.state == "reused"
    assert outcome.pr_number == 101
    assert github.create_calls == []


# --- INFRA-381 P2: one shared eligibility predicate -------------------------


def test_merged_exact_head_pull_is_reused_via_fresh_discovery() -> None:
    """A merged exact-head pull satisfies publication exactly like an open
    one -- the existing external-integration reconciliation
    (``merger_turns.py``) then runs from the recorded pr_number."""

    github = FakeGitHubPort(
        discover_result=make_discovered(number=77, state="closed", merged=True)
    )
    journal = FakePublicationJournal()
    publisher = make_publisher(github, journal)

    outcome = ensure(publisher)

    assert outcome.state == "reused"
    assert outcome.pr_number == 77
    assert outcome.reason is None
    assert github.create_calls == []
    assert journal.complete_calls[0]["response"]["merged"] is True


def test_foreign_head_repository_at_exact_head_is_refused_never_completed() -> None:
    """P2: ``_resolve_discovered`` must check ``discovered.repository``/
    ``discovered.head_repository`` -- a fork reused/completed here would
    let a foreign pull satisfy this candidate's own publication."""

    github = FakeGitHubPort(
        discover_result=make_discovered(number=88, head_repository="fork/widgets")
    )
    journal = FakePublicationJournal()
    publisher = make_publisher(github, journal)

    outcome = ensure(publisher)

    assert outcome.state == "refused"
    assert outcome.reason == "pull_request_foreign_repository"
    assert outcome.pr_number is None
    assert journal.complete_calls == []
    assert len(journal.refuse_calls) == 1
    assert journal.refuse_calls[0]["reason"] == "pull_request_foreign_repository"


def test_already_published_row_whose_pull_merged_is_reused_on_replay() -> None:
    """P2: published replay accepts a merged exact-head pull, not only an
    open one -- the row is never falsely refused once its own pull request
    has since merged."""

    github = FakeGitHubPort(
        discover_result=make_discovered(number=101, state="closed", merged=True)
    )
    journal = FakePublicationJournal()
    journal.seed_published(PROJECT, REPOSITORY, HEAD_REF, HEAD_SHA, pr_number=101)
    publisher = make_publisher(github, journal)

    outcome = ensure(publisher)

    assert outcome.state == "reused"
    assert outcome.pr_number == 101
    assert outcome.reason is None


def test_already_published_row_now_a_foreign_fork_is_refused_on_replay() -> None:
    github = FakeGitHubPort(
        discover_result=make_discovered(number=101, repository="fork/widgets")
    )
    journal = FakePublicationJournal()
    journal.seed_published(PROJECT, REPOSITORY, HEAD_REF, HEAD_SHA, pr_number=101)
    publisher = make_publisher(github, journal)

    outcome = ensure(publisher)

    assert outcome.state == "refused"
    assert outcome.reason == "pull_request_foreign_repository"
    assert len(journal.refuse_published_calls) == 1
    row = journal.rows[(PROJECT, REPOSITORY, HEAD_REF, HEAD_SHA, BASE_REF)]
    assert row.state == "refused"


def test_create_422_adoption_of_a_merged_pull_is_reused() -> None:
    """P2: the create-422 adoption path applies the SAME eligibility
    predicate -- a merged pull discovered after the 422 is satisfied, not
    only an open one."""

    github = FakeGitHubPort(
        create_error=PullRequestAlreadyExists("422 pull request already exists"),
    )
    journal = FakePublicationJournal()
    publisher = make_publisher(github, journal)

    def create_then_discover() -> None:
        github.discover_result = make_discovered(
            number=909, state="closed", merged=True
        )

    github.create_hook = create_then_discover

    outcome = ensure(publisher)

    assert outcome.state == "reused"
    assert outcome.pr_number == 909


def test_create_422_adoption_of_a_foreign_fork_is_refused() -> None:
    github = FakeGitHubPort(
        create_error=PullRequestAlreadyExists("422 pull request already exists"),
    )
    journal = FakePublicationJournal()
    publisher = make_publisher(github, journal)

    def create_then_discover() -> None:
        github.discover_result = make_discovered(
            number=910, head_repository="fork/widgets"
        )

    github.create_hook = create_then_discover

    outcome = ensure(publisher)

    assert outcome.state == "refused"
    assert outcome.reason == "pull_request_foreign_repository"


# --- Interrupted external action -------------------------------------------


def test_lost_create_response_then_replay_adopts_with_exactly_one_create() -> None:
    github = FakeGitHubPort(create_error=GitHubError("timeout talking to GitHub"))
    journal = FakePublicationJournal()
    publisher = make_publisher(github, journal)

    first = ensure(publisher, event="evt-1")
    assert first.state == "pending"
    assert first.reason == "timeout talking to GitHub"
    assert len(github.create_calls) == 1

    # GitHub actually created the pull request despite the lost
    # response; the next delivery must discover and adopt it, never
    # send a second POST.
    github.discover_result = make_discovered(number=303)
    second = ensure(publisher, event="evt-2")

    assert second.state == "reused"
    assert second.pr_number == 303
    assert second.publication_id == first.publication_id
    assert len(github.create_calls) == 1


def test_restart_between_attempt_and_completion_is_reconciled_by_discovery() -> None:
    """A process that crashed right after ``mark_attempted`` (never even
    calling ``release``) leaves the row 'attempted' forever until a fresh
    claim() call reconciles it -- exactly the durable-restart case, here
    driven directly against the journal instead of through a transport
    error.
    """

    github = FakeGitHubPort(discover_result=None)
    journal = FakePublicationJournal()
    publisher = make_publisher(github, journal)

    claim = journal.claim(
        PROJECT,
        REPOSITORY,
        HEAD_REF,
        HEAD_SHA,
        base_ref=BASE_REF,
        first_event_id="evt-0",
        request=make_request(),
    )
    journal.mark_attempted(claim.publication.publication_id, token=claim.token)
    # The process is lost here -- no complete()/release() ever runs.

    github.discover_result = make_discovered(number=909)
    outcome = ensure(publisher, event="evt-1")

    assert outcome.state == "reused"
    assert outcome.pr_number == 909
    assert outcome.publication_id == claim.publication.publication_id
    assert github.create_calls == []
    assert journal.complete_calls[0]["token"] == claim.token


def test_github_unavailable_is_pending_then_replay_retries() -> None:
    github = FakeGitHubPort(discover_error=GitHubError("network unreachable"))
    journal = FakePublicationJournal()
    publisher = make_publisher(github, journal)

    first = ensure(publisher, event="evt-1")
    assert first.state == "pending"
    assert first.reason == "network unreachable"
    assert github.create_calls == []

    github.create_result = make_pull_request(number=404)
    second = ensure(publisher, event="evt-2")

    assert second.state == "published"
    assert second.pr_number == 404
    assert len(github.create_calls) == 1


# --- Competing mutation ------------------------------------------------------


def test_concurrent_claim_is_refused_with_publication_claimed() -> None:
    github = FakeGitHubPort(create_result=make_pull_request(number=505))
    journal = FakePublicationJournal()
    publisher = make_publisher(github, journal)

    # Simulate another live attempt already holding the pending claim for
    # this exact candidate identity -- the real race window at claim().
    held = journal.claim(
        PROJECT,
        REPOSITORY,
        HEAD_REF,
        HEAD_SHA,
        base_ref=BASE_REF,
        first_event_id="evt-0",
        request=make_request(),
    )
    assert held.token is not None

    outcome = ensure(publisher, event="evt-1")

    assert outcome.state == "pending"
    assert outcome.reason == "publication_claimed"
    assert outcome.publication_id is None
    assert github.create_calls == []


def test_reclaimer_completing_mid_create_yields_publication_claim_lost(
    tmp_path: Path,
) -> None:
    """INFRA-381 F5: a journal compare-and-set loss on ``complete`` (a
    reclaimer -- reconciling from this row's own retained claim token,
    exactly as a genuine crash-recovery caller would -- completes the
    row WHILE this caller's own create call is still in flight) is
    caught by ``ensure`` and reported ``pending``/``publication_claim_lost``,
    never an unhandled crash. Exactly one POST happens in total; the
    reclaimer's own completion is the durable truth that survives."""

    from hermes_orchestrator.db import Database
    from hermes_orchestrator.github import PullPublicationJournal

    database = Database.open(tmp_path / "state.db")
    try:
        journal = PullPublicationJournal(database)
        github = FakeGitHubPort(create_result=make_pull_request(number=202))
        publisher = PullRequestPublisher(
            github=github, journal=journal, custody_resolver=deny_custody,
            harness_opened=every_pull_request_harness_opened,
        )

        def reclaim_mid_create() -> None:
            row = journal.get_by_identity(
                PROJECT, REPOSITORY, HEAD_REF, HEAD_SHA, BASE_REF
            )
            assert row is not None
            assert row.state == "attempted"
            journal.complete(
                row.publication_id,
                token=row.claim_token,
                pr_number=999,
                response={"number": 999},
            )

        github.create_hook = reclaim_mid_create

        outcome = ensure(publisher)

        assert outcome.state == "pending"
        assert outcome.reason == "publication_claim_lost"
        assert len(github.create_calls) == 1

        survivor = journal.get_by_identity(
            PROJECT, REPOSITORY, HEAD_REF, HEAD_SHA, BASE_REF
        )
        assert survivor is not None
        assert survivor.state == "published"
        assert survivor.pr_number == 999
    finally:
        database.close()


def test_resubmission_with_a_new_event_id_after_transient_failure_publishes_once(
    tmp_path: Path,
) -> None:
    """INFRA-381 F1 regression: a transient GitHub failure followed by an
    ordinary resubmission -- a fresh event id, hence a DIFFERENT pull
    request body (``codex_queue.publication_content`` embeds the event
    id) -- must still proceed to exactly one create. Before the fix,
    the journal's request-identity comparison included title/body, so
    this resubmission raised an uncaught ``GitHubError`` and a re-run
    ``candidate submit`` exited 1 forever for this head."""

    from hermes_orchestrator.db import Database
    from hermes_orchestrator.github import PullPublicationJournal

    database = Database.open(tmp_path / "state.db")
    try:
        journal = PullPublicationJournal(database)
        github = FakeGitHubPort(list_error=GitHubError("503 GitHub unavailable"))
        publisher = PullRequestPublisher(
            github=github, journal=journal, custody_resolver=deny_custody,
            harness_opened=every_pull_request_harness_opened,
        )

        first = publisher.ensure(
            PROJECT,
            repository=REPOSITORY,
            head_ref=HEAD_REF,
            head_sha=HEAD_SHA,
            base_ref=BASE_REF,
            first_event_id="evt-1",
            title="ENG-9: candidate abc123",
            body="event: evt-1\ncandidate: abc123\n",
        )
        assert first.state == "pending"
        assert github.create_calls == []

        github.list_error = None
        github.create_result = make_pull_request(number=303)
        second = publisher.ensure(
            PROJECT,
            repository=REPOSITORY,
            head_ref=HEAD_REF,
            head_sha=HEAD_SHA,
            base_ref=BASE_REF,
            first_event_id="evt-2",
            title="ENG-9: candidate abc123",
            body="event: evt-2\ncandidate: abc123\n",
        )
        assert second.state == "published"
        assert second.pr_number == 303
        assert len(github.create_calls) == 1
    finally:
        database.close()


# --- Aggregate / occupied modes ---------------------------------------------


def test_aggregate_mode_awaits_integration_binding_with_zero_creates() -> None:
    github = FakeGitHubPort(
        discover_result=None,
        open_pulls=(make_summary(number=99, head_ref="polysizer/aggregate"),),
    )
    journal = FakePublicationJournal()

    def custody(project_key: str, *, repository: str, pr_number: int) -> Any:
        assert project_key == PROJECT
        assert repository == REPOSITORY
        assert pr_number == 99
        return ObservedCustody(
            kind="aggregate",
            pr_number=99,
            table="aggregate_pull_requests",
            designation_revision=3,
            repository=REPOSITORY,
            branch="polysizer/aggregate",
            head_sha=OTHER_SHA,
            custody_id=None,
        )

    publisher = make_publisher(github, journal, custody)

    outcome = ensure(publisher)

    assert outcome.state == "awaiting_integration_binding"
    assert outcome.pr_number is None
    assert outcome.reason is None
    assert github.create_calls == []
    # No fencing: record_awaiting_integration_binding requires 'pending'.
    assert journal.mark_attempted_calls == []
    assert len(journal.awaiting_calls) == 1
    awaited = journal.awaiting_calls[0]
    assert awaited["publication_id"] == outcome.publication_id
    assert isinstance(awaited["token"], str) and awaited["token"]
    assert awaited["reason"] == "stack_member_of_aggregate_pr_99"
    # INFRA-381 P3 / correction af0d84c0 packet 3: the EXACT observed
    # custody attempt is passed through for the journal's own
    # compare-and-set, on the SAME write boundary as the state
    # transition -- never trusted from a stale earlier read; ``kind`` is
    # derived there from the whitelisted table, never sent separately.
    assert awaited["custody_table"] == "aggregate_pull_requests"
    assert awaited["custody_pr_number"] == 99
    assert awaited["custody_repository"] == REPOSITORY
    assert awaited["custody_designation_revision"] == 3
    assert awaited["custody_branch"] == "polysizer/aggregate"
    assert awaited["custody_head_sha"] == OTHER_SHA
    assert awaited["custody_id"] is None
    row = journal.rows[(PROJECT, REPOSITORY, HEAD_REF, HEAD_SHA, BASE_REF)]
    assert row.custody_kind == "aggregate"


def test_aggregate_mode_custody_race_lost_reports_pending_with_zero_stale_state() -> (
    None
):
    """INFRA-381 P3: the custody row observed as live moved on (released,
    re-designated, finalized, abandoned, or replaced) by the time the
    journal's own compare-and-set ran -- the publisher must never report
    a false terminal stack membership; the row is left exactly as found
    (still 'pending', live token), so the next delivery re-decides the
    whole mode from scratch."""

    github = FakeGitHubPort(
        discover_result=None,
        open_pulls=(make_summary(number=99, head_ref="polysizer/aggregate"),),
    )
    journal = FakePublicationJournal(raise_custody_stale=True)

    def custody(project_key: str, *, repository: str, pr_number: int) -> Any:
        return ObservedCustody(
            kind="aggregate",
            pr_number=99,
            table="aggregate_pull_requests",
            designation_revision=1,
            repository=REPOSITORY,
            branch="polysizer/aggregate",
            head_sha=OTHER_SHA,
            custody_id=None,
        )

    publisher = make_publisher(github, journal, custody)

    outcome = ensure(publisher)

    assert outcome.state == "pending"
    assert outcome.reason == "custody_binding_no_longer_live"
    assert github.create_calls == []
    row = journal.rows[(PROJECT, REPOSITORY, HEAD_REF, HEAD_SHA, BASE_REF)]
    assert row.state == "pending"
    assert row.custody_kind is None


def test_unrelated_open_pull_request_is_pending_then_creates_once_closed() -> None:
    github = FakeGitHubPort(
        discover_result=None,
        open_pulls=(make_summary(number=42, head_ref="someone/else"),),
    )
    journal = FakePublicationJournal()
    publisher = make_publisher(github, journal)

    first = ensure(publisher, event="evt-1")
    assert first.state == "pending"
    assert first.reason == "open_pull_request_occupied"
    assert github.create_calls == []

    # The unrelated pull request closed; the next delivery finds the
    # base clear and creates.
    github.open_pulls = ()
    github.create_result = make_pull_request(number=606)
    second = ensure(publisher, event="evt-2")

    assert second.state == "published"
    assert second.pr_number == 606
    assert len(github.create_calls) == 1


# --- Refusal on a mismatched created response -------------------------------


def test_the_occupied_answer_names_every_local_head_and_never_a_fork() -> None:
    """INFRA-447 correction: publication names the occupant by head ref AND
    head sha, names EVERY open other-branch pull (GitHub list order is not
    "the occupant" -- the single-slot rule is enforced by this very check,
    so a hand-opened pull can sit beside a Harness one), and never names a
    pull request whose head lives in a FORK: a fork's ref and sha are facts
    about another repository and prove nothing about which local candidate
    owns the slot.
    """

    github = FakeGitHubPort(
        discover_result=None,
        open_pulls=(
            make_summary(number=777, head_ref="by/hand", head_sha="c" * 40),
            make_summary(number=501, head_ref="feature/eng-21", head_sha="d" * 40),
            make_summary(
                number=808,
                head_ref="feature/eng-99",
                head_sha="e" * 40,
                head_repository="forker/widgets",
            ),
        ),
    )
    journal = FakePublicationJournal()
    publisher = make_publisher(github, journal)

    outcome = ensure(publisher)

    assert outcome.state == "pending"
    assert outcome.reason == "open_pull_request_occupied"
    assert outcome.occupied_heads == (
        ("by/hand", "c" * 40),
        ("feature/eng-21", "d" * 40),
    )
    assert github.create_calls == []


def test_no_head_is_named_when_the_only_occupant_is_a_fork() -> None:
    """The slot is still occupied -- a fork pull request holds it -- but
    nothing local owns it, so the release pass is told nothing and falls
    back to INFRA-404's bounded walk instead of being steered at a wake
    whose branch and sha happen to collide with a fork's."""

    github = FakeGitHubPort(
        discover_result=None,
        open_pulls=(
            make_summary(
                number=808,
                head_ref="feature/eng-99",
                head_sha="e" * 40,
                head_repository="forker/widgets",
            ),
        ),
    )
    journal = FakePublicationJournal()
    publisher = make_publisher(github, journal)

    outcome = ensure(publisher)

    assert outcome.reason == "open_pull_request_occupied"
    assert outcome.occupied_heads == ()
    assert github.create_calls == []


def test_publication_mismatch_from_create_is_refused() -> None:
    github = FakeGitHubPort(
        create_error=PullRequestPublicationMismatch("head sha mismatch on create")
    )
    journal = FakePublicationJournal()
    publisher = make_publisher(github, journal)

    outcome = ensure(publisher)

    assert outcome.state == "refused"
    assert outcome.reason == "pull_request_publication_mismatch"
    assert outcome.pr_number is None
    # INFRA-381 F4: durably 'refused', never a retryable release.
    assert journal.release_calls == []
    assert len(journal.refuse_calls) == 1
    assert journal.refuse_calls[0]["reason"] == "pull_request_publication_mismatch"


def test_create_response_identity_mismatch_is_refused_without_completing() -> None:
    github = FakeGitHubPort(
        create_result=make_pull_request(number=1, head_sha=OTHER_SHA)
    )
    journal = FakePublicationJournal()
    publisher = make_publisher(github, journal)

    outcome = ensure(publisher)

    assert outcome.state == "refused"
    assert outcome.reason == "pull_request_publication_mismatch"
    assert journal.complete_calls == []
    assert journal.release_calls == []
    assert len(journal.refuse_calls) == 1


def test_a_mismatched_pull_request_blocks_resubmission_until_it_is_closed() -> None:
    """INFRA-561 correction b433f4cd M5: the proof behind
    pull_request_publication_mismatch's clear. The refused publication is
    durable, and a fresh submission (a new commit, so a new head sha) is
    NOT enough on its own: the mismatched pull request GitHub opened is
    still open toward the base on another head, so the new publication
    parks as open_pull_request_occupied. Only once that pull request is
    closed does the resubmission publish -- so the clear names
    ``gh pr close <n>`` before the new commit and resubmit."""

    stray = make_pull_request(number=7, head_ref="someone/else", head_sha=OTHER_SHA)
    github = FakeGitHubPort(create_result=stray)
    journal = FakePublicationJournal()
    publisher = make_publisher(github, journal)

    refused = ensure(publisher, event="evt-1")
    assert refused.state == "refused"
    assert refused.reason == "pull_request_publication_mismatch"

    new_sha = "f" * 40

    def resubmit(event: str) -> PublicationOutcome:
        return publisher.ensure(
            PROJECT,
            repository=REPOSITORY,
            head_ref=HEAD_REF,
            head_sha=new_sha,
            base_ref=BASE_REF,
            first_event_id=event,
            title=REQUEST_TITLE,
            body=REQUEST_BODY,
        )

    # The mismatched pull request is still open toward the base.
    github.open_pulls = (
        make_summary(number=7, head_ref="someone/else", head_sha=OTHER_SHA),
    )
    blocked = resubmit("evt-2")
    assert blocked.state == "pending"
    assert blocked.reason == "open_pull_request_occupied"
    assert len(github.create_calls) == 1

    # `gh pr close 7`: the base is clear and the resubmission publishes.
    github.open_pulls = ()
    github.create_result = make_pull_request(number=808, head_sha=new_sha)
    published = resubmit("evt-3")
    assert published.state == "published"
    assert published.pr_number == 808


def test_already_exists_on_create_reruns_discovery_and_adopts() -> None:
    github = FakeGitHubPort(
        create_error=PullRequestAlreadyExists("422 pull request already exists"),
    )
    journal = FakePublicationJournal()
    publisher = make_publisher(github, journal)

    # Discovery only starts returning the match after the create call
    # (simulating the create having actually landed it).
    def create_then_discover() -> None:
        github.discover_result = make_discovered(number=707)

    github.create_hook = create_then_discover

    outcome = ensure(publisher)

    assert outcome.state == "reused"
    assert outcome.pr_number == 707
    assert len(github.create_calls) == 1


def test_transport_failure_on_create_stays_attempted_and_is_reconciled() -> None:
    """INFRA-381 F6: a transport-level failure (the POST's outcome is
    genuinely unknown -- unlike a clean non-201 refusal) must never
    release the row; it stays 'attempted' for discovery to reconcile on
    the next delivery, never a second blind POST."""

    github = FakeGitHubPort(
        create_error=GitHubTransportFailure(
            "GitHub pull-request create outcome is unknown: transport "
            "failed: connection reset"
        )
    )
    journal = FakePublicationJournal()
    publisher = make_publisher(github, journal)

    first = ensure(publisher, event="evt-1")

    assert first.state == "pending"
    assert "connection reset" in (first.reason or "")
    assert len(github.create_calls) == 1
    # Never released: the row is still 'attempted' under its own token.
    assert journal.release_calls == []
    assert journal.refuse_calls == []
    row = journal.rows[(PROJECT, REPOSITORY, HEAD_REF, HEAD_SHA, BASE_REF)]
    assert row.state == "attempted"

    # The next delivery's discovery step (never a second POST) adopts
    # the pull request GitHub actually created.
    github.discover_result = make_discovered(number=808)
    second = ensure(publisher, event="evt-2")

    assert second.state == "reused"
    assert second.pr_number == 808
    assert len(github.create_calls) == 1


# --- INFRA-381 P4: malformed/unknown-success 201 vs a confirmed refusal ----


def test_malformed_201_stays_attempted_and_is_reconciled_without_a_second_post() -> (
    None
):
    """P4: a 201 whose payload cannot prove the created identity is an
    UNKNOWN outcome, never confirmed-wrong -- the row must stay
    'attempted' (never released), exactly like a transport failure, so
    the next delivery's discovery step -- never a second blind POST --
    is the only way it is resolved."""

    github = FakeGitHubPort(
        create_error=GitHubMalformedPublicationResponse(
            "GitHub confirmed pull-request creation (201) but the "
            "response payload does not prove the created identity"
        )
    )
    journal = FakePublicationJournal()
    publisher = make_publisher(github, journal)

    first = ensure(publisher, event="evt-1")

    assert first.state == "pending"
    assert "does not prove the created identity" in (first.reason or "")
    assert len(github.create_calls) == 1
    assert journal.release_calls == []
    assert journal.refuse_calls == []
    row = journal.rows[(PROJECT, REPOSITORY, HEAD_REF, HEAD_SHA, BASE_REF)]
    assert row.state == "attempted"

    github.discover_result = make_discovered(number=811)
    second = ensure(publisher, event="evt-2")

    assert second.state == "reused"
    assert second.pr_number == 811
    assert len(github.create_calls) == 1


def test_clean_non_201_refusal_releases_and_later_creates_once() -> None:
    """P4: a definitive non-201 response (confirmed-no-create) is safe to
    release back to 'pending' -- unlike a malformed 201 or a transport
    failure, the outcome here is CONFIRMED, not unknown."""

    github = FakeGitHubPort(
        create_error=GitHubError("GitHub pull-request create returned status 500")
    )
    journal = FakePublicationJournal()
    publisher = make_publisher(github, journal)

    first = ensure(publisher, event="evt-1")

    assert first.state == "pending"
    assert len(journal.release_calls) == 1
    row = journal.rows[(PROJECT, REPOSITORY, HEAD_REF, HEAD_SHA, BASE_REF)]
    assert row.state == "pending"

    github.create_result = make_pull_request(number=812)
    second = ensure(publisher, event="evt-2")

    assert second.state == "published"
    assert second.pr_number == 812
    # One failed attempt plus one successful attempt.
    assert len(github.create_calls) == 2


# --- INFRA-381 P5: base_ref joins the identity ------------------------------


def test_same_head_two_different_bases_get_independent_unambiguous_rows() -> None:
    github = FakeGitHubPort(create_result=make_pull_request(number=1))
    journal = FakePublicationJournal()
    publisher = make_publisher(github, journal)

    github.create_result = make_pull_request(number=1, base_ref="base-a")
    to_a = publisher.ensure(
        PROJECT,
        repository=REPOSITORY,
        head_ref=HEAD_REF,
        head_sha=HEAD_SHA,
        base_ref="base-a",
        first_event_id="evt-a",
        title="t",
        body="b",
    )
    github.create_result = make_pull_request(number=2, base_ref="base-b")
    to_b = publisher.ensure(
        PROJECT,
        repository=REPOSITORY,
        head_ref=HEAD_REF,
        head_sha=HEAD_SHA,
        base_ref="base-b",
        first_event_id="evt-b",
        title="t",
        body="b",
    )

    assert to_a.state == "published"
    assert to_a.pr_number == 1
    assert to_b.state == "published"
    assert to_b.pr_number == 2
    assert to_a.publication_id != to_b.publication_id
    assert len(journal.rows) == 2

    status_a = publisher.status(
        PROJECT, repository=REPOSITORY, head_ref=HEAD_REF, head_sha=HEAD_SHA,
        base_ref="base-a",
    )
    status_b = publisher.status(
        PROJECT, repository=REPOSITORY, head_ref=HEAD_REF, head_sha=HEAD_SHA,
        base_ref="base-b",
    )
    assert status_a is not None and status_a.pr_number == 1
    assert status_b is not None and status_b.pr_number == 2


# --- Read-only status (CLI display) ----------------------------------------


def test_status_is_none_with_no_publication_row() -> None:
    journal = FakePublicationJournal()
    publisher = make_publisher(FakeGitHubPort(), journal)

    status = publisher.status(
        PROJECT,
        repository=REPOSITORY,
        head_ref=HEAD_REF,
        head_sha=HEAD_SHA,
        base_ref=BASE_REF,
    )

    assert status is None
    assert journal.claim_calls == []


def test_status_reports_published_without_any_write() -> None:
    journal = FakePublicationJournal()
    journal.seed_published(PROJECT, REPOSITORY, HEAD_REF, HEAD_SHA, pr_number=42)
    publisher = make_publisher(FakeGitHubPort(), journal)

    status = publisher.status(
        PROJECT,
        repository=REPOSITORY,
        head_ref=HEAD_REF,
        head_sha=HEAD_SHA,
        base_ref=BASE_REF,
    )

    assert status is not None
    assert status.state == "published"
    assert status.pr_number == 42
    assert journal.claim_calls == []
    assert journal.release_calls == []
    assert journal.complete_calls == []


# --- INFRA-381 correction af0d84c0: real-journal harness ---------------------
#
# Everything below drives ``PullRequestPublisher.ensure`` (the production
# entry point) over the REAL ``PullPublicationJournal``/``Database`` and
# the real ``ci_repair_custody``/``aggregate_pull_requests`` tables, with
# only GitHub's port faked -- so the durable disposition each outcome
# claims is proven against the actual row and event journal.

NOW = datetime(2026, 8, 28, tzinfo=UTC)
MERGE_SHA = "9" * 40
REPAIR_PR = 4200
REPAIR_BRANCH = "feature/repair"
AGGREGATE_PR = 99
AGGREGATE_BRANCH = "polysizer/aggregate"


class _Clock:
    """A wall clock the test advances past a claim's lease."""

    def __init__(self) -> None:
        self.moment = NOW

    def now(self) -> datetime:
        return self.moment

    def advance(self, seconds: float) -> None:
        self.moment = self.moment + timedelta(seconds=seconds)


def _real_publisher(
    database: Database,
    github: FakeGitHubPort,
    clock: _Clock,
    custody: Any = deny_custody,
) -> tuple[PullRequestPublisher, PullPublicationJournal]:
    journal = PullPublicationJournal(database, now=clock.now, lease_seconds=300)
    return (
        PullRequestPublisher(
            github=github,
            journal=journal,
            custody_resolver=custody,
            harness_opened=every_pull_request_harness_opened,
        ),
        journal,
    )


def _row(database: Database) -> Any:
    record = PullPublicationJournal(database).get_by_identity(
        PROJECT, REPOSITORY, HEAD_REF, HEAD_SHA, BASE_REF
    )
    assert record is not None
    return record


def _event_count(database: Database, event_type: str) -> int:
    row = database.execute(
        "SELECT count(*) AS n FROM events WHERE event_type = ?", (event_type,)
    ).fetchone()
    return int(row["n"])


def _insert_repair_custody(
    database: Database,
    *,
    custody_id: str,
    custody_revision: int = 1,
    head_sha: str = OTHER_SHA,
    state: str = "accepting",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO ci_repair_custody(project_key, custody_id, "
            "repository, pr_number, branch, base_branch, head_sha, "
            "revision, custody_revision, aggregate_pr_number, "
            "aggregate_designation_revision, origin_merge_sha, "
            "unresolved_merge_sha, lineage_chain_json, state, "
            "merger_thread_id, merger_generation, bound_at, bound_by, "
            "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, 3605, 1, "
            "?, ?, '[]', ?, 'thread-1', 1, ?, 'merger', ?)",
            (
                PROJECT,
                custody_id,
                REPOSITORY,
                REPAIR_PR,
                REPAIR_BRANCH,
                BASE_REF,
                head_sha,
                custody_revision,
                MERGE_SHA,
                MERGE_SHA,
                state,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


def _abandon_repair_custody(database: Database, custody_id: str) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE ci_repair_custody SET state = 'abandoned', "
            "custody_revision = custody_revision + 1 "
            "WHERE project_key = ? AND pr_number = ? AND custody_id = ?",
            (PROJECT, REPAIR_PR, custody_id),
        )


def _real_custody(database: Database) -> Callable[..., ObservedCustody | None]:
    """The production resolver shape (``merge_flow.build_merge_flow``):
    ``merge.custody_target_for_pull`` adapted by ``observe_custody_target``."""

    from hermes_orchestrator.merge import custody_target_for_pull

    def resolve(project_key: str, *, repository: str, pr_number: int) -> Any:
        return observe_custody_target(
            custody_target_for_pull(
                database,
                project_key,
                repository=repository,
                pr_number=pr_number,
                aggregate_states=("accepting",),
                repair_states=("accepting",),
            )
        )

    return resolve


def _repair_summary() -> PullRequestSummary:
    return make_summary(number=REPAIR_PR, head_ref=REPAIR_BRANCH)


# --- packet 2: every adoption path leaves a durable disposition ------------
# --- consistent with its returned outcome -----------------------------------


_DISCOVERY_CASES = {
    "open": (dict(number=101), "reused", "published", None),
    "merged": (
        dict(number=101, state="closed", merged=True),
        "reused",
        "published",
        None,
    ),
    "closed_unmerged": (
        dict(number=101, state="closed", merged=False),
        "refused",
        "refused",
        "pull_request_closed",
    ),
    "wrong_base": (
        dict(number=101, base_ref="some-other-base"),
        "refused",
        "refused",
        "pull_request_base_mismatch",
    ),
    "foreign_head_repository": (
        dict(number=101, head_repository="fork/widgets"),
        "refused",
        "refused",
        "pull_request_foreign_repository",
    ),
}


@pytest.mark.parametrize(
    "path",
    ["fresh_discovery", "attempted_reconciliation", "create_422", "published_replay"],
)
@pytest.mark.parametrize("case", sorted(_DISCOVERY_CASES))
def test_every_adoption_path_leaves_a_durable_disposition_matching_its_outcome(
    tmp_path: Path, path: str, case: str
) -> None:
    """INFRA-381 correction af0d84c0 packet 2 (acceptance): fresh
    discovery, attempted reconciliation, create-422 adoption and published
    replay all apply the ONE eligibility predicate, and each leaves the
    journal row in exactly the state its returned outcome names -- an
    eligible open/merged pull is satisfied ('published'), an ineligible
    one is durably 'refused' with exactly one refusal event; a replay of
    the same identity then makes no GitHub mutation and appends no
    duplicate event."""

    overrides, expected_state, expected_row_state, expected_reason = (
        _DISCOVERY_CASES[case]
    )
    discovered = make_discovered(**overrides)
    database = Database.open(tmp_path / "state.db")
    try:
        clock = _Clock()
        github = FakeGitHubPort()
        publisher, journal = _real_publisher(database, github, clock)
        request = make_request()

        if path == "fresh_discovery":
            github.discover_result = discovered
        elif path == "attempted_reconciliation":
            claim = journal.claim(
                PROJECT, REPOSITORY, HEAD_REF, HEAD_SHA,
                base_ref=BASE_REF, first_event_id="evt-0", request=request,
            )
            journal.mark_attempted(claim.publication.publication_id, token=claim.token)
            # The process is lost here; the fence is reconciled only once
            # its lease has genuinely expired (INFRA-381 F2(a)).
            clock.advance(301)
            github.discover_result = discovered
        elif path == "create_422":
            github.create_error = PullRequestAlreadyExists("422 already exists")

            def create_then_discover() -> None:
                github.discover_result = discovered

            github.create_hook = create_then_discover
        else:
            claim = journal.claim(
                PROJECT, REPOSITORY, HEAD_REF, HEAD_SHA,
                base_ref=BASE_REF, first_event_id="evt-0", request=request,
            )
            journal.mark_attempted(claim.publication.publication_id, token=claim.token)
            journal.complete(
                claim.publication.publication_id,
                token=claim.token,
                pr_number=101,
                response={"number": 101},
            )
            github.discover_result = discovered

        outcome = ensure(publisher, event="evt-1")

        assert outcome.state == expected_state
        assert outcome.reason == expected_reason
        row = _row(database)
        assert row.state == expected_row_state
        assert row.reason == expected_reason
        assert row.claim_token is None
        if expected_state == "reused":
            assert outcome.pr_number == 101
            assert row.pr_number == 101
        else:
            assert outcome.pr_number is None
            assert row.pr_number is None
        assert len(github.create_calls) == (1 if path == "create_422" else 0)
        refused_events = _event_count(database, "candidate.publication_refused")
        published_events = _event_count(database, "candidate.pull_request_published")
        assert refused_events == (1 if expected_state == "refused" else 0)
        # A published replay never appends a second published event (the
        # seeded completion is the only one); every other satisfied path
        # completed the row exactly once, and a refused row never did.
        assert published_events == (
            1 if expected_state == "reused" or path == "published_replay" else 0
        )

        # Replay of the identical identity: no GitHub mutation, and for
        # a refused row no GitHub read either, and no duplicate event.
        discover_calls = len(github.discover_calls)
        replay = ensure(publisher, event="evt-2")
        assert replay.state == expected_state
        assert replay.reason == expected_reason
        assert replay.publication_id == outcome.publication_id
        assert len(github.create_calls) == (1 if path == "create_422" else 0)
        if expected_state == "refused":
            assert len(github.discover_calls) == discover_calls
        assert _event_count(database, "candidate.publication_refused") == refused_events
        assert (
            _event_count(database, "candidate.pull_request_published")
            == published_events
        )
        assert _row(database).state == expected_row_state
    finally:
        database.close()


def test_two_connections_racing_a_published_replay_refusal_yield_one_refusal(
    tmp_path: Path,
) -> None:
    """Packet 2 (competing mutation): two replays of the same published
    identity, on two independent connections, both discover the pull
    closed unmerged and both attempt the exact-row refusal. Exactly one
    compare-and-set wins; the loser is typed
    ``pending``/``publication_claim_lost`` with zero writes; the final row
    is 'refused' with exactly one refusal event."""

    db_path = tmp_path / "state.db"
    setup = Database.open(db_path)
    try:
        journal = PullPublicationJournal(setup, now=lambda: NOW)
        claim = journal.claim(
            PROJECT, REPOSITORY, HEAD_REF, HEAD_SHA,
            base_ref=BASE_REF, first_event_id="evt-0", request=make_request(),
        )
        journal.mark_attempted(claim.publication.publication_id, token=claim.token)
        journal.complete(
            claim.publication.publication_id,
            token=claim.token,
            pr_number=101,
            response={"number": 101},
        )
        publication_id = claim.publication.publication_id
    finally:
        setup.close()

    refusal_barrier = threading.Barrier(2)
    outcomes: dict[str, PublicationOutcome] = {}

    def replay(name: str) -> None:
        database = Database.open(db_path)
        try:
            github = FakeGitHubPort(
                discover_result=make_discovered(
                    number=101, state="closed", merged=False
                )
            )
            publisher, journal = _real_publisher(database, github, _Clock())
            refuse_published = journal.refuse_published

            def race_refusal(*args: Any, **kwargs: Any) -> Any:
                refusal_barrier.wait()
                return refuse_published(*args, **kwargs)

            journal.refuse_published = race_refusal  # type: ignore[method-assign]
            outcomes[name] = ensure(publisher, event=f"evt-{name}")
        finally:
            database.close()

    threads = [threading.Thread(target=replay, args=(f"worker-{i}",)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    states = sorted((o.state, o.reason) for o in outcomes.values())
    assert states == [
        ("pending", "publication_claim_lost"),
        ("refused", "pull_request_closed"),
    ]
    assert all(o.publication_id == publication_id for o in outcomes.values())

    survivor = Database.open(db_path)
    try:
        row = _row(survivor)
        assert row.state == "refused"
        assert row.reason == "pull_request_closed"
        assert row.pr_number is None
        assert _event_count(survivor, "candidate.publication_refused") == 1
    finally:
        survivor.close()


def test_a_replay_refusal_stays_terminal_once_the_pull_reopens(
    tmp_path: Path,
) -> None:
    """Packet 2: a closed-unmerged exact-head pull is refused exactly
    once; a later reopen on GitHub never resurrects the refused row --
    replay adopts it with zero GitHub reads and no second event."""

    database = Database.open(tmp_path / "state.db")
    try:
        clock = _Clock()
        github = FakeGitHubPort(create_result=make_pull_request(number=101))
        publisher, _ = _real_publisher(database, github, clock)
        assert ensure(publisher, event="evt-1").state == "published"

        github.discover_result = make_discovered(number=101, state="closed")
        refused = ensure(publisher, event="evt-2")
        assert refused.state == "refused"
        assert refused.reason == "pull_request_closed"

        github.discover_result = make_discovered(number=101, state="open")
        discover_calls = len(github.discover_calls)
        replay = ensure(publisher, event="evt-3")

        assert replay == refused
        assert len(github.discover_calls) == discover_calls
        assert len(github.create_calls) == 1
        assert _row(database).state == "refused"
        assert _event_count(database, "candidate.publication_refused") == 1
    finally:
        database.close()


# --- packet 3: the exact observed repair custody attempt ---------------------


def test_stack_binding_persists_the_exact_observed_repair_attempt(
    tmp_path: Path,
) -> None:
    """Packet 3: through the production resolver shape (the real
    ``custody_target_for_pull`` adapted by ``observe_custody_target``),
    the binding persists the exact repair attempt -- kind derived from
    the table, revision, branch, head and ``custody_id``."""

    database = Database.open(tmp_path / "state.db")
    try:
        _insert_repair_custody(database, custody_id="custody-a")
        github = FakeGitHubPort(discover_result=None, open_pulls=(_repair_summary(),))
        publisher, _ = _real_publisher(
            database, github, _Clock(), custody=_real_custody(database)
        )

        outcome = ensure(publisher)

        assert outcome.state == "awaiting_integration_binding"
        assert github.create_calls == []
        row = _row(database)
        assert row.state == "awaiting_integration_binding"
        assert row.reason == f"stack_member_of_repair_pr_{REPAIR_PR}"
        assert row.custody_kind == "repair"
        assert row.custody_table == "ci_repair_custody"
        assert row.custody_pr_number == REPAIR_PR
        assert row.custody_designation_revision == 1
        assert row.custody_repository == REPOSITORY
        assert row.custody_branch == REPAIR_BRANCH
        assert row.custody_tracked_head == OTHER_SHA
        assert row.custody_id == "custody-a"

        # Replay while the exact attempt is still live: adopted, no
        # fresh decision (no GitHub read).
        discover_calls = len(github.discover_calls)
        assert ensure(publisher, event="evt-2").state == "awaiting_integration_binding"
        assert len(github.discover_calls) == discover_calls
    finally:
        database.close()


def test_abandon_and_rebegin_between_observation_and_binding_never_binds_to_b(
    tmp_path: Path,
) -> None:
    """Packet 3 (the ABA): the resolver observes repair attempt A; before
    the binding write, a second connection abandons A and begins attempt
    B on the SAME pull request with the SAME numeric custody revision (a
    fresh ``custody_id``, ``custody_revision`` restarted at 1). The stale
    observation of A must never be recorded against B: the journal's own
    compare-and-set inside the binding transaction raises
    ``PublicationCustodyStale``, the publisher reports
    ``pending``/``custody_binding_no_longer_live``, and the row carries
    zero custody binding."""

    db_path = tmp_path / "state.db"
    database = Database.open(db_path)
    rival = Database.open(db_path)
    try:
        _insert_repair_custody(database, custody_id="custody-a")
        observe = _real_custody(database)

        def observe_then_replace(
            project_key: str, *, repository: str, pr_number: int
        ) -> ObservedCustody | None:
            observed = observe(project_key, repository=repository, pr_number=pr_number)
            assert observed is not None and observed.custody_id == "custody-a"
            _abandon_repair_custody(rival, "custody-a")
            _insert_repair_custody(rival, custody_id="custody-b", custody_revision=1)
            return observed

        github = FakeGitHubPort(discover_result=None, open_pulls=(_repair_summary(),))
        publisher, _ = _real_publisher(
            database, github, _Clock(), custody=observe_then_replace
        )

        outcome = ensure(publisher)

        assert outcome.state == "pending"
        assert outcome.reason == "custody_binding_no_longer_live"
        assert github.create_calls == []
        row = _row(database)
        assert row.state == "pending"
        assert row.custody_kind is None
        assert row.custody_id is None
        assert row.custody_designation_revision is None
        live = rival.execute(
            "SELECT custody_id FROM ci_repair_custody WHERE project_key = ? "
            "AND pr_number = ? AND state = 'accepting'",
            (PROJECT, REPAIR_PR),
        ).fetchone()
        assert live["custody_id"] == "custody-b"
    finally:
        rival.close()
        database.close()


def test_replay_of_a_binding_whose_attempt_was_replaced_reopens_and_redecides(
    tmp_path: Path,
) -> None:
    """Packet 3 (replay): a binding proven under repair attempt A is
    revalidated against the EXACT persisted attempt on the next claim.
    After A is abandoned and B begun at the same pull request and numeric
    revision, replay must reopen the row and redecide from scratch (a
    fresh discovery + resolver observation, binding to B truthfully) --
    never silently adopt the old row as if it named B."""

    database = Database.open(tmp_path / "state.db")
    try:
        _insert_repair_custody(database, custody_id="custody-a")
        resolver_calls: list[int] = []
        observe = _real_custody(database)

        def counting(project_key: str, *, repository: str, pr_number: int) -> Any:
            resolver_calls.append(pr_number)
            return observe(project_key, repository=repository, pr_number=pr_number)

        github = FakeGitHubPort(discover_result=None, open_pulls=(_repair_summary(),))
        publisher, _ = _real_publisher(database, github, _Clock(), custody=counting)

        first = ensure(publisher, event="evt-1")
        assert first.state == "awaiting_integration_binding"
        assert _row(database).custody_id == "custody-a"
        assert resolver_calls == [REPAIR_PR]

        _abandon_repair_custody(database, "custody-a")
        _insert_repair_custody(database, custody_id="custody-b", custody_revision=1)

        replay = ensure(publisher, event="evt-2")

        assert replay.state == "awaiting_integration_binding"
        # Reopened and redecided: a second discovery read and a second
        # resolver observation, and the row now truthfully names B.
        assert len(github.discover_calls) == 2
        assert resolver_calls == [REPAIR_PR, REPAIR_PR]
        row = _row(database)
        assert row.state == "awaiting_integration_binding"
        assert row.custody_id == "custody-b"
        assert row.custody_designation_revision == 1
        assert github.create_calls == []
    finally:
        database.close()


def test_stolen_token_with_custody_drift_is_claim_lost_and_only_the_owner_sees_drift(
    tmp_path: Path,
) -> None:
    """Packet 3 (competing mutation): caller A's publication lease expires
    mid-decision and caller B (a second connection) reclaims the row
    while the custody A observed also drifts. A's binding write must
    report ``publication_claim_lost`` (token ownership is established
    before custody drift is classified), B's -- the still-owning token,
    binding a now-stale observation -- ``custody_binding_no_longer_live``;
    each loser writes nothing and the final row is truthful: 'pending'
    under B's live token with zero custody binding."""

    db_path = tmp_path / "state.db"
    database_a = Database.open(db_path)
    database_b = Database.open(db_path)
    try:
        _insert_repair_custody(database_a, custody_id="custody-a")
        clock = _Clock()
        observe_a = _real_custody(database_a)
        stale_observation = observe_a(
            PROJECT, repository=REPOSITORY, pr_number=REPAIR_PR
        )
        assert stale_observation is not None
        github_b = FakeGitHubPort(discover_result=None, open_pulls=(_repair_summary(),))
        publisher_b, _journal_b = _real_publisher(
            database_b, github_b, clock, custody=lambda *a, **k: stale_observation
        )
        seen: dict[str, Any] = {}

        def observe_then_lose_lease(
            project_key: str, *, repository: str, pr_number: int
        ) -> ObservedCustody | None:
            observed = observe_a(
                project_key, repository=repository, pr_number=pr_number
            )
            seen["token_a"] = _row(database_a).claim_token
            # A stalls past its lease; the custody it observed drifts and
            # B reclaims the row and runs its own decision over the SAME
            # stale observation.
            clock.advance(301)
            _abandon_repair_custody(database_b, "custody-a")
            seen["b"] = ensure(publisher_b, event="evt-b")
            seen["row_after_b"] = _row(database_b)
            return observed

        github_a = FakeGitHubPort(discover_result=None, open_pulls=(_repair_summary(),))
        publisher_a, _ = _real_publisher(
            database_a, github_a, clock, custody=observe_then_lose_lease
        )

        outcome_a = ensure(publisher_a, event="evt-a")

        assert outcome_a.state == "pending"
        assert outcome_a.reason == "publication_claim_lost"
        assert seen["b"].state == "pending"
        assert seen["b"].reason == "custody_binding_no_longer_live"
        final = _row(database_a)
        assert final == seen["row_after_b"]
        assert final.state == "pending"
        assert final.claim_token is not None
        assert final.claim_token != seen["token_a"]
        assert final.custody_kind is None
        assert final.custody_id is None
        assert github_a.create_calls == [] and github_b.create_calls == []
    finally:
        database_b.close()
        database_a.close()


# --- packet 4: the attempted fence survives failed recovery reads -----------


def _malformed_201_then_failed_reads(
    tmp_path: Path,
) -> tuple[Database, FakeGitHubPort, _Clock, PullRequestPublisher, str]:
    """A create that crossed the 201 boundary with an unprovable payload,
    followed by repeated failed discovery reads across lease expiry and a
    process restart -- returns the RESTARTED publisher."""

    db_path = tmp_path / "state.db"
    database = Database.open(db_path)
    clock = _Clock()
    github = FakeGitHubPort(
        create_error=GitHubMalformedPublicationResponse(
            "GitHub confirmed pull-request creation (201) but the response "
            "payload does not prove the created identity"
        )
    )
    publisher, _ = _real_publisher(database, github, clock)

    first = ensure(publisher, event="evt-1")
    assert first.state == "pending"
    assert "does not prove the created identity" in (first.reason or "")
    assert len(github.create_calls) == 1
    fenced = _row(database)
    assert fenced.state == "attempted"
    assert fenced.claim_token is not None
    token = fenced.claim_token

    # Within the lease the fenced attempt is in flight to everyone else.
    github.discover_error = GitHubError("GitHub pull-request list returned status 503")
    in_flight = ensure(publisher, event="evt-2")
    assert (in_flight.state, in_flight.reason) == ("pending", "publication_claimed")
    assert github.discover_error is not None  # never even read

    for attempt in range(3):
        clock.advance(301)
        github.discover_error = GitHubError(
            f"GitHub pull-request list returned status 503 (#{attempt})"
        )
        recovered = ensure(publisher, event=f"evt-retry-{attempt}")
        assert recovered.state == "pending"
        assert "503" in (recovered.reason or "")
        row = _row(database)
        assert row.state == "attempted"
        assert row.claim_token == token
        assert (
            row.project_key, row.repository, row.head_ref, row.head_sha, row.base_ref
        ) == (PROJECT, REPOSITORY, HEAD_REF, HEAD_SHA, BASE_REF)

    # Process restart: a fresh connection, journal and publisher.
    database.close()
    restarted_database = Database.open(db_path)
    restarted, _ = _real_publisher(restarted_database, github, clock)
    clock.advance(301)
    github.discover_error = GitHubError("GitHub pull-request list returned status 502")
    after_restart = ensure(restarted, event="evt-restart")
    assert after_restart.state == "pending"
    assert "502" in (after_restart.reason or "")
    row = _row(restarted_database)
    assert row.state == "attempted"
    assert row.claim_token == token
    assert len(github.create_calls) == 1
    return restarted_database, github, clock, restarted, token


def test_malformed_201_fence_survives_failed_discovery_across_lease_expiry_and_restart(
    tmp_path: Path,
) -> None:
    """Packet 4: once a create crossed a 201 with an unprovable payload,
    the row stays fenced 'attempted' under the exact identity and retained
    token across any number of failed discovery reads, lease expiries and
    a process restart -- a failed recovery READ never releases the fence
    (that would let a second blind POST through), and no second POST
    happens."""

    database, github, _clock, _publisher, token = _malformed_201_then_failed_reads(
        tmp_path
    )
    try:
        row = _row(database)
        assert row.state == "attempted"
        assert row.claim_token == token
        assert row.pr_number is None
        assert len(github.create_calls) == 1
        assert github.discover_calls[-1] == (REPOSITORY, HEAD_REF, HEAD_SHA)
    finally:
        database.close()


@pytest.mark.parametrize(
    "case, expected_state, expected_row_state, expected_reason",
    [
        ("open", "reused", "published", None),
        ("closed_unmerged", "refused", "refused", "pull_request_closed"),
    ],
)
def test_after_failed_recovery_reads_a_discovery_hit_resolves_the_fence_once(
    tmp_path: Path,
    case: str,
    expected_state: str,
    expected_row_state: str,
    expected_reason: str | None,
) -> None:
    """Packet 4: after those failed reads, the first SUCCESSFUL discovery
    hit resolves the fenced row exactly once -- adopted (the created pull
    is eligible) or refused (it is ineligible) -- with one external create
    in total."""

    database, github, clock, publisher, _token = _malformed_201_then_failed_reads(
        tmp_path
    )
    try:
        overrides, _, _, _ = _DISCOVERY_CASES[case]
        github.discover_result = make_discovered(**{**overrides, "number": 811})
        clock.advance(301)

        resolved = ensure(publisher, event="evt-hit")

        assert resolved.state == expected_state
        assert resolved.reason == expected_reason
        row = _row(database)
        assert row.state == expected_row_state
        assert row.claim_token is None
        assert len(github.create_calls) == 1
        if expected_state == "reused":
            assert resolved.pr_number == 811
            assert row.pr_number == 811
            assert _event_count(database, "candidate.pull_request_published") == 1
        else:
            assert _event_count(database, "candidate.publication_refused") == 1
    finally:
        database.close()


def test_after_failed_recovery_reads_an_authoritative_miss_releases_then_creates_once(
    tmp_path: Path,
) -> None:
    """Packet 4: a SUCCESSFUL discovery read that authoritatively finds no
    pull request at the exact head proves the attempt created nothing --
    the documented release/retry path -- so the row returns to 'pending'
    and the next delivery performs the one further create."""

    database, github, clock, publisher, _token = _malformed_201_then_failed_reads(
        tmp_path
    )
    try:
        github.discover_result = None
        clock.advance(301)

        released = ensure(publisher, event="evt-miss")

        assert released.state == "pending"
        assert released.reason == "publication_attempt_unconfirmed"
        row = _row(database)
        assert row.state == "pending"
        assert row.claim_token is None
        assert len(github.create_calls) == 1

        github.create_error = None
        github.create_result = make_pull_request(number=812)
        created = ensure(publisher, event="evt-create")

        assert created.state == "published"
        assert created.pr_number == 812
        assert _row(database).state == "published"
        assert len(github.create_calls) == 2
    finally:
        database.close()
