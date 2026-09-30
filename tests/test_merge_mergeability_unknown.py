"""INFRA-498: ``mergeable: null`` (GitHub has not finished computing
mergeability) before the merge PUT must not end in a plain, unclearable
``blocked``.

INFRA-478's critique (2026-09-23): the pre-merge-PUT mergeability check in
``github.py`` folded ``mergeable is None`` into the same plain
``MergeBlocked`` a real conflict raises, so a review reached at exactly
the wrong moment (GitHub is still computing) parked with no retry, no
wait, and no named clearing command.

Critique I4 of the first cut (2026-09-25): a park was still the wrong
SHAPE. The codebase already treats ``mergeable: null`` as a self-resolving
wait elsewhere -- ``PullRequestMergeabilityUnknown`` (review_intake.py),
``AGGREGATE_MERGEABILITY_UNKNOWN`` (merge.py), ``_STACK_TRANSIENT``
(merger_turns.py) -- and INFRA-498's own acceptance says it "resolves
automatically once GitHub finishes computing". The fix: the merge adapter
re-reads the WHOLE pull request identity once immediately when
``mergeable`` is ``None`` (not just the head SHA -- a base retarget, a
draft flip or a close on that same re-read is exactly as real as one on
the first read); a resolved answer proceeds exactly as any ordinary read
would have. Still ``None`` after that bounded re-read is the SAME
self-resolving ``deferred`` wait :class:`MergeOutcomePending` already is
-- the review stays ``approved``, the settlement stays ``recorded``, and
``resume_settlements`` / ``merge-settle`` retries it with no decision
needed and no named clearing command, because there is nothing to clear.

Every test drives the real CLI (``merge-settle``) over a real migrated
SQLite database, the real ``ReviewService`` / settlement ledger / merge-
effect journal and the REAL ``GitHubClient`` over a stateful fake
transport, or the client directly at the HTTP boundary. Every test counts
the GitHub GETs and merge PUTs.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from hermes_orchestrator.github import (
    GitHubClient,
    MergeBlocked,
    MergeEffectJournal,
    MergeMergeabilityUnknown,
)
from hermes_orchestrator.reviews import MERGE_MERGEABILITY_UNKNOWN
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
    payload_for,
)
from tests.test_merge_resolve import harness as harness  # the fixture


def review_reason(harness: Harness) -> str:
    return str(
        harness.database.scalar(
            "SELECT reason FROM reviews WHERE review_id = ?", (REVIEW,)
        )
    )


def assert_deferred_wait(harness: Harness) -> None:
    """The self-resolving wait: the review stays ``approved``, the
    settlement stays ``recorded``, and zero merge PUT was ever sent.

    Unlike a park, nothing here was consumed and nothing needs clearing --
    ``resume_settlements`` (a daemon tick, or the next ``merge-settle``)
    simply tries again, exactly as it already does for
    :class:`MergeOutcomePending`."""

    assert harness.review_state() == "approved"
    assert harness.settlement_state() == "recorded"
    assert harness.wake_state() == "admitted"
    assert harness.effect_or_none() is None
    assert harness.transport.put_count == 0


def assert_merged(harness: Harness) -> None:
    """A proven merge on a single ``merge_approved`` drive.

    ``merge_approved``'s own wake-completion sweep (``_complete_
    reconciled_wake_in``, gated on its ``converging`` flag) only fires
    for ``outcome.state == "merged"`` when a merge-effect journal row
    for this review ALREADY existed before this exact drive began --
    true of a resumed/converged merge, never of a fresh one-call
    ``approved`` -> ``merged`` drive, which is what every test in this
    file exercises. This is pre-existing behavior on the untouched
    success path, byte-for-byte the same for a plain ``mergeable: true``
    review -- nothing INFRA-498 changed reaches here."""

    assert harness.review_state() == "merged"
    assert harness.settlement_state() == "settled"
    assert harness.wake_state() == "admitted"
    effect = harness.effect_row()
    assert effect["state"] == "completed"
    assert harness.ledger_rows() == [(MERGE, REVIEWED)]


# -- the client itself, at the HTTP boundary --------------------------------


@pytest.fixture
def database(tmp_path: Any) -> Any:
    from hermes_orchestrator.db import Database

    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def test_the_client_resolves_a_null_mergeable_that_clears_on_reread(
    database: Any,
) -> None:
    """One GET answers ``mergeable: null``; the SAME bounded re-read this
    method already does answers ``true``, so the merge proceeds -- never
    treated as blocked or deferred at all."""

    transport = PullStateTransport(pull=payload_for(mergeable=None), puts=["merge"])

    def resolve() -> None:
        transport.pull = {**transport.pull, "mergeable": True}

    transport.after_get = resolve
    journal = MergeEffectJournal(database, now=Clock(NOW).now, lease_seconds=300)
    client = GitHubClient(transport=transport, journal=journal)

    result = client.merge(
        REPOSITORY,
        PR,
        expected_head_sha=REVIEWED,
        expected_head_ref=BRANCH,
        expected_base="main",
        effect_id=EFFECT,
    )

    assert result.merge_sha == MERGE
    assert transport.get_count == 2
    assert transport.put_count == 1


def test_the_client_parks_a_null_mergeable_that_persists_through_the_reread(
    database: Any,
) -> None:
    """Still ``null`` after the bounded re-read: :class:`MergeMergeabilityUnknown`
    -- never the generic ``not cleanly mergeable`` ``MergeBlocked`` -- and
    zero merge PUT. (The settle path maps this to a ``deferred`` wait, not
    a park -- see the CLI-level tests below.)"""

    transport = PullStateTransport(pull=payload_for(mergeable=None))
    journal = MergeEffectJournal(database, now=Clock(NOW).now, lease_seconds=300)
    client = GitHubClient(transport=transport, journal=journal)

    with pytest.raises(MergeMergeabilityUnknown):
        client.merge(
            REPOSITORY,
            PR,
            expected_head_sha=REVIEWED,
            expected_head_ref=BRANCH,
            expected_base="main",
            effect_id=EFFECT,
        )

    assert transport.get_count == 2
    assert transport.put_count == 0
    assert journal.get(EFFECT) is None


# -- I1: the re-read re-runs the WHOLE identity check, not just head/mergeable


def test_base_retargeted_on_the_reread_blocks_with_zero_puts(database: Any) -> None:
    """A base retarget observed only on the bounded re-read is exactly as
    real as one on the first read -- the two-pass loop re-checks it, not
    just the head SHA and ``mergeable``."""

    retargeted = {
        **payload_for(mergeable=True),
        "base": {"ref": "release", "repo": {"full_name": REPOSITORY}},
    }
    transport = PullStateTransport(pull=payload_for(mergeable=None))
    transport.gets = [payload_for(mergeable=None), retargeted]
    journal = MergeEffectJournal(database, now=Clock(NOW).now, lease_seconds=300)
    client = GitHubClient(transport=transport, journal=journal)

    with pytest.raises(MergeBlocked, match="base"):
        client.merge(
            REPOSITORY,
            PR,
            expected_head_sha=REVIEWED,
            expected_head_ref=BRANCH,
            expected_base="main",
            effect_id=EFFECT,
        )

    assert transport.get_count == 2
    assert transport.put_count == 0


def test_draft_on_the_reread_blocks_with_zero_puts(database: Any) -> None:
    """A draft flip observed only on the bounded re-read blocks the same
    way it would on the first read -- never merged."""

    drafted = {**payload_for(mergeable=True), "draft": True}
    transport = PullStateTransport(pull=payload_for(mergeable=None))
    transport.gets = [payload_for(mergeable=None), drafted]
    journal = MergeEffectJournal(database, now=Clock(NOW).now, lease_seconds=300)
    client = GitHubClient(transport=transport, journal=journal)

    with pytest.raises(MergeBlocked, match="draft"):
        client.merge(
            REPOSITORY,
            PR,
            expected_head_sha=REVIEWED,
            expected_head_ref=BRANCH,
            expected_base="main",
            effect_id=EFFECT,
        )

    assert transport.get_count == 2
    assert transport.put_count == 0


def test_closed_on_the_reread_blocks_as_not_open(database: Any) -> None:
    """A close observed only on the bounded re-read blocks as ``not
    open``, never merged and never treated as a mergeability wait."""

    closed = {**payload_for(mergeable=None), "state": "closed"}
    transport = PullStateTransport(pull=payload_for(mergeable=None))
    transport.gets = [payload_for(mergeable=None), closed]
    journal = MergeEffectJournal(database, now=Clock(NOW).now, lease_seconds=300)
    client = GitHubClient(transport=transport, journal=journal)

    with pytest.raises(MergeBlocked, match="not open"):
        client.merge(
            REPOSITORY,
            PR,
            expected_head_sha=REVIEWED,
            expected_head_ref=BRANCH,
            expected_base="main",
            effect_id=EFFECT,
        )

    assert transport.get_count == 2
    assert transport.put_count == 0


# -- the settle path: a self-resolving deferred wait, never a park ----------


def test_mergeable_null_then_true_merges(harness: Harness) -> None:
    """The acceptance case. GitHub is still computing mergeability at the
    first read; the bounded re-read this same merge call makes sees it
    resolved to ``true``, so the review merges -- one ``merge-settle
    --review`` invocation, no wait, no hand edit.

    Three GETs total: ``_drive_merge``'s own pre-read before it ever
    calls the merge adapter, the merge adapter's own initial read, and
    its bounded re-read once GitHub has resolved mergeability."""

    stage_approved(harness)
    harness.transport.gets = [
        payload_for(mergeable=None),
        payload_for(mergeable=None),
        payload_for(mergeable=True),
    ]
    harness.transport.pull = payload_for(mergeable=True)
    harness.transport.puts.append("merge")

    code, payload = harness.settle()

    assert code == 0, payload
    assert (payload[0]["state"], payload[0]["merge_sha"]) == ("merged", MERGE)
    assert harness.transport.get_count == 3
    assert harness.transport.put_count == 1
    assert_merged(harness)


def test_mergeable_null_persisting_defers_with_zero_puts(harness: Harness) -> None:
    """GitHub is still computing mergeability at both the first read and
    the bounded re-read: a self-resolving ``deferred`` wait -- the same
    shape :class:`MergeOutcomePending` already is -- never a plain,
    unclearable ``blocked`` and never a park. Zero merge PUT is ever
    sent, and nothing durable is written: the review stays ``approved``
    and the settlement stays ``recorded``."""

    stage_approved(harness)
    harness.transport.pull = payload_for(mergeable=None)

    code, payload = harness.settle()

    assert code == 1
    assert payload[0]["state"] == "deferred"
    assert payload[0]["reason"].startswith(f"{MERGE_MERGEABILITY_UNKNOWN}: ")
    assert payload[0]["retry_after"] is not None
    assert_deferred_wait(harness)


def test_rerun_of_merge_settle_while_still_null_defers_again(
    harness: Harness,
) -> None:
    """Rerunning ``merge-settle --review`` while GitHub is still
    computing mergeability just defers again -- nothing was consumed on
    the first attempt, so there is nothing to reopen or clear. Zero
    merge PUT on either attempt."""

    stage_approved(harness)
    harness.transport.pull = payload_for(mergeable=None)

    code1, payload1 = harness.settle()
    code2, payload2 = harness.settle()

    assert code1 == 1 and payload1[0]["state"] == "deferred"
    assert code2 == 1 and payload2[0]["state"] == "deferred"
    assert harness.transport.put_count == 0
    assert_deferred_wait(harness)


def test_rerun_of_merge_settle_after_mergeability_resolves_merges(
    harness: Harness,
) -> None:
    """A rerun of ``merge-settle --review``, once GitHub has finished
    computing mergeability, merges through the ordinary drive -- no
    reopen step, because the review never left ``approved``."""

    stage_approved(harness)
    harness.transport.pull = payload_for(mergeable=None)
    harness.settle()
    assert_deferred_wait(harness)

    harness.transport.pull = payload_for(mergeable=True)
    harness.transport.puts.append("merge")

    code, payload = harness.settle()

    assert code == 0, payload
    assert (payload[0]["state"], payload[0]["merge_sha"]) == ("merged", MERGE)
    assert harness.transport.put_count == 1
    assert_merged(harness)


def test_resume_settlements_retries_and_merges_once_mergeability_resolves(
    harness: Harness,
) -> None:
    """The deferred wait needs no decision and no operator action at
    all: a daemon tick (``resume_settlements``) alone retries it and
    merges once GitHub finishes computing mergeability -- exactly the
    convergence :class:`MergeOutcomePending` already gets, per the
    issue's acceptance ("resolves automatically once GitHub finishes
    computing")."""

    stage_approved(harness)
    harness.transport.pull = payload_for(mergeable=None)

    code, payload = harness.settle()
    assert code == 1 and payload[0]["state"] == "deferred"
    assert_deferred_wait(harness)

    harness.transport.pull = payload_for(mergeable=True)
    harness.transport.puts.append("merge")

    outcomes = asyncio.run(harness.service.resume_settlements("demo"))

    assert [outcome.state for outcome in outcomes] == ["merged"]
    assert harness.transport.put_count == 1
    assert_merged(harness)
