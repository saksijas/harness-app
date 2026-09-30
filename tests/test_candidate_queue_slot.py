"""INFRA-404: Builders submit to the queue; the Reviewer owns the PR slot.

Operating model under test: ``candidate submit`` / ``candidate-ready``
ALWAYS registers a structurally valid candidate. When another pull
request occupies the one open slot the candidate is a durable
``pending`` ``wake_deliveries`` row -- exactly the row an unblocked
candidate gets -- and the Reviewer's release + publication step
(``MergerTurnService.release_next_candidate`` ->
``CodexQueueDelivery.deliver`` -> ``PullRequestPublisher.ensure``) waits
for the slot. The Builder is never asked to resubmit.

Everything here runs over ``ProductionShapedFlow`` (a real migrated
SQLite, the real ``CodexMerger``, ``CandidateAdmission``,
``ReviewService`` and ``MergerTurnService``), extended with the two
production collaborators that flow predates: the real
``PullRequestPublisher``/``PullPublicationJournal`` inside the real
``CodexQueueDelivery``, and the production-shaped intake composition
(``CircleCiIntakeGate`` -> ``GitHubIntakeGate`` -> ``TerminalParentGate``).
GitHub is the repo's stateful ``FakeGitHub`` double, given the one write
(``create_pull_request``) publication needs.

INFRA-462: the seed for "the slot is occupied" is an
APPROVED-BUT-UNMERGED lane (:func:`_occupy_with_an_unmerged_candidate`),
not a candidate in rework. Since INFRA-443 the settlement of a
``corrections_required`` verdict CLOSES that candidate's pull request
(``reviews.return_corrections_to_lead`` ->
``reviews.close_corrections_pull_request``,
``src/hermes_orchestrator/reviews.py:4921,5456``), so rework FREES the
slot instead of holding it. That behaviour has its own test here
(``test_a_corrections_verdict_closes_the_pull_request_and_frees_the_slot``);
every other test's subject is slot occupancy, and each one now seeds the
occupied slot with the lane INFRA-443 leaves open.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest

import hermes_orchestrator.manifests as manifests_module
from hermes_orchestrator.ci_window import CircleCiIntakeGate
from hermes_orchestrator.codex_queue import CANDIDATE_QUEUED, CodexQueueDelivery
from hermes_orchestrator.domain import AdmissionRequest
from hermes_orchestrator.emission import CandidateEmitter, EmissionResult
from hermes_orchestrator.github import (
    MergeBlocked,
    MergeResult,
    PullPublicationJournal,
    PullRequestAlreadyExists,
)
from hermes_orchestrator.merge import GitHubIntakeGate, custody_target_for_pull
from hermes_orchestrator.merge_flow import (
    DatabaseDurableWakeReader,
    wake_admission_journal,
)
from hermes_orchestrator.merger_turns import (
    RELEASE_WALK_LIMIT,
    CodexThreadReports,
    MergerTurnService,
    ReleaseOutcome,
)
from hermes_orchestrator.pull_request_ownership import harness_ownership
from hermes_orchestrator.pull_request_publication import (
    PullRequestPublisher,
    observe_custody_target,
)
from hermes_orchestrator.review_intake import (
    CompositeIntakeGate,
    TerminalParentGate,
)
from tests.integration.test_fable_ready_acceptance import (
    BASE,
    FLOW_SEAT,
    NOW,
    REPOSITORY,
    ProductionShapedFlow,
    merge_sha_for,
)
from tests.pull_request_ownership_fixtures import seed_harness_pull
from tests.test_emission import FakeGitRunner
from tests.test_merge import open_pull, open_summary

SLOT_OCCUPIED = "publication_pending:open_pull_request_occupied"

#: Distinct, linked identities: one issue, one branch, one head each.
CANDIDATES: dict[str, str] = {
    "ENG-21": "a1" * 20,
    "ENG-22": "b2" * 20,
    "ENG-23": "c3" * 20,
    "ENG-24": "d4" * 20,
}
#: The Builder's next head on ``feature/eng-21``, force-pushed onto the
#: open pull request while its predecessor's review sits unmerged: the
#: rebase or fix that answers the refused merge in
#: :func:`_occupy_with_an_unmerged_candidate`. A resubmission at this
#: head ADOPTS #501 rather than opening a second pull request, which is
#: what makes it the OWNER of the occupied slot.
CORRECTED_ENG_21 = "a9" * 20


def branch_for(issue_id: str) -> str:
    return f"feature/{issue_id.lower()}"


class SlotFlow:
    """``ProductionShapedFlow`` plus the publication owner and the
    production intake composition, sharing ONE database and ONE stateful
    GitHub double."""

    def __init__(self, root: Path) -> None:
        self.flow = ProductionShapedFlow(root)
        flow = self.flow
        self.database = flow.database
        self.github = flow.github
        self.create_calls: list[dict[str, Any]] = []
        self._next_pr = 501
        self.github.create_pull_request = self._create_pull_request  # type: ignore[attr-defined]
        self._fake_merge = self.github.merge
        self.github.merge = self._merge  # type: ignore[method-assign]
        self.publisher = PullRequestPublisher(
            github=self.github,  # type: ignore[arg-type]
            journal=PullPublicationJournal(flow.database),
            custody_resolver=(
                lambda project_key, *, repository, pr_number: observe_custody_target(
                    custody_target_for_pull(
                        flow.database,
                        project_key,
                        repository=repository,
                        pr_number=pr_number,
                        aggregate_states=("accepting",),
                        repair_states=("accepting",),
                    )
                )
            ),
            # INFRA-532: the production ownership predicate, exactly as
            # ``merge_flow.build_merge_flow`` wires it.
            harness_opened=harness_ownership(flow.database),
        )
        self.delivery = CodexQueueDelivery(
            channels=flow.merger,
            manifest_root=flow.manifest_root,
            process_factory=flow.processes,
            rpc_factory=lambda: flow.queue_rpc,
            provenance_gate=flow.provenance_store.implementer_blocker,
            publisher=self.publisher,
            publication_target=lambda project_key: (REPOSITORY, "main"),
        )
        self.intake_gate = CompositeIntakeGate(
            (
                CircleCiIntakeGate(flow.window, corrections=flow.outbox),
                GitHubIntakeGate(
                    projects=flow.projects,
                    github=self.github,  # type: ignore[arg-type]
                    database=flow.database,
                ),
                TerminalParentGate(flow.database),
            )
        )
        self.turns = MergerTurnService(
            database=flow.database,
            projects=flow.projects,
            merger=flow.merger,
            admission=flow.admission,
            reviews=flow.reviews,
            reports=CodexThreadReports(flow.rpc),
            github=flow.github,
            lead=flow.outbox,
            window=flow.window,
            manifest_root=flow.manifest_root,
            now=lambda: NOW,
            delivery=self.delivery,
        )

    def close(self) -> None:
        self.flow.close()

    # -- the GitHub double's two writes ---------------------------------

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
        self.create_calls.append(
            {"repository": repository, "head_ref": head_ref, "head_sha": head_sha}
        )
        if any(
            summary.head_ref == head_ref and summary.base_ref == base_ref
            for summary in self.github.open_pulls
        ):
            # GitHub's own 422: one open pull request per head and base.
            raise PullRequestAlreadyExists("A pull request already exists")
        number = self._next_pr
        self._next_pr += 1
        self.open(number, head_ref, head_sha)
        return self.github.full_pulls[number]

    def _merge(self, repository: str, number: int, **kwargs: Any) -> MergeResult:
        result = self._fake_merge(repository, number, **kwargs)
        self.close_pull(number, merged=True, merge_sha=result.merge_sha)
        return result

    def open(self, number: int, head_ref: str, head_sha: str) -> None:
        self.github.open_pulls = (
            *self.github.open_pulls,
            open_summary(number=number, head_ref=head_ref, head_sha=head_sha),
        )
        self.github.full_pulls = {
            **self.github.full_pulls,
            number: open_pull(number=number, head_ref=head_ref, head_sha=head_sha),
        }

    def open_harness(self, number: int, head_ref: str, head_sha: str) -> None:
        """A pull request the Harness itself opened (INFRA-532): open on
        GitHub AND named by a durable publication row."""

        self.open(number, head_ref, head_sha)
        seed_harness_pull(
            self.database,
            project_key="demo",
            repository=REPOSITORY,
            pr_number=number,
            head_ref=head_ref,
            head_sha=head_sha,
        )

    def close_pull(
        self, number: int, *, merged: bool = False, merge_sha: str | None = None
    ) -> None:
        self.github.open_pulls = tuple(
            summary for summary in self.github.open_pulls if summary.number != number
        )
        pull = self.github.full_pulls[number]
        self.github.full_pulls = {
            **self.github.full_pulls,
            number: dataclasses.replace(
                pull, state="closed", merged=merged, merge_commit_sha=merge_sha
            ),
        }

    def push(self, number: int, head_sha: str) -> None:
        """The Builder pushed a corrected head to an already-open branch."""

        self.github.open_pulls = tuple(
            dataclasses.replace(summary, head_sha=head_sha)
            if summary.number == number
            else summary
            for summary in self.github.open_pulls
        )
        self.github.full_pulls = {
            **self.github.full_pulls,
            number: dataclasses.replace(
                self.github.full_pulls[number], head_sha=head_sha
            ),
        }

    # -- the Builder's one action ----------------------------------------

    def admit(self, issue_id: str) -> None:
        try:
            self.flow.queue.get(issue_id)
        except KeyError:
            self.flow.queue.admit(
                AdmissionRequest(
                    issue_id=issue_id,
                    project_key="demo",
                    linear_priority=1,
                    admitted_by="operator",
                    instruction_id=f"chat-{issue_id}",
                )
            )

    async def submit(self, issue_id: str, sha: str) -> EmissionResult:
        flow = self.flow
        channel = flow.merger.read_channel("demo")
        if channel is None or channel.state != "ready":
            await flow.merger.ensure_thread("demo")
        branch = branch_for(issue_id)
        self.admit(issue_id)
        git = FakeGitRunner(
            responses={
                ("status", "--porcelain"): "",
                ("rev-parse", "HEAD"): sha + "\n",
                ("rev-parse", "--abbrev-ref", "HEAD"): branch + "\n",
                ("fetch", "--", "origin", "main"): "",
                ("fetch", "--", "origin", branch): "",
                ("rev-parse", f"origin/{branch}"): sha + "\n",
                ("merge-base", "HEAD", "origin/main"): BASE + "\n",
                ("diff", "--name-only", BASE, sha): "src/app.py\n",
            }
        )
        emitter = CandidateEmitter(
            projects=flow.projects,
            git=git,
            manifest_root=flow.manifest_root,
            delivery=self.delivery,
            now=lambda: flow.clock,
            intake_gate=self.intake_gate,
            durable_wake=DatabaseDurableWakeReader(flow.database),
            provenance_store=flow.provenance_store,
            implementer_seat=lambda project_key, issue: (FLOW_SEAT, 1),
        )
        return await emitter.emit(
            "demo", issue_id, verification=(("uv run pytest -q", "passed"),)
        )

    # -- the Reviewer's actions ------------------------------------------

    async def review(
        self, issue_id: str, result: EmissionResult, *, defect: bool
    ) -> Any:
        flow = self.flow
        sha = result.event.candidate_sha
        merge_sha = merge_sha_for(sha)
        flow.github.merge_result = MergeResult(merge_sha, already_merged=False)
        flow.git.ancestor[(merge_sha, "origin/main")] = True
        flow.git.ancestor[(sha, merge_sha)] = False
        flow.git.trees[merge_sha] = "tree-" + sha
        flow.git.trees[sha] = "tree-" + sha
        return await flow.submit(
            issue_id,
            result.event.event_id,
            sha,
            flow.verdict(sha, branch_for(issue_id), 0, defect=defect),
            turns=self.turns,
        )

    # -- durable reads ----------------------------------------------------

    def wakes(self) -> list[tuple[str, str]]:
        rows = self.database.execute(
            "SELECT issue_id, state FROM wake_deliveries "
            "WHERE project_key = 'demo' ORDER BY created_at ASC, rowid ASC"
        ).fetchall()
        return [(str(row["issue_id"]), str(row["state"])) for row in rows]

    def wake_rows(self) -> list[tuple[Any, ...]]:
        return [
            tuple(row)
            for row in self.database.execute(
                "SELECT * FROM wake_deliveries ORDER BY rowid"
            ).fetchall()
        ]

    def event_count(self) -> int:
        return int(self.database.scalar("SELECT COUNT(*) FROM events"))

    def open_numbers(self) -> list[int]:
        return [summary.number for summary in self.github.open_pulls]


@pytest.fixture
def slot(tmp_path: Path) -> Any:
    harness = SlotFlow(tmp_path)
    try:
        yield harness
    finally:
        harness.close()


def _stable_wake_rows(slot: SlotFlow) -> list[tuple[Any, ...]]:
    """Every wake row minus the two bookkeeping columns a released claim
    attempt legitimately advances (``attempts``, ``updated_at``)."""

    rows = slot.database.execute("SELECT * FROM wake_deliveries ORDER BY rowid")
    return [
        tuple(
            value
            for key, value in dict(row).items()
            if key not in ("attempts", "updated_at")
        )
        for row in rows.fetchall()
    ]


async def _occupy_with_an_unmerged_candidate(slot: SlotFlow) -> EmissionResult:
    """ENG-21 publishes pull request #501 and is APPROVED, but GitHub
    REFUSES the merge: the review is durably ``blocked`` at that head,
    the Reviewer is FREE and #501 is still OPEN -- the exact state in
    which a finished candidate used to be refused.

    INFRA-462: this used to be a ``corrections_required`` verdict. Since
    INFRA-443 the settlement of that verdict CLOSES the pull request
    (``reviews.return_corrections_to_lead`` ->
    ``reviews.close_corrections_pull_request``,
    ``src/hermes_orchestrator/reviews.py:4921,5456``), so rework no
    longer holds the slot and that seed frees it instead of occupying
    it. The approved-but-unmerged lane is the shape that still holds an
    open pull request with the Reviewer free, and it is the one INFRA-443
    deliberately never closes: no corrections return happens at all, so
    the close is never even reached. The Builder's next head on this
    branch (:data:`CORRECTED_ENG_21`) is a resubmission of THIS lane,
    which is what keeps the INFRA-447 owner-at-the-tail cases below
    real.
    ``tests/test_candidate_queue_slot.py::
    test_a_corrections_verdict_closes_the_pull_request_and_frees_the_slot``
    covers the corrections path itself.
    """

    first = await slot.submit("ENG-21", CANDIDATES["ENG-21"])
    assert first.intake == "clear"
    assert first.delivery.delivered is True
    assert slot.open_numbers() == [501]
    slot.github.merge_error = MergeBlocked("base moved")
    try:
        outcome = await slot.review("ENG-21", first, defect=False)
    finally:
        slot.github.merge_error = None
    assert outcome.kind == "blocked", outcome
    assert slot.wakes() == [("ENG-21", "completed")]
    assert slot.open_numbers() == [501]
    # Durably approved-but-unmerged at the open pull request's head.
    review = slot.database.execute(
        "SELECT state, merge_sha, pr_number, reviewed_sha FROM reviews "
        "WHERE issue_id = 'ENG-21'"
    ).fetchone()
    assert dict(review) == {
        "state": "blocked",
        "merge_sha": None,
        "pr_number": 501,
        "reviewed_sha": CANDIDATES["ENG-21"],
    }
    assert slot.github.close_calls == []
    return first


@pytest.mark.asyncio
async def test_a_corrections_verdict_closes_the_pull_request_and_frees_the_slot(
    slot: SlotFlow,
) -> None:
    """INFRA-443, stated as this file's own fact (INFRA-462 acceptance
    3): the settlement of a ``corrections_required`` verdict CLOSES the
    candidate's pull request at the GitHub boundary, so rework never
    holds the one publication slot -- and the candidate that registered
    behind it publishes on the very next pass, with no Builder and no
    operator action.

    This is the behaviour that made every "rework holds the open pull
    request" fixture in this file wrong;
    :func:`_occupy_with_an_unmerged_candidate` seeds the
    approved-but-unmerged lane instead, and everything below it is about
    slot occupancy rather than about this path.
    """

    from hermes_orchestrator.reviews import CORRECTIONS_CLOSE_COMMENT

    first = await slot.submit("ENG-21", CANDIDATES["ENG-21"])
    assert first.delivery.delivered is True
    assert slot.open_numbers() == [501]
    # A second Builder finishes while #501 is open: durably pending.
    waiter = await slot.submit("ENG-22", CANDIDATES["ENG-22"])
    assert waiter.intake == "queued_open_pull_request"
    assert waiter.intake_pr_number == 501
    # #501 is in review, so the Reviewer holds this one too; intake
    # named the occupied slot and the durable row is the same pending
    # one every waiter in this file gets.
    assert waiter.delivery.reason == CANDIDATE_QUEUED
    assert slot.wakes() == [("ENG-21", "delivered"), ("ENG-22", "pending")]
    assert len(slot.create_calls) == 1

    outcome = await slot.review("ENG-21", first, defect=True)

    assert outcome.kind == "corrections_required", outcome
    # ONE close at the GitHub boundary, with the explanation posted on
    # the pull request first, and #501 is durably closed UNMERGED.
    assert slot.github.close_calls == [(REPOSITORY, 501, CORRECTIONS_CLOSE_COMMENT)]
    closed = slot.github.full_pulls[501]
    assert (closed.state, closed.merged) == ("closed", False)
    # The exactly-once marker, deterministic on the review id.
    review_id = str(
        slot.database.scalar("SELECT review_id FROM reviews WHERE issue_id = 'ENG-21'")
    )
    marker = slot.database.execute(
        "SELECT payload_json FROM events WHERE event_id = ?",
        (f"event:review.pr_closed:{review_id}",),
    ).fetchone()
    assert marker is not None
    payload = json.loads(str(marker["payload_json"]))
    assert (payload["outcome"], payload["pr_number"]) == ("closed", 501)
    assert payload["reviewed_sha"] == CANDIDATES["ENG-21"]

    # The slot the close freed is the WAITER'S: the settlement's own
    # release published it, with no Builder and no extra tick. #501
    # never reappears; the only open pull request is the new one.
    assert slot.open_numbers() == [502]
    assert slot.create_calls[-1] == {
        "repository": REPOSITORY,
        "head_ref": "feature/eng-22",
        "head_sha": CANDIDATES["ENG-22"],
    }
    assert slot.wakes() == [("ENG-21", "completed"), ("ENG-22", "delivered")]
    # One at a time still: the next pass releases nothing and adds no
    # second pull request.
    assert await slot.turns.release_next_candidate("demo") is None
    assert len(slot.create_calls) == 2
    assert slot.open_numbers() == [502]


@pytest.mark.asyncio
async def test_register_while_occupied_is_a_durable_pending_entry_that_publishes(
    slot: SlotFlow,
) -> None:
    """Acceptance: a Builder registers while another pull request is
    open; the candidate is a durable pending queue entry and publishes
    when the slot frees, with NO Builder action."""

    await _occupy_with_an_unmerged_candidate(slot)

    queued = await slot.submit("ENG-22", CANDIDATES["ENG-22"])

    # Typed, explicit, non-blocking outcome naming the occupying PR.
    assert queued.intake == "queued_open_pull_request"
    assert queued.intake_pr_number == 501
    assert queued.intake_reason == (
        "pull request slot occupied by #501 (feature/eng-21)"
    )
    assert queued.delivery.delivered is False
    assert queued.delivery.reason == SLOT_OCCUPIED
    # The SAME durable row shape a clear candidate gets, left 'pending'
    # with no live claim; no second pull request was opened.
    row = slot.database.execute(
        "SELECT state, claim_token, claim_expires_at, thread_id, candidate_sha, "
        "branch, manifest_digest FROM wake_deliveries WHERE event_id = ?",
        (queued.event.event_id,),
    ).fetchone()
    assert dict(row) == {
        "state": "pending",
        "claim_token": None,
        "claim_expires_at": None,
        "thread_id": None,
        "candidate_sha": CANDIDATES["ENG-22"],
        "branch": "feature/eng-22",
        "manifest_digest": queued.event.manifest_digest,
    }
    assert slot.open_numbers() == [501]
    assert len(slot.create_calls) == 1
    journal = slot.database.execute(
        "SELECT state, reason, pr_number FROM candidate_pull_requests "
        "WHERE head_sha = ?",
        (CANDIDATES["ENG-22"],),
    ).fetchone()
    assert dict(journal) == {
        "state": "pending",
        "reason": "open_pull_request_occupied",
        "pr_number": None,
    }

    # The tick retries while still occupied: typed wait, no second PR,
    # nothing rendered into the Reviewer thread.
    rendered = list(slot.flow.processes.messages())
    waiting = await slot.turns.release_next_candidate("demo")
    assert isinstance(waiting, ReleaseOutcome)
    assert (waiting.event_id, waiting.delivered, waiting.reason) == (
        queued.event.event_id,
        False,
        SLOT_OCCUPIED,
    )
    assert slot.open_numbers() == [501]
    assert slot.flow.processes.messages() == rendered
    assert slot.wakes() == [("ENG-21", "completed"), ("ENG-22", "pending")]
    # Replay of the occupied tick: the wake row converges on the same
    # released shape and no event is appended.
    settled_rows, settled_events = _stable_wake_rows(slot), slot.event_count()
    again = await slot.turns.release_next_candidate("demo")
    assert isinstance(again, ReleaseOutcome) and again.reason == SLOT_OCCUPIED
    assert _stable_wake_rows(slot) == settled_rows
    assert slot.event_count() == settled_events

    # The slot frees (the Reviewer closes #501). No Builder action: the
    # very next tick publishes and delivers the queued candidate.
    slot.close_pull(501)
    released = await slot.turns.release_next_candidate("demo")
    assert isinstance(released, ReleaseOutcome)
    assert released.event_id == queued.event.event_id
    assert released.delivered is True
    assert slot.open_numbers() == [502]
    assert slot.create_calls[-1] == {
        "repository": REPOSITORY,
        "head_ref": "feature/eng-22",
        "head_sha": CANDIDATES["ENG-22"],
    }
    assert slot.wakes() == [("ENG-21", "completed"), ("ENG-22", "delivered")]

    # Replay of the tick writes nothing: the reviewer is held.
    rows, events = slot.wake_rows(), slot.event_count()
    assert await slot.turns.release_next_candidate("demo") is None
    assert (slot.wake_rows(), slot.event_count()) == (rows, events)
    assert len(slot.create_calls) == 2


@pytest.mark.asyncio
async def test_replaying_the_identical_submit_while_occupied_adds_no_row(
    slot: SlotFlow,
) -> None:
    """Replay of the identical submit is the same queued result: one wake
    row, one manifest, one journal row, no pull request."""

    await _occupy_with_an_unmerged_candidate(slot)
    first = await slot.submit("ENG-22", CANDIDATES["ENG-22"])
    manifests = sorted(path.name for path in slot.flow.manifest_root.iterdir())

    # ``emit`` mints the event id from the frozen clock + candidate
    # identity, so the identical submit replays the SAME event.
    replay = await slot.submit("ENG-22", CANDIDATES["ENG-22"])

    assert replay.event.event_id == first.event.event_id
    assert replay.reused_manifest is True
    assert replay.intake == "queued_open_pull_request"
    assert replay.delivery.reason == SLOT_OCCUPIED
    assert slot.wakes() == [("ENG-21", "completed"), ("ENG-22", "pending")]
    assert sorted(path.name for path in slot.flow.manifest_root.iterdir()) == manifests
    assert (
        slot.database.scalar(
            "SELECT COUNT(*) FROM candidate_pull_requests WHERE head_sha = ?",
            (CANDIDATES["ENG-22"],),
        )
        == 1
    )
    assert slot.open_numbers() == [501]
    assert len(slot.create_calls) == 1


@pytest.mark.asyncio
async def test_a_real_resubmit_a_minute_later_is_the_same_queued_success(
    slot: SlotFlow,
) -> None:
    """Production's clock moves: the Builder runs the same submit one
    minute later. It replays the EXISTING wake -- same event id, one wake
    row, no second manifest file -- and the Builder-facing result is a
    queued success naming that wake, never ``duplicate_pending`` exit 1."""

    from datetime import timedelta

    from hermes_orchestrator.cli import _candidate_exit_code, _candidate_queue_entry

    await _occupy_with_an_unmerged_candidate(slot)
    first = await slot.submit("ENG-22", CANDIDATES["ENG-22"])
    manifests = sorted(path.name for path in slot.flow.manifest_root.iterdir())
    rows = _stable_wake_rows(slot)
    slot.flow.clock = slot.flow.clock + timedelta(minutes=1)

    again = await slot.submit("ENG-22", CANDIDATES["ENG-22"])

    assert again.event.event_id == first.event.event_id
    assert again.reused_manifest is True
    assert again.delivery.reason == SLOT_OCCUPIED
    assert sorted(path.name for path in slot.flow.manifest_root.iterdir()) == manifests
    assert _stable_wake_rows(slot) == rows
    entry = _candidate_queue_entry(
        slot.database,
        project_key="demo",
        issue_id="ENG-22",
        candidate_sha=CANDIDATES["ENG-22"],
        intake=again.intake,
        intake_pr_number=again.intake_pr_number,
        delivery_reason=again.delivery.reason,
    )
    assert entry == {
        "reason": "open_pull_request_occupied",
        "pr_number": 501,
        "durable": True,
        "event_id": first.event.event_id,
    }
    payload = {"queued": entry, "delivered": False, "handoff_verified": False}
    assert _candidate_exit_code(payload) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("before", "after"),
    [("legacy", "current"), ("current", "legacy")],
    ids=["upgrade", "rollback"],
)
async def test_a_resubmit_across_the_event_id_rename_replays_the_same_wake(
    slot: SlotFlow,
    monkeypatch: pytest.MonkeyPatch,
    before: str,
    after: str,
) -> None:
    """INFRA-400: a candidate queued by a runtime that minted one event-id
    spelling (``fable_ready-`` before the rename, ``candidate_ready-``
    after it) and resubmitted by a runtime that mints the other replays
    the EXISTING wake: same event id, one wake row, no second manifest.
    ``upgrade`` is a Builder seat that submitted before the change;
    ``rollback`` is a candidate minted by the new runtime and resubmitted
    after rolling back to the old one."""

    from datetime import timedelta

    tables = {
        "legacy": dict(manifests_module.LEGACY_EVENT_ID_PREFIXES),
        "current": dict(manifests_module.EVENT_ID_PREFIXES),
    }
    expected_prefix = tables[before][manifests_module.CANDIDATE_READY] + "-"

    await _occupy_with_an_unmerged_candidate(slot)
    monkeypatch.setattr(manifests_module, "EVENT_ID_PREFIXES", tables[before])
    first = await slot.submit("ENG-22", CANDIDATES["ENG-22"])
    assert first.event.event_id.startswith(expected_prefix)
    manifests = sorted(path.name for path in slot.flow.manifest_root.iterdir())
    rows = _stable_wake_rows(slot)

    monkeypatch.setattr(manifests_module, "EVENT_ID_PREFIXES", tables[after])
    slot.flow.clock = slot.flow.clock + timedelta(minutes=1)
    again = await slot.submit("ENG-22", CANDIDATES["ENG-22"])

    assert again.event.event_id == first.event.event_id
    assert again.reused_manifest is True
    assert again.delivery.reason == SLOT_OCCUPIED
    assert sorted(path.name for path in slot.flow.manifest_root.iterdir()) == manifests
    assert _stable_wake_rows(slot) == rows
    assert slot.wakes() == [("ENG-21", "completed"), ("ENG-22", "pending")]


#: INFRA-400 slice 2: the two wake-status spellings a runtime can mint.
#: ``legacy`` is what state A (INFRA-514, and every earlier binary)
#: writes; ``role_named`` is what state B (INFRA-523, this runtime)
#: writes. The minted table is the ONLY difference between the A and B
#: binaries, so a test that mints ``legacy`` runs the state-A writer and
#: the state-A readers (identical to B's) over the same database.
_STATE_B_MINTED = manifests_module.MINTED_WAKE_STATUSES
_MINTED_SPELLINGS = {
    "legacy": {
        canonical: legacy
        for legacy, canonical in manifests_module.LEGACY_WAKE_STATUSES.items()
    },
    "role_named": {
        canonical: canonical
        for canonical in manifests_module.LEGACY_WAKE_STATUSES.values()
    },
}
_STATUS_RENAME = pytest.mark.parametrize(
    ("before", "after"),
    [("legacy", "role_named"), ("role_named", "legacy")],
    ids=["upgrade", "rollback"],
)


def _mint(monkeypatch: pytest.MonkeyPatch, spelling: str) -> str:
    """Make the emitter mint ``spelling``; returns the ready status it
    will write. ``role_named`` restores this runtime's own (state-B)
    table object rather than a copy, so the ``after`` side of an upgrade
    and the ``before`` side of a rollback run the shipped writer."""

    if spelling == "role_named":
        assert dict(_STATE_B_MINTED) == _MINTED_SPELLINGS["role_named"]
        monkeypatch.setattr(manifests_module, "MINTED_WAKE_STATUSES", _STATE_B_MINTED)
    else:
        monkeypatch.setattr(
            manifests_module, "MINTED_WAKE_STATUSES", _MINTED_SPELLINGS[spelling]
        )
    return _MINTED_SPELLINGS[spelling][manifests_module.CANDIDATE_READY]


def _candidate_wakes(slot: SlotFlow, issue_id: str) -> list[tuple[str, str, str]]:
    rows = slot.database.execute(
        "SELECT event_id, status, state FROM wake_deliveries "
        "WHERE project_key = 'demo' AND issue_id = ? ORDER BY rowid",
        (issue_id,),
    ).fetchall()
    return [(str(r["event_id"]), str(r["status"]), str(r["state"])) for r in rows]


@pytest.mark.asyncio
async def test_state_b_writes_role_named_wakes_manifests_and_events(
    slot: SlotFlow,
) -> None:
    """INFRA-523 (INFRA-400 slice 2, state B), with nothing patched: a
    fresh submission through the real ``SlotFlow.submit`` (emitter ->
    ``CodexMerger.register_wake`` on a migrated database) writes the
    role-named status into the sealed manifest, the wake row and every
    event payload that names the status; no ``FABLE_*`` spelling is
    minted anywhere."""

    await _occupy_with_an_unmerged_candidate(slot)
    submitted = await slot.submit("ENG-22", CANDIDATES["ENG-22"])

    assert submitted.event.status == "CANDIDATE_READY"
    assert submitted.event.event_id.startswith("candidate_ready-eng-22-")
    sealed = json.loads(Path(submitted.manifest_path).read_text())
    assert sealed["status"] == "CANDIDATE_READY"
    assert _candidate_wakes(slot, "ENG-22") == [
        (submitted.event.event_id, "CANDIDATE_READY", "pending")
    ]
    # Event payloads that name a wake status copy it from the wake row or
    # manifest (``review.hold.*``, ``wake.completed_turn_stalled``,
    # operator queue events), so none of this flow's events -- ENG-21's
    # delivery, admission and review included -- carries a legacy
    # spelling. (Case-sensitive: slice-1 event ids are lower-case.)
    payloads = [
        str(row["payload_json"])
        for row in slot.database.execute(
            "SELECT payload_json FROM events"
        ).fetchall()
    ]
    assert payloads
    assert not any("FABLE_" in payload for payload in payloads)
    # The wake envelope delivered to the Reviewer thread names it too.
    assert any(
        message.startswith("CANDIDATE_READY issue=ENG-21 ")
        for message in slot.flow.processes.messages()
    )
    # The seed candidate (ENG-21) is state B's too.
    assert not any(
        "FABLE_" in str(row["status"])
        for row in slot.database.execute(
            "SELECT status FROM wake_deliveries"
        ).fetchall()
    )


@pytest.mark.asyncio
@_STATUS_RENAME
async def test_a_resubmit_across_the_status_rename_replays_the_same_wake(
    slot: SlotFlow,
    monkeypatch: pytest.MonkeyPatch,
    before: str,
    after: str,
) -> None:
    """INFRA-400 slice 2: a candidate queued under one wake-status
    spelling and resubmitted by a runtime that mints the other replays
    the EXISTING wake through ``waiting_event_id`` (which matches both
    spellings): same event id, the sealed manifest and its ORIGINAL
    spelling reused, one wake row, no second manifest. ``upgrade`` is a
    candidate queued by state A and resubmitted after the flip;
    ``rollback`` is one queued after the flip and resubmitted by state A."""

    from datetime import timedelta

    await _occupy_with_an_unmerged_candidate(slot)
    first_status = _mint(monkeypatch, before)
    first = await slot.submit("ENG-22", CANDIDATES["ENG-22"])
    assert first.event.status == first_status
    manifests = sorted(path.name for path in slot.flow.manifest_root.iterdir())
    rows = _stable_wake_rows(slot)

    _mint(monkeypatch, after)
    slot.flow.clock = slot.flow.clock + timedelta(minutes=1)
    again = await slot.submit("ENG-22", CANDIDATES["ENG-22"])

    assert again.event.event_id == first.event.event_id
    assert again.event.status == first_status
    assert again.reused_manifest is True
    assert again.delivery.reason == SLOT_OCCUPIED
    assert sorted(path.name for path in slot.flow.manifest_root.iterdir()) == manifests
    assert _stable_wake_rows(slot) == rows
    assert _candidate_wakes(slot, "ENG-22") == [
        (first.event.event_id, first_status, "pending")
    ]


@pytest.mark.asyncio
@_STATUS_RENAME
async def test_a_fresh_event_adopts_an_other_spelling_deferred_wake(
    slot: SlotFlow,
    monkeypatch: pytest.MonkeyPatch,
    before: str,
    after: str,
) -> None:
    """INFRA-400 slice 2: ``wake_deliveries_candidate_unique`` is keyed
    on ``(project, status, candidate)``, so it cannot see a wake for the
    same candidate stored under the other spelling. A deferred wake is
    not a waiting wake, so the resubmit mints a fresh event; registration
    must still find the deferred owner on either spelling and ADOPT the
    fresh event onto it -- one row, whose ``status`` now names the fresh
    manifest's spelling -- never insert a second wake.

    The deferred state is seeded directly: it is the state
    ``CodexMerger.release_delivered_wake(outcome="deferred")`` leaves a
    wake in when a full merge window consumed it, and this test's subject
    is only the registration that follows."""

    from datetime import timedelta

    await _occupy_with_an_unmerged_candidate(slot)
    first_status = _mint(monkeypatch, before)
    first = await slot.submit("ENG-22", CANDIDATES["ENG-22"])
    slot.database.execute(
        "UPDATE wake_deliveries SET state = 'deferred' "
        "WHERE project_key = 'demo' AND event_id = ?",
        (first.event.event_id,),
    )
    assert _candidate_wakes(slot, "ENG-22") == [
        (first.event.event_id, first_status, "deferred")
    ]

    fresh_status = _mint(monkeypatch, after)
    slot.flow.clock = slot.flow.clock + timedelta(minutes=1)
    again = await slot.submit("ENG-22", CANDIDATES["ENG-22"])

    assert again.event.event_id != first.event.event_id
    assert again.event.status == fresh_status
    assert again.reused_manifest is False
    assert _candidate_wakes(slot, "ENG-22") == [
        (again.event.event_id, fresh_status, "pending")
    ]
    # The adopted row names the manifest it now points at, so every
    # later exact row-vs-manifest check (delivery, admission) holds.
    row = slot.database.execute(
        "SELECT manifest_path, manifest_digest FROM wake_deliveries "
        "WHERE project_key = 'demo' AND event_id = ?",
        (again.event.event_id,),
    ).fetchone()
    assert (str(row["manifest_path"]), str(row["manifest_digest"])) == (
        again.event.manifest_path,
        again.event.manifest_digest,
    )


@pytest.mark.asyncio
@_STATUS_RENAME
async def test_a_fresh_event_never_reopens_an_other_spelling_completed_wake(
    slot: SlotFlow,
    monkeypatch: pytest.MonkeyPatch,
    before: str,
    after: str,
) -> None:
    """INFRA-400 slice 2: a candidate whose wake COMPLETED under one
    spelling and is resubmitted under the other takes the same terminal
    duplicate branch the unique index gives a same-spelling resubmit
    (no administrative review to re-prove here): zero new wake rows,
    the completed row untouched. Without the either-spelling owner read
    the INSERT would succeed and re-queue a finished candidate."""

    from datetime import timedelta

    await _occupy_with_an_unmerged_candidate(slot)
    first_status = _mint(monkeypatch, before)
    first = await slot.submit("ENG-22", CANDIDATES["ENG-22"])
    slot.database.execute(
        "UPDATE wake_deliveries SET state = 'completed' "
        "WHERE project_key = 'demo' AND event_id = ?",
        (first.event.event_id,),
    )
    rows = _stable_wake_rows(slot)

    _mint(monkeypatch, after)
    slot.flow.clock = slot.flow.clock + timedelta(minutes=1)
    again = await slot.submit("ENG-22", CANDIDATES["ENG-22"])

    assert again.event.event_id != first.event.event_id
    assert _stable_wake_rows(slot) == rows
    assert _candidate_wakes(slot, "ENG-22") == [
        (first.event.event_id, first_status, "completed")
    ]


@pytest.mark.asyncio
async def test_a_duplicate_pending_answer_is_reported_as_already_queued(
    slot: SlotFlow,
) -> None:
    """Belt for the one path that can still mint a second event for a
    queued candidate (the merge base moved between the two submits): the
    durable read is keyed by the CANDIDATE, so ``duplicate_pending`` is a
    queued success naming the existing wake's event id."""

    from hermes_orchestrator.cli import (
        _candidate_exit_code,
        _candidate_queue_entry,
        _candidate_queued_suffix,
    )

    await _occupy_with_an_unmerged_candidate(slot)
    first = await slot.submit("ENG-22", CANDIDATES["ENG-22"])

    entry = _candidate_queue_entry(
        slot.database,
        project_key="demo",
        issue_id="ENG-22",
        candidate_sha=CANDIDATES["ENG-22"],
        intake="clear",
        intake_pr_number=None,
        delivery_reason="duplicate_pending",
    )

    assert entry == {
        "reason": "already_queued",
        "pr_number": None,
        "durable": True,
        "event_id": first.event.event_id,
    }
    payload = {"queued": entry, "delivered": False, "handoff_verified": False}
    assert _candidate_exit_code(payload) == 0
    suffix = _candidate_queued_suffix(payload)
    assert "already queued" in suffix and first.event.event_id in suffix
    assert "do not resubmit" in suffix


@pytest.mark.asyncio
async def test_many_candidates_registered_at_once_release_in_order_one_at_a_time(
    slot: SlotFlow,
) -> None:
    """Acceptance, the everyday flow: ENG-21 is approved but its merge
    is refused (its #501 stays open); ENG-22, ENG-23 and ENG-24 finish
    and register while it is open; ENG-21 resubmits and REUSES #501;
    then the waiters publish in the order they registered, exactly one
    pull request at a time, each released by the previous settlement --
    no Builder, no operator, no extra tick."""

    await _occupy_with_an_unmerged_candidate(slot)

    second = await slot.submit("ENG-22", CANDIDATES["ENG-22"])
    third = await slot.submit("ENG-23", CANDIDATES["ENG-23"])
    fourth = await slot.submit("ENG-24", CANDIDATES["ENG-24"])
    for waiting in (second, third, fourth):
        assert waiting.intake == "queued_open_pull_request"
        assert waiting.delivery.reason == SLOT_OCCUPIED
    assert slot.wakes() == [
        ("ENG-21", "completed"),
        ("ENG-22", "pending"),
        ("ENG-23", "pending"),
        ("ENG-24", "pending"),
    ]
    assert len(slot.create_calls) == 1

    slot.push(501, CORRECTED_ENG_21)
    corrected = await slot.submit("ENG-21", CORRECTED_ENG_21)
    assert corrected.intake == "clear"
    assert corrected.delivery.delivered is True
    assert slot.open_numbers() == [501]
    assert len(slot.create_calls) == 1
    outcome = await slot.review("ENG-21", corrected, defect=False)
    assert outcome.kind == "merged", outcome

    published: list[str] = []
    for expected_issue, expected_pr, event in (
        ("ENG-22", 502, second),
        ("ENG-23", 503, third),
    ):
        # Exactly one pull request, for the head of the queue.
        assert slot.open_numbers() == [expected_pr], expected_issue
        assert slot.create_calls[-1]["head_ref"] == branch_for(expected_issue)
        published.append(slot.create_calls[-1]["head_ref"])
        in_review = [issue for issue, state in slot.wakes() if state == "delivered"]
        assert in_review == [expected_issue]
        # One at a time: nothing else is released while it is in review.
        assert await slot.turns.release_next_candidate("demo") is None
        assert slot.open_numbers() == [expected_pr]
        if expected_issue == "ENG-23":
            # The flow's bounded CI window (two unresolved merges) is
            # full by now; this candidate's own merge is not what this
            # test is about -- it is published and in review.
            break
        outcome = await slot.review(expected_issue, event, defect=False)
        assert outcome.kind == "merged", outcome

    assert published == ["feature/eng-22", "feature/eng-23"]
    assert len(slot.create_calls) == 3
    assert slot.wakes() == [
        ("ENG-21", "completed"),
        ("ENG-22", "completed"),
        ("ENG-23", "delivered"),
        ("ENG-24", "pending"),
        ("ENG-21", "completed"),
    ]


@pytest.mark.asyncio
async def test_a_submission_in_the_gap_after_the_slot_freed_publishes_at_once(
    slot: SlotFlow,
) -> None:
    """The stated limit of the order: there is no fence that makes a new
    submission wait behind a head whose slot has ALREADY freed. A
    candidate submitted between "slot freed" and the next tick publishes
    at once; the waiting head keeps its row and publishes next."""

    await _occupy_with_an_unmerged_candidate(slot)
    head = await slot.submit("ENG-22", CANDIDATES["ENG-22"])
    assert head.delivery.reason == SLOT_OCCUPIED
    slot.close_pull(501)

    gap = await slot.submit("ENG-23", CANDIDATES["ENG-23"])

    assert gap.delivery.delivered is True
    assert slot.open_numbers() == [502]
    assert dict(slot.wakes())["ENG-22"] == "pending"
    outcome = await slot.review("ENG-23", gap, defect=False)
    assert outcome.kind == "merged", outcome
    assert slot.open_numbers() == [503]
    assert slot.create_calls[-1]["head_ref"] == "feature/eng-22"
    assert dict(slot.wakes())["ENG-22"] == "delivered"


@pytest.mark.asyncio
async def test_the_slot_owners_corrected_head_is_never_queued_behind_its_waiters(
    slot: SlotFlow,
) -> None:
    """The queue must not wait on itself: ENG-22 waits for #501's slot,
    and #501 only closes once ENG-21's resubmitted head is merged. That
    resubmission reuses its own pull request and goes straight to the
    Reviewer; ENG-22 publishes after it merges."""

    await _occupy_with_an_unmerged_candidate(slot)
    waiter = await slot.submit("ENG-22", CANDIDATES["ENG-22"])
    assert waiter.delivery.reason == SLOT_OCCUPIED

    slot.push(501, CORRECTED_ENG_21)
    corrected = await slot.submit("ENG-21", CORRECTED_ENG_21)

    assert corrected.intake == "clear"
    assert corrected.delivery.delivered is True
    assert slot.open_numbers() == [501]
    assert len(slot.create_calls) == 1
    assert dict(slot.wakes())["ENG-22"] == "pending"

    outcome = await slot.review("ENG-21", corrected, defect=False)
    assert outcome.kind == "merged", outcome
    # Settlement's own release published the waiter: no Builder action.
    assert slot.open_numbers() == [502]
    assert slot.create_calls[-1]["head_ref"] == "feature/eng-22"
    assert dict(slot.wakes())["ENG-22"] == "delivered"


def _expire_claims(slot: SlotFlow) -> None:
    with slot.database.transaction() as connection:
        connection.execute(
            "UPDATE wake_deliveries SET claim_expires_at = ? WHERE state = 'claimed'",
            ("2026-08-28T00:00:00+00:00",),
        )


async def _hold_the_reviewer_with_a_dying_release(slot: SlotFlow) -> None:
    """A tick's delivery of the head dies mid-publication, leaving its
    claim live: the reviewer is momentarily HELD, so the next submission
    registers ``candidate_queued`` behind it."""

    healthy = slot.publisher.ensure

    def dying_ensure(*args: Any, **kwargs: Any) -> Any:
        raise KeyboardInterrupt

    slot.publisher.ensure = dying_ensure  # type: ignore[method-assign]
    with pytest.raises(KeyboardInterrupt):
        await slot.turns.release_next_candidate("demo")
    slot.publisher.ensure = healthy  # type: ignore[method-assign]


@pytest.mark.asyncio
async def test_the_release_pass_walks_past_an_occupied_head_to_the_slot_owner(
    slot: SlotFlow,
) -> None:
    """The slot owner's corrected head was durably queued BEHIND the
    waiting head (it registered while a claim was in flight). The head is
    still the head -- ``next_releasable_candidate`` names it -- but the
    release pass, told "occupied" by the head's publication, tries the
    next pending wake, whose publication reuses the open pull request."""

    await _occupy_with_an_unmerged_candidate(slot)
    waiter = await slot.submit("ENG-22", CANDIDATES["ENG-22"])
    assert waiter.delivery.reason == SLOT_OCCUPIED
    await _hold_the_reviewer_with_a_dying_release(slot)
    assert dict(slot.wakes())["ENG-22"] == "claimed"

    slot.push(501, CORRECTED_ENG_21)
    corrected = await slot.submit("ENG-21", CORRECTED_ENG_21)
    assert corrected.intake == "clear"
    assert corrected.delivery.reason == CANDIDATE_QUEUED
    _expire_claims(slot)

    head = slot.flow.merger.next_releasable_candidate("demo")
    assert head is not None
    assert head.event_id == waiter.event.event_id

    released = await slot.turns.release_next_candidate("demo")

    assert isinstance(released, ReleaseOutcome)
    assert released.event_id == corrected.event.event_id
    assert released.delivered is True
    assert slot.open_numbers() == [501]
    assert len(slot.create_calls) == 1
    # The head kept its row and its place.
    assert slot.wakes() == [
        ("ENG-21", "completed"),
        ("ENG-22", "pending"),
        ("ENG-21", "delivered"),
    ]
    outcome = await slot.review("ENG-21", corrected, defect=False)
    assert outcome.kind == "merged", outcome
    assert slot.open_numbers() == [502]
    assert slot.create_calls[-1]["head_ref"] == "feature/eng-22"


@pytest.mark.asyncio
async def test_an_open_pull_request_with_no_harness_record_never_holds_the_slot(
    slot: SlotFlow,
) -> None:
    """INFRA-532 (was the INFRA-372 / #316 adoption shape): pull request
    #900 is open on ENG-21's branch but NO durable Harness record names it
    -- somebody opened it by hand. It is invisible: ENG-22 is neither held
    behind it nor told about it, publishes its own pull request and is
    delivered, and #900 is never closed or commented on."""

    slot.open(900, branch_for("ENG-21"), "e0" * 20)

    submitted = await slot.submit("ENG-22", CANDIDATES["ENG-22"])

    assert submitted.intake == "clear"
    assert submitted.stray_pr_numbers == ()
    assert submitted.delivery.delivered is True
    assert [call["head_ref"] for call in slot.create_calls] == ["feature/eng-22"]
    assert sorted(slot.open_numbers()) == [501, 900]
    assert slot.wakes() == [("ENG-22", "delivered")]
    assert slot.github.close_calls == []


@pytest.mark.asyncio
async def test_a_refused_journal_row_never_fences_the_owners_corrected_head(
    slot: SlotFlow,
) -> None:
    """Today's #316 shape exactly: the slot owner's journal row was
    durably ``refused`` (its pull request number cleared) while its pull
    request is still open. Its corrected head, submitted behind a waiting
    head, still adopts the open pull request -- journal history decides
    nothing."""

    await _occupy_with_an_unmerged_candidate(slot)
    row = slot.database.execute(
        "SELECT publication_id FROM candidate_pull_requests WHERE head_ref = ?",
        (branch_for("ENG-21"),),
    ).fetchone()
    PullPublicationJournal(slot.database).refuse_published(
        str(row["publication_id"]),
        project_key="demo",
        repository=REPOSITORY,
        head_ref=branch_for("ENG-21"),
        head_sha=CANDIDATES["ENG-21"],
        base_ref="main",
        pr_number=501,
        reason="pull_request_head_mismatch",
    )
    waiter = await slot.submit("ENG-22", CANDIDATES["ENG-22"])
    assert waiter.delivery.reason == SLOT_OCCUPIED
    slot.push(501, CORRECTED_ENG_21)

    corrected = await slot.submit("ENG-21", CORRECTED_ENG_21)

    assert corrected.delivery.delivered is True
    assert slot.open_numbers() == [501]
    assert len(slot.create_calls) == 1
    assert dict(slot.wakes())["ENG-22"] == "pending"


@pytest.mark.asyncio
async def test_the_same_owner_queued_behind_the_head_is_adopted_by_the_release_pass(
    slot: SlotFlow,
) -> None:
    """ENG-21's Harness-opened pull request #900 holds the slot, with its
    owner durably QUEUED behind the waiting head: the release pass
    reaches it."""

    slot.open_harness(900, branch_for("ENG-21"), CANDIDATES["ENG-21"])
    waiter = await slot.submit("ENG-22", CANDIDATES["ENG-22"])
    assert waiter.delivery.reason == SLOT_OCCUPIED
    await _hold_the_reviewer_with_a_dying_release(slot)
    owner = await slot.submit("ENG-21", CANDIDATES["ENG-21"])
    assert owner.delivery.reason == CANDIDATE_QUEUED
    _expire_claims(slot)

    released = await slot.turns.release_next_candidate("demo")

    assert isinstance(released, ReleaseOutcome)
    assert released.event_id == owner.event.event_id
    assert released.delivered is True
    assert slot.create_calls == []
    assert slot.wakes() == [("ENG-22", "pending"), ("ENG-21", "delivered")]


@pytest.mark.asyncio
async def test_a_historical_published_row_never_jumps_the_queue(
    slot: SlotFlow,
) -> None:
    """ENG-23 once published #501, which was then closed WITHOUT merging
    (its journal row stays ``published`` forever). ENG-21 owns the open
    #502. ENG-23's new head is an ordinary waiter: it gets the same
    "occupied" answer, keeps its place behind ENG-22, and the real owner
    -- queued last -- is still the one the pass delivers.

    INFRA-462: #501 is closed by INFRA-443's settlement of ENG-23's
    corrections verdict rather than by the test's own hand, which is the
    production way this file's "closed without merging" history is made
    now."""

    first23 = await slot.submit("ENG-23", CANDIDATES["ENG-23"])
    assert slot.open_numbers() == [501]
    outcome = await slot.review("ENG-23", first23, defect=True)
    assert outcome.kind == "corrections_required", outcome
    assert slot.open_numbers() == []
    journal23 = slot.database.execute(
        "SELECT state, pr_number FROM candidate_pull_requests WHERE head_sha = ?",
        (CANDIDATES["ENG-23"],),
    ).fetchone()
    assert (str(journal23["state"]), int(journal23["pr_number"])) == ("published", 501)
    first21 = await slot.submit("ENG-21", CANDIDATES["ENG-21"])
    assert slot.open_numbers() == [502]
    slot.github.merge_error = MergeBlocked("base moved")
    try:
        outcome = await slot.review("ENG-21", first21, defect=False)
    finally:
        slot.github.merge_error = None
    assert outcome.kind == "blocked", outcome
    waiter = await slot.submit("ENG-22", CANDIDATES["ENG-22"])
    assert waiter.delivery.reason == SLOT_OCCUPIED

    again23 = await slot.submit("ENG-23", "c9" * 20)
    assert again23.delivery.reason == SLOT_OCCUPIED

    await _hold_the_reviewer_with_a_dying_release(slot)
    slot.push(502, CORRECTED_ENG_21)
    corrected = await slot.submit("ENG-21", CORRECTED_ENG_21)
    assert corrected.delivery.reason == CANDIDATE_QUEUED
    _expire_claims(slot)

    released = await slot.turns.release_next_candidate("demo")

    assert isinstance(released, ReleaseOutcome)
    assert released.event_id == corrected.event.event_id
    assert released.delivered is True
    assert slot.open_numbers() == [502]
    assert len(slot.create_calls) == 2
    assert slot.wakes()[-3:] == [
        ("ENG-22", "pending"),
        ("ENG-23", "pending"),
        ("ENG-21", "delivered"),
    ]


@pytest.mark.asyncio
async def test_the_release_walk_is_bounded_and_its_replay_writes_nothing_new(
    slot: SlotFlow,
) -> None:
    """More waiters than ``RELEASE_WALK_LIMIT``: one pass asks publication
    about exactly that many, reports the head's own outcome, and a second
    pass leaves the same rows, the same events and the same journal."""

    slot.open_harness(900, "feature/somebody-else", "e0" * 20)
    results = []
    for index in range(RELEASE_WALK_LIMIT + 2):
        issue_id = f"ENG-{40 + index}"
        results.append(await slot.submit(issue_id, f"{index:02x}" * 20))
        assert results[-1].delivery.reason == SLOT_OCCUPIED

    calls: list[str] = []
    healthy = slot.publisher.ensure

    def counting(*args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs["head_ref"])
        return healthy(*args, **kwargs)

    slot.publisher.ensure = counting  # type: ignore[method-assign]
    first = await slot.turns.release_next_candidate("demo")

    assert isinstance(first, ReleaseOutcome)
    assert first.event_id == results[0].event.event_id
    assert first.reason == SLOT_OCCUPIED
    assert calls == [f"feature/eng-{40 + index}" for index in range(RELEASE_WALK_LIMIT)]

    rows = _stable_wake_rows(slot)
    events = slot.event_count()
    journal = slot.database.scalar("SELECT COUNT(*) FROM candidate_pull_requests")
    again = await slot.turns.release_next_candidate("demo")

    assert isinstance(again, ReleaseOutcome)
    assert again.event_id == first.event_id
    assert _stable_wake_rows(slot) == rows
    assert slot.event_count() == events
    assert (
        slot.database.scalar("SELECT COUNT(*) FROM candidate_pull_requests") == journal
    )
    assert slot.create_calls == []
    assert slot.open_numbers() == [900]


class _UnreachableAppServer:
    """The reviewer runtime is down: every start fails."""

    def __init__(self) -> None:
        self.starts = 0

    async def start(self) -> None:
        self.starts += 1
        raise RuntimeError("codex app-server unavailable")

    async def close(self) -> None:
        return None


def _catchup_session(slot: SlotFlow, rpc: Any) -> Any:
    from types import SimpleNamespace

    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.merger_session import MergerSession

    flow = SimpleNamespace(merger=slot.flow.merger, turns=slot.turns, rpc=rpc)
    return MergerSession(
        flow,  # type: ignore[arg-type]
        ["demo"],
        events=EventStore(slot.database),
        database=slot.database,
        is_review_active=lambda: False,
        catchup_interval=0.0,
        now=lambda: NOW,
    )


@pytest.mark.asyncio
async def test_a_waiting_candidate_publishes_when_the_slot_frees_with_codex_down(
    slot: SlotFlow,
) -> None:
    """Publication is GitHub + SQLite only, so the tick retries it BEFORE
    opening the App Server. While the slot is occupied the pass costs no
    session open at all; once the slot frees the waiting candidate's pull
    request is published even though the App Server cannot start."""

    await _occupy_with_an_unmerged_candidate(slot)
    waiter = await slot.submit("ENG-22", CANDIDATES["ENG-22"])
    assert waiter.delivery.reason == SLOT_OCCUPIED
    rpc = _UnreachableAppServer()
    session = _catchup_session(slot, rpc)
    events = slot.event_count()

    await session._admission_catchup()

    # Still occupied: no App Server start, no session events, no writes.
    assert rpc.starts == 0
    assert slot.event_count() == events
    assert slot.open_numbers() == [501]
    assert dict(slot.wakes())["ENG-22"] == "pending"

    slot.close_pull(501)
    await session._admission_catchup()

    assert slot.open_numbers() == [502]
    assert slot.create_calls[-1]["head_ref"] == "feature/eng-22"
    assert rpc.starts == 1
    # The wake is untouched for the ordinary release once Codex is back.
    assert dict(slot.wakes())["ENG-22"] == "pending"
    journal = slot.database.execute(
        "SELECT state, pr_number FROM candidate_pull_requests WHERE head_ref = ?",
        (branch_for("ENG-22"),),
    ).fetchone()
    assert (str(journal["state"]), int(journal["pr_number"])) == ("published", 502)

    # Codex comes back: the same candidate is delivered against #502.
    released = await slot.turns.release_next_candidate("demo")
    assert isinstance(released, ReleaseOutcome)
    assert released.delivered is True
    assert len(slot.create_calls) == 2


@pytest.mark.asyncio
async def test_a_pull_request_appearing_before_publication_is_a_typed_wait(
    slot: SlotFlow,
) -> None:
    """Competing actor: intake saw NO open pull request (clear), and
    another Harness publication's pull request appears before this
    candidate's publication decision. Publication is the enforcement
    point: typed wait, durable pending row, no second pull request."""

    slot.github.on_list = lambda count: (
        slot.open_harness(777, "feature/other-actor", "f7" * 20)
        if count == 2
        else None
    )

    result = await slot.submit("ENG-22", CANDIDATES["ENG-22"])

    assert result.intake == "clear"
    assert result.delivery.delivered is False
    assert result.delivery.reason == SLOT_OCCUPIED
    assert slot.create_calls == []
    assert slot.open_numbers() == [777]
    assert slot.wakes() == [("ENG-22", "pending")]


@pytest.mark.asyncio
async def test_a_crash_between_registration_and_publication_converges_on_the_tick(
    slot: SlotFlow,
) -> None:
    """Interrupted external action: the process dies after the wake row
    is registered and claimed, before any publication attempt. The claim
    lease expires, the tick requeues it in its original order and
    publishes exactly one pull request."""

    await _occupy_with_an_unmerged_candidate(slot)
    slot.close_pull(501)

    crashed = RuntimeError("process lost before the publication attempt")

    def dying_ensure(*args: Any, **kwargs: Any) -> Any:
        raise KeyboardInterrupt from crashed

    healthy = slot.publisher.ensure
    slot.publisher.ensure = dying_ensure  # type: ignore[method-assign]
    with pytest.raises(KeyboardInterrupt):
        await slot.submit("ENG-22", CANDIDATES["ENG-22"])
    slot.publisher.ensure = healthy  # type: ignore[method-assign]
    assert dict(slot.wakes())["ENG-22"] == "claimed"
    assert slot.create_calls == [slot.create_calls[0]]

    # While the abandoned claim's lease is live nothing is released ...
    assert await slot.turns.release_next_candidate("demo") is None
    # ... and once it expires the ordinary tick converges.
    with slot.database.transaction() as connection:
        connection.execute(
            "UPDATE wake_deliveries SET claim_expires_at = ? WHERE state = 'claimed'",
            ("2026-08-28T00:00:00+00:00",),
        )
    released = await slot.turns.release_next_candidate("demo")

    assert isinstance(released, ReleaseOutcome)
    assert released.delivered is True
    assert slot.open_numbers() == [502]
    assert len(slot.create_calls) == 2
    assert dict(slot.wakes())["ENG-22"] == "delivered"


@pytest.mark.asyncio
async def test_an_out_of_band_pull_request_is_never_named_as_a_stray(
    slot: SlotFlow,
) -> None:
    """INFRA-532: somebody opened #900 out of band while the Harness's
    #501 is open. #900 is invisible: ENG-22 is queued behind #501 alone,
    nothing names #900 as a stray or asks anyone to close it, and once
    #501 merges the queue drains with #900 still open and untouched."""

    await _occupy_with_an_unmerged_candidate(slot)
    slot.open(900, "builder/hand-opened", "9e" * 20)

    queued = await slot.submit("ENG-22", CANDIDATES["ENG-22"])

    assert queued.intake == "queued_open_pull_request"
    assert queued.intake_pr_number == 501
    assert queued.stray_pr_numbers == ()
    assert "900" not in queued.intake_reason
    assert queued.delivery.reason == SLOT_OCCUPIED
    assert queued.delivery.occupied_heads == (
        (branch_for("ENG-21"), CANDIDATES["ENG-21"]),
    )
    assert dict(slot.wakes())["ENG-22"] == "pending"
    assert len(slot.create_calls) == 1

    other = await slot.submit("ENG-23", CANDIDATES["ENG-23"])
    assert other.stray_pr_numbers == ()
    assert other.delivery.reason == SLOT_OCCUPIED

    # The owner's corrected head merges; #900 is never touched.
    slot.push(501, CORRECTED_ENG_21)
    corrected = await slot.submit("ENG-21", CORRECTED_ENG_21)
    assert corrected.delivery.delivered is True
    outcome = await slot.review("ENG-21", corrected, defect=False)
    assert outcome.kind == "merged", outcome
    assert sorted(slot.open_numbers()) == [502, 900]
    assert slot.create_calls[-1]["head_ref"] == "feature/eng-22"
    assert slot.github.close_calls == []


@pytest.mark.asyncio
async def test_a_builder_opened_pull_request_on_its_own_branch_is_never_adopted(
    slot: SlotFlow,
) -> None:
    """INFRA-532 (was: adopted and journaled): a Builder opened #900 for
    its OWN branch at the exact head. The Harness did not open it, so
    publication never adopts, closes or comments on it -- and, since
    GitHub would 422 any create there, never POSTs one either. The
    candidate is one typed wait naming #900 and its clearing step; the
    wait counts no delivery attempt, so it stays withdrawable; replay
    changes nothing; and once a person closes #900 the next tick
    publishes the candidate's own pull request."""

    from hermes_orchestrator.candidate_withdrawal import CandidateWithdrawal

    slot.open(900, branch_for("ENG-21"), CANDIDATES["ENG-21"])

    own = await slot.submit("ENG-21", CANDIDATES["ENG-21"])

    assert own.intake == "clear"
    assert own.delivery.delivered is False
    reason = own.delivery.reason
    assert reason.startswith(
        "publication_pending:foreign_pull_request_at_head: #900 (open, "
    )
    assert "clear: close #900 on GitHub, or candidate-withdraw" in reason
    assert slot.create_calls == []
    assert slot.open_numbers() == [900]
    event_id = own.event.event_id
    assert _attempts(slot) == {event_id: ("pending", 0)}
    journal = "SELECT state, pr_number, reason FROM candidate_pull_requests"
    row = slot.database.execute(journal).fetchone()
    assert (str(row["state"]), row["pr_number"]) == ("pending", None)
    assert str(row["reason"]).startswith("foreign_pull_request_at_head: #900")
    assert slot.github.close_calls == []

    # Replay (the ordinary release tick): the same wait, no POST, no
    # attempt counted, the same wake and journal rows.
    before = (_stable_wake_rows(slot), tuple(slot.database.execute(journal)))
    replayed = await slot.turns.release_next_candidate("demo")
    assert isinstance(replayed, ReleaseOutcome)
    assert replayed.reason == reason
    assert slot.create_calls == []
    assert _attempts(slot) == {event_id: ("pending", 0)}
    assert (_stable_wake_rows(slot), tuple(slot.database.execute(journal))) == before

    # ``candidate-withdraw``'s own compare-and-set still takes the wake
    # (it needs ``attempts = 0``); rolled back so the clearing path below
    # runs on the same state.
    class _RollBack(Exception):
        pass

    withdrawn: list[int] = []
    withdrawal = CandidateWithdrawal(slot.database, None, None)  # type: ignore[arg-type]
    with pytest.raises(_RollBack), slot.database.transaction() as connection:
        withdrawn.append(
            withdrawal._terminalize_wake(
                connection,
                project_key="demo",
                event_id=event_id,
                stamp=NOW.isoformat(),
            )
        )
        raise _RollBack
    assert withdrawn == [1]
    assert _attempts(slot) == {event_id: ("pending", 0)}

    # A person closes #900: the next tick publishes the candidate.
    slot.close_pull(900)
    released = await slot.turns.release_next_candidate("demo")
    assert isinstance(released, ReleaseOutcome)
    assert released.delivered is True
    assert [call["head_ref"] for call in slot.create_calls] == [branch_for("ENG-21")]
    assert slot.open_numbers() == [501]
    assert slot.github.close_calls == []


@pytest.mark.asyncio
async def test_a_foreign_merged_pull_request_at_the_head_names_the_withdraw(
    slot: SlotFlow,
) -> None:
    """INFRA-532: a pull request the Harness did not open already MERGED
    this exact head. Nothing is created or adopted; the wait names #900
    and candidate-withdraw, and counts no attempt."""

    slot.open(900, branch_for("ENG-21"), CANDIDATES["ENG-21"])
    slot.close_pull(900, merged=True, merge_sha="9" * 40)

    own = await slot.submit("ENG-21", CANDIDATES["ENG-21"])

    assert own.delivery.reason == (
        "publication_pending:foreign_pull_request_at_head: #900 (merged, by an "
        "unknown author) is at this exact head and base but the Harness did "
        "not open it; clear: candidate-withdraw this candidate"
    )
    assert slot.create_calls == []
    assert _attempts(slot) == {own.event.event_id: ("pending", 0)}


@pytest.mark.asyncio
async def test_unknown_mergeability_that_becomes_a_conflict_routes_corrections(
    slot: SlotFlow,
) -> None:
    """``queued_mergeability_unknown`` defers nothing silently: the
    candidate is registered and reviewed, and when GitHub then computes a
    CONFLICT the unweakened integration ``validate`` refuses the approval
    to the Reviewer, who sends the Builder corrections. Never a silent
    pending, never a merge."""

    from hermes_orchestrator.merger_turns import SubmissionRejected

    branch = branch_for("ENG-21")
    sha = CANDIDATES["ENG-21"]
    slot.open_harness(900, branch, sha)
    slot.github.full_pulls = {
        900: dataclasses.replace(slot.github.full_pulls[900], mergeable=None)
    }

    queued = await slot.submit("ENG-21", sha)

    assert queued.intake == "queued_mergeability_unknown"
    assert queued.intake_pr_number == 900
    assert queued.delivery.delivered is True
    assert slot.create_calls == []

    slot.github.full_pulls = {
        900: dataclasses.replace(slot.github.full_pulls[900], mergeable=False)
    }
    with pytest.raises(SubmissionRejected, match="mergeable"):
        await slot.review("ENG-21", queued, defect=False)
    assert slot.github.merge_calls == []
    assert dict(slot.wakes())["ENG-21"] == "delivered"

    outcome = await slot.review("ENG-21", queued, defect=True)

    assert outcome.kind == "corrections_required", outcome
    assert slot.wakes() == [("ENG-21", "completed")]
    assert slot.github.merge_calls == []


@pytest.mark.asyncio
async def test_a_terminal_parent_is_still_refused_while_the_slot_is_occupied(
    slot: SlotFlow,
) -> None:
    """The occupied-slot wait never launders a structural refusal: the
    gate ordered AFTER the GitHub gate still runs. Zero wake rows."""

    await _occupy_with_an_unmerged_candidate(slot)
    slot.admit("ENG-22")
    with slot.database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'done' WHERE issue_id = 'ENG-22'"
        )
    wakes, events = slot.wake_rows(), slot.event_count()

    refused = await slot.submit("ENG-22", CANDIDATES["ENG-22"])

    assert refused.intake == "rejected", refused.intake_reason
    assert refused.delivery.reason == "intake_rejected"
    assert slot.wake_rows() == wakes
    assert slot.event_count() == events
    assert len(slot.create_calls) == 1


@pytest.mark.asyncio
async def test_the_cli_queued_result_is_bound_to_the_durable_wake_row(
    slot: SlotFlow,
) -> None:
    """``candidate submit`` never claims "queued" from the delivery
    reason alone. ONE check: the candidate's own wake row durably exists
    in a non-terminal state -- whatever the wait is called, and whether
    or not a tick already claimed or delivered it since."""

    from hermes_orchestrator.cli import _candidate_exit_code, _candidate_queue_entry

    await _occupy_with_an_unmerged_candidate(slot)
    queued = await slot.submit("ENG-22", CANDIDATES["ENG-22"])

    def entry_for(sha: str, reason: str) -> dict[str, Any] | None:
        return _candidate_queue_entry(
            slot.database,
            project_key="demo",
            issue_id="ENG-22",
            candidate_sha=sha,
            intake=queued.intake,
            intake_pr_number=queued.intake_pr_number,
            delivery_reason=reason,
        )

    entry = entry_for(CANDIDATES["ENG-22"], queued.delivery.reason)
    assert entry == {
        "reason": "open_pull_request_occupied",
        "pr_number": 501,
        "durable": True,
        "event_id": queued.event.event_id,
    }
    payload = {"queued": entry, "delivered": False, "handoff_verified": False}
    assert _candidate_exit_code(payload) == 0

    # No durable row for this candidate: never a queued success.
    missing = entry_for("ee" * 20, queued.delivery.reason)
    assert missing is not None and missing["durable"] is False
    assert _candidate_exit_code({**payload, "queued": missing}) == 1
    assert entry_for("ee" * 20, "channel_unavailable") is None

    # Every other wait that leaves the row durably queued is the same
    # success (Codex down, system held, a transient GitHub error, ...).
    for reason in (
        "channel_unavailable",
        "system_held",
        "project_paused",
        "publication_pending:pull_request_head_mismatch",
    ):
        other = entry_for(CANDIDATES["ENG-22"], reason)
        assert other is not None and other["durable"] is True, reason
        assert other["reason"] == reason
        assert _candidate_exit_code({**payload, "queued": other}) == 0

    # A tick claimed / delivered the row between registration and the
    # read: still the Reviewer's, still success.
    for state in ("claimed", "delivered", "admitted"):
        with slot.database.transaction() as connection:
            connection.execute(
                "UPDATE wake_deliveries SET state = ? WHERE event_id = ?",
                (state, queued.event.event_id),
            )
        raced = entry_for(CANDIDATES["ENG-22"], queued.delivery.reason)
        assert raced is not None and raced["durable"] is True, state

    # Terminal states are never "queued".
    for state in ("rejected", "deferred", "publication_refused", "completed"):
        with slot.database.transaction() as connection:
            connection.execute(
                "UPDATE wake_deliveries SET state = ? WHERE event_id = ?",
                (state, queued.event.event_id),
            )
        assert entry_for(CANDIDATES["ENG-22"], "candidate_" + state) is None, state


def test_two_connections_submitting_while_occupied_both_register_in_order(
    tmp_path: Path,
) -> None:
    """Competing mutation: two Builders, two real SQLite connections, two
    different candidates, one occupied slot. Both are registered as
    durable ``pending`` rows (neither is refused, neither creates a pull
    request) and the queue order is their registration order."""

    import asyncio
    import threading

    from hermes_orchestrator.db import Database
    from tests.test_codex_queue import (
        FakeQueueProcessFactory,
        FakeQueueRpc,
        make_merger,
        stored_channel,
    )
    from tests.test_merge import FakeGitHub

    path = tmp_path / "state.db"
    seed = Database.open(path)
    stored_channel(seed)
    seed.close()
    manifest_root = tmp_path / "manifests"
    manifest_root.mkdir()
    seed = Database.open(path)
    seed_harness_pull(
        seed,
        project_key="demo",
        repository=REPOSITORY,
        pr_number=316,
        head_ref="feature/infra-372",
        head_sha="3" * 40,
    )
    seed.close()
    github = FakeGitHub()
    github.open_pulls = (
        open_summary(number=316, head_ref="feature/infra-372", head_sha="3" * 40),
    )
    github.full_pulls = {
        316: open_pull(number=316, head_ref="feature/infra-372", head_sha="3" * 40)
    }
    creates: list[str] = []
    github.create_pull_request = (  # type: ignore[attr-defined]
        lambda *args, **kwargs: creates.append(kwargs["head_ref"])
    )
    barrier = threading.Barrier(2)
    outcomes: dict[str, Any] = {}

    def run(issue_id: str, sha: str) -> None:
        handle = Database.open(path)
        try:
            merger = make_merger(handle)
            factory = FakeQueueProcessFactory()
            factory.rpc = FakeQueueRpc()
            projects = {"demo": merger._projects["demo"]}
            delivery = CodexQueueDelivery(
                channels=merger,
                manifest_root=manifest_root,
                process_factory=factory,
                rpc_factory=lambda: factory.rpc,
                publisher=PullRequestPublisher(
                    github=github,  # type: ignore[arg-type]
                    journal=PullPublicationJournal(handle),
                    custody_resolver=lambda *args, **kwargs: None,
                    harness_opened=harness_ownership(handle),
                ),
                publication_target=lambda project_key: (REPOSITORY, "main"),
            )
            branch = branch_for(issue_id)
            emitter = CandidateEmitter(
                projects=projects,
                git=FakeGitRunner(
                    responses={
                        ("status", "--porcelain"): "",
                        ("rev-parse", "HEAD"): sha + "\n",
                        ("rev-parse", "--abbrev-ref", "HEAD"): branch + "\n",
                        ("fetch", "--", "origin", "main"): "",
                        ("fetch", "--", "origin", branch): "",
                        ("rev-parse", f"origin/{branch}"): sha + "\n",
                        ("merge-base", "HEAD", "origin/main"): BASE + "\n",
                        ("diff", "--name-only", BASE, sha): "src/app.py\n",
                    }
                ),
                manifest_root=manifest_root,
                delivery=delivery,
                now=lambda: NOW,
                intake_gate=CompositeIntakeGate(
                    (
                        GitHubIntakeGate(
                            projects=projects,
                            github=github,  # type: ignore[arg-type]
                            database=handle,
                        ),
                    )
                ),
            )
            barrier.wait(timeout=30)
            try:
                outcomes[issue_id] = asyncio.run(
                    emitter.emit("demo", issue_id, verification=(("t", "ok"),))
                )
            except Exception as error:  # pragma: no cover - failure detail
                outcomes[issue_id] = error
        finally:
            handle.close()

    threads = [
        threading.Thread(target=run, args=(issue_id, CANDIDATES[issue_id]))
        for issue_id in ("ENG-22", "ENG-23")
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert set(outcomes) == {"ENG-22", "ENG-23"}
    for issue_id, result in outcomes.items():
        assert isinstance(result, EmissionResult), (issue_id, result)
        assert result.intake == "queued_open_pull_request"
        assert result.intake_pr_number == 316
        assert result.delivery.delivered is False
        assert result.delivery.reason in (SLOT_OCCUPIED, CANDIDATE_QUEUED)
    assert creates == []

    check = Database.open(path)
    try:
        rows = check.execute(
            "SELECT issue_id, state, claim_token FROM wake_deliveries "
            "ORDER BY created_at ASC, rowid ASC"
        ).fetchall()
        assert sorted(str(row["issue_id"]) for row in rows) == ["ENG-22", "ENG-23"]
        assert {(str(row["state"]), row["claim_token"]) for row in rows} == {
            ("pending", None)
        }
        # FIFO by registration: the release path names the first row.
        head = make_merger(check).next_releasable_candidate("demo")
        assert head is not None
        assert head.issue_id == str(rows[0]["issue_id"])
    finally:
        check.close()


# -- INFRA-447: the owner of the open pull request, at the queue tail ----


def _claim_tokens(slot: SlotFlow) -> dict[str, str | None]:
    """Every wake's live delivery claim, by event id."""

    return {
        str(row["event_id"]): (
            None if row["claim_token"] is None else str(row["claim_token"])
        )
        for row in slot.database.execute(
            "SELECT event_id, claim_token FROM wake_deliveries"
        ).fetchall()
    }


def _attempts(slot: SlotFlow) -> dict[str, tuple[str, int]]:
    """Every wake's durable ``(state, attempts)``, by event id."""

    return {
        str(row["event_id"]): (str(row["state"]), int(row["attempts"]))
        for row in slot.database.execute(
            "SELECT event_id, state, attempts FROM wake_deliveries"
        ).fetchall()
    }


def _creation_order(slot: SlotFlow) -> list[str]:
    """The event ids of every unsettled wake in the order the rows were
    CREATED -- a fact about the queue's depth, never a claim about the
    order releases are offered in (INFRA-442 owns that)."""

    return [
        str(row["event_id"])
        for row in slot.database.execute(
            "SELECT event_id FROM wake_deliveries WHERE project_key = 'demo' "
            "AND state IN ('pending', 'claimed') ORDER BY created_at ASC, rowid ASC"
        ).fetchall()
    ]


async def _owner_at_the_tail_of_a_queue_deeper_than_the_walk(
    slot: SlotFlow,
) -> tuple[list[EmissionResult], EmissionResult, EmissionResult]:
    """Tonight's live shape: ENG-21 owns the one open pull request #501,
    its resubmitted head is queued 22nd of 23 pending, and 21 wakes sit
    ahead of it -- more than twice ``RELEASE_WALK_LIMIT``.

    INFRA-462: the owner is the resubmission of an APPROVED-BUT-UNMERGED
    lane (:func:`_occupy_with_an_unmerged_candidate`), which is the lane
    that still holds an open pull request after INFRA-443. Its position
    in the queue, the 21 non-owners ahead of it and every outcome below
    are unchanged."""

    await _occupy_with_an_unmerged_candidate(slot)
    ahead: list[EmissionResult] = []
    for index in range(RELEASE_WALK_LIMIT + 11):
        waiter = await slot.submit(f"ENG-{40 + index}", f"{index + 16:02x}" * 20)
        assert waiter.delivery.reason == SLOT_OCCUPIED
        ahead.append(waiter)
    await _hold_the_reviewer_with_a_dying_release(slot)
    slot.push(501, CORRECTED_ENG_21)
    corrected = await slot.submit("ENG-21", CORRECTED_ENG_21)
    assert corrected.delivery.reason == CANDIDATE_QUEUED
    behind = await slot.submit("ENG-99", "f1" * 20)
    assert behind.delivery.reason == CANDIDATE_QUEUED
    _expire_claims(slot)

    queue = _creation_order(slot)
    assert len(queue) == 23
    assert queue.index(corrected.event.event_id) == 21
    return ahead, corrected, behind


def _counted(slot: SlotFlow, calls: list[str]) -> None:
    """Record the head ref of every publication attempt."""

    healthy = slot.publisher.ensure

    def counting(*args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs["head_ref"])
        return healthy(*args, **kwargs)

    slot.publisher.ensure = counting  # type: ignore[method-assign]


@pytest.mark.asyncio
async def test_the_release_pass_delivers_the_owner_queued_22nd_of_23(
    slot: SlotFlow,
) -> None:
    """INFRA-447 acceptance (1) and (5), reproducing September 21: the
    sole open pull request is owned by a corrected resubmission whose
    NEW wake sits at the queue tail. INFRA-404's bounded walk asked ten
    wakes, every one answered "slot occupied", and nothing dispatched at
    all for fifty minutes. The pass now goes straight from that answer
    to the pending wake whose branch IS the open pull request's head
    ref, and delivers it."""

    ahead, corrected, behind = await _owner_at_the_tail_of_a_queue_deeper_than_the_walk(
        slot,
    )
    before = _attempts(slot)
    calls: list[str] = []
    _counted(slot, calls)

    released = await slot.turns.release_next_candidate("demo")

    assert isinstance(released, ReleaseOutcome)
    assert released.event_id == corrected.event.event_id
    assert released.delivered is True
    # Publication was asked about the head, then about the OWNER -- not
    # about the ten wakes the walk used to spend the pass on.
    assert calls == [branch_for("ENG-40"), branch_for("ENG-21")]
    assert slot.open_numbers() == [501]
    assert len(slot.create_calls) == 1

    # Acceptance (3): every wake that was neither the head nor the owner
    # keeps its row, its 'pending' state and its attempt count exactly.
    after = _attempts(slot)
    skipped = [result.event.event_id for result in ahead[1:]]
    skipped.append(behind.event.event_id)
    assert len(skipped) == 21
    assert {event_id: after[event_id] for event_id in skipped} == {
        event_id: before[event_id] for event_id in skipped
    }
    assert set(after[event_id][0] for event_id in skipped) == {"pending"}


@pytest.mark.asyncio
async def test_publication_no_longer_still_waits_while_the_owner_is_pending(
    slot: SlotFlow,
) -> None:
    """INFRA-447 acceptance (4): the publication-only walk uses the same
    owner-first rule, so it stops answering "everything is still waiting
    for the slot" -- which is what holds the reviewer session closed --
    while the wake that owns the open pull request is pending at the
    tail."""

    setup = await _owner_at_the_tail_of_a_queue_deeper_than_the_walk(slot)
    ahead, corrected, _behind = setup
    calls: list[str] = []
    _counted(slot, calls)

    assert await slot.turns.publication_still_waits("demo") is False

    assert calls == [branch_for("ENG-40"), branch_for("ENG-21")]
    # Publication adopted the OPEN pull request; it never opened a second
    # one, and the owner is left pending for the ordinary release.
    assert slot.open_numbers() == [501]
    assert len(slot.create_calls) == 1
    assert _attempts(slot)[corrected.event.event_id][0] == "pending"
    assert _attempts(slot)[ahead[-1].event.event_id][0] == "pending"


# -- INFRA-447 correction: the owner is the wake at the open HEAD -------

#: The Builder force-pushes ``feature/eng-21`` a THIRD time, after the
#: corrected candidate's wake was already registered. No wake carries
#: this sha; the branch name still matches the corrected wake's.
FORCE_PUSHED_ENG_21 = "a7" * 20


async def _the_owner_branch_force_pushed_after_registration(
    slot: SlotFlow,
) -> tuple[list[EmissionResult], EmissionResult]:
    """The same deep queue, and then pull request #501's head moves to a
    sha no pending wake carries. Branch-name ownership now names the
    WRONG candidate; head-identity ownership names nobody."""

    setup = await _owner_at_the_tail_of_a_queue_deeper_than_the_walk(slot)
    ahead, corrected, _behind = setup
    slot.push(501, FORCE_PUSHED_ENG_21)
    return ahead, corrected


@pytest.mark.asyncio
async def test_a_force_pushed_head_is_never_mistaken_for_the_owner(
    slot: SlotFlow,
) -> None:
    """INFRA-447 correction (MAJOR-1): matching the occupant on branch
    NAME alone delivered a wake whose candidate is not the open pull
    request's head. Publication then answers
    ``pull_request_head_mismatch`` -- not "slot occupied" -- which ENDS
    the pass, so the bounded walk never ran and the mis-identified wake
    took an attempt for nothing. The occupant is now matched on head
    identity (ref AND sha), so this falls back to INFRA-404's walk."""

    ahead, corrected = await _the_owner_branch_force_pushed_after_registration(slot)
    before = _attempts(slot)
    calls: list[str] = []
    _counted(slot, calls)

    released = await slot.turns.release_next_candidate("demo")

    assert isinstance(released, ReleaseOutcome)
    assert released.event_id == ahead[0].event.event_id
    assert released.delivered is False
    assert released.reason == SLOT_OCCUPIED
    # Exactly today's fallback: the bounded walk, and the owner is not in it.
    assert len(calls) == RELEASE_WALK_LIMIT
    assert branch_for("ENG-21") not in calls
    after = _attempts(slot)
    assert after[corrected.event.event_id] == before[corrected.event.event_id]
    assert after[corrected.event.event_id][0] == "pending"


@pytest.mark.asyncio
async def test_the_slot_still_waits_when_no_pending_wake_is_at_the_open_head(
    slot: SlotFlow,
) -> None:
    """INFRA-447 correction (MAJOR-1), the expensive half: a
    ``pull_request_head_mismatch`` answer is neither "slot occupied" nor
    "graph blocked", so :meth:`publication_still_waits` returned
    ``False`` while the slot was in fact still occupied and nothing could
    be reviewed. ``merger_session`` then drops the project out of the
    "still waiting" set and opens an App Server session -- once per
    catch-up interval, indefinitely (the pacing and the "True means the
    App Server is never opened" half are proved by
    ``tests/test_merger_session.py::
    test_admission_catchup_paces_the_publication_step_on_both_answers``).
    With head identity, no wake owns the moved head, the walk runs, every
    answer is "slot occupied", and the honest answer is ``True``."""

    _ahead, corrected = await _the_owner_branch_force_pushed_after_registration(slot)
    before = _attempts(slot)
    calls: list[str] = []
    _counted(slot, calls)

    assert await slot.turns.publication_still_waits("demo") is True

    assert len(calls) == RELEASE_WALK_LIMIT
    assert branch_for("ENG-21") not in calls
    assert _attempts(slot)[corrected.event.event_id] == (
        before[corrected.event.event_id]
    )
    # Nothing was published around the occupied slot.
    assert slot.open_numbers() == [501]
    assert len(slot.create_calls) == 1


@pytest.mark.asyncio
async def test_the_owner_is_reached_behind_a_pull_request_listed_first(
    slot: SlotFlow,
) -> None:
    """INFRA-447 correction (MINOR-1): the occupying slot is single, but
    the rule is enforced by the very check that reports it, so a
    hand-opened pull request can sit beside the Harness one -- and
    reporting only the FIRST one GitHub listed silently disabled the
    whole fix. Every local open head is reported now, so the owner is
    still reached second instead of being buried past the walk's limit."""

    setup = await _owner_at_the_tail_of_a_queue_deeper_than_the_walk(slot)
    _ahead, corrected, _behind = setup
    slot.open(777, "feature/by-hand", "0c" * 20)
    # GitHub lists the hand-opened pull request first.
    slot.github.open_pulls = tuple(reversed(slot.github.open_pulls))
    assert slot.open_numbers() == [777, 501]
    calls: list[str] = []
    _counted(slot, calls)

    await slot.turns.release_next_candidate("demo")

    assert calls[:2] == [branch_for("ENG-40"), branch_for("ENG-21")]
    assert corrected.event.event_id in _attempts(slot)


# -- INFRA-447 correction: the owner cannot publish either -------------


async def _a_second_pull_request_at_the_owners_exact_head(
    slot: SlotFlow,
) -> tuple[list[EmissionResult], EmissionResult]:
    """The same deep queue, and then a SECOND pull request carrying pull
    request #501's exact head identity.

    GitHub allows that shape and this codebase supports it on purpose:
    ``candidate_pull_requests``' UNIQUE key includes ``base_ref``
    because "the same exact head proposed at two different bases is two
    distinct, unambiguous candidates", and a closed pull request beside
    an open one does it too (modelled here: #778 is closed, so #501 is
    still the only open pull request and the only occupant of the slot).
    Exact-head discovery then refuses to choose
    (``github.discover_pull_request`` -> ``MergeAmbiguous``), which the
    publisher reports as a retryable ``publication_pending:`` answer.
    """

    setup = await _owner_at_the_tail_of_a_queue_deeper_than_the_walk(slot)
    ahead, corrected, _behind = setup
    slot.open(778, branch_for("ENG-21"), CORRECTED_ENG_21)
    slot.close_pull(778)
    assert slot.open_numbers() == [501]
    return ahead, corrected


@pytest.mark.asyncio
async def test_an_owner_that_cannot_publish_either_does_not_end_the_pass(
    slot: SlotFlow,
) -> None:
    """INFRA-447 correction (MAJOR-2): reaching the owner is not the same
    as the owner being publishable. Any ``publication_pending:`` answer
    from the owner-first jump other than "slot occupied" used to be
    returned as the pass's own outcome, which ENDED the pass after two
    asks while the slot was demonstrably still held -- the same fault
    MAJOR-1 fixed, through a different reason string. An owner that
    cannot publish either is now advisory: it is added to the pass's
    tried set and the bounded walk carries on.

    The pass also cannot spin: the owner is asked exactly ONCE even
    though the head's publication names it again on every later step,
    because ``tried`` grows by one per iteration and an owner already in
    it is not returned -- so the walk's ``RELEASE_WALK_LIMIT`` asks are
    the whole cost, and the owner pays exactly one attempt for its one
    real publication try (never one per inspection)."""

    ahead, corrected = await _a_second_pull_request_at_the_owners_exact_head(slot)
    before = _attempts(slot)
    calls: list[str] = []
    _counted(slot, calls)

    released = await slot.turns.release_next_candidate("demo")

    # The pass reports the head's own honest answer: the slot is held.
    assert isinstance(released, ReleaseOutcome)
    assert released.event_id == ahead[0].event.event_id
    assert released.delivered is False
    assert released.reason == SLOT_OCCUPIED
    # Head, then the owner, then the walk went ON -- it did not stop at two.
    assert calls[:3] == [
        branch_for("ENG-40"),
        branch_for("ENG-21"),
        branch_for("ENG-41"),
    ]
    assert len(calls) == RELEASE_WALK_LIMIT
    assert calls.count(branch_for("ENG-21")) == 1
    # Nothing was published around the occupied slot.
    assert slot.open_numbers() == [501]
    assert len(slot.create_calls) == 1
    after = _attempts(slot)
    assert after[corrected.event.event_id][0] == "pending"
    assert after[corrected.event.event_id][1] == (
        before[corrected.event.event_id][1] + 1
    )
    # Every wake the pass only looked at keeps its row byte for byte.
    untouched = [result.event.event_id for result in ahead[RELEASE_WALK_LIMIT - 1 :]]
    assert len(untouched) == 12
    assert {event_id: after[event_id] for event_id in untouched} == {
        event_id: before[event_id] for event_id in untouched
    }


@pytest.mark.asyncio
async def test_the_slot_still_waits_when_the_owner_cannot_publish_either(
    slot: SlotFlow,
) -> None:
    """INFRA-447 correction (MAJOR-2), the expensive half: the owner's
    non-"occupied" ``publication_pending:`` answer used to make
    :meth:`publication_still_waits` claim nothing was waiting while the
    one slot was still held, so ``merger_session`` dropped the project
    out of the "still waiting" set and opened an App Server session once
    per catch-up interval, forever. The honest answer is ``True``: the
    slot is held, the owner cannot take it yet, and every other
    candidate is still waiting for it."""

    _ahead, corrected = await _a_second_pull_request_at_the_owners_exact_head(slot)
    before = _attempts(slot)
    calls: list[str] = []
    _counted(slot, calls)

    assert await slot.turns.publication_still_waits("demo") is True

    assert calls[:3] == [
        branch_for("ENG-40"),
        branch_for("ENG-21"),
        branch_for("ENG-41"),
    ]
    assert len(calls) == RELEASE_WALK_LIMIT
    assert calls.count(branch_for("ENG-21")) == 1
    assert slot.open_numbers() == [501]
    assert len(slot.create_calls) == 1
    after = _attempts(slot)
    assert after[corrected.event.event_id][0] == "pending"
    assert after[corrected.event.event_id][1] == (
        before[corrected.event.event_id][1] + 1
    )


# -- INFRA-447: a latched head fences every other candidate -------------


async def _a_latched_queue_head_fencing_every_other_candidate(
    slot: SlotFlow,
) -> tuple[list[EmissionResult], EmissionResult]:
    """The same deep queue, and then the queue HEAD is durably latched
    ``admission_identity_ambiguous`` -- INFRA-380 correction 9f9842ef's
    identity fence, journaled exactly as the production sink
    (``merge_flow.wake_admission_journal``) writes it.

    While that latch stands, ``CodexMerger.register_wake`` refuses every
    OTHER candidate ``predecessor_ambiguous`` (``codex_merger.py:4490-
    4504``) -- before any claim and before publication is consulted at
    all -- so the only candidate whose publication is even asked is the
    latched head itself, which answers "the slot is occupied".
    """

    setup = await _owner_at_the_tail_of_a_queue_deeper_than_the_walk(slot)
    ahead, corrected, _behind = setup
    head_id = ahead[0].event.event_id
    wake_admission_journal(slot.database, slot.flow.events)(
        "demo",
        "wake_admission.retry_pending",
        head_id,
        {"event_id": head_id, "reason": "admission_identity_ambiguous"},
    )
    assert slot.open_numbers() == [501]
    return ahead, corrected


@pytest.mark.asyncio
async def test_the_slot_still_waits_behind_a_latched_identity_ambiguous_head(
    slot: SlotFlow,
) -> None:
    """INFRA-447 third-round finding (MAJOR-1), the third route into the
    same defect: with the slot occupied, the queue head durably latched
    ``admission_identity_ambiguous`` and any other candidate pending,
    every candidate but the head is refused ``predecessor_ambiguous``.
    That reason is neither "slot occupied" nor "graph blocked" nor
    owner-derived, so :meth:`publication_still_waits` answered ``False``
    while the one slot was demonstrably still held -- and
    ``merger_session`` then opened an App Server session once per
    catch-up interval, forever. It means exactly what ``graph_blocked``
    means here (refused before any claim, keeps its row and its place,
    and the candidates around it are still waiting for the slot), so it
    is stepped over and the honest answer is ``True``.

    INFRA-431: no wake in this pass pays an attempt. The fenced ones are
    refused before any claim; the head DID take a claim for its one real
    publication try, and that try answered ``open_pull_request_occupied``
    -- the candidate waiting its turn -- so the claim is handed back
    uncounted and the head stays withdrawable."""

    ahead, corrected = await _a_latched_queue_head_fencing_every_other_candidate(slot)
    before = _attempts(slot)
    calls: list[str] = []
    _counted(slot, calls)

    assert await slot.turns.publication_still_waits("demo") is True

    # The pass terminates, and the fence means only the latched head's
    # publication was ever asked.
    assert calls == [branch_for("ENG-40")]
    assert slot.open_numbers() == [501]
    assert len(slot.create_calls) == 1
    after = _attempts(slot)
    head_id = ahead[0].event.event_id
    assert after[head_id][0] == "pending"
    # INFRA-431: claimed and released -- no claim token left behind --
    # with the counter standing still, because an occupied slot is not a
    # failed delivery.
    assert after[head_id][1] == before[head_id][1]
    assert _claim_tokens(slot)[head_id] is None
    # Every fenced wake -- the owner of the open pull request included --
    # keeps its row byte for byte: refused, never attempted.
    fenced = [
        corrected.event.event_id,
        *(result.event.event_id for result in ahead[1:]),
    ]
    assert {event_id: after[event_id] for event_id in fenced} == {
        event_id: before[event_id] for event_id in fenced
    }
    assert after[corrected.event.event_id][0] == "pending"
