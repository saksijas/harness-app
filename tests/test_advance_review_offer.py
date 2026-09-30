"""INFRA-383 slice 1: while one candidate holds the publication slot,
offer the free Reviewer the next queued candidate for ADVANCE review.

Every case runs over :class:`SeatSlotFlow` -- ``SeatShapedFlow`` (a real
``MergeFlow`` with ``rpc=None``, the real ``SeatReviewerChannels`` /
``ClaudeMergerDelivery`` / ``ClaudeCodeSeatAdapter`` on a migrated
SQLite) with the production publication step wired into the delivery
(the real ``PullRequestPublisher`` + ``PullPublicationJournal``, exactly
as ``build_claude_merger_stack`` passes them) and the production intake
composition. Every tick is ``cli._run_daemon(once=True)``: the
production maintenance tick, which drives ``SeatReviewDriver``.

Candidate A (ENG-21) holds the slot the way the Harness leaves it while
the approved candidate waits: its verdict is approved, GitHub refuses
the merge because required checks have not reported, the review is
durably ``blocked`` at that head, its wake is ``completed`` (the
Reviewer is free) and pull request #501 is still open.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.agent_seat_port import SeatRef
from hermes_orchestrator.ci_window import CircleCiIntakeGate
from hermes_orchestrator.claude_merger_delivery import (
    ADVANCE_REVIEW_PACKET_TYPE,
    REVIEW_WAKE_PACKET_TYPE,
    advance_review_subject,
)
from hermes_orchestrator.codex_rpc import CodexRpcClient
from hermes_orchestrator.coordinator_actions import (
    active_development_cell,
    request_merger_coordinator_action,
)
from hermes_orchestrator.domain import AdmissionRequest
from hermes_orchestrator.emission import CandidateEmitter, EmissionResult
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.git import GitVerifier
from hermes_orchestrator.github import (
    MergeBlocked,
    MergeResult,
    PullPublicationJournal,
    PullRequestAlreadyExists,
)
from hermes_orchestrator.lead_intake import PACKET_READY
from hermes_orchestrator.lead_wakes import LeadTerminalWakes
from hermes_orchestrator.merge import GitHubIntakeGate, custody_target_for_pull
from hermes_orchestrator.merge_flow import DatabaseDurableWakeReader
from hermes_orchestrator.merger_turns import (
    ADVANCE_CORRECTIONS_RETURNED,
    ADVANCE_EVIDENCE_RECORDED,
    ADVANCE_FALLBACK_NOTICE,
    RELEASE_WALK_LIMIT,
    MergerTurnService,
    SubmissionRejected,
    pending_wakes_in_release_order,
)
from hermes_orchestrator.operator_decisions import OperatorDecisions
from hermes_orchestrator.pull_request_ownership import harness_ownership
from hermes_orchestrator.pull_request_publication import (
    PullRequestPublisher,
    observe_custody_target,
)
from hermes_orchestrator.response_watchdog import _OUTSTANDING_DELIVERIES_SQL
from hermes_orchestrator.review_intake import CompositeIntakeGate, TerminalParentGate
from tests.integration.test_fable_ready_acceptance import (
    BASE,
    FLOW_SEAT,
    REPOSITORY,
    merge_sha_for,
)
from tests.seat_review_flow import REVIEWER_SESSION, SeatShapedFlow
from tests.test_emission import FakeGitRunner
from tests.test_merge import open_pull, open_summary

#: Distinct identities: one issue, one branch, one head each.
SHA_A = "a1" * 20
SHA_B = "b2" * 20
SHA_B_CORRECTED = "b9" * 20
SHA_C = "c3" * 20

#: GitHub's answer while the approved candidate's required checks have
#: not reported: a refused merge, nothing mutated.
CHECKS_PENDING = "required status checks have not completed"


def branch_for(issue_id: str) -> str:
    return f"feature/{issue_id.lower()}"


class SeatSlotFlow(SeatShapedFlow):
    """``SeatShapedFlow`` plus the production publication step and the
    production intake composition, over one database and one stateful
    GitHub double."""

    def __init__(self, tmp_path: Path) -> None:
        self.create_calls: list[dict[str, Any]] = []
        self._next_pr = 501
        super().__init__(tmp_path)

    # -- composition hooks -------------------------------------------------

    def delivery_extras(self) -> dict[str, Any]:
        self.github.create_pull_request = self._create_pull_request  # type: ignore[attr-defined]
        database = self.database
        self.publisher = PullRequestPublisher(
            github=self.github,  # type: ignore[arg-type]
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
            harness_opened=harness_ownership(database),
        )
        return {
            "publisher": self.publisher,
            "publication_target": lambda project_key: (REPOSITORY, "main"),
        }

    def turns_extras(self) -> dict[str, Any]:
        # The advance-review staleness probe: ``origin/main`` is still at
        # the base every candidate here carries.
        self.origin = FakeGitRunner(
            responses={
                ("fetch", "--", "origin", "main"): "",
                ("rev-parse", "--verify", "origin/main^{commit}"): (BASE + "\n"),
            }
        )
        return {"git": GitVerifier(runner=self.origin)}

    def move_origin_main(self, head: str, *, touching: str) -> None:
        """``origin/main`` advances from BASE to ``head``, changing only
        ``touching``: the staleness probe's view of the integration
        branch."""

        self.origin.responses.update(
            {
                ("rev-parse", "--verify", "origin/main^{commit}"): head + "\n",
                ("merge-base", "--is-ancestor", BASE, head): "",
                ("diff", "--name-status", "--no-renames", BASE, head): (
                    f"M\t{touching}\n"
                ),
            }
        )

    # -- the GitHub double's one write ------------------------------------

    def _create_pull_request(
        self,
        repository: str,
        *,
        head_ref: str,
        base_ref: str,
        head_sha: str,
        title: str,
        body: str,
    ) -> Any:
        self.create_calls.append({"head_ref": head_ref, "head_sha": head_sha})
        if any(
            summary.head_ref == head_ref and summary.base_ref == base_ref
            for summary in self.github.open_pulls
        ):
            raise PullRequestAlreadyExists("A pull request already exists")
        number = self._next_pr
        self._next_pr += 1
        self.github.open_pulls = (
            *self.github.open_pulls,
            open_summary(number=number, head_ref=head_ref, head_sha=head_sha),
        )
        self.github.full_pulls = {
            **self.github.full_pulls,
            number: open_pull(number=number, head_ref=head_ref, head_sha=head_sha),
        }
        return self.github.full_pulls[number]

    def close_pull(self, number: int, *, merge_sha: str) -> None:
        self.github.open_pulls = tuple(
            summary for summary in self.github.open_pulls if summary.number != number
        )
        self.github.full_pulls = {
            **self.github.full_pulls,
            number: dataclasses.replace(
                self.github.full_pulls[number],
                state="closed",
                merged=True,
                merge_commit_sha=merge_sha,
            ),
        }

    def push_head(self, number: int, *, sha: str) -> None:
        """The Builder pushes ``sha`` to the branch of open pull request
        ``number``: GitHub now reports it as the pull request's head."""

        self.github.open_pulls = tuple(
            dataclasses.replace(summary, head_sha=sha)
            if summary.number == number
            else summary
            for summary in self.github.open_pulls
        )
        self.github.full_pulls = {
            **self.github.full_pulls,
            number: dataclasses.replace(self.github.full_pulls[number], head_sha=sha),
        }

    def open_numbers(self) -> list[int]:
        return [summary.number for summary in self.github.open_pulls]

    # -- the Builder's one action ------------------------------------------

    async def candidate_submit(
        self, issue_id: str, sha: str, *, files: str = "src/app.py"
    ) -> EmissionResult:
        branch = branch_for(issue_id)
        try:
            self.queue.get(issue_id)
        except KeyError:
            self.queue.admit(
                AdmissionRequest(
                    issue_id=issue_id,
                    project_key="demo",
                    linear_priority=1,
                    admitted_by="operator",
                    instruction_id=f"chat-{issue_id}",
                )
            )
        git = FakeGitRunner(
            responses={
                ("status", "--porcelain"): "",
                ("rev-parse", "HEAD"): sha + "\n",
                ("rev-parse", "--abbrev-ref", "HEAD"): branch + "\n",
                ("fetch", "--", "origin", "main"): "",
                ("fetch", "--", "origin", branch): "",
                ("rev-parse", f"origin/{branch}"): sha + "\n",
                ("merge-base", "HEAD", "origin/main"): BASE + "\n",
                ("diff", "--name-only", BASE, sha): files + "\n",
            }
        )
        emitter = CandidateEmitter(
            projects=self.projects,
            git=git,
            manifest_root=self.manifest_root,
            delivery=self.delivery,
            now=lambda: self.clock,
            intake_gate=CompositeIntakeGate(
                (
                    CircleCiIntakeGate(self.window, corrections=self.outbox),
                    GitHubIntakeGate(
                        projects=self.projects,
                        github=self.github,  # type: ignore[arg-type]
                        database=self.database,
                    ),
                    TerminalParentGate(self.database),
                )
            ),
            durable_wake=DatabaseDurableWakeReader(self.database),
            provenance_store=self.provenance_store,
            implementer_seat=lambda project_key, issue: (FLOW_SEAT, 1),
        )
        return await emitter.emit(
            "demo", issue_id, verification=(("uv run pytest -q", "passed"),)
        )

    # -- the Reviewer's actions ---------------------------------------------

    def mergeable(self, sha: str) -> str:
        """GitHub will merge the pull request at ``sha``."""

        merge_sha = merge_sha_for(sha)
        self.github.merge_result = MergeResult(merge_sha, already_merged=False)
        self.git.ancestor[(merge_sha, "origin/main")] = True
        self.git.ancestor[(sha, merge_sha)] = False
        self.git.trees[merge_sha] = "tree-" + sha
        self.git.trees[sha] = "tree-" + sha
        return merge_sha

    async def approve_but_checks_pending(self, issue_id: str, event_id: str) -> Any:
        """``submit-review`` approves ``issue_id`` at its head; GitHub
        refuses the merge because required checks have not reported."""

        sha = str(
            self.database.scalar(
                "SELECT candidate_sha FROM wake_deliveries WHERE event_id = ?",
                (event_id,),
            )
        )
        merge_sha = merge_sha_for(sha)
        self.github.merge_result = MergeResult(merge_sha, already_merged=False)
        self.git.ancestor[(merge_sha, "origin/main")] = True
        self.git.ancestor[(sha, merge_sha)] = False
        self.git.trees[merge_sha] = "tree-" + sha
        self.git.trees[sha] = "tree-" + sha
        self.github.merge_error = MergeBlocked(CHECKS_PENDING)
        try:
            return await self.submit(
                issue_id,
                event_id,
                sha,
                self.verdict(sha, branch_for(issue_id), 0),
            )
        finally:
            self.github.merge_error = None

    async def advance_review(self, issue_id: str, event_id: str, sha: str) -> Any:
        """The seat's ``advance-review`` for a queued candidate: 'clear'."""

        channel = self.merger.read_channel("demo")
        assert channel is not None
        return await self.turns.advance_review(
            "demo",
            issue_id=issue_id,
            event_id=event_id,
            candidate_sha=sha,
            reviewed_thread_id=channel.thread_id,
            reviewed_generation=channel.generation,
            verdict_json=self.verdict(sha, branch_for(issue_id), 0),
        )


@pytest.fixture
def slot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    def _forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("a Codex RPC call was attempted with no App Server")

    for name in ("start", "request", "notifications", "close"):
        monkeypatch.setattr(CodexRpcClient, name, _forbidden)
    harness = SeatSlotFlow(tmp_path)
    try:
        yield harness
    finally:
        harness.close()


async def _tick(harness: SeatSlotFlow) -> None:
    """ONE production maintenance tick, composed fresh each call."""

    from hermes_orchestrator.cli import _run_daemon
    from tests.test_supervisor import FakeService

    await _run_daemon(
        FakeService(),
        once=True,
        interval=60,
        merge_flow=harness.flow(),
        projects=("demo",),
        database=harness.database,
    )


# -- durable reads ---------------------------------------------------------


def _wake(harness: SeatSlotFlow, event_id: str) -> dict[str, Any]:
    row = harness.database.execute(
        "SELECT * FROM wake_deliveries WHERE event_id = ?", (event_id,)
    ).fetchone()
    assert row is not None
    return dict(row)


def _packets(harness: SeatSlotFlow, packet_type: str) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in harness.database.execute(
            "SELECT packet_id, packet_type, subject_ref, state, dispatch_key, "
            "body FROM seat_packets WHERE packet_type = ? ORDER BY rowid",
            (packet_type,),
        ).fetchall()
    ]


def _offered_events(harness: SeatSlotFlow) -> list[str]:
    return [
        str(row["correlation_id"])
        for row in harness.database.execute(
            "SELECT correlation_id FROM events "
            "WHERE event_type = 'advance_review.offered' ORDER BY rowid"
        ).fetchall()
    ]


def _custody_of(harness: SeatSlotFlow, issue_id: str, event_id: str) -> Any:
    """Every durable row that is the slot holder's custody: its wake,
    review, verdict, settlement and CI rows, plus the GitHub slot."""

    def rows(sql: str, *params: object) -> list[tuple[Any, ...]]:
        return [tuple(row) for row in harness.database.execute(sql, params)]

    return {
        "wake": rows("SELECT * FROM wake_deliveries WHERE event_id = ?", event_id),
        "reviews": rows("SELECT * FROM reviews WHERE issue_id = ?", issue_id),
        "verdicts": rows(
            "SELECT * FROM submitted_verdicts WHERE event_id = ?", event_id
        ),
        "settlements": rows("SELECT * FROM merge_settlements"),
        "ledger": rows("SELECT * FROM ci_merge_ledger"),
        "repairs": rows("SELECT * FROM ci_repair_wakes"),
        "open_pulls": harness.open_numbers(),
        "merge_calls": list(harness.github.merge_calls),
    }


async def _occupy_with_checks_pending(harness: SeatSlotFlow) -> str:
    """A (ENG-21) publishes #501, is reviewed through its seat packet and
    approved, and GitHub refuses the merge while checks are pending."""

    harness.bind_worker()
    await harness.bind_channel()
    first = await harness.candidate_submit("ENG-21", SHA_A)
    assert first.intake == "clear"
    event_id = first.event.event_id
    assert harness.open_numbers() == [501]
    assert len(_packets(harness, REVIEW_WAKE_PACKET_TYPE)) == 1
    harness.fetch_packet()
    await _tick(harness)
    assert _wake(harness, event_id)["state"] == "delivered"

    outcome = await harness.approve_but_checks_pending("ENG-21", event_id)

    assert outcome.kind == "blocked", outcome
    assert _wake(harness, event_id)["state"] == "completed"
    assert harness.open_numbers() == [501]
    review = harness.database.execute(
        "SELECT state, reviewed_sha, pr_number FROM reviews WHERE issue_id = 'ENG-21'"
    ).fetchone()
    assert dict(review) == {
        "state": "blocked",
        "reviewed_sha": SHA_A,
        "pr_number": 501,
    }
    return event_id


async def _queue(harness: SeatSlotFlow, issue_id: str, sha: str) -> str:
    emitted = await harness.candidate_submit(issue_id, sha)
    assert emitted.intake == "queued_open_pull_request", emitted.intake
    event_id = emitted.event.event_id
    assert _wake(harness, event_id)["state"] == "pending"
    return event_id


# -- (a) A waits on its checks, B is queued: B is offered -------------------


@pytest.mark.asyncio
async def test_a_queued_candidate_is_offered_for_advance_review_while_the_slot_waits(
    slot: SeatSlotFlow,
) -> None:
    a_event = await _occupy_with_checks_pending(slot)
    b_event = await _queue(slot, "ENG-22", SHA_B)
    custody = _custody_of(slot, "ENG-21", a_event)
    b_before = _wake(slot, b_event)

    await _tick(slot)

    offers = _packets(slot, ADVANCE_REVIEW_PACKET_TYPE)
    assert len(offers) == 1
    offer = offers[0]
    assert offer["state"] == "published"
    assert offer["subject_ref"] == advance_review_subject("demo")
    channel = slot.merger.read_channel("demo")
    assert channel is not None
    # The offer names B's exact identity and the exact advance-review call.
    assert (
        f"advance-review --project demo --issue ENG-22 --event {b_event} "
        f"--candidate-sha {SHA_B} --thread {channel.thread_id} "
        f"--generation {channel.generation}"
    ) in offer["body"]
    assert f"event={b_event}" in offer["body"]
    assert "never submit-review" in offer["body"]
    assert _offered_events(slot) == [b_event]
    # No slot claim, no second pull request, no receipt for B.
    b_after = _wake(slot, b_event)
    assert b_after["state"] == "pending"
    assert b_after["dispatch_key"] is None
    assert (b_after["thread_id"], b_after["generation"]) == (
        b_before["thread_id"],
        b_before["generation"],
    )
    assert slot.open_numbers() == [501]
    assert len(slot.create_calls) == 1
    # A's custody is untouched.
    assert _custody_of(slot, "ENG-21", a_event) == custody

    # The Reviewer answers the offer through advance-review; B stays
    # queued in its place and holds nothing.
    slot.fetch_packet()
    recorded = await slot.advance_review("ENG-22", b_event, SHA_B)
    assert recorded.kind == ADVANCE_EVIDENCE_RECORDED
    assert _wake(slot, b_event)["state"] == "pending"
    assert _custody_of(slot, "ENG-21", a_event) == custody


# -- (b) a replayed tick makes no duplicate offer ---------------------------


@pytest.mark.asyncio
async def test_a_replayed_tick_makes_no_duplicate_offer(slot: SeatSlotFlow) -> None:
    a_event = await _occupy_with_checks_pending(slot)
    b_event = await _queue(slot, "ENG-22", SHA_B)
    await _tick(slot)
    offered = _packets(slot, ADVANCE_REVIEW_PACKET_TYPE)
    assert len(offered) == 1
    custody = _custody_of(slot, "ENG-21", a_event)
    channel_events = slot.rows("channel_events")

    await _tick(slot)
    await _tick(slot)

    assert _packets(slot, ADVANCE_REVIEW_PACKET_TYPE) == offered
    assert slot.rows("channel_events") == channel_events
    assert _offered_events(slot) == [b_event]
    assert _custody_of(slot, "ENG-21", a_event) == custody

    # Fetched, then replayed again: still no second offer.
    slot.fetch_packet()
    await _tick(slot)
    packets = _packets(slot, ADVANCE_REVIEW_PACKET_TYPE)
    assert [packet["state"] for packet in packets] == ["received"]
    assert _offered_events(slot) == [b_event]


@pytest.mark.asyncio
async def test_one_offer_at_a_time_the_next_follows_recorded_evidence(
    slot: SeatSlotFlow,
) -> None:
    await _occupy_with_checks_pending(slot)
    b_event = await _queue(slot, "ENG-22", SHA_B)
    c_event = await _queue(slot, "ENG-23", SHA_C)

    await _tick(slot)
    await _tick(slot)
    # B (the older) only, however often the walk runs.
    assert _offered_events(slot) == [b_event]

    slot.fetch_packet()
    recorded = await slot.advance_review("ENG-22", b_event, SHA_B)
    assert recorded.kind == ADVANCE_EVIDENCE_RECORDED
    await _tick(slot)

    assert _offered_events(slot) == [b_event, c_event]
    states = [p["state"] for p in _packets(slot, ADVANCE_REVIEW_PACKET_TYPE)]
    assert states == ["received", "published"]
    await _tick(slot)
    assert _offered_events(slot) == [b_event, c_event]


# -- (c) B superseded by a new event: stale offer retired, new one offered --


@pytest.mark.asyncio
async def test_a_superseded_candidate_is_not_re_offered_and_its_successor_is(
    slot: SeatSlotFlow,
) -> None:
    await _occupy_with_checks_pending(slot)
    b_event = await _queue(slot, "ENG-22", SHA_B)
    await _tick(slot)
    assert _offered_events(slot) == [b_event]
    stale = _packets(slot, ADVANCE_REVIEW_PACKET_TYPE)[0]

    # The Builder resubmits ENG-22 at a corrected head before the Reviewer
    # fetched the offer: a new event_id for the same issue, at a head
    # that descends from the first.
    slot.git.ancestor[(SHA_B, SHA_B_CORRECTED)] = True
    corrected = await slot.candidate_submit("ENG-22", SHA_B_CORRECTED)
    new_event = corrected.event.event_id
    assert new_event != b_event
    # The older wake keeps its row until its own release is refused at
    # admission; only the successor is worth reviewing.
    assert _wake(slot, new_event)["state"] == "pending"

    await _tick(slot)
    await _tick(slot)

    packets = _packets(slot, ADVANCE_REVIEW_PACKET_TYPE)
    assert [(p["packet_id"], p["state"]) for p in packets] == [
        (stale["packet_id"], "superseded"),
        (packets[1]["packet_id"], "published"),
    ]
    assert f"event={new_event}" in packets[1]["body"]
    assert f"--candidate-sha {SHA_B_CORRECTED}" in packets[1]["body"]
    assert _offered_events(slot) == [b_event, new_event]


# -- (d) the slot frees: the ordinary publication path, unchanged -----------


@pytest.mark.asyncio
async def test_a_free_slot_publishes_and_dispatches_the_ordinary_way(
    slot: SeatSlotFlow,
) -> None:
    await _occupy_with_checks_pending(slot)
    b_event = await _queue(slot, "ENG-22", SHA_B)
    await _tick(slot)
    assert _offered_events(slot) == [b_event]

    # A's checks pass and it merges: #501 closes and the slot is free.
    slot.close_pull(501, merge_sha=merge_sha_for(SHA_A))
    await _tick(slot)

    # B publishes its own pull request and receives its ordinary review
    # wake; nothing further is offered for advance review.
    assert slot.open_numbers() == [502]
    wake = _wake(slot, b_event)
    assert wake["dispatch_key"] is not None
    reviews = _packets(slot, REVIEW_WAKE_PACKET_TYPE)
    assert [p["dispatch_key"] for p in reviews][-1] == wake["dispatch_key"]
    assert "Advance review offer" not in reviews[-1]["body"]
    assert _offered_events(slot) == [b_event]
    assert len(_packets(slot, ADVANCE_REVIEW_PACKET_TYPE)) == 1


@pytest.mark.asyncio
async def test_no_offer_when_nothing_holds_the_slot(slot: SeatSlotFlow) -> None:
    slot.bind_worker()
    await slot.bind_channel()
    emitted = await slot.candidate_submit("ENG-22", SHA_B)
    assert emitted.intake == "clear"

    await _tick(slot)
    await _tick(slot)

    assert slot.open_numbers() == [501]
    assert _packets(slot, ADVANCE_REVIEW_PACKET_TYPE) == []
    assert _offered_events(slot) == []


# -- (e) the Reviewer is mid-review: no offer -------------------------------


@pytest.mark.asyncio
async def test_no_offer_while_the_reviewer_is_mid_review(slot: SeatSlotFlow) -> None:
    slot.bind_worker()
    await slot.bind_channel()
    first = await slot.candidate_submit("ENG-21", SHA_A)
    a_event = first.event.event_id
    slot.fetch_packet()
    await _tick(slot)
    assert _wake(slot, a_event)["state"] == "delivered"
    b_event = await _queue(slot, "ENG-22", SHA_B)
    before = slot.snapshot("seat_packets", "channel_events", "wake_deliveries")

    await _tick(slot)
    await _tick(slot)

    assert _packets(slot, ADVANCE_REVIEW_PACKET_TYPE) == []
    assert _offered_events(slot) == []
    assert _wake(slot, b_event)["state"] == "pending"
    assert slot.snapshot("seat_packets", "channel_events", "wake_deliveries") == (
        before
    )



# == INFRA-383 slice 2: the slot frees and B's evidence is consumed =========

#: Where A's merge lands on ``origin/main``: it changes only A's file, so
#: evidence for a candidate touching other files stays fresh.
A_MERGED = merge_sha_for(SHA_A)


def _journal(harness: SeatSlotFlow, event_type: str) -> list[tuple[str, str]]:
    return [
        (str(row["correlation_id"]), str(json.loads(row["payload_json"])["reason"]))
        for row in harness.database.execute(
            "SELECT correlation_id, payload_json FROM events "
            "WHERE event_type = ? ORDER BY rowid",
            (event_type,),
        ).fetchall()
    ]


async def _b_has_advance_evidence(harness: SeatSlotFlow) -> str:
    """A holds the slot; B (touching ``src/b.py``) is offered, fetches its
    offer and records 'clear' advance evidence."""

    await _occupy_with_checks_pending(harness)
    emitted = await harness.candidate_submit("ENG-22", SHA_B, files="src/b.py")
    assert emitted.intake == "queued_open_pull_request"
    b_event = emitted.event.event_id
    await _tick(harness)
    assert _offered_events(harness) == [b_event]
    harness.fetch_packet()
    recorded = await harness.advance_review("ENG-22", b_event, SHA_B)
    assert recorded.kind == ADVANCE_EVIDENCE_RECORDED
    return b_event


def _a_merges(harness: SeatSlotFlow) -> None:
    """A's checks pass and it merges: #501 closes, the slot is free, and
    ``origin/main`` moves under A's file only."""

    harness.close_pull(501, merge_sha=A_MERGED)
    harness.move_origin_main(A_MERGED, touching="src/app.py")


@pytest.mark.asyncio
async def test_a_freed_slot_consumes_b_evidence_with_no_second_review_wake(
    slot: SeatSlotFlow,
) -> None:
    b_event = await _b_has_advance_evidence(slot)
    offer = _packets(slot, ADVANCE_REVIEW_PACKET_TYPE)[0]
    review_wakes = _packets(slot, REVIEW_WAKE_PACKET_TYPE)
    merges_before = list(slot.github.merge_calls)
    _a_merges(slot)
    slot.mergeable(SHA_B)

    await _tick(slot)

    # B publishes its own pull request, is admitted on the seat's receipt
    # of its advance offer, and its evidence is its exact-head verdict:
    # no second review packet, and B merges.
    assert len(slot.create_calls) == 2
    assert slot.create_calls[-1]["head_sha"] == SHA_B
    assert _packets(slot, REVIEW_WAKE_PACKET_TYPE) == review_wakes
    wake = _wake(slot, b_event)
    assert wake["dispatch_key"] == offer["dispatch_key"]
    assert wake["state"] == "completed"
    review = slot.database.execute(
        "SELECT state, reviewed_sha, pr_number FROM reviews "
        "WHERE issue_id = 'ENG-22'"
    ).fetchone()
    assert (review["reviewed_sha"], review["pr_number"]) == (SHA_B, 502)
    assert review["state"] == "merged"
    assert len(slot.github.merge_calls) == len(merges_before) + 1
    assert _journal(slot, "advance_review.evidence_consumed") == [
        (b_event, "merged")
    ]
    assert _journal(slot, "advance_review.evidence_ignored") == []


@pytest.mark.asyncio
async def test_a_replayed_tick_after_consumption_merges_and_publishes_nothing_more(
    slot: SeatSlotFlow,
) -> None:
    await _b_has_advance_evidence(slot)
    _a_merges(slot)
    slot.mergeable(SHA_B)
    await _tick(slot)
    creates = list(slot.create_calls)
    merges = list(slot.github.merge_calls)
    durable = slot.snapshot(
        "seat_packets", "wake_deliveries", "reviews", "submitted_verdicts"
    )
    consumed = _journal(slot, "advance_review.evidence_consumed")

    await _tick(slot)
    await _tick(slot)

    assert slot.create_calls == creates
    assert slot.github.merge_calls == merges
    assert durable == slot.snapshot(
        "seat_packets", "wake_deliveries", "reviews", "submitted_verdicts"
    )
    assert _journal(slot, "advance_review.evidence_consumed") == consumed


@pytest.mark.asyncio
async def test_an_interrupted_consumption_resumes_on_the_next_tick(
    slot: SeatSlotFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    b_event = await _b_has_advance_evidence(slot)
    review_wakes = _packets(slot, REVIEW_WAKE_PACKET_TYPE)
    merges = list(slot.github.merge_calls)
    _a_merges(slot)
    slot.mergeable(SHA_B)

    # The process stops after B is admitted on its offer receipt and
    # before the evidence is submitted.
    async def _crash(*args: object, **kwargs: object) -> None:
        raise RuntimeError("stopped between admission and consumption")

    with monkeypatch.context() as patched:
        patched.setattr(MergerTurnService, "_consume_advance_evidence", _crash)
        # The daemon logs the failed release and keeps ticking.
        await _tick(slot)
    assert _wake(slot, b_event)["state"] in ("delivered", "admitted")
    assert slot.github.merge_calls == merges

    await _tick(slot)

    assert _wake(slot, b_event)["state"] == "completed"
    assert len(slot.github.merge_calls) == len(merges) + 1
    assert _packets(slot, REVIEW_WAKE_PACKET_TYPE) == review_wakes
    assert _journal(slot, "advance_review.evidence_consumed") == [
        (b_event, "merged")
    ]
    await _tick(slot)
    assert len(slot.github.merge_calls) == len(merges) + 1


@pytest.mark.asyncio
async def test_a_moved_candidate_sha_gets_the_ordinary_review(
    slot: SeatSlotFlow,
) -> None:
    b_event = await _b_has_advance_evidence(slot)
    review_wakes = len(_packets(slot, REVIEW_WAKE_PACKET_TYPE))
    merges = list(slot.github.merge_calls)
    # The Builder resubmits ENG-22 at a corrected head: the evidence names
    # the earlier sha and can never be this head's verdict.
    slot.git.ancestor[(SHA_B, SHA_B_CORRECTED)] = True
    corrected = await slot.candidate_submit(
        "ENG-22", SHA_B_CORRECTED, files="src/b.py"
    )
    new_event = corrected.event.event_id
    _a_merges(slot)

    await _tick(slot)
    await _tick(slot)

    wake = _wake(slot, new_event)
    # Published and awaiting the seat's receipt: an ordinary review.
    assert wake["state"] == "pending" and wake["dispatch_key"]
    reviews = _packets(slot, REVIEW_WAKE_PACKET_TYPE)
    assert len(reviews) == review_wakes + 1
    assert reviews[-1]["dispatch_key"] == wake["dispatch_key"]
    assert f"event={new_event}" in reviews[-1]["body"]
    assert slot.github.merge_calls == merges
    assert _journal(slot, "advance_review.evidence_consumed") == []
    # The earlier event was superseded by the resubmission and never
    # released; the new head's release records why the evidence was not
    # consumed.
    assert _wake(slot, b_event)["dispatch_key"] is None
    assert _journal(slot, "advance_review.evidence_ignored") == [
        (new_event, "candidate_moved: evidence names an earlier sha")
    ]


@pytest.mark.asyncio
async def test_a_stale_base_falls_back_to_the_ordinary_review(
    slot: SeatSlotFlow,
) -> None:
    b_event = await _b_has_advance_evidence(slot)
    review_wakes = len(_packets(slot, REVIEW_WAKE_PACKET_TYPE))
    # A's merge touched B's own file: B's evidence is stale.
    slot.close_pull(501, merge_sha=A_MERGED)
    slot.move_origin_main(A_MERGED, touching="src/b.py")

    await _tick(slot)

    wake = _wake(slot, b_event)
    reviews = _packets(slot, REVIEW_WAKE_PACKET_TYPE)
    assert len(reviews) == review_wakes + 1
    assert reviews[-1]["dispatch_key"] == wake["dispatch_key"]
    assert _journal(slot, "advance_review.evidence_consumed") == []
    [(event_id, reason)] = _journal(slot, "advance_review.evidence_ignored")
    assert event_id == b_event
    assert reason.startswith("stale: ") and "src/b.py" in reason


# -- a stale-on-arrival refusal never blocks the next offer -----------------


@pytest.mark.asyncio
async def test_a_stale_refusal_lets_the_next_candidate_be_offered(
    slot: SeatSlotFlow,
) -> None:
    await _occupy_with_checks_pending(slot)
    b_event = await _queue(slot, "ENG-22", SHA_B)
    emitted = await slot.candidate_submit("ENG-23", SHA_C, files="src/c.py")
    c_event = emitted.event.event_id
    await _tick(slot)
    assert _offered_events(slot) == [b_event]
    slot.fetch_packet()
    # origin/main moves under B's file before the Reviewer answers.
    slot.move_origin_main("d4" * 20, touching="src/app.py")

    with pytest.raises(SubmissionRejected, match="stale on arrival"):
        await slot.advance_review("ENG-22", b_event, SHA_B)
    await _tick(slot)

    assert _offered_events(slot) == [b_event, c_event]
    assert [p["state"] for p in _packets(slot, ADVANCE_REVIEW_PACKET_TYPE)] == [
        "received",
        "published",
    ]
    [(skipped, reason)] = _journal(slot, "advance_review.offer_skipped")
    assert skipped == b_event and "src/app.py" in reason
    assert _wake(slot, b_event)["state"] == "pending"
    await _tick(slot)
    assert _offered_events(slot) == [b_event, c_event]


# -- the interrupted consumption re-decides consumability -------------------


async def _crash_between_admission_and_consumption(
    harness: SeatSlotFlow, monkeypatch: pytest.MonkeyPatch, b_event: str
) -> None:
    """One tick admits B on its offer receipt, then the process stops
    before the evidence is submitted."""

    async def _crash(*args: object, **kwargs: object) -> None:
        raise RuntimeError("stopped between admission and consumption")

    with monkeypatch.context() as patched:
        patched.setattr(MergerTurnService, "_consume_advance_evidence", _crash)
        await _tick(harness)
    assert _wake(harness, b_event)["state"] in ("delivered", "admitted")


@pytest.mark.asyncio
async def test_a_resumed_consumption_refuses_evidence_main_moved_under(
    slot: SeatSlotFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    b_event = await _b_has_advance_evidence(slot)
    review_wakes = _packets(slot, REVIEW_WAKE_PACKET_TYPE)
    merges = list(slot.github.merge_calls)
    _a_merges(slot)
    slot.mergeable(SHA_B)
    await _crash_between_admission_and_consumption(slot, monkeypatch, b_event)
    # While the daemon was down, origin/main moved under B's own file.
    slot.move_origin_main("d4" * 20, touching="src/b.py")

    await _tick(slot)

    # No merge on stale evidence: the reason is journaled and B gets its
    # ordinary review wake under the current binding instead.
    assert slot.github.merge_calls == merges
    assert slot.database.execute(
        "SELECT COUNT(*) FROM submitted_verdicts WHERE event_id = ?", (b_event,)
    ).fetchone()[0] == 0
    assert _journal(slot, "advance_review.evidence_consumed") == []
    [(event_id, reason)] = _journal(slot, "advance_review.evidence_ignored")
    assert event_id == b_event
    assert reason.startswith("stale: ") and "src/b.py" in reason
    reviews = _packets(slot, REVIEW_WAKE_PACKET_TYPE)
    assert len(reviews) == len(review_wakes) + 1
    assert reviews[-1]["body"].split("\n")[1] == ADVANCE_FALLBACK_NOTICE
    assert f"event={b_event}" in reviews[-1]["body"]
    assert _wake(slot, b_event)["state"] in ("delivered", "admitted")

    # Replayed ticks neither resubmit nor send a second fallback.
    await _tick(slot)
    await _tick(slot)
    assert _packets(slot, REVIEW_WAKE_PACKET_TYPE) == reviews
    assert slot.github.merge_calls == merges


# -- a refused submission falls back to exactly one ordinary review ---------


@pytest.mark.asyncio
async def test_a_refused_consumption_falls_back_to_one_ordinary_review(
    slot: SeatSlotFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    b_event = await _b_has_advance_evidence(slot)
    merges = list(slot.github.merge_calls)
    review_wakes = _packets(slot, REVIEW_WAKE_PACKET_TYPE)
    _a_merges(slot)
    slot.mergeable(SHA_B)
    real_submit = MergerTurnService.submit_review
    calls: list[str] = []

    async def _refuse_first(self: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append(str(kwargs["event_id"]))
        if len(calls) == 1:
            raise SubmissionRejected("simulated refusal")
        return await real_submit(self, *args, **kwargs)

    monkeypatch.setattr(MergerTurnService, "submit_review", _refuse_first)
    await _tick(slot)

    # The refusal is journaled and the ordinary review wake is offered.
    assert calls == [b_event]
    assert slot.github.merge_calls == merges
    assert _journal(slot, "advance_review.evidence_ignored") == [
        (b_event, "submission_refused: simulated refusal")
    ]
    reviews = _packets(slot, REVIEW_WAKE_PACKET_TYPE)
    assert len(reviews) == len(review_wakes) + 1
    assert reviews[-1]["state"] == "published"
    assert reviews[-1]["body"].split("\n")[1] == ADVANCE_FALLBACK_NOTICE

    # The resume path never resubmits the refused evidence.
    await _tick(slot)
    assert calls == [b_event]
    assert _packets(slot, REVIEW_WAKE_PACKET_TYPE) == reviews

    # The Reviewer reviews through the fallback and submit-review merges B.
    slot.fetch_packet()
    outcome = await slot.submit(
        "ENG-22", b_event, SHA_B, slot.verdict(SHA_B, branch_for("ENG-22"), 0)
    )
    assert outcome.kind == "merged", outcome
    await _tick(slot)
    await _tick(slot)
    assert _wake(slot, b_event)["state"] == "completed"
    assert len(slot.github.merge_calls) == len(merges) + 1
    assert _journal(slot, "advance_review.evidence_consumed") == []


# -- consumption keeps the reviewer's original verdict label ----------------


@pytest.mark.asyncio
async def test_consumed_evidence_keeps_the_reviewer_fix_label(
    slot: SeatSlotFlow,
) -> None:
    await _occupy_with_checks_pending(slot)
    emitted = await slot.candidate_submit("ENG-22", SHA_B, files="src/b.py")
    b_event = emitted.event.event_id
    await _tick(slot)
    slot.fetch_packet()
    channel = slot.merger.read_channel("demo")
    assert channel is not None
    document = json.loads(slot.verdict(SHA_B, branch_for("ENG-22"), 0))
    document["verdict"] = "ACCEPT_WITH_REVIEWER_FIX"
    recorded = await slot.turns.advance_review(
        "demo",
        issue_id="ENG-22",
        event_id=b_event,
        candidate_sha=SHA_B,
        reviewed_thread_id=channel.thread_id,
        reviewed_generation=channel.generation,
        verdict_json=json.dumps(document),
    )
    assert recorded.kind == ADVANCE_EVIDENCE_RECORDED
    _a_merges(slot)
    slot.mergeable(SHA_B)

    await _tick(slot)

    assert _journal(slot, "advance_review.evidence_consumed") == [
        (b_event, "merged")
    ]
    stored = json.loads(
        str(
            slot.database.scalar(
                "SELECT verdict_json FROM submitted_verdicts WHERE event_id = ?",
                (b_event,),
            )
        )
    )
    assert stored["verdict"] == "approved"
    assert stored["label"] == "ACCEPT_WITH_REVIEWER_FIX"
    assert stored["reviewer_fix"] is True


# -- a candidate advance-review would refuse never blocks the next offer ----


@pytest.mark.asyncio
async def test_a_refused_candidate_is_skipped_and_the_next_is_offered(
    slot: SeatSlotFlow,
) -> None:
    await _occupy_with_checks_pending(slot)
    b_event = await _queue(slot, "ENG-22", SHA_B)
    c_event = await _queue(slot, "ENG-23", SHA_C)
    # B was implemented by the reviewing seat itself: advance-review
    # (like submit-review) refuses it as self-review, forever.
    channel = slot.merger.read_channel("demo")
    assert channel is not None
    with slot.database.transaction() as connection:
        connection.execute(
            "UPDATE candidate_provenance SET implementer_seat_id = ? "
            "WHERE issue_id = 'ENG-22'",
            (channel.thread_id,),
        )

    await _tick(slot)
    await _tick(slot)

    assert _offered_events(slot) == [c_event]
    offers = _packets(slot, ADVANCE_REVIEW_PACKET_TYPE)
    assert len(offers) == 1 and f"event={c_event}" in offers[0]["body"]
    [(skipped, reason)] = _journal(slot, "advance_review.offer_skipped")
    assert skipped == b_event and reason.startswith("refused: ")
    assert _wake(slot, b_event)["state"] == "pending"


# == fault matrix: A's CI fails; A's completion is observed twice ==========

SHA_A_REPAIRED = "a7" * 20


def _b_queue_place(harness: SeatSlotFlow, b_event: str) -> Any:
    """B's evidence and its place in the queue: its wake row, its
    admission row and its recorded advance evidence."""

    def rows(sql: str, *params: object) -> list[tuple[Any, ...]]:
        return [tuple(row) for row in harness.database.execute(sql, params)]

    return {
        "wake": rows("SELECT * FROM wake_deliveries WHERE event_id = ?", b_event),
        "admitted": rows(
            "SELECT * FROM admitted_issues WHERE issue_id = 'ENG-22'"
        ),
        "evidence": rows(
            "SELECT event_id, payload_json FROM events "
            "WHERE event_type = 'review.advance_evidence' ORDER BY rowid"
        ),
        "verdicts": rows(
            "SELECT * FROM submitted_verdicts WHERE event_id = ?", b_event
        ),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("repair_touches", "b_fresh"), [("src/app.py", True), ("src/b.py", False)]
)
async def test_a_failing_ci_is_repaired_while_b_evidence_waits(
    slot: SeatSlotFlow, repair_touches: str, b_fresh: bool
) -> None:
    b_event = await _b_has_advance_evidence(slot)
    place = _b_queue_place(slot, b_event)
    merges = list(slot.github.merge_calls)
    creates = list(slot.create_calls)

    # A's required check fails on #501. Nothing about B moves.
    await _tick(slot)
    await _tick(slot)
    assert _b_queue_place(slot, b_event) == place
    assert slot.open_numbers() == [501]

    # A's repair: the Builder pushes a fix to A's branch and resubmits A.
    # It owns the open #501, so it is reviewed the ordinary way.
    slot.git.ancestor[(SHA_A, SHA_A_REPAIRED)] = True
    slot.push_head(501, sha=SHA_A_REPAIRED)
    repaired = await slot.candidate_submit(
        "ENG-21", SHA_A_REPAIRED, files=repair_touches
    )
    assert repaired.intake == "clear", repaired.intake_reason
    a_event = repaired.event.event_id
    await _tick(slot)
    await _tick(slot)
    slot.fetch_packet()
    await _tick(slot)
    assert _wake(slot, a_event)["state"] == "delivered"
    # The repair's review is the only new review; B is neither re-offered
    # nor reviewed, and keeps its evidence and its place.
    review_wakes = _packets(slot, REVIEW_WAKE_PACKET_TYPE)
    assert [f"event={a_event}" in p["body"] for p in review_wakes] == [False, True]
    assert _offered_events(slot) == [b_event]
    assert len(_packets(slot, ADVANCE_REVIEW_PACKET_TYPE)) == 1
    assert _b_queue_place(slot, b_event) == place
    assert slot.create_calls == creates

    # The repaired head passes its checks and lands.
    a_merged = slot.mergeable(SHA_A_REPAIRED)
    outcome = await slot.submit(
        "ENG-21",
        a_event,
        SHA_A_REPAIRED,
        slot.verdict(SHA_A_REPAIRED, branch_for("ENG-21"), 0),
    )
    assert outcome.kind == "merged", outcome
    assert _b_queue_place(slot, b_event) == place
    slot.close_pull(501, merge_sha=a_merged)
    slot.move_origin_main(a_merged, touching=repair_touches)
    slot.mergeable(SHA_B)
    b_merges = len(slot.github.merge_calls)

    await _tick(slot)
    await _tick(slot)

    assert len(slot.create_calls) == len(creates) + 1
    assert slot.create_calls[-1]["head_sha"] == SHA_B
    b_reviews = [
        p
        for p in _packets(slot, REVIEW_WAKE_PACKET_TYPE)
        if f"event={b_event}" in p["body"]
    ]
    verdicts = slot.database.execute(
        "SELECT COUNT(*) FROM submitted_verdicts WHERE event_id = ?", (b_event,)
    ).fetchone()[0]
    if b_fresh:
        # Consumed exactly once: no review wake for B, one verdict, one
        # merge.
        assert b_reviews == []
        assert verdicts == 1
        assert len(slot.github.merge_calls) == b_merges + 1
        assert _wake(slot, b_event)["state"] == "completed"
        assert _journal(slot, "advance_review.evidence_consumed") == [
            (b_event, "merged")
        ]
        assert _journal(slot, "advance_review.evidence_ignored") == []
    else:
        # The repair touched B's file: exactly one ordinary review.
        assert len(b_reviews) == 1
        assert verdicts == 0
        assert len(slot.github.merge_calls) == b_merges
        assert _journal(slot, "advance_review.evidence_consumed") == []
        [(event_id, reason)] = _journal(slot, "advance_review.evidence_ignored")
        assert event_id == b_event
        assert reason.startswith("stale: ") and "src/b.py" in reason
    assert len(slot.github.merge_calls) - len(merges) == 1 + int(b_fresh)
    assert _offered_events(slot) == [b_event]


@pytest.mark.asyncio
async def test_a_completion_observed_twice_consumes_b_exactly_once(
    slot: SeatSlotFlow,
) -> None:
    b_event = await _b_has_advance_evidence(slot)
    review_wakes = _packets(slot, REVIEW_WAKE_PACKET_TYPE)
    merges = len(slot.github.merge_calls)
    creates = len(slot.create_calls)
    slot.mergeable(SHA_B)

    # A's merge is reported, and reported again, before the next tick.
    _a_merges(slot)
    _a_merges(slot)
    await _tick(slot)
    # The daemon restarts and observes A's completion a second time.
    slot.restart()
    _a_merges(slot)
    await _tick(slot)
    await _tick(slot)

    assert len(slot.create_calls) == creates + 1
    assert slot.create_calls[-1]["head_sha"] == SHA_B
    assert len(slot.github.merge_calls) == merges + 1
    assert slot.github.merge_calls[-1]["expected_head_sha"] == SHA_B
    assert _packets(slot, REVIEW_WAKE_PACKET_TYPE) == review_wakes
    assert slot.database.execute(
        "SELECT COUNT(*) FROM submitted_verdicts WHERE event_id = ?", (b_event,)
    ).fetchone()[0] == 1
    assert _wake(slot, b_event)["state"] == "completed"
    assert _journal(slot, "advance_review.evidence_consumed") == [
        (b_event, "merged")
    ]
    assert _journal(slot, "advance_review.evidence_ignored") == []


# == INFRA-584 slice 1: several advance-review offers at once ===============
#
# ``advance_review_offers`` above 1 lets the Reviewer seat hold one offer
# per queued candidate issue, up to the cap, in release order. Every case
# below calls ``MergerTurnService.offer_queued_reviews`` on the real
# service the seat-shaped flow composed (or reaches it through the
# production tick's release walk). Cap 1 is covered by every test above,
# unchanged.

SHA_D = "d5" * 20
SHA_E = "e6" * 20


def _set_cap(harness: SeatSlotFlow, cap: int) -> None:
    """Configure ``demo``'s ``advance_review_offers`` and recompose the
    runtime objects over the same database, the way a daemon restart
    picks up a changed ``projects.yaml``."""

    harness.projects["demo"] = harness.projects["demo"].model_copy(
        update={"advance_review_offers": cap}
    )
    harness._compose()


def _offer_for(harness: SeatSlotFlow, event_id: str) -> dict[str, Any]:
    [packet] = [
        packet
        for packet in _packets(harness, ADVANCE_REVIEW_PACKET_TYPE)
        if f"event={event_id}" in packet["body"]
    ]
    return packet


def _receive(harness: SeatSlotFlow, event_id: str) -> None:
    """The seat's ``packet-fetch`` of exactly ``event_id``'s offer."""

    harness.seat_port.receive(
        REVIEWER_SESSION, str(_offer_for(harness, event_id)["packet_id"])
    )


def _offer_writes(harness: SeatSlotFlow) -> dict[str, Any]:
    return {
        **harness.snapshot("seat_packets", "channel_events", "wake_deliveries"),
        "advance_events": [
            tuple(row)
            for row in harness.database.execute(
                "SELECT * FROM events WHERE event_type LIKE 'advance_review.%' "
                "ORDER BY rowid"
            )
        ],
    }


async def _queue_four(harness: SeatSlotFlow) -> list[str]:
    """B, C, D queued at priority 2; E queued LAST at priority 1."""

    events = []
    for issue_id, sha, files in (
        ("ENG-22", SHA_B, "src/b.py"),
        ("ENG-23", SHA_C, "src/c.py"),
        ("ENG-24", SHA_D, "src/d.py"),
    ):
        emitted = await harness.candidate_submit(issue_id, sha, files=files)
        assert emitted.intake == "queued_open_pull_request", emitted.intake
        harness.queue.reprioritize(issue_id, 2)
        events.append(emitted.event.event_id)
    emitted = await harness.candidate_submit("ENG-25", SHA_E, files="src/e.py")
    assert emitted.intake == "queued_open_pull_request", emitted.intake
    events.append(emitted.event.event_id)
    return events


@pytest.mark.asyncio
async def test_cap_three_offers_three_of_four_in_priority_order(
    slot: SeatSlotFlow,
) -> None:
    _set_cap(slot, 3)
    a_event = await _occupy_with_checks_pending(slot)
    b_event, c_event, d_event, e_event = await _queue_four(slot)
    custody = _custody_of(slot, "ENG-21", a_event)

    offered = slot.turns.offer_queued_reviews("demo")

    # E (priority 1) first although it is the newest, then B and C by
    # age; D waits for a free offer.
    assert _offered_events(slot) == [e_event, b_event, c_event]
    offers = _packets(slot, ADVANCE_REVIEW_PACKET_TYPE)
    assert offered == tuple(packet["dispatch_key"] for packet in offers)
    assert [(p["subject_ref"], p["state"]) for p in offers] == [
        (advance_review_subject("demo", "ENG-25"), "published"),
        (advance_review_subject("demo", "ENG-22"), "published"),
        (advance_review_subject("demo", "ENG-23"), "published"),
    ]
    # Every candidate stays queued in its place, holds no slot and has
    # no receipt; A's custody is untouched.
    for event_id in (b_event, c_event, d_event, e_event):
        wake = _wake(slot, event_id)
        assert (wake["state"], wake["dispatch_key"]) == ("pending", None)
    assert _custody_of(slot, "ENG-21", a_event) == custody
    assert slot.open_numbers() == [501]

    # Evidence recorded for one offered candidate frees one offer: D.
    _receive(slot, b_event)
    recorded = await slot.advance_review("ENG-22", b_event, SHA_B)
    assert recorded.kind == ADVANCE_EVIDENCE_RECORDED
    assert slot.turns.offer_queued_reviews("demo") == (
        _offer_for(slot, d_event)["dispatch_key"],
    )
    assert _offered_events(slot) == [e_event, b_event, c_event, d_event]


@pytest.mark.asyncio
async def test_the_release_walk_offers_up_to_the_cap(slot: SeatSlotFlow) -> None:
    _set_cap(slot, 3)
    await _occupy_with_checks_pending(slot)
    b_event, c_event, _d_event, e_event = await _queue_four(slot)

    await _tick(slot)

    assert _offered_events(slot) == [e_event, b_event, c_event]


@pytest.mark.asyncio
async def test_a_repeated_offer_call_writes_nothing(slot: SeatSlotFlow) -> None:
    _set_cap(slot, 3)
    await _occupy_with_checks_pending(slot)
    await _queue_four(slot)
    assert len(slot.turns.offer_queued_reviews("demo")) == 3
    before = _offer_writes(slot)

    assert slot.turns.offer_queued_reviews("demo") == ()
    await _tick(slot)
    assert slot.turns.offer_queued_reviews("demo") == ()

    assert _offer_writes(slot) == before

    # Fetched offers are still live: fetching changes no count.
    for packet in _packets(slot, ADVANCE_REVIEW_PACKET_TYPE):
        slot.seat_port.receive(REVIEWER_SESSION, str(packet["packet_id"]))
    fetched = _offer_writes(slot)
    assert slot.turns.offer_queued_reviews("demo") == ()
    assert _offer_writes(slot) == fetched


@pytest.mark.asyncio
async def test_a_resubmission_supersedes_only_its_own_unfetched_offer(
    slot: SeatSlotFlow,
) -> None:
    _set_cap(slot, 3)
    await _occupy_with_checks_pending(slot)
    b_event = await _queue(slot, "ENG-22", SHA_B)
    c_event = await _queue(slot, "ENG-23", SHA_C)
    slot.turns.offer_queued_reviews("demo")
    stale = _offer_for(slot, b_event)
    c_offer = _offer_for(slot, c_event)

    slot.git.ancestor[(SHA_B, SHA_B_CORRECTED)] = True
    corrected = await slot.candidate_submit("ENG-22", SHA_B_CORRECTED)
    new_event = corrected.event.event_id

    assert len(slot.turns.offer_queued_reviews("demo")) == 1

    states = {
        packet["packet_id"]: packet["state"]
        for packet in _packets(slot, ADVANCE_REVIEW_PACKET_TYPE)
    }
    fresh = _offer_for(slot, new_event)
    assert states == {
        stale["packet_id"]: "superseded",
        c_offer["packet_id"]: "published",
        fresh["packet_id"]: "published",
    }
    assert fresh["subject_ref"] == advance_review_subject("demo", "ENG-22")
    assert f"--candidate-sha {SHA_B_CORRECTED}" in fresh["body"]
    assert _offered_events(slot) == [b_event, c_event, new_event]


@pytest.mark.asyncio
async def test_a_fetched_stale_offer_is_ignored_at_consume(
    slot: SeatSlotFlow,
) -> None:
    _set_cap(slot, 3)
    await _occupy_with_checks_pending(slot)
    emitted = await slot.candidate_submit("ENG-22", SHA_B, files="src/b.py")
    b_event = emitted.event.event_id
    slot.turns.offer_queued_reviews("demo")
    _receive(slot, b_event)
    recorded = await slot.advance_review("ENG-22", b_event, SHA_B)
    assert recorded.kind == ADVANCE_EVIDENCE_RECORDED
    review_wakes = len(_packets(slot, REVIEW_WAKE_PACKET_TYPE))
    merges = list(slot.github.merge_calls)

    slot.git.ancestor[(SHA_B, SHA_B_CORRECTED)] = True
    corrected = await slot.candidate_submit(
        "ENG-22", SHA_B_CORRECTED, files="src/b.py"
    )
    new_event = corrected.event.event_id
    _a_merges(slot)
    await _tick(slot)
    await _tick(slot)

    # The fetched offer and its evidence name the earlier event: the new
    # head is reviewed the ordinary way and nothing merges on them.
    wake = _wake(slot, new_event)
    reviews = _packets(slot, REVIEW_WAKE_PACKET_TYPE)
    assert len(reviews) == review_wakes + 1
    assert reviews[-1]["dispatch_key"] == wake["dispatch_key"]
    assert slot.github.merge_calls == merges
    assert _journal(slot, "advance_review.evidence_consumed") == []
    assert _journal(slot, "advance_review.evidence_ignored") == [
        (new_event, "candidate_moved: evidence names an earlier sha")
    ]


@pytest.mark.asyncio
async def test_offered_candidates_are_each_consumed_and_a_correction_stays_apart(
    slot: SeatSlotFlow,
) -> None:
    _set_cap(slot, 3)
    await _occupy_with_checks_pending(slot)
    events = {}
    for issue_id, sha, files in (
        ("ENG-22", SHA_B, "src/b.py"),
        ("ENG-23", SHA_C, "src/c.py"),
        ("ENG-24", SHA_D, "src/d.py"),
    ):
        emitted = await slot.candidate_submit(issue_id, sha, files=files)
        events[issue_id] = emitted.event.event_id
    assert len(slot.turns.offer_queued_reviews("demo")) == 3
    for event_id in events.values():
        _receive(slot, event_id)
    for issue_id, sha in (("ENG-22", SHA_B), ("ENG-23", SHA_C)):
        recorded = await slot.advance_review(issue_id, events[issue_id], sha)
        assert recorded.kind == ADVANCE_EVIDENCE_RECORDED
    channel = slot.merger.read_channel("demo")
    assert channel is not None
    corrections = await slot.turns.advance_review(
        "demo",
        issue_id="ENG-24",
        event_id=events["ENG-24"],
        candidate_sha=SHA_D,
        reviewed_thread_id=channel.thread_id,
        reviewed_generation=channel.generation,
        verdict_json=slot.verdict(SHA_D, branch_for("ENG-24"), 0, defect=True),
    )
    assert corrections.kind == ADVANCE_CORRECTIONS_RETURNED
    d_review = slot.database.execute(
        "SELECT state FROM reviews WHERE issue_id = 'ENG-24'"
    ).fetchone()
    assert d_review["state"] == "corrections_required"
    # B and C keep their place and their evidence.
    for issue_id in ("ENG-22", "ENG-23"):
        assert _wake(slot, events[issue_id])["state"] == "pending"
    review_wakes = _packets(slot, REVIEW_WAKE_PACKET_TYPE)

    # A merges: B is released on its offer and its evidence consumed.
    _a_merges(slot)
    slot.mergeable(SHA_B)
    await _tick(slot)
    assert _wake(slot, events["ENG-22"])["state"] == "completed"
    assert _wake(slot, events["ENG-22"])["dispatch_key"] == (
        _offer_for(slot, events["ENG-22"])["dispatch_key"]
    )

    # B merges: C is released on its own offer the same way.
    b_merged = merge_sha_for(SHA_B)
    slot.close_pull(502, merge_sha=b_merged)
    slot.move_origin_main(b_merged, touching="src/b.py")
    slot.mergeable(SHA_C)
    await _tick(slot)
    await _tick(slot)

    c_wake = _wake(slot, events["ENG-23"])
    assert c_wake["state"] == "completed"
    assert c_wake["dispatch_key"] == _offer_for(slot, events["ENG-23"])["dispatch_key"]
    assert [call["expected_head_sha"] for call in slot.github.merge_calls][-2:] == [
        SHA_B,
        SHA_C,
    ]
    # No second review wake for either, and D never reached the slot.
    assert _packets(slot, REVIEW_WAKE_PACKET_TYPE) == review_wakes
    assert _journal(slot, "advance_review.evidence_consumed") == [
        (events["ENG-22"], "merged"),
        (events["ENG-23"], "merged"),
    ]
    assert _journal(slot, "advance_review.evidence_ignored") == []
    assert not any(
        call["head_sha"] == SHA_D for call in slot.create_calls
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("cap", "expected"), [(1, 0), (3, 2)])
async def test_offers_go_out_while_the_holder_packet_is_unfetched(
    slot: SeatSlotFlow, cap: int, expected: int
) -> None:
    """The live pr2-reboot shape: A's review wake is published and not
    yet fetched, so A is the seat's ``pending`` dispatch holder. Two
    production ticks: at cap 1 the Reviewer is not free, so nothing is
    offered; at cap 3, B and C are offered and A never is."""

    _set_cap(slot, cap)
    slot.bind_worker()
    await slot.bind_channel()
    first = await slot.candidate_submit("ENG-21", SHA_A)
    assert first.intake == "clear"
    a_event = first.event.event_id
    [review] = _packets(slot, REVIEW_WAKE_PACKET_TYPE)
    assert review["state"] == "published"
    assert _wake(slot, a_event)["state"] == "pending"
    b_event = await _queue(slot, "ENG-22", SHA_B)
    c_event = await _queue(slot, "ENG-23", SHA_C)

    await _tick(slot)
    await _tick(slot)

    assert _offered_events(slot) == [b_event, c_event][:expected]
    assert all(
        f"event={a_event}" not in packet["body"]
        for packet in _packets(slot, ADVANCE_REVIEW_PACKET_TYPE)
    )
    assert _wake(slot, a_event)["dispatch_key"] == review["dispatch_key"]
    assert [p["state"] for p in _packets(slot, REVIEW_WAKE_PACKET_TYPE)] == [
        "published"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("cap", "expected"), [(1, 0), (3, 2)])
async def test_offers_go_out_while_a_wake_is_outstanding_only_above_cap_one(
    slot: SeatSlotFlow, cap: int, expected: int
) -> None:
    """A's review wake is fetched and ``delivered`` (the Reviewer is
    reviewing A); B and C are queued. Two production ticks offer B then
    C at cap 3 and nothing at cap 1; A's wake is untouched."""

    _set_cap(slot, cap)
    slot.bind_worker()
    await slot.bind_channel()
    first = await slot.candidate_submit("ENG-21", SHA_A)
    a_event = first.event.event_id
    slot.fetch_packet()
    await _tick(slot)
    assert _wake(slot, a_event)["state"] == "delivered"
    b_event = await _queue(slot, "ENG-22", SHA_B)
    c_event = await _queue(slot, "ENG-23", SHA_C)
    a_before = _wake(slot, a_event)

    await _tick(slot)
    await _tick(slot)

    assert _offered_events(slot) == [b_event, c_event][:expected]
    assert _wake(slot, a_event) == a_before
    for event_id in (b_event, c_event):
        assert _wake(slot, event_id)["state"] == "pending"


@pytest.mark.asyncio
async def test_a_stale_received_offer_frees_its_place_for_a_fresh_candidate(
    slot: SeatSlotFlow,
) -> None:
    """A fetched offer whose candidate went stale can no longer be
    answered (``advance-review`` refuses it), so it must not hold the
    cap: the next candidate is offered in its place."""

    _set_cap(slot, 2)
    await _occupy_with_checks_pending(slot)
    b_event = await _queue(slot, "ENG-22", SHA_B)
    c_event = (
        await slot.candidate_submit("ENG-23", SHA_C, files="src/c.py")
    ).event.event_id
    d_event = (
        await slot.candidate_submit("ENG-24", SHA_D, files="src/d.py")
    ).event.event_id
    assert len(slot.turns.offer_queued_reviews("demo")) == 2
    assert _offered_events(slot) == [b_event, c_event]
    _receive(slot, b_event)
    # origin/main moves under B's file before the Reviewer answers.
    slot.move_origin_main("d4" * 20, touching="src/app.py")
    with pytest.raises(SubmissionRejected, match="stale on arrival"):
        await slot.advance_review("ENG-22", b_event, SHA_B)

    assert slot.turns.offer_queued_reviews("demo") == (
        _offer_for(slot, d_event)["dispatch_key"],
    )

    assert _offered_events(slot) == [b_event, c_event, d_event]
    [(skipped, reason)] = _journal(slot, "advance_review.offer_skipped")
    assert skipped == b_event and "src/app.py" in reason
    assert _wake(slot, b_event)["state"] == "pending"
    # A repeated call writes nothing: C and D fill the cap.
    before = _offer_writes(slot)
    assert slot.turns.offer_queued_reviews("demo") == ()
    assert _offer_writes(slot) == before


@pytest.mark.asyncio
async def test_a_resubmitted_issue_unoffered_successor_still_retires_its_offer(
    slot: SeatSlotFlow,
) -> None:
    """The resubmission is not offered in the same call (the cap is
    full with older candidates), so its issue-scoped subject cannot
    supersede the predecessor's unfetched offer; the walk retires it
    directly, and the seat never holds more than the cap."""

    _set_cap(slot, 2)
    await _occupy_with_checks_pending(slot)
    b_event = await _queue(slot, "ENG-22", SHA_B)
    c_event = await _queue(slot, "ENG-23", SHA_C)
    slot.turns.offer_queued_reviews("demo")
    stale = _offer_for(slot, b_event)
    d_event = (
        await slot.candidate_submit("ENG-24", SHA_D, files="src/d.py")
    ).event.event_id
    slot.git.ancestor[(SHA_B, SHA_B_CORRECTED)] = True
    corrected = await slot.candidate_submit("ENG-22", SHA_B_CORRECTED)
    new_event = corrected.event.event_id

    assert slot.turns.offer_queued_reviews("demo") == (
        _offer_for(slot, d_event)["dispatch_key"],
    )

    states = {
        packet["packet_id"]: packet["state"]
        for packet in _packets(slot, ADVANCE_REVIEW_PACKET_TYPE)
    }
    assert states == {
        stale["packet_id"]: "superseded",
        _offer_for(slot, c_event)["packet_id"]: "published",
        _offer_for(slot, d_event)["packet_id"]: "published",
    }
    assert new_event not in _offered_events(slot)
    before = _offer_writes(slot)
    assert slot.turns.offer_queued_reviews("demo") == ()
    assert _offer_writes(slot) == before


# == INFRA-584 correction f9db3348: the one offer walk, every cap ===========

SHA_C_CORRECTED = "c8" * 20
ROTATED_CELL = "cell-reviewer-9b2c"
ROTATED_SESSION = "5e5510a1-0000-4000-8000-00000000beef"


def _channel_state(harness: SeatSlotFlow, packet_id: str) -> str:
    """The offer packet's own ``HARNESS_PACKET_READY`` delivery state."""

    row = harness.database.execute(
        "SELECT state FROM channel_events WHERE kind = ? AND packet_id = ?",
        (PACKET_READY, packet_id),
    ).fetchone()
    assert row is not None
    return str(row["state"])


def _offers_for(harness: SeatSlotFlow, event_id: str) -> list[dict[str, Any]]:
    return [
        packet
        for packet in _packets(harness, ADVANCE_REVIEW_PACKET_TYPE)
        if f"event={event_id}" in packet["body"]
    ]


def _whole_database(harness: SeatSlotFlow) -> dict[str, list[tuple[Any, ...]]]:
    """Every row of every table: a write anywhere shows up here."""

    tables = [
        str(row["name"])
        for row in harness.database.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    ]
    return {
        table: sorted(
            (
                tuple(row)
                for row in harness.database.execute(f'SELECT * FROM "{table}"')
            ),
            key=repr,
        )
        for table in tables
    }


def _integration_fetches(harness: SeatSlotFlow) -> int:
    fetch = ("fetch", "--", "origin", "main")
    return sum(1 for call in harness.origin.calls if call[1:] == fetch)


async def _submit(harness: SeatSlotFlow, issue_id: str, sha: str, files: str) -> str:
    emitted = await harness.candidate_submit(issue_id, sha, files=files)
    assert emitted.intake == "queued_open_pull_request", emitted.intake
    return emitted.event.event_id


def _withdraw(harness: SeatSlotFlow, event_id: str) -> None:
    """The exact wake write ``CandidateWithdrawal`` makes for a queued
    candidate (``candidate_withdrawal`` CAS: ``pending`` -> ``rejected``)."""

    with harness.database.transaction() as connection:
        cursor = connection.execute(
            "UPDATE wake_deliveries SET state = 'rejected', "
            "claim_token = NULL, claim_expires_at = NULL, updated_at = ? "
            "WHERE project_key = 'demo' AND event_id = ? AND state = 'pending' "
            "AND attempts = 0 AND thread_id IS NULL AND generation IS NULL "
            "AND claim_token IS NULL",
            ("2026-09-28T12:00:00+00:00", event_id),
        )
        assert cursor.rowcount == 1


def _graph_block(harness: SeatSlotFlow, issue_id: str) -> None:
    """The admitted issue is terminal: ``review_readiness`` refuses it
    (``ISSUE_TERMINAL``) and the release walk steps over its wake."""

    with harness.database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'done' WHERE issue_id = ?",
            (issue_id,),
        )


def _coordinator_hold(harness: SeatSlotFlow, issue_id: str, event_id: str) -> None:
    """A pending merger coordinator action on exactly ``event_id``, filed
    through the production helper against the project's development
    cell."""

    if active_development_cell(harness.database, "demo") is None:
        with harness.database.transaction() as connection:
            connection.execute(
                "INSERT INTO project_cells(cell_id, project_key, state, "
                "profile_alias, session_id, lane_role, created_at, updated_at) "
                "VALUES ('cell-dev-41c2', 'demo', 'active', 'max-b', "
                "'44444444-4444-4444-8444-444444444444', 'development', ?, ?)",
                ("2026-09-28T12:00:00+00:00", "2026-09-28T12:00:00+00:00"),
            )
    channel = harness.merger.read_channel("demo")
    assert channel is not None
    events = EventStore(harness.database)
    result = request_merger_coordinator_action(
        harness.database,
        decisions=OperatorDecisions(harness.database),
        inbox_wakes=LeadTerminalWakes(database=harness.database, events=events),
        events=events,
        project_key="demo",
        issue_id=issue_id,
        event_id=event_id,
        reason="manifest_invalid",
        detail="manifest failed to validate",
        thread_id=channel.thread_id,
        generation=channel.generation,
    )
    assert result.created is True


# -- packet 1: the walk runs from the driver at every cap --------------------


@pytest.mark.asyncio
async def test_the_driver_step_reports_the_offers_it_made(slot: SeatSlotFlow) -> None:
    from hermes_orchestrator.merger_session import SeatReviewDriver, SeatTickOutcome

    _set_cap(slot, 3)
    await _occupy_with_checks_pending(slot)
    b_event = await _queue(slot, "ENG-22", SHA_B)
    c_event = await _queue(slot, "ENG-23", SHA_C)
    driver = SeatReviewDriver(slot.flow(), ("demo",), seat_ref_for=lambda _p: None)

    outcome = await driver._advance_offers_step("demo", frozenset())

    keys = [_offer_for(slot, event)["dispatch_key"] for event in (b_event, c_event)]
    assert outcome == SeatTickOutcome(
        "demo", "offered", "advance_review:" + ",".join(keys)
    )
    # Paused, or pause state unreadable: zero writes.
    d_event = await _queue(slot, "ENG-24", SHA_D)
    before = _whole_database(slot)
    assert await driver._advance_offers_step("demo", frozenset({"demo"})) is None
    assert await driver._advance_offers_step("demo", None) is None
    assert _whole_database(slot) == before
    assert d_event not in _offered_events(slot)


# -- packet 2: a live offer never outlives its candidate --------------------


@pytest.mark.asyncio
async def test_a_released_candidate_s_unfetched_offer_is_retired(
    slot: SeatSlotFlow,
) -> None:
    _set_cap(slot, 3)
    await _occupy_with_checks_pending(slot)
    b_event = await _submit(slot, "ENG-22", SHA_B, "src/b.py")
    c_event = await _submit(slot, "ENG-23", SHA_C, "src/c.py")
    await _tick(slot)
    assert _offered_events(slot) == [b_event, c_event]
    b_offer = _offer_for(slot, b_event)
    c_offer = _offer_for(slot, c_event)
    c_channel = _channel_state(slot, c_offer["packet_id"])
    assert _channel_state(slot, b_offer["packet_id"]) == c_channel != "superseded"

    _a_merges(slot)
    await _tick(slot)
    await _tick(slot)

    # B is released the ordinary way: its review wake is out.
    wake = _wake(slot, b_event)
    review = _packets(slot, REVIEW_WAKE_PACKET_TYPE)[-1]
    assert (review["dispatch_key"], review["state"]) == (
        wake["dispatch_key"],
        "published",
    )
    # Its unfetched offer and channel event are retired; C's stays live.
    assert _offer_for(slot, b_event)["state"] == "superseded"
    assert _channel_state(slot, b_offer["packet_id"]) == "superseded"
    assert _offer_for(slot, c_event)["state"] == "published"
    assert _channel_state(slot, c_offer["packet_id"]) == c_channel
    assert _offered_events(slot) == [b_event, c_event]


@pytest.mark.asyncio
async def test_a_withdrawn_candidate_s_offer_leaves_the_watchdog(
    slot: SeatSlotFlow,
) -> None:
    _set_cap(slot, 3)
    await _occupy_with_checks_pending(slot)
    b_event = await _queue(slot, "ENG-22", SHA_B)
    c_event = await _queue(slot, "ENG-23", SHA_C)
    await _tick(slot)
    b_offer = _offer_for(slot, b_event)
    c_offer = _offer_for(slot, c_event)
    # The transport publishes both offers' channel events.
    with slot.database.transaction() as connection:
        connection.execute(
            "UPDATE channel_events SET state = 'published', published_at = ? "
            "WHERE kind = ? AND packet_id IN (?, ?)",
            (
                "2026-09-28T12:00:00+00:00",
                PACKET_READY,
                b_offer["packet_id"],
                c_offer["packet_id"],
            ),
        )

    def outstanding() -> set[str]:
        return {
            str(row["packet_id"])
            for row in slot.database.execute(_OUTSTANDING_DELIVERIES_SQL).fetchall()
        }

    assert {b_offer["packet_id"], c_offer["packet_id"]} <= outstanding()

    _withdraw(slot, b_event)
    await _tick(slot)

    assert _offer_for(slot, b_event)["state"] == "superseded"
    assert _channel_state(slot, b_offer["packet_id"]) == "superseded"
    assert b_offer["packet_id"] not in outstanding()
    assert _offer_for(slot, c_event)["state"] == "published"
    assert _channel_state(slot, c_offer["packet_id"]) == "published"
    assert c_offer["packet_id"] in outstanding()


@pytest.mark.asyncio
async def test_lowering_the_cap_still_retires_a_resubmitted_issue_scoped_offer(
    slot: SeatSlotFlow,
) -> None:
    _set_cap(slot, 3)
    await _occupy_with_checks_pending(slot)
    b_event = await _queue(slot, "ENG-22", SHA_B)
    await _tick(slot)
    stale = _offer_for(slot, b_event)
    assert stale["subject_ref"] == advance_review_subject("demo", "ENG-22")

    _set_cap(slot, 1)
    slot.git.ancestor[(SHA_B, SHA_B_CORRECTED)] = True
    corrected = await slot.candidate_submit("ENG-22", SHA_B_CORRECTED)
    new_event = corrected.event.event_id
    await _tick(slot)

    # The project-scoped cap-1 subject could never supersede the
    # issue-scoped offer; the walk retires it by exact key.
    assert _offer_for(slot, b_event)["state"] == "superseded"
    assert _channel_state(slot, stale["packet_id"]) == "superseded"
    fresh = _offer_for(slot, new_event)
    assert fresh["state"] == "published"
    assert fresh["subject_ref"] == advance_review_subject("demo")
    assert _offered_events(slot) == [b_event, new_event]


# -- packet 3: the walk steps over what the release walk steps over ---------


@pytest.mark.asyncio
async def test_held_candidates_ahead_in_the_queue_are_never_offered(
    slot: SeatSlotFlow,
) -> None:
    """X (graph-blocked) and Y (held by a coordinator action) are first
    in release order at priority 1; B and C follow at priority 2. At cap
    2 only B and C are offered, in order, and nothing is journaled for X
    or Y (a hold is transient, not a refusal)."""

    _set_cap(slot, 2)
    await _occupy_with_checks_pending(slot)
    b_event = await _queue(slot, "ENG-22", SHA_B)
    c_event = await _queue(slot, "ENG-23", SHA_C)
    for issue_id in ("ENG-22", "ENG-23"):
        slot.queue.reprioritize(issue_id, 2)
    x_event = await _queue(slot, "ENG-26", "e7" * 20)
    y_event = await _queue(slot, "ENG-27", "f8" * 20)
    _graph_block(slot, "ENG-26")
    _coordinator_hold(slot, "ENG-27", y_event)
    assert [
        event.event_id
        for event in pending_wakes_in_release_order(slot.database, "demo")
    ] == [x_event, y_event, b_event, c_event]

    await _tick(slot)
    await _tick(slot)

    assert _offered_events(slot) == [b_event, c_event]
    assert _offers_for(slot, x_event) == _offers_for(slot, y_event) == []
    assert _journal(slot, "advance_review.offer_skipped") == []


@pytest.mark.asyncio
async def test_a_candidate_beyond_the_release_walk_limit_is_never_offered(
    slot: SeatSlotFlow,
) -> None:
    _set_cap(slot, 2)
    await _occupy_with_checks_pending(slot)
    held = []
    for index in range(RELEASE_WALK_LIMIT):
        issue_id = f"ENG-{30 + index}"
        held.append(await _queue(slot, issue_id, f"{30 + index}" * 20))
        _graph_block(slot, issue_id)
    deep = await _queue(slot, "ENG-40", "40" * 20)
    before = _whole_database(slot)

    assert slot.turns.offer_queued_reviews("demo") == ()

    assert _whole_database(slot) == before
    # One reachable candidate leaves the queue: the deep one is reachable.
    _withdraw(slot, held[0])
    assert slot.turns.offer_queued_reviews("demo") == (
        _offer_for(slot, deep)["dispatch_key"],
    )


# -- packet 5: one integration fetch per pass; a failed one writes nothing --


@pytest.mark.asyncio
async def test_one_pass_fetches_the_integration_branch_once(
    slot: SeatSlotFlow,
) -> None:
    _set_cap(slot, 3)
    await _occupy_with_checks_pending(slot)
    await _queue_four(slot)
    slot.origin.calls.clear()

    assert len(slot.turns.offer_queued_reviews("demo")) == 3
    assert _integration_fetches(slot) == 1

    slot.origin.calls.clear()
    assert slot.turns.offer_queued_reviews("demo") == ()
    assert _integration_fetches(slot) == 1


@pytest.mark.asyncio
async def test_a_failed_fetch_journals_nothing_and_the_next_pass_retries(
    slot: SeatSlotFlow,
) -> None:
    _set_cap(slot, 3)
    await _occupy_with_checks_pending(slot)
    b_event = await _queue(slot, "ENG-22", SHA_B)
    c_event = await _submit(slot, "ENG-23", SHA_C, "src/c.py")
    fetch = ("fetch", "--", "origin", "main")
    response = slot.origin.responses.pop(fetch)
    before = _whole_database(slot)

    assert slot.turns.offer_queued_reviews("demo") == ()
    assert slot.turns.offer_queued_reviews("demo") == ()

    assert _whole_database(slot) == before
    assert _journal(slot, "advance_review.offer_skipped") == []

    slot.origin.responses[fetch] = response
    slot.move_origin_main("d4" * 20, touching="src/app.py")
    assert slot.turns.offer_queued_reviews("demo") == (
        _offer_for(slot, c_event)["dispatch_key"],
    )
    [(skipped, reason)] = _journal(slot, "advance_review.offer_skipped")
    assert skipped == b_event and "src/app.py" in reason
    assert "fetch" not in reason


# -- packet 6: replay, malformed rows, rotation, cap changes ----------------


@pytest.mark.asyncio
async def test_repeated_passes_write_nothing_with_refused_and_resubmitted_present(
    slot: SeatSlotFlow,
) -> None:
    _set_cap(slot, 3)
    await _occupy_with_checks_pending(slot)
    b_event = await _queue(slot, "ENG-22", SHA_B)
    c_event = await _submit(slot, "ENG-23", SHA_C, "src/c.py")
    d_event = await _submit(slot, "ENG-24", SHA_D, "src/d.py")
    assert len(slot.turns.offer_queued_reviews("demo")) == 3
    b_offer, c_offer = _offer_for(slot, b_event), _offer_for(slot, c_event)
    slot.git.ancestor[(SHA_C, SHA_C_CORRECTED)] = True
    corrected = await slot.candidate_submit("ENG-23", SHA_C_CORRECTED, files="src/c.py")
    c2_event = corrected.event.event_id
    slot.move_origin_main("d4" * 20, touching="src/app.py")

    assert slot.turns.offer_queued_reviews("demo") == (
        _offer_for(slot, c2_event)["dispatch_key"],
    )
    for retired in (b_offer, c_offer):
        assert _offers_for(slot, b_event if retired is b_offer else c_event) == [
            {**retired, "state": "superseded"}
        ]
        assert _channel_state(slot, retired["packet_id"]) == "superseded"
    assert _offer_for(slot, d_event)["state"] == "published"
    before = _whole_database(slot)

    for _ in range(3):
        assert slot.turns.offer_queued_reviews("demo") == ()

    assert _whole_database(slot) == before


@pytest.mark.asyncio
async def test_a_malformed_pending_wake_is_skipped_and_the_rest_are_offered(
    slot: SeatSlotFlow,
) -> None:
    _set_cap(slot, 3)
    await _occupy_with_checks_pending(slot)
    b_event = await _queue(slot, "ENG-22", SHA_B)
    c_event = await _queue(slot, "ENG-23", SHA_C)
    d_event = await _queue(slot, "ENG-24", SHA_D)
    with slot.database.transaction() as connection:
        connection.execute(
            "UPDATE wake_deliveries SET candidate_sha = 'not-a-sha' "
            "WHERE event_id = ?",
            (b_event,),
        )

    assert len(slot.turns.offer_queued_reviews("demo")) == 2

    assert _offered_events(slot) == [c_event, d_event]
    assert _offers_for(slot, b_event) == []


@pytest.mark.asyncio
async def test_a_seat_rotation_retires_old_offers_and_offers_anew(
    slot: SeatSlotFlow,
) -> None:
    _set_cap(slot, 3)
    await _occupy_with_checks_pending(slot)
    b_event = await _queue(slot, "ENG-22", SHA_B)
    c_event = await _queue(slot, "ENG-23", SHA_C)
    await _tick(slot)
    old = {event: _offer_for(slot, event) for event in (b_event, c_event)}
    channel = slot.merger.read_channel("demo")
    assert channel is not None
    slot.bind_worker(cell_id=ROTATED_CELL, generation=1, session_id=ROTATED_SESSION)
    rotated = slot.merger.rotate_seat(
        "demo",
        expected_thread_id=channel.thread_id,
        expected_generation=channel.generation,
        seat_ref=SeatRef(
            "claude-code", "demo", "merger", ROTATED_CELL, 1, ROTATED_SESSION
        ),
    )

    await _tick(slot)

    for event_id, packet in old.items():
        offers = _offers_for(slot, event_id)
        assert [(p["packet_id"], p["state"]) for p in offers] == [
            (packet["packet_id"], "superseded"),
            (offers[1]["packet_id"], "published"),
        ]
        assert _channel_state(slot, packet["packet_id"]) == "superseded"
        assert offers[1]["dispatch_key"] != packet["dispatch_key"]
        assert offers[1]["dispatch_key"] == slot.delivery._advance_offer(
            "demo",
            next(
                event
                for event in pending_wakes_in_release_order(slot.database, "demo")
                if event.event_id == event_id
            ),
            thread_id=rotated.thread_id,
            generation=rotated.generation,
        )[1]
    new_sessions = {
        str(row["session_id"])
        for row in slot.database.execute(
            "SELECT session_id FROM seat_packets WHERE packet_type = ? "
            "AND state = 'published'",
            (ADVANCE_REVIEW_PACKET_TYPE,),
        )
    }
    assert new_sessions == {ROTATED_SESSION}


@pytest.mark.asyncio
async def test_cap_one_to_three_to_one(slot: SeatSlotFlow) -> None:
    """Raising the cap offers more at once; lowering it leaves the live
    offers alive (operator decision 22) and offers nothing new until
    they are answered; the next offer is project-scoped again."""

    _set_cap(slot, 1)
    await _occupy_with_checks_pending(slot)
    b_event = await _queue(slot, "ENG-22", SHA_B)
    c_event = await _submit(slot, "ENG-23", SHA_C, "src/c.py")
    d_event = await _submit(slot, "ENG-24", SHA_D, "src/d.py")
    await _tick(slot)
    assert _offered_events(slot) == [b_event]
    assert _offer_for(slot, b_event)["subject_ref"] == advance_review_subject("demo")

    _set_cap(slot, 3)
    await _tick(slot)
    assert _offered_events(slot) == [b_event, c_event, d_event]
    assert [p["subject_ref"] for p in _packets(slot, ADVANCE_REVIEW_PACKET_TYPE)] == [
        advance_review_subject("demo"),
        advance_review_subject("demo", "ENG-23"),
        advance_review_subject("demo", "ENG-24"),
    ]

    _set_cap(slot, 1)
    before = _offer_writes(slot)
    await _tick(slot)
    assert _offer_writes(slot) == before
    assert {p["state"] for p in _packets(slot, ADVANCE_REVIEW_PACKET_TYPE)} == {
        "published"
    }

    for issue_id, event_id, sha in (
        ("ENG-22", b_event, SHA_B),
        ("ENG-23", c_event, SHA_C),
        ("ENG-24", d_event, SHA_D),
    ):
        _receive(slot, event_id)
        recorded = await slot.advance_review(issue_id, event_id, sha)
        assert recorded.kind == ADVANCE_EVIDENCE_RECORDED
    e_event = await _submit(slot, "ENG-25", SHA_E, "src/e.py")
    await _tick(slot)
    assert _offered_events(slot) == [b_event, c_event, d_event, e_event]
    assert _offer_for(slot, e_event)["subject_ref"] == advance_review_subject("demo")


# -- review-context over the walk's own packets ------------------------------


@pytest.mark.asyncio
async def test_review_context_lists_the_walk_s_offers_in_release_order(
    slot: SeatSlotFlow,
) -> None:
    """Production-shaped data with distinct identities: the offer walk's
    own packets, fetched by the seat, then one refused (stale), one
    resubmitted and one withdrawn. ``review-context`` lists only the
    offers the seat can still answer, in release order, each with its
    own event, issue and candidate sha."""

    from tests.test_cli import invoke

    _set_cap(slot, 3)
    await _occupy_with_checks_pending(slot)
    b_event = await _queue(slot, "ENG-22", SHA_B)
    c_event = await _submit(slot, "ENG-23", SHA_C, "src/c.py")
    d_event = await _submit(slot, "ENG-24", SHA_D, "src/d.py")
    e_event = await _submit(slot, "ENG-25", SHA_E, "src/e.py")
    slot.queue.reprioritize("ENG-22", 2)
    slot.queue.reprioritize("ENG-23", 2)
    slot.queue.reprioritize("ENG-24", 2)
    await _tick(slot)
    # E (priority 1) first, then B and C by age.
    assert _offered_events(slot) == [e_event, b_event, c_event]
    for event_id in (e_event, b_event, c_event):
        _receive(slot, event_id)

    def listed() -> list[tuple[Any, ...]]:
        result = invoke(
            [
                "--state-dir",
                str(slot.root),
                "review-context",
                "--session",
                REVIEWER_SESSION,
                "--json",
            ]
        )
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        packets = payload["packets"]
        assert payload["pending_packet"] == next(
            (p["packet_id"] for p in packets if p["state"] == "published"), None
        )
        return [
            (p["packet_type"], p["state"], p["event"], p["issue"], p["candidate_sha"])
            for p in packets
        ]

    assert listed() == [
        ("advance_review", "received", e_event, "ENG-25", SHA_E),
        ("advance_review", "received", b_event, "ENG-22", SHA_B),
        ("advance_review", "received", c_event, "ENG-23", SHA_C),
    ]

    # B goes stale (refused, journaled by the walk); C is resubmitted;
    # E is withdrawn. D takes a free place.
    slot.move_origin_main("d4" * 20, touching="src/app.py")
    slot.git.ancestor[(SHA_C, SHA_C_CORRECTED)] = True
    corrected = await slot.candidate_submit("ENG-23", SHA_C_CORRECTED, files="src/c.py")
    c2_event = corrected.event.event_id
    slot.queue.reprioritize("ENG-23", 2)
    _withdraw(slot, e_event)
    await _tick(slot)

    assert [reason[0] for reason in _journal(slot, "advance_review.offer_skipped")] == [
        b_event
    ]
    # D (priority 2, older) before C's resubmission (priority 2, newer):
    # the release order. Nothing for B, C's first sha or E.
    assert [
        event.event_id
        for event in pending_wakes_in_release_order(slot.database, "demo")
    ] == [b_event, d_event, c2_event]
    assert listed() == [
        ("advance_review", "published", d_event, "ENG-24", SHA_D),
        ("advance_review", "published", c2_event, "ENG-23", SHA_C_CORRECTED),
    ]


def test_the_offer_cap_defaults_to_one_and_is_bounded_at_eight(
    slot: SeatSlotFlow,
) -> None:
    """Operator decisions 20/21: the default stays 1; the bound is 8 (the
    observed queue of six, under ``RELEASE_WALK_LIMIT``)."""

    from pydantic import ValidationError

    project = slot.projects["demo"]
    fields = project.model_dump()
    fields.pop("advance_review_offers", None)
    config = type(project)
    assert config.model_validate(fields).advance_review_offers == 1
    assert config.model_validate({**fields, "advance_review_offers": 8})
    assert RELEASE_WALK_LIMIT > 8
    for invalid in (0, 9):
        with pytest.raises(ValidationError):
            config.model_validate({**fields, "advance_review_offers": invalid})


# == INFRA-584 pre-submission critique: cap 1 exactly as INFRA-383 ==========


@pytest.mark.asyncio
@pytest.mark.parametrize("reviewing", ["delivered", "holder_published"])
async def test_cap_one_fetches_and_journals_nothing_while_the_reviewer_reviews(
    slot: SeatSlotFlow, reviewing: str
) -> None:
    """B1. Cap 1 (every live project): the Reviewer is reviewing A -- its
    wake fetched and ``delivered``, or its review packet published and
    unfetched (A is the seat's dispatch holder). B is queued and STALE
    under ``src/app.py``. Three production ticks: no integration fetch,
    no ``offer_skipped`` row and no offer -- before INFRA-584 no release
    pass, and so no offer walk, ran during a review."""

    _set_cap(slot, 1)
    slot.bind_worker()
    await slot.bind_channel()
    first = await slot.candidate_submit("ENG-21", SHA_A)
    a_event = first.event.event_id
    if reviewing == "delivered":
        slot.fetch_packet()
        await _tick(slot)
        assert _wake(slot, a_event)["state"] == "delivered"
    else:
        [review] = _packets(slot, REVIEW_WAKE_PACKET_TYPE)
        assert review["state"] == "published"
    await _submit(slot, "ENG-22", SHA_B, "src/app.py")
    slot.move_origin_main("d4" * 20, touching="src/app.py")
    slot.origin.calls.clear()

    for _ in range(3):
        await _tick(slot)

    assert _integration_fetches(slot) == 0
    assert _journal(slot, "advance_review.offer_skipped") == []
    assert _offered_events(slot) == []


@pytest.mark.asyncio
async def test_cap_one_fetches_once_per_slot_occupied_release_pass(
    slot: SeatSlotFlow,
) -> None:
    """The INFRA-383 shape itself: A holds the slot on its checks and the
    Reviewer is free. The tick whose release pass ends slot-occupied runs
    the gated walk (ONE fetch) and offers B; a direct call with no such
    pass before it is retire-only (no fetch, no offer)."""

    _set_cap(slot, 1)
    await _occupy_with_checks_pending(slot)
    b_event = await _submit(slot, "ENG-22", SHA_B, "src/b.py")
    slot.origin.calls.clear()

    await _tick(slot)

    assert _offered_events(slot) == [b_event]
    assert _integration_fetches(slot) == 1
    slot.origin.calls.clear()
    before = _whole_database(slot)
    assert slot.turns.offer_queued_reviews("demo") == ()
    assert _integration_fetches(slot) == 0
    assert _whole_database(slot) == before


@pytest.mark.asyncio
async def test_cap_one_retires_a_held_candidate_s_unfetched_offer_and_offers_the_next(
    slot: SeatSlotFlow,
) -> None:
    """B2. Cap 1: B is offered while A waits on its checks; B then
    becomes graph-blocked (held) with its offer unfetched, and C is
    queued. The next tick retires B's offer WITH its channel event and
    offers C -- a held candidate's unfetched offer never holds the cap."""

    _set_cap(slot, 1)
    await _occupy_with_checks_pending(slot)
    b_event = await _queue(slot, "ENG-22", SHA_B)
    await _tick(slot)
    assert _offered_events(slot) == [b_event]
    b_offer = _offer_for(slot, b_event)
    _graph_block(slot, "ENG-22")
    c_event = await _queue(slot, "ENG-23", SHA_C)

    await _tick(slot)
    await _tick(slot)

    assert _offered_events(slot) == [b_event, c_event]
    assert _offer_for(slot, b_event)["state"] == "superseded"
    assert _channel_state(slot, b_offer["packet_id"]) == "superseded"
    c_offer = _offer_for(slot, c_event)
    assert c_offer["state"] == "published"
    assert _channel_state(slot, c_offer["packet_id"]) != "superseded"
    assert _wake(slot, b_event)["state"] == "pending"


@pytest.mark.asyncio
async def test_cap_two_retires_a_held_unfetched_offer_and_keeps_a_held_fetched_one(
    slot: SeatSlotFlow,
) -> None:
    """B2 above cap 1: B and C are offered; the seat fetches C's; both
    become graph-blocked; D is queued. B's unfetched offer is retired
    with its channel event, C's fetched offer is untouched and still
    counts toward the cap, and D takes the one free place."""

    _set_cap(slot, 2)
    await _occupy_with_checks_pending(slot)
    b_event = await _submit(slot, "ENG-22", SHA_B, "src/b.py")
    c_event = await _submit(slot, "ENG-23", SHA_C, "src/c.py")
    await _tick(slot)
    assert _offered_events(slot) == [b_event, c_event]
    b_offer = _offer_for(slot, b_event)
    _receive(slot, c_event)
    _graph_block(slot, "ENG-22")
    _graph_block(slot, "ENG-23")
    d_event = await _submit(slot, "ENG-24", SHA_D, "src/d.py")
    e_event = await _submit(slot, "ENG-25", SHA_E, "src/e.py")

    await _tick(slot)
    await _tick(slot)

    assert _offer_for(slot, b_event)["state"] == "superseded"
    assert _channel_state(slot, b_offer["packet_id"]) == "superseded"
    assert _offer_for(slot, c_event)["state"] == "received"
    # C's fetched offer holds one place, D the other: E waits.
    assert _offered_events(slot) == [b_event, c_event, d_event]
    assert e_event not in _offered_events(slot)


@pytest.mark.asyncio
async def test_cap_one_offers_nothing_after_a_release_pass_that_ended_off_the_slot(
    slot: SeatSlotFlow,
) -> None:
    """N1 (decision 23(a)). Cap 1: A merged and the slot is free; B's
    publication fails transiently, so the release pass ends on that
    failure, not on an occupied slot. B is NOT offered for advance
    review -- the slot is free, its ordinary review follows."""

    _set_cap(slot, 1)
    await _occupy_with_checks_pending(slot)
    _a_merges(slot)
    await _tick(slot)

    def github_502(*_args: object, **_kwargs: object) -> Any:
        raise RuntimeError("github 502")

    slot.github.create_pull_request = github_502
    b_event = (await slot.candidate_submit("ENG-22", SHA_B)).event.event_id
    await _tick(slot)
    await _tick(slot)

    assert b_event not in _offered_events(slot)
    assert _packets(slot, ADVANCE_REVIEW_PACKET_TYPE) == []
