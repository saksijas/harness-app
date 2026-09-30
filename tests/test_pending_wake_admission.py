"""INFRA-316: reconcile one already-admitted ``pending`` Reviewer wake from
exact managed Desktop-owner evidence, without resending its input.

Every scenario runs the real :class:`PendingWakeAdmissions` over the real
:class:`CodexMerger` and SQLite :class:`Database`; the owner transcript
is built by the REAL snapshot parser from a conversation snapshot shaped
exactly like the one the desktop publishes (``turnHistory.history.
entitiesByKey`` with ``turn:<id>`` and ``tail:<n>:local:<uuid>`` keys,
``turnStartedAtMs``, ``userMessage`` items with text content), so a
missing field or a shape change is caught here, never by a mock.
"""

from __future__ import annotations

import dataclasses
import hashlib
import inspect
import json
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.codex_desktop_ipc import (
    OwnerTurnStarter,
    ThreadTranscript,
    parse_thread_transcript,
)
from hermes_orchestrator.codex_merger import (
    MERGER_CONTRACT_VERSION,
    AdmissionProof,
    CodexMerger,
    wake_dispatch_key,
    wake_input_digest,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.manifests import (
    WakeEvent,
    read_manifest_snapshot,
    write_manifest,
)
from hermes_orchestrator.pending_wake_admission import (
    PendingAdmissionExpectation,
    PendingAdmissionRefused,
    PendingWakeAdmissions,
)
from tests.test_codex_queue import (
    CANDIDATE,
    candidate_manifest,
    make_merger,
    stored_channel,
)

PROJECT = "demo"
ISSUE = "ENG-9"
EVENT_ID = "evt-pending-1"
THREAD = "thr_pending"
GENERATION = 1
LEASE_ID = "lease-pending-1"
WRITER_GENERATION = 3
OWNER = "owner-window-1"
TURN = "01a096b8-0a7a-7052-a494-6e665d80f948"
ITEM = "01a096b8-0b27-7590-9398-52e3aadc82c9"
#: The receipt's dispatch instant (the generation-9 queue send).
DISPATCHED_AT = datetime(2026, 9, 12, 17, 43, 41, tzinfo=UTC).isoformat()
#: The provider turn started after the receipt / before it, in epoch ms.
STARTED_MS = 1789235038868  # 2026-09-12T17:43:58.868+00:00
PRE_RECEIPT_MS = 1789235000000  # 2026-09-12T17:43:20+00:00
CREATED_AT = datetime(2026, 9, 12, 17, 25, 55, tzinfo=UTC).isoformat()


@pytest.fixture
def database(tmp_path: Path) -> Any:
    db = Database.open(tmp_path / "state.db")
    try:
        yield db
    finally:
        db.close()


@pytest.fixture
def manifest_root(tmp_path: Path) -> Path:
    root = tmp_path / "manifests"
    root.mkdir()
    return root


def _seed_pending(
    database: Database,
    manifest_root: Path,
    *,
    candidate_sha: str = CANDIDATE,
    contract_version: str | None = MERGER_CONTRACT_VERSION,
    claim_token: str | None = None,
) -> tuple[WakeEvent, str, str]:
    """A ``pending`` row exactly as a generation-9 queue send left it: an
    unclaimed row carrying its dispatch receipt and no proof; plus the
    live Sol-owned lease and the ready reviewer channel. Returns the
    event, its rendered input's digest and its dispatch key."""

    manifest = candidate_manifest(EVENT_ID, candidate_sha)
    path = write_manifest(manifest_root, manifest, head_sha=candidate_sha)
    snapshot = read_manifest_snapshot(path, root=manifest_root)
    identity = snapshot.identity
    event = WakeEvent(
        status=manifest.status,
        issue_id=ISSUE,
        candidate_sha=candidate_sha,
        base_sha=manifest.base_sha,
        manifest_path=str(path),
        event_id=EVENT_ID,
        manifest_digest=snapshot.digest,
    )
    digest = wake_input_digest(event.render(GENERATION))
    key = wake_dispatch_key(PROJECT, EVENT_ID, THREAD, GENERATION, digest)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO wake_deliveries("
            "project_key, event_id, status, issue_id, candidate_sha, base_sha, "
            "branch, manifest_path, manifest_digest, manifest_device, "
            "manifest_inode, manifest_size, manifest_mtime_ns, manifest_mode, "
            "state, thread_id, generation, claim_token, claim_expires_at, "
            "attempts, dispatch_key, dispatch_thread_id, dispatch_generation, "
            "dispatched_at, input_digest, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', "
            "NULL, NULL, ?, ?, 7, ?, ?, ?, ?, ?, ?, ?)",
            (
                PROJECT,
                EVENT_ID,
                manifest.status,
                ISSUE,
                candidate_sha,
                manifest.base_sha,
                manifest.branch,
                str(path),
                snapshot.digest,
                snapshot.identity.device,
                identity.inode,
                identity.size,
                identity.mtime_ns,
                identity.mode,
                claim_token,
                "2999-01-01T00:00:00+00:00" if claim_token else None,
                key,
                THREAD,
                GENERATION,
                DISPATCHED_AT,
                digest,
                CREATED_AT,
                CREATED_AT,
            ),
        )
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
                manifest.branch,
                f"{THREAD}:{GENERATION}",
                WRITER_GENERATION,
                candidate_sha,
                CREATED_AT,
                CREATED_AT,
            ),
        )
    stored_channel(database, thread_id=THREAD, generation=GENERATION)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET contract_version = ?, configured_at = ? "
            "WHERE project_key = ?",
            (contract_version, CREATED_AT, PROJECT),
        )
    return event, digest, key


def _seed_other_wake(
    database: Database,
    *,
    event_id: str,
    state: str,
    claim_token: str | None = None,
    claim_expires_at: str | None = None,
) -> None:
    """Another wake of the same project in ``state`` (optionally under a
    claim), sharing nothing with the target but the project."""

    candidate = hashlib.sha1(event_id.encode()).hexdigest()  # distinct per wake
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO wake_deliveries("
            "project_key, event_id, status, issue_id, candidate_sha, base_sha, "
            "branch, manifest_path, manifest_digest, manifest_device, "
            "manifest_inode, manifest_size, manifest_mtime_ns, manifest_mode, "
            "state, thread_id, generation, claim_token, claim_expires_at, "
            "attempts, created_at, updated_at) VALUES "
            "(?, ?, 'FABLE_READY', 'ENG-11', ?, ?, 'b', '/m', 'd', 1, 1, 1, 1, "
            "292, ?, ?, ?, ?, ?, 1, ?, ?)",
            (
                PROJECT,
                event_id,
                candidate,
                "6" * 40,
                state,
                THREAD if state in ("delivered", "admitted") else None,
                GENERATION if state in ("delivered", "admitted") else None,
                claim_token,
                claim_expires_at,
                CREATED_AT,
                CREATED_AT,
            ),
        )


def _other_row(database: Database, event_id: str) -> tuple[Any, ...]:
    return tuple(
        database.execute(
            "SELECT * FROM wake_deliveries WHERE project_key = ? AND event_id = ?",
            (PROJECT, event_id),
        ).fetchone()
    )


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
    stat identity (inode/mtime) -- exactly what restoring or relocating
    the state directory does to every manifest."""

    content = path.read_bytes()
    replacement = path.with_name(path.name + ".tmp")
    replacement.write_bytes(content)
    replacement.chmod(0o444)
    path.chmod(0o644)
    path.unlink()
    replacement.rename(path)


def _expectation(
    digest: str, key: str, **overrides: Any
) -> PendingAdmissionExpectation:
    fields: dict[str, Any] = {
        "candidate_sha": CANDIDATE,
        "issue_id": ISSUE,
        "lease_id": LEASE_ID,
        "thread_id": THREAD,
        "generation": GENERATION,
        "dispatch_key": key,
        "input_digest": digest,
        "turn_id": TURN,
        "item_id": ITEM,
    }
    fields.update(overrides)
    return PendingAdmissionExpectation(**fields)


def _user_item(item_id: str, text: str) -> dict[str, Any]:
    return {
        "type": "userMessage",
        "id": item_id,
        "clientId": "client-x",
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
        "durationMs": 80128,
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
    turn: dict[str, Any] | None = None,
    extra_entities: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A conversation snapshot in the desktop's observed shape: an older
    paginated turn under ``turn:<id>`` and the locally started turn under
    ``tail:9:local:<uuid>``."""

    entities: dict[str, Any] = {
        "turn:01a0925b-900c-7b82-9b5e-130be9f68f00": _turn_record(
            turn_id="01a0925b-900c-7b82-9b5e-130be9f68f00",
            started_ms=1789161869000,
            items=[_user_item("older-item", "FABLE_READY issue=ENG-1 (older)")],
        ),
        "tail:9:local:b9a15342-870b-4be3-822a-0a674a6036e1": (
            turn if turn is not None else _turn_record(items=[_user_item(ITEM, text)])
        ),
    }
    if extra_entities:
        entities.update(extra_entities)
    return {
        "id": thread_id,
        "resumeState": "resumed",
        "threadRuntimeStatus": {"type": "idle"},
        "turns": [],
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
                            "status": "exhausted" if newer_exhausted else "available",
                            "boundaryId": "tail:9:newer",
                        },
                    }
                ],
            },
        },
        "turnsPagination": {"hasLoadedOldest": False},
    }


class _Owner:
    """The managed Desktop-owner adapter's transcript surface, answering
    with the REAL parser's view of a snapshot (or ``None``)."""

    def __init__(self, snapshot: dict[str, Any] | None) -> None:
        self.snapshot = snapshot
        self.calls: list[str] = []
        self.on_read: Any = None

    async def thread_transcript(self, thread_id: str) -> ThreadTranscript | None:
        self.calls.append(thread_id)
        if self.on_read is not None:
            raced = self.on_read()
            if inspect.isawaitable(raced):
                await raced
        if self.snapshot is None:
            return None
        return parse_thread_transcript(self.snapshot, owner_client_id=OWNER)


def _service(
    database: Database, merger: CodexMerger, owner: Any, manifest_root: Path
) -> PendingWakeAdmissions:
    return PendingWakeAdmissions(
        database,
        EventStore(database),
        merger=merger,
        owner=owner,
        manifest_root=manifest_root,
        now=lambda: datetime(2026, 9, 12, 18, 30, tzinfo=UTC),
    )


def _row(database: Database) -> Any:
    return database.execute(
        "SELECT * FROM wake_deliveries WHERE project_key = ? AND event_id = ?",
        (PROJECT, EVENT_ID),
    ).fetchone()


def _channel(database: Database) -> Any:
    return database.execute(
        "SELECT * FROM reviewer_channels WHERE project_key = ?", (PROJECT,)
    ).fetchone()


def _events(database: Database, event_type: str) -> int:
    return int(
        database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = ?", (event_type,)
        )
    )


STARTED_ISO = datetime.fromtimestamp(STARTED_MS / 1000.0, UTC).isoformat()


# ----------------------------------------------------------------------
# 1. exact admission -> proof attached, pending -> delivered, no resend
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_exact_post_receipt_input_reconciles_pending_to_delivered(
    database: Database, manifest_root: Path
) -> None:
    event, digest, key = _seed_pending(database, manifest_root)
    merger = make_merger(database)
    owner = _Owner(_snapshot(event.render(GENERATION)))
    events_before = int(database.scalar("SELECT COUNT(*) FROM events"))

    outcome = await _service(database, merger, owner, manifest_root).reconcile(
        project_key=PROJECT, event_id=EVENT_ID, expected=_expectation(digest, key)
    )

    assert outcome.kind == "reconciled"
    assert (outcome.dispatch_key, outcome.input_digest) == (key, digest)
    assert (outcome.turn_id, outcome.item_id) == (TURN, ITEM)
    assert outcome.admitted_at == STARTED_ISO
    assert owner.calls == [THREAD]
    row = _row(database)
    assert row["state"] == "delivered"
    assert (row["thread_id"], row["generation"]) == (THREAD, GENERATION)
    assert row["claim_token"] is None and row["claim_expires_at"] is None
    assert row["attempts"] == 7  # no attempt was made: nothing was sent
    assert row["dispatch_key"] == key
    assert row["input_digest"] == digest
    assert row["dispatched_at"] == DISPATCHED_AT  # the receipt is untouched
    assert row["admission_kind"] == "turn_item"
    assert row["admitted_at"] == STARTED_ISO
    proof = AdmissionProof.from_json(row["admission_proof_json"])
    assert proof.event_id == EVENT_ID
    assert proof.candidate_sha == CANDIDATE and proof.issue_id == ISSUE
    assert (proof.thread_id, proof.generation) == (THREAD, GENERATION)
    assert (proof.turn_id, proof.item_id) == (TURN, ITEM)
    assert proof.turn_status == "completed"
    assert proof.turn_created_at == STARTED_ISO
    assert proof.dispatch_key == key and proof.input_digest == digest
    channel = _channel(database)
    assert channel["last_delivered_event_id"] == EVENT_ID
    assert channel["last_delivered_candidate_sha"] == CANDIDATE
    assert channel["state"] == "ready"
    assert _events(database, "wake_admission.committed") == 1
    assert _events(database, "wake_admission.pending_reconciled") == 1
    assert _events(database, "wake_admission.dispatched") == 0  # no new receipt
    assert int(database.scalar("SELECT COUNT(*) FROM events")) == events_before + 2
    # Only this wake changed.
    assert database.scalar("SELECT COUNT(*) FROM wake_deliveries") == 1


@pytest.mark.asyncio
async def test_contract_prefixed_input_is_required_when_the_channel_lacks_the_contract(
    database: Database, manifest_root: Path
) -> None:
    event, _digest, _key = _seed_pending(database, manifest_root, contract_version=None)
    merger = make_merger(database)
    prefix = merger._contract_message_for(THREAD, GENERATION)
    rendered = f"{prefix}\n\n{event.render(GENERATION)}"
    digest = wake_input_digest(rendered)
    key = wake_dispatch_key(PROJECT, EVENT_ID, THREAD, GENERATION, digest)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE wake_deliveries SET dispatch_key = ?, input_digest = ? "
            "WHERE event_id = ?",
            (key, digest, EVENT_ID),
        )
    owner = _Owner(_snapshot(rendered))

    outcome = await _service(database, merger, owner, manifest_root).reconcile(
        project_key=PROJECT, event_id=EVENT_ID, expected=_expectation(digest, key)
    )

    assert outcome.kind == "reconciled"
    assert _row(database)["input_digest"] == digest


# ----------------------------------------------------------------------
# 2. partial / ambiguous scan -> refuse before effects
# ----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "variant,reason",
    [
        ("no_snapshot", "SCAN_UNCERTAIN"),
        ("newer_edge_open", "SCAN_UNCERTAIN"),
        ("other_thread_snapshot", "SCAN_UNCERTAIN"),
        ("malformed_item", "SCAN_UNCERTAIN"),
        ("turn_missing", "TURN_NOT_FOUND"),
        ("turn_on_other_thread", "TURN_MISMATCH"),
        ("turn_without_status", "TURN_MISMATCH"),
        ("turn_without_start", "TURN_MISMATCH"),
        ("item_missing", "ITEM_NOT_FOUND"),
        ("item_ambiguous", "ITEM_AMBIGUOUS"),
        ("item_not_user", "ITEM_NOT_FOUND"),
        ("wrong_text", "INPUT_MISMATCH"),
        ("partial_text", "INPUT_MISMATCH"),
        ("adapter_raises", "SCAN_UNCERTAIN"),
    ],
)
async def test_partial_or_ambiguous_evidence_refuses_before_effects(
    database: Database, manifest_root: Path, variant: str, reason: str
) -> None:
    event, digest, key = _seed_pending(database, manifest_root)
    merger = make_merger(database)
    rendered = event.render(GENERATION)
    snapshot: dict[str, Any] | None = _snapshot(rendered)
    if variant == "no_snapshot":
        snapshot = None
    elif variant == "newer_edge_open":
        snapshot = _snapshot(rendered, newer_exhausted=False)
    elif variant == "other_thread_snapshot":
        snapshot = _snapshot(rendered, thread_id="thr_other")
    elif variant == "malformed_item":
        snapshot = _snapshot(
            rendered,
            turn=_turn_record(
                items=[{"type": "userMessage", "id": ITEM, "content": 5}]
            ),
        )
    elif variant == "turn_missing":
        snapshot = _snapshot(rendered, turn=_turn_record(turn_id="turn-other"))
    elif variant == "turn_on_other_thread":
        snapshot = _snapshot(
            rendered,
            turn=_turn_record(
                thread_id="thr_other", items=[_user_item(ITEM, rendered)]
            ),
        )
    elif variant == "turn_without_status":
        snapshot = _snapshot(
            rendered, turn=_turn_record(status=None, items=[_user_item(ITEM, rendered)])
        )
    elif variant == "turn_without_start":
        snapshot = _snapshot(
            rendered,
            turn=_turn_record(started_ms=None, items=[_user_item(ITEM, rendered)]),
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
    elif variant == "item_not_user":
        snapshot = _snapshot(
            rendered,
            turn=_turn_record(
                items=[{"type": "agentMessage", "id": ITEM, "text": rendered}]
            ),
        )
    elif variant == "wrong_text":
        snapshot = _snapshot(
            rendered.replace(f"candidate={CANDIDATE}", "candidate=" + "9" * 40)
        )
    elif variant == "partial_text":
        snapshot = _snapshot(rendered.replace(f" base={event.base_sha}", ""))
    owner = _Owner(snapshot)
    if variant == "adapter_raises":

        def boom() -> None:
            raise RuntimeError("desktop IPC socket vanished")

        owner.on_read = boom
    row_before = tuple(_row(database))
    channel_before = tuple(_channel(database))
    events_before = int(database.scalar("SELECT COUNT(*) FROM events"))

    with pytest.raises(PendingAdmissionRefused) as refused:
        await _service(database, merger, owner, manifest_root).reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation(digest, key)
        )

    assert refused.value.reason_code == reason
    assert tuple(_row(database)) == row_before
    assert tuple(_channel(database)) == channel_before
    assert int(database.scalar("SELECT COUNT(*) FROM events")) == events_before


# ----------------------------------------------------------------------
# 3. pre-receipt input -> refuse
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_turn_that_started_before_the_receipt_refuses(
    database: Database, manifest_root: Path
) -> None:
    event, digest, key = _seed_pending(database, manifest_root)
    merger = make_merger(database)
    rendered = event.render(GENERATION)
    owner = _Owner(
        _snapshot(
            rendered,
            turn=_turn_record(
                started_ms=PRE_RECEIPT_MS, items=[_user_item(ITEM, rendered)]
            ),
        )
    )
    row_before = tuple(_row(database))

    with pytest.raises(PendingAdmissionRefused) as refused:
        await _service(database, merger, owner, manifest_root).reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation(digest, key)
        )

    assert refused.value.reason_code == "PRE_RECEIPT"
    assert tuple(_row(database)) == row_before
    assert _events(database, "wake_admission.committed") == 0


# ----------------------------------------------------------------------
# 4. identity mismatch -> refuse before effects (zero reads of the owner)
# ----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides,reason",
    [
        ({"candidate_sha": "9" * 40}, "IDENTITY_MISMATCH"),
        ({"issue_id": "ENG-10"}, "IDENTITY_MISMATCH"),
        ({"thread_id": "thr_other"}, "RECEIPT_MISMATCH"),
        ({"generation": 2}, "RECEIPT_MISMATCH"),
        ({"dispatch_key": "0" * 64}, "RECEIPT_MISMATCH"),
        ({"input_digest": "0" * 64}, "RECEIPT_MISMATCH"),
        ({"lease_id": "lease-missing"}, "LEASE_MISMATCH"),
    ],
)
async def test_conflicting_identity_refuses_before_reading_the_owner(
    database: Database,
    manifest_root: Path,
    overrides: dict[str, Any],
    reason: str,
) -> None:
    event, digest, key = _seed_pending(database, manifest_root)
    merger = make_merger(database)
    owner = _Owner(_snapshot(event.render(GENERATION)))
    row_before = tuple(_row(database))

    with pytest.raises(PendingAdmissionRefused) as refused:
        await _service(database, merger, owner, manifest_root).reconcile(
            project_key=PROJECT,
            event_id=EVENT_ID,
            expected=_expectation(digest, key, **overrides),
        )

    assert refused.value.reason_code == reason
    assert owner.calls == []
    assert tuple(_row(database)) == row_before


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
        "same_bytes_new_inode_during_scan",
    ],
)
async def test_a_stat_drift_alone_still_reconciles_to_delivered(
    database: Database, manifest_root: Path, drift: str
) -> None:
    """INFRA-411 acceptance, delivery-time half.

    The 2026-09-20 reboot shifted the filesystem's ``st_dev`` by one on
    an unchanged manifest (16777231 -> 16777232); restoring or
    relocating the state directory shifts the inode and the mtime the
    same way, on a file whose bytes never changed. The content digest
    and every payload column are identical in every case here, so
    ``record_pending_wake_admission``'s compare-and-set must commit with
    NO operator action -- including when the replacement happens while
    the owner is being read.
    """

    event, digest, key = _seed_pending(database, manifest_root)
    if drift.startswith("manifest_"):
        with database.transaction() as connection:
            connection.execute(
                f"UPDATE wake_deliveries SET {drift} = {drift} + 1 "
                "WHERE event_id = ?",
                (EVENT_ID,),
            )
    elif drift == "same_bytes_new_inode":
        _replace_same_bytes(Path(event.manifest_path))
    stale = {column: _row(database)[column] for column in _IDENTITY_COLUMNS}
    merger = make_merger(database)
    owner = _Owner(_snapshot(event.render(GENERATION)))
    if drift == "same_bytes_new_inode_during_scan":
        owner.on_read = lambda: _replace_same_bytes(Path(event.manifest_path))

    outcome = await _service(database, merger, owner, manifest_root).reconcile(
        project_key=PROJECT, event_id=EVENT_ID, expected=_expectation(digest, key)
    )

    assert outcome.kind == "reconciled"
    row = _row(database)
    assert row["state"] == "delivered"
    assert (row["thread_id"], row["generation"]) == (THREAD, GENERATION)
    assert row["admission_proof_json"] is not None
    # The advisory columns are left exactly as they were: nothing
    # corrects them and nothing reads them as authority.
    assert {column: row[column] for column in _IDENTITY_COLUMNS} == stale


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mutate,reason",
    [
        ("row_claimed", "NOT_PENDING"),
        ("row_delivered_without_proof", "NOT_PENDING"),
        ("row_missing_receipt", "RECEIPT_MISMATCH"),
        ("lease_reclaimed", "LEASE_MISMATCH"),
        ("lease_other_candidate", "LEASE_MISMATCH"),
        ("lease_fable_writer", "LEASE_MISMATCH"),
        ("lease_wrong_writer_task", "LEASE_MISMATCH"),
        ("lease_wrong_writer_generation", "LEASE_MISMATCH"),
        ("lease_no_writer_ref", "LEASE_MISMATCH"),
        ("channel_not_ready", "REVIEWER_MISMATCH"),
        ("channel_other_generation", "REVIEWER_MISMATCH"),
        # INFRA-411: a CONTENT change is the only manifest drift that
        # refuses; every stat drift settles (see the acceptance test
        # above), because the digest already proves the judged artifact.
        ("manifest_tampered", "DIGEST_MISMATCH"),
    ],
)
async def test_drifted_durable_state_refuses_before_reading_the_owner(
    database: Database, manifest_root: Path, mutate: str, reason: str
) -> None:
    event, digest, key = _seed_pending(database, manifest_root)
    with database.transaction() as connection:
        if mutate == "row_claimed":
            connection.execute(
                "UPDATE wake_deliveries SET state = 'claimed', claim_token = 'tok', "
                "claim_expires_at = '2999-01-01T00:00:00+00:00' WHERE event_id = ?",
                (EVENT_ID,),
            )
        elif mutate == "row_delivered_without_proof":
            connection.execute(
                "UPDATE wake_deliveries SET state = 'delivered', thread_id = ?, "
                "generation = ? WHERE event_id = ?",
                (THREAD, GENERATION, EVENT_ID),
            )
        elif mutate == "row_missing_receipt":
            connection.execute(
                "UPDATE wake_deliveries SET dispatch_key = NULL, input_digest = NULL "
                "WHERE event_id = ?",
                (EVENT_ID,),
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
                "UPDATE worktree_leases SET writer_ref = ? WHERE lease_id = ?",
                (f"another-task:{GENERATION}", LEASE_ID),
            )
        elif mutate == "lease_wrong_writer_generation":
            connection.execute(
                "UPDATE worktree_leases SET writer_ref = ? WHERE lease_id = ?",
                (f"{THREAD}:99", LEASE_ID),
            )
        elif mutate == "lease_no_writer_ref":
            connection.execute(
                "UPDATE worktree_leases SET writer_ref = NULL WHERE lease_id = ?",
                (LEASE_ID,),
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
    merger = make_merger(database)
    owner = _Owner(_snapshot(event.render(GENERATION)))
    row_before = tuple(_row(database))
    events_before = int(database.scalar("SELECT COUNT(*) FROM events"))

    with pytest.raises(PendingAdmissionRefused) as refused:
        await _service(database, merger, owner, manifest_root).reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation(digest, key)
        )

    assert refused.value.reason_code == reason
    assert owner.calls == []
    assert tuple(_row(database)) == row_before
    assert int(database.scalar("SELECT COUNT(*) FROM events")) == events_before


# ----------------------------------------------------------------------
# 5. idempotent replay -> already_reconciled, zero writes
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_identical_replay_returns_the_existing_result_with_zero_writes(
    database: Database, manifest_root: Path
) -> None:
    event, digest, key = _seed_pending(database, manifest_root)
    merger = make_merger(database)
    owner = _Owner(_snapshot(event.render(GENERATION)))
    service = _service(database, merger, owner, manifest_root)
    first = await service.reconcile(
        project_key=PROJECT, event_id=EVENT_ID, expected=_expectation(digest, key)
    )
    assert first.kind == "reconciled"
    row_before = tuple(_row(database))
    channel_before = tuple(_channel(database))
    events_before = int(database.scalar("SELECT COUNT(*) FROM events"))

    second = await service.reconcile(
        project_key=PROJECT, event_id=EVENT_ID, expected=_expectation(digest, key)
    )

    assert second.kind == "already_reconciled"
    assert dataclasses.replace(second, kind="reconciled") == first
    assert owner.calls == [THREAD]  # the replay never re-reads the owner
    assert tuple(_row(database)) == row_before
    assert tuple(_channel(database)) == channel_before
    assert int(database.scalar("SELECT COUNT(*) FROM events")) == events_before


@pytest.mark.asyncio
async def test_a_replay_with_a_different_identity_refuses_after_success(
    database: Database, manifest_root: Path
) -> None:
    event, digest, key = _seed_pending(database, manifest_root)
    merger = make_merger(database)
    owner = _Owner(_snapshot(event.render(GENERATION)))
    service = _service(database, merger, owner, manifest_root)
    await service.reconcile(
        project_key=PROJECT, event_id=EVENT_ID, expected=_expectation(digest, key)
    )
    row_before = tuple(_row(database))

    with pytest.raises(PendingAdmissionRefused) as refused:
        await service.reconcile(
            project_key=PROJECT,
            event_id=EVENT_ID,
            expected=_expectation(digest, key, turn_id="turn-other"),
        )

    assert refused.value.reason_code == "IDENTITY_MISMATCH"
    assert tuple(_row(database)) == row_before


@pytest.mark.asyncio
@pytest.mark.parametrize("lease", ["lease-other", "nonexistent-lease"])
async def test_a_replay_naming_another_lease_refuses_after_success(
    database: Database, manifest_root: Path, lease: str
) -> None:
    """Sol a9fc693f C01: the replay is bound to the ORIGINAL supplied lease
    recorded at reconciliation, not to whatever the row now says; a later
    routine lifecycle change of that lease does not reopen the transition."""

    event, digest, key = _seed_pending(database, manifest_root)
    merger = make_merger(database)
    owner = _Owner(_snapshot(event.render(GENERATION)))
    service = _service(database, merger, owner, manifest_root)
    first = await service.reconcile(
        project_key=PROJECT, event_id=EVENT_ID, expected=_expectation(digest, key)
    )
    assert first.kind == "reconciled"
    with database.transaction() as connection:
        # The original lease's routine later lifecycle: released to Fable.
        connection.execute(
            "UPDATE worktree_leases SET writer_role = 'fable', writer_ref = NULL, "
            "writer_generation = writer_generation + 1, state = 'reclaimed' "
            "WHERE lease_id = ?",
            (LEASE_ID,),
        )
        if lease == "lease-other":
            connection.execute(
                "INSERT INTO worktree_leases("
                "lease_id, project_key, issue_id, repo_path, path, branch, "
                "remote, state, writer_role, writer_ref, writer_generation, "
                "submitted_candidate_sha, acquired_at, updated_at) VALUES "
                "(?, ?, ?, '/repo', '/repo/.worktrees/other', 'b', 'origin', "
                "'active', 'sol', ?, 1, ?, ?, ?)",
                (
                    lease,
                    PROJECT,
                    ISSUE,
                    f"{THREAD}:{GENERATION}",
                    CANDIDATE,
                    CREATED_AT,
                    CREATED_AT,
                ),
            )
    row_before = tuple(_row(database))
    events_before = int(database.scalar("SELECT COUNT(*) FROM events"))

    same = await service.reconcile(
        project_key=PROJECT, event_id=EVENT_ID, expected=_expectation(digest, key)
    )
    assert same.kind == "already_reconciled"  # exact replay survives lifecycle
    with pytest.raises(PendingAdmissionRefused) as refused:
        await service.reconcile(
            project_key=PROJECT,
            event_id=EVENT_ID,
            expected=_expectation(digest, key, lease_id=lease),
        )

    assert refused.value.reason_code == "IDENTITY_MISMATCH"
    assert owner.calls == [THREAD]
    assert tuple(_row(database)) == row_before
    assert int(database.scalar("SELECT COUNT(*) FROM events")) == events_before


@pytest.mark.asyncio
async def test_a_crash_before_the_separate_marker_keeps_identical_replay(
    database: Database, manifest_root: Path
) -> None:
    """Sol 6713bfdd: the replay authority is the lease binding recorded in
    the SAME transaction as the proof and delivery (the atomic
    ``wake_admission.committed`` event), never the later optional
    ``pending_reconciled`` marker. A crash between the two leaves an
    identical retry returning the recorded result with no new admission,
    owner read or identity mutation."""

    event, digest, key = _seed_pending(database, manifest_root)
    merger = make_merger(database)
    owner = _Owner(_snapshot(event.render(GENERATION)))
    service = _service(database, merger, owner, manifest_root)
    first = await service.reconcile(
        project_key=PROJECT, event_id=EVENT_ID, expected=_expectation(digest, key)
    )
    with database.transaction() as connection:
        connection.execute(
            "DELETE FROM events WHERE event_type = 'wake_admission.pending_reconciled'"
        )
    row_before = tuple(_row(database))
    events_before = int(database.scalar("SELECT COUNT(*) FROM events"))

    again = await service.reconcile(
        project_key=PROJECT, event_id=EVENT_ID, expected=_expectation(digest, key)
    )

    assert again.kind == "already_reconciled"
    assert dataclasses.replace(again, kind="reconciled") == first
    assert owner.calls == [THREAD]  # no second owner read
    assert tuple(_row(database)) == row_before
    assert int(database.scalar("SELECT COUNT(*) FROM events")) == events_before
    with pytest.raises(PendingAdmissionRefused) as refused:
        await service.reconcile(
            project_key=PROJECT,
            event_id=EVENT_ID,
            expected=_expectation(digest, key, lease_id="nonexistent-lease"),
        )
    assert refused.value.reason_code == "IDENTITY_MISMATCH"
    assert int(database.scalar("SELECT COUNT(*) FROM events")) == events_before


def _attach_ordinary_proof_on_a_replaced_channel(
    database: Database, merger: CodexMerger, manifest_root: Path, event: WakeEvent
) -> tuple[str, str]:
    """The normal lifecycle after this transition reconciled on T1/G1: the
    channel is replaced by T2/G2 and ordinary delivery -- register_wake's
    stale-delivery reopen, a receipt, and record_wake_delivery_success --
    attaches a NEW proof for turn-2/item-2. Returns the new receipt's
    ``(input_digest, dispatch_key)``."""

    with database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET thread_id = 'thr_2', generation = 2 "
            "WHERE project_key = ?",
            (PROJECT,),
        )
    snapshot = read_manifest_snapshot(Path(event.manifest_path), root=manifest_root)
    registration = merger.register_wake(PROJECT, event, manifest=snapshot)
    assert registration.claim_token is not None, registration
    rendered = event.render(2)
    digest = wake_input_digest(rendered)
    dispatch = merger.record_wake_dispatch(
        PROJECT,
        EVENT_ID,
        claim_token=registration.claim_token,
        thread_id="thr_2",
        generation=2,
        input_digest=digest,
    )
    assert dispatch is not None
    proof = AdmissionProof(
        kind="turn_item",
        project_key=PROJECT,
        event_id=EVENT_ID,
        issue_id=ISSUE,
        candidate_sha=CANDIDATE,
        thread_id="thr_2",
        generation=2,
        input_digest=digest,
        dispatch_key=dispatch.dispatch_key,
        dispatched_at=dispatch.dispatched_at,
        observed_at=dispatch.dispatched_at,
        turn_id="turn-2",
        item_id="item-2",
        turn_created_at=dispatch.dispatched_at,
        turn_status="completed",
        admitted_at=dispatch.dispatched_at,
    )
    assert merger.record_wake_delivery_success(
        PROJECT,
        thread_id="thr_2",
        generation=2,
        event_id=EVENT_ID,
        claim_token=registration.claim_token,
        candidate_sha=CANDIDATE,
        admission=proof,
    )
    row = _row(database)
    assert row["state"] == "delivered"
    assert (row["thread_id"], row["generation"]) == ("thr_2", 2)
    return digest, dispatch.dispatch_key


@pytest.mark.asyncio
async def test_a_superseding_ordinary_admission_is_never_adopted_as_replay(
    database: Database, manifest_root: Path
) -> None:
    """Sol 1ae19be1: after this transition reconciled on T1/G1, a channel
    replacement and normal delivery attach a new T2/G2 proof. Calling the
    reconciliation with that later proof identity and the old lease refuses
    -- the historical pending-reconciliation record is retained but does
    not authorize a different current admission -- and the unchanged
    original identity no longer replays either."""

    event, digest, key = _seed_pending(database, manifest_root)
    merger = make_merger(database)
    owner = _Owner(_snapshot(event.render(GENERATION)))
    service = _service(database, merger, owner, manifest_root)
    first = await service.reconcile(
        project_key=PROJECT, event_id=EVENT_ID, expected=_expectation(digest, key)
    )
    assert first.kind == "reconciled"
    digest_2, key_2 = _attach_ordinary_proof_on_a_replaced_channel(
        database, merger, manifest_root, event
    )
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = 'wake_admission.committed'"
        )
        == 2
    )  # the historical pending-reconciliation record is retained
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET writer_ref = 'thr_2:2' WHERE lease_id = ?",
            (LEASE_ID,),
        )
    row_before = tuple(_row(database))
    events_before = int(database.scalar("SELECT COUNT(*) FROM events"))

    for expected in (
        _expectation(
            digest_2,
            key_2,
            thread_id="thr_2",
            generation=2,
            turn_id="turn-2",
            item_id="item-2",
        ),
        _expectation(digest, key),
    ):
        with pytest.raises(PendingAdmissionRefused) as refused:
            await service.reconcile(
                project_key=PROJECT, event_id=EVENT_ID, expected=expected
            )
        assert refused.value.reason_code == "IDENTITY_MISMATCH"

    assert owner.calls == [THREAD]  # never a second owner read
    assert tuple(_row(database)) == row_before
    assert int(database.scalar("SELECT COUNT(*) FROM events")) == events_before
    assert merger.pending_reconciliation_record(PROJECT, EVENT_ID) is None


@pytest.mark.asyncio
async def test_a_proof_without_an_atomic_reconciliation_binding_is_not_a_replay(
    database: Database, manifest_root: Path
) -> None:
    """A row whose proof was attached by another path -- no atomic
    ``wake_admission.committed`` record carrying this transition's lease
    binding -- is refused, never adopted as this transition's own replay."""

    event, digest, key = _seed_pending(database, manifest_root)
    merger = make_merger(database)
    owner = _Owner(_snapshot(event.render(GENERATION)))
    service = _service(database, merger, owner, manifest_root)
    await service.reconcile(
        project_key=PROJECT, event_id=EVENT_ID, expected=_expectation(digest, key)
    )
    with database.transaction() as connection:
        connection.execute(
            "DELETE FROM events WHERE event_type = 'wake_admission.committed'"
        )
    row_before = tuple(_row(database))
    events_before = int(database.scalar("SELECT COUNT(*) FROM events"))

    with pytest.raises(PendingAdmissionRefused) as refused:
        await service.reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation(digest, key)
        )

    assert refused.value.reason_code == "IDENTITY_MISMATCH"
    assert owner.calls == [THREAD]
    assert tuple(_row(database)) == row_before
    assert int(database.scalar("SELECT COUNT(*) FROM events")) == events_before


@pytest.mark.asyncio
async def test_a_stale_request_cannot_adopt_a_proof_committed_under_another_lease(
    database: Database, manifest_root: Path
) -> None:
    """Sol 6713bfdd: request A is paused during its owner read; lease A is
    reclaimed and the wake reconciled under replacement lease B; A then
    resumes with identical proof bytes. A refuses without audit writes,
    and B remains the only valid original replay identity."""

    event, digest, key = _seed_pending(database, manifest_root)
    merger = make_merger(database)
    owner_a = _Owner(_snapshot(event.render(GENERATION)))
    owner_b = _Owner(_snapshot(event.render(GENERATION)))
    service_a = _service(database, merger, owner_a, manifest_root)
    service_b = _service(database, merger, owner_b, manifest_root)
    expectation_b = _expectation(digest, key, lease_id="lease-b")
    b_outcome: list[Any] = []

    async def reclaim_and_reconcile_under_b() -> None:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE worktree_leases SET state = 'reclaimed', "
                "writer_role = 'fable', writer_ref = NULL WHERE lease_id = ?",
                (LEASE_ID,),
            )
            connection.execute(
                "INSERT INTO worktree_leases("
                "lease_id, project_key, issue_id, repo_path, path, branch, "
                "remote, state, writer_role, writer_ref, writer_generation, "
                "submitted_candidate_sha, acquired_at, updated_at) VALUES "
                "(?, ?, ?, '/repo', '/repo/.worktrees/b', 'b', 'origin', "
                "'active', 'sol', ?, 1, ?, ?, ?)",
                (
                    "lease-b",
                    PROJECT,
                    ISSUE,
                    f"{THREAD}:{GENERATION}",
                    CANDIDATE,
                    CREATED_AT,
                    CREATED_AT,
                ),
            )
        b_outcome.append(
            await service_b.reconcile(
                project_key=PROJECT, event_id=EVENT_ID, expected=expectation_b
            )
        )

    owner_a.on_read = reclaim_and_reconcile_under_b

    with pytest.raises(PendingAdmissionRefused) as refused:
        await service_a.reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation(digest, key)
        )

    assert refused.value.reason_code == "CAS_DRIFT"
    assert b_outcome[0].kind == "reconciled"
    row = _row(database)
    assert row["state"] == "delivered"
    markers = database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'wake_admission.pending_reconciled'"
    ).fetchall()
    assert [json.loads(m["payload_json"])["lease_id"] for m in markers] == ["lease-b"]
    events_after_b = int(database.scalar("SELECT COUNT(*) FROM events"))

    # B is the only replay identity; A's identical bytes never are.
    replay_b = await service_b.reconcile(
        project_key=PROJECT, event_id=EVENT_ID, expected=expectation_b
    )
    assert replay_b.kind == "already_reconciled"
    with pytest.raises(PendingAdmissionRefused) as stale:
        await service_a.reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation(digest, key)
        )
    assert stale.value.reason_code == "IDENTITY_MISMATCH"
    assert int(database.scalar("SELECT COUNT(*) FROM events")) == events_after_b
    assert tuple(_row(database)) == tuple(row)


# ----------------------------------------------------------------------
# 6. concurrent state change between the scan and the write -> no partial
# ----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "race",
    [
        "claimed_during_scan",
        "reviewer_taken_during_scan",
        "lease_reclaimed_during_scan",
        "lease_transferred_during_scan",
        "lease_writer_generation_bumped_during_scan",
        "lease_candidate_changed_during_scan",
        "manifest_digest_changed_during_scan",
        "manifest_path_changed_during_scan",
        # INFRA-411: a stat-only change during the scan (a column bump,
        # or a byte-identical replacement at a new inode) is NOT drift
        # any more -- it settles; see the acceptance test above.
        "payload_changed_during_scan",
        "other_claim_taken_during_scan",
    ],
)
async def test_state_that_changes_during_the_scan_refuses_without_partial_writes(
    database: Database, manifest_root: Path, race: str
) -> None:
    event, digest, key = _seed_pending(database, manifest_root)
    merger = make_merger(database)
    owner = _Owner(_snapshot(event.render(GENERATION)))

    def race_the_row() -> None:
        with database.transaction() as connection:
            if race == "claimed_during_scan":
                connection.execute(
                    "UPDATE wake_deliveries SET state = 'claimed', "
                    "claim_token = 'other-deliverer', "
                    "claim_expires_at = '2999-01-01T00:00:00+00:00' "
                    "WHERE event_id = ?",
                    (EVENT_ID,),
                )
            elif race == "lease_reclaimed_during_scan":
                connection.execute(
                    "UPDATE worktree_leases SET state = 'reclaimed' "
                    "WHERE lease_id = ?",
                    (LEASE_ID,),
                )
            elif race == "lease_transferred_during_scan":
                connection.execute(
                    "UPDATE worktree_leases SET writer_role = 'fable', "
                    "writer_ref = NULL, writer_generation = writer_generation + 1 "
                    "WHERE lease_id = ?",
                    (LEASE_ID,),
                )
            elif race == "lease_writer_generation_bumped_during_scan":
                # Same role and task reference, but a NEW writer generation:
                # the authority was re-issued while the owner was read.
                connection.execute(
                    "UPDATE worktree_leases SET writer_generation = "
                    "writer_generation + 1 WHERE lease_id = ?",
                    (LEASE_ID,),
                )
            elif race == "lease_candidate_changed_during_scan":
                connection.execute(
                    "UPDATE worktree_leases SET submitted_candidate_sha = ? "
                    "WHERE lease_id = ?",
                    ("8" * 40, LEASE_ID),
                )
            elif race == "manifest_digest_changed_during_scan":
                connection.execute(
                    "UPDATE wake_deliveries SET manifest_digest = ? "
                    "WHERE event_id = ?",
                    ("f" * 64, EVENT_ID),
                )
            elif race == "manifest_path_changed_during_scan":
                connection.execute(
                    "UPDATE wake_deliveries SET manifest_path = ? "
                    "WHERE event_id = ?",
                    (str(Path(event.manifest_path).with_name("evt-x.json")), EVENT_ID),
                )
            elif race == "payload_changed_during_scan":
                connection.execute(
                    "UPDATE wake_deliveries SET branch = 'feature/other' "
                    "WHERE event_id = ?",
                    (EVENT_ID,),
                )
            elif race == "other_claim_taken_during_scan":
                # Another wake's deliverer takes a claim on it meanwhile.
                connection.execute(
                    "INSERT INTO wake_deliveries("
                    "project_key, event_id, status, issue_id, candidate_sha, "
                    "base_sha, branch, manifest_path, manifest_digest, "
                    "manifest_device, manifest_inode, manifest_size, "
                    "manifest_mtime_ns, manifest_mode, state, claim_token, "
                    "claim_expires_at, attempts, created_at, updated_at) VALUES "
                    "(?, 'evt-claimed', 'FABLE_READY', 'ENG-12', ?, ?, 'b', "
                    "'/m', 'd', 1, 1, 1, 1, 292, 'claimed', 'tok-other', "
                    "'2999-01-01T00:00:00+00:00', 1, ?, ?)",
                    (PROJECT, "5" * 40, "6" * 40, CREATED_AT, CREATED_AT),
                )
            else:
                # Another candidate is delivered into the reviewer first.
                connection.execute(
                    "INSERT INTO wake_deliveries("
                    "project_key, event_id, status, issue_id, candidate_sha, "
                    "base_sha, branch, manifest_path, manifest_digest, "
                    "manifest_device, manifest_inode, manifest_size, "
                    "manifest_mtime_ns, manifest_mode, state, thread_id, "
                    "generation, attempts, created_at, updated_at) VALUES "
                    "(?, 'evt-other', 'FABLE_READY', 'ENG-11', ?, ?, 'b', "
                    "'/m', 'd', 1, 1, 1, 1, 292, 'delivered', ?, ?, 1, ?, ?)",
                    (
                        PROJECT,
                        "5" * 40,
                        "6" * 40,
                        THREAD,
                        GENERATION,
                        CREATED_AT,
                        CREATED_AT,
                    ),
                )

    owner.on_read = race_the_row
    channel_before = tuple(_channel(database))
    events_before = int(database.scalar("SELECT COUNT(*) FROM events"))

    with pytest.raises(PendingAdmissionRefused) as refused:
        await _service(database, merger, owner, manifest_root).reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation(digest, key)
        )

    assert refused.value.reason_code == "CAS_DRIFT"
    row = _row(database)
    assert row["admission_proof_json"] is None and row["admission_kind"] is None
    assert row["state"] == ("claimed" if race == "claimed_during_scan" else "pending")
    assert row["thread_id"] is None and row["admitted_at"] is None
    assert tuple(_channel(database)) == channel_before
    assert int(database.scalar("SELECT COUNT(*) FROM events")) == events_before


# ----------------------------------------------------------------------
# 6b. Sol a9fc693f C03: the exact-row repair never settles another claim
# ----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "claim_expires_at",
    ["2000-01-01T00:00:00+00:00", None, "2999-01-01T00:00:00+00:00"],
    ids=["expired", "undated", "live"],
)
async def test_another_wakes_claim_refuses_the_repair_and_is_left_untouched(
    database: Database, manifest_root: Path, claim_expires_at: str | None
) -> None:
    event, digest, key = _seed_pending(database, manifest_root)
    _seed_other_wake(
        database,
        event_id="evt-claimed",
        state="claimed",
        claim_token="tok-other",
        claim_expires_at=claim_expires_at,
    )
    merger = make_merger(database)
    owner = _Owner(_snapshot(event.render(GENERATION)))
    other_before = _other_row(database, "evt-claimed")
    row_before = tuple(_row(database))
    channel_before = tuple(_channel(database))
    events_before = int(database.scalar("SELECT COUNT(*) FROM events"))

    with pytest.raises(PendingAdmissionRefused) as refused:
        await _service(database, merger, owner, manifest_root).reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation(digest, key)
        )

    assert refused.value.reason_code == "CAS_DRIFT"
    assert _other_row(database, "evt-claimed") == other_before  # byte-for-byte
    assert tuple(_row(database)) == row_before
    assert tuple(_channel(database)) == channel_before
    assert int(database.scalar("SELECT COUNT(*) FROM events")) == events_before


@pytest.mark.asyncio
async def test_a_late_success_from_a_competing_claim_cannot_double_deliver(
    database: Database, manifest_root: Path
) -> None:
    """The competing claimant's claim has lapsed but its token is still
    the durable one: the repair refuses without reaping it, and when that
    claimant's late success lands through the ordinary path there is still
    exactly one delivered candidate in the project."""

    event, digest, key = _seed_pending(database, manifest_root)
    _seed_other_wake(
        database,
        event_id="evt-claimed",
        state="claimed",
        claim_token="tok-other",
        claim_expires_at="2000-01-01T00:00:00+00:00",
    )
    merger = make_merger(database)
    owner = _Owner(_snapshot(event.render(GENERATION)))
    service = _service(database, merger, owner, manifest_root)

    with pytest.raises(PendingAdmissionRefused):
        await service.reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation(digest, key)
        )
    late = merger.record_wake_delivery_success(
        PROJECT,
        thread_id=THREAD,
        generation=GENERATION,
        event_id="evt-claimed",
        claim_token="tok-other",
        candidate_sha=hashlib.sha1(b"evt-claimed").hexdigest(),
    )
    delivered = [
        str(r["event_id"])
        for r in database.execute(
            "SELECT event_id FROM wake_deliveries WHERE project_key = ? "
            "AND state IN ('delivered', 'admitted')",
            (PROJECT,),
        ).fetchall()
    ]
    assert len(delivered) <= 1
    assert delivered == (["evt-claimed"] if late else [])
    assert _row(database)["state"] == "pending"
    assert _row(database)["admission_proof_json"] is None
    if late:
        # The reviewer is genuinely held now; the repair keeps refusing.
        with pytest.raises(PendingAdmissionRefused) as refused:
            await service.reconcile(
                project_key=PROJECT,
                event_id=EVENT_ID,
                expected=_expectation(digest, key),
            )
        assert refused.value.reason_code == "CAS_DRIFT"


@pytest.mark.asyncio
async def test_the_exact_repair_succeeds_when_no_conflicting_custody_exists(
    database: Database, manifest_root: Path
) -> None:
    event, digest, key = _seed_pending(database, manifest_root)
    _seed_other_wake(database, event_id="evt-done", state="completed")
    _seed_other_wake(database, event_id="evt-queued", state="pending")
    merger = make_merger(database)
    owner = _Owner(_snapshot(event.render(GENERATION)))
    done_before = _other_row(database, "evt-done")
    queued_before = _other_row(database, "evt-queued")

    outcome = await _service(database, merger, owner, manifest_root).reconcile(
        project_key=PROJECT, event_id=EVENT_ID, expected=_expectation(digest, key)
    )

    assert outcome.kind == "reconciled"
    assert _row(database)["state"] == "delivered"
    assert _other_row(database, "evt-done") == done_before
    assert _other_row(database, "evt-queued") == queued_before


# ----------------------------------------------------------------------
# 7. the managed Desktop-owner adapter reads the real snapshot shape
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_owner_turn_starter_reads_the_transcript_from_the_owner_snapshot(
    tmp_path: Path,
) -> None:
    from tests.test_codex_desktop_ipc import OWNER as ROUTER_OWNER
    from tests.test_codex_desktop_ipc import THREAD as ROUTER_THREAD
    from tests.test_codex_desktop_ipc import FakeDesktopRouter

    socket_path = Path(tempfile.mkdtemp(prefix="hipc-", dir="/tmp")) / "ipc.sock"
    router = FakeDesktopRouter(socket_path)
    router.registered = True
    # The router owns exactly its own thread id; the snapshot names it.
    router.snapshot = _snapshot(
        "FABLE_READY issue=ENG-9 exact", thread_id=ROUTER_THREAD
    )
    await router.start()
    try:
        starter = OwnerTurnStarter(socket_path, timeout=3.0)
        transcript = await starter.thread_transcript(ROUTER_THREAD)
        assert transcript is not None
        assert transcript.thread_id == ROUTER_THREAD
        assert transcript.owner_client_id == ROUTER_OWNER
        assert transcript.newest_loaded is True
        by_id = {turn.turn_id: turn for turn in transcript.turns}
        assert set(by_id) == {TURN, "01a0925b-900c-7b82-9b5e-130be9f68f00"}
        turn = by_id[TURN]
        assert turn.status == "completed"
        assert turn.thread_id == THREAD  # the turn record's own params.threadId
        assert turn.started_at == STARTED_ISO
        assert [(i.kind, i.item_id, i.text) for i in turn.items] == [
            ("userMessage", ITEM, "FABLE_READY issue=ENG-9 exact")
        ]

        router.snapshot = None
        assert await starter.thread_transcript(ROUTER_THREAD) is None
        router.snapshot = {"id": ROUTER_THREAD, "turns": []}  # no history
        assert await starter.thread_transcript(ROUTER_THREAD) is None
        # Following is announced and withdrawn exactly as thread_activity does.
        following = [
            m["params"]["following"]
            for m in router.requests
            if m["method"] == "thread-stream-following-changed"
        ]
        assert following[:2] == [True, False]
    finally:
        await router.stop()


@pytest.mark.asyncio
async def test_owner_turn_starter_transcript_never_registers_an_unowned_thread(
    tmp_path: Path,
) -> None:
    from tests.test_codex_desktop_ipc import FakeDesktopRouter

    socket_path = Path(tempfile.mkdtemp(prefix="hipc-", dir="/tmp")) / "ipc.sock"
    router = FakeDesktopRouter(socket_path, owns=False)
    await router.start()
    try:
        opened: list[str] = []

        async def register(thread_id: str, *, cwd: str | None = None) -> None:
            opened.append(thread_id)

        starter = OwnerTurnStarter(socket_path, timeout=3.0, register_owner=register)
        assert await starter.thread_transcript(THREAD) is None
        assert opened == []  # a read never opens the desktop window
    finally:
        await router.stop()


def test_parser_rejects_malformed_history_shapes() -> None:
    good = _snapshot("text")
    assert parse_thread_transcript(good, owner_client_id=OWNER) is not None
    assert parse_thread_transcript({"id": THREAD}, owner_client_id=OWNER) is None
    no_islands = _snapshot("text")
    no_islands["turnHistory"]["history"]["islands"] = []
    assert parse_thread_transcript(no_islands, owner_client_id=OWNER) is None
    bad_turn = _snapshot("text")
    bad_turn["turnHistory"]["history"]["entitiesByKey"]["turn:x"] = {
        "status": "completed"
    }
    assert parse_thread_transcript(bad_turn, owner_client_id=OWNER) is None
    naive_ms = _snapshot("text", turn=_turn_record(started_ms=True))  # type: ignore[arg-type]
    parsed = parse_thread_transcript(naive_ms, owner_client_id=OWNER)
    assert parsed is not None
    assert {t.turn_id: t.started_at for t in parsed.turns}[TURN] is None


def test_parser_records_an_idless_local_tail_entry_without_items() -> None:
    """INFRA-380: a desktop-local optimistic entry (``tail:<n>:local:
    <uuid>``) whose ``turnId`` is null and which carries no items is a
    transient, unattributable entry -- recorded by entity key, not
    fatal to the whole read."""

    key = "tail:3:local:9c6f6ee1-2222-4444-8888-abcdefabcdef"
    snapshot = _snapshot(
        "text",
        extra_entities={key: {"turnId": None, "status": "inProgress"}},
    )
    parsed = parse_thread_transcript(snapshot, owner_client_id=OWNER)
    assert parsed is not None
    assert parsed.unidentified_entries == (key,)
    # the entry never becomes a turn
    assert key not in {t.turn_id for t in parsed.turns}


def test_parser_rejects_an_idless_local_tail_entry_that_carries_items() -> None:
    """The same key shape WITH items is still an unverifiable snapshot:
    an id-less entry is never delivery proof, whether or not it has
    content (INFRA-380)."""

    key = "tail:4:local:9c6f6ee1-3333-4444-8888-abcdefabcdef"
    snapshot = _snapshot(
        "text",
        extra_entities={
            key: {
                "turnId": None,
                "status": "inProgress",
                "items": [_user_item("stray-item", "stray")],
            }
        },
    )
    assert parse_thread_transcript(snapshot, owner_client_id=OWNER) is None


def test_parser_rejects_an_idless_entry_under_a_non_local_tail_key() -> None:
    """The leniency is narrow to the ``tail:<n>:local:<uuid>`` key shape
    -- an id-less entry under any other key (e.g. paginated ``turn:``
    history) is still fatal."""

    snapshot = _snapshot(
        "text",
        extra_entities={"turn:no-id": {"status": "completed"}},
    )
    assert parse_thread_transcript(snapshot, owner_client_id=OWNER) is None


@pytest.mark.parametrize(
    "malformed_suffix",
    [
        "not-a-uuid",
        "",
        "9c6f6ee1-0000-4444-8888-abcdefabcdeg",  # invalid hex character
        "9c6f6ee1-0000-4444-8888",  # truncated
    ],
)
def test_parser_rejects_an_idless_local_tail_entry_with_a_malformed_suffix(
    malformed_suffix: str,
) -> None:
    """INFRA-380 P6 (correction 0aa2ab24): the local-tail leniency's
    trailing suffix must be a genuine UUID -- a malformed suffix is
    never this narrow shape; the id-less entry falls straight through
    to the ordinary FATAL path (an id-less entry under any other key
    shape), exactly like ``test_parser_rejects_an_idless_entry_under_a_
    non_local_tail_key`` above, so this is never grounds to authorize a
    refresh."""

    key = f"tail:3:local:{malformed_suffix}"
    snapshot = _snapshot(
        "text",
        extra_entities={key: {"turnId": None, "status": "inProgress"}},
    )
    assert parse_thread_transcript(snapshot, owner_client_id=OWNER) is None


@pytest.mark.asyncio
async def test_owner_turn_starter_activity_register_false_never_registers_unowned(
    tmp_path: Path,
) -> None:
    """INFRA-380 P2 (correction 0aa2ab24): channel-scoped recovery's
    pre-refresh inactivity proof is a pure, non-registering read --
    ``register=False`` on an unowned thread answers uncertainty
    (``owner_client_id=None, active=None``) with ZERO desktop effects:
    no desktop process, no deep link, no owner registration."""

    from tests.test_codex_desktop_ipc import FakeDesktopRouter

    socket_path = Path(tempfile.mkdtemp(prefix="hipc-", dir="/tmp")) / "ipc.sock"
    router = FakeDesktopRouter(socket_path, owns=False)
    await router.start()
    try:
        opened: list[str] = []

        async def register(thread_id: str, *, cwd: str | None = None) -> None:
            opened.append(thread_id)

        starter = OwnerTurnStarter(socket_path, timeout=3.0, register_owner=register)
        activity = await starter.thread_activity(THREAD, register=False)
        assert activity.owner_client_id is None
        assert activity.active is None
        assert opened == []  # a non-registering read never opens the desktop window
    finally:
        await router.stop()


@pytest.mark.asyncio
async def test_owner_turn_starter_activity_pins_a_given_owner_with_no_discovery(
    tmp_path: Path,
) -> None:
    """INFRA-380 P2: ``owner_client_id``, when given, is used AS-IS --
    no discovery round trip at all -- so a caller that already
    discovered the owner (to pin it across a companion
    ``thread_transcript`` read) reads both off the exact SAME
    identity."""

    from tests.test_codex_desktop_ipc import FakeDesktopRouter

    socket_path = Path(tempfile.mkdtemp(prefix="hipc-", dir="/tmp")) / "ipc.sock"
    router = FakeDesktopRouter(socket_path, owns=True)
    await router.start()
    try:
        starter = OwnerTurnStarter(socket_path, timeout=3.0)
        activity = await starter.thread_activity(THREAD, owner_client_id="win-pinned")
        assert activity.owner_client_id == "win-pinned"
        # No `thread-owner-discovery` request was ever made -- the
        # given identity was used directly.
        assert not any(
            m.get("method") == "thread-owner-discovery" for m in router.requests
        )
    finally:
        await router.stop()


# ----------------------------------------------------------------------
# 8. CLI wiring
# ----------------------------------------------------------------------


def test_cli_parses_the_pending_reconcile_subcommand() -> None:
    from hermes_orchestrator.cli import _parser

    args = _parser().parse_args(
        [
            "wake-pending-reconcile",
            "--project",
            PROJECT,
            "--event",
            EVENT_ID,
            "--candidate",
            CANDIDATE,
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
    assert args.command == "wake-pending-reconcile"
    assert (args.dispatch_key, args.input_digest, args.turn, args.item) == (
        "k",
        "d",
        TURN,
        ITEM,
    )
