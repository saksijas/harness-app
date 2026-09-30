"""INFRA-317: move one exact admitted, completed, verdictless delivered
wake to ``stalled`` from transcript proof, then reuse the strict retry.

Every scenario runs the real :class:`CompletedTurnStalls` over the real
production-shaped merge flow (``ProductionShapedFlow``: real
:class:`CodexMerger`, :class:`CodexQueueDelivery`, :class:`MergerTurnService`
and SQLite database): the delivered wake with its ``turn_item`` proof is
produced by a REAL owner-started delivery, the owner transcript is built
by the REAL snapshot parser from a desktop-shaped snapshot, and the retry
is the REAL ``MergerTurnService.retry_stalled_wake``.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import types
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.codex_desktop_ipc import (
    OwnerStartOutcome,
    ThreadActivity,
    ThreadTranscript,
    parse_thread_transcript,
)
from hermes_orchestrator.codex_merger import AdmissionProof
from hermes_orchestrator.completed_turn_stall import (
    ATTEMPT_MARKER_EVENT,
    RETRY_MARKER_EVENT,
    STALL_MARKER_EVENT,
    CompletedTurnStalls,
    StallExpectation,
    StallRefused,
)
from hermes_orchestrator.events import EventStore
from tests.integration.test_fable_ready_acceptance import (
    NOW,
    POST_DISPATCH_CREATED_AT,
    SHA_A,
    ProductionShapedFlow,
)
from tests.test_merger_turns import _submission

PROJECT = "demo"
ISSUE = "ENG-9"
THREAD = "thr_legacy"
GENERATION = 1
LEASE_ID = "lease-eng-9"
WRITER_GENERATION = 4
OWNER = "owner-window-1"
TURN = "turn-1"
ITEM = "item-1"
#: The provider turn started after the receipt (``NOW`` is the flow
#: clock at dispatch); the pre-receipt variant started before it.
STARTED_MS = int((NOW.timestamp() + 20) * 1000)
PRE_RECEIPT_MS = int((NOW.timestamp() - 60) * 1000)
STARTED_ISO = datetime.fromtimestamp(STARTED_MS / 1000.0, UTC).isoformat()


class _ContinuationRpc:
    """The Reviewer RPC double for the production-shaped flow: like
    ``tests.test_merger_turns._AdmittingRpc`` it reads the owner adapter's
    starts at REQUEST time, but every owner start leaves its OWN new
    turn (``turn-1``, ``turn-2``, ...) with its own user item behind,
    exactly as a real task would, and earlier turns stay in history
    completed -- so a continuation is proven only by a NEW turn, never by
    re-reading the consumed one."""

    def __init__(self, flow: Any) -> None:
        self._flow = flow

    async def start(self) -> None:
        await self._flow.queue_rpc.start()

    def _starts(self) -> list[tuple[str, str]]:
        owner = self._flow.delivery._owner_start
        starts = getattr(owner, "admitted", None)
        if starts is None:
            starts = getattr(owner, "starts", None)
        return list(starts or [])

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        starts = self._starts()
        if method == "thread/turns/list":
            return {
                "data": [
                    {
                        "id": f"turn-{n}",
                        "status": "completed",
                        "createdAt": POST_DISPATCH_CREATED_AT,
                    }
                    for n in range(len(starts), 0, -1)
                ]
            }
        if method == "thread/items/list":
            turn_id = (params or {}).get("turnId")
            for n, (_, message) in enumerate(starts, start=1):
                if turn_id == f"turn-{n}":
                    item = {
                        "type": "userMessage",
                        "text": message,
                        "id": f"item-{n}",
                        "createdAt": POST_DISPATCH_CREATED_AT,
                    }
                    return {"data": [{"item": item}]}
            return {"data": []}
        return await self._flow.queue_rpc.request(method, params, timeout)

    async def close(self) -> None:
        await self._flow.queue_rpc.close()


class _Owner:
    """The managed Desktop-owner adapter: owner-started turns (the
    admission probe finds them through ``_ContinuationRpc``, or -- with no
    RPC surface -- through this adapter's own transcript) plus the
    transcript surface answering with the REAL parser's view. ``on_start``
    mutates the snapshot the way the desktop would (a new turn appears)."""

    def __init__(self) -> None:
        self.starts: list[tuple[str, str]] = []
        self.snapshot: dict[str, Any] | None = None
        self.transcript_calls: list[str] = []
        self.on_read: Any = None
        self.on_start: Any = None
        self.active: bool | None = False

    async def start(self, thread_id: str, message: str, *, cwd: str | None = None):
        self.starts.append((thread_id, message))
        if self.on_start is not None:
            self.on_start(thread_id, message)
        return OwnerStartOutcome(
            started=True, owner_client_id=OWNER, reason="owner_started"
        )

    async def thread_activity(self, thread_id: str) -> ThreadActivity:
        return ThreadActivity(owner_client_id=OWNER, active=self.active)

    async def thread_transcript(self, thread_id: str) -> ThreadTranscript | None:
        self.transcript_calls.append(thread_id)
        if self.on_read is not None:
            self.on_read()
        if self.snapshot is None:
            return None
        return parse_thread_transcript(self.snapshot, owner_client_id=OWNER)


def _user_item(item_id: str, text: str) -> dict[str, Any]:
    return {
        "type": "userMessage",
        "id": item_id,
        "content": [{"type": "text", "text": text, "text_elements": []}],
    }


def _turn_record(
    *,
    turn_id: str = TURN,
    thread_id: str = THREAD,
    started_ms: int | None = STARTED_MS,
    status: str | None = "completed",
    items: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "params": {"threadId": thread_id, "input": []},
        "turnId": turn_id,
        "error": None,
        "items": items if items is not None else [],
    }
    if started_ms is not None:
        record["turnStartedAtMs"] = started_ms
    if status is not None:
        record["status"] = status
    return record


def _snapshot(
    text: str,
    *,
    thread_id: str = THREAD,
    newer_exhausted: bool = True,
    runtime: str | None = "idle",
    turn: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
    requests: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    entities: dict[str, Any] = {
        "tail:9:local:b9a15342-870b-4be3-822a-0a674a6036e1": (
            turn if turn is not None else _turn_record(items=[_user_item(ITEM, text)])
        )
    }
    if extra:
        entities.update(extra)
    state: dict[str, Any] = {
        "id": thread_id,
        "resumeState": "resumed",
        "turns": [],
        "requests": requests if requests is not None else [],
        "turnHistory": {
            "kind": "canonical",
            "history": {
                "entitiesByKey": entities,
                "generation": 9,
                "isComplete": False,
                "islands": [
                    {
                        "id": "tail:9",
                        "entries": [{"key": k, "value": k} for k in entities],
                        "olderBoundary": {"status": "available"},
                        "newerBoundary": {
                            "status": "exhausted" if newer_exhausted else "available"
                        },
                    }
                ],
            },
        },
    }
    if runtime is not None:
        state["threadRuntimeStatus"] = {"type": runtime}
    return state


@pytest.fixture
def flow(tmp_path: Path) -> ProductionShapedFlow:
    harness = ProductionShapedFlow(tmp_path)
    harness.delivery._rpc_factory = lambda: _ContinuationRpc(harness)
    harness.delivery._admission_wait_seconds = 2.0
    harness.delivery._admission_poll_seconds = 1.0
    return harness


#: The advisory stat columns INFRA-411 removed from every blocking
#: comparison. They are still written, and never read as authority.
_IDENTITY_COLUMNS = (
    "manifest_device",
    "manifest_inode",
    "manifest_size",
    "manifest_mtime_ns",
    "manifest_mode",
)


def _replace_same_bytes(path: Path) -> None:
    """Replace the manifest with a byte-identical file: same digest, new
    stat identity (inode/mtime)."""

    content = path.read_bytes()
    replacement = path.with_name(path.name + ".tmp")
    replacement.write_bytes(content)
    replacement.chmod(0o444)
    path.chmod(0o644)
    path.unlink()
    replacement.rename(path)


def _rewrite_proof(flow: ProductionShapedFlow, event_id: str, **changes: Any) -> None:
    proof = AdmissionProof.from_json(_row(flow, event_id)["admission_proof_json"])
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE wake_deliveries SET admission_proof_json = ? WHERE event_id = ?",
            (dataclasses.replace(proof, **changes).as_json(), event_id),
        )


def _continue_in_owner_transcript(
    owner: _Owner, *, turn_id: str = "turn-2", item_id: str = "item-2"
) -> None:
    """The desktop's reaction to an owner start with NO RPC surface: a
    NEW in-progress turn carrying exactly the started message appears in
    the owner's transcript, started after the (new) receipt."""

    def on_start(thread_id: str, message: str) -> None:
        assert owner.snapshot is not None
        key = f"tail:9:local:{turn_id}"
        owner.snapshot["turnHistory"]["history"]["entitiesByKey"][key] = _turn_record(
            turn_id=turn_id,
            started_ms=STARTED_MS + 1_000,
            status="inProgress",
            items=[_user_item(item_id, message)],
        )
        owner.snapshot["turnHistory"]["history"]["islands"][0]["entries"].append(
            {"key": key, "value": key}
        )
        owner.snapshot["threadRuntimeStatus"] = {"type": "active"}

    owner.on_start = on_start


async def _deliver_real_wake(flow: ProductionShapedFlow, owner: _Owner) -> Any:
    """A REAL owner-started delivery whose admission proof names turn-1 /
    item-1, exactly as production would record it; then the Sol-owned
    lease the transition binds."""

    await flow.merger.ensure_thread(PROJECT)
    flow.delivery._owner_start = owner
    branch = flow.stage(ISSUE, SHA_A, pr_number=14)
    emitted = await flow.emitter.emit(PROJECT, ISSUE, verification=(("t", "ok"),))
    assert emitted.delivery.delivered is True
    assert emitted.delivery.reason == "owner_started"
    stamp = NOW.isoformat()
    with flow.database.transaction() as connection:
        connection.execute(
            "INSERT INTO worktree_leases("
            "lease_id, project_key, issue_id, repo_path, path, branch, remote, "
            "state, writer_role, writer_ref, writer_generation, "
            "submitted_candidate_sha, acquired_at, updated_at"
            ") VALUES (?, ?, ?, '/repo', ?, ?, 'origin', 'active', 'sol', ?, ?, "
            "?, ?, ?)",
            (
                LEASE_ID,
                PROJECT,
                ISSUE,
                f"/repo/.worktrees/{LEASE_ID}",
                branch,
                f"{THREAD}:{GENERATION}",
                WRITER_GENERATION,
                emitted.event.candidate_sha,
                stamp,
                stamp,
            ),
        )
    return emitted.event


def _row(flow: ProductionShapedFlow, event_id: str) -> Any:
    return flow.database.execute(
        "SELECT * FROM wake_deliveries WHERE project_key = ? AND event_id = ?",
        (PROJECT, event_id),
    ).fetchone()


def _expectation(
    flow: ProductionShapedFlow, event: Any, **overrides: Any
) -> StallExpectation:
    row = _row(flow, event.event_id)
    fields: dict[str, Any] = {
        "candidate_sha": event.candidate_sha,
        "issue_id": ISSUE,
        "lease_id": LEASE_ID,
        "thread_id": THREAD,
        "generation": GENERATION,
        "dispatch_key": row["dispatch_key"],
        "input_digest": row["input_digest"],
        "turn_id": TURN,
        "item_id": ITEM,
    }
    fields.update(overrides)
    return StallExpectation(**fields)


def _service(flow: ProductionShapedFlow, owner: _Owner) -> CompletedTurnStalls:
    return CompletedTurnStalls(
        flow.database,
        EventStore(flow.database),
        merger=flow.merger,
        owner=owner,
        retry=flow.turns.retry_stalled_wake,
        manifest_root=flow.manifest_root,
        now=lambda: datetime(2026, 9, 12, 19, tzinfo=UTC),
    )


def _events(flow: ProductionShapedFlow, event_type: str) -> list[dict[str, Any]]:
    rows = flow.database.execute(
        "SELECT payload_json FROM events WHERE event_type = ? ORDER BY sequence",
        (event_type,),
    ).fetchall()
    return [json.loads(r["payload_json"]) for r in rows]


def _event_count(flow: ProductionShapedFlow) -> int:
    return int(flow.database.scalar("SELECT COUNT(*) FROM events"))


# ----------------------------------------------------------------------
# 1. exact success: delivered -> stalled -> strict retry, no new input
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_exact_completed_turn_is_stalled_then_retried_without_new_input(
    flow: ProductionShapedFlow,
) -> None:
    owner = _Owner()
    event = await _deliver_real_wake(flow, owner)
    rendered = event.render(GENERATION)
    row_before = _row(flow, event.event_id)
    assert row_before["state"] == "delivered"
    proof = AdmissionProof.from_json(row_before["admission_proof_json"])
    assert (proof.turn_id, proof.item_id) == (TURN, ITEM)
    owner.snapshot = _snapshot(rendered)
    events_before = _event_count(flow)

    outcome = await _service(flow, owner).release(
        project_key=PROJECT, event_id=event.event_id, expected=_expectation(flow, event)
    )

    assert outcome.kind == "stalled_and_retried"
    assert outcome.retried is True
    # The strict continuation is a NEW owner-started turn carrying the
    # SAME wake identity -- never a re-read of the consumed turn, never a
    # second queue enqueue.
    assert outcome.delivered is True
    assert outcome.retry_reason == "owner_started"
    assert len(owner.starts) == 2  # the original delivery + one continuation
    assert owner.starts[1] == (THREAD, rendered)
    assert flow.processes.messages() == []  # never the queue CLI
    assert owner.transcript_calls == [THREAD]
    row = _row(flow, event.event_id)
    assert row["state"] == "delivered"  # stalled, continued, same row
    assert (row["thread_id"], row["generation"]) == (THREAD, GENERATION)
    assert row["dispatch_key"] == row_before["dispatch_key"]  # same identity
    assert row["input_digest"] == row_before["input_digest"]
    after = AdmissionProof.from_json(row["admission_proof_json"])
    assert (after.turn_id, after.item_id) == ("turn-2", "item-2")
    assert after.turn_id != proof.turn_id  # the consumed turn is never re-bound
    assert flow.merger.consumed_turn_ids(PROJECT, event.event_id) == frozenset({TURN})
    assert flow.turns.outstanding_wake(PROJECT) == (event, "delivered")
    stalled = _events(flow, "merger.turn_stalled")
    assert len(stalled) == 1
    assert stalled[0]["thread_id"] == THREAD and stalled[0]["generation"] == GENERATION
    assert "owner transcript" in stalled[0]["reason"]
    assert len(_events(flow, "merger.turn_retry_requested")) == 1
    marker = _events(flow, STALL_MARKER_EVENT)
    assert len(marker) == 1
    assert (marker[0]["turn_id"], marker[0]["item_id"]) == (TURN, ITEM)
    assert marker[0]["turn_started_at"] == STARTED_ISO
    assert marker[0]["lease_id"] == LEASE_ID
    assert marker[0]["lease_writer_generation"] == WRITER_GENERATION
    assert marker[0]["continuation_id"] == outcome.continuation_id
    assert marker[0]["consumed_proof_json"] == row_before["admission_proof_json"]
    assert marker[0]["dispatched_at"] == row_before["dispatched_at"]
    attempted = _events(flow, ATTEMPT_MARKER_EVENT)
    assert len(attempted) == 1
    assert attempted[0]["continuation_id"] == outcome.continuation_id
    retried = _events(flow, RETRY_MARKER_EVENT)
    assert len(retried) == 1
    assert (retried[0]["retried"], retried[0]["delivered"]) == (True, True)
    assert retried[0]["retry_reason"] == "owner_started"
    assert retried[0]["continuation_id"] == outcome.continuation_id
    # No Candidate, wake, task, Review or verdict was created.
    assert flow.database.scalar("SELECT COUNT(*) FROM wake_deliveries") == 1
    assert flow.database.scalar("SELECT COUNT(*) FROM reviews") == 0
    assert flow.database.scalar("SELECT COUNT(*) FROM submitted_verdicts") == 0
    assert _event_count(flow) > events_before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "drift",
    [
        "manifest_device",
        "manifest_inode",
        "manifest_size",
        "manifest_mtime_ns",
        "manifest_mode",
        "same_bytes_new_inode",
    ],
)
async def test_a_stat_drift_alone_still_stalls_and_retries(
    flow: ProductionShapedFlow, drift: str
) -> None:
    """INFRA-411 acceptance at the stall entry point.

    The stall CAS used to pin the whole registered stat identity, so a
    reboot's device renumbering -- or the new inode and mtime every
    manifest gets when the state directory is restored or relocated --
    refused ``CAS_DRIFT`` on a manifest whose bytes never changed. The
    content digest is now the only blocking identity term, so every one
    of these settles with no operator action.
    """

    owner = _Owner()
    event = await _deliver_real_wake(flow, owner)
    owner.snapshot = _snapshot(event.render(GENERATION))
    if drift == "same_bytes_new_inode":
        _replace_same_bytes(Path(event.manifest_path))
    else:
        with flow.database.transaction() as connection:
            connection.execute(
                f"UPDATE wake_deliveries SET {drift} = {drift} + 1 "
                "WHERE event_id = ?",
                (event.event_id,),
            )
    stale = {
        column: _row(flow, event.event_id)[column] for column in _IDENTITY_COLUMNS
    }

    outcome = await _service(flow, owner).release(
        project_key=PROJECT, event_id=event.event_id, expected=_expectation(flow, event)
    )

    assert outcome.kind == "stalled_and_retried"
    assert outcome.retried is True
    marker = _events(flow, STALL_MARKER_EVENT)
    assert len(marker) == 1
    # Critique MINOR-2: the marker no longer copies the five stat
    # columns of the very row it is written beside -- a verbatim copy
    # diagnoses nothing a SELECT on that row would not, and nothing
    # compares them. The row itself is still left exactly as found.
    assert not set(_IDENTITY_COLUMNS).intersection(marker[0])
    row = _row(flow, event.event_id)
    assert {column: row[column] for column in _IDENTITY_COLUMNS} == stale


@pytest.mark.asyncio
async def test_an_owed_replay_survives_a_byte_identical_manifest_at_a_new_inode(
    flow: ProductionShapedFlow,
) -> None:
    """INFRA-411: the owed-continuation guard re-proves the stall marker
    against the row and the file. A state-dir restore between the crash
    and the replay gives the manifest a new inode and mtime with the
    same bytes; the replay must still reach its retry."""

    owner = _Owner()
    event = await _deliver_real_wake(flow, owner)
    owner.snapshot = _snapshot(event.render(GENERATION))
    expected = _expectation(flow, event)
    await _crash_before_the_retry(flow, owner, event, expected)
    _replace_same_bytes(Path(event.manifest_path))

    outcome = await _service(flow, owner).release(
        project_key=PROJECT, event_id=event.event_id, expected=expected
    )

    assert outcome.kind == "retry_completed"
    assert outcome.retried is True
    assert len(_events(flow, RETRY_MARKER_EVENT)) == 1


# ----------------------------------------------------------------------
# 2. idempotent replay -> the recorded result, zero writes
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_identical_replay_returns_the_recorded_result_with_zero_writes(
    flow: ProductionShapedFlow,
) -> None:
    owner = _Owner()
    event = await _deliver_real_wake(flow, owner)
    owner.snapshot = _snapshot(event.render(GENERATION))
    expected = _expectation(flow, event)
    service = _service(flow, owner)
    first = await service.release(
        project_key=PROJECT, event_id=event.event_id, expected=expected
    )
    assert first.kind == "stalled_and_retried" and first.delivered is True
    row_before = tuple(_row(flow, event.event_id))
    events_before = _event_count(flow)

    second = await service.release(
        project_key=PROJECT, event_id=event.event_id, expected=expected
    )

    assert second.kind == "already_stalled"
    assert (second.retried, second.delivered, second.retry_reason) == (
        first.retried,
        first.delivered,
        first.retry_reason,
    )
    assert second.continuation_id == first.continuation_id
    assert owner.transcript_calls == [THREAD]  # the replay never re-reads
    assert len(owner.starts) == 2  # never a third start
    assert tuple(_row(flow, event.event_id)) == row_before
    assert _event_count(flow) == events_before

    for override in (
        {"turn_id": "turn-other"},
        {"lease_id": "lease-other"},
        {"lease_id": "nonexistent-lease"},
    ):
        with pytest.raises(StallRefused) as refused:
            await service.release(
                project_key=PROJECT,
                event_id=event.event_id,
                expected=dataclasses.replace(expected, **override),
            )
        assert refused.value.reason_code == "IDENTITY_MISMATCH"
    assert _event_count(flow) == events_before
    assert len(owner.starts) == 2


# ----------------------------------------------------------------------
# 3. partial transcript / wrong evidence -> refuse before effects
# ----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "variant,reason",
    [
        ("no_snapshot", "SCAN_UNCERTAIN"),
        ("newer_edge_open", "SCAN_UNCERTAIN"),
        ("other_thread", "SCAN_UNCERTAIN"),
        ("queue_unreadable", "SCAN_UNCERTAIN"),
        ("adapter_raises", "SCAN_UNCERTAIN"),
        ("turn_missing", "TURN_NOT_FOUND"),
        ("turn_other_thread", "TURN_MISMATCH"),
        ("turn_in_progress", "TURN_NOT_COMPLETED"),
        ("turn_failed", "TURN_NOT_COMPLETED"),
        ("turn_without_start", "TURN_MISMATCH"),
        ("pre_receipt", "PRE_RECEIPT"),
        ("item_missing", "ITEM_NOT_FOUND"),
        ("item_ambiguous", "ITEM_AMBIGUOUS"),
        ("wrong_text", "INPUT_MISMATCH"),
        ("partial_text", "INPUT_MISMATCH"),
        ("runtime_active", "TASK_ACTIVE"),
        ("runtime_missing", "TASK_ACTIVE"),
        ("other_turn_in_progress", "TASK_ACTIVE"),
        ("queued_same_input", "INPUT_CONFLICT"),
        ("requests_missing", "SCAN_UNCERTAIN"),
        ("requests_null", "SCAN_UNCERTAIN"),
        ("queued_older_contract_prefix", "INPUT_CONFLICT"),
        ("queued_identity_wrapper", "INPUT_CONFLICT"),
        ("other_queued_turn_carries_identity", "INPUT_CONFLICT"),
        ("queued_unknown_part_type", "SCAN_UNCERTAIN"),
        ("queued_missing_part_type", "SCAN_UNCERTAIN"),
    ],
)
async def test_partial_or_conflicting_evidence_refuses_before_effects(
    flow: ProductionShapedFlow, variant: str, reason: str
) -> None:
    owner = _Owner()
    event = await _deliver_real_wake(flow, owner)
    rendered = event.render(GENERATION)
    snapshot: dict[str, Any] | None = _snapshot(rendered)
    if variant == "no_snapshot":
        snapshot = None
    elif variant == "newer_edge_open":
        snapshot = _snapshot(rendered, newer_exhausted=False)
    elif variant == "other_thread":
        snapshot = _snapshot(rendered, thread_id="thr_other")
    elif variant == "queue_unreadable":
        snapshot = _snapshot(rendered, requests=[{"request": {"input": "x"}}])
    elif variant == "turn_missing":
        snapshot = _snapshot(rendered, turn=_turn_record(turn_id="turn-other"))
    elif variant == "turn_other_thread":
        snapshot = _snapshot(
            rendered,
            turn=_turn_record(
                thread_id="thr_other", items=[_user_item(ITEM, rendered)]
            ),
        )
    elif variant == "turn_in_progress":
        snapshot = _snapshot(
            rendered,
            turn=_turn_record(status="inProgress", items=[_user_item(ITEM, rendered)]),
            runtime="active",
        )
    elif variant == "turn_failed":
        snapshot = _snapshot(
            rendered,
            turn=_turn_record(status="failed", items=[_user_item(ITEM, rendered)]),
        )
    elif variant == "turn_without_start":
        snapshot = _snapshot(
            rendered,
            turn=_turn_record(started_ms=None, items=[_user_item(ITEM, rendered)]),
        )
    elif variant == "pre_receipt":
        snapshot = _snapshot(
            rendered,
            turn=_turn_record(
                started_ms=PRE_RECEIPT_MS, items=[_user_item(ITEM, rendered)]
            ),
        )
    elif variant == "item_missing":
        snapshot = _snapshot(
            rendered, turn=_turn_record(items=[_user_item("other-item", rendered)])
        )
    elif variant == "item_ambiguous":
        snapshot = _snapshot(
            rendered,
            turn=_turn_record(
                items=[_user_item(ITEM, rendered), _user_item(ITEM, rendered)]
            ),
        )
    elif variant == "wrong_text":
        snapshot = _snapshot(rendered.replace("generation=1", "generation=2"))
    elif variant == "partial_text":
        snapshot = _snapshot(rendered.replace(f" base={event.base_sha}", ""))
    elif variant == "runtime_active":
        snapshot = _snapshot(rendered, runtime="active")
    elif variant == "runtime_missing":
        snapshot = _snapshot(rendered, runtime=None)
    elif variant == "other_turn_in_progress":
        snapshot = _snapshot(
            rendered,
            extra={
                "tail:9:local:other": _turn_record(
                    turn_id="turn-2", status="inProgress", started_ms=STARTED_MS + 5
                )
            },
        )
    elif variant == "queued_same_input":
        snapshot = _snapshot(
            rendered,
            requests=[{"request": {"input": [{"type": "text", "text": rendered}]}}],
        )
    elif variant == "requests_missing":
        snapshot = _snapshot(rendered)
        del snapshot["requests"]
    elif variant == "requests_null":
        snapshot = _snapshot(rendered)
        snapshot["requests"] = None
    elif variant == "queued_older_contract_prefix":
        older = f"Hermes Sol Merger contract fif-0\n\nolder body\n\n{rendered}"
        snapshot = _snapshot(
            rendered,
            requests=[{"request": {"input": [{"type": "text", "text": older}]}}],
        )
    elif variant == "queued_identity_wrapper":
        wrapped = f"please re-review candidate={event.candidate_sha} now"
        snapshot = _snapshot(
            rendered,
            requests=[{"request": {"input": [{"type": "text", "text": wrapped}]}}],
        )
    elif variant == "queued_unknown_part_type":
        # An unknown part type carrying the identity: not a proven
        # representation, so the queue is unverifiable (Sol 8a318b17 C07).
        snapshot = _snapshot(
            rendered,
            requests=[{"request": {"input": [{"type": "rich", "text": rendered}]}}],
        )
    elif variant == "queued_missing_part_type":
        snapshot = _snapshot(
            rendered,
            requests=[{"request": {"input": [{"text": rendered}]}}],
        )
    elif variant == "other_queued_turn_carries_identity":
        snapshot = _snapshot(
            rendered,
            extra={
                "tail:9:local:queued-turn": _turn_record(
                    turn_id="turn-queued",
                    status="queued",
                    started_ms=STARTED_MS + 5_000,
                    items=[
                        _user_item(
                            "item-q", f"FABLE_READY event={event.event_id} (queued)"
                        )
                    ],
                )
            },
        )
    owner.snapshot = snapshot
    if variant == "adapter_raises":

        def boom() -> None:
            raise RuntimeError("desktop IPC socket vanished")

        owner.on_read = boom
    row_before = tuple(_row(flow, event.event_id))
    events_before = _event_count(flow)
    starts_before = len(owner.starts)

    with pytest.raises(StallRefused) as refused:
        await _service(flow, owner).release(
            project_key=PROJECT,
            event_id=event.event_id,
            expected=_expectation(flow, event),
        )

    assert refused.value.reason_code == reason
    assert tuple(_row(flow, event.event_id)) == row_before
    assert _event_count(flow) == events_before
    assert len(owner.starts) == starts_before
    assert flow.processes.messages() == []


# ----------------------------------------------------------------------
# 4. identity / durable-state mismatch -> refuse before reading the owner
# ----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides,reason",
    [
        ({"candidate_sha": "9" * 40}, "IDENTITY_MISMATCH"),
        ({"issue_id": "ENG-10"}, "IDENTITY_MISMATCH"),
        ({"thread_id": "thr_other"}, "IDENTITY_MISMATCH"),
        ({"generation": 2}, "IDENTITY_MISMATCH"),
        ({"dispatch_key": "0" * 64}, "RECEIPT_MISMATCH"),
        ({"input_digest": "0" * 64}, "RECEIPT_MISMATCH"),
        ({"turn_id": "turn-other"}, "PROOF_MISMATCH"),
        ({"item_id": "item-other"}, "PROOF_MISMATCH"),
        ({"lease_id": "lease-missing"}, "LEASE_MISMATCH"),
    ],
)
async def test_conflicting_identity_refuses_before_reading_the_owner(
    flow: ProductionShapedFlow, overrides: dict[str, Any], reason: str
) -> None:
    owner = _Owner()
    event = await _deliver_real_wake(flow, owner)
    owner.snapshot = _snapshot(event.render(GENERATION))
    row_before = tuple(_row(flow, event.event_id))
    events_before = _event_count(flow)

    with pytest.raises(StallRefused) as refused:
        await _service(flow, owner).release(
            project_key=PROJECT,
            event_id=event.event_id,
            expected=_expectation(flow, event, **overrides),
        )

    assert refused.value.reason_code == reason
    assert owner.transcript_calls == []
    assert tuple(_row(flow, event.event_id)) == row_before
    assert _event_count(flow) == events_before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mutate,reason",
    [
        ("row_pending", "NOT_DELIVERED"),
        ("row_stalled", "NOT_DELIVERED"),
        ("proof_missing", "PROOF_MISMATCH"),
        ("proof_queue_receipt", "PROOF_MISMATCH"),
        ("verdict_submitted", "VERDICT_EXISTS"),
        ("review_exists", "VERDICT_EXISTS"),
        ("settlement_exists", "VERDICT_EXISTS"),
        ("lease_reclaimed", "LEASE_MISMATCH"),
        ("lease_other_candidate", "LEASE_MISMATCH"),
        ("lease_fable_writer", "LEASE_MISMATCH"),
        ("lease_wrong_writer_task", "LEASE_MISMATCH"),
        ("lease_wrong_writer_generation", "LEASE_MISMATCH"),
        ("channel_not_ready", "REVIEWER_MISMATCH"),
        ("channel_other_generation", "REVIEWER_MISMATCH"),
        ("manifest_tampered", "DIGEST_MISMATCH"),
        ("proof_wrong_project", "PROOF_MISMATCH"),
        ("proof_wrong_issue", "PROOF_MISMATCH"),
        ("proof_admitted_at_null", "PROOF_MISMATCH"),
        ("proof_admitted_at_invalid", "PROOF_MISMATCH"),
        ("proof_admitted_pre_receipt", "PROOF_MISMATCH"),
        ("proof_dispatched_at_mismatch", "PROOF_MISMATCH"),
        ("row_receipt_advanced", "PROOF_MISMATCH"),
    ],
)
async def test_drifted_durable_state_refuses_before_reading_the_owner(
    flow: ProductionShapedFlow, mutate: str, reason: str
) -> None:
    owner = _Owner()
    event = await _deliver_real_wake(flow, owner)
    expected = _expectation(flow, event)
    stamp = NOW.isoformat()
    with flow.database.transaction() as connection:
        if mutate == "row_pending":
            connection.execute(
                "UPDATE wake_deliveries SET state = 'pending' WHERE event_id = ?",
                (event.event_id,),
            )
        elif mutate == "row_stalled":
            connection.execute(
                "UPDATE wake_deliveries SET state = 'stalled' WHERE event_id = ?",
                (event.event_id,),
            )
        elif mutate == "proof_missing":
            connection.execute(
                "UPDATE wake_deliveries SET admission_proof_json = NULL, "
                "admission_kind = NULL WHERE event_id = ?",
                (event.event_id,),
            )
        elif mutate == "proof_queue_receipt":
            import dataclasses

            proof = AdmissionProof.from_json(
                _row(flow, event.event_id)["admission_proof_json"]
            )
            queued = dataclasses.replace(
                proof,
                kind="queue_receipt",
                turn_id=None,
                item_id=None,
                queue_item_id="q-1",
            )
            connection.execute(
                "UPDATE wake_deliveries SET admission_proof_json = ?, "
                "admission_kind = 'queue_receipt' WHERE event_id = ?",
                (queued.as_json(), event.event_id),
            )
        elif mutate == "verdict_submitted":
            connection.execute(
                "INSERT INTO submitted_verdicts(event_id, project_key, issue_id, "
                "candidate_sha, reviewed_thread_id, reviewed_generation, verdict_json, "
                "state, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, '{}', "
                "'submitted', ?, ?)",
                (
                    event.event_id,
                    PROJECT,
                    ISSUE,
                    event.candidate_sha,
                    THREAD,
                    1,
                    stamp,
                    stamp,
                ),
            )
        elif mutate == "review_exists":
            connection.execute(
                "INSERT INTO reviews(review_id, project_key, issue_id, event_id, "
                "repository, branch, pr_number, reviewed_sha, state, created_at, "
                "updated_at) VALUES (?, ?, ?, ?, 'r', 'b', 14, ?, 'approved', ?, ?)",
                (
                    f"review:{PROJECT}:{event.event_id}",
                    PROJECT,
                    ISSUE,
                    event.event_id,
                    event.candidate_sha,
                    stamp,
                    stamp,
                ),
            )
        elif mutate == "settlement_exists":
            connection.execute(
                "INSERT INTO merge_settlements(settlement_id, project_key, issue_id, "
                "event_id, repository, branch, pr_number, base_sha, candidate_sha, "
                "thread_id, thread_generation, manifest_version, path, state, "
                "created_at, updated_at) VALUES ('s-1', ?, ?, ?, 'r', 'b', 14, ?, ?, "
                "?, 1, 1, 'guarded', 'recorded', ?, ?)",
                (
                    PROJECT,
                    ISSUE,
                    event.event_id,
                    event.base_sha,
                    event.candidate_sha,
                    THREAD,
                    stamp,
                    stamp,
                ),
            )
        elif mutate == "lease_reclaimed":
            connection.execute(
                "UPDATE worktree_leases SET state = 'reclaimed' WHERE lease_id = ?",
                (LEASE_ID,),
            )
        elif mutate == "lease_other_candidate":
            connection.execute(
                "UPDATE worktree_leases SET submitted_candidate_sha = ? "
                "WHERE lease_id = ?",
                ("8" * 40, LEASE_ID),
            )
        elif mutate == "lease_fable_writer":
            connection.execute(
                "UPDATE worktree_leases SET writer_role = 'fable', "
                "writer_ref = NULL WHERE lease_id = ?",
                (LEASE_ID,),
            )
        elif mutate == "lease_wrong_writer_task":
            connection.execute(
                "UPDATE worktree_leases SET writer_ref = 'another-task:99' "
                "WHERE lease_id = ?",
                (LEASE_ID,),
            )
        elif mutate == "lease_wrong_writer_generation":
            connection.execute(
                "UPDATE worktree_leases SET writer_ref = ? WHERE lease_id = ?",
                (f"{THREAD}:7", LEASE_ID),
            )
        elif mutate == "row_receipt_advanced":
            connection.execute(
                "UPDATE wake_deliveries SET dispatched_at = "
                "'2099-01-01T00:00:00+00:00' WHERE event_id = ?",
                (event.event_id,),
            )
        elif mutate == "channel_not_ready":
            connection.execute(
                "UPDATE reviewer_channels SET state = 'configuring' "
                "WHERE project_key = ?",
                (PROJECT,),
            )
        elif mutate == "channel_other_generation":
            connection.execute(
                "UPDATE reviewer_channels SET generation = 2 WHERE project_key = ?",
                (PROJECT,),
            )
    if mutate == "manifest_tampered":
        path = Path(event.manifest_path)
        path.chmod(0o644)
        path.write_text(path.read_text() + "\n")
        path.chmod(0o444)
    elif mutate == "proof_wrong_project":
        _rewrite_proof(flow, event.event_id, project_key="other-project")
    elif mutate == "proof_wrong_issue":
        _rewrite_proof(flow, event.event_id, issue_id="ENG-404")
    elif mutate == "proof_admitted_at_null":
        _rewrite_proof(flow, event.event_id, admitted_at=None)
    elif mutate == "proof_admitted_at_invalid":
        _rewrite_proof(flow, event.event_id, admitted_at="not-a-moment")
    elif mutate == "proof_admitted_pre_receipt":
        _rewrite_proof(flow, event.event_id, admitted_at="2020-01-01T00:00:00+00:00")
    elif mutate == "proof_dispatched_at_mismatch":
        _rewrite_proof(
            flow, event.event_id, dispatched_at="2026-08-28T11:00:00+00:00"
        )
    owner.snapshot = _snapshot(event.render(GENERATION))
    row_before = tuple(_row(flow, event.event_id))
    events_before = _event_count(flow)

    with pytest.raises(StallRefused) as refused:
        await _service(flow, owner).release(
            project_key=PROJECT, event_id=event.event_id, expected=expected
        )

    assert refused.value.reason_code == reason
    assert owner.transcript_calls == []
    assert tuple(_row(flow, event.event_id)) == row_before
    assert _event_count(flow) == events_before


# ----------------------------------------------------------------------
# 5. transaction race -> refuse without partial writes
# ----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "race",
    [
        "verdict_submitted_during_scan",
        "row_claimed_during_scan",
        "lease_moved",
        "lease_transferred_during_scan",
        "lease_epoch_bumped_during_scan",
        "manifest_digest_changed_during_scan",
        "payload_changed_during_scan",
        "receipt_advanced_during_scan",
        "proof_rewritten_during_scan",
    ],
)
async def test_state_that_changes_during_the_scan_refuses_without_partial_writes(
    flow: ProductionShapedFlow, race: str
) -> None:
    owner = _Owner()
    event = await _deliver_real_wake(flow, owner)
    owner.snapshot = _snapshot(event.render(GENERATION))
    stamp = NOW.isoformat()

    def race_state() -> None:
        with flow.database.transaction() as connection:
            if race == "verdict_submitted_during_scan":
                connection.execute(
                    "INSERT INTO submitted_verdicts(event_id, project_key, issue_id, "
                    "candidate_sha, reviewed_thread_id, reviewed_generation, "
                    "verdict_json, state, created_at, updated_at) VALUES "
                    "(?, ?, ?, ?, ?, 1, '{}', 'submitted', ?, ?)",
                    (
                        event.event_id,
                        PROJECT,
                        ISSUE,
                        event.candidate_sha,
                        THREAD,
                        stamp,
                        stamp,
                    ),
                )
            elif race == "row_claimed_during_scan":
                connection.execute(
                    "UPDATE wake_deliveries SET state = 'claimed', "
                    "claim_token = 'tok', "
                    "claim_expires_at = '2999-01-01T00:00:00+00:00' WHERE event_id = ?",
                    (event.event_id,),
                )
            elif race == "lease_moved":
                connection.execute(
                    "UPDATE worktree_leases SET submitted_candidate_sha = ? "
                    "WHERE lease_id = ?",
                    ("7" * 40, LEASE_ID),
                )
            elif race == "lease_transferred_during_scan":
                connection.execute(
                    "UPDATE worktree_leases SET writer_role = 'fable', "
                    "writer_ref = NULL, writer_generation = writer_generation + 1 "
                    "WHERE lease_id = ?",
                    (LEASE_ID,),
                )
            elif race == "lease_epoch_bumped_during_scan":
                connection.execute(
                    "UPDATE worktree_leases SET writer_generation = "
                    "writer_generation + 2 WHERE lease_id = ?",
                    (LEASE_ID,),
                )
            elif race == "manifest_digest_changed_during_scan":
                connection.execute(
                    "UPDATE wake_deliveries SET manifest_digest = ? "
                    "WHERE event_id = ?",
                    ("f" * 64, event.event_id),
                )
            elif race == "payload_changed_during_scan":
                connection.execute(
                    "UPDATE wake_deliveries SET base_sha = ? WHERE event_id = ?",
                    ("9" * 40, event.event_id),
                )
            elif race == "receipt_advanced_during_scan":
                connection.execute(
                    "UPDATE wake_deliveries SET dispatched_at = "
                    "'2099-01-01T00:00:00+00:00' WHERE event_id = ?",
                    (event.event_id,),
                )
            else:
                proof = AdmissionProof.from_json(
                    _row(flow, event.event_id)["admission_proof_json"]
                )
                connection.execute(
                    "UPDATE wake_deliveries SET admission_proof_json = ? "
                    "WHERE event_id = ?",
                    (
                        dataclasses.replace(
                            proof, observed_at="2026-09-01T00:00:00+00:00"
                        ).as_json(),
                        event.event_id,
                    ),
                )

    owner.on_read = race_state
    events_before = _event_count(flow)
    receipt_before = _row(flow, event.event_id)["dispatch_key"]

    with pytest.raises(StallRefused) as refused:
        await _service(flow, owner).release(
            project_key=PROJECT,
            event_id=event.event_id,
            expected=_expectation(flow, event),
        )

    assert refused.value.reason_code == "CAS_DRIFT"
    row = _row(flow, event.event_id)
    assert row["state"] != "stalled"
    assert row["dispatch_key"] == receipt_before  # the receipt is never retired
    assert row["admission_proof_json"] is not None
    assert _event_count(flow) == events_before
    assert len(owner.starts) == 1
    assert _events(flow, STALL_MARKER_EVENT) == []
    assert _events(flow, "merger.turn_stalled") == []
    assert _events(flow, ATTEMPT_MARKER_EVENT) == []


# ----------------------------------------------------------------------
# 6. the retry outcome is recorded even when the redelivery is not proven
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_retry_that_cannot_redeliver_is_recorded_and_stays_stalled(
    flow: ProductionShapedFlow,
) -> None:
    owner = _Owner()
    event = await _deliver_real_wake(flow, owner)
    owner.snapshot = _snapshot(event.render(GENERATION))
    expected = _expectation(flow, event)
    # The strict retry itself refuses when no owner endpoint backs turn
    # starts: the stall stands, the retry outcome is recorded as
    # NON-success, and the same continuation remains actionable later.
    flow.delivery._owner_start = None
    flow.delivery._rpc_factory = None

    outcome = await _service(flow, owner).release(
        project_key=PROJECT, event_id=event.event_id, expected=expected
    )

    assert outcome.kind == "stalled_and_retried"
    assert outcome.retried is False
    assert outcome.delivered is False
    assert outcome.retry_reason.startswith("blocked:")
    assert _row(flow, event.event_id)["state"] == "stalled"
    assert len(_events(flow, "merger.turn_stalled")) == 1
    # A blocked retry never consumed the row, so it seals NO terminal
    # result (Sol e240d5d0 C05): the continuation stays owed and another
    # authorized caller can still complete it.
    assert _events(flow, RETRY_MARKER_EVENT) == []
    # Replay re-runs the owed continuation, still blocked, still non-success;
    # it never re-stalls or resends.
    again = await _service(flow, owner).release(
        project_key=PROJECT, event_id=event.event_id, expected=expected
    )
    assert again.kind == "retry_completed"
    assert again.delivered is False and again.retried is False
    assert again.retry_reason.startswith("blocked:")
    assert again.continuation_id == outcome.continuation_id
    assert _row(flow, event.event_id)["state"] == "stalled"
    assert len(_events(flow, ATTEMPT_MARKER_EVENT)) == 2
    assert _events(flow, RETRY_MARKER_EVENT) == []
    assert len(owner.starts) == 1


# ----------------------------------------------------------------------
# 7. C04: the continuation is a real owner-only start on this host
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_owner_only_continuation_starts_once_and_reaches_submit_review(
    flow: ProductionShapedFlow,
) -> None:
    """The production owner-capability composition on this host: no App
    Server proof surface, the managed owner adapter both starts the turn
    and exposes the transcript. Exactly one continuation is proven from a
    NEW turn carrying the same wake identity, and the preserved wake then
    accepts Sol's real structured ``submit_review`` result."""

    owner = _Owner()
    event = await _deliver_real_wake(flow, owner)
    rendered = event.render(GENERATION)
    branch = str(_row(flow, event.event_id)["branch"])
    owner.snapshot = _snapshot(rendered)
    _continue_in_owner_transcript(owner)
    flow.delivery._rpc_factory = None  # no proxy socket on this host
    expected = _expectation(flow, event)

    outcome = await _service(flow, owner).release(
        project_key=PROJECT, event_id=event.event_id, expected=expected
    )

    assert outcome.kind == "stalled_and_retried"
    assert (outcome.retried, outcome.delivered) == (True, True)
    assert outcome.retry_reason == "owner_started"
    assert len(owner.starts) == 2
    assert owner.starts[1] == (THREAD, rendered)  # same task, same input identity
    assert flow.processes.messages() == []
    row = _row(flow, event.event_id)
    assert row["state"] == "delivered"
    proof = AdmissionProof.from_json(row["admission_proof_json"])
    assert (proof.turn_id, proof.item_id) == ("turn-2", "item-2")
    assert proof.thread_id == THREAD
    assert flow.database.scalar("SELECT COUNT(*) FROM wake_deliveries") == 1

    settled = await flow.turns.submit_review(
        PROJECT,
        **_submission(
            event.event_id,
            ISSUE,
            event.candidate_sha,
            flow.verdict(event.candidate_sha, branch, 14, defect=True),
        ),
    )

    assert settled.kind == "corrections_required"
    assert settled.event_id == event.event_id
    assert flow.database.scalar("SELECT COUNT(*) FROM submitted_verdicts") == 1
    assert len(owner.starts) == 2  # the verdict never needed another input


@pytest.mark.asyncio
async def test_old_proof_alone_never_satisfies_the_continuation(
    flow: ProductionShapedFlow,
) -> None:
    """The original turn stays completed and the task idle; the owner start
    is accepted but no new turn ever becomes visible. The continuation is
    attempted exactly once, reported as NON-success, and replay never
    starts a third time."""

    owner = _Owner()
    event = await _deliver_real_wake(flow, owner)
    owner.snapshot = _snapshot(event.render(GENERATION))
    flow.delivery._rpc_factory = None
    expected = _expectation(flow, event)
    service = _service(flow, owner)

    outcome = await service.release(
        project_key=PROJECT, event_id=event.event_id, expected=expected
    )

    assert outcome.kind == "stalled_and_retried"
    assert outcome.retried is True
    assert outcome.delivered is False
    assert outcome.retry_reason in ("admission_unproven", "admission_uncertain")
    assert len(owner.starts) == 2
    row = _row(flow, event.event_id)
    assert row["state"] == "pending"
    assert row["dispatch_key"] is not None  # the continuation's receipt is retained
    assert row["admission_proof_json"] is None

    again = await service.release(
        project_key=PROJECT, event_id=event.event_id, expected=expected
    )
    assert again.kind == "already_stalled" and again.delivered is False
    assert len(owner.starts) == 2  # never a third start
    assert _row(flow, event.event_id)["state"] == "pending"


# ----------------------------------------------------------------------
# 8. C05: crash and partial outcomes never masquerade as replay success
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_crash_after_the_stall_before_the_retry_runs_the_owed_step_once(
    flow: ProductionShapedFlow,
) -> None:
    owner = _Owner()
    event = await _deliver_real_wake(flow, owner)
    owner.snapshot = _snapshot(event.render(GENERATION))
    expected = _expectation(flow, event)
    crashing = _service(flow, owner)

    async def crash(project_key: str, event_id: str, **kwargs: Any) -> Any:
        raise RuntimeError("simulated crash before the strict retry")

    crashing._retry = crash
    with pytest.raises(RuntimeError, match="simulated crash"):
        await crashing.release(
            project_key=PROJECT, event_id=event.event_id, expected=expected
        )
    assert _row(flow, event.event_id)["state"] == "stalled"
    assert len(_events(flow, STALL_MARKER_EVENT)) == 1
    assert len(_events(flow, ATTEMPT_MARKER_EVENT)) == 1
    assert _events(flow, RETRY_MARKER_EVENT) == []
    assert len(owner.starts) == 1

    resumed = await _service(flow, owner).release(
        project_key=PROJECT, event_id=event.event_id, expected=expected
    )

    assert resumed.kind == "retry_completed"
    assert (resumed.retried, resumed.delivered) == (True, True)
    stall_marker = _events(flow, STALL_MARKER_EVENT)[0]
    assert resumed.continuation_id == stall_marker["continuation_id"]
    assert len(owner.starts) == 2  # exactly the one owed continuation
    assert len(_events(flow, STALL_MARKER_EVENT)) == 1  # never re-stalled
    assert len(_events(flow, ATTEMPT_MARKER_EVENT)) == 2
    assert len(_events(flow, RETRY_MARKER_EVENT)) == 1
    assert _row(flow, event.event_id)["state"] == "delivered"
    again = await _service(flow, owner).release(
        project_key=PROJECT, event_id=event.event_id, expected=expected
    )
    assert again.kind == "already_stalled" and again.delivered is True
    assert len(owner.starts) == 2


@pytest.mark.asyncio
async def test_crash_after_the_retry_before_its_record_reconciles_from_the_row(
    flow: ProductionShapedFlow,
) -> None:
    owner = _Owner()
    event = await _deliver_real_wake(flow, owner)
    owner.snapshot = _snapshot(event.render(GENERATION))
    expected = _expectation(flow, event)
    crashing = _service(flow, owner)

    def crash(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("simulated crash before the result was recorded")

    crashing._record_result = crash  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="simulated crash"):
        await crashing.release(
            project_key=PROJECT, event_id=event.event_id, expected=expected
        )
    row = _row(flow, event.event_id)
    assert row["state"] == "delivered"  # the continuation landed and was proven
    assert AdmissionProof.from_json(row["admission_proof_json"]).turn_id == "turn-2"
    assert len(owner.starts) == 2
    assert _events(flow, RETRY_MARKER_EVENT) == []

    resumed = await _service(flow, owner).release(
        project_key=PROJECT, event_id=event.event_id, expected=expected
    )

    assert resumed.kind == "already_stalled"
    assert (resumed.retried, resumed.delivered) == (True, True)
    assert resumed.retry_reason == "reconciled_from_durable_state"
    assert len(owner.starts) == 2  # no second continuation
    recorded = _events(flow, RETRY_MARKER_EVENT)
    assert len(recorded) == 1 and recorded[0]["delivered"] is True
    assert tuple(_row(flow, event.event_id)) == tuple(row)


@pytest.mark.asyncio
async def test_an_attempted_continuation_with_an_unsettled_row_refuses_on_replay(
    flow: ProductionShapedFlow,
) -> None:
    """The continuation was attempted, its send retained a receipt but no
    proof, and its result was never recorded: replay refuses explicitly
    instead of guessing or resending."""

    owner = _Owner()
    event = await _deliver_real_wake(flow, owner)
    owner.snapshot = _snapshot(event.render(GENERATION))
    flow.delivery._rpc_factory = None  # the owner start's turn never shows
    expected = _expectation(flow, event)
    outcome = await _service(flow, owner).release(
        project_key=PROJECT, event_id=event.event_id, expected=expected
    )
    assert outcome.delivered is False
    assert _row(flow, event.event_id)["state"] == "pending"
    with flow.database.transaction() as connection:
        connection.execute(
            "DELETE FROM events WHERE event_type = ?", (RETRY_MARKER_EVENT,)
        )
    row_before = tuple(_row(flow, event.event_id))
    events_before = _event_count(flow)

    with pytest.raises(StallRefused) as refused:
        await _service(flow, owner).release(
            project_key=PROJECT, event_id=event.event_id, expected=expected
        )

    assert refused.value.reason_code == "RETRY_UNRESOLVED"
    assert tuple(_row(flow, event.event_id)) == row_before
    assert _event_count(flow) == events_before
    assert len(owner.starts) == 2


# ----------------------------------------------------------------------
# 8b. Sol 8a318b17: owed replay re-proves authority; one settled result;
#     durable reconciliation needs a valid NEW-turn proof
# ----------------------------------------------------------------------


async def _crash_before_the_retry(
    flow: ProductionShapedFlow, owner: _Owner, event: Any, expected: StallExpectation
) -> None:
    crashing = _service(flow, owner)

    async def crash(project_key: str, event_id: str, **kwargs: Any) -> Any:
        raise RuntimeError("simulated crash before the strict retry")

    crashing._retry = crash
    with pytest.raises(RuntimeError, match="simulated crash"):
        await crashing.release(
            project_key=PROJECT, event_id=event.event_id, expected=expected
        )
    assert _row(flow, event.event_id)["state"] == "stalled"
    assert len(_events(flow, ATTEMPT_MARKER_EVENT)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mutate,reason",
    [
        ("lease_transferred", "STALE_AUTHORITY"),
        ("lease_reclaimed", "STALE_AUTHORITY"),
        ("lease_epoch_bumped", "STALE_AUTHORITY"),
        ("lease_other_candidate", "STALE_AUTHORITY"),
        ("base_sha", "CAS_DRIFT"),
        ("branch", "CAS_DRIFT"),
        ("status", "CAS_DRIFT"),
        ("manifest_path", "CAS_DRIFT"),
        ("manifest_digest", "CAS_DRIFT"),
        ("verdict_submitted", "VERDICT_EXISTS"),
        ("row_claimed", "CAS_DRIFT"),
        ("channel_replaced", "REVIEWER_MISMATCH"),
    ],
)
async def test_owed_replay_revalidates_authority_and_payload_before_any_attempt(
    flow: ProductionShapedFlow, mutate: str, reason: str
) -> None:
    """Sol 8a318b17 C01/C02: after a crash before the strict retry, a
    transferred or re-issued lease, a changed immutable payload/manifest, a
    verdict or a claim refuses the owed continuation with no attempt event,
    no row mutation and no owner start."""

    owner = _Owner()
    event = await _deliver_real_wake(flow, owner)
    owner.snapshot = _snapshot(event.render(GENERATION))
    expected = _expectation(flow, event)
    await _crash_before_the_retry(flow, owner, event, expected)
    stamp = NOW.isoformat()
    with flow.database.transaction() as connection:
        if mutate == "lease_transferred":
            connection.execute(
                "UPDATE worktree_leases SET writer_role = 'fable', "
                "writer_ref = 'foreign:9', writer_generation = writer_generation + 1 "
                "WHERE lease_id = ?",
                (LEASE_ID,),
            )
        elif mutate == "lease_reclaimed":
            connection.execute(
                "UPDATE worktree_leases SET state = 'reclaimed' WHERE lease_id = ?",
                (LEASE_ID,),
            )
        elif mutate == "lease_epoch_bumped":
            connection.execute(
                "UPDATE worktree_leases SET writer_generation = "
                "writer_generation + 1 WHERE lease_id = ?",
                (LEASE_ID,),
            )
        elif mutate == "lease_other_candidate":
            connection.execute(
                "UPDATE worktree_leases SET submitted_candidate_sha = ? "
                "WHERE lease_id = ?",
                ("7" * 40, LEASE_ID),
            )
        elif mutate == "base_sha":
            connection.execute(
                "UPDATE wake_deliveries SET base_sha = ? WHERE event_id = ?",
                ("9" * 40, event.event_id),
            )
        elif mutate == "branch":
            connection.execute(
                "UPDATE wake_deliveries SET branch = 'feature/other' "
                "WHERE event_id = ?",
                (event.event_id,),
            )
        elif mutate == "status":
            connection.execute(
                "UPDATE wake_deliveries SET status = 'FABLE_REWORK_READY' "
                "WHERE event_id = ?",
                (event.event_id,),
            )
        elif mutate == "manifest_path":
            connection.execute(
                "UPDATE wake_deliveries SET manifest_path = ? WHERE event_id = ?",
                (
                    str(Path(event.manifest_path).with_name("evt-x.json")),
                    event.event_id,
                ),
            )
        elif mutate == "manifest_digest":
            connection.execute(
                "UPDATE wake_deliveries SET manifest_digest = ? WHERE event_id = ?",
                ("f" * 64, event.event_id),
            )
        elif mutate == "verdict_submitted":
            connection.execute(
                "INSERT INTO submitted_verdicts(event_id, project_key, issue_id, "
                "candidate_sha, reviewed_thread_id, reviewed_generation, "
                "verdict_json, state, created_at, updated_at) VALUES "
                "(?, ?, ?, ?, ?, 1, '{}', 'submitted', ?, ?)",
                (
                    event.event_id,
                    PROJECT,
                    ISSUE,
                    event.candidate_sha,
                    THREAD,
                    stamp,
                    stamp,
                ),
            )
        elif mutate == "row_claimed":
            connection.execute(
                "UPDATE wake_deliveries SET claim_token = 'tok', "
                "claim_expires_at = '2999-01-01T00:00:00+00:00' WHERE event_id = ?",
                (event.event_id,),
            )
        elif mutate == "channel_replaced":
            connection.execute(
                "UPDATE reviewer_channels SET thread_id = 'thr_replacement', "
                "generation = 2 WHERE project_key = ?",
                (PROJECT,),
            )
    row_before = tuple(_row(flow, event.event_id))
    events_before = _event_count(flow)

    with pytest.raises(StallRefused) as refused:
        await _service(flow, owner).release(
            project_key=PROJECT, event_id=event.event_id, expected=expected
        )

    assert refused.value.reason_code == reason
    assert tuple(_row(flow, event.event_id)) == row_before
    assert _event_count(flow) == events_before  # no attempt, requeue or result
    assert len(_events(flow, ATTEMPT_MARKER_EVENT)) == 1
    assert _events(flow, RETRY_MARKER_EVENT) == []
    assert len(owner.starts) == 1


@pytest.mark.asyncio
async def test_concurrent_owed_replays_settle_one_authoritative_result(
    flow: ProductionShapedFlow,
) -> None:
    """Sol 8a318b17 C05: caller A claims the owed continuation and pauses
    before its retry; caller B completes the real continuation; A resumes.
    Exactly one authoritative (successful) result is recorded, A never
    overwrites it with a stale ``not_stalled`` failure, and later replays
    return the stable success with no further start."""

    owner = _Owner()
    event = await _deliver_real_wake(flow, owner)
    owner.snapshot = _snapshot(event.render(GENERATION))
    expected = _expectation(flow, event)
    await _crash_before_the_retry(flow, owner, event, expected)
    a_claimed = asyncio.Event()
    a_proceed = asyncio.Event()
    service_a = _service(flow, owner)
    real_retry = service_a._retry

    async def paused_retry(project_key: str, event_id: str, **kwargs: Any) -> Any:
        a_claimed.set()
        await a_proceed.wait()
        return await real_retry(project_key, event_id, **kwargs)

    service_a._retry = paused_retry

    async def caller_b() -> Any:
        await a_claimed.wait()
        outcome = await _service(flow, owner).release(
            project_key=PROJECT, event_id=event.event_id, expected=expected
        )
        a_proceed.set()
        return outcome

    outcome_a, outcome_b = await asyncio.gather(
        service_a.release(
            project_key=PROJECT, event_id=event.event_id, expected=expected
        ),
        caller_b(),
    )

    assert outcome_b.kind == "retry_completed"
    assert (outcome_b.retried, outcome_b.delivered) == (True, True)
    assert outcome_a.kind == "already_stalled"
    assert (outcome_a.retried, outcome_a.delivered) == (True, True)
    assert outcome_a.retry_reason == outcome_b.retry_reason
    assert outcome_a.continuation_id == outcome_b.continuation_id
    recorded = _events(flow, RETRY_MARKER_EVENT)
    assert len(recorded) == 1 and recorded[0]["delivered"] is True
    assert len(owner.starts) == 2  # initial + exactly one continuation
    later = await _service(flow, owner).release(
        project_key=PROJECT, event_id=event.event_id, expected=expected
    )
    assert later.kind == "already_stalled" and later.delivered is True
    assert len(_events(flow, RETRY_MARKER_EVENT)) == 1
    assert len(owner.starts) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "proof",
    [
        "malformed",
        "foreign_project",
        "foreign_issue",
        "receipt_mismatch",
        "consumed_turn",
        "queue_only",
        "admitted_before_receipt",
    ],
)
async def test_durable_reconciliation_requires_a_valid_new_turn_proof(
    flow: ProductionShapedFlow, proof: str
) -> None:
    """Sol 8a318b17 C06: after a crash between the retry's effects and its
    result record, the durable row's proof must be canonically valid,
    bound to the current receipt and identity, and name a NEW turn (never
    the consumed one, never queue-only evidence) before success is ever
    recorded; otherwise replay refuses without a result marker or start."""

    owner = _Owner()
    event = await _deliver_real_wake(flow, owner)
    owner.snapshot = _snapshot(event.render(GENERATION))
    expected = _expectation(flow, event)
    crashing = _service(flow, owner)

    def crash(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("simulated crash before the result was recorded")

    crashing._record_result = crash  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="simulated crash"):
        await crashing.release(
            project_key=PROJECT, event_id=event.event_id, expected=expected
        )
    row = _row(flow, event.event_id)
    assert row["state"] == "delivered"
    consumed_proof = _events(flow, STALL_MARKER_EVENT)[0]["consumed_proof_json"]
    with flow.database.transaction() as connection:
        if proof == "malformed":
            connection.execute(
                "UPDATE wake_deliveries SET admission_proof_json = '{not json' "
                "WHERE event_id = ?",
                (event.event_id,),
            )
        elif proof == "consumed_turn":
            connection.execute(
                "UPDATE wake_deliveries SET admission_proof_json = ? "
                "WHERE event_id = ?",
                (consumed_proof, event.event_id),
            )
    if proof == "foreign_project":
        _rewrite_proof(flow, event.event_id, project_key="other-project")
    elif proof == "foreign_issue":
        _rewrite_proof(flow, event.event_id, issue_id="ENG-404")
    elif proof == "receipt_mismatch":
        _rewrite_proof(flow, event.event_id, dispatch_key="0" * 64)
    elif proof == "admitted_before_receipt":
        _rewrite_proof(flow, event.event_id, admitted_at="2020-01-01T00:00:00+00:00")
    elif proof == "queue_only":
        _rewrite_proof(
            flow,
            event.event_id,
            kind="queue_receipt",
            turn_id=None,
            item_id=None,
            queue_item_id="q-1",
        )
        with flow.database.transaction() as connection:
            connection.execute(
                "UPDATE wake_deliveries SET admission_kind = 'queue_receipt' "
                "WHERE event_id = ?",
                (event.event_id,),
            )
    row_before = tuple(_row(flow, event.event_id))
    events_before = _event_count(flow)

    with pytest.raises(StallRefused) as refused:
        await _service(flow, owner).release(
            project_key=PROJECT, event_id=event.event_id, expected=expected
        )

    assert refused.value.reason_code == "RETRY_UNRESOLVED"
    assert _events(flow, RETRY_MARKER_EVENT) == []
    assert tuple(_row(flow, event.event_id)) == row_before
    assert _event_count(flow) == events_before
    assert len(owner.starts) == 2


# ----------------------------------------------------------------------
# 8c. Sol e240d5d0: authority carried into the consuming CAS; blocked
#     callers seal nothing; reconciled success is validated atomically
# ----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mutate,reason",
    [
        ("lease_transferred", "STALE_AUTHORITY"),
        ("lease_reclaimed", "STALE_AUTHORITY"),
        ("lease_epoch_bumped", "STALE_AUTHORITY"),
        ("base_sha", "CAS_DRIFT"),
        ("branch", "CAS_DRIFT"),
        ("status", "CAS_DRIFT"),
        ("manifest_digest", "CAS_DRIFT"),
        ("manifest_path", "CAS_DRIFT"),
    ],
)
async def test_drift_between_claim_and_the_consuming_cas_refuses_the_retry(
    flow: ProductionShapedFlow, mutate: str, reason: str
) -> None:
    """Sol e240d5d0 C01/C02: authority or immutable-binding drift that lands
    AFTER the attempt claim commits but BEFORE the strict retry consumes
    the stalled row is refused inside that consuming transaction: no
    requeue, no start, no result."""

    owner = _Owner()
    event = await _deliver_real_wake(flow, owner)
    owner.snapshot = _snapshot(event.render(GENERATION))
    expected = _expectation(flow, event)
    await _crash_before_the_retry(flow, owner, event, expected)
    service = _service(flow, owner)
    real_retry = service._retry

    async def drift_then_retry(project_key: str, event_id: str, **kwargs: Any) -> Any:
        with flow.database.transaction() as connection:
            if mutate == "lease_transferred":
                connection.execute(
                    "UPDATE worktree_leases SET writer_role = 'fable', "
                    "writer_ref = 'foreign:9', "
                    "writer_generation = writer_generation + 1 WHERE lease_id = ?",
                    (LEASE_ID,),
                )
            elif mutate == "lease_reclaimed":
                connection.execute(
                    "UPDATE worktree_leases SET state = 'reclaimed' "
                    "WHERE lease_id = ?",
                    (LEASE_ID,),
                )
            elif mutate == "lease_epoch_bumped":
                connection.execute(
                    "UPDATE worktree_leases SET writer_generation = "
                    "writer_generation + 1 WHERE lease_id = ?",
                    (LEASE_ID,),
                )
            elif mutate == "base_sha":
                connection.execute(
                    "UPDATE wake_deliveries SET base_sha = ? WHERE event_id = ?",
                    ("9" * 40, event.event_id),
                )
            elif mutate == "branch":
                connection.execute(
                    "UPDATE wake_deliveries SET branch = 'feature/other' "
                    "WHERE event_id = ?",
                    (event.event_id,),
                )
            elif mutate == "status":
                connection.execute(
                    "UPDATE wake_deliveries SET status = 'FABLE_REWORK_READY' "
                    "WHERE event_id = ?",
                    (event.event_id,),
                )
            elif mutate == "manifest_digest":
                connection.execute(
                    "UPDATE wake_deliveries SET manifest_digest = ? "
                    "WHERE event_id = ?",
                    ("f" * 64, event.event_id),
                )
            else:
                connection.execute(
                    "UPDATE wake_deliveries SET manifest_path = ? "
                    "WHERE event_id = ?",
                    (
                        str(Path(event.manifest_path).with_name("evt-x.json")),
                        event.event_id,
                    ),
                )
        return await real_retry(project_key, event_id, **kwargs)

    service._retry = drift_then_retry
    row_before = None

    with pytest.raises(StallRefused) as refused:
        await service.release(
            project_key=PROJECT, event_id=event.event_id, expected=expected
        )

    assert refused.value.reason_code == reason
    row = _row(flow, event.event_id)
    assert row["state"] == "stalled"  # never requeued
    assert row["dispatch_key"] is None
    assert _events(flow, RETRY_MARKER_EVENT) == []
    assert _events(flow, "merger.turn_retry_requested") == []
    assert len(owner.starts) == 1
    del row_before


@pytest.mark.asyncio
async def test_a_blocked_caller_never_seals_the_result_over_a_later_winner(
    flow: ProductionShapedFlow,
) -> None:
    """Sol e240d5d0 C05: caller A claims the owed continuation and pauses;
    caller B, with no owner endpoint, is blocked before the requeue; the
    endpoint returns and A completes. The durable result and every later
    replay reflect A's actual successful continuation, with exactly one
    effective continuation."""

    owner = _Owner()
    event = await _deliver_real_wake(flow, owner)
    owner.snapshot = _snapshot(event.render(GENERATION))
    expected = _expectation(flow, event)
    await _crash_before_the_retry(flow, owner, event, expected)
    a_claimed = asyncio.Event()
    a_proceed = asyncio.Event()
    service_a = _service(flow, owner)
    real_retry = service_a._retry

    async def paused_retry(project_key: str, event_id: str, **kwargs: Any) -> Any:
        a_claimed.set()
        await a_proceed.wait()
        return await real_retry(project_key, event_id, **kwargs)

    service_a._retry = paused_retry

    async def blocked_caller_b() -> Any:
        await a_claimed.wait()
        rpc_factory = flow.delivery._rpc_factory
        flow.delivery._owner_start = None  # B finds no owner endpoint at all
        flow.delivery._rpc_factory = None
        outcome = await _service(flow, owner).release(
            project_key=PROJECT, event_id=event.event_id, expected=expected
        )
        flow.delivery._owner_start = owner
        flow.delivery._rpc_factory = rpc_factory
        a_proceed.set()
        return outcome

    outcome_a, outcome_b = await asyncio.gather(
        service_a.release(
            project_key=PROJECT, event_id=event.event_id, expected=expected
        ),
        blocked_caller_b(),
    )

    assert outcome_b.retried is False and outcome_b.delivered is False
    assert outcome_b.retry_reason.startswith("blocked:")
    assert outcome_a.kind == "retry_completed"
    assert (outcome_a.retried, outcome_a.delivered) == (True, True)
    recorded = _events(flow, RETRY_MARKER_EVENT)
    assert len(recorded) == 1 and recorded[0]["delivered"] is True
    assert len(owner.starts) == 2  # initial + exactly one continuation
    later = await _service(flow, owner).release(
        project_key=PROJECT, event_id=event.event_id, expected=expected
    )
    assert later.kind == "already_stalled" and later.delivered is True
    assert len(_events(flow, RETRY_MARKER_EVENT)) == 1
    assert len(owner.starts) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("mutate", ["dispatched_at", "dispatch_key", "input_digest"])
async def test_reconciled_success_is_validated_and_recorded_under_one_boundary(
    flow: ProductionShapedFlow, mutate: str
) -> None:
    """Sol e240d5d0 C06: the receipt drifts at the last possible instant --
    inside the reconciliation boundary, after the row was read for
    validation. The validator sees the current row on the same connection
    the terminal result would be inserted on, so no successful marker is
    recorded; the unchanged valid proof still reconciles once."""

    owner = _Owner()
    event = await _deliver_real_wake(flow, owner)
    owner.snapshot = _snapshot(event.render(GENERATION))
    expected = _expectation(flow, event)
    crashing = _service(flow, owner)

    def crash(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("simulated crash before the result was recorded")

    crashing._record_result = crash  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="simulated crash"):
        await crashing.release(
            project_key=PROJECT, event_id=event.event_id, expected=expected
        )
    assert _row(flow, event.event_id)["state"] == "delivered"
    service = _service(flow, owner)
    real_proven = service._continuation_proven

    def drift_inside_the_boundary(connection: Any, *args: Any, **kwargs: Any) -> bool:
        # The drift lands on the SAME connection, between the row read the
        # validator performs and the insert that would follow it.
        column = {
            "dispatched_at": ("dispatched_at", "2099-01-01T00:00:00+00:00"),
            "dispatch_key": ("dispatch_key", "0" * 64),
            "input_digest": ("input_digest", "1" * 64),
        }[mutate]
        connection.execute(
            f"UPDATE wake_deliveries SET {column[0]} = ? WHERE event_id = ?",
            (column[1], event.event_id),
        )
        return real_proven(connection, *args, **kwargs)

    service._continuation_proven = drift_inside_the_boundary  # type: ignore[method-assign]

    with pytest.raises(StallRefused) as refused:
        await service.release(
            project_key=PROJECT, event_id=event.event_id, expected=expected
        )

    assert refused.value.reason_code == "RETRY_UNRESOLVED"
    assert _events(flow, RETRY_MARKER_EVENT) == []
    assert len(owner.starts) == 2


# ----------------------------------------------------------------------
# 9. CLI: only a proven continuation is success
# ----------------------------------------------------------------------


def _cli_args(flow: ProductionShapedFlow, event: Any, **overrides: Any) -> Any:
    row = _row(flow, event.event_id)
    fields: dict[str, Any] = {
        "project": PROJECT,
        "event": event.event_id,
        "candidate": event.candidate_sha,
        "issue": ISSUE,
        "lease": LEASE_ID,
        "thread": THREAD,
        "generation": GENERATION,
        "dispatch_key": row["dispatch_key"],
        "input_digest": row["input_digest"],
        "turn": TURN,
        "item": ITEM,
        "json": True,
    }
    fields.update(overrides)
    return types.SimpleNamespace(**fields)


def _invoke_stall(
    monkeypatch: pytest.MonkeyPatch, flow: ProductionShapedFlow, args: Any
) -> tuple[int, dict[str, Any]]:
    import hermes_orchestrator.cli as cli_module

    monkeypatch.setattr(cli_module, "_open_merge_flow", lambda settings, runtime: flow)
    printed: list[dict[str, Any]] = []
    monkeypatch.setattr(
        cli_module, "_print", lambda payload, **kwargs: printed.append(payload)
    )
    settings = types.SimpleNamespace(state_dir=flow.manifest_root.parent)
    runtime = types.SimpleNamespace(database=flow.database)
    code = cli_module._wake_stall_completed_turn(args, settings, runtime)
    return code, printed[-1]


def test_cli_exits_nonzero_unless_the_continuation_was_proven(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flow = ProductionShapedFlow(tmp_path)
    flow.delivery._rpc_factory = lambda: _ContinuationRpc(flow)
    flow.delivery._admission_wait_seconds = 2.0
    flow.delivery._admission_poll_seconds = 1.0
    owner = _Owner()
    event = asyncio.run(_deliver_real_wake(flow, owner))
    owner.snapshot = _snapshot(event.render(GENERATION))
    args = _cli_args(flow, event)

    # Unproven: the owner start is accepted but no new turn ever shows
    # (no proof surface on this host) -> non-success, exit 1.
    flow.delivery._rpc_factory = None
    code, payload = _invoke_stall(monkeypatch, flow, args)
    assert code == 1
    assert payload["stall"]["kind"] == "stalled_and_retried"
    assert payload["stall"]["retried"] is True
    assert payload["stall"]["delivered"] is False
    assert len(owner.starts) == 2

    # Replay of that recorded non-success is still non-success.
    code, payload = _invoke_stall(monkeypatch, flow, args)
    assert code == 1 and payload["stall"]["kind"] == "already_stalled"
    assert payload["stall"]["delivered"] is False
    assert len(owner.starts) == 2

    # A missing result marker with the row past 'stalled' refuses, never
    # reports success, and never resends.
    with flow.database.transaction() as connection:
        connection.execute(
            "DELETE FROM events WHERE event_type = ?", (RETRY_MARKER_EVENT,)
        )
    code, payload = _invoke_stall(monkeypatch, flow, args)
    assert code == 1 and payload["refused"] == "RETRY_UNRESOLVED"
    assert len(owner.starts) == 2

    # Only a PROVEN continuation exits zero: a fresh flow whose retry
    # lands a new turn.
    (tmp_path / "proven").mkdir()
    proven = ProductionShapedFlow(tmp_path / "proven")
    proven.delivery._rpc_factory = lambda: _ContinuationRpc(proven)
    proven.delivery._admission_wait_seconds = 2.0
    proven.delivery._admission_poll_seconds = 1.0
    proven_owner = _Owner()
    proven_event = asyncio.run(_deliver_real_wake(proven, proven_owner))
    proven_owner.snapshot = _snapshot(proven_event.render(GENERATION))
    proven_args = _cli_args(proven, proven_event)
    code, payload = _invoke_stall(monkeypatch, proven, proven_args)
    assert code == 0
    assert payload["stall"]["kind"] == "stalled_and_retried"
    assert payload["stall"]["delivered"] is True
    assert len(proven_owner.starts) == 2
    code, payload = _invoke_stall(monkeypatch, proven, proven_args)
    assert code == 0 and payload["stall"]["kind"] == "already_stalled"
    assert len(proven_owner.starts) == 2


def test_cli_reports_an_unproven_owner_only_continuation_as_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flow = ProductionShapedFlow(tmp_path)
    flow.delivery._rpc_factory = lambda: _ContinuationRpc(flow)
    flow.delivery._admission_wait_seconds = 2.0
    flow.delivery._admission_poll_seconds = 1.0
    owner = _Owner()
    event = asyncio.run(_deliver_real_wake(flow, owner))
    owner.snapshot = _snapshot(event.render(GENERATION))
    args = _cli_args(flow, event)
    flow.delivery._rpc_factory = None  # production shape: owner-only, no new turn

    code, payload = _invoke_stall(monkeypatch, flow, args)

    assert code == 1
    assert payload["stall"]["retried"] is True
    assert payload["stall"]["delivered"] is False
    assert payload["stall"]["retry_reason"] in (
        "admission_unproven",
        "admission_uncertain",
    )
    assert _row(flow, event.event_id)["state"] == "pending"


# ----------------------------------------------------------------------
# 10. CLI wiring
# ----------------------------------------------------------------------


def test_cli_parses_the_stall_subcommand() -> None:
    from hermes_orchestrator.cli import _parser

    args = _parser().parse_args(
        [
            "wake-stall-completed-turn",
            "--project",
            PROJECT,
            "--event",
            "evt-1",
            "--candidate",
            SHA_A,
            "--issue",
            ISSUE,
            "--lease",
            LEASE_ID,
            "--thread",
            THREAD,
            "--generation",
            "1",
            "--dispatch-key",
            "k",
            "--input-digest",
            "d",
            "--turn",
            TURN,
            "--item",
            ITEM,
            "--json",
        ]
    )
    assert args.command == "wake-stall-completed-turn"
    assert (args.turn, args.item, args.dispatch_key, args.input_digest) == (
        TURN,
        ITEM,
        "k",
        "d",
    )
