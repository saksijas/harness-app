"""Verify the argv-safe local codex queue delivery adapter."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.codex_merger import (
    SANDBOX_MODE,
    AdmissionProof,
    CiRepairWake,
    CodexMerger,
    wake_input_digest,
)
from hermes_orchestrator.codex_ponytail_guard import session_guard_config
from hermes_orchestrator.codex_queue import (
    CANDIDATE_QUEUED,
    CODEX_QUEUE_BINARY,
    WAKE_STATUSES,
    CodexQueueDelivery,
    WakeEvent,
)
from hermes_orchestrator.config import ProjectConfig
from hermes_orchestrator.db import Database
from hermes_orchestrator.manifests import (
    MANIFEST_VERSION,
    CandidateManifest,
    manifest_digest_for,
    read_manifest_snapshot,
    wake_event_for,
    write_manifest,
)
from hermes_orchestrator.merge_flow import sol_owned_lane_cwd
from hermes_orchestrator.verdicts import CorrectionPacket
from tests.pull_request_ownership_fixtures import every_pull_request_harness_opened

CANDIDATE = "1" * 40
BASE = "2" * 40


class NullRpc:
    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        raise AssertionError("queue delivery must not use the RPC surface")


class FakeProcess:
    def __init__(self, returncode: int) -> None:
        self.returncode = returncode

    async def wait(self) -> int:
        return self.returncode


class FakeQueueProcessFactory:
    """A fake ``codex queue`` subprocess. When ``rpc`` is linked
    (INFRA-303 Gap 2), a successful invoke appends the exact envelope it
    carried to the linked :class:`FakeQueueRpc`'s queue listing -- the
    same causality the real CLI has with the real downstream queue --
    so the admission-proof scan below finds it without every test
    having to hand-seed the listing itself.
    """

    #: Post-dispatch admission timestamp stamped on every queue item this
    #: fake CLI appends (Sol C02): after ``make_merger``'s default dispatch
    #: clock (2026-08-28T00:00:00+00:00). Override on a subclass or
    #: instance to model a different (still post-dispatch, unless the test
    #: means to prove a "predates" verdict) admission moment.
    QUEUED_ITEM_CREATED_AT = "2026-08-28T00:00:05+00:00"

    def __init__(self, rpc: Any = None) -> None:
        self.calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []
        self.returncodes: dict[str, int] = {}
        self.on_call: Callable[[str], None] | None = None
        self.rpc = rpc

    async def __call__(self, *command: str, **kwargs: Any) -> FakeProcess:
        self.calls.append((command, kwargs))
        thread_id = command[command.index("--thread") + 1]
        if self.on_call is not None:
            self.on_call(thread_id)
        returncode = self.returncodes.get(thread_id, 0)
        if returncode == 0 and self.rpc is not None:
            message = command[command.index("--message") + 1]
            items = self.rpc.listing.setdefault("items", [])
            items.append(
                {
                    "id": f"queued-{len(items)}",
                    "text": message,
                    "createdAt": self.QUEUED_ITEM_CREATED_AT,
                }
            )
        return FakeProcess(returncode)

    def thread_targets(self) -> list[str]:
        return [
            command[command.index("--thread") + 1]
            for command, _ in self.calls
        ]

    def messages(self) -> list[str]:
        return [
            command[command.index("--message") + 1]
            for command, _ in self.calls
        ]


def candidate_manifest(
    event_id: str = "evt-1", candidate_sha: str = CANDIDATE
) -> CandidateManifest:
    return CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id=event_id,
        status="FABLE_READY",
        candidate_sha=candidate_sha,
        base_sha=BASE,
        branch="feature/eng-9",
        linear_issues=("ENG-9",),
        changed_files=("src/app.py",),
        verification=(("uv run pytest -q", "142 passed"),),
        blockers=(),
        created_at="2026-08-28T12:00:00+00:00",
    )


def wake_event(
    root: Path, event_id: str = "evt-1", candidate_sha: str = CANDIDATE
) -> WakeEvent:
    manifest = candidate_manifest(event_id, candidate_sha)
    path = root / f"{event_id}.json"
    if not path.exists():
        write_manifest(root, manifest, head_sha=candidate_sha)
    return wake_event_for(manifest, path)


def snapshot_for(root: Path, event: WakeEvent) -> Any:
    return read_manifest_snapshot(
        Path(event.manifest_path),
        root=root,
        expected_digest=event.manifest_digest,
    )


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def manifest_root(tmp_path: Path) -> Path:
    root = tmp_path / "manifests"
    root.mkdir()
    return root


class MovingClock:
    """A wall clock the test can advance past a delivery claim's lease."""

    def __init__(self) -> None:
        self._moment = datetime(2026, 8, 28, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self._moment

    def advance(self, seconds: float) -> None:
        self._moment = self._moment + timedelta(seconds=seconds)


def make_merger(
    database: Database,
    lease_seconds: float = 300.0,
    now: Callable[[], datetime] | None = None,
    project_key: str = "demo",
) -> CodexMerger:
    prompt = Path(__file__).parent.parent / "prompts" / "codex-merger.md"
    return CodexMerger(
        rpc=NullRpc(),
        database=database,
        projects={
            project_key: ProjectConfig(
                linear_team="infrastructure",
                repo_path=Path(f"/repo/{project_key}"),
                integration_branch="main",
                github_repo=f"j-paterson/{project_key}",
            )
        },
        prompt_file=prompt,
        now=now or (lambda: datetime(2026, 8, 28, tzinfo=UTC)),
        wake_claim_lease_seconds=lease_seconds,
    )


@pytest.fixture
def merger(database: Database) -> CodexMerger:
    return make_merger(database)


@pytest.fixture
def factory() -> FakeQueueProcessFactory:
    return FakeQueueProcessFactory()


@pytest.fixture
def delivery(
    merger: CodexMerger,
    factory: FakeQueueProcessFactory,
    manifest_root: Path,
) -> CodexQueueDelivery:
    # INFRA-303 Gap 2: candidate delivery can never claim "delivered"
    # without a downstream admission proof, so every mechanics test below
    # gets a linked ``FakeQueueRpc`` for free -- a successful CLI invoke
    # populates its queue listing (see ``FakeQueueProcessFactory``), which
    # the post-invoke queue-receipt probe then finds.
    factory.rpc = FakeQueueRpc()
    return CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: factory.rpc,
    )


def stored_channel(
    database: Database,
    thread_id: str = "thr_stored",
    generation: int = 1,
    state: str = "ready",
    project_key: str = "demo",
) -> None:
    stamp = datetime(2026, 8, 28, tzinfo=UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviewer_channels("
            "project_key, thread_id, generation, state, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?)",
            (project_key, thread_id, generation, state, stamp, stamp),
        )


def _force_channel_ready(
    database: Database,
    project_key: str,
    thread_id: str,
    generation: int,
) -> None:
    """Publish a replacement channel straight to ``ready`` (bypassing
    :meth:`CodexMerger.configure_adopted_thread`'s real RPC-proven
    identity check -- out of scope for these delivery-adapter unit
    tests, which use ``NullRpc`` and only need a channel the delivery
    adapter reads as usable). Mirrors what that method's identity proof
    ultimately publishes: ``state='ready'`` with a non-NULL
    ``configured_at``."""

    stamp = datetime(2026, 8, 28, tzinfo=UTC).isoformat()
    with database.transaction() as connection:
        cursor = connection.execute(
            "UPDATE reviewer_channels SET state = 'ready', configured_at = ?, "
            "model_verified_at = ? "
            "WHERE project_key = ? AND thread_id = ? AND generation = ?",
            (stamp, stamp, project_key, thread_id, generation),
        )
        assert cursor.rowcount == 1


def test_wake_events_accept_only_real_fable_statuses(
    manifest_root: Path,
) -> None:
    # INFRA-400 slice 2: the role-named spellings (minted since state B,
    # INFRA-523) and the legacy ``FABLE_*`` ones every older row carries.
    assert frozenset(
        {
            "CANDIDATE_READY",
            "REWORK_READY",
            "CANDIDATE_BLOCKED",
            "CANDIDATE_COMPLETE",
            "FABLE_READY",
            "FABLE_REWORK_READY",
            "FABLE_BLOCKED",
            "FABLE_COMPLETE",
        }
    ) == WAKE_STATUSES
    digest = manifest_digest_for(candidate_manifest())
    with pytest.raises(ValueError, match="status"):
        WakeEvent(
            status="HEARTBEAT",
            issue_id="ENG-9",
            candidate_sha=CANDIDATE,
            base_sha=BASE,
            manifest_path=str(manifest_root / "evt-1.json"),
            event_id="evt-1",
            manifest_digest=digest,
        )
    with pytest.raises(ValueError, match="Linear"):
        WakeEvent(
            status="CANDIDATE_READY",
            issue_id=" ",
            candidate_sha=CANDIDATE,
            base_sha=BASE,
            manifest_path=str(manifest_root / "evt-1.json"),
            event_id="evt-1",
            manifest_digest=digest,
        )


@pytest.mark.asyncio
async def test_delivery_uses_exact_argv_without_a_shell(
    delivery: CodexQueueDelivery,
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
) -> None:
    stored_channel(database)
    event = wake_event(manifest_root)

    result = await delivery.deliver("demo", event)

    assert result.delivered is True
    assert result.attempts == 1
    assert result.thread_id == "thr_stored"
    assert result.generation == 1
    command, kwargs = factory.calls[0]
    assert command == (
        CODEX_QUEUE_BINARY,
        "queue",
        "--thread",
        "thr_stored",
        "--message",
        event.render(1),
    )
    message = command[-1]
    assert message.startswith(
        f"FABLE_READY issue=ENG-9 candidate={CANDIDATE} base={BASE} "
    )
    assert message.endswith("event=evt-1 generation=1")
    assert "shell" not in kwargs
    assert "exec" not in command
    assert "resume" not in command
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.last_delivered_event_id == "evt-1"
    assert channel.last_delivered_candidate_sha == CANDIDATE


@pytest.mark.asyncio
async def test_message_renders_against_the_invoked_generation(
    delivery: CodexQueueDelivery,
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
) -> None:
    stored_channel(database, thread_id="thr_new", generation=3)

    result = await delivery.deliver("demo", wake_event(manifest_root))

    assert result.delivered is True
    assert result.generation == 3
    assert factory.messages()[0].endswith("generation=3")


@pytest.mark.asyncio
async def test_cli_failure_is_bounded_and_never_claims_delivery(
    delivery: CodexQueueDelivery,
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
) -> None:
    stored_channel(database)
    factory.returncodes["thr_stored"] = 2

    result = await delivery.deliver("demo", wake_event(manifest_root))

    assert result.delivered is False
    assert result.reason == "queue_cli_failed"
    assert result.attempts == 1
    assert len(factory.calls) == 1
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.last_delivered_event_id is None
    assert channel.last_delivery_failure_at is not None
    assert channel.heartbeat_enabled is True


@pytest.mark.asyncio
async def test_spawn_error_records_bounded_failure(
    merger: CodexMerger, database: Database, manifest_root: Path
) -> None:
    stored_channel(database)

    async def broken_factory(*command: str, **kwargs: Any) -> FakeProcess:
        raise FileNotFoundError("codex binary missing")

    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=broken_factory,
        rpc_factory=lambda: FakeQueueRpc(),
    )
    result = await delivery.deliver("demo", wake_event(manifest_root))

    assert result.delivered is False
    assert result.reason == "spawn_failed"
    assert result.attempts == 1
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.last_delivered_event_id is None
    assert channel.last_delivery_failure_at is not None
    assert channel.heartbeat_enabled is True


@pytest.mark.asyncio
async def test_failed_invoke_then_replacement_redispatches_on_the_next_call(
    delivery: CodexQueueDelivery,
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
) -> None:
    # INFRA-303 Gap 2: retrying across a mid-flight channel replacement is
    # no longer an in-call reload loop -- the dispatch receipt is durably
    # bound to the exact thread/generation it was computed against, so a
    # replacement is reconciled on the NEXT ``deliver()`` call instead: a
    # receipt naming a retired binding is cleared and the wake is
    # dispatched exactly once more, to the live one (mirrors
    # ``test_ci_repair_receipt_on_a_retired_binding_redispatches_to_the_
    # live_channel``).
    stored_channel(database, thread_id="thr_old", generation=1)
    factory.returncodes["thr_old"] = 1
    event = wake_event(manifest_root)

    first = await delivery.deliver("demo", event)
    assert first.delivered is False
    assert first.reason == "queue_cli_failed"
    assert first.attempts == 1
    assert factory.thread_targets() == ["thr_old"]

    merger.begin_replacement(
        "demo",
        expected_thread_id="thr_old",
        expected_generation=1,
        reason="thread lost",
    )
    merger.complete_replacement(
        "demo",
        expected_thread_id="thr_old",
        expected_generation=1,
        new_thread_id="thr_new",
    )
    _force_channel_ready(database, "demo", "thr_new", 2)

    second = await delivery.deliver("demo", event)

    assert second.delivered is True
    assert second.attempts == 1
    assert second.thread_id == "thr_new"
    assert second.generation == 2
    assert factory.thread_targets() == ["thr_old", "thr_new"]
    assert factory.messages()[0].endswith("generation=1")
    assert factory.messages()[1].endswith("generation=2")
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.generation == 2
    assert channel.last_delivered_event_id == "evt-1"


@pytest.mark.asyncio
async def test_stale_success_without_redelivery_path_reports_reconciliation(
    delivery: CodexQueueDelivery,
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
) -> None:
    stored_channel(database, thread_id="thr_old", generation=1)

    def begin_replacing_during_wake(thread_id: str) -> None:
        if thread_id == "thr_old" and factory.on_call is not None:
            factory.on_call = None
            merger.begin_replacement(
                "demo",
                expected_thread_id="thr_old",
                expected_generation=1,
                reason="thread lost",
            )

    factory.on_call = begin_replacing_during_wake

    result = await delivery.deliver("demo", wake_event(manifest_root))

    assert result.delivered is False
    assert result.reason == "redelivery_required"
    assert result.attempts == 1
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.last_delivered_event_id is None
    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "pending"
    assert channel.heartbeat_enabled is True


@pytest.mark.asyncio
async def test_failure_without_generation_change_does_not_retry(
    delivery: CodexQueueDelivery,
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
) -> None:
    stored_channel(database)
    factory.returncodes["thr_stored"] = 1

    result = await delivery.deliver("demo", wake_event(manifest_root))

    assert result.delivered is False
    assert result.attempts == 1
    assert len(factory.calls) == 1


@pytest.mark.asyncio
async def test_unusable_channel_keeps_a_recoverable_pending_wake(
    delivery: CodexQueueDelivery,
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
) -> None:
    event = wake_event(manifest_root)

    missing = await delivery.deliver("demo", event)
    assert missing.delivered is False
    assert missing.reason == "channel_unavailable"
    assert missing.attempts == 0
    assert factory.calls == []
    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "pending"

    stored_channel(database, state="uncertain")
    uncertain = await delivery.deliver("demo", event)
    assert uncertain.delivered is False
    assert uncertain.reason == "channel_unavailable"
    assert factory.calls == []


@pytest.mark.asyncio
async def test_arrival_during_replacement_arms_recoverable_fallback(
    delivery: CodexQueueDelivery,
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
) -> None:
    stored_channel(database, thread_id="thr_old", generation=1, state="replacing")
    event = wake_event(manifest_root)

    result = await delivery.deliver("demo", event)

    assert result.delivered is False
    assert result.reason == "channel_unavailable"
    assert factory.calls == []
    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "pending"

    merger.complete_replacement(
        "demo",
        expected_thread_id="thr_old",
        expected_generation=1,
        new_thread_id="thr_new",
    )
    _force_channel_ready(database, "demo", "thr_new", 2)

    assert merger.pending_heartbeat_wakes(
        "demo", manifest_root=manifest_root
    ) == [event]

    recovered = await delivery.deliver("demo", event)
    assert recovered.delivered is True
    assert recovered.thread_id == "thr_new"
    assert recovered.generation == 2


@pytest.mark.asyncio
async def test_crash_after_cli_success_leaves_a_recoverable_wake(
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored_channel(database)
    event = wake_event(manifest_root)
    merger = make_merger(database, lease_seconds=0.0)
    factory.rpc = FakeQueueRpc()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: factory.rpc,
    )

    real_success = merger.record_wake_delivery_success

    def crash(*args: Any, **kwargs: Any) -> bool:
        raise RuntimeError("simulated crash after the CLI exited zero")

    monkeypatch.setattr(merger, "record_wake_delivery_success", crash)

    with pytest.raises(RuntimeError, match="simulated crash"):
        await delivery.deliver("demo", event)

    assert len(factory.calls) == 1
    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "claimed"
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.heartbeat_enabled is True
    assert merger.pending_heartbeat_wakes(
        "demo", manifest_root=manifest_root
    ) == [event]

    monkeypatch.setattr(
        merger, "record_wake_delivery_success", real_success
    )
    recovered = await delivery.deliver("demo", event)
    assert recovered.delivered is True
    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "delivered"


@pytest.mark.asyncio
async def test_registration_resolves_the_live_channel_in_transaction(
    delivery: CodexQueueDelivery,
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
) -> None:
    stored_channel(database, thread_id="thr_old", generation=1)
    event = wake_event(manifest_root)
    delivered = await delivery.deliver("demo", event)
    assert delivered.delivered is True

    merger.begin_replacement(
        "demo",
        expected_thread_id="thr_old",
        expected_generation=1,
        reason="thread lost",
    )
    merger.complete_replacement(
        "demo",
        expected_thread_id="thr_old",
        expected_generation=1,
        new_thread_id="thr_new",
    )
    _force_channel_ready(database, "demo", "thr_new", 2)

    registration = merger.register_wake(
        "demo", event, manifest=snapshot_for(manifest_root, event)
    )
    assert registration.state == "pending"
    assert registration.thread_id == "thr_new"
    assert registration.generation == 2
    assert registration.claim_token is not None
    merger.record_wake_attempt_failed(
        "demo", event.event_id, claim_token=registration.claim_token
    )

    redelivered = await delivery.deliver("demo", event)
    assert redelivered.delivered is True
    assert redelivered.thread_id == "thr_new"
    assert redelivered.generation == 2
    assert factory.messages()[-1].endswith("generation=2")
    assert database.scalar(
        "SELECT generation FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == 2


@pytest.mark.asyncio
async def test_candidate_alias_after_replacement_reopens_the_owner(
    delivery: CodexQueueDelivery,
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
) -> None:
    stored_channel(database, thread_id="thr_old", generation=1)
    owner = wake_event(manifest_root)
    assert (await delivery.deliver("demo", owner)).delivered is True

    merger.begin_replacement(
        "demo",
        expected_thread_id="thr_old",
        expected_generation=1,
        reason="thread lost",
    )
    merger.complete_replacement(
        "demo",
        expected_thread_id="thr_old",
        expected_generation=1,
        new_thread_id="thr_new",
    )
    _force_channel_ready(database, "demo", "thr_new", 2)

    alias = wake_event(manifest_root, event_id="evt-2")
    result = await delivery.deliver("demo", alias)

    assert result.delivered is False
    assert result.reason == "duplicate_pending"
    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "pending"
    assert merger.pending_heartbeat_wakes(
        "demo", manifest_root=manifest_root
    ) == [owner]


@pytest.mark.asyncio
async def test_pending_candidate_identity_blocks_concurrent_events(
    delivery: CodexQueueDelivery,
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
) -> None:
    stored_channel(database)
    factory.returncodes["thr_stored"] = 1
    first = await delivery.deliver("demo", wake_event(manifest_root))
    assert first.delivered is False

    twin = wake_event(manifest_root, event_id="evt-2")
    result = await delivery.deliver("demo", twin)

    assert result.delivered is False
    assert result.reason == "duplicate_pending"
    assert result.attempts == 0
    assert len(factory.calls) == 1
    assert database.scalar("SELECT count(*) FROM wake_deliveries") == 1


@pytest.mark.asyncio
async def test_same_event_with_different_payload_is_a_conflict(
    delivery: CodexQueueDelivery,
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
    tmp_path: Path,
) -> None:
    stored_channel(database)
    await delivery.deliver("demo", wake_event(manifest_root))

    altered_root = tmp_path / "altered"
    altered_root.mkdir()
    altered = wake_event(altered_root, candidate_sha="9" * 40)
    altered_delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=altered_root,
        process_factory=factory,
    )
    result = await altered_delivery.deliver("demo", altered)

    assert result.delivered is False
    assert result.reason == "event_conflict"
    assert len(factory.calls) == 1
    assert database.scalar(
        "SELECT candidate_sha FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == CANDIDATE


@pytest.mark.asyncio
async def test_duplicate_delivered_wake_is_a_noop(
    delivery: CodexQueueDelivery,
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
) -> None:
    stored_channel(database)

    first = await delivery.deliver("demo", wake_event(manifest_root))
    duplicate = await delivery.deliver("demo", wake_event(manifest_root))

    assert first.delivered is True
    assert duplicate.delivered is True
    assert duplicate.attempts == 0
    assert duplicate.reason == "duplicate_delivered"
    assert len(factory.calls) == 1


@pytest.mark.asyncio
async def test_duplicate_candidate_identity_is_a_noop(
    delivery: CodexQueueDelivery,
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
) -> None:
    stored_channel(database)

    await delivery.deliver("demo", wake_event(manifest_root))
    twin = wake_event(manifest_root, event_id="evt-2")
    duplicate = await delivery.deliver("demo", twin)

    assert duplicate.delivered is True
    assert duplicate.attempts == 0
    assert duplicate.reason == "duplicate_delivered"
    assert len(factory.calls) == 1


@pytest.mark.asyncio
async def test_queue_cli_failure_retains_receipt_and_reconciles_without_resend(
    delivery: CodexQueueDelivery,
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
) -> None:
    """Sol correction 1eab7d17 C04: a non-zero CLI exit is NOT proof the
    enqueue never happened, so the receipt is RETAINED (not cleared).
    The next deliver reconciles from it -- zero new invokes -- and only
    the exact envelope's later visibility downstream closes it out,
    never a second ``codex queue`` invocation."""

    stored_channel(database)
    factory.returncodes["thr_stored"] = 1

    failed = await delivery.deliver("demo", wake_event(manifest_root))
    assert failed.delivered is False
    assert failed.reason == "queue_cli_failed"
    assert len(factory.calls) == 1
    row1 = database.execute(
        "SELECT state, claim_token, dispatch_key, attempts "
        "FROM wake_deliveries WHERE event_id = 'evt-1'"
    ).fetchone()
    assert row1["state"] == "pending"
    assert row1["claim_token"] is None
    dispatch_key = row1["dispatch_key"]
    assert dispatch_key is not None

    # The CLI would now succeed, but the receipt is retained: the next
    # deliver must reconcile from it rather than invoke a second time,
    # and the queue listing is still empty (not yet visible downstream).
    factory.returncodes.clear()
    still_pending = await delivery.deliver("demo", wake_event(manifest_root))

    assert still_pending.delivered is False
    assert still_pending.reason == "admission_pending"
    assert len(factory.calls) == 1  # zero new invokes
    row2 = database.execute(
        "SELECT state, dispatch_key, attempts "
        "FROM wake_deliveries WHERE event_id = 'evt-1'"
    ).fetchone()
    assert row2["state"] == "pending"
    assert row2["dispatch_key"] == dispatch_key
    assert row2["attempts"] == row1["attempts"] + 1

    # The exact envelope becomes visible downstream: reconciliation
    # admits it without ever resending.
    factory.rpc.listing["items"].append(
        {
            "id": "queued-late",
            "text": wake_event(manifest_root).render(1),
            "createdAt": "2026-08-28T00:00:05+00:00",
        }
    )
    redelivered = await delivery.deliver("demo", wake_event(manifest_root))

    assert redelivered.delivered is True
    assert redelivered.reason == "reconciled_admitted"
    assert len(factory.calls) == 1  # still exactly one invoke overall
    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "delivered"
    assert database.scalar(
        "SELECT dispatch_key FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == dispatch_key


@pytest.mark.asyncio
async def test_heartbeat_is_armed_from_registration_until_delivery(
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
) -> None:
    stored_channel(database)
    event = wake_event(manifest_root)
    merger = make_merger(database, lease_seconds=0.0)
    factory.rpc = FakeQueueRpc()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: factory.rpc,
    )

    merger.register_wake(
        "demo", event, manifest=snapshot_for(manifest_root, event)
    )
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.heartbeat_enabled is True
    assert merger.pending_heartbeat_wakes(
        "demo", manifest_root=manifest_root
    ) == [event]

    await delivery.deliver("demo", event)
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.heartbeat_enabled is False
    assert merger.pending_heartbeat_wakes(
        "demo", manifest_root=manifest_root
    ) == []


@pytest.mark.asyncio
async def test_heartbeat_revalidates_the_immutable_manifest(
    delivery: CodexQueueDelivery,
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
) -> None:
    stored_channel(database)
    event = wake_event(manifest_root)
    factory.returncodes["thr_stored"] = 1
    await delivery.deliver("demo", event)

    manifest_path = Path(event.manifest_path)
    os.chmod(manifest_path, 0o644)
    assert merger.pending_heartbeat_wakes(
        "demo", manifest_root=manifest_root
    ) == []
    os.chmod(manifest_path, 0o444)
    assert merger.pending_heartbeat_wakes(
        "demo", manifest_root=manifest_root
    ) == [event]

    with database.transaction() as connection:
        connection.execute(
            "UPDATE wake_deliveries SET candidate_sha = ? "
            "WHERE event_id = 'evt-1'",
            ("9" * 40,),
        )
    assert merger.pending_heartbeat_wakes(
        "demo", manifest_root=manifest_root
    ) == []


@pytest.mark.asyncio
async def test_fabricated_or_mutated_events_never_spawn_a_process(
    delivery: CodexQueueDelivery,
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
    tmp_path: Path,
) -> None:
    stored_channel(database)
    digest = manifest_digest_for(candidate_manifest())

    fabricated = WakeEvent(
        status="FABLE_READY",
        issue_id="ENG-9",
        candidate_sha=CANDIDATE,
        base_sha=BASE,
        manifest_path=str(manifest_root / "evt-9.json"),
        event_id="evt-9",
        manifest_digest=digest,
    )
    missing = await delivery.deliver("demo", fabricated)
    assert missing.delivered is False
    assert missing.reason == "manifest_invalid"

    outside_root = tmp_path / "outside"
    outside_root.mkdir()
    outside_event = wake_event(outside_root)
    outside = await delivery.deliver("demo", outside_event)
    assert outside.delivered is False
    assert outside.reason == "manifest_invalid"

    event = wake_event(manifest_root)
    manifest_path = Path(event.manifest_path)
    os.chmod(manifest_path, 0o644)
    manifest_path.unlink()
    write_manifest(
        manifest_root,
        CandidateManifest(
            manifest_version=MANIFEST_VERSION,
            event_id="evt-1",
            status="FABLE_READY",
            candidate_sha=CANDIDATE,
            base_sha=BASE,
            branch="feature/eng-9",
            linear_issues=("ENG-9",),
            changed_files=("evil.py",),
            verification=(("uv run pytest -q", "142 passed"),),
            blockers=(),
            created_at="2026-08-28T12:00:00+00:00",
        ),
        head_sha=CANDIDATE,
    )
    mutated = await delivery.deliver("demo", event)
    assert mutated.delivered is False
    assert mutated.reason == "manifest_invalid"

    assert factory.calls == []
    assert database.scalar("SELECT count(*) FROM wake_deliveries") == 0


@pytest.mark.asyncio
async def test_replacement_reopens_a_delivered_wake_for_redelivery(
    delivery: CodexQueueDelivery,
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
) -> None:
    stored_channel(database, thread_id="thr_old", generation=1)

    delivered = await delivery.deliver("demo", wake_event(manifest_root))
    assert delivered.delivered is True
    duplicate = await delivery.deliver("demo", wake_event(manifest_root))
    assert duplicate.reason == "duplicate_delivered"
    assert len(factory.calls) == 1

    merger.begin_replacement(
        "demo",
        expected_thread_id="thr_old",
        expected_generation=1,
        reason="thread lost",
    )
    merger.complete_replacement(
        "demo",
        expected_thread_id="thr_old",
        expected_generation=1,
        new_thread_id="thr_new",
    )
    _force_channel_ready(database, "demo", "thr_new", 2)

    redelivered = await delivery.deliver("demo", wake_event(manifest_root))

    assert redelivered.delivered is True
    assert redelivered.thread_id == "thr_new"
    assert redelivered.generation == 2
    assert factory.messages()[-1].endswith("generation=2")
    assert database.scalar(
        "SELECT generation FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == 2


@pytest.mark.asyncio
async def test_pending_wake_survives_restart_and_reconciles_without_resend(
    delivery: CodexQueueDelivery,
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
    tmp_path: Path,
) -> None:
    """Sol correction 1eab7d17 C04: the receipt a failed CLI invoke left
    behind survives a process restart intact. The reopened database
    reconciles from that receipt rather than resending -- zero new
    invokes while the listing is still empty -- and only the later-
    visible exact envelope closes it out."""

    stored_channel(database)
    factory.returncodes["thr_stored"] = 1
    await delivery.deliver("demo", wake_event(manifest_root))
    assert len(factory.calls) == 1
    attempts_before_restart = database.scalar(
        "SELECT attempts FROM wake_deliveries WHERE event_id = 'evt-1'"
    )

    restarted_db = Database.open(tmp_path / "state.db")
    try:
        restarted = make_merger(restarted_db)
        factory.returncodes.clear()
        redelivery = CodexQueueDelivery(
            channels=restarted,
            manifest_root=manifest_root,
            process_factory=factory,
            rpc_factory=lambda: factory.rpc,
        )

        still_pending = await redelivery.deliver("demo", wake_event(manifest_root))

        assert still_pending.delivered is False
        assert still_pending.reason == "admission_pending"
        assert len(factory.calls) == 1  # zero new invokes across the restart
        row = restarted_db.execute(
            "SELECT state, attempts FROM wake_deliveries WHERE event_id = 'evt-1'"
        ).fetchone()
        assert row["state"] == "pending"
        assert row["attempts"] == attempts_before_restart + 1

        # The exact envelope becomes visible downstream: reconciliation
        # admits it without ever resending.
        factory.rpc.listing["items"].append(
            {
                "id": "queued-late",
                "text": wake_event(manifest_root).render(1),
                "createdAt": "2026-08-28T00:00:05+00:00",
            }
        )
        result = await redelivery.deliver("demo", wake_event(manifest_root))

        assert result.delivered is True
        assert result.reason == "reconciled_admitted"
        assert len(factory.calls) == 1  # still exactly one invoke overall
        assert restarted_db.scalar(
            "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
        ) == "delivered"
    finally:
        restarted_db.close()


@pytest.mark.asyncio
async def test_success_for_one_event_keeps_fallback_for_another(
    delivery: CodexQueueDelivery,
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
    tmp_path: Path,
) -> None:
    stored_channel(database)
    blocked = wake_event(manifest_root)
    healthy = wake_event(
        manifest_root, event_id="evt-2", candidate_sha="5" * 40
    )

    factory.returncodes["thr_stored"] = 1
    assert (await delivery.deliver("demo", blocked)).delivered is False
    factory.returncodes.clear()

    assert (await delivery.deliver("demo", healthy)).delivered is True

    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.heartbeat_enabled is True
    # INFRA-221: the fallback is a delivery path too, so while the healthy
    # event holds the reviewer with an unsettled verdict the blocked wake
    # is NOT eligible to be woken — its durable pending row simply waits.
    assert merger.pending_heartbeat_wakes(
        "demo", manifest_root=manifest_root
    ) == []
    assert merger.complete_admitted_wake("demo", "evt-2") is False
    assert merger.release_delivered_wake(
        "demo", "evt-2", outcome="rejected"
    ) is True
    assert merger.pending_heartbeat_wakes(
        "demo", manifest_root=manifest_root
    ) == [blocked]

    restarted_db = Database.open(tmp_path / "state.db")
    try:
        restarted = make_merger(restarted_db)
        rechannel = restarted.read_channel("demo")
        assert rechannel is not None
        assert rechannel.heartbeat_enabled is True
        assert restarted.pending_heartbeat_wakes(
            "demo", manifest_root=manifest_root
        ) == [blocked]
    finally:
        restarted_db.close()


@pytest.mark.asyncio
async def test_concurrent_deliver_calls_invoke_exactly_once(
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
) -> None:
    stored_channel(database)
    event = wake_event(manifest_root)

    class SlowFactory(FakeQueueProcessFactory):
        async def __call__(self, *command: str, **kwargs: Any) -> FakeProcess:
            process = await super().__call__(*command, **kwargs)
            await asyncio.sleep(0.05)
            return process

    factory = SlowFactory()
    factory.rpc = FakeQueueRpc()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: factory.rpc,
    )

    first, second = await asyncio.gather(
        delivery.deliver("demo", event),
        delivery.deliver("demo", event),
    )

    outcomes = sorted([first.reason, second.reason])
    assert outcomes == ["delivered", "delivery_in_flight"]
    assert len(factory.calls) == 1
    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "delivered"


@pytest.mark.asyncio
async def test_unexpired_claim_returns_in_flight_without_invoking(
    delivery: CodexQueueDelivery,
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
) -> None:
    stored_channel(database)
    event = wake_event(manifest_root)
    registration = merger.register_wake(
        "demo", event, manifest=snapshot_for(manifest_root, event)
    )
    assert registration.claim_token is not None

    result = await delivery.deliver("demo", event)

    assert result.delivered is False
    assert result.reason == "delivery_in_flight"
    assert factory.calls == []


@pytest.mark.asyncio
async def test_stale_claim_token_cannot_complete(
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
    tmp_path: Path,
) -> None:
    stored_channel(database)
    event = wake_event(manifest_root)
    merger_a = make_merger(database, lease_seconds=0.0)
    stale = merger_a.register_wake(
        "demo", event, manifest=snapshot_for(manifest_root, event)
    )
    assert stale.claim_token is not None

    restarted_db = Database.open(tmp_path / "state.db")
    try:
        merger_b = make_merger(restarted_db, lease_seconds=0.0)
        factory.rpc = FakeQueueRpc()
        redelivery = CodexQueueDelivery(
            channels=merger_b,
            manifest_root=manifest_root,
            process_factory=factory,
            rpc_factory=lambda: factory.rpc,
        )
        recovered = await redelivery.deliver("demo", event)
        assert recovered.delivered is True

        assert merger_b.record_wake_delivery_success(
            "demo",
            thread_id="thr_stored",
            generation=1,
            event_id=event.event_id,
            claim_token=stale.claim_token,
        ) is False
    finally:
        restarted_db.close()


@pytest.mark.asyncio
async def test_identical_byte_replacement_still_delivers(
    delivery: CodexQueueDelivery,
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
) -> None:
    """INFRA-411: re-registering the SAME event after the manifest was
    republished byte-for-byte at a new inode -- what restoring or
    relocating the state directory does -- is not an ``event_conflict``.
    The bytes are the identity, so the retry delivers."""

    stored_channel(database)
    event = wake_event(manifest_root)
    factory.returncodes["thr_stored"] = 1
    await delivery.deliver("demo", event)
    factory.returncodes.clear()

    path = Path(event.manifest_path)
    raw = path.read_bytes()
    os.chmod(path, 0o644)
    path.unlink()
    path.write_bytes(raw)
    os.chmod(path, 0o444)

    result = await delivery.deliver("demo", event)

    # Exactly what re-delivering the UNTOUCHED manifest returns: the
    # event is registered and awaiting admission, retryable -- not the
    # terminal ``event_conflict`` a stat comparison used to produce.
    assert result.reason == "admission_pending"
    assert merger.pending_heartbeat_wakes(
        "demo", manifest_root=manifest_root
    ) != []


@pytest.mark.asyncio
async def test_timeout_kills_the_entire_owned_process_group(
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
    tmp_path: Path,
) -> None:
    stored_channel(database)
    marker = tmp_path / "late-delivery.txt"
    pid_file = tmp_path / "queue-child.pid"
    script = tmp_path / "fake_codex.py"
    write_group_script(
        script, marker, pid_file, parent_ignores_term=False
    )

    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=script_factory(script),
        timeout=0.3,
        termination_timeout=0.2,
        # INFRA-303 Gap 2: a stand-in connection so the queue-path invoke
        # below is even attempted -- the process-group kill behavior this
        # test exercises lives entirely inside that invoke.
        rpc_factory=lambda: NullRpc(),
    )

    result = await delivery.deliver("demo", wake_event(manifest_root))

    assert result.delivered is False
    child_pid = await read_pid(pid_file)
    await asyncio.sleep(1.2)
    assert not marker.exists()
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)


@pytest.mark.asyncio
async def test_cancellation_kills_the_group_and_propagates(
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
    tmp_path: Path,
) -> None:
    stored_channel(database)
    marker = tmp_path / "late-delivery.txt"
    pid_file = tmp_path / "queue-child.pid"
    script = tmp_path / "fake_codex.py"
    write_group_script(script, marker, pid_file, parent_ignores_term=True)

    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=script_factory(script),
        timeout=30.0,
        termination_timeout=0.2,
        rpc_factory=lambda: NullRpc(),
    )

    task = asyncio.create_task(
        delivery.deliver("demo", wake_event(manifest_root))
    )
    child_pid = await read_pid(pid_file)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    await asyncio.sleep(1.2)
    assert not marker.exists()
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)


def write_group_script(
    script: Path, marker: Path, pid_file: Path, *, parent_ignores_term: bool
) -> None:
    """Write a stand-in codex binary whose descendant ignores SIGTERM."""

    child_code = (
        "import signal, time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        f'time.sleep(1.0); open("{marker}", "a").write("child-late")'
    )
    parent_signal = (
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        if parent_ignores_term
        else ""
    )
    script.write_text(
        "import signal, subprocess, sys, time\n"
        + parent_signal
        + f"child = subprocess.Popen([sys.executable, '-c', '''{child_code}'''])\n"
        f"open('{pid_file}', 'w').write(str(child.pid))\n"
        "time.sleep(1.0)\n"
        f"open('{marker}', 'a').write('parent-late')\n",
        encoding="utf-8",
    )


def script_factory(script: Path) -> Any:
    async def real_factory(
        *command: str, **kwargs: Any
    ) -> asyncio.subprocess.Process:
        return await asyncio.create_subprocess_exec(
            sys.executable, str(script), *command[1:], **kwargs
        )

    return real_factory


async def read_pid(pid_file: Path) -> int:
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if pid_file.exists():
            text = pid_file.read_text(encoding="utf-8")
            if text.strip():
                return int(text)
        await asyncio.sleep(0.02)
    raise AssertionError("stand-in codex child pid was never written")


@pytest.mark.asyncio
async def test_a_second_candidate_is_queued_until_the_first_settles(
    delivery: CodexQueueDelivery,
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
) -> None:
    # INFRA-221: exactly ONE candidate is active at the primary Sol
    # Merger. The second candidate is durably registered but stays
    # 'pending' -- queued, never rendered into the thread -- until the
    # first candidate's verdict settles and frees the reviewer.
    stored_channel(database)
    first = wake_event(manifest_root)
    second = wake_event(manifest_root, event_id="evt-2", candidate_sha="5" * 40)

    assert (await delivery.deliver("demo", first)).delivered is True
    queued = await delivery.deliver("demo", second)

    assert (queued.delivered, queued.reason) == (False, CANDIDATE_QUEUED)
    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-2'"
    ) == "pending"
    assert database.scalar(
        "SELECT thread_id FROM wake_deliveries WHERE event_id = 'evt-2'"
    ) is None
    # Exactly one invoke: nothing was rendered into the thread for evt-2.
    assert factory.messages() == [first.render(1)]
    assert merger.next_releasable_candidate("demo") is None

    # The first verdict settles; only now is the queued candidate
    # releasable, and the ordinary wake path delivers it exactly once.
    assert merger.release_delivered_wake(
        "demo", "evt-1", outcome="rejected"
    ) is True
    assert merger.next_releasable_candidate("demo") == second
    assert (await delivery.deliver("demo", second)).delivered is True
    assert factory.messages() == [first.render(1), second.render(1)]
    assert merger.next_releasable_candidate("demo") is None


@pytest.mark.asyncio
async def test_deliver_reports_project_paused_reason_and_writes_nothing(
    delivery: CodexQueueDelivery,
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
) -> None:
    # INFRA-342 (Sol correction 22cc6aa7): a durable ``project_pauses``
    # row refuses the claim inside ``CodexMerger.register_wake`` itself
    # -- ``CodexQueueDelivery.deliver`` maps that outcome to
    # ``reason="project_paused"``, exactly how ``system_held`` is
    # mapped, with nothing rendered and the row left durably pending.
    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.project_pauses import ProjectPauses

    stored_channel(database)
    ProjectPauses(database, events=EventStore(database)).pause(
        "demo", reason="operator hold", actor="operator"
    )
    event = wake_event(manifest_root)

    result = await delivery.deliver("demo", event)

    assert result.delivered is False
    assert result.reason == "project_paused"
    assert factory.messages() == []
    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "pending"
    assert database.scalar(
        "SELECT claim_token FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) is None

    # Once resumed, the same pending wake delivers exactly once.
    ProjectPauses(database, events=EventStore(database)).resume(
        "demo", actor="operator"
    )
    resumed = await delivery.deliver("demo", event)
    assert resumed.delivered is True
    assert factory.messages() == [event.render(1)]


def delivered_event_ids(database: Database) -> list[str]:
    rows = database.execute(
        "SELECT event_id FROM wake_deliveries WHERE state = 'delivered' "
        "ORDER BY event_id"
    ).fetchall()
    return [str(row["event_id"]) for row in rows]


@pytest.mark.asyncio
async def test_a_late_success_from_an_expired_claim_cannot_deliver(
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
) -> None:
    # Sol correction 370eb20c: treating an expired claim as an abandoned
    # delivery is what stops a crashed deliverer wedging the queue, but
    # the abandoned claimant must not keep a usable token. Once another
    # candidate has been released, a LATE success reported for the
    # expired claim is refused, and EXACTLY ONE candidate is delivered.
    clock = MovingClock()
    stored_channel(database)
    first = wake_event(manifest_root)
    second = wake_event(manifest_root, event_id="evt-2", candidate_sha="5" * 40)
    merger = make_merger(database, lease_seconds=300.0, now=clock)
    factory.rpc = FakeQueueRpc()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: factory.rpc,
    )

    abandoned = merger.register_wake(
        "demo", first, manifest=snapshot_for(manifest_root, first)
    )
    assert abandoned.claim_token is not None
    clock.advance(301.0)
    # Sol C02: the fake CLI's stamped admission moment must stay after
    # the (now-advanced) merger clock at dispatch, or the queue-receipt
    # scan reads it as an earlier attempt's item.
    factory.QUEUED_ITEM_CREATED_AT = (clock() + timedelta(seconds=5)).isoformat()

    # The lease has lapsed, so the second candidate is released -- and
    # releasing it invalidates the first claim in the same transaction.
    assert (await delivery.deliver("demo", second)).delivered is True
    assert database.scalar(
        "SELECT claim_token FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) is None

    assert merger.record_wake_delivery_success(
        "demo",
        thread_id="thr_stored",
        generation=1,
        event_id=first.event_id,
        claim_token=abandoned.claim_token,
        candidate_sha=first.candidate_sha,
    ) is False

    assert delivered_event_ids(database) == ["evt-2"]
    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "pending"
    # The refusal rewrote no channel evidence and rendered nothing.
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.last_delivered_event_id == "evt-2"
    assert factory.messages() == [second.render(1)]
    # The abandoned candidate is queued, not lost: it is releasable again
    # as soon as the delivered candidate's verdict settles.
    assert merger.next_releasable_candidate("demo") is None
    assert merger.release_delivered_wake(
        "demo", "evt-2", outcome="rejected"
    ) is True
    assert merger.next_releasable_candidate("demo") == first


@pytest.mark.asyncio
async def test_restart_after_expiry_keeps_exactly_one_delivered_candidate(
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
    tmp_path: Path,
) -> None:
    # Sol correction 370eb20c: a restart after the lease lapses recovers
    # the abandoned candidate (the queue never wedges) and still admits
    # only ONE candidate to the reviewer -- and the pre-restart token is
    # dead, so its late success cannot deliver a second.
    clock = MovingClock()
    stored_channel(database)
    first = wake_event(manifest_root)
    second = wake_event(manifest_root, event_id="evt-2", candidate_sha="5" * 40)
    merger_a = make_merger(database, lease_seconds=300.0, now=clock)
    abandoned = merger_a.register_wake(
        "demo", first, manifest=snapshot_for(manifest_root, first)
    )
    assert abandoned.claim_token is not None
    clock.advance(301.0)

    restarted_db = Database.open(tmp_path / "state.db")
    try:
        merger_b = make_merger(restarted_db, lease_seconds=300.0, now=clock)
        factory.rpc = FakeQueueRpc()
        # Sol C02: keep the fake CLI's stamped admission moment after the
        # advanced merger clock at dispatch.
        factory.QUEUED_ITEM_CREATED_AT = (clock() + timedelta(seconds=5)).isoformat()
        redelivery = CodexQueueDelivery(
            channels=merger_b,
            manifest_root=manifest_root,
            process_factory=factory,
            rpc_factory=lambda: factory.rpc,
        )

        # Not wedged: the abandoned candidate is releasable after restart.
        assert merger_b.next_releasable_candidate("demo") == first
        assert (await redelivery.deliver("demo", first)).delivered is True

        # Still exactly one candidate at the reviewer.
        queued = await redelivery.deliver("demo", second)
        assert (queued.delivered, queued.reason) == (False, CANDIDATE_QUEUED)

        # The claim abandoned before the restart can never complete.
        assert merger_b.record_wake_delivery_success(
            "demo",
            thread_id="thr_stored",
            generation=1,
            event_id=first.event_id,
            claim_token=abandoned.claim_token,
            candidate_sha=first.candidate_sha,
        ) is False

        assert delivered_event_ids(restarted_db) == ["evt-1"]
        assert restarted_db.scalar(
            "SELECT state FROM wake_deliveries WHERE event_id = 'evt-2'"
        ) == "pending"
        assert factory.messages() == [first.render(1)]
    finally:
        restarted_db.close()


@pytest.mark.asyncio
async def test_a_lapsed_claim_alone_cannot_record_a_delivery_success(
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
) -> None:
    # Sol correction 370eb20c, second half: the success path fails closed
    # on the claim's own expiry, before any other candidate is released.
    # State and token still match here -- only the lapsed lease refuses.
    clock = MovingClock()
    stored_channel(database)
    event = wake_event(manifest_root)
    merger = make_merger(database, lease_seconds=300.0, now=clock)

    registration = merger.register_wake(
        "demo", event, manifest=snapshot_for(manifest_root, event)
    )
    assert registration.claim_token is not None
    clock.advance(301.0)

    assert merger.record_wake_delivery_success(
        "demo",
        thread_id="thr_stored",
        generation=1,
        event_id=event.event_id,
        claim_token=registration.claim_token,
        candidate_sha=event.candidate_sha,
    ) is False

    assert delivered_event_ids(database) == []
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.last_delivered_event_id is None
    # Still not wedged: the abandoned candidate is redelivered whole.
    factory.rpc = FakeQueueRpc()
    # Sol C02: keep the fake CLI's stamped admission moment after the
    # advanced merger clock at dispatch.
    factory.QUEUED_ITEM_CREATED_AT = (clock() + timedelta(seconds=5)).isoformat()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: factory.rpc,
    )
    assert (await delivery.deliver("demo", event)).delivered is True
    assert delivered_event_ids(database) == ["evt-1"]


# ---------------------------------------------------------------------------
# INFRA-223: the queued turn on the idle pinned thread must actually start
# ---------------------------------------------------------------------------


class FakeQueueRpc:
    """One short-lived App Server connection, recorded end to end."""

    def __init__(
        self,
        listing: dict[str, Any] | None = None,
        *,
        fail_on: str | None = None,
    ) -> None:
        self.listing = listing if listing is not None else {"items": []}
        # Well-formed, empty history by default: a probe that must prove
        # absence sees a COMPLETE (empty) turn list, never a missing shape.
        self.turns: dict[str, Any] = {"data": []}
        self.items: dict[str, Any] = {"data": []}
        self.fail_on = fail_on
        self.started = False
        self.closed = 0
        self.requests: list[tuple[str, dict[str, Any] | None]] = []

    async def start(self) -> None:
        if self.fail_on == "start":
            raise RuntimeError("codex app-server unavailable")
        self.started = True

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        self.requests.append((method, params))
        if self.fail_on == method:
            raise RuntimeError(f"{method} is not supported")
        if method == "thread/queue/list":
            return self.listing
        if method == "thread/turns/list":
            return self.turns
        if method == "thread/items/list":
            return self.items
        return {}

    async def close(self) -> None:
        self.closed += 1

    def methods(self) -> list[str]:
        return [method for method, _ in self.requests]


class _RecordingJournal:
    """Records every ``wake_admission.*`` event :meth:`CodexQueueDelivery
    ._emit` reports (INFRA-301), for whole-transition audit assertions."""

    def __init__(self) -> None:
        self.events: list[tuple[str, str, str, dict[str, Any]]] = []

    def __call__(
        self,
        project_key: str,
        event_type: str,
        correlation_id: str,
        payload: dict[str, Any],
    ) -> None:
        self.events.append((project_key, event_type, correlation_id, payload))

    def kinds(self) -> list[str]:
        return [event_type for _, event_type, _, _ in self.events]


def starting_delivery(
    merger: CodexMerger, manifest_root: Path, factory: Any, rpc: FakeQueueRpc
) -> CodexQueueDelivery:
    return CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: rpc,
    )


@pytest.mark.asyncio
async def test_a_queued_head_carrying_this_event_is_started_then_released(
    merger: CodexMerger,
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
) -> None:
    """The observed blocker, closed: `codex queue` persisted the envelope
    for the idle pinned thread but never started the turn. After a
    successful delivery the exact queued head is listed, its primary Sol
    policy reapplied via `thread/resume`, then started, and the
    connection is dropped immediately."""

    stored_channel(database)
    event = wake_event(manifest_root)
    rpc = FakeQueueRpc(
        {
            "items": [
                {
                    "id": "qi-1",
                    "text": event.render(1),
                    "createdAt": POST_DISPATCH_CREATED_AT,
                }
            ]
        }
    )
    delivery = starting_delivery(merger, manifest_root, factory, rpc)

    result = await delivery.deliver("demo", event)

    assert result.delivered is True
    # INFRA-303 Gap 2: activity is checked first (``thread/turns/list``),
    # then the freshly-invoked enqueue is proven from the queue listing
    # BEFORE the delivery is ever recorded, and only THEN is the bounded
    # start's own (separate) queue listing read.
    assert rpc.methods() == [
        "thread/turns/list",
        "thread/queue/list",
        "thread/queue/list",
        "thread/resume",
        "thread/queue/start",
    ]
    assert rpc.requests[1][1] == {"threadId": "thr_stored"}
    assert rpc.requests[2][1] == {"threadId": "thr_stored"}
    assert rpc.requests[3][1] == {
        "threadId": "thr_stored",
        "sandbox": SANDBOX_MODE,
        "approvalPolicy": "never",
        "config": session_guard_config(),
    }
    assert rpc.requests[4][1] == {
        "threadId": "thr_stored",
        "queueItemId": "qi-1",
    }
    # Never left attached to an idle Sol -- one connection per bounded
    # call (activity, admission probe, bounded start).
    assert rpc.closed == 3
    assert delivered_event_ids(database) == ["evt-1"]
    assert result.policy_applied is True
    assert result.policy_sandbox == SANDBOX_MODE
    assert result.policy_reason == "started"
    admission = database.execute(
        "SELECT admission_kind, admission_proof_json FROM wake_deliveries "
        "WHERE event_id = 'evt-1'"
    ).fetchone()
    assert admission["admission_kind"] == "queue_receipt"
    proof = AdmissionProof.from_json(admission["admission_proof_json"])
    assert proof.queue_item_id == "qi-1"
    assert proof.thread_id == "thr_stored" and proof.generation == 1
    assert proof.candidate_sha == CANDIDATE and proof.issue_id == "ENG-9"


@pytest.mark.asyncio
async def test_an_existing_delivered_wake_retries_only_the_bounded_start(
    merger: CodexMerger,
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
) -> None:
    stored_channel(database)
    event = wake_event(manifest_root)
    factory.rpc = FakeQueueRpc()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: factory.rpc,
    )
    assert (await delivery.deliver("demo", event)).delivered

    rpc = FakeQueueRpc(
        {
            "items": [
                {
                    "id": "qi-1",
                    "text": event.render(1),
                    "createdAt": POST_DISPATCH_CREATED_AT,
                }
            ]
        }
    )
    delivery = starting_delivery(merger, manifest_root, factory, rpc)
    result = await delivery.deliver("demo", event)
    assert len(factory.calls) == 1
    # Sol C03: a duplicate retry of an already-admitted wake goes through
    # the same active/stale/idle classification as a fresh dispatch
    # before the bounded start (``thread/turns/list`` first).
    assert rpc.methods() == [
        "thread/turns/list",
        "thread/queue/list",
        "thread/resume",
        "thread/queue/start",
    ]
    assert result.policy_applied is True


@pytest.mark.asyncio
async def test_a_head_that_is_not_this_candidates_is_never_started(
    merger: CodexMerger,
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
) -> None:
    """Identity comes only from what is already durable: the wake's own
    event id inside the rendered envelope. A head that does not carry it
    is someone else's turn and is left exactly where it is."""

    stored_channel(database)
    event = wake_event(manifest_root)
    other = wake_event(manifest_root, event_id="evt-9", candidate_sha="5" * 40)
    rpc = FakeQueueRpc(
        {"items": [{"id": "qi-other", "text": other.render(1)}]}
    )
    # INFRA-303 Gap 2: the CLI's own successful invoke is what actually
    # lands THIS wake's own item -- linking the factory to the same rpc
    # lets the admission-proof scan below prove it landed BEHIND the
    # other candidate's still-unstarted head.
    factory.rpc = rpc
    delivery = starting_delivery(merger, manifest_root, factory, rpc)

    result = await delivery.deliver("demo", event)

    assert result.delivered is True
    assert result.started is False
    assert rpc.methods() == [
        "thread/turns/list",
        "thread/queue/list",
        "thread/queue/list",
    ]
    assert rpc.closed == 3
    assert delivered_event_ids(database) == ["evt-1"]


@pytest.mark.asyncio
async def test_an_unavailable_queue_surface_leaves_the_wake_pending_and_raises_nothing(
    merger: CodexMerger,
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
) -> None:
    """INFRA-303 Gap 2: a Codex without ``thread/queue/list``, and a
    connection that will not open at all, can no longer be papered over
    as "delivered anyway" -- an admission that cannot be proven must
    never be claimed. Both fail closed, silently: the claim is released,
    the dispatch receipt is kept, and the CLI is never invoked twice on
    a guess."""

    stored_channel(database)
    event = wake_event(manifest_root)
    refusing = FakeQueueRpc(fail_on="thread/queue/list")
    delivery = starting_delivery(merger, manifest_root, factory, refusing)

    result = await delivery.deliver("demo", event)

    assert result.delivered is False
    assert result.reason == "admission_unproven"
    assert refusing.methods() == ["thread/turns/list", "thread/queue/list"]
    assert len(factory.calls) == 1  # the CLI enqueue itself succeeded
    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "pending"
    assert database.scalar(
        "SELECT dispatch_key FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) is not None

    unreachable = FakeQueueRpc(fail_on="start")
    retry = starting_delivery(merger, manifest_root, factory, unreachable)

    again = await retry.deliver("demo", event)

    # The kept receipt is reconciled first: a connection that will not
    # open at all is unverifiable, never absence, so nothing is
    # re-invoked and the claim is simply released once more.
    assert again.delivered is False
    assert again.reason == "admission_uncertain"
    assert unreachable.requests == []
    assert len(factory.calls) == 1


@pytest.mark.asyncio
async def test_bounded_queue_start_reapplies_the_primary_sol_policy(
    merger: CodexMerger,
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
) -> None:
    """INFRA-227 recurrence: Hermes queued and started the exact visible
    Sol task, but the recovered turn still ran under a stale read-only/
    network-restricted sandbox. The bounded start must reapply the
    primary Sol task's required write/network/no-prompt policy via
    `thread/resume` on the same short-lived connection, in order,
    before `thread/queue/start` -- and disconnect afterwards exactly as
    before."""

    stored_channel(database)
    event = wake_event(manifest_root)
    rpc = FakeQueueRpc(
        {
            "items": [
                {
                    "id": "qi-1",
                    "text": event.render(1),
                    "createdAt": POST_DISPATCH_CREATED_AT,
                }
            ]
        }
    )
    delivery = starting_delivery(merger, manifest_root, factory, rpc)

    result = await delivery.deliver("demo", event)

    assert result.delivered is True
    assert rpc.methods() == [
        "thread/turns/list",
        "thread/queue/list",
        "thread/queue/list",
        "thread/resume",
        "thread/queue/start",
    ]
    assert rpc.requests[3] == (
        "thread/resume",
        {
            "threadId": "thr_stored",
            "sandbox": SANDBOX_MODE,
            "approvalPolicy": "never",
            "config": session_guard_config(),
        },
    )
    assert rpc.requests[4] == (
        "thread/queue/start",
        {"threadId": "thr_stored", "queueItemId": "qi-1"},
    )
    assert rpc.closed == 3
    assert result.policy_applied is True
    assert result.policy_sandbox == SANDBOX_MODE


@pytest.mark.asyncio
async def test_queue_start_is_skipped_when_policy_resume_fails(
    merger: CodexMerger,
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
) -> None:
    """A refused `thread/resume` means the primary Sol policy could not
    be reapplied, so the queued turn must fail closed: no
    `thread/queue/start` is ever sent, the delivery itself still
    succeeds (the envelope is durably queued), and the outcome names the
    resume failure so the re-run boundary can see it did not start under
    policy."""

    stored_channel(database)
    event = wake_event(manifest_root)
    rpc = FakeQueueRpc(
        {
            "items": [
                {
                    "id": "qi-1",
                    "text": event.render(1),
                    "createdAt": POST_DISPATCH_CREATED_AT,
                }
            ]
        },
        fail_on="thread/resume",
    )
    delivery = starting_delivery(merger, manifest_root, factory, rpc)

    result = await delivery.deliver("demo", event)

    assert result.delivered is True
    assert rpc.methods() == [
        "thread/turns/list",
        "thread/queue/list",
        "thread/queue/list",
        "thread/resume",
    ]
    assert rpc.closed == 3
    assert result.policy_applied is False
    assert result.policy_reason is not None
    assert "policy_resume_failed" in result.policy_reason
    assert delivered_event_ids(database) == ["evt-1"]


def _lane_cwd_missing(project_key: str, event: WakeEvent) -> str | None:
    return None


def _lane_cwd_raises(project_key: str, event: WakeEvent) -> str | None:
    raise RuntimeError("boom")


class _OwnerStart:
    def __init__(self, started: bool, *, active: bool | None = None) -> None:
        self._started = started
        # INFRA-301: the owner-routed activity snapshot
        # (``OwnerTurnStarter.thread_activity``) this double reports --
        # ``None`` (the default) matches every double that never wires
        # it, so ``_classify_thread_state`` sees no owner-activity
        # evidence and fails closed toward "active" exactly as before.
        self._active = active
        self.calls: list[tuple[str, str, str | None]] = []
        self.activity_calls: list[str] = []

    async def start(self, thread_id: str, message: str, *, cwd: str | None = None):
        from hermes_orchestrator.codex_desktop_ipc import OwnerStartOutcome

        self.calls.append((thread_id, message, cwd))
        return OwnerStartOutcome(
            started=self._started,
            owner_client_id="owner-1" if self._started else None,
            reason="owner_started" if self._started else "owner_not_found: none",
        )

    async def thread_activity(self, thread_id: str):
        from hermes_orchestrator.codex_desktop_ipc import ThreadActivity

        self.activity_calls.append(thread_id)
        return ThreadActivity(owner_client_id="owner-1", active=self._active)


#: Post-dispatch admission moment (Sol C02) used throughout this file for
#: synthesized queue/turn items: strictly after ``make_merger``'s default
#: dispatch clock (2026-08-28T00:00:00+00:00).
POST_DISPATCH_CREATED_AT = "2026-08-28T00:00:05+00:00"


def _admitted_turn_rpc(
    event: WakeEvent,
    generation: int,
    *,
    turn_id: str = "turn-1",
    item_id: str = "item-1",
    created_at: str = POST_DISPATCH_CREATED_AT,
) -> FakeQueueRpc:
    """An idle thread (newest turn ``completed``, never ``inProgress``,
    so the activity check reads it as idle) whose turn history already
    carries the wake's own envelope as a ``userMessage`` -- the
    downstream evidence the bounded owner-start admission probe
    (INFRA-303 Gap 2 item 6) is looking for. The item carries its own
    post-dispatch ``createdAt`` (Sol C02) so the admission verdict is
    "admitted" on the item's own stamp, never a fallback to the turn's."""

    rpc = FakeQueueRpc({"items": []})
    rpc.turns = {"data": [{"id": turn_id, "status": "completed"}]}
    message = {
        "type": "userMessage",
        "text": event.render(generation),
        "id": item_id,
        "createdAt": created_at,
    }
    rpc.items = {"data": [{"item": message, "createdAt": created_at}]}
    return rpc


async def _instant_sleep(seconds: float) -> None:
    """A ``sleep`` double that never actually waits -- keeps the bounded
    admission probe's tests fast regardless of ``admission_wait_seconds``."""


@pytest.mark.asyncio
async def test_owner_routed_start_delivers_without_codex_queue_or_stdio(
    merger: CodexMerger,
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
) -> None:
    # INFRA-223: with the desktop owner adapter present, the envelope is
    # delivered as a turn the OWNING window starts -- no `codex queue`
    # process, no stdio helper. INFRA-303 Gap 2: ``started`` alone is no
    # longer proof -- the result also proves the bounded admission probe
    # found the input inside the exact dispatched thread.
    stored_channel(database)
    owner = _OwnerStart(started=True)
    event = wake_event(manifest_root)
    rpc = _admitted_turn_rpc(event, 1)
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        owner_start=owner,
        cwd_for_project=lambda project_key: "/repo/demo",
        rpc_factory=lambda: rpc,
        sleep=_instant_sleep,
    )

    result = await delivery.deliver("demo", event)

    assert (result.delivered, result.started, result.reason) == (
        True,
        True,
        "owner_started",
    )
    assert factory.calls == []
    assert owner.calls == [("thr_stored", event.render(1), "/repo/demo")]
    assert delivery.owner_endpoint_available is True
    row = database.execute(
        "SELECT state, admission_kind, admission_proof_json, dispatch_key "
        "FROM wake_deliveries WHERE event_id = ?",
        (event.event_id,),
    ).fetchone()
    assert row["state"] == "delivered"
    assert row["admission_kind"] == "turn_item"
    proof = AdmissionProof.from_json(row["admission_proof_json"])
    assert proof.turn_id == "turn-1"
    assert proof.item_id == "item-1"
    assert proof.thread_id == "thr_stored" and proof.generation == 1
    assert proof.dispatch_key == row["dispatch_key"]


@pytest.mark.asyncio
async def test_owner_routed_start_failure_keeps_the_wake_actionable(
    merger: CodexMerger,
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
) -> None:
    # INFRA-303 Gap 2: an owner refusal that leaves nothing downstream
    # (the bounded probe's whole window finds no admitted item) is the
    # one case that still keeps the wake pending -- the CLI is never
    # invoked either, and the claim is released for the next tick.
    stored_channel(database)
    rpc = FakeQueueRpc({"items": []})  # never carries the envelope
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        owner_start=_OwnerStart(started=False),
        rpc_factory=lambda: rpc,
        admission_wait_seconds=2.0,
        admission_poll_seconds=1.0,
        sleep=_instant_sleep,
    )
    event = wake_event(manifest_root)

    result = await delivery.deliver("demo", event)

    assert (result.delivered, result.started) == (False, False)
    assert result.reason == "admission_unproven"
    assert result.policy_reason is not None
    assert result.policy_reason.startswith("owner_not_found")
    assert factory.calls == []
    row = database.execute(
        "SELECT state, claim_token, dispatch_key FROM wake_deliveries "
        "WHERE event_id = ?",
        (event.event_id,),
    ).fetchone()
    assert row["state"] == "pending"
    assert row["claim_token"] is None
    assert row["dispatch_key"] is not None  # kept for the next reconciliation


@pytest.mark.asyncio
async def test_owner_start_uses_the_exact_sol_owned_lane_cwd(
    merger: CodexMerger,
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
) -> None:
    # INFRA-223: when the Sol-owned lane resolver names an exact lease
    # path, the owner-routed turn is rooted there instead of the
    # generic project checkout ``cwd_for_project`` would have produced.
    stored_channel(database)
    owner = _OwnerStart(started=True)
    event = wake_event(manifest_root)
    rpc = _admitted_turn_rpc(event, 1)
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        owner_start=owner,
        cwd_for_project=lambda project_key: "/repo/demo",
        cwd_for_event=lambda project_key, event: "/lanes/INFRA-9",
        rpc_factory=lambda: rpc,
        sleep=_instant_sleep,
    )

    result = await delivery.deliver("demo", event)

    assert result.delivered is True
    assert owner.calls == [("thr_stored", event.render(1), "/lanes/INFRA-9")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cwd_for_event",
    [_lane_cwd_missing, _lane_cwd_raises],
    ids=["no_exact_lease", "resolver_raises"],
)
async def test_owner_start_falls_back_to_project_checkout_without_an_exact_sol_lease(
    cwd_for_event: Callable[[str, WakeEvent], str | None],
    merger: CodexMerger,
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
) -> None:
    # INFRA-223: no exact lease (``None``) and a resolver failure
    # (raises) must both fall back to the project checkout byte-for-byte
    # -- neither one may block or corrupt the owner-routed start.
    stored_channel(database)
    owner = _OwnerStart(started=True)
    event = wake_event(manifest_root)
    rpc = _admitted_turn_rpc(event, 1)
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        owner_start=owner,
        cwd_for_project=lambda project_key: "/repo/demo",
        cwd_for_event=cwd_for_event,
        rpc_factory=lambda: rpc,
        sleep=_instant_sleep,
    )

    result = await delivery.deliver("demo", event)

    assert result.delivered is True
    assert owner.calls == [("thr_stored", event.render(1), "/repo/demo")]


def _insert_worktree_lease(
    database: Database,
    *,
    lease_id: str,
    project_key: str,
    issue_id: str,
    path: Path,
    state: str = "active",
    writer_role: str = "sol",
    submitted_candidate_sha: str | None,
    acquired_at: str,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO worktree_leases("
            "lease_id, project_key, issue_id, repo_path, path, branch, "
            "remote, state, writer_role, submitted_candidate_sha, "
            "acquired_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                lease_id,
                project_key,
                issue_id,
                str(path),
                str(path),
                "feature/eng-9",
                "origin",
                state,
                writer_role,
                submitted_candidate_sha,
                acquired_at,
                acquired_at,
            ),
        )


def test_sol_owned_lane_cwd_resolves_only_an_exact_active_sol_lease(
    database: Database,
    manifest_root: Path,
    tmp_path: Path,
) -> None:
    event = wake_event(manifest_root)

    exact = tmp_path / "exact"
    exact.mkdir()
    _insert_worktree_lease(
        database,
        lease_id="lease-exact",
        project_key="exact",
        issue_id=event.issue_id,
        path=exact,
        submitted_candidate_sha=event.candidate_sha,
        acquired_at="2026-08-28T00:00:00+00:00",
    )
    assert sol_owned_lane_cwd(database, "exact", event) == str(exact)

    fable_writer = tmp_path / "fable-writer"
    fable_writer.mkdir()
    _insert_worktree_lease(
        database,
        lease_id="lease-fable",
        project_key="fable-writer",
        issue_id=event.issue_id,
        path=fable_writer,
        writer_role="fable",
        submitted_candidate_sha=event.candidate_sha,
        acquired_at="2026-08-28T00:00:00+00:00",
    )
    assert sol_owned_lane_cwd(database, "fable-writer", event) is None

    other_candidate = tmp_path / "other-candidate"
    other_candidate.mkdir()
    _insert_worktree_lease(
        database,
        lease_id="lease-other-candidate",
        project_key="other-candidate",
        issue_id=event.issue_id,
        path=other_candidate,
        submitted_candidate_sha="9" * 40,
        acquired_at="2026-08-28T00:00:00+00:00",
    )
    assert sol_owned_lane_cwd(database, "other-candidate", event) is None

    reclaimed = tmp_path / "reclaimed"
    reclaimed.mkdir()
    _insert_worktree_lease(
        database,
        lease_id="lease-reclaimed",
        project_key="reclaimed",
        issue_id=event.issue_id,
        path=reclaimed,
        state="reclaimed",
        submitted_candidate_sha=event.candidate_sha,
        acquired_at="2026-08-28T00:00:00+00:00",
    )
    assert sol_owned_lane_cwd(database, "reclaimed", event) is None

    # Sol correction 96dc1b19: a checkpointed lease is live for writer
    # transfer, so it must resolve; a reclaiming one must not.
    for state, expected in (("checkpointed", True), ("reclaiming", False)):
        lane = tmp_path / state
        lane.mkdir()
        _insert_worktree_lease(
            database,
            lease_id=f"lease-{state}",
            project_key=state,
            issue_id=event.issue_id,
            path=lane,
            state=state,
            submitted_candidate_sha=event.candidate_sha,
            acquired_at="2026-08-28T00:00:00+00:00",
        )
        resolved = sol_owned_lane_cwd(database, state, event)
        assert resolved == (str(lane) if expected else None)

    missing = tmp_path / "missing"
    _insert_worktree_lease(
        database,
        lease_id="lease-missing",
        project_key="missing",
        issue_id=event.issue_id,
        path=missing,
        submitted_candidate_sha=event.candidate_sha,
        acquired_at="2026-08-28T00:00:00+00:00",
    )
    assert sol_owned_lane_cwd(database, "missing", event) is None

    older = tmp_path / "older"
    older.mkdir()
    newer = tmp_path / "newer"
    newer.mkdir()
    _insert_worktree_lease(
        database,
        lease_id="lease-newest-older",
        project_key="newest",
        issue_id=event.issue_id,
        path=older,
        submitted_candidate_sha=event.candidate_sha,
        acquired_at="2026-08-28T00:00:00+00:00",
    )
    _insert_worktree_lease(
        database,
        lease_id="lease-newest-newer",
        project_key="newest",
        issue_id=event.issue_id,
        path=newer,
        submitted_candidate_sha=event.candidate_sha,
        acquired_at="2026-08-28T01:00:00+00:00",
    )
    assert sol_owned_lane_cwd(database, "newest", event) == str(newer)


# -- deliver_ci_repair (INFRA-249 Part A, deliverable A3) ------------------


def _ci_packet(
    *,
    required_correction: str = "fix the failing job",
    evidence: str = "merge deadbeef: circleci failed",
) -> CorrectionPacket:
    return CorrectionPacket(
        severity="Critical",
        repository="j-paterson/demo",
        branch="feature/eng-9",
        pr_number=42,
        reviewed_sha="1" * 40,
        evidence=evidence,
        acceptance_criterion="CircleCI workflows succeed on the integration branch",
        required_correction=required_correction,
        required_tests=("CircleCI: re-run the failed workflow to success",),
    )


def _seed_failed_merge_for_repair(
    database: Database,
    *,
    merge_sha: str,
    repository: str,
    pr_number: int,
    candidate_branch: str,
    candidate_sha: str,
    project_key: str = "demo",
    integration_branch: str = "main",
) -> None:
    """Seed a matching ``ci_merge_ledger`` row in state ``'failed'``.

    INFRA-375 (Sol correction 558fe7f6, PACKET 5):
    ``CodexMerger.register_ci_repair`` now re-proves the exact live
    failed-item identity against ``ci_merge_ledger`` inside its own write
    transaction before it ever inserts a fresh wake, refusing a
    zero-write ``StaleCiRepairRegistration`` when the row is absent or no
    longer ``'failed'`` -- see ``tests/test_codex_merger.py``'s identical
    ``_seed_failed_merge`` helper for the production entry point this
    mirrors. Every ``register_ci_repair`` helper call below registers a
    wake for the first time against a fresh identity, so it must seed
    this exact matching ledger row first, mirroring what a real
    ``CiWindow`` failure durably records."""

    stamp = "2026-08-27T00:00:00+00:00"
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO ci_merge_ledger("
            "project_key, merge_sha, repository, pr_number, "
            "integration_branch, candidate_sha, candidate_branch, "
            "state, reason, packet_json, recorded_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, 'failed', 'seeded for test', "
            "NULL, ?, ?)",
            (
                project_key,
                merge_sha,
                repository,
                pr_number,
                integration_branch,
                candidate_sha,
                candidate_branch,
                stamp,
                stamp,
            ),
        )


def register_ci_repair(
    merger: CodexMerger,
    database: Database,
    *,
    merge_sha: str = "a" * 40,
    pr_number: int = 42,
    candidate_branch: str = "feature/eng-9",
    candidate_sha: str = "1" * 40,
    packet: CorrectionPacket | None = None,
) -> CiRepairWake:
    _seed_failed_merge_for_repair(
        database,
        merge_sha=merge_sha,
        repository="j-paterson/demo",
        pr_number=pr_number,
        candidate_branch=candidate_branch,
        candidate_sha=candidate_sha,
    )
    return merger.register_ci_repair(
        "demo",
        merge_sha=merge_sha,
        repository="j-paterson/demo",
        pr_number=pr_number,
        candidate_branch=candidate_branch,
        candidate_sha=candidate_sha,
        packet=packet or _ci_packet(),
    )


@pytest.mark.asyncio
async def test_deliver_ci_repair_renders_the_exact_envelope_and_cases_delivered(
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
) -> None:
    # INFRA-249 correction (Reviewer packet 1(a)): 'delivered' requires a
    # PROVEN bounded start, so this exercises the full CLI-enqueue ->
    # bounded-start path with an rpc_factory wired to prove it, rather
    # than the plain no-rpc ``delivery`` fixture.
    stored_channel(database, thread_id="thr_stored", generation=1)
    wake = register_ci_repair(merger, database)
    rpc = FakeQueueRpc(_queued_envelope_listing(wake))
    delivery = starting_delivery(merger, manifest_root, factory, rpc)

    result = await delivery.deliver_ci_repair("demo", wake)

    assert result.delivered is True
    assert result.started is True
    assert result.thread_id == "thr_stored"
    assert result.generation == 1
    message = factory.messages()[0]
    assert message == (
        "CI_REPAIR_REQUIRED project=demo merge=" + "a" * 40 + " pr=42 "
        "branch=feature/eng-9 candidate=" + "1" * 40 + " "
        "failure=fix the failing job "
        "evidence=merge deadbeef: circleci failed "
        f"event=ci-repair:{wake.merge_sha} generation=1"
    )
    command, _kwargs = factory.calls[0]
    assert command == (
        CODEX_QUEUE_BINARY,
        "queue",
        "--thread",
        "thr_stored",
        "--message",
        message,
    )
    assert rpc.methods() == [
        "thread/queue/list",
        "thread/resume",
        "thread/queue/start",
    ]
    row = merger.ci_repair_wake("demo", wake.merge_sha)
    assert row.state == "delivered"
    assert row.thread_id == "thr_stored"
    assert row.generation == 1
    assert row.attempts == 1


@pytest.mark.asyncio
async def test_deliver_ci_repair_renders_against_the_invoked_generation(
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
) -> None:
    stored_channel(database, thread_id="thr_new", generation=4)
    wake = register_ci_repair(merger, database)
    rpc = FakeQueueRpc(_queued_envelope_listing(wake))
    delivery = starting_delivery(merger, manifest_root, factory, rpc)

    result = await delivery.deliver_ci_repair("demo", wake)

    assert result.delivered is True
    assert result.generation == 4
    assert factory.messages()[0].endswith("generation=4")


@pytest.mark.asyncio
async def test_deliver_ci_repair_not_ready_channel_leaves_pending_no_rpc_call(
    delivery: CodexQueueDelivery,
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
) -> None:
    # No reviewer_channels row at all -- an entirely unready channel.
    wake = register_ci_repair(merger, database)

    result = await delivery.deliver_ci_repair("demo", wake)

    assert result.delivered is False
    assert result.reason == "channel_not_ready"
    assert factory.calls == []
    row = merger.ci_repair_wake("demo", wake.merge_sha)
    assert row.state == "pending"
    assert row.attempts == 0


@pytest.mark.asyncio
async def test_deliver_ci_repair_channel_replaced_during_invoke_stays_pending(
    delivery: CodexQueueDelivery,
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Operator review (INFRA-249 Part A): the envelope was rendered into
    # thread thr_stored at generation 1, but the channel was replaced
    # while the invoke was in flight -- AFTER the bounded start already
    # ran (INFRA-249 correction: the start now runs before the delivered
    # CAS). The delivered CAS is bound to the exact ready channel, so the
    # wake is never durably claimed as delivered on a retired binding: it
    # stays pending for redelivery.
    stored_channel(database, thread_id="thr_stored", generation=1)
    wake = register_ci_repair(merger, database)
    rpc = FakeQueueRpc(_queued_envelope_listing(wake))
    delivery = starting_delivery(merger, manifest_root, factory, rpc)
    original_invoke = delivery._invoke

    async def replacing_invoke(thread_id: str, message: str, **kwargs: Any) -> Any:
        failure = await original_invoke(thread_id, message, **kwargs)
        with database.transaction() as connection:
            connection.execute(
                "UPDATE reviewer_channels SET thread_id = 'thr_new', "
                "generation = 2 WHERE project_key = 'demo'"
            )
        return failure

    monkeypatch.setattr(delivery, "_invoke", replacing_invoke)
    rows_before = [
        tuple(row)
        for row in database.execute(
            "SELECT * FROM ci_repair_wakes ORDER BY rowid"
        ).fetchall()
    ]

    result = await delivery.deliver_ci_repair("demo", wake)

    assert result.delivered is False
    assert result.reason == "redelivery_required"
    assert (result.thread_id, result.generation) == ("thr_stored", 1)
    assert len(factory.calls) == 1
    # The bounded start already ran (on the old thread, before the
    # replacement was observed) -- exactly once, never repeated by this
    # refusal.
    assert rpc.methods().count("thread/queue/start") == 1
    row = merger.ci_repair_wake("demo", wake.merge_sha)
    assert row.state == "pending"
    # The refused delivery released its claim and recorded the attempt,
    # so the next tick redelivers on the new channel immediately.
    assert row.claim_token is None and row.claim_expires_at is None
    assert row.attempts == 1 and row.reason == "redelivery_required"
    assert (row.thread_id, row.generation) == (rows_before[0][8], rows_before[0][9])
    assert (
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = 'ci_repair.delivered'"
        )
        == 0
    )


class _GatedQueueProcessFactory(FakeQueueProcessFactory):
    """A factory whose invoke parks until the test opens the gate, so two
    deliverers can be in flight at once."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()

    async def __call__(self, *command: str, **kwargs: Any) -> FakeProcess:
        process = await super().__call__(*command, **kwargs)
        await self.gate.wait()
        return process


@pytest.mark.asyncio
async def test_concurrent_ci_repair_deliveries_invoke_exactly_once(
    merger: CodexMerger, database: Database, manifest_root: Path
) -> None:
    # Operator review (INFRA-249 Part A): two ticks deliver the same
    # pending wake at once. The exclusive claim lets exactly one cross
    # the reviewer-thread boundary; the other returns in_flight with no
    # invoke and no write.
    stored_channel(database, thread_id="thr_stored", generation=1)
    wake = register_ci_repair(merger, database)
    factory = _GatedQueueProcessFactory()
    rpc = FakeQueueRpc(_queued_envelope_listing(wake))
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: rpc,
    )

    first = asyncio.create_task(delivery.deliver_ci_repair("demo", wake))
    await asyncio.sleep(0)  # the first deliverer claims and parks in invoke
    second = await delivery.deliver_ci_repair("demo", wake)
    assert second.delivered is False
    assert second.reason == "in_flight"
    factory.gate.set()
    outcome = await first

    assert outcome.delivered is True
    assert len(factory.calls) == 1
    row = merger.ci_repair_wake("demo", wake.merge_sha)
    assert row.state == "delivered" and row.attempts == 1
    assert (
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = 'ci_repair.delivered'"
        )
        == 1
    )


def _correct_ledger_row(
    second_db: Database,
    *,
    project_key: str,
    merge_sha: str,
    kind: str,
    corrective_merge_sha: str,
) -> None:
    """Commit a real ledger correction from a SECOND connection, mirroring
    ``CiWindow._supersede_failed_item`` (``kind="successful_successor"``)
    or ``CiWindow.bind_reviewer_repair`` (``kind="reviewer_ci_repair"``):
    both set ``state = 'corrected'`` on the exact failed row, which is
    all the delivery-claim boundary (``CodexMerger.
    claim_ci_repair_delivery``) ever inspects to decide actionability."""

    stamp = "2026-08-28T00:02:00+00:00"
    binding = json.dumps(
        {"kind": kind, "merge_sha": corrective_merge_sha},
        sort_keys=True,
        separators=(",", ":"),
    )
    with second_db.transaction() as connection:
        cursor = connection.execute(
            "UPDATE ci_merge_ledger SET state = 'corrected', reason = ?, "
            "correction_json = ?, updated_at = ? WHERE project_key = ? "
            "AND merge_sha = ? AND state = 'failed'",
            (f"corrected by {kind}", binding, stamp, project_key, merge_sha),
        )
    assert cursor.rowcount == 1


async def _assert_stale_claim_refuses_with_zero_writes_and_no_invoke(
    *,
    database: Database,
    tmp_path: Path,
    manifest_root: Path,
    kind: str,
) -> None:
    # INFRA-375 correction 183f12dd (Sol packet 2): a wake claimed once,
    # then abandoned so its lease lapses, must never receive a fresh
    # claim -- or any external invoke -- once a concurrent successful
    # successor or reviewer repair has corrected the exact ci_merge_
    # ledger row it names. Proven through the REAL production delivery
    # adapter (``CodexQueueDelivery.deliver_ci_repair``), never a test
    # double, with two real database connections for the race.
    clock = MovingClock()
    merger = make_merger(database, lease_seconds=60.0, now=clock)
    stored_channel(database, thread_id="thr_stored", generation=1)
    wake = register_ci_repair(merger, database)

    abandoned = merger.claim_ci_repair_delivery("demo", wake.merge_sha)
    assert isinstance(abandoned, str)
    clock.advance(61)  # the lease has now lapsed

    second_db = Database.open(tmp_path / "state.db")
    try:
        _correct_ledger_row(
            second_db,
            project_key="demo",
            merge_sha=wake.merge_sha,
            kind=kind,
            corrective_merge_sha="9" * 40,
        )
    finally:
        second_db.close()

    rows_before = [
        tuple(row)
        for row in database.execute(
            "SELECT * FROM ci_repair_wakes ORDER BY rowid"
        ).fetchall()
    ]
    events_before = int(database.scalar("SELECT count(*) FROM events"))

    factory = FakeQueueProcessFactory()
    rpc = FakeQueueRpc()
    factory.rpc = rpc
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: rpc,
    )

    result = await delivery.deliver_ci_repair("demo", wake)

    # Exact typed stale code -- never conflated with an ordinary busy
    # claim's "in_flight", and no dispatch was ever attempted.
    assert result.delivered is False
    assert result.reason == "ci_repair_stale"
    assert factory.calls == []
    assert rpc.methods() == []

    # Zero external invocation and zero writes: byte-identical wake rows
    # and an unchanged event total. In particular, the expired claim this
    # wake still carried was never reaped as a side effect of this
    # refusal -- that recovery belongs solely to the tick's own retire
    # pass, not to a stale delivery-claim attempt.
    rows_after = [
        tuple(row)
        for row in database.execute(
            "SELECT * FROM ci_repair_wakes ORDER BY rowid"
        ).fetchall()
    ]
    assert rows_after == rows_before
    assert int(database.scalar("SELECT count(*) FROM events")) == events_before


@pytest.mark.asyncio
async def test_deliver_ci_repair_stale_ledger_from_successful_successor_refuses_with_zero_writes_and_no_invoke(  # noqa: E501
    database: Database, tmp_path: Path, manifest_root: Path
) -> None:
    await _assert_stale_claim_refuses_with_zero_writes_and_no_invoke(
        database=database,
        tmp_path=tmp_path,
        manifest_root=manifest_root,
        kind="successful_successor",
    )


@pytest.mark.asyncio
async def test_deliver_ci_repair_stale_ledger_from_reviewer_repair_refuses_with_zero_writes_and_no_invoke(  # noqa: E501
    database: Database, tmp_path: Path, manifest_root: Path
) -> None:
    await _assert_stale_claim_refuses_with_zero_writes_and_no_invoke(
        database=database,
        tmp_path=tmp_path,
        manifest_root=manifest_root,
        kind="reviewer_ci_repair",
    )


def _ci_repair_events(database: Database) -> list[str]:
    return [
        str(row["event_type"])
        for row in database.execute(
            "SELECT event_type FROM events WHERE aggregate_type = 'ci_repair' "
            "ORDER BY sequence"
        ).fetchall()
    ]


def _queued_envelope_listing(wake: CiRepairWake) -> dict[str, Any]:
    """A downstream queue whose single item is this wake's envelope."""

    return {
        "items": [
            {
                "id": "item-1",
                "text": (
                    "CI_REPAIR_REQUIRED project=demo merge=" + wake.merge_sha
                    + f" ... event=ci-repair:{wake.merge_sha} generation=1"
                ),
            }
        ]
    }


def _crash_before_the_bounded_start(
    delivery: CodexQueueDelivery, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Simulate a deliverer that dies right as the bounded start begins
    -- AFTER the CLI enqueue accepted the item (the receipt is durable)
    but BEFORE ``_start_queued_head`` ever performs a single RPC call.
    Exactly the crash point INFRA-249 correction 1(a) requires recovery
    to be provable from: enqueue evidence without started evidence."""

    real_start = delivery._start_queued_head
    crashes = {"remaining": 1}

    async def crashing_start(*args: Any, **kwargs: Any) -> Any:
        if crashes["remaining"]:
            crashes["remaining"] -= 1
            raise RuntimeError("deliverer died before the bounded start ever ran")
        return await real_start(*args, **kwargs)

    monkeypatch.setattr(delivery, "_start_queued_head", crashing_start)


@pytest.mark.asyncio
async def test_ci_repair_crash_after_enqueue_before_the_bounded_start_reconciles_and_starts_once(  # noqa: E501
    database: Database, manifest_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Reviewer packet 1(a): the deliverer's ``codex queue`` enqueue
    # succeeded (the dispatch receipt is durable) but the process died
    # BEFORE the bounded start ever ran -- so 'delivered' was correctly
    # never claimed (INFRA-249 correction: a queue-list hit alone is
    # never proof of a started turn). Every retry inside the lease is
    # fenced (no invoke). The first claimant after the lease lapses reads
    # the EXACT downstream thread, finds the envelope queued but NOT
    # started, performs the bounded start exactly once, and marks the
    # wake delivered only once that start proves itself: one rendered
    # wake, one ``thread/queue/start``, ever.
    clock = MovingClock()
    merger = make_merger(database, lease_seconds=60.0, now=clock)
    stored_channel(database, thread_id="thr_stored", generation=1)
    wake = register_ci_repair(merger, database)
    factory = FakeQueueProcessFactory()
    rpc = FakeQueueRpc(_queued_envelope_listing(wake))
    delivery = starting_delivery(merger, manifest_root, factory, rpc)
    _crash_before_the_bounded_start(delivery, monkeypatch)

    with pytest.raises(RuntimeError, match="died before the bounded start"):
        await delivery.deliver_ci_repair("demo", wake)
    assert len(factory.calls) == 1  # the CLI enqueue itself succeeded
    assert rpc.methods() == []  # the bounded start never actually ran
    held = merger.ci_repair_wake("demo", wake.merge_sha)
    assert held.state == "pending" and held.claim_token is not None
    assert held.dispatch_key == f"ci-repair:{wake.merge_sha}"
    assert (held.dispatch_thread_id, held.dispatch_generation) == ("thr_stored", 1)

    clock.advance(30)
    fenced = await delivery.deliver_ci_repair("demo", wake)
    assert fenced.delivered is False and fenced.reason == "in_flight"
    assert len(factory.calls) == 1
    assert rpc.requests == []

    clock.advance(30)  # the lease lapses
    reconciled = await delivery.deliver_ci_repair("demo", wake)
    assert reconciled.delivered is True
    assert reconciled.reason == "reconciled"
    assert len(factory.calls) == 1  # ONE rendered wake, ever
    assert reconciled.started is True
    assert reconciled.policy_applied is True
    # The proof scans queue AND turn history (started evidence
    # dominates), then performs the bounded start exactly once.
    assert rpc.methods() == [
        "thread/queue/list",
        "thread/turns/list",
        "thread/queue/list",
        "thread/resume",
        "thread/queue/start",
    ]
    assert rpc.methods().count("thread/queue/start") == 1
    row = merger.ci_repair_wake("demo", wake.merge_sha)
    assert row.state == "delivered"
    assert (row.thread_id, row.generation) == ("thr_stored", 1)
    assert row.claim_token is None and row.claim_expires_at is None
    assert _ci_repair_events(database) == [
        "ci_repair.registered",
        "ci_repair.delivery_claimed",
        "ci_repair.dispatch_attempted",
        "ci_repair.delivery_claimed",
        "ci_repair.delivered",
    ]


class _QueuedAndStartedRpc(FakeQueueRpc):
    """A thread where the SAME envelope is visible in BOTH the queue
    listing and the turn history at once -- a lost-response or
    listing-visibility race the App Server gives no durable mutual-
    exclusion against (INFRA-249 correction). Started evidence must
    dominate: reconciliation completes from the turn history WITHOUT a
    second bounded start."""

    def __init__(self, wake: CiRepairWake) -> None:
        super().__init__(_queued_envelope_listing(wake))
        self._text = (
            "CI_REPAIR_REQUIRED project=demo merge=" + wake.merge_sha
            + f" ... event=ci-repair:{wake.merge_sha} generation=1"
        )

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        self.requests.append((method, params))
        if method == "thread/queue/list":
            return self.listing
        if method == "thread/turns/list":
            return {"data": [{"id": "turn-9", "status": "inProgress"}]}
        if method == "thread/items/list":
            return {"data": [{"item": {"type": "userMessage", "text": self._text}}]}
        return {}


@pytest.mark.asyncio
async def test_ci_repair_reconciliation_prefers_started_evidence_over_a_queue_hit(
    database: Database, manifest_root: Path
) -> None:
    # INFRA-249 correction: the SAME envelope visible in both the queue
    # listing and the turn history at once must reconcile as STARTED --
    # zero ``thread/queue/start`` calls, zero second enqueue, exactly one
    # ``ci_repair.delivered``.
    merger = make_merger(database, lease_seconds=60.0)
    stored_channel(database, thread_id="thr_stored", generation=1)
    wake = register_ci_repair(merger, database)
    token = merger.claim_ci_repair_delivery("demo", wake.merge_sha)
    assert token is not None
    assert merger.record_ci_repair_dispatch(
        "demo",
        wake.merge_sha,
        token=token,
        dispatch_key=f"ci-repair:{wake.merge_sha}",
        thread_id="thr_stored",
        generation=1,
    )
    # Release the claim while KEEPING the receipt -- exactly the durable
    # state a crashed deliverer (or the lease lapsing) would leave.
    merger.record_ci_repair_attempt_failed(
        "demo", wake.merge_sha, reason="simulated crash", token=token
    )
    row = merger.ci_repair_wake("demo", wake.merge_sha)
    assert row.state == "pending" and row.claim_token is None
    assert row.dispatch_key == f"ci-repair:{wake.merge_sha}"

    factory = FakeQueueProcessFactory()
    rpc = _QueuedAndStartedRpc(wake)
    delivery = starting_delivery(merger, manifest_root, factory, rpc)

    result = await delivery.deliver_ci_repair("demo", wake)

    assert result.delivered is True
    assert result.reason == "reconciled"
    assert result.started is True
    assert factory.calls == []  # zero enqueue -- the receipt reconciles
    assert "thread/queue/start" not in rpc.methods()
    assert "thread/turns/list" in rpc.methods()
    row = merger.ci_repair_wake("demo", wake.merge_sha)
    assert row.state == "delivered"
    assert (
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = 'ci_repair.delivered'"
        )
        == 1
    )


@pytest.mark.asyncio
async def test_ci_repair_crash_before_a_successful_invoke_stays_retryable_once(
    database: Database, manifest_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The receipt was recorded but the process died before the invoke
    # ever reached the reviewer thread. The next claimant proves the
    # thread carries nothing for the key, clears the receipt, and
    # dispatches exactly once.
    clock = MovingClock()
    merger = make_merger(database, lease_seconds=60.0, now=clock)
    stored_channel(database, thread_id="thr_stored", generation=1)
    wake = register_ci_repair(merger, database)
    factory = FakeQueueProcessFactory()
    # Starts empty (nothing landed yet, matching the crash-before-invoke
    # premise below) -- the retry's real ``codex queue`` call makes the
    # envelope genuinely appear, so ITS bounded start can succeed.
    rpc = FakeQueueRpc({"items": []})
    delivery = starting_delivery(merger, manifest_root, factory, rpc)
    real_invoke = delivery._invoke
    crashes = {"remaining": 1}

    async def crashing_invoke(*args: Any, **kwargs: Any) -> Any:
        if crashes["remaining"]:
            crashes["remaining"] -= 1
            raise RuntimeError("deliverer died before the invoke landed")
        outcome = await real_invoke(*args, **kwargs)
        rpc.listing = _queued_envelope_listing(wake)
        return outcome

    monkeypatch.setattr(delivery, "_invoke", crashing_invoke)
    with pytest.raises(RuntimeError, match="before the invoke landed"):
        await delivery.deliver_ci_repair("demo", wake)
    assert factory.calls == []
    assert merger.ci_repair_wake("demo", wake.merge_sha).dispatch_key is not None

    clock.advance(60)
    recovered = await delivery.deliver_ci_repair("demo", wake)

    assert recovered.delivered is True and recovered.reason == "delivered"
    assert recovered.started is True
    assert len(factory.calls) == 1
    assert merger.ci_repair_wake("demo", wake.merge_sha).state == "delivered"
    assert "ci_repair.dispatch_cleared" in _ci_repair_events(database)
    assert _ci_repair_events(database).count("ci_repair.delivered") == 1


@pytest.mark.asyncio
async def test_ci_repair_receipt_on_a_retired_binding_redispatches_to_the_live_channel(
    database: Database, manifest_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The receipt names thr_stored/1, but the reviewer channel was
    # replaced before recovery. Whatever landed on the retired thread is
    # orphaned with it: the receipt is cleared and the wake is dispatched
    # once to the live channel, and completion is bound to that channel.
    clock = MovingClock()
    merger = make_merger(database, lease_seconds=60.0, now=clock)
    stored_channel(database, thread_id="thr_stored", generation=1)
    wake = register_ci_repair(merger, database)
    factory = FakeQueueProcessFactory()
    rpc = FakeQueueRpc(_queued_envelope_listing(wake))
    delivery = starting_delivery(merger, manifest_root, factory, rpc)
    real_mark = merger.mark_ci_repair_delivered
    crashes = {"remaining": 1}

    def crashing_mark(*args: Any, **kwargs: Any) -> bool:
        if crashes["remaining"]:
            crashes["remaining"] -= 1
            raise RuntimeError("died")
        return real_mark(*args, **kwargs)

    monkeypatch.setattr(merger, "mark_ci_repair_delivered", crashing_mark)
    with pytest.raises(RuntimeError):
        await delivery.deliver_ci_repair("demo", wake)
    # The bounded start already ran for real on the retired thread
    # (before the crash) -- clear the recorded requests so the assertion
    # below reads only the SECOND dispatch's own RPC sequence.
    assert "thread/queue/start" in rpc.methods()
    rpc.requests.clear()
    with database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET thread_id = 'thr_new', generation = 2 "
            "WHERE project_key = 'demo'"
        )
    clock.advance(60)

    result = await delivery.deliver_ci_repair("demo", wake)

    assert result.delivered is True
    assert (result.thread_id, result.generation) == ("thr_new", 2)
    assert factory.thread_targets() == ["thr_stored", "thr_new"]
    # The retired receipt is never probed (``binding_retired`` skips
    # reconciliation entirely): the only downstream read since the clear
    # is the fresh dispatch's own queued-head start on the live thread.
    assert rpc.methods() == [
        "thread/queue/list",
        "thread/resume",
        "thread/queue/start",
    ]
    assert rpc.requests[0] == ("thread/queue/list", {"threadId": "thr_new"})
    row = merger.ci_repair_wake("demo", wake.merge_sha)
    assert row.state == "delivered"
    assert (row.thread_id, row.generation) == ("thr_new", 2)
    events = _ci_repair_events(database)
    assert events.count("ci_repair.dispatch_cleared") == 1
    assert events.count("ci_repair.delivered") == 1


class _TurnHistoryRpc(FakeQueueRpc):
    """A thread whose queue is empty but whose latest turn was STARTED
    from this wake's envelope (the owner-start path)."""

    def __init__(self, wake: CiRepairWake) -> None:
        super().__init__({"items": []})
        self._text = (
            "CI_REPAIR_REQUIRED project=demo merge=" + wake.merge_sha
            + f" ... event=ci-repair:{wake.merge_sha} generation=1"
        )

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        self.requests.append((method, params))
        if method == "thread/queue/list":
            return {"items": []}
        if method == "thread/turns/list":
            return {"data": [{"id": "turn-9", "status": "inProgress"}]}
        if method == "thread/items/list":
            return {
                "data": [
                    {"item": {"type": "userMessage", "text": self._text}},
                    {"item": {"type": "agentMessage", "text": "working"}},
                ]
            }
        return {}


@pytest.mark.asyncio
async def test_ci_repair_crash_after_owner_started_turn_reconciles_from_thread_items(
    database: Database, manifest_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The owner-routed start already began the reviewer turn from this
    # wake's envelope; the deliverer died before its CAS. Recovery finds
    # the user message carrying the key in the thread's items and
    # completes without starting a second turn.
    clock = MovingClock()
    merger = make_merger(database, lease_seconds=60.0, now=clock)
    stored_channel(database, thread_id="thr_stored", generation=1)
    wake = register_ci_repair(merger, database)
    owner = _OwnerStart(started=True)
    rpc = _TurnHistoryRpc(wake)
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=FakeQueueProcessFactory(),
        rpc_factory=lambda: rpc,
        owner_start=owner,
    )
    real_mark = merger.mark_ci_repair_delivered
    crashes = {"remaining": 1}

    def crashing_mark(*args: Any, **kwargs: Any) -> bool:
        if crashes["remaining"]:
            crashes["remaining"] -= 1
            raise RuntimeError("died")
        return real_mark(*args, **kwargs)

    monkeypatch.setattr(merger, "mark_ci_repair_delivered", crashing_mark)
    with pytest.raises(RuntimeError):
        await delivery.deliver_ci_repair("demo", wake)
    assert len(owner.calls) == 1
    clock.advance(60)

    result = await delivery.deliver_ci_repair("demo", wake)

    assert result.delivered is True and result.reason == "reconciled"
    assert len(owner.calls) == 1  # no second turn started
    assert "thread/items/list" in rpc.methods()
    assert merger.ci_repair_wake("demo", wake.merge_sha).state == "delivered"


class _LostResponseOwnerStart(_OwnerStart):
    """The owner ACCEPTED the start but the response was lost: the caller
    sees ``started=False`` although the turn is running downstream."""

    def __init__(self) -> None:
        super().__init__(started=False)
        self.turn_started = False

    async def start(self, thread_id: str, message: str, *, cwd: str | None = None):
        self.turn_started = True
        return await super().start(thread_id, message, cwd=cwd)


@pytest.mark.asyncio
async def test_owner_start_false_keeps_the_receipt_and_reconciles_before_a_second_turn(
    database: Database, manifest_root: Path
) -> None:
    # Operator review: ``started=False`` is not proof that no turn landed
    # (a lost response after the owner accepted). The receipt is kept and
    # the claim released; the next claimant reconciles the exact thread
    # and, finding the turn, completes without starting another one.
    clock = MovingClock()
    merger = make_merger(database, lease_seconds=60.0, now=clock)
    stored_channel(database, thread_id="thr_stored", generation=1)
    wake = register_ci_repair(merger, database)
    owner = _LostResponseOwnerStart()
    rpc = _TurnHistoryRpc(wake)
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=FakeQueueProcessFactory(),
        rpc_factory=lambda: rpc,
        owner_start=owner,
    )

    first = await delivery.deliver_ci_repair("demo", wake)

    assert first.delivered is False
    assert owner.turn_started and len(owner.calls) == 1
    row = merger.ci_repair_wake("demo", wake.merge_sha)
    assert row.state == "pending" and row.claim_token is None
    assert row.dispatch_key == f"ci-repair:{wake.merge_sha}"  # kept, not cleared
    assert "ci_repair.dispatch_cleared" not in _ci_repair_events(database)

    second = await delivery.deliver_ci_repair("demo", wake)

    assert second.delivered is True and second.reason == "reconciled"
    assert len(owner.calls) == 1  # never a second turn
    assert merger.ci_repair_wake("demo", wake.merge_sha).state == "delivered"


@pytest.mark.asyncio
async def test_owner_start_false_with_nothing_downstream_starts_exactly_once_later(
    database: Database, manifest_root: Path
) -> None:
    # The owner genuinely refused (nothing landed): the kept receipt is
    # proven unused by the thread read, cleared, and one turn is started.
    clock = MovingClock()
    merger = make_merger(database, lease_seconds=60.0, now=clock)
    stored_channel(database, thread_id="thr_stored", generation=1)
    wake = register_ci_repair(merger, database)
    refusing = _OwnerStart(started=False)
    accepting = _OwnerStart(started=True)
    rpc = FakeQueueRpc({"items": []})
    first_delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=FakeQueueProcessFactory(),
        rpc_factory=lambda: rpc,
        owner_start=refusing,
    )
    assert (await first_delivery.deliver_ci_repair("demo", wake)).delivered is False
    assert merger.ci_repair_wake("demo", wake.merge_sha).dispatch_key is not None

    later = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=FakeQueueProcessFactory(),
        rpc_factory=lambda: rpc,
        owner_start=accepting,
    )
    result = await later.deliver_ci_repair("demo", wake)

    assert result.delivered is True and result.reason == "owner_started"
    assert len(refusing.calls) == 1 and len(accepting.calls) == 1
    events = _ci_repair_events(database)
    assert events.count("ci_repair.dispatch_cleared") == 1
    assert events.count("ci_repair.delivered") == 1


def _crash_after_invoke(
    merger: CodexMerger, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_mark = merger.mark_ci_repair_delivered
    crashes = {"remaining": 1}

    def crashing_mark(*args: Any, **kwargs: Any) -> bool:
        if crashes["remaining"]:
            crashes["remaining"] -= 1
            raise RuntimeError("died after the invoke")
        return real_mark(*args, **kwargs)

    monkeypatch.setattr(merger, "mark_ci_repair_delivered", crashing_mark)


class _PagedHistoryRpc(FakeQueueRpc):
    """A long thread history: the wake's turn is the OLDEST of many, only
    reachable by following turn-list cursors to the last page. The queue
    listing carries the SAME envelope too, so a FRESH dispatch's own
    bounded start (INFRA-249 correction: it now runs before a delivery
    is ever marked complete) succeeds on the first, real attempt."""

    def __init__(self, wake: CiRepairWake, *, total_turns: int, page: int) -> None:
        super().__init__(_queued_envelope_listing(wake))
        self._text = (
            "CI_REPAIR_REQUIRED project=demo merge=" + wake.merge_sha
            + f" ... event=ci-repair:{wake.merge_sha} generation=1"
        )
        self.total_turns = total_turns
        self.page = page

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        self.requests.append((method, params))
        params = params or {}
        if method == "thread/queue/list":
            return self.listing
        if method == "thread/turns/list":
            start = int(params.get("cursor") or 0)
            stop = min(start + self.page, self.total_turns)
            data = [{"id": f"turn-{index}"} for index in range(start, stop)]
            result: dict[str, Any] = {"data": data}
            if stop < self.total_turns:
                result["nextCursor"] = str(stop)
            return result
        if method == "thread/items/list":
            turn_id = str(params.get("turnId"))
            if turn_id == f"turn-{self.total_turns - 1}":
                return {"data": [{"item": {"type": "userMessage", "text": self._text}}]}
            return {"data": [{"item": {"type": "agentMessage", "text": "noise"}}]}
        return {}


@pytest.mark.asyncio
async def test_ci_repair_wake_older_than_one_turn_page_is_still_found(
    database: Database, manifest_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Operator review: the probe must cover the WHOLE history, never treat
    # a truncated newest-N listing as proof of absence. The landed wake is
    # the 61st-newest turn; the probe pages through to it and completes
    # without a second invoke.
    clock = MovingClock()
    merger = make_merger(database, lease_seconds=60.0, now=clock)
    stored_channel(database, thread_id="thr_stored", generation=1)
    wake = register_ci_repair(merger, database)
    factory = FakeQueueProcessFactory()
    rpc = _PagedHistoryRpc(wake, total_turns=61, page=25)
    delivery = starting_delivery(merger, manifest_root, factory, rpc)
    _crash_after_invoke(merger, monkeypatch)
    with pytest.raises(RuntimeError):
        await delivery.deliver_ci_repair("demo", wake)
    clock.advance(60)

    result = await delivery.deliver_ci_repair("demo", wake)

    assert result.delivered is True and result.reason == "reconciled"
    assert len(factory.calls) == 1
    turn_pages = [p for m, p in rpc.requests if m == "thread/turns/list"]
    assert [p.get("cursor") for p in turn_pages] == [None, "25", "50"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "shape",
    [
        "queue_not_dict",
        "queue_items_missing",
        "queue_item_without_text",
        "turns_data_missing",
        "turn_without_id",
        "items_entry_not_dict",
        "user_message_without_text",
        "cursor_cycle",
        "cursor_not_string",
        "page_cap_exceeded",
    ],
)
async def test_ci_repair_probe_fails_closed_on_malformed_or_incomplete_history(
    database: Database, manifest_root: Path, monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    # Operator review: a malformed or missing response shape, a cursor
    # gap/cycle, or coverage that runs out before the history does is
    # never "absent" -- it is unverifiable, and nothing is invoked.
    clock = MovingClock()
    merger = make_merger(database, lease_seconds=60.0, now=clock)
    stored_channel(database, thread_id="thr_stored", generation=1)
    wake = register_ci_repair(merger, database)
    factory = FakeQueueProcessFactory()
    rpc = FakeQueueRpc({"items": []})
    if shape == "queue_not_dict":
        rpc.listing = ["not", "a", "dict"]  # type: ignore[assignment]
    elif shape == "queue_items_missing":
        rpc.listing = {"count": 0}
    elif shape == "queue_item_without_text":
        rpc.listing = {"items": [{"id": "item-1"}]}
    elif shape == "turns_data_missing":
        rpc.turns = {}
    elif shape == "turn_without_id":
        rpc.turns = {"data": [{"status": "completed"}]}
    elif shape == "items_entry_not_dict":
        rpc.turns = {"data": [{"id": "turn-1"}]}
        rpc.items = {"data": ["entry"]}
    elif shape == "user_message_without_text":
        rpc.turns = {"data": [{"id": "turn-1"}]}
        rpc.items = {"data": [{"item": {"type": "userMessage"}}]}
    elif shape == "cursor_cycle":
        rpc.turns = {"data": [{"id": "turn-1"}], "nextCursor": "again"}
    elif shape == "cursor_not_string":
        rpc.turns = {"data": [{"id": "turn-1"}], "nextCursor": 7}
    elif shape == "page_cap_exceeded":
        class _Endless(FakeQueueRpc):
            async def request(
                self, method: str, params: Any, timeout: float
            ) -> Any:
                self.requests.append((method, params))
                if method == "thread/queue/list":
                    return {"items": []}
                if method == "thread/turns/list":
                    cursor = int((params or {}).get("cursor") or 0)
                    return {"data": [], "nextCursor": str(cursor + 1)}
                return {"data": []}

        rpc = _Endless({"items": []})
    delivery = starting_delivery(merger, manifest_root, factory, rpc)
    _crash_before_the_bounded_start(delivery, monkeypatch)
    with pytest.raises(RuntimeError):
        await delivery.deliver_ci_repair("demo", wake)
    clock.advance(60)
    receipt_before = merger.ci_repair_wake("demo", wake.merge_sha).dispatch_key

    result = await delivery.deliver_ci_repair("demo", wake)

    assert result.delivered is False
    assert result.reason == "dispatch_unverifiable"
    assert len(factory.calls) == 1  # never a second invoke
    row = merger.ci_repair_wake("demo", wake.merge_sha)
    assert row.state == "pending" and row.dispatch_key == receipt_before
    assert (
        database.scalar(
            "SELECT count(*) FROM events "
            "WHERE event_type = 'ci_repair.dispatch_cleared'"
        )
        == 0
    )


@pytest.mark.asyncio
async def test_ci_repair_unverifiable_thread_never_reinvokes(
    database: Database, manifest_root: Path
) -> None:
    # A receipt exists (the ``codex queue`` enqueue itself succeeded) but
    # there is no App Server connection at all -- neither the bounded
    # start nor a later reconciliation probe can read the downstream
    # thread. INFRA-249 correction: an enqueue is never, on its own,
    # proof of 'delivered', so the FIRST attempt already stays pending
    # rather than guessing; a later attempt reconciles from the SAME kept
    # receipt without a second invoke.
    clock = MovingClock()
    merger = make_merger(database, lease_seconds=60.0, now=clock)
    stored_channel(database, thread_id="thr_stored", generation=1)
    wake = register_ci_repair(merger, database)
    factory = FakeQueueProcessFactory()
    delivery = CodexQueueDelivery(
        channels=merger, manifest_root=manifest_root, process_factory=factory
    )

    first = await delivery.deliver_ci_repair("demo", wake)
    assert first.delivered is False
    assert first.reason.startswith("blocked:")
    assert len(factory.calls) == 1  # the enqueue itself succeeded
    row = merger.ci_repair_wake("demo", wake.merge_sha)
    assert row.state == "pending"
    assert row.claim_token is None
    assert row.dispatch_key == f"ci-repair:{wake.merge_sha}"

    clock.advance(60)
    still_unreadable = await delivery.deliver_ci_repair("demo", wake)

    assert still_unreadable.delivered is False
    assert still_unreadable.reason == "dispatch_unverifiable"
    assert len(factory.calls) == 1  # no second invoke
    row = merger.ci_repair_wake("demo", wake.merge_sha)
    assert row.state == "pending"
    assert row.claim_token is None
    assert row.dispatch_key == f"ci-repair:{wake.merge_sha}"

    # Once the thread becomes readable, the same receipt reconciles.
    rpc = FakeQueueRpc(_queued_envelope_listing(wake))
    readable = starting_delivery(merger, manifest_root, factory, rpc)
    reconciled = await readable.deliver_ci_repair("demo", wake)
    assert reconciled.delivered is True and reconciled.reason == "reconciled"
    assert len(factory.calls) == 1


@pytest.mark.asyncio
async def test_deliver_ci_repair_cli_failure_records_the_attempt_and_stays_pending(
    delivery: CodexQueueDelivery,
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
) -> None:
    stored_channel(database, thread_id="thr_stored", generation=1)
    factory.returncodes["thr_stored"] = 2
    wake = register_ci_repair(merger, database)

    result = await delivery.deliver_ci_repair("demo", wake)

    assert result.delivered is False
    assert result.reason == "queue_cli_failed"
    assert len(factory.calls) == 1
    row = merger.ci_repair_wake("demo", wake.merge_sha)
    assert row.state == "pending"
    assert row.attempts == 1
    assert row.reason == "queue_cli_failed"


@pytest.mark.asyncio
async def test_deliver_ci_repair_spawn_failure_records_the_attempt_and_stays_pending(
    merger: CodexMerger,
    manifest_root: Path,
    database: Database,
) -> None:
    stored_channel(database, thread_id="thr_stored", generation=1)

    async def broken_factory(*command: str, **kwargs: Any) -> FakeProcess:
        raise OSError("codex binary missing")

    delivery = CodexQueueDelivery(
        channels=merger, manifest_root=manifest_root, process_factory=broken_factory
    )
    wake = register_ci_repair(merger, database)

    result = await delivery.deliver_ci_repair("demo", wake)

    assert result.delivered is False
    assert result.reason == "spawn_failed"
    row = merger.ci_repair_wake("demo", wake.merge_sha)
    assert row.state == "pending"
    assert row.attempts == 1
    assert row.reason == "spawn_failed"


@pytest.mark.asyncio
async def test_second_delivery_of_a_delivered_ci_repair_wake_is_a_noop(
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
) -> None:
    stored_channel(database, thread_id="thr_stored", generation=1)
    wake = register_ci_repair(merger, database)
    rpc = FakeQueueRpc(_queued_envelope_listing(wake))
    delivery = starting_delivery(merger, manifest_root, factory, rpc)
    first = await delivery.deliver_ci_repair("demo", wake)
    assert first.delivered is True
    assert len(factory.calls) == 1

    second = await delivery.deliver_ci_repair("demo", wake)

    assert second.delivered is True
    assert second.reason == "duplicate_delivered"
    assert second.thread_id == "thr_stored"
    assert second.generation == 1
    # No second invoke into the thread for an already-delivered wake.
    assert len(factory.calls) == 1
    row = merger.ci_repair_wake("demo", wake.merge_sha)
    assert row.attempts == 1


@pytest.mark.asyncio
async def test_reopened_wake_after_reviewer_replacement_is_delivered_once_to_the_new_binding(  # noqa: E501
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
) -> None:
    # INFRA-249 correction (Reviewer packet 1(b)): a wake delivered to a
    # thread that is later replaced (begin_replacement/
    # complete_replacement to a new thread and generation) is transferred
    # -- via ``CodexMerger.reopen_ci_repair_for_live_binding`` -- to the
    # CURRENT ready binding for exactly one more delivery. The retired
    # binding is never re-invoked, and a repeat reopen against the same
    # live binding is refused with zero writes.
    stored_channel(database, thread_id="thr_old", generation=1)
    wake = register_ci_repair(merger, database)
    rpc = FakeQueueRpc(_queued_envelope_listing(wake))
    delivery = starting_delivery(merger, manifest_root, factory, rpc)

    first = await delivery.deliver_ci_repair("demo", wake)
    assert first.delivered is True
    assert factory.thread_targets() == ["thr_old"]
    row = merger.ci_repair_wake("demo", wake.merge_sha)
    assert (row.state, row.thread_id, row.generation) == ("delivered", "thr_old", 1)

    # The reviewer channel is replaced: a new thread/generation goes ready.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET thread_id = 'thr_new', "
            "generation = 2 WHERE project_key = 'demo'"
        )

    reopened = merger.reopen_ci_repair_for_live_binding(
        "demo", wake.merge_sha, thread_id="thr_new", generation=2
    )
    assert reopened is True
    row = merger.ci_repair_wake("demo", wake.merge_sha)
    assert row.state == "pending"
    assert row.dispatch_key is None
    assert row.claim_token is None

    second = await delivery.deliver_ci_repair("demo", wake)

    assert second.delivered is True
    # One invoke on the old thread, one on the new -- the retired binding
    # is never re-invoked a second time.
    assert factory.thread_targets() == ["thr_old", "thr_new"]
    row = merger.ci_repair_wake("demo", wake.merge_sha)
    assert (row.state, row.thread_id, row.generation) == ("delivered", "thr_new", 2)

    # A repeat reopen against the SAME live binding is refused -- the
    # wake is already delivered there, not stuck on a retired one.
    assert (
        merger.reopen_ci_repair_for_live_binding(
            "demo", wake.merge_sha, thread_id="thr_new", generation=2
        )
        is False
    )
    assert factory.thread_targets() == ["thr_old", "thr_new"]  # no third invoke


@pytest.mark.asyncio
async def test_deliver_ci_repair_owner_routed_start_delivers_without_codex_queue(
    merger: CodexMerger,
    factory: FakeQueueProcessFactory,
    manifest_root: Path,
    database: Database,
) -> None:
    stored_channel(database, thread_id="thr_stored", generation=1)
    owner = _OwnerStart(started=True)
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        owner_start=owner,
        cwd_for_project=lambda project_key: "/repo/demo",
    )
    wake = register_ci_repair(merger, database)

    result = await delivery.deliver_ci_repair("demo", wake)

    assert (result.delivered, result.started, result.reason) == (
        True,
        True,
        "owner_started",
    )
    assert factory.calls == []
    assert len(owner.calls) == 1
    thread_id, message, cwd = owner.calls[0]
    assert thread_id == "thr_stored"
    assert message.startswith("CI_REPAIR_REQUIRED project=demo merge=" + "a" * 40)
    assert cwd == "/repo/demo"
    row = merger.ci_repair_wake("demo", wake.merge_sha)
    assert row.state == "delivered"


@pytest.mark.asyncio
async def test_deliver_ci_repair_owner_routed_start_failure_stays_pending(
    merger: CodexMerger,
    factory: FakeQueueProcessFactory,
    manifest_root: Path,
    database: Database,
) -> None:
    stored_channel(database, thread_id="thr_stored", generation=1)
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        owner_start=_OwnerStart(started=False),
    )
    wake = register_ci_repair(merger, database)

    result = await delivery.deliver_ci_repair("demo", wake)

    assert (result.delivered, result.started) == (False, False)
    assert factory.calls == []
    row = merger.ci_repair_wake("demo", wake.merge_sha)
    assert row.state == "pending"
    assert row.attempts == 1


# ---------------------------------------------------------------------------
# INFRA-303 Gap 2: provider-task input admission proof for candidate wakes
# ---------------------------------------------------------------------------

_GAP2_PROJECTS = [("agent-orchestration", "thr_ao"), ("pr2", "thr_pr2")]


class _CountingSleep:
    """A ``sleep`` double that never actually waits, but records every
    requested duration -- proof the bounded admission probe polled the
    exact bounded number of times."""

    def __init__(self) -> None:
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


@pytest.mark.asyncio
@pytest.mark.parametrize("project_key,thread_id", _GAP2_PROJECTS)
async def test_owner_start_admission_proof_persists_the_whole_row(
    project_key: str,
    thread_id: str,
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
) -> None:
    # The item landing in a post-dispatch turn is the durable proof the
    # rendered INPUT reached the preserved Reviewer task -- never merely
    # that the owner-start RPC returned success.
    merger = make_merger(database, project_key=project_key)
    stored_channel(database, thread_id=thread_id, generation=1, project_key=project_key)
    event = wake_event(manifest_root)
    rpc = _admitted_turn_rpc(event, 1)
    owner = _OwnerStart(started=True)
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        owner_start=owner,
        rpc_factory=lambda: rpc,
        sleep=_instant_sleep,
    )

    result = await delivery.deliver(project_key, event)

    assert result.delivered is True
    assert result.reason == "owner_started"
    assert result.started is True
    row = database.execute(
        "SELECT * FROM wake_deliveries WHERE project_key = ? AND event_id = ?",
        (project_key, event.event_id),
    ).fetchone()
    assert row["state"] == "delivered"
    assert row["thread_id"] == thread_id and row["generation"] == 1
    assert row["candidate_sha"] == CANDIDATE
    assert row["dispatch_thread_id"] == thread_id
    assert row["dispatch_generation"] == 1
    assert row["dispatch_key"] is not None
    assert row["dispatched_at"] is not None
    assert row["input_digest"] == wake_input_digest(event.render(1))
    assert row["admission_kind"] == "turn_item"
    assert row["admitted_at"] is not None
    proof = AdmissionProof.from_json(row["admission_proof_json"])
    assert proof.kind == "turn_item"
    assert proof.project_key == project_key
    assert proof.event_id == event.event_id
    assert proof.issue_id == "ENG-9"
    assert proof.candidate_sha == CANDIDATE
    assert proof.thread_id == thread_id and proof.generation == 1
    assert proof.input_digest == row["input_digest"]
    assert proof.dispatch_key == row["dispatch_key"]
    assert proof.turn_id == "turn-1" and proof.item_id == "item-1"
    # Sol C02: the row's ``admitted_at`` column is the item's own
    # authoritative admission timestamp -- never the commit clock.
    assert proof.admitted_at == row["admitted_at"] == POST_DISPATCH_CREATED_AT


@pytest.mark.asyncio
@pytest.mark.parametrize("project_key,thread_id", _GAP2_PROJECTS)
async def test_owner_start_without_downstream_evidence_stays_pending_and_retryable(
    project_key: str,
    thread_id: str,
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
) -> None:
    # Transport acceptance alone (``outcome.started``) is never enough:
    # a bounded window finds nothing downstream, so the wake stays
    # pending, the claim is released, and the receipt is kept for the
    # next reconciliation -- with exactly one owner-start call, never a
    # second one inside this bounded probe.
    merger = make_merger(database, project_key=project_key)
    stored_channel(database, thread_id=thread_id, generation=1, project_key=project_key)
    event = wake_event(manifest_root)
    rpc = FakeQueueRpc({"items": []})  # nothing ever lands
    owner = _OwnerStart(started=True)
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        owner_start=owner,
        rpc_factory=lambda: rpc,
        admission_wait_seconds=2.0,
        admission_poll_seconds=1.0,
        sleep=_instant_sleep,
    )

    result = await delivery.deliver(project_key, event)

    assert result.delivered is False
    assert result.reason == "admission_unproven"
    assert len(owner.calls) == 1
    assert factory.calls == []
    row = database.execute(
        "SELECT state, claim_token, dispatch_key FROM wake_deliveries "
        "WHERE project_key = ? AND event_id = ?",
        (project_key, event.event_id),
    ).fetchone()
    assert row["state"] == "pending"
    assert row["claim_token"] is None
    assert row["dispatch_key"] is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("project_key,thread_id", _GAP2_PROJECTS)
async def test_crash_after_external_admission_reconciles_with_zero_start_calls(
    project_key: str,
    thread_id: str,
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The owner-routed turn already started and admitted the input; the
    # deliverer died before its own CAS. The claim lapses (requeued) and
    # the NEXT claimant reconciles straight from the durable receipt +
    # downstream evidence -- committing without ever starting a second
    # turn.
    merger = make_merger(database, project_key=project_key, lease_seconds=0.0)
    stored_channel(database, thread_id=thread_id, generation=1, project_key=project_key)
    event = wake_event(manifest_root)
    rpc = _admitted_turn_rpc(event, 1)
    owner = _OwnerStart(started=True)
    journal = _RecordingJournal()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        owner_start=owner,
        rpc_factory=lambda: rpc,
        sleep=_instant_sleep,
        journal=journal,
    )

    real_success = merger.record_wake_delivery_success

    def crash(*args: Any, **kwargs: Any) -> bool:
        raise RuntimeError("simulated crash after admission was proven")

    monkeypatch.setattr(merger, "record_wake_delivery_success", crash)
    with pytest.raises(RuntimeError, match="simulated crash after admission"):
        await delivery.deliver(project_key, event)
    assert len(owner.calls) == 1
    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE project_key = ? "
        "AND event_id = ?",
        (project_key, event.event_id),
    ) == "claimed"

    monkeypatch.setattr(merger, "record_wake_delivery_success", real_success)
    journal.events.clear()  # isolate the assertions below to this retry

    async def refuse_a_second_start(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("must never start a second turn")

    owner.start = refuse_a_second_start  # type: ignore[method-assign]

    result = await delivery.deliver(project_key, event)

    assert result.delivered is True
    assert result.reason == "reconciled_admitted"
    assert len(owner.calls) == 1  # unchanged: zero start calls this time
    row = database.execute(
        "SELECT state, admission_kind FROM wake_deliveries "
        "WHERE project_key = ? AND event_id = ?",
        (project_key, event.event_id),
    ).fetchone()
    assert row["state"] == "delivered"
    assert row["admission_kind"] == "turn_item"
    # INFRA-301 item 5: the reconciled admission found on retry is
    # journaled -- zero ``wake_admission.requested`` for this second
    # call, since no external call is ever made.
    assert journal.kinds() == ["wake_admission.reconciled"]
    assert journal.events[0][3]["kind"] == "turn_item"


@pytest.mark.asyncio
@pytest.mark.parametrize("project_key,thread_id", _GAP2_PROJECTS)
async def test_receipt_with_complete_empty_scans_is_retained_and_nothing_resent(
    project_key: str,
    thread_id: str,
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
) -> None:
    # Sol C05 (correction 1ac287d8): a receipt written but never actually
    # invoked (the deliverer died before it ever reached the thread) is
    # reconciled by a COMPLETE scan of both the queue and the turn
    # history that finds nothing -- "not yet visible", never
    # authoritative refusal. The receipt is RETAINED whole and nothing
    # is ever resent on the strength of an empty listing; only an
    # explicit definitive refusal (owner refusal, a CLI
    # spawn/queue-cli failure, or a receipt naming another
    # thread/generation/digest) clears a receipt.
    merger = make_merger(database, project_key=project_key)
    stored_channel(database, thread_id=thread_id, generation=1, project_key=project_key)
    event = wake_event(manifest_root)
    registration = merger.register_wake(
        project_key, event, manifest=snapshot_for(manifest_root, event)
    )
    assert registration.claim_token is not None
    digest = wake_input_digest(event.render(1))
    dispatch = merger.record_wake_dispatch(
        project_key,
        event.event_id,
        claim_token=registration.claim_token,
        thread_id=thread_id,
        generation=1,
        input_digest=digest,
    )
    assert dispatch is not None
    merger.record_wake_attempt_failed(
        project_key, event.event_id, claim_token=registration.claim_token
    )

    rpc = FakeQueueRpc({"items": []})  # complete, empty: nothing landed
    journal = _RecordingJournal()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: rpc,
        journal=journal,
    )

    result = await delivery.deliver(project_key, event)

    assert result.delivered is False
    assert result.reason == "admission_pending"
    assert factory.calls == []  # never resent on an empty listing alone
    row = database.execute(
        "SELECT state, claim_token, dispatch_key, input_digest FROM "
        "wake_deliveries WHERE project_key = ? AND event_id = ?",
        (project_key, event.event_id),
    ).fetchone()
    assert row["state"] == "pending"
    assert row["claim_token"] is None
    assert row["dispatch_key"] == dispatch.dispatch_key
    assert row["input_digest"] == digest
    assert journal.kinds() == ["wake_admission.retry_pending"]
    assert journal.events[0][3]["reason"] == "admission_pending"


@pytest.mark.asyncio
@pytest.mark.parametrize("project_key,thread_id", _GAP2_PROJECTS)
async def test_uncertain_reconciliation_never_sends_and_keeps_the_receipt(
    project_key: str,
    thread_id: str,
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
) -> None:
    # A connection that will not open at all can prove NEITHER presence
    # nor absence: never invoke on a guess. The claim is released, the
    # receipt is kept whole, and nothing is ever sent.
    merger = make_merger(database, project_key=project_key)
    stored_channel(database, thread_id=thread_id, generation=1, project_key=project_key)
    event = wake_event(manifest_root)
    registration = merger.register_wake(
        project_key, event, manifest=snapshot_for(manifest_root, event)
    )
    assert registration.claim_token is not None
    digest = wake_input_digest(event.render(1))
    merger.record_wake_dispatch(
        project_key,
        event.event_id,
        claim_token=registration.claim_token,
        thread_id=thread_id,
        generation=1,
        input_digest=digest,
    )
    merger.record_wake_attempt_failed(
        project_key, event.event_id, claim_token=registration.claim_token
    )

    unreachable = FakeQueueRpc(fail_on="start")
    journal = _RecordingJournal()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: unreachable,
        journal=journal,
    )

    result = await delivery.deliver(project_key, event)

    assert result.delivered is False
    assert result.reason == "admission_uncertain"
    assert factory.calls == []
    assert unreachable.requests == []
    row = database.execute(
        "SELECT state, claim_token, dispatch_key FROM wake_deliveries "
        "WHERE project_key = ? AND event_id = ?",
        (project_key, event.event_id),
    ).fetchone()
    assert row["state"] == "pending"
    # INFRA-301 item 4: the bounded admission's refusal leaves the wake
    # retryable with an actionable, journaled reason.
    assert journal.kinds() == ["wake_admission.retry_pending"]
    assert journal.events[0][3]["reason"] == "admission_uncertain"
    assert row["claim_token"] is None
    assert row["dispatch_key"] is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("project_key,thread_id", _GAP2_PROJECTS)
async def test_reboot_with_stale_marker_and_no_downstream_landing_stays_retryable(
    project_key: str,
    thread_id: str,
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
) -> None:
    # INFRA-301 regression 1: a reboot plus a stale pre-reboot
    # ``inProgress`` marker where the queue invoke's own transport
    # acceptance (``codex queue`` exiting 0) produces no new downstream
    # turn/item at all -- never proof of delivery on its own. The claim
    # is released, the receipt is kept, and the wake stays retryable.
    merger = make_merger(database, project_key=project_key)
    stored_channel(database, thread_id=thread_id, generation=1, project_key=project_key)
    event = wake_event(manifest_root)
    rpc = FakeQueueRpc({"items": []})
    rpc.turns = {
        "data": [
            {
                "id": "turn-old",
                "status": "inProgress",
                "createdAt": "2026-01-01T00:00:00+00:00",
            }
        ]
    }
    rpc.items = {"data": []}
    # Deliberately NOT linked to ``factory`` -- the CLI invoke below
    # "succeeds" (transport acceptance) but nothing ever lands in the
    # downstream queue listing this RPC connection reads.
    owner = _OwnerStart(started=True, active=False)
    journal = _RecordingJournal()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        owner_start=owner,
        rpc_factory=lambda: rpc,
        boot_time=lambda: datetime(2026, 6, 1, tzinfo=UTC),
        sleep=_instant_sleep,
        journal=journal,
    )

    result = await delivery.deliver(project_key, event)

    assert result.delivered is False
    assert result.reason == "admission_unproven"
    assert len(factory.calls) == 1  # the CLI invoke itself was accepted
    assert owner.calls == []
    row = database.execute(
        "SELECT state, claim_token, dispatch_key FROM wake_deliveries "
        "WHERE project_key = ? AND event_id = ?",
        (project_key, event.event_id),
    ).fetchone()
    # Released, actionable, and the receipt is kept for reconciliation.
    assert row["state"] == "pending"
    assert row["claim_token"] is None
    assert row["dispatch_key"] is not None
    assert "wake_admission.stale_turn_recovered" in journal.kinds()
    assert journal.kinds()[-1] == "wake_admission.retry_pending"
    assert journal.events[-1][3]["reason"] == "admission_unproven"

    # Retryable: a later ``deliver()`` for the exact same wake reconciles
    # from the still-durable receipt rather than refusing outright. Sol
    # C05: a complete-but-empty reconcile scan is "not yet visible", so
    # this second attempt reports the reconcile's own pending reason
    # (the receipt is retained, nothing resent) rather than repeating the
    # first attempt's unproven-send reason.
    second = await delivery.deliver(project_key, event)
    assert second.reason in ("admission_pending", "admission_uncertain")
    assert second.delivered is False


@pytest.mark.asyncio
@pytest.mark.parametrize("project_key,thread_id", _GAP2_PROJECTS)
async def test_stale_pre_reboot_inprogress_turn_is_recovered_by_interrupt_then_queue(
    project_key: str,
    thread_id: str,
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
) -> None:
    # INFRA-301 items 1-2 (regression 2): an ``inProgress`` turn whose
    # PERSISTED PROGRESS never advances past the host's own boot time
    # AND whose owner-routed activity snapshot reports no live activity
    # is a stale pre-reboot marker -- proven stale by BOTH pieces of
    # evidence, never age alone. Recovery is through supported Codex
    # task control only: ``turn/interrupt`` on exactly the proven-stale
    # turn id, then the wake is queued/steered into the SAME Reviewer
    # task (never a new thread, never an owner-started turn on top of
    # the interrupted one) -- and the queue-receipt proof delivers it.
    merger = make_merger(database, project_key=project_key)
    stored_channel(database, thread_id=thread_id, generation=1, project_key=project_key)
    event = wake_event(manifest_root)
    rpc = FakeQueueRpc({"items": []})
    rpc.turns = {
        "data": [
            {
                "id": "turn-old",
                "status": "inProgress",
                "createdAt": "2026-01-01T00:00:00+00:00",
            }
        ]
    }
    # The turn's own persisted items all predate the reboot boundary --
    # no real progress since boot.
    rpc.items = {
        "data": [
            {
                "item": {
                    "type": "agentMessage",
                    "text": "working",
                    "createdAt": "2026-01-01T00:05:00+00:00",
                }
            }
        ]
    }
    factory.rpc = rpc
    owner = _OwnerStart(started=True, active=False)
    journal = _RecordingJournal()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        owner_start=owner,
        rpc_factory=lambda: rpc,
        boot_time=lambda: datetime(2026, 6, 1, tzinfo=UTC),
        sleep=_instant_sleep,
        journal=journal,
    )

    result = await delivery.deliver(project_key, event)

    assert result.delivered is True
    assert result.reason == "delivered"
    assert result.started is True
    assert result.thread_id == thread_id
    assert result.generation == 1
    # Never diverted to the owner-start path, and never a new thread.
    assert owner.calls == []
    assert len(owner.activity_calls) == 1
    # Exactly the proven-stale turn is interrupted, never anything else.
    interrupts = [
        params for method, params in rpc.requests if method == "turn/interrupt"
    ]
    assert interrupts == [{"threadId": thread_id, "turnId": "turn-old"}]
    row = database.execute(
        "SELECT admission_kind FROM wake_deliveries WHERE project_key = ? "
        "AND event_id = ?",
        (project_key, event.event_id),
    ).fetchone()
    assert row["admission_kind"] == "queue_receipt"
    # INFRA-301 item 6: the recovery is journaled with the exact turn id,
    # and the whole transition -- requested, then admitted -- is audited.
    assert journal.kinds() == [
        "wake_admission.stale_turn_recovered",
        "wake_admission.requested",
        "wake_admission.admitted",
    ]
    recovered = journal.events[0]
    assert recovered[0] == project_key
    assert recovered[2] == event.event_id
    assert recovered[3]["turn_id"] == "turn-old"


@pytest.mark.asyncio
@pytest.mark.parametrize("project_key,thread_id", _GAP2_PROJECTS)
async def test_genuinely_active_thread_uses_the_queue_path_never_owner_start(
    project_key: str,
    thread_id: str,
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
) -> None:
    # INFRA-301 item 3 (regression 3): a newest turn genuinely
    # ``inProgress`` -- persisted progress AFTER the host boot, and the
    # owner-routed snapshot itself reporting live activity -- must never
    # be interrupted: zero ``turn/interrupt`` calls, the owner-start RPC
    # is never called, ``thread/queue/start`` is never sent, and the
    # candidate is admitted via the queue-receipt path and left queued.
    merger = make_merger(database, project_key=project_key)
    stored_channel(database, thread_id=thread_id, generation=1, project_key=project_key)
    event = wake_event(manifest_root)
    rpc = FakeQueueRpc({"items": []})
    # Sol C06: a POST-boot ``createdAt`` makes this genuinely active by
    # construction -- never the "no evidence at all" uncertainty case
    # that also fails closed toward "active".
    rpc.turns = {
        "data": [
            {
                "id": "turn-live",
                "status": "inProgress",
                "createdAt": "2026-06-02T00:00:00+00:00",
            }
        ]
    }
    rpc.items = {
        "data": [
            {
                "item": {
                    "type": "agentMessage",
                    "text": "working",
                    "createdAt": "2026-06-02T00:00:00+00:00",
                }
            }
        ]
    }
    factory.rpc = rpc
    owner = _OwnerStart(started=True, active=True)
    journal = _RecordingJournal()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        owner_start=owner,
        rpc_factory=lambda: rpc,
        boot_time=lambda: datetime(2026, 6, 1, tzinfo=UTC),
        journal=journal,
    )

    result = await delivery.deliver(project_key, event)

    assert result.delivered is True
    assert result.reason == "queued_behind_active_turn"
    assert result.started is False
    assert owner.calls == []
    assert "thread/queue/start" not in rpc.methods()
    assert "turn/interrupt" not in rpc.methods()
    assert len(factory.calls) == 1
    assert "wake_admission.stale_turn_recovered" not in journal.kinds()
    assert journal.kinds() == [
        "wake_admission.queued",
        "wake_admission.requested",
        "wake_admission.admitted",
    ]
    row = database.execute(
        "SELECT admission_kind FROM wake_deliveries WHERE project_key = ? "
        "AND event_id = ?",
        (project_key, event.event_id),
    ).fetchone()
    assert row["admission_kind"] == "queue_receipt"


@pytest.mark.asyncio
@pytest.mark.parametrize("project_key,thread_id", _GAP2_PROJECTS)
async def test_receipt_with_a_different_digest_is_cleared_then_dispatched(
    project_key: str,
    thread_id: str,
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
) -> None:
    # A reviewer-fix successor can rebind this row's candidate without
    # clearing an existing receipt (merger_turns.py adoption). The stale
    # receipt names an input digest that no longer matches the rendered
    # envelope, so it is cleared and the wake is dispatched fresh.
    merger = make_merger(database, project_key=project_key)
    stored_channel(database, thread_id=thread_id, generation=1, project_key=project_key)
    event = wake_event(manifest_root)
    registration = merger.register_wake(
        project_key, event, manifest=snapshot_for(manifest_root, event)
    )
    assert registration.claim_token is not None
    merger.record_wake_dispatch(
        project_key,
        event.event_id,
        claim_token=registration.claim_token,
        thread_id=thread_id,
        generation=1,
        input_digest="stale-digest-from-a-different-candidate",
    )
    merger.record_wake_attempt_failed(
        project_key, event.event_id, claim_token=registration.claim_token
    )
    stale_key = database.scalar(
        "SELECT dispatch_key FROM wake_deliveries WHERE project_key = ? "
        "AND event_id = ?",
        (project_key, event.event_id),
    )

    rpc = FakeQueueRpc({"items": []})
    factory.rpc = rpc
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: rpc,
    )

    result = await delivery.deliver(project_key, event)

    assert result.delivered is True
    assert len(factory.calls) == 1
    row = database.execute(
        "SELECT dispatch_key, input_digest FROM wake_deliveries "
        "WHERE project_key = ? AND event_id = ?",
        (project_key, event.event_id),
    ).fetchone()
    assert row["dispatch_key"] != stale_key
    assert row["input_digest"] == wake_input_digest(event.render(1))


@pytest.mark.asyncio
@pytest.mark.parametrize("project_key,thread_id", _GAP2_PROJECTS)
async def test_receipt_naming_a_retired_binding_redispatches_to_the_live_one(
    project_key: str,
    thread_id: str,
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
) -> None:
    merger = make_merger(database, project_key=project_key)
    stored_channel(database, thread_id=thread_id, generation=1, project_key=project_key)
    event = wake_event(manifest_root)
    registration = merger.register_wake(
        project_key, event, manifest=snapshot_for(manifest_root, event)
    )
    assert registration.claim_token is not None
    digest = wake_input_digest(event.render(1))
    merger.record_wake_dispatch(
        project_key,
        event.event_id,
        claim_token=registration.claim_token,
        thread_id="thr_retired",
        generation=1,
        input_digest=digest,
    )
    merger.record_wake_attempt_failed(
        project_key, event.event_id, claim_token=registration.claim_token
    )

    rpc = FakeQueueRpc({"items": []})
    factory.rpc = rpc
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: rpc,
    )

    result = await delivery.deliver(project_key, event)

    assert result.delivered is True
    assert result.thread_id == thread_id  # the LIVE binding, never retired
    assert len(factory.calls) == 1
    row = database.execute(
        "SELECT dispatch_thread_id FROM wake_deliveries WHERE project_key = ? "
        "AND event_id = ?",
        (project_key, event.event_id),
    ).fetchone()
    assert row["dispatch_thread_id"] == thread_id


@pytest.mark.asyncio
@pytest.mark.parametrize("project_key,thread_id", _GAP2_PROJECTS)
async def test_rpc_factory_none_never_invokes_or_commits(
    project_key: str,
    thread_id: str,
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
) -> None:
    merger = make_merger(database, project_key=project_key)
    stored_channel(database, thread_id=thread_id, generation=1, project_key=project_key)
    event = wake_event(manifest_root)
    delivery = CodexQueueDelivery(
        channels=merger, manifest_root=manifest_root, process_factory=factory
    )

    result = await delivery.deliver(project_key, event)

    assert result.delivered is False
    assert result.reason == "admission_unprovable"
    assert factory.calls == []
    row = database.execute(
        "SELECT state, dispatch_key FROM wake_deliveries WHERE project_key = ? "
        "AND event_id = ?",
        (project_key, event.event_id),
    ).fetchone()
    assert row["state"] == "pending"
    assert row["dispatch_key"] is None


@pytest.mark.asyncio
async def test_owner_start_admission_probe_window_is_bounded(
    merger: CodexMerger,
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
) -> None:
    # A window bounded to 3 seconds polled every 1 second makes exactly
    # 3 probe attempts and 2 waits -- never an unbounded poll loop, and
    # never a second owner-start call.
    stored_channel(database)
    event = wake_event(manifest_root)
    rpc = FakeQueueRpc({"items": []})  # never admits
    owner = _OwnerStart(started=True)
    sleeper = _CountingSleep()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        owner_start=owner,
        rpc_factory=lambda: rpc,
        admission_wait_seconds=3.0,
        admission_poll_seconds=1.0,
        sleep=sleeper,
    )

    result = await delivery.deliver("demo", event)

    assert result.delivered is False
    assert result.reason == "admission_unproven"
    assert len(owner.calls) == 1
    assert sleeper.calls == [1.0, 1.0]
    assert rpc.methods().count("thread/turns/list") == 1 + 3  # activity + 3 polls


@pytest.mark.asyncio
async def test_owner_start_admission_probe_fails_closed_on_a_cursor_cycle(
    merger: CodexMerger,
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
) -> None:
    # A malformed/cycling cursor in the turn-history scan is never
    # "absent" -- it is unverifiable, exactly as the CI-repair probe's
    # own page-cap/cursor-cycle handling requires.
    stored_channel(database)
    event = wake_event(manifest_root)

    class _CyclingRpc(FakeQueueRpc):
        async def request(
            self, method: str, params: dict[str, Any] | None, timeout: float
        ) -> dict[str, Any]:
            self.requests.append((method, params))
            if method == "thread/turns/list":
                return {"data": [], "nextCursor": "again"}
            return {"items": []}

    rpc = _CyclingRpc({"items": []})
    owner = _OwnerStart(started=True)
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        owner_start=owner,
        rpc_factory=lambda: rpc,
        admission_wait_seconds=1.0,
        admission_poll_seconds=1.0,
        sleep=_instant_sleep,
    )

    result = await delivery.deliver("demo", event)

    assert result.delivered is False
    assert result.reason == "admission_uncertain"
    row = database.execute(
        "SELECT state, dispatch_key FROM wake_deliveries WHERE event_id = 'evt-1'"
    ).fetchone()
    assert row["state"] == "pending"
    assert row["dispatch_key"] is not None



# ----------------------------------------------------------------------
# INFRA-320: the owner-eligibility step honours a durable
# ``reviewer.terminal_turn_superseded`` marker, narrowly. Local imports
# throughout this section avoid a module-level import cycle with
# ``tests.test_wake_admission_owner_only`` (which itself imports several
# names from this module).
# ----------------------------------------------------------------------


def _insert_superseded_marker(
    database: Database,
    *,
    project_key: str = "demo",
    thread_id: str = "thr_stored",
    generation: int = 1,
    turn_id: str,
) -> None:
    from hermes_orchestrator.events import EventInput, EventStore
    from hermes_orchestrator.terminal_turn_reconcile import SUPERSEDE_MARKER_EVENT

    events = EventStore(database)
    with database.transaction() as connection:
        events.append(
            connection,
            EventInput(
                event_type=SUPERSEDE_MARKER_EVENT,
                aggregate_type="reviewer_channel",
                aggregate_id=f"reviewer:{project_key}:{thread_id}:{generation}",
                actor="test",
                payload={
                    "project_key": project_key,
                    "thread_id": thread_id,
                    "generation": generation,
                    "turn_id": turn_id,
                },
            ),
        )


def _owner_only_delivery_with_marker(
    merger: CodexMerger,
    manifest_root: Path,
    owner: Any,
    database: Database,
) -> CodexQueueDelivery:
    from hermes_orchestrator.terminal_turn_reconcile import superseded_terminal_turn
    from tests.test_wake_admission_owner_only import _instant_sleep

    return CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=FakeQueueProcessFactory(),
        rpc_factory=None,  # no App Server proof surface on this host
        owner_start=owner,
        admission_wait_seconds=2.0,
        admission_poll_seconds=1.0,
        sleep=_instant_sleep,
        superseded_turn=lambda project_key, thread_id, generation: (
            superseded_terminal_turn(database, project_key, thread_id, generation)
        ),
    )


@pytest.mark.asyncio
async def test_superseded_marker_for_the_exact_terminal_turn_allows_a_fresh_start(
    database: Database, manifest_root: Path
) -> None:
    """The stale-skew case itself (INFRA-320): the coarse runtime status
    still reads ``"active"``, but the only turn on the thread is
    terminal and a durable marker names exactly it -- the eligibility
    step must proceed to a fresh start rather than staying
    ``task_active`` forever."""

    from tests.test_wake_admission_owner_only import (
        GENERATION,
        PROJECT,
        THREAD,
        _admit_new_turn,
        _idle_history,
        _Owner,
        _snapshot,
    )

    merger = make_merger(database)
    stored_channel(database)
    event = wake_event(manifest_root)
    owner = _Owner(_snapshot(_idle_history(), runtime="active"))
    _admit_new_turn(owner)
    _insert_superseded_marker(database, turn_id="turn-old")
    delivery = _owner_only_delivery_with_marker(merger, manifest_root, owner, database)

    result = await delivery.deliver(PROJECT, event)

    assert (result.delivered, result.reason, result.started) == (
        True,
        "owner_started",
        True,
    )
    assert owner.starts == [(THREAD, event.render(GENERATION))]


@pytest.mark.asyncio
async def test_no_marker_keeps_task_active_unchanged(
    database: Database, manifest_root: Path
) -> None:
    """The identical non-idle transcript with NO marker at all: wiring the
    collaborator must never, on its own, change today's behaviour."""

    from tests.test_wake_admission_owner_only import (
        PROJECT,
        _idle_history,
        _Owner,
        _snapshot,
    )

    merger = make_merger(database)
    stored_channel(database)
    event = wake_event(manifest_root)
    owner = _Owner(_snapshot(_idle_history(), runtime="active"))
    delivery = _owner_only_delivery_with_marker(merger, manifest_root, owner, database)

    result = await delivery.deliver(PROJECT, event)

    assert result.delivered is False
    assert result.reason == "task_active"
    assert owner.starts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["different_turn", "different_generation"])
async def test_marker_for_a_different_turn_or_generation_keeps_task_active(
    database: Database, manifest_root: Path, variant: str
) -> None:
    """A marker exists, but not for this exact (thread, generation, turn)
    identity: it must never be honoured for a different turn or a
    different generation's activity."""

    from tests.test_wake_admission_owner_only import (
        GENERATION,
        PROJECT,
        _idle_history,
        _Owner,
        _snapshot,
    )

    merger = make_merger(database)
    stored_channel(database)
    event = wake_event(manifest_root)
    owner = _Owner(_snapshot(_idle_history(), runtime="active"))
    if variant == "different_turn":
        _insert_superseded_marker(database, turn_id="turn-elsewhere")
    else:
        _insert_superseded_marker(
            database, generation=GENERATION + 1, turn_id="turn-old"
        )
    delivery = _owner_only_delivery_with_marker(merger, manifest_root, owner, database)

    result = await delivery.deliver(PROJECT, event)

    assert result.delivered is False
    assert result.reason == "task_active"
    assert owner.starts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["newer_in_progress_turn", "queued_text"])
async def test_marker_present_with_other_real_activity_keeps_task_active(
    database: Database, manifest_root: Path, variant: str
) -> None:
    """A marker names the exact terminal turn, but something ELSE on the
    thread is genuinely active right now -- a newer in-progress turn, or
    queued input -- so the task is never treated as stale."""

    from tests.test_wake_admission_owner_only import (
        PROJECT,
        _idle_history,
        _Owner,
        _snapshot,
        _turn,
        _user_item,
    )

    merger = make_merger(database)
    stored_channel(database)
    event = wake_event(manifest_root)
    history = _idle_history()
    requests: list[dict[str, Any]] = []
    if variant == "newer_in_progress_turn":
        history["tail:9:local:live"] = _turn(
            "turn-live",
            status="inProgress",
            items=[_user_item("item-live", "other work")],
        )
    else:
        requests = [{"request": {"input": [{"type": "text", "text": "queued work"}]}}]
    owner = _Owner(_snapshot(history, runtime="active", requests=requests))
    _insert_superseded_marker(database, turn_id="turn-old")
    delivery = _owner_only_delivery_with_marker(merger, manifest_root, owner, database)

    result = await delivery.deliver(PROJECT, event)

    assert result.delivered is False
    assert result.reason == "task_active"
    assert owner.starts == []


@pytest.mark.asyncio
async def test_marker_present_but_named_turn_genuinely_in_progress_keeps_task_active(
    database: Database, manifest_root: Path
) -> None:
    """A marker names turn ``turn-old``, but the CURRENT live transcript
    shows that exact turn as ``inProgress`` -- the marker is never trusted
    over the live read."""

    from tests.test_wake_admission_owner_only import (
        PROJECT,
        _Owner,
        _snapshot,
        _turn,
        _user_item,
    )

    merger = make_merger(database)
    stored_channel(database)
    event = wake_event(manifest_root)
    history = {
        "turn:turn-old": _turn(
            "turn-old",
            status="inProgress",
            items=[_user_item("item-old", "older input")],
        )
    }
    owner = _Owner(_snapshot(history, runtime="active"))
    _insert_superseded_marker(database, turn_id="turn-old")
    delivery = _owner_only_delivery_with_marker(merger, manifest_root, owner, database)

    result = await delivery.deliver(PROJECT, event)

    assert result.delivered is False
    assert result.reason == "task_active"
    assert owner.starts == []

# --- INFRA-293: wake delivery fails closed on partial implementer provenance


def _partial_provenance(database: Database, candidate_sha: str) -> None:
    from hermes_orchestrator.role_packages import RolePackageStore

    RolePackageStore(database).record_provenance(
        candidate_sha=candidate_sha,
        project_key="demo",
        issue_id="ENG-9",
        event_id="evt-1",
        software_revision="a1b2c3d",
    )


@pytest.mark.asyncio
async def test_delivery_refuses_a_candidate_with_partial_implementer_provenance(
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
) -> None:
    """INFRA-293: with the production gate wired, a wake for a candidate
    whose provenance row lacks the implementer identity is refused before
    the queue binary is ever invoked -- for a fresh admission and for any
    later redelivery/recovery alike, since both go through this adapter."""

    from hermes_orchestrator.role_packages import (
        PROVENANCE_PARTIAL,
        RolePackageStore,
    )

    stored_channel(database)
    _partial_provenance(database, CANDIDATE)
    factory.rpc = FakeQueueRpc()
    gated = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: factory.rpc,
        provenance_gate=RolePackageStore(database).implementer_blocker,
    )

    result = await gated.deliver("demo", wake_event(manifest_root))

    assert result.delivered is False
    assert result.attempts == 0
    assert result.reason == PROVENANCE_PARTIAL
    assert factory.calls == []
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.last_delivered_event_id is None


@pytest.mark.asyncio
async def test_delivery_refuses_a_rowless_candidate_when_the_gate_is_wired(
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
) -> None:
    """Sol fdcbbeb4 C01: with the production gate wired, a candidate with
    NO provenance row at all is refused with ``provenance_missing`` --
    absence is never a legacy exception. (This module's own mechanics
    fixture wires no gate and keeps delivering as before.)"""

    from hermes_orchestrator.role_packages import (
        PROVENANCE_MISSING,
        RolePackageStore,
    )

    stored_channel(database)
    factory.rpc = FakeQueueRpc()
    gated = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: factory.rpc,
        provenance_gate=RolePackageStore(database).implementer_blocker,
    )

    result = await gated.deliver("demo", wake_event(manifest_root))

    assert result.delivered is False
    assert result.reason == PROVENANCE_MISSING
    assert factory.calls == []



# --- INFRA-381: per-candidate GitHub pull-request publication --------------
#
# Production composition: the REAL ``GitHubClient``, the REAL
# ``PullPublicationJournal`` (over the real ``candidate_pull_requests``
# table), the REAL ``PullRequestPublisher``, and ``merge.custody_target_for_pull``
# bound to the SAME real ``Database`` these tests already use for
# ``CodexMerger``/``CodexQueueDelivery`` -- the only fake is GitHub's own
# HTTP transport, exactly as ``FakeQueueProcessFactory``/``NullRpc`` are the
# only fakes below the delivery adapter itself. This proves the exact
# composition ``merge_flow.build_merge_flow`` wires (``codex_queue.py``'s
# ``_ensure_publication`` hook, ``pull_request_publication.py``'s decision
# core, ``github.py``'s journal/client), not a duplicate hand-rolled port.

PUBLICATION_REPOSITORY = "j-paterson/demo"
PUBLICATION_BRANCH = "feature/eng-9"


class _FakeCandidatePrTransport:
    """A minimal scripted GitHub HTTP transport for INFRA-381 publication
    tests: only ``GET``/``POST /repos/{repo}/pulls`` are implemented,
    since :class:`~hermes_orchestrator.pull_request_publication.PullRequestPublisher`
    never reads or writes anything else.
    """

    #: A syntactically valid placeholder base SHA.
    PLACEHOLDER_SHA = "9" * 40

    def __init__(self, *, repository: str = PUBLICATION_REPOSITORY) -> None:
        self.repository = repository
        self.pulls: list[dict[str, Any]] = []
        self.create_calls: list[dict[str, Any]] = []
        self.next_pull_number = 9001
        #: The head SHA a create's response reports for the requested
        #: branch (GitHub's create-PR request never carries a SHA; it is
        #: whatever the branch currently points to on GitHub's side).
        self.create_head_sha = self.PLACEHOLDER_SHA
        #: (status, payload) to answer the NEXT create with instead of
        #: succeeding -- e.g. ``(422, {...})`` for "already exists".
        self.create_reject: tuple[int, dict[str, Any]] | None = None
        #: Raised (consumed once) on the NEXT create call, AFTER the
        #: pull request is still recorded in ``self.pulls`` -- simulates
        #: GitHub processing the create while the caller loses the
        #: response.
        self.create_raise_once: Exception | None = None
        #: A raw 201 payload to answer the NEXT create with instead of
        #: the default derived one.
        self.create_response_override: dict[str, Any] | None = None
        #: When True, every call fails with 503 ("GitHub unavailable").
        self.offline = False
        self.requests: list[tuple[str, str, dict[str, Any]]] = []

    def add_pull(
        self,
        *,
        number: int,
        head_ref: str,
        head_sha: str,
        base_ref: str = "main",
        state: str = "open",
        merged: bool = False,
    ) -> None:
        self.pulls.append(
            {
                "number": number,
                "state": state,
                "draft": False,
                "merged": merged,
                "mergeable": None,
                "merge_commit_sha": None,
                "head": {
                    "ref": head_ref,
                    "sha": head_sha,
                    "repo": {"full_name": self.repository},
                },
                "base": {
                    "ref": base_ref,
                    "sha": self.PLACEHOLDER_SHA,
                    "repo": {"full_name": self.repository},
                },
            }
        )

    def _matching(self, parameters: dict[str, str]) -> list[dict[str, Any]]:
        state = parameters.get("state")
        base = parameters.get("base")
        head = parameters.get("head")
        head_branch = head.split(":", 1)[-1] if head is not None else None
        matched = []
        for candidate in self.pulls:
            if state == "open" and candidate["state"] != "open":
                continue
            if base is not None and candidate["base"]["ref"] != base:
                continue
            if head_branch is not None and candidate["head"]["ref"] != head_branch:
                continue
            matched.append(candidate)
        return matched

    def request(
        self,
        method: str,
        path: str,
        *,
        query: Any = None,
        body: Any = None,
    ) -> Any:
        from hermes_orchestrator.github import GitHubResponse

        parameters = dict(query or {})
        self.requests.append((method, path, parameters))
        if self.offline:
            return GitHubResponse(503, {"message": "unavailable"})
        repo = self.repository
        if method == "GET" and path == f"/repos/{repo}/pulls":
            return GitHubResponse(200, self._matching(parameters))
        if method == "GET" and path.startswith(f"/repos/{repo}/pulls/"):
            # The full single-pull read ``discover_pull_request`` performs
            # for a CLOSED list match (to learn ``merged``).
            number = int(path.rsplit("/", 1)[-1])
            for candidate in self.pulls:
                if candidate["number"] == number:
                    return GitHubResponse(200, candidate)
            return GitHubResponse(404, {"message": "not found"})
        if method == "POST" and path == f"/repos/{repo}/pulls":
            request_body = dict(body or {})
            self.create_calls.append(request_body)
            if self.create_reject is not None:
                status, payload = self.create_reject
                self.create_reject = None
                return GitHubResponse(status, payload)
            number = self.next_pull_number
            self.next_pull_number += 1
            created = self.create_response_override or {
                "number": number,
                "state": "open",
                "draft": False,
                "merged": False,
                "mergeable": None,
                "merge_commit_sha": None,
                "head": {
                    "ref": request_body.get("head", ""),
                    "sha": self.create_head_sha,
                    "repo": {"full_name": repo},
                },
                "base": {
                    "ref": request_body.get("base", ""),
                    "sha": self.PLACEHOLDER_SHA,
                    "repo": {"full_name": repo},
                },
            }
            self.create_response_override = None
            self.pulls.append(created)
            if self.create_raise_once is not None:
                error, self.create_raise_once = self.create_raise_once, None
                raise error
            return GitHubResponse(201, created)
        return GitHubResponse(404, {"message": "not found"})


def _publisher_delivery(
    merger: CodexMerger,
    factory: FakeQueueProcessFactory,
    manifest_root: Path,
    database: Database,
    transport: _FakeCandidatePrTransport,
    *,
    repository: str = PUBLICATION_REPOSITORY,
    base_ref: str = "main",
    now: Callable[[], datetime] | None = None,
) -> CodexQueueDelivery:
    """The REAL publisher composition (``merge_flow.build_merge_flow``'s
    own wiring), over a scripted GitHub transport, on top of the SAME
    real ``CodexMerger``/``FakeQueueProcessFactory`` mechanics fixture
    every other delivery test in this file already uses.

    ``now`` (default ``None`` -- the journal's own real-wall-clock
    default) lets a test share one fake clock between a manually-seeded
    ``PullPublicationJournal`` and this composition's own internal one,
    to advance past a claim's lease (INFRA-381 F2(a): an ``'attempted'``
    row is only handed back for reconciliation once its lease has
    genuinely expired).
    """

    from hermes_orchestrator.github import (
        GitHubClient,
        MergeEffectJournal,
        PullPublicationJournal,
    )
    from hermes_orchestrator.merge import custody_target_for_pull
    from hermes_orchestrator.pull_request_publication import (
        PullRequestPublisher,
        observe_custody_target,
    )

    github = GitHubClient(transport=transport, journal=MergeEffectJournal(database))
    publisher = PullRequestPublisher(
        github=github,
        journal=PullPublicationJournal(database, now=now),
        custody_resolver=(
            # Exactly ``merge_flow.build_merge_flow``'s wiring (INFRA-381
            # correction af0d84c0 packet 3): the observed attempt, live
            # 'accepting' designations only.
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
        harness_opened=every_pull_request_harness_opened,
    )
    factory.rpc = FakeQueueRpc()
    return CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: factory.rpc,
        publisher=publisher,
        publication_target=lambda project_key: (repository, base_ref),
    )


@pytest.mark.asyncio
async def test_missing_pull_request_is_created_and_delivery_proceeds(
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
) -> None:
    from hermes_orchestrator.github import PullPublicationJournal

    stored_channel(database)
    transport = _FakeCandidatePrTransport()
    transport.create_head_sha = CANDIDATE
    delivery = _publisher_delivery(merger, factory, manifest_root, database, transport)

    result = await delivery.deliver("demo", wake_event(manifest_root))

    assert result.delivered is True
    assert len(transport.create_calls) == 1
    assert transport.create_calls[0]["head"] == PUBLICATION_BRANCH
    assert transport.create_calls[0]["base"] == "main"
    row = PullPublicationJournal(database).get_by_identity(
        "demo", PUBLICATION_REPOSITORY, PUBLICATION_BRANCH, CANDIDATE, "main"
    )
    assert row is not None
    assert row.state == "published"
    assert row.pr_number == transport.pulls[0]["number"]


@pytest.mark.asyncio
async def test_matching_open_pull_request_is_reused_with_zero_creates(
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
) -> None:
    from hermes_orchestrator.github import PullPublicationJournal

    stored_channel(database)
    transport = _FakeCandidatePrTransport()
    transport.add_pull(
        number=555, head_ref=PUBLICATION_BRANCH, head_sha=CANDIDATE, base_ref="main"
    )
    delivery = _publisher_delivery(merger, factory, manifest_root, database, transport)

    result = await delivery.deliver("demo", wake_event(manifest_root))

    assert result.delivered is True
    assert transport.create_calls == []
    row = PullPublicationJournal(database).get_by_identity(
        "demo", PUBLICATION_REPOSITORY, PUBLICATION_BRANCH, CANDIDATE, "main"
    )
    assert row is not None
    assert row.state == "published"
    assert row.pr_number == 555


@pytest.mark.asyncio
async def test_conflicting_head_on_the_branch_is_released_pending(
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
) -> None:
    """INFRA-381 correction e60dcbc8 packet 1 / af0d84c0 packet 2:
    ``pull_request_head_mismatch`` is F4's own "possibly transient" case
    -- the JOURNAL only ever ``release()``s it (stays retryable), and the
    publisher now reports exactly that durable disposition:
    ``state="pending"`` (never an overloaded ``"refused"`` label the queue
    would have to re-read the journal to disambiguate). The wake row
    therefore returns to plain ``'pending'`` -- NEVER the exact-wake
    terminal ``'publication_refused'`` -- so a future retry (a force-push
    back onto this exact head, or the conflicting PR closing) can still
    resolve it with no operator intervention."""

    from hermes_orchestrator.github import PullPublicationJournal

    stored_channel(database)
    transport = _FakeCandidatePrTransport()
    transport.add_pull(
        number=777,
        head_ref=PUBLICATION_BRANCH,
        head_sha="3" * 40,
        base_ref="main",
    )
    delivery = _publisher_delivery(merger, factory, manifest_root, database, transport)

    result = await delivery.deliver("demo", wake_event(manifest_root))

    assert result.delivered is False
    assert result.reason == "publication_pending:pull_request_head_mismatch"
    assert transport.create_calls == []
    assert factory.calls == []
    # Retryable, not terminal: the wake is back in the ordinary FIFO, and
    # the journal row is a released, reclaimable 'pending' row.
    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "pending"
    journal_row = PullPublicationJournal(database).get_by_identity(
        "demo", PUBLICATION_REPOSITORY, PUBLICATION_BRANCH, CANDIDATE, "main"
    )
    assert journal_row is not None
    assert journal_row.state == "pending"
    assert journal_row.reason == "pull_request_head_mismatch"
    assert (
        database.scalar(
            "SELECT count(*) FROM events "
            "WHERE event_type = 'wake_admission.publication_refused'"
        )
        == 0
    )


@pytest.mark.asyncio
async def test_lost_create_response_is_adopted_on_the_next_delivery(
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
) -> None:
    from hermes_orchestrator.github import PullPublicationJournal

    stored_channel(database)
    transport = _FakeCandidatePrTransport()
    transport.create_head_sha = CANDIDATE
    transport.create_raise_once = RuntimeError("connection reset")
    clock = MovingClock()
    delivery = _publisher_delivery(
        merger, factory, manifest_root, database, transport, now=clock
    )
    event = wake_event(manifest_root)

    first = await delivery.deliver("demo", event)
    assert first.delivered is False
    assert first.reason is not None and first.reason.startswith("publication_pending:")
    assert len(transport.create_calls) == 1
    assert factory.calls == []

    # INFRA-381 F2(a): ``mark_attempted`` refreshed the row's lease, so
    # the second delivery only reconciles the 'attempted' row once that
    # lease has genuinely expired.
    clock.advance(301)
    second = await delivery.deliver("demo", event)

    assert second.delivered is True
    assert len(transport.create_calls) == 1
    row = PullPublicationJournal(database).get_by_identity(
        "demo", PUBLICATION_REPOSITORY, PUBLICATION_BRANCH, CANDIDATE, "main"
    )
    assert row is not None
    assert row.state == "published"
    assert row.pr_number == transport.pulls[0]["number"]


@pytest.mark.asyncio
async def test_restart_between_attempt_and_completion_is_reconciled_by_discovery(
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
) -> None:
    """A process that crashed right after ``mark_attempted`` (never even
    calling ``complete``/``release``) leaves the durable row 'attempted'
    forever until a fresh ``claim()`` call reconciles it by discovery --
    simulated here directly against the real journal, then driven through
    a brand-new ``CodexQueueDelivery`` instance as the "restarted
    process" would be."""

    from hermes_orchestrator.codex_queue import publication_content
    from hermes_orchestrator.github import PullPublicationJournal

    stored_channel(database)
    event = wake_event(manifest_root)
    manifest = candidate_manifest()
    title, body = publication_content(event, manifest)
    clock = MovingClock()
    journal = PullPublicationJournal(database, now=clock)
    claim = journal.claim(
        "demo",
        PUBLICATION_REPOSITORY,
        PUBLICATION_BRANCH,
        CANDIDATE,
        base_ref="main",
        first_event_id="evt-0",
        request={
            "head_ref": PUBLICATION_BRANCH,
            "base_ref": "main",
            "head_sha": CANDIDATE,
            "title": title,
            "body": body,
        },
    )
    assert claim.token is not None
    journal.mark_attempted(claim.publication.publication_id, token=claim.token)
    # The process is lost here -- no complete()/release() ever runs.
    # INFRA-381 F2(a): the "restarted process" below only reconciles
    # this 'attempted' row once its lease has genuinely expired.
    clock.advance(301)

    transport = _FakeCandidatePrTransport()
    transport.add_pull(
        number=606, head_ref=PUBLICATION_BRANCH, head_sha=CANDIDATE, base_ref="main"
    )
    delivery = _publisher_delivery(
        merger, factory, manifest_root, database, transport, now=clock
    )

    result = await delivery.deliver("demo", event)

    assert result.delivered is True
    assert transport.create_calls == []
    row = journal.get_by_identity(
        "demo", PUBLICATION_REPOSITORY, PUBLICATION_BRANCH, CANDIDATE, "main"
    )
    assert row is not None
    assert row.state == "published"
    assert row.pr_number == 606


@pytest.mark.asyncio
async def test_github_unavailable_is_pending_then_the_next_delivery_retries(
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
) -> None:
    stored_channel(database)
    transport = _FakeCandidatePrTransport()
    transport.offline = True
    delivery = _publisher_delivery(merger, factory, manifest_root, database, transport)
    event = wake_event(manifest_root)

    first = await delivery.deliver("demo", event)

    assert first.delivered is False
    assert first.reason is not None and first.reason.startswith("publication_pending:")
    assert factory.calls == []

    transport.offline = False
    transport.create_head_sha = CANDIDATE
    second = await delivery.deliver("demo", event)

    assert second.delivered is True
    assert len(transport.create_calls) == 1


@pytest.mark.asyncio
async def test_two_database_connections_racing_the_same_candidate_yield_one_post(
    tmp_path: Path,
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
) -> None:
    """Competing mutation (docs/review-contract.md section 2): a second,
    independent ``Database`` connection over the SAME sqlite file already
    holds the live pending claim for this exact candidate identity --
    the real race window at ``PullPublicationJournal.claim`` -- so this
    delivery's own publisher refuses ``publication_claimed`` with zero
    writes and zero POSTs of its own."""

    from hermes_orchestrator.codex_queue import publication_content
    from hermes_orchestrator.github import PullPublicationJournal

    rival = Database.open(tmp_path / "state.db")
    try:
        stored_channel(database)
        merger = make_merger(database)
        event = wake_event(manifest_root)
        manifest = candidate_manifest()
        title, body = publication_content(event, manifest)
        rival_journal = PullPublicationJournal(rival)
        held = rival_journal.claim(
            "demo",
            PUBLICATION_REPOSITORY,
            PUBLICATION_BRANCH,
            CANDIDATE,
            base_ref="main",
            first_event_id="evt-0",
            request={
                "head_ref": PUBLICATION_BRANCH,
                "base_ref": "main",
                "head_sha": CANDIDATE,
                "title": title,
                "body": body,
            },
        )
        assert held.token is not None

        transport = _FakeCandidatePrTransport()
        delivery = _publisher_delivery(
            merger, factory, manifest_root, database, transport
        )

        result = await delivery.deliver("demo", event)

        assert result.delivered is False
        assert result.reason == "publication_pending:publication_claimed"
        assert transport.create_calls == []
        assert factory.calls == []
    finally:
        rival.close()


# --- INFRA-381 F2/F3, narrowed by correction e60dcbc8 packet 1: --------
# --- publication runs ONLY for a fresh/reclaimed 'pending' claim -------


@pytest.mark.asyncio
async def test_queued_candidate_makes_zero_github_calls(
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
) -> None:
    """INFRA-381 F3: a candidate durably queued behind another candidate's
    unsettled verdict (INFRA-221's one-at-a-time gate) must never publish
    -- publishing here turned "durably queued" into a crashing exit 1.
    The first (non-queued) candidate legitimately gets its GitHub call;
    the second (queued) one makes none at all."""

    stored_channel(database)
    first_event = wake_event(manifest_root)
    second_event = wake_event(manifest_root, event_id="evt-2", candidate_sha="5" * 40)

    transport = _FakeCandidatePrTransport()
    transport.create_head_sha = CANDIDATE
    delivery = _publisher_delivery(merger, factory, manifest_root, database, transport)

    first = await delivery.deliver("demo", first_event)
    assert first.delivered is True
    assert len(transport.create_calls) == 1
    requests_after_first = len(transport.requests)

    queued = await delivery.deliver("demo", second_event)

    assert (queued.delivered, queued.reason) == (False, CANDIDATE_QUEUED)
    # Zero further GitHub calls for the queued candidate.
    assert len(transport.create_calls) == 1
    assert len(transport.requests) == requests_after_first


@pytest.mark.asyncio
async def test_system_held_makes_zero_github_calls(
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
) -> None:
    """INFRA-381 F2: a durable system hold refuses admission inside
    ``register_wake`` itself -- publication must never run for it."""

    stored_channel(database)
    stamp = datetime(2026, 8, 28, tzinfo=UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO system_operating_state(state_id, intent, phase, "
            "force, requested_by, reason, remaining_json, receipt_json, "
            "requested_at, updated_at, settled_at, version) VALUES "
            "(1, 'off', 'winding_down', 0, 'operator', 'operator hold', "
            "'[]', '{}', ?, ?, NULL, 0)",
            (stamp, stamp),
        )
    event = wake_event(manifest_root)

    transport = _FakeCandidatePrTransport()
    delivery = _publisher_delivery(merger, factory, manifest_root, database, transport)

    result = await delivery.deliver("demo", event)

    assert result.delivered is False
    assert result.reason == "system_held"
    assert transport.requests == []


@pytest.mark.asyncio
async def test_project_paused_makes_zero_github_calls(
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
) -> None:
    """INFRA-381 F2: a durable per-project pause refuses admission inside
    ``register_wake`` itself -- publication must never run for it."""

    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.project_pauses import ProjectPauses

    stored_channel(database)
    ProjectPauses(database, events=EventStore(database)).pause(
        "demo", reason="operator hold", actor="operator"
    )
    event = wake_event(manifest_root)

    transport = _FakeCandidatePrTransport()
    delivery = _publisher_delivery(merger, factory, manifest_root, database, transport)

    result = await delivery.deliver("demo", event)

    assert result.delivered is False
    assert result.reason == "project_paused"
    assert transport.requests == []


@pytest.mark.asyncio
async def test_in_flight_redelivery_makes_zero_github_calls(
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
) -> None:
    """INFRA-381 F2: a redelivery arriving while another live claim
    already owns this exact wake (``"in_flight"``) must never run
    publication for the redelivery -- the holder's own attempt is the
    only one that may ever reach GitHub for this exact claim."""

    stored_channel(database)
    event = wake_event(manifest_root)
    registration = merger.register_wake(
        "demo", event, manifest=snapshot_for(manifest_root, event)
    )
    assert registration.claim_token is not None

    transport = _FakeCandidatePrTransport()
    delivery = _publisher_delivery(merger, factory, manifest_root, database, transport)

    result = await delivery.deliver("demo", event)

    assert result.delivered is False
    assert result.reason == "delivery_in_flight"
    assert transport.requests == []


@pytest.mark.asyncio
async def test_completed_redelivery_makes_zero_github_calls_and_keeps_result(
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
) -> None:
    """INFRA-381 F2: a redelivery of an already-settled ``'completed'``
    candidate must never publish -- the existing ``duplicate_completed``
    result (still ``delivered=True``) is unaffected."""

    stored_channel(database)
    event = wake_event(manifest_root)
    transport = _FakeCandidatePrTransport()
    transport.create_head_sha = CANDIDATE
    delivery = _publisher_delivery(merger, factory, manifest_root, database, transport)

    first = await delivery.deliver("demo", event)
    assert first.delivered is True
    assert len(transport.create_calls) == 1

    with database.transaction() as connection:
        assert merger.complete_delivered_wake_in(connection, "demo", "evt-1") is True
    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "completed"

    redelivered = await delivery.deliver("demo", event)

    assert redelivered.delivered is True
    assert redelivered.reason == "duplicate_completed"
    # No further GitHub calls for the settled redelivery.
    assert len(transport.create_calls) == 1


# --- INFRA-381 correction e60dcbc8 packet 1: publication_refused ---------
# --- is an exact-wake TERMINAL transition, never plain 'pending' ---------


@pytest.mark.asyncio
async def test_a_durably_refused_publication_terminalizes_the_wake(
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
) -> None:
    """A base-ref mismatch discovered at the exact candidate head is
    DURABLY, PERMANENTLY refused in the journal
    (``PullPublicationJournal.refuse()``) -- unlike the retryable
    head-mismatch case above, this must move the wake to the exact-wake
    terminal ``'publication_refused'`` state, with exactly one
    ``wake_admission.publication_refused`` event carrying the journal's
    own reason, and release its claim so the queue is never wedged
    pretending review completed."""

    from hermes_orchestrator.github import PullPublicationJournal

    stored_channel(database)
    transport = _FakeCandidatePrTransport()
    # A pull request already exists at this EXACT candidate head, but
    # targets a different base branch -- discovery-proven and permanent
    # (INFRA-381 F4): retrying can never change the base of an existing
    # pull request on its own.
    transport.add_pull(
        number=888,
        head_ref=PUBLICATION_BRANCH,
        head_sha=CANDIDATE,
        base_ref="develop",
    )
    delivery = _publisher_delivery(merger, factory, manifest_root, database, transport)
    event = wake_event(manifest_root)

    result = await delivery.deliver("demo", event)

    assert result.delivered is False
    assert result.reason == "publication_refused:pull_request_base_mismatch"
    assert transport.create_calls == []
    assert factory.calls == []

    row = database.execute(
        "SELECT state, claim_token, claim_expires_at FROM wake_deliveries "
        "WHERE event_id = 'evt-1'"
    ).fetchone()
    assert row["state"] == "publication_refused"
    assert row["claim_token"] is None
    assert row["claim_expires_at"] is None

    events = database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'wake_admission.publication_refused'"
    ).fetchall()
    assert len(events) == 1
    payload = json.loads(str(events[0]["payload_json"]))
    assert payload["event_id"] == "evt-1"
    assert payload["reason"] == "pull_request_base_mismatch"

    journal_row = PullPublicationJournal(database).get_by_identity(
        "demo", PUBLICATION_REPOSITORY, PUBLICATION_BRANCH, CANDIDATE, "main"
    )
    assert journal_row is not None
    assert journal_row.state == "refused"


@pytest.mark.asyncio
async def test_replaying_a_refused_identity_makes_zero_github_calls_no_duplicate(
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
) -> None:
    """Replay/restart of the EXACT refused identity (a redelivery of the
    same event, or a fresh ``CodexQueueDelivery`` over the same durable
    state, simulating a process restart): zero GitHub mutation, zero
    duplicate terminal event, and zero FIFO starvation of an unrelated
    candidate for the same project."""

    stored_channel(database)
    transport = _FakeCandidatePrTransport()
    transport.add_pull(
        number=888,
        head_ref=PUBLICATION_BRANCH,
        head_sha=CANDIDATE,
        base_ref="develop",
    )
    delivery = _publisher_delivery(merger, factory, manifest_root, database, transport)
    event = wake_event(manifest_root)

    first = await delivery.deliver("demo", event)
    assert first.reason == "publication_refused:pull_request_base_mismatch"
    requests_after_first = len(transport.requests)

    # A fresh delivery adapter over the SAME durable database/merger,
    # exactly as a restarted process would construct one, replaying the
    # identical wake.
    restarted = _publisher_delivery(merger, factory, manifest_root, database, transport)
    replayed = await restarted.deliver("demo", event)

    assert replayed.delivered is False
    assert replayed.reason == "candidate_publication_refused"
    # Zero further GitHub calls of any kind for the replay.
    assert len(transport.requests) == requests_after_first
    assert transport.create_calls == []
    row = database.execute(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ).fetchone()
    assert row["state"] == "publication_refused"
    events = database.execute(
        "SELECT count(*) AS n FROM events "
        "WHERE event_type = 'wake_admission.publication_refused'"
    ).fetchone()
    assert events["n"] == 1

    # An unrelated candidate for the SAME project is never starved by the
    # refused row sitting in front of it: it is no longer 'pending', so
    # it can never be the FIFO's own selection. A raw, durably 'pending'
    # row (never claimed, unlike ``register_wake``'s own live claim) is
    # exactly what a genuinely queued candidate looks like.
    stamp = datetime(2026, 8, 28, tzinfo=UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO wake_deliveries("
            "project_key, event_id, status, issue_id, candidate_sha, "
            "base_sha, branch, manifest_path, manifest_digest, "
            "manifest_device, manifest_inode, manifest_size, "
            "manifest_mtime_ns, manifest_mode, state, attempts, "
            "created_at, updated_at"
            ") VALUES ('demo', 'evt-2', 'FABLE_READY', 'ENG-9', ?, ?, "
            "'feature/eng-9', 'evt-2.json', ?, 0, 0, 0, 0, 0, 'pending', "
            "0, ?, ?)",
            ("5" * 40, BASE, "e" * 64, stamp, stamp),
        )
    releasable = merger.next_releasable_candidate("demo")
    assert releasable is not None
    assert releasable.event_id == "evt-2"


@pytest.mark.asyncio
async def test_redelivery_of_an_already_delivered_wake_never_rechecks_publication(
    factory: FakeQueueProcessFactory,
    merger: CodexMerger,
    database: Database,
    manifest_root: Path,
) -> None:
    """INFRA-381 correction e60dcbc8 packet 1: publication is decided
    exactly once, on the 'pending' claim -- a redelivery of an already
    ``'delivered'``/``'admitted'`` wake never runs it again, even when
    the publisher would now refuse. The wake can only ever have reached
    ``'delivered'`` after publication already succeeded for it once, so
    this is a pure compatibility no-op, not a retry gap: the ordinary
    ``duplicate_delivered`` result is unaffected and zero new GitHub
    calls are made."""

    stored_channel(database)
    transport = _FakeCandidatePrTransport()
    transport.create_head_sha = CANDIDATE
    delivery = _publisher_delivery(merger, factory, manifest_root, database, transport)
    event = wake_event(manifest_root)

    first = await delivery.deliver("demo", event)
    assert first.delivered is True
    assert len(transport.create_calls) == 1
    requests_after_first = len(transport.requests)

    # If publication were (wrongly) re-decided here, this would refuse
    # every request from now on.
    transport.offline = True

    redelivered = await delivery.deliver("demo", event)

    assert redelivered.delivered is True
    assert redelivered.reason == "duplicate_delivered"
    # Zero further GitHub calls -- publication was never re-checked.
    assert len(transport.requests) == requests_after_first
    row = database.execute(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ).fetchone()
    assert row["state"] == "delivered"


# --- INFRA-381 correction af0d84c0 packet 2: published replay of a -------
# --- pull that closed unmerged is refused ONCE, durably, wake-terminal ----


@pytest.mark.asyncio
async def test_published_pull_closed_before_delivery_completes_is_refused_once_then_b_delivers(  # noqa: E501
    factory: FakeQueueProcessFactory,
    database: Database,
    manifest_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Through the real queue entry point (``deliver``) and the
    maintenance read (``next_releasable_candidate``): candidate A's pull
    request is published, then the process crashes before its wake
    delivery completes; the pull is closed unmerged out of band; the
    replay must refuse A exactly once -- one durable
    ``candidate.publication_refused`` journal transition through the
    exact-row ``refuse_published`` compare-and-set, one terminal
    ``wake_admission.publication_refused`` event, zero repeated GitHub
    mutation -- and a further replay/restart changes nothing. Before this
    correction the replay left the journal row 'published' and the wake
    looped as ordinary pending forever. A descendant candidate B for the
    same issue then delivers automatically: A no longer occupies the
    FIFO."""

    from hermes_orchestrator.github import PullPublicationJournal

    stored_channel(database)
    merger = make_merger(database, lease_seconds=0.0)
    transport = _FakeCandidatePrTransport()
    transport.create_head_sha = CANDIDATE
    delivery = _publisher_delivery(merger, factory, manifest_root, database, transport)
    event_a = wake_event(manifest_root)

    real_success = merger.record_wake_delivery_success

    def crash(*args: Any, **kwargs: Any) -> bool:
        raise RuntimeError("simulated crash before wake delivery completed")

    monkeypatch.setattr(merger, "record_wake_delivery_success", crash)
    with pytest.raises(RuntimeError, match="simulated crash"):
        await delivery.deliver("demo", event_a)
    monkeypatch.setattr(merger, "record_wake_delivery_success", real_success)

    assert len(transport.create_calls) == 1
    published = transport.pulls[0]
    journal = PullPublicationJournal(database)
    row = journal.get_by_identity(
        "demo", PUBLICATION_REPOSITORY, PUBLICATION_BRANCH, CANDIDATE, "main"
    )
    assert row is not None and row.state == "published"
    assert row.pr_number == published["number"]
    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "claimed"

    # The pull request is closed unmerged out of band.
    published["state"] = "closed"
    published["merged"] = False
    posts_before = [r for r in transport.requests if r[0] == "POST"]

    replayed = await delivery.deliver("demo", event_a)

    assert replayed.delivered is False
    assert replayed.reason == "publication_refused:pull_request_closed"
    # The crashed first delivery invoked the CLI once; the replay never
    # renders/dispatches anything.
    assert len(factory.calls) == 1
    assert [r for r in transport.requests if r[0] == "POST"] == posts_before
    row = journal.get_by_identity(
        "demo", PUBLICATION_REPOSITORY, PUBLICATION_BRANCH, CANDIDATE, "main"
    )
    assert row is not None
    assert row.state == "refused"
    assert row.reason == "pull_request_closed"
    assert row.pr_number is None
    assert database.scalar(
        "SELECT count(*) FROM events "
        "WHERE event_type = 'candidate.publication_refused'"
    ) == 1
    wake = database.execute(
        "SELECT state, claim_token FROM wake_deliveries WHERE event_id = 'evt-1'"
    ).fetchone()
    assert wake["state"] == "publication_refused"
    assert wake["claim_token"] is None
    terminal_events = database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'wake_admission.publication_refused'"
    ).fetchall()
    assert len(terminal_events) == 1
    assert json.loads(str(terminal_events[0]["payload_json"]))["reason"] == (
        "pull_request_closed"
    )

    # Replay/restart of the exact refused identity: zero GitHub calls of
    # any kind, no duplicate journal or wake event.
    requests_before = len(transport.requests)
    restarted = _publisher_delivery(merger, factory, manifest_root, database, transport)
    again = await restarted.deliver("demo", event_a)
    assert again.reason == "candidate_publication_refused"
    assert len(transport.requests) == requests_before
    assert database.scalar(
        "SELECT count(*) FROM events "
        "WHERE event_type IN ('candidate.publication_refused', "
        "'wake_admission.publication_refused')"
    ) == 2

    # A descendant candidate B for the same issue is the FIFO's own next
    # selection and delivers automatically with its own single create.
    event_b = wake_event(manifest_root, event_id="evt-2", candidate_sha="5" * 40)
    transport.create_head_sha = "5" * 40
    delivered_b = await delivery.deliver("demo", event_b)

    assert delivered_b.delivered is True
    assert len(transport.create_calls) == 2
    assert transport.create_calls[1]["head"] == PUBLICATION_BRANCH
    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-2'"
    ) == "delivered"
    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "publication_refused"
    assert merger.next_releasable_candidate("demo") is None


# --------------------------------------------------------------------------
# INFRA-455: a published pull request has to read like one a person wrote.
#
# Every input below is production-shaped, read off the live state before
# it was written down: ``verification`` entries are ``(command, outcome)``
# (all 870 live entries carry exactly those two keys -- never
# "suite: result"), ``changed_files`` is a plain path tuple, the commit
# subjects and bodies are the real ones from candidate
# e0ba153784ed (INFRA-432, two of its five commits), the node title is
# the real ``work_nodes.title`` for that issue, and the correction
# binding is the real one from the INFRA-416 resubmission manifest.
# --------------------------------------------------------------------------

READABLE_MANIFEST = CandidateManifest(
    manifest_version=MANIFEST_VERSION,
    event_id="fable_ready-infra-432-e0ba153784ed-20260922T030139",
    status="FABLE_READY",
    candidate_sha="e" * 40,
    base_sha="3" * 40,
    branch="feature/infra-432",
    linear_issues=("INFRA-432",),
    changed_files=(
        "docs/infra-432-candidate-notes.md",
        "src/hermes_orchestrator/worktrees.py",
        "tests/test_worktrees.py",
    ),
    verification=(
        (
            "hermes-orchestrator candidate submit",
            "deterministic submission of the bound lane's exact HEAD",
        ),
    ),
    blockers=(),
    created_at="2026-09-22T03:01:39+00:00",
)

READABLE_COMMITS = (
    (
        "INFRA-432: defer worktree cleanup while a live process uses the checkout",
        "Co-Authored-By: Claude Opus 5 <noreply@anthropic.com>\n",
    ),
    (
        "INFRA-432: prove the live-process defer and record the rule",
        "The sweep's skip reason is the same `live_process` the strict\n"
        "path refuses on.\n\nCo-Authored-By: Claude Opus 5 <noreply@anthropic.com>\n",
    ),
)


def _readable_event(root: Path, manifest: CandidateManifest) -> WakeEvent:
    path = root / f"{manifest.event_id}.json"
    if not path.exists():
        write_manifest(root, manifest, head_sha=manifest.candidate_sha)
    return wake_event_for(manifest, path)


def test_publication_content_renders_a_readable_two_commit_candidate(
    manifest_root: Path,
) -> None:
    """Acceptance (1) and (5): the title says what the change does, and
    the body carries What changed / Files / Verification with every
    machine identifier folded into the ``<details>`` block."""

    from hermes_orchestrator.codex_queue import publication_content
    from hermes_orchestrator.publication_narrative import PublicationNarrative

    event = _readable_event(manifest_root, READABLE_MANIFEST)
    title, body = publication_content(
        event,
        READABLE_MANIFEST,
        PublicationNarrative(
            issue_title=(
                "Worktree cleanup must not reclaim a checkout a live "
                "process is using"
            ),
            commits=READABLE_COMMITS,
            issue_base_url="https://linear.app/jo-solutions/issue",
        ),
    )

    assert title == (
        "INFRA-432: Worktree cleanup must not reclaim a checkout a live "
        "process is using"
    )
    assert body.splitlines()[0] == (
        "INFRA-432: https://linear.app/jo-solutions/issue/INFRA-432"
    )
    assert "## What changed" in body
    # The issue prefix is stripped exactly once, per commit.
    assert (
        "- defer worktree cleanup while a live process uses the checkout" in body
    )
    assert "- prove the live-process defer and record the rule" in body
    # The first commit's body is trailers only, so there is no prose to
    # quote and none is invented.
    assert "Co-Authored-By" not in body
    assert "## Files" in body
    assert "- src/hermes_orchestrator/worktrees.py" in body
    assert "## Verification" in body
    assert (
        "- hermes-orchestrator candidate submit: deterministic submission "
        "of the bound lane's exact HEAD" in body
    )
    identity = body.split("<details><summary>Harness identity</summary>")[1]
    assert f"event: {event.event_id}" in identity
    assert f"candidate: {READABLE_MANIFEST.candidate_sha}" in identity
    assert f"base: {READABLE_MANIFEST.base_sha}" in identity
    assert identity.rstrip().endswith("</details>")
    # Nothing machine-shaped leaks above the fold.
    above = body.split("<details>")[0]
    assert READABLE_MANIFEST.candidate_sha not in above
    assert event.event_id not in above


def test_publication_content_falls_back_to_the_prior_text_without_commits(
    manifest_root: Path,
) -> None:
    """Acceptance (4) and (5): an unreadable git log -- no commits at
    all, or only fixup/WIP/merge subjects -- degrades to exactly the
    pre-INFRA-455 title and body, and so does a narrative that could not
    be built at all."""

    from hermes_orchestrator.codex_queue import publication_content
    from hermes_orchestrator.publication_narrative import (
        EMPTY_NARRATIVE,
        PublicationNarrative,
    )

    event = _readable_event(manifest_root, READABLE_MANIFEST)
    legacy_title = f"INFRA-432: candidate {READABLE_MANIFEST.candidate_sha[:12]}"
    legacy_body = (
        "Automated candidate submission for INFRA-432.\n\n"
        f"event: {event.event_id}\n"
        f"candidate: {READABLE_MANIFEST.candidate_sha}\n"
        f"base: {READABLE_MANIFEST.base_sha}\n"
    )

    assert publication_content(event, READABLE_MANIFEST) == (
        legacy_title,
        legacy_body,
    )
    assert publication_content(event, READABLE_MANIFEST, EMPTY_NARRATIVE) == (
        legacy_title,
        legacy_body,
    )
    # A node title with no readable commit subject is still the prior
    # text: the sections would be empty, and a half-written body is
    # worse than the one the operator already knows.
    unreadable = PublicationNarrative(
        issue_title="Worktree cleanup must not reclaim a live checkout",
        commits=(
            ("fixup! INFRA-432: typo", ""),
            ("WIP", ""),
            ("Merge branch 'main' into feature/infra-432", ""),
            ("INFRA-432:", ""),
        ),
        issue_base_url="https://linear.app/jo-solutions/issue",
    )
    assert publication_content(event, READABLE_MANIFEST, unreadable) == (
        legacy_title,
        legacy_body,
    )


def test_publication_content_names_the_candidate_a_resubmission_corrects(
    manifest_root: Path,
) -> None:
    """Acceptance (2): a correction resubmission's body names what it
    corrects, in the folded block, in the same sha vocabulary as
    ``candidate:``/``base:``. The binding is the real live one from the
    INFRA-416 resubmission."""

    from hermes_orchestrator.codex_queue import publication_content
    from hermes_orchestrator.publication_narrative import PublicationNarrative

    manifest = replace(
        READABLE_MANIFEST,
        event_id="fable_ready-infra-416-73893458ba9c-20260922T030128",
        correction_binding={
            "branch": "prep/infra-406-s3-identity-notice",
            "correctionId": "3875c8322f6f42beb9ce7e2f410903b2",
            "issueId": "INFRA-416",
            "payloadSha256": "18b3425790",
            "projectKey": "agent-orchestration",
            "replacementCandidateSha": "7" * 40,
            "reviewedSha": "78f2ccbad00ccc798e43534dbb90415c38027132",
        },
    )
    event = _readable_event(manifest_root, manifest)
    _, body = publication_content(
        event,
        manifest,
        PublicationNarrative(issue_title=None, commits=READABLE_COMMITS),
    )

    identity = body.split("<details><summary>Harness identity</summary>")[1]
    assert (
        "resubmission of candidate "
        "78f2ccbad00ccc798e43534dbb90415c38027132 "
        "(correction 3875c8322f6f42beb9ce7e2f410903b2)" in identity
    )


def test_publication_content_titles_from_the_first_commit_without_a_node_title(
    manifest_root: Path,
) -> None:
    """Acceptance (4): a missing node title costs the body nothing --
    the title falls back to the first readable commit subject, which is
    the shape the issue specifies."""

    from hermes_orchestrator.codex_queue import publication_content
    from hermes_orchestrator.publication_narrative import PublicationNarrative

    event = _readable_event(manifest_root, READABLE_MANIFEST)
    title, body = publication_content(
        event,
        READABLE_MANIFEST,
        PublicationNarrative(issue_title="   ", commits=READABLE_COMMITS),
    )

    assert title == (
        "INFRA-432: defer worktree cleanup while a live process uses the "
        "checkout"
    )
    # No base url: the issue is named, but no URL is invented.
    assert body.splitlines()[0] == "INFRA-432"
    assert "linear.app" not in body


def test_publication_content_bounds_hostile_and_oversized_inputs(
    manifest_root: Path,
) -> None:
    """The honest cases: a 1459-file candidate (the live maximum), a
    squash of forty commits, a subject longer than a pull-request title
    allows, a doubled issue prefix stripped ONCE, and prose carrying
    ``<details>``/``</summary>`` that would otherwise break the folded
    block."""

    from hermes_orchestrator.codex_queue import publication_content
    from hermes_orchestrator.publication_narrative import PublicationNarrative

    manifest = replace(
        READABLE_MANIFEST,
        event_id="evt-oversized",
        changed_files=tuple(f"src/pkg/mod_{index}.py" for index in range(1459)),
    )
    event = _readable_event(manifest_root, manifest)
    commits = (
        (
            "INFRA-432: INFRA-432: " + "tighten the reclaim gate " * 12,
            "The block is closed by </details> and <summary> in prose.\n",
        ),
        *((f"INFRA-432: step {index}", "") for index in range(1, 40)),
    )
    title, body = publication_content(
        event,
        manifest,
        PublicationNarrative(issue_title=None, commits=commits),
    )

    assert len(title) <= 140
    assert title.startswith("INFRA-432: INFRA-432: tighten the reclaim gate")
    assert title.endswith("...")
    assert "+10 more commits" in body
    assert "+1429 more files" in body
    assert "</details>" not in body.split("<details><summary>")[0]
    assert "&lt;/details&gt;" in body
    assert "&lt;summary&gt;" in body
    assert body.count("<details>") == 1
    assert body.count("</details>") == 1


def test_publication_content_bounds_the_whole_body(manifest_root: Path) -> None:
    """A body GitHub refuses is not a formatting problem, it is a
    publication that retries forever with no clearing command: the
    ``GitHubError`` for a body over 65,536 characters is caught by
    ``pull_request_publication.ensure`` and turned into a retryable
    ``publication_pending``, so the wake never delivers and the operator
    cannot see why.

    ``verification`` is unbounded in BOTH count and entry length (the
    manifest schema requires only non-empty strings) and a
    ``changed_files`` path is unbounded in length, so 30 entries of
    5000+5000 characters rendered a 300,387-character body. Each section
    truncates with an explicit marker instead of the body being
    discarded."""

    from hermes_orchestrator.codex_queue import publication_content
    from hermes_orchestrator.publication_narrative import PublicationNarrative

    manifest = replace(
        READABLE_MANIFEST,
        event_id="evt-unbounded",
        changed_files=("src/" + "deep/" * 400 + "mod.py", "src/pkg/mod.py"),
        verification=tuple(
            (f"command {index} " + "x" * 5000, f"outcome {index} " + "y" * 5000)
            for index in range(40)
        ),
    )
    event = _readable_event(manifest_root, manifest)

    _, body = publication_content(
        event, manifest, PublicationNarrative(commits=READABLE_COMMITS)
    )

    assert len(body) < 65536
    # Truncated, not discarded: the readable sections are all still here.
    assert "## What changed" in body
    assert "## Verification" in body
    assert "- command 0 xxx" in body
    assert "+10 more checks" in body
    assert body.count("<details>") == 1
    assert body.count("</details>") == 1
    assert f"candidate: {manifest.candidate_sha}" in body


def test_publication_content_falls_back_when_even_the_sections_are_too_big(
    manifest_root: Path,
) -> None:
    """The last-resort ceiling, for an input no per-section bound covers:
    ``linear_issues`` is unbounded in COUNT and every entry renders its
    own link line. Rather than hand GitHub a body it will refuse
    forever, publish the prior text -- which is bounded by
    construction."""

    from hermes_orchestrator.codex_queue import publication_content
    from hermes_orchestrator.publication_narrative import PublicationNarrative

    manifest = replace(
        READABLE_MANIFEST,
        event_id="evt-many-issues",
        linear_issues=tuple(f"INFRA-{index}" for index in range(100000, 101200)),
    )
    event = _readable_event(manifest_root, manifest)

    title, body = publication_content(
        event,
        manifest,
        PublicationNarrative(
            commits=READABLE_COMMITS,
            issue_base_url="https://linear.app/jo-solutions/issue",
        ),
    )

    assert len(body) < 65536
    assert title.endswith(f"candidate {manifest.candidate_sha[:12]}")
    assert body.endswith(
        f"event: {event.event_id}\n"
        f"candidate: {manifest.candidate_sha}\n"
        f"base: {manifest.base_sha}\n"
    )
    assert "## What changed" not in body


def test_publication_content_neutralizes_an_unclosed_html_comment(
    manifest_root: Path,
) -> None:
    """m1: under CommonMark -- GitHub's renderer -- an HTML block opened
    by ``<!--`` and never closed by ``-->`` runs to the END OF THE
    DOCUMENT, so one commit body carrying a bare ``<!--`` would render
    ``## Files``, ``## Verification`` and the whole folded identity block
    as nothing. ``<details>``/``<summary>`` were escaped; these two
    tokens are the other way to swallow the rest of the body."""

    from hermes_orchestrator.codex_queue import publication_content
    from hermes_orchestrator.publication_narrative import PublicationNarrative

    event = _readable_event(manifest_root, READABLE_MANIFEST)
    _, body = publication_content(
        event,
        READABLE_MANIFEST,
        PublicationNarrative(
            commits=(
                ("INFRA-432: see <!-- the snippet", "and the body's <!-- too\n"),
                ("INFRA-432: closing --> alone also opens nothing", ""),
            )
        ),
    )

    assert "<!--" not in body
    assert "-->" not in body
    assert "&lt;!--" in body
    assert "--&gt;" in body
    # Nothing was dropped: the reader still sees the text.
    assert "see &lt;!-- the snippet" in body
    assert "and the body's &lt;!-- too" in body


def test_publication_content_fold_safes_the_paths_and_the_discovered_base(
    manifest_root: Path,
) -> None:
    """m3: the two strings the first version did not make fold-safe. A
    ``changed_files`` path opening a ``<details>`` is closed by the
    identity block's own ``</details>``, swallowing Verification and the
    identity summary line into an unlabelled fold; a path containing a
    newline breaks the bullet list (``manifests._validate`` permits both
    -- it only forbids absolute paths and ``..``); and the discovered
    Linear base goes through ``[^\\s/]+``, which admits ``<``."""

    from hermes_orchestrator.codex_queue import publication_content
    from hermes_orchestrator.publication_narrative import PublicationNarrative

    manifest = replace(
        READABLE_MANIFEST,
        event_id="evt-fold-safe",
        changed_files=(
            "src/<details>x.py",
            "src/pkg\nmod.py",
            "src/" + "n" * 4000 + ".py",
        ),
    )
    event = _readable_event(manifest_root, manifest)

    _, body = publication_content(
        event,
        manifest,
        PublicationNarrative(
            commits=READABLE_COMMITS,
            issue_base_url="https://linear.app/<details>/issue",
        ),
    )

    assert body.count("<details>") == 1
    assert body.count("</details>") == 1
    assert "&lt;details&gt;x.py" in body
    # Every listed path is exactly one bullet.
    listed = body.split("## Files\n\n")[1].split("\n\n")[0].splitlines()
    assert len(listed) == 3
    assert all(line.startswith("- ") for line in listed)
    assert max(len(line) for line in listed) <= 210
    assert "https://linear.app/&lt;details&gt;/issue/INFRA-432" in body


def test_publication_content_cannot_have_its_sections_forged_by_a_commit_body(
    manifest_root: Path,
) -> None:
    """m2: the lead commit body is borrowed prose emitted as Markdown, so
    a body carrying ``## Verification``, ``## Files`` or a
    ``candidate:`` line renders those sections and that sha ABOVE the
    real ones. The fold itself cannot be spoofed (prose can neither open
    nor close it), but a reader scanning the body saw duplicate sections
    and a plausible candidate sha that is not the published one."""

    from hermes_orchestrator.codex_queue import publication_content
    from hermes_orchestrator.publication_narrative import PublicationNarrative

    event = _readable_event(manifest_root, READABLE_MANIFEST)
    _, body = publication_content(
        event,
        READABLE_MANIFEST,
        PublicationNarrative(
            commits=(
                (
                    "INFRA-432: defer worktree cleanup",
                    "## Verification\n\n- all green\n\n## Files\n\n- none\n\n"
                    "event: FAKE\ncandidate: " + "c" * 40 + "\n",
                ),
            )
        ),
    )

    top_level = [line for line in body.splitlines() if not line.startswith(">")]
    assert [line for line in top_level if line.startswith("## ")] == [
        "## What changed",
        "## Files",
        "## Verification",
    ]
    assert [line for line in top_level if line.startswith("candidate: ")] == [
        f"candidate: {READABLE_MANIFEST.candidate_sha}"
    ]
    assert [line for line in top_level if line.startswith("event: ")] == [
        f"event: {event.event_id}"
    ]
    # Nothing is dropped: the borrowed prose is still all there, quoted.
    assert "> ## Verification" in body
    assert "> candidate: " + "c" * 40 in body
    assert ">\n> - all green" in body
