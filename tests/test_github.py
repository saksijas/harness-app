"""Verify deterministic GitHub pull-request reads and compare-and-merge."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.github import (
    MERGE_OUTCOME_WAIT_SECONDS,
    CheckRun,
    DiscoveredPull,
    GitHubActionsClient,
    GitHubActionsStatusAdapter,
    GitHubAuthFailure,
    GitHubClient,
    GitHubError,
    GitHubMalformedPublicationResponse,
    GitHubNotFound,
    GitHubPullRequestMissing,
    GitHubRepositoryMismatch,
    GitHubResponse,
    GitHubTransportFailure,
    HttpxGitHubTransport,
    MergeAmbiguous,
    MergeBlocked,
    MergeEffectJournal,
    MergeInFlight,
    MergeMergeabilityUnknown,
    MergeOutcomePending,
    MergeRaceLost,
    PublicationCustodyStale,
    PublicationInFlight,
    PullPublicationClaim,
    PullPublicationJournal,
    PullRequestAlreadyExists,
    PullRequestPublicationMismatch,
)
from hermes_orchestrator.linear import ExternalEffectStore

REPOSITORY = "j-paterson/demo"
HEAD = "1" * 40
OLD_HEAD = "2" * 40
MERGE_SHA = "3" * 40
PULLS_PATH = "/repos/j-paterson/demo/pulls/14"
MERGE_PATH = "/repos/j-paterson/demo/pulls/14/merge"
LIST_PATH = "/repos/j-paterson/demo/pulls"
EFFECT_ID = "github:demo:merge:14:" + HEAD

MERGE_REQUEST = {
    "repository": REPOSITORY,
    "number": 14,
    "sha": HEAD,
    "head_ref": "feature/eng-9",
    "base": "main",
    "merge_method": "squash",
}

NOW = datetime(2026, 8, 28, tzinfo=UTC)


def pull_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "number": 14,
        "state": "open",
        "draft": False,
        "merged": False,
        "mergeable": True,
        "merge_commit_sha": None,
        "head": {
            "sha": HEAD,
            "ref": "feature/eng-9",
            "repo": {"full_name": REPOSITORY},
        },
        "base": {
            "ref": "main",
            "repo": {"full_name": REPOSITORY},
        },
    }
    payload.update(overrides)
    return payload


def list_payload(**overrides: Any) -> dict[str, Any]:
    """One realistic pull-request-simple list entry.

    GitHub's list schema omits ``merged`` and ``mergeable`` entirely; the
    summary parser must accept this shape and never require merge-decision
    fields from it.
    """

    payload: dict[str, Any] = {
        "number": 14,
        "state": "open",
        "draft": False,
        "locked": False,
        "merged_at": None,
        "auto_merge": None,
        "merge_commit_sha": "9" * 40,
        "head": {
            "sha": HEAD,
            "ref": "feature/eng-9",
            "repo": {"full_name": REPOSITORY},
        },
        "base": {
            "ref": "main",
            "repo": {"full_name": REPOSITORY},
        },
    }
    payload.update(overrides)
    return payload


@dataclass
class FakeTransport:
    """Recording transport returning queued responses per method and path.

    A queued Exception is raised instead of returned, modeling an ambiguous
    network failure whose mutation outcome is unknown.
    """

    responses: dict[tuple[str, str], list[GitHubResponse | Exception]] = field(
        default_factory=dict
    )
    calls: list[tuple[str, str, Mapping[str, str] | None, Any]] = field(
        default_factory=list
    )

    def queue(
        self, method: str, path: str, response: GitHubResponse | Exception
    ) -> None:
        self.responses.setdefault((method, path), []).append(response)

    def request(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, str] | None = None,
        body: Mapping[str, Any] | None = None,
    ) -> GitHubResponse:
        self.calls.append((method, path, query, body))
        queued = self.responses.get((method, path))
        if not queued:
            raise AssertionError(f"unexpected GitHub call {method} {path}")
        item = queued.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def merge_calls(self) -> list[Any]:
        return [call for call in self.calls if call[0] == "PUT"]


@dataclass
class Clock:
    """Deterministic advancing clock for lease expiry tests."""

    value: datetime

    def now(self) -> datetime:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value = self.value + timedelta(seconds=seconds)


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def transport() -> FakeTransport:
    return FakeTransport()


@pytest.fixture
def clock() -> Clock:
    return Clock(NOW)


@pytest.fixture
def journal(database: Database, clock: Clock) -> MergeEffectJournal:
    return MergeEffectJournal(database, now=clock.now, lease_seconds=300)


@pytest.fixture
def github(
    transport: FakeTransport, journal: MergeEffectJournal
) -> GitHubClient:
    return GitHubClient(transport=transport, journal=journal)


def merge(github: GitHubClient, **overrides: Any) -> Any:
    arguments: dict[str, Any] = {
        "repository": REPOSITORY,
        "number": 14,
        "expected_head_sha": HEAD,
        "expected_head_ref": "feature/eng-9",
        "expected_base": "main",
        "effect_id": EFFECT_ID,
    }
    arguments.update(overrides)
    repository = arguments.pop("repository")
    number = arguments.pop("number")
    return github.merge(repository, number, **arguments)


def test_get_pull_request_parses_validated_fields(
    github: GitHubClient, transport: FakeTransport
) -> None:
    transport.queue("GET", PULLS_PATH, GitHubResponse(200, pull_payload()))
    pull = github.get_pull_request(REPOSITORY, 14)
    assert pull.number == 14
    assert pull.head_sha == HEAD
    assert pull.head_ref == "feature/eng-9"
    assert pull.base_ref == "main"
    assert pull.merged is False
    assert transport.calls == [("GET", PULLS_PATH, None, None)]


def test_get_pull_request_rejects_stale_number_echo(
    github: GitHubClient, transport: FakeTransport
) -> None:
    transport.queue("GET", PULLS_PATH, GitHubResponse(200, pull_payload(number=15)))
    with pytest.raises(GitHubError, match="stale"):
        github.get_pull_request(REPOSITORY, 14)


def test_get_pull_request_rejects_foreign_base_repository(
    github: GitHubClient, transport: FakeTransport
) -> None:
    payload = pull_payload(
        base={"ref": "main", "repo": {"full_name": "someone/else"}}
    )
    transport.queue("GET", PULLS_PATH, GitHubResponse(200, payload))
    with pytest.raises(GitHubError, match="repository"):
        github.get_pull_request(REPOSITORY, 14)


def test_get_pull_request_types_a_foreign_base_repository_distinctly(
    github: GitHubClient, transport: FakeTransport
) -> None:
    """INFRA-485 item 1: the real parsing path -- ``GitHubClient.
    get_pull_request`` -> ``_read_pull`` -> ``_parse_pull_request`` ->
    ``_parse_common_identity(enforce_repository=True)`` -- is the FIRST
    place a base-repository mismatch is ever observed in production, and
    it must raise the distinct :class:`GitHubRepositoryMismatch`, not a
    plain :class:`GitHubError`, so a caller (``ReviewService.
    land_aggregate``) can name the real problem (a wrong PR binding) and
    the real recovery (release and re-open) instead of treating it as a
    generic, retry-worthy transient failure.
    """

    payload = pull_payload(
        base={"ref": "main", "repo": {"full_name": "someone/else"}}
    )
    transport.queue("GET", PULLS_PATH, GitHubResponse(200, payload))
    with pytest.raises(GitHubRepositoryMismatch) as excinfo:
        github.get_pull_request(REPOSITORY, 14)
    message = str(excinfo.value)
    assert "someone/else" in message
    assert REPOSITORY in message


def test_get_pull_request_rejects_invalid_head_sha(
    github: GitHubClient, transport: FakeTransport
) -> None:
    payload = pull_payload()
    payload["head"]["sha"] = "not-a-sha"
    transport.queue("GET", PULLS_PATH, GitHubResponse(200, payload))
    with pytest.raises(GitHubError, match="head"):
        github.get_pull_request(REPOSITORY, 14)


def test_get_pull_request_rejects_non_200(
    github: GitHubClient, transport: FakeTransport
) -> None:
    transport.queue("GET", PULLS_PATH, GitHubResponse(500, {"message": "gone"}))
    with pytest.raises(GitHubError, match="500"):
        github.get_pull_request(REPOSITORY, 14)


def test_get_pull_request_types_a_404_as_a_read_it_cannot_make(
    github: GitHubClient, transport: FakeTransport
) -> None:
    """Correction fc050768 (packet 3): GitHub answers 404 -- not 403 --
    to a token that lost access to a PRIVATE repository, so 404 is the
    status this runtime receives for the repository it merges. It is
    typed (and therefore reported once by the merge path) instead of
    disappearing into an unbounded wait. It stays a ``GitHubError``, so
    every caller still treats it as the same bounded wait, and the
    message names the status and BOTH readings of it: one read cannot
    tell a lost credential from a pull request that no longer exists."""

    transport.queue("GET", PULLS_PATH, GitHubResponse(404, {"message": "Not Found"}))

    with pytest.raises(GitHubNotFound) as raised:
        github.get_pull_request(REPOSITORY, 14)

    assert isinstance(raised.value, GitHubError)
    assert not isinstance(raised.value, GitHubAuthFailure)
    message = str(raised.value)
    assert "status 404" in message
    assert "lost access" in message
    assert f"{REPOSITORY}#14 no longer exists" in message


def test_list_open_pulls_parses_realistic_summaries(
    github: GitHubClient, transport: FakeTransport
) -> None:
    """The official list schema has no merged/mergeable fields at all."""

    transport.queue("GET", LIST_PATH, GitHubResponse(200, [list_payload()]))
    pulls = github.list_open_pulls(REPOSITORY, base="main")
    assert len(pulls) == 1
    summary = pulls[0]
    assert summary.number == 14
    assert summary.head_sha == HEAD
    assert summary.head_ref == "feature/eng-9"
    assert summary.base_ref == "main"
    assert transport.calls == [
        ("GET", LIST_PATH, {"state": "open", "base": "main", "per_page": "100"}, None)
    ]


def test_list_open_pulls_rejects_invalid_summary_head(
    github: GitHubClient, transport: FakeTransport
) -> None:
    payload = list_payload()
    payload["head"]["sha"] = "not-a-sha"
    transport.queue("GET", LIST_PATH, GitHubResponse(200, [payload]))
    with pytest.raises(GitHubError, match="head"):
        github.list_open_pulls(REPOSITORY, base="main")


def test_list_open_pulls_rejects_mismatched_base_echo(
    github: GitHubClient, transport: FakeTransport
) -> None:
    payload = list_payload(
        base={"ref": "develop", "repo": {"full_name": REPOSITORY}}
    )
    transport.queue("GET", LIST_PATH, GitHubResponse(200, [payload]))
    with pytest.raises(GitHubError, match="stale"):
        github.list_open_pulls(REPOSITORY, base="main")


def test_discover_pull_request_returns_open_match(
    github: GitHubClient, transport: FakeTransport
) -> None:
    transport.queue("GET", LIST_PATH, GitHubResponse(200, [list_payload()]))
    discovered = github.discover_pull_request(
        REPOSITORY, branch="feature/eng-9", head_sha=HEAD
    )
    assert discovered == DiscoveredPull(
        number=14,
        state="open",
        merged=False,
        head_sha=HEAD,
        merge_sha=None,
        repository=REPOSITORY,
        head_repository=REPOSITORY,
        base_ref="main",
    )
    assert transport.calls == [
        (
            "GET",
            LIST_PATH,
            {
                "state": "all",
                "head": "j-paterson:feature/eng-9",
                "per_page": "100",
            },
            None,
        )
    ]


def test_discover_pull_request_returns_merged_match_with_merge_sha(
    github: GitHubClient, transport: FakeTransport
) -> None:
    """A closed exact-head match is re-read in full to fill merge_sha."""

    transport.queue(
        "GET", LIST_PATH, GitHubResponse(200, [list_payload(state="closed")])
    )
    transport.queue(
        "GET",
        PULLS_PATH,
        GitHubResponse(
            200,
            pull_payload(state="closed", merged=True, merge_commit_sha=MERGE_SHA),
        ),
    )
    discovered = github.discover_pull_request(
        REPOSITORY, branch="feature/eng-9", head_sha=HEAD
    )
    assert discovered == DiscoveredPull(
        number=14,
        state="closed",
        merged=True,
        head_sha=HEAD,
        merge_sha=MERGE_SHA,
        repository=REPOSITORY,
        head_repository=REPOSITORY,
        base_ref="main",
    )


def test_discover_pull_request_returns_closed_unmerged_match(
    github: GitHubClient, transport: FakeTransport
) -> None:
    transport.queue(
        "GET", LIST_PATH, GitHubResponse(200, [list_payload(state="closed")])
    )
    transport.queue(
        "GET",
        PULLS_PATH,
        GitHubResponse(200, pull_payload(state="closed", merged=False)),
    )
    discovered = github.discover_pull_request(
        REPOSITORY, branch="feature/eng-9", head_sha=HEAD
    )
    assert discovered == DiscoveredPull(
        number=14,
        state="closed",
        merged=False,
        head_sha=HEAD,
        merge_sha=None,
        repository=REPOSITORY,
        head_repository=REPOSITORY,
        base_ref="main",
    )


def test_discover_pull_request_returns_none_for_no_match(
    github: GitHubClient, transport: FakeTransport
) -> None:
    transport.queue("GET", LIST_PATH, GitHubResponse(200, []))
    assert (
        github.discover_pull_request(
            REPOSITORY, branch="feature/eng-9", head_sha=HEAD
        )
        is None
    )


def test_discover_pull_request_returns_none_for_different_head_sha(
    github: GitHubClient, transport: FakeTransport
) -> None:
    """Same branch, different SHA: not a match even though the branch is."""

    mismatched = list_payload(
        head={
            "sha": OLD_HEAD,
            "ref": "feature/eng-9",
            "repo": {"full_name": REPOSITORY},
        }
    )
    transport.queue("GET", LIST_PATH, GitHubResponse(200, [mismatched]))
    assert (
        github.discover_pull_request(
            REPOSITORY, branch="feature/eng-9", head_sha=HEAD
        )
        is None
    )


def test_discover_pull_request_raises_on_two_exact_matches(
    github: GitHubClient, transport: FakeTransport
) -> None:
    first = list_payload(number=14)
    second = list_payload(number=15)
    transport.queue("GET", LIST_PATH, GitHubResponse(200, [first, second]))
    with pytest.raises(MergeAmbiguous, match="more than one"):
        github.discover_pull_request(
            REPOSITORY, branch="feature/eng-9", head_sha=HEAD
        )


# INFRA-566 (operator comment 2026-09-25 14:29Z, 1ALL-3025 #3830/#3834):
# several exact-head matches resolve by preference; only genuine ambiguity
# stays MergeAmbiguous.


def _closed_read(number: int, *, merged: bool) -> GitHubResponse:
    return GitHubResponse(
        200,
        pull_payload(
            number=number,
            state="closed",
            merged=merged,
            merge_commit_sha=MERGE_SHA if merged else None,
        ),
    )


def _discover(
    github: GitHubClient, prefer: Any = None
) -> DiscoveredPull | None:
    return github.discover_pull_request(
        REPOSITORY, branch="feature/eng-9", head_sha=HEAD, prefer=prefer
    )


def test_discover_pull_request_prefers_the_open_match_over_a_closed_unmerged_one(
    github: GitHubClient, transport: FakeTransport
) -> None:
    transport.queue(
        "GET",
        LIST_PATH,
        GitHubResponse(
            200,
            [list_payload(number=14, state="closed"), list_payload(number=15)],
        ),
    )
    transport.queue("GET", PULLS_PATH, _closed_read(14, merged=False))

    discovered = _discover(github)

    assert discovered is not None
    assert (discovered.number, discovered.state) == (15, "open")
    # The closed match is re-read to prove it never merged.
    assert [call[1] for call in transport.calls] == [LIST_PATH, PULLS_PATH]


def test_discover_pull_request_keeps_one_open_and_one_merged_ambiguous(
    github: GitHubClient, transport: FakeTransport
) -> None:
    """No ``prefer``: an open and a merged match at one head stay
    ambiguous, exactly as before INFRA-566."""

    transport.queue(
        "GET",
        LIST_PATH,
        GitHubResponse(
            200,
            [list_payload(number=14, state="closed"), list_payload(number=15)],
        ),
    )
    transport.queue("GET", PULLS_PATH, _closed_read(14, merged=True))

    with pytest.raises(MergeAmbiguous, match="more than one"):
        _discover(github)


def test_discover_pull_request_prefers_the_recorded_open_match_over_a_merged_one(
    github: GitHubClient, transport: FakeTransport
) -> None:
    transport.queue(
        "GET",
        LIST_PATH,
        GitHubResponse(
            200,
            [list_payload(number=14, state="closed"), list_payload(number=15)],
        ),
    )

    discovered = _discover(github, prefer=lambda number: number == 15)

    assert discovered is not None
    assert (discovered.number, discovered.state) == (15, "open")
    # Tier 1 settles on the recorded open match before any re-read.
    assert len(transport.calls) == 1


def test_discover_pull_request_never_prefers_a_recorded_closed_unmerged_match(
    github: GitHubClient, transport: FakeTransport
) -> None:
    """Critique I1: a recorded closed-unmerged match does not compete; the
    unrecorded open one is returned (for the caller to judge as foreign)."""

    transport.queue(
        "GET",
        LIST_PATH,
        GitHubResponse(
            200,
            [list_payload(number=14, state="closed"), list_payload(number=15)],
        ),
    )
    transport.queue("GET", PULLS_PATH, _closed_read(14, merged=False))

    discovered = _discover(github, prefer=lambda number: number == 14)

    assert discovered is not None
    assert (discovered.number, discovered.state) == (15, "open")


def test_discover_pull_request_prefers_the_recorded_merged_match(
    github: GitHubClient, transport: FakeTransport
) -> None:
    transport.queue(
        "GET",
        LIST_PATH,
        GitHubResponse(
            200,
            [
                list_payload(number=14, state="closed"),
                list_payload(number=15, state="closed"),
            ],
        ),
    )
    transport.queue("GET", PULLS_PATH, _closed_read(14, merged=True))
    transport.queue("GET", f"{LIST_PATH}/15", _closed_read(15, merged=True))

    discovered = _discover(github, prefer=lambda number: number == 15)

    assert discovered is not None
    assert (discovered.number, discovered.merged) == (15, True)


def test_discover_pull_request_fails_closed_on_a_bad_closed_re_read(
    github: GitHubClient, transport: FakeTransport
) -> None:
    """Critique M4: a stale re-read of any closed match fails the lookup."""

    transport.queue(
        "GET",
        LIST_PATH,
        GitHubResponse(
            200,
            [list_payload(number=14, state="closed"), list_payload(number=15)],
        ),
    )
    transport.queue(
        "GET",
        PULLS_PATH,
        GitHubResponse(
            200,
            pull_payload(
                number=14,
                state="closed",
                head={
                    "sha": OLD_HEAD,
                    "ref": "feature/eng-9",
                    "repo": {"full_name": REPOSITORY},
                },
            ),
        ),
    )

    with pytest.raises(GitHubError, match="stale"):
        _discover(github)


def test_discover_pull_request_prefers_the_merged_match_over_a_closed_unmerged_one(
    github: GitHubClient, transport: FakeTransport
) -> None:
    transport.queue(
        "GET",
        LIST_PATH,
        GitHubResponse(
            200,
            [
                list_payload(number=14, state="closed"),
                list_payload(number=15, state="closed"),
            ],
        ),
    )
    transport.queue("GET", PULLS_PATH, _closed_read(14, merged=False))
    transport.queue("GET", f"{LIST_PATH}/15", _closed_read(15, merged=True))

    discovered = _discover(github)

    assert discovered is not None
    assert (discovered.number, discovered.merged, discovered.merge_sha) == (
        15,
        True,
        MERGE_SHA,
    )


@pytest.mark.parametrize(
    ("state", "merged"),
    [("open", False), ("closed", True), ("closed", False)],
    ids=["two-open", "two-merged", "two-closed-unmerged"],
)
def test_discover_pull_request_keeps_genuine_ambiguity(
    github: GitHubClient, transport: FakeTransport, state: str, merged: bool
) -> None:
    transport.queue(
        "GET",
        LIST_PATH,
        GitHubResponse(
            200,
            [
                list_payload(number=14, state=state),
                list_payload(number=15, state=state),
            ],
        ),
    )
    transport.queue("GET", PULLS_PATH, _closed_read(14, merged=merged))
    transport.queue("GET", f"{LIST_PATH}/15", _closed_read(15, merged=merged))

    with pytest.raises(MergeAmbiguous, match="more than one"):
        _discover(github)


def test_discover_pull_request_prefers_the_one_recorded_match(
    github: GitHubClient, transport: FakeTransport
) -> None:
    """Two open matches are ambiguous alone; the caller's recorded
    ownership names one of them."""

    transport.queue(
        "GET",
        LIST_PATH,
        GitHubResponse(200, [list_payload(number=14), list_payload(number=15)]),
    )

    discovered = _discover(github, prefer=lambda number: number == 15)

    assert discovered is not None
    assert discovered.number == 15


def test_discover_pull_request_orders_several_recorded_matches_by_state(
    github: GitHubClient, transport: FakeTransport
) -> None:
    """Both recorded (the #3830/#3834 shape once INFRA-566 journals the
    refused create): the open one wins over the closed-unmerged one, and a
    third, unrecorded open match does not compete."""

    transport.queue(
        "GET",
        LIST_PATH,
        GitHubResponse(
            200,
            [
                list_payload(number=14, state="closed"),
                list_payload(number=15),
                list_payload(number=16),
            ],
        ),
    )

    discovered = _discover(github, prefer=lambda number: number in (14, 15))

    assert discovered is not None
    assert (discovered.number, discovered.state) == (15, "open")


def test_merge_refuses_changed_head(
    github: GitHubClient, transport: FakeTransport
) -> None:
    transport.queue("GET", PULLS_PATH, GitHubResponse(200, pull_payload()))
    with pytest.raises(MergeBlocked, match="head changed"):
        merge(github, expected_head_sha=OLD_HEAD)
    assert transport.merge_calls() == []


@pytest.mark.parametrize(
    "overrides,reason",
    [
        ({"state": "closed"}, "not open"),
        ({"draft": True}, "draft"),
        ({"mergeable": False}, "mergeable"),
        (
            {"base": {"ref": "develop", "repo": {"full_name": REPOSITORY}}},
            "base",
        ),
        (
            {
                "head": {
                    "sha": HEAD,
                    "ref": "feature/other",
                    "repo": {"full_name": REPOSITORY},
                }
            },
            "branch",
        ),
        (
            {
                "head": {
                    "sha": HEAD,
                    "ref": "feature/eng-9",
                    "repo": {"full_name": "fork/demo"},
                }
            },
            "repository",
        ),
    ],
)
def test_merge_fails_closed_on_wrong_pull_identity(
    github: GitHubClient,
    transport: FakeTransport,
    overrides: dict[str, Any],
    reason: str,
) -> None:
    transport.queue("GET", PULLS_PATH, GitHubResponse(200, pull_payload(**overrides)))
    with pytest.raises(MergeBlocked, match=reason):
        merge(github)
    assert transport.merge_calls() == []


def test_merge_raises_typed_mergeability_unknown_when_still_null_on_reread(
    github: GitHubClient, transport: FakeTransport
) -> None:
    """INFRA-498: ``mergeable: null`` gets one bounded re-read (a second
    queued GET), and is still ``null`` -- a typed
    :class:`MergeMergeabilityUnknown`, never the generic ``not cleanly
    mergeable`` :class:`MergeBlocked` a real conflict raises."""

    transport.queue(
        "GET", PULLS_PATH, GitHubResponse(200, pull_payload(mergeable=None))
    )
    transport.queue(
        "GET", PULLS_PATH, GitHubResponse(200, pull_payload(mergeable=None))
    )
    with pytest.raises(MergeMergeabilityUnknown, match="not computed"):
        merge(github)
    assert transport.merge_calls() == []


def test_merge_sends_exact_expected_sha_and_method(
    github: GitHubClient, transport: FakeTransport
) -> None:
    transport.queue("GET", PULLS_PATH, GitHubResponse(200, pull_payload()))
    transport.queue(
        "PUT", MERGE_PATH, GitHubResponse(200, {"merged": True, "sha": MERGE_SHA})
    )
    result = merge(github)
    assert result.merge_sha == MERGE_SHA
    assert result.already_merged is False
    assert transport.merge_calls() == [
        ("PUT", MERGE_PATH, None, {"sha": HEAD, "merge_method": "squash"})
    ]


def test_merge_race_conflict_fails_closed(
    github: GitHubClient, transport: FakeTransport
) -> None:
    transport.queue("GET", PULLS_PATH, GitHubResponse(200, pull_payload()))
    transport.queue(
        "PUT", MERGE_PATH, GitHubResponse(409, {"message": "Head branch was modified"})
    )
    with pytest.raises(MergeRaceLost, match="head"):
        merge(github)


def test_merge_405_is_a_bounded_wait_then_a_head_guarded_retry(
    github: GitHubClient,
    transport: FakeTransport,
    journal: MergeEffectJournal,
    clock: Clock,
) -> None:
    """INFRA-403: 405 is what GitHub answers for "merge already in
    progress"; it is a wait under the attempt's lease, never a verdict."""

    transport.queue("GET", PULLS_PATH, GitHubResponse(200, pull_payload()))
    transport.queue(
        "PUT",
        MERGE_PATH,
        GitHubResponse(405, {"message": "Merge already in progress"}),
    )
    with pytest.raises(MergeOutcomePending, match=r"405.*already in progress") as wait:
        merge(github)
    effect = journal.get(EFFECT_ID)
    assert effect.state == "attempted"
    assert wait.value.retry_after == effect.claim_expires_at
    assert effect.claim_expires_at == (
        clock.now() + timedelta(seconds=MERGE_OUTCOME_WAIT_SECONDS)
    ).isoformat()
    # While the lease is live nobody sends a second merge.
    transport.queue("GET", PULLS_PATH, GitHubResponse(200, pull_payload()))
    with pytest.raises(MergeInFlight) as held:
        merge(github)
    assert held.value.retry_after == effect.claim_expires_at
    assert len(transport.merge_calls()) == 1
    # Still open and unmerged at the expected head after the lease: retry.
    clock.advance(MERGE_OUTCOME_WAIT_SECONDS + 1)
    transport.queue("GET", PULLS_PATH, GitHubResponse(200, pull_payload()))
    transport.queue(
        "PUT", MERGE_PATH, GitHubResponse(200, {"merged": True, "sha": MERGE_SHA})
    )
    assert merge(github).merge_sha == MERGE_SHA
    assert len(transport.merge_calls()) == 2
    assert journal.get(EFFECT_ID).state == "completed"


def test_definitive_merged_false_releases_for_safe_retry(
    github: GitHubClient,
    transport: FakeTransport,
    journal: MergeEffectJournal,
) -> None:
    """A structurally valid merged=false proves no mutation happened."""

    transport.queue("GET", PULLS_PATH, GitHubResponse(200, pull_payload()))
    transport.queue(
        "PUT", MERGE_PATH, GitHubResponse(200, {"merged": False, "sha": MERGE_SHA})
    )
    with pytest.raises(GitHubError, match="no merge"):
        merge(github)
    effect = journal.get(EFFECT_ID)
    assert effect.state == "pending"
    assert effect.claim_token is None
    transport.queue("GET", PULLS_PATH, GitHubResponse(200, pull_payload()))
    transport.queue(
        "PUT", MERGE_PATH, GitHubResponse(200, {"merged": True, "sha": MERGE_SHA})
    )
    result = merge(github)
    assert result.merge_sha == MERGE_SHA
    assert len(transport.merge_calls()) == 2


@pytest.mark.parametrize(
    "payload",
    [
        {"merged": True, "sha": "not-a-sha"},
        {"merged": True},
        {"sha": MERGE_SHA},
        {"merged": "yes", "sha": MERGE_SHA},
        ["merged"],
        "merged",
        None,
    ],
)
def test_unprovable_200_success_is_a_bounded_wait(
    github: GitHubClient,
    transport: FakeTransport,
    journal: MergeEffectJournal,
    payload: Any,
) -> None:
    """A 200 that cannot prove commit identity may conceal a mutation: the
    row keeps its lease and the pull request is read again (INFRA-403)."""

    transport.queue("GET", PULLS_PATH, GitHubResponse(200, pull_payload()))
    transport.queue("PUT", MERGE_PATH, GitHubResponse(200, payload))
    with pytest.raises(MergeOutcomePending, match="malformed") as wait:
        merge(github)
    effect = journal.get(EFFECT_ID)
    assert effect.state == "attempted"
    assert wait.value.retry_after == effect.claim_expires_at
    transport.queue("GET", PULLS_PATH, GitHubResponse(200, pull_payload()))
    with pytest.raises(MergeInFlight):
        merge(github)
    assert len(transport.merge_calls()) == 1


def test_unknown_status_keeps_the_mutation_fence(
    github: GitHubClient,
    transport: FakeTransport,
    journal: MergeEffectJournal,
) -> None:
    transport.queue("GET", PULLS_PATH, GitHubResponse(200, pull_payload()))
    transport.queue("PUT", MERGE_PATH, GitHubResponse(500, {"message": "oops"}))
    # INFRA-403 (C2): every refusal shape is re-read once, and the first
    # attempt -- nothing durable says this merge was ever sent before --
    # is always the bounded wait, never the terminal refusal.
    transport.queue("GET", PULLS_PATH, GitHubResponse(200, pull_payload()))
    with pytest.raises(MergeOutcomePending, match="500"):
        merge(github)
    assert journal.get(EFFECT_ID).state == "attempted"


def test_completed_effect_replays_without_second_mutation(
    github: GitHubClient, transport: FakeTransport
) -> None:
    transport.queue("GET", PULLS_PATH, GitHubResponse(200, pull_payload()))
    transport.queue(
        "PUT", MERGE_PATH, GitHubResponse(200, {"merged": True, "sha": MERGE_SHA})
    )
    first = merge(github)
    second = merge(github)
    assert second.merge_sha == first.merge_sha == MERGE_SHA
    assert second.already_merged is True
    assert len(transport.merge_calls()) == 1


@pytest.mark.parametrize(
    "overrides",
    [
        {"repository": "j-paterson/other", "number": 14},
        {"number": 15},
        {"expected_head_sha": OLD_HEAD},
        {"expected_head_ref": "feature/other"},
        {"expected_base": "develop"},
        {"merge_method": "merge"},
    ],
)
def test_completed_replay_conflicts_on_any_changed_binding_field(
    github: GitHubClient, transport: FakeTransport, overrides: dict[str, Any]
) -> None:
    """Same effect id with any changed immutable field must never replay."""

    transport.queue("GET", PULLS_PATH, GitHubResponse(200, pull_payload()))
    transport.queue(
        "PUT", MERGE_PATH, GitHubResponse(200, {"merged": True, "sha": MERGE_SHA})
    )
    merge(github)
    calls_before = len(transport.calls)
    with pytest.raises(GitHubError, match="effect"):
        merge(github, **overrides)
    assert len(transport.calls) == calls_before


def test_pending_replay_conflicts_on_changed_branch_with_same_sha(
    github: GitHubClient,
    transport: FakeTransport,
    journal: MergeEffectJournal,
) -> None:
    journal.claim(EFFECT_ID, request=MERGE_REQUEST)
    with pytest.raises(GitHubError, match="effect"):
        merge(github, expected_head_ref="feature/other")
    assert transport.calls == []


def test_pending_intent_then_merged_pull_is_left_to_the_settle_path(
    github: GitHubClient,
    transport: FakeTransport,
    journal: MergeEffectJournal,
) -> None:
    """The adapter never adopts a merge itself and never merges again: the
    settle path completes the row from its own read (INFRA-403)."""

    journal.claim(EFFECT_ID, request=MERGE_REQUEST)
    payload = pull_payload(merged=True, state="closed", merge_commit_sha=MERGE_SHA)
    transport.queue("GET", PULLS_PATH, GitHubResponse(200, payload))
    with pytest.raises(MergeOutcomePending, match="already merged"):
        merge(github)
    assert transport.merge_calls() == []
    assert journal.get(EFFECT_ID).state == "pending"


@pytest.mark.parametrize(
    "overrides,reason",
    [
        (
            {"base": {"ref": "develop", "repo": {"full_name": REPOSITORY}}},
            "base",
        ),
        (
            {
                "head": {
                    "sha": HEAD,
                    "ref": "feature/other",
                    "repo": {"full_name": REPOSITORY},
                }
            },
            "branch",
        ),
        (
            {
                "head": {
                    "sha": HEAD,
                    "ref": "feature/eng-9",
                    "repo": {"full_name": "fork/demo"},
                }
            },
            "repository",
        ),
        (
            {
                "head": {
                    "sha": OLD_HEAD,
                    "ref": "feature/eng-9",
                    "repo": {"full_name": REPOSITORY},
                }
            },
            "head",
        ),
    ],
)
def test_merged_pull_identity_is_validated_before_any_recovery(
    github: GitHubClient,
    transport: FakeTransport,
    journal: MergeEffectJournal,
    overrides: dict[str, Any],
    reason: str,
) -> None:
    journal.claim(EFFECT_ID, request=MERGE_REQUEST)
    payload = pull_payload(
        merged=True, state="closed", merge_commit_sha=MERGE_SHA, **overrides
    )
    transport.queue("GET", PULLS_PATH, GitHubResponse(200, payload))
    with pytest.raises(MergeBlocked, match=reason):
        merge(github)
    assert transport.merge_calls() == []


def test_already_merged_pull_without_effect_is_foreign(
    github: GitHubClient, transport: FakeTransport
) -> None:
    payload = pull_payload(merged=True, state="closed", merge_commit_sha=MERGE_SHA)
    transport.queue("GET", PULLS_PATH, GitHubResponse(200, payload))
    with pytest.raises(MergeBlocked, match="outside"):
        merge(github)
    assert transport.merge_calls() == []


def test_competing_effect_id_for_same_candidate_cannot_mutate(
    database: Database, transport: FakeTransport, github: GitHubClient
) -> None:
    """One canonical owner per repository/PR/exact head across effect ids."""

    transport.queue("GET", PULLS_PATH, GitHubResponse(200, pull_payload()))
    transport.queue(
        "PUT", MERGE_PATH, GitHubResponse(200, {"merged": True, "sha": MERGE_SHA})
    )
    merge(github)

    competing_transport = FakeTransport()
    # The competitor observes a stale still-open pull request.
    competing_transport.queue(
        "GET", PULLS_PATH, GitHubResponse(200, pull_payload())
    )
    competitor = GitHubClient(
        transport=competing_transport,
        journal=MergeEffectJournal(database, now=lambda: NOW),
    )
    with pytest.raises(GitHubError, match="own"):
        competitor.merge(
            REPOSITORY,
            14,
            expected_head_sha=HEAD,
            expected_head_ref="feature/eng-9",
            expected_base="main",
            effect_id="competing-effect",
        )
    assert competing_transport.merge_calls() == []


def test_two_connections_race_yields_one_owner_and_one_mutation(
    tmp_path: Path,
) -> None:
    """Two real connections, two effect ids, one candidate: one PUT total."""

    db_path = tmp_path / "state.db"
    Database.open(db_path).close()
    barrier = threading.Barrier(2)
    results: dict[str, tuple[str, int]] = {}

    def attempt(name: str, effect_id: str) -> None:
        database = Database.open(db_path)
        transport = FakeTransport()
        transport.queue("GET", PULLS_PATH, GitHubResponse(200, pull_payload()))
        transport.queue(
            "PUT",
            MERGE_PATH,
            GitHubResponse(200, {"merged": True, "sha": MERGE_SHA}),
        )
        client = GitHubClient(
            transport=transport,
            journal=MergeEffectJournal(database, now=lambda: NOW),
        )
        barrier.wait()
        try:
            client.merge(
                REPOSITORY,
                14,
                expected_head_sha=HEAD,
                expected_head_ref="feature/eng-9",
                expected_base="main",
                effect_id=effect_id,
            )
            results[name] = ("merged", len(transport.merge_calls()))
        except GitHubError:
            results[name] = ("blocked", len(transport.merge_calls()))
        finally:
            database.close()

    threads = [
        threading.Thread(target=attempt, args=(f"worker-{index}", f"effect-{index}"))
        for index in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(state for state, _ in results.values()) == ["blocked", "merged"]
    assert sum(mutations for _, mutations in results.values()) == 1


def test_live_claim_same_effect_fails_closed_in_flight(
    github: GitHubClient,
    transport: FakeTransport,
    journal: MergeEffectJournal,
) -> None:
    """A live pending claim means another attempt owns the mutation."""

    journal.claim(EFFECT_ID, request=MERGE_REQUEST)
    transport.queue("GET", PULLS_PATH, GitHubResponse(200, pull_payload()))
    with pytest.raises(MergeInFlight, match="in flight"):
        merge(github)
    assert transport.merge_calls() == []


def test_expired_lease_reclaims_after_restart_with_open_pull(
    database: Database, clock: Clock
) -> None:
    """A crashed owner's expired lease permits one safe exact-head retry."""

    crashed = MergeEffectJournal(database, now=clock.now, lease_seconds=300)
    crashed.claim(EFFECT_ID, request=MERGE_REQUEST)
    clock.advance(301)
    restarted = MergeEffectJournal(database, now=clock.now, lease_seconds=300)
    transport = FakeTransport()
    transport.queue("GET", PULLS_PATH, GitHubResponse(200, pull_payload()))
    transport.queue(
        "PUT", MERGE_PATH, GitHubResponse(200, {"merged": True, "sha": MERGE_SHA})
    )
    client = GitHubClient(transport=transport, journal=restarted)
    result = client.merge(
        REPOSITORY,
        14,
        expected_head_sha=HEAD,
        expected_head_ref="feature/eng-9",
        expected_base="main",
        effect_id=EFFECT_ID,
    )
    assert result.merge_sha == MERGE_SHA
    assert result.already_merged is False
    assert restarted.get(EFFECT_ID).state == "completed"


def test_stale_token_cannot_complete_or_alter_the_row(
    journal: MergeEffectJournal, clock: Clock
) -> None:
    first = journal.claim(EFFECT_ID, request=MERGE_REQUEST)
    clock.advance(301)
    second = journal.claim(EFFECT_ID, request=MERGE_REQUEST)
    assert first.token != second.token
    with pytest.raises(GitHubError, match="stale"):
        journal.mark_attempted(EFFECT_ID, token=first.token)
    with pytest.raises(GitHubError, match="stale"):
        journal.complete(
            EFFECT_ID, {"merged": True, "sha": MERGE_SHA}, token=first.token
        )
    assert journal.get(EFFECT_ID).state == "pending"
    journal.release(EFFECT_ID, token=first.token)
    assert journal.get(EFFECT_ID).claim_token == second.token
    journal.mark_attempted(EFFECT_ID, token=second.token)
    with pytest.raises(GitHubError, match="stale"):
        journal.complete(
            EFFECT_ID, {"merged": True, "sha": MERGE_SHA}, token=first.token
        )
    journal.complete(
        EFFECT_ID, {"merged": True, "sha": MERGE_SHA}, token=second.token
    )
    assert journal.get(EFFECT_ID).state == "completed"


def test_completion_requires_the_attempted_boundary_state(
    journal: MergeEffectJournal,
) -> None:
    """A claim that never reached the mutation boundary cannot complete."""

    claim = journal.claim(EFFECT_ID, request=MERGE_REQUEST)
    with pytest.raises(GitHubError, match="stale"):
        journal.complete(
            EFFECT_ID, {"merged": True, "sha": MERGE_SHA}, token=claim.token
        )
    assert journal.get(EFFECT_ID).state == "pending"


def test_attempted_row_is_held_for_its_lease_then_reclaimable(
    database: Database, clock: Clock
) -> None:
    """INFRA-403: an attempt owns its row for the outcome wait, across a
    restart; after it, the row is reclaimed for a head-guarded retry --
    no state survives that only an operator could clear."""

    journal = MergeEffectJournal(database, now=clock.now, lease_seconds=300)
    claim = journal.claim(EFFECT_ID, request=MERGE_REQUEST)
    expires = journal.mark_attempted(EFFECT_ID, token=claim.token)
    clock.advance(MERGE_OUTCOME_WAIT_SECONDS - 1)
    restarted = MergeEffectJournal(database, now=clock.now, lease_seconds=300)
    with pytest.raises(MergeInFlight) as held:
        restarted.claim(EFFECT_ID, request=MERGE_REQUEST)
    assert held.value.retry_after == expires
    assert restarted.get(EFFECT_ID).state == "attempted"
    clock.advance(2)
    reclaimed = restarted.claim(EFFECT_ID, request=MERGE_REQUEST)
    assert reclaimed.token is not None and reclaimed.token != claim.token
    assert restarted.get(EFFECT_ID).state == "pending"
    # The superseded attempt can no longer complete or release the row.
    with pytest.raises(GitHubError, match="stale"):
        restarted.complete(
            EFFECT_ID, {"merged": True, "sha": MERGE_SHA}, token=claim.token
        )
    restarted.release(EFFECT_ID, token=claim.token)
    assert restarted.get(EFFECT_ID).claim_token == reclaimed.token


def test_mark_attempted_requires_the_exact_live_token(
    journal: MergeEffectJournal,
) -> None:
    journal.claim(EFFECT_ID, request=MERGE_REQUEST)
    with pytest.raises(GitHubError, match="stale"):
        journal.mark_attempted(EFFECT_ID, token="not-the-token")
    assert journal.get(EFFECT_ID).state == "pending"


@pytest.mark.parametrize("lease", [0.0, -1.0])
def test_journal_requires_a_positive_lease_duration(
    database: Database, lease: float
) -> None:
    with pytest.raises(ValueError, match="positive"):
        MergeEffectJournal(database, lease_seconds=lease)


@dataclass
class SlowPutTransport:
    """Delegate transport whose PUT blocks until released."""

    inner: FakeTransport
    put_started: threading.Event
    put_release: threading.Event

    def request(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, str] | None = None,
        body: Mapping[str, Any] | None = None,
    ) -> GitHubResponse:
        if method == "PUT":
            self.put_started.set()
            assert self.put_release.wait(timeout=10)
        return self.inner.request(method, path, query=query, body=body)

    def merge_calls(self) -> list[Any]:
        return self.inner.merge_calls()


def test_slow_put_owner_keeps_exclusive_mutation_after_lease_expiry(
    tmp_path: Path,
) -> None:
    """Reviewer probe: a running PUT owns the row for the whole outcome
    wait (longer than any transport timeout), so nobody sends a second."""

    db_path = tmp_path / "state.db"
    Database.open(db_path).close()
    clock = Clock(NOW)
    put_started = threading.Event()
    put_release = threading.Event()
    outcome: dict[str, Any] = {}

    def owner_a() -> None:
        database = Database.open(db_path)
        inner = FakeTransport()
        inner.queue("GET", PULLS_PATH, GitHubResponse(200, pull_payload()))
        inner.queue(
            "PUT",
            MERGE_PATH,
            GitHubResponse(200, {"merged": True, "sha": MERGE_SHA}),
        )
        client = GitHubClient(
            transport=SlowPutTransport(inner, put_started, put_release),
            journal=MergeEffectJournal(
                database, now=clock.now, lease_seconds=300
            ),
        )
        try:
            outcome["result"] = client.merge(
                REPOSITORY,
                14,
                expected_head_sha=HEAD,
                expected_head_ref="feature/eng-9",
                expected_base="main",
                effect_id=EFFECT_ID,
            )
            outcome["puts"] = len(inner.merge_calls())
        finally:
            database.close()

    thread = threading.Thread(target=owner_a)
    thread.start()
    try:
        assert put_started.wait(timeout=10)
        clock.advance(301)
        database_b = Database.open(db_path)
        try:
            transport_b = FakeTransport()
            transport_b.queue(
                "GET", PULLS_PATH, GitHubResponse(200, pull_payload())
            )
            client_b = GitHubClient(
                transport=transport_b,
                journal=MergeEffectJournal(
                    database_b, now=clock.now, lease_seconds=300
                ),
            )
            with pytest.raises(MergeInFlight):
                client_b.merge(
                    REPOSITORY,
                    14,
                    expected_head_sha=HEAD,
                    expected_head_ref="feature/eng-9",
                    expected_base="main",
                    effect_id=EFFECT_ID,
                )
            assert transport_b.merge_calls() == []
        finally:
            database_b.close()
    finally:
        put_release.set()
        thread.join()

    assert outcome["result"].merge_sha == MERGE_SHA
    assert outcome["result"].already_merged is False
    assert outcome["puts"] == 1


def test_definitive_rejection_releases_claim_and_allows_retry(
    github: GitHubClient,
    transport: FakeTransport,
    journal: MergeEffectJournal,
) -> None:
    """A definitive GitHub rejection frees the lease for a fresh attempt."""

    transport.queue("GET", PULLS_PATH, GitHubResponse(200, pull_payload()))
    transport.queue(
        "PUT", MERGE_PATH, GitHubResponse(409, {"message": "Head was modified"})
    )
    with pytest.raises(MergeRaceLost):
        merge(github)
    effect = journal.get(EFFECT_ID)
    assert effect.state == "pending"
    assert effect.claim_token is None
    transport.queue("GET", PULLS_PATH, GitHubResponse(200, pull_payload()))
    transport.queue(
        "PUT", MERGE_PATH, GitHubResponse(200, {"merged": True, "sha": MERGE_SHA})
    )
    result = merge(github)
    assert result.merge_sha == MERGE_SHA
    assert len(transport.merge_calls()) == 2


def test_transport_failure_is_a_bounded_wait_and_never_a_second_merge(
    database: Database, clock: Clock
) -> None:
    """An unknown mutation outcome keeps the row under its lease; a merged
    pull request is never merged again (INFRA-403)."""

    journal = MergeEffectJournal(database, now=clock.now, lease_seconds=300)
    transport = FakeTransport()
    transport.queue("GET", PULLS_PATH, GitHubResponse(200, pull_payload()))
    transport.queue("PUT", MERGE_PATH, RuntimeError("connection reset"))
    client = GitHubClient(transport=transport, journal=journal)

    def attempt() -> Any:
        return client.merge(
            REPOSITORY,
            14,
            expected_head_sha=HEAD,
            expected_head_ref="feature/eng-9",
            expected_base="main",
            effect_id=EFFECT_ID,
        )

    with pytest.raises(MergeOutcomePending, match=r"unknown.*RuntimeError") as wait:
        attempt()
    effect = journal.get(EFFECT_ID)
    assert effect.state == "attempted"
    assert effect.claim_token is not None
    assert wait.value.retry_after == effect.claim_expires_at

    # Inside the lease another attempt waits without any merge call.
    transport.queue("GET", PULLS_PATH, GitHubResponse(200, pull_payload()))
    with pytest.raises(MergeInFlight):
        attempt()

    # GitHub finished the merge meanwhile: the adapter sends nothing and
    # leaves the adoption to the settle path's own read.
    clock.advance(MERGE_OUTCOME_WAIT_SECONDS + 1)
    merged = pull_payload(merged=True, state="closed", merge_commit_sha=MERGE_SHA)
    transport.queue("GET", PULLS_PATH, GitHubResponse(200, merged))
    with pytest.raises(MergeOutcomePending, match="already merged"):
        attempt()
    assert journal.get(EFFECT_ID).state == "attempted"
    assert len(transport.merge_calls()) == 1


def test_same_effect_two_connection_race_sends_exactly_one_put(
    tmp_path: Path,
) -> None:
    """Two real connections sharing one effect id produce one PUT total."""

    db_path = tmp_path / "state.db"
    Database.open(db_path).close()
    barrier = threading.Barrier(2)
    results: dict[str, tuple[str, int]] = {}

    def attempt(name: str) -> None:
        database = Database.open(db_path)
        transport = FakeTransport()
        transport.queue("GET", PULLS_PATH, GitHubResponse(200, pull_payload()))
        transport.queue(
            "PUT",
            MERGE_PATH,
            GitHubResponse(200, {"merged": True, "sha": MERGE_SHA}),
        )
        client = GitHubClient(
            transport=transport,
            journal=MergeEffectJournal(
                database, now=lambda: NOW, lease_seconds=300
            ),
        )
        barrier.wait()
        try:
            result = client.merge(
                REPOSITORY,
                14,
                expected_head_sha=HEAD,
                expected_head_ref="feature/eng-9",
                expected_base="main",
                effect_id=EFFECT_ID,
            )
            state = "replayed" if result.already_merged else "merged"
            results[name] = (state, len(transport.merge_calls()))
        except GitHubError:
            results[name] = ("blocked", len(transport.merge_calls()))
        finally:
            database.close()

    threads = [
        threading.Thread(target=attempt, args=(f"worker-{index}",))
        for index in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    states = sorted(state for state, _ in results.values())
    assert states in (["blocked", "merged"], ["merged", "replayed"])
    assert sum(mutations for _, mutations in results.values()) == 1


def test_linear_external_effects_are_unaffected_by_merge_journal(
    database: Database, journal: MergeEffectJournal
) -> None:
    """The dedicated merge journal never touches Linear's effect journal."""

    store = ExternalEffectStore(database)
    store.begin("shared-id", target="ENG-9", request={"status": "Done"})
    claim = journal.claim("shared-id", request=MERGE_REQUEST)
    assert store.get("shared-id").request == {"status": "Done"}
    assert journal.get("shared-id").request == MERGE_REQUEST
    journal.mark_attempted("shared-id", token=claim.token)
    journal.complete(
        "shared-id", {"merged": True, "sha": MERGE_SHA}, token=claim.token
    )
    assert store.get("shared-id").state == "pending"


@pytest.mark.parametrize(
    "repository,number,sha",
    [
        ("no-slash", 14, HEAD),
        ("-evil/demo", 14, HEAD),
        (REPOSITORY, 0, HEAD),
        (REPOSITORY, 14, "HEAD"),
    ],
)
def test_merge_validates_identity_before_any_call(
    github: GitHubClient,
    transport: FakeTransport,
    repository: str,
    number: int,
    sha: str,
) -> None:
    with pytest.raises(GitHubError):
        github.merge(
            repository,
            number,
            expected_head_sha=sha,
            expected_head_ref="feature/eng-9",
            expected_base="main",
            effect_id="effect-1",
        )
    assert transport.calls == []


# --- INFRA-381: candidate pull-request publication -------------------------

NEW_PR_NUMBER = 21

PUBLICATION_REQUEST = {
    "head_ref": "feature/eng-9",
    "base_ref": "main",
    "head_sha": HEAD,
    "title": "INFRA-381 candidate",
    "body": "Automated candidate publication.",
}


def create_response_payload(**overrides: Any) -> dict[str, Any]:
    payload = pull_payload(number=NEW_PR_NUMBER, mergeable=None)
    payload.update(overrides)
    return payload


@pytest.fixture
def publication_journal(
    database: Database, clock: Clock
) -> PullPublicationJournal:
    return PullPublicationJournal(database, now=clock.now, lease_seconds=300)


def claim_publication(
    journal: PullPublicationJournal, **overrides: Any
) -> PullPublicationClaim:
    arguments: dict[str, Any] = {
        "project_key": "demo",
        "repository": REPOSITORY,
        "head_ref": "feature/eng-9",
        "head_sha": HEAD,
        "base_ref": "main",
        "first_event_id": "event-1",
        "request": PUBLICATION_REQUEST,
    }
    arguments.update(overrides)
    project_key = arguments.pop("project_key")
    repository = arguments.pop("repository")
    head_ref = arguments.pop("head_ref")
    head_sha = arguments.pop("head_sha")
    return journal.claim(project_key, repository, head_ref, head_sha, **arguments)


def test_create_pull_request_parses_validated_response(
    github: GitHubClient, transport: FakeTransport
) -> None:
    transport.queue("POST", LIST_PATH, GitHubResponse(201, create_response_payload()))
    pull = github.create_pull_request(
        REPOSITORY,
        head_ref="feature/eng-9",
        base_ref="main",
        head_sha=HEAD,
        title="INFRA-381 candidate",
        body="Automated candidate publication.",
    )
    assert pull.number == NEW_PR_NUMBER
    assert pull.head_sha == HEAD
    assert pull.head_ref == "feature/eng-9"
    assert pull.base_ref == "main"
    assert pull.state == "open"
    assert transport.calls == [
        (
            "POST",
            LIST_PATH,
            None,
            {
                "head": "feature/eng-9",
                "base": "main",
                "title": "INFRA-381 candidate",
                "body": "Automated candidate publication.",
            },
        )
    ]


@pytest.mark.parametrize(
    "overrides,field",
    [
        (
            {
                "head": {
                    "sha": OLD_HEAD,
                    "ref": "feature/eng-9",
                    "repo": {"full_name": REPOSITORY},
                }
            },
            "head_sha",
        ),
        (
            {
                "head": {
                    "sha": HEAD,
                    "ref": "feature/other",
                    "repo": {"full_name": REPOSITORY},
                }
            },
            "head_ref",
        ),
        (
            {"base": {"ref": "develop", "repo": {"full_name": REPOSITORY}}},
            "base_ref",
        ),
        (
            {
                "head": {
                    "sha": HEAD,
                    "ref": "feature/eng-9",
                    "repo": {"full_name": "fork/demo"},
                }
            },
            "head_repository",
        ),
        (
            {"base": {"ref": "main", "repo": {"full_name": "fork/demo"}}},
            "base_repository",
        ),
    ],
)
def test_create_pull_request_refuses_mismatched_response_identity(
    github: GitHubClient,
    transport: FakeTransport,
    overrides: dict[str, Any],
    field: str,
) -> None:
    transport.queue(
        "POST", LIST_PATH, GitHubResponse(201, create_response_payload(**overrides))
    )
    with pytest.raises(PullRequestPublicationMismatch, match=field):
        github.create_pull_request(
            REPOSITORY,
            head_ref="feature/eng-9",
            base_ref="main",
            head_sha=HEAD,
            title="INFRA-381 candidate",
            body="body",
        )


def test_create_pull_request_foreign_base_repository_is_a_definitive_mismatch(
    github: GitHubClient, transport: FakeTransport
) -> None:
    """INFRA-381 correction af0d84c0 packet 5: a COMPLETE, well-formed
    response naming a foreign ``base.repo`` is a CONFIRMED wrong outcome
    -- ``PullRequestPublicationMismatch`` -- never the shared parser's
    generic ``GitHubError`` (which ``create_pull_request`` would wrap as
    the "outcome unknown" ``GitHubMalformedPublicationResponse``). Prior
    packet 4 conflated the two: this exact payload used to be refused
    through the same generic path a structurally incomplete response
    takes, which durably hid a proven-wrong repository as merely
    'attempted'/unknown instead of a definitive mismatch."""

    transport.queue(
        "POST",
        LIST_PATH,
        GitHubResponse(
            201,
            create_response_payload(
                base={"ref": "main", "repo": {"full_name": "fork/demo"}}
            ),
        ),
    )
    with pytest.raises(
        PullRequestPublicationMismatch, match="base_repository"
    ) as excinfo:
        github.create_pull_request(
            REPOSITORY,
            head_ref="feature/eng-9",
            base_ref="main",
            head_sha=HEAD,
            title="INFRA-381 candidate",
            body="body",
        )
    assert not isinstance(excinfo.value, GitHubMalformedPublicationResponse)


def test_create_pull_request_422_already_exists_is_typed(
    github: GitHubClient, transport: FakeTransport
) -> None:
    transport.queue(
        "POST",
        LIST_PATH,
        GitHubResponse(
            422,
            {
                "message": "Validation Failed",
                "errors": [
                    {
                        "resource": "PullRequest",
                        "code": "custom",
                        "message": (
                            "A pull request already exists for "
                            "j-paterson:feature/eng-9."
                        ),
                    }
                ],
            },
        ),
    )
    with pytest.raises(PullRequestAlreadyExists, match="already exists"):
        github.create_pull_request(
            REPOSITORY,
            head_ref="feature/eng-9",
            base_ref="main",
            head_sha=HEAD,
            title="INFRA-381 candidate",
            body="body",
        )


def test_create_pull_request_rejects_non_201(
    github: GitHubClient, transport: FakeTransport
) -> None:
    transport.queue("POST", LIST_PATH, GitHubResponse(500, {"message": "boom"}))
    with pytest.raises(GitHubError, match="500"):
        github.create_pull_request(
            REPOSITORY,
            head_ref="feature/eng-9",
            base_ref="main",
            head_sha=HEAD,
            title="t",
            body="b",
        )


def test_create_pull_request_transport_failure_is_sanitized(
    github: GitHubClient, transport: FakeTransport
) -> None:
    transport.queue("POST", LIST_PATH, RuntimeError("token=leaked-secret-value"))
    with pytest.raises(GitHubError, match="unknown") as excinfo:
        github.create_pull_request(
            REPOSITORY,
            head_ref="feature/eng-9",
            base_ref="main",
            head_sha=HEAD,
            title="t",
            body="b",
        )
    assert "leaked-secret-value" not in str(excinfo.value)


def test_publication_claim_requires_complete_request(
    publication_journal: PullPublicationJournal,
) -> None:
    with pytest.raises(GitHubError, match="binding fields"):
        publication_journal.claim(
            "demo",
            REPOSITORY,
            "feature/eng-9",
            HEAD,
            base_ref="main",
            first_event_id="event-1",
            request={"head_ref": "feature/eng-9"},
        )


def test_title_and_body_are_never_compared_across_a_retry(
    publication_journal: PullPublicationJournal,
) -> None:
    """INFRA-381 F1: title/body are first-insert content only -- every
    resubmission mints a fresh event id (``codex_queue.
    publication_content``), which changes the body on EVERY call, so
    comparing it would make an ordinary retry after a transient failure
    raise forever."""

    first = claim_publication(publication_journal)
    publication_id = first.publication.publication_id
    # A transient failure releases the claim back to 'pending' (exactly
    # as ``pull_request_publication.py`` does on a retryable error), so
    # the next claim below is a realistic retry, not a live-claim race.
    publication_journal.mark_attempted(publication_id, token=first.token)
    publication_journal.release(
        publication_id, token=first.token, reason="github_unavailable"
    )

    # A different title/body for the SAME identity is never a conflict,
    # and never overwrites the first-insert content -- every
    # resubmission mints a fresh event id, so the body differs on every
    # single retry.
    reclaimed = claim_publication(
        publication_journal,
        request={
            **PUBLICATION_REQUEST,
            "title": "a wholly different retried title",
            "body": "event: evt-2\ncandidate: ...\n",
        },
    )
    assert reclaimed.token is not None
    assert reclaimed.publication.publication_id == publication_id
    assert reclaimed.publication.request == PUBLICATION_REQUEST


def test_same_head_different_base_gets_its_own_unambiguous_row(
    publication_journal: PullPublicationJournal,
) -> None:
    """INFRA-381 P5 correction: identity is ``(project_key, repository,
    head_ref, head_sha, base_ref)`` in full -- the identical head
    proposed at a genuinely different base is a DIFFERENT, unambiguous
    candidate, never a conflict and never the same anonymous row. Before
    this correction the unique key and every lookup omitted ``base_ref``,
    so this looped as one anonymous 'pending' row that could only ever
    report the first base's own outcome."""

    to_main = claim_publication(publication_journal, base_ref="main")
    to_develop = claim_publication(
        publication_journal,
        base_ref="develop",
        request={**PUBLICATION_REQUEST, "base_ref": "develop"},
    )

    assert to_main.token is not None
    assert to_develop.token is not None
    assert to_main.publication.publication_id != to_develop.publication.publication_id
    assert to_main.publication.base_ref == "main"
    assert to_develop.publication.base_ref == "develop"

    publication_journal.mark_attempted(
        to_main.publication.publication_id, token=to_main.token
    )
    publication_journal.complete(
        to_main.publication.publication_id,
        token=to_main.token,
        pr_number=201,
        response={"number": 201},
    )
    publication_journal.mark_attempted(
        to_develop.publication.publication_id, token=to_develop.token
    )
    publication_journal.complete(
        to_develop.publication.publication_id,
        token=to_develop.token,
        pr_number=202,
        response={"number": 202},
    )

    main_status = publication_journal.get_by_identity(
        "demo", REPOSITORY, "feature/eng-9", HEAD, "main"
    )
    develop_status = publication_journal.get_by_identity(
        "demo", REPOSITORY, "feature/eng-9", HEAD, "develop"
    )
    assert main_status is not None and main_status.pr_number == 201
    assert develop_status is not None and develop_status.pr_number == 202

    # A same-base duplicate replay is still exactly one row, one create --
    # never a second anonymous row for the identical identity.
    replay = claim_publication(publication_journal, base_ref="main")
    assert replay.token is None
    assert replay.publication.publication_id == to_main.publication.publication_id
    assert replay.publication.pr_number == 201


def test_two_connections_race_base_a_and_base_b_yields_two_unambiguous_rows(
    tmp_path: Path,
) -> None:
    """INFRA-381 P5: racing a base-A claim against a base-B claim for the
    identical head on two independent connections never loops as one
    anonymous pending candidate -- each base gets its own row, and
    neither claim ever raises."""

    db_path = tmp_path / "state.db"
    Database.open(db_path).close()
    barrier = threading.Barrier(2)
    results: dict[str, str] = {}

    def attempt(base_ref: str) -> None:
        database = Database.open(db_path)
        journal = PullPublicationJournal(database, now=lambda: NOW)
        barrier.wait()
        try:
            claim = journal.claim(
                "demo",
                REPOSITORY,
                "feature/eng-9",
                HEAD,
                base_ref=base_ref,
                first_event_id="event-1",
                request={**PUBLICATION_REQUEST, "base_ref": base_ref},
            )
            results[base_ref] = claim.publication.publication_id
        finally:
            database.close()

    threads = [
        threading.Thread(target=attempt, args=(base,)) for base in ("main", "develop")
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert set(results) == {"main", "develop"}
    assert results["main"] != results["develop"]

    survivor = Database.open(db_path)
    try:
        rows = survivor.execute(
            "SELECT count(*) AS n FROM candidate_pull_requests"
        ).fetchone()
        assert rows["n"] == 2
    finally:
        survivor.close()


def test_publication_claim_attempt_complete_happy_path(
    publication_journal: PullPublicationJournal,
) -> None:
    claim = claim_publication(publication_journal)
    assert claim.token is not None
    assert claim.publication.state == "pending"
    assert claim.publication.project_key == "demo"
    assert claim.publication.repository == REPOSITORY
    assert claim.publication.head_ref == "feature/eng-9"
    assert claim.publication.head_sha == HEAD
    assert claim.publication.base_ref == "main"
    assert claim.publication.first_event_id == "event-1"
    assert claim.publication.request == PUBLICATION_REQUEST
    assert claim.publication.pr_number is None
    assert claim.publication.reason is None
    assert claim.publication.response is None
    assert claim.publication.claim_token == claim.token

    publication_id = claim.publication.publication_id
    publication_journal.mark_attempted(publication_id, token=claim.token)
    attempted = publication_journal.get(publication_id)
    assert attempted is not None
    assert attempted.state == "attempted"
    assert attempted.claim_token == claim.token

    response = {"number": NEW_PR_NUMBER, "html_url": "https://example/pr/21"}
    completed = publication_journal.complete(
        publication_id, token=claim.token, pr_number=NEW_PR_NUMBER, response=response
    )
    assert completed.state == "published"
    assert completed.pr_number == NEW_PR_NUMBER
    assert completed.response == response
    assert completed.reason is None
    assert completed.claim_token is None
    assert completed.claim_expires_at is None

    # Replay of the identical identity adopts the published row and
    # mutates nothing further.
    replay = claim_publication(publication_journal)
    assert replay.token is None
    assert replay.publication == completed


def test_lost_create_response_reconciles_via_discovery_without_second_post(
    transport: FakeTransport,
    publication_journal: PullPublicationJournal,
    github: GitHubClient,
    clock: Clock,
) -> None:
    """A crash between ``mark_attempted`` and ``complete`` never causes a
    second POST: the second claim adopts the durable 'attempted' row, and
    reconciliation completes it from a GitHub read alone.

    INFRA-381 F2(a): ``mark_attempted`` refreshes the row's lease to a
    fresh window, so this second claim only reconciles once that lease
    has genuinely expired -- exactly what a real crash/restart (unlike a
    merely slow, still-live attempt) looks like from the outside.
    """

    claim = claim_publication(publication_journal)
    publication_id = claim.publication.publication_id
    publication_journal.mark_attempted(publication_id, token=claim.token)

    # The POST was actually sent once...
    transport.queue("POST", LIST_PATH, GitHubResponse(201, create_response_payload()))
    github.create_pull_request(
        REPOSITORY,
        head_ref="feature/eng-9",
        base_ref="main",
        head_sha=HEAD,
        title="INFRA-381 candidate",
        body="Automated candidate publication.",
    )
    assert len(transport.calls) == 1

    # ...but this process never saw the response. A fresh claim for the
    # identical identity must adopt the 'attempted' row, never re-POST,
    # but only once its lease has expired.
    clock.advance(301)
    second = claim_publication(publication_journal)
    assert second.token is None
    assert second.publication.publication_id == publication_id
    assert second.publication.state == "attempted"
    assert second.publication.claim_token == claim.token

    transport.queue(
        "GET", LIST_PATH, GitHubResponse(200, [list_payload(number=NEW_PR_NUMBER)])
    )
    discovered = github.discover_pull_request(
        REPOSITORY, branch="feature/eng-9", head_sha=HEAD
    )
    assert discovered is not None
    assert discovered.number == NEW_PR_NUMBER

    completed = publication_journal.complete(
        publication_id,
        token=second.publication.claim_token,
        pr_number=discovered.number,
        response={"number": discovered.number},
    )
    assert completed.state == "published"
    assert completed.pr_number == NEW_PR_NUMBER
    post_calls = [call for call in transport.calls if call[0] == "POST"]
    assert len(post_calls) == 1


def test_two_connections_claim_race_yields_one_owner_and_a_zero_write_loser(
    tmp_path: Path,
) -> None:
    """Two real connections, two threads, one candidate: one claim wins."""

    db_path = tmp_path / "state.db"
    Database.open(db_path).close()
    barrier = threading.Barrier(2)
    results: dict[str, str] = {}

    def attempt(name: str) -> None:
        database = Database.open(db_path)
        journal = PullPublicationJournal(database, now=lambda: NOW)
        barrier.wait()
        try:
            journal.claim(
                "demo",
                REPOSITORY,
                "feature/eng-9",
                HEAD,
                base_ref="main",
                first_event_id="event-1",
                request=PUBLICATION_REQUEST,
            )
            results[name] = "claimed"
        except PublicationInFlight:
            results[name] = "blocked"
        finally:
            database.close()

    threads = [
        threading.Thread(target=attempt, args=(f"worker-{index}",))
        for index in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(results.values()) == ["blocked", "claimed"]

    survivor = Database.open(db_path)
    try:
        rows = survivor.execute(
            "SELECT count(*) AS n FROM candidate_pull_requests"
        ).fetchone()
        assert rows["n"] == 1
    finally:
        survivor.close()


def test_release_with_reason_returns_to_pending(
    publication_journal: PullPublicationJournal,
) -> None:
    claim = claim_publication(publication_journal)
    publication_id = claim.publication.publication_id
    publication_journal.mark_attempted(publication_id, token=claim.token)

    publication_journal.release(
        publication_id, token=claim.token, reason="github_unavailable"
    )
    released = publication_journal.get(publication_id)
    assert released is not None
    assert released.state == "pending"
    assert released.reason == "github_unavailable"
    assert released.pr_number is None
    assert released.claim_token is None
    assert released.claim_expires_at is None

    # A stale token can no longer touch the row once it moved on.
    with pytest.raises(GitHubError, match="stale"):
        publication_journal.mark_attempted(publication_id, token=claim.token)

    # A fresh claim reclaims the released, still-pending row.
    retried = claim_publication(publication_journal)
    assert retried.token is not None
    assert retried.publication.publication_id == publication_id
    assert retried.publication.reason == "github_unavailable"


def _insert_aggregate(
    database: Database,
    *,
    project_key: str = "demo",
    repository: str = REPOSITORY,
    pr_number: int = 3605,
    branch: str = "feature/founding",
    head_sha: str = OLD_HEAD,
    designation_revision: int = 1,
    state: str = "accepting",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO aggregate_pull_requests(project_key, repository, "
            "pr_number, branch, base_branch, head_sha, revision, "
            "designation_revision, designated_at, designated_by, state, "
            "updated_at) VALUES (?, ?, ?, ?, 'main', ?, 1, ?, ?, 'operator', "
            "?, ?)",
            (
                project_key,
                repository,
                pr_number,
                branch,
                head_sha,
                designation_revision,
                NOW.isoformat(),
                state,
                NOW.isoformat(),
            ),
        )


def _insert_repair_custody(
    database: Database,
    *,
    project_key: str = "demo",
    repository: str = REPOSITORY,
    pr_number: int = 4200,
    branch: str = "feature/repair",
    head_sha: str = OLD_HEAD,
    custody_revision: int = 1,
    custody_id: str = "custody-1",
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
            "updated_at) VALUES (?, ?, ?, ?, ?, 'main', ?, 1, ?, 3605, 1, "
            "?, ?, '[]', ?, 'thread-1', 1, ?, 'merger', ?)",
            (
                project_key,
                custody_id,
                repository,
                pr_number,
                branch,
                head_sha,
                custody_revision,
                MERGE_SHA,
                MERGE_SHA,
                state,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


def test_record_awaiting_integration_binding_from_pending(
    database: Database, publication_journal: PullPublicationJournal
) -> None:
    """INFRA-381 P3: the live 'accepting' custody row is proven inside the
    SAME durable write boundary as the state transition, and its own
    current head/branch/custody_id are persisted onto the publication
    row -- never trusted from the caller."""

    _insert_aggregate(
        database, pr_number=99, branch="feature/aggregate", designation_revision=5
    )
    claim = claim_publication(publication_journal)
    publication_id = claim.publication.publication_id
    recorded = publication_journal.record_awaiting_integration_binding(
        publication_id,
        token=claim.token,
        reason="stack_member_of_aggregate_pr_99",
        custody_table="aggregate_pull_requests",
        custody_pr_number=99,
        custody_repository=REPOSITORY,
        custody_designation_revision=5,
        custody_branch="feature/aggregate",
        custody_head_sha=OLD_HEAD,
        custody_id=None,
    )
    assert recorded.state == "awaiting_integration_binding"
    assert recorded.reason == "stack_member_of_aggregate_pr_99"
    assert recorded.pr_number is None
    assert recorded.claim_token is None
    assert recorded.claim_expires_at is None
    assert recorded.custody_kind == "aggregate"
    assert recorded.custody_table == "aggregate_pull_requests"
    assert recorded.custody_pr_number == 99
    assert recorded.custody_designation_revision == 5
    assert recorded.custody_tracked_head == OLD_HEAD
    assert recorded.custody_repository == REPOSITORY
    assert recorded.custody_branch == "feature/aggregate"
    assert recorded.custody_id is None

    # A later claim for the same identity adopts this row (the custody
    # is still live at the exact same revision); no own PR.
    adopted = claim_publication(publication_journal)
    assert adopted.token is None
    assert adopted.publication == recorded


def test_record_awaiting_integration_binding_from_accepting_repair_custody(
    database: Database, publication_journal: PullPublicationJournal
) -> None:
    _insert_repair_custody(
        database,
        pr_number=4200,
        branch="feature/repair",
        custody_id="custody-live",
        custody_revision=2,
    )
    claim = claim_publication(publication_journal)
    publication_id = claim.publication.publication_id
    recorded = publication_journal.record_awaiting_integration_binding(
        publication_id,
        token=claim.token,
        reason="stack_member_of_repair_pr_4200",
        custody_table="ci_repair_custody",
        custody_pr_number=4200,
        custody_repository=REPOSITORY,
        custody_designation_revision=2,
        custody_branch="feature/repair",
        custody_head_sha=OLD_HEAD,
        custody_id="custody-live",
    )
    assert recorded.state == "awaiting_integration_binding"
    assert recorded.custody_kind == "repair"
    assert recorded.custody_table == "ci_repair_custody"
    assert recorded.custody_id == "custody-live"
    assert recorded.custody_branch == "feature/repair"


@pytest.mark.parametrize("state", ["finalizing", "settling"])
def test_record_awaiting_integration_binding_refuses_a_non_accepting_aggregate(
    database: Database, publication_journal: PullPublicationJournal, state: str
) -> None:
    """INFRA-381 P3: new-member resolution is restricted to a LIVE
    'accepting' designation -- a finalizing or settling aggregate (even
    at the exact same revision) must never bind a fresh stack member,
    with zero writes to the publication row."""

    _insert_aggregate(
        database, pr_number=99, designation_revision=1, state=state
    )
    claim = claim_publication(publication_journal)
    publication_id = claim.publication.publication_id

    with pytest.raises(PublicationCustodyStale):
        publication_journal.record_awaiting_integration_binding(
            publication_id,
            token=claim.token,
            reason="stack_member_of_aggregate_pr_99",
            custody_table="aggregate_pull_requests",
            custody_pr_number=99,
            custody_repository=REPOSITORY,
            custody_designation_revision=1,
            custody_branch="feature/founding",
            custody_head_sha=OLD_HEAD,
            custody_id=None,
        )

    unchanged = publication_journal.get(publication_id)
    assert unchanged is not None
    assert unchanged.state == "pending"
    assert unchanged.custody_kind is None
    assert unchanged.claim_token == claim.token


@pytest.mark.parametrize("state", ["finalizing", "consumed", "abandoned"])
def test_record_awaiting_integration_binding_refuses_a_non_accepting_repair(
    database: Database, publication_journal: PullPublicationJournal, state: str
) -> None:
    _insert_repair_custody(database, pr_number=4200, state=state)
    claim = claim_publication(publication_journal)
    publication_id = claim.publication.publication_id

    with pytest.raises(PublicationCustodyStale):
        publication_journal.record_awaiting_integration_binding(
            publication_id,
            token=claim.token,
            reason="stack_member_of_repair_pr_4200",
            custody_table="ci_repair_custody",
            custody_pr_number=4200,
            custody_repository=REPOSITORY,
            custody_designation_revision=1,
            custody_branch="feature/repair",
            custody_head_sha=OLD_HEAD,
            custody_id="custody-1",
        )

    unchanged = publication_journal.get(publication_id)
    assert unchanged is not None
    assert unchanged.state == "pending"


def test_record_awaiting_integration_binding_refuses_when_custody_is_absent(
    publication_journal: PullPublicationJournal,
) -> None:
    """No aggregate/repair row exists at all for the named identity --
    released, or never designated in the first place."""

    claim = claim_publication(publication_journal)
    publication_id = claim.publication.publication_id

    with pytest.raises(PublicationCustodyStale):
        publication_journal.record_awaiting_integration_binding(
            publication_id,
            token=claim.token,
            reason="stack_member_of_aggregate_pr_99",
            custody_table="aggregate_pull_requests",
            custody_pr_number=99,
            custody_repository=REPOSITORY,
            custody_designation_revision=1,
            custody_branch="feature/founding",
            custody_head_sha=OLD_HEAD,
            custody_id=None,
        )


def test_record_awaiting_integration_binding_refuses_a_stale_revision(
    database: Database, publication_journal: PullPublicationJournal
) -> None:
    """The aggregate IS accepting, but at a DIFFERENT (later)
    designation_revision than the caller observed -- a release followed
    by a re-designation onto the same pull request number still fails
    closed."""

    _insert_aggregate(database, pr_number=99, designation_revision=2)
    claim = claim_publication(publication_journal)
    publication_id = claim.publication.publication_id

    with pytest.raises(PublicationCustodyStale):
        publication_journal.record_awaiting_integration_binding(
            publication_id,
            token=claim.token,
            reason="stack_member_of_aggregate_pr_99",
            custody_table="aggregate_pull_requests",
            custody_pr_number=99,
            custody_repository=REPOSITORY,
            custody_designation_revision=1,
            custody_branch="feature/founding",
            custody_head_sha=OLD_HEAD,
            custody_id=None,
        )


def test_awaiting_binding_replay_revalidates_and_reopens_on_release(
    database: Database, publication_journal: PullPublicationJournal, clock: Clock
) -> None:
    """INFRA-381 P3: an ``awaiting_integration_binding`` row whose custody
    was released/redesignated/finalized/abandoned/replaced since must be
    revalidated on the very next claim (replay/restart) -- it moves to
    the retry/own-publication path (reopened to a fresh, live 'pending'
    claim), never a false terminal success."""

    _insert_aggregate(database, pr_number=99, designation_revision=1)
    claim = claim_publication(publication_journal)
    publication_id = claim.publication.publication_id
    publication_journal.record_awaiting_integration_binding(
        publication_id,
        token=claim.token,
        reason="stack_member_of_aggregate_pr_99",
        custody_table="aggregate_pull_requests",
        custody_pr_number=99,
        custody_repository=REPOSITORY,
        custody_designation_revision=1,
        custody_branch="feature/founding",
        custody_head_sha=OLD_HEAD,
        custody_id=None,
    )

    # The aggregate is released/re-designated: its designation_revision
    # advances (the row itself may even keep 'accepting').
    with database.transaction() as connection:
        connection.execute(
            "UPDATE aggregate_pull_requests SET designation_revision = 2 "
            "WHERE project_key = 'demo' AND pr_number = 99"
        )

    replay = claim_publication(publication_journal)

    assert replay.token is not None
    assert replay.publication.publication_id == publication_id
    assert replay.publication.state == "pending"
    assert replay.publication.custody_kind is None
    assert replay.publication.reason == "custody_binding_no_longer_live"


def test_awaiting_binding_replay_stays_terminal_while_custody_is_still_live(
    database: Database, publication_journal: PullPublicationJournal
) -> None:
    _insert_aggregate(database, pr_number=99, designation_revision=1)
    claim = claim_publication(publication_journal)
    publication_id = claim.publication.publication_id
    publication_journal.record_awaiting_integration_binding(
        publication_id,
        token=claim.token,
        reason="stack_member_of_aggregate_pr_99",
        custody_table="aggregate_pull_requests",
        custody_pr_number=99,
        custody_repository=REPOSITORY,
        custody_designation_revision=1,
        custody_branch="feature/founding",
        custody_head_sha=OLD_HEAD,
        custody_id=None,
    )

    replay = claim_publication(publication_journal)

    assert replay.token is None
    assert replay.publication.publication_id == publication_id
    assert replay.publication.state == "awaiting_integration_binding"


def test_awaiting_binding_race_release_and_replay_yields_one_authority(
    tmp_path: Path,
) -> None:
    """Two connections: one reopens the stale awaiting row (the custody
    was released between the original binding and now), the other
    replays concurrently. Exactly one authority wins the reopen CAS; the
    loser observes either the fresh 'pending' claim already taken (and
    itself fails closed with :class:`PublicationInFlight`) or the SAME
    outcome, never a stale terminal success and never two live claims."""

    db_path = tmp_path / "state.db"
    setup = Database.open(db_path)
    try:
        _insert_aggregate(setup, pr_number=99, designation_revision=1)
        journal = PullPublicationJournal(setup, now=lambda: NOW)
        claim = journal.claim(
            "demo",
            REPOSITORY,
            "feature/eng-9",
            HEAD,
            base_ref="main",
            first_event_id="event-1",
            request=PUBLICATION_REQUEST,
        )
        journal.record_awaiting_integration_binding(
            claim.publication.publication_id,
            token=claim.token,
            reason="stack_member_of_aggregate_pr_99",
            custody_table="aggregate_pull_requests",
            custody_pr_number=99,
            custody_repository=REPOSITORY,
            custody_designation_revision=1,
            custody_branch="feature/founding",
            custody_head_sha=OLD_HEAD,
            custody_id=None,
        )
        with setup.transaction() as connection:
            connection.execute(
                "UPDATE aggregate_pull_requests SET designation_revision = 2 "
                "WHERE project_key = 'demo' AND pr_number = 99"
            )
    finally:
        setup.close()

    barrier = threading.Barrier(2)
    results: dict[str, str] = {}

    def attempt(name: str) -> None:
        database = Database.open(db_path)
        journal = PullPublicationJournal(database, now=lambda: NOW)
        barrier.wait()
        try:
            claim = journal.claim(
                "demo",
                REPOSITORY,
                "feature/eng-9",
                HEAD,
                base_ref="main",
                first_event_id="event-1",
                request=PUBLICATION_REQUEST,
            )
            results[name] = "reopened" if claim.token is not None else "adopted"
        except PublicationInFlight:
            results[name] = "blocked"
        finally:
            database.close()

    threads = [
        threading.Thread(target=attempt, args=(f"worker-{index}",))
        for index in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    # Exactly one winner reopens the row into a fresh live claim (its own
    # ``BEGIN IMMEDIATE`` compare-and-set on the row's OWN persisted
    # ``custody_designation_revision`` can only ever succeed once); the
    # other observes it already claimed and fails closed -- never a
    # false adopted 'awaiting_integration_binding' success and never two
    # simultaneous live tokens for the same row.
    assert "adopted" not in results.values()
    assert sorted(results.values()) == ["blocked", "reopened"]
    survivor = Database.open(db_path)
    try:
        row = survivor.execute(
            "SELECT count(*) AS n FROM candidate_pull_requests "
            "WHERE state = 'pending'"
        ).fetchone()
        assert row["n"] == 1
    finally:
        survivor.close()


def test_publication_stale_token_cannot_mutate(
    publication_journal: PullPublicationJournal, clock: Clock
) -> None:
    first = claim_publication(publication_journal)
    clock.advance(301)
    second = claim_publication(publication_journal)
    assert first.token != second.token
    publication_id = first.publication.publication_id

    with pytest.raises(GitHubError, match="stale"):
        publication_journal.mark_attempted(publication_id, token=first.token)

    publication_journal.mark_attempted(publication_id, token=second.token)
    with pytest.raises(GitHubError, match="stale"):
        publication_journal.complete(
            publication_id, token=first.token, pr_number=1, response={}
        )
    publication_journal.complete(
        publication_id, token=second.token, pr_number=NEW_PR_NUMBER, response={}
    )
    assert publication_journal.get(publication_id).state == "published"


def test_attempted_claim_within_lease_refuses_as_in_flight(
    publication_journal: PullPublicationJournal,
) -> None:
    """INFRA-381 F2(a): a concurrent claim for a row whose attempt is
    still genuinely live (the lease ``mark_attempted`` just refreshed
    has not expired) must never be handed back for reconciliation --
    that would let a second caller call ``discover``/``complete``/
    ``release`` concurrently with the original, still-live attempt.
    It refuses exactly like a live 'pending' claim, with zero writes."""

    claim = claim_publication(publication_journal)
    publication_id = claim.publication.publication_id
    publication_journal.mark_attempted(publication_id, token=claim.token)

    with pytest.raises(PublicationInFlight):
        claim_publication(publication_journal)

    # Zero writes: the row is still exactly 'attempted' under the
    # original token.
    unchanged = publication_journal.get(publication_id)
    assert unchanged is not None
    assert unchanged.state == "attempted"
    assert unchanged.claim_token == claim.token


def test_refuse_from_attempted_is_terminal_and_adopted(
    publication_journal: PullPublicationJournal,
) -> None:
    """INFRA-381 F4: ``refuse`` durably records a permanent, discovery-
    proven disposition -- a later claim for the identical identity
    adopts the 'refused' row (no GitHub call, no write) rather than
    retrying it forever."""

    claim = claim_publication(publication_journal)
    publication_id = claim.publication.publication_id
    publication_journal.mark_attempted(publication_id, token=claim.token)

    refused = publication_journal.refuse(
        publication_id, token=claim.token, reason="pull_request_base_mismatch"
    )
    assert refused.state == "refused"
    assert refused.reason == "pull_request_base_mismatch"
    assert refused.pr_number is None
    assert refused.claim_token is None
    assert refused.claim_expires_at is None

    adopted = claim_publication(publication_journal)
    assert adopted.token is None
    assert adopted.publication == refused

    # A stale token can never refuse a row that already moved on.
    with pytest.raises(GitHubError, match="stale"):
        publication_journal.refuse(
            publication_id, token=claim.token, reason="pull_request_closed"
        )


def test_complete_and_refuse_append_journal_events_on_the_same_connection(
    database: Database, publication_journal: PullPublicationJournal
) -> None:
    """INFRA-381 F7: one ``candidate.pull_request_published`` event per
    ``complete``, one ``candidate.publication_refused`` per ``refuse``,
    each carrying the exact identity/outcome fields."""

    claim = claim_publication(publication_journal)
    publication_id = claim.publication.publication_id
    publication_journal.mark_attempted(publication_id, token=claim.token)
    publication_journal.complete(
        publication_id,
        token=claim.token,
        pr_number=NEW_PR_NUMBER,
        response={"number": NEW_PR_NUMBER},
    )

    published_rows = database.execute(
        "SELECT event_type, aggregate_id, payload_json FROM events "
        "WHERE event_type = 'candidate.pull_request_published'"
    ).fetchall()
    assert len(published_rows) == 1
    payload = json.loads(published_rows[0]["payload_json"])
    assert published_rows[0]["aggregate_id"] == publication_id
    assert payload == {
        "project_key": "demo",
        "repository": REPOSITORY,
        "head_sha": HEAD,
        "pr_number": NEW_PR_NUMBER,
        "publication_id": publication_id,
        # INFRA-404 added this field (a freshly created pull request is
        # not an adoption of an existing one); the expectation was left
        # stale on main.
        "adopted": False,
    }

    other_claim = claim_publication(
        publication_journal,
        head_sha="4" * 40,
        request={**PUBLICATION_REQUEST, "head_sha": "4" * 40},
    )
    other_id = other_claim.publication.publication_id
    publication_journal.mark_attempted(other_id, token=other_claim.token)
    publication_journal.refuse(
        other_id, token=other_claim.token, reason="pull_request_base_mismatch"
    )

    refused_rows = database.execute(
        "SELECT event_type, aggregate_id, payload_json FROM events "
        "WHERE event_type = 'candidate.publication_refused'"
    ).fetchall()
    assert len(refused_rows) == 1
    refused_payload = json.loads(refused_rows[0]["payload_json"])
    assert refused_rows[0]["aggregate_id"] == other_id
    assert refused_payload == {
        "project_key": "demo",
        "repository": REPOSITORY,
        "head_sha": "4" * 40,
        "reason": "pull_request_base_mismatch",
        "publication_id": other_id,
    }


def test_create_pull_request_transport_failure_is_typed_and_unknown(
    github: GitHubClient, transport: FakeTransport
) -> None:
    """INFRA-381 F6: a transport-level failure (unlike a definitive
    non-201 response) is a distinct, typed exception -- the caller's
    journal must keep the row 'attempted' for this case, never release
    it, since the POST's outcome is genuinely unknown."""

    transport.queue("POST", LIST_PATH, RuntimeError("connection reset"))
    with pytest.raises(GitHubTransportFailure):
        github.create_pull_request(
            REPOSITORY,
            head_ref="feature/eng-9",
            base_ref="main",
            head_sha=HEAD,
            title="t",
            body="b",
        )

    # A definitive non-201 response is a plain GitHubError, never the
    # transport-failure subtype.
    transport.queue("POST", LIST_PATH, GitHubResponse(500, {"message": "boom"}))
    with pytest.raises(GitHubError) as excinfo:
        github.create_pull_request(
            REPOSITORY,
            head_ref="feature/eng-9",
            base_ref="main",
            head_sha=HEAD,
            title="t",
            body="b",
        )
    assert not isinstance(excinfo.value, GitHubTransportFailure)


def test_create_pull_request_malformed_201_is_typed_and_distinct(
    github: GitHubClient, transport: FakeTransport
) -> None:
    """INFRA-381 P4: GitHub confirmed creation (201) but the payload is
    malformed/identity-incomplete (an invalid head SHA here, but any
    field ``_parse_pull_request`` cannot validate) -- the outcome is
    UNKNOWN, never confirmed-wrong, so this is a distinct type from both
    ``PullRequestPublicationMismatch`` (a fully-parsed, DEFINITELY wrong
    identity) and a plain non-201 ``GitHubError`` (confirmed no create)."""

    payload = create_response_payload()
    payload["head"]["sha"] = "not-a-sha"
    transport.queue("POST", LIST_PATH, GitHubResponse(201, payload))

    with pytest.raises(GitHubMalformedPublicationResponse) as excinfo:
        github.create_pull_request(
            REPOSITORY,
            head_ref="feature/eng-9",
            base_ref="main",
            head_sha=HEAD,
            title="t",
            body="b",
        )
    assert not isinstance(excinfo.value, PullRequestPublicationMismatch)


@pytest.mark.parametrize(
    "overrides",
    [
        {"number": None},
        {"number": "14"},
        {"number": 0},
        {"number": True},
        {"state": None},
        {"state": "draft"},
        {"draft": None},
        {"draft": "no"},
        {"head": None},
        {"head": {"sha": HEAD, "repo": {"full_name": REPOSITORY}}},
        {"head": {"sha": HEAD, "ref": "feature/eng-9"}},
        {
            "head": {
                "sha": HEAD,
                "ref": "feature/eng-9",
                "repo": "not-a-mapping",
            }
        },
        {
            "head": {
                "sha": "not-a-sha",
                "ref": "feature/eng-9",
                "repo": {"full_name": REPOSITORY},
            }
        },
        {"base": None},
        {"base": {"repo": {"full_name": REPOSITORY}}},
        {"base": {"ref": "main"}},
        {"base": {"ref": "main", "repo": "not-a-mapping"}},
        {"merged": None},
        {"merged": "yes"},
        {"mergeable": "yes"},
        {"merge_commit_sha": "not-a-sha"},
    ],
)
def test_create_pull_request_malformed_201_structural_fields_are_typed(
    github: GitHubClient, transport: FakeTransport, overrides: dict[str, Any]
) -> None:
    """INFRA-381 correction af0d84c0 packet 5, required test (2): every
    missing/invalid structural field -- number, state, draft, either
    side's ref/repository shape, head SHA, merged flag, mergeable flag,
    merge commit SHA -- leaves the created identity UNPROVABLE, so this
    is always ``GitHubMalformedPublicationResponse`` (the outcome is
    unknown), never ``PullRequestPublicationMismatch`` (a confirmed
    wrong, but otherwise COMPLETE, identity). Distinct from a foreign
    base/head repository -- see
    ``test_create_pull_request_foreign_base_repository_is_a_definitive_mismatch``
    and the ``base_repository``/``head_repository`` cases of
    ``test_create_pull_request_refuses_mismatched_response_identity`` --
    which are structurally complete and therefore classified the
    opposite way."""

    transport.queue(
        "POST", LIST_PATH, GitHubResponse(201, create_response_payload(**overrides))
    )
    with pytest.raises(GitHubMalformedPublicationResponse) as excinfo:
        github.create_pull_request(
            REPOSITORY,
            head_ref="feature/eng-9",
            base_ref="main",
            head_sha=HEAD,
            title="t",
            body="b",
        )
    assert not isinstance(excinfo.value, PullRequestPublicationMismatch)


def test_release_requires_the_exact_attempted_token(
    publication_journal: PullPublicationJournal,
) -> None:
    """INFRA-381 P4: ``release`` enforces its rowcount like
    ``complete``/``refuse``/``record_awaiting_integration_binding`` -- a
    stale token must never report a release it did not actually win."""

    claim = claim_publication(publication_journal)
    publication_id = claim.publication.publication_id
    publication_journal.mark_attempted(publication_id, token=claim.token)
    publication_journal.release(
        publication_id, token=claim.token, reason="github_unavailable"
    )

    # The row already moved on (back to 'pending'); the SAME token used
    # to release it once can never release it again.
    with pytest.raises(GitHubError, match="stale"):
        publication_journal.release(
            publication_id, token=claim.token, reason="github_unavailable"
        )

    # A token that never held this row at all is equally stale.
    with pytest.raises(GitHubError, match="stale"):
        publication_journal.release(
            publication_id, token="never-issued", reason="github_unavailable"
        )


def test_two_connections_race_complete_vs_release_yields_one_winner(
    tmp_path: Path,
) -> None:
    """INFRA-381 P4: a reconciler (``complete``, from a discovered pull)
    and a releaser (``release``, from a confirmed non-201) both hold the
    SAME row's retained ``attempted`` token -- as two processes
    reconciling the identical crash window would -- and race on
    independent connections. Exactly one CAS wins; the loser's rowcount
    is zero and it raises rather than silently reporting an outcome it
    did not achieve, so no stale claim-lost caller ever narrates the
    winner's own terminal event as its own."""

    db_path = tmp_path / "state.db"
    setup = Database.open(db_path)
    try:
        journal = PullPublicationJournal(setup, now=lambda: NOW)
        claim = journal.claim(
            "demo",
            REPOSITORY,
            "feature/eng-9",
            HEAD,
            base_ref="main",
            first_event_id="event-1",
            request=PUBLICATION_REQUEST,
        )
        journal.mark_attempted(claim.publication.publication_id, token=claim.token)
        publication_id = claim.publication.publication_id
        token = claim.token
    finally:
        setup.close()

    barrier = threading.Barrier(2)
    results: dict[str, str] = {}

    def complete_it() -> None:
        database = Database.open(db_path)
        journal = PullPublicationJournal(database, now=lambda: NOW)
        barrier.wait()
        try:
            journal.complete(
                publication_id, token=token, pr_number=505, response={"number": 505}
            )
            results["completer"] = "won"
        except GitHubError:
            results["completer"] = "lost"
        finally:
            database.close()

    def release_it() -> None:
        database = Database.open(db_path)
        journal = PullPublicationJournal(database, now=lambda: NOW)
        barrier.wait()
        try:
            journal.release(publication_id, token=token, reason="confirmed_no_create")
            results["releaser"] = "won"
        except GitHubError:
            results["releaser"] = "lost"
        finally:
            database.close()

    threads = [
        threading.Thread(target=complete_it),
        threading.Thread(target=release_it),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    # ``release`` no longer silently no-ops on a lost CAS (P4): it raises
    # exactly like ``complete`` does, so exactly one side reports "won".
    assert sorted(results.values()) == ["lost", "won"]

    survivor = Database.open(db_path)
    try:
        row = survivor.execute(
            "SELECT state, pr_number FROM candidate_pull_requests "
            "WHERE publication_id = ?",
            (publication_id,),
        ).fetchone()
        if results["completer"] == "won":
            assert row["state"] == "published"
            assert row["pr_number"] == 505
        else:
            assert row["state"] == "pending"
            assert row["pr_number"] is None
        events = survivor.execute(
            "SELECT event_type FROM events WHERE aggregate_id = ?",
            (publication_id,),
        ).fetchall()
        published_events = [
            e for e in events if e["event_type"] == "candidate.pull_request_published"
        ]
        assert len(published_events) == (1 if results["completer"] == "won" else 0)
    finally:
        survivor.close()


@pytest.mark.parametrize("lease", [0.0, -1.0])
def test_publication_journal_requires_a_positive_lease_duration(
    database: Database, lease: float
) -> None:
    with pytest.raises(ValueError, match="positive"):
        PullPublicationJournal(database, lease_seconds=lease)


# --- INFRA-381 correction af0d84c0 packet 3: the EXACT custody attempt -----


def _replace_repair_custody(
    database: Database, *, old_custody_id: str, new_custody_id: str
) -> None:
    """Abandon repair attempt ``old`` and begin ``new`` on the SAME pull
    request -- a fresh ``custody_id`` with ``custody_revision`` restarted
    at 1, exactly what ``CiRepairCustody.abandon`` + ``begin`` leave."""

    with database.transaction() as connection:
        connection.execute(
            "UPDATE ci_repair_custody SET state = 'abandoned', "
            "custody_revision = custody_revision + 1 "
            "WHERE project_key = 'demo' AND pr_number = 4200 AND custody_id = ?",
            (old_custody_id,),
        )
    _insert_repair_custody(
        database, pr_number=4200, custody_id=new_custody_id, custody_revision=1
    )


def _bind_repair(
    journal: PullPublicationJournal,
    publication_id: str,
    token: str | None,
    *,
    custody_id: str,
    custody_revision: int = 1,
) -> Any:
    return journal.record_awaiting_integration_binding(
        publication_id,
        token=token,
        reason="stack_member_of_repair_pr_4200",
        custody_table="ci_repair_custody",
        custody_pr_number=4200,
        custody_repository=REPOSITORY,
        custody_designation_revision=custody_revision,
        custody_branch="feature/repair",
        custody_head_sha=OLD_HEAD,
        custody_id=custody_id,
    )


def test_record_awaiting_binding_derives_kind_and_validates_the_custody_id(
    database: Database, publication_journal: PullPublicationJournal
) -> None:
    """Packet 3: ``custody_kind`` is derived from the whitelisted table
    (never a second caller field); a repair binding must carry its
    ``custody_id`` and an aggregate binding must not -- each contradiction
    is a typed refusal with zero writes."""

    _insert_aggregate(database, pr_number=99, designation_revision=1)
    _insert_repair_custody(database, pr_number=4200, custody_id="custody-a")
    claim = claim_publication(publication_journal)
    publication_id = claim.publication.publication_id

    with pytest.raises(GitHubError, match="carries no custody_id"):
        publication_journal.record_awaiting_integration_binding(
            publication_id,
            token=claim.token,
            reason="stack_member_of_aggregate_pr_99",
            custody_table="aggregate_pull_requests",
            custody_pr_number=99,
            custody_repository=REPOSITORY,
            custody_designation_revision=1,
            custody_branch="feature/founding",
            custody_head_sha=OLD_HEAD,
            custody_id="custody-a",
        )
    with pytest.raises(GitHubError, match="requires its custody_id"):
        _bind_repair(publication_journal, publication_id, claim.token, custody_id=None)  # type: ignore[arg-type]
    with pytest.raises(GitHubError, match="unknown custody table"):
        publication_journal.record_awaiting_integration_binding(
            publication_id,
            token=claim.token,
            reason="x",
            custody_table="reviews",
            custody_pr_number=99,
            custody_repository=REPOSITORY,
            custody_designation_revision=1,
            custody_branch="b",
            custody_head_sha=OLD_HEAD,
            custody_id=None,
        )
    untouched = publication_journal.get(publication_id)
    assert untouched is not None
    assert untouched.state == "pending"
    assert untouched.claim_token == claim.token

    recorded = _bind_repair(
        publication_journal, publication_id, claim.token, custody_id="custody-a"
    )
    assert recorded.custody_kind == "repair"
    assert recorded.custody_id == "custody-a"
    assert recorded.custody_branch == "feature/repair"
    assert recorded.custody_tracked_head == OLD_HEAD


@pytest.mark.parametrize(
    "drift",
    ["wrong_branch", "head_advanced", "wrong_custody_id"],
)
def test_record_awaiting_binding_refuses_any_drift_from_the_observed_attempt(
    database: Database, publication_journal: PullPublicationJournal, drift: str
) -> None:
    """Packet 3: the live row must match the observed attempt on branch,
    head and ``custody_id`` too -- not only the numeric revision."""

    _insert_repair_custody(database, pr_number=4200, custody_id="custody-a")
    claim = claim_publication(publication_journal)
    publication_id = claim.publication.publication_id
    arguments: dict[str, Any] = {
        "custody_table": "ci_repair_custody",
        "custody_pr_number": 4200,
        "custody_repository": REPOSITORY,
        "custody_designation_revision": 1,
        "custody_branch": "feature/repair",
        "custody_head_sha": OLD_HEAD,
        "custody_id": "custody-a",
    }
    if drift == "wrong_branch":
        arguments["custody_branch"] = "feature/other"
    elif drift == "head_advanced":
        arguments["custody_head_sha"] = HEAD
    else:
        arguments["custody_id"] = "custody-z"

    with pytest.raises(PublicationCustodyStale):
        publication_journal.record_awaiting_integration_binding(
            publication_id, token=claim.token, reason="x", **arguments
        )
    unchanged = publication_journal.get(publication_id)
    assert unchanged is not None
    assert unchanged.state == "pending"
    assert unchanged.custody_id is None
    assert unchanged.claim_token == claim.token


def test_abandon_and_rebegin_on_two_connections_never_rebinds_a_to_b(
    tmp_path: Path,
) -> None:
    """Packet 3 (the ABA): connection 1 resolved repair attempt A and holds
    the publication claim; connection 2 abandons A and begins attempt B
    on the same pull request with the same numeric ``custody_revision``
    (1). Binding A must raise ``PublicationCustodyStale`` with zero
    publication transition and no binding to B."""

    db_path = tmp_path / "state.db"
    first = Database.open(db_path)
    second = Database.open(db_path)
    try:
        _insert_repair_custody(first, pr_number=4200, custody_id="custody-a")
        journal = PullPublicationJournal(first, now=lambda: NOW)
        claim = journal.claim(
            "demo", REPOSITORY, "feature/eng-9", HEAD,
            base_ref="main", first_event_id="event-1", request=PUBLICATION_REQUEST,
        )
        publication_id = claim.publication.publication_id

        _replace_repair_custody(
            second, old_custody_id="custody-a", new_custody_id="custody-b"
        )

        with pytest.raises(PublicationCustodyStale):
            _bind_repair(journal, publication_id, claim.token, custody_id="custody-a")

        row = journal.get(publication_id)
        assert row is not None
        assert row.state == "pending"
        assert row.custody_kind is None
        assert row.custody_id is None
        assert row.claim_token == claim.token
        # Binding the EXACT live attempt B under the same live token does
        # record -- with B's own identity, never A's.
        bound = _bind_repair(
            journal, publication_id, claim.token, custody_id="custody-b"
        )
        assert bound.custody_id == "custody-b"
        assert bound.custody_designation_revision == 1
    finally:
        second.close()
        first.close()


def test_awaiting_binding_replay_reopens_when_the_repair_attempt_was_replaced(
    database: Database, publication_journal: PullPublicationJournal
) -> None:
    """Packet 3 (replay): a binding proven under attempt A is revalidated
    against the persisted ``custody_id`` -- after A is abandoned and B
    begun at the same pull request and numeric revision, the replay
    reopens the row to a fresh live claim (redecide) instead of adopting
    it as if it named B."""

    _insert_repair_custody(database, pr_number=4200, custody_id="custody-a")
    claim = claim_publication(publication_journal)
    publication_id = claim.publication.publication_id
    _bind_repair(
        publication_journal, publication_id, claim.token, custody_id="custody-a"
    )

    # Still the exact live attempt: adopted, no write.
    assert claim_publication(publication_journal).token is None

    _replace_repair_custody(
        database, old_custody_id="custody-a", new_custody_id="custody-b"
    )

    replay = claim_publication(publication_journal)

    assert replay.token is not None
    assert replay.publication.publication_id == publication_id
    assert replay.publication.state == "pending"
    assert replay.publication.reason == "custody_binding_no_longer_live"
    assert replay.publication.custody_id is None
    assert replay.publication.custody_kind is None


def test_record_awaiting_binding_establishes_token_ownership_before_custody_drift(
    database: Database, publication_journal: PullPublicationJournal, clock: Clock
) -> None:
    """Packet 3: when the publication token is stale AND the custody
    drifted, the stale-token loser gets the token refusal (the caller
    reports ``publication_claim_lost``), never ``PublicationCustodyStale``
    -- and a still-owning token binding a stale observation gets exactly
    ``PublicationCustodyStale``. Both with zero writes."""

    _insert_repair_custody(database, pr_number=4200, custody_id="custody-a")
    stale = claim_publication(publication_journal)
    publication_id = stale.publication.publication_id
    clock.advance(301)
    owner = claim_publication(publication_journal)
    assert owner.token is not None and owner.token != stale.token
    _replace_repair_custody(
        database, old_custody_id="custody-a", new_custody_id="custody-b"
    )
    before = publication_journal.get(publication_id)

    with pytest.raises(GitHubError, match="stale claim token") as excinfo:
        _bind_repair(
            publication_journal, publication_id, stale.token, custody_id="custody-a"
        )
    assert not isinstance(excinfo.value, PublicationCustodyStale)
    assert publication_journal.get(publication_id) == before

    with pytest.raises(PublicationCustodyStale):
        _bind_repair(
            publication_journal, publication_id, owner.token, custody_id="custody-a"
        )
    assert publication_journal.get(publication_id) == before
    assert before is not None and before.claim_token == owner.token


@pytest.mark.parametrize("custody", ["aggregate", "repair"])
def test_two_connections_race_binding_against_custody_transition_yield_one_authority(
    tmp_path: Path, custody: str
) -> None:
    """Packet 3 (competing mutation): the awaiting write races the custody
    transition it observed against -- an aggregate release/redesignation
    (``designation_revision`` advances) or a repair abandon/replacement
    (fresh ``custody_id``) -- on two connections. Whichever serializes
    first is the one authority: either the binding recorded EXACTLY the
    observed attempt (and the very next claim reopens it, since that
    attempt is gone), or it was refused stale with the row untouched.
    Never a binding that names the replacement."""

    db_path = tmp_path / "state.db"
    setup = Database.open(db_path)
    try:
        if custody == "aggregate":
            _insert_aggregate(setup, pr_number=99, designation_revision=1)
        else:
            _insert_repair_custody(setup, pr_number=4200, custody_id="custody-a")
        journal = PullPublicationJournal(setup, now=lambda: NOW)
        claim = journal.claim(
            "demo", REPOSITORY, "feature/eng-9", HEAD,
            base_ref="main", first_event_id="event-1", request=PUBLICATION_REQUEST,
        )
        publication_id = claim.publication.publication_id
        token = claim.token
    finally:
        setup.close()

    barrier = threading.Barrier(2)
    results: dict[str, str] = {}

    def bind() -> None:
        database = Database.open(db_path)
        journal = PullPublicationJournal(database, now=lambda: NOW)
        barrier.wait()
        try:
            if custody == "aggregate":
                journal.record_awaiting_integration_binding(
                    publication_id,
                    token=token,
                    reason="stack_member_of_aggregate_pr_99",
                    custody_table="aggregate_pull_requests",
                    custody_pr_number=99,
                    custody_repository=REPOSITORY,
                    custody_designation_revision=1,
                    custody_branch="feature/founding",
                    custody_head_sha=OLD_HEAD,
                    custody_id=None,
                )
            else:
                _bind_repair(journal, publication_id, token, custody_id="custody-a")
            results["binder"] = "bound"
        except PublicationCustodyStale:
            results["binder"] = "stale"
        finally:
            database.close()

    def transition() -> None:
        database = Database.open(db_path)
        barrier.wait()
        try:
            if custody == "aggregate":
                with database.transaction() as connection:
                    connection.execute(
                        "UPDATE aggregate_pull_requests SET designation_revision = 2 "
                        "WHERE project_key = 'demo' AND pr_number = 99"
                    )
            else:
                _replace_repair_custody(
                    database, old_custody_id="custody-a", new_custody_id="custody-b"
                )
        finally:
            database.close()

    threads = [threading.Thread(target=bind), threading.Thread(target=transition)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    survivor = Database.open(db_path)
    try:
        journal = PullPublicationJournal(survivor, now=lambda: NOW)
        row = journal.get(publication_id)
        assert row is not None
        if results["binder"] == "bound":
            assert row.state == "awaiting_integration_binding"
            assert row.custody_designation_revision == 1
            if custody == "aggregate":
                assert row.custody_kind == "aggregate"
                assert row.custody_id is None
            else:
                assert row.custody_kind == "repair"
                assert row.custody_id == "custody-a"
            # The attempt it names is gone: the next claim reopens, never
            # a stale awaiting result surviving replay.
            replay = journal.claim(
                "demo", REPOSITORY, "feature/eng-9", HEAD,
                base_ref="main", first_event_id="event-2", request=PUBLICATION_REQUEST,
            )
            assert replay.token is not None
            assert replay.publication.state == "pending"
            assert replay.publication.custody_kind is None
        else:
            assert row.state == "pending"
            assert row.custody_kind is None
            assert row.claim_token == token
    finally:
        survivor.close()


# --- INFRA-381 correction af0d84c0 packet 2: exact-row published refusal ---


def _publish(journal: PullPublicationJournal) -> str:
    claim = claim_publication(journal)
    publication_id = claim.publication.publication_id
    journal.mark_attempted(publication_id, token=claim.token)
    journal.complete(
        publication_id,
        token=claim.token,
        pr_number=NEW_PR_NUMBER,
        response={"number": NEW_PR_NUMBER},
    )
    return publication_id


def test_refuse_published_transitions_the_exact_row_once_with_one_event(
    database: Database, publication_journal: PullPublicationJournal
) -> None:
    """Packet 2: a published row is refused through an exact-row
    compare-and-set (identity + recorded pull number + 'published'),
    appending the ONE ``candidate.publication_refused`` event atomically;
    a later claim adopts the refused row; the original publication stays
    as the ``response`` audit trail."""

    publication_id = _publish(publication_journal)

    refused = publication_journal.refuse_published(
        publication_id,
        project_key="demo",
        repository=REPOSITORY,
        head_ref="feature/eng-9",
        head_sha=HEAD,
        base_ref="main",
        pr_number=NEW_PR_NUMBER,
        reason="pull_request_closed",
    )

    assert refused.state == "refused"
    assert refused.reason == "pull_request_closed"
    assert refused.pr_number is None
    assert refused.claim_token is None
    assert refused.response == {"number": NEW_PR_NUMBER}
    events = database.execute(
        "SELECT aggregate_id, payload_json FROM events "
        "WHERE event_type = 'candidate.publication_refused'"
    ).fetchall()
    assert len(events) == 1
    assert events[0]["aggregate_id"] == publication_id
    assert json.loads(events[0]["payload_json"]) == {
        "project_key": "demo",
        "repository": REPOSITORY,
        "head_sha": HEAD,
        "reason": "pull_request_closed",
        "publication_id": publication_id,
    }
    adopted = claim_publication(publication_journal)
    assert adopted.token is None
    assert adopted.publication == refused

    # Already moved on: the identical transition is a typed zero-write.
    with pytest.raises(GitHubError, match="competing transition"):
        publication_journal.refuse_published(
            publication_id,
            project_key="demo",
            repository=REPOSITORY,
            head_ref="feature/eng-9",
            head_sha=HEAD,
            base_ref="main",
            pr_number=NEW_PR_NUMBER,
            reason="pull_request_closed",
        )
    assert publication_journal.get(publication_id) == refused
    assert database.scalar(
        "SELECT count(*) FROM events WHERE event_type = 'candidate.publication_refused'"
    ) == 1


@pytest.mark.parametrize(
    "field, value",
    [
        ("pr_number", NEW_PR_NUMBER + 1),
        ("base_ref", "develop"),
        ("head_sha", OLD_HEAD),
        ("repository", "fork/demo"),
    ],
)
def test_refuse_published_refuses_a_row_whose_identity_differs(
    database: Database,
    publication_journal: PullPublicationJournal,
    field: str,
    value: Any,
) -> None:
    """Packet 2: the exact PR/repository/head/base identity is part of
    the compare-and-set; any mismatch is a typed zero-write refusal."""

    publication_id = _publish(publication_journal)
    arguments: dict[str, Any] = {
        "project_key": "demo",
        "repository": REPOSITORY,
        "head_ref": "feature/eng-9",
        "head_sha": HEAD,
        "base_ref": "main",
        "pr_number": NEW_PR_NUMBER,
        "reason": "pull_request_closed",
    }
    arguments[field] = value
    before = publication_journal.get(publication_id)

    with pytest.raises(GitHubError, match="competing transition"):
        publication_journal.refuse_published(publication_id, **arguments)

    assert publication_journal.get(publication_id) == before
    assert before is not None and before.state == "published"
    assert database.scalar(
        "SELECT count(*) FROM events WHERE event_type = 'candidate.publication_refused'"
    ) == 0


def test_two_connections_race_refuse_published_yield_one_winner_and_one_event(
    tmp_path: Path,
) -> None:
    """Packet 2 (competing mutation): two replays refusing the same
    published row on independent connections -- exactly one CAS wins,
    the loser raises typed with zero writes, one event total."""

    db_path = tmp_path / "state.db"
    setup = Database.open(db_path)
    try:
        publication_id = _publish(PullPublicationJournal(setup, now=lambda: NOW))
    finally:
        setup.close()

    barrier = threading.Barrier(2)
    results: dict[str, str] = {}

    def refuse(name: str) -> None:
        database = Database.open(db_path)
        journal = PullPublicationJournal(database, now=lambda: NOW)
        barrier.wait()
        try:
            journal.refuse_published(
                publication_id,
                project_key="demo",
                repository=REPOSITORY,
                head_ref="feature/eng-9",
                head_sha=HEAD,
                base_ref="main",
                pr_number=NEW_PR_NUMBER,
                reason="pull_request_closed",
            )
            results[name] = "won"
        except GitHubError:
            results[name] = "lost"
        finally:
            database.close()

    threads = [threading.Thread(target=refuse, args=(f"w{i}",)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(results.values()) == ["lost", "won"]
    survivor = Database.open(db_path)
    try:
        row = PullPublicationJournal(survivor).get(publication_id)
        assert row is not None and row.state == "refused"
        assert survivor.scalar(
            "SELECT count(*) FROM events "
            "WHERE event_type = 'candidate.publication_refused'"
        ) == 1
    finally:
        survivor.close()


# --- INFRA-333: GitHub Actions post-merge CI authority --------------------

ACTIONS_SHA = "5" * 40
FOREIGN_SHA = "6" * 40
ACTIONS_REPOSITORY = REPOSITORY
CHECK_RUNS_PATH = f"/repos/{ACTIONS_REPOSITORY}/commits/{ACTIONS_SHA}/check-runs"


def check_run_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": 111,
        "name": "Lint",
        "status": "completed",
        "conclusion": "success",
        "html_url": "https://github.com/j-paterson/demo/actions/runs/111",
        "head_sha": ACTIONS_SHA,
        # INFRA-333 P1: every run's OWN rerun-dedup identity. Defaulted the
        # same way across every call in this file, so a name-only rerun
        # (the ordinary case every OTHER test here exercises) shares the
        # SAME check_suite/app and is still collapsed to its highest run
        # id; tests that want two DISTINCT lineages override one of these.
        "check_suite": {"id": 900},
        "app": {"id": 15368, "slug": "github-actions"},
    }
    payload.update(overrides)
    return payload


def check_runs_page(
    runs: list[dict[str, Any]], *, total_count: int | None = None
) -> dict[str, Any]:
    return {
        "total_count": total_count if total_count is not None else len(runs),
        "check_runs": runs,
    }


@pytest.fixture
def actions_client(transport: FakeTransport) -> GitHubActionsClient:
    return GitHubActionsClient(transport=transport)


def test_check_runs_for_sha_parses_validated_fields(
    actions_client: GitHubActionsClient, transport: FakeTransport
) -> None:
    transport.queue(
        "GET",
        CHECK_RUNS_PATH,
        GitHubResponse(
            200,
            check_runs_page(
                [
                    check_run_payload(id=1, name="Lint"),
                    check_run_payload(id=2, name="Typecheck", conclusion="neutral"),
                ]
            ),
        ),
    )
    runs = actions_client.check_runs_for_sha(ACTIONS_REPOSITORY, ACTIONS_SHA)
    assert runs == (
        CheckRun(
            name="Lint",
            status="completed",
            conclusion="success",
            run_id=1,
            html_url="https://github.com/j-paterson/demo/actions/runs/111",
            head_sha=ACTIONS_SHA,
            check_suite_id=900,
            app_id=15368,
            app_slug="github-actions",
        ),
        CheckRun(
            name="Typecheck",
            status="completed",
            conclusion="neutral",
            run_id=2,
            html_url="https://github.com/j-paterson/demo/actions/runs/111",
            head_sha=ACTIONS_SHA,
            check_suite_id=900,
            app_id=15368,
            app_slug="github-actions",
        ),
    )
    method, path, query, body = transport.calls[0]
    assert method == "GET"
    assert path == CHECK_RUNS_PATH
    assert query == {"per_page": "100", "page": "1", "filter": "latest"}
    assert body is None


def test_check_runs_for_sha_paginates_until_total_count_reached(
    actions_client: GitHubActionsClient, transport: FakeTransport
) -> None:
    transport.queue(
        "GET",
        CHECK_RUNS_PATH,
        GitHubResponse(
            200, check_runs_page([check_run_payload(id=1)], total_count=2)
        ),
    )
    transport.queue(
        "GET",
        CHECK_RUNS_PATH,
        GitHubResponse(
            200, check_runs_page([check_run_payload(id=2)], total_count=2)
        ),
    )
    runs = actions_client.check_runs_for_sha(ACTIONS_REPOSITORY, ACTIONS_SHA)
    assert [run.run_id for run in runs] == [1, 2]
    pages = [call[2]["page"] for call in transport.calls]
    assert pages == ["1", "2"]


def test_check_runs_for_sha_page_bound_exhausted_fails_closed(
    transport: FakeTransport,
) -> None:
    client = GitHubActionsClient(transport=transport, max_pages=1)
    transport.queue(
        "GET",
        CHECK_RUNS_PATH,
        GitHubResponse(
            200, check_runs_page([check_run_payload(id=1)], total_count=2)
        ),
    )
    with pytest.raises(GitHubError, match="page bound exhausted"):
        client.check_runs_for_sha(ACTIONS_REPOSITORY, ACTIONS_SHA)


def test_check_runs_for_sha_rejects_non_200(
    actions_client: GitHubActionsClient, transport: FakeTransport
) -> None:
    transport.queue(
        "GET", CHECK_RUNS_PATH, GitHubResponse(500, {"message": "boom"})
    )
    with pytest.raises(GitHubError):
        actions_client.check_runs_for_sha(ACTIONS_REPOSITORY, ACTIONS_SHA)


def test_check_runs_for_sha_rejects_malformed_payload(
    actions_client: GitHubActionsClient, transport: FakeTransport
) -> None:
    transport.queue("GET", CHECK_RUNS_PATH, GitHubResponse(200, []))
    with pytest.raises(GitHubError):
        actions_client.check_runs_for_sha(ACTIONS_REPOSITORY, ACTIONS_SHA)


def test_check_runs_for_sha_rejects_an_unknown_completed_conclusion(
    actions_client: GitHubActionsClient, transport: FakeTransport
) -> None:
    transport.queue(
        "GET",
        CHECK_RUNS_PATH,
        GitHubResponse(
            200, check_runs_page([check_run_payload(conclusion="bogus")])
        ),
    )
    with pytest.raises(GitHubError, match="conclusion"):
        actions_client.check_runs_for_sha(ACTIONS_REPOSITORY, ACTIONS_SHA)


def test_check_runs_for_sha_accepts_the_documented_stale_conclusion(
    actions_client: GitHubActionsClient, transport: FakeTransport
) -> None:
    """INFRA-333 P2: ``stale`` is GitHub's documented eighth completed
    conclusion; it must parse, never raise ``GitHubError``."""

    transport.queue(
        "GET",
        CHECK_RUNS_PATH,
        GitHubResponse(
            200, check_runs_page([check_run_payload(conclusion="stale")])
        ),
    )
    runs = actions_client.check_runs_for_sha(ACTIONS_REPOSITORY, ACTIONS_SHA)
    assert runs[0].conclusion == "stale"


def test_check_runs_for_sha_accepts_a_null_check_suite(
    actions_client: GitHubActionsClient, transport: FakeTransport
) -> None:
    """INFRA-333 P1 correction: GitHub's REST schema documents
    ``check_suite`` as required-but-NULLABLE. A null ``check_suite`` is a
    normal, documented shape -- never a malformed response -- so it must
    parse, carrying ``check_suite_id=None`` through, never raise
    ``GitHubError``."""

    transport.queue(
        "GET",
        CHECK_RUNS_PATH,
        GitHubResponse(
            200, check_runs_page([check_run_payload(check_suite=None)])
        ),
    )
    runs = actions_client.check_runs_for_sha(ACTIONS_REPOSITORY, ACTIONS_SHA)
    assert runs[0].check_suite_id is None


def test_check_runs_for_sha_accepts_a_null_app(
    actions_client: GitHubActionsClient, transport: FakeTransport
) -> None:
    """Same INFRA-333 P1 correction, for the equally nullable ``app``."""

    transport.queue(
        "GET",
        CHECK_RUNS_PATH,
        GitHubResponse(200, check_runs_page([check_run_payload(app=None)])),
    )
    runs = actions_client.check_runs_for_sha(ACTIONS_REPOSITORY, ACTIONS_SHA)
    assert runs[0].app_id is None
    assert runs[0].app_slug is None


@pytest.mark.parametrize(
    "check_suite", [123, "bogus", [], {}, {"id": "not-an-int"}, {"id": True}]
)
def test_check_runs_for_sha_rejects_a_malformed_non_null_check_suite(
    actions_client: GitHubActionsClient,
    transport: FakeTransport,
    check_suite: Any,
) -> None:
    """A NON-null ``check_suite`` is still parsed strictly: only a
    documented ``null`` is accepted as a genuine absence -- anything else
    that isn't a valid object with its own integer ``id`` still fails
    closed."""

    transport.queue(
        "GET",
        CHECK_RUNS_PATH,
        GitHubResponse(
            200, check_runs_page([check_run_payload(check_suite=check_suite)])
        ),
    )
    with pytest.raises(GitHubError, match="check_suite"):
        actions_client.check_runs_for_sha(ACTIONS_REPOSITORY, ACTIONS_SHA)


@pytest.mark.parametrize(
    "app", [123, "bogus", [], {}, {"id": "not-an-int"}, {"id": True}]
)
def test_check_runs_for_sha_rejects_a_malformed_non_null_app(
    actions_client: GitHubActionsClient,
    transport: FakeTransport,
    app: Any,
) -> None:
    """Same fail-closed treatment for a NON-null, malformed ``app``."""

    transport.queue(
        "GET",
        CHECK_RUNS_PATH,
        GitHubResponse(200, check_runs_page([check_run_payload(app=app)])),
    )
    with pytest.raises(GitHubError, match="app"):
        actions_client.check_runs_for_sha(ACTIONS_REPOSITORY, ACTIONS_SHA)


def test_check_runs_for_sha_rejects_a_malformed_non_null_app_slug(
    actions_client: GitHubActionsClient, transport: FakeTransport
) -> None:
    transport.queue(
        "GET",
        CHECK_RUNS_PATH,
        GitHubResponse(
            200,
            check_runs_page(
                [check_run_payload(app={"id": 15368, "slug": 42})]
            ),
        ),
    )
    with pytest.raises(GitHubError, match="app slug"):
        actions_client.check_runs_for_sha(ACTIONS_REPOSITORY, ACTIONS_SHA)


def test_check_runs_for_sha_rejects_invalid_head_sha(
    actions_client: GitHubActionsClient, transport: FakeTransport
) -> None:
    transport.queue(
        "GET",
        CHECK_RUNS_PATH,
        GitHubResponse(
            200, check_runs_page([check_run_payload(head_sha="not-a-sha")])
        ),
    )
    with pytest.raises(GitHubError):
        actions_client.check_runs_for_sha(ACTIONS_REPOSITORY, ACTIONS_SHA)


@pytest.fixture
def actions_adapter(actions_client: GitHubActionsClient) -> GitHubActionsStatusAdapter:
    return GitHubActionsStatusAdapter(actions_client)


def test_actions_adapter_success_when_every_run_passes(
    actions_adapter: GitHubActionsStatusAdapter, transport: FakeTransport
) -> None:
    transport.queue(
        "GET",
        CHECK_RUNS_PATH,
        GitHubResponse(
            200,
            check_runs_page(
                [
                    check_run_payload(id=1, name="Lint", conclusion="success"),
                    check_run_payload(id=2, name="Unit", conclusion="skipped"),
                ]
            ),
        ),
    )
    check = actions_adapter.check(ACTIONS_REPOSITORY, "main", ACTIONS_SHA)
    assert check.outcome == "success"


def test_actions_adapter_failure_names_check_run_id_and_url(
    actions_adapter: GitHubActionsStatusAdapter, transport: FakeTransport
) -> None:
    transport.queue(
        "GET",
        CHECK_RUNS_PATH,
        GitHubResponse(
            200,
            check_runs_page(
                [
                    check_run_payload(
                        id=42,
                        name="Lint",
                        conclusion="failure",
                        html_url="https://github.com/j-paterson/demo/actions/runs/42",
                    ),
                    check_run_payload(id=43, name="Hydrate", conclusion="success"),
                ]
            ),
        ),
    )
    check = actions_adapter.check(ACTIONS_REPOSITORY, "main", ACTIONS_SHA)
    assert check.outcome == "failure"
    assert "Lint" in check.reason
    assert any(
        "42" in line
        and "https://github.com/j-paterson/demo/actions/runs/42" in line
        and "failure" in line
        for line in check.evidence
    )
    # A passing sibling run is never folded into the failure evidence.
    assert not any("Hydrate" in line for line in check.evidence)


def test_actions_adapter_nonterminal_for_queued_or_in_progress(
    actions_adapter: GitHubActionsStatusAdapter, transport: FakeTransport
) -> None:
    transport.queue(
        "GET",
        CHECK_RUNS_PATH,
        GitHubResponse(
            200,
            check_runs_page(
                [check_run_payload(status="in_progress", conclusion=None)]
            ),
        ),
    )
    check = actions_adapter.check(ACTIONS_REPOSITORY, "main", ACTIONS_SHA)
    assert check.outcome == "nonterminal"


def test_actions_adapter_nonterminal_when_zero_check_runs(
    actions_adapter: GitHubActionsStatusAdapter, transport: FakeTransport
) -> None:
    transport.queue("GET", CHECK_RUNS_PATH, GitHubResponse(200, check_runs_page([])))
    check = actions_adapter.check(ACTIONS_REPOSITORY, "main", ACTIONS_SHA)
    assert check.outcome == "nonterminal"
    assert ACTIONS_SHA in check.reason


def test_actions_adapter_ignores_a_stale_head_sha_result(
    actions_adapter: GitHubActionsStatusAdapter, transport: FakeTransport
) -> None:
    """A run whose OWN head_sha disagrees with the request is ignored.

    Here it is the only run returned, so with it excluded there are zero
    relevant runs left -- nonterminal, never a fabricated success from an
    unrelated commit's result.
    """

    transport.queue(
        "GET",
        CHECK_RUNS_PATH,
        GitHubResponse(
            200,
            check_runs_page(
                [check_run_payload(head_sha=FOREIGN_SHA, conclusion="failure")]
            ),
        ),
    )
    check = actions_adapter.check(ACTIONS_REPOSITORY, "main", ACTIONS_SHA)
    assert check.outcome == "nonterminal"
    assert "stale" in check.reason or "ignored" in check.reason


def test_actions_adapter_a_foreign_result_never_masks_a_real_failure(
    actions_adapter: GitHubActionsStatusAdapter, transport: FakeTransport
) -> None:
    transport.queue(
        "GET",
        CHECK_RUNS_PATH,
        GitHubResponse(
            200,
            check_runs_page(
                [
                    check_run_payload(head_sha=FOREIGN_SHA, conclusion="success"),
                    check_run_payload(
                        id=7, name="Typecheck", head_sha=ACTIONS_SHA,
                        conclusion="failure",
                    ),
                ]
            ),
        ),
    )
    check = actions_adapter.check(ACTIONS_REPOSITORY, "main", ACTIONS_SHA)
    assert check.outcome == "failure"
    assert "Typecheck" in check.reason


def test_actions_adapter_sanitizes_evidence(
    actions_adapter: GitHubActionsStatusAdapter, transport: FakeTransport
) -> None:
    transport.queue(
        "GET",
        CHECK_RUNS_PATH,
        GitHubResponse(
            200,
            check_runs_page(
                [
                    check_run_payload(
                        name="Lint token: leaked-secret\r\n",
                        conclusion="failure",
                    )
                ]
            ),
        ),
    )
    check = actions_adapter.check(ACTIONS_REPOSITORY, "main", ACTIONS_SHA)
    assert check.outcome == "failure"
    for text in (check.reason, *check.evidence):
        assert "leaked-secret" not in text
        assert "\n" not in text and "\r" not in text


def test_actions_adapter_nonterminal_for_a_waiting_status(
    actions_adapter: GitHubActionsStatusAdapter, transport: FakeTransport
) -> None:
    """A job held on an environment protection rule reports GitHub Checks
    status ``waiting`` -- one of the documented, non-``completed`` statuses
    (queued|in_progress|completed|waiting|requested|pending). It must never
    fail closed the whole authority read; it is nonterminal like any other
    still-running check."""

    transport.queue(
        "GET",
        CHECK_RUNS_PATH,
        GitHubResponse(
            200,
            check_runs_page(
                [check_run_payload(status="waiting", conclusion=None)]
            ),
        ),
    )
    check = actions_adapter.check(ACTIONS_REPOSITORY, "main", ACTIONS_SHA)
    assert check.outcome == "nonterminal"


@pytest.mark.parametrize("status", ["requested", "pending"])
def test_actions_adapter_nonterminal_for_other_documented_statuses(
    actions_adapter: GitHubActionsStatusAdapter,
    transport: FakeTransport,
    status: str,
) -> None:
    transport.queue(
        "GET",
        CHECK_RUNS_PATH,
        GitHubResponse(
            200, check_runs_page([check_run_payload(status=status, conclusion=None)])
        ),
    )
    check = actions_adapter.check(ACTIONS_REPOSITORY, "main", ACTIONS_SHA)
    assert check.outcome == "nonterminal"


def test_actions_adapter_nonterminal_for_action_required(
    actions_adapter: GitHubActionsStatusAdapter, transport: FakeTransport
) -> None:
    """``action_required`` means a human must act -- the GitHub Actions
    analogue of a CircleCI hold -- never a code failure."""

    transport.queue(
        "GET",
        CHECK_RUNS_PATH,
        GitHubResponse(
            200,
            check_runs_page(
                [check_run_payload(conclusion="action_required")]
            ),
        ),
    )
    check = actions_adapter.check(ACTIONS_REPOSITORY, "main", ACTIONS_SHA)
    assert check.outcome == "nonterminal"


@pytest.mark.parametrize(
    "conclusion",
    ["cancelled", "failure", "timed_out", "startup_failure", "stale"],
)
def test_actions_adapter_still_fails_on_the_real_failure_conclusions(
    actions_adapter: GitHubActionsStatusAdapter,
    transport: FakeTransport,
    conclusion: str,
) -> None:
    transport.queue(
        "GET",
        CHECK_RUNS_PATH,
        GitHubResponse(
            200, check_runs_page([check_run_payload(conclusion=conclusion)])
        ),
    )
    check = actions_adapter.check(ACTIONS_REPOSITORY, "main", ACTIONS_SHA)
    assert check.outcome == "failure"


def test_actions_adapter_dedupes_reruns_of_the_same_check_keeping_the_latest(
    actions_adapter: GitHubActionsStatusAdapter, transport: FakeTransport
) -> None:
    """A rerun leaves the old failed run of the SAME check name, check
    suite, and app behind alongside its own successful rerun (a real
    rerun: same name, same suite/app, higher run id); the adapter must
    keep only the highest run id for that identity, never let the
    superseded failure win."""

    transport.queue(
        "GET",
        CHECK_RUNS_PATH,
        GitHubResponse(
            200,
            check_runs_page(
                [
                    check_run_payload(id=1, name="Lint", conclusion="failure"),
                    check_run_payload(id=2, name="Lint", conclusion="success"),
                ]
            ),
        ),
    )
    check = actions_adapter.check(ACTIONS_REPOSITORY, "main", ACTIONS_SHA)
    assert check.outcome == "success"


def test_actions_adapter_dedupe_keeps_latest_when_it_is_still_running(
    actions_adapter: GitHubActionsStatusAdapter, transport: FakeTransport
) -> None:
    transport.queue(
        "GET",
        CHECK_RUNS_PATH,
        GitHubResponse(
            200,
            check_runs_page(
                [
                    check_run_payload(id=1, name="Lint", conclusion="failure"),
                    check_run_payload(
                        id=2, name="Lint", status="in_progress", conclusion=None
                    ),
                ]
            ),
        ),
    )
    check = actions_adapter.check(ACTIONS_REPOSITORY, "main", ACTIONS_SHA)
    assert check.outcome == "nonterminal"


def test_actions_adapter_distinct_check_suites_sharing_a_name_both_count(
    actions_adapter: GitHubActionsStatusAdapter, transport: FakeTransport
) -> None:
    """INFRA-333 P1 recurrence: two DISTINCT completed runs that merely
    share a name -- id 100 failure from one check suite, id 101 success
    from a DIFFERENT check suite -- are NOT the same rerun lineage and
    must never collapse into whichever has the higher run id. The
    failure must win, with the failed run's own evidence."""

    transport.queue(
        "GET",
        CHECK_RUNS_PATH,
        GitHubResponse(
            200,
            check_runs_page(
                [
                    check_run_payload(
                        id=100,
                        name="test",
                        conclusion="failure",
                        check_suite={"id": 500},
                        html_url="https://github.com/j-paterson/demo/actions/runs/100",
                    ),
                    check_run_payload(
                        id=101,
                        name="test",
                        conclusion="success",
                        check_suite={"id": 501},
                    ),
                ]
            ),
        ),
    )
    check = actions_adapter.check(ACTIONS_REPOSITORY, "main", ACTIONS_SHA)
    assert check.outcome == "failure"
    assert any(
        "100" in line
        and "failure" in line
        and "https://github.com/j-paterson/demo/actions/runs/100" in line
        for line in check.evidence
    )


def test_actions_adapter_distinct_apps_sharing_a_name_both_count(
    actions_adapter: GitHubActionsStatusAdapter, transport: FakeTransport
) -> None:
    """Same check suite, but two DIFFERENT apps publishing the same check
    name, is likewise not one rerun lineage."""

    transport.queue(
        "GET",
        CHECK_RUNS_PATH,
        GitHubResponse(
            200,
            check_runs_page(
                [
                    check_run_payload(
                        id=200,
                        name="test",
                        conclusion="failure",
                        app={"id": 1, "slug": "legacy-ci"},
                    ),
                    check_run_payload(
                        id=201,
                        name="test",
                        conclusion="success",
                        app={"id": 15368, "slug": "github-actions"},
                    ),
                ]
            ),
        ),
    )
    check = actions_adapter.check(ACTIONS_REPOSITORY, "main", ACTIONS_SHA)
    assert check.outcome == "failure"
    assert any("200" in line and "failure" in line for line in check.evidence)


@pytest.mark.parametrize("conclusion", ["stale", "failure"])
def test_actions_adapter_classifies_nullable_identity_terminal_runs(
    actions_adapter: GitHubActionsStatusAdapter,
    transport: FakeTransport,
    conclusion: str,
) -> None:
    """INFRA-333 P1 correction: a completed run with a NULL check_suite
    AND app (a normal, documented GitHub shape) must classify through the
    adapter without raising ``GitHubError`` -- including GitHub's own
    ``stale`` and ordinary ``failure`` terminal conclusions."""

    transport.queue(
        "GET",
        CHECK_RUNS_PATH,
        GitHubResponse(
            200,
            check_runs_page(
                [
                    check_run_payload(
                        conclusion=conclusion, check_suite=None, app=None
                    )
                ]
            ),
        ),
    )
    check = actions_adapter.check(ACTIONS_REPOSITORY, "main", ACTIONS_SHA)
    assert check.outcome == "failure"


def test_actions_adapter_nullable_identity_failure_beside_a_complete_identity_success(
    actions_adapter: GitHubActionsStatusAdapter, transport: FakeTransport
) -> None:
    """A nullable-identity failed run sharing a NAME with a separate,
    COMPLETE-identity successful run must never collapse together --
    neither identity proves the other is the same rerun lineage -- and
    the failure must win with its OWN evidence, regardless of which run
    id is numerically higher."""

    transport.queue(
        "GET",
        CHECK_RUNS_PATH,
        GitHubResponse(
            200,
            check_runs_page(
                [
                    check_run_payload(
                        id=1,
                        name="test",
                        conclusion="failure",
                        check_suite=None,
                        app=None,
                        html_url="https://github.com/j-paterson/demo/actions/runs/1",
                    ),
                    check_run_payload(
                        id=2,
                        name="test",
                        conclusion="success",
                        check_suite={"id": 900},
                        app={"id": 15368, "slug": "github-actions"},
                    ),
                ]
            ),
        ),
    )
    check = actions_adapter.check(ACTIONS_REPOSITORY, "main", ACTIONS_SHA)
    assert check.outcome == "failure"
    assert any(
        "1" in line
        and "failure" in line
        and "https://github.com/j-paterson/demo/actions/runs/1" in line
        for line in check.evidence
    )


def test_actions_adapter_evidence_caps_a_long_run_name_and_keeps_the_conclusion(
    actions_adapter: GitHubActionsStatusAdapter, transport: FakeTransport
) -> None:
    """The evidence line must use a wide enough limit, and cap the name
    field itself, so a long check name never truncates away the trailing
    conclusion the corrective candidate needs to read."""

    long_name = "Lint " + ("x" * 300)
    transport.queue(
        "GET",
        CHECK_RUNS_PATH,
        GitHubResponse(
            200,
            check_runs_page(
                [check_run_payload(name=long_name, conclusion="failure")]
            ),
        ),
    )
    check = actions_adapter.check(ACTIONS_REPOSITORY, "main", ACTIONS_SHA)
    assert check.outcome == "failure"
    assert len(check.evidence) == 1
    evidence = check.evidence[0]
    assert evidence.endswith("failure")
    assert len(long_name) > 120
    assert "x" * 300 not in evidence


# --- INFRA-443: closing the pull request a corrections verdict freed ------

COMMENTS_PATH = "/repos/j-paterson/demo/issues/14/comments"


def test_close_pull_request_comments_then_closes(
    github: GitHubClient, transport: FakeTransport
) -> None:
    """INFRA-443: the explanation lands BEFORE the close, so whoever opens
    the pull request next reads why it is closed rather than finding it
    shut with no reason. The live state is read from GitHub first, never
    assumed from the caller."""

    transport.queue("GET", PULLS_PATH, GitHubResponse(200, pull_payload()))
    transport.queue("POST", COMMENTS_PATH, GitHubResponse(201, {"id": 1}))
    transport.queue("PATCH", PULLS_PATH, GitHubResponse(200, pull_payload()))

    assert github.close_pull_request(REPOSITORY, 14, comment="needs work") == "closed"
    assert [(call[0], call[1]) for call in transport.calls] == [
        ("GET", PULLS_PATH),
        ("POST", COMMENTS_PATH),
        ("PATCH", PULLS_PATH),
    ]
    assert transport.calls[1][3] == {"body": "needs work"}
    assert transport.calls[2][3] == {"state": "closed"}


def test_close_pull_request_treats_an_already_closed_pull_as_success(
    github: GitHubClient, transport: FakeTransport
) -> None:
    """INFRA-443: idempotence. A retry after a lost response finds the pull
    request already closed and CONVERGES -- no second comment, no second
    PATCH, and no error for the caller to treat as a failure."""

    transport.queue(
        "GET", PULLS_PATH, GitHubResponse(200, pull_payload(state="closed"))
    )

    assert (
        github.close_pull_request(REPOSITORY, 14, comment="needs work")
        == "already_closed"
    )
    assert [(call[0], call[1]) for call in transport.calls] == [("GET", PULLS_PATH)]


def test_get_pull_request_raises_a_missing_error_for_a_404(
    github: GitHubClient, transport: FakeTransport
) -> None:
    """INFRA-443 correction (MAJOR 2): a 404 is a distinct, DEFINITIVE
    answer -- the pull request does not exist -- so a caller whose whole
    job is to close it converges instead of retrying for ever."""

    transport.queue("GET", PULLS_PATH, GitHubResponse(404, {"message": "no"}))

    with pytest.raises(GitHubPullRequestMissing, match="#14"):
        github.get_pull_request(REPOSITORY, 14)


def test_close_pull_request_refuses_a_head_that_moved_with_zero_writes(
    github: GitHubClient, transport: FakeTransport
) -> None:
    """INFRA-443 correction (MAJOR 1): the transport's own staleness
    fence. A caller acting on a snapshot of an older candidate must not
    close a pull request that now heads different work -- the live head is
    read from GitHub and the call stops there: no comment, no PATCH."""

    transport.queue(
        "GET", PULLS_PATH, GitHubResponse(200, pull_payload())
    )

    assert (
        github.close_pull_request(
            REPOSITORY, 14, comment="needs work", expected_head_sha="f" * 40
        )
        == "head_moved"
    )
    assert [(call[0], call[1]) for call in transport.calls] == [("GET", PULLS_PATH)]


def test_close_pull_request_closes_when_the_head_is_the_expected_one(
    github: GitHubClient, transport: FakeTransport
) -> None:
    """The same fence, satisfied: an exact head match closes normally."""

    transport.queue("GET", PULLS_PATH, GitHubResponse(200, pull_payload()))
    transport.queue("POST", COMMENTS_PATH, GitHubResponse(201, {"id": 1}))
    transport.queue("PATCH", PULLS_PATH, GitHubResponse(200, pull_payload()))

    assert (
        github.close_pull_request(
            REPOSITORY, 14, comment="needs work", expected_head_sha=HEAD
        )
        == "closed"
    )
    assert [call[0] for call in transport.calls] == ["GET", "POST", "PATCH"]


def test_close_pull_request_closes_anyway_when_the_comment_is_refused(
    github: GitHubClient, transport: FakeTransport
) -> None:
    """INFRA-443 correction (TOO-DEFENSIVE t1): a refused comment used to
    block the close entirely, so a repository whose token may close but
    not comment kept the one publication slot held for ever with no
    degraded path. The close now happens and the missing explanation is
    reported to the caller instead."""

    transport.queue("GET", PULLS_PATH, GitHubResponse(200, pull_payload()))
    transport.queue("POST", COMMENTS_PATH, GitHubResponse(403, {"message": "no"}))
    transport.queue("PATCH", PULLS_PATH, GitHubResponse(200, pull_payload()))

    assert (
        github.close_pull_request(REPOSITORY, 14, comment="needs work")
        == "closed_without_comment"
    )
    assert [call[0] for call in transport.calls] == ["GET", "POST", "PATCH"]
    assert transport.calls[2][3] == {"state": "closed"}


def test_close_pull_request_degrades_only_for_a_transport_failed_comment(
    github: GitHubClient, transport: FakeTransport
) -> None:
    """INFRA-443 correction (TOO-DEFENSIVE t-1): a real transport failure
    on the comment still degrades to ``closed_without_comment`` -- that
    is the whole point of t1 -- but a defect in Harness's OWN request
    construction RAISES instead of shipping silently as "GitHub refused
    the courtesy comment" for ever."""

    transport.queue("GET", PULLS_PATH, GitHubResponse(200, pull_payload()))
    transport.queue("POST", COMMENTS_PATH, httpx.ConnectError("no route"))
    transport.queue("PATCH", PULLS_PATH, GitHubResponse(200, pull_payload()))

    assert (
        github.close_pull_request(REPOSITORY, 14, comment="needs work")
        == "closed_without_comment"
    )

    transport.queue("GET", PULLS_PATH, GitHubResponse(200, pull_payload()))
    transport.queue("POST", COMMENTS_PATH, TypeError("body is not serializable"))

    with pytest.raises(TypeError, match="serializable"):
        github.close_pull_request(REPOSITORY, 14, comment="needs work")
    # The PATCH was never reached, so nothing was closed on a defect.
    assert [call[0] for call in transport.calls[-2:]] == ["GET", "POST"]


def test_close_pull_request_raises_when_github_refuses_the_close(
    github: GitHubClient, transport: FakeTransport
) -> None:
    transport.queue("GET", PULLS_PATH, GitHubResponse(200, pull_payload()))
    transport.queue("POST", COMMENTS_PATH, GitHubResponse(201, {"id": 1}))
    transport.queue("PATCH", PULLS_PATH, GitHubResponse(500, {"message": "boom"}))

    with pytest.raises(GitHubError, match="500"):
        github.close_pull_request(REPOSITORY, 14, comment="needs work")


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectTimeout("connect timed out"),
        httpx.ReadTimeout("read timed out"),
        httpx.ConnectError("connection refused"),
        httpx.RemoteProtocolError("peer closed connection"),
    ],
    ids=lambda failure: type(failure).__name__,
)
def test_httpx_transport_failures_are_typed_github_errors(
    failure: httpx.HTTPError,
) -> None:
    """INFRA-550 (critic S4): a timeout or connection failure inside
    ``HttpxGitHubTransport.request`` surfaces as
    :class:`GitHubTransportFailure` -- a :class:`GitHubError` -- so the
    callers' fail-closed ``GitHubError`` handling (the CI window journals
    an observation error and leaves the merge unresolved) covers it,
    rather than a raw ``httpx`` exception escaping the tick. The message
    names only the exception type, never the token or URL."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise failure

    client = httpx.Client(
        base_url="https://api.github.com", transport=httpx.MockTransport(handler)
    )
    transport = HttpxGitHubTransport("secret-token-value", client=client)
    adapter = GitHubActionsStatusAdapter(GitHubActionsClient(transport=transport))

    with pytest.raises(GitHubTransportFailure) as excinfo:
        adapter.check("octo/demo", "main", "a" * 40)

    assert isinstance(excinfo.value, GitHubError)
    assert str(excinfo.value) == (
        f"GitHub transport request failed: {type(failure).__name__}"
    )
    assert "secret-token-value" not in str(excinfo.value)
    assert excinfo.value.__cause__ is failure


def test_create_pull_request_and_close_comment_pass_through_hygiene(
    github: GitHubClient, transport: FakeTransport
) -> None:
    """INFRA-623: the real PR-create and close-comment entry points
    rewrite internal phrasing before anything is POSTed."""

    transport.queue("POST", LIST_PATH, GitHubResponse(201, create_response_payload()))
    github.create_pull_request(
        REPOSITORY,
        head_ref="feature/eng-9",
        base_ref="main",
        head_sha=HEAD,
        title="INFRA-381 candidate",
        body="Per operator ruling 5, ships INFRA-381; see `INFRA-381` in a.py:3.",
    )
    assert transport.calls[0][3]["title"] == "INFRA-381 candidate"
    assert transport.calls[0][3]["body"] == (
        "Platform rule: ships INFRA-381 (an internal work item); "
        "see `INFRA-381` in a.py:3."
    )

    transport.queue("GET", PULLS_PATH, GitHubResponse(200, pull_payload()))
    transport.queue("POST", COMMENTS_PATH, GitHubResponse(201, {"id": 1}))
    transport.queue("PATCH", PULLS_PATH, GitHubResponse(200, pull_payload()))
    github.close_pull_request(
        REPOSITORY, 14, comment="Per Linear, closed in this thread."
    )
    posted = next(c for c in transport.calls if c[1] == COMMENTS_PATH)
    assert posted[3] == {"body": "Per the project tracker, closed in this discussion."}
