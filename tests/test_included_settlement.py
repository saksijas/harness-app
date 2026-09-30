"""INFRA-387: settle an approved INCLUDED candidate against the completed
merge effect its founder review already owns.

The live PR2 shape: candidate c9ba (1ALL-3003) was independently
approved and is an ancestor of the reviewed head e6 (1ALL-2987); PR 3651
squash-merged e6 as 2702. ``merge-reconcile`` for 3003 with the explicit
identity chain proved the landing, committed the approved review and
settlement, and was then refused by ``record_external`` -- the canonical
merge candidate is already owned by the founder's effect. Every test here
drives the production entry point ``ReviewService.reconcile_external_merge``
(what the ``merge-reconcile`` CLI handler calls) over the real
``Database``, the real settlement ledger and merge-effect journal, and the
same recording GitHub/git doubles the settlement suite uses.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import pytest

import tests.integration.test_codex_merge_acceptance as acceptance_module
from hermes_orchestrator.github import GitHubError, MergeEffectJournal
from hermes_orchestrator.review_intake import AdmittedCandidate
from hermes_orchestrator.reviews import (
    ADMINISTRATIVE_STALE_REASON,
    INCLUDED_CANDIDATE_AWAITING_RECONCILE,
    INCLUSION_EFFECT_MISMATCH,
    INCLUSION_FOUNDER_UNSETTLED,
    INCLUSION_MERGE_SHA_MISMATCH,
    INCLUSION_NOT_ANCESTOR,
    INCLUSION_NOT_APPROVED,
    INCLUSION_SETTLED_CONCURRENTLY,
    IncludedSettlementRefused,
    TransitionFenced,
)
from tests.integration.test_codex_merge_acceptance import (
    BASE,
    Acceptance,
    merge_sha_for,
)
from tests.test_merge import open_pull
from tests.test_settlement import (
    _manifest_for,
    _merge_proven_payload,
    expire_settlement_lease,
    verdict_for,
)

FOUNDER_ISSUE = "ENG-2987"
INCLUDED_ISSUE = "ENG-3003"
QUEUED_ISSUE = "ENG-3357"
PR = 3651
FOUNDER_HEAD = "f2987".ljust(40, "b")  # the reviewed e6 head
INCLUDED_SHA = "c3003".ljust(40, "a")  # the submitted c9ba candidate
QUEUED_SHA = "d3357".ljust(40, "c")
MERGE = merge_sha_for(FOUNDER_HEAD)  # the squash 2702
MERGE_PARENT = "9" * 40
FOUNDER_BRANCH = "feature/eng-2987"
INCLUDED_BRANCH = "feature/eng-3003"

SNAPSHOT_TABLES = (
    "reviews",
    "merge_settlements",
    "github_merge_effects",
    "github_merge_effect_inclusions",
    "ci_merge_ledger",
    "wake_deliveries",
)


@pytest.fixture
def acceptance(tmp_path: Path) -> Any:
    harness = Acceptance(tmp_path)
    try:
        yield harness
    finally:
        harness.close()


def snapshot(acceptance: Any) -> dict[str, Any]:
    """Whole rows of every table the operation may touch, plus the
    event journal's total and tail -- the zero-write oracle."""

    rows = {
        table: [
            tuple(row)
            for row in acceptance.database.execute(
                f"SELECT * FROM {table} ORDER BY rowid"
            ).fetchall()
        ]
        for table in SNAPSHOT_TABLES
    }
    rows["events"] = [
        tuple(row)
        for row in acceptance.database.execute(
            "SELECT event_id, event_type, aggregate_id FROM events ORDER BY rowid"
        ).fetchall()
    ]
    return rows


def founder_effect_row(acceptance: Any) -> tuple[Any, ...]:
    row = acceptance.database.execute(
        "SELECT * FROM github_merge_effects WHERE effect_id = ?",
        (f"merge:{founder_review_id()}",),
    ).fetchone()
    assert row is not None
    return tuple(row)


def founder_review_id() -> str:
    return "review:demo:evt-1"


def included_review_id() -> str:
    return "review:demo:evt-2"


def merged_founder_pull(**overrides: Any) -> Any:
    arguments: dict[str, Any] = {
        "number": PR,
        "head_sha": FOUNDER_HEAD,
        "head_ref": FOUNDER_BRANCH,
        "state": "closed",
        "merged": True,
        "mergeable": None,
        "merge_commit_sha": MERGE,
    }
    arguments.update(overrides)
    return open_pull(**arguments)


def program_git(acceptance: Any, *, ancestor: bool = True) -> None:
    """The exact landing shape of the live incident: the founder head is
    NOT an ancestor of the squash commit, the two trees differ (five
    baseline files), and the included candidate IS an ancestor of the
    founder head -- proven by exact PR binding, never by tree equality
    or direct candidate-to-squash ancestry."""

    git = acceptance.git
    git.ancestor[(MERGE, "origin/main")] = True
    git.ancestor[(FOUNDER_HEAD, MERGE)] = False
    git.ancestor[(INCLUDED_SHA, MERGE)] = False
    git.ancestor[(INCLUDED_SHA, FOUNDER_HEAD)] = ancestor
    git.trees[MERGE] = "tree-squash-with-baseline"
    git.trees[FOUNDER_HEAD] = "tree-final"
    git.trees[INCLUDED_SHA] = "tree-submitted"
    git.parents[MERGE] = MERGE_PARENT
    git.ancestor[(BASE, MERGE_PARENT)] = True
    git.paths[(MERGE_PARENT, MERGE)] = ("src/app.py",)


async def founder_merged(acceptance: Any) -> Any:
    """1ALL-2987's real shape: independently approved, guarded-merged
    through the journal (the founder's completed effect, ledger row and
    settled settlement), wake completed, GitHub reporting PR 3651 merged
    at the founder head as ``MERGE``."""

    event, branch, number = acceptance.prepare(
        FOUNDER_ISSUE, FOUNDER_HEAD, pr_number=PR
    )
    assert branch == FOUNDER_BRANCH
    admitted = acceptance.admission.admit("demo", event, received_generation=1)
    record = await acceptance.service.record_verdict(
        admitted, FOUNDER_ISSUE, verdict_for(branch, number, sha=FOUNDER_HEAD)
    )
    outcome = await acceptance.service.merge_approved(record.review_id)
    assert outcome.state == "merged"
    assert acceptance.merger.complete_admitted_wake("demo", event.event_id)
    assert record.review_id == founder_review_id()
    acceptance.github.full_pulls[PR] = merged_founder_pull()
    return record


async def included_approved(acceptance: Any) -> tuple[Any, Any, Any]:
    """1ALL-3003's real shape: its wake DELIVERED (never admitted -- the
    reviewer produced its verdict outside the guarded turn), its own
    approved review row and recorded settlement durable, no merge
    effect of its own, GitHub still reporting PR 3651 merged at the
    FOUNDER head."""

    event, branch, number = acceptance.prepare(
        INCLUDED_ISSUE, INCLUDED_SHA, pr_number=PR
    )
    assert branch == INCLUDED_BRANCH
    manifest = _manifest_for(acceptance, event)
    admitted = AdmittedCandidate(
        project_key="demo", manifest=manifest, thread_id="thr_stored", generation=1
    )
    record = await acceptance.service.record_verdict(
        admitted, INCLUDED_ISSUE, verdict_for(branch, number, sha=INCLUDED_SHA)
    )
    assert record.state == "approved"
    assert record.review_id == included_review_id()
    acceptance.github.full_pulls[PR] = merged_founder_pull()
    program_git(acceptance)
    assert wake_state(acceptance, event.event_id) == "delivered"
    return event, manifest, record


def seed_queued_wake(acceptance: Any) -> str:
    """A durably ``pending`` wake queued behind the included one -- what
    the reviewer must be released to."""

    acceptance.queue.admit(
        acceptance_module.AdmissionRequest(
            issue_id=QUEUED_ISSUE,
            project_key="demo",
            linear_priority=1,
            admitted_by="operator",
            instruction_id=f"chat-{QUEUED_ISSUE}",
        )
    )
    event_id = "evt-queued-3357"
    stamp = acceptance_module.NOW.isoformat()
    with acceptance.database.transaction() as connection:
        connection.execute(
            "INSERT INTO wake_deliveries("
            "project_key, event_id, status, issue_id, candidate_sha, "
            "base_sha, branch, manifest_path, manifest_digest, "
            "manifest_device, manifest_inode, manifest_size, "
            "manifest_mtime_ns, manifest_mode, state, attempts, "
            "created_at, updated_at"
            ") VALUES ('demo', ?, 'FABLE_READY', ?, ?, ?, ?, 'manifest.json', "
            "?, 0, 0, 0, 0, 0, 'pending', 0, ?, ?)",
            (
                event_id,
                QUEUED_ISSUE,
                QUEUED_SHA,
                BASE,
                "feature/eng-3357",
                "0" * 64,
                stamp,
                stamp,
            ),
        )
    return event_id


def wake_state(acceptance: Any, event_id: str) -> str | None:
    row = acceptance.database.execute(
        "SELECT state FROM wake_deliveries WHERE project_key = 'demo' AND event_id = ?",
        (event_id,),
    ).fetchone()
    return None if row is None else str(row["state"])


async def reconcile_included(service: Any, manifest: Any, **overrides: Any) -> Any:
    """The exact ``merge-reconcile`` invocation shape of the recovery
    command: explicit submitted / final integration / merge identity."""

    arguments: dict[str, Any] = {
        "project_key": "demo",
        "issue_id": INCLUDED_ISSUE,
        "manifest": manifest,
        "pr_number": PR,
        "submitted_sha": INCLUDED_SHA,
        "final_integration_sha": FOUNDER_HEAD,
        "merge_sha": MERGE,
    }
    arguments.update(overrides)
    return await service.reconcile_external_merge(**arguments)


def inclusion_rows(acceptance: Any) -> list[tuple[Any, ...]]:
    return [
        tuple(row)
        for row in acceptance.database.execute(
            "SELECT included_effect_id, review_id, effect_id, founder_review_id, "
            "project_key, issue_id, repository, pr_number, submitted_sha, "
            "effect_head_sha, head_ref, base_ref, merge_method, merge_sha, "
            "relation FROM github_merge_effect_inclusions"
        ).fetchall()
    ]


EXPECTED_LINK = (
    "merge:review:demo:evt-2",
    "review:demo:evt-2",
    "merge:review:demo:evt-1",
    "review:demo:evt-1",
    "demo",
    INCLUDED_ISSUE,
    "j-paterson/demo",
    PR,
    INCLUDED_SHA,
    FOUNDER_HEAD,
    FOUNDER_BRANCH,
    "main",
    "squash",
    MERGE,
    "ancestor",
)


def event_count(
    acceptance: Any, event_type: str, aggregate_id: str | None = None
) -> int:
    if aggregate_id is None:
        return int(
            acceptance.database.scalar(
                "SELECT COUNT(*) FROM events WHERE event_type = ?", (event_type,)
            )
        )
    return int(
        acceptance.database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = ? AND aggregate_id = ?",
            (event_type, aggregate_id),
        )
    )


def assert_settled_through_link(
    acceptance: Any, founder_before: tuple[Any, ...]
) -> None:
    review = acceptance.database.execute(
        "SELECT state, merge_sha, reviewed_sha, reason FROM reviews "
        "WHERE review_id = ?",
        (included_review_id(),),
    ).fetchone()
    assert (
        str(review["state"]),
        str(review["merge_sha"]),
        str(review["reviewed_sha"]),
    ) == (
        "merged",
        MERGE,
        INCLUDED_SHA,
    )
    assert "included in review:demo:evt-1" in str(review["reason"])
    settlement = acceptance.settlements.get(included_review_id())
    assert settlement.state == "settled"
    assert settlement.merge_sha == MERGE
    # Exactly one effect row, the founder's, byte-identical.
    assert acceptance.database.scalar("SELECT COUNT(*) FROM github_merge_effects") == 1
    assert founder_effect_row(acceptance) == founder_before
    assert inclusion_rows(acceptance) == [EXPECTED_LINK]
    journal = acceptance.guarded_github.journal
    assert journal.get("merge:review:demo:evt-2") is None
    resolved = journal.resolve("merge:review:demo:evt-2")
    assert resolved is not None
    assert resolved.effect_id == "merge:review:demo:evt-1"
    assert resolved.state == "completed"
    assert acceptance.service.merge_effect_state(included_review_id()) == "completed"
    # One CI identity: the founder's ledger row, untouched, no second row.
    ledger = acceptance.database.execute(
        "SELECT merge_sha, candidate_sha, candidate_branch, pr_number "
        "FROM ci_merge_ledger"
    ).fetchall()
    assert [tuple(row) for row in ledger] == [(MERGE, FOUNDER_HEAD, FOUNDER_BRANCH, PR)]
    payload = _merge_proven_payload(acceptance, included_review_id())
    assert payload["submitted_sha"] == INCLUDED_SHA
    assert payload["final_integration_sha"] == FOUNDER_HEAD
    assert payload["merge_sha"] == MERGE
    assert payload["relation"] == "exact_pr_binding"
    assert event_count(acceptance, "merge_effect.included", included_review_id()) == 1
    assert event_count(acceptance, "review.merged", included_review_id()) == 1
    assert event_count(acceptance, "settlement.settled", included_review_id()) == 1


@pytest.mark.asyncio
class TestIncludedSettlement:
    async def test_duplicate_effect_case_settles_via_link_and_releases_next_wake(
        self, acceptance: Any
    ) -> None:
        """Required test (1): the exact live shape -- founder 2987's
        completed effect for PR/e6/2702, included 3003 approved with its
        wake delivered and a candidate queued behind it -- settles 3003
        through the link, keeps the founder effect byte-identical and the
        CI ledger a single identity, completes the delivered wake and
        releases the next queued wake through ``next_releasable_candidate``."""

        await founder_merged(acceptance)
        event, manifest, _record = await included_approved(acceptance)
        queued = seed_queued_wake(acceptance)
        assert acceptance.merger.next_releasable_candidate("demo") is None
        founder_before = founder_effect_row(acceptance)
        merge_calls_before = len(acceptance.github.merge_calls)

        outcome = await reconcile_included(acceptance.service, manifest)

        assert outcome.state == "merged"
        assert outcome.merge_sha == MERGE
        assert outcome.review_id == included_review_id()
        # No GitHub mutation, ever, on this path.
        assert len(acceptance.github.merge_calls) == merge_calls_before
        assert_settled_through_link(acceptance, founder_before)
        assert wake_state(acceptance, event.event_id) == "completed"
        assert (
            event_count(
                acceptance,
                "wake_delivery.reconciled_complete",
                f"wake:demo:{event.event_id}",
            )
            == 1
        )
        released = acceptance.merger.next_releasable_candidate("demo")
        assert released is not None
        assert released.event_id == queued
        assert released.issue_id == QUEUED_ISSUE
        # The included issue completes through the existing post-merge
        # projection, exactly as an ordinary reconciled merge does.
        assert (INCLUDED_ISSUE, "Done", "operator") in acceptance.linear.targets

    async def test_replay_after_reopen_without_adapter_writes_nothing(
        self, acceptance: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Required test (2): after the database is closed and reopened
        by a FRESH composition (no process-local state survives), the
        identical reconcile resolves the effect through the durable link,
        returns the same result, and writes nothing."""

        await founder_merged(acceptance)
        _event, manifest, _record = await included_approved(acceptance)
        first = await reconcile_included(acceptance.service, manifest)
        assert first.state == "merged"
        before = snapshot(acceptance)
        acceptance.database.close()

        monkeypatch.setattr(acceptance_module, "stored_channel", lambda database: None)
        reopened = Acceptance(tmp_path)
        try:
            reopened.github.full_pulls[PR] = merged_founder_pull()
            program_git(reopened)
            assert (
                reopened.guarded_github.journal.get("merge:review:demo:evt-2") is None
            )
            resolved = reopened.guarded_github.journal.resolve(
                "merge:review:demo:evt-2"
            )
            assert (
                resolved is not None and resolved.effect_id == "merge:review:demo:evt-1"
            )
            assert (
                reopened.service.merge_effect_state(included_review_id()) == "completed"
            )

            replay = await reconcile_included(reopened.service, manifest)

            assert (replay.state, replay.merge_sha, replay.review_id) == (
                first.state,
                first.merge_sha,
                first.review_id,
            )
            assert reopened.github.merge_calls == []
            assert snapshot(reopened) == before
        finally:
            reopened.close()
        # Keep the fixture's own close idempotent.
        acceptance.database = reopened.database

    async def test_interruption_before_the_link_transaction_converges(
        self, acceptance: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Required test (3a): the exact partial state the incident left
        -- approved review, recorded settlement, no effect, no link -- plus
        a crash after the claim but before the one link+transition
        transaction; the replay converges on one link, one settlement."""

        await founder_merged(acceptance)
        event, manifest, _record = await included_approved(acceptance)
        founder_before = founder_effect_row(acceptance)
        original = acceptance.service._finish_proven_transition

        async def crash(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("simulated crash before the inclusion transaction")

        monkeypatch.setattr(acceptance.service, "_finish_proven_transition", crash)
        with pytest.raises(RuntimeError, match="simulated crash"):
            await reconcile_included(acceptance.service, manifest)
        monkeypatch.setattr(acceptance.service, "_finish_proven_transition", original)

        # The partial state: approved review, settlement claimed, nothing
        # linked, wake still delivered, founder untouched.
        assert (
            str(
                acceptance.database.scalar(
                    "SELECT state FROM reviews WHERE review_id = ?",
                    (included_review_id(),),
                )
            )
            == "approved"
        )
        assert acceptance.settlements.get(included_review_id()).state == "merging"
        assert inclusion_rows(acceptance) == []
        assert wake_state(acceptance, event.event_id) == "delivered"
        assert founder_effect_row(acceptance) == founder_before

        # Under the live lease a competing replay is refused, zero writes.
        held = snapshot(acceptance)
        deferred = await reconcile_included(acceptance.service, manifest)
        assert deferred.state == "deferred"
        assert snapshot(acceptance) == held

        expire_settlement_lease(acceptance, included_review_id())
        outcome = await reconcile_included(acceptance.service, manifest)

        assert outcome.state == "merged"
        assert_settled_through_link(acceptance, founder_before)
        assert wake_state(acceptance, event.event_id) == "completed"
        assert acceptance.database.scalar("SELECT COUNT(*) FROM merge_settlements") == 2

    async def test_interruption_after_the_link_transaction_converges(
        self, acceptance: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Required test (3b): a crash AFTER the link+transition committed
        but before the settlement tail; the replay finds the review
        merged and the link present, writes no second link or event, and
        finishes the settlement."""

        await founder_merged(acceptance)
        event, manifest, _record = await included_approved(acceptance)
        founder_before = founder_effect_row(acceptance)
        original = acceptance.settlements.mark_merged

        def crash(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("simulated crash after the inclusion transaction")

        monkeypatch.setattr(acceptance.settlements, "mark_merged", crash)
        with pytest.raises(RuntimeError, match="simulated crash"):
            await reconcile_included(acceptance.service, manifest)
        monkeypatch.setattr(acceptance.settlements, "mark_merged", original)

        assert (
            str(
                acceptance.database.scalar(
                    "SELECT state FROM reviews WHERE review_id = ?",
                    (included_review_id(),),
                )
            )
            == "merged"
        )
        assert inclusion_rows(acceptance) == [EXPECTED_LINK]
        assert wake_state(acceptance, event.event_id) == "completed"
        assert acceptance.settlements.get(included_review_id()).state == "merging"

        expire_settlement_lease(acceptance, included_review_id())
        outcome = await reconcile_included(acceptance.service, manifest)

        assert outcome.state == "merged"
        assert_settled_through_link(acceptance, founder_before)
        assert (
            event_count(
                acceptance,
                "wake_delivery.reconciled_complete",
                f"wake:demo:{event.event_id}",
            )
            == 1
        )

    async def test_resume_settlements_finishes_an_interrupted_inclusion(
        self, acceptance: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The daemon's own recovery boundary (``resume_settlements``)
        also converges the post-link crash: the included review's effect
        is adopted through the link, never re-recorded, never re-merged."""

        await founder_merged(acceptance)
        _event, manifest, _record = await included_approved(acceptance)
        founder_before = founder_effect_row(acceptance)

        def crash(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("simulated crash after the inclusion transaction")

        monkeypatch.setattr(acceptance.settlements, "mark_merged", crash)
        with pytest.raises(RuntimeError, match="simulated crash"):
            await reconcile_included(acceptance.service, manifest)
        monkeypatch.undo()
        expire_settlement_lease(acceptance, included_review_id())

        [outcome] = await acceptance.service.resume_settlements("demo")

        assert outcome.review_id == included_review_id()
        assert outcome.state == "merged"
        assert acceptance.github.merge_calls[1:] == []
        assert_settled_through_link(acceptance, founder_before)

    @pytest.mark.parametrize(
        ("shape", "error_type", "code_or_fragment"),
        [
            ("no_review", IncludedSettlementRefused, INCLUSION_NOT_APPROVED),
            ("corrections_required", IncludedSettlementRefused, INCLUSION_NOT_APPROVED),
            ("not_ancestor", IncludedSettlementRefused, INCLUSION_NOT_ANCESTOR),
            ("different_branch", IncludedSettlementRefused, INCLUSION_EFFECT_MISMATCH),
            (
                "merge_sha_mismatch",
                IncludedSettlementRefused,
                INCLUSION_MERGE_SHA_MISMATCH,
            ),
            ("different_base", ValueError, "integration branch"),
            ("different_repository", ValueError, "repository"),
            ("different_pr", ValueError, "different candidate"),
            ("wrong_submitted_sha", ValueError, "submitted sha"),
        ],
    )
    async def test_mismatched_proof_refuses_with_zero_writes(
        self,
        acceptance: Any,
        shape: str,
        error_type: type[Exception],
        code_or_fragment: str,
    ) -> None:
        """Required test (4): every mismatch is a typed refusal that
        writes nothing -- whole rows of every touched table and the
        whole event journal are byte-identical afterwards, the founder
        effect and single CI identity untouched."""

        await founder_merged(acceptance)
        overrides: dict[str, Any] = {}
        if shape == "no_review":
            event, _branch, _number = acceptance.prepare(
                INCLUDED_ISSUE, INCLUDED_SHA, pr_number=PR
            )
            manifest = _manifest_for(acceptance, event)
            acceptance.github.full_pulls[PR] = merged_founder_pull()
            program_git(acceptance)
        elif shape == "corrections_required":
            event, branch, number = acceptance.prepare(
                INCLUDED_ISSUE, INCLUDED_SHA, pr_number=PR
            )
            manifest = _manifest_for(acceptance, event)
            admitted = AdmittedCandidate(
                project_key="demo",
                manifest=manifest,
                thread_id="thr_stored",
                generation=1,
            )
            record = await acceptance.service.record_verdict(
                admitted, INCLUDED_ISSUE, corrections_verdict(branch, number)
            )
            assert record.state == "corrections_required"
            acceptance.github.full_pulls[PR] = merged_founder_pull()
            program_git(acceptance)
        else:
            _event, manifest, _record = await included_approved(acceptance)
            if shape == "not_ancestor":
                program_git(acceptance, ancestor=False)
            elif shape == "different_branch":
                acceptance.github.full_pulls[PR] = merged_founder_pull(
                    head_ref="feature/someone-else"
                )
            elif shape == "merge_sha_mismatch":
                other = "e" * 40
                acceptance.github.full_pulls[PR] = merged_founder_pull(
                    merge_commit_sha=other
                )
                acceptance.git.ancestor[(other, "origin/main")] = True
                acceptance.git.ancestor[(FOUNDER_HEAD, other)] = False
                acceptance.git.trees[other] = acceptance.git.trees[FOUNDER_HEAD]
                overrides["merge_sha"] = other
            elif shape == "different_base":
                acceptance.github.full_pulls[PR] = merged_founder_pull(
                    base_ref="develop"
                )
            elif shape == "different_repository":
                acceptance.github.full_pulls[PR] = merged_founder_pull(
                    head_repository="fork/demo"
                )
            elif shape == "different_pr":
                acceptance.github.full_pulls[15] = merged_founder_pull(number=15)
                overrides["pr_number"] = 15
            elif shape == "wrong_submitted_sha":
                overrides["submitted_sha"] = FOUNDER_HEAD
        before = snapshot(acceptance)
        merge_calls_before = len(acceptance.github.merge_calls)

        with pytest.raises(error_type) as raised:
            await reconcile_included(acceptance.service, manifest, **overrides)

        if isinstance(raised.value, IncludedSettlementRefused):
            assert raised.value.code == code_or_fragment
        else:
            assert code_or_fragment in str(raised.value)
        assert snapshot(acceptance) == before
        assert len(acceptance.github.merge_calls) == merge_calls_before
        assert inclusion_rows(acceptance) == []

    async def test_unsettled_founder_refuses_with_zero_writes(
        self, acceptance: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A founder whose effect completed but whose own review never
        reached ``merged`` (the crashed-in-flight shape) is not a settled
        merge to include in; typed refusal, zero writes."""

        event, branch, number = acceptance.prepare(
            FOUNDER_ISSUE, FOUNDER_HEAD, pr_number=PR
        )
        admitted = acceptance.admission.admit("demo", event, received_generation=1)
        record = await acceptance.service.record_verdict(
            admitted, FOUNDER_ISSUE, verdict_for(branch, number, sha=FOUNDER_HEAD)
        )

        def crash_once(proven: Any) -> None:
            raise RuntimeError("simulated crash before the ledger")

        monkeypatch.setattr(acceptance.window, "record_merge", crash_once)
        with pytest.raises(RuntimeError, match="simulated crash"):
            await acceptance.service.merge_approved(record.review_id)
        monkeypatch.undo()
        assert acceptance.merger.complete_admitted_wake("demo", event.event_id)
        founder_effect = acceptance.guarded_github.journal.get(
            f"merge:{record.review_id}"
        )
        assert founder_effect is not None and founder_effect.state == "completed"
        acceptance.github.full_pulls[PR] = merged_founder_pull()
        _event, manifest, _record = await included_approved(acceptance)
        before = snapshot(acceptance)

        with pytest.raises(IncludedSettlementRefused) as raised:
            await reconcile_included(acceptance.service, manifest)

        assert raised.value.code == INCLUSION_FOUNDER_UNSETTLED
        assert snapshot(acceptance) == before

    async def test_competing_reconcile_under_a_live_claim_is_deferred(
        self, acceptance: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Required test (5a): a second connection holding the exclusive
        settlement claim makes this reconcile a typed ``deferred`` outcome
        with zero writes; once that claim settles, the replay is a no-op."""

        await founder_merged(acceptance)
        _event, manifest, _record = await included_approved(acceptance)
        monkeypatch.setattr(acceptance_module, "stored_channel", lambda database: None)
        competitor = Acceptance(tmp_path)
        try:
            competitor.github.full_pulls[PR] = merged_founder_pull()
            program_git(competitor)
            token = competitor.settlements.claim(included_review_id())
            assert token is not None
            before = snapshot(acceptance)

            deferred = await reconcile_included(acceptance.service, manifest)

            assert deferred.state == "deferred"
            assert "held elsewhere" in deferred.reason
            assert snapshot(acceptance) == before
            assert inclusion_rows(acceptance) == []

            competitor.settlements.release(included_review_id(), token=token)
            winner = await reconcile_included(competitor.service, manifest)
            assert winner.state == "merged"
            after = snapshot(competitor)
            replay = await reconcile_included(acceptance.service, manifest)
            assert replay.state == "merged"
            assert snapshot(acceptance) == after
            assert inclusion_rows(acceptance) == [EXPECTED_LINK]
        finally:
            competitor.close()

    async def test_competing_reconcile_losing_the_compare_and_set_is_fenced(
        self, acceptance: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Required test (5b): two connections both pass the read-only
        proof; the one that reaches the link+transition transaction
        second is fenced INSIDE it (typed, zero writes) -- exactly one
        link, one settlement, one ``merge_effect.included`` event."""

        await founder_merged(acceptance)
        _event, manifest, _record = await included_approved(acceptance)
        founder_before = founder_effect_row(acceptance)
        monkeypatch.setattr(acceptance_module, "stored_channel", lambda database: None)
        competitor = Acceptance(tmp_path)
        try:
            competitor.github.full_pulls[PR] = merged_founder_pull()
            program_git(competitor)
            original = acceptance.service._finish_proven_transition
            interleaved: dict[str, Any] = {}

            async def let_competitor_win(*args: Any, **kwargs: Any) -> Any:
                # This caller's lease lapses (a stalled process); the
                # competitor adopts the claim and settles first.
                expire_settlement_lease(acceptance, included_review_id())
                interleaved["winner"] = await reconcile_included(
                    competitor.service, manifest
                )
                return await original(*args, **kwargs)

            monkeypatch.setattr(
                acceptance.service, "_finish_proven_transition", let_competitor_win
            )
            with pytest.raises(TransitionFenced) as raised:
                await reconcile_included(acceptance.service, manifest)

            assert INCLUSION_SETTLED_CONCURRENTLY in str(raised.value)
            assert interleaved["winner"].state == "merged"
            assert_settled_through_link(competitor, founder_before)
            assert (
                acceptance.database.scalar(
                    "SELECT COUNT(*) FROM github_merge_effect_inclusions"
                )
                == 1
            )
        finally:
            competitor.close()

    async def test_generic_settlement_retry_defers_instead_of_staling(
        self, acceptance: Any
    ) -> None:
        """How the live review reached ``stale``: the generic settlement
        retry (``resume_settlements`` -> ``_drive_merge``) compared PR
        3651's founder head against the included candidate and staled
        it. The retry now recognises the included candidate BEFORE the
        stale transition and defers with zero review writes; the same
        ``merge-reconcile`` invocation then settles it."""

        await founder_merged(acceptance)
        _event, manifest, _record = await included_approved(acceptance)
        founder_before = founder_effect_row(acceptance)
        review_before = tuple(
            acceptance.database.execute(
                "SELECT * FROM reviews WHERE review_id = ?", (included_review_id(),)
            ).fetchone()
        )

        outcomes = await acceptance.service.resume_settlements("demo")

        [outcome] = [o for o in outcomes if o.review_id == included_review_id()]
        assert outcome.state == "deferred"
        assert outcome.reason == INCLUDED_CANDIDATE_AWAITING_RECONCILE
        assert (
            tuple(
                acceptance.database.execute(
                    "SELECT * FROM reviews WHERE review_id = ?",
                    (included_review_id(),),
                ).fetchone()
            )
            == review_before
        )
        assert event_count(acceptance, "review.stale", included_review_id()) == 0
        assert acceptance.settlements.get(included_review_id()).state == "recorded"
        assert inclusion_rows(acceptance) == []
        assert acceptance.github.merge_calls[1:] == []

        settled = await reconcile_included(acceptance.service, manifest)

        assert settled.state == "merged"
        assert_settled_through_link(acceptance, founder_before)

    async def test_administratively_staled_included_review_settles_and_replays(
        self, acceptance: Any
    ) -> None:
        """Observed state (2): the review is ``stale`` with exactly
        ADMINISTRATIVE_STALE_REASON and its settlement ``failed`` under
        that reason (what the pre-fix retry wrote). The same
        ``merge-reconcile`` invocation re-proves every inclusion fact,
        reopens the failed settlement, transitions stale -> merged through
        the founder's effect via the link, and settles; a replay writes
        nothing."""

        await founder_merged(acceptance)
        event, manifest, record = await included_approved(acceptance)
        founder_before = founder_effect_row(acceptance)
        stage_administrative_stale(acceptance, record)
        assert (
            str(
                acceptance.database.scalar(
                    "SELECT state FROM reviews WHERE review_id = ?",
                    (included_review_id(),),
                )
            )
            == "stale"
        )
        failed = acceptance.settlements.get(included_review_id())
        assert (failed.state, failed.reason) == ("failed", ADMINISTRATIVE_STALE_REASON)

        outcome = await reconcile_included(acceptance.service, manifest)

        assert outcome.state == "merged"
        assert outcome.merge_sha == MERGE
        assert_settled_through_link(acceptance, founder_before)
        assert event_count(acceptance, "settlement.reopened", included_review_id()) == 1
        assert event_count(acceptance, "review.stale", included_review_id()) == 1
        assert wake_state(acceptance, event.event_id) == "completed"
        after = snapshot(acceptance)

        replay = await reconcile_included(acceptance.service, manifest)

        assert (replay.state, replay.merge_sha) == ("merged", MERGE)
        assert snapshot(acceptance) == after

    async def test_genuinely_stale_review_is_not_included(
        self, acceptance: Any
    ) -> None:
        """A ``stale`` review whose reason is NOT the administrative
        pull-request mismatch is real head drift: typed refusal, zero
        writes, settlement left ``failed``."""

        await founder_merged(acceptance)
        _event, manifest, record = await included_approved(acceptance)
        stage_administrative_stale(acceptance, record, reason="head drift on a real PR")
        before = snapshot(acceptance)

        with pytest.raises(IncludedSettlementRefused) as raised:
            await reconcile_included(acceptance.service, manifest)

        assert raised.value.code == INCLUSION_NOT_APPROVED
        assert snapshot(acceptance) == before

    async def test_included_review_cannot_be_reopened_for_rework(
        self, acceptance: Any
    ) -> None:
        """Follow-on lifecycle: the rework guard's merge-effect absence
        proof resolves through the link, so an included, merged review is
        never reopened past a real merge."""

        await founder_merged(acceptance)
        _event, manifest, _record = await included_approved(acceptance)
        await reconcile_included(acceptance.service, manifest)
        with acceptance.database.transaction() as connection:
            assert (
                MergeEffectJournal.resolve_state_in(
                    connection, "merge:review:demo:evt-2"
                )
                == "completed"
            )
            assert (
                MergeEffectJournal.resolve_state_in(connection, "merge:nobody") is None
            )


class TestJournalInclusionLink:
    """Unit semantics of the durable link itself, on the real journal."""

    def test_owner_of_and_record_inclusion_replay_and_conflict(
        self, tmp_path: Path
    ) -> None:
        from hermes_orchestrator.db import Database
        from hermes_orchestrator.github import MergeEffectInclusion

        database = Database.open(tmp_path / "journal.db")
        try:
            journal = MergeEffectJournal(database)
            request = {
                "repository": "j-paterson/demo",
                "number": PR,
                "sha": FOUNDER_HEAD,
                "head_ref": FOUNDER_BRANCH,
                "base": "main",
                "merge_method": "squash",
            }
            founder = journal.record_external(
                "merge:review:demo:evt-1",
                request=request,
                response={"merged": True, "sha": MERGE, "external": True},
            )
            assert journal.owner_of("j-paterson/demo", PR, FOUNDER_HEAD) == founder
            assert journal.owner_of("j-paterson/demo", PR, INCLUDED_SHA) is None
            with pytest.raises(GitHubError, match="already owned"):
                journal.record_external(
                    "merge:review:demo:evt-2",
                    request=request,
                    response={"merged": True, "sha": MERGE, "external": True},
                )
            link = MergeEffectInclusion(*EXPECTED_LINK)
            with database.transaction() as connection:
                assert journal.record_inclusion_in(connection, link) is True
            with database.transaction() as connection:
                assert journal.record_inclusion_in(connection, link) is False
            assert journal.resolve("merge:review:demo:evt-2") == founder
            assert journal.get("merge:review:demo:evt-2") is None
            assert journal.inclusions_of("merge:review:demo:evt-1") == (link,)
            conflicting = dataclasses.replace(link, merge_sha="e" * 40)
            with (
                pytest.raises(GitHubError, match="no longer matches"),
                database.transaction() as connection,
            ):
                journal.record_inclusion_in(connection, conflicting)
            relinked = dataclasses.replace(link, submitted_sha="a" * 40)
            with (
                pytest.raises(GitHubError, match="different merge effect identity"),
                database.transaction() as connection,
            ):
                journal.record_inclusion_in(connection, relinked)
            assert journal.inclusions_of("merge:review:demo:evt-1") == (link,)
            # The founder row is never touched by any of the above.
            assert journal.get("merge:review:demo:evt-1") == founder
            assert database.scalar("SELECT COUNT(*) FROM github_merge_effects") == 1
        finally:
            database.close()


def stage_administrative_stale(
    acceptance: Any, record: Any, *, reason: str = ADMINISTRATIVE_STALE_REASON
) -> None:
    """Reproduce, with the same production primitives the pre-fix retry
    used (``_transition`` to ``stale`` and ``mark_failed`` under the
    settlement claim), the observed state (2) the live database carries."""

    acceptance.service._transition(record, "stale", reason=reason)
    token = acceptance.settlements.claim(record.review_id)
    assert token is not None
    acceptance.settlements.mark_failed(record.review_id, token=token, reason=reason)


def corrections_verdict(branch: str, number: int) -> Any:
    import json

    from hermes_orchestrator.verdicts import VerdictBinding, parse_verdict

    return parse_verdict(
        json.dumps(
            {
                "verdict": "corrections_required",
                "repository": "j-paterson/demo",
                "branch": branch,
                "reviewed_sha": INCLUDED_SHA,
                "packets": [
                    {
                        "severity": "Critical",
                        "repository": "j-paterson/demo",
                        "branch": branch,
                        "reviewed_sha": INCLUDED_SHA,
                        "evidence": "fee ownership evidence missing",
                        "acceptance_criterion": "fee evidence is canonical",
                        "required_correction": "supply canonical fee evidence",
                        "required_tests": ["test_fee_evidence"],
                    }
                ],
            }
        ),
        expected=VerdictBinding(
            repository="j-paterson/demo", branch=branch, reviewed_sha=INCLUDED_SHA
        ),
    ).with_pr_number(number)
