"""INFRA-401: administrative wake delivery for an interim Claude Reviewer.

Every scenario starts from the production shape of the 2026-09-20 outage:
the real candidate emitter registers a wake through the real
``CodexMerger``/``CodexQueueDelivery`` over a migrated SQLite database
while a Reviewer double refuses every turn start like the usage-exhausted
Codex App Server, leaving a ``pending`` row with attempts, a stale
dispatch receipt and a ``wake_admission.retry_pending`` journal entry.

The operation is then driven through its real entry point, ``cli.main``,
on the CLI's OWN database connection, and followed through the real
``MergerTurnService.submit_review`` (GitHub and git doubled) exactly as
an independent Claude Reviewer session would settle it.
"""

from __future__ import annotations

import asyncio
import getpass
import json
import stat
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hermes_orchestrator.administrative_wake_delivery import (
    ADMINISTRATIVE_DELIVERY_EVENT,
    PRECONDITION_RECORDED_FAILURE,
    PRECONDITION_RUNTIME_NOT_CODEX,
    AdministrativeDeliveryRefused,
    AdministrativeWakeDeliveries,
)
from hermes_orchestrator.codex_desktop_ipc import OwnerStartOutcome
from hermes_orchestrator.codex_merger import CodexMerger
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.manifests import read_manifest_snapshot
from hermes_orchestrator.merge_flow import wake_admission_journal
from hermes_orchestrator.merger_session import MergerSession
from tests.integration.test_fable_ready_acceptance import (
    REPOSITORY,
    SHA_A,
    SHA_B,
    ProductionShapedFlow,
    merge_sha_for,
)
from tests.pull_request_ownership_fixtures import every_pull_request_harness_opened
from tests.test_cli import invoke
from tests.test_merger_turns import (
    _pause_project_now,
    _replace_channel,
    _replace_channel_durably,
    _submission,
    _wind_down_now,
)
from tests.test_merger_turns import flow as flow

PROJECT = "demo"
THREAD = "thr_legacy"
GENERATION = 1
REASON = "Codex has no usage; the interim Claude Reviewer takes this wake"

#: Every table the operation may touch, dumped whole for zero-write proofs.
_TABLES = ("wake_deliveries", "reviewer_channels", "submitted_verdicts", "reviews")


class _DeadCodex:
    """The Reviewer owner double for a usage-exhausted Codex: every turn
    start is refused, nothing is ever admitted."""

    def __init__(self) -> None:
        self.starts: list[tuple[str, str]] = []
        self.admitted: list[tuple[str, str]] = []

    async def start(
        self, thread_id: str, message: str, *, cwd: str | None = None
    ) -> OwnerStartOutcome:
        self.starts.append((thread_id, message))
        return OwnerStartOutcome(False, None, "turn_start_refused: usage limit reached")


def _kill_codex(flow: ProductionShapedFlow) -> _DeadCodex:
    dead = _DeadCodex()
    flow.delivery._owner_start = dead
    flow.delivery._journal = wake_admission_journal(flow.database, flow.events)
    return dead


async def _undeliverable(
    flow: ProductionShapedFlow, issue: str, sha: str, pr_number: int, *, publish=True
) -> Any:
    """Emit one candidate against the dead Codex: the wake stays
    ``pending`` with its failure journaled.

    The production shape of that failure includes a PUBLISHED pull
    request: the ordinary delivery publishes the candidate in its
    preflight (``reviewer_delivery_preflight._publication_refusal``)
    BEFORE it renders or starts a turn, so a wake left ``pending`` by a
    refused turn start already has its own pull request. ``publish=False``
    is the INFRA-404 shape instead: the candidate is still waiting for
    its pull-request slot, so no publication row is journaled yet.
    """

    flow.stage(issue, sha, pr_number=pr_number)
    emitted = await flow.emitter.emit(PROJECT, issue, verification=(("t", "ok"),))
    assert emitted.delivery.delivered is False
    if publish:
        _publish(flow, emitted.event.event_id, sha, pr_number=pr_number)
    return emitted


def _branch_of(flow: ProductionShapedFlow, event_id: str) -> str:
    """The head ref the wake was registered with -- the immutable
    manifest's own branch, which is exactly what the publisher uses."""

    return str(
        flow.database.scalar(
            "SELECT branch FROM wake_deliveries WHERE project_key = ? "
            "AND event_id = ?",
            (PROJECT, event_id),
        )
    )


def _claim_publication(
    flow: ProductionShapedFlow, event_id: str, sha: str, head_ref: str | None = None
) -> Any:
    """A real ``PullPublicationJournal`` claim on the exact identity the
    ordinary delivery publishes: the project's configured repository and
    integration branch, the manifest's branch and this candidate's sha."""

    from hermes_orchestrator.github import PullPublicationJournal

    head_ref = head_ref or _branch_of(flow, event_id)
    return PullPublicationJournal(flow.database).claim(
        PROJECT,
        REPOSITORY,
        head_ref,
        sha,
        base_ref="main",
        first_event_id=event_id,
        request={
            "head_ref": head_ref,
            "base_ref": "main",
            "head_sha": sha,
            "title": event_id,
            "body": "",
        },
    )


def _publish(
    flow: ProductionShapedFlow,
    event_id: str,
    sha: str,
    *,
    pr_number: int,
    head_ref: str | None = None,
) -> None:
    """Journal this candidate's pull request as ``published``, exactly as
    the delivery preflight's publisher does. Idempotent: an identity that
    is already published is left alone."""

    from hermes_orchestrator.github import PullPublicationJournal

    journal = PullPublicationJournal(flow.database)
    claim = _claim_publication(flow, event_id, sha, head_ref)
    if claim.token is None:
        return
    journal.mark_attempted(claim.publication.publication_id, token=claim.token)
    journal.complete(
        claim.publication.publication_id,
        token=claim.token,
        pr_number=pr_number,
        response={"number": pr_number},
    )


def _cli_arguments(flow: ProductionShapedFlow) -> list[str]:
    """``--repo-root``/``--state-dir`` whose state directory IS the flow's
    own, with a second configured project for the wrong-project case."""

    root = flow.root / "cli"
    config = root / "config"
    config.mkdir(parents=True, exist_ok=True)
    (flow.root / "other-repo").mkdir(exist_ok=True)
    (config / "projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {flow.root / 'repo'}\n"
        "    integration_branch: main\n"
        f"    github_repo: {REPOSITORY}\n"
        "  other:\n"
        "    linear_team: OTH\n"
        f"    repo_path: {flow.root / 'other-repo'}\n"
        "    integration_branch: main\n"
        "    github_repo: acme/other\n",
        encoding="utf-8",
    )
    (config / "policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n", encoding="utf-8"
    )
    prompts = root / "prompts"
    prompts.mkdir(exist_ok=True)
    for name in ("claude-lead.md", "claude-harness.md", "codex-merger.md"):
        (prompts / name).write_text(f"# {name}\n", encoding="utf-8")
    return ["--repo-root", str(root), "--state-dir", str(flow.root)]


def _deliver(
    flow: ProductionShapedFlow,
    *,
    project: str = PROJECT,
    event: str,
    candidate: str,
    reason: str = REASON,
    operator: str = "lead:max-a",
) -> Any:
    return invoke(
        [
            *_cli_arguments(flow),
            "wake-deliver-administrative",
            "--project",
            project,
            "--event",
            event,
            "--candidate",
            candidate,
            "--reason",
            reason,
            "--operator",
            operator,
            "--json",
        ]
    )


def _dump(flow: ProductionShapedFlow) -> dict[str, Any]:
    dumped: dict[str, Any] = {
        table: [
            dict(row)
            for row in flow.database.execute(
                f"SELECT * FROM {table} ORDER BY rowid"
            ).fetchall()
        ]
        for table in _TABLES
    }
    dumped["wake_events"] = [
        tuple(row)
        for row in flow.database.execute(
            "SELECT event_type, aggregate_id, payload_json FROM events "
            "WHERE aggregate_type = 'wake_delivery' ORDER BY sequence"
        ).fetchall()
    ]
    dumped["events_total"] = flow.database.scalar("SELECT count(*) FROM events")
    return dumped


def _receipts(flow: ProductionShapedFlow) -> list[Path]:
    return sorted(
        (flow.root / "receipts" / "administrative-wake-delivery").glob("*.json")
    )


def _wake(flow: ProductionShapedFlow, event_id: str) -> dict[str, Any]:
    return dict(
        flow.database.execute(
            "SELECT * FROM wake_deliveries WHERE project_key = ? AND event_id = ?",
            (PROJECT, event_id),
        ).fetchone()
    )


def _administrative_events(flow: ProductionShapedFlow) -> list[dict[str, Any]]:
    return [
        json.loads(row["payload_json"])
        for row in flow.database.execute(
            "SELECT payload_json FROM events WHERE event_type = ? ORDER BY sequence",
            (ADMINISTRATIVE_DELIVERY_EVENT,),
        ).fetchall()
    ]


def _live_merger(
    flow: ProductionShapedFlow, database: Database | None = None
) -> CodexMerger:
    """The daemon's merger on the wall clock, so the claim it takes is
    LIVE when the operator's command (also on the wall clock) runs."""

    return CodexMerger(
        rpc=flow.rpc,
        database=database or flow.database,
        projects=flow.projects,
        prompt_file=Path("prompts/codex-merger.md"),
        now=lambda: datetime.now(UTC),
    )


def _claim(flow: ProductionShapedFlow, merger: CodexMerger, event: Any) -> str:
    snapshot = read_manifest_snapshot(
        Path(event.manifest_path), root=flow.manifest_root
    )
    registration = merger.register_wake(PROJECT, event, manifest=snapshot)
    assert registration.state == "pending"
    assert registration.claim_token is not None
    return registration.claim_token


# ----------------------------------------------------------------------
# Normal success and replay
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pending_wake_is_delivered_once_and_the_reviewer_reads_it(
    flow: ProductionShapedFlow,
) -> None:
    await flow.merger.ensure_thread(PROJECT)
    _kill_codex(flow)
    emitted = await _undeliverable(flow, "ENG-9", SHA_A, 14)
    event_id = emitted.event.event_id
    before = _wake(flow, event_id)
    assert (before["state"], before["attempts"]) == ("pending", 1)
    assert before["dispatch_key"] is not None
    assert flow.turns.outstanding_wake(PROJECT) is None

    result = await asyncio.to_thread(_deliver, flow, event=event_id, candidate=SHA_A)

    assert result.exit_code == 0, result.output
    delivery = json.loads(result.stdout)["delivery"]
    assert delivery["kind"] == "delivered"
    assert (delivery["thread_id"], delivery["generation"]) == (THREAD, GENERATION)
    assert (delivery["prior_state"], delivery["attempts"]) == ("pending", 1)
    assert delivery["precondition"] == PRECONDITION_RECORDED_FAILURE
    after = _wake(flow, event_id)
    changed = {key for key in after if after[key] != before[key]}
    assert changed == {
        "state",
        "thread_id",
        "generation",
        "updated_at",
        "dispatch_key",
        "dispatch_thread_id",
        "dispatch_generation",
        "dispatched_at",
        "input_digest",
    }
    assert (after["state"], after["thread_id"], after["generation"]) == (
        "delivered",
        THREAD,
        GENERATION,
    )
    # No Codex turn proof is ever fabricated; the stale receipt is gone.
    for column in (
        "claim_token",
        "claim_expires_at",
        "dispatch_key",
        "dispatch_thread_id",
        "dispatch_generation",
        "dispatched_at",
        "input_digest",
        "admission_kind",
        "admission_proof_json",
        "admitted_at",
    ):
        assert after[column] is None, column
    assert after["updated_at"] == delivery["delivered_at"]
    datetime.fromisoformat(delivery["delivered_at"])
    channel = flow.merger.read_channel(PROJECT)
    assert channel is not None
    assert channel.last_delivered_event_id == event_id
    assert channel.last_delivered_candidate_sha == SHA_A
    assert channel.heartbeat_enabled is False
    (journaled,) = _administrative_events(flow)
    assert journaled["delivery_id"] == delivery["delivery_id"]
    assert journaled["operator"] == "lead:max-a"
    # M2: the OS account is recorded beside the free-text operator.
    assert journaled["os_user"] == getpass.getuser() == delivery["os_user"]
    assert journaled["operator_reason"] == REASON
    assert journaled["prior_state"] == "pending"
    # M1: the publication journal's state at delivery time is recorded.
    assert "publication_state" in journaled
    assert "publication_pr_number" in journaled
    # M4: the recorded binding is the current ready channel.
    assert delivery["binding_current"] is True
    # M6: owner-only receipt in an owner-only directory.
    (written,) = _receipts(flow)
    assert stat.S_IMODE(written.stat().st_mode) == 0o600
    assert stat.S_IMODE(written.parent.stat().st_mode) == 0o700
    assert journaled["attempts"] == 1
    assert journaled["cleared_dispatch_key"] == before["dispatch_key"]
    assert journaled["recorded_failure"]["event_type"] == (
        "wake_admission.retry_pending"
    )
    assert journaled["recorded_failure"]["reason"] == "admission_unproven"
    assert journaled["admission_kind"] is None
    (receipt,) = _receipts(flow)
    assert str(receipt) == delivery["receipt_path"]
    written = json.loads(receipt.read_text(encoding="utf-8"))
    assert written["delivery_id"] == delivery["delivery_id"]
    assert written["event_id"] == event_id
    assert written["candidate_sha"] == SHA_A
    assert written["reason"] == REASON

    # The Claude Reviewer's outstanding-wake read returns exactly it.
    assert flow.turns.outstanding_wake(PROJECT) == (emitted.event, "delivered")

    # Replay: the same result, no row, no event, no second receipt.
    settled = _dump(flow)
    replay = await asyncio.to_thread(_deliver, flow, event=event_id, candidate=SHA_A)
    assert replay.exit_code == 0, replay.output
    replayed = json.loads(replay.stdout)["delivery"]
    assert replayed.pop("kind") == "already_delivered"
    assert replayed == {k: v for k, v in delivery.items() if k != "kind"}
    assert _dump(flow) == settled
    assert _receipts(flow) == [receipt]


# ----------------------------------------------------------------------
# Competing mutation: the late daemon claimant
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_claimed_wake_is_delivered_and_the_late_claimant_fails_closed(
    flow: ProductionShapedFlow,
) -> None:
    """The daemon holds a LIVE claim (and has dispatched) when the
    operator delivers. The command wins the row; the daemon's late
    success, failure, dispatch and receipt-clear for the old token all
    lose their own compare-and-set and write nothing."""

    await flow.merger.ensure_thread(PROJECT)
    _kill_codex(flow)
    emitted = await _undeliverable(flow, "ENG-9", SHA_A, 14)
    event_id = emitted.event.event_id
    daemon = _live_merger(flow)
    token = _claim(flow, daemon, emitted.event)
    claimed = _wake(flow, event_id)
    assert claimed["state"] == "claimed"
    assert datetime.fromisoformat(claimed["claim_expires_at"]) > datetime.now(UTC)

    result = await asyncio.to_thread(_deliver, flow, event=event_id, candidate=SHA_A)

    assert result.exit_code == 0, result.output
    delivery = json.loads(result.stdout)["delivery"]
    assert (delivery["kind"], delivery["prior_state"]) == ("delivered", "claimed")
    (journaled,) = _administrative_events(flow)
    assert journaled["prior_claim_held"] is True
    assert journaled["prior_claim_expires_at"] == claimed["claim_expires_at"]
    after = _wake(flow, event_id)
    assert (after["state"], after["claim_token"], after["claim_expires_at"]) == (
        "delivered",
        None,
        None,
    )
    assert after["dispatch_key"] is None
    settled = _dump(flow)

    assert (
        daemon.record_wake_delivery_success(
            PROJECT,
            thread_id=THREAD,
            generation=GENERATION,
            event_id=event_id,
            claim_token=token,
            candidate_sha=SHA_A,
        )
        is False
    )
    daemon.record_wake_attempt_failed(PROJECT, event_id, claim_token=token)
    assert (
        daemon.record_wake_dispatch(
            PROJECT,
            event_id,
            claim_token=token,
            thread_id=THREAD,
            generation=GENERATION,
            input_digest="0" * 64,
        )
        is None
    )
    assert daemon.clear_wake_dispatch(PROJECT, event_id, claim_token=token) is False
    assert _dump(flow) == settled
    assert flow.turns.outstanding_wake(PROJECT) == (emitted.event, "delivered")
    # A later daemon registration of the same wake reports it delivered
    # and claims nothing.
    snapshot = read_manifest_snapshot(
        Path(emitted.event.manifest_path), root=flow.manifest_root
    )
    again = daemon.register_wake(PROJECT, emitted.event, manifest=snapshot)
    assert (again.state, again.claim_token) == ("delivered", None)
    settled_after_register = _dump(flow)
    settled_after_register["reviewer_channels"][0].pop("updated_at")
    settled["reviewer_channels"][0].pop("updated_at")
    assert settled_after_register == settled


@pytest.mark.asyncio
async def test_a_turn_ending_on_the_bound_thread_never_stalls_the_wake(
    flow: ProductionShapedFlow,
) -> None:
    """I1: the daemon held a live claim (an attempt in flight, or an input
    retained in the Codex queue) when the operator delivered. When that
    Codex turn later ends, the turn-ended notification names the very
    thread the wake is now bound to. An administrative delivery has no
    Codex turn of its own, so the wake stays ``delivered``."""

    await flow.merger.ensure_thread(PROJECT)
    _kill_codex(flow)
    emitted = await _undeliverable(flow, "ENG-9", SHA_A, 14)
    event_id = emitted.event.event_id
    _claim(flow, _live_merger(flow), emitted.event)
    result = await asyncio.to_thread(_deliver, flow, event=event_id, candidate=SHA_A)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["delivery"]["prior_state"] == "claimed"
    settled = _dump(flow)

    outcome = await flow.turns.handle_turn(PROJECT, turn_ended_thread_id=THREAD)

    assert (outcome.kind, outcome.event_id) == ("awaiting_submission", event_id)
    assert _wake(flow, event_id)["state"] == "delivered"
    assert _dump(flow) == settled
    assert flow.turns.stalled_wakes(PROJECT) == ()


@pytest.mark.asyncio
async def test_a_stalled_wake_is_delivered_and_is_not_stalled_again(
    flow: ProductionShapedFlow,
) -> None:
    """A wake the ordinary path delivered whose Codex turn ended without a
    verdict is ``stalled``: exactly the stuck state this command clears.
    The journaled stall is the recorded failure that authorizes it."""

    await flow.merger.ensure_thread(PROJECT)
    flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit(PROJECT, "ENG-9", verification=(("t", "ok"),))
    assert emitted.delivery.delivered is True
    event_id = emitted.event.event_id
    _publish(flow, event_id, SHA_A, pr_number=14)
    stalled = await flow.turns.handle_turn(PROJECT, turn_ended_thread_id=THREAD)
    assert stalled.kind == "stalled"
    assert _wake(flow, event_id)["state"] == "stalled"
    _kill_codex(flow)

    result = await asyncio.to_thread(_deliver, flow, event=event_id, candidate=SHA_A)

    assert result.exit_code == 0, result.output
    delivery = json.loads(result.stdout)["delivery"]
    assert (delivery["kind"], delivery["prior_state"]) == ("delivered", "stalled")
    (journaled,) = _administrative_events(flow)
    assert journaled["recorded_failure"]["event_type"] == "merger.turn_stalled"
    after = _wake(flow, event_id)
    assert after["state"] == "delivered"
    assert (after["thread_id"], after["generation"]) == (THREAD, GENERATION)
    for column in ("dispatch_key", "input_digest", "admission_kind", "admitted_at"):
        assert after[column] is None
    settled = _dump(flow)
    again = await flow.turns.handle_turn(PROJECT, turn_ended_thread_id=THREAD)
    assert again.kind == "awaiting_submission"
    assert _dump(flow) == settled
    assert flow.turns.outstanding_wake(PROJECT) == (emitted.event, "delivered")


@pytest.mark.asyncio
async def test_a_claimant_that_delivers_first_makes_the_command_refuse(
    flow: ProductionShapedFlow,
) -> None:
    """The other order of the same race: the daemon's success commits
    first, so the ordinary path owns the delivery and the command
    refuses ``ALREADY_DELIVERED`` with zero writes."""

    await flow.merger.ensure_thread(PROJECT)
    _kill_codex(flow)
    emitted = await _undeliverable(flow, "ENG-9", SHA_A, 14)
    event_id = emitted.event.event_id
    daemon = _live_merger(flow)
    token = _claim(flow, daemon, emitted.event)
    assert daemon.record_wake_delivery_success(
        PROJECT,
        thread_id=THREAD,
        generation=GENERATION,
        event_id=event_id,
        claim_token=token,
        candidate_sha=SHA_A,
    )
    before = _dump(flow)

    result = await asyncio.to_thread(_deliver, flow, event=event_id, candidate=SHA_A)

    assert result.exit_code == 1
    assert json.loads(result.stdout)["refused"] == "ALREADY_DELIVERED"
    assert _dump(flow) == before
    assert _receipts(flow) == []


@pytest.mark.asyncio
async def test_concurrent_command_and_late_claimant_deliver_exactly_once(
    flow: ProductionShapedFlow,
) -> None:
    """Two connections released together: whichever transaction SQLite
    serializes first wins, the other loses, and the wake is delivered
    exactly once -- never by both."""

    await flow.merger.ensure_thread(PROJECT)
    _kill_codex(flow)
    emitted = await _undeliverable(flow, "ENG-9", SHA_A, 14)
    event_id = emitted.event.event_id
    token = _claim(flow, _live_merger(flow), emitted.event)
    barrier = threading.Barrier(2)
    results: dict[str, Any] = {}

    def _claimant() -> None:
        database = Database.open(flow.root / "state.db")
        try:
            merger = _live_merger(flow, database)
            barrier.wait()
            results["claimant"] = merger.record_wake_delivery_success(
                PROJECT,
                thread_id=THREAD,
                generation=GENERATION,
                event_id=event_id,
                claim_token=token,
                candidate_sha=SHA_A,
            )
        finally:
            database.close()

    def _operator() -> None:
        database = Database.open(flow.root / "state.db")
        try:
            service = AdministrativeWakeDeliveries(
                database,
                EventStore(database),
                projects=flow.projects,
                merger_runtime=lambda project_key: "codex",
                manifest_root=flow.manifest_root,
                receipt_root=flow.root,
            )
            barrier.wait()
            try:
                results["operator"] = service.deliver(
                    project_key=PROJECT,
                    event_id=event_id,
                    candidate_sha=SHA_A,
                    reason=REASON,
                ).kind
            except AdministrativeDeliveryRefused as refused:
                results["operator"] = refused.reason_code
        finally:
            database.close()

    threads = [threading.Thread(target=_claimant), threading.Thread(target=_operator)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert (results["claimant"], results["operator"]) in (
        (True, "ALREADY_DELIVERED"),
        (False, "delivered"),
    ), results
    after = _wake(flow, event_id)
    assert (after["state"], after["claim_token"]) == ("delivered", None)
    assert len(_administrative_events(flow)) == (0 if results["claimant"] else 1)
    assert (
        flow.database.scalar(
            "SELECT count(*) FROM wake_deliveries WHERE state = 'delivered'"
        )
        == 1
    )


# ----------------------------------------------------------------------
# Refusals: typed reason, zero writes
# ----------------------------------------------------------------------


def _refused(flow: ProductionShapedFlow, **arguments: Any) -> str:
    before = _dump(flow)
    result = _deliver(flow, **arguments)
    assert result.exit_code == 1, result.output
    document = json.loads(result.stdout)
    assert set(document) == {"refused", "detail"}
    assert _dump(flow) == before
    assert _receipts(flow) == []
    return str(document["refused"])


def test_identity_refusals_write_nothing(flow: ProductionShapedFlow) -> None:
    async def _seed() -> Any:
        await flow.merger.ensure_thread(PROJECT)
        _kill_codex(flow)
        return await _undeliverable(flow, "ENG-9", SHA_A, 14)

    emitted = asyncio.run(_seed())
    event_id = emitted.event.event_id

    # A non-matching sha: another full sha, and an abbreviated one.
    assert _refused(flow, event=event_id, candidate=SHA_B) == "CANDIDATE_MISMATCH"
    assert _refused(flow, event=event_id, candidate=SHA_A[:12]) == (
        "CANDIDATE_NOT_FULL_SHA"
    )
    # A wrong project: configured, but the wake is not its own.
    assert _refused(flow, project="other", event=event_id, candidate=SHA_A) == (
        "WAKE_NOT_FOUND"
    )
    assert _refused(flow, project="absent", event=event_id, candidate=SHA_A) == (
        "UNKNOWN_PROJECT"
    )
    assert _refused(flow, event="evt-never-registered", candidate=SHA_A) == (
        "WAKE_NOT_FOUND"
    )
    assert _refused(flow, event=event_id, candidate=SHA_A, reason="  ") == (
        "REASON_REQUIRED"
    )
    # M2: bounded, one line of plain text -- nothing else reaches the
    # journal or the receipt.
    assert _refused(flow, event=event_id, candidate=SHA_A, reason="x" * 501) == (
        "REASON_INVALID"
    )
    for hostile in ("line one\nline two", "bell\x07", "escape\x1b[31m"):
        assert _refused(flow, event=event_id, candidate=SHA_A, reason=hostile) == (
            "REASON_INVALID"
        )
    assert _refused(flow, event=event_id, candidate=SHA_A, operator="o" * 101) == (
        "REASON_INVALID"
    )
    # Still deliverable afterwards: no refusal consumed anything.
    assert _deliver(flow, event=event_id, candidate=SHA_A).exit_code == 0


def test_codex_runtime_without_a_recorded_failure_is_refused(
    flow: ProductionShapedFlow,
) -> None:
    """A healthy Codex delivery owns its wake: with no journaled failure
    for the exact event the command never pre-empts it. A failure
    journaled for a DIFFERENT event authorizes nothing."""

    async def _seed() -> tuple[Any, Any]:
        await flow.merger.ensure_thread(PROJECT)
        _kill_codex(flow)
        failed = await _undeliverable(flow, "ENG-9", SHA_A, 14)
        # Queued behind nothing, never attempted: its own journal is empty.
        flow.delivery._journal = None
        quiet = await _undeliverable(flow, "ENG-11", SHA_B, 16)
        return failed, quiet

    failed, quiet = asyncio.run(_seed())
    assert (
        flow.database.scalar(
            "SELECT count(*) FROM events WHERE aggregate_id = ? "
            "AND event_type = 'wake_admission.retry_pending'",
            (f"wake:{PROJECT}:{quiet.event.event_id}",),
        )
        == 0
    )

    assert _refused(flow, event=quiet.event.event_id, candidate=SHA_B) == (
        "NO_RECORDED_FAILURE"
    )
    assert _deliver(flow, event=failed.event.event_id, candidate=SHA_A).exit_code == 0


def test_a_catchup_failure_naming_the_exact_event_authorizes_delivery(
    flow: ProductionShapedFlow,
) -> None:
    """The daemon's own ``merger.admission_catchup`` record of a failed
    release for this exact project and event is the other journaled
    failure shape."""

    from hermes_orchestrator.events import EventInput

    async def _seed() -> Any:
        await flow.merger.ensure_thread(PROJECT)
        _kill_codex(flow)
        flow.delivery._journal = None
        return await _undeliverable(flow, "ENG-9", SHA_A, 14)

    emitted = asyncio.run(_seed())
    event_id = emitted.event.event_id
    assert _refused(flow, event=event_id, candidate=SHA_A) == "NO_RECORDED_FAILURE"
    for named, delivered in (("evt-someone-else", False), (event_id, True)):
        with flow.database.transaction() as connection:
            flow.events.append(
                connection,
                EventInput(
                    event_type="merger.admission_catchup",
                    aggregate_type="merger_session",
                    aggregate_id=PROJECT,
                    payload={
                        "project_key": PROJECT,
                        "event_id": named,
                        "delivered": delivered,
                        "reason": "error:CodexRequestFailed",
                    },
                ),
            )
    assert _refused(flow, event=event_id, candidate=SHA_A) == "NO_RECORDED_FAILURE"
    with flow.database.transaction() as connection:
        flow.events.append(
            connection,
            EventInput(
                event_type="merger.admission_catchup",
                aggregate_type="merger_session",
                aggregate_id=PROJECT,
                payload={
                    "project_key": PROJECT,
                    "event_id": event_id,
                    "delivered": False,
                    "reason": "error:CodexRequestFailed",
                },
            ),
        )

    result = _deliver(flow, event=event_id, candidate=SHA_A)

    assert result.exit_code == 0, result.output
    (journaled,) = _administrative_events(flow)
    assert journaled["recorded_failure"]["event_type"] == "merger.admission_catchup"
    assert journaled["recorded_failure"]["reason"] == "error:CodexRequestFailed"


def test_state_refusals_write_nothing(flow: ProductionShapedFlow) -> None:
    """Already delivered by the ordinary path, admitted, completed; the
    reviewer held by ANOTHER wake; and the channel not ready."""

    async def _seed() -> tuple[Any, Any, str]:
        await flow.merger.ensure_thread(PROJECT)
        branch = flow.stage("ENG-9", SHA_A, pr_number=14)
        first = await flow.emitter.emit(PROJECT, "ENG-9", verification=(("t", "ok"),))
        assert first.delivery.delivered is True
        _kill_codex(flow)
        second = await _undeliverable(flow, "ENG-11", SHA_B, 16)
        return first, second, branch

    first, second, branch = asyncio.run(_seed())
    first_id, second_id = first.event.event_id, second.event.event_id
    # The queued wake has no failure of its own yet: the hold refuses it
    # first regardless, because the reviewer is busy with another wake.
    assert _refused(flow, event=first_id, candidate=SHA_A) == "ALREADY_DELIVERED"
    assert _refused(flow, event=second_id, candidate=SHA_B) == "REVIEWER_HELD"

    snapshot = read_manifest_snapshot(
        Path(first.event.manifest_path), root=flow.manifest_root
    )
    assert flow.merger.admit_wake(
        PROJECT,
        first.event,
        thread_id=THREAD,
        generation=GENERATION,
        manifest=snapshot,
    )
    assert _refused(flow, event=first_id, candidate=SHA_A) == "NOT_DELIVERABLE:admitted"
    assert _refused(flow, event=second_id, candidate=SHA_B) == "REVIEWER_HELD"

    assert flow.merger.complete_admitted_wake(PROJECT, first_id)
    assert _refused(flow, event=first_id, candidate=SHA_A) == (
        "NOT_DELIVERABLE:completed"
    )

    _replace_channel_durably(flow)
    assert flow.merger.read_channel(PROJECT).state != "ready"
    assert _refused(flow, event=second_id, candidate=SHA_B) == "CHANNEL_NOT_READY"
    del branch


def _expired_claim(flow: ProductionShapedFlow, event: Any) -> str:
    """A daemon claim on ``event`` whose bounded lease lapsed an hour ago
    (the claimant crashed): still ``claimed`` with its token on disk."""

    from datetime import timedelta

    crashed = CodexMerger(
        rpc=flow.rpc,
        database=flow.database,
        projects=flow.projects,
        prompt_file=Path("prompts/codex-merger.md"),
        now=lambda: datetime.now(UTC) - timedelta(hours=1),
    )
    token = _claim(flow, crashed, event)
    row = _wake(flow, event.event_id)
    assert row["state"] == "claimed"
    assert datetime.fromisoformat(row["claim_expires_at"]) < datetime.now(UTC)
    return token


def test_a_lapsed_claim_on_another_wake_is_requeued_only_by_a_success(
    flow: ProductionShapedFlow,
) -> None:
    """I3. Lapsed claims of OTHER wakes are invalidated inside the
    delivery transaction, BEFORE the hold/precondition refusals. A
    refusal after that point rolls the requeue back (whole dump
    identical); a success commits it with the delivery."""

    async def _seed() -> tuple[Any, Any]:
        await flow.merger.ensure_thread(PROJECT)
        _kill_codex(flow)
        other = await _undeliverable(flow, "ENG-9", SHA_A, 14)
        # The target's own journal is silent: NO_RECORDED_FAILURE, a
        # refusal that sits after the requeue.
        journal = flow.delivery._journal
        flow.delivery._journal = None
        target = await _undeliverable(flow, "ENG-11", SHA_B, 16)
        flow.delivery._journal = journal
        return other, target

    other, target = asyncio.run(_seed())
    other_id, target_id = other.event.event_id, target.event.event_id
    token = _expired_claim(flow, other.event)

    assert _refused(flow, event=target_id, candidate=SHA_B) == "NO_RECORDED_FAILURE"
    rolled_back = _wake(flow, other_id)
    assert (rolled_back["state"], rolled_back["claim_token"]) == ("claimed", token)

    # The daemon's next failed attempt journals the target's failure.
    flow.delivery._journal(
        PROJECT,
        "wake_admission.retry_pending",
        target_id,
        {"event_id": target_id, "reason": "admission_uncertain"},
    )
    result = _deliver(flow, event=target_id, candidate=SHA_B)

    assert result.exit_code == 0, result.output
    assert _wake(flow, target_id)["state"] == "delivered"
    requeued = _wake(flow, other_id)
    assert (
        requeued["state"],
        requeued["claim_token"],
        requeued["claim_expires_at"],
    ) == ("pending", None, None)
    # The abandoned token can never complete afterwards.
    assert (
        flow.merger.record_wake_delivery_success(
            PROJECT,
            thread_id=THREAD,
            generation=GENERATION,
            event_id=other_id,
            claim_token=token,
            candidate_sha=SHA_A,
        )
        is False
    )


def test_an_ambiguous_predecessor_refuses_and_is_cleared_by_delivering_it(
    flow: ProductionShapedFlow,
) -> None:
    """The next pending wake is latched ``admission_identity_ambiguous``
    (a possibly live input under its retained receipt). A later wake is
    refused -- zero writes, including the rolled-back requeue -- and the
    supported clearing command is THIS command on the named predecessor,
    which needs no live Codex."""

    async def _seed() -> tuple[Any, Any]:
        await flow.merger.ensure_thread(PROJECT)
        _kill_codex(flow)
        head = await _undeliverable(flow, "ENG-9", SHA_A, 14)
        later = await _undeliverable(flow, "ENG-11", SHA_B, 16)
        return head, later

    head, later = asyncio.run(_seed())
    head_id, later_id = head.event.event_id, later.event.event_id
    flow.delivery._journal(
        PROJECT,
        "wake_admission.retry_pending",
        head_id,
        {"event_id": head_id, "reason": "admission_identity_ambiguous"},
    )

    before = _dump(flow)
    refused = _deliver(flow, event=later_id, candidate=SHA_B)
    assert refused.exit_code == 1, refused.output
    document = json.loads(refused.stdout)
    assert document["refused"] == "PREDECESSOR_AMBIGUOUS"
    assert head_id in document["detail"]
    assert _dump(flow) == before

    cleared = _deliver(flow, event=head_id, candidate=SHA_A)
    assert cleared.exit_code == 0, cleared.output
    assert _wake(flow, head_id)["state"] == "delivered"
    assert _wake(flow, head_id)["dispatch_key"] is None
    # In order: the later wake now waits behind the delivered head.
    held = _deliver(flow, event=later_id, candidate=SHA_B)
    assert json.loads(held.stdout)["refused"] == "REVIEWER_HELD"


@pytest.mark.asyncio
async def test_a_live_channel_recovery_claim_refuses_until_it_resolves(
    flow: ProductionShapedFlow,
) -> None:
    """A channel recovery in flight for this exact binding may replace the
    binding. The fence is bounded: it clears when the recovery journals
    its resolution, or by itself after the 120 s claim TTL."""

    await flow.merger.ensure_thread(PROJECT)
    _kill_codex(flow)
    emitted = await _undeliverable(flow, "ENG-9", SHA_A, 14)
    event_id = emitted.event.event_id
    session = MergerSession(
        SimpleNamespace(
            rpc=_DeadAppServer(),
            merger=flow.merger,
            turns=flow.turns,
            reviews=flow.reviews,
            delivery=flow.delivery,
        ),
        (PROJECT,),
        events=flow.events,
        database=flow.database,
    )
    refusal, claim_id = session._begin_owner_snapshot_attempt(
        PROJECT, thread_id=THREAD, generation=GENERATION
    )
    assert refusal is None and claim_id is not None

    before = _dump(flow)
    refused = await asyncio.to_thread(_deliver, flow, event=event_id, candidate=SHA_A)
    assert refused.exit_code == 1, refused.output
    assert json.loads(refused.stdout)["refused"] == "RECOVERY_CLAIM_LIVE"
    assert _dump(flow) == before

    session._journal_channel_recovery_attempt(
        PROJECT,
        thread_id=THREAD,
        generation=GENERATION,
        outcome="refused",
        reason="owner_unreadable",
        resolved_claim_id=claim_id,
    )
    result = await asyncio.to_thread(_deliver, flow, event=event_id, candidate=SHA_A)
    assert result.exit_code == 0, result.output
    assert _wake(flow, event_id)["state"] == "delivered"


def test_a_durably_refused_publication_refuses_a_still_pending_wake(
    flow: ProductionShapedFlow,
) -> None:
    """M1, the journal-first window: the publication journal already says
    ``refused`` while the wake row is still ``pending`` (its own terminal
    write was lost). The command never delivers past that."""

    from hermes_orchestrator.github import PullPublicationJournal

    emitted = _seed_one_undeliverable(flow, publish=False)
    event_id = emitted.event.event_id
    journal = PullPublicationJournal(flow.database)
    assert flow.database.scalar("SELECT count(*) FROM candidate_pull_requests") == 0
    claim = _claim_publication(flow, event_id, SHA_A)
    journal.mark_attempted(claim.publication.publication_id, token=claim.token)
    journal.refuse(
        claim.publication.publication_id, token=claim.token, reason="base_mismatch"
    )
    assert _wake(flow, event_id)["state"] == "pending"

    assert _refused(flow, event=event_id, candidate=SHA_A) == "PUBLICATION_REFUSED"


def test_a_publication_refused_wake_stays_refused(
    flow: ProductionShapedFlow,
) -> None:
    """A wake whose pull-request publication is durably refused is
    terminal for delivery; descendant submission (INFRA-389) clears it."""

    async def _seed() -> Any:
        await flow.merger.ensure_thread(PROJECT)
        _kill_codex(flow)
        return await _undeliverable(flow, "ENG-9", SHA_A, 14)

    emitted = asyncio.run(_seed())
    event_id = emitted.event.event_id
    daemon = _live_merger(flow)
    token = _claim(flow, daemon, emitted.event)
    daemon.record_wake_publication_refused(
        PROJECT, event_id, claim_token=token, reason="head_base_conflict"
    )
    assert _wake(flow, event_id)["state"] == "publication_refused"

    assert _refused(flow, event=event_id, candidate=SHA_A) == (
        "NOT_DELIVERABLE:publication_refused"
    )


def test_system_hold_and_project_pause_refuse_like_the_ordinary_claim(
    flow: ProductionShapedFlow,
) -> None:
    async def _seed() -> Any:
        await flow.merger.ensure_thread(PROJECT)
        _kill_codex(flow)
        return await _undeliverable(flow, "ENG-9", SHA_A, 14)

    emitted = asyncio.run(_seed())
    event_id = emitted.event.event_id

    _pause_project_now(flow)
    assert _refused(flow, event=event_id, candidate=SHA_A) == "PROJECT_PAUSED"
    _wind_down_now(flow)
    assert _refused(flow, event=event_id, candidate=SHA_A) == "SYSTEM_HELD"


def test_the_manifest_proof_is_content_only_and_a_reboot_never_blocks_it(
    flow: ProductionShapedFlow,
) -> None:
    """INFRA-411: manifest identity is the CONTENT -- its sha256 and the
    event/candidate it names. The recorded stat columns are advisory: a
    reboot renumbers ``st_dev`` (and a restore renumbers the inode and
    mtime) without touching a byte, and refusing that was a dead end
    whose named remedy re-attested nothing. A real content change is
    still refused, by name, with zero writes."""

    async def _seed() -> Any:
        await flow.merger.ensure_thread(PROJECT)
        _kill_codex(flow)
        return await _undeliverable(flow, "ENG-9", SHA_A, 14)

    emitted = asyncio.run(_seed())
    event_id = emitted.event.event_id
    path = Path(emitted.event.manifest_path)

    # (1) A real content change: same path, same stat columns, different
    # bytes. Refused MANIFEST_MISMATCH (not MANIFEST_INVALID -- the file
    # is restored read-only, exactly as a rewritten manifest would be),
    # and nothing is written.
    original = path.read_text(encoding="utf-8")
    before = _dump(flow)
    path.chmod(0o644)
    path.write_text(original + " ", encoding="utf-8")
    path.chmod(0o444)
    assert _refused(flow, event=event_id, candidate=SHA_A) == "MANIFEST_MISMATCH"
    assert _dump(flow) == before
    assert _receipts(flow) == []

    # (2) The reboot shape: the bytes are the recorded ones again, but
    # every stat column the row recorded is now stale. It delivers.
    path.chmod(0o644)
    path.write_text(original, encoding="utf-8")
    path.chmod(0o444)
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE wake_deliveries SET manifest_device = 987654321, "
            "manifest_inode = 987654321, manifest_mtime_ns = 1, "
            "manifest_size = 1, manifest_mode = 33060 "
            "WHERE project_key = ? AND event_id = ?",
            (PROJECT, event_id),
        )

    result = _deliver(flow, event=event_id, candidate=SHA_A)

    assert result.exit_code == 0, result.output
    assert _wake(flow, event_id)["state"] == "delivered"


# ----------------------------------------------------------------------
# Follow-on lifecycle: the Claude Reviewer settles, the daemon stays out
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_claude_reviewer_settles_corrections_then_an_approval(
    flow: ProductionShapedFlow,
) -> None:
    """Two undeliverable wakes. The first is delivered administratively
    and settled ``corrections_required`` through the real
    ``submit_review``: the correction is delivered, the wake completes
    and the next pending wake becomes releasable. That one is then
    delivered administratively and ``approved`` into the merge path."""

    await flow.merger.ensure_thread(PROJECT)
    dead = _kill_codex(flow)
    first = await _undeliverable(flow, "ENG-9", SHA_A, 14)
    second = await _undeliverable(flow, "ENG-11", SHA_B, 16)
    first_id, second_id = first.event.event_id, second.event.event_id

    delivered = await asyncio.to_thread(_deliver, flow, event=first_id, candidate=SHA_A)
    assert delivered.exit_code == 0, delivered.output
    # One review at a time: the second wake waits for the first verdict.
    held = await asyncio.to_thread(_deliver, flow, event=second_id, candidate=SHA_B)
    assert json.loads(held.stdout)["refused"] == "REVIEWER_HELD"
    assert flow.merger.next_releasable_candidate(PROJECT) is None

    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    corrected = await flow.turns.submit_review(
        PROJECT,
        **_submission(
            first_id, "ENG-9", SHA_A, flow.verdict(SHA_A, branch, 14, defect=True)
        ),
    )

    assert corrected.kind == "corrections_required", corrected
    assert _wake(flow, first_id)["state"] == "completed"
    (correction,) = flow.outbox.pending(PROJECT)
    assert (correction.issue_id, correction.reviewed_sha) == ("ENG-9", SHA_A)
    assert flow.github.merge_calls == []
    # The reviewer is free again; the settlement's own release went to
    # the dead Codex and failed, so the next wake is still pending and
    # releasable -- exactly the state the command exists for.
    assert _wake(flow, second_id)["state"] == "pending"
    releasable = flow.merger.next_releasable_candidate(PROJECT)
    assert releasable is not None and releasable.event_id == second_id
    assert flow.turns.outstanding_wake(PROJECT) is None

    delivered = await asyncio.to_thread(
        _deliver, flow, event=second_id, candidate=SHA_B
    )
    assert delivered.exit_code == 0, delivered.output
    assert flow.turns.outstanding_wake(PROJECT) == (second.event, "delivered")

    branch = flow.stage("ENG-11", SHA_B, pr_number=16)
    approved = await flow.turns.submit_review(
        PROJECT,
        **_submission(second_id, "ENG-11", SHA_B, flow.verdict(SHA_B, branch, 16)),
    )

    assert approved.kind == "merged", approved
    assert approved.merge_sha == merge_sha_for(SHA_B)
    assert flow.github.merge_calls[-1]["expected_head_sha"] == SHA_B
    assert _wake(flow, second_id)["state"] == "completed"
    assert [payload["event_id"] for payload in _administrative_events(flow)] == [
        first_id,
        second_id,
    ]
    # Nothing was ever rendered into the dead Codex thread on the
    # command's behalf: every start it saw was the daemon's own attempt.
    assert {message for _thread, message in dead.starts} <= {
        first.event.render(GENERATION),
        second.event.render(GENERATION),
    }


class _DeadAppServer:
    """The session RPC double for a Codex App Server that cannot start."""

    def __init__(self) -> None:
        self.start_calls = 0

    async def start(self) -> None:
        self.start_calls += 1
        raise RuntimeError("codex app-server refused: usage limit reached")

    async def close(self) -> None:
        return None

    async def notifications(self) -> Any:
        return
        yield  # pragma: no cover


class _TickClock:
    def __init__(self) -> None:
        self.moment = datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.moment


@pytest.mark.asyncio
async def test_the_daemon_never_fights_an_administratively_delivered_wake(
    flow: ProductionShapedFlow,
) -> None:
    """Daemon startup recovery, maintenance ticks (admission catch-up),
    the boundary recovery passes and the operator retry surfaces all run
    against the dead Codex: the delivered row is not re-dispatched or
    requeued, and the wake queued behind it is not released past the held
    reviewer. No turn-ended notification is sent here; that case is
    ``test_a_turn_ending_on_the_bound_thread_never_stalls_the_wake``."""

    from datetime import timedelta

    await flow.merger.ensure_thread(PROJECT)
    dead = _kill_codex(flow)
    first = await _undeliverable(flow, "ENG-9", SHA_A, 14)
    second = await _undeliverable(flow, "ENG-11", SHA_B, 16)
    delivered = await asyncio.to_thread(
        _deliver, flow, event=first.event.event_id, candidate=SHA_A
    )
    assert delivered.exit_code == 0, delivered.output
    settled = _dump(flow)
    starts = list(dead.starts)

    clock = _TickClock()
    app_server = _DeadAppServer()
    session = MergerSession(
        SimpleNamespace(
            rpc=app_server,
            merger=flow.merger,
            turns=flow.turns,
            reviews=flow.reviews,
            delivery=flow.delivery,
        ),
        (PROJECT,),
        events=flow.events,
        database=flow.database,
        now=clock,
        catchup_interval=60.0,
    )
    assert session.review_active() is True
    await session.startup()
    for _tick in range(3):
        clock.moment += timedelta(seconds=61)
        await session.reopen_if_allowed()
        await session.reconcile("maintenance")
    assert (await flow.turns.handle_turn(PROJECT)).kind == "awaiting_submission"
    assert [outcome.kind for outcome in await flow.turns.recover_outstanding()] == [
        "awaiting_submission"
    ]
    assert await flow.turns.release_next_candidate(PROJECT) is None
    assert await flow.turns.redeliver_pending_wakes_for_issue(PROJECT, "ENG-9") == ()
    assert await flow.turns.retry_stalled_wakes_for_issue(PROJECT, "ENG-9") == ()
    assert flow.turns.stalled_wakes(PROJECT) == ()

    # The daemon really tried: its startup recovery reached for the App
    # Server, which refused like the usage-exhausted Codex.
    assert app_server.start_calls >= 1
    assert dead.starts == starts
    after = _dump(flow)
    assert after["wake_deliveries"] == settled["wake_deliveries"]
    assert after["wake_events"] == settled["wake_events"]
    assert _wake(flow, second.event.event_id)["state"] == "pending"
    assert (
        flow.database.scalar(
            "SELECT count(*) FROM events WHERE event_type = 'merger.admission_catchup'"
        )
        == 0
    )
    assert flow.turns.outstanding_wake(PROJECT) == (first.event, "delivered")


class _OwnerlessCodex(_DeadCodex):
    """The live 2026-09-20 shape: the Codex desktop is not running, so the
    owner-routed identity probe resolves NO owner, and every turn start is
    refused."""

    def __init__(self) -> None:
        super().__init__()
        self.identity_calls = 0

    async def thread_identity(self, thread_id: str) -> Any:
        from hermes_orchestrator.codex_desktop_ipc import OwnerThreadIdentity

        self.identity_calls += 1
        return OwnerThreadIdentity(None, None, None, None, None)


class _StartableAppServer(_DeadAppServer):
    """An App Server that starts but refuses every request."""

    async def start(self) -> None:
        self.start_calls += 1

    async def request(self, method: str, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(f"{method} refused: usage limit reached")


@pytest.mark.asyncio
async def test_a_permanently_failing_wake_never_flips_the_channel_uncertain(
    flow: ProductionShapedFlow,
) -> None:
    """B: a stale pending wake is retried every maintenance tick while the
    Codex owner is gone. Each tick opens a session, which proves the ready
    channel through the owner; NO owner is missing evidence, not
    contradicting evidence, and no turn was started, so the channel stays
    ``ready`` -- `candidate submit` and this command keep working. Before
    this, tick one flipped the row to ``uncertain`` and its only recovery
    needed the same absent owner."""

    from datetime import timedelta

    await flow.merger.ensure_thread(PROJECT)
    dead = _OwnerlessCodex()
    flow.delivery._owner_start = dead
    flow.delivery._journal = wake_admission_journal(flow.database, flow.events)
    stale = await _undeliverable(flow, "ENG-9", SHA_A, 14)
    attempts = _wake(flow, stale.event.event_id)["attempts"]

    clock = _TickClock()
    app_server = _StartableAppServer()
    session = MergerSession(
        SimpleNamespace(
            rpc=app_server,
            merger=flow.merger,
            turns=flow.turns,
            reviews=flow.reviews,
            delivery=flow.delivery,
        ),
        (PROJECT,),
        events=flow.events,
        database=flow.database,
        now=clock,
        catchup_interval=60.0,
    )
    await session.startup()
    for _tick in range(5):
        clock.moment += timedelta(seconds=61)
        await session.reopen_if_allowed()
        await session.reconcile("maintenance")
        assert _channel(flow) == ("ready", THREAD, GENERATION)

    # The daemon really tried, every tick, through the owner.
    assert app_server.start_calls >= 5
    assert dead.identity_calls >= 5
    row = _wake(flow, stale.event.event_id)
    assert row["state"] == "pending"
    assert row["attempts"] > attempts
    assert (
        flow.database.scalar(
            "SELECT count(*) FROM events WHERE event_type = "
            "'merger.channel_recovery_attempted'"
        )
        == 0
    )
    # ... and the stuck wake is still deliverable by the audited command.
    result = await asyncio.to_thread(
        _deliver, flow, event=stale.event.event_id, candidate=SHA_A
    )
    assert result.exit_code == 0, result.output
    assert _restored_events(flow) == []


# ----------------------------------------------------------------------
# Interrupted follow-on effect, and the other authorizing precondition
# ----------------------------------------------------------------------


def test_a_crash_before_the_receipt_is_healed_by_replay(
    flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hermes_orchestrator import administrative_wake_delivery as module

    async def _seed() -> Any:
        await flow.merger.ensure_thread(PROJECT)
        _kill_codex(flow)
        return await _undeliverable(flow, "ENG-9", SHA_A, 14)

    emitted = asyncio.run(_seed())
    event_id = emitted.event.event_id
    real_write = module._write_receipt

    def _crash(path: Path, document: Any) -> None:
        raise OSError("killed between the commit and the receipt")

    monkeypatch.setattr(module, "_write_receipt", _crash)
    crashed = _deliver(flow, event=event_id, candidate=SHA_A)
    # I2: never a traceback. The output says the delivery IS committed,
    # the receipt is NOT written, and how to heal it; distinct exit code.
    assert crashed.exit_code == 3, crashed.output
    document = json.loads(crashed.stdout)
    assert document["committed"] is True
    assert document["receipt_written"] is False
    assert "killed between" in document["receipt_error"]
    assert "rerun the identical command" in document["recovery"]
    assert document["delivery"]["kind"] == "delivered"
    assert _wake(flow, event_id)["state"] == "delivered"
    (journaled,) = _administrative_events(flow)
    assert document["delivery"]["delivery_id"] == journaled["delivery_id"]
    assert _receipts(flow) == []
    committed = _dump(flow)

    monkeypatch.setattr(module, "_write_receipt", real_write)
    replay = _deliver(flow, event=event_id, candidate=SHA_A)

    assert replay.exit_code == 0, replay.output
    delivery = json.loads(replay.stdout)["delivery"]
    assert delivery["kind"] == "already_delivered"
    assert delivery["delivery_id"] == journaled["delivery_id"]
    assert _dump(flow) == committed
    (receipt,) = _receipts(flow)
    assert (
        json.loads(receipt.read_text(encoding="utf-8"))["delivery_id"]
        == (journaled["delivery_id"])
    )


@pytest.mark.asyncio
async def test_a_replay_after_a_channel_replacement_says_the_binding_is_stale(
    flow: ProductionShapedFlow,
) -> None:
    """M4: the replay still answers ``already_delivered`` (exit 0, zero
    writes) but reports that the recorded binding is no longer the ready
    reviewer channel."""

    await flow.merger.ensure_thread(PROJECT)
    _kill_codex(flow)
    emitted = await _undeliverable(flow, "ENG-9", SHA_A, 14)
    event_id = emitted.event.event_id
    first = await asyncio.to_thread(_deliver, flow, event=event_id, candidate=SHA_A)
    assert json.loads(first.stdout)["delivery"]["binding_current"] is True
    await _replace_channel(flow)
    channel = flow.merger.read_channel(PROJECT)
    assert channel is not None
    assert (channel.state, channel.thread_id) == ("ready", "thr_new")
    before = _dump(flow)

    replay = await asyncio.to_thread(_deliver, flow, event=event_id, candidate=SHA_A)

    assert replay.exit_code == 0, replay.output
    delivery = json.loads(replay.stdout)["delivery"]
    assert (delivery["kind"], delivery["binding_current"]) == (
        "already_delivered",
        False,
    )
    assert (delivery["thread_id"], delivery["generation"]) == (THREAD, GENERATION)
    assert _dump(flow) == before


def test_a_non_codex_merger_runtime_needs_no_recorded_failure(
    flow: ProductionShapedFlow,
) -> None:
    """The other authorizing precondition. No shipped topology can bind
    the merger role to a non-codex runtime before INFRA-393 (the role's
    ``merge`` capability is codex-only), so this one case drives the
    service the CLI composes with the resolver answer injected; the CLI
    wiring of the resolver itself is covered by every case above."""

    async def _seed() -> Any:
        await flow.merger.ensure_thread(PROJECT)
        _kill_codex(flow)
        flow.delivery._journal = None
        return await _undeliverable(flow, "ENG-9", SHA_A, 14)

    emitted = asyncio.run(_seed())
    event_id = emitted.event.event_id

    def _service(runtime: Any) -> AdministrativeWakeDeliveries:
        return AdministrativeWakeDeliveries(
            flow.database,
            flow.events,
            projects=flow.projects,
            merger_runtime=runtime,
            manifest_root=flow.manifest_root,
            receipt_root=flow.root,
        )

    def _unresolvable(project_key: str) -> str:
        raise ValueError("role topology cannot be resolved")

    before = _dump(flow)
    for runtime in (lambda project_key: "codex", _unresolvable):
        with pytest.raises(AdministrativeDeliveryRefused) as refused:
            _service(runtime).deliver(
                project_key=PROJECT,
                event_id=event_id,
                candidate_sha=SHA_A,
                reason=REASON,
            )
        assert refused.value.reason_code == "NO_RECORDED_FAILURE"
        assert _dump(flow) == before

    outcome = _service(lambda project_key: "claude-code").deliver(
        project_key=PROJECT, event_id=event_id, candidate_sha=SHA_A, reason=REASON
    )

    assert (outcome.kind, outcome.precondition) == (
        "delivered",
        PRECONDITION_RUNTIME_NOT_CODEX,
    )
    (journaled,) = _administrative_events(flow)
    assert journaled["merger_runtime"] == "claude-code"
    assert journaled["recorded_failure"] is None
    assert flow.turns.outstanding_wake(PROJECT) == (emitted.event, "delivered")


# ----------------------------------------------------------------------
# Seat-routed reviewer (INFRA-393 on main): the same command, the same
# fence, the seat channel binding.
# ----------------------------------------------------------------------


@pytest.fixture
def seat_flow(tmp_path: Path) -> Any:
    from tests.test_seat_reviewer_hold import REVIEWER, SeatReviewerFlow

    harness = SeatReviewerFlow(tmp_path)
    bound = harness.reviewer_seat_cli("bind", REVIEWER.session_id, REVIEWER.generation)
    assert bound.exit_code == 0, bound.payload
    try:
        yield harness
    finally:
        harness.close()


def _seat_deliver(seat_flow: Any, candidate: Any, *extra: str) -> Any:
    from tests.test_seat_reviewer_hold import PROJECT as SEAT_PROJECT

    return invoke(
        [
            "--repo-root",
            str(seat_flow.root),
            "--state-dir",
            str(seat_flow.state_dir),
            "wake-deliver-administrative",
            "--project",
            SEAT_PROJECT,
            "--event",
            candidate.event.event_id,
            "--candidate",
            candidate.sha,
            "--reason",
            REASON,
            "--json",
            *extra,
        ]
    )


def _seat_publish(seat_flow: Any, candidate: Any) -> None:
    """Journal this seat-routed candidate's pull request as ``published``.

    The production shape on this route too: the delivery preflight
    publishes before the seat packet goes out. The seat flow's publisher
    double reports ``reused`` (which the real publisher only ever returns
    over a durable ``published`` row) without writing that row, so the
    test writes it.
    """

    from hermes_orchestrator.github import PullPublicationJournal
    from tests.test_seat_reviewer_hold import PROJECT as SEAT_PROJECT

    project = seat_flow.settings.projects[SEAT_PROJECT]
    journal = PullPublicationJournal(seat_flow.database)
    claim = journal.claim(
        SEAT_PROJECT,
        project.github_repo,
        candidate.branch,
        candidate.sha,
        base_ref=project.integration_branch,
        first_event_id=candidate.event.event_id,
        request={
            "head_ref": candidate.branch,
            "base_ref": project.integration_branch,
            "head_sha": candidate.sha,
            "title": candidate.issue_id,
            "body": "",
        },
    )
    journal.mark_attempted(claim.publication.publication_id, token=claim.token)
    journal.complete(
        claim.publication.publication_id,
        token=claim.token,
        pr_number=candidate.pr_number,
        response={"number": candidate.pr_number},
    )


def test_a_seat_dispatched_wake_holds_the_seat_against_another_delivery(
    seat_flow: Any,
) -> None:
    """I4: wake A's seat packet is out (``pending`` + live packet, the hold
    only ``_seat_dispatch_holder`` sees). Delivering wake B is refused with
    zero writes; delivering A itself binds it to the seat channel and
    supersedes its unfetched packet in the same transaction."""

    from tests.test_seat_reviewer_hold import candidate_sha

    channel = seat_flow.channel()
    head = seat_flow.emit("ALP-101", candidate_sha(1), pr_number=41)
    second = seat_flow.emit("ALP-102", candidate_sha(2), pr_number=42)
    _seat_publish(seat_flow, head)
    _seat_publish(seat_flow, second)
    assert seat_flow.holder() == head.event.event_id
    assert seat_flow.wake(head)["state"] == "pending"
    (packet,) = seat_flow.packets_for(head)
    assert packet["state"] == "published"

    before = seat_flow.snapshot()
    refused = _seat_deliver(seat_flow, second)
    assert refused.exit_code == 1, refused.output
    body = json.loads(refused.stdout)
    assert body["refused"] == "REVIEWER_HELD"
    assert head.event.event_id in body["detail"]
    assert seat_flow.snapshot() == before

    delivered = _seat_deliver(seat_flow, head)
    assert delivered.exit_code == 0, delivered.output
    delivery = json.loads(delivered.stdout)["delivery"]
    assert delivery["kind"] == "delivered"
    assert delivery["precondition"] == PRECONDITION_RUNTIME_NOT_CODEX
    # Bound to the seat channel exactly as to a Codex channel: thread =
    # the reviewer cell, generation = the channel generation.
    assert (delivery["thread_id"], delivery["generation"]) == (
        channel.thread_id,
        channel.generation,
    )
    row = seat_flow.wake(head)
    assert (row["state"], row["thread_id"], row["generation"]) == (
        "delivered",
        channel.thread_id,
        channel.generation,
    )
    assert (row["dispatch_key"], row["admission_kind"]) == (None, None)
    (packet,) = seat_flow.packets_for(head)
    assert packet["state"] == "superseded"
    assert (
        seat_flow.rows(
            "channel_events",
            "WHERE kind = 'HARNESS_PACKET_READY' AND state != ?",
            ("superseded",),
        )
        == []
    )
    # Nothing is left for the seat to fetch, and the wake no longer holds
    # through the pending-row hold: it holds as an ordinary delivered wake.
    assert seat_flow.seat_receives() == []
    assert seat_flow.holder() is None
    assert seat_flow.tick() is None
    assert seat_flow.wake(second)["state"] == "pending"

    # The seat's Reviewer settles it through the ordinary submit-review.
    assert seat_flow.submit(head).kind == "merged"
    assert seat_flow.wake(head)["state"] == "completed"

    # Replay of the identical command: no-op.
    settled = seat_flow.snapshot()
    replay = _seat_deliver(seat_flow, head)
    assert replay.exit_code == 0, replay.output
    assert json.loads(replay.stdout)["delivery"]["kind"] == "already_delivered"
    assert seat_flow.snapshot() == settled


def test_a_fetched_seat_packet_is_left_received_and_the_wake_still_settles(
    seat_flow: Any,
) -> None:
    """The seat already fetched the packet (``received`` is terminal for a
    packet): the delivery leaves it alone, the row is delivered once, and
    the daemon's next tick has nothing to admit or re-send."""

    from tests.test_seat_reviewer_hold import candidate_sha

    head = seat_flow.emit("ALP-101", candidate_sha(1), pr_number=41)
    _seat_publish(seat_flow, head)
    (fetched,) = seat_flow.seat_receives()
    assert fetched["exit_code"] == 0

    delivered = _seat_deliver(seat_flow, head)

    assert delivered.exit_code == 0, delivered.output
    (packet,) = seat_flow.packets_for(head)
    assert packet["state"] == "received"
    assert seat_flow.wake(head)["state"] == "delivered"
    assert seat_flow.holder() is None
    assert seat_flow.tick() is None
    assert len(seat_flow.rows("seat_packets")) == 1
    assert seat_flow.submit(head).kind == "merged"


# ----------------------------------------------------------------------
# An `uncertain` channel: restored with the delivery, or alone
# ----------------------------------------------------------------------

CHANNEL_RESTORED_EVENT = "reviewer_channel.administratively_restored"


def _channel(flow: ProductionShapedFlow) -> tuple[str, str, int]:
    row = flow.database.execute(
        "SELECT state, thread_id, generation FROM reviewer_channels "
        "WHERE project_key = ?",
        (PROJECT,),
    ).fetchone()
    return str(row["state"]), str(row["thread_id"]), int(row["generation"])


def _restored_events(flow: ProductionShapedFlow) -> list[dict[str, Any]]:
    return [
        json.loads(row["payload_json"])
        for row in flow.database.execute(
            "SELECT payload_json FROM events WHERE event_type = ? ORDER BY sequence",
            (CHANNEL_RESTORED_EVENT,),
        ).fetchall()
    ]


def _command(flow: ProductionShapedFlow, *arguments: str) -> Any:
    return invoke(
        [*_cli_arguments(flow), "wake-deliver-administrative", *arguments, "--json"]
    )


def _seed_one_undeliverable(flow: ProductionShapedFlow, *, publish=True) -> Any:
    async def _seed() -> Any:
        await flow.merger.ensure_thread(PROJECT)
        _kill_codex(flow)
        return await _undeliverable(flow, "ENG-9", SHA_A, 14, publish=publish)

    return asyncio.run(_seed())


def test_an_uncertain_channel_is_restored_in_the_delivery_transaction(
    flow: ProductionShapedFlow,
) -> None:
    """The live 2026-09-20 shape: the dead Codex owner left the channel
    ``uncertain`` and its one recovery needs that same owner. The delivery
    restores the SAME binding and delivers, in one transaction; every
    refusal, before or after the restore, leaves the row ``uncertain``."""

    emitted = _seed_one_undeliverable(flow)
    event_id = emitted.event.event_id
    assert flow.merger._mark_uncertain(PROJECT, thread_id=THREAD, generation=GENERATION)
    assert _channel(flow) == ("uncertain", THREAD, GENERATION)

    assert _refused(flow, event=event_id, candidate=SHA_B) == "CANDIDATE_MISMATCH"
    assert _channel(flow) == ("uncertain", THREAD, GENERATION)

    result = _deliver(flow, event=event_id, candidate=SHA_A)

    assert result.exit_code == 0, result.output
    delivery = json.loads(result.stdout)["delivery"]
    assert (delivery["kind"], delivery["thread_id"], delivery["generation"]) == (
        "delivered",
        THREAD,
        GENERATION,
    )
    assert delivery["binding_current"] is True
    assert _channel(flow) == ("ready", THREAD, GENERATION)
    (restored,) = _restored_events(flow)
    assert restored["prior_state"] == "uncertain"
    assert (restored["thread_id"], restored["generation"]) == (THREAD, GENERATION)
    assert restored["operator_reason"] == REASON
    assert restored["delivered_event_id"] == event_id
    (journaled,) = _administrative_events(flow)
    assert journaled["channel_prior_state"] == "uncertain"
    assert flow.turns.outstanding_wake(PROJECT) == (emitted.event, "delivered")

    before = _dump(flow)
    replay = _deliver(flow, event=event_id, candidate=SHA_A)
    assert replay.exit_code == 0, replay.output
    assert json.loads(replay.stdout)["delivery"]["kind"] == "already_delivered"
    assert _dump(flow) == before
    assert len(_restored_events(flow)) == 1


def test_a_refusal_after_the_restore_leaves_the_channel_uncertain(
    flow: ProductionShapedFlow,
) -> None:
    """The fence runs AFTER the in-transaction restore: its refusal rolls
    the restore back with everything else (zero writes)."""

    async def _seed() -> Any:
        await flow.merger.ensure_thread(PROJECT)
        flow.stage("ENG-9", SHA_A, pr_number=14)
        first = await flow.emitter.emit(PROJECT, "ENG-9", verification=(("t", "ok"),))
        assert first.delivery.delivered is True
        _kill_codex(flow)
        return await _undeliverable(flow, "ENG-11", SHA_B, 16)

    second = asyncio.run(_seed())
    assert flow.merger._mark_uncertain(PROJECT, thread_id=THREAD, generation=GENERATION)

    assert _refused(flow, event=second.event.event_id, candidate=SHA_B) == (
        "REVIEWER_HELD"
    )
    assert _channel(flow) == ("uncertain", THREAD, GENERATION)
    assert _restored_events(flow) == []


def test_restore_channel_only_clears_uncertain_and_is_idempotent(
    flow: ProductionShapedFlow,
) -> None:
    asyncio.run(flow.merger.ensure_thread(PROJECT))
    assert flow.merger._mark_uncertain(PROJECT, thread_id=THREAD, generation=GENERATION)
    before = _dump(flow)

    # Zero-write refusals: no reason, an unknown project.
    missing = _command(flow, "--project", PROJECT, "--restore-channel-only")
    assert missing.exit_code == 2, missing.output
    unknown = _command(
        flow, "--project", "nope", "--restore-channel-only", "--reason", REASON
    )
    assert unknown.exit_code == 1, unknown.output
    assert json.loads(unknown.stdout)["refused"] == "UNKNOWN_PROJECT"
    assert _dump(flow) == before

    result = _command(
        flow, "--project", PROJECT, "--restore-channel-only", "--reason", REASON
    )

    assert result.exit_code == 0, result.output
    channel = json.loads(result.stdout)["channel"]
    assert (channel["kind"], channel["prior_state"]) == ("restored", "uncertain")
    assert (channel["thread_id"], channel["generation"]) == (THREAD, GENERATION)
    assert _channel(flow) == ("ready", THREAD, GENERATION)
    (restored,) = _restored_events(flow)
    assert restored["delivered_event_id"] is None
    assert restored["operator_reason"] == REASON
    assert _receipts(flow) == []

    settled = _dump(flow)
    replay = _command(
        flow, "--project", PROJECT, "--restore-channel-only", "--reason", REASON
    )
    assert replay.exit_code == 0, replay.output
    assert json.loads(replay.stdout)["channel"]["kind"] == "already_ready"
    assert _dump(flow) == settled

    # A replacement in flight is a typed wait that names its command.
    _replace_channel_durably(flow)
    replacing = _dump(flow)
    waiting = _command(
        flow, "--project", PROJECT, "--restore-channel-only", "--reason", REASON
    )
    assert waiting.exit_code == 1, waiting.output
    document = json.loads(waiting.stdout)
    assert document["refused"] == "CHANNEL_NOT_READY"
    assert "reviewer-seat rotate" in document["detail"]
    assert _dump(flow) == replacing


# ----------------------------------------------------------------------
# The list read, and the publication wait
# ----------------------------------------------------------------------


def test_list_pending_names_stale_wakes_and_writes_nothing(
    flow: ProductionShapedFlow,
) -> None:
    emitted = _seed_one_undeliverable(flow)
    event_id = emitted.event.event_id
    before = _dump(flow)

    listing = json.loads(_command(flow, "--project", PROJECT, "--list-pending").stdout)[
        "pending"
    ]

    assert listing["channel_state"] == "ready"
    (wake,) = listing["wakes"]
    assert (wake["event_id"], wake["issue_id"], wake["candidate_sha"]) == (
        event_id,
        "ENG-9",
        SHA_A,
    )
    assert (wake["state"], wake["attempts"]) == ("pending", 1)
    assert isinstance(wake["age_seconds"], int)
    assert (wake["stale"], wake["stale_reasons"], wake["clearing"]) == (False, [], None)
    assert _dump(flow) == before

    # The Builder moved on: the issue's lease now names another sha.
    from hermes_orchestrator.worktrees import WorktreeLeaseInput, WorktreeLeases

    (flow.root / "lane-eng-9").mkdir()
    WorktreeLeases(flow.database, flow.events).register(
        WorktreeLeaseInput(
            project_key=PROJECT,
            issue_id="ENG-9",
            repo_path=str(flow.root / "repo"),
            path=str(flow.root / "lane-eng-9"),
            branch="feature/eng-9",
            remote="origin",
        )
    )
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET submitted_candidate_sha = ? "
            "WHERE issue_id = 'ENG-9'",
            (SHA_B,),
        )
    before = _dump(flow)
    human = invoke(
        [
            *_cli_arguments(flow),
            "wake-deliver-administrative",
            "--project",
            PROJECT,
            "--list-pending",
        ]
    )
    assert human.exit_code == 0, human.output
    assert "STALE (lease_submitted_sha_differs)" in human.stdout
    (wake,) = json.loads(_command(flow, "--project", PROJECT, "--list-pending").stdout)[
        "pending"
    ]["wakes"]
    assert wake["stale"] is True
    assert wake["lease_submitted_sha"] == SHA_B
    # Attempted once: candidate-withdraw would refuse it, so the clearing
    # is the descendant submission.
    assert "candidate submit" in wake["clearing"]
    assert _dump(flow) == before

    # The descendant is submitted: the older wake names the newer one.
    newer = asyncio.run(_undeliverable(flow, "ENG-9", SHA_B, 14))
    wakes = json.loads(_command(flow, "--project", PROJECT, "--list-pending").stdout)[
        "pending"
    ]["wakes"]
    assert [entry["event_id"] for entry in wakes] == [event_id, newer.event.event_id]
    assert wakes[0]["newer_wake_event_id"] == newer.event.event_id
    assert wakes[0]["stale_reasons"][0] == "newer_wake_for_issue"
    assert "superseded by descendant submission" in wakes[0]["clearing"]
    assert (wakes[1]["stale"], wakes[1]["newer_wake_event_id"]) == (False, None)

    # A wake with no pull request at all: the list says it will refuse
    # PUBLICATION_PENDING and, for a STALLED one, names the step that
    # actually clears it (a pending one clears by itself).
    unpublished = asyncio.run(
        _undeliverable(flow, "ENG-11", "c" * 40, 16, publish=False)
    )
    _stall(flow, unpublished.event.event_id)
    before = _dump(flow)
    listed = {
        wake["event_id"]: wake
        for wake in json.loads(
            _command(flow, "--project", PROJECT, "--list-pending").stdout
        )["pending"]["wakes"]
    }
    waiting = listed[unpublished.event.event_id]
    assert waiting["stale_reasons"] == ["publication_pending"]
    assert waiting["publication_state"] is None
    assert "--requeue-stalled" in waiting["clearing"]
    assert _dump(flow) == before


def test_a_pending_publication_is_a_wait_that_clears_by_itself(
    flow: ProductionShapedFlow,
) -> None:
    """INFRA-404: the candidate waits for its pull-request slot and has no
    published pull request. Not delivered until the journal says
    ``published`` (or ``awaiting_integration_binding``)."""

    from hermes_orchestrator.github import PullPublicationJournal

    emitted = _seed_one_undeliverable(flow, publish=False)
    event_id = emitted.event.event_id
    journal = PullPublicationJournal(flow.database)
    claim = _claim_publication(flow, event_id, SHA_A)
    publication_id = claim.publication.publication_id
    assert _refused(flow, event=event_id, candidate=SHA_A) == "PUBLICATION_PENDING"
    journal.mark_attempted(publication_id, token=claim.token)
    journal.release(
        publication_id, token=claim.token, reason="open_pull_request_occupied"
    )
    assert _refused(flow, event=event_id, candidate=SHA_A) == "PUBLICATION_PENDING"
    (wake,) = json.loads(_command(flow, "--project", PROJECT, "--list-pending").stdout)[
        "pending"
    ]["wakes"]
    assert (wake["publication_state"], wake["publication_pr_number"]) == (
        "pending",
        None,
    )
    # The list says the same thing the refusal does: this one will refuse,
    # and for a PENDING wake the wait really does clear by itself.
    assert wake["stale_reasons"] == ["publication_pending"]
    assert "nothing to run" in wake["clearing"]
    assert "--requeue-stalled" not in wake["clearing"]
    # One text for both routings: each has a publication step of its own,
    # and the identical-head resubmit is the manual retry.
    assert "NO merger driver" not in wake["clearing"]
    assert "candidate submit <ISSUE>" in wake["clearing"]

    # The slot frees and the daemon publishes: the same command delivers.
    again = _claim_publication(flow, event_id, SHA_A)
    journal.mark_attempted(publication_id, token=again.token)
    journal.complete(
        publication_id, token=again.token, pr_number=14, response={"number": 14}
    )
    result = _deliver(flow, event=event_id, candidate=SHA_A)
    assert result.exit_code == 0, result.output
    (journaled,) = _administrative_events(flow)
    assert (journaled["publication_state"], journaled["publication_pr_number"]) == (
        "published",
        14,
    )


def test_a_wake_with_no_publication_row_waits_and_a_stale_head_never_counts(
    flow: ProductionShapedFlow,
) -> None:
    """After INFRA-404 "no publication row" is the COMMON healthy start of
    a candidate's life -- it is queued for the pull-request slot -- so it
    is the same WAIT as a row that says ``pending``, never a pass. The
    lookup is the journal's exact identity, so a publication for ANOTHER
    head of the same branch (a superseded candidate) is not this wake's
    pull request either."""

    emitted = _seed_one_undeliverable(flow, publish=False)
    event_id = emitted.event.event_id
    assert flow.database.scalar("SELECT count(*) FROM candidate_pull_requests") == 0

    # (1) No publication row at all: a wait, exit 1, nothing written.
    assert _refused(flow, event=event_id, candidate=SHA_A) == "PUBLICATION_PENDING"
    (wake,) = json.loads(_command(flow, "--project", PROJECT, "--list-pending").stdout)[
        "pending"
    ]["wakes"]
    assert (wake["publication_state"], wake["publication_pr_number"]) == (None, None)

    # (6) A superseded candidate on the SAME branch is published. It is a
    # different head, so it is a different publication row and says
    # nothing about this wake.
    branch = _branch_of(flow, event_id)
    _publish(flow, event_id, SHA_B, pr_number=99, head_ref=branch)
    assert flow.database.scalar(
        "SELECT count(*) FROM candidate_pull_requests WHERE state = 'published'"
    ) == 1
    assert _refused(flow, event=event_id, candidate=SHA_A) == "PUBLICATION_PENDING"
    (wake,) = json.loads(_command(flow, "--project", PROJECT, "--list-pending").stdout)[
        "pending"
    ]["wakes"]
    assert (wake["publication_state"], wake["publication_pr_number"]) == (None, None)

    # This wake's OWN head is published: the same command delivers.
    _publish(flow, event_id, SHA_A, pr_number=14, head_ref=branch)
    result = _deliver(flow, event=event_id, candidate=SHA_A)
    assert result.exit_code == 0, result.output
    (journaled,) = _administrative_events(flow)
    assert (journaled["publication_state"], journaled["publication_pr_number"]) == (
        "published",
        14,
    )


def test_a_candidate_riding_the_live_aggregate_is_delivered(
    flow: ProductionShapedFlow,
) -> None:
    """``awaiting_integration_binding`` (INFRA-372/375): the candidate
    needs no pull request of its own because it is a stack member of the
    live aggregate, whose number it carries as ``custody_pr_number`` while
    its own ``pr_number`` stays NULL. There IS a pull request an approval
    merges, so it is delivered -- and the delivery event names that
    number."""

    from hermes_orchestrator.github import PullPublicationJournal

    emitted = _seed_one_undeliverable(flow, publish=False)
    event_id = emitted.event.event_id
    stamp = datetime.now(UTC).isoformat()
    with flow.database.transaction() as connection:
        connection.execute(
            "INSERT INTO aggregate_pull_requests(project_key, repository, "
            "pr_number, branch, base_branch, head_sha, revision, "
            "designation_revision, designated_at, designated_by, state, "
            "updated_at) VALUES (?, ?, 3605, 'feature/aggregate', 'main', ?, "
            "1, 5, ?, 'operator', 'accepting', ?)",
            (PROJECT, REPOSITORY, SHA_B, stamp, stamp),
        )
    journal = PullPublicationJournal(flow.database)
    claim = _claim_publication(flow, event_id, SHA_A)
    recorded = journal.record_awaiting_integration_binding(
        claim.publication.publication_id,
        token=claim.token,
        reason="stack_member_of_aggregate_pr_3605",
        custody_table="aggregate_pull_requests",
        custody_pr_number=3605,
        custody_repository=REPOSITORY,
        custody_designation_revision=5,
        custody_branch="feature/aggregate",
        custody_head_sha=SHA_B,
        custody_id=None,
    )
    assert (recorded.state, recorded.pr_number) == (
        "awaiting_integration_binding",
        None,
    )

    result = _deliver(flow, event=event_id, candidate=SHA_A)

    assert result.exit_code == 0, result.output
    assert _wake(flow, event_id)["state"] == "delivered"
    (journaled,) = _administrative_events(flow)
    assert (journaled["publication_state"], journaled["publication_pr_number"]) == (
        "awaiting_integration_binding",
        3605,
    )


# ----------------------------------------------------------------------
# The stalled wake: the one wait that does NOT clear by itself
# ----------------------------------------------------------------------

#: The journal event ``--requeue-stalled`` appends.
ADMINISTRATIVE_REQUEUE_EVENT = "wake_admission.administratively_requeued"


def _stall(flow: ProductionShapedFlow, event_id: str) -> None:
    """Put the wake into the live ``stalled`` shape.

    ``MergerTurnService`` CASes ``delivered``/``admitted`` -> ``stalled``
    and DELIBERATELY keeps the thread/generation binding (its retry
    redelivers against it). Seeded here rather than driven through a
    ``turn/completed`` notification because reaching that state needs a
    Codex turn that actually started -- the very thing this command
    exists to work without.
    """

    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE wake_deliveries SET state = 'stalled', thread_id = ?, "
            "generation = ? WHERE project_key = ? AND event_id = ?",
            (THREAD, GENERATION, PROJECT, event_id),
        )


def _requeue(flow: ProductionShapedFlow, event_id: str, candidate: str) -> Any:
    return _command(
        flow,
        "--project",
        PROJECT,
        "--event",
        event_id,
        "--candidate",
        candidate,
        "--requeue-stalled",
        "--reason",
        REASON,
        "--operator",
        "lead:max-a",
    )


def _publish_through_the_publisher(flow: ProductionShapedFlow, event_id: str) -> None:
    """One delivery tick's publication step, run exactly as the daemon's
    delivery preflight runs it: the real ``PullRequestPublisher`` against
    the flow's own GitHub double, which discovers the pull request at this
    exact head and completes the journal. It needs GitHub, never Codex --
    which is why a wake the daemon can SELECT stops being stuck."""

    from hermes_orchestrator.github import PullPublicationJournal
    from hermes_orchestrator.pull_request_publication import PullRequestPublisher

    outcome = PullRequestPublisher(
        github=flow.github,
        journal=PullPublicationJournal(flow.database),
        custody_resolver=lambda project_key, **_: None,
        harness_opened=every_pull_request_harness_opened,
    ).ensure(
        PROJECT,
        repository=REPOSITORY,
        head_ref=_branch_of(flow, event_id),
        head_sha=SHA_A,
        base_ref="main",
        first_event_id=event_id,
        title="ENG-9: candidate",
        body="Automated candidate publication.",
    )
    assert outcome.pr_number == 14, outcome


def test_a_stalled_unpublished_wake_names_a_step_that_really_works(
    flow: ProductionShapedFlow,
) -> None:
    """Important 1. A ``stalled`` wake is deliverable
    (``_DELIVERABLE_STATES``) but the daemon's two selectors take
    ``pending`` rows ONLY, so "the daemon publishes it by itself" was
    false for it: nothing ever returns a ``stalled`` row to ``pending``.
    The refusal now names ``--requeue-stalled``, and that step -- run
    here with Codex dead, no App Server and no desktop owner -- really
    does make the candidate publishable and the wake deliverable."""

    emitted = _seed_one_undeliverable(flow, publish=False)
    event_id = emitted.event.event_id
    _stall(flow, event_id)
    assert flow.database.scalar("SELECT count(*) FROM candidate_pull_requests") == 0
    # The dead end: the daemon cannot even see a stalled row.
    assert flow.merger.next_releasable_candidate(PROJECT) is None

    refusal = json.loads(_deliver(flow, event=event_id, candidate=SHA_A).stdout)

    assert refusal["refused"] == "PUBLICATION_PENDING"
    assert "--requeue-stalled" in refusal["detail"]
    assert f"--event {event_id}" in refusal["detail"]
    assert f"--candidate {SHA_A}" in refusal["detail"]
    # ... and the list read says exactly the same thing.
    (listed,) = json.loads(
        _command(flow, "--project", PROJECT, "--list-pending").stdout
    )["pending"]["wakes"]
    assert listed["stale_reasons"] == ["publication_pending"]
    assert listed["clearing"] == refusal["detail"].split("); ", 1)[1]

    # Run the named step verbatim. It is a pure local transaction.
    requeued = _requeue(flow, event_id, SHA_A)

    assert requeued.exit_code == 0, requeued.output
    payload = json.loads(requeued.stdout)["requeue"]
    assert (payload["kind"], payload["prior_state"]) == ("requeued", "stalled")
    assert payload["os_user"] == getpass.getuser()
    assert _wake(flow, event_id)["state"] == "pending"
    assert _receipts(flow) == []
    (journaled,) = [
        json.loads(row["payload_json"])
        for row in flow.database.execute(
            "SELECT payload_json FROM events WHERE event_type = ?",
            (ADMINISTRATIVE_REQUEUE_EVENT,),
        ).fetchall()
    ]
    assert (journaled["event_id"], journaled["reason"]) == (event_id, REASON)

    # The daemon can select it again -- which is the whole point.
    releasable = flow.merger.next_releasable_candidate(PROJECT)
    assert releasable is not None and releasable.event_id == event_id

    # One delivery tick's publication step (GitHub double), then the same
    # command that refused now delivers.
    _publish_through_the_publisher(flow, event_id)
    result = _deliver(flow, event=event_id, candidate=SHA_A)

    assert result.exit_code == 0, result.output
    assert _wake(flow, event_id)["state"] == "delivered"
    (delivery,) = _administrative_events(flow)
    assert (delivery["publication_state"], delivery["publication_pr_number"]) == (
        "published",
        14,
    )


def test_requeue_stalled_is_idempotent_and_refuses_every_other_state(
    flow: ProductionShapedFlow,
) -> None:
    """The clearing step itself must not become a fail-closed state: a
    row already where the daemon can see it is the no-op, not a
    refusal, and every refusal writes nothing."""

    emitted = _seed_one_undeliverable(flow, publish=False)
    event_id = emitted.event.event_id
    before = _dump(flow)

    # Already pending: the idempotent no-op, zero writes.
    again = _requeue(flow, event_id, SHA_A)
    assert again.exit_code == 0, again.output
    assert json.loads(again.stdout)["requeue"]["kind"] == "already_pending"
    assert _dump(flow) == before

    # Identity refusals, zero writes.
    assert json.loads(_requeue(flow, event_id, SHA_B).stdout)["refused"] == (
        "CANDIDATE_MISMATCH"
    )
    assert json.loads(_requeue(flow, "no-such-event", SHA_A).stdout)["refused"] == (
        "WAKE_NOT_FOUND"
    )
    assert _dump(flow) == before

    # A state the requeue must never touch, and its detail says what does.
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE wake_deliveries SET state = 'delivered' "
            "WHERE project_key = ? AND event_id = ?",
            (PROJECT, event_id),
        )
    delivered = _dump(flow)
    refused = json.loads(_requeue(flow, event_id, SHA_A).stdout)
    assert refused["refused"] == "NOT_STALLED:delivered"
    assert "submit-review" in refused["detail"]
    assert _dump(flow) == delivered


def test_list_pending_prints_candidate_withdraw_only_when_it_would_apply(
    flow: ProductionShapedFlow,
) -> None:
    """Important 2. ``CandidateWithdrawal`` takes ``state = 'pending' AND
    attempts = 0 AND thread_id IS NULL AND generation IS NULL AND
    claim_token IS NULL``. A freshly ``claimed`` wake has ``attempts =
    0`` and a live claim token; a ``stalled`` one keeps its
    thread/generation. Printing ``candidate-withdraw`` for either names a
    command that refuses ``wake_bound``/``wake_not_pending``, which is
    worse than naming none."""

    from hermes_orchestrator.worktrees import WorktreeLeaseInput, WorktreeLeases

    third = "c" * 40

    async def _seed() -> tuple[Any, Any, Any]:
        await flow.merger.ensure_thread(PROJECT)
        _kill_codex(flow)
        return (
            await _undeliverable(flow, "ENG-9", SHA_A, 14),
            await _undeliverable(flow, "ENG-11", SHA_B, 16),
            await _undeliverable(flow, "ENG-12", third, 18),
        )

    claimed, stalled, withdrawable = asyncio.run(_seed())
    leases = WorktreeLeases(flow.database, flow.events)
    for issue in ("ENG-9", "ENG-11", "ENG-12"):
        lane = flow.root / f"lane-{issue.lower()}"
        lane.mkdir()
        leases.register(
            WorktreeLeaseInput(
                project_key=PROJECT,
                issue_id=issue,
                repo_path=str(flow.root / "repo"),
                path=str(lane),
                branch=f"feature/{issue.lower()}",
                remote="origin",
            )
        )
    with flow.database.transaction() as connection:
        # Every lease names a head this wake is not: the one condition
        # under which the list offers candidate-withdraw at all.
        connection.execute(
            "UPDATE worktree_leases SET submitted_candidate_sha = ?", ("d" * 40,)
        )
        # The three column shapes the withdrawal CAS reads, all with
        # attempts = 0 so ONLY the binding columns decide.
        connection.execute(
            "UPDATE wake_deliveries SET attempts = 0, state = 'claimed', "
            "claim_token = 'tok-live', claim_expires_at = '2099-01-01T00:00:00+00:00' "
            "WHERE event_id = ?",
            (claimed.event.event_id,),
        )
        connection.execute(
            "UPDATE wake_deliveries SET attempts = 0, state = 'stalled', "
            "thread_id = ?, generation = ? WHERE event_id = ?",
            (THREAD, GENERATION, stalled.event.event_id),
        )
        connection.execute(
            "UPDATE wake_deliveries SET attempts = 0, state = 'pending', "
            "thread_id = NULL, generation = NULL, claim_token = NULL, "
            "claim_expires_at = NULL WHERE event_id = ?",
            (withdrawable.event.event_id,),
        )
    before = _dump(flow)

    listed = {
        wake["event_id"]: wake
        for wake in json.loads(
            _command(flow, "--project", PROJECT, "--list-pending").stdout
        )["pending"]["wakes"]
    }

    assert _dump(flow) == before
    for event in (claimed, stalled):
        wake = listed[event.event.event_id]
        assert wake["stale_reasons"] == ["lease_submitted_sha_differs"]
        # No withdraw COMMAND is offered; the sentence that says why it
        # is not available is not one (it names no flags to run).
        assert not wake["clearing"].startswith("candidate-withdraw")
        assert "--lease" not in wake["clearing"]
        assert "candidate submit" in wake["clearing"]
    offered = listed[withdrawable.event.event_id]
    assert offered["stale_reasons"] == ["lease_submitted_sha_differs"]
    assert offered["clearing"].startswith("candidate-withdraw --project")
    assert f"--event {withdrawable.event.event_id}" in offered["clearing"]
