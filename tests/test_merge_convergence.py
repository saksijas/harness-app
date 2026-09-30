"""INFRA-403: a merge whose call's outcome is not known converges by
itself -- no operator action, no state edit, no ``--resolve``.

The evidence (2026-09-20, three of three merges): the merge call died
client-side, GitHub answered "merge already in progress" for minutes, then
the merge completed. Here the settle path itself reads the pull request:
``merge-settle`` polls in the foreground, the daemon reads once per tick.

Real migrated SQLite, the real ``ReviewService`` / settlement ledger /
merge-effect journal and the REAL ``GitHubClient`` over a scripted
transport, through ``cli.main merge-settle`` and the daemon owners' own
tick methods. Every test counts the merge calls.
"""

from __future__ import annotations

import asyncio
import json
import types
from typing import Any

import pytest

import hermes_orchestrator.cli as cli_module
from hermes_orchestrator.github import MERGE_OUTCOME_WAIT_SECONDS, GitHubResponse
from hermes_orchestrator.merger_session import MergerSession
from hermes_orchestrator.reviews import ReviewService
from tests.test_merge_resolve import (
    BRANCH,
    EFFECT,
    ISSUE,
    MERGE,
    MOVED,
    PR,
    REPOSITORY,
    REVIEW,
    REVIEWED,
    Harness,
    in_second_connection,
    payload_for,
    stage_unknown_outcome,
    supersede_with_a_newer_candidate,
)
from tests.test_merge_resolve import harness as harness  # the fixture
from tests.test_settlement import expire_settlement_lease, verdict_for


class Sleeps:
    """``merge-settle``'s foreground sleep: advances the clock instead of
    waiting, and runs ``on_sleep(n)`` after the n-th sleep."""

    def __init__(self, harness: Harness, on_sleep: Any = None) -> None:
        self.harness = harness
        self.on_sleep = on_sleep
        self.calls: list[float] = []
        harness.monkeypatch.setattr(cli_module, "_merge_settle_sleep", self)

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        self.harness.clock.advance(seconds)
        if self.on_sleep is not None:
            self.on_sleep(len(self.calls))


def assert_settled_as_a_normal_merge(harness: Harness, *, observed: bool) -> None:
    assert harness.review_state() == "merged"
    assert harness.settlement_state() == "settled"
    assert harness.wake_state() == "completed"
    effect = harness.effect_row()
    assert effect["state"] == "completed"
    expected = {"merged": True, "sha": MERGE}
    if observed:
        expected["observed"] = True
    assert json.loads(effect["response_json"]) == expected
    assert harness.ledger_rows() == [(MERGE, REVIEWED)]
    assert (
        int(harness.database.scalar("SELECT COUNT(*) FROM github_merge_effects")) == 1
    )


# -- the acceptance case: timeout, "in progress" for a while, then merged ----


def test_slow_merge_then_complete_converges_with_no_operator_action(
    harness: Harness,
) -> None:
    stage_unknown_outcome(harness, parked=False, elapsed=0)

    def github_finishes_the_merge(count: int) -> None:
        if count == 3:
            harness.transport.land()

    sleeps = Sleeps(harness, github_finishes_the_merge)
    reads = harness.transport.get_count

    code, payload = harness.settle(wait_seconds=cli_module.MERGE_SETTLE_WAIT_SECONDS)

    assert code == 0, payload
    assert (payload[0]["state"], payload[0]["merge_sha"]) == ("merged", MERGE)
    assert payload[0]["reason"].startswith("externally merged")
    assert sleeps.calls == [cli_module.MERGE_SETTLE_POLL_SECONDS] * 3
    # One pull-request read per poll, and never a second merge call.
    assert harness.transport.get_count - reads == 4
    assert harness.transport.put_count == 1
    assert_settled_as_a_normal_merge(harness, observed=True)
    [event] = harness.resolved_events()
    assert (event["resolution"], event["from_state"]) == ("merged", "attempted")


def test_the_wait_is_typed_and_leaves_nothing_parked(harness: Harness) -> None:
    stage_unknown_outcome(harness, parked=False, elapsed=0)

    code, payload = harness.settle(wait_seconds=0)

    assert code == 1
    assert payload[0]["state"] == "deferred"
    assert payload[0]["reason"].startswith("merge_outcome_pending: ")
    assert payload[0]["retry_after"] == harness.effect_row()["claim_expires_at"]
    assert (harness.review_state(), harness.settlement_state()) == (
        "approved",
        "recorded",
    )
    assert harness.effect_row()["state"] == "attempted"
    assert harness.transport.put_count == 1


def test_github_in_progress_answer_is_a_wait_then_the_merge_is_adopted(
    harness: Harness,
) -> None:
    stage_unknown_outcome(
        harness,
        parked=False,
        elapsed=0,
        first_put=GitHubResponse(405, {"message": "Merge already in progress"}),
    )
    assert harness.review_state() == "approved"  # never ``blocked``
    sleeps = Sleeps(harness, lambda count: count == 2 and harness.transport.land())

    code, payload = harness.settle(wait_seconds=60)

    assert code == 0, payload
    assert len(sleeps.calls) == 2
    assert harness.transport.put_count == 1
    assert_settled_as_a_normal_merge(harness, observed=True)


# -- still open and unmerged once the lease expired: head-guarded retry ------


def test_open_unmerged_after_the_lease_is_retried_once_and_merges(
    harness: Harness,
) -> None:
    stage_unknown_outcome(harness, parked=False, elapsed=0)
    harness.transport.puts.append("merge")
    sleeps = Sleeps(harness)

    code, payload = harness.settle(wait_seconds=cli_module.MERGE_SETTLE_WAIT_SECONDS)

    assert code == 0, payload
    assert (payload[0]["state"], payload[0]["merge_sha"]) == ("merged", MERGE)
    # Only reads until the attempt's lease expired; the retry on the first
    # poll after it.
    assert len(sleeps.calls) == int(
        MERGE_OUTCOME_WAIT_SECONDS // cli_module.MERGE_SETTLE_POLL_SECONDS
    )
    assert harness.transport.put_count == 2
    assert_settled_as_a_normal_merge(harness, observed=False)


def test_the_retry_still_merges_after_the_reviewer_was_replaced(
    harness: Harness,
) -> None:
    """F2: the approval is sha-exact and the merge head-guarded, so the
    reviewer-channel generation fence does not apply to a settlement whose
    merge effect already exists."""

    stage_unknown_outcome(harness, parked=False)
    harness.bump_reviewer_generation()
    harness.transport.puts.append("merge")

    code, payload = harness.settle()

    assert code == 0, payload
    assert harness.transport.put_count == 2
    assert_settled_as_a_normal_merge(harness, observed=False)


def test_a_released_effect_row_does_not_disable_the_reviewer_fence(
    harness: Harness,
) -> None:
    """INFRA-403 (I1): the fence exemption is the CROSSED BOUNDARY, not
    "a row exists". A row in the shape ``MergeEffectJournal.release``
    leaves after every definitive no-merge (``pending``, no claim) proves
    nothing was ever sent, so a replaced Reviewer still fences the
    brand-new merge this settlement would otherwise make."""

    stage_unknown_outcome(harness, parked=False)
    with harness.database.transaction() as connection:
        connection.execute(
            "UPDATE github_merge_effects SET state = 'pending', "
            "claim_token = NULL, claim_expires_at = NULL"
        )
    harness.bump_reviewer_generation()
    before = harness.snapshot()

    code, payload = harness.settle()

    assert code == 1
    assert payload[0]["state"] == "stale_settlement"
    assert "no longer match the ready reviewer channel" in payload[0]["reason"]
    # Zero writes and, above all, no merge call at all.
    assert harness.snapshot() == before
    assert harness.transport.put_count == 1
    assert harness.review_state() == "approved"
    assert harness.settlement_state() == "recorded"


def test_a_duplicate_merge_call_after_github_merged_converges(
    harness: Harness,
) -> None:
    """The lease expired while GitHub's own reads still lagged ("open"),
    so the retry is sent; GitHub, which HAS merged, refuses it. Nothing
    merges twice and the next read settles it."""

    stage_unknown_outcome(harness, parked=False)

    def refused_because_merged(transport: Any) -> GitHubResponse:
        transport.land()
        return GitHubResponse(405, {"message": "Pull Request is not mergeable"})

    harness.transport.puts.append(refused_because_merged)

    code, payload = harness.settle()
    assert code == 1 and payload[0]["state"] == "deferred"
    assert harness.review_state() == "approved"

    code, payload = harness.settle()

    assert code == 0, payload
    assert harness.transport.put_count == 2
    assert_settled_as_a_normal_merge(harness, observed=True)


# -- GitHub refuses the merge permanently (C2) -------------------------------


#: Branch protection's own answer: the PUT is refused, the pull request
#: stays open and unmerged, and no lease ever changes that.
PROTECTED = GitHubResponse(405, {"message": "At least 1 approving review is required"})
#: A 405 GitHub sent with no message at all: unclassifiable.
UNCLASSIFIED = GitHubResponse(405, {})
#: A 403 with no message at all: a proxy, a WAF or GitHub's edge, not
#: GitHub refusing this merge -- and not known-transient either.
EDGE_FORBIDDEN = GitHubResponse(403, None)
#: The other permanent refusals the merge endpoint answers with: a token
#: or an org policy that will never allow this merge, and a validation
#: failure (a required status check, "base branch was modified").
FORBIDDEN = GitHubResponse(403, {"message": "Resource not accessible by integration"})
UNPROCESSABLE = GitHubResponse(422, {"message": "Required status check ci is expected"})


def stage_approved(harness: Harness) -> None:
    """An approved review with its recorded settlement, nothing merged
    yet -- the state the Merger's own turn reaches before the merge."""

    acceptance = harness.acceptance
    event, branch, number = acceptance.prepare(ISSUE, REVIEWED, pr_number=PR)

    async def run() -> None:
        admitted = acceptance.admission.admit("demo", event, received_generation=1)
        record = await harness.service.record_verdict(
            admitted, ISSUE, verdict_for(branch, number, sha=REVIEWED)
        )
        assert record.review_id == REVIEW

    asyncio.run(run())
    assert (harness.review_state(), harness.settlement_state()) == (
        "approved",
        "recorded",
    )


def assert_bounded_and_blocked(harness: Harness, refusal: GitHubResponse) -> None:
    """The terminal state of a permanently refused merge: GitHub's own
    message on a ``blocked`` review, the Reviewer released, and a journal
    row that records no mutation and is never polled again."""

    assert harness.review_state() == "blocked"
    reason = str(
        harness.database.scalar(
            "SELECT reason FROM reviews WHERE review_id = ?", (REVIEW,)
        )
    )
    assert str(refusal.payload["message"]) in reason
    assert f"status {refusal.status}" in reason
    assert "via httpx" in reason
    assert harness.settlement_state() == "failed"
    assert harness.wake_state() == "completed"
    # Nothing merged, so the row records no mutation and is not polled.
    assert harness.effect_row()["state"] == "pending"
    assert harness.effect_row()["claim_token"] is None
    assert harness.ledger_rows() == []
    assert asyncio.run(harness.service.resume_pending_merges("demo")) == ()


#: Every definitive refusal shape. INFRA-478: GitHub answered and refused,
#: so each ends on the FIRST merge mutation -- ``claim.reclaimed`` bounds
#: only the wordless 405 below.
REFUSALS = [
    pytest.param(PROTECTED, id="405-branch-protection"),
    pytest.param(FORBIDDEN, id="403-not-accessible"),
    pytest.param(UNPROCESSABLE, id="422-required-check"),
]


@pytest.mark.parametrize("refusal", REFUSALS)
def test_a_permanently_refused_merge_blocks_instead_of_looping(
    harness: Harness, refusal: GitHubResponse
) -> None:
    """INFRA-403 (C2): GitHub refuses the merge -- branch protection
    (405), a token or org policy (403), a required status check (422) --
    and ``mergeable: true`` (which covers conflicts only) never sees it.
    INFRA-478: one merge mutation, then the review is parked ``blocked``
    with ``merge_refused:<status>`` and GitHub's own message, its wake
    released."""

    stage_approved(harness)
    harness.transport.puts.append(refusal)

    code, payload = harness.settle()

    assert code == 1
    assert harness.transport.put_count == 1
    assert payload[0]["state"] == "blocked"
    assert payload[0]["reason"].startswith(f"merge_refused:{refusal.status}: ")
    assert_bounded_and_blocked(harness, refusal)


@pytest.mark.parametrize("refusal", REFUSALS)
def test_the_daemon_tick_bounds_a_permanently_refused_merge(
    harness: Harness, refusal: GitHubResponse
) -> None:
    """The same bound at the entry where the loop actually costs
    mutations: the daemon's settlement sweep, twelve lease cycles. Nothing
    automatic retries a refused merge."""

    stage_approved(harness)

    for _ in range(12):
        harness.transport.puts.append(refusal)
        asyncio.run(harness.service.resume_settlements("demo"))
        asyncio.run(harness.service.resume_pending_merges("demo"))
        harness.clock.advance(MERGE_OUTCOME_WAIT_SECONDS + 1)

    assert harness.transport.put_count == 1
    assert_bounded_and_blocked(harness, refusal)


def test_an_unclassifiable_refusal_waits_once_and_is_then_bounded(
    harness: Harness,
) -> None:
    """A 405 with no message gets the bounded wait; the SECOND one, at
    the same bound head after a full lease, ends it. At most two merge
    mutations without an explicit retry."""

    stage_approved(harness)
    harness.transport.puts.append(UNCLASSIFIED)

    code, payload = harness.settle()
    assert code == 1 and payload[0]["state"] == "deferred"
    assert harness.review_state() == "approved"
    assert harness.effect_row()["state"] == "attempted"

    for _ in range(12):
        harness.transport.puts.append(UNCLASSIFIED)
        harness.clock.advance(MERGE_OUTCOME_WAIT_SECONDS + 1)
        asyncio.run(harness.service.resume_pending_merges("demo"))
        asyncio.run(harness.service.resume_settlements("demo"))

    assert harness.transport.put_count == 2
    assert harness.review_state() == "blocked"
    assert harness.wake_state() == "completed"
    assert harness.ledger_rows() == []


def test_a_403_with_no_message_is_a_refusal_on_the_first_merge(
    harness: Harness,
) -> None:
    """Sixth critique: a 403 carrying no message at all is NOT a
    known-transient answer -- a proxy, a WAF or an IP block answers it the
    same way for every attempt. INFRA-478: it is a definitive 4xx like
    any other, so it parks on the FIRST merge mutation and ``merge-settle
    --review`` retries it once the cause is gone."""

    stage_approved(harness)
    harness.transport.puts.append(EDGE_FORBIDDEN)

    code, payload = harness.settle()

    assert code == 1
    assert harness.transport.put_count == 1
    assert payload[0]["state"] == "blocked"
    assert harness.review_state() == "blocked"
    assert "status 403" in str(
        harness.database.scalar(
            "SELECT reason FROM reviews WHERE review_id = ?", (REVIEW,)
        )
    )
    assert harness.settlement_state() == "failed"
    assert harness.wake_state() == "completed"
    assert harness.effect_row()["state"] == "pending"
    assert harness.ledger_rows() == []


# -- a transient answer is a WAIT, never bounded (fourth critique, F1) -------


#: What the merge endpoint answers while GitHub itself is unwell or is
#: throttling us. None of these says anything about the candidate, and a
#: 5xx can even conceal a merge GitHub accepted. GitHub's primary rate
#: limit is a 403, its secondary one a 403 or a 429.
TRANSIENT = [
    pytest.param(GitHubResponse(500, {"message": "Server Error"}), id="500"),
    pytest.param(GitHubResponse(502, {"message": "Bad Gateway"}), id="502"),
    pytest.param(GitHubResponse(504, {"message": "Gateway Timeout"}), id="504"),
    pytest.param(GitHubResponse(429, {"message": "Too Many Requests"}), id="429"),
    pytest.param(
        GitHubResponse(403, {"message": "API rate limit exceeded for user ID 1."}),
        id="403-primary-rate-limit",
    ),
    pytest.param(
        GitHubResponse(
            403,
            {"message": "You have exceeded a secondary rate limit. Please wait."},
        ),
        id="403-secondary-rate-limit",
    ),
    pytest.param(
        GitHubResponse(
            405,
            {"message": "Base branch was modified. Review and try the merge again."},
        ),
        id="405-base-branch-was-modified",
    ),
]


def assert_still_waiting(harness: Harness) -> None:
    assert harness.review_state() == "approved"
    assert harness.settlement_state() == "recorded"
    assert harness.wake_state() == "admitted"
    assert harness.effect_row()["state"] == "attempted"
    assert harness.ledger_rows() == []


@pytest.mark.parametrize("answer", TRANSIENT)
def test_a_transient_merge_answer_is_a_wait_however_long_it_lasts(
    harness: Harness, answer: GitHubResponse
) -> None:
    """INFRA-403 (F1): a GitHub incident or a rate limit that outlasts a
    lease must never block an approved review. Twelve lease cycles of the
    same transient answer at the daemon's own entry: the review stays
    ``approved``, every outcome is a deferred wait, at most one merge
    mutation per lease -- and the first 200 merges it cleanly."""

    stage_approved(harness)

    for cycle in range(12):
        harness.transport.puts.append(answer)
        outcomes = asyncio.run(harness.service.resume_settlements("demo"))
        assert [outcome.state for outcome in outcomes] == ["deferred"], cycle
        assert outcomes[0].reason.startswith("merge_outcome_pending: ")
        assert harness.transport.put_count <= cycle + 1
        assert_still_waiting(harness)
        harness.clock.advance(MERGE_OUTCOME_WAIT_SECONDS + 1)

    harness.transport.puts[:] = ["merge"]
    asyncio.run(harness.service.resume_settlements("demo"))

    assert_settled_as_a_normal_merge(harness, observed=False)


def test_a_transport_timeout_followed_by_one_502_is_still_a_wait(
    harness: Harness,
) -> None:
    """F1 addendum: ``claim.reclaimed`` is true after a plain transport
    timeout too, so the 2026-09-20 shape followed by ONE 502 must not be
    terminal."""

    stage_approved(harness)
    harness.transport.puts.append(RuntimeError("connection reset"))
    asyncio.run(harness.service.resume_settlements("demo"))
    assert_still_waiting(harness)

    harness.clock.advance(MERGE_OUTCOME_WAIT_SECONDS + 1)
    harness.transport.puts.append(GitHubResponse(502, {"message": "Bad Gateway"}))
    [outcome] = asyncio.run(harness.service.resume_settlements("demo"))

    assert outcome.state == "deferred"
    assert harness.transport.put_count == 2
    assert_still_waiting(harness)


def test_a_merge_concealed_by_gateway_timeouts_is_recorded_by_the_daemon(
    harness: Harness,
) -> None:
    """F1 addendum 2: a 504 is exactly the answer that can conceal an
    accepted merge. Two of them, then GitHub finishes the merge: the row
    stayed ``attempted``, so the daemon's own pass records it -- no
    operator step, no ``--resolve``."""

    stage_approved(harness)
    for _ in range(2):
        harness.transport.puts.append(
            GitHubResponse(504, {"message": "Gateway Timeout"})
        )
        asyncio.run(harness.service.resume_settlements("demo"))
        harness.clock.advance(MERGE_OUTCOME_WAIT_SECONDS + 1)
    assert_still_waiting(harness)
    puts = harness.transport.put_count

    harness.transport.land()
    asyncio.run(harness.service.resume_settlements("demo"))

    assert harness.transport.put_count == puts
    assert_settled_as_a_normal_merge(harness, observed=True)


def test_merge_already_in_progress_stays_a_bounded_wait(harness: Harness) -> None:
    """The 2026-09-20 shape is unchanged: GitHub's own "in progress"
    answer is a wait, and the merge it is finishing settles."""

    stage_approved(harness)
    harness.transport.puts.append(
        GitHubResponse(405, {"message": "Merge already in progress"})
    )

    code, payload = harness.settle()

    assert code == 1 and payload[0]["state"] == "deferred"
    assert "Merge already in progress" in payload[0]["reason"]
    assert harness.review_state() == "approved"
    assert harness.effect_row()["state"] == "attempted"
    assert harness.transport.put_count == 1

    harness.transport.land()
    code, payload = harness.settle()

    assert code == 0, payload
    assert harness.transport.put_count == 1
    assert_settled_as_a_normal_merge(harness, observed=True)
    [event] = harness.resolved_events()
    assert event["transport"] == "httpx"


# -- GitHub proves the attempt did not land and cannot be retried ------------


@pytest.mark.parametrize(
    "pull",
    [
        pytest.param(payload_for(state="closed"), id="closed-unmerged"),
        pytest.param(payload_for(head=MOVED), id="head-changed"),
    ],
)
def test_an_unretriable_attempt_ends_stale_and_releases_the_reviewer(
    harness: Harness, pull: dict[str, Any]
) -> None:
    stage_unknown_outcome(harness, parked=False)
    harness.transport.pull = pull

    code, payload = harness.settle()

    assert code == 1 and payload[0]["state"] == "stale"
    assert harness.review_state() == "stale"
    assert harness.settlement_state() == "failed"
    assert harness.wake_state() == "completed"
    assert harness.effect_or_none() is None
    [event] = harness.resolved_events()
    assert (event["from_state"], event["to_state"]) == ("attempted", "discarded")
    assert harness.transport.put_count == 1
    assert harness.ledger_rows() == []


# -- the command answers, the daemon waits (M1/M2) ---------------------------


def test_merge_settle_answers_with_one_read_by_default(harness: Harness) -> None:
    """M1: ``merge-settle --review`` used to block for up to seven
    minutes on a bounded wait. It answers with one read now; the daemon's
    own pass converges, and ``--wait-seconds`` opts into the poll."""

    stage_unknown_outcome(harness, parked=False, elapsed=0)
    sleeps = Sleeps(harness)

    code, payload = harness.settle_with_the_default_wait()

    assert code == 1 and payload[0]["state"] == "deferred"
    assert payload[0]["retry_after"] == harness.effect_row()["claim_expires_at"]
    assert sleeps.calls == []
    assert harness.transport.put_count == 1
    # The flag still opts in, and the wait still converges under it.
    harness.transport.puts.append("merge")
    code, payload = harness.settle(wait_seconds=cli_module.MERGE_SETTLE_WAIT_SECONDS)
    assert code == 0, payload
    assert sleeps.calls != []
    assert_settled_as_a_normal_merge(harness, observed=False)


@pytest.mark.parametrize(
    ("stage", "expected"),
    [
        pytest.param(
            GitHubResponse(500, {"message": "upstream"}),
            "status 500",
            id="the-pre-read-fails",
        ),
        pytest.param(
            None,
            "no merge was performed",
            id="github-confirms-no-merge",
        ),
    ],
)
def test_a_typed_github_failure_is_a_bounded_wait_not_an_exception(
    harness: Harness, stage: Any, expected: str
) -> None:
    """M2: a ``GitHubError`` from the merge pre-read or the merge claim
    escaped ``merge_approved`` entirely -- a traceback that left the
    settlement `merging` for a full lease and skipped the rest of a seat
    driver's settlement sweep. It is the same typed bounded wait now."""

    stage_unknown_outcome(harness, parked=False, elapsed=0)
    if stage is None:
        harness.clock.advance(MERGE_OUTCOME_WAIT_SECONDS + 1)
        harness.transport.puts.append(GitHubResponse(200, {"merged": False}))
    else:
        harness.transport.gets.append(stage)

    code, payload = harness.settle()

    assert code == 1
    assert payload[0]["state"] == "deferred"
    assert payload[0]["reason"].startswith("merge_outcome_pending: ")
    assert expected in payload[0]["reason"]
    assert payload[0]["retry_after"] is not None
    # Resumable at once, not for a lease: nothing is held.
    assert harness.review_state() == "approved"
    assert harness.settlement_state() == "recorded"


def diagnostics(harness: Harness) -> list[dict[str, Any]]:
    return [
        json.loads(row["payload_json"])
        for row in harness.database.execute(
            "SELECT payload_json FROM events WHERE event_type = "
            "'merger.seat_tick_failed' ORDER BY rowid"
        ).fetchall()
    ]


def spy_on_the_github_free_tail(harness: Harness) -> list[str | None]:
    """``resume_settlements`` runs its GitHub-free reconciliations AFTER
    the settlement loop; record that the pass reached them."""

    calls: list[str | None] = []
    original = harness.service.reconcile_pending_returns

    async def spy(project_key: str | None = None) -> Any:
        calls.append(project_key)
        return await original(project_key)

    harness.monkeypatch.setattr(harness.service, "reconcile_pending_returns", spy)
    return calls


def test_a_rate_limited_read_is_a_wait_that_never_aborts_the_recovery_pass(
    harness: Harness,
) -> None:
    """INFRA-403 (fourth critique, F2): GitHub's primary rate limit is a
    403 on every read for up to an hour. It is the same typed wait as any
    other ``GitHubError`` -- it can never escape ``resume_settlements``,
    whose GitHub-free tail (and every ``submit_review`` that calls it
    first) must still run -- and it is no credential diagnostic."""

    stage_unknown_outcome(harness, parked=False)
    harness.transport.gets.extend(
        [GitHubResponse(403, {"message": "API rate limit exceeded for user ID 1."})]
        * 4
    )
    tail = spy_on_the_github_free_tail(harness)

    [outcome] = asyncio.run(harness.service.resume_settlements("demo"))

    assert outcome.state == "deferred"
    assert outcome.reason.startswith("merge_outcome_pending: ")
    assert tail == ["demo"]
    assert diagnostics(harness) == []
    assert (harness.review_state(), harness.settlement_state()) == (
        "approved",
        "recorded",
    )
    assert harness.effect_row()["state"] == "attempted"


@pytest.mark.parametrize(
    "refusal",
    [
        pytest.param(GitHubResponse(401, {"message": "Bad credentials"}), id="401"),
        pytest.param(
            GitHubResponse(403, {"message": "Resource not accessible"}), id="403"
        ),
    ],
)
def test_a_credential_failure_is_a_wait_with_exactly_one_diagnostic(
    harness: Harness, refusal: GitHubResponse, capsys: pytest.CaptureFixture[str]
) -> None:
    """F2: a real credential failure is still the typed wait -- never a
    raise -- and the signal the wait would swallow is one stderr line and
    one ``merger.seat_tick_failed``-shaped event per (project, error type)
    per process."""

    stage_unknown_outcome(harness, parked=False)
    harness.transport.gets.extend([refusal] * 8)
    tail = spy_on_the_github_free_tail(harness)

    for _ in range(2):
        [outcome] = asyncio.run(harness.service.resume_settlements("demo"))
        assert outcome.state == "deferred"
        harness.clock.advance(MERGE_OUTCOME_WAIT_SECONDS + 1)

    assert tail == ["demo", "demo"]
    assert diagnostics(harness) == [
        {"project_key": "demo", "step": "settlements", "error": "GitHubAuthFailure"}
    ]
    assert capsys.readouterr().err.count("GitHubAuthFailure") == 1
    assert harness.effect_row()["state"] == "attempted"
    assert harness.transport.put_count == 1


def test_a_404_on_the_pull_request_read_is_reported_once(
    harness: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    """Correction fc050768 (packet 3), the p5 shape. The repository this
    runtime merges (``Jo-Solutions-Engineering/harness``) is PRIVATE, and
    GitHub answers 404 -- not 401 or 403 -- to a token that has lost
    access to a private repository, because it hides the resource's
    existence. Only 401 and a non-rate-limit 403 were typed as a read
    this runtime cannot make, so a 404 was swallowed into the ``deferred``
    wait: three ticks of ``merge_outcome_pending`` and zero diagnostics,
    a silent endless wait.

    A 404 is REPORT-ONLY: it stays exactly the same bounded wait (a pull
    request that genuinely no longer exists sends the same status, and
    one read cannot tell the two apart), and its own error type keeps it
    apart from the unambiguous credential refusals."""

    stage_unknown_outcome(harness, parked=False)
    harness.transport.gets.extend([GitHubResponse(404, {"message": "Not Found"})] * 8)
    tail = spy_on_the_github_free_tail(harness)

    for _ in range(2):
        [outcome] = asyncio.run(harness.service.resume_settlements("demo"))
        assert outcome.state == "deferred"
        assert outcome.reason.startswith("merge_outcome_pending: ")
        # The wait names the status GitHub actually sent.
        assert "status 404" in outcome.reason
        harness.clock.advance(MERGE_OUTCOME_WAIT_SECONDS + 1)

    # Still a wait that never aborts the recovery pass, and nothing merged.
    assert tail == ["demo", "demo"]
    assert harness.effect_row()["state"] == "attempted"
    assert harness.review_state() == "approved"
    assert harness.transport.put_count == 1
    # One diagnostic, once, naming the status and both readings of it.
    assert diagnostics(harness) == [
        {
            "project_key": "demo",
            "step": "settlements",
            "error": "GitHubPullRequestMissing",
        }
    ]
    stderr = capsys.readouterr().err
    assert stderr.count("GitHubPullRequestMissing") == 1
    assert "status 404" in stderr
    assert "lost access" in stderr and "no longer exists" in stderr


# -- held claims are waits with a retry_after --------------------------------


def test_a_held_settlement_claim_is_a_wait_that_expires(harness: Harness) -> None:
    stage_unknown_outcome(harness, parked=False)
    harness.transport.land()
    # Another settler is mid-drive (it crashed; its lease will expire).
    assert harness.service._settlements.claim(REVIEW) is not None
    held = harness.database.scalar(
        "SELECT lease_expires_at FROM merge_settlements WHERE settlement_id = ?",
        (REVIEW,),
    )

    code, payload = harness.settle(wait_seconds=0)

    assert code == 1
    assert payload[0]["state"] == "deferred"
    assert payload[0]["reason"] == "the exclusive merge claim is held elsewhere"
    assert payload[0]["retry_after"] == held

    sleeps = Sleeps(
        harness,
        lambda count: (
            count == 2 and expire_settlement_lease(harness.acceptance, REVIEW)
        ),
    )
    code, payload = harness.settle(wait_seconds=120)

    assert code == 0, payload
    assert len(sleeps.calls) == 2
    assert harness.transport.put_count == 1
    assert_settled_as_a_normal_merge(harness, observed=True)


def test_a_held_effect_lease_is_a_wait_and_then_one_merge(harness: Harness) -> None:
    """Another process claimed the effect (pre-send) and died."""

    acceptance = harness.acceptance
    event, branch, number = acceptance.prepare(ISSUE, REVIEWED, pr_number=PR)

    async def approve() -> None:
        admitted = acceptance.admission.admit("demo", event, received_generation=1)
        await harness.service.record_verdict(
            admitted, ISSUE, verdict_for(branch, number, sha=REVIEWED)
        )

    asyncio.run(approve())
    claim = harness.journal.claim(
        EFFECT,
        request={
            "repository": REPOSITORY,
            "number": PR,
            "sha": REVIEWED,
            "head_ref": BRANCH,
            "base": "main",
            "merge_method": "squash",
        },
    )
    assert claim.token is not None

    code, payload = harness.settle(wait_seconds=0)

    assert code == 1
    assert payload[0]["state"] == "deferred"
    assert payload[0]["reason"].startswith("merge_outcome_pending: ")
    assert payload[0]["retry_after"] == harness.effect_row()["claim_expires_at"]
    assert harness.transport.put_count == 0

    harness.clock.advance(301)
    harness.transport.puts.append("merge")
    code, payload = harness.settle(wait_seconds=0)

    assert code == 0, payload
    assert harness.transport.put_count == 1
    assert_settled_as_a_normal_merge(harness, observed=False)


def test_two_settlers_race_one_winner_one_merge_call(harness: Harness) -> None:
    stage_unknown_outcome(harness, parked=False)
    harness.transport.puts.append("merge")
    rival: list[Any] = []

    async def settle_too(service: ReviewService) -> None:
        rival.append(await service.merge_approved(REVIEW))

    harness.transport.after_get = in_second_connection(harness, settle_too)

    code, payload = harness.settle()

    assert code == 0, payload
    [lost] = rival
    assert lost.state == "deferred" and lost.retry_after is not None
    assert lost.reason == "the exclusive merge claim is held elsewhere"
    assert harness.transport.put_count == 2  # the failed call + ONE retry
    assert_settled_as_a_normal_merge(harness, observed=False)


# -- correction fc050768 (packet 2): one row never aborts the sweep ---------


def events_of(harness: Harness, event_type: str) -> list[dict[str, Any]]:
    return [
        json.loads(str(row["payload_json"]))
        for row in harness.database.execute(
            "SELECT payload_json FROM events WHERE event_type = ? ORDER BY rowid",
            (event_type,),
        ).fetchall()
    ]


def revoke_the_settlement_for_rework(harness: Harness) -> None:
    """The one settlement state no reopen can move (INFRA-249 Part B):
    the approval it bound was sent back to the lead for correction."""

    with harness.database.transaction() as connection:
        connection.execute(
            "UPDATE merge_settlements SET state = 'failed', "
            "reason = 'revoked_for_rework:corr-1' WHERE settlement_id = ?",
            (REVIEW,),
        )


def test_a_revoked_settlement_never_aborts_the_convergence_sweep(
    harness: Harness,
) -> None:
    """Correction fc050768 (packet 2), the pA shape: a settlement revoked
    for rework beside an ``attempted`` merge effect.

    ``_reopen_parked_review_in`` called ``reopen_failed_in``, which
    raises for a revoked settlement -- after the review row had already
    been flipped to ``approved``. The raise escaped
    ``_converge_merge_effect``, ``_converge_orphaned_effect`` and
    ``merge_approved``, so ONE row aborted the whole project's sweep and
    left a latch that answered that bare error from both ``merge-settle``
    and ``merge-reconcile --resolve``. The refusal is now read before the
    first write: the review is not reopened, the merge effect still
    converges on what GitHub shows, and the skipped row is journaled."""

    stage_unknown_outcome(harness, parked=False, elapsed=0)
    supersede_with_a_newer_candidate(harness)
    revoke_the_settlement_for_rework(harness)
    harness.clock.advance(10_000)
    harness.transport.land()

    outcomes = asyncio.run(harness.service.resume_pending_merges("demo"))

    assert [outcome.state for outcome in outcomes] == ["superseded"]
    # The merge GitHub shows is recorded on the effect row; the review the
    # rework ended is NOT re-approved.
    assert harness.effect_row()["state"] == "completed"
    assert harness.review_state() == "superseded"
    assert harness.settlement_state() == "failed"
    assert harness.transport.put_count == 1
    # Journaled, not silent: the convergence event this pass already
    # writes names the reopen it skipped and why.
    [resolved] = harness.resolved_events()
    assert resolved["review_reopened"] is False
    assert resolved["review_reopen_refused"] == "revoked_for_rework:corr-1"
    # And both commands answer for the row instead of raising. The
    # already-completed effect takes the other convergence branch, which
    # journals the skipped row on its own.
    code, payload = harness.settle()
    assert code == 1
    assert payload[0]["reason"].startswith("revoked_for_rework:corr-1; ")
    assert "carries the issue" in payload[0]["reason"]
    [skipped] = events_of(harness, "settlement.reopen_skipped")
    assert skipped["review_id"] == REVIEW
    assert skipped["review_state"] == "superseded"
    assert skipped["reason"] == "revoked_for_rework:corr-1"
    assert "revoked for rework" in skipped["resolution"]
    before = harness.snapshot()
    code, payload = harness.resolve()
    assert code == 0, payload
    assert payload["resolution"] == "nothing_to_resolve"
    assert "revoked_for_rework:corr-1" in payload["reason"]
    assert harness.snapshot() == before


def test_a_settlement_that_vanishes_before_the_drive_is_skipped_not_fatal(
    harness: Harness,
) -> None:
    """Correction fc050768 (packet 2), the same guarantee one level up:
    whatever ``SettlementConflict`` a single row raises -- here the
    settlement is gone between the sweep's selection and its drive --
    ``resume_pending_merges`` journals the skipped row and answers for
    it, so the pass never aborts for the project's other reviews."""

    stage_unknown_outcome(harness, parked=False, elapsed=0)
    harness.clock.advance(10_000)
    harness.monkeypatch.setattr(
        harness.service._settlements, "find", lambda _settlement_id: None
    )

    outcomes = asyncio.run(harness.service.resume_pending_merges("demo"))

    assert [outcome.review_id for outcome in outcomes] == [REVIEW]
    assert "convergence skipped: " in outcomes[0].reason
    [skipped] = events_of(harness, "merge.convergence_skipped")
    assert skipped["review_id"] == REVIEW
    assert skipped["error"] == "SettlementConflict"
    assert harness.transport.put_count == 1


# -- the Codex-owner daemon path: one read per tick, never a sleep -----------


def merger_session(harness: Harness) -> MergerSession:
    async def no_graph_blocked(projects: Any) -> tuple[()]:
        return ()

    flow = types.SimpleNamespace(
        reviews=harness.service,
        merger=None,
        turns=types.SimpleNamespace(resume_graph_blocked_settlements=no_graph_blocked),
    )
    return MergerSession(
        flow,  # type: ignore[arg-type]
        ("demo",),
        database=harness.database,
        # The Reviewer is busy with other work: no admission catch-up.
        is_review_active=lambda: True,
        now=harness.clock.now,
    )


def test_the_merger_session_tick_converges_without_an_app_server(
    harness: Harness,
) -> None:
    stage_unknown_outcome(harness, parked=False, elapsed=0)
    session = merger_session(harness)
    harness.monkeypatch.setattr(
        asyncio, "sleep", lambda *a, **k: pytest.fail("the tick must never sleep")
    )
    reads = harness.transport.get_count

    asyncio.run(session.reopen_if_allowed())

    # One read; the settlement is left in its typed wait for the next tick.
    assert harness.transport.get_count - reads == 1
    assert (harness.review_state(), harness.settlement_state()) == (
        "approved",
        "recorded",
    )
    # A tick inside the pacing interval reads nothing at all.
    asyncio.run(session.reopen_if_allowed())
    assert harness.transport.get_count - reads == 1

    harness.clock.advance(20)
    harness.transport.land()
    asyncio.run(session.reopen_if_allowed())

    assert harness.transport.get_count - reads == 2
    assert harness.transport.put_count == 1
    assert_settled_as_a_normal_merge(harness, observed=True)
