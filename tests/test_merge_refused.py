"""INFRA-478: a definitive 4xx on the merge PUT parks the review with the
status and reason, and ``merge-settle --review`` retries it once the cause
is fixed; an ambiguous answer (5xx, timeout) stays the ``attempted`` wait,
which ``merge-reconcile --resolve`` converges both ways.

The live shape (2026-09-22, pr2 1ALL-3538, PR #3724): the operator's
account was demoted to pull-only, so reads answered 200 and the merge PUT
404. The runtime of the day fenced the effect ``attempted`` for ever and
the fix was a hand edit.

Every test drives the real CLI (``merge-settle`` / ``merge-reconcile
--resolve``) and the daemon's own sweeps over a real migrated SQLite
database, the real ``ReviewService`` / settlement ledger / merge-effect
journal and the REAL ``GitHubClient`` over a fake GitHub at the HTTP
boundary (``PullStateTransport``). Every test counts the merge PUTs.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from hermes_orchestrator.command_names import CLI_LAUNCHER
from hermes_orchestrator.github import (
    MERGE_OUTCOME_WAIT_SECONDS,
    GitHubClient,
    GitHubResponse,
    MergeEffectJournal,
    MergeOutcomePending,
    MergeRefused,
)
from tests.integration.test_codex_merge_acceptance import NOW
from tests.test_github import Clock
from tests.test_merge_convergence import stage_approved
from tests.test_merge_resolve import (
    BRANCH,
    EFFECT,
    MERGE,
    PR,
    REPOSITORY,
    REVIEW,
    REVIEWED,
    Harness,
    PullStateTransport,
)
from tests.test_merge_resolve import harness as harness  # the fixture

#: GitHub's own answers when it refuses the merge and performs nothing.
NOT_FOUND = GitHubResponse(404, {"message": "Not Found"})
BAD_CREDENTIALS = GitHubResponse(401, {"message": "Bad credentials"})
FORBIDDEN = GitHubResponse(403, {"message": "Resource not accessible by integration"})
PROTECTED = GitHubResponse(405, {"message": "At least 1 approving review is required"})
UNPROCESSABLE = GitHubResponse(422, {"message": "Required status check ci is expected"})

#: Critique F-reread: no 401 here. The re-read after the PUT uses the same
#: credential, so a revoked token answers it 401 too and the definitive
#: path is unreachable in production; see
#: ``test_a_revoked_token_is_the_attempted_wait_and_heals_once_restored``.
DEFINITIVE = [
    pytest.param(NOT_FOUND, id="404-pull-only-account"),
    pytest.param(FORBIDDEN, id="403-not-accessible"),
    pytest.param(PROTECTED, id="405-branch-protection"),
    pytest.param(UNPROCESSABLE, id="422-required-check"),
]

#: No answer, or no answer about THIS merge: the outcome is unknown.
AMBIGUOUS = [
    pytest.param(GitHubResponse(502, {"message": "Bad Gateway"}), id="502"),
    pytest.param(TimeoutError("read timed out"), id="timeout"),
]


def review_reason(harness: Harness) -> str:
    return str(
        harness.database.scalar(
            "SELECT reason FROM reviews WHERE review_id = ?", (REVIEW,)
        )
    )


def settlement_reason(harness: Harness) -> str:
    return str(
        harness.database.scalar(
            "SELECT reason FROM merge_settlements WHERE settlement_id = ?",
            (REVIEW,),
        )
    )


def assert_parked(harness: Harness, refusal: GitHubResponse) -> None:
    """The ``merge_refused`` park: the review names the status, GitHub's
    message and the clearing command; the effect records no mutation."""

    assert harness.review_state() == "blocked"
    reason = review_reason(harness)
    assert reason.startswith(f"merge_refused:{refusal.status}: ")
    assert str(refusal.payload["message"]) in reason
    assert f"`{CLI_LAUNCHER} merge-settle --project demo --review {REVIEW}`" in reason
    # Critique F-launcher: bare ``hermes`` is the Hermes agent on this host.
    assert "`hermes merge-settle" not in reason
    assert harness.settlement_state() == "failed"
    assert settlement_reason(harness) == reason
    assert harness.wake_state() == "completed"
    effect = harness.effect_row()
    assert effect["state"] == "pending"
    assert effect["claim_token"] is None and effect["response_json"] is None
    assert harness.ledger_rows() == []


def assert_merged(harness: Harness) -> None:
    assert harness.review_state() == "merged"
    assert harness.settlement_state() == "settled"
    assert harness.wake_state() == "completed"
    effect = harness.effect_row()
    assert effect["state"] == "completed"
    assert json.loads(effect["response_json"]) == {"merged": True, "sha": MERGE}
    assert harness.ledger_rows() == [(MERGE, REVIEWED)]
    assert (
        int(harness.database.scalar("SELECT COUNT(*) FROM github_merge_effects")) == 1
    )


def daemon_ticks(harness: Harness, count: int = 6) -> None:
    """The daemon's own two merge sweeps, one per lease cycle."""

    for _ in range(count):
        asyncio.run(harness.service.resume_pending_merges("demo"))
        asyncio.run(harness.service.resume_settlements("demo"))
        harness.clock.advance(MERGE_OUTCOME_WAIT_SECONDS + 1)


# -- the client itself, at the HTTP boundary --------------------------------


@pytest.mark.parametrize("refusal", DEFINITIVE)
def test_the_client_releases_a_definitive_refusal_on_the_first_put(
    database: Any, refusal: GitHubResponse
) -> None:
    transport = PullStateTransport(puts=[refusal])
    journal = MergeEffectJournal(database, now=Clock(NOW).now, lease_seconds=300)
    client = GitHubClient(transport=transport, journal=journal)

    with pytest.raises(MergeRefused) as raised:
        client.merge(
            REPOSITORY,
            PR,
            expected_head_sha=REVIEWED,
            expected_head_ref=BRANCH,
            expected_base="main",
            effect_id=EFFECT,
        )

    assert raised.value.status == refusal.status
    assert transport.put_count == 1
    effect = journal.get(EFFECT)
    assert effect is not None and effect.state == "pending"
    assert effect.claim_token is None


@pytest.mark.parametrize("answer", AMBIGUOUS)
def test_the_client_keeps_an_ambiguous_answer_fenced(
    database: Any, answer: Any
) -> None:
    transport = PullStateTransport(puts=[answer])
    journal = MergeEffectJournal(database, now=Clock(NOW).now, lease_seconds=300)
    client = GitHubClient(transport=transport, journal=journal)

    with pytest.raises(MergeOutcomePending):
        client.merge(
            REPOSITORY,
            PR,
            expected_head_sha=REVIEWED,
            expected_head_ref=BRANCH,
            expected_base="main",
            effect_id=EFFECT,
        )

    effect = journal.get(EFFECT)
    assert effect is not None and effect.state == "attempted"
    assert effect.claim_token is not None


@pytest.fixture
def database(tmp_path: Any) -> Any:
    from hermes_orchestrator.db import Database

    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


# -- the settle path: park, nothing automatic, merge-settle retries --------


@pytest.mark.parametrize("refusal", DEFINITIVE)
def test_a_definitive_refusal_parks_and_merge_settle_merges_once_fixed(
    harness: Harness, refusal: GitHubResponse
) -> None:
    """The acceptance case. One PUT, the review parked with the status and
    reason, nothing retries it by itself -- and once the cause is fixed
    (write access restored, protection satisfied) the same ``merge-settle
    --review`` the reason names merges it. No hand edit."""

    stage_approved(harness)
    harness.transport.puts.append(refusal)

    code, payload = harness.settle()

    assert code == 1
    assert payload[0]["state"] == "blocked"
    assert payload[0]["reason"].startswith(f"merge_refused:{refusal.status}: ")
    assert harness.transport.put_count == 1
    assert_parked(harness, refusal)

    # Twelve lease cycles of the daemon: no retry without a decision.
    daemon_ticks(harness, 12)
    assert harness.transport.put_count == 1
    assert_parked(harness, refusal)

    # The cause is fixed; the agent runs the named command.
    harness.transport.puts.append("merge")
    code, payload = harness.settle()

    assert code == 0, payload
    assert (payload[0]["state"], payload[0]["merge_sha"]) == ("merged", MERGE)
    assert harness.transport.put_count == 2
    assert_merged(harness)
    approved = [
        json.loads(row["payload_json"])
        for row in harness.database.execute(
            "SELECT payload_json FROM events WHERE event_type = 'review.approved' "
            "AND aggregate_id = ? ORDER BY rowid",
            (REVIEW,),
        ).fetchall()
    ]
    assert approved[-1]["from"] == "blocked"
    assert approved[-1]["refusal"].startswith(f"merge_refused:{refusal.status}: ")


def test_a_retry_refused_again_parks_again_after_exactly_one_put(
    harness: Harness,
) -> None:
    """``merge-settle --review`` is one explicit retry, not a loop: the
    cause is not fixed yet, so it costs one PUT and parks again."""

    stage_approved(harness)
    harness.transport.puts.append(NOT_FOUND)
    harness.settle()
    assert harness.transport.put_count == 1

    harness.transport.puts.append(NOT_FOUND)
    code, payload = harness.settle()

    assert code == 1 and payload[0]["state"] == "blocked"
    assert harness.transport.put_count == 2
    assert_parked(harness, NOT_FOUND)


def test_merge_settle_never_reopens_a_head_race_refusal(harness: Harness) -> None:
    """409 is GitHub saying the head moved: the approval no longer names
    the pull request, so it stays ``blocked`` and ``merge-settle`` sends
    nothing."""

    stage_approved(harness)
    harness.transport.puts.append(GitHubResponse(409, {"message": "Head moved"}))
    harness.settle()
    assert harness.review_state() == "blocked"
    assert not review_reason(harness).startswith("merge_refused:")

    code, payload = harness.settle()

    assert code == 1 and payload[0]["state"] == "blocked"
    assert harness.transport.put_count == 1
    assert harness.settlement_state() == "failed"


def test_a_refused_review_a_newer_verdict_superseded_is_not_reopened(
    harness: Harness,
) -> None:
    stage_approved(harness)
    harness.transport.puts.append(NOT_FOUND)
    harness.settle()
    with harness.database.transaction() as connection:
        connection.execute(
            "UPDATE reviews SET state = 'superseded' WHERE review_id = ?", (REVIEW,)
        )

    assert harness.service.reopen_refused_merge("demo", REVIEW) is False
    assert harness.review_state() == "superseded"
    assert harness.settlement_state() == "failed"


def event_count(harness: Harness) -> int:
    return int(harness.database.scalar("SELECT COUNT(*) FROM events"))


def test_a_park_under_a_replaced_reviewer_is_refused_and_stays_parked(
    harness: Harness,
) -> None:
    """Critique F-stale (probe P2d): the Reviewer that approved the park
    was replaced. Reopening would only reach the Reviewer-channel fence
    (``stale_settlement``) and leave an approved/recorded review nothing
    clears again. ``merge-settle --review`` refuses, names why, writes
    nothing, and the park stays clearable."""

    stage_approved(harness)
    harness.transport.puts.append(NOT_FOUND)
    harness.settle()
    assert_parked(harness, NOT_FOUND)
    harness.bump_reviewer_generation()
    parked_reason = review_reason(harness)
    events = event_count(harness)

    code, payload = harness.settle()

    assert code == 1
    assert harness.review_state() == "blocked"
    assert review_reason(harness) == parked_reason
    assert event_count(harness) == events
    assert harness.transport.put_count == 1
    assert_parked(harness, NOT_FOUND)
    assert payload["error"].startswith("merge_refused_reviewer_replaced: ")
    assert "the park stays" in payload["error"]
    assert payload["reoffer"]["outcome"] == "not_offerable"

    # Still the same park on a second try, and the daemon sends nothing.
    code, payload = harness.settle()
    assert code == 1
    assert payload["error"].startswith("merge_refused_reviewer_replaced: ")
    daemon_ticks(harness, 3)
    assert harness.transport.put_count == 1
    assert event_count(harness) == events
    assert_parked(harness, NOT_FOUND)


def test_merge_settle_for_another_project_does_not_reopen_the_park(
    harness: Harness,
) -> None:
    """Critique F-project (probe P2f): ``--project`` is honoured; a typo'd
    project reopens nothing and sends no PUT."""

    stage_approved(harness)
    harness.transport.puts.append(NOT_FOUND)
    harness.settle()
    events = event_count(harness)

    harness.cli("merge-settle", "--project", "other", "--review", REVIEW)

    assert harness.transport.put_count == 1
    assert event_count(harness) == events
    assert_parked(harness, NOT_FOUND)
    assert harness.service.reopen_refused_merge("other", REVIEW) is False
    assert event_count(harness) == events


def test_a_revoked_token_is_the_attempted_wait_and_heals_once_restored(
    harness: Harness,
) -> None:
    """Critique F-reread (probes P1b, P3d), production-shaped: a revoked
    token answers the PUT 401 AND every read after it 401, so nothing
    proves the pull request unmerged. The row stays ``attempted`` (no
    park, no second PUT while the credential is out); once it is restored
    the daemon's own sweeps converge the review with no command."""

    stage_approved(harness)

    def revoked(transport: PullStateTransport) -> GitHubResponse:
        transport.gets = [BAD_CREDENTIALS] * 100
        return BAD_CREDENTIALS

    harness.transport.puts.append(revoked)
    _code, payload = harness.settle()

    assert payload[0]["state"] == "deferred"
    assert "401" in payload[0]["reason"]
    assert harness.effect_row()["state"] == "attempted"
    assert harness.review_state() == "approved"

    daemon_ticks(harness, 3)  # each read answers 401: nothing is sent
    assert harness.transport.put_count == 1
    assert harness.effect_row()["state"] == "attempted"
    assert harness.review_state() == "approved"

    # The credential is restored: no command, the sweeps converge it.
    harness.transport.gets = []
    harness.transport.puts.append("merge")
    daemon_ticks(harness, 3)

    assert harness.transport.put_count == 2
    assert_merged(harness)


# -- the ambiguous fence: automatic, and --resolve converges both ways ------


@pytest.mark.parametrize("answer", AMBIGUOUS)
def test_an_ambiguous_answer_stays_fenced_and_resolve_retries_when_unmerged(
    harness: Harness, answer: Any
) -> None:
    stage_approved(harness)
    harness.transport.puts.append(answer)

    code, payload = harness.settle()

    assert code == 1 and payload[0]["state"] == "deferred"
    assert payload[0]["reason"].startswith("merge_outcome_pending: ")
    assert harness.effect_row()["state"] == "attempted"
    assert (harness.review_state(), harness.settlement_state()) == (
        "approved",
        "recorded",
    )

    # While the lease is live the command refuses with zero writes.
    code, payload = harness.resolve()
    assert code == 1 and payload["code"] == "resolve_attempt_lease_live"

    harness.clock.advance(MERGE_OUTCOME_WAIT_SECONDS + 1)
    code, payload = harness.resolve()
    assert code == 0, payload
    assert payload["resolution"] == "retry_safe"
    assert payload["observed"]["merged"] is False

    harness.transport.puts.append("merge")
    code, payload = harness.settle()
    assert code == 0, payload
    assert harness.transport.put_count == 2
    assert_merged(harness)


@pytest.mark.parametrize("answer", AMBIGUOUS)
def test_an_ambiguous_answer_that_merged_is_recorded_by_resolve(
    harness: Harness, answer: Any
) -> None:
    stage_approved(harness)

    def lands_but_answers_ambiguously(transport: PullStateTransport) -> Any:
        transport.land()
        if isinstance(answer, Exception):
            raise answer
        return answer

    harness.transport.puts.append(lands_but_answers_ambiguously)
    code, _payload = harness.settle()
    assert harness.effect_row()["state"] in ("attempted", "completed")

    harness.clock.advance(MERGE_OUTCOME_WAIT_SECONDS + 1)
    code, payload = harness.resolve()

    assert code == 0, payload
    assert payload["resolution"] == "merged"
    assert harness.transport.put_count == 1
    assert harness.review_state() == "merged"
    assert harness.settlement_state() == "settled"
    effect = harness.effect_row()
    assert effect["state"] == "completed"
    assert json.loads(effect["response_json"])["sha"] == MERGE
