"""The channel hub fails closed and delivers exactly-once effective."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import stat
import tempfile
import types
from collections.abc import AsyncIterator, Callable, Collection, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest
import pytest_asyncio

from hermes_orchestrator.assignment_supersede import (
    AssignmentReplayHolds,
    supersede_with_corrected_instruction,
)
from hermes_orchestrator.channel_hub import (
    CHANNEL_EVENT_FALLBACK_LEASE_SECONDS,
    CHANNEL_EVENT_FALLBACK_SECONDS,
    CHANNEL_ORPHANED,
    FALLBACK_MARKER_FORMAT,
    SEAT_PROCESS_REFUSAL,
    ChannelCapabilities,
    ChannelHub,
    channel_registration_status,
    seat_process_proof,
)
from hermes_orchestrator.channel_names import (
    CONTROL_ENV_PREFIX,
    LEGACY_CONTROL_ENV_PREFIX,
    control_env_names,
)
from hermes_orchestrator.channel_trust import ChannelTrustAnchors
from hermes_orchestrator.cmux_surfaces import (
    CmuxSurfaceBindings,
    CmuxSurfaceRef,
)
from hermes_orchestrator.control_operations import (
    CONTROL_KINDS,
    NOT_CHANNEL_DELIVERED_CONTROL_KINDS,
    ControlOperations,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.duo_check import probe_builder_socket
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.intent_revision import (
    LEAD_INPUT_RECEIVED_KIND,
    unreconciled_inputs,
    work_ready_revision,
)
from hermes_orchestrator.issue_targeting import ComposedTarget, compose_issue_target
from hermes_orchestrator.lead_assignments import LeadAssignments
from hermes_orchestrator.lead_intake import LeadIntakePoll
from hermes_orchestrator.lead_wakes import (
    LeadTerminalWakes,
    TerminalWakeInput,
    seat_is_idle,
)
from hermes_orchestrator.native_intent import (
    is_hermes_signal,
    record_prompt_submitted,
)
from hermes_orchestrator.worktrees import WorktreeLeases

SESSION = "11111111-2222-4333-8444-555555555555"
# The replacement session a managed rotation seats (INFRA-263).
SESSION_2 = "99999999-8888-4777-8666-555555555555"
WAKE_ID = "a" * 32
CORRECTION_ID = "b" * 32
ASSIGNMENT_ID = "c" * 32
NOW = datetime(2026, 8, 29, 12, 0, tzinfo=UTC)
LEAD = CmuxSurfaceRef(workspace_uuid="w" * 8, surface_uuid="s" * 8)
# The staged visible-takeover replacement's own workspace (INFRA-302) --
# distinct from the incumbent's ``LEAD`` surface, since both are alive
# at once while a replacement is staged beside its still-active
# incumbent.
LEAD_2 = CmuxSurfaceRef(
    workspace_uuid="2" + "w" * 7, surface_uuid="2" + "s" * 7
)

# Exact optional issue-id grammar enforced by the deployed sidecar's
# ``validateHubEvent`` (channels/hermes-control/src/validate.ts).
SIDECAR_ISSUE_ID_RE = re.compile(r"^[A-Z][A-Z0-9]*-[0-9]+$")

# Production-shaped process argv, reused by the real-``seat_process_proof``
# hub tests below: a sidecar, the background-worker process a subagent's
# inherited copy is actually parented by, and the role-owning claude
# launch for SESSION.
SIDECAR_ARGV = ("/opt/homebrew/bin/node", "/opt/hermes-control/dist/main.js")
BACKGROUND_WORKER_ARGV = ("/opt/homebrew/bin/node", "worker.js")
SEAT_CLAUDE_ARGV = (
    "/Users/x/.local/bin/claude",
    "--settings",
    "{}",
    "--session-id",
    SESSION,
    "--resume-fake",
)


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def bindings(database: Database) -> CmuxSurfaceBindings:
    return CmuxSurfaceBindings(database=database, events=EventStore(database))


@pytest.fixture
def state_dir(tmp_path: Path) -> Path:
    return tmp_path / "state"


@pytest.fixture
def capabilities(database: Database, state_dir: Path) -> ChannelCapabilities:
    return ChannelCapabilities(database=database, state_dir=state_dir)


@pytest.fixture
def socket_path() -> Iterator[Path]:
    # Unix socket paths have a hard ~104-byte limit on macOS; pytest
    # tmp_path can exceed it, so the socket lives in a short tempdir.
    with tempfile.TemporaryDirectory() as short:
        yield Path(short) / "hub.sock"


def hub_for(
    database: Database,
    bindings: CmuxSurfaceBindings,
    capabilities: ChannelCapabilities,
    socket_path: Path,
    **kwargs: object,
) -> ChannelHub:
    return ChannelHub(
        database=database,
        bindings=bindings,
        capabilities=capabilities,
        socket_path=socket_path,
        **kwargs,
    )


@pytest_asyncio.fixture
async def hub(
    database: Database,
    bindings: CmuxSurfaceBindings,
    capabilities: ChannelCapabilities,
    socket_path: Path,
) -> AsyncIterator[ChannelHub]:
    value = hub_for(database, bindings, capabilities, socket_path)
    await value.start()
    try:
        yield value
    finally:
        await value.stop()


def seat(bindings: CmuxSurfaceBindings, *, classic: bool = True) -> object:
    binding = bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-b",
        ref=LEAD,
    )
    if classic:
        bindings.record_classic(binding.binding_id, SESSION)
    return binding


def seed_packets(database: Database) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_terminal_wakes("
            "wake_id, schema_version, project_key, issue_id, cell_id, "
            "session_id, profile_alias, turn_key, kind, reason, state, "
            "created_at) VALUES (?, 1, 'demo', 'ENG-9', 'cell-demo', ?, "
            "'max-b', 'turn-1', 'completed', 'turn completed', "
            "'pending', ?)",
            (WAKE_ID, SESSION, NOW.isoformat()),
        )
        connection.execute(
            "INSERT INTO lead_corrections("
            "correction_id, project_key, issue_id, source, repository, "
            "branch, pr_number, reviewed_sha, packets_json, state, "
            "created_at) VALUES (?, 'demo', 'ENG-9', 'codex_review', "
            "'owner/demo', 'feature/x', 7, 'abc', '[]', 'pending', ?)",
            (CORRECTION_ID, NOW.isoformat()),
        )


def seed_active_cell(database: Database) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "created_at, updated_at) VALUES "
            "('cell-demo', 'demo', 'active', 'max-b', ?, ?, ?)",
            (SESSION, NOW.isoformat(), NOW.isoformat()),
        )


def _valid_handoff_document(cell_id: str) -> object:
    from hermes_orchestrator.handoffs import HandoffDocument, HandoffTest

    return HandoffDocument(
        cell_id=cell_id,
        objective="Hand off to the staged replacement.",
        status="Implementation is ready for transfer.",
        decisions=["Keep the existing public interface."],
        branch="feature/demo",
        commits=["abc123 feat: demo"],
        pull_request="https://github.example/pull/1",
        modified_files=["src/demo.py"],
        tests=[HandoffTest(command="pytest", outcome="all green")],
        blockers=[],
        remaining_steps=["None."],
        commands=["pytest"],
        environment_notes=["n/a"],
        risks=[],
        next_action="Continue the remaining work.",
    )


def stage_replacement_binding(
    bindings: CmuxSurfaceBindings,
    *,
    ref: CmuxSurfaceRef,
    cell_id: str = "cell-demo",
    project_key: str = "demo",
    session_id: str = SESSION_2,
    profile_alias: str = "max-c",
) -> object:
    """A write-ahead staged residual seat, seated the way
    ``CmuxLeadSeater.stage`` does: an activation intent bound to the
    returned workspace, left residual. ``record_classic`` is recorded
    for it exactly as a genuine classic-pane launch would."""

    intent = bindings.record_intent(
        project_key=project_key,
        cell_id=cell_id,
        session_id=session_id,
        profile_alias=profile_alias,
    )
    staged = bindings.bind_intent(intent.intent_id, ref=ref)
    bindings.record_classic(staged.binding_id, session_id)
    return staged


def stage_takeover_permit(
    database: Database,
    *,
    cell_id: str = "cell-demo",
    project_key: str = "demo",
    incumbent_session_id: str = SESSION,
    replacement_session_id: str = SESSION_2,
    replacement_profile_alias: str = "max-c",
    now: datetime | None = None,
    ttl_minutes: int = 45,
):
    """Durably stage a real acknowledged handoff plus a live, unexpired
    execution permit naming ``replacement_session_id``/
    ``replacement_profile_alias`` as ``cell_id``'s replacement (INFRA-302)
    -- the exact durable shape ``lead_seat_for`` requires, produced
    through the real ``HandoffService``/``HandoffExecutionPermits``
    write paths.

    ``now`` defaults to the real wall clock -- never the module's fixed
    ``NOW`` fixture constant -- because the ``bindings`` fixture in this
    file reads its own live evidence with an UNFIXED clock
    (``CmuxSurfaceBindings(database=database, events=...)``, no ``now=``
    override); a permit stamped against a stale fixed clock would
    already read as expired to ``lead_seat_for``.
    """

    from datetime import timedelta
    from uuid import UUID

    from hermes_orchestrator.handoff_permits import HandoffExecutionPermits
    from hermes_orchestrator.handoffs import HandoffService

    now = now if now is not None else datetime.now(UTC)
    handoffs = HandoffService(database, now=lambda: now)
    record = handoffs.submit(_valid_handoff_document(cell_id))
    permits = HandoffExecutionPermits(
        database, now=lambda: now, ttl=timedelta(minutes=ttl_minutes)
    )
    permit = permits.issue(
        handoff_id=record.handoff_id,
        cell_id=cell_id,
        project_key=project_key,
        incumbent_session_id=incumbent_session_id,
        replacement_session_id=replacement_session_id,
        replacement_profile_alias=replacement_profile_alias,
        worktree=None,
        head_sha=None,
        work_claim_id=None,
    )
    acknowledged = handoffs.acknowledge(
        record.handoff_id,
        UUID(replacement_session_id),
        "Continue the remaining work.",
        profile_alias=replacement_profile_alias,
    )
    return acknowledged, permit, permits


class Sidecar:
    """A protocol-exact fake of the hermes-control sidecar."""

    def __init__(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self.reader = reader
        self.writer = writer

    @classmethod
    async def connect(cls, path: Path) -> Sidecar:
        reader, writer = await asyncio.open_unix_connection(str(path))
        return cls(reader, writer)

    async def send(self, message: dict[str, object]) -> None:
        self.writer.write((json.dumps(message) + "\n").encode())
        await self.writer.drain()

    async def send_raw(self, payload: bytes) -> None:
        self.writer.write(payload)
        await self.writer.drain()

    async def receive(self) -> dict[str, object]:
        line = await asyncio.wait_for(self.reader.readline(), timeout=2)
        assert line, "connection closed while a reply was expected"
        return json.loads(line)

    async def expect_closed(self) -> None:
        line = await asyncio.wait_for(self.reader.readline(), timeout=2)
        assert line == b""

    async def close(self) -> None:
        self.writer.close()
        with suppress(BrokenPipeError, ConnectionResetError):
            await self.writer.wait_closed()


def register_message(token: str, **overrides: object) -> dict[str, object]:
    message: dict[str, object] = {
        "op": "register",
        "proto": 1,
        "project": "demo",
        "cell_id": "cell-demo",
        "session_id": SESSION,
        "profile": "max-b",
        "generation": 1,
        "capability": token,
    }
    message.update(overrides)
    return message


def issued_capability(
    capabilities: ChannelCapabilities, session_id: str = SESSION
) -> str:
    path = capabilities.issue(session_id)
    return path.read_text(encoding="ascii")


async def registered_sidecar(
    hub: ChannelHub, capabilities: ChannelCapabilities
) -> Sidecar:
    sidecar = await Sidecar.connect(hub.socket_path)
    await sidecar.send(register_message(issued_capability(capabilities)))
    reply = await sidecar.receive()
    assert reply == {"op": "registered", "proto": 1}
    return sidecar


@pytest.mark.asyncio
async def test_builder_probe_round_trips_the_exact_registered_sidecar(
    database: Database,
    bindings: CmuxSurfaceBindings,
    capabilities: ChannelCapabilities,
    socket_path: Path,
) -> None:
    seed_active_cell(database)
    binding = seat(bindings)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
            "session_id, profile_alias, cmux_surface_uuid, state, bound_at) "
            "VALUES ('worker-1', 'cell-demo', 1, ?, 'max-b', ?, 'active', ?)",
            (SESSION, binding.surface_uuid, NOW.isoformat()),
        )

    async with running_hub(
        database, bindings, capabilities, socket_path
    ) as active_hub:
        sidecar = await registered_sidecar(active_hub, capabilities)
        try:
            probe = asyncio.create_task(
                probe_builder_socket(socket_path, "demo", 2.0)
            )
            request = await sidecar.receive()
            assert request["op"] == "probe"
            assert request["session_id"] == SESSION
            assert re.fullmatch(r"[0-9a-f]{32}", str(request["nonce"]))
            await sidecar.send(
                {
                    "op": "probe_ack",
                    "nonce": request["nonce"],
                    "session_id": SESSION,
                }
            )
            result = await probe
        finally:
            await sidecar.close()

    assert result.ok
    assert result.evidence == {
        "cell_id": "cell-demo",
        "session_id": SESSION,
        "generation": 1,
    }


@asynccontextmanager
async def running_hub(
    database: Database,
    bindings: CmuxSurfaceBindings,
    capabilities: ChannelCapabilities,
    socket_path: Path,
    **kwargs: object,
) -> AsyncIterator[ChannelHub]:
    """A started+stopped hub outside the shared ``hub`` fixture.

    INFRA-255 ownership tests need to inject a fake peer-pid reader:
    the shared fixture's hub always uses the real OS-level reader,
    which (correctly) reports the SAME pid for every fake sidecar in
    this file -- they are all, in fact, the same test process -- so
    proving the ownership refusal, or its explicit fallbacks, needs a
    deterministic per-connection value instead.
    """

    value = hub_for(database, bindings, capabilities, socket_path, **kwargs)
    await value.start()
    try:
        yield value
    finally:
        await value.stop()


def sequence_pids(
    *pids: int | None,
) -> Callable[[asyncio.StreamWriter], int | None]:
    """A fake ``peer_pid`` reader: assigns ``pids`` to successive
    accepted connections, in order. Exhausting the sequence repeats
    the last value, so a test can express "N more attempts from the
    same peer" without counting exactly how many connections it will
    make."""

    values = list(pids)
    calls = 0

    def _read(writer: asyncio.StreamWriter) -> int | None:
        nonlocal calls
        index = min(calls, len(values) - 1)
        calls += 1
        return values[index]

    return _read


def proofs_by_pid(
    mapping: dict[int, bool | None],
) -> Callable[[int, str, object], bool | None]:
    """A fake ``seat_proof`` collaborator: looks up the verdict for
    the connecting peer's pid in ``mapping``. Asserts the pid was
    anticipated so a stray connection cannot silently fall back to a
    default verdict and mask a bug in the test's own pid sequencing."""

    def _proof(peer_pid: int, session_id: str, anchor: object) -> bool | None:
        assert peer_pid in mapping, f"unexpected peer_pid {peer_pid!r}"
        return mapping[peer_pid]

    return _proof


def seat_proof_over_fake_lineage(
    mapping: dict[int, tuple[tuple[str, ...], ...] | None],
) -> Callable[[int, str, object], bool | None]:
    """Drives the REAL ``seat_process_proof`` predicate (not a
    pid->bool fake) through an injected fake process-lineage reader --
    ``mapping`` supplies each anticipated peer pid's full ancestor
    chain, nearest first, exactly as
    :func:`process_identity.read_process_lineage` would. Asserts the
    pid was anticipated for the same reason
    ``proofs_by_pid`` does."""

    def _lineage(pid: int) -> tuple[tuple[str, ...], ...] | None:
        assert pid in mapping, f"unexpected peer_pid {pid!r}"
        return mapping[pid]

    def _proof(peer_pid: int, session_id: str, anchor: object) -> bool | None:
        return seat_process_proof(peer_pid, session_id, anchor, lineage=_lineage)

    return _proof


def advance_generation(bindings: CmuxSurfaceBindings) -> int:
    """Relaunch the demo lead's binding to its next generation -- the
    exact durable state a genuine seat relaunch produces -- and keep
    the classic-seat evidence valid for the new binding row (it is
    keyed by binding id, which changes on replace)."""

    current = bindings.active_lead("cell-demo")
    assert current is not None
    successor = bindings.replace(current.binding_id, LEAD, reason="test relaunch")
    bindings.record_classic(successor.binding_id, SESSION)
    return successor.generation


class TestCapabilities:
    def test_the_token_lives_only_in_a_0600_file(
        self, database: Database, capabilities: ChannelCapabilities
    ) -> None:
        path = capabilities.issue(SESSION)

        mode = stat.S_IMODE(path.stat().st_mode)
        token = path.read_text(encoding="ascii")
        row = database.execute(
            "SELECT capability_sha256 FROM channel_capabilities WHERE session_id = ?",
            (SESSION,),
        ).fetchone()

        assert mode == 0o600
        assert len(token) == 64
        assert row is not None
        assert token not in str(row["capability_sha256"])
        assert capabilities.verify(SESSION, token)
        assert not capabilities.verify(SESSION, "f" * 64)
        assert not capabilities.verify(SESSION, "not hex at all")

    def test_retire_revokes_and_removes_the_file(
        self, capabilities: ChannelCapabilities
    ) -> None:
        path = capabilities.issue(SESSION)
        token = path.read_text(encoding="ascii")

        capabilities.retire(SESSION)

        assert not path.exists()
        assert not capabilities.verify(SESSION, token)


@pytest.mark.asyncio
class TestRegistration:
    async def test_a_valid_identity_registers_durably(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        seat(bindings)

        sidecar = await registered_sidecar(hub, capabilities)

        row = database.execute(
            "SELECT project_key, cell_id, profile_alias, generation "
            "FROM channel_registrations "
            "WHERE session_id = ? AND state = 'active'",
            (SESSION,),
        ).fetchone()
        assert row is not None
        assert str(row["project_key"]) == "demo"
        assert int(row["generation"]) == 1
        assert hub.registered_sessions() == frozenset({SESSION})
        await sidecar.close()

    async def test_a_registration_records_the_peer_pid_the_hub_read(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """INFRA-261 packet 2 (Sol correction b0e470e9): a
        registration's ``peer_pid`` column must carry exactly the
        value the hub's own (injectable) peer-pid reader returned for
        that connection -- the durable evidence later reconnect
        verification correlates on."""

        seat(bindings)

        async with running_hub(
            database,
            bindings,
            capabilities,
            socket_path,
            peer_pid=sequence_pids(4321),
        ) as hub:
            sidecar = await registered_sidecar(hub, capabilities)

            row = database.execute(
                "SELECT peer_pid FROM channel_registrations "
                "WHERE session_id = ? AND state = 'active'",
                (SESSION,),
            ).fetchone()
            assert row is not None
            assert int(row["peer_pid"]) == 4321
            await sidecar.close()

    async def test_a_registration_records_null_peer_pid_when_unproven(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """A peer-pid reader that cannot prove a pid (returns ``None``)
        durably records ``NULL`` -- never a guessed or fallback value."""

        seat(bindings)

        async with running_hub(
            database,
            bindings,
            capabilities,
            socket_path,
            peer_pid=sequence_pids(None),
        ) as hub:
            sidecar = await registered_sidecar(hub, capabilities)

            row = database.execute(
                "SELECT peer_pid FROM channel_registrations "
                "WHERE session_id = ? AND state = 'active'",
                (SESSION,),
            ).fetchone()
            assert row is not None
            assert row["peer_pid"] is None
            await sidecar.close()

    async def test_a_registration_records_the_seat_pid_the_hub_derived(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """INFRA-261 packet 2 (Sol correction 96edd345): a
        registration's ``seat_pid`` column must carry exactly the
        value the hub's own (injectable) ``parent_pid`` collaborator
        derived from that connection's ``peer_pid`` -- the durable
        evidence ``lead_restart``'s reconnect verification positively
        correlates against the live root it observes, rather than
        merely against row novelty."""

        seat(bindings)

        def _parent_pid(pid: int) -> int | None:
            assert pid == 4321, f"unexpected peer_pid {pid!r}"
            return 9999

        async with running_hub(
            database,
            bindings,
            capabilities,
            socket_path,
            peer_pid=sequence_pids(4321),
            parent_pid=_parent_pid,
        ) as hub:
            sidecar = await registered_sidecar(hub, capabilities)

            row = database.execute(
                "SELECT peer_pid, seat_pid FROM channel_registrations "
                "WHERE session_id = ? AND state = 'active'",
                (SESSION,),
            ).fetchone()
            assert row is not None
            assert int(row["peer_pid"]) == 4321
            assert int(row["seat_pid"]) == 9999
            await sidecar.close()

    async def test_a_registration_records_null_seat_pid_when_unknown(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """A ``parent_pid`` collaborator that cannot prove the peer's
        parent (returns ``None`` -- the peer already gone, insufficient
        privilege, a zombie) durably records ``NULL`` -- never a
        guessed or fallback value."""

        seat(bindings)

        async with running_hub(
            database,
            bindings,
            capabilities,
            socket_path,
            peer_pid=sequence_pids(4321),
            parent_pid=lambda _pid: None,
        ) as hub:
            sidecar = await registered_sidecar(hub, capabilities)

            row = database.execute(
                "SELECT seat_pid FROM channel_registrations "
                "WHERE session_id = ? AND state = 'active'",
                (SESSION,),
            ).fetchone()
            assert row is not None
            assert row["seat_pid"] is None
            await sidecar.close()

    async def test_a_registration_records_null_seat_pid_when_peer_pid_unproven(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """``parent_pid`` is never even asked when ``peer_pid`` itself
        is unproven -- there is no pid to derive a parent from; the
        row's ``seat_pid`` is durably ``NULL`` exactly like its
        ``peer_pid``."""

        seat(bindings)

        def _forbidden_parent_pid(pid: int) -> int | None:
            raise AssertionError(
                f"parent_pid must not be called for peer_pid {pid!r}"
            )

        async with running_hub(
            database,
            bindings,
            capabilities,
            socket_path,
            peer_pid=sequence_pids(None),
            parent_pid=_forbidden_parent_pid,
        ) as hub:
            sidecar = await registered_sidecar(hub, capabilities)

            row = database.execute(
                "SELECT peer_pid, seat_pid FROM channel_registrations "
                "WHERE session_id = ? AND state = 'active'",
                (SESSION,),
            ).fetchone()
            assert row is not None
            assert row["peer_pid"] is None
            assert row["seat_pid"] is None
            await sidecar.close()

    @pytest.mark.parametrize(
        ("overrides", "reason_fragment"),
        [
            ({"proto": 2}, "protocol"),
            ({"project": ""}, "incomplete"),
            ({"generation": "1"}, "integer"),
            ({"capability": "f" * 64}, "capability"),
            ({"cell_id": "cell-other"}, "no active or staged seat binding"),
            ({"session_id": "66666666-7777-4888-9999-000000000000"}, "capability"),
            ({"project": "other"}, "identity mismatch"),
            ({"profile": "max-c"}, "identity mismatch"),
            ({"generation": 7}, "stale"),
        ],
    )
    async def test_mismatched_identities_are_refused_and_closed(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
        overrides: dict[str, object],
        reason_fragment: str,
    ) -> None:
        seat(bindings)
        capability = issued_capability(capabilities)

        sidecar = await Sidecar.connect(hub.socket_path)
        await sidecar.send(register_message(capability, **overrides))
        reply = await sidecar.receive()

        assert reply["op"] == "refused"
        assert reason_fragment in str(reply["reason"])
        assert capability not in json.dumps(reply)
        await sidecar.expect_closed()
        assert hub.registered_sessions() == frozenset()
        active = database.scalar(
            "SELECT COUNT(*) FROM channel_registrations WHERE state = 'active'"
        )
        assert active == 0
        await sidecar.close()

    async def test_a_non_classic_seat_is_refused(
        self,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        seat(bindings, classic=False)

        sidecar = await Sidecar.connect(hub.socket_path)
        await sidecar.send(register_message(issued_capability(capabilities)))
        reply = await sidecar.receive()

        assert reply["op"] == "refused"
        assert "classic" in str(reply["reason"])
        await sidecar.close()

    async def test_a_staged_replacement_seat_registers_under_a_live_permit(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        """INFRA-302: the hub's registration lookup is ``lead_seat_for``
        -- the active seat, or (with no active binding of its own) the
        exact staged visible-takeover replacement a real, acknowledged
        handoff and live execution permit name. The incumbent's own
        registration still works while the replacement sits staged
        beside it."""

        seat(bindings)
        seed_active_cell(database)
        stage_replacement_binding(bindings, ref=LEAD_2)
        stage_takeover_permit(database)

        replacement = await Sidecar.connect(hub.socket_path)
        await replacement.send(
            register_message(
                issued_capability(capabilities, session_id=SESSION_2),
                session_id=SESSION_2,
                profile="max-c",
                generation=2,
            )
        )
        reply = await replacement.receive()
        assert reply == {"op": "registered", "proto": 1}
        await replacement.close()

        incumbent = await Sidecar.connect(hub.socket_path)
        await incumbent.send(register_message(issued_capability(capabilities)))
        incumbent_reply = await incumbent.receive()
        assert incumbent_reply == {"op": "registered", "proto": 1}
        await incumbent.close()

    async def test_a_staged_replacement_with_a_revoked_permit_is_refused(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        seat(bindings)
        seed_active_cell(database)
        stage_replacement_binding(bindings, ref=LEAD_2)
        _acknowledged, permit, permits = stage_takeover_permit(database)
        permits.revoke(permit.permit_id, reason="test: superseded")

        sidecar = await Sidecar.connect(hub.socket_path)
        await sidecar.send(
            register_message(
                issued_capability(capabilities, session_id=SESSION_2),
                session_id=SESSION_2,
                profile="max-c",
                generation=2,
            )
        )
        reply = await sidecar.receive()

        assert reply["op"] == "refused"
        assert "no active or staged seat binding" in str(reply["reason"])
        await sidecar.expect_closed()
        await sidecar.close()

    async def test_a_foreign_session_is_refused_beside_a_staged_replacement(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        """A session that is neither the active incumbent nor the exact
        staged replacement never resolves -- never a session-ordered
        fallback."""

        seat(bindings)
        seed_active_cell(database)
        stage_replacement_binding(bindings, ref=LEAD_2)
        stage_takeover_permit(database)
        foreign_session = "44444444-5555-4666-8777-888888888888"

        sidecar = await Sidecar.connect(hub.socket_path)
        await sidecar.send(
            register_message(
                issued_capability(capabilities, session_id=foreign_session),
                session_id=foreign_session,
                profile="max-c",
                generation=1,
            )
        )
        reply = await sidecar.receive()

        assert reply["op"] == "refused"
        assert "no active or staged seat binding" in str(reply["reason"])
        await sidecar.close()

    async def test_free_form_and_oversized_lines_close_the_connection(
        self,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        seat(bindings)

        chatty = await Sidecar.connect(hub.socket_path)
        await chatty.send({"op": "chat", "text": "hello hub"})
        await chatty.expect_closed()
        await chatty.close()

        oversized = await Sidecar.connect(hub.socket_path)
        await oversized.send_raw(b"x" * 5000 + b"\n")
        await oversized.expect_closed()
        await oversized.close()

        assert hub.registered_sessions() == frozenset()


@pytest.mark.asyncio
class TestOwnership:
    """INFRA-255: only the role-owning lead process holds the lead
    channel.

    Observed live: Claude Code re-spawns the identical
    ``hermes-control`` sidecar config -- same project/cell/session/
    profile/generation/capability -- for a lead AND every one of its
    subagents. ``_refuse_registration``'s identity checks pass for
    both, so without a process-ownership check the hub's ordinary
    supersede logic lets them displace each other forever.
    """

    async def test_a_distinct_live_pid_same_generation_is_refused_leaving_no_trace(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        seat(bindings)
        operations = ControlOperations(database, events=EventStore(database))
        async with running_hub(
            database,
            bindings,
            capabilities,
            socket_path,
            control=operations,
            peer_pid=sequence_pids(100, 200),
        ) as hub:
            lead = await registered_sidecar(hub, capabilities)

            for _ in range(5):
                subagent = await Sidecar.connect(hub.socket_path)
                await subagent.send(register_message(issued_capability(capabilities)))
                reply = await subagent.receive()
                assert reply == {
                    "op": "refused",
                    "reason": "duplicate live registration",
                }
                await subagent.expect_closed()
                await subagent.close()

            assert hub.registered_sessions() == frozenset({SESSION})
            rows = database.execute(
                "SELECT state FROM channel_registrations WHERE session_id = ?",
                (SESSION,),
            ).fetchall()
            assert [str(row["state"]) for row in rows] == ["active"]
            assert (
                database.scalar(
                    "SELECT COUNT(*) FROM events WHERE event_type = 'channel.closed'"
                )
                == 0
            )
            kinds = {
                receipt.kind for receipt in operations.pending_for_session(SESSION)
            }
            assert "channel.reregistered" not in kinds

            await lead.close()

    async def test_the_same_peer_pid_reconnecting_still_supersedes(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        seat(bindings)
        async with running_hub(
            database,
            bindings,
            capabilities,
            socket_path,
            peer_pid=sequence_pids(100, 100),
        ) as hub:
            first = await registered_sidecar(hub, capabilities)
            first_id = active_registration_id(database)

            second = await registered_sidecar(hub, capabilities)

            await first.expect_closed()
            row = registration_row(database, first_id)
            assert str(row["state"]) == "superseded"
            assert str(row["close_reason"]) == "superseded"
            [payload] = close_events(database, first_id)
            assert payload["close_reason"] == "superseded"
            assert hub.registered_sessions() == frozenset({SESSION})
            await second.close()

    async def test_a_dead_prior_writer_still_supersedes_even_with_a_distinct_pid(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """A genuinely dead transport is never mistaken for a live
        conflict, no matter what the new connection's proven pid is --
        ``_ownership_conflict`` returns before it ever looks at
        identity once ``prior_writer.is_closing()``."""

        seat(bindings)
        async with running_hub(
            database,
            bindings,
            capabilities,
            socket_path,
            peer_pid=sequence_pids(100, 200),
        ) as hub:
            first = await registered_sidecar(hub, capabilities)
            first_id = active_registration_id(database)

            hub._connections[SESSION] = _DeadWriter()  # type: ignore[assignment]

            second = await registered_sidecar(hub, capabilities)

            row = registration_row(database, first_id)
            assert str(row["state"]) == "superseded"
            assert str(row["close_reason"]) == "replaced_dead"
            [payload] = close_events(database, first_id)
            assert payload["close_reason"] == "replaced_dead"

            await second.close()
            await first.close()

    async def test_a_strictly_newer_generation_from_a_different_pid_supersedes(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        seat(bindings)
        async with running_hub(
            database,
            bindings,
            capabilities,
            socket_path,
            peer_pid=sequence_pids(100, 200),
        ) as hub:
            lead = await registered_sidecar(hub, capabilities)
            first_id = active_registration_id(database)

            new_generation = advance_generation(bindings)
            assert new_generation == 2

            relaunched = await Sidecar.connect(hub.socket_path)
            await relaunched.send(
                register_message(
                    issued_capability(capabilities), generation=new_generation
                )
            )
            reply = await relaunched.receive()
            assert reply == {"op": "registered", "proto": 1}

            await lead.expect_closed()
            row = registration_row(database, first_id)
            assert str(row["state"]) == "superseded"
            assert str(row["close_reason"]) == "superseded"
            active = database.execute(
                "SELECT generation FROM channel_registrations "
                "WHERE session_id = ? AND state = 'active'",
                (SESSION,),
            ).fetchone()
            assert int(active["generation"]) == new_generation

            await relaunched.close()

    async def test_an_unknown_pid_on_either_side_falls_back_and_journals_once(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        seat(bindings)
        async with running_hub(
            database,
            bindings,
            capabilities,
            socket_path,
            peer_pid=sequence_pids(100, None),
        ) as hub:
            first = await registered_sidecar(hub, capabilities)

            second = await registered_sidecar(hub, capabilities)
            await first.expect_closed()

            third = await registered_sidecar(hub, capabilities)
            await second.expect_closed()

            rows = database.execute(
                "SELECT payload_json FROM events "
                "WHERE event_type = 'channel.ownership_unproven'"
            ).fetchall()
            assert len(rows) == 1
            payload = json.loads(str(rows[0]["payload_json"]))
            assert payload == {"session_id": SESSION}

            await third.close()

    async def test_a_child_peer_connecting_first_after_fresh_start_is_refused_without_a_trace(  # noqa: E501
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """INFRA-255 correction 2ce744d2, Merger correction d615458d:
        a subagent's inherited sidecar copy connecting BEFORE the real
        lead -- the classic shape of the ``~184k`` production
        incident, since nothing is registered yet to compare against
        -- still gets refused, and leaves no durable trace of the
        attempt. This drives the REAL ``seat_process_proof`` predicate
        through an injected fake process lineage (not a pid->bool
        fake): the child's own live ancestry is sidecar, then a
        background-worker process, then the role-owning claude for
        SESSION farther up -- the exact documented child topology the
        Merger finding named -- and it must still be refused because
        only the peer's direct parent (the worker) is evidence."""

        seat(bindings)
        seed_packets(database)
        events_before = database.scalar("SELECT COUNT(*) FROM events")
        async with running_hub(
            database,
            bindings,
            capabilities,
            socket_path,
            peer_pid=sequence_pids(900, 100),
            seat_proof=seat_proof_over_fake_lineage(
                {
                    900: (SIDECAR_ARGV, BACKGROUND_WORKER_ARGV, SEAT_CLAUDE_ARGV),
                    100: (SIDECAR_ARGV, SEAT_CLAUDE_ARGV),
                }
            ),
        ) as hub:
            status = await hub.publish(
                kind="HERMES_CORRECTION_READY",
                packet_id=CORRECTION_ID,
                cell_id="cell-demo",
                session_id=SESSION,
            )
            assert status == "pending"

            child = await Sidecar.connect(hub.socket_path)
            await child.send(register_message(issued_capability(capabilities)))
            reply = await child.receive()
            assert reply == {"op": "refused", "reason": SEAT_PROCESS_REFUSAL}
            await child.expect_closed()
            await child.close()

            assert (
                database.scalar(
                    "SELECT COUNT(*) FROM channel_registrations "
                    "WHERE session_id = ?",
                    (SESSION,),
                )
                == 0
            )
            assert database.scalar("SELECT COUNT(*) FROM events") == events_before
            assert (
                database.scalar(
                    "SELECT COUNT(*) FROM control_operations "
                    "WHERE session_id = ? AND kind = 'channel.blocked'",
                    (SESSION,),
                )
                == 0
            )
            assert (
                database.scalar(
                    "SELECT state FROM channel_events WHERE packet_id = ?",
                    (CORRECTION_ID,),
                )
                == "pending"
            )

            lead = await registered_sidecar(hub, capabilities)
            rows = database.execute(
                "SELECT state FROM channel_registrations WHERE session_id = ?",
                (SESSION,),
            ).fetchall()
            assert [str(row["state"]) for row in rows] == ["active"]

            replay = await lead.receive()
            assert replay["op"] == "event"
            assert replay["kind"] == "HERMES_CORRECTION_READY"
            assert replay["packet_id"] == CORRECTION_ID
            assert replay["session_id"] == SESSION

            await lead.close()

    async def test_a_child_peer_connecting_first_after_hub_restart_is_refused_without_a_trace(  # noqa: E501
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """The packet's red test: a hub restart resets ``_connections``
        and ``_connection_identity`` to empty, so without INFRA-255's
        seat-process proof the FIRST registration after the restart is
        accepted on faith no matter who sends it. A child sidecar that
        wins the race to reconnect first must still be refused, and
        the genuine lead's own sidecar must still register afterward.

        Merger correction d615458d: this drives the REAL
        ``seat_process_proof`` predicate through an injected fake
        process lineage rather than a pid->bool fake -- the child's
        live ancestry is sidecar, then a background-worker process,
        then the role-owning claude for SESSION farther up, which
        must still be refused since only its direct parent (the
        worker) is evidence."""

        seat(bindings)
        peer_pid = sequence_pids(100, 900, 101)
        proof = seat_proof_over_fake_lineage(
            {
                100: (SIDECAR_ARGV, SEAT_CLAUDE_ARGV),
                900: (SIDECAR_ARGV, BACKGROUND_WORKER_ARGV, SEAT_CLAUDE_ARGV),
                101: (SIDECAR_ARGV, SEAT_CLAUDE_ARGV),
            }
        )

        first = hub_for(
            database,
            bindings,
            capabilities,
            socket_path,
            peer_pid=peer_pid,
            seat_proof=proof,
        )
        await first.start()
        lead = await registered_sidecar(first, capabilities)
        first_id = active_registration_id(database)
        await lead.close()
        await first.stop()

        pre_restart_row = registration_row(database, first_id)
        assert str(pre_restart_row["state"]) == "closed"
        assert str(pre_restart_row["close_reason"]) == "hub_stopped"

        seed_packets(database)
        registrations_before = database.scalar(
            "SELECT COUNT(*) FROM channel_registrations WHERE session_id = ?",
            (SESSION,),
        )
        events_before = database.scalar("SELECT COUNT(*) FROM events")

        second = hub_for(
            database,
            bindings,
            capabilities,
            socket_path,
            peer_pid=peer_pid,
            seat_proof=proof,
        )
        await second.start()
        try:
            status = await second.publish(
                kind="HERMES_CORRECTION_READY",
                packet_id=CORRECTION_ID,
                cell_id="cell-demo",
                session_id=SESSION,
            )
            assert status == "pending"

            child = await Sidecar.connect(second.socket_path)
            await child.send(register_message(issued_capability(capabilities)))
            reply = await child.receive()
            assert reply == {"op": "refused", "reason": SEAT_PROCESS_REFUSAL}
            await child.expect_closed()
            await child.close()

            assert (
                database.scalar(
                    "SELECT COUNT(*) FROM channel_registrations "
                    "WHERE session_id = ?",
                    (SESSION,),
                )
                == registrations_before
            )
            assert database.scalar("SELECT COUNT(*) FROM events") == events_before
            assert (
                database.scalar(
                    "SELECT state FROM channel_events WHERE packet_id = ?",
                    (CORRECTION_ID,),
                )
                == "pending"
            )

            lead_sidecar = await registered_sidecar(second, capabilities)
            active_rows = database.execute(
                "SELECT registration_id FROM channel_registrations "
                "WHERE session_id = ? AND state = 'active'",
                (SESSION,),
            ).fetchall()
            assert len(active_rows) == 1

            pre_restart_row = registration_row(database, first_id)
            assert str(pre_restart_row["state"]) == "closed"
            assert str(pre_restart_row["close_reason"]) == "hub_stopped"

            replay = await lead_sidecar.receive()
            assert replay["op"] == "event"
            assert replay["kind"] == "HERMES_CORRECTION_READY"
            assert replay["packet_id"] == CORRECTION_ID
            assert replay["session_id"] == SESSION

            await lead_sidecar.close()
        finally:
            await second.stop()

    async def test_the_seat_own_sidecar_reconnecting_and_a_newer_generation_still_supersede_once(  # noqa: E501
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """The genuine seat's own sidecar -- proven by lineage on every
        registration, not merely dedup'd by pid -- still reconnects
        and relaunches to a newer generation exactly as before this
        correction, and each supersede happens exactly once."""

        seat(bindings)
        async with running_hub(
            database,
            bindings,
            capabilities,
            socket_path,
            peer_pid=sequence_pids(100, 101, 102),
            seat_proof=proofs_by_pid({100: True, 101: True, 102: True}),
        ) as hub:
            first = await registered_sidecar(hub, capabilities)
            first_id = active_registration_id(database)

            # A dead-prior reconnect (mirrors
            # ``test_a_dead_prior_writer_still_supersedes_even_with_a_
            # distinct_pid``): deterministic, no race against the
            # first connection's own disconnect handling.
            hub._connections[SESSION] = _DeadWriter()  # type: ignore[assignment]

            second = await registered_sidecar(hub, capabilities)
            second_id = active_registration_id(database)

            first_row = registration_row(database, first_id)
            assert str(first_row["state"]) == "superseded"
            assert str(first_row["close_reason"]) == "replaced_dead"

            new_generation = advance_generation(bindings)
            assert new_generation == 2

            third = await Sidecar.connect(hub.socket_path)
            await third.send(
                register_message(
                    issued_capability(capabilities), generation=new_generation
                )
            )
            reply = await third.receive()
            assert reply == {"op": "registered", "proto": 1}

            await second.expect_closed()
            second_row = registration_row(database, second_id)
            assert str(second_row["state"]) == "superseded"
            assert str(second_row["close_reason"]) == "superseded"

            # Both the dead-prior reconnect and a genuine live supersede
            # land on the shared ``state = 'superseded'`` value (only
            # ``close_reason`` tells them apart -- see
            # ``migrations/0033_channel_hub.sql``), so a single-row
            # check here is only meaningful against the reason that is
            # unique to THIS step: the generation bump must supersede
            # 101 exactly once, not twice.
            live_superseded_count = database.scalar(
                "SELECT COUNT(*) FROM channel_registrations "
                "WHERE session_id = ? AND state = 'superseded' "
                "AND close_reason = 'superseded'",
                (SESSION,),
            )
            assert live_superseded_count == 1

            await third.close()
            await first.close()

    async def test_an_unprovable_lineage_falls_back_and_journals_once(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """A lineage that cannot be read at all (``None``) must never
        itself starve a genuine registration: it journals exactly one
        operator signal per session and falls back to the pre-existing
        behaviour, same as an unprovable pid does in
        ``_ownership_conflict``. The dead-prior writer keeps the
        second registration's own supersede deterministic -- it is
        ``_ownership_conflict``'s independent pid comparison, not the
        seat-process verdict, that decides whether a still-live prior
        connection may be displaced."""

        seat(bindings)
        async with running_hub(
            database,
            bindings,
            capabilities,
            socket_path,
            peer_pid=sequence_pids(100, 200),
            seat_proof=proofs_by_pid({100: None, 200: None}),
        ) as hub:
            first = await registered_sidecar(hub, capabilities)

            hub._connections[SESSION] = _DeadWriter()  # type: ignore[assignment]

            second = await registered_sidecar(hub, capabilities)

            rows = database.execute(
                "SELECT payload_json FROM events "
                "WHERE event_type = 'channel.ownership_unproven'"
            ).fetchall()
            assert len(rows) == 1
            payload = json.loads(str(rows[0]["payload_json"]))
            assert payload == {"session_id": SESSION}

            await second.close()
            await first.close()


class TestSeatProcessProof:
    """Pure-function coverage of ``seat_process_proof`` (INFRA-255
    correction 2ce744d2), against a fake lineage reader -- no hub, no
    sockets, no real OS processes."""

    OTHER_SESSION = "22222222-3333-4333-9444-666666666666"

    SIDECAR_ARGV = ("/opt/homebrew/bin/node", "/opt/hermes-control/dist/main.js")

    SEAT_ARGV = (
        "/Users/x/.local/bin/claude",
        "--settings",
        "{}",
        "--session-id",
        SESSION,
        "--resume-fake",
    )

    def test_a_direct_claude_parent_naming_the_session_proves_ownership(self) -> None:
        def lineage(pid: int) -> tuple[tuple[str, ...], ...] | None:
            assert pid == 4242
            return (self.SIDECAR_ARGV, self.SEAT_ARGV)

        assert (
            seat_process_proof(4242, SESSION, None, lineage=lineage) is True
        )

    def test_a_parent_claude_naming_a_different_session_is_refused(self) -> None:
        foreign_seat_argv = (
            "/Users/x/.local/bin/claude",
            "--settings",
            "{}",
            "--session-id",
            self.OTHER_SESSION,
            "--resume-fake",
        )

        def lineage(pid: int) -> tuple[tuple[str, ...], ...] | None:
            return (self.SIDECAR_ARGV, foreign_seat_argv)

        assert seat_process_proof(4242, SESSION, None, lineage=lineage) is False

    def test_a_worker_parent_with_a_grandparent_claude_for_another_session_is_refused(
        self,
    ) -> None:
        worker_argv = ("/opt/homebrew/bin/node", "worker.js")
        grandparent_argv = (
            "/Users/x/.local/bin/claude",
            "--resume",
            self.OTHER_SESSION,
        )

        def lineage(pid: int) -> tuple[tuple[str, ...], ...] | None:
            return (self.SIDECAR_ARGV, worker_argv, grandparent_argv)

        assert seat_process_proof(4242, SESSION, None, lineage=lineage) is False

    def test_a_matching_seat_claude_behind_a_background_worker_is_not_the_seat(
        self,
    ) -> None:
        """Merger correction d615458d: the documented child topology --
        sidecar, then a background-worker process, then the
        role-owning claude farther up -- must be REFUSED. The earlier
        cut of this predicate searched every ancestor and wrongly
        proved this shape; only the peer's direct parent may decide
        ownership, and here that direct parent is the worker, not
        claude."""

        worker_argv = ("/opt/homebrew/bin/node", "worker.js")

        def lineage(pid: int) -> tuple[tuple[str, ...], ...] | None:
            return (self.SIDECAR_ARGV, worker_argv, self.SEAT_ARGV)

        assert seat_process_proof(4242, SESSION, None, lineage=lineage) is False

    def test_a_matching_seat_claude_as_the_direct_parent_still_proves_ownership(
        self,
    ) -> None:
        """Sibling of the background-worker case above: the SAME
        matching claude launch, but as the peer's direct parent rather
        than behind a worker, still proves ownership."""

        def lineage(pid: int) -> tuple[tuple[str, ...], ...] | None:
            return (self.SIDECAR_ARGV, self.SEAT_ARGV)

        assert seat_process_proof(4242, SESSION, None, lineage=lineage) is True

    def test_a_matching_seat_claude_two_hops_behind_another_sessions_claude_is_refused(
        self,
    ) -> None:
        """A matching claude two hops up, with a DIFFERENT session's
        claude sitting as the direct parent, must be refused -- the
        direct parent is what is examined, and it names the wrong
        session, regardless of what qualifies further up the chain."""

        other_session_argv = (
            "/Users/x/.local/bin/claude",
            "--resume",
            self.OTHER_SESSION,
        )

        def lineage(pid: int) -> tuple[tuple[str, ...], ...] | None:
            return (self.SIDECAR_ARGV, other_session_argv, self.SEAT_ARGV)

        assert seat_process_proof(4242, SESSION, None, lineage=lineage) is False

    def test_the_session_id_must_be_the_selector_flags_own_slot(self) -> None:
        embedded_argv = (
            "/Users/x/.local/bin/claude",
            "--settings",
            f"/tmp/{SESSION}/settings.json",
        )

        def lineage(pid: int) -> tuple[tuple[str, ...], ...] | None:
            return (self.SIDECAR_ARGV, embedded_argv)

        assert seat_process_proof(4242, SESSION, None, lineage=lineage) is False

    def test_an_unreadable_lineage_is_unprovable_not_refused(self) -> None:
        def lineage(pid: int) -> tuple[tuple[str, ...], ...] | None:
            return None

        assert seat_process_proof(4242, SESSION, None, lineage=lineage) is None

    def test_an_anchor_requires_the_ancestors_argv_to_match_its_template(
        self,
    ) -> None:
        def lineage(pid: int) -> tuple[tuple[str, ...], ...] | None:
            return (self.SIDECAR_ARGV, self.SEAT_ARGV)

        matching_anchor = types.SimpleNamespace(launch_argv_template=self.SEAT_ARGV)
        assert (
            seat_process_proof(4242, SESSION, matching_anchor, lineage=lineage)
            is True
        )

        mismatched_template = (*self.SEAT_ARGV, "--extra-flag")
        mismatched_anchor = types.SimpleNamespace(
            launch_argv_template=mismatched_template
        )
        assert (
            seat_process_proof(4242, SESSION, mismatched_anchor, lineage=lineage)
            is False
        )

    # INFRA-263 (reopened, 2026-09-09): once ``ChannelTrustAnchors.
    # rebind`` has migrated an anchor's template from the pre-INFRA-291
    # wrapper-launched shape to the managed shape (a proven
    # ``wrapper_settings_retired`` rotation), the hub's own ownership
    # proof is unchanged -- it still compares the peer's parent argv
    # against whatever template the anchor currently carries, with no
    # substitution of its own. These two cases show the hub never
    # applies the retirement substitution itself: it only ever sees
    # the effect of a migration ``rebind`` already made durable.

    MANAGED_PARENT_ARGV = (
        "/Users/x/.local/bin/claude",
        "--resume",
        SESSION,
        "--dangerously-skip-permissions",
        "--mcp-config",
        f"/state/mcp/{SESSION}.mcp.json",
    )

    WRAPPER_SHAPED_TEMPLATE = (
        "/Users/x/.local/bin/claude",
        "--settings",
        "{}",
        "--session-id",
        SESSION,
        "--dangerously-skip-permissions",
        "--mcp-config",
        f"/state/mcp/{SESSION}.mcp.json",
    )

    def test_a_managed_parent_matches_an_already_migrated_anchor_template(
        self,
    ) -> None:
        """A peer's managed-launch parent argv against an anchor whose
        template ``rebind`` already migrated to the managed shape is
        ordinary exact-template ownership proof."""

        def lineage(pid: int) -> tuple[tuple[str, ...], ...] | None:
            return (self.SIDECAR_ARGV, self.MANAGED_PARENT_ARGV)

        migrated_anchor = types.SimpleNamespace(
            launch_argv_template=self.MANAGED_PARENT_ARGV
        )
        assert (
            seat_process_proof(4242, SESSION, migrated_anchor, lineage=lineage)
            is True
        )

    def test_a_managed_parent_does_not_match_an_un_migrated_wrapper_shaped_anchor(
        self,
    ) -> None:
        """The SAME managed-launch parent argv against the anchor's
        PRE-migration wrapper-shaped template (still carrying the
        retired cmux ``--settings`` pair) is ordinary drift here: the
        hub never applies the ``wrapper_settings_retired``
        substitution itself -- only ``ChannelTrustAnchors.rebind`` may
        migrate the trusted template, and until it has, the
        un-migrated anchor still refuses."""

        def lineage(pid: int) -> tuple[tuple[str, ...], ...] | None:
            return (self.SIDECAR_ARGV, self.MANAGED_PARENT_ARGV)

        un_migrated_anchor = types.SimpleNamespace(
            launch_argv_template=self.WRAPPER_SHAPED_TEMPLATE
        )
        assert (
            seat_process_proof(4242, SESSION, un_migrated_anchor, lineage=lineage)
            is False
        )

    # INFRA-491 (2026-09-22 restart onto Opus 5.5): the Builder anchor
    # pinned ``--model fable``; relaunching the same session with
    # ``--model opus`` parked the sidecar on "peer is not the seat
    # process". The model is operator policy, not seat identity.

    @staticmethod
    def _seat_argv(*head: str, model: str = "fable") -> tuple[str, ...]:
        return (
            "/Users/x/.local/bin/claude",
            *head,
            "--resume",
            SESSION,
            "--dangerously-skip-permissions",
            "--model",
            model,
            "--mcp-config",
            f"/state/mcp/{SESSION}.mcp.json",
            "--dangerously-load-development-channels",
            "server:harness-control",
        )

    def _proof(
        self, parent: tuple[str, ...], template: tuple[str, ...]
    ) -> bool | None:
        def lineage(pid: int) -> tuple[tuple[str, ...], ...] | None:
            return (self.SIDECAR_ARGV, parent)

        anchor = types.SimpleNamespace(launch_argv_template=template)
        return seat_process_proof(4242, SESSION, anchor, lineage=lineage)

    @pytest.mark.parametrize("model", ["opus", "claude-opus-5-5", "sonnet"])
    def test_a_seat_relaunched_with_a_different_model_passes_the_proof(
        self, model: str
    ) -> None:
        assert self._proof(self._seat_argv(model=model), self._seat_argv()) is True

    def test_the_review_lane_model_argv_passes_its_own_anchor_across_models(
        self,
    ) -> None:
        """INFRA-495's managed Reviewer launch appends ``--model opus``
        and a materialized instructions file; the same free model slot
        holds for that shape, and an unchanged relaunch stays exact."""

        prompt = ("--append-system-prompt-file", "/state/packages/abc/instructions.md")
        anchored = self._seat_argv(model="opus")[:7] + prompt + self._seat_argv()[7:]
        relaunched = (
            self._seat_argv(model="sonnet")[:7] + prompt + self._seat_argv()[7:]
        )
        assert self._proof(anchored, anchored) is True
        assert self._proof(relaunched, anchored) is True

    def test_the_model_slot_stays_bounded(self) -> None:
        template = self._seat_argv()
        # The flag must still be present at the same position.
        without = tuple(t for t in template if t not in ("--model", "fable"))
        assert self._proof(without, template) is False
        assert self._proof(template, without) is False
        # The value must still be a safe bare argument.
        assert self._proof(self._seat_argv(model="opus;id"), template) is False
        assert self._proof(self._seat_argv(model="--effort"), template) is False
        # Only the value after ``--model`` is free; any other flag's
        # value (or the flag itself) is still exact.
        other = self._seat_argv("--effort", "high")
        assert self._proof(self._seat_argv("--effort", "low"), other) is False
        swapped = tuple("--agent" if t == "--model" else t for t in template)
        assert self._proof(swapped, template) is False


@pytest.mark.asyncio
class TestDelivery:
    async def test_a_publish_with_no_channel_stays_durably_pending(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        seed_packets(database)

        status = await hub.publish(
            kind="HERMES_CORRECTION_READY",
            packet_id=CORRECTION_ID,
            cell_id="cell-demo",
            session_id=SESSION,
        )

        assert status == "pending"
        state = database.scalar(
            "SELECT state FROM channel_events WHERE packet_id = ?",
            (CORRECTION_ID,),
        )
        assert str(state) == "pending"

    async def test_registration_replays_the_pending_event_and_ack_lands(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        seat(bindings)
        seed_packets(database)
        await hub.publish(
            kind="HERMES_CORRECTION_READY",
            packet_id=CORRECTION_ID,
            cell_id="cell-demo",
            session_id=SESSION,
        )

        sidecar = await registered_sidecar(hub, capabilities)
        event = await sidecar.receive()

        assert event["op"] == "event"
        assert event["kind"] == "HERMES_CORRECTION_READY"
        assert event["packet_id"] == CORRECTION_ID
        assert event["session_id"] == SESSION

        await sidecar.send(
            {
                "op": "ack",
                "event_id": event["event_id"],
                "packet_id": CORRECTION_ID,
                "session_id": SESSION,
            }
        )
        reply = await sidecar.receive()
        assert reply == {"op": "ack_ok", "event_id": event["event_id"]}
        state = database.scalar(
            "SELECT state FROM channel_events WHERE event_id = ?",
            (event["event_id"],),
        )
        assert str(state) == "acked"
        await sidecar.close()

    async def test_a_live_channel_receives_the_publish_immediately(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        seat(bindings)
        seed_packets(database)
        sidecar = await registered_sidecar(hub, capabilities)

        status = await hub.publish(
            kind="HERMES_CORRECTION_READY",
            packet_id=CORRECTION_ID,
            cell_id="cell-demo",
            session_id=SESSION,
        )
        event = await sidecar.receive()

        assert status == "published"
        assert event["packet_id"] == CORRECTION_ID
        await sidecar.close()

    async def test_repeated_publish_pass_does_not_repeat_visible_event(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        seat(bindings)
        seed_packets(database)
        sidecar = await registered_sidecar(hub, capabilities)

        first = await hub.publish(
            kind="HERMES_CORRECTION_READY",
            packet_id=CORRECTION_ID,
            cell_id="cell-demo",
            session_id=SESSION,
        )
        event = await sidecar.receive()
        second = await hub.publish(
            kind="HERMES_CORRECTION_READY",
            packet_id=CORRECTION_ID,
            cell_id="cell-demo",
            session_id=SESSION,
        )

        assert first == "published"
        assert second == "deduplicated"
        assert event["packet_id"] == CORRECTION_ID
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(sidecar.reader.readline(), timeout=0.3)
        assert database.scalar(
            "SELECT attempts FROM channel_events WHERE event_id = ?",
            (event["event_id"],),
        ) == 1
        await sidecar.close()

    async def test_duplicate_and_foreign_acks_change_nothing(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        seat(bindings)
        seed_packets(database)
        await hub.publish(
            kind="HERMES_CORRECTION_READY",
            packet_id=CORRECTION_ID,
            cell_id="cell-demo",
            session_id=SESSION,
        )
        sidecar = await registered_sidecar(hub, capabilities)
        event = await sidecar.receive()
        event_id = event["event_id"]

        wrong_session = {
            "op": "ack",
            "event_id": event_id,
            "packet_id": CORRECTION_ID,
            "session_id": "66666666-7777-4888-9999-000000000000",
        }
        wrong_packet = {
            "op": "ack",
            "event_id": event_id,
            "packet_id": "c" * 32,
            "session_id": SESSION,
        }
        for refusal in (wrong_session, wrong_packet):
            await sidecar.send(refusal)
            reply = await sidecar.receive()
            assert reply["op"] == "ack_refused"
        state = database.scalar(
            "SELECT state FROM channel_events WHERE event_id = ?",
            (event_id,),
        )
        assert str(state) == "published"

        good = {
            "op": "ack",
            "event_id": event_id,
            "packet_id": CORRECTION_ID,
            "session_id": SESSION,
        }
        await sidecar.send(good)
        assert (await sidecar.receive())["op"] == "ack_ok"
        await sidecar.send(good)
        duplicate = await sidecar.receive()
        assert duplicate["op"] == "ack_refused"
        acked_at = database.scalar(
            "SELECT acked_at FROM channel_events WHERE event_id = ?",
            (event_id,),
        )
        assert acked_at is not None
        await sidecar.close()

    async def test_hub_restart_replays_only_unacknowledged_events(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        seat(bindings)
        seed_packets(database)

        first = hub_for(database, bindings, capabilities, socket_path)
        await first.start()
        assert (
            await first.publish(
                kind="HERMES_WORK_READY",
                packet_id=WAKE_ID,
                cell_id="cell-demo",
                session_id=SESSION,
            )
            == "pending"
        )
        sidecar = await registered_sidecar(first, capabilities)
        wake_event = await sidecar.receive()
        assert wake_event["kind"] == "HERMES_WORK_READY"
        await sidecar.send(
            {
                "op": "ack",
                "event_id": wake_event["event_id"],
                "packet_id": wake_event["packet_id"],
                "session_id": SESSION,
            }
        )
        assert (await sidecar.receive())["op"] == "ack_ok"
        await first.publish(
            kind="HERMES_CORRECTION_READY",
            packet_id=CORRECTION_ID,
            cell_id="cell-demo",
            session_id=SESSION,
        )
        unacked = await sidecar.receive()
        await sidecar.close()
        await first.stop()

        second = hub_for(database, bindings, capabilities, socket_path)
        await second.start()
        try:
            reconnected = await registered_sidecar(second, capabilities)
            replayed = await reconnected.receive()

            # Only the unacknowledged correction returns; the same
            # durable event identity makes the delivery deduplicable.
            assert replayed["event_id"] == unacked["event_id"]
            assert replayed["packet_id"] == CORRECTION_ID
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(reconnected.reader.readline(), timeout=0.3)
            await reconnected.close()
        finally:
            await second.stop()

    async def test_work_ready_ack_settles_the_source_wake(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        """One channel confirmation completes the originating delivery."""

        seat(bindings)
        seed_packets(database)
        sidecar = await registered_sidecar(hub, capabilities)
        await hub.publish(
            kind="HERMES_WORK_READY",
            packet_id=WAKE_ID,
            cell_id="cell-demo",
            session_id=SESSION,
        )
        event = await sidecar.receive()

        await sidecar.send(
            {
                "op": "ack",
                "event_id": event["event_id"],
                "packet_id": WAKE_ID,
                "session_id": SESSION,
            }
        )

        assert (await sidecar.receive())["op"] == "ack_ok"
        row = database.execute(
            "SELECT state, delivered_at FROM lead_terminal_wakes "
            "WHERE wake_id = ?",
            (WAKE_ID,),
        ).fetchone()
        assert str(row["state"]) == "delivered"
        assert row["delivered_at"] is not None
        await sidecar.close()

    async def test_fallback_settled_channel_event_is_never_replayed_and_a_late_ack_is_a_no_op(  # noqa: E501
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """INFRA-291 (Slice C): the explicit reverse of this class's own
        ``_acknowledge``-supersedes-the-fallback direction. Once the
        Stop-hook fallback (``LeadIntakePoll``) wins a channel event
        that has gone stale and the lead acknowledges it, the matching
        ``channel_events`` row itself settles to ``acked`` in that same
        transaction. A reconnecting sidecar's replay
        (``ChannelHub._replay`` only ever re-sends a row still
        ``pending``/``published``) must never hand that event back, and
        a genuine but late sidecar ``ack`` for it must be refused
        outright -- no second ACK is ever recorded, either direction.
        """

        seat(bindings)
        # Only the wake -- ``seed_packets`` also seeds an unrelated
        # pending correction, which (having no ``channel_events`` row
        # of its own) would otherwise win the fallback's offer first.
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO lead_terminal_wakes("
                "wake_id, schema_version, project_key, issue_id, cell_id, "
                "session_id, profile_alias, turn_key, kind, reason, "
                "state, created_at) VALUES (?, 1, 'demo', 'ENG-9', "
                "'cell-demo', ?, 'max-b', 'turn-1', 'completed', "
                "'turn completed', 'pending', ?)",
                (WAKE_ID, SESSION, NOW.isoformat()),
            )
        hub = hub_for(
            database, bindings, capabilities, socket_path, now=lambda: NOW
        )
        await hub.start()
        try:
            seed_active_cell(database)
            await hub.publish(
                kind="HERMES_WORK_READY",
                packet_id=WAKE_ID,
                cell_id="cell-demo",
                session_id=SESSION,
            )
            first = await registered_sidecar(hub, capabilities)
            published_event = await first.receive()
            assert published_event["packet_id"] == WAKE_ID

            # The channel's own delivery goes stale -- the SAME bound
            # ``ChannelHub.fallback_stalled_channel_events`` uses for
            # its own escalation -- and the Stop-hook fallback wins the
            # claim and settles it, entirely independent of the still
            # -open channel connection above.
            stale_now = NOW + timedelta(
                seconds=CHANNEL_EVENT_FALLBACK_SECONDS + 1
            )
            poll = LeadIntakePoll(database=database, now=lambda: stale_now)
            offer = poll.next_offer(SESSION)
            assert offer is not None and offer.packet_id == WAKE_ID
            assert poll.acknowledge(
                session_id=SESSION,
                packet_id=WAKE_ID,
                offer_token=offer.offer_token,
            )
            settled = database.execute(
                "SELECT state FROM channel_events WHERE event_id = ?",
                (published_event["event_id"],),
            ).fetchone()
            assert str(settled["state"]) == "acked"

            # A reconnect (superseding the still-open first connection)
            # triggers a fresh replay pass -- the fallback-settled
            # event must never be part of it.
            second = await registered_sidecar(hub, capabilities)
            await first.expect_closed()
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(second.reader.readline(), timeout=0.3)

            # A late, genuine sidecar ack for the fallback-settled
            # event is refused outright -- never a second ACK.
            await second.send(
                {
                    "op": "ack",
                    "event_id": published_event["event_id"],
                    "packet_id": WAKE_ID,
                    "session_id": SESSION,
                }
            )
            late_ack = await second.receive()
            assert late_ack["op"] == "ack_refused"
            unchanged = database.execute(
                "SELECT state FROM channel_events WHERE event_id = ?",
                (published_event["event_id"],),
            ).fetchone()
            assert str(unchanged["state"]) == "acked"
            await second.close()
        finally:
            await hub.stop()

    async def test_non_work_ready_ack_does_not_settle_same_id_wake(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        seat(bindings)
        seed_packets(database)
        with database.transaction() as connection:
            connection.execute(
                "UPDATE lead_corrections SET correction_id = ? "
                "WHERE correction_id = ?",
                (WAKE_ID, CORRECTION_ID),
            )
        sidecar = await registered_sidecar(hub, capabilities)
        await hub.publish(
            kind="HERMES_CORRECTION_READY",
            packet_id=WAKE_ID,
            cell_id="cell-demo",
            session_id=SESSION,
        )
        event = await sidecar.receive()

        await sidecar.send(
            {
                "op": "ack",
                "event_id": event["event_id"],
                "packet_id": WAKE_ID,
                "session_id": SESSION,
            }
        )

        assert (await sidecar.receive())["op"] == "ack_ok"
        assert database.scalar(
            "SELECT state FROM lead_terminal_wakes WHERE wake_id = ?",
            (WAKE_ID,),
        ) == "pending"
        await sidecar.close()

    async def test_a_nudge_routes_committed_packets_to_the_channel(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        seat(bindings)
        seed_active_cell(database)
        sidecar = await registered_sidecar(hub, capabilities)
        seed_packets(database)

        nudger = await Sidecar.connect(hub.socket_path)
        await nudger.send({"op": "nudge"})
        reply = await nudger.receive()
        await nudger.expect_closed()
        await nudger.close()

        assert reply["op"] == "nudged"
        assert reply["published"] == 2
        kinds = {
            (await sidecar.receive())["kind"],
            (await sidecar.receive())["kind"],
        }
        assert kinds == {
            "HERMES_CORRECTION_READY",
            "HERMES_WORK_READY",
        }
        await sidecar.close()

    async def test_invalid_publish_inputs_raise_before_any_effect(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        with pytest.raises(ValueError):
            await hub.publish(
                kind="HERMES_CHAT",
                packet_id=CORRECTION_ID,
                cell_id="cell-demo",
                session_id=SESSION,
            )
        with pytest.raises(ValueError):
            await hub.publish(
                kind="HERMES_CORRECTION_READY",
                packet_id="short",
                cell_id="cell-demo",
                session_id=SESSION,
            )
        assert database.scalar("SELECT COUNT(*) FROM channel_events") == 0


@pytest.mark.asyncio
class TestDirectRouting:
    async def test_a_synthetic_instruction_wake_omits_its_invalid_issue_id(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        from uuid import UUID

        from hermes_orchestrator.channel_hub import ChannelPacketRouter
        from hermes_orchestrator.lead_wakes import (
            LeadTerminalWakes,
            TerminalWakeInput,
        )

        seat(bindings)
        wakes = LeadTerminalWakes(database=database, events=EventStore(database))
        ChannelPacketRouter(hub).attach(wakes)
        sidecar = await registered_sidecar(hub, capabilities)

        wake = wakes.commit(
            TerminalWakeInput(
                project_key="demo",
                issue_id="instruction:c3cac903",
                cell_id="cell-demo",
                session_id=UUID(SESSION),
                profile_alias="max-b",
                turn_key="turn-instruction",
                kind="completed",
                reason="instruction ready",
            )
        )
        event = await sidecar.receive()

        assert event["op"] == "event"
        assert event["kind"] == "HERMES_WORK_READY"
        assert event["packet_id"] == wake.wake_id
        assert event["session_id"] == SESSION
        assert "issue_id" not in event

        # The real sidecar destroys the socket when the optional field fails
        # that grammar. A successful ACK on this same connection proves this
        # protocol-valid envelope leaves it open and preserves packet/event
        # identity as the fetch/ACK handles.
        await sidecar.send(
            {
                "op": "ack",
                "event_id": event["event_id"],
                "packet_id": wake.wake_id,
                "session_id": SESSION,
            }
        )
        assert await sidecar.receive() == {
            "op": "ack_ok",
            "event_id": event["event_id"],
        }
        await sidecar.close()

    async def test_a_committed_wake_reaches_the_channel_without_a_tick(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        from uuid import UUID

        from hermes_orchestrator.channel_hub import ChannelPacketRouter
        from hermes_orchestrator.lead_wakes import (
            LeadTerminalWakes,
            TerminalWakeInput,
        )

        seat(bindings)
        wakes = LeadTerminalWakes(database=database, events=EventStore(database))
        ChannelPacketRouter(hub).attach(wakes)
        sidecar = await registered_sidecar(hub, capabilities)

        wakes.commit(
            TerminalWakeInput(
                project_key="demo",
                issue_id="INFRA-319",
                cell_id="cell-demo",
                session_id=UUID(SESSION),
                profile_alias="max-b",
                turn_key="turn-9",
                kind="completed",
                reason="turn completed",
            )
        )
        event = await sidecar.receive()

        assert event["op"] == "event"
        assert event["kind"] == "HERMES_WORK_READY"
        assert event["session_id"] == SESSION
        assert event["issue_id"] == "INFRA-319"
        assert SIDECAR_ISSUE_ID_RE.fullmatch(str(event["issue_id"])) is not None
        await sidecar.close()

    async def test_a_correction_never_targets_a_more_recent_harness_cell(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        """INFRA-198 (observed live 2026-09-01): correction cde70842 for
        a product candidate was announced to the DEAD HARNESS session.

        The target was the most recently updated active cell of ANY
        lane, and the harness cell's row happened to be touched last, so
        the harness lane won a correction it neither owns nor can act
        on. Only the development lane publishes product candidates, so
        only it can answer a correction about one. The harness cell here
        is deliberately the FRESHER row -- under the old ordering it
        won."""

        seat(bindings)
        seed_active_cell(database)
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO project_cells("
                "cell_id, project_key, lane_role, state, profile_alias, "
                "session_id, created_at, updated_at) VALUES "
                "('cell-harness', 'demo', 'harness', 'active', 'max-b', "
                "?, ?, ?)",
                (
                    "99999999-9999-4999-8999-999999999999",
                    NOW.isoformat(),
                    # Strictly newer than the development cell.
                    (NOW + timedelta(minutes=5)).isoformat(),
                ),
            )
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO lead_corrections("
                "correction_id, project_key, issue_id, source, repository, "
                "branch, pr_number, reviewed_sha, packets_json, state, "
                "created_at) VALUES (?, 'demo', 'ENG-9', 'codex_review', "
                "'owner/demo', 'feature/x', 7, 'abc', '[]', 'pending', ?)",
                (CORRECTION_ID, NOW.isoformat()),
            )
        sidecar = await registered_sidecar(hub, capabilities)

        published = await hub.publish_pending()

        assert published == (f"HERMES_CORRECTION_READY {CORRECTION_ID}",)
        event = await sidecar.receive()
        assert event["kind"] == "HERMES_CORRECTION_READY"
        # The development lead, never the fresher harness seat.
        assert event["session_id"] == SESSION
        row = database.execute(
            "SELECT session_id FROM channel_events WHERE packet_id = ?",
            (CORRECTION_ID,),
        ).fetchone()
        assert str(row["session_id"]) == SESSION
        await sidecar.close()

    async def test_a_journalled_correction_reaches_the_channel_directly(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        from hermes_orchestrator.channel_hub import ChannelPacketRouter
        from hermes_orchestrator.lead_outbox import LeadCorrectionOutbox
        from hermes_orchestrator.verdicts import CorrectionPacket

        seat(bindings)
        seed_active_cell(database)
        outbox = LeadCorrectionOutbox(
            database=database,
            events=EventStore(database),
            project_for_issue=lambda issue_id: "demo",
        )
        ChannelPacketRouter(hub).attach(outbox)
        sidecar = await registered_sidecar(hub, capabilities)

        outbox.deliver(
            "ENG-9",
            (
                CorrectionPacket(
                    severity="Critical",
                    repository="owner/demo",
                    branch="feature/x",
                    pr_number=7,
                    # INFRA-193: the stored packet is validated against the
                    # authoritative CorrectionPacket schema on every read,
                    # which requires a real 40-hex reviewed_sha. Every one
                    # of the 193 packets in live durable state satisfies
                    # this; "abc" was only ever an unrealistic placeholder.
                    reviewed_sha="a" * 40,
                    evidence="the defect",
                    acceptance_criterion="it works",
                    required_correction="fix it",
                    required_tests=("pytest",),
                ),
            ),
        )
        event = await sidecar.receive()

        assert event["kind"] == "HERMES_CORRECTION_READY"
        await sidecar.close()

    async def test_the_nudge_client_triggers_routing_or_reports_failure(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        from hermes_orchestrator.channel_hub import nudge

        seat(bindings)
        seed_active_cell(database)
        sidecar = await registered_sidecar(hub, capabilities)
        seed_packets(database)

        nudged = await asyncio.to_thread(nudge, hub.socket_path)

        assert nudged is True
        kinds = {
            (await sidecar.receive())["kind"],
            (await sidecar.receive())["kind"],
        }
        assert kinds == {
            "HERMES_CORRECTION_READY",
            "HERMES_WORK_READY",
        }
        await sidecar.close()

        missing = hub.socket_path.with_name("absent.sock")
        assert await asyncio.to_thread(nudge, missing) is False


class TestLauncher:
    def launcher(
        self,
        capabilities: ChannelCapabilities,
        state_dir: Path,
        tmp_path: Path,
    ) -> object:
        from hermes_orchestrator.channel_hub import ChannelLauncher

        entry = tmp_path / "sidecar" / "main.js"
        entry.parent.mkdir(parents=True, exist_ok=True)
        entry.write_text("// sidecar", encoding="utf-8")
        node = tmp_path / "node"
        node.write_text("#!/bin/sh", encoding="utf-8")
        return ChannelLauncher(
            state_dir=state_dir,
            capabilities=capabilities,
            sidecar_entry=entry,
            node_binary=node,
        )

    def test_the_config_carries_identity_but_never_the_token(
        self,
        capabilities: ChannelCapabilities,
        state_dir: Path,
        tmp_path: Path,
    ) -> None:
        launcher = self.launcher(capabilities, state_dir, tmp_path)

        config_path = launcher.generate(
            project_key="demo",
            cell_id="cell-demo",
            session_id=SESSION,
            profile_alias="max-b",
            generation=3,
        )

        assert config_path.name == f"{SESSION}.mcp.json"
        assert stat.S_IMODE(config_path.stat().st_mode) == 0o600
        raw = config_path.read_text(encoding="utf-8")
        config = json.loads(raw)
        # INFRA-394: the server key is what Claude Code displays to the
        # worker, so it is the Harness name; the identity env is written
        # under BOTH prefixes with identical values, so a sidecar build
        # from either side of the rename reads the same identity.
        assert list(config["mcpServers"]) == ["harness-control"]
        server = config["mcpServers"]["harness-control"]
        env = server["env"]
        for prefix in (CONTROL_ENV_PREFIX, LEGACY_CONTROL_ENV_PREFIX):
            assert env[f"{prefix}PROJECT"] == "demo"
            assert env[f"{prefix}CELL"] == "cell-demo"
            assert env[f"{prefix}SESSION"] == SESSION
            assert env[f"{prefix}PROFILE"] == "max-b"
            assert env[f"{prefix}GENERATION"] == "3"
            assert env[f"{prefix}SOCKET"].endswith("channels/hub.sock")
        new_cap, old_cap = control_env_names("CAPABILITY_FILE")
        assert env[new_cap] == env[old_cap]
        capability_file = Path(env[new_cap])
        token = capability_file.read_text(encoding="ascii")
        # The capability rides only in its 0600 file — never in the
        # config, and the launcher issued a verifiable token.
        assert token not in raw
        assert capabilities.verify(SESSION, token)

    def test_a_missing_sidecar_build_refuses_before_any_write(
        self,
        capabilities: ChannelCapabilities,
        state_dir: Path,
        tmp_path: Path,
    ) -> None:
        from hermes_orchestrator.channel_hub import ChannelLauncher

        launcher = ChannelLauncher(
            state_dir=state_dir,
            capabilities=capabilities,
            sidecar_entry=tmp_path / "absent" / "main.js",
            node_binary=tmp_path / "node",
        )

        with pytest.raises(FileNotFoundError):
            launcher.generate(
                project_key="demo",
                cell_id="cell-demo",
                session_id=SESSION,
                profile_alias="max-b",
                generation=1,
            )

        assert not (state_dir / "channels" / f"{SESSION}.mcp.json").exists()

    def test_cleanup_removes_config_and_retires_the_capability(
        self,
        capabilities: ChannelCapabilities,
        state_dir: Path,
        tmp_path: Path,
    ) -> None:
        launcher = self.launcher(capabilities, state_dir, tmp_path)
        config_path = launcher.generate(
            project_key="demo",
            cell_id="cell-demo",
            session_id=SESSION,
            profile_alias="max-b",
            generation=1,
        )
        capability_file = capabilities.path_for(SESSION)
        token = capability_file.read_text(encoding="ascii")

        launcher.cleanup(SESSION)

        assert not config_path.exists()
        assert not capability_file.exists()
        assert not capabilities.verify(SESSION, token)


class _FixedProfileDirs:
    """A ``ProfileDirectory``-shaped double: one fixed CLAUDE_CONFIG_DIR
    for every alias -- ``adopt_prior_seat`` only ever hashes the
    settings.json under it, which need not even exist."""

    def __init__(self, config_dir: Path) -> None:
        self._config_dir = config_dir

    def config_dir(self, alias: str) -> Path:
        return self._config_dir


@pytest.mark.asyncio
class TestPriorSeatAdoption:
    """INFRA-303, Sol correction 0bbc3600 (C03): ``CmuxLeadSeater.
    adopt_prior_seat`` restores capability/classic-seat authentication
    for an already-live prior Builder seat WITHOUT launching anything,
    and the restored evidence is what lets a REAL ``ChannelHub``
    admit the surviving sidecar's registration through its ordinary
    route -- never a seeded ``channel_registrations`` row."""

    def _seater(
        self,
        *,
        bindings: CmuxSurfaceBindings,
        launcher: object,
        config_dir: Path,
    ) -> object:
        from hermes_orchestrator.cmux_surfaces import CmuxLeadSeater

        return CmuxLeadSeater(
            bindings=bindings,
            # ``adopt_prior_seat`` never calls the cmux control port at
            # all (no workspace is created); a real double is pointless.
            port=object(),
            project_paths={},
            profile_dirs=_FixedProfileDirs(config_dir),
            channel_launch=launcher,
        )

    async def test_adopt_prior_seat_restores_authentication_then_the_real_hub_accepts_it_and_an_ordinary_ack_lands(  # noqa: E501
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        state_dir: Path,
        socket_path: Path,
        tmp_path: Path,
    ) -> None:
        from hermes_orchestrator.channel_hub import ChannelLauncher

        # -- Pristine original launch: exactly what the surviving
        # sidecar loaded BEFORE the durable reset. Generation 1 so it
        # matches the generation a fresh ``bind_lead`` on an otherwise
        # -empty reset database will assign.
        entry = tmp_path / "sidecar" / "main.js"
        entry.parent.mkdir(parents=True, exist_ok=True)
        entry.write_text("// sidecar", encoding="utf-8")
        node = tmp_path / "node"
        node.write_text("#!/bin/sh", encoding="utf-8")
        launcher = ChannelLauncher(
            state_dir=state_dir,
            capabilities=capabilities,
            sidecar_entry=entry,
            node_binary=node,
        )
        launcher.generate(
            project_key="demo",
            cell_id="cell-demo",
            session_id=SESSION,
            profile_alias="max-b",
            generation=1,
        )
        token = capabilities.path_for(SESSION).read_text(encoding="ascii")

        # -- The durable reset: the capability DB row (and, implicitly,
        # every ``project_cells``/``cmux_surface_bindings`` row) is
        # gone -- the on-disk config and token file are untouched, and
        # nothing durable names this identity as live any more.
        with database.transaction() as connection:
            connection.execute("DELETE FROM channel_capabilities")
        assert capabilities.verify(SESSION, token) is False

        # -- The caller (``cells._adopt_prior_seat``) always binds the
        # surface FIRST, using the recovered seat's own proven ref --
        # ``adopt_prior_seat`` only restores authentication for an
        # ALREADY-bound identity, it never creates the binding itself.
        bindings.bind_lead(
            project_key="demo",
            cell_id="cell-demo",
            session_id=SESSION,
            profile_alias="max-b",
            ref=LEAD,
        )

        # -- Adoption: restore capability + classic-seat evidence,
        # launching nothing.
        seater = self._seater(
            bindings=bindings, launcher=launcher, config_dir=tmp_path
        )
        binding = await seater.adopt_prior_seat(
            project_key="demo",
            cell_id="cell-demo",
            session_id=SESSION,
            profile_alias="max-b",
            ref=LEAD,
            seat_pid=4242,
            resume_command=f"claude --resume {SESSION}",
        )

        assert binding.generation == 1
        assert bindings.is_classic(binding.binding_id, SESSION)
        assert capabilities.verify(SESSION, token) is True
        launch = database.execute(
            "SELECT seat_pid, hooks_disabled_env FROM managed_launches "
            "WHERE cell_id = ? AND session_id = ? AND generation = 1",
            ("cell-demo", SESSION),
        ).fetchone()
        assert launch is not None
        assert int(launch["seat_pid"]) == 4242
        assert launch["hooks_disabled_env"] == "1"

        # -- The real hub, exercised through its ORDINARY registration
        # route -- capability sha match, live binding + generation
        # match, classic-seat evidence, and (through the injected fake
        # lineage) genuine seat-process proof -- no seeded
        # ``channel_registrations`` row anywhere.
        seed_packets(database)
        async with running_hub(
            database,
            bindings,
            capabilities,
            socket_path,
            peer_pid=sequence_pids(4242),
            seat_proof=seat_proof_over_fake_lineage(
                {4242: (SIDECAR_ARGV, SEAT_CLAUDE_ARGV)}
            ),
        ) as hub:
            status = await hub.publish(
                kind="HERMES_CORRECTION_READY",
                packet_id=CORRECTION_ID,
                cell_id="cell-demo",
                session_id=SESSION,
            )
            assert status == "pending"

            sidecar = await Sidecar.connect(hub.socket_path)
            await sidecar.send(register_message(token))
            reply = await sidecar.receive()
            assert reply == {"op": "registered", "proto": 1}

            registered = database.execute(
                "SELECT state, cell_id, session_id FROM channel_registrations "
                "WHERE session_id = ?",
                (SESSION,),
            ).fetchall()
            assert [str(row["state"]) for row in registered] == ["active"]
            assert str(registered[0]["cell_id"]) == "cell-demo"

            event = await sidecar.receive()
            assert event["op"] == "event"
            assert event["kind"] == "HERMES_CORRECTION_READY"
            assert event["packet_id"] == CORRECTION_ID

            await sidecar.send(
                {
                    "op": "ack",
                    "event_id": event["event_id"],
                    "packet_id": CORRECTION_ID,
                    "session_id": SESSION,
                }
            )
            ack_reply = await sidecar.receive()
            assert ack_reply == {"op": "ack_ok", "event_id": event["event_id"]}
            state = database.scalar(
                "SELECT state FROM channel_events WHERE event_id = ?",
                (event["event_id"],),
            )
            assert str(state) == "acked"

            await sidecar.close()

    async def test_adopt_prior_seat_restores_a_surviving_generation_greater_than_one(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        state_dir: Path,
        socket_path: Path,
        tmp_path: Path,
    ) -> None:
        """Sol correction 13d6e8dd (C02): the exact same real-hub proof
        as
        ``test_adopt_prior_seat_restores_authentication_then_the_real_hub_accepts_it_and_an_ordinary_ack_lands``
        above, but for a surviving seat whose OWN proven generation is
        2 -- a reset database showing nothing for this cell must never
        be read as license to bind at 1 and lose the surviving
        process's real authority. ``bindings.bind_lead`` is called
        with the PROVEN ``generation=2`` (the supported transition
        ``cells._adopt_prior_seat`` uses once it has read that
        generation from the surviving config's own
        ``HERMES_CONTROL_GENERATION``), so ``config_matches`` inside
        ``adopt_prior_seat`` checks the surface it actually finds --
        generation 2 -- against the config's own recorded generation 2,
        and passes."""

        from hermes_orchestrator.channel_hub import ChannelLauncher

        # -- Pristine original launch AT GENERATION 2: exactly what the
        # surviving sidecar loaded before the durable reset (a prior
        # relaunch already carried it to generation 2).
        entry = tmp_path / "sidecar" / "main.js"
        entry.parent.mkdir(parents=True, exist_ok=True)
        entry.write_text("// sidecar", encoding="utf-8")
        node = tmp_path / "node"
        node.write_text("#!/bin/sh", encoding="utf-8")
        launcher = ChannelLauncher(
            state_dir=state_dir,
            capabilities=capabilities,
            sidecar_entry=entry,
            node_binary=node,
        )
        launcher.generate(
            project_key="demo",
            cell_id="cell-demo",
            session_id=SESSION,
            profile_alias="max-b",
            generation=2,
        )
        token = capabilities.path_for(SESSION).read_text(encoding="ascii")

        # -- The durable reset: the capability DB row (and, implicitly,
        # every ``project_cells``/``cmux_surface_bindings`` row) is
        # gone -- the on-disk config and token file are untouched, and
        # nothing durable names this identity, or its generation, as
        # live any more.
        with database.transaction() as connection:
            connection.execute("DELETE FROM channel_capabilities")
        assert capabilities.verify(SESSION, token) is False

        # -- The caller (``cells._adopt_prior_seat``) always binds the
        # surface FIRST, at the seat's OWN PROVEN generation -- never
        # the next-sequential default a reset database would otherwise
        # hand back (which would be 1, the exact bug this repairs).
        bindings.bind_lead(
            project_key="demo",
            cell_id="cell-demo",
            session_id=SESSION,
            profile_alias="max-b",
            ref=LEAD,
            generation=2,
        )

        # -- Adoption: restore capability + classic-seat evidence,
        # launching nothing.
        seater = self._seater(
            bindings=bindings, launcher=launcher, config_dir=tmp_path
        )
        binding = await seater.adopt_prior_seat(
            project_key="demo",
            cell_id="cell-demo",
            session_id=SESSION,
            profile_alias="max-b",
            ref=LEAD,
            seat_pid=4242,
            resume_command=f"claude --resume {SESSION}",
        )

        assert binding.generation == 2
        assert bindings.is_classic(binding.binding_id, SESSION)
        assert capabilities.verify(SESSION, token) is True
        launch = database.execute(
            "SELECT seat_pid, hooks_disabled_env FROM managed_launches "
            "WHERE cell_id = ? AND session_id = ? AND generation = 2",
            ("cell-demo", SESSION),
        ).fetchone()
        assert launch is not None
        assert int(launch["seat_pid"]) == 4242
        assert launch["hooks_disabled_env"] == "1"

        # -- The real hub, exercised through its ORDINARY registration
        # route for the SURVIVING generation -- capability sha match,
        # live binding + generation match at 2, classic-seat evidence,
        # and (through the injected fake lineage) genuine seat-process
        # proof -- no seeded ``channel_registrations`` row anywhere.
        seed_packets(database)
        async with running_hub(
            database,
            bindings,
            capabilities,
            socket_path,
            peer_pid=sequence_pids(4242),
            seat_proof=seat_proof_over_fake_lineage(
                {4242: (SIDECAR_ARGV, SEAT_CLAUDE_ARGV)}
            ),
        ) as hub:
            status = await hub.publish(
                kind="HERMES_CORRECTION_READY",
                packet_id=CORRECTION_ID,
                cell_id="cell-demo",
                session_id=SESSION,
            )
            assert status == "pending"

            sidecar = await Sidecar.connect(hub.socket_path)
            await sidecar.send(register_message(token, generation=2))
            reply = await sidecar.receive()
            assert reply == {"op": "registered", "proto": 1}

            registered = database.execute(
                "SELECT state, cell_id, session_id, generation "
                "FROM channel_registrations WHERE session_id = ?",
                (SESSION,),
            ).fetchall()
            assert [str(row["state"]) for row in registered] == ["active"]
            assert str(registered[0]["cell_id"]) == "cell-demo"
            assert int(registered[0]["generation"]) == 2

            event = await sidecar.receive()
            assert event["op"] == "event"
            assert event["kind"] == "HERMES_CORRECTION_READY"
            assert event["packet_id"] == CORRECTION_ID

            await sidecar.send(
                {
                    "op": "ack",
                    "event_id": event["event_id"],
                    "packet_id": CORRECTION_ID,
                    "session_id": SESSION,
                }
            )
            ack_reply = await sidecar.receive()
            assert ack_reply == {"op": "ack_ok", "event_id": event["event_id"]}
            state = database.scalar(
                "SELECT state FROM channel_events WHERE event_id = ?",
                (event["event_id"],),
            )
            assert str(state) == "acked"

            await sidecar.close()

    async def test_adopt_prior_seat_refuses_when_the_config_names_another_cell(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        state_dir: Path,
        tmp_path: Path,
    ) -> None:
        from hermes_orchestrator.channel_hub import ChannelLauncher
        from hermes_orchestrator.cmux_surfaces import PriorSeatUnrestorable

        entry = tmp_path / "sidecar" / "main.js"
        entry.parent.mkdir(parents=True, exist_ok=True)
        entry.write_text("// sidecar", encoding="utf-8")
        node = tmp_path / "node"
        node.write_text("#!/bin/sh", encoding="utf-8")
        launcher = ChannelLauncher(
            state_dir=state_dir,
            capabilities=capabilities,
            sidecar_entry=entry,
            node_binary=node,
        )
        launcher.generate(
            project_key="demo",
            cell_id="cell-other",
            session_id=SESSION,
            profile_alias="max-b",
            generation=1,
        )
        binding = bindings.bind_lead(
            project_key="demo",
            cell_id="cell-demo",
            session_id=SESSION,
            profile_alias="max-b",
            ref=LEAD,
        )

        seater = self._seater(
            bindings=bindings, launcher=launcher, config_dir=tmp_path
        )

        with pytest.raises(PriorSeatUnrestorable):
            await seater.adopt_prior_seat(
                project_key="demo",
                cell_id="cell-demo",
                session_id=SESSION,
                profile_alias="max-b",
                ref=LEAD,
                seat_pid=4242,
            )

        # Nothing but the (caller-created) surface binding is durable:
        # no classic-seat evidence, no managed-launch row.
        assert not bindings.is_classic(binding.binding_id, SESSION)
        assert (
            database.scalar(
                "SELECT COUNT(*) FROM managed_launches WHERE cell_id = ?",
                ("cell-demo",),
            )
            == 0
        )

    async def test_adopt_prior_seat_refuses_when_no_config_was_ever_generated(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        state_dir: Path,
        tmp_path: Path,
    ) -> None:
        from hermes_orchestrator.channel_hub import ChannelLauncher
        from hermes_orchestrator.cmux_surfaces import PriorSeatUnrestorable

        launcher = ChannelLauncher(
            state_dir=state_dir,
            capabilities=capabilities,
            sidecar_entry=tmp_path / "sidecar" / "main.js",
            node_binary=tmp_path / "node",
        )
        bindings.bind_lead(
            project_key="demo",
            cell_id="cell-demo",
            session_id=SESSION,
            profile_alias="max-b",
            ref=LEAD,
        )
        seater = self._seater(
            bindings=bindings, launcher=launcher, config_dir=tmp_path
        )

        with pytest.raises(PriorSeatUnrestorable):
            await seater.adopt_prior_seat(
                project_key="demo",
                cell_id="cell-demo",
                session_id=SESSION,
                profile_alias="max-b",
                ref=LEAD,
                seat_pid=4242,
            )


# INFRA-467: the exact undelivered decision-record wakes for the
# agent-orchestration cell ``fcf9f909``, read verbatim off the live
# state database (``lead_terminal_wakes`` rows still ``state='pending'``,
# ``delivered_at=NULL``):
# ``(session_id, kind, turn_key, issue_id, created_at, reason)``.
#
# Production shape, and why the split matters: these twelve rows are
# TWO sessions of the SAME cell, not one. Six belong to the session
# that held the cell on 2026-09-21 and has since rotated out; six
# belong to the session that holds it now, and were minted behind the
# one native prompt recorded at 2026-09-22T06:04:07Z. The fence is per
# SESSION (``intent_revision.unreconciled_inputs`` filters on it), so
# only the current session's six were released when that prompt was
# reconciled at 15:07:43Z -- live, exactly six ``channel_events`` rows
# were minted thirteen seconds later, and the rotated-out session's six
# are pending to this day behind a fence of their own.
#
# The turn keys and reasons are the live strings, not plausible ones: a
# ``coordinator_action`` turn key is the BARE decision uuid
# (``lead_wakes.commit_coordinator_action_in``), a ``decision_resolved``
# turn key is ``decision:`` plus the FULL uuid, and the reasons are what
# ``coordinator_actions``/``decision_inbox`` actually format. The issue
# ids are the real lanes -- which is what makes the wire-envelope
# assertion below a real test rather than a staged one.
PRIOR_SESSION = SESSION_2
LIVE_UNDELIVERED_WAKES: tuple[tuple[str, str, str, str, str, str], ...] = (
    (
        PRIOR_SESSION,
        "coordinator_action",
        "c6ee1234-c713-4388-8166-30e03af78b42",
        "INFRA-385",
        "2026-09-21T04:45:34.664132+00:00",
        "merger blocked on INFRA-385 "
        "(fable_ready-infra-385-52d1d4f86314-20260921T044534): graph_blocked "
        "-- decision c6ee1234 awaiting coordinator action",
    ),
    (
        PRIOR_SESSION,
        "decision_resolved",
        "decision:d72a9377-f40e-4af0-988f-921fa4fb4aac",
        "INFRA-411",
        "2026-09-21T06:33:14.983198+00:00",
        "decision d72a9377-f40e-4af0-988f-921fa4fb4aac resolved approved: "
        "Reject: no automatic recovery for this message (next: resume)",
    ),
    (
        PRIOR_SESSION,
        "decision_resolved",
        "decision:febc6ce8-6e93-410e-80a0-9edbcf11e91a",
        "INFRA-411",
        "2026-09-21T06:33:18.484869+00:00",
        "decision febc6ce8-6e93-410e-80a0-9edbcf11e91a resolved approved: "
        "Reject: no automatic recovery for this message (next: resume)",
    ),
    (
        PRIOR_SESSION,
        "decision_resolved",
        "decision:8e04630b-78a1-4a4b-953a-918a3167ae12",
        "INFRA-411",
        "2026-09-21T06:33:25.180093+00:00",
        "decision 8e04630b-78a1-4a4b-953a-918a3167ae12 resolved approved: "
        "Reject: no automatic recovery for this message (next: resume)",
    ),
    (
        PRIOR_SESSION,
        "decision_resolved",
        "decision:61a0c10e-05fe-4985-a5cb-7ffa10abd04b",
        "INFRA-411",
        "2026-09-21T06:33:34.864797+00:00",
        "decision 61a0c10e-05fe-4985-a5cb-7ffa10abd04b resolved approved: "
        "Reject: no automatic recovery for this message (next: resume)",
    ),
    (
        PRIOR_SESSION,
        "coordinator_action",
        "597a0ba3-ffed-4cb9-9521-dd438a03616d",
        "INFRA-385",
        "2026-09-21T07:19:57.345467+00:00",
        "merger blocked on INFRA-385 "
        "(fable_ready-infra-385-7af724d82e1c-20260921T071956): graph_blocked "
        "-- decision 597a0ba3 awaiting coordinator action",
    ),
    (
        SESSION,
        "coordinator_action",
        "857a616b-41a1-417c-8f39-5405b1f851c1",
        "INFRA-403",
        "2026-09-22T08:24:27.252553+00:00",
        "merger blocked on INFRA-403 "
        "(fable_ready-infra-403-4436c54704da-20260922T082425): graph_blocked "
        "-- decision 857a616b awaiting coordinator action",
    ),
    (
        SESSION,
        "decision_resolved",
        "decision:90ef9295-2e49-432e-8a28-9b71b1ab95dc",
        "INFRA-398",
        "2026-09-22T08:39:37.296443+00:00",
        "decision 90ef9295-2e49-432e-8a28-9b71b1ab95dc resolved rejected: "
        "withdrawn: not a lane decision; no change to INFRA-398",
    ),
    (
        SESSION,
        "coordinator_action",
        "2c2acc84-f0a4-4779-83ef-38b4006f8e00",
        "INFRA-386",
        "2026-09-22T08:42:25.509256+00:00",
        "merger blocked on INFRA-386 "
        "(fable_ready-infra-386-426da1727360-20260922T084224): graph_blocked "
        "-- decision 2c2acc84 awaiting coordinator action",
    ),
    (
        SESSION,
        "decision_resolved",
        "decision:555a22e3-1719-4a6c-a116-350202b45c99",
        "INFRA-430",
        "2026-09-22T08:56:04.389772+00:00",
        "decision 555a22e3-1719-4a6c-a116-350202b45c99 resolved rejected: "
        "withdrawn: rewrite held out of the candidate; report-only",
    ),
    (
        SESSION,
        "decision_resolved",
        "decision:ef1e4d75-fdd9-4fb3-841a-432199e1072d",
        "INFRA-445",
        "2026-09-22T14:20:24.380882+00:00",
        "decision ef1e4d75-fdd9-4fb3-841a-432199e1072d resolved approved: "
        "option 1: integrate on the founder shape first, then the owned "
        "integration branch",
    ),
    (
        SESSION,
        "decision_resolved",
        "decision:9eb5a807-8120-4e83-94ce-708a0d7203c6",
        "INFRA-416",
        "2026-09-22T14:21:12.488964+00:00",
        "decision 9eb5a807-8120-4e83-94ce-708a0d7203c6 resolved approved: "
        "Option 1: amend the ticket and rebase onto main",
    ),
)


def _rebind_cell(database: Database, session_id: str) -> None:
    """Rotate ``cell-demo`` onto one session, the way a seat rotation
    does -- the live cell's ``project_cells.session_id`` moved from the
    2026-09-21 session to the current one between these wakes."""

    with database.transaction() as connection:
        connection.execute(
            "UPDATE project_cells SET session_id = ?, updated_at = ? "
            "WHERE cell_id = 'cell-demo'",
            (session_id, NOW.isoformat()),
        )


def _pane_envelope(event: dict[str, object], text: str) -> str:
    """The sidecar's channel envelope for one delivered wire event,
    with ``text`` as the pane line -- so the assertion is about what the
    lead's own recognizer (:func:`native_intent.is_hermes_signal`) will
    accept for THIS wire message, not about a field in isolation."""

    attributes = "".join(
        f' {name}="{event[name]}"'
        for name in ("kind", "packet_id", "event_id", "issue_id")
        if name in event
    )
    return f'<channel source="hermes-control"{attributes}>{text}</channel>'


@pytest.mark.asyncio
class TestReadinessWakesUnderAnUnreconciledInput:
    """INFRA-467: an idle lead's readiness wakes reach the channel while
    a native human prompt is still awaiting reconciliation."""

    def _seed_the_live_wakes(
        self, database: Database
    ) -> dict[str, tuple[str, ...]]:
        """The 12 live rows, committed through the real
        ``LeadTerminalWakes.commit`` under their own timestamps and
        under the session each one actually belongs to -- keyed by
        session, because the split is the point."""

        clock = iter(
            datetime.fromisoformat(created_at)
            for _s, _k, _t, _i, created_at, _r in LIVE_UNDELIVERED_WAKES
        )
        wakes = LeadTerminalWakes(
            database=database,
            events=EventStore(database),
            now=lambda: next(clock),
        )
        seeded: dict[str, list[str]] = {SESSION: [], PRIOR_SESSION: []}
        for (
            session_id,
            kind,
            turn_key,
            issue_id,
            _created_at,
            reason,
        ) in LIVE_UNDELIVERED_WAKES:
            seeded[session_id].append(
                wakes.commit(
                    TerminalWakeInput(
                        project_key="demo",
                        issue_id=issue_id,
                        cell_id="cell-demo",
                        session_id=UUID(session_id),
                        profile_alias="max-b",
                        turn_key=turn_key,
                        kind=kind,
                        reason=reason,
                    )
                ).wake_id
            )
        return {key: tuple(value) for key, value in seeded.items()}

    def _seed_the_rotated_out_session(self, database: Database) -> str:
        """Bind the cell to the 2026-09-21 session, fence it with a
        prompt of its own, then rotate the cell onto the current
        session -- the live sequence, so the prior session's six wakes
        sit behind their OWN unreconciled input."""

        _rebind_cell(database, PRIOR_SESSION)
        prior = record_prompt_submitted(
            database,
            session_id=PRIOR_SESSION,
            prompt="pause the 385 work until I look",
            events=EventStore(database),
        )
        assert prior.operation_id is not None
        _rebind_cell(database, SESSION)
        return prior.operation_id

    async def test_every_live_undelivered_readiness_wake_reaches_the_seat(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        """The acceptance, in the live shape: the CURRENT session's six
        publish in one pass and the seat's ack marks each ``delivered``.

        The rotated-out session's six are admitted by the same gate --
        the fix is not what holds them -- but reach no live channel and
        stay ``pending``, because nothing re-addresses a wake across a
        seat rotation. That is the honest ceiling of this change: six of
        the twelve, not twelve of twelve."""

        seat(bindings)
        seed_active_cell(database)
        prior_operation = self._seed_the_rotated_out_session(database)
        wake_ids = self._seed_the_live_wakes(database)
        # The one native prompt that fenced the current seat for nine
        # hours, recorded through the production entry point.
        receipt = record_prompt_submitted(
            database,
            session_id=SESSION,
            prompt="Is there more work",
            events=EventStore(database),
        )
        assert receipt.operation_id is not None
        assert unreconciled_inputs(database._connection, SESSION) == (
            receipt.operation_id,
        )
        # Both seats are fenced, each by its own input.
        assert unreconciled_inputs(database._connection, PRIOR_SESSION) == (
            prior_operation,
        )
        sidecar = await registered_sidecar(hub, capabilities)

        published = await hub.publish_pending()

        # The current session's six wakes, in commit order. INFRA-507:
        # the ``lead_input.received`` notice itself is no longer
        # channel-delivered -- it was the seat notice loop's feedback
        # edge -- while the fence it holds is unchanged. The prior
        # session's six are absent: ``publish`` returned ``"pending"``
        # for each, there being no live channel for a session the cell
        # no longer names.
        assert [entry for entry in published if "WORK_READY" in entry] == [
            f"HERMES_WORK_READY {wake_id}" for wake_id in wake_ids[SESSION]
        ]
        assert not any("HERMES_CONTROL_READY" in entry for entry in published)
        delivered = [await sidecar.receive() for _ in range(len(published))]
        wake_events = [
            event for event in delivered if event["kind"] == "HERMES_WORK_READY"
        ]
        assert [event["packet_id"] for event in wake_events] == list(
            wake_ids[SESSION]
        )
        assert {event["session_id"] for event in wake_events} == {SESSION}
        for event in wake_events:
            await sidecar.send(
                {
                    "op": "ack",
                    "event_id": event["event_id"],
                    "packet_id": event["packet_id"],
                    "session_id": SESSION,
                }
            )
            assert (await sidecar.receive())["op"] == "ack_ok"
        states = {
            str(row["wake_id"]): (str(row["state"]), row["delivered_at"])
            for row in database.execute(
                "SELECT wake_id, state, delivered_at FROM lead_terminal_wakes"
            ).fetchall()
        }
        assert len(states) == 12
        for wake_id in wake_ids[SESSION]:
            assert states[wake_id][0] == "delivered"
            assert states[wake_id][1] is not None
        for wake_id in wake_ids[PRIOR_SESSION]:
            assert states[wake_id] == ("pending", None)
            # Admitted, durable, addressed to a session that no longer
            # has a channel: a routing gap this change does not close.
            assert (
                database.scalar(
                    "SELECT COUNT(*) FROM channel_events WHERE packet_id = ? "
                    "AND state = 'pending'",
                    (wake_id,),
                )
                == 1
            )
        # The fence itself is untouched: the prompt is still the lead's
        # to reconcile, in the turn these wakes just gave it.
        assert unreconciled_inputs(database._connection, SESSION) == (
            receipt.operation_id,
        )
        await sidecar.close()

    async def test_a_decision_record_wake_is_not_a_work_instruction(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        """INFRA-467: a delivered ``coordinator_action`` wake must NOT
        reach the pane in the ``Work <ISSUE-ID> <packet>`` shape.

        Every wake kind rides the one ``HERMES_WORK_READY`` envelope, so
        without the ``_issue_id`` kind filter the live row
        (``kind='coordinator_action'``, ``issue_id='INFRA-386'``) renders
        byte-identically to a genuine work-ready wake -- and
        ``prompts/claude-lead.md`` answers that exact shape by running
        ``target-issue`` on the named issue, committing a work claim, a
        worktree lease, an on-disk worktree and a Linear projection while
        the human prompt is still unreconciled. The second half of the
        test pins that a real ``work_ready`` wake still does carry its
        issue, so the filter narrowed nothing else."""

        seat(bindings)
        seed_active_cell(database)
        wakes = LeadTerminalWakes(
            database=database, events=EventStore(database), now=lambda: NOW
        )
        _session, kind, turn_key, issue_id, _created_at, reason = (
            LIVE_UNDELIVERED_WAKES[8]
        )
        assert (kind, issue_id) == ("coordinator_action", "INFRA-386")
        decision_wake = wakes.commit(
            TerminalWakeInput(
                project_key="demo",
                issue_id=issue_id,
                cell_id="cell-demo",
                session_id=UUID(SESSION),
                profile_alias="max-b",
                turn_key=turn_key,
                kind=kind,
                reason=reason,
            )
        ).wake_id
        work_wake = wakes.commit(
            TerminalWakeInput(
                project_key="demo",
                issue_id="INFRA-403",
                cell_id="cell-demo",
                session_id=UUID(SESSION),
                profile_alias="max-b",
                turn_key="work-ready:INFRA-403#deadbeefdeadbeef",
                kind="work_ready",
                reason="1 admitted issue(s) runnable now: INFRA-403",
            )
        ).wake_id
        sidecar = await registered_sidecar(hub, capabilities)

        await hub.publish_pending()

        events = {
            str(event["packet_id"]): event
            for event in [await sidecar.receive() for _ in range(2)]
        }
        decision_event = events[decision_wake]
        work_event = events[work_wake]

        # The lane issue is on the durable row and OFF the wire.
        assert (
            str(
                database.execute(
                    "SELECT issue_id FROM lead_terminal_wakes WHERE wake_id = ?",
                    (decision_wake,),
                ).fetchone()["issue_id"]
            )
            == "INFRA-386"
        )
        assert "issue_id" not in decision_event
        # So the lead's own recognizer cannot accept the work-instruction
        # line for this packet -- there is no issue to name -- and does
        # accept the plain readiness line it actually renders.
        assert not is_hermes_signal(
            _pane_envelope(decision_event, f"Work INFRA-386 {decision_wake}")
        )
        assert is_hermes_signal(
            _pane_envelope(decision_event, f"Work {decision_wake} ready.")
        )

        # A genuine work-ready wake is unchanged: it still names its
        # issue on the wire and still renders the work instruction.
        assert work_event["issue_id"] == "INFRA-403"
        assert is_hermes_signal(
            _pane_envelope(work_event, f"Work INFRA-403 {work_wake}")
        )
        await sidecar.close()

    async def test_a_work_ready_wake_is_still_fenced_in_the_same_pass(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        """The narrowing is exact: the wake that names work to START
        stays pending, with its single ``continuation.held_unreconciled``
        row, while the readiness wakes beside it publish."""

        seat(bindings)
        seed_active_cell(database)
        decision_wake = self._seed_the_live_wakes(database)[SESSION][0]
        wakes = LeadTerminalWakes(
            database=database, events=EventStore(database), now=lambda: NOW
        )
        work_wake = wakes.commit(
            TerminalWakeInput(
                project_key="demo",
                issue_id="ENG-9",
                cell_id="cell-demo",
                session_id=UUID(SESSION),
                profile_alias="max-b",
                turn_key="work-ready:ENG-9#deadbeefdeadbeef",
                kind="work_ready",
                reason="1 admitted issue(s) runnable now: ENG-9",
            )
        ).wake_id
        record_prompt_submitted(
            database,
            session_id=SESSION,
            prompt="stop and wait for me",
            events=EventStore(database),
        )
        sidecar = await registered_sidecar(hub, capabilities)

        published = await hub.publish_pending()

        assert f"HERMES_WORK_READY {decision_wake}" in published
        assert f"HERMES_WORK_READY {work_wake}" not in published
        held = database.execute(
            "SELECT state FROM lead_terminal_wakes WHERE wake_id = ?",
            (work_wake,),
        ).fetchone()
        assert str(held["state"]) == "pending"
        assert (
            database.scalar(
                "SELECT COUNT(*) FROM events WHERE event_type = "
                "'continuation.held_unreconciled' AND aggregate_id = ?",
                (work_wake,),
            )
            == 1
        )
        assert (
            database.scalar(
                "SELECT COUNT(*) FROM channel_events WHERE packet_id = ?",
                (work_wake,),
            )
            == 0
        )
        await sidecar.close()


def seed_assignment(
    database: Database,
    *,
    assignment_id: str = ASSIGNMENT_ID,
    issue_id: str = "ENG-9",
    session_id: str = SESSION,
    state: str = "published",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, "
            "cell_id, session_id, profile_alias, instruction_id, "
            "queue_transition, state, created_at, updated_at, "
            "acknowledged_at) VALUES (?, 1, 'demo', ?, "
            "'cell-demo', ?, 'max-b', 'chat-ENG-9', "
            "'queued->in_development', ?, ?, ?, NULL)",
            (
                assignment_id,
                issue_id,
                session_id,
                state,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


@pytest.mark.asyncio
class TestAssignmentEvents:
    """INFRA-195: assignment packets ride the channel with exact ACK."""

    async def test_a_published_assignment_reaches_the_exact_session(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        seat(bindings)
        seed_active_cell(database)
        seed_assignment(database)
        sidecar = await registered_sidecar(hub, capabilities)

        published = await hub.publish_pending()

        assert published == (f"HERMES_ASSIGNMENT_READY {ASSIGNMENT_ID}",)
        event = await sidecar.receive()
        assert event["op"] == "event"
        assert event["kind"] == "HERMES_ASSIGNMENT_READY"
        assert event["packet_id"] == ASSIGNMENT_ID
        assert event["session_id"] == SESSION
        await sidecar.close()

    async def test_the_exact_channel_ack_acknowledges_the_ledger(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        seat(bindings)
        seed_active_cell(database)
        seed_assignment(database)
        sidecar = await registered_sidecar(hub, capabilities)
        await hub.publish_pending()
        event = await sidecar.receive()

        await sidecar.send(
            {
                "op": "ack",
                "event_id": event["event_id"],
                "packet_id": ASSIGNMENT_ID,
                "session_id": SESSION,
            }
        )
        reply = await sidecar.receive()

        assert reply == {"op": "ack_ok", "event_id": event["event_id"]}
        row = database.execute(
            "SELECT state, acknowledged_at FROM lead_assignments "
            "WHERE assignment_id = ?",
            (ASSIGNMENT_ID,),
        ).fetchone()
        assert str(row["state"]) == "acknowledged"
        assert row["acknowledged_at"] is not None
        await sidecar.close()

    async def test_an_unacked_assignment_event_survives_the_repair_sweep(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        """The bootstrap defect, inverted: only the assignment ledger's
        own terminal state may supersede its channel event — a delivery
        marked elsewhere never consumes the exact-ACK contract."""

        seat(bindings)
        seed_active_cell(database)
        seed_assignment(database)
        await hub.publish(
            kind="HERMES_ASSIGNMENT_READY",
            packet_id=ASSIGNMENT_ID,
            cell_id="cell-demo",
            session_id=SESSION,
        )

        await hub.publish_pending()

        state = database.scalar(
            "SELECT state FROM channel_events WHERE packet_id = ?",
            (ASSIGNMENT_ID,),
        )
        assert str(state) != "superseded"

        # Once the ledger itself is terminal (acknowledged through the
        # fallback drain), the event supersedes and never replays.
        with database.transaction() as connection:
            connection.execute(
                "UPDATE lead_assignments SET state = 'acknowledged' "
                "WHERE assignment_id = ?",
                (ASSIGNMENT_ID,),
            )
        await hub.publish_pending()
        state = database.scalar(
            "SELECT state FROM channel_events WHERE packet_id = ?",
            (ASSIGNMENT_ID,),
        )
        assert str(state) == "superseded"

    async def test_a_held_assignment_is_not_published_while_an_unheld_one_is(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        """INFRA-297: a durable replay hold keeps the channel hub from
        ever surfacing the held packet, while an unrelated unheld
        packet still replicates normally."""

        seat(bindings)
        seed_active_cell(database)
        unheld_id = "d" * 32
        seed_assignment(database, assignment_id=ASSIGNMENT_ID, issue_id="ENG-9")
        seed_assignment(database, assignment_id=unheld_id, issue_id="ENG-10")
        holds = AssignmentReplayHolds(database, events=EventStore(database))
        holds.hold(
            assignment_id=ASSIGNMENT_ID, session_id=SESSION, reason="stale"
        )
        sidecar = await registered_sidecar(hub, capabilities)

        published = await hub.publish_pending()

        assert published == (f"HERMES_ASSIGNMENT_READY {unheld_id}",)
        event = await sidecar.receive()
        assert event["packet_id"] == unheld_id
        held_event = database.execute(
            "SELECT 1 FROM channel_events WHERE packet_id = ?",
            (ASSIGNMENT_ID,),
        ).fetchone()
        assert held_event is None
        await sidecar.close()

    async def test_after_release_only_the_successor_is_published(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        """Once the hold's supersede transition releases it, the OLD
        packet stays terminal (never gains a channel event) and the
        fresh successor epoch is what replicates."""

        seat(bindings)
        seed_active_cell(database)
        package_hash = "f" * 64
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO worker_bindings("
                "binding_id, cell_id, generation, session_id, "
                "profile_alias, state, bound_at) VALUES "
                "('wb-cell-demo-1', 'cell-demo', 1, ?, 'max-b', "
                "'active', ?)",
                (SESSION, NOW.isoformat()),
            )
            # The identity re-proof ``supersede_with_corrected_instruction``
            # runs now also requires a resolved package snapshot bound to
            # this exact cell/generation whenever the packet carries one.
            connection.execute(
                "INSERT INTO role_package_snapshots("
                "content_hash, package_id, role, canonical_json, "
                "created_at) VALUES (?, 'project-implementer-v1', "
                "'implementer', '{}', ?)",
                (package_hash, NOW.isoformat()),
            )
            connection.execute(
                "INSERT INTO seat_package_bindings("
                "seat_id, generation, content_hash, bound_at) "
                "VALUES ('cell-demo', 1, ?, ?)",
                (package_hash, NOW.isoformat()),
            )
            # Likewise now mandatory: an active development work claim
            # and an un-reclaimed worktree lease naming the same issue.
            connection.execute(
                "INSERT INTO work_claims("
                "claim_id, project_key, issue_id, cell_id, role, "
                "child_lane, state, opened_at, closed_at, closed_reason, "
                "updated_at) VALUES ('claim-1', 'demo', 'ENG-9', "
                "'cell-demo', 'development', '', 'active', ?, NULL, "
                "NULL, ?)",
                (NOW.isoformat(), NOW.isoformat()),
            )
            connection.execute(
                "INSERT INTO worktree_leases("
                "lease_id, project_key, issue_id, repo_path, path, "
                "branch, remote, state, writer_role, cleanup_owner, "
                "acquired_at, updated_at) VALUES ('lease-1', 'demo', "
                "'ENG-9', '/repo', '/repo/wt', 'feature/x', 'origin', "
                "'active', 'fable', NULL, ?, ?)",
                (NOW.isoformat(), NOW.isoformat()),
            )
            connection.execute(
                "INSERT INTO lead_assignments("
                "assignment_id, schema_version, project_key, issue_id, "
                "cell_id, session_id, profile_alias, instruction_id, "
                "queue_transition, state, created_at, updated_at, "
                "acknowledged_at, seat_generation, package_hash, "
                "work_claim_id, worktree_lease_id) VALUES "
                "(?, 1, 'demo', 'ENG-9', 'cell-demo', ?, 'max-b', "
                "'chat-ENG-9', 'queued->in_development', 'published', "
                "?, ?, NULL, 1, ?, 'claim-1', 'lease-1')",
                (
                    ASSIGNMENT_ID,
                    SESSION,
                    NOW.isoformat(),
                    NOW.isoformat(),
                    package_hash,
                ),
            )
        events_store = EventStore(database)
        holds = AssignmentReplayHolds(database, events=events_store)
        holds.hold(
            assignment_id=ASSIGNMENT_ID, session_id=SESSION, reason="stale"
        )
        assignments = LeadAssignments(database, events=events_store)
        outcome = supersede_with_corrected_instruction(
            database,
            events=events_store,
            assignments=assignments,
            assignment_id=ASSIGNMENT_ID,
            session_id=SESSION,
            instruction="corrected instruction",
            reason="stale",
        )
        sidecar = await registered_sidecar(hub, capabilities)

        published = await hub.publish_pending()

        assert published == (
            f"HERMES_ASSIGNMENT_READY {outcome.successor_assignment_id}",
        )
        event = await sidecar.receive()
        assert event["packet_id"] == outcome.successor_assignment_id
        old_event = database.execute(
            "SELECT 1 FROM channel_events WHERE packet_id = ?",
            (ASSIGNMENT_ID,),
        ).fetchone()
        assert old_event is None
        await sidecar.close()

    async def test_replay_skips_a_held_assignment_and_leaves_it_untouched(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        """INFRA-297 packet 3: the reviewer's reproduction -- a stale
        packet with an existing pending ``channel_events`` row, held,
        then reconnected -- must never have the held event resent (nor
        marked published); an unrelated pending event still replays
        normally on the exact same reconnect."""

        seat(bindings)
        seed_active_cell(database)
        unheld_id = "d" * 32
        seed_assignment(database, assignment_id=ASSIGNMENT_ID, issue_id="ENG-9")
        seed_assignment(database, assignment_id=unheld_id, issue_id="ENG-10")
        # No sidecar registered yet: both events durably enqueue as
        # 'pending' -- exactly the shape a reconnect's ``_replay`` must
        # resend from.
        await hub.publish_pending()
        for packet_id in (ASSIGNMENT_ID, unheld_id):
            assert (
                database.scalar(
                    "SELECT state FROM channel_events WHERE packet_id = ?",
                    (packet_id,),
                )
                == "pending"
            )

        holds = AssignmentReplayHolds(database, events=EventStore(database))
        holds.hold(assignment_id=ASSIGNMENT_ID, session_id=SESSION, reason="stale")

        sidecar = await registered_sidecar(hub, capabilities)

        event = await sidecar.receive()
        assert event["packet_id"] == unheld_id
        assert event["kind"] == "HERMES_ASSIGNMENT_READY"

        held_row = database.execute(
            "SELECT state, attempts FROM channel_events WHERE packet_id = ?",
            (ASSIGNMENT_ID,),
        ).fetchone()
        assert str(held_row["state"]) == "pending"
        assert int(held_row["attempts"]) == 0
        unheld_row = database.execute(
            "SELECT state, attempts FROM channel_events WHERE packet_id = ?",
            (unheld_id,),
        ).fetchone()
        assert str(unheld_row["state"]) == "published"
        assert int(unheld_row["attempts"]) == 1
        await sidecar.close()

    async def test_replay_counts_only_events_actually_sent(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Root audit gap 3: a hold can land between ``_replay``'s own
        check and ``_send_event``'s shared guard. The replay receipt must
        count only events actually written and marked published -- never
        an event the shared guard refused."""

        seat(bindings)
        seed_active_cell(database)
        other_id = "d" * 32
        seed_assignment(database, assignment_id=ASSIGNMENT_ID, issue_id="ENG-9")
        seed_assignment(database, assignment_id=other_id, issue_id="ENG-10")
        await hub.publish_pending()

        holds = AssignmentReplayHolds(database, events=EventStore(database))
        real_check = hub._assignment_hold_active

        def racing_check(*, kind: str, packet_id: str) -> bool:
            # ``_replay``'s own pre-check sees no hold; the hold commits
            # right after, so the send claim transaction inside
            # ``_send_event`` sees it and refuses before any byte.
            if packet_id == ASSIGNMENT_ID:
                holds.hold(
                    assignment_id=ASSIGNMENT_ID,
                    session_id=SESSION,
                    reason="landed between check and send",
                )
                return False
            return real_check(kind=kind, packet_id=packet_id)

        monkeypatch.setattr(hub, "_assignment_hold_active", racing_check)
        receipts: list[int] = []
        real_record = hub._record_replay

        def capture(session_id: str, replay_count: int) -> None:
            receipts.append(replay_count)
            real_record(session_id, replay_count)

        monkeypatch.setattr(hub, "_record_replay", capture)

        sidecar = await registered_sidecar(hub, capabilities)
        event = await sidecar.receive()
        assert event["packet_id"] == other_id

        assert receipts == [1]
        held_row = database.execute(
            "SELECT state, attempts FROM channel_events WHERE packet_id = ?",
            (ASSIGNMENT_ID,),
        ).fetchone()
        assert str(held_row["state"]) == "pending"
        assert int(held_row["attempts"]) == 0
        await sidecar.close()

    async def test_a_hold_committing_before_the_send_claim_sends_zero_bytes(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Packet 3 ordering boundary, hold-first: replay selected the
        pending event (its pre-check saw no hold), then the hold commits
        before ``_send_event``'s claim transaction. The claim refuses:
        zero bytes reach the peer, the row stays pending with zero
        attempts and no published_at."""

        seat(bindings)
        seed_active_cell(database)
        seed_assignment(database, assignment_id=ASSIGNMENT_ID, issue_id="ENG-9")
        await hub.publish_pending()  # durably pending: no sidecar yet
        holds = AssignmentReplayHolds(database, events=EventStore(database))
        real_write = hub._write
        written: list[dict[str, object]] = []

        async def counting_write(writer, message):  # type: ignore[no-untyped-def]
            written.append(message)
            await real_write(writer, message)

        monkeypatch.setattr(hub, "_write", counting_write)
        real_pre = hub._assignment_hold_active

        def hold_lands_after_selection(*, kind: str, packet_id: str) -> bool:
            if packet_id == ASSIGNMENT_ID:
                holds.hold(
                    assignment_id=ASSIGNMENT_ID, session_id=SESSION, reason="stale"
                )
                return False
            return real_pre(kind=kind, packet_id=packet_id)

        monkeypatch.setattr(hub, "_assignment_hold_active", hold_lands_after_selection)
        sidecar = await registered_sidecar(hub, capabilities)  # triggers replay
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(sidecar.reader.readline(), timeout=0.3)
        assert [m for m in written if m.get("op") == "event"] == []
        row = database.execute(
            "SELECT state, attempts, published_at FROM channel_events "
            "WHERE packet_id = ?",
            (ASSIGNMENT_ID,),
        ).fetchone()
        assert (str(row["state"]), int(row["attempts"]), row["published_at"]) == (
            "pending",
            0,
            None,
        )
        await sidecar.close()

    async def test_a_concurrent_hold_cannot_commit_before_the_enqueue(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Packet 3 ordering boundary, send-first (the exact hold-vs-
        enqueue barrier): while ``_send_event``'s transaction is open --
        hold checked, bytes just enqueued -- another connection (the
        CLI's ``assignment-hold``) attempts its own BEGIN IMMEDIATE. It
        cannot commit until the send commits; afterwards the event is on
        the wire, published once, and the later hold governs the ACK."""

        import sqlite3
        import threading
        import time

        seat(bindings)
        seed_active_cell(database)
        seed_assignment(database, assignment_id=ASSIGNMENT_ID, issue_id="ENG-9")
        await hub.publish_pending()  # durably pending: no sidecar yet
        real_enqueue = hub._enqueue
        hold_committed = threading.Event()
        observed: dict[str, bool] = {}

        def hold_from_another_connection() -> None:
            other = sqlite3.connect(str(database.path), isolation_level=None)
            other.execute("PRAGMA busy_timeout = 10000")
            other.execute("BEGIN IMMEDIATE")  # blocks on the open send tx
            other.execute(
                "INSERT INTO assignment_replay_holds(assignment_id, project_key, "
                "issue_id, session_id, reason, held_at) VALUES (?, 'demo', "
                "'ENG-9', ?, 'stale', ?)",
                (ASSIGNMENT_ID, SESSION, NOW.isoformat()),
            )
            other.execute("COMMIT")
            other.close()
            hold_committed.set()

        thread = threading.Thread(target=hold_from_another_connection)

        def enqueue_then_race(writer, message):  # type: ignore[no-untyped-def]
            real_enqueue(writer, message)
            if message.get("packet_id") == ASSIGNMENT_ID:
                thread.start()
                time.sleep(0.5)  # the send transaction stays open meanwhile
                observed["hold_committed_inside_send"] = hold_committed.is_set()

        monkeypatch.setattr(hub, "_enqueue", enqueue_then_race)
        sidecar = await registered_sidecar(hub, capabilities)  # triggers replay
        event = await sidecar.receive()
        assert event["packet_id"] == ASSIGNMENT_ID
        await asyncio.get_running_loop().run_in_executor(None, thread.join, 10)
        assert observed == {"hold_committed_inside_send": False}
        assert hold_committed.is_set()
        row = database.execute(
            "SELECT state, attempts FROM channel_events WHERE packet_id = ?",
            (ASSIGNMENT_ID,),
        ).fetchone()
        assert (str(row["state"]), int(row["attempts"])) == ("published", 1)
        await sidecar.send(
            {
                "op": "ack",
                "event_id": event["event_id"],
                "packet_id": ASSIGNMENT_ID,
                "session_id": SESSION,
            }
        )
        assert (await sidecar.receive())["reason"] == "assignment_held"
        await sidecar.close()

    async def test_a_failed_enqueue_records_no_published_attempt(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        seat(bindings)
        seed_active_cell(database)
        seed_assignment(database, assignment_id=ASSIGNMENT_ID, issue_id="ENG-9")
        await hub.publish_pending()

        def failing_enqueue(writer, message):  # type: ignore[no-untyped-def]
            raise OSError("transport refused the bytes")

        monkeypatch.setattr(hub, "_enqueue", failing_enqueue)
        sidecar = await registered_sidecar(hub, capabilities)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(sidecar.reader.readline(), timeout=0.3)
        row = database.execute(
            "SELECT state, attempts, published_at FROM channel_events "
            "WHERE packet_id = ?",
            (ASSIGNMENT_ID,),
        ).fetchone()
        assert (str(row["state"]), int(row["attempts"]), row["published_at"]) == (
            "pending",
            0,
            None,
        )
        await sidecar.close()

    async def test_a_hold_committing_after_the_send_claim_orders_after_the_send(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        """Packet 3 ordering boundary, send-first: the claim committed and
        the bytes went out; a hold that commits afterwards orders after
        the send and governs everything from then on -- the ACK is
        refused, a reconnect replay never resends it."""

        seat(bindings)
        seed_active_cell(database)
        seed_assignment(database, assignment_id=ASSIGNMENT_ID, issue_id="ENG-9")
        sidecar = await registered_sidecar(hub, capabilities)
        await hub.publish_pending()
        event = await sidecar.receive()
        assert event["packet_id"] == ASSIGNMENT_ID
        row = database.execute(
            "SELECT state, attempts FROM channel_events WHERE packet_id = ?",
            (ASSIGNMENT_ID,),
        ).fetchone()
        assert (str(row["state"]), int(row["attempts"])) == ("published", 1)

        AssignmentReplayHolds(database, events=EventStore(database)).hold(
            assignment_id=ASSIGNMENT_ID, session_id=SESSION, reason="stale"
        )
        await sidecar.send(
            {
                "op": "ack",
                "event_id": event["event_id"],
                "packet_id": ASSIGNMENT_ID,
                "session_id": SESSION,
            }
        )
        assert (await sidecar.receive())["reason"] == "assignment_held"
        second = await registered_sidecar(hub, capabilities)
        await sidecar.expect_closed()
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(second.reader.readline(), timeout=0.3)
        row = database.execute(
            "SELECT state, attempts FROM channel_events WHERE packet_id = ?",
            (ASSIGNMENT_ID,),
        ).fetchone()
        assert (str(row["state"]), int(row["attempts"])) == ("published", 1)
        await second.close()

    async def test_replay_journals_a_held_assignment_at_most_once_per_pass(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """Two held assignments in the same replay pass produce exactly
        one ``channel.assignment_held`` domain event -- a diagnostic
        breadcrumb, never a per-event flood -- and never blocks the
        replay pass itself."""

        events_store = EventStore(database)
        hub_instance = hub_for(database, bindings, capabilities, socket_path)
        await hub_instance.start()
        try:
            seat(bindings)
            seed_active_cell(database)
            second_held_id = "e" * 32
            seed_assignment(database, assignment_id=ASSIGNMENT_ID, issue_id="ENG-9")
            seed_assignment(database, assignment_id=second_held_id, issue_id="ENG-11")
            await hub_instance.publish_pending()
            holds = AssignmentReplayHolds(database, events=events_store)
            holds.hold(
                assignment_id=ASSIGNMENT_ID, session_id=SESSION, reason="stale"
            )
            holds.hold(
                assignment_id=second_held_id, session_id=SESSION, reason="stale"
            )

            sidecar = await registered_sidecar(hub_instance, capabilities)
            await sidecar.close()
        finally:
            await hub_instance.stop()

        held_events = [
            record
            for record in events_store.list_after(0)
            if record.event_type == "channel.assignment_held"
        ]
        assert len(held_events) == 1
        assert held_events[0].payload["packet_id"] in (
            ASSIGNMENT_ID,
            second_held_id,
        )
        assert held_events[0].payload["session_id"] == SESSION


@pytest.mark.asyncio
class TestHubRestartReplayProof:
    """INFRA-278 (Slice B): re-registering a live lead channel after a
    Hermes-control hub restart must never lose, duplicate, or
    misattribute an in-flight delivery. Builds on
    ``test_a_child_peer_connecting_first_after_hub_restart_is_refused_
    without_a_trace`` above (the seat-process-proof half of this
    story) with the ledger-settlement half: exactly one active
    registration after reconnect, exactly-once replay, and an
    acknowledgement that settles ``channel_events``,
    ``lead_assignments``, and ``lead_intake_deliveries`` together, one
    time, even across the restart.
    """

    async def test_restart_reregistration_replays_the_assignment_and_settles_every_ledger_exactly_once(  # noqa: E501
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        seat(bindings)
        seed_active_cell(database)
        seed_assignment(database)
        # A delivery row the OTHER intake path (metadata announcement,
        # or the Stop-hook poll) already claimed for this exact packet
        # -- the channel's own ACK must coalesce with it (INFRA-238),
        # exactly once, even across a restart.
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO lead_intake_deliveries("
                "delivery_id, kind, packet_id, cell_id, session_id, "
                "surface_uuid, state, attempts, claimed_at, updated_at"
                ") VALUES ('delivery-1', 'HERMES_ASSIGNMENT_READY', ?, "
                "'cell-demo', ?, '', 'announced', 1, ?, ?)",
                (ASSIGNMENT_ID, SESSION, NOW.isoformat(), NOW.isoformat()),
            )

        first = hub_for(database, bindings, capabilities, socket_path)
        await first.start()
        lead = await registered_sidecar(first, capabilities)
        first_registration_id = active_registration_id(database)

        status = await first.publish(
            kind="HERMES_ASSIGNMENT_READY",
            packet_id=ASSIGNMENT_ID,
            cell_id="cell-demo",
            session_id=SESSION,
        )
        assert status == "published"
        delivered = await lead.receive()
        assert delivered["kind"] == "HERMES_ASSIGNMENT_READY"
        assert delivered["packet_id"] == ASSIGNMENT_ID
        # The sidecar never acknowledges -- exactly the crash/restart
        # window this proves recovers.
        await lead.close()
        await first.stop()

        closed_row = registration_row(database, first_registration_id)
        assert str(closed_row["state"]) == "closed"
        assert str(closed_row["close_reason"]) == "hub_stopped"
        assert (
            database.scalar(
                "SELECT state FROM channel_events WHERE packet_id = ?",
                (ASSIGNMENT_ID,),
            )
            == "published"
        )

        second = hub_for(database, bindings, capabilities, socket_path)
        await second.start()
        try:
            reconnected = await registered_sidecar(second, capabilities)

            active_rows = database.execute(
                "SELECT registration_id FROM channel_registrations "
                "WHERE session_id = ? AND state = 'active'",
                (SESSION,),
            ).fetchall()
            assert len(active_rows) == 1
            second_registration_id = str(active_rows[0]["registration_id"])
            assert second_registration_id != first_registration_id
            assert (
                str(registration_row(database, first_registration_id)["state"])
                == "closed"
            )

            replayed = await reconnected.receive()
            assert replayed["kind"] == "HERMES_ASSIGNMENT_READY"
            assert replayed["packet_id"] == ASSIGNMENT_ID

            await reconnected.send(
                {
                    "op": "ack",
                    "event_id": replayed["event_id"],
                    "packet_id": ASSIGNMENT_ID,
                    "session_id": SESSION,
                }
            )
            assert (await reconnected.receive())["op"] == "ack_ok"

            # A duplicate ack of the SAME replayed event is a no-op --
            # duplicate replay/ack never double-settles anything.
            await reconnected.send(
                {
                    "op": "ack",
                    "event_id": replayed["event_id"],
                    "packet_id": ASSIGNMENT_ID,
                    "session_id": SESSION,
                }
            )
            assert (await reconnected.receive())["op"] == "ack_refused"

            assert (
                database.scalar(
                    "SELECT COUNT(*) FROM channel_events "
                    "WHERE packet_id = ? AND state = 'acked'",
                    (ASSIGNMENT_ID,),
                )
                == 1
            )
            assignment_row = database.execute(
                "SELECT state, acknowledged_at FROM lead_assignments "
                "WHERE assignment_id = ?",
                (ASSIGNMENT_ID,),
            ).fetchone()
            assert str(assignment_row["state"]) == "acknowledged"
            assert assignment_row["acknowledged_at"] is not None
            delivery_row = database.execute(
                "SELECT state FROM lead_intake_deliveries "
                "WHERE delivery_id = 'delivery-1'"
            ).fetchone()
            assert str(delivery_row["state"]) == "superseded"

            await reconnected.close()
        finally:
            await second.stop()

    async def test_concurrent_reconnect_for_the_same_identity_leaves_exactly_one_active(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """Claude Code re-spawns the sidecar identically for a lead AND
        a subagent inheriting the same identity (INFRA-255) -- exactly
        the shape a reconnect race after a restart can also produce.
        Both live processes genuinely descend from the seat (seat proof
        passes for both); only ``_ownership_conflict`` tells them
        apart. Whichever registers first wins; the other is refused as
        a live duplicate, never displacing the winner."""

        seat(bindings)
        peer_pid = sequence_pids(100, 200)
        proof = proofs_by_pid({100: True, 200: True})
        hub_instance = hub_for(
            database,
            bindings,
            capabilities,
            socket_path,
            peer_pid=peer_pid,
            seat_proof=proof,
        )
        await hub_instance.start()
        try:
            winner = await registered_sidecar(hub_instance, capabilities)

            loser = await Sidecar.connect(hub_instance.socket_path)
            await loser.send(register_message(issued_capability(capabilities)))
            reply = await loser.receive()
            assert reply == {
                "op": "refused",
                "reason": "duplicate live registration",
            }
            await loser.expect_closed()
            await loser.close()

            active_rows = database.execute(
                "SELECT registration_id FROM channel_registrations "
                "WHERE session_id = ? AND state = 'active'",
                (SESSION,),
            ).fetchall()
            assert len(active_rows) == 1

            await winner.close()
        finally:
            await hub_instance.stop()

    async def test_a_stale_generation_reconnect_after_restart_is_refused_and_journaled(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """A sidecar naming a superseded (older) generation after the
        seat has since relaunched -- the ordinary stale-sidecar shape
        -- is refused before any registration row is written, and the
        refusal is journaled as an actionable ``channel.blocked``
        receipt (unlike a seat-process refusal, see the test below)."""

        seat(bindings)
        first = hub_for(database, bindings, capabilities, socket_path)
        await first.start()
        lead = await registered_sidecar(first, capabilities)
        await lead.close()
        await first.stop()

        # The seat relaunches to a NEW generation while the hub is
        # down -- an ordinary restarted-lead fact, not a channel
        # concern at all.
        new_generation = advance_generation(bindings)
        assert new_generation > 1

        second = hub_for(
            database,
            bindings,
            capabilities,
            socket_path,
            control=ControlOperations(database, events=EventStore(database)),
        )
        await second.start()
        try:
            stale = await Sidecar.connect(second.socket_path)
            await stale.send(
                register_message(issued_capability(capabilities), generation=1)
            )
            reply = await stale.receive()
            assert reply == {
                "op": "refused",
                "reason": "stale binding generation",
            }
            await stale.expect_closed()
            await stale.close()

            blocked = database.execute(
                "SELECT result_json FROM control_operations "
                "WHERE session_id = ? AND kind = 'channel.blocked' "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (SESSION,),
            ).fetchone()
            assert blocked is not None
            assert (
                json.loads(str(blocked["result_json"]))["refusal"]
                == "stale binding generation"
            )
            assert (
                database.scalar(
                    "SELECT COUNT(*) FROM channel_registrations "
                    "WHERE session_id = ? AND state = 'active'",
                    (SESSION,),
                )
                == 0
            )

            genuine = await Sidecar.connect(second.socket_path)
            await genuine.send(
                register_message(
                    issued_capability(capabilities), generation=new_generation
                )
            )
            assert (await genuine.receive()) == {
                "op": "registered",
                "proto": 1,
            }
            await genuine.close()
        finally:
            await second.stop()

    async def test_a_failed_seat_proof_after_restart_is_refused_without_a_trace(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """A peer whose live process evidence fails
        ``seat_process_proof`` -- a trust-anchor argv-template mismatch
        included, exactly the ``False`` verdict this fake stands in
        for -- is refused before any row, event, or receipt is
        written, the FIRST registration after a restart included.
        Deliberately NOT journaled as ``channel.blocked`` -- unlike
        ``_refuse_registration``'s reasons (see the stale-generation
        test above), a parked, retrying child must never grow the
        ledger (see ``_seat_process_conflict``'s own docstring)."""

        seat(bindings)
        peer_pid = sequence_pids(500)
        proof = proofs_by_pid({500: False})
        hub_instance = hub_for(
            database,
            bindings,
            capabilities,
            socket_path,
            peer_pid=peer_pid,
            seat_proof=proof,
            control=ControlOperations(database, events=EventStore(database)),
        )
        await hub_instance.start()
        try:
            registrations_before = database.scalar(
                "SELECT COUNT(*) FROM channel_registrations "
                "WHERE session_id = ?",
                (SESSION,),
            )
            events_before = database.scalar("SELECT COUNT(*) FROM events")

            impostor = await Sidecar.connect(hub_instance.socket_path)
            await impostor.send(
                register_message(issued_capability(capabilities))
            )
            reply = await impostor.receive()
            assert reply == {"op": "refused", "reason": SEAT_PROCESS_REFUSAL}
            await impostor.expect_closed()
            await impostor.close()

            assert (
                database.scalar(
                    "SELECT COUNT(*) FROM channel_registrations "
                    "WHERE session_id = ?",
                    (SESSION,),
                )
                == registrations_before
            )
            assert database.scalar("SELECT COUNT(*) FROM events") == events_before
            assert (
                database.scalar(
                    "SELECT COUNT(*) FROM control_operations "
                    "WHERE session_id = ? AND kind = 'channel.blocked'",
                    (SESSION,),
                )
                == 0
            )
        finally:
            await hub_instance.stop()

    async def test_a_failed_restart_registers_nothing_and_loses_nothing(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """The new hub itself failing to start -- a permissions error,
        a full disk, a stale mount -- must register nothing and lose
        nothing: the durable event stays exactly where it was, and a
        LATER, successful restart still recovers it."""

        seat(bindings)
        seed_packets(database)
        first = hub_for(database, bindings, capabilities, socket_path)
        await first.start()
        lead = await registered_sidecar(first, capabilities)
        assert (
            await first.publish(
                kind="HERMES_CORRECTION_READY",
                packet_id=CORRECTION_ID,
                cell_id="cell-demo",
                session_id=SESSION,
            )
            == "published"
        )
        await lead.receive()
        await lead.close()
        await first.stop()

        # A socket path whose PARENT is actually a regular file:
        # ``start()``'s own ``mkdir(parents=True, exist_ok=True)``
        # cannot create a directory there and raises.
        blocked_parent = socket_path.parent / "not-a-directory"
        blocked_parent.write_text("occupied", encoding="utf-8")
        broken_socket_path = blocked_parent / "hub.sock"

        second = hub_for(database, bindings, capabilities, broken_socket_path)
        with pytest.raises(OSError):
            await second.start()

        assert (
            database.scalar(
                "SELECT state FROM channel_events WHERE packet_id = ?",
                (CORRECTION_ID,),
            )
            == "published"
        )
        assert (
            database.scalar(
                "SELECT COUNT(*) FROM channel_registrations "
                "WHERE session_id = ? AND state = 'active'",
                (SESSION,),
            )
            == 0
        )

        recovered = hub_for(database, bindings, capabilities, socket_path)
        await recovered.start()
        try:
            reconnected = await registered_sidecar(recovered, capabilities)
            replayed = await reconnected.receive()
            assert replayed["packet_id"] == CORRECTION_ID
            await reconnected.close()
        finally:
            await recovered.stop()


# INFRA-278 (slice C): a live-process argv shape a durable
# ``channel_trust_anchors`` template can match token for token, reused
# from the module-level ``SEAT_CLAUDE_ARGV``/``SIDECAR_ARGV`` fixtures
# above -- the anchor's own template IS ``SEAT_CLAUDE_ARGV``, so
# ``_argv_matches_template`` matches it against itself with no
# UUID-slot substitution needed.
RECONNECT_SEAT_PID = 9000


def insert_channel_trust_anchor(
    database: Database,
    *,
    anchor_id: str = "anchor-1",
    cell_id: str = "cell-demo",
    session_id: str = SESSION,
    state: str = "active",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO channel_trust_anchors("
            "anchor_id, cell_id, profile_alias, canonical_entry_path, "
            "entry_owner_uid, entry_sha256, dist_tree_sha256, "
            "manifest_name, manifest_version, channel_entry, build_mtime, "
            "launch_argv_template_json, workspace_uuid, surface_uuid, "
            "session_id, prompt_pattern, state, created_at, retired_at) "
            "VALUES (?, ?, 'max-b', '/opt/hermes-control/dist/main.js', "
            "501, 'entry-sha', 'dist-sha', 'hermes-control', '1.0.0', "
            "'server:hermes-control', ?, ?, 'workspace-1', 'surface-1', "
            "?, NULL, ?, ?, NULL)",
            (
                anchor_id,
                cell_id,
                NOW.isoformat(),
                json.dumps(list(SEAT_CLAUDE_ARGV)),
                session_id,
                state,
                NOW.isoformat(),
            ),
        )


class TestChannelRegistrationStatusOrphaning:
    """Reviewer correction (packet 4), read-time only: an active row
    whose incarnation is not the newest one recorded is never trusted
    as a live channel -- see ``TestHubIncarnationOrphaning`` below for
    the full hub-lifecycle version of this same guarantee."""

    def test_reports_orphaned_for_a_stale_incarnation(
        self, database: Database
    ) -> None:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO channel_hub_incarnations("
                "hub_incarnation_id, started_at) VALUES ('inc-1', ?)",
                (NOW.isoformat(),),
            )
            connection.execute(
                "INSERT INTO channel_hub_incarnations("
                "hub_incarnation_id, started_at) VALUES ('inc-2', ?)",
                ((NOW + timedelta(seconds=1)).isoformat(),),
            )
            connection.execute(
                "INSERT INTO channel_registrations("
                "registration_id, project_key, cell_id, session_id, "
                "profile_alias, generation, state, connected_at, "
                "hub_incarnation_id) VALUES ('reg-x', 'demo', 'cell-demo', "
                "?, 'max-b', 1, 'active', ?, 'inc-1')",
                (SESSION, NOW.isoformat()),
            )

        status = channel_registration_status(
            database, cell_id="cell-demo", session_id=SESSION
        )

        assert status.active is False
        assert status.reason == CHANNEL_ORPHANED

    def test_a_legacy_null_incarnation_row_is_also_orphaned(
        self, database: Database
    ) -> None:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO channel_hub_incarnations("
                "hub_incarnation_id, started_at) VALUES ('inc-1', ?)",
                (NOW.isoformat(),),
            )
            connection.execute(
                "INSERT INTO channel_registrations("
                "registration_id, project_key, cell_id, session_id, "
                "profile_alias, generation, state, connected_at) "
                "VALUES ('reg-legacy', 'demo', 'cell-demo', ?, 'max-b', "
                "1, 'active', ?)",
                (SESSION, NOW.isoformat()),
            )

        status = channel_registration_status(
            database, cell_id="cell-demo", session_id=SESSION
        )

        assert status.active is False
        assert status.reason == CHANNEL_ORPHANED


@pytest.mark.asyncio
class TestHubIncarnationOrphaning:
    """Reviewer correction (packet 4): an abrupt hub death (no graceful
    ``stop()``) never runs, so its ``channel_registrations`` rows stay
    durably ``active`` with no connection left to close them. A fresh
    hub's own ``start()`` records its own incarnation and closes every
    such orphaned row (``close_reason = "hub_lost"``) before it ever
    accepts a connection; ``channel_registration_status`` also refuses
    to trust an orphaned row directly.
    """

    async def test_abrupt_hub_death_orphans_the_row_and_recovery_is_not_already_registered(  # noqa: E501
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        seat(bindings)
        insert_channel_trust_anchor(database)
        seed_active_cell(database)
        first = hub_for(
            database,
            bindings,
            capabilities,
            socket_path,
            peer_pid=sequence_pids(100),
            parent_pid=lambda pid: RECONNECT_SEAT_PID if pid == 100 else None,
            seat_proof=proofs_by_pid({100: True}),
        )
        await first.start()
        lead = await registered_sidecar(first, capabilities)

        # Abrupt death: no graceful ``stop()`` -- the SQL row is never
        # closed, and neither the listening socket nor the lead's
        # still-open connection is ever explicitly closed either,
        # exactly like a killed process. (Closing either one first
        # would itself run the hub's own normal disconnect/close
        # handling -- the very thing an abrupt death never gets a
        # chance to run.) ``first`` is simply abandoned; ``second``
        # below claims the same socket path fresh.
        del lead

        active_row = database.execute(
            "SELECT state FROM channel_registrations WHERE session_id = ?",
            (SESSION,),
        ).fetchone()
        assert active_row is not None
        assert str(active_row["state"]) == "active"

        new_generation = advance_generation(bindings)
        assert new_generation == 2

        second = hub_for(
            database,
            bindings,
            capabilities,
            socket_path,
            peer_pid=sequence_pids(100),
            parent_pid=lambda pid: RECONNECT_SEAT_PID if pid == 100 else None,
            seat_proof=proofs_by_pid({100: True}),
        )
        await second.start()
        try:
            closed_row = database.execute(
                "SELECT state, close_reason FROM channel_registrations "
                "WHERE session_id = ?",
                (SESSION,),
            ).fetchone()
            assert closed_row is not None
            assert str(closed_row["state"]) == "closed"
            assert str(closed_row["close_reason"]) == "hub_lost"

            status = channel_registration_status(
                database, cell_id="cell-demo", session_id=SESSION
            )
            assert status.active is False

            stale = await Sidecar.connect(second.socket_path)
            await stale.send(
                register_message(issued_capability(capabilities), generation=1)
            )
            reply = await stale.receive()
            assert reply == {
                "op": "refused",
                "reason": "stale binding generation",
            }
            await stale.expect_closed()
            await stale.close()
        finally:
            await second.stop()

    async def test_graceful_restart_leaves_exactly_one_current_active_registration(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        seat(bindings)
        insert_channel_trust_anchor(database)
        seed_active_cell(database)
        first = hub_for(
            database,
            bindings,
            capabilities,
            socket_path,
            peer_pid=sequence_pids(100),
            parent_pid=lambda pid: RECONNECT_SEAT_PID if pid == 100 else None,
            seat_proof=proofs_by_pid({100: True}),
        )
        await first.start()
        lead = await registered_sidecar(first, capabilities)
        await lead.close()
        await first.stop()

        second = hub_for(
            database,
            bindings,
            capabilities,
            socket_path,
            peer_pid=sequence_pids(100),
            parent_pid=lambda pid: RECONNECT_SEAT_PID if pid == 100 else None,
            seat_proof=proofs_by_pid({100: True}),
        )
        await second.start()
        try:
            reconnected = await registered_sidecar(second, capabilities)
            await reconnected.close()

            active_rows = database.execute(
                "SELECT registration_id, hub_incarnation_id "
                "FROM channel_registrations "
                "WHERE session_id = ? AND state = 'active'",
                (SESSION,),
            ).fetchall()
            assert len(active_rows) == 1
            assert active_rows[0]["hub_incarnation_id"] == second._hub_incarnation_id
        finally:
            await second.stop()


class TestCloseSessionRegistrations:
    """INFRA-328 item 4: the public seam ``ProjectCellService`` composes
    (via an injected ``channel_close`` callable) to close a failed
    pre-confirmation session's own channel registration, so no active
    registration is ever left attached to a failed cell -- without
    reaching into the hub's private ``_close_registration`` or holding
    a live connection at all.
    """

    def _seed_active_registration(
        self,
        database: Database,
        *,
        registration_id: str,
        session_id: str,
        cell_id: str = "cell-demo",
    ) -> None:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO channel_registrations("
                "registration_id, project_key, cell_id, session_id, "
                "profile_alias, generation, state, connected_at) "
                "VALUES (?, 'demo', ?, ?, 'max-b', 1, 'active', ?)",
                (registration_id, cell_id, session_id, NOW.isoformat()),
            )

    def test_closes_only_the_named_sessions_active_rows_and_returns_the_count(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        hub = hub_for(
            database, bindings, capabilities, socket_path, now=lambda: NOW
        )
        self._seed_active_registration(
            database, registration_id="reg-a", session_id=SESSION
        )
        self._seed_active_registration(
            database,
            registration_id="reg-b",
            session_id=SESSION_2,
            cell_id="cell-other",
        )

        closed = hub.close_session_registrations(
            SESSION, reason="lead_start_failed"
        )

        assert closed == 1
        row = registration_row(database, "reg-a")
        assert str(row["state"]) == "closed"
        assert str(row["close_reason"]) == "lead_start_failed"
        [payload] = close_events(database, "reg-a")
        assert payload == {
            "session_id": SESSION,
            "cell_id": "cell-demo",
            "generation": 1,
            "close_reason": "lead_start_failed",
        }

        # The other session's active registration is untouched -- both
        # in state and in the journal.
        other = registration_row(database, "reg-b")
        assert str(other["state"]) == "active"
        assert close_events(database, "reg-b") == []

    def test_is_idempotent_and_reports_zero_with_no_active_row(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        hub = hub_for(
            database, bindings, capabilities, socket_path, now=lambda: NOW
        )

        # No registration at all yet: a no-op, not an error.
        assert (
            hub.close_session_registrations(SESSION, reason="lead_start_failed")
            == 0
        )

        self._seed_active_registration(
            database, registration_id="reg-a", session_id=SESSION
        )

        first = hub.close_session_registrations(SESSION, reason="lead_start_failed")
        second = hub.close_session_registrations(
            SESSION, reason="lead_start_failed"
        )

        assert first == 1
        assert second == 0
        # Journaled exactly once -- the already-closed row is untouched
        # by the second, idempotent call.
        assert len(close_events(database, "reg-a")) == 1


@pytest.mark.asyncio
class TestControlOperationEvents:
    """INFRA-195: recovery is provable through ACKable receipts."""

    async def test_reregistration_retries_confirmation_anchor_capture(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        class FlakyAnchors:
            attempts = 0
            captured = False

            def capture_after_confirmation(self, **_: object) -> None:
                self.attempts += 1
                if self.attempts == 1:
                    raise RuntimeError("transient capture failure")
                self.captured = True

        anchors = FlakyAnchors()
        hub = ChannelHub(
            database=database,
            bindings=bindings,
            capabilities=capabilities,
            socket_path=socket_path,
            anchors=anchors,  # type: ignore[arg-type]
        )
        await hub.start()
        try:
            seat(bindings)
            first = await registered_sidecar(hub, capabilities)
            await first.close()
            second = await registered_sidecar(hub, capabilities)
            await second.close()
        finally:
            await hub.stop()

        assert anchors.attempts == 2
        assert anchors.captured

    async def test_a_lifecycle_receipt_stays_off_the_model_channel(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """Runtime bookkeeping is durable but never starts a Fable turn."""

        operations = ControlOperations(database, events=EventStore(database))
        hub = ChannelHub(
            database=database,
            bindings=bindings,
            capabilities=capabilities,
            socket_path=socket_path,
            control=operations,
        )
        await hub.start()
        try:
            seat(bindings)
            recorded = operations.record(
                kind="daemon.restarted",
                project_key="demo",
                cell_id="cell-demo",
                session_id=SESSION,
                result={"interval_seconds": 30},
            )
            assert recorded is not None
            sidecar = await registered_sidecar(hub, capabilities)

            await hub.publish_pending()

            assert database.scalar(
                "SELECT COUNT(*) FROM channel_events WHERE packet_id = ?",
                (recorded.operation_id,),
            ) == 0
            await sidecar.close()
        finally:
            await hub.stop()

        assert operations.get(recorded.operation_id).state == "published"
        settled = operations.settle_maintenance_for_session(SESSION)
        assert recorded.operation_id in settled
        assert operations.get(recorded.operation_id).state == "acknowledged"

    async def test_a_replay_receipts_its_exact_count_including_zero(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        operations = ControlOperations(database, events=EventStore(database))
        hub = ChannelHub(
            database=database,
            bindings=bindings,
            capabilities=capabilities,
            socket_path=socket_path,
            control=operations,
        )
        await hub.start()
        try:
            seat(bindings)
            sidecar = await registered_sidecar(hub, capabilities)
            await sidecar.close()
        finally:
            await hub.stop()

        [receipt] = operations.pending_for_session(SESSION)
        assert receipt.kind == "channel.replayed"
        assert receipt.result == {"replay_count": 0}

    async def test_a_reregistration_gets_a_durable_receipt(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        operations = ControlOperations(database, events=EventStore(database))
        hub = ChannelHub(
            database=database,
            bindings=bindings,
            capabilities=capabilities,
            socket_path=socket_path,
            control=operations,
        )
        await hub.start()
        try:
            seat(bindings)
            first = await registered_sidecar(hub, capabilities)
            await first.close()
            second = await registered_sidecar(hub, capabilities)
            await second.close()
        finally:
            await hub.stop()

        kinds = {
            receipt.kind: receipt
            for receipt in operations.pending_for_session(SESSION)
        }
        assert "channel.reregistered" in kinds
        assert kinds["channel.reregistered"].result["prior_registrations"] >= 1

    async def test_a_refused_registration_records_one_blocked_receipt(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """Routine recovery must never require /mcp or a relaunch by
        hand: a refusal becomes one durable, actionable receipt, and a
        later successful registration supersedes it."""

        operations = ControlOperations(database, events=EventStore(database))
        hub = ChannelHub(
            database=database,
            bindings=bindings,
            capabilities=capabilities,
            socket_path=socket_path,
            control=operations,
        )
        await hub.start()
        try:
            # No seat binding exists yet: the registration is refused.
            sidecar = await Sidecar.connect(hub.socket_path)
            await sidecar.send(
                register_message(issued_capability(capabilities))
            )
            reply = await sidecar.receive()
            assert reply["op"] == "refused"
            await sidecar.close()

            [receipt] = _blocked_for(operations, SESSION)
            assert receipt.kind == "channel.blocked"
            assert receipt.result["refusal"] == reply["reason"]
            assert "reissued capability" in str(receipt.reason)

            # A duplicate refusal never floods: one live receipt.
            second = await Sidecar.connect(hub.socket_path)
            await second.send(
                register_message(issued_capability(capabilities))
            )
            await second.receive()
            await second.close()
            assert len(operations.pending_for_session(SESSION)) == 1

            # INFRA-430 correction ec769a6c, acceptance 3: acknowledging
            # the receipt must NOT silence a mismatch that is still
            # happening. The refusals after the ack republish exactly ONE
            # fresh live receipt -- one, not one per retry, because
            # ``record_in``'s one-live-row-per-dedup-key rule is the only
            # de-duplication left (the hub's own same-incident early
            # return, which returned whatever state the prior row was in,
            # is deleted).
            assert operations.acknowledge(
                receipt.operation_id, session_id=SESSION
            )
            for _ in range(3):
                third = await Sidecar.connect(hub.socket_path)
                await third.send(
                    register_message(issued_capability(capabilities))
                )
                await third.receive()
                await third.close()
            blocked_count = database.scalar(
                "SELECT COUNT(*) FROM control_operations "
                "WHERE session_id = ? AND kind = 'channel.blocked'",
                (SESSION,),
            )
            assert blocked_count == 2
            [live] = _blocked_for(operations, SESSION)
            assert live.operation_id != receipt.operation_id

            # The seat lands and registration succeeds: the blocked
            # receipt is healed by the recovery it was blocking on.
            seat(bindings)
            healed = await registered_sidecar(hub, capabilities)
            await healed.close()
        finally:
            await hub.stop()

        kinds = [
            receipt.kind
            for receipt in operations.pending_for_session(SESSION)
        ]
        assert "channel.blocked" not in kinds

    async def test_the_exact_channel_ack_settles_the_receipt(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        operations = ControlOperations(database, events=EventStore(database))
        hub = ChannelHub(
            database=database,
            bindings=bindings,
            capabilities=capabilities,
            socket_path=socket_path,
            control=operations,
        )
        await hub.start()
        try:
            seat(bindings)
            recorded = operations.record(
                kind="children.completed",
                project_key="demo",
                cell_id="cell-demo",
                session_id=SESSION,
                result={"issue_id": "ENG-9"},
            )
            assert recorded is not None
            sidecar = await registered_sidecar(hub, capabilities)
            await hub.publish_pending()
            target = await sidecar.receive()
            assert target["packet_id"] == recorded.operation_id
            assert target["kind"] == "HERMES_CONTROL_READY"
            await sidecar.send(
                {
                    "op": "ack",
                    "event_id": target["event_id"],
                    "packet_id": recorded.operation_id,
                    "session_id": SESSION,
                }
            )
            reply = await sidecar.receive()
            assert reply["op"] == "ack_ok"
            await sidecar.close()
        finally:
            await hub.stop()

        assert operations.get(recorded.operation_id).state == "acknowledged"

    async def test_a_seat_originated_input_is_never_channel_delivered(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """INFRA-507: the seat notice loop's only feedback edge is gone.

        A ``lead_input.received`` for a registered seat gains no channel
        event; a lead-actionable sibling for the same seat still does,
        and an event minted for an input before the rule is superseded
        once.
        """
        operations = ControlOperations(database, events=EventStore(database))
        hub = ChannelHub(
            database=database,
            bindings=bindings,
            capabilities=capabilities,
            socket_path=socket_path,
            control=operations,
        )
        await hub.start()
        try:
            seat(bindings)
            # Registered first: registration replays pending events, and
            # the one seeded below stands for an event minted before the
            # rule, which the next pass must supersede, not push.
            sidecar = await registered_sidecar(hub, capabilities)
            earlier = operations.record(
                kind="lead_input.received",
                project_key="demo",
                cell_id="cell-demo",
                session_id=SESSION,
                result={"input_event_id": "evt-earlier", "length": 210},
                dedup_key="lead_input:evt-earlier",
            )
            assert earlier is not None
            with database.transaction() as connection:
                connection.execute(
                    "INSERT INTO channel_events (event_id, kind, packet_id, "
                    "cell_id, session_id, state, created_at, updated_at) "
                    "VALUES (?, 'HERMES_CONTROL_READY', ?, 'cell-demo', ?, "
                    "'pending', ?, ?)",
                    (
                        "f" * 32,
                        earlier.operation_id,
                        SESSION,
                        "2026-09-23T04:49:00+00:00",
                        "2026-09-23T04:49:00+00:00",
                    ),
                )
            typed = operations.record(
                kind="lead_input.received",
                project_key="demo",
                cell_id="cell-demo",
                session_id=SESSION,
                result={"input_event_id": "evt-typed", "length": 216},
                dedup_key="lead_input:evt-typed",
            )
            completed = operations.record(
                kind="children.completed",
                project_key="demo",
                cell_id="cell-demo",
                session_id=SESSION,
                result={"issue_id": "ENG-9"},
            )
            assert typed is not None and completed is not None
            await hub.publish_pending()
            target = await sidecar.receive()
            assert target["packet_id"] == completed.operation_id
            await sidecar.close()
            await hub.publish_pending()
        finally:
            await hub.stop()

        rows = {
            str(row["packet_id"]): str(row["state"])
            for row in database.execute(
                "SELECT packet_id, state FROM channel_events "
                "WHERE kind = 'HERMES_CONTROL_READY'"
            ).fetchall()
        }
        assert typed.operation_id not in rows
        assert rows[earlier.operation_id] == "superseded"
        assert completed.operation_id in rows
        # The fence is unchanged: both inputs still await reconciliation.
        assert operations.get(typed.operation_id).state == "published"
        assert operations.get(earlier.operation_id).state == "published"

    async def test_reconnect_never_replays_a_seat_originated_notice(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """INFRA-507: an event minted for an input before the rule and not
        yet swept is not replayed when the seat's sidecar registers; a
        pending lead-actionable sibling still is."""
        operations = ControlOperations(database, events=EventStore(database))
        hub = ChannelHub(
            database=database,
            bindings=bindings,
            capabilities=capabilities,
            socket_path=socket_path,
            control=operations,
        )
        await hub.start()
        try:
            seat(bindings)
            earlier = operations.record(
                kind="lead_input.received",
                project_key="demo",
                cell_id="cell-demo",
                session_id=SESSION,
                result={"input_event_id": "evt-earlier", "length": 210},
                dedup_key="lead_input:evt-earlier",
            )
            completed = operations.record(
                kind="children.completed",
                project_key="demo",
                cell_id="cell-demo",
                session_id=SESSION,
                result={"issue_id": "ENG-9"},
            )
            assert earlier is not None and completed is not None
            with database.transaction() as connection:
                for event_id, packet_id in (
                    ("f" * 32, earlier.operation_id),
                    ("a" * 32, completed.operation_id),
                ):
                    connection.execute(
                        "INSERT INTO channel_events (event_id, kind, "
                        "packet_id, cell_id, session_id, state, created_at, "
                        "updated_at) VALUES (?, 'HERMES_CONTROL_READY', ?, "
                        "'cell-demo', ?, 'pending', ?, ?)",
                        (
                            event_id,
                            packet_id,
                            SESSION,
                            "2026-09-23T04:49:00+00:00",
                            "2026-09-23T04:49:00+00:00",
                        ),
                    )
            sidecar = await registered_sidecar(hub, capabilities)
            replayed = await sidecar.receive()
            assert replayed["packet_id"] == completed.operation_id
            await sidecar.close()
        finally:
            await hub.stop()

    def test_no_kind_native_intent_creates_is_channel_delivered(self) -> None:
        delivered = CONTROL_KINDS - NOT_CHANNEL_DELIVERED_CONTROL_KINDS
        assert LEAD_INPUT_RECEIVED_KIND in CONTROL_KINDS
        assert LEAD_INPUT_RECEIVED_KIND not in delivered

    async def test_children_refill_is_never_published_but_completed_is(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """INFRA-437: ``children.refill`` is settled silently at the
        Stop boundary, so ``publish_pending`` derives NO channel event
        for it -- while ``children.completed`` (the last completion,
        which reactivates the continuation) still reaches the exact
        session exactly as before. The refill row stays durable and
        ``published`` until the lead's own Stop hook settles it."""

        operations = ControlOperations(database, events=EventStore(database))
        hub = ChannelHub(
            database=database,
            bindings=bindings,
            capabilities=capabilities,
            socket_path=socket_path,
            control=operations,
        )
        await hub.start()
        try:
            seat(bindings)
            refill = operations.record(
                kind="children.refill",
                project_key="demo",
                cell_id="cell-demo",
                session_id=SESSION,
                result={"child_id": "child-a", "outstanding": 1, "completed": 1},
            )
            completed = operations.record(
                kind="children.completed",
                project_key="demo",
                cell_id="cell-demo",
                session_id=SESSION,
                result={"completed_children": 2},
            )
            assert refill is not None
            assert completed is not None
            sidecar = await registered_sidecar(hub, capabilities)
            await hub.publish_pending()
            target = await sidecar.receive()
            assert target["packet_id"] == completed.operation_id
            assert target["kind"] == "HERMES_CONTROL_READY"
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(sidecar.reader.readline(), timeout=0.3)
            # A second sweep still derives nothing for the refill.
            await hub.publish_pending()
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(sidecar.reader.readline(), timeout=0.3)
            await sidecar.close()
        finally:
            await hub.stop()

        assert (
            database.scalar(
                "SELECT COUNT(*) FROM channel_events WHERE packet_id = ?",
                (refill.operation_id,),
            )
            == 0
        )
        assert operations.get(refill.operation_id).state == "published"

    async def test_control_ready_wire_message_carries_kind_and_summary_detail(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """INFRA-340: normal channel intake exposes enough packet
        detail that the Builder does not need a SQLite query for each
        control notice -- the wire message's additive ``detail`` field
        carries the control operation's OWN kind and a short summary
        (``children.completed``: complete/outstanding counts; every
        other kind falls back to its bare name). Every existing field
        (``kind`` as the envelope kind, ``packet_id``, ``session_id``,
        ...) is unchanged."""

        operations = ControlOperations(database, events=EventStore(database))
        hub = ChannelHub(
            database=database,
            bindings=bindings,
            capabilities=capabilities,
            socket_path=socket_path,
            control=operations,
        )
        await hub.start()
        try:
            seat(bindings)
            completed = operations.record(
                kind="children.completed",
                project_key="demo",
                cell_id="cell-demo",
                session_id=SESSION,
                result={
                    "completed_children": 8,
                    "outstanding_children": 1,
                    "child_ids": [f"child-{i}" for i in range(8)],
                },
            )
            assert completed is not None
            sidecar = await registered_sidecar(hub, capabilities)
            await hub.publish_pending()
            target = await sidecar.receive()

            assert target["kind"] == "HERMES_CONTROL_READY"
            assert target["packet_id"] == completed.operation_id
            assert target["detail"] == {
                "kind": "children.completed",
                "summary": "children.completed: 8 complete, 1 outstanding",
            }
            await sidecar.send(
                {
                    "op": "ack",
                    "event_id": target["event_id"],
                    "packet_id": completed.operation_id,
                    "session_id": SESSION,
                }
            )
            ack_reply = await sidecar.receive()
            assert ack_reply["op"] == "ack_ok"
            # INFRA-437: ``children.refill`` is never channel-delivered
            # now (see ``test_children_refill_is_never_published_but_
            # completed_is``); its summary is pinned directly by
            # ``test_control_packet_summary_names_a_refill_selection``.
            await sidecar.close()
        finally:
            await hub.stop()

    async def test_silent_maintenance_receipts_never_derive_a_channel_event(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """Maintenance stays off-channel; actionable facts still ride it."""

        operations = ControlOperations(database, events=EventStore(database))
        hub = ChannelHub(
            database=database,
            bindings=bindings,
            capabilities=capabilities,
            socket_path=socket_path,
            control=operations,
        )
        await hub.start()
        try:
            seat(bindings)
            seed_active_cell(database)
            sidecar = await registered_sidecar(hub, capabilities)
            await hub.publish_pending()
            silent = operations.record(
                kind="intake.dedup_repaired",
                project_key="demo",
                cell_id="cell-demo",
                session_id=SESSION,
                result={"superseded_events": 1},
            )
            actionable = operations.record(
                kind="children.completed",
                project_key="demo",
                cell_id="cell-demo",
                session_id=SESSION,
                result={"issue_id": "ENG-9"},
            )
            assert silent is not None
            assert actionable is not None

            await hub.publish_pending()

            target = await sidecar.receive()
            assert target["packet_id"] == actionable.operation_id
            assert target["kind"] == "HERMES_CONTROL_READY"
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(sidecar.reader.readline(), timeout=0.3)
            await sidecar.close()
        finally:
            await hub.stop()

        maintenance_event = database.scalar(
            "SELECT COUNT(*) FROM channel_events WHERE packet_id = ?",
            (silent.operation_id,),
        )
        assert int(maintenance_event) == 0


@pytest.mark.asyncio
class TestConsumedPacketRepair:
    """Live regression: consumed packets must never replay as events."""

    async def test_consumed_packets_are_never_derived_and_get_superseded(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        seat(bindings)
        seed_active_cell(database)
        seed_packets(database)
        # Both packets grew channel events while still pending...
        await hub.publish(
            kind="HERMES_WORK_READY",
            packet_id=WAKE_ID,
            cell_id="cell-demo",
            session_id=SESSION,
        )
        await hub.publish(
            kind="HERMES_CORRECTION_READY",
            packet_id=CORRECTION_ID,
            cell_id="cell-demo",
            session_id=SESSION,
        )
        # ...and were then consumed through another path (the
        # Stop-hook poll, an operator signal) before any channel ACK.
        with database.transaction() as connection:
            connection.execute(
                "UPDATE lead_terminal_wakes SET state = 'delivered' WHERE wake_id = ?",
                (WAKE_ID,),
            )
            connection.execute(
                "UPDATE lead_corrections SET state = 'acknowledged' "
                "WHERE correction_id = ?",
                (CORRECTION_ID,),
            )

        published = await hub.publish_pending()

        assert published == ()
        states = {
            str(row["packet_id"]): str(row["state"])
            for row in database.execute(
                "SELECT packet_id, state FROM channel_events"
            ).fetchall()
        }
        assert states == {
            WAKE_ID: "superseded",
            CORRECTION_ID: "superseded",
        }

        # A registration after the repair replays nothing: the day-old
        # consumed wake can never wake the lead again.
        sidecar = await registered_sidecar(hub, capabilities)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(sidecar.reader.readline(), timeout=0.3)
        await sidecar.close()


def active_registration_id(database: Database, session_id: str = SESSION) -> str:
    value = database.scalar(
        "SELECT registration_id FROM channel_registrations "
        "WHERE session_id = ? AND state = 'active' "
        "ORDER BY connected_at DESC, rowid DESC LIMIT 1",
        (session_id,),
    )
    assert value is not None
    return str(value)


def registration_row(database: Database, registration_id: str) -> object:
    row = database.execute(
        "SELECT state, close_reason FROM channel_registrations "
        "WHERE registration_id = ?",
        (registration_id,),
    ).fetchone()
    assert row is not None
    return row


def close_events(database: Database, registration_id: str) -> list[dict[str, object]]:
    rows = database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'channel.closed' AND aggregate_id = ?",
        (registration_id,),
    ).fetchall()
    return [json.loads(str(row["payload_json"])) for row in rows]


class _DeadWriter:
    """A minimal stand-in for a StreamWriter whose transport already
    reports closing — used only to reproduce, deterministically, the
    race where a new registration arrives before the hub has finished
    processing an old peer's death (no real socket or task involved,
    so there is nothing left to race)."""

    def is_closing(self) -> bool:
        return True

    def close(self) -> None:
        pass


@pytest.mark.asyncio
class TestCloseReasons:
    """INFRA-197: durable, precise lifecycle truth on every close.

    ``close_reason`` used to be a single free-text 'disconnected' for
    every closed registration, and every close was silent — no
    journaled event. Live forensics needs to tell a peer's own
    disconnect apart from a supersede, a dead-transport reconnect, and
    a daemon shutdown, from the durable record alone.
    """

    async def test_a_peer_disconnect_records_disconnected_and_journals(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        seat(bindings)
        sidecar = await registered_sidecar(hub, capabilities)
        registration_id = active_registration_id(database)

        await sidecar.close()
        # The disconnect is processed by the hub's own connection task,
        # asynchronously with respect to this test — poll for it
        # rather than assume any particular number of loop iterations.
        deadline = asyncio.get_event_loop().time() + 2
        row = registration_row(database, registration_id)
        while str(row["state"]) != "closed":
            assert asyncio.get_event_loop().time() < deadline, (
                "the disconnect was never processed"
            )
            await asyncio.sleep(0.01)
            row = registration_row(database, registration_id)

        assert str(row["close_reason"]) == "disconnected"
        [payload] = close_events(database, registration_id)
        assert payload == {
            "session_id": SESSION,
            "cell_id": "cell-demo",
            "generation": 1,
            "close_reason": "disconnected",
        }

    async def test_a_live_supersede_records_superseded_and_closes_the_old_writer(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """INFRA-255: both fake sidecars in this test connect from the
        same test process, so the real peer-pid reader would report
        them as the SAME OS process regardless -- pinning both to an
        explicit, identical fake pid makes the "own sidecar
        reconnecting" case the test actually means to exercise
        independent of that coincidence (and of whether the real
        reader even works in this sandbox)."""

        seat(bindings)
        async with running_hub(
            database,
            bindings,
            capabilities,
            socket_path,
            peer_pid=sequence_pids(4242, 4242),
        ) as hub:
            first = await registered_sidecar(hub, capabilities)
            first_id = active_registration_id(database)

            second = await registered_sidecar(hub, capabilities)

            # The still-live prior transport is the one the hub itself
            # terminates as part of the supersede.
            await first.expect_closed()
            row = registration_row(database, first_id)
            assert str(row["state"]) == "superseded"
            assert str(row["close_reason"]) == "superseded"
            [payload] = close_events(database, first_id)
            assert payload["close_reason"] == "superseded"
            assert payload["session_id"] == SESSION
            assert payload["cell_id"] == "cell-demo"
            assert payload["generation"] == 1
            await second.close()

    async def test_a_replace_over_a_dead_transport_records_replaced_dead(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        """The common healthy reconnect: the old socket already died,
        but the hub's own disconnect task for it has not yet run, so
        the row is still 'active' and the hub's tracked writer is the
        only place the transport's death is visible. Swapping in a
        writer whose transport reports already-closing, without
        touching the real connection or its task at all, reproduces
        this exact race deterministically instead of depending on
        socket-close scheduling."""

        seat(bindings)
        first = await registered_sidecar(hub, capabilities)
        first_id = active_registration_id(database)

        hub._connections[SESSION] = _DeadWriter()  # type: ignore[assignment]

        second = await registered_sidecar(hub, capabilities)

        row = registration_row(database, first_id)
        assert str(row["state"]) == "superseded"
        assert str(row["close_reason"]) == "replaced_dead"
        [payload] = close_events(database, first_id)
        assert payload["close_reason"] == "replaced_dead"
        assert payload["session_id"] == SESSION

        await second.close()
        await first.close()

    async def test_stop_marks_open_registrations_hub_stopped_then_unlinks(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        seat(bindings)
        await registered_sidecar(hub, capabilities)
        registration_id = active_registration_id(database)

        await hub.stop()

        row = registration_row(database, registration_id)
        assert str(row["state"]) == "closed"
        assert str(row["close_reason"]) == "hub_stopped"
        [payload] = close_events(database, registration_id)
        assert payload["close_reason"] == "hub_stopped"
        assert not hub.socket_path.exists()

    async def test_pending_events_replay_after_a_superseded_close(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        seat(bindings)
        seed_packets(database)
        await hub.publish(
            kind="HERMES_CORRECTION_READY",
            packet_id=CORRECTION_ID,
            cell_id="cell-demo",
            session_id=SESSION,
        )
        first = await registered_sidecar(hub, capabilities)
        pending = await first.receive()
        assert pending["packet_id"] == CORRECTION_ID

        second = await registered_sidecar(hub, capabilities)
        await first.expect_closed()

        replayed = await second.receive()
        assert replayed["event_id"] == pending["event_id"]
        assert replayed["packet_id"] == CORRECTION_ID

        close_reason = database.scalar(
            "SELECT close_reason FROM channel_registrations "
            "WHERE session_id = ? AND state = 'superseded'",
            (SESSION,),
        )
        assert str(close_reason) == "superseded"
        await second.close()

    async def test_re_registration_replay_then_publish_pending_delivers_exactly_once(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        """INFRA-332: a same-boot cmux crash drops the registration and
        the seat re-registers on a fresh connection, same as the test
        above -- the pending correction must reach the new connection
        (no loss). A routine ``publish_pending`` derivation pass run
        right after that re-registration replay (the ``INFRA-475``/
        ``INFRA-534`` mechanism this slice proves, not a new one) must
        not re-deliver it: the correction's own source row
        (``lead_corrections.state``) stays ``'pending'`` until ack, so
        ``pending_push_entries`` still selects it, and it is
        ``publish``'s own ``channel_events.state == 'published'`` check
        that must hold the line against a duplicate wire send.
        """

        seat(bindings)
        # Only the correction: unlike ``seed_packets``, this seeds no
        # sibling ``HERMES_WORK_READY`` wake, so nothing else is
        # legitimately outstanding for ``publish_pending`` to deliver
        # for the first time -- any byte after the re-registration
        # replay would be a genuine duplicate of the SAME event.
        seed_active_cell(database)
        seed_pending_correction(database, correction_id=CORRECTION_ID)
        await hub.publish(
            kind="HERMES_CORRECTION_READY",
            packet_id=CORRECTION_ID,
            cell_id="cell-demo",
            session_id=SESSION,
        )
        first = await registered_sidecar(hub, capabilities)
        pending = await first.receive()
        assert pending["packet_id"] == CORRECTION_ID

        # Same-boot cmux crash: the connection drops and the seat
        # re-registers -- this IS the re-registration replay.
        second = await registered_sidecar(hub, capabilities)
        await first.expect_closed()
        replayed = await second.receive()
        assert replayed["event_id"] == pending["event_id"]
        assert replayed["packet_id"] == CORRECTION_ID

        # The second replay: a routine repair/publish tick right after
        # the re-registration. No bytes for this already-published
        # event may cross the wire a second time.
        await hub.publish_pending()
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(second.reader.readline(), timeout=0.3)
        assert database.scalar(
            "SELECT attempts FROM channel_events WHERE event_id = ?",
            (replayed["event_id"],),
        ) == 2  # the original publish plus the one reconnect resend

        # No loss either: the exact-session ack still lands and settles
        # the one durable event both passes shared.
        await second.send(
            {
                "op": "ack",
                "event_id": replayed["event_id"],
                "packet_id": CORRECTION_ID,
                "session_id": SESSION,
            }
        )
        assert (await second.receive())["op"] == "ack_ok"
        state = database.scalar(
            "SELECT state FROM channel_events WHERE event_id = ?",
            (replayed["event_id"],),
        )
        assert str(state) == "acked"
        await second.close()


@pytest.mark.asyncio
class TestRepairReceiptChurn:
    """INFRA-197: the repair sweep never feeds on its own receipts.

    Live evidence: with no publishable channel, every consumed
    ``intake.dedup_repaired`` receipt left behind a stale channel
    event the next sweep counted as a fresh repair, minting a new
    receipt each pass — one spurious wake per maintenance tick,
    indefinitely.
    """

    async def test_a_consumed_repair_receipt_never_mints_another(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        operations = ControlOperations(database, events=EventStore(database))
        hub = ChannelHub(
            database=database,
            bindings=bindings,
            capabilities=capabilities,
            socket_path=socket_path,
            control=operations,
        )
        await hub.start()
        try:
            seat(bindings)
            seed_active_cell(database)
            recorded = operations.record(
                kind="intake.dedup_repaired",
                project_key="demo",
                cell_id="cell-demo",
                session_id=SESSION,
                result={"superseded_events": 1},
            )
            assert recorded is not None
            await hub.publish(
                kind="HERMES_CONTROL_READY",
                packet_id=recorded.operation_id,
                cell_id="cell-demo",
                session_id=SESSION,
            )
            assert operations.acknowledge(
                recorded.operation_id, session_id=SESSION
            )

            await hub.publish_pending()

            # The stale event is still swept terminally...
            state = database.scalar(
                "SELECT state FROM channel_events WHERE packet_id = ?",
                (recorded.operation_id,),
            )
            assert str(state) == "superseded"
            # ...but the sweep of pure receipt churn mints nothing.
            kinds = [
                receipt.kind
                for receipt in operations.pending_for_session(SESSION)
            ]
            assert "intake.dedup_repaired" not in kinds
        finally:
            await hub.stop()

    async def test_a_consumed_ordinary_receipt_still_counts_as_repair(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """The INFRA-185 protection is intact: a stale event for any
        other consumed packet still supersedes and still receipts."""

        operations = ControlOperations(database, events=EventStore(database))
        hub = ChannelHub(
            database=database,
            bindings=bindings,
            capabilities=capabilities,
            socket_path=socket_path,
            control=operations,
        )
        await hub.start()
        try:
            seat(bindings)
            seed_active_cell(database)
            recorded = operations.record(
                kind="daemon.restarted",
                project_key="demo",
                cell_id="cell-demo",
                session_id=SESSION,
                result={"interval_seconds": 30},
            )
            assert recorded is not None
            await hub.publish(
                kind="HERMES_CONTROL_READY",
                packet_id=recorded.operation_id,
                cell_id="cell-demo",
                session_id=SESSION,
            )
            assert operations.acknowledge(
                recorded.operation_id, session_id=SESSION
            )

            await hub.publish_pending()

            state = database.scalar(
                "SELECT state FROM channel_events WHERE packet_id = ?",
                (recorded.operation_id,),
            )
            assert str(state) == "superseded"
            repairs = [
                receipt
                for receipt in operations.pending_for_session(SESSION)
                if receipt.kind == "intake.dedup_repaired"
            ]
            assert len(repairs) == 1
            assert repairs[0].result == {"superseded_events": 1}
        finally:
            await hub.stop()


class SignalPort:
    """Records the bounded fallback signal only (INFRA-238 Part 2)."""

    def __init__(self) -> None:
        self.signals: list[tuple[CmuxSurfaceRef, str]] = []
        self.alive = True
        # Correction be58e3ca: when set, deliver_intake_envelope awaits
        # this event before recording the signal -- lets a test park
        # one in-flight injection while a second caller runs to
        # completion around it.
        self.gate: asyncio.Event | None = None

    async def surface_alive(self, ref: CmuxSurfaceRef) -> bool:
        return self.alive

    async def deliver_intake_envelope(self, ref: CmuxSurfaceRef, envelope: str) -> None:
        if self.gate is not None:
            await self.gate.wait()
        self.signals.append((ref, envelope))

    async def set_status(self, workspace_uuid: str, key: str, value: str) -> None:
        pass

    async def notify(self, workspace_uuid: str, title: str, body: str) -> None:
        pass


class MutableClock:
    """An injectable clock a test can advance without a real sleep."""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def seed_stopped(database: Database, session_id: str, occurred_at: datetime) -> None:
    events = EventStore(database)
    with database.transaction() as connection:
        events.append(
            connection,
            EventInput(
                event_type="lead_turn.stopped",
                aggregate_type="lead_session",
                aggregate_id=session_id,
                actor="lead",
                payload={},
                occurred_at=occurred_at.isoformat(),
            ),
        )


def seed_channel_event(
    database: Database,
    *,
    event_id: str,
    kind: str,
    packet_id: str,
    session_id: str,
    state: str,
    stamp: datetime,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO channel_events("
            "event_id, kind, packet_id, cell_id, session_id, state, "
            "attempts, created_at, updated_at, published_at) VALUES "
            "(?, ?, ?, 'cell-demo', ?, ?, 1, ?, ?, ?)",
            (
                event_id,
                kind,
                packet_id,
                session_id,
                state,
                stamp.isoformat(),
                stamp.isoformat(),
                stamp.isoformat(),
            ),
        )


def release_hold(database: Database, assignment_id: str) -> None:
    """The exact write the supersede transition performs on release."""

    with database.transaction() as connection:
        connection.execute(
            "UPDATE assignment_replay_holds SET released_at = ?, "
            "release_reason = 'test release' WHERE assignment_id = ? "
            "AND released_at IS NULL",
            (NOW.isoformat(), assignment_id),
        )


@pytest.mark.asyncio
class TestAssignmentHoldsAcrossAckAndFallback:
    """INFRA-297 packet 3 (correction c3fda0b5): an unreleased replay
    hold is respected by the common channel ACK transaction (composed
    or plain assignments alike) and by the typed fallback -- at
    selection and again under the claim transaction."""

    async def test_a_held_plain_assignment_channel_ack_is_refused_unchanged(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        seat(bindings)
        seed_active_cell(database)
        seed_assignment(database, assignment_id=ASSIGNMENT_ID, issue_id="ENG-9")
        sidecar = await registered_sidecar(hub, capabilities)
        await hub.publish_pending()
        event = await sidecar.receive()
        assert event["packet_id"] == ASSIGNMENT_ID

        holds = AssignmentReplayHolds(database, events=EventStore(database))
        holds.hold(assignment_id=ASSIGNMENT_ID, session_id=SESSION, reason="stale")

        await sidecar.send(
            {
                "op": "ack",
                "event_id": event["event_id"],
                "packet_id": ASSIGNMENT_ID,
                "session_id": SESSION,
            }
        )
        reply = await sidecar.receive()
        assert reply == {
            "op": "ack_refused",
            "event_id": event["event_id"],
            "reason": "assignment_held",
        }
        assignment = database.execute(
            "SELECT state, acknowledged_at FROM lead_assignments "
            "WHERE assignment_id = ?",
            (ASSIGNMENT_ID,),
        ).fetchone()
        assert (str(assignment["state"]), assignment["acknowledged_at"]) == (
            "published",
            None,
        )
        channel_event = database.execute(
            "SELECT state FROM channel_events WHERE event_id = ?",
            (event["event_id"],),
        ).fetchone()
        assert str(channel_event["state"]) == "published"

        # Released (the supersede transition's own write), the very same
        # ACK settles both records.
        release_hold(database, ASSIGNMENT_ID)
        await sidecar.send(
            {
                "op": "ack",
                "event_id": event["event_id"],
                "packet_id": ASSIGNMENT_ID,
                "session_id": SESSION,
            }
        )
        assert await sidecar.receive() == {
            "op": "ack_ok",
            "event_id": event["event_id"],
        }
        assert (
            database.scalar(
                "SELECT state FROM lead_assignments WHERE assignment_id = ?",
                (ASSIGNMENT_ID,),
            )
            == "acknowledged"
        )
        await sidecar.close()

    def _seed_idle_published_assignment(
        self, database: Database, bindings: CmuxSurfaceBindings
    ) -> None:
        seat(bindings)
        seed_active_cell(database)
        seed_assignment(database, assignment_id=ASSIGNMENT_ID, issue_id="ENG-9")
        seed_channel_event(
            database,
            event_id="event-held",
            kind="HERMES_ASSIGNMENT_READY",
            packet_id=ASSIGNMENT_ID,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        seed_stopped(database, SESSION, NOW)

    def _fallback_markers(self, database: Database) -> int:
        return int(
            database.scalar(
                "SELECT COUNT(*) FROM events WHERE aggregate_type = "
                "'channel_event' AND aggregate_id = 'event-held'"
            )
            or 0
        )

    async def test_a_held_published_assignment_is_never_selected_or_signalled(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        self._seed_idle_published_assignment(database, bindings)
        AssignmentReplayHolds(database, events=EventStore(database)).hold(
            assignment_id=ASSIGNMENT_ID, session_id=SESSION, reason="stale"
        )
        port = SignalPort()
        clock = MutableClock(NOW + timedelta(seconds=91))
        hub = ChannelHub(
            database=database,
            bindings=bindings,
            capabilities=capabilities,
            socket_path=socket_path,
            port=port,
            now=clock,
        )

        fired = await hub.fallback_stalled_channel_events()

        assert fired == ()
        assert port.signals == []
        assert self._fallback_markers(database) == 0

    async def test_a_hold_landing_between_selection_and_claim_blocks_the_signal(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self._seed_idle_published_assignment(database, bindings)
        port = SignalPort()
        clock = MutableClock(NOW + timedelta(seconds=91))
        hub = ChannelHub(
            database=database,
            bindings=bindings,
            capabilities=capabilities,
            socket_path=socket_path,
            port=port,
            now=clock,
        )
        holds = AssignmentReplayHolds(database, events=EventStore(database))
        real_prefilter = hub._is_idle_bound_seat

        def hold_then_prefilter(*args: object, **kwargs: object) -> bool:
            # Selected while unheld; the hold lands right before the
            # claim transaction, which must see it.
            holds.hold(
                assignment_id=ASSIGNMENT_ID,
                session_id=SESSION,
                reason="landed after selection",
            )
            return real_prefilter(*args, **kwargs)

        monkeypatch.setattr(hub, "_is_idle_bound_seat", hold_then_prefilter)

        fired = await hub.fallback_stalled_channel_events()

        assert fired == ()
        assert port.signals == []
        assert self._fallback_markers(database) == 0
        # Without the hold the same seat/event fires exactly once.
        release_hold(database, ASSIGNMENT_ID)
        monkeypatch.setattr(hub, "_is_idle_bound_seat", real_prefilter)
        assert await hub.fallback_stalled_channel_events() == ("event-held",)
        assert port.signals == [
            (LEAD, f"HERMES_ASSIGNMENT_READY {ASSIGNMENT_ID}\n")
        ]


@pytest.mark.asyncio
class TestStalledChannelEventFallback:
    """INFRA-238 Part 2: an unconfirmed channel event for an exact
    live, idle, bound lead escalates -- exactly once, after one
    bounded interval -- to the same schema-validated short-envelope
    signal the operator's manual ``intake-signal`` command uses."""

    def hub(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
        port: SignalPort,
        clock: MutableClock,
        fallback_after_seconds: float = 90.0,
    ) -> ChannelHub:
        return ChannelHub(
            database=database,
            bindings=bindings,
            capabilities=capabilities,
            socket_path=socket_path,
            port=port,
            now=clock,
            fallback_after_seconds=fallback_after_seconds,
        )

    def seed_idle_stalled_wake(
        self, database: Database, bindings: CmuxSurfaceBindings
    ) -> None:
        """One idle, bound classic lead with exactly one 'published',
        unconfirmed HERMES_WORK_READY channel event -- no other
        assignment or channel-event evidence, so the seat is idle the
        moment a Stop is recorded, regardless of the candidate event's
        own publish time (INFRA-238's exclude_channel_event_id)."""

        seat(bindings)
        seed_active_cell(database)
        seed_packets(database)
        seed_channel_event(
            database,
            event_id="event-1",
            kind="HERMES_WORK_READY",
            packet_id=WAKE_ID,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        seed_stopped(database, SESSION, NOW)

    async def test_no_fallback_before_the_bounded_interval(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        self.seed_idle_stalled_wake(database, bindings)
        port = SignalPort()
        clock = MutableClock(NOW + timedelta(seconds=89))
        hub = self.hub(database, bindings, capabilities, socket_path, port, clock)

        fired = await hub.fallback_stalled_channel_events()

        assert fired == ()
        assert port.signals == []

    async def test_fires_exactly_once_then_never_again_including_after_a_restart(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        self.seed_idle_stalled_wake(database, bindings)
        port = SignalPort()
        clock = MutableClock(NOW + timedelta(seconds=91))
        hub = self.hub(database, bindings, capabilities, socket_path, port, clock)

        fired = await hub.fallback_stalled_channel_events()

        assert fired == ("event-1",)
        assert len(port.signals) == 1
        ref, envelope = port.signals[0]
        assert ref == LEAD
        assert envelope == f"HERMES_WORK_READY {WAKE_ID}\n"

        # A second tick on the SAME hub fires nothing more.
        again = await hub.fallback_stalled_channel_events()
        assert again == ()
        assert len(port.signals) == 1

        # A simulated daemon restart -- a brand new ChannelHub sharing
        # only the durable database and the same port -- still never
        # fires a second time; the one-shot claim is durable, not
        # in-memory.
        restarted = self.hub(
            database,
            bindings,
            capabilities,
            socket_path,
            port,
            MutableClock(NOW + timedelta(seconds=10_000)),
        )
        after_restart = await restarted.fallback_stalled_channel_events()
        assert after_restart == ()
        assert len(port.signals) == 1

    async def test_a_non_idle_seat_never_fires(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        self.seed_idle_stalled_wake(database, bindings)
        # A newer turn-starting input than the last Stop: a DIFFERENT
        # channel event, already acked, after the Stop -- the seat
        # started a fresh turn and is genuinely busy.
        seed_channel_event(
            database,
            event_id="event-2",
            kind="HERMES_CORRECTION_READY",
            packet_id=CORRECTION_ID,
            session_id=SESSION,
            state="acked",
            stamp=NOW + timedelta(seconds=10),
        )
        port = SignalPort()
        clock = MutableClock(NOW + timedelta(seconds=200))
        hub = self.hub(database, bindings, capabilities, socket_path, port, clock)

        fired = await hub.fallback_stalled_channel_events()

        assert fired == ()
        assert port.signals == []

    async def test_a_later_channel_confirmation_after_fallback_yields_one_intake(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        self.seed_idle_stalled_wake(database, bindings)
        port = SignalPort()
        clock = MutableClock(NOW + timedelta(seconds=91))
        hub = self.hub(database, bindings, capabilities, socket_path, port, clock)

        fired = await hub.fallback_stalled_channel_events()
        assert fired == ("event-1",)
        assert len(port.signals) == 1
        # The fallback types the envelope; it never itself settles the
        # source packet -- exactly like the operator's manual signal.
        assert (
            database.scalar(
                "SELECT state FROM lead_terminal_wakes WHERE wake_id = ?",
                (WAKE_ID,),
            )
            == "pending"
        )

        # A genuine, later channel confirmation still lands and settles
        # the packet exactly once.
        result = hub._acknowledge(
            SESSION,
            {
                "event_id": "event-1",
                "packet_id": WAKE_ID,
                "session_id": SESSION,
            },
        )
        assert result["op"] == "ack_ok"
        row = database.execute(
            "SELECT state, delivered_at FROM lead_terminal_wakes WHERE wake_id = ?",
            (WAKE_ID,),
        ).fetchone()
        assert str(row["state"]) == "delivered"
        first_delivered_at = row["delivered_at"]
        assert first_delivered_at is not None

        # A duplicate confirmation (or another fallback tick) changes
        # nothing further -- one effective intake, never two.
        duplicate = hub._acknowledge(
            SESSION,
            {
                "event_id": "event-1",
                "packet_id": WAKE_ID,
                "session_id": SESSION,
            },
        )
        assert duplicate["op"] == "ack_refused"
        again = await hub.fallback_stalled_channel_events()
        assert again == ()
        assert len(port.signals) == 1
        row = database.execute(
            "SELECT state, delivered_at FROM lead_terminal_wakes WHERE wake_id = ?",
            (WAKE_ID,),
        ).fetchone()
        assert str(row["state"]) == "delivered"
        assert row["delivered_at"] == first_delivered_at

    async def test_a_dead_or_unclassic_surface_is_refused_and_stays_claimed(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """A durably fail-closed refusal (INFRA-190's own contract)
        still counts the one shot: never a second typed attempt for
        the same event, matching the claim-before-effect discipline
        used everywhere else in this module."""

        self.seed_idle_stalled_wake(database, bindings)
        port = SignalPort()
        port.alive = False
        clock = MutableClock(NOW + timedelta(seconds=91))
        hub = self.hub(database, bindings, capabilities, socket_path, port, clock)

        fired = await hub.fallback_stalled_channel_events()

        assert fired == ()
        assert port.signals == []
        again = await hub.fallback_stalled_channel_events()
        assert again == ()
        assert port.signals == []

    def claim_and_done_counts(
        self, database: Database, event_id: str
    ) -> tuple[int, int]:
        claims = database.scalar(
            "SELECT COUNT(*) FROM events WHERE aggregate_type = 'channel_event' "
            "AND aggregate_id = ? AND event_type = 'channel_event.fallback_claimed'",
            (event_id,),
        )
        done = database.scalar(
            "SELECT COUNT(*) FROM events WHERE aggregate_type = 'channel_event' "
            "AND aggregate_id = ? AND event_type IN "
            "('channel_event.fallback_signalled', 'channel_event.fallback_refused')",
            (event_id,),
        )
        return int(claims or 0), int(done or 0)

    def ack_and_advance_stop(
        self,
        hub: ChannelHub,
        database: Database,
        *,
        event_id: str,
        packet_id: str,
        stopped_at: datetime,
    ) -> None:
        """Settle one channel event's genuine acknowledgement, then
        journal the newer ``lead_turn.stopped`` that proves a fresh
        idle boundary -- exactly the pair ``seat_is_idle``'s new
        fallback-signalled evidence (INFRA-245 Sol correction)
        requires before it releases the session for the NEXT stalled
        candidate."""

        result = hub._acknowledge(
            SESSION,
            {"event_id": event_id, "packet_id": packet_id, "session_id": SESSION},
        )
        assert result["op"] == "ack_ok"
        seed_stopped(database, SESSION, stopped_at)

    async def test_two_overlapping_scans_inject_exactly_once(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """Correction be58e3ca: two truly overlapping maintenance ticks
        must never both inject -- the durable atomic claim, not
        asyncio scheduling luck, is the arbiter."""

        self.seed_idle_stalled_wake(database, bindings)
        port = SignalPort()
        port.gate = asyncio.Event()
        clock = MutableClock(NOW + timedelta(seconds=91))
        hub = self.hub(database, bindings, capabilities, socket_path, port, clock)

        # Scan A: parked INSIDE the injection, its claim already
        # durably committed (the claim transaction has no await in
        # it), before scan B ever runs.
        task_a = asyncio.create_task(hub.fallback_stalled_channel_events())
        for _ in range(3):
            await asyncio.sleep(0)

        fired_b = await hub.fallback_stalled_channel_events()
        assert fired_b == ()
        assert port.signals == []  # A has not recorded its signal yet

        port.gate.set()
        fired_a = await task_a

        assert fired_a == ("event-1",)
        assert len(port.signals) == 1
        claims, done = self.claim_and_done_counts(database, "event-1")
        assert claims == 1
        assert done == 1

    async def test_live_fallback_is_not_cancelled_at_its_lease_boundary(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The lease controls takeover by another process; it must not
        cancel an adapter operation that still owns the live claim."""

        self.seed_idle_stalled_wake(database, bindings)
        port = SignalPort()
        port.gate = asyncio.Event()
        clock = MutableClock(NOW + timedelta(seconds=91))
        hub = self.hub(database, bindings, capabilities, socket_path, port, clock)
        monkeypatch.setattr(
            "hermes_orchestrator.channel_hub.CHANNEL_EVENT_FALLBACK_LEASE_SECONDS",
            0.01,
        )

        task = asyncio.create_task(hub.fallback_stalled_channel_events())
        await asyncio.sleep(0.03)

        assert not task.done()
        assert self.claim_and_done_counts(database, "event-1") == (1, 0)

        port.gate.set()
        assert await task == ("event-1",)
        assert len(port.signals) == 1
        assert self.claim_and_done_counts(database, "event-1") == (1, 1)

    async def test_ack_during_in_flight_fallback_is_refused_then_settles_once(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """Correction be58e3ca: a channel confirmation racing in while
        the fallback's typed injection is still in flight must be
        refused, never settle the packet early; once the injection
        completes the SAME ack proceeds normally and settles once."""

        self.seed_idle_stalled_wake(database, bindings)
        port = SignalPort()
        port.gate = asyncio.Event()
        clock = MutableClock(NOW + timedelta(seconds=91))
        hub = self.hub(database, bindings, capabilities, socket_path, port, clock)

        task_a = asyncio.create_task(hub.fallback_stalled_channel_events())
        for _ in range(3):
            await asyncio.sleep(0)

        ack_message = {
            "event_id": "event-1",
            "packet_id": WAKE_ID,
            "session_id": SESSION,
        }
        refused = hub._acknowledge(SESSION, ack_message)

        assert refused == {
            "op": "ack_refused",
            "event_id": "event-1",
            "reason": "fallback_in_flight",
        }
        assert (
            database.scalar(
                "SELECT state FROM channel_events WHERE event_id = ?",
                ("event-1",),
            )
            == "published"
        )
        assert (
            database.scalar(
                "SELECT state FROM lead_terminal_wakes WHERE wake_id = ?",
                (WAKE_ID,),
            )
            == "pending"
        )

        port.gate.set()
        fired_a = await task_a
        assert fired_a == ("event-1",)
        assert len(port.signals) == 1

        settled = hub._acknowledge(SESSION, ack_message)

        assert settled["op"] == "ack_ok"
        row = database.execute(
            "SELECT state, delivered_at FROM lead_terminal_wakes WHERE wake_id = ?",
            (WAKE_ID,),
        ).fetchone()
        assert str(row["state"]) == "delivered"
        assert row["delivered_at"] is not None
        # One effective intake: the earlier refusal settled nothing,
        # and exactly one signal was ever typed.
        assert len(port.signals) == 1

    async def test_an_ack_during_a_paused_fallback_send_is_refused_until_the_send_settles(  # noqa: E501
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """Required INFRA-245 regression (Sol correction): B's claim
        transaction commits before its awaited ``send`` settles, so
        Correction be58e3ca's single-event refusal protected only
        acknowledgement of B's own event id. A stalled event A of the
        SAME session must ALSO be refused while B's send is still in
        flight -- otherwise A could start a live turn while B's typed
        injection is still landing in it. Once B's completion marker
        lands, the SAME ack for A succeeds."""

        seat(bindings)
        seed_active_cell(database)
        seed_packets(database)
        # A: outstanding but not yet 'published' -- excluded both from
        # the fallback scan itself (which only selects state =
        # 'published') and from seat_is_idle's busy-evidence union
        # (which only counts 'published'/'acked' rows), so only B is
        # ever claimed here; A is settled purely through a genuine
        # channel confirmation.
        seed_channel_event(
            database,
            event_id="event-a",
            kind="HERMES_WORK_READY",
            packet_id=WAKE_ID,
            session_id=SESSION,
            state="pending",
            stamp=NOW,
        )
        seed_channel_event(
            database,
            event_id="event-b",
            kind="HERMES_CORRECTION_READY",
            packet_id=CORRECTION_ID,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        seed_stopped(database, SESSION, NOW)
        port = SignalPort()
        port.gate = asyncio.Event()
        clock = MutableClock(NOW + timedelta(seconds=91))
        hub = self.hub(database, bindings, capabilities, socket_path, port, clock)

        task_b = asyncio.create_task(hub.fallback_stalled_channel_events())
        for _ in range(3):
            await asyncio.sleep(0)

        ack_a = {"event_id": "event-a", "packet_id": WAKE_ID, "session_id": SESSION}
        refused = hub._acknowledge(SESSION, ack_a)

        assert refused == {
            "op": "ack_refused",
            "event_id": "event-a",
            "reason": "fallback_in_flight",
        }
        assert (
            database.scalar(
                "SELECT state FROM channel_events WHERE event_id = ?",
                ("event-a",),
            )
            == "pending"
        )

        port.gate.set()
        fired_b = await task_b
        assert fired_b == ("event-b",)
        assert len(port.signals) == 1

        settled = hub._acknowledge(SESSION, ack_a)
        assert settled["op"] == "ack_ok"
        assert (
            database.scalar(
                "SELECT state FROM channel_events WHERE event_id = ?",
                ("event-a",),
            )
            == "acked"
        )

    async def test_only_one_fallback_injection_is_in_flight_per_session(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """INFRA-245 (Sol correction): ``_claim_fallback`` now refuses a
        new claim while another event of the SAME session already has
        one in flight, so at most one bounded ``send`` is ever running
        per session. A concurrent, fully separate scan sees the
        in-flight claim and claims nothing while it is paused; every
        stalled event still eventually fires exactly once, with the
        durable rows never self-settled by the fallback."""

        seat(bindings)
        seed_active_cell(database)
        third_assignment_id = "f" * 32
        seed_assignment(
            database, assignment_id=ASSIGNMENT_ID, issue_id="ENG-9", state="published"
        )
        seed_assignment(
            database,
            assignment_id=third_assignment_id,
            issue_id="ENG-11",
            state="published",
        )
        seed_packets(database)
        seed_channel_event(
            database,
            event_id="event-1",
            kind="HERMES_ASSIGNMENT_READY",
            packet_id=ASSIGNMENT_ID,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        seed_channel_event(
            database,
            event_id="event-2",
            kind="HERMES_CORRECTION_READY",
            packet_id=CORRECTION_ID,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        seed_channel_event(
            database,
            event_id="event-3",
            kind="HERMES_ASSIGNMENT_READY",
            packet_id=third_assignment_id,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        seed_stopped(database, SESSION, NOW)
        port = SignalPort()
        port.gate = asyncio.Event()
        clock = MutableClock(NOW + timedelta(seconds=91))
        hub = self.hub(database, bindings, capabilities, socket_path, port, clock)

        task_a = asyncio.create_task(hub.fallback_stalled_channel_events())
        for _ in range(3):
            await asyncio.sleep(0)

        # Exactly one claim is in flight -- the other two candidates
        # were never even claimed yet.
        assert self.claim_and_done_counts(database, "event-1") == (1, 0)
        assert self.claim_and_done_counts(database, "event-2") == (0, 0)
        assert self.claim_and_done_counts(database, "event-3") == (0, 0)
        assert len(port.signals) == 0

        # A fully separate, concurrent scan sees the session's
        # in-flight claim and claims nothing more while it is paused.
        fired_concurrent = await hub.fallback_stalled_channel_events()
        assert fired_concurrent == ()
        assert self.claim_and_done_counts(database, "event-2") == (0, 0)
        assert self.claim_and_done_counts(database, "event-3") == (0, 0)
        for event_id in ("event-1", "event-2", "event-3"):
            assert (
                database.scalar(
                    "SELECT state FROM channel_events WHERE event_id = ?",
                    (event_id,),
                )
                == "published"
            )

        port.gate.set()
        fired_a = await task_a
        # INFRA-245 (Sol correction): a successful signal is now
        # turn-START evidence in ``seat_is_idle`` itself, session-wide,
        # until its own ack AND a newer Stop -- so exactly one event
        # fires here (event-1, the earliest candidate), and the other
        # two stay blocked in THIS same tick, not merely claimed later.
        assert fired_a == ("event-1",)
        assert len(port.signals) == 1
        assert self.claim_and_done_counts(database, "event-1") == (1, 1)

        # Without an ack + newer Stop, later ticks still fire nothing
        # more -- the session reads busy from event-1's own signal.
        still_blocked = await hub.fallback_stalled_channel_events()
        assert still_blocked == ()
        assert len(port.signals) == 1

        # Settling event-1 and proving a fresh idle boundary releases
        # the session for exactly the next stalled candidate.
        self.ack_and_advance_stop(
            hub,
            database,
            event_id="event-1",
            packet_id=ASSIGNMENT_ID,
            stopped_at=NOW + timedelta(seconds=300),
        )
        fired_b = await hub.fallback_stalled_channel_events()
        assert fired_b == ("event-2",)
        assert len(port.signals) == 2

        self.ack_and_advance_stop(
            hub,
            database,
            event_id="event-2",
            packet_id=CORRECTION_ID,
            stopped_at=NOW + timedelta(seconds=400),
        )
        fired_c = await hub.fallback_stalled_channel_events()
        assert fired_c == ("event-3",)
        assert len(port.signals) == 3

        for event_id in ("event-1", "event-2", "event-3"):
            assert self.claim_and_done_counts(database, event_id) == (1, 1)
        # Typing the envelope never itself settles the packet -- every
        # durable row remains 'published' until its own genuine ack.
        assert (
            database.scalar(
                "SELECT state FROM channel_events WHERE event_id = ?",
                ("event-3",),
            )
            == "published"
        )

        final = await hub.fallback_stalled_channel_events()
        assert final == ()
        assert len(port.signals) == 3

    async def test_an_expired_in_flight_claim_no_longer_blocks_acks(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """The session-scoped predicate keeps the SAME lease window as
        before: once a claim (here orphaned by a crashed process) is
        older than ``CHANNEL_EVENT_FALLBACK_LEASE_SECONDS``, it no
        longer blocks an ack for ANY event of that session -- including
        a genuinely different stalled event, not merely the claimed
        one."""

        seat(bindings)
        seed_active_cell(database)
        seed_packets(database)
        seed_channel_event(
            database,
            event_id="event-a",
            kind="HERMES_WORK_READY",
            packet_id=WAKE_ID,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        seed_channel_event(
            database,
            event_id="event-b",
            kind="HERMES_CORRECTION_READY",
            packet_id=CORRECTION_ID,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        seed_stopped(database, SESSION, NOW)
        claimed_at = NOW + timedelta(seconds=91)
        self.seed_orphaned_claim(database, "event-b", claimed_at)
        port = SignalPort()
        clock = MutableClock(claimed_at + timedelta(seconds=59))
        hub = self.hub(database, bindings, capabilities, socket_path, port, clock)
        ack_a = {"event_id": "event-a", "packet_id": WAKE_ID, "session_id": SESSION}

        # Within the lease, B's still-live orphaned claim blocks an ack
        # for A too -- the session-scoped predicate, not merely B's own.
        assert hub._acknowledge(SESSION, ack_a) == {
            "op": "ack_refused",
            "event_id": "event-a",
            "reason": "fallback_in_flight",
        }
        assert (
            database.scalar(
                "SELECT state FROM channel_events WHERE event_id = ?",
                ("event-a",),
            )
            == "published"
        )

        clock.now = claimed_at + timedelta(seconds=91)

        settled = hub._acknowledge(SESSION, ack_a)
        assert settled["op"] == "ack_ok"
        assert (
            database.scalar(
                "SELECT state FROM channel_events WHERE event_id = ?",
                ("event-a",),
            )
            == "acked"
        )

    async def test_an_ack_racing_before_the_claim_still_blocks_injection(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """INFRA-245 (Sol correction, required regression): a genuine
        channel confirmation that arrives before the fallback's claim
        transaction ever opens wins outright -- the fallback's later
        scan finds the channel event no longer 'published' and claims
        nothing. (Previously named
        ``test_ack_before_fallback_makes_the_fallback_a_no_op``.)"""

        self.seed_idle_stalled_wake(database, bindings)
        port = SignalPort()
        clock = MutableClock(NOW + timedelta(seconds=91))
        hub = self.hub(database, bindings, capabilities, socket_path, port, clock)

        result = hub._acknowledge(
            SESSION,
            {
                "event_id": "event-1",
                "packet_id": WAKE_ID,
                "session_id": SESSION,
            },
        )
        assert result["op"] == "ack_ok"

        fired = await hub.fallback_stalled_channel_events()

        assert fired == ()
        assert port.signals == []
        claims, done = self.claim_and_done_counts(database, "event-1")
        assert claims == 0
        assert done == 0

    def seed_orphaned_claim(
        self, database: Database, event_id: str, claimed_at: datetime
    ) -> None:
        """A claim durably written by a process that died before its
        ``send`` resolved: claimed, never done, with the claim CAS's
        ``updated_at`` stamp as its lease anchor (Correction 61d157df)."""

        events = EventStore(database)
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_id=f"fallback-claim:{event_id}",
                    event_type="channel_event.fallback_claimed",
                    aggregate_type="channel_event",
                    aggregate_id=event_id,
                    payload={},
                    # INFRA-245 (Sol correction): claim liveness is now
                    # read from the claim event's OWN occurred_at, not
                    # channel_events.updated_at -- stamp both from the
                    # same synthetic instant a real claim CAS would use
                    # under this test's injected clock.
                    occurred_at=claimed_at.isoformat(),
                ),
            )
            connection.execute(
                "UPDATE channel_events SET updated_at = ? WHERE event_id = ?",
                (claimed_at.isoformat(), event_id),
            )

    async def test_acked_expired_orphan_claim_does_not_reblock_session(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """Required INFRA-245 regression (Sol correction): a genuine
        ack settling an already-expired orphan claim's channel event
        refreshes ``channel_events.updated_at`` as a side effect of the
        UNRELATED 'acked' transition -- that refreshed stamp must never
        make ``_fallback_in_flight_for_session`` see the orphan as
        freshly live again. Liveness now comes only from the claim
        event's OWN ``occurred_at`` plus the claimed channel event
        still being exactly ``state = 'published'``, so the ack (which
        moves the row OUT of 'published') settles the question for
        good: a wholly different, genuinely stalled event in the SAME
        session must still be claimable and sendable."""

        seat(bindings)
        seed_active_cell(database)
        seed_packets(database)
        seed_channel_event(
            database,
            event_id="event-orphan",
            kind="HERMES_WORK_READY",
            packet_id=WAKE_ID,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        seed_channel_event(
            database,
            event_id="event-fresh",
            kind="HERMES_CORRECTION_READY",
            packet_id=CORRECTION_ID,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        seed_stopped(database, SESSION, NOW)
        claimed_at = NOW + timedelta(seconds=91)
        self.seed_orphaned_claim(database, "event-orphan", claimed_at)
        port = SignalPort()
        clock = MutableClock(claimed_at + timedelta(seconds=200))
        hub = self.hub(database, bindings, capabilities, socket_path, port, clock)

        # The orphan's lease has long since expired; a genuine ack
        # settles it directly (never through the fallback itself), and
        # that ack's own transaction bumps channel_events.updated_at
        # as an unrelated side effect of moving the row to 'acked'.
        settled = hub._acknowledge(
            SESSION,
            {"event_id": "event-orphan", "packet_id": WAKE_ID, "session_id": SESSION},
        )
        assert settled["op"] == "ack_ok"
        assert (
            database.scalar(
                "SELECT state FROM channel_events WHERE event_id = ?",
                ("event-orphan",),
            )
            == "acked"
        )

        with database.transaction() as connection:
            assert hub._fallback_in_flight_for_session(connection, SESSION) is False

        # The ack is itself genuine turn-start evidence, exactly like
        # any other ack -- a newer Stop after it proves the fresh idle
        # boundary this assertion is actually about: whether the
        # orphan's STALE claim (not the ack) reblocks the session.
        seed_stopped(database, SESSION, clock.now + timedelta(seconds=1))

        # A fresh, genuinely stalled event of the SAME session is not
        # blocked by the orphan's stale, now-irrelevant claim.
        fired = await hub.fallback_stalled_channel_events()

        assert fired == ("event-fresh",)
        assert len(port.signals) == 1
        assert self.claim_and_done_counts(database, "event-fresh") == (1, 1)

    async def test_one_successful_fallback_signal_blocks_other_stalled_session_packets_until_ack_and_newer_stop(  # noqa: E501
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """Required INFRA-245 regression (Sol correction): a
        successful fallback signal used to end session-wide
        arbitration the instant the terminal ``send`` returned --
        ``_record_fallback_done`` recorded the signal, but nothing kept
        the seat reading busy afterward, and every original stalled
        row is excluded from ``seat_is_idle`` for its OWN candidacy, so
        the NEXT stalled row of the same session could be injected into
        the very turn the first signal had just started. A signal must
        stay session-blocking across the effective turn boundary --
        through the signalled event's own ack AND a newer Stop -- never
        ending arbitration at transport-send completion. Three stalled
        events of the SAME session: the first tick sends exactly one,
        a second tick with no ack/Stop sends none, and only after the
        first is acked and a newer Stop lands does the next fire --
        never more than one send per scan."""

        seat(bindings)
        seed_active_cell(database)
        third_assignment_id = "9" * 32
        seed_assignment(
            database, assignment_id=ASSIGNMENT_ID, issue_id="ENG-9", state="published"
        )
        seed_assignment(
            database,
            assignment_id=third_assignment_id,
            issue_id="ENG-11",
            state="published",
        )
        seed_packets(database)
        seed_channel_event(
            database,
            event_id="event-1",
            kind="HERMES_ASSIGNMENT_READY",
            packet_id=ASSIGNMENT_ID,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        seed_channel_event(
            database,
            event_id="event-2",
            kind="HERMES_CORRECTION_READY",
            packet_id=CORRECTION_ID,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        seed_channel_event(
            database,
            event_id="event-3",
            kind="HERMES_ASSIGNMENT_READY",
            packet_id=third_assignment_id,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        seed_stopped(database, SESSION, NOW)
        port = SignalPort()
        clock = MutableClock(NOW + timedelta(seconds=91))
        hub = self.hub(database, bindings, capabilities, socket_path, port, clock)

        # First tick: exactly one send, never all three in one scan.
        fired_first = await hub.fallback_stalled_channel_events()
        assert fired_first == ("event-1",)
        assert len(port.signals) == 1
        for event_id in ("event-2", "event-3"):
            assert self.claim_and_done_counts(database, event_id) == (0, 0)

        # Second tick, still no ack/newer Stop: the signal itself keeps
        # the whole session reading busy -- nothing more sends.
        second = await hub.fallback_stalled_channel_events()
        assert second == ()
        assert len(port.signals) == 1
        for event_id in ("event-2", "event-3"):
            assert self.claim_and_done_counts(database, event_id) == (0, 0)

        # Ack event-1 and journal a newer Stop: the effective turn
        # boundary has now genuinely advanced. The clock then advances
        # PAST that Stop before the next tick -- exactly as real wall
        # time would -- so the next signal's own occurred_at (stamped
        # from this same clock) is itself newer than this Stop, and so
        # correctly stands as fresh busy evidence for the candidate
        # after THAT.
        self.ack_and_advance_stop(
            hub,
            database,
            event_id="event-1",
            packet_id=ASSIGNMENT_ID,
            stopped_at=clock.now + timedelta(seconds=1),
        )
        clock.now = clock.now + timedelta(seconds=2)

        fired_second = await hub.fallback_stalled_channel_events()
        assert fired_second == ("event-2",)
        assert len(port.signals) == 2
        assert self.claim_and_done_counts(database, "event-3") == (0, 0)

        # No ack/newer Stop yet for event-2 -- event-3 stays blocked.
        third_tick = await hub.fallback_stalled_channel_events()
        assert third_tick == ()
        assert len(port.signals) == 2

        self.ack_and_advance_stop(
            hub,
            database,
            event_id="event-2",
            packet_id=CORRECTION_ID,
            stopped_at=clock.now + timedelta(seconds=1),
        )
        clock.now = clock.now + timedelta(seconds=2)

        fired_third = await hub.fallback_stalled_channel_events()
        assert fired_third == ("event-3",)
        assert len(port.signals) == 3

        final = await hub.fallback_stalled_channel_events()
        assert final == ()
        assert len(port.signals) == 3
        for event_id in ("event-1", "event-2", "event-3"):
            assert self.claim_and_done_counts(database, event_id) == (1, 1)

    async def test_restart_from_expired_orphan_claim_recovers_the_fallback(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """Correction 61d157df: a claim whose process crashed before
        ``send`` resolved must not wedge the event forever. Once its
        lease has expired a fresh hub resumes the same one shot, and
        the lead's channel confirmation then settles it."""

        self.seed_idle_stalled_wake(database, bindings)
        claimed_at = NOW + timedelta(seconds=91)
        self.seed_orphaned_claim(database, "event-1", claimed_at)
        port = SignalPort()
        clock = MutableClock(claimed_at + timedelta(seconds=91))
        hub = self.hub(database, bindings, capabilities, socket_path, port, clock)

        fired = await hub.fallback_stalled_channel_events()

        assert fired == ("event-1",)
        assert port.signals == [(LEAD, f"HERMES_WORK_READY {WAKE_ID}\n")]
        # The SAME claim row completed: no second claim, one done marker.
        assert self.claim_and_done_counts(database, "event-1") == (1, 1)
        assert await hub.fallback_stalled_channel_events() == ()
        assert len(port.signals) == 1

        settled = hub._acknowledge(
            SESSION,
            {"event_id": "event-1", "packet_id": WAKE_ID, "session_id": SESSION},
        )
        assert settled["op"] == "ack_ok"
        assert (
            database.scalar(
                "SELECT state FROM channel_events WHERE event_id = ?",
                ("event-1",),
            )
            == "acked"
        )

    async def test_resumed_expired_orphan_send_blocks_same_session_ack_and_second_claim_until_done(  # noqa: E501
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """Required INFRA-245 regression (Sol correction): resuming an
        expired orphan advances ONLY ``channel_events.updated_at`` as
        the CAS that decides to resume it -- that column is never read
        for liveness, so it must not be what keeps the resumed send
        looking in flight. A deterministic
        ``channel_event.fallback_renewed`` marker journaled in the
        SAME transaction as the renewal CAS is what liveness actually
        reads. While the resumed send genuinely runs: an ACK for the
        resumed event itself is refused, an ACK for a wholly different
        stalled event of the SAME session is refused, and a fallback
        claim attempt for that other event is refused too. Only once
        the resumed send's own completion marker lands does an ACK for
        it succeed."""

        seat(bindings)
        seed_active_cell(database)
        seed_packets(database)
        seed_channel_event(
            database,
            event_id="event-a",
            kind="HERMES_WORK_READY",
            packet_id=WAKE_ID,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        seed_channel_event(
            database,
            event_id="event-b",
            kind="HERMES_CORRECTION_READY",
            packet_id=CORRECTION_ID,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        seed_stopped(database, SESSION, NOW)
        claimed_at = NOW + timedelta(seconds=91)
        self.seed_orphaned_claim(database, "event-a", claimed_at)
        port = SignalPort()
        port.gate = asyncio.Event()
        clock = MutableClock(claimed_at + timedelta(seconds=91))
        hub = self.hub(database, bindings, capabilities, socket_path, port, clock)

        # A's orphaned claim is expired at this clock (91s past its
        # own 90s lease). The scan resumes it -- the renewal CAS and
        # marker commit in one transaction with no await in it -- and
        # then parks on the gated send.
        task_a = asyncio.create_task(hub.fallback_stalled_channel_events())
        for _ in range(3):
            await asyncio.sleep(0)

        assert not task_a.done()
        assert self.claim_and_done_counts(database, "event-a") == (1, 0)

        ack_a = {"event_id": "event-a", "packet_id": WAKE_ID, "session_id": SESSION}
        ack_b = {
            "event_id": "event-b",
            "packet_id": CORRECTION_ID,
            "session_id": SESSION,
        }

        # While the resumed send is still genuinely running: an ACK
        # for the resumed event itself...
        assert hub._acknowledge(SESSION, ack_a) == {
            "op": "ack_refused",
            "event_id": "event-a",
            "reason": "fallback_in_flight",
        }
        # ...an ACK for the OTHER stalled event of the same session...
        assert hub._acknowledge(SESSION, ack_b) == {
            "op": "ack_refused",
            "event_id": "event-b",
            "reason": "fallback_in_flight",
        }
        # ...and a fresh scan's fallback claim attempt for that other
        # event must all be refused -- none of this may resurrect
        # liveness from ``channel_events.updated_at``.
        second_scan = await hub.fallback_stalled_channel_events()
        assert second_scan == ()
        assert self.claim_and_done_counts(database, "event-b") == (0, 0)
        assert (
            database.scalar(
                "SELECT state FROM channel_events WHERE event_id = ?",
                ("event-b",),
            )
            == "published"
        )

        # Let the resumed send actually complete.
        port.gate.set()
        fired_a = await task_a

        assert fired_a == ("event-a",)
        assert len(port.signals) == 1
        assert self.claim_and_done_counts(database, "event-a") == (1, 1)

        # Only now does the SAME event's ACK succeed.
        settled = hub._acknowledge(SESSION, ack_a)
        assert settled["op"] == "ack_ok"
        assert (
            database.scalar(
                "SELECT state FROM channel_events WHERE event_id = ?",
                ("event-a",),
            )
            == "acked"
        )

    async def test_renewal_marker_is_deterministic_and_idempotent(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """Required INFRA-245 regression (Sol correction): each time a
        scan resumes the same expired orphan, it journals a distinct,
        deterministically-numbered ``channel_event.fallback_renewed``
        marker -- never a duplicate id, and never more than one marker
        per genuine resume."""

        seat(bindings)
        seed_active_cell(database)
        seed_packets(database)
        seed_channel_event(
            database,
            event_id="event-1",
            kind="HERMES_WORK_READY",
            packet_id=WAKE_ID,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        seed_stopped(database, SESSION, NOW)
        claimed_at = NOW + timedelta(seconds=91)
        self.seed_orphaned_claim(database, "event-1", claimed_at)
        port = SignalPort()
        clock = MutableClock(claimed_at + timedelta(seconds=91))
        hub = self.hub(database, bindings, capabilities, socket_path, port, clock)

        def renewal_ids() -> list[str]:
            rows = database.execute(
                "SELECT event_id FROM events WHERE event_type = "
                "'channel_event.fallback_renewed' AND aggregate_id = ? "
                "ORDER BY event_id",
                ("event-1",),
            ).fetchall()
            return [str(row["event_id"]) for row in rows]

        # First resume (this "process" then crashes before ``send``
        # resolves, exactly like ``seed_orphaned_claim``'s own claim).
        assert hub._claim_fallback(
            "event-1",
            session_id=SESSION,
            stalled_event_ids={"event-1"},
            stalled_assignment_ids=set(),
        )
        assert renewal_ids() == ["fallback-claim:event-1:renewal:1"]

        # An immediate replay at the SAME instant is now genuinely
        # live (the renewal marker just committed) -- it must be
        # refused, and must not journal a duplicate or extra marker.
        assert (
            hub._claim_fallback(
                "event-1",
                session_id=SESSION,
                stalled_event_ids={"event-1"},
                stalled_assignment_ids=set(),
            )
            is None
        )
        assert renewal_ids() == ["fallback-claim:event-1:renewal:1"]

        # A second genuine resume, once THIS attempt has also expired,
        # journals a second, distinct marker.
        clock.now = clock.now + timedelta(
            seconds=CHANNEL_EVENT_FALLBACK_LEASE_SECONDS + 1
        )
        assert hub._claim_fallback(
            "event-1",
            session_id=SESSION,
            stalled_event_ids={"event-1"},
            stalled_assignment_ids=set(),
        )
        assert renewal_ids() == [
            "fallback-claim:event-1:renewal:1",
            "fallback-claim:event-1:renewal:2",
        ]

    async def test_a_live_claim_is_not_stolen_before_its_lease_expires(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """Correction 61d157df: within its lease a claimed-but-not-done
        attempt may still be executing in another live process, so a
        scan must not resume it and a channel ACK is still refused.
        After the lease expires the ACK alone settles the packet."""

        self.seed_idle_stalled_wake(database, bindings)
        claimed_at = NOW + timedelta(seconds=91)
        self.seed_orphaned_claim(database, "event-1", claimed_at)
        port = SignalPort()
        clock = MutableClock(claimed_at + timedelta(seconds=59))
        hub = self.hub(database, bindings, capabilities, socket_path, port, clock)
        ack = {"event_id": "event-1", "packet_id": WAKE_ID, "session_id": SESSION}

        assert await hub.fallback_stalled_channel_events() == ()
        assert port.signals == []
        assert self.claim_and_done_counts(database, "event-1") == (1, 0)
        assert (
            database.scalar(
                "SELECT updated_at FROM channel_events WHERE event_id = ?",
                ("event-1",),
            )
            == claimed_at.isoformat()
        )
        assert hub._acknowledge(SESSION, ack) == {
            "op": "ack_refused",
            "event_id": "event-1",
            "reason": "fallback_in_flight",
        }

        clock.now = claimed_at + timedelta(seconds=91)

        assert hub._acknowledge(SESSION, ack)["op"] == "ack_ok"
        assert port.signals == []
        assert await hub.fallback_stalled_channel_events() == ()

    async def test_fallback_resignals_an_unconfirmed_assignment_once_at_the_idle_boundary(  # noqa: E501
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """INFRA-245: for a HERMES_ASSIGNMENT_READY event, the
        still-``published`` ``lead_assignments`` row IS the candidate
        assignment itself -- before the exclusion, ``seat_is_idle``
        always found that row and the fallback could never fire for
        exactly the case it exists to catch."""

        seat(bindings)
        seed_active_cell(database)
        seed_assignment(database, state="published")
        seed_channel_event(
            database,
            event_id="event-assign-1",
            kind="HERMES_ASSIGNMENT_READY",
            packet_id=ASSIGNMENT_ID,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        seed_stopped(database, SESSION, NOW + timedelta(seconds=50))
        port = SignalPort()
        clock = MutableClock(NOW + timedelta(seconds=91))
        hub = self.hub(database, bindings, capabilities, socket_path, port, clock)

        fired = await hub.fallback_stalled_channel_events()

        assert fired == ("event-assign-1",)
        assert len(port.signals) == 1
        ref, envelope = port.signals[0]
        assert ref == LEAD
        assert envelope == f"HERMES_ASSIGNMENT_READY {ASSIGNMENT_ID}\n"

        row = database.execute(
            "SELECT state FROM lead_assignments WHERE assignment_id = ?",
            (ASSIGNMENT_ID,),
        ).fetchone()
        # Typing the envelope is not the lead's acknowledgement -- the
        # assignment stays exactly as published as before the fallback.
        assert str(row["state"]) == "published"

        # A second tick fires nothing more (the one-shot claim).
        again = await hub.fallback_stalled_channel_events()
        assert again == ()
        assert len(port.signals) == 1

    async def test_fallback_still_waits_while_another_assignment_is_published(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """Excluding the candidate's own assignment must not blind the
        idle predicate to a genuinely different published assignment on
        the same session -- that other packet still fails the seat
        closed and the fallback never fires."""

        seat(bindings)
        seed_active_cell(database)
        seed_assignment(database, state="published")
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO lead_assignments("
                "assignment_id, schema_version, project_key, issue_id, "
                "cell_id, session_id, profile_alias, instruction_id, "
                "queue_transition, state, created_at, updated_at, "
                "acknowledged_at) VALUES (?, 1, 'demo', 'ENG-10', "
                "'cell-demo', ?, 'max-b', 'chat-ENG-10', "
                "'queued->in_development', 'published', ?, ?, NULL)",
                ("d" * 32, SESSION, NOW.isoformat(), NOW.isoformat()),
            )
        seed_channel_event(
            database,
            event_id="event-assign-1",
            kind="HERMES_ASSIGNMENT_READY",
            packet_id=ASSIGNMENT_ID,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        seed_stopped(database, SESSION, NOW + timedelta(seconds=50))
        port = SignalPort()
        clock = MutableClock(NOW + timedelta(seconds=91))
        hub = self.hub(database, bindings, capabilities, socket_path, port, clock)

        fired = await hub.fallback_stalled_channel_events()

        assert fired == ()
        assert port.signals == []

    async def test_two_stalled_assignments_do_not_mutually_suppress_the_fallback(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """INFRA-245 (Sol correction): ``fallback_stalled_channel_events``
        used to evaluate each stalled packet's idleness against the
        UNEXCLUDED session evidence, so a second stalled assignment's
        own still-'published' row proved the first one's seat busy and
        vice versa -- neither was ever re-signalled. Excluding the
        WHOLE per-session stalled set fixes that: the first fires, and
        (per the one-send-per-idle-boundary rule) the second only
        fires after that first signal's own ack plus a newer Stop
        prove a fresh turn boundary; a tick with neither sends
        nothing more."""

        seat(bindings)
        seed_active_cell(database)
        other_assignment_id = "d" * 32
        seed_assignment(
            database, assignment_id=ASSIGNMENT_ID, issue_id="ENG-9", state="published"
        )
        seed_assignment(
            database,
            assignment_id=other_assignment_id,
            issue_id="ENG-10",
            state="published",
        )
        seed_channel_event(
            database,
            event_id="event-assign-1",
            kind="HERMES_ASSIGNMENT_READY",
            packet_id=ASSIGNMENT_ID,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        seed_channel_event(
            database,
            event_id="event-assign-2",
            kind="HERMES_ASSIGNMENT_READY",
            packet_id=other_assignment_id,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        seed_stopped(database, SESSION, NOW + timedelta(seconds=50))
        port = SignalPort()
        clock = MutableClock(NOW + timedelta(seconds=91))
        hub = self.hub(database, bindings, capabilities, socket_path, port, clock)

        fired_first = await hub.fallback_stalled_channel_events()

        assert fired_first == ("event-assign-1",)
        assert len(port.signals) == 1

        # Still busy -- event-assign-1's own signal is turn-start
        # evidence for the WHOLE session until it is acked and a newer
        # Stop lands, so the second stalled assignment stays blocked.
        still_blocked = await hub.fallback_stalled_channel_events()
        assert still_blocked == ()
        assert len(port.signals) == 1

        self.ack_and_advance_stop(
            hub,
            database,
            event_id="event-assign-1",
            packet_id=ASSIGNMENT_ID,
            stopped_at=NOW + timedelta(seconds=300),
        )

        fired_second = await hub.fallback_stalled_channel_events()
        assert fired_second == ("event-assign-2",)
        assert len(port.signals) == 2
        envelopes = {envelope for _, envelope in port.signals}
        assert envelopes == {
            f"HERMES_ASSIGNMENT_READY {ASSIGNMENT_ID}\n",
            f"HERMES_ASSIGNMENT_READY {other_assignment_id}\n",
        }

        # A further tick fires nothing more -- no duplicates.
        again = await hub.fallback_stalled_channel_events()
        assert again == ()
        assert len(port.signals) == 2

    async def test_a_stalled_assignment_plus_correction_both_resignal_once(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """The same mutual-suppression bug across TWO different packet
        kinds in one session: a stalled assignment and a stalled
        correction must not prove each other busy either. Per the
        one-send-per-idle-boundary rule, the second still only fires
        after the first's own ack plus a newer Stop."""

        seat(bindings)
        seed_active_cell(database)
        seed_packets(database)
        seed_assignment(
            database, assignment_id=ASSIGNMENT_ID, issue_id="ENG-9", state="published"
        )
        seed_channel_event(
            database,
            event_id="event-assign-1",
            kind="HERMES_ASSIGNMENT_READY",
            packet_id=ASSIGNMENT_ID,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        seed_channel_event(
            database,
            event_id="event-correction-1",
            kind="HERMES_CORRECTION_READY",
            packet_id=CORRECTION_ID,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        seed_stopped(database, SESSION, NOW + timedelta(seconds=50))
        port = SignalPort()
        clock = MutableClock(NOW + timedelta(seconds=91))
        hub = self.hub(database, bindings, capabilities, socket_path, port, clock)

        fired_first = await hub.fallback_stalled_channel_events()

        assert fired_first == ("event-assign-1",)
        assert len(port.signals) == 1

        still_blocked = await hub.fallback_stalled_channel_events()
        assert still_blocked == ()
        assert len(port.signals) == 1

        self.ack_and_advance_stop(
            hub,
            database,
            event_id="event-assign-1",
            packet_id=ASSIGNMENT_ID,
            stopped_at=NOW + timedelta(seconds=300),
        )

        fired_second = await hub.fallback_stalled_channel_events()
        assert fired_second == ("event-correction-1",)
        assert len(port.signals) == 2
        envelopes = {envelope for _, envelope in port.signals}
        assert envelopes == {
            f"HERMES_ASSIGNMENT_READY {ASSIGNMENT_ID}\n",
            f"HERMES_CORRECTION_READY {CORRECTION_ID}\n",
        }

        # A further tick sends nothing further.
        again = await hub.fallback_stalled_channel_events()
        assert again == ()
        assert len(port.signals) == 2

    async def test_a_fresh_unstalled_assignment_still_blocks_the_stalled_one(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """Excluding the per-session stalled set must not blind the
        idle predicate to GENUINE busy evidence: a channel event that
        is not part of the stalled set (here, already 'acked' after
        the last Stop) still fails the seat closed for every stalled
        candidate in that session."""

        seat(bindings)
        seed_active_cell(database)
        seed_assignment(
            database, assignment_id=ASSIGNMENT_ID, issue_id="ENG-9", state="published"
        )
        seed_channel_event(
            database,
            event_id="event-assign-1",
            kind="HERMES_ASSIGNMENT_READY",
            packet_id=ASSIGNMENT_ID,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        seed_stopped(database, SESSION, NOW + timedelta(seconds=50))
        # Genuine newer busy evidence: a DIFFERENT channel event,
        # already acked, after the Stop -- not part of the stalled
        # set (state != 'published') and must still block.
        seed_channel_event(
            database,
            event_id="event-2",
            kind="HERMES_CORRECTION_READY",
            packet_id=CORRECTION_ID,
            session_id=SESSION,
            state="acked",
            stamp=NOW + timedelta(seconds=60),
        )
        port = SignalPort()
        clock = MutableClock(NOW + timedelta(seconds=91))
        hub = self.hub(database, bindings, capabilities, socket_path, port, clock)

        fired = await hub.fallback_stalled_channel_events()

        assert fired == ()
        assert port.signals == []

    async def test_an_event_acked_after_the_snapshot_blocks_later_fallback_injection(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """INFRA-245 (Sol correction): ``fallback_stalled_channel_events``
        snapshots the whole session's stalled event ids ONCE, up front,
        then evaluates each candidate's idleness in turn. If event A
        gets acknowledged in between -- a genuine channel confirmation
        racing in right after A's own claim -- that ack is durable
        proof of a new active turn. A predicate that trusts the
        snapshot forever would still exclude A's row when B is
        evaluated right after, letting B's fallback fire straight into
        that busy turn. The re-proved exclusion (``seat_is_idle``
        excludes a row only while it is STILL ``published``) must
        catch this: A fires (it was genuinely idle when claimed), but
        B must NOT."""

        seat(bindings)
        seed_active_cell(database)
        seed_packets(database)
        seed_channel_event(
            database,
            event_id="event-1",
            kind="HERMES_WORK_READY",
            packet_id=WAKE_ID,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        seed_channel_event(
            database,
            event_id="event-2",
            kind="HERMES_CORRECTION_READY",
            packet_id=CORRECTION_ID,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        seed_stopped(database, SESSION, NOW + timedelta(seconds=50))
        port = SignalPort()
        clock = MutableClock(NOW + timedelta(seconds=91))

        class AckingOnClaimHub(ChannelHub):
            """Simulates a genuine channel confirmation for
            ``ack_event_id`` landing immediately after that event's
            fallback claim commits -- i.e. strictly between the
            snapshot taken at the top of the scan and the later
            candidate's own idleness check."""

            def _claim_fallback(
                self,
                event_id: str,
                *,
                session_id: str,
                stalled_event_ids: Collection[str],
                stalled_assignment_ids: Collection[str],
            ) -> int | None:
                claimed = super()._claim_fallback(
                    event_id,
                    session_id=session_id,
                    stalled_event_ids=stalled_event_ids,
                    stalled_assignment_ids=stalled_assignment_ids,
                )
                if claimed is not None and event_id == "event-1":
                    ack_stamp = (NOW + timedelta(seconds=200)).isoformat()
                    with database.transaction() as connection:
                        connection.execute(
                            "UPDATE channel_events SET state = 'acked', "
                            "acked_at = ?, updated_at = ? "
                            "WHERE event_id = ?",
                            (ack_stamp, ack_stamp, event_id),
                        )
                return claimed

        hub = AckingOnClaimHub(
            database=database,
            bindings=bindings,
            capabilities=capabilities,
            socket_path=socket_path,
            port=port,
            now=clock,
            fallback_after_seconds=90.0,
        )

        fired = await hub.fallback_stalled_channel_events()

        # A fired -- it was genuinely idle at the moment it was
        # claimed. B must NOT: A's ack (newer than the Stop) is now
        # real evidence of an active turn, and the re-proved exclusion
        # must let that evidence count against B instead of trusting
        # the stale snapshot forever.
        assert fired == ("event-1",)
        assert len(port.signals) == 1
        ref, envelope = port.signals[0]
        assert ref == LEAD
        assert envelope == f"HERMES_WORK_READY {WAKE_ID}\n"

        # A's own row is durably consistent: claimed and done, and no
        # longer 'published' (a genuine ack won it).
        row = database.execute(
            "SELECT state FROM channel_events WHERE event_id = 'event-1'"
        ).fetchone()
        assert row["state"] == "acked"

    async def test_multiple_genuinely_stalled_events_still_do_not_mutually_suppress(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """The re-proved exclusion must not overcorrect: three events
        that ALL remain genuinely stalled (still 'published' when each
        is evaluated) must still not mutually suppress the bounded
        fallback -- all three eventually fire, one per idle turn
        boundary (ack plus a newer Stop), never more than one in the
        SAME scan; a tick with neither sends nothing more."""

        seat(bindings)
        seed_active_cell(database)
        third_assignment_id = "e" * 32
        seed_assignment(
            database, assignment_id=ASSIGNMENT_ID, issue_id="ENG-9", state="published"
        )
        seed_assignment(
            database,
            assignment_id=third_assignment_id,
            issue_id="ENG-11",
            state="published",
        )
        seed_channel_event(
            database,
            event_id="event-assign-1",
            kind="HERMES_ASSIGNMENT_READY",
            packet_id=ASSIGNMENT_ID,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        seed_channel_event(
            database,
            event_id="event-correction-1",
            kind="HERMES_CORRECTION_READY",
            packet_id=CORRECTION_ID,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        seed_channel_event(
            database,
            event_id="event-assign-3",
            kind="HERMES_ASSIGNMENT_READY",
            packet_id=third_assignment_id,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        seed_packets(database)
        seed_stopped(database, SESSION, NOW + timedelta(seconds=50))
        port = SignalPort()
        clock = MutableClock(NOW + timedelta(seconds=91))
        hub = self.hub(database, bindings, capabilities, socket_path, port, clock)

        fired_first = await hub.fallback_stalled_channel_events()
        assert fired_first == ("event-assign-1",)
        assert len(port.signals) == 1

        # No mutual suppression, but also no more than one send per
        # scan/idle-boundary: the other two genuinely stalled siblings
        # stay blocked until event-assign-1's own ack plus a newer
        # Stop.
        still_blocked = await hub.fallback_stalled_channel_events()
        assert still_blocked == ()
        assert len(port.signals) == 1

        self.ack_and_advance_stop(
            hub,
            database,
            event_id="event-assign-1",
            packet_id=ASSIGNMENT_ID,
            stopped_at=NOW + timedelta(seconds=300),
        )
        fired_second = await hub.fallback_stalled_channel_events()
        assert fired_second == ("event-correction-1",)
        assert len(port.signals) == 2

        self.ack_and_advance_stop(
            hub,
            database,
            event_id="event-correction-1",
            packet_id=CORRECTION_ID,
            stopped_at=NOW + timedelta(seconds=400),
        )
        fired_third = await hub.fallback_stalled_channel_events()
        assert fired_third == ("event-assign-3",)
        assert len(port.signals) == 3

        # A further tick fires nothing more -- no duplicates.
        again = await hub.fallback_stalled_channel_events()
        assert again == ()
        assert len(port.signals) == 3

    async def test_an_ack_between_idle_proof_and_claim_blocks_injection(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """INFRA-245 (Sol correction): the cheap pre-filter
        (``_is_idle_bound_seat``) reads on a connection separate from
        ``_claim_fallback``'s own ``BEGIN IMMEDIATE``. If event A is
        acknowledged strictly AFTER B's pre-filter proved the seat idle
        but BEFORE B's claim transaction opens, that ack is genuine
        proof of a new active turn -- B must not be injected into it.
        ``_claim_fallback`` re-proves idleness INSIDE its own
        transaction, on the SAME connection that then performs the
        claim, so this ack (itself a write) cannot land between that
        re-proof and the claim -- it is either fully visible to the
        re-proof or waits behind it."""

        seat(bindings)
        seed_active_cell(database)
        seed_packets(database)
        seed_channel_event(
            database,
            event_id="event-1",
            kind="HERMES_WORK_READY",
            packet_id=WAKE_ID,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        seed_channel_event(
            database,
            event_id="event-2",
            kind="HERMES_CORRECTION_READY",
            packet_id=CORRECTION_ID,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        seed_stopped(database, SESSION, NOW + timedelta(seconds=50))
        port = SignalPort()
        clock = MutableClock(NOW + timedelta(seconds=91))

        class AckAfterIdleProofHub(ChannelHub):
            """Acks event-1 right after the SECOND call to the
            pre-filter (event-2's idle proof) returns, and before
            ``_claim_fallback`` for event-2 runs."""

            def __init__(self, *args: object, **kwargs: object) -> None:
                super().__init__(*args, **kwargs)  # type: ignore[arg-type]
                self._idle_proof_calls = 0

            def _is_idle_bound_seat(
                self,
                session_id: str,
                exclude_event_ids: Collection[str],
                exclude_assignment_ids: Collection[str],
            ) -> bool:
                self._idle_proof_calls += 1
                result = super()._is_idle_bound_seat(
                    session_id, exclude_event_ids, exclude_assignment_ids
                )
                if self._idle_proof_calls == 2:
                    ack_stamp = (NOW + timedelta(seconds=200)).isoformat()
                    with database.transaction() as connection:
                        connection.execute(
                            "UPDATE channel_events SET state = 'acked', "
                            "acked_at = ?, updated_at = ? WHERE event_id = ?",
                            (ack_stamp, ack_stamp, "event-1"),
                        )
                return result

        hub = AckAfterIdleProofHub(
            database=database,
            bindings=bindings,
            capabilities=capabilities,
            socket_path=socket_path,
            port=port,
            now=clock,
            fallback_after_seconds=90.0,
        )

        fired = await hub.fallback_stalled_channel_events()

        # A fired -- it was claimed (and its own re-proof passed)
        # BEFORE the ack landed. B must NOT: its claim transaction
        # re-proves idleness after the ack, on the same connection
        # that then attempts the claim, and must see it.
        assert fired == ("event-1",)
        assert len(port.signals) == 1
        ref, envelope = port.signals[0]
        assert ref == LEAD
        assert envelope == f"HERMES_WORK_READY {WAKE_ID}\n"

        claim_row = database.execute(
            "SELECT 1 FROM events WHERE aggregate_id = 'event-2' "
            "AND event_type LIKE 'channel_event.fallback_claimed%'"
        ).fetchone()
        assert claim_row is None

        # A second tick still refuses B: the earlier refusal wrote
        # nothing durable for it, but event-1's ack (newer than the
        # Stop) remains real, standing busy evidence.
        clock.now = clock.now + timedelta(seconds=1)
        again = await hub.fallback_stalled_channel_events()
        assert again == ()

    async def test_an_ack_before_the_idle_proof_remains_blocking(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """An acknowledgement that lands BEFORE the idle proof even
        runs (rather than racing in between the proof and the claim)
        must keep blocking exactly as before -- the re-proof inside
        ``_claim_fallback`` changes nothing about this ordering, it
        only closes the race window that used to exist after the
        pre-filter's read."""

        seat(bindings)
        seed_active_cell(database)
        seed_packets(database)
        seed_channel_event(
            database,
            event_id="event-1",
            kind="HERMES_WORK_READY",
            packet_id=WAKE_ID,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        seed_channel_event(
            database,
            event_id="event-2",
            kind="HERMES_CORRECTION_READY",
            packet_id=CORRECTION_ID,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        seed_stopped(database, SESSION, NOW + timedelta(seconds=50))
        # event-1 is acknowledged BEFORE the fallback scan ever runs,
        # with an acked_at newer than the Stop -- genuine proof of an
        # active turn already in progress.
        ack_stamp = (NOW + timedelta(seconds=200)).isoformat()
        with database.transaction() as connection:
            connection.execute(
                "UPDATE channel_events SET state = 'acked', "
                "acked_at = ?, updated_at = ? WHERE event_id = ?",
                (ack_stamp, ack_stamp, "event-1"),
            )
        port = SignalPort()
        clock = MutableClock(NOW + timedelta(seconds=91))
        hub = self.hub(database, bindings, capabilities, socket_path, port, clock)

        fired = await hub.fallback_stalled_channel_events()

        # event-1 is no longer 'published' (it was acked), so it is
        # not even a candidate; event-2 is a candidate but the seat is
        # busy (event-1's acked_at postdates the Stop) -- neither
        # fires.
        assert fired == ()
        assert port.signals == []

    async def test_stale_expired_attempt_completion_cannot_release_or_decide_a_newer_renewed_send(  # noqa: E501
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """Required INFRA-245 regression (Sol correction,
        attempt-identity): renewal markers have attempt-specific
        identities, but every attempt used to write the SAME shared
        ``fallback-done:{event_id}`` marker. If attempt A is suspended
        or delayed beyond its lease, attempt B renews and starts
        sending, then A completes or refuses, A's shared done marker
        made ``_fallback_in_flight_for_session`` report B finished. A
        same-session ACK or second claim could then proceed while B
        was still sending, and A's signalled/refused result
        permanently won for B as well. Completion and liveness are now
        bound to the exact attempt identity that produced them."""

        self.seed_idle_stalled_wake(database, bindings)
        # A second stalled packet of the SAME session gives "a second
        # same-session claim" something concrete to attempt against.
        seed_channel_event(
            database,
            event_id="event-2",
            kind="HERMES_CORRECTION_READY",
            packet_id=CORRECTION_ID,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        port = SignalPort()
        clock = MutableClock(NOW + timedelta(seconds=91))
        hub = self.hub(database, bindings, capabilities, socket_path, port, clock)
        stalled = {"event-1", "event-2"}

        # Attempt A (the original claim, attempt 0) wins the one shot;
        # its sender then pauses -- nothing records its completion
        # yet.
        attempt_a = hub._claim_fallback(
            "event-1",
            session_id=SESSION,
            stalled_event_ids=stalled,
            stalled_assignment_ids=set(),
        )
        assert attempt_a == 0

        # The clock advances past A's lease; a tick renews the SAME
        # claim as attempt B (attempt 1), whose sender also pauses.
        clock.now = clock.now + timedelta(
            seconds=CHANNEL_EVENT_FALLBACK_LEASE_SECONDS + 1
        )
        attempt_b = hub._claim_fallback(
            "event-1",
            session_id=SESSION,
            stalled_event_ids=stalled,
            stalled_assignment_ids=set(),
        )
        assert attempt_b == 1

        # A finally completes (or refuses) -- recorded under ITS OWN
        # attempt number only.
        hub._record_fallback_done("event-1", attempt_a, refused=False)

        # The session must still read as in-flight: B is still
        # sending, and A's stale marker must not release it.
        with database.transaction() as connection:
            assert hub._fallback_in_flight_for_session(connection, SESSION) is True

        # A genuine channel ACK for event-1 is refused while B is
        # in-flight.
        refused = hub._acknowledge(
            SESSION,
            {"event_id": "event-1", "packet_id": WAKE_ID, "session_id": SESSION},
        )
        assert refused == {
            "op": "ack_refused",
            "event_id": "event-1",
            "reason": "fallback_in_flight",
        }

        # A second same-session claim (event-2's one shot) is also
        # refused while B is in-flight.
        assert (
            hub._claim_fallback(
                "event-2",
                session_id=SESSION,
                stalled_event_ids=stalled,
                stalled_assignment_ids=set(),
            )
            is None
        )

        # A's signalled marker carries attempt 0, and the CURRENT
        # attempt for event-1 is now 1 (B's renewal) -- attempt
        # identity still governs completion/in-flight arbitration
        # above (B, not A, must complete before the session releases),
        # but A's real terminal injection is still genuine turn-start
        # evidence for seat_is_idle (Sol correction, packet 1): it
        # actually landed in the lead's buffer, so the seat reads busy
        # from that moment regardless of which attempt sent it.
        assert (
            seat_is_idle(database, SESSION, exclude_channel_event_ids=stalled)
            is False
        )

        # B finally completes -- its OWN marker releases the session,
        # and its result decides.
        hub._record_fallback_done("event-1", attempt_b, refused=False)

        with database.transaction() as connection:
            assert hub._fallback_in_flight_for_session(connection, SESSION) is False

        # B's own signal now counts as turn-start evidence.
        assert (
            seat_is_idle(database, SESSION, exclude_channel_event_ids=stalled)
            is False
        )

        # A genuine channel ACK for event-1 now succeeds.
        settled = hub._acknowledge(
            SESSION,
            {"event_id": "event-1", "packet_id": WAKE_ID, "session_id": SESSION},
        )
        assert settled["op"] == "ack_ok"

    async def test_stale_success_followed_by_current_refusal_remains_busy_until_ack_and_newer_stop(  # noqa: E501
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """Required INFRA-245 regression (Sol correction, packet 1):
        ``seat_is_idle`` used to filter ``channel_event.fallback_signalled``
        markers to the CURRENT attempt only. If stale expired attempt A
        is merely paused (not dead) and genuinely lands its terminal
        injection AFTER renewed attempt B has already started, and B
        then completes (here, REFUSED) first, B's completion releases
        the session's in-flight guard -- but A's real terminal
        injection actually started a turn and must not be discarded as
        stale-attempt noise. A focused reproduction used to then find
        the seat idle and permit a second same-session claim into the
        turn A actually started. Attempt identity still correctly
        governs completion/in-flight arbitration (B's own marker, not
        A's, is what releases the in-flight guard) -- only the
        turn-start evidence in ``seat_is_idle`` no longer discards A's
        real external signal."""

        self.seed_idle_stalled_wake(database, bindings)
        seed_channel_event(
            database,
            event_id="event-2",
            kind="HERMES_CORRECTION_READY",
            packet_id=CORRECTION_ID,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        port = SignalPort()
        clock = MutableClock(NOW + timedelta(seconds=91))
        hub = self.hub(database, bindings, capabilities, socket_path, port, clock)
        stalled = {"event-1", "event-2"}

        # Attempt A (the original claim, attempt 0) wins the one shot;
        # its sender then pauses past its lease.
        attempt_a = hub._claim_fallback(
            "event-1",
            session_id=SESSION,
            stalled_event_ids=stalled,
            stalled_assignment_ids=set(),
        )
        assert attempt_a == 0

        # A scan resumes the SAME claim as renewed attempt B.
        clock.now = clock.now + timedelta(
            seconds=CHANNEL_EVENT_FALLBACK_LEASE_SECONDS + 1
        )
        attempt_b = hub._claim_fallback(
            "event-1",
            session_id=SESSION,
            stalled_event_ids=stalled,
            stalled_assignment_ids=set(),
        )
        assert attempt_b == 1

        # A (stale, merely paused) genuinely succeeds -- its real
        # terminal injection lands.
        hub._record_fallback_done("event-1", attempt_a, refused=False)
        # B (the current attempt) completes with a refusal.
        hub._record_fallback_done("event-1", attempt_b, refused=True)

        # Attempt identity still decides arbitration: B's own marker
        # (not A's) is what releases the session's in-flight guard.
        with database.transaction() as connection:
            assert hub._fallback_in_flight_for_session(connection, SESSION) is False

        # But the seat is NOT idle: A's real signal is genuine
        # turn-start evidence, event-1's channel event is still
        # 'published' (never acked), so a second same-session claim is
        # refused.
        assert (
            seat_is_idle(database, SESSION, exclude_channel_event_ids=stalled)
            is False
        )
        assert (
            hub._claim_fallback(
                "event-2",
                session_id=SESSION,
                stalled_event_ids=stalled,
                stalled_assignment_ids=set(),
            )
            is None
        )

        # Acknowledging event-1 succeeds (the in-flight guard is
        # already released) but does not by itself prove idleness --
        # the fresh acked_at is itself newer start evidence, so the
        # seat still reads busy and a second claim still refuses.
        settled = hub._acknowledge(
            SESSION,
            {"event_id": "event-1", "packet_id": WAKE_ID, "session_id": SESSION},
        )
        assert settled["op"] == "ack_ok"
        assert (
            seat_is_idle(database, SESSION, exclude_channel_event_ids=stalled)
            is False
        )
        assert (
            hub._claim_fallback(
                "event-2",
                session_id=SESSION,
                stalled_event_ids=stalled,
                stalled_assignment_ids=set(),
            )
            is None
        )

        # Only once a NEWER Stop is journaled does the seat read idle
        # again, and only then does a claim for the other stalled
        # event succeed.
        clock.now = clock.now + timedelta(seconds=1)
        seed_stopped(database, SESSION, clock.now)
        assert (
            seat_is_idle(database, SESSION, exclude_channel_event_ids=stalled)
            is True
        )
        assert (
            hub._claim_fallback(
                "event-2",
                session_id=SESSION,
                stalled_event_ids=stalled,
                stalled_assignment_ids=set(),
            )
            == 0
        )

    async def test_legacy_unsuffixed_done_marker_still_terminates_attempt_zero(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """Required INFRA-245 regression: a done marker written before
        the attempt-identity correction (the shared, un-suffixed
        ``fallback-done:{event_id}`` id) predates renewal-attempt
        identities entirely, so it must keep terminating attempt 0
        exactly as before -- read back only for the original claim,
        never for a later renewed attempt."""

        self.seed_idle_stalled_wake(database, bindings)
        claimed_at = NOW + timedelta(seconds=91)
        self.seed_orphaned_claim(database, "event-1", claimed_at)
        events = EventStore(database)
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_id="fallback-done:event-1",
                    event_type="channel_event.fallback_signalled",
                    aggregate_type="channel_event",
                    aggregate_id="event-1",
                    payload={},
                    occurred_at=claimed_at.isoformat(),
                ),
            )
        port = SignalPort()
        clock = MutableClock(claimed_at + timedelta(seconds=1))
        hub = self.hub(database, bindings, capabilities, socket_path, port, clock)

        with database.transaction() as connection:
            assert ChannelHub._fallback_done(connection, "event-1", 0) is True
            # The legacy marker belongs to attempt 0 only -- a later
            # (hypothetical) attempt 1 is unaffected by it.
            assert ChannelHub._fallback_done(connection, "event-1", 1) is False

        # The legacy marker fully terminates attempt 0's one shot -- a
        # scan must not resume it.
        assert (
            hub._claim_fallback(
                "event-1",
                session_id=SESSION,
                stalled_event_ids={"event-1"},
                stalled_assignment_ids=set(),
            )
            is None
        )

        fired = await hub.fallback_stalled_channel_events()
        assert fired == ()
        assert port.signals == []

    async def test_late_unsuffixed_completion_from_a_stale_old_runtime_attempt_cannot_close_a_new_format_renewal(  # noqa: E501
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """Required INFRA-245 regression (Sol correction,
        format-based attribution): a prior version of this code
        attributed the shared, unsuffixed ``fallback-done:{event_id}``
        marker to "whichever attempt was current when it was written"
        by comparing timestamps. That marker carries no producer
        identity at all, so timestamp inference can attribute a stale
        old-runtime attempt's late-arriving completion to a genuinely
        newer, still-sending ``format: 2`` renewal merely because it
        happened to land after that renewal started -- releasing the
        session's in-flight guard (and letting an ACK or a second
        claim proceed) while the new attempt is still genuinely
        sending. Attribution must instead come from the renewal
        marker's OWN format tag, never from when the unsuffixed
        marker happened to arrive."""

        self.seed_idle_stalled_wake(database, bindings)
        seed_channel_event(
            database,
            event_id="event-2",
            kind="HERMES_CORRECTION_READY",
            packet_id=CORRECTION_ID,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        port = SignalPort()
        clock = MutableClock(NOW + timedelta(seconds=91))
        hub = self.hub(database, bindings, capabilities, socket_path, port, clock)
        stalled = {"event-1", "event-2"}

        # Attempt 0 wins the one shot under the OLD format -- its
        # claim marker carries no "format" key at all, exactly what a
        # pre-INFRA-245 runtime would have written.
        attempt_0 = hub._claim_fallback(
            "event-1",
            session_id=SESSION,
            stalled_event_ids=stalled,
            stalled_assignment_ids=set(),
        )
        assert attempt_0 == 0

        # The clock advances past attempt 0's lease; a tick renews the
        # SAME claim as attempt 1 under THIS (new) runtime -- its
        # renewal marker carries "format": FALLBACK_MARKER_FORMAT.
        # Its sender then pauses -- nothing records its completion
        # yet.
        clock.now = clock.now + timedelta(
            seconds=CHANNEL_EVENT_FALLBACK_LEASE_SECONDS + 1
        )
        attempt_1 = hub._claim_fallback(
            "event-1",
            session_id=SESSION,
            stalled_event_ids=stalled,
            stalled_assignment_ids=set(),
        )
        assert attempt_1 == 1
        with database.transaction() as connection:
            renewal_row = connection.execute(
                "SELECT payload_json FROM events WHERE event_id = ?",
                ("fallback-claim:event-1:renewal:1",),
            ).fetchone()
        assert json.loads(renewal_row["payload_json"])["format"] == (
            FALLBACK_MARKER_FORMAT
        )

        # While attempt 1 is paused, the stale attempt 0 finally
        # completes -- but under the OLD runtime's shared, unsuffixed
        # marker (never an attempt-suffixed one).
        events = EventStore(database)
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_id="fallback-done:event-1",
                    event_type="channel_event.fallback_signalled",
                    aggregate_type="channel_event",
                    aggregate_id="event-1",
                    payload={},
                    occurred_at=clock.now.isoformat(),
                ),
            )

        # The session must still read as in-flight: attempt 1's own
        # "format: 2" renewal is never closed by the unsuffixed
        # marker, no matter that it arrived after attempt 1 started.
        with database.transaction() as connection:
            assert hub._fallback_in_flight_for_session(connection, SESSION) is True

        refused = hub._acknowledge(
            SESSION,
            {"event_id": "event-1", "packet_id": WAKE_ID, "session_id": SESSION},
        )
        assert refused == {
            "op": "ack_refused",
            "event_id": "event-1",
            "reason": "fallback_in_flight",
        }
        assert (
            hub._claim_fallback(
                "event-2",
                session_id=SESSION,
                stalled_event_ids=stalled,
                stalled_assignment_ids=set(),
            )
            is None
        )

        # Attempt 1 resumes and completes -- its OWN attempt-suffixed
        # marker is what finally releases the session.
        hub._record_fallback_done("event-1", attempt_1, refused=False)

        with database.transaction() as connection:
            assert hub._fallback_in_flight_for_session(connection, SESSION) is False

        settled = hub._acknowledge(
            SESSION,
            {"event_id": "event-1", "packet_id": WAKE_ID, "session_id": SESSION},
        )
        assert settled["op"] == "ack_ok"

    async def test_wholly_pre_activation_untagged_chain_stays_terminal_with_no_retry(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """Required INFRA-245 regression (Sol correction,
        format-based attribution): a claim, a renewal, and the shared
        unsuffixed completion marker all durably written BEFORE this
        runtime ever activated -- none of them carry a "format" key,
        because the old runtime had no such concept at all. That
        unsuffixed completion must stay terminal for the whole
        pre-activation attempt chain: it is not in flight, an ACK is
        not blocked, and a fresh tick claims no retry -- it must never
        be treated as ambiguous or reopened just because this newer
        runtime cannot see a "format" tag on those old rows."""

        self.seed_idle_stalled_wake(database, bindings)
        t0 = NOW + timedelta(seconds=91)
        # Exactly what a pre-INFRA-245 runtime would have durably
        # written: the original claim (attempt 0) at t0, a renewal
        # marker minting attempt 1 at t1 -- neither carries a
        # "format" key -- and the shared unsuffixed completion marker
        # at t2, its ONLY way to record that attempt 1 finished.
        self.seed_orphaned_claim(database, "event-1", t0)
        events = EventStore(database)
        t1 = t0 + timedelta(seconds=1)
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_id="fallback-claim:event-1:renewal:1",
                    event_type="channel_event.fallback_renewed",
                    aggregate_type="channel_event",
                    aggregate_id="event-1",
                    payload={"attempt": 1},
                    occurred_at=t1.isoformat(),
                ),
            )
        t2 = t1 + timedelta(seconds=1)
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_id="fallback-done:event-1",
                    event_type="channel_event.fallback_signalled",
                    aggregate_type="channel_event",
                    aggregate_id="event-1",
                    payload={},
                    occurred_at=t2.isoformat(),
                ),
            )
        port = SignalPort()
        clock = MutableClock(t2 + timedelta(seconds=1))
        hub = self.hub(database, bindings, capabilities, socket_path, port, clock)

        # The unsuffixed marker terminates BOTH attempt 0
        # (unconditionally, its original pre-format meaning) and
        # attempt 1 (an old-format renewal, carrying no "format" key)
        # -- there is no ambiguity to infer away.
        with database.transaction() as connection:
            assert ChannelHub._fallback_done(connection, "event-1", 0) is True
            assert ChannelHub._fallback_done(connection, "event-1", 1) is True

        # The new reader must not see this event as still in flight --
        # ACK is not blocked.
        with database.transaction() as connection:
            assert hub._fallback_in_flight_for_session(connection, SESSION) is False

        settled = hub._acknowledge(
            SESSION,
            {"event_id": "event-1", "packet_id": WAKE_ID, "session_id": SESSION},
        )
        assert settled["op"] == "ack_ok"

        # A tick claims no fallback retry -- the event is done, and
        # (now acked) it is no longer even a stalled candidate.
        fired = await hub.fallback_stalled_channel_events()
        assert fired == ()
        assert port.signals == []

    async def test_post_activation_untagged_renewal_cannot_be_closed_by_a_stale_shared_completion(  # noqa: E501
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """Required INFRA-245 regression (Sol correction, ORDER
        FENCE): a mixed-version ledger can have this runtime's
        ``format: 2`` attempt 1 followed, in ledger order, by a still
        -running OLD process's untagged attempt 2 -- it renewed the
        SAME expired claim under its own outdated code, unaware of the
        format tag, and is genuinely still sending. That untagged
        attempt 2 is POST-ACTIVATION: this runtime has already proven
        itself active for this event by the time attempt 2 was
        minted, so attempt 2 must never be treated as legacy merely
        because it lacks a ``format`` key. When stale attempt 0 later
        writes the shared unsuffixed completion marker, it must not
        close attempt 2 -- the session stays in flight, an ACK is
        refused, and a second same-session claim is refused."""

        self.seed_idle_stalled_wake(database, bindings)
        seed_channel_event(
            database,
            event_id="event-2",
            kind="HERMES_CORRECTION_READY",
            packet_id=CORRECTION_ID,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        port = SignalPort()
        clock = MutableClock(NOW + timedelta(seconds=91))
        hub = self.hub(database, bindings, capabilities, socket_path, port, clock)
        stalled = {"event-1", "event-2"}

        # Attempt 0 wins the one shot under the OLD format -- its
        # claim marker carries no "format" key at all.
        attempt_0 = hub._claim_fallback(
            "event-1",
            session_id=SESSION,
            stalled_event_ids=stalled,
            stalled_assignment_ids=set(),
        )
        assert attempt_0 == 0

        # The clock advances past attempt 0's lease; a tick renews the
        # SAME claim as attempt 1 under THIS (current) runtime -- its
        # renewal marker carries "format": FALLBACK_MARKER_FORMAT.
        # This runtime is now durably proven ACTIVE for this event.
        clock.now = clock.now + timedelta(
            seconds=CHANNEL_EVENT_FALLBACK_LEASE_SECONDS + 1
        )
        attempt_1 = hub._claim_fallback(
            "event-1",
            session_id=SESSION,
            stalled_event_ids=stalled,
            stalled_assignment_ids=set(),
        )
        assert attempt_1 == 1

        # A still-running OLD process, unaware of the format tag,
        # independently renews the SAME expired claim as attempt 2 --
        # written AFTER attempt 1 in ledger order -- and then pauses
        # mid-send. Seeded directly: this simulates the old runtime's
        # own (outdated) renewal write, not this runtime's claim path.
        events = EventStore(database)
        t_attempt_2 = clock.now + timedelta(seconds=1)
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_id="fallback-claim:event-1:renewal:2",
                    event_type="channel_event.fallback_renewed",
                    aggregate_type="channel_event",
                    aggregate_id="event-1",
                    payload={"attempt": 2},
                    occurred_at=t_attempt_2.isoformat(),
                ),
            )
            connection.execute(
                "UPDATE channel_events SET updated_at = ? WHERE event_id = ?",
                (t_attempt_2.isoformat(), "event-1"),
            )
        clock.now = t_attempt_2 + timedelta(seconds=1)

        # Stale attempt 0 finally completes -- but only under the OLD
        # runtime's shared, unsuffixed marker.
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_id="fallback-done:event-1",
                    event_type="channel_event.fallback_signalled",
                    aggregate_type="channel_event",
                    aggregate_id="event-1",
                    payload={},
                    occurred_at=clock.now.isoformat(),
                ),
            )

        # Attempt 2 (the current attempt: two renewal markers now
        # exist) is post-activation untagged, not legacy -- the
        # unsuffixed marker never closes it, and it is still within
        # its own lease (attempt 2's sender is paused, not dead).
        with database.transaction() as connection:
            assert ChannelHub._fallback_done(connection, "event-1", 2) is False
            assert hub._fallback_in_flight_for_session(connection, SESSION) is True

        refused = hub._acknowledge(
            SESSION,
            {"event_id": "event-1", "packet_id": WAKE_ID, "session_id": SESSION},
        )
        assert refused == {
            "op": "ack_refused",
            "event_id": "event-1",
            "reason": "fallback_in_flight",
        }
        assert (
            hub._claim_fallback(
                "event-2",
                session_id=SESSION,
                stalled_event_ids=stalled,
                stalled_assignment_ids=set(),
            )
            is None
        )

    async def test_unknown_marker_format_fails_closed(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """Required INFRA-245 regression (Sol correction): a renewal
        marker whose ``"format"`` key is present but holds a future,
        unrecognized value is UNKNOWN -- never legacy, regardless of
        ledger order -- and must fail closed exactly like a genuine
        current-format renewal: not closable by the shared unsuffixed
        completion marker, and still in flight while within its
        lease. Producer identity must never be inferred; an unknown
        format is treated the same as this runtime's own format for
        closability."""

        self.seed_idle_stalled_wake(database, bindings)
        claimed_at = NOW + timedelta(seconds=91)
        self.seed_orphaned_claim(database, "event-1", claimed_at)
        events = EventStore(database)
        t_renewal = claimed_at + timedelta(seconds=1)
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_id="fallback-claim:event-1:renewal:1",
                    event_type="channel_event.fallback_renewed",
                    aggregate_type="channel_event",
                    aggregate_id="event-1",
                    payload={"format": 3, "attempt": 1},
                    occurred_at=t_renewal.isoformat(),
                ),
            )
            connection.execute(
                "UPDATE channel_events SET updated_at = ? WHERE event_id = ?",
                (t_renewal.isoformat(), "event-1"),
            )
        t_completion = t_renewal + timedelta(seconds=1)
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_id="fallback-done:event-1",
                    event_type="channel_event.fallback_signalled",
                    aggregate_type="channel_event",
                    aggregate_id="event-1",
                    payload={},
                    occurred_at=t_completion.isoformat(),
                ),
            )
        port = SignalPort()
        clock = MutableClock(t_completion + timedelta(seconds=1))
        hub = self.hub(database, bindings, capabilities, socket_path, port, clock)

        # The unknown-format attempt 1 is never closed by the shared
        # unsuffixed marker, unlike a genuinely legacy untagged
        # renewal.
        with database.transaction() as connection:
            assert ChannelHub._fallback_done(connection, "event-1", 1) is False
            assert hub._fallback_in_flight_for_session(connection, SESSION) is True

        refused = hub._acknowledge(
            SESSION,
            {"event_id": "event-1", "packet_id": WAKE_ID, "session_id": SESSION},
        )
        assert refused == {
            "op": "ack_refused",
            "event_id": "event-1",
            "reason": "fallback_in_flight",
        }

        # Only its OWN attempt-suffixed completion closes it.
        hub._record_fallback_done("event-1", 1, refused=False)
        with database.transaction() as connection:
            assert hub._fallback_in_flight_for_session(connection, SESSION) is False
        settled = hub._acknowledge(
            SESSION,
            {"event_id": "event-1", "packet_id": WAKE_ID, "session_id": SESSION},
        )
        assert settled["op"] == "ack_ok"


async def _register_session(
    hub: ChannelHub, capabilities: ChannelCapabilities, session_id: str
) -> Sidecar:
    """Like ``registered_sidecar``, for a session other than ``SESSION``
    -- the exact replacement session a managed rotation seats."""

    sidecar = await Sidecar.connect(hub.socket_path)
    await sidecar.send(
        register_message(
            issued_capability(capabilities, session_id=session_id),
            session_id=session_id,
        )
    )
    reply = await sidecar.receive()
    assert reply == {"op": "registered", "proto": 1}
    return sidecar


@pytest.mark.asyncio
class TestReplacementSeatTrustCapture:
    """INFRA-263: the hub's existing ``capture_after_confirmation`` call
    (already wired into ``_record_registration`` since INFRA-187) also
    settles the rotation-replacement receipt shape -- a stale (retired
    session's) anchor refusal the operator confirmed visibly -- with no
    new wiring: the same call, the same real ``ChannelTrustAnchors``."""

    async def test_replacement_registration_captures_the_anchor_and_retires_the_stale_one(  # noqa: E501
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
        tmp_path: Path,
    ) -> None:
        from hermes_orchestrator.channel_trust import (
            APPROVED_PROMPT_PATTERN,
            CHANNEL_ENTRY,
            ChannelTrustAnchors,
            _dist_tree_sha256,
        )

        events = EventStore(database)
        anchors = ChannelTrustAnchors(database, events=events)
        control = ControlOperations(database, events=events)

        package_root = tmp_path / "channel-pkg"
        (package_root / "dist").mkdir(parents=True)
        (package_root / "package.json").write_text(
            json.dumps({"name": "hermes-control-channel", "version": "1.0.0"}),
            encoding="utf-8",
        )
        entry_path = package_root / "dist" / "index.js"
        entry_path.write_text("console.log('hermes-control');\n", encoding="utf-8")

        # The RETIRED session's still-active anchor.
        stale = anchors.capture(
            cell_id="cell-demo",
            profile_alias="max-b",
            entry_path=entry_path,
            package_root=package_root,
            channel_entry=CHANNEL_ENTRY,
            launch_argv_template=[
                "claude",
                "--session-id",
                SESSION,
                "--dangerously-skip-permissions",
                "--dangerously-load-development-channels",
                CHANNEL_ENTRY,
            ],
            workspace_uuid=LEAD.workspace_uuid,
            surface_uuid=LEAD.surface_uuid,
            session_id=SESSION,
            prompt_pattern=APPROVED_PROMPT_PATTERN,
        )

        # The cell's exact active lead binding after the rotation --
        # the exact workspace/surface the hub reads (``_bindings.
        # active_lead``) and passes to ``capture_after_confirmation``.
        replacement_ref = CmuxSurfaceRef(
            workspace_uuid="w" * 7 + "2", surface_uuid="s" * 7 + "2"
        )
        replacement_binding = bindings.bind_lead(
            project_key="demo",
            cell_id="cell-demo",
            session_id=SESSION_2,
            profile_alias="max-b",
            ref=replacement_ref,
        )
        bindings.record_classic(replacement_binding.binding_id, SESSION_2)

        launch_argv = [
            "claude",
            "--session-id",
            SESSION_2,
            "--dangerously-skip-permissions",
            "--dangerously-load-development-channels",
            CHANNEL_ENTRY,
        ]
        screen = (
            "Loading development channels\n"
            f"  - {CHANNEL_ENTRY}\n"
            "  [x] I am using this for local development\n"
            "  Press Enter to confirm, Esc to cancel"
        )
        # The receipt the gate would have stashed on a ``canonical_
        # path`` (or any other bound-field) refusal against the stale
        # anchor -- the operator's visible confirmation follows this.
        receipt = control.record(
            kind="channel.approval_required",
            project_key="demo",
            cell_id="cell-demo",
            session_id=SESSION_2,
            result={
                "first_failure": "canonical_path",
                "session_id": SESSION_2,
                "entry_path": str(entry_path),
                "package_root": str(package_root),
                "launch_argv": launch_argv,
                "screen": screen,
                "entry_sha256": hashlib.sha256(entry_path.read_bytes()).hexdigest(),
                "dist_tree_sha256": _dist_tree_sha256(package_root),
                "stale_anchor_id": stale.anchor_id,
            },
            reason=(
                "CHANNEL CONFIRMATION REQUIRED: canonical_path check did "
                "not match the trusted anchor"
            ),
        )
        assert receipt is not None

        hub = ChannelHub(
            database=database,
            bindings=bindings,
            capabilities=capabilities,
            socket_path=socket_path,
            anchors=anchors,
        )
        await hub.start()
        try:
            sidecar = await _register_session(hub, capabilities, SESSION_2)
            await sidecar.close()
        finally:
            await hub.stop()

        successor = anchors.active_for_cell("cell-demo")
        assert successor is not None
        assert successor.anchor_id != stale.anchor_id
        assert successor.session_id == SESSION_2
        assert successor.workspace_uuid == replacement_ref.workspace_uuid
        assert successor.surface_uuid == replacement_ref.surface_uuid
        assert successor.prompt_pattern == APPROVED_PROMPT_PATTERN
        assert anchors.get(stale.anchor_id).state == "retired"
        assert control.get(receipt.operation_id).state == "superseded"
        anchor_count = database.scalar("SELECT count(*) FROM channel_trust_anchors")
        assert anchor_count == 2

    async def test_a_re_registration_captures_no_second_anchor_or_event(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
        tmp_path: Path,
    ) -> None:
        """A second registration of the same replacement session finds
        no live (non-superseded) receipt: bounded, exactly as the
        ``anchor_present`` shape already was (INFRA-187)."""

        from hermes_orchestrator.channel_trust import (
            APPROVED_PROMPT_PATTERN,
            CHANNEL_ENTRY,
            ChannelTrustAnchors,
            _dist_tree_sha256,
        )

        events = EventStore(database)
        anchors = ChannelTrustAnchors(database, events=events)
        control = ControlOperations(database, events=events)

        package_root = tmp_path / "channel-pkg"
        (package_root / "dist").mkdir(parents=True)
        (package_root / "package.json").write_text(
            json.dumps({"name": "hermes-control-channel", "version": "1.0.0"}),
            encoding="utf-8",
        )
        entry_path = package_root / "dist" / "index.js"
        entry_path.write_text("console.log('hermes-control');\n", encoding="utf-8")

        stale = anchors.capture(
            cell_id="cell-demo",
            profile_alias="max-b",
            entry_path=entry_path,
            package_root=package_root,
            channel_entry=CHANNEL_ENTRY,
            launch_argv_template=[
                "claude",
                "--session-id",
                SESSION,
                "--dangerously-skip-permissions",
                "--dangerously-load-development-channels",
                CHANNEL_ENTRY,
            ],
            workspace_uuid=LEAD.workspace_uuid,
            surface_uuid=LEAD.surface_uuid,
            session_id=SESSION,
            prompt_pattern=APPROVED_PROMPT_PATTERN,
        )
        replacement_ref = CmuxSurfaceRef(
            workspace_uuid="w" * 7 + "2", surface_uuid="s" * 7 + "2"
        )
        replacement_binding = bindings.bind_lead(
            project_key="demo",
            cell_id="cell-demo",
            session_id=SESSION_2,
            profile_alias="max-b",
            ref=replacement_ref,
        )
        bindings.record_classic(replacement_binding.binding_id, SESSION_2)
        launch_argv = [
            "claude",
            "--session-id",
            SESSION_2,
            "--dangerously-skip-permissions",
            "--dangerously-load-development-channels",
            CHANNEL_ENTRY,
        ]
        screen = (
            "Loading development channels\n"
            f"  - {CHANNEL_ENTRY}\n"
            "  [x] I am using this for local development\n"
            "  Press Enter to confirm, Esc to cancel"
        )
        control.record(
            kind="channel.approval_required",
            project_key="demo",
            cell_id="cell-demo",
            session_id=SESSION_2,
            result={
                "first_failure": "canonical_path",
                "session_id": SESSION_2,
                "entry_path": str(entry_path),
                "package_root": str(package_root),
                "launch_argv": launch_argv,
                "screen": screen,
                "entry_sha256": hashlib.sha256(entry_path.read_bytes()).hexdigest(),
                "dist_tree_sha256": _dist_tree_sha256(package_root),
                "stale_anchor_id": stale.anchor_id,
            },
            reason=(
                "CHANNEL CONFIRMATION REQUIRED: canonical_path check did "
                "not match the trusted anchor"
            ),
        )

        hub = ChannelHub(
            database=database,
            bindings=bindings,
            capabilities=capabilities,
            socket_path=socket_path,
            anchors=anchors,
        )
        await hub.start()
        try:
            first = await _register_session(hub, capabilities, SESSION_2)
            await first.close()
            anchor_count_after_first = database.scalar(
                "SELECT count(*) FROM channel_trust_anchors"
            )
            event_count_after_first = database.scalar(
                "SELECT count(*) FROM events "
                "WHERE aggregate_type = 'channel_trust_anchor'"
            )
            second = await _register_session(hub, capabilities, SESSION_2)
            await second.close()
        finally:
            await hub.stop()

        assert (
            database.scalar("SELECT count(*) FROM channel_trust_anchors")
            == anchor_count_after_first
        )
        assert (
            database.scalar(
                "SELECT count(*) FROM events "
                "WHERE aggregate_type = 'channel_trust_anchor'"
            )
            == event_count_after_first
        )

# ---------------------------------------------------------------------------
# INFRA-294: the composed target's exact-session channel ACK activates it.
# ---------------------------------------------------------------------------

COMPOSED_ISSUE = "INFRA-77"
COMPOSED_PACKAGE = (
    "de188bf33145fa8f7b33c3c1187c0af6ef444bb8f85eb1eac7292a71cd2ca018"
)
# Sol correction 5f7de24f packet 2: a distinct immutable package
# snapshot used by the seat-drift regression tests below to prove a
# CHANGED (not merely removed) package binding is refused too.
OTHER_COMPOSED_PACKAGE = (
    "d0f0de1c776b762628236b42b7df190cbfd30fbc7abec902855b6ad0723514e0"
)


class _FakeGit:
    """The worktree primitives ``prepare_issue_worktree`` needs -- copied
    from ``test_issue_target_transition.py`` (INFRA-294) rather than
    imported, per that module's own seeding-shape note."""

    def __init__(self) -> None:
        self.registered: list[str] = []
        self.created: list[tuple[Path, str, str]] = []
        self.branches: dict[str, str] = {}

    def worktree_list(self, repo_path: Path) -> tuple[str, ...]:
        return tuple(self.registered)

    def branch(self, path: Path) -> str | None:
        return self.branches.get(str(path.resolve()))

    def local_branch_exists(self, repo_path: Path, branch: str) -> bool:
        return False

    def fetch(self, repo_path: Path, remote: str, branch: str) -> None:
        pass

    def worktree_add_new_branch(
        self, repo_path: Path, path: Path, branch: str, start_point: str
    ) -> None:
        self.created.append((path, branch, start_point))
        path.mkdir(parents=True, exist_ok=True)
        self.registered.append(str(path.resolve()))
        self.branches[str(path.resolve())] = branch

    def worktree_add_branch(self, repo_path: Path, path: Path, branch: str) -> None:
        raise AssertionError("no local branch exists in these tests")


def seed_composable_target(
    database: Database, *, issue_id: str = COMPOSED_ISSUE, session_id: str = SESSION
) -> None:
    """A queued admitted issue plus an active development profile
    lease, worker binding, and bound package -- everything
    ``compose_issue_target`` needs on top of ``seed_active_cell``'s
    ``project_cells`` row (INFRA-294; mirrors the seeding shape in
    ``test_issue_target_transition.py``)."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, instruction_id, "
            "dependency_ready, overlap_risk, admitted_at, updated_at) "
            "VALUES (?, 'demo', 2, 'queued', ?, 1, 0, ?, ?)",
            (issue_id, f"instr-{issue_id}", NOW.isoformat(), NOW.isoformat()),
        )
        connection.execute(
            "INSERT INTO profile_leases("
            "profile_alias, project_key, state, lane_role, acquired_at) "
            "VALUES ('max-b', 'demo', 'active', 'development', ?)",
            (NOW.isoformat(),),
        )
        connection.execute(
            "INSERT INTO worker_bindings("
            "binding_id, cell_id, generation, session_id, profile_alias, "
            "state, bound_at) VALUES ('binding-1', 'cell-demo', 1, ?, "
            "'max-b', 'active', ?)",
            (session_id, NOW.isoformat()),
        )
        connection.execute(
            "INSERT OR IGNORE INTO role_package_snapshots("
            "content_hash, package_id, role, canonical_json, created_at) "
            "VALUES (?, 'project-implementer-v1', 'implementer', '{}', ?)",
            (COMPOSED_PACKAGE, NOW.isoformat()),
        )
        connection.execute(
            "INSERT INTO seat_package_bindings("
            "seat_id, generation, content_hash, bound_at) VALUES "
            "('cell-demo', 1, ?, ?)",
            (COMPOSED_PACKAGE, NOW.isoformat()),
        )


def compose_target(
    database: Database,
    *,
    events: EventStore,
    repo: Path,
    issue_id: str = COMPOSED_ISSUE,
    session_id: str = SESSION,
    instruction: str = "compose a target",
) -> object:
    assignments = LeadAssignments(database, events=events)
    leases = WorktreeLeases(database, events)
    return compose_issue_target(
        database,
        events=events,
        assignments=assignments,
        leases=leases,
        git=_FakeGit(),
        issue_id=issue_id,
        project_key="demo",
        cell_id="cell-demo",
        session_id=session_id,
        instruction=instruction,
        known_projects={"demo"},
        repo_path=repo,
        slot_limit=6,
    )


def _issue_state(database: Database, issue_id: str) -> str:
    return str(
        database.scalar(
            "SELECT state FROM admitted_issues WHERE issue_id = ?", (issue_id,)
        )
    )


def _assignment_state(database: Database, assignment_id: str) -> str:
    return str(
        database.scalar(
            "SELECT state FROM lead_assignments WHERE assignment_id = ?",
            (assignment_id,),
        )
    )


def _channel_event_state(database: Database, event_id: str) -> str:
    return str(
        database.scalar(
            "SELECT state FROM channel_events WHERE event_id = ?", (event_id,)
        )
    )


def _issue_started_count(database: Database, issue_id: str) -> int:
    return int(
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'issue.started' AND aggregate_id = ?",
            (issue_id,),
        )
    )


def _in_development_effect_count(database: Database, effect_id: str) -> int:
    return int(
        database.scalar(
            "SELECT COUNT(*) FROM external_effects WHERE effect_id = ?",
            (effect_id,),
        )
    )


# ---------------------------------------------------------------------------
# Sol correction 5f7de24f packet 2: ``acknowledge_target_in`` re-proves the
# exact composed identity -- the seat's package binding, its worker
# binding's live generation/session, and the issue's own admitted-or-in-
# development lifecycle -- INSIDE the receipt transaction, on the caller's
# own connection. Each pair below drives the database into exactly one of
# those drifted shapes after ``compose_issue_target`` published the packet,
# and back again, so the ACK regression and its recovery can share one test
# body.
# ---------------------------------------------------------------------------


def _break_package_binding_removed(
    database: Database, composed: ComposedTarget
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "DELETE FROM seat_package_bindings "
            "WHERE seat_id = 'cell-demo' AND generation = 1"
        )


def _restore_package_binding_removed(
    database: Database, composed: ComposedTarget
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO seat_package_bindings("
            "seat_id, generation, content_hash, bound_at) VALUES "
            "('cell-demo', 1, ?, ?)",
            (COMPOSED_PACKAGE, NOW.isoformat()),
        )


def _break_package_binding_changed(
    database: Database, composed: ComposedTarget
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT OR IGNORE INTO role_package_snapshots("
            "content_hash, package_id, role, canonical_json, created_at) "
            "VALUES (?, 'project-implementer-v1', 'implementer', '{}', ?)",
            (OTHER_COMPOSED_PACKAGE, NOW.isoformat()),
        )
        connection.execute(
            "UPDATE seat_package_bindings SET content_hash = ? "
            "WHERE seat_id = 'cell-demo' AND generation = 1",
            (OTHER_COMPOSED_PACKAGE,),
        )


def _restore_package_binding_changed(
    database: Database, composed: ComposedTarget
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE seat_package_bindings SET content_hash = ? "
            "WHERE seat_id = 'cell-demo' AND generation = 1",
            (COMPOSED_PACKAGE,),
        )


def _break_worker_binding_retired(
    database: Database, composed: ComposedTarget
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worker_bindings SET state = 'retired', retired_at = ? "
            "WHERE cell_id = 'cell-demo' AND generation = 1",
            (NOW.isoformat(),),
        )


def _restore_worker_binding_retired(
    database: Database, composed: ComposedTarget
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worker_bindings SET state = 'active', retired_at = NULL, "
            "retired_reason = NULL WHERE cell_id = 'cell-demo' AND generation = 1"
        )


def _break_worker_binding_rotated(
    database: Database, composed: ComposedTarget
) -> None:
    """Retire generation 1 (the ORIGINAL session's binding) and seat a
    NEW active generation 2 naming a DIFFERENT session -- a genuine
    rotation, never a mere retirement. Generation 2 is bound to the
    SAME package, so only the seat's session identity differs -- the
    original session's ACK must still be refused."""

    with database.transaction() as connection:
        connection.execute(
            "UPDATE worker_bindings SET state = 'retired', retired_at = ? "
            "WHERE cell_id = 'cell-demo' AND generation = 1",
            (NOW.isoformat(),),
        )
        connection.execute(
            "INSERT INTO worker_bindings("
            "binding_id, cell_id, generation, session_id, profile_alias, "
            "state, bound_at) VALUES ('binding-2', 'cell-demo', 2, ?, "
            "'max-b', 'active', ?)",
            (SESSION_2, NOW.isoformat()),
        )
        connection.execute(
            "INSERT INTO seat_package_bindings("
            "seat_id, generation, content_hash, bound_at) VALUES "
            "('cell-demo', 2, ?, ?)",
            (COMPOSED_PACKAGE, NOW.isoformat()),
        )


def _restore_worker_binding_rotated(
    database: Database, composed: ComposedTarget
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worker_bindings SET state = 'retired', retired_at = ? "
            "WHERE cell_id = 'cell-demo' AND generation = 2",
            (NOW.isoformat(),),
        )
        connection.execute(
            "UPDATE worker_bindings SET state = 'active', retired_at = NULL "
            "WHERE cell_id = 'cell-demo' AND generation = 1"
        )


def _break_worker_binding_regenerated_same_session(
    database: Database, composed: ComposedTarget
) -> None:
    """Retire generation 1 and seat a NEW active generation 2 for the
    SAME session and the SAME package -- the seat relaunched (or was
    re-seated) without changing session identity or package at all.
    The packet's frozen ``seat_generation`` (1, from compose time) no
    longer equals the cell's live generation (2), so the ACK must
    still be refused purely on the generation mismatch -- session and
    package alone are not a sufficient proof of identity."""

    with database.transaction() as connection:
        connection.execute(
            "UPDATE worker_bindings SET state = 'retired', retired_at = ? "
            "WHERE cell_id = 'cell-demo' AND generation = 1",
            (NOW.isoformat(),),
        )
        connection.execute(
            "INSERT INTO worker_bindings("
            "binding_id, cell_id, generation, session_id, profile_alias, "
            "state, bound_at) VALUES ('binding-2', 'cell-demo', 2, ?, "
            "'max-b', 'active', ?)",
            (SESSION, NOW.isoformat()),
        )
        connection.execute(
            "INSERT INTO seat_package_bindings("
            "seat_id, generation, content_hash, bound_at) VALUES "
            "('cell-demo', 2, ?, ?)",
            (COMPOSED_PACKAGE, NOW.isoformat()),
        )


def _break_issue_done(database: Database, composed: ComposedTarget) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'done' WHERE issue_id = ?",
            (COMPOSED_ISSUE,),
        )


def _break_issue_review(database: Database, composed: ComposedTarget) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'review' WHERE issue_id = ?",
            (COMPOSED_ISSUE,),
        )


def _restore_issue_queued(database: Database, composed: ComposedTarget) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'queued' WHERE issue_id = ?",
            (COMPOSED_ISSUE,),
        )


def _break_in_development_lease_reclaiming(
    database: Database, composed: ComposedTarget
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'in_development' "
            "WHERE issue_id = ?",
            (COMPOSED_ISSUE,),
        )
        connection.execute(
            "UPDATE worktree_leases SET state = 'reclaiming' WHERE lease_id = ?",
            (composed.lease.lease_id,),
        )


def _break_in_development_lease_reclaimed(
    database: Database, composed: ComposedTarget
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'in_development' "
            "WHERE issue_id = ?",
            (COMPOSED_ISSUE,),
        )
        connection.execute(
            "UPDATE worktree_leases SET state = 'reclaimed' WHERE lease_id = ?",
            (composed.lease.lease_id,),
        )


def _restore_lease_active(database: Database, composed: ComposedTarget) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET state = 'active' WHERE lease_id = ?",
            (composed.lease.lease_id,),
        )


@pytest.mark.asyncio
class TestComposedTargetChannelAcknowledgement:
    """INFRA-294: the channel ACK of a composed target performs the
    ACK-gated activation inside the same ack transaction (see
    ``ChannelHub._acknowledge`` / ``acknowledge_target_in``)."""

    async def test_channel_ack_of_a_composed_target_activates_atomically_exactly_once(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
        tmp_path: Path,
    ) -> None:
        events = EventStore(database)
        seat(bindings)
        seed_active_cell(database)
        seed_composable_target(database)
        repo = tmp_path / "project"
        repo.mkdir()
        composed = compose_target(database, events=events, repo=repo)
        assignment_id = composed.assignment.assignment_id
        effect_id = f"linear:{COMPOSED_ISSUE}:in-development:{assignment_id}"

        projected: list[tuple[str, str]] = []

        async def projector(issue_id: str, activation_key: str) -> None:
            projected.append((issue_id, activation_key))

        async with running_hub(
            database,
            bindings,
            capabilities,
            socket_path,
            target_projector=projector,
        ) as hub:
            sidecar = await registered_sidecar(hub, capabilities)
            published = await hub.publish_pending()
            assert published == (f"HERMES_ASSIGNMENT_READY {assignment_id}",)
            event = await sidecar.receive()
            assert event["kind"] == "HERMES_ASSIGNMENT_READY"
            assert event["packet_id"] == assignment_id

            await sidecar.send(
                {
                    "op": "ack",
                    "event_id": event["event_id"],
                    "packet_id": assignment_id,
                    "session_id": SESSION,
                }
            )
            reply = await sidecar.receive()
            assert reply == {"op": "ack_ok", "event_id": event["event_id"]}

            assert _issue_state(database, COMPOSED_ISSUE) == "in_development"
            assert _assignment_state(database, assignment_id) == "acknowledged"
            assert _issue_started_count(database, COMPOSED_ISSUE) == 1
            assert _in_development_effect_count(database, effect_id) == 1
            assert _channel_event_state(database, event["event_id"]) == "acked"
            assert projected == [(COMPOSED_ISSUE, assignment_id)]

            # A duplicate ACK of the same event is refused/no-op: none
            # of the above counts move.
            await sidecar.send(
                {
                    "op": "ack",
                    "event_id": event["event_id"],
                    "packet_id": assignment_id,
                    "session_id": SESSION,
                }
            )
            dup_reply = await sidecar.receive()
            assert dup_reply["op"] == "ack_refused"

            assert _issue_state(database, COMPOSED_ISSUE) == "in_development"
            assert _assignment_state(database, assignment_id) == "acknowledged"
            assert _issue_started_count(database, COMPOSED_ISSUE) == 1
            assert _in_development_effect_count(database, effect_id) == 1
            assert _channel_event_state(database, event["event_id"]) == "acked"
            assert projected == [(COMPOSED_ISSUE, assignment_id)]

            await sidecar.close()

    async def test_channel_ack_refused_activation_leaves_event_and_packet_deliverable(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
        tmp_path: Path,
    ) -> None:
        events = EventStore(database)
        seat(bindings)
        seed_active_cell(database)
        seed_composable_target(database)
        repo = tmp_path / "project"
        repo.mkdir()
        composed = compose_target(database, events=events, repo=repo)
        assignment_id = composed.assignment.assignment_id
        lease_id = composed.lease.lease_id
        effect_id = f"linear:{COMPOSED_ISSUE}:in-development:{assignment_id}"

        with database.transaction() as connection:
            connection.execute(
                "UPDATE worktree_leases SET state = 'reclaiming' "
                "WHERE lease_id = ?",
                (lease_id,),
            )

        projected: list[tuple[str, str]] = []

        async def projector(issue_id: str, activation_key: str) -> None:
            projected.append((issue_id, activation_key))

        async with running_hub(
            database,
            bindings,
            capabilities,
            socket_path,
            target_projector=projector,
        ) as hub:
            sidecar = await registered_sidecar(hub, capabilities)
            await hub.publish_pending()
            event = await sidecar.receive()

            await sidecar.send(
                {
                    "op": "ack",
                    "event_id": event["event_id"],
                    "packet_id": assignment_id,
                    "session_id": SESSION,
                }
            )
            reply = await sidecar.receive()

            assert reply["op"] == "ack_refused"
            assert "target activation refused" in str(reply["reason"])
            assert _channel_event_state(database, event["event_id"]) in (
                "pending",
                "published",
            )
            assert _assignment_state(database, assignment_id) == "published"
            assert _issue_state(database, COMPOSED_ISSUE) == "queued"
            assert _issue_started_count(database, COMPOSED_ISSUE) == 0
            assert _in_development_effect_count(database, effect_id) == 0
            assert projected == []

            with database.transaction() as connection:
                connection.execute(
                    "UPDATE worktree_leases SET state = 'active' "
                    "WHERE lease_id = ?",
                    (lease_id,),
                )

            await sidecar.send(
                {
                    "op": "ack",
                    "event_id": event["event_id"],
                    "packet_id": assignment_id,
                    "session_id": SESSION,
                }
            )
            retry_reply = await sidecar.receive()

            assert retry_reply == {"op": "ack_ok", "event_id": event["event_id"]}
            assert _issue_state(database, COMPOSED_ISSUE) == "in_development"
            assert _assignment_state(database, assignment_id) == "acknowledged"
            assert _issue_started_count(database, COMPOSED_ISSUE) == 1
            assert _in_development_effect_count(database, effect_id) == 1
            assert _channel_event_state(database, event["event_id"]) == "acked"
            assert projected == [(COMPOSED_ISSUE, assignment_id)]

            await sidecar.close()

    async def test_channel_ack_of_a_null_lease_packet_is_refused(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """A legacy, package-bearing packet published with NO
        ``worktree_lease_id`` at all (INFRA-294's other historical
        invalid shape) is refused exactly like a reclaiming lease --
        it never transitions a queued issue."""

        events = EventStore(database)
        seat(bindings)
        seed_active_cell(database)
        issue_id = "INFRA-78"
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO admitted_issues("
                "issue_id, project_key, priority, state, instruction_id, "
                "dependency_ready, overlap_risk, admitted_at, updated_at) "
                "VALUES (?, 'demo', 2, 'queued', ?, 1, 0, ?, ?)",
                (issue_id, f"instr-{issue_id}", NOW.isoformat(), NOW.isoformat()),
            )
        assignments = LeadAssignments(database, events=events)
        with database.transaction() as connection:
            published = assignments.publish_in(
                connection,
                project_key="demo",
                issue_id=issue_id,
                cell_id="cell-demo",
                session_id=SESSION,
                profile_alias="max-b",
                instruction_id=f"instr-{issue_id}",
                queue_transition="queued->in_development",
                package_hash=COMPOSED_PACKAGE,
                instruction_body="legacy packet, no lease",
            )
        assert published is not None
        assert published.worktree_lease_id is None
        assignment_id = published.assignment_id

        async with running_hub(
            database, bindings, capabilities, socket_path
        ) as hub:
            sidecar = await registered_sidecar(hub, capabilities)
            await hub.publish_pending()
            event = await sidecar.receive()
            assert event["packet_id"] == assignment_id

            await sidecar.send(
                {
                    "op": "ack",
                    "event_id": event["event_id"],
                    "packet_id": assignment_id,
                    "session_id": SESSION,
                }
            )
            reply = await sidecar.receive()

            assert reply["op"] == "ack_refused"
            assert "names no worktree lease" in str(reply["reason"])
            assert _issue_state(database, issue_id) == "queued"
            assert _assignment_state(database, assignment_id) == "published"
            assert _channel_event_state(database, event["event_id"]) in (
                "pending",
                "published",
            )

            await sidecar.close()

    async def test_channel_ack_of_an_already_activated_packet_is_a_plain_receipt(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """An issue already ``in_development`` never re-enters
        activation on ACK -- ``assignment_needs_activation`` is False,
        so this is the plain pre-INFRA-294 ledger-flip receipt, and
        the projector is never called."""

        seat(bindings)
        seed_active_cell(database)
        issue_id = "ENG-9"
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO admitted_issues("
                "issue_id, project_key, priority, state, instruction_id, "
                "dependency_ready, overlap_risk, admitted_at, updated_at) "
                "VALUES (?, 'demo', 2, 'in_development', ?, 1, 0, ?, ?)",
                (issue_id, f"instr-{issue_id}", NOW.isoformat(), NOW.isoformat()),
            )
        seed_assignment(
            database,
            assignment_id=ASSIGNMENT_ID,
            issue_id=issue_id,
            session_id=SESSION,
            state="published",
        )
        before_started = _issue_started_count(database, issue_id)

        projected: list[tuple[str, str]] = []

        async def projector(issue_id_arg: str, activation_key: str) -> None:
            projected.append((issue_id_arg, activation_key))

        async with running_hub(
            database,
            bindings,
            capabilities,
            socket_path,
            target_projector=projector,
        ) as hub:
            sidecar = await registered_sidecar(hub, capabilities)
            await hub.publish_pending()
            event = await sidecar.receive()

            await sidecar.send(
                {
                    "op": "ack",
                    "event_id": event["event_id"],
                    "packet_id": ASSIGNMENT_ID,
                    "session_id": SESSION,
                }
            )
            reply = await sidecar.receive()

            assert reply == {"op": "ack_ok", "event_id": event["event_id"]}
            assert _assignment_state(database, ASSIGNMENT_ID) == "acknowledged"
            assert _issue_started_count(database, issue_id) == before_started
            assert _issue_state(database, issue_id) == "in_development"
            assert projected == []

            await sidecar.close()

    async def test_channel_ack_failure_after_activation_before_commit_rolls_back_and_never_projects(  # noqa: E501
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
        tmp_path: Path,
    ) -> None:
        """A write AFTER ``acknowledge_target_in`` activates the target
        but BEFORE the ack transaction commits (here, the
        ``lead_intake_deliveries`` supersede that runs last) must roll
        the whole receipt back -- exactly like a refusal inside
        ``acknowledge_target_in`` itself -- and the projection tuple
        (only enqueued by ``ChannelHub._acknowledge`` AFTER
        ``_acknowledge_in_transaction`` returns) must never be
        enqueued, let alone projected, for a transaction that never
        committed."""

        events = EventStore(database)
        seat(bindings)
        seed_active_cell(database)
        seed_composable_target(database)
        repo = tmp_path / "project"
        repo.mkdir()
        composed = compose_target(database, events=events, repo=repo)
        assignment_id = composed.assignment.assignment_id
        effect_id = f"linear:{COMPOSED_ISSUE}:in-development:{assignment_id}"

        projected: list[tuple[str, str]] = []

        async def projector(issue_id: str, activation_key: str) -> None:
            projected.append((issue_id, activation_key))

        original_transaction = database.transaction

        class _InterceptingConnection:
            """Forwards everything to the real connection except
            ``execute`` for the exact post-activation supersede
            statement, which raises instead."""

            def __init__(self, connection: object) -> None:
                self._connection = connection

            def execute(self, sql: str, parameters: tuple = ()) -> object:
                if (
                    sql.startswith("UPDATE lead_intake_deliveries SET ")
                    and "'superseded'" in sql
                ):
                    raise RuntimeError(
                        "INFRA-294 regression injection: the "
                        "post-activation write failed"
                    )
                return self._connection.execute(sql, parameters)

            def __getattr__(self, name: str) -> object:
                return getattr(self._connection, name)

        @contextmanager
        def failing_transaction():
            with original_transaction() as connection:
                yield _InterceptingConnection(connection)

        async with running_hub(
            database,
            bindings,
            capabilities,
            socket_path,
            target_projector=projector,
        ) as hub:
            sidecar = await registered_sidecar(hub, capabilities)
            published = await hub.publish_pending()
            assert published == (f"HERMES_ASSIGNMENT_READY {assignment_id}",)
            event = await sidecar.receive()
            assert event["packet_id"] == assignment_id

            database.transaction = failing_transaction
            try:
                await sidecar.send(
                    {
                        "op": "ack",
                        "event_id": event["event_id"],
                        "packet_id": assignment_id,
                        "session_id": SESSION,
                    }
                )
                # The injected failure propagates through the real
                # transaction (ROLLBACK), out of ``_acknowledge``, and
                # out of the connection handler: the hub never replies,
                # it closes the connection instead.
                await sidecar.expect_closed()
            finally:
                database.transaction = original_transaction
            await sidecar.close()

            assert _issue_state(database, COMPOSED_ISSUE) == "queued"
            assert _assignment_state(database, assignment_id) == "published"
            assert _channel_event_state(database, event["event_id"]) in (
                "pending",
                "published",
            )
            assert _issue_started_count(database, COMPOSED_ISSUE) == 0
            assert _in_development_effect_count(database, effect_id) == 0
            assert projected == []
            assert hub._pending_target_projections == []

            # Remove the injection: re-register (the failed connection
            # was closed server-side) and let the still-undelivered
            # event replay; acking it now converges exactly once.
            reconnected = await registered_sidecar(hub, capabilities)
            replayed = await reconnected.receive()
            assert replayed["packet_id"] == assignment_id

            await reconnected.send(
                {
                    "op": "ack",
                    "event_id": replayed["event_id"],
                    "packet_id": assignment_id,
                    "session_id": SESSION,
                }
            )
            reply = await reconnected.receive()

            assert reply == {"op": "ack_ok", "event_id": replayed["event_id"]}
            assert _issue_state(database, COMPOSED_ISSUE) == "in_development"
            assert _assignment_state(database, assignment_id) == "acknowledged"
            assert _issue_started_count(database, COMPOSED_ISSUE) == 1
            assert _in_development_effect_count(database, effect_id) == 1
            assert _channel_event_state(database, replayed["event_id"]) == "acked"
            assert projected == [(COMPOSED_ISSUE, assignment_id)]
            assert hub._pending_target_projections == []

            await reconnected.close()

    @pytest.mark.parametrize(
        ("break_state", "restore_state"),
        [
            pytest.param(
                _break_package_binding_removed,
                _restore_package_binding_removed,
                id="package_binding_removed",
            ),
            pytest.param(
                _break_package_binding_changed,
                _restore_package_binding_changed,
                id="package_binding_changed",
            ),
            pytest.param(
                _break_worker_binding_retired,
                _restore_worker_binding_retired,
                id="worker_binding_retired",
            ),
            pytest.param(
                _break_worker_binding_rotated,
                _restore_worker_binding_rotated,
                id="worker_binding_rotated",
            ),
            pytest.param(
                _break_issue_done,
                _restore_issue_queued,
                id="issue_moved_to_done",
            ),
            pytest.param(
                _break_issue_review,
                _restore_issue_queued,
                id="issue_moved_to_review",
            ),
        ],
    )
    async def test_channel_ack_of_a_composed_target_refuses_on_stale_seat_or_issue_state(  # noqa: E501
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
        tmp_path: Path,
        break_state: Callable[[Database, ComposedTarget], None],
        restore_state: Callable[[Database, ComposedTarget], None],
    ) -> None:
        """Sol correction 5f7de24f packet 2: every predicate
        ``acknowledge_target_in`` re-proves inside the receipt
        transaction -- the seat's package binding, its worker binding's
        live generation/session, and the issue's own admitted-or-in-
        development lifecycle -- refuses the channel ACK with zero
        writes when it drifts after ``compose_issue_target`` published
        the packet, and a subsequent ACK converges exactly once once
        the exact composed state is restored."""

        events = EventStore(database)
        seat(bindings)
        seed_active_cell(database)
        seed_composable_target(database)
        repo = tmp_path / "project"
        repo.mkdir()
        composed = compose_target(database, events=events, repo=repo)
        assignment_id = composed.assignment.assignment_id
        effect_id = f"linear:{COMPOSED_ISSUE}:in-development:{assignment_id}"

        break_state(database, composed)
        issue_state_before_ack = _issue_state(database, COMPOSED_ISSUE)

        async with running_hub(
            database, bindings, capabilities, socket_path
        ) as hub:
            sidecar = await registered_sidecar(hub, capabilities)
            await hub.publish_pending()
            event = await sidecar.receive()
            assert event["packet_id"] == assignment_id

            await sidecar.send(
                {
                    "op": "ack",
                    "event_id": event["event_id"],
                    "packet_id": assignment_id,
                    "session_id": SESSION,
                }
            )
            reply = await sidecar.receive()

            assert reply["op"] == "ack_refused"
            assert "target activation refused" in str(reply["reason"])
            assert _assignment_state(database, assignment_id) == "published"
            assert _issue_state(database, COMPOSED_ISSUE) == issue_state_before_ack
            assert _channel_event_state(database, event["event_id"]) in (
                "pending",
                "published",
            )
            assert _issue_started_count(database, COMPOSED_ISSUE) == 0
            assert _in_development_effect_count(database, effect_id) == 0

            restore_state(database, composed)

            await sidecar.send(
                {
                    "op": "ack",
                    "event_id": event["event_id"],
                    "packet_id": assignment_id,
                    "session_id": SESSION,
                }
            )
            converged = await sidecar.receive()

            assert converged == {"op": "ack_ok", "event_id": event["event_id"]}
            assert _assignment_state(database, assignment_id) == "acknowledged"
            assert _issue_state(database, COMPOSED_ISSUE) == "in_development"
            assert _issue_started_count(database, COMPOSED_ISSUE) == 1
            assert _in_development_effect_count(database, effect_id) == 1

            await sidecar.close()

    async def test_channel_ack_refuses_when_seat_generation_no_longer_matches(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
        tmp_path: Path,
    ) -> None:
        """Sol correction 5f7de24f packet 2: the packet's frozen
        ``seat_generation`` must equal the cell's ACTIVE worker
        binding's generation, not merely its session id and package --
        a seat that relaunched to a NEW generation while keeping the
        SAME session id and the SAME bound package must still refuse a
        packet composed against the PRIOR generation."""

        events = EventStore(database)
        seat(bindings)
        seed_active_cell(database)
        seed_composable_target(database)
        repo = tmp_path / "project"
        repo.mkdir()
        composed = compose_target(database, events=events, repo=repo)
        assignment_id = composed.assignment.assignment_id
        assert composed.assignment.seat_generation == 1
        effect_id = f"linear:{COMPOSED_ISSUE}:in-development:{assignment_id}"

        _break_worker_binding_regenerated_same_session(database, composed)

        async with running_hub(
            database, bindings, capabilities, socket_path
        ) as hub:
            sidecar = await registered_sidecar(hub, capabilities)
            await hub.publish_pending()
            event = await sidecar.receive()
            assert event["packet_id"] == assignment_id

            await sidecar.send(
                {
                    "op": "ack",
                    "event_id": event["event_id"],
                    "packet_id": assignment_id,
                    "session_id": SESSION,
                }
            )
            reply = await sidecar.receive()

            assert reply["op"] == "ack_refused"
            assert "target activation refused" in str(reply["reason"])
            assert "seat generation" in str(reply["reason"])
            assert _assignment_state(database, assignment_id) == "published"
            assert _issue_state(database, COMPOSED_ISSUE) == "queued"
            assert _channel_event_state(database, event["event_id"]) in (
                "pending",
                "published",
            )
            assert _issue_started_count(database, COMPOSED_ISSUE) == 0
            assert _in_development_effect_count(database, effect_id) == 0

            _restore_worker_binding_rotated(database, composed)

            await sidecar.send(
                {
                    "op": "ack",
                    "event_id": event["event_id"],
                    "packet_id": assignment_id,
                    "session_id": SESSION,
                }
            )
            converged = await sidecar.receive()

            assert converged == {"op": "ack_ok", "event_id": event["event_id"]}
            assert _assignment_state(database, assignment_id) == "acknowledged"
            assert _issue_state(database, COMPOSED_ISSUE) == "in_development"
            assert _issue_started_count(database, COMPOSED_ISSUE) == 1
            assert _in_development_effect_count(database, effect_id) == 1

            await sidecar.close()

    @pytest.mark.parametrize(
        "break_state",
        [
            pytest.param(
                _break_in_development_lease_reclaiming, id="lease_reclaiming"
            ),
            pytest.param(
                _break_in_development_lease_reclaimed, id="lease_reclaimed"
            ),
        ],
    )
    async def test_channel_ack_of_an_in_development_issue_refuses_on_an_unattachable_lease(  # noqa: E501
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
        tmp_path: Path,
        break_state: Callable[[Database, ComposedTarget], None],
    ) -> None:
        """An issue independently moved to ``in_development`` still
        gates its composed packet's ACK on the packet's EXACT lease
        being attachable (``worktrees.ATTACHABLE_LEASE_STATES``):
        neither ``reclaiming`` nor ``reclaimed`` may ever activate, or
        replay, the issue. Once the lease is restored, the ACK
        converges as an idempotent REPLAY -- no ``issue.started`` is
        ever emitted, since the issue never left ``in_development``
        (Sol correction 5f7de24f packet 2)."""

        events = EventStore(database)
        seat(bindings)
        seed_active_cell(database)
        seed_composable_target(database)
        repo = tmp_path / "project"
        repo.mkdir()
        composed = compose_target(database, events=events, repo=repo)
        assignment_id = composed.assignment.assignment_id
        effect_id = f"linear:{COMPOSED_ISSUE}:in-development:{assignment_id}"

        break_state(database, composed)

        async with running_hub(
            database, bindings, capabilities, socket_path
        ) as hub:
            sidecar = await registered_sidecar(hub, capabilities)
            await hub.publish_pending()
            event = await sidecar.receive()
            assert event["packet_id"] == assignment_id

            await sidecar.send(
                {
                    "op": "ack",
                    "event_id": event["event_id"],
                    "packet_id": assignment_id,
                    "session_id": SESSION,
                }
            )
            reply = await sidecar.receive()

            assert reply["op"] == "ack_refused"
            assert "target activation refused" in str(reply["reason"])
            assert _assignment_state(database, assignment_id) == "published"
            assert _issue_state(database, COMPOSED_ISSUE) == "in_development"
            assert _issue_started_count(database, COMPOSED_ISSUE) == 0
            assert _in_development_effect_count(database, effect_id) == 0
            assert _channel_event_state(database, event["event_id"]) in (
                "pending",
                "published",
            )

            _restore_lease_active(database, composed)

            await sidecar.send(
                {
                    "op": "ack",
                    "event_id": event["event_id"],
                    "packet_id": assignment_id,
                    "session_id": SESSION,
                }
            )
            converged = await sidecar.receive()

            assert converged == {"op": "ack_ok", "event_id": event["event_id"]}
            assert _assignment_state(database, assignment_id) == "acknowledged"
            assert _issue_state(database, COMPOSED_ISSUE) == "in_development"
            assert _issue_started_count(database, COMPOSED_ISSUE) == 0
            # Unlike ``issue.started`` (never re-emitted for a replay),
            # the activation-keyed ``In Development`` projection effect
            # is opened unconditionally by ``_activate_issue_body`` on
            # every successful activation, replay included -- this is
            # the FIRST activation attempt that ever reached that
            # point, so exactly one pending effect row now exists.
            assert _in_development_effect_count(database, effect_id) == 1

            await sidecar.close()

    async def test_channel_ack_of_a_null_lease_packet_for_an_in_development_issue_is_refused(  # noqa: E501
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """The NULL-lease refusal in ``acknowledge_target_in`` is
        UNCONDITIONAL on the issue's state -- never merely a "queued
        issue" guard. A legacy, package-bearing packet with no
        ``worktree_lease_id`` is refused even when the issue it names
        is ALREADY ``in_development`` (a replay shape): a lease-less
        packet is never acknowledged as a development target, replay
        included."""

        events = EventStore(database)
        seat(bindings)
        seed_active_cell(database)
        issue_id = "INFRA-79"
        seed_composable_target(database, issue_id=issue_id)
        with database.transaction() as connection:
            connection.execute(
                "UPDATE admitted_issues SET state = 'in_development' "
                "WHERE issue_id = ?",
                (issue_id,),
            )
        assignments = LeadAssignments(database, events=events)
        with database.transaction() as connection:
            published = assignments.publish_in(
                connection,
                project_key="demo",
                issue_id=issue_id,
                cell_id="cell-demo",
                session_id=SESSION,
                profile_alias="max-b",
                instruction_id=f"instr-{issue_id}",
                queue_transition="queued->in_development",
                package_hash=COMPOSED_PACKAGE,
                instruction_body="legacy packet, no lease, issue already in dev",
            )
        assert published is not None
        assert published.worktree_lease_id is None
        assignment_id = published.assignment_id
        effect_id = f"linear:{issue_id}:in-development:{assignment_id}"

        projected: list[tuple[str, str]] = []

        async def projector(issue_id_arg: str, activation_key: str) -> None:
            projected.append((issue_id_arg, activation_key))

        async with running_hub(
            database,
            bindings,
            capabilities,
            socket_path,
            target_projector=projector,
        ) as hub:
            sidecar = await registered_sidecar(hub, capabilities)
            await hub.publish_pending()
            event = await sidecar.receive()
            assert event["packet_id"] == assignment_id

            await sidecar.send(
                {
                    "op": "ack",
                    "event_id": event["event_id"],
                    "packet_id": assignment_id,
                    "session_id": SESSION,
                }
            )
            reply = await sidecar.receive()

            assert reply["op"] == "ack_refused"
            assert "names no worktree lease" in str(reply["reason"])
            assert _issue_state(database, issue_id) == "in_development"
            assert _assignment_state(database, assignment_id) == "published"
            assert _channel_event_state(database, event["event_id"]) in (
                "pending",
                "published",
            )
            assert _issue_started_count(database, issue_id) == 0
            assert _in_development_effect_count(database, effect_id) == 0
            assert projected == []

            await sidecar.close()


@pytest.mark.asyncio
class TestInfra327AdmitContinuationGatesPublish:
    """INFRA-327: ``ChannelHub.publish`` runs ``admit_continuation`` in
    the SAME transaction as its ``channel_events`` insert, so a held
    (paused project) or stale-stamped continuation never gets a
    channel event at all -- ``"held"``/``"superseded"`` instead of the
    ordinary ``"published"``/``"pending"``."""

    async def test_publish_is_held_under_a_pause_and_writes_no_event(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        seed_active_cell(database)
        seed_packets(database)
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO project_pauses("
                "project_key, reason, actor, paused_at) "
                "VALUES ('demo', 'operator pause', 'operator', ?)",
                (NOW.isoformat(),),
            )

        status = await hub.publish(
            kind="HERMES_WORK_READY",
            packet_id=WAKE_ID,
            cell_id="cell-demo",
            session_id=SESSION,
        )

        assert status == "held"
        row = database.execute(
            "SELECT 1 FROM channel_events WHERE packet_id = ?", (WAKE_ID,)
        ).fetchone()
        assert row is None

    async def test_publish_is_superseded_for_a_stale_stamped_wake(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        seed_active_cell(database)
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO lead_terminal_wakes("
                "wake_id, schema_version, project_key, issue_id, cell_id, "
                "session_id, profile_alias, turn_key, kind, reason, "
                "state, created_at, intent_revision) VALUES (?, 1, "
                "'demo', 'ENG-9', 'cell-demo', ?, 'max-b', 'turn-1', "
                "'completed', 'turn completed', 'pending', ?, ?)",
                (WAKE_ID, SESSION, NOW.isoformat(), "stale" * 8),
            )

        status = await hub.publish(
            kind="HERMES_WORK_READY",
            packet_id=WAKE_ID,
            cell_id="cell-demo",
            session_id=SESSION,
        )

        assert status == "superseded"
        wake_row = database.execute(
            "SELECT state FROM lead_terminal_wakes WHERE wake_id = ?",
            (WAKE_ID,),
        ).fetchone()
        assert str(wake_row["state"]) == "superseded"
        event_row = database.execute(
            "SELECT 1 FROM channel_events WHERE packet_id = ?", (WAKE_ID,)
        ).fetchone()
        assert event_row is None

    async def test_publish_still_published_for_an_unstamped_wake(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        seed_active_cell(database)
        seed_packets(database)
        seat(bindings)
        sidecar = await registered_sidecar(hub, capabilities)

        status = await hub.publish(
            kind="HERMES_WORK_READY",
            packet_id=WAKE_ID,
            cell_id="cell-demo",
            session_id=SESSION,
        )
        event = await sidecar.receive()

        assert status == "published"
        assert event["packet_id"] == WAKE_ID
        await sidecar.close()

    async def test_publish_still_delivers_a_correction_under_a_pause(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        seed_active_cell(database)
        seed_packets(database)
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO project_pauses("
                "project_key, reason, actor, paused_at) "
                "VALUES ('demo', 'operator pause', 'operator', ?)",
                (NOW.isoformat(),),
            )

        status = await hub.publish(
            kind="HERMES_CORRECTION_READY",
            packet_id=CORRECTION_ID,
            cell_id="cell-demo",
            session_id=SESSION,
        )

        assert status == "pending"
        row = database.execute(
            "SELECT state FROM channel_events WHERE packet_id = ?",
            (CORRECTION_ID,),
        ).fetchone()
        assert row is not None
        assert str(row["state"]) == "pending"


def seed_admitted_issue(
    database: Database, *, issue_id: str = "ENG-9", state: str = "queued"
) -> None:
    """The minimal ``admitted_issues`` row :func:`hermes_orchestrator.
    intent_revision.issue_intent` needs to treat ``issue_id`` as
    continuable (mirrors ``seed_composable_target``'s own insert)."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, instruction_id, "
            "dependency_ready, overlap_risk, admitted_at, updated_at) "
            "VALUES (?, 'demo', 2, ?, ?, 1, 0, ?, ?)",
            (
                issue_id,
                state,
                f"instr-{issue_id}",
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


def seed_pause(database: Database, *, project_key: str = "demo") -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_pauses("
            "project_key, reason, actor, paused_at) "
            "VALUES (?, 'operator pause', 'operator', ?)",
            (project_key, NOW.isoformat()),
        )


def seed_pending_correction(
    database: Database,
    *,
    correction_id: str,
    issue_id: str = "ENG-9",
    project_key: str = "demo",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_corrections("
            "correction_id, project_key, issue_id, source, repository, "
            "branch, pr_number, reviewed_sha, packets_json, state, "
            "created_at) VALUES (?, ?, ?, 'codex_review', 'owner/demo', "
            "'feature/x', 7, 'abc', '[]', 'pending', ?)",
            (correction_id, project_key, issue_id, NOW.isoformat()),
        )


def stamped_work_ready_revision(
    database: Database, *, issue_id: str = "ENG-9", session_id: str = SESSION
) -> str:
    """The correct :func:`work_ready_revision` stamp for one issue
    right now (INFRA-327): committing a wake with exactly this value
    is what a genuinely CURRENT -- not stale -- continuation looks
    like."""

    with database.transaction() as connection:
        return work_ready_revision(
            connection,
            project_key="demo",
            session_id=session_id,
            issue_ids=(issue_id,),
        )


def commit_stamped_work_ready(
    database: Database,
    *,
    turn_key: str,
    issue_id: str = "ENG-9",
    session_id: str = SESSION,
    revision: str | None = None,
) -> object:
    """Commit one correctly-stamped ``work_ready`` wake exactly the way
    ``LeadTerminalWakes.commit_work_ready`` stamps one (INFRA-327): via
    ``LeadTerminalWakes.commit``/``TerminalWakeInput``, with
    ``intent_revision`` defaulted to :func:`stamped_work_ready_revision`
    (a caller passing its own ``revision`` gets a deliberately stale
    stamp instead)."""

    wakes = LeadTerminalWakes(database=database, events=EventStore(database))
    stamp = (
        stamped_work_ready_revision(database, issue_id=issue_id, session_id=session_id)
        if revision is None
        else revision
    )
    return wakes.commit(
        TerminalWakeInput(
            project_key="demo",
            issue_id=issue_id,
            cell_id="cell-demo",
            session_id=UUID(session_id),
            profile_alias="max-b",
            turn_key=turn_key,
            kind="completed",
            reason="turn completed",
            intent_revision=stamp,
        )
    )


@pytest.mark.asyncio
class TestInfra327EnqueueBoundaryAdmission:
    """INFRA-327 (C02, Sol's review correction of this branch):
    ``ChannelHub.publish``'s own admission run (see
    ``TestInfra327AdmitContinuationGatesPublish`` above) is only a
    PRE-CHECK against minting a fresh ``channel_events`` row -- it ran
    before ``_send_event`` existed as a shared boundary, and
    ``_replay`` never ran it at all. A project pause or a correction
    that commits AFTER that pre-check (in the gap before the bytes
    reach the transport, or on a wholly separate reconnect replaying
    an already-durable ``pending``/``published`` row) used to reach
    the wire regardless.

    The fix re-evaluates ``admit_continuation`` inside
    ``_send_event``'s own transaction -- the ONE place a fresh
    ``publish`` and a reconnect ``_replay`` both funnel through --
    on the durable row's own project/cell/session identity, so both
    paths are gated identically and a refusal can never roll back the
    admission's own stale/held writes.
    """

    async def test_reconnect_replay_after_pause_sends_no_bytes_for_pending_and_published_work_ready(  # noqa: E501
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        seat(bindings)
        seed_active_cell(database)
        seed_admitted_issue(database)
        published_wake = commit_stamped_work_ready(database, turn_key="turn-1")
        pending_wake = commit_stamped_work_ready(database, turn_key="turn-2")
        seed_channel_event(
            database,
            event_id="event-published",
            kind="HERMES_WORK_READY",
            packet_id=published_wake.wake_id,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        seed_channel_event(
            database,
            event_id="event-pending",
            kind="HERMES_WORK_READY",
            packet_id=pending_wake.wake_id,
            session_id=SESSION,
            state="pending",
            stamp=NOW + timedelta(seconds=1),
        )
        seed_pause(database)

        sidecar = await registered_sidecar(hub, capabilities)

        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(sidecar.reader.readline(), timeout=0.3)

        published_row = database.execute(
            "SELECT state FROM channel_events WHERE event_id = ?",
            ("event-published",),
        ).fetchone()
        assert str(published_row["state"]) == "published"
        pending_row = database.execute(
            "SELECT state FROM channel_events WHERE event_id = ?",
            ("event-pending",),
        ).fetchone()
        assert str(pending_row["state"]) == "pending"

        for wake in (published_wake, pending_wake):
            wake_row = database.execute(
                "SELECT state FROM lead_terminal_wakes WHERE wake_id = ?",
                (wake.wake_id,),
            ).fetchone()
            assert str(wake_row["state"]) == "pending"
            held = database.scalar(
                "SELECT COUNT(*) FROM events WHERE event_type = "
                "'continuation.held_paused' AND aggregate_id = ?",
                (wake.wake_id,),
            )
            assert int(held) == 1

        for event_id in ("event-published", "event-pending"):
            refused = database.scalar(
                "SELECT COUNT(*) FROM events WHERE event_type = "
                "'channel.send_refused' AND aggregate_id = ?",
                (event_id,),
            )
            assert int(refused) == 1

        await sidecar.close()

    async def test_reconnect_replay_after_correction_supersedes_the_stale_event(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        seat(bindings)
        seed_active_cell(database)
        seed_admitted_issue(database)
        wake = commit_stamped_work_ready(database, turn_key="turn-1")
        seed_channel_event(
            database,
            event_id="event-1",
            kind="HERMES_WORK_READY",
            packet_id=wake.wake_id,
            session_id=SESSION,
            state="published",
            stamp=NOW,
        )
        seed_pending_correction(database, correction_id=CORRECTION_ID)

        sidecar = await registered_sidecar(hub, capabilities)

        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(sidecar.reader.readline(), timeout=0.3)

        wake_row = database.execute(
            "SELECT state FROM lead_terminal_wakes WHERE wake_id = ?",
            (wake.wake_id,),
        ).fetchone()
        assert str(wake_row["state"]) == "superseded"
        event_row = database.execute(
            "SELECT state FROM channel_events WHERE event_id = ?",
            ("event-1",),
        ).fetchone()
        assert str(event_row["state"]) == "superseded"
        stale = database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = "
            "'continuation.stale_superseded' AND aggregate_id = ?",
            (wake.wake_id,),
        )
        assert int(stale) == 1
        refused = database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = "
            "'channel.send_refused' AND aggregate_id = ?",
            ("event-1",),
        )
        assert int(refused) == 1

        await sidecar.close()

    async def test_pause_committing_between_publish_admission_and_enqueue_sends_nothing(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        seat(bindings)
        seed_active_cell(database)
        seed_admitted_issue(database)
        wake = commit_stamped_work_ready(database, turn_key="turn-1")
        sidecar = await registered_sidecar(hub, capabilities)

        # The seam: land a pause exactly in the gap ``publish`` itself
        # cannot see -- after its own pre-check transaction committed
        # (nothing paused yet), before ``_send_event`` opens the
        # authoritative one.
        hub._before_send = lambda event_id: seed_pause(database)

        status = await hub.publish(
            kind="HERMES_WORK_READY",
            packet_id=wake.wake_id,
            cell_id="cell-demo",
            session_id=SESSION,
        )

        # ``_send_event`` returned False -- ``publish`` reports the
        # same "durable, nothing sent yet" status an ordinary
        # disconnected-channel send would.
        assert status == "pending"
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(sidecar.reader.readline(), timeout=0.3)
        row = database.execute(
            "SELECT state FROM channel_events WHERE packet_id = ?",
            (wake.wake_id,),
        ).fetchone()
        assert str(row["state"]) == "pending"
        wake_row = database.execute(
            "SELECT state FROM lead_terminal_wakes WHERE wake_id = ?",
            (wake.wake_id,),
        ).fetchone()
        assert str(wake_row["state"]) == "pending"

        with database.transaction() as connection:
            connection.execute(
                "DELETE FROM project_pauses WHERE project_key = 'demo'"
            )
        hub._before_send = None

        status = await hub.publish(
            kind="HERMES_WORK_READY",
            packet_id=wake.wake_id,
            cell_id="cell-demo",
            session_id=SESSION,
        )
        event = await sidecar.receive()

        assert status == "published"
        assert event["packet_id"] == wake.wake_id
        row = database.execute(
            "SELECT state FROM channel_events WHERE packet_id = ?",
            (wake.wake_id,),
        ).fetchone()
        assert str(row["state"]) == "published"

        await sidecar.close()

    async def test_correction_committing_between_publish_admission_and_enqueue_supersedes(  # noqa: E501
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        seat(bindings)
        seed_active_cell(database)
        seed_admitted_issue(database)
        wake = commit_stamped_work_ready(database, turn_key="turn-1")
        sidecar = await registered_sidecar(hub, capabilities)

        hub._before_send = lambda event_id: seed_pending_correction(
            database, correction_id=CORRECTION_ID
        )

        status = await hub.publish(
            kind="HERMES_WORK_READY",
            packet_id=wake.wake_id,
            cell_id="cell-demo",
            session_id=SESSION,
        )

        assert status == "pending"
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(sidecar.reader.readline(), timeout=0.3)
        wake_row = database.execute(
            "SELECT state FROM lead_terminal_wakes WHERE wake_id = ?",
            (wake.wake_id,),
        ).fetchone()
        assert str(wake_row["state"]) == "superseded"
        event_row = database.execute(
            "SELECT state FROM channel_events WHERE packet_id = ?",
            (wake.wake_id,),
        ).fetchone()
        assert str(event_row["state"]) == "superseded"

        await sidecar.close()

    async def test_correction_ready_is_always_delivered_under_pause(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        seat(bindings)
        seed_active_cell(database)
        seed_packets(database)
        seed_pause(database)
        sidecar = await registered_sidecar(hub, capabilities)

        status = await hub.publish(
            kind="HERMES_CORRECTION_READY",
            packet_id=CORRECTION_ID,
            cell_id="cell-demo",
            session_id=SESSION,
        )
        event = await sidecar.receive()

        assert status == "published"
        assert event["kind"] == "HERMES_CORRECTION_READY"
        assert event["packet_id"] == CORRECTION_ID
        row = database.execute(
            "SELECT state FROM channel_events WHERE packet_id = ?",
            (CORRECTION_ID,),
        ).fetchone()
        assert str(row["state"]) == "published"

        await sidecar.close()

    async def test_resume_delivers_a_held_work_ready(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        seat(bindings)
        seed_active_cell(database)
        seed_admitted_issue(database)
        wake = commit_stamped_work_ready(database, turn_key="turn-1")
        seed_channel_event(
            database,
            event_id="event-1",
            kind="HERMES_WORK_READY",
            packet_id=wake.wake_id,
            session_id=SESSION,
            state="pending",
            stamp=NOW,
        )
        seed_pause(database)

        first = await registered_sidecar(hub, capabilities)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(first.reader.readline(), timeout=0.3)
        row = database.execute(
            "SELECT state FROM channel_events WHERE event_id = ?",
            ("event-1",),
        ).fetchone()
        assert str(row["state"]) == "pending"

        with database.transaction() as connection:
            connection.execute(
                "DELETE FROM project_pauses WHERE project_key = 'demo'"
            )

        second = await registered_sidecar(hub, capabilities)
        await first.expect_closed()
        event = await second.receive()

        assert event["event_id"] == "event-1"
        assert event["packet_id"] == wake.wake_id
        row = database.execute(
            "SELECT state FROM channel_events WHERE event_id = ?",
            ("event-1",),
        ).fetchone()
        assert str(row["state"]) == "published"

        await second.close()

    async def test_channel_ack_of_a_native_input_receipt_does_not_lift_the_fence(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        """Correction 86cf9b6c C05, channel-ack shape: the dedicated
        channel's own ack of a ``lead_input.received`` delivery
        (``ChannelHub._acknowledge_in_transaction``'s ``kind !=
        'lead_input.received'`` guard) is a read receipt, not a
        reconciliation -- the operation stays ``published`` and the
        seat's current-stamped ``WORK_READY`` continuation is still
        HELD by ``publish``'s own admission. Only
        ``ControlOperations.acknowledge`` lifts the fence."""

        seat(bindings)
        seed_active_cell(database)
        seed_admitted_issue(database)
        events = EventStore(database)
        receipt = record_prompt_submitted(
            database,
            session_id=SESSION,
            prompt="stop; use a different approach",
            events=events,
        )
        assert receipt.kind == "human"
        assert receipt.operation_id is not None

        sidecar = await registered_sidecar(hub, capabilities)

        status = await hub.publish(
            kind="HERMES_CONTROL_READY",
            packet_id=receipt.operation_id,
            cell_id="cell-demo",
            session_id=SESSION,
        )
        event = await sidecar.receive()

        assert status == "published"
        assert event["op"] == "event"
        assert event["kind"] == "HERMES_CONTROL_READY"
        assert event["packet_id"] == receipt.operation_id

        await sidecar.send(
            {
                "op": "ack",
                "event_id": event["event_id"],
                "packet_id": receipt.operation_id,
                "session_id": SESSION,
            }
        )
        reply = await sidecar.receive()
        assert reply == {"op": "ack_ok", "event_id": event["event_id"]}
        event_row = database.execute(
            "SELECT state FROM channel_events WHERE event_id = ?",
            (event["event_id"],),
        ).fetchone()
        assert str(event_row["state"]) == "acked"

        op_row = database.execute(
            "SELECT state FROM control_operations WHERE operation_id = ?",
            (receipt.operation_id,),
        ).fetchone()
        assert str(op_row["state"]) == "published"
        with database.transaction() as connection:
            assert receipt.operation_id in unreconciled_inputs(connection, SESSION)

        # Recorded AFTER the receipt so its stamp genuinely folds in
        # the still-unreconciled human input -- fenced, not merely
        # stale.
        wake = commit_stamped_work_ready(database, turn_key="turn-1")
        held_status = await hub.publish(
            kind="HERMES_WORK_READY",
            packet_id=wake.wake_id,
            cell_id="cell-demo",
            session_id=SESSION,
        )
        assert held_status == "held"
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(sidecar.reader.readline(), timeout=0.3)
        assert (
            database.scalar(
                "SELECT COUNT(*) FROM channel_events WHERE packet_id = ?",
                (wake.wake_id,),
            )
            == 0
        )

        control = ControlOperations(database, events=events)
        assert control.acknowledge(receipt.operation_id, session_id=SESSION) is True
        op_row_after = database.execute(
            "SELECT state FROM control_operations WHERE operation_id = ?",
            (receipt.operation_id,),
        ).fetchone()
        assert str(op_row_after["state"]) == "acknowledged"

        status2 = await hub.publish(
            kind="HERMES_WORK_READY",
            packet_id=wake.wake_id,
            cell_id="cell-demo",
            session_id=SESSION,
        )
        event2 = await sidecar.receive()
        assert status2 == "published"
        assert event2["packet_id"] == wake.wake_id

        await sidecar.close()

    async def test_assignment_sends_while_native_input_is_fenced(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        """Sol's diagnostic, inverted for the corrected contract
        (correction 393f72d5 C05-A): a fully bound PUBLISHED assignment
        is ordinary continuation too. Once the seat's own pane records
        a human correction, the assignment sends no bytes at all --
        neither a fresh ``publish`` with a registered writer, nor a
        reconnect ``_replay`` of an already-durable pending assignment
        event -- until the lead reconciles the input; only then does
        it reach the wire."""

        seat(bindings)
        seed_active_cell(database)
        seed_assignment(database, assignment_id=ASSIGNMENT_ID, issue_id="ENG-9")
        # A second packet, already durably enqueued as 'pending' BEFORE
        # the human spoke -- the reconnect race a registration's own
        # ``_replay`` must catch too, not just a fresh ``publish``.
        replay_assignment_id = "d" * 32
        seed_assignment(
            database, assignment_id=replay_assignment_id, issue_id="ENG-10"
        )
        seed_channel_event(
            database,
            event_id="event-preexisting-pending",
            kind="HERMES_ASSIGNMENT_READY",
            packet_id=replay_assignment_id,
            session_id=SESSION,
            state="pending",
            stamp=NOW,
        )

        events = EventStore(database)
        receipt = record_prompt_submitted(
            database,
            session_id=SESSION,
            prompt="Stop. Do not execute that assignment.",
            events=events,
        )
        assert receipt.kind == "human"
        assert receipt.operation_id is not None
        with database.transaction() as connection:
            assert receipt.operation_id in unreconciled_inputs(connection, SESSION)

        # Registration itself runs ``_replay`` -- the pre-existing
        # pending event is fenced too: zero bytes, and the row stays
        # 'pending' (held, never superseded).
        sidecar = await registered_sidecar(hub, capabilities)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(sidecar.reader.readline(), timeout=0.3)
        pending_row = database.execute(
            "SELECT state FROM channel_events WHERE event_id = ?",
            ("event-preexisting-pending",),
        ).fetchone()
        assert str(pending_row["state"]) == "pending"
        assert (
            database.scalar(
                "SELECT COUNT(*) FROM events WHERE event_type = "
                "'continuation.held_unreconciled' AND aggregate_id = ?",
                (replay_assignment_id,),
            )
            == 1
        )

        # A fresh ``publish`` with the same registered writer live is
        # held too -- no channel_events row is even minted.
        status = await hub.publish(
            kind="HERMES_ASSIGNMENT_READY",
            packet_id=ASSIGNMENT_ID,
            cell_id="cell-demo",
            session_id=SESSION,
        )
        assert status == "held"
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(sidecar.reader.readline(), timeout=0.3)
        assert (
            database.scalar(
                "SELECT COUNT(*) FROM channel_events WHERE packet_id = ?",
                (ASSIGNMENT_ID,),
            )
            == 0
        )

        control = ControlOperations(database, events=events)
        assert control.acknowledge(receipt.operation_id, session_id=SESSION) is True

        status2 = await hub.publish(
            kind="HERMES_ASSIGNMENT_READY",
            packet_id=ASSIGNMENT_ID,
            cell_id="cell-demo",
            session_id=SESSION,
        )
        event = await sidecar.receive()
        assert status2 == "published"
        assert event["kind"] == "HERMES_ASSIGNMENT_READY"
        assert event["packet_id"] == ASSIGNMENT_ID
        assert (
            database.scalar(
                "SELECT COUNT(*) FROM channel_events WHERE packet_id = ?",
                (ASSIGNMENT_ID,),
            )
            == 1
        )

        await sidecar.close()

    async def test_channel_ack_of_a_children_completed_op_still_settles_it(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        """The ``kind != 'lead_input.received'`` guard in
        ``ChannelHub._acknowledge_in_transaction`` is kind-specific: an
        ordinary ``children.completed`` receipt's channel ack still
        settles its operation to ``acknowledged``."""

        seat(bindings)
        seed_active_cell(database)
        control = ControlOperations(database, events=EventStore(database))
        op = control.record(
            kind="children.completed",
            project_key="demo",
            cell_id="cell-demo",
            session_id=SESSION,
            result={"issue_id": "ENG-9"},
        )
        assert op is not None

        sidecar = await registered_sidecar(hub, capabilities)
        status = await hub.publish(
            kind="HERMES_CONTROL_READY",
            packet_id=op.operation_id,
            cell_id="cell-demo",
            session_id=SESSION,
        )
        event = await sidecar.receive()
        assert status == "published"
        assert event["packet_id"] == op.operation_id

        await sidecar.send(
            {
                "op": "ack",
                "event_id": event["event_id"],
                "packet_id": op.operation_id,
                "session_id": SESSION,
            }
        )
        reply = await sidecar.receive()
        assert reply == {"op": "ack_ok", "event_id": event["event_id"]}

        assert control.get(op.operation_id).state == "acknowledged"

        await sidecar.close()


def _seed_active_channel_registration(
    database: Database,
    *,
    registration_id: str = "reg-9601",
    session_id: str = SESSION,
    cell_id: str = "cell-demo",
    connected_at: datetime | None = None,
) -> None:
    """A durable ``channel_registrations`` row healthy enough for
    ``LeadIntakePoll._acquire``'s own hard channel-health precondition
    (INFRA-278) -- the fallback poll refuses to even RUN admission
    without one, exactly like the dedicated channel's own claim."""

    stamp = (connected_at or NOW).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO channel_registrations("
            "registration_id, project_key, cell_id, session_id, "
            "profile_alias, generation, state, connected_at, closed_at, "
            "close_reason) VALUES (?, 'demo', ?, ?, 'max-b', 1, 'active', "
            "?, NULL, NULL)",
            (registration_id, cell_id, session_id, stamp),
        )


@pytest.mark.asyncio
class TestInfra327HeldAndSupersededReplayShapes:
    """Sol correction 86cf9b6c C02 diagnostic (the
    ``test_already_superseded_wake_replays`` shape): a continuation
    ALREADY known stale or held by the time a sidecar reconnects and
    triggers ``ChannelHub._replay`` must never resurrect it -- zero
    transport writes, the durable ``channel_events`` row converges on
    ``superseded``, and a ``channel.send_refused`` breadcrumb is
    journaled naming the outcome. Repeated for every continuation shape
    admission gates (a ``HERMES_WORK_READY`` wake, a ``children.
    completed`` receipt, a ``children.refill`` receipt, and a wake
    superseded entirely OUTSIDE the hub -- through the Stop-hook
    fallback poll -- surviving a full restart), plus the two positive
    controls: a genuinely HELD (paused) current packet still delivers
    once the pause lifts (``test_resume_delivers_a_held_work_ready``
    above), and ``HERMES_CORRECTION_READY`` always delivers, pause or
    no pause (``test_correction_ready_is_always_delivered_under_pause``
    above).
    """

    async def test_a_pending_wake_superseded_by_cancellation_then_replayed_sends_nothing(  # noqa: E501
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        seed_active_cell(database)
        seed_admitted_issue(database, state="queued")
        wake = commit_stamped_work_ready(database, turn_key="turn-1")

        # Published with no live writer connected yet: durable, pending.
        status = await hub.publish(
            kind="HERMES_WORK_READY",
            packet_id=wake.wake_id,
            cell_id="cell-demo",
            session_id=SESSION,
        )
        assert status == "pending"
        row = database.execute(
            "SELECT state FROM channel_events WHERE packet_id = ?",
            (wake.wake_id,),
        ).fetchone()
        assert str(row["state"]) == "pending"

        # The issue is cancelled: the wake is no longer continuable.
        with database.transaction() as connection:
            connection.execute(
                "UPDATE admitted_issues SET state = 'cancelled' "
                "WHERE issue_id = 'ENG-9'"
            )

        # A second publish's own admission PRE-CHECK supersedes the wake
        # -- but the EARLIER pending ``channel_events`` row from above is
        # untouched by this pre-check (only ``_send_event`` converges
        # it); this is exactly the durable-but-stale race a reconnect
        # ``_replay`` must catch.
        status2 = await hub.publish(
            kind="HERMES_WORK_READY",
            packet_id=wake.wake_id,
            cell_id="cell-demo",
            session_id=SESSION,
        )
        assert status2 == "superseded"
        wake_row = database.execute(
            "SELECT state FROM lead_terminal_wakes WHERE wake_id = ?",
            (wake.wake_id,),
        ).fetchone()
        assert str(wake_row["state"]) == "superseded"
        still_pending_row = database.execute(
            "SELECT state FROM channel_events WHERE packet_id = ?",
            (wake.wake_id,),
        ).fetchone()
        assert str(still_pending_row["state"]) == "pending"

        # A sidecar connects: registration's own ``_replay`` re-runs
        # admission on the durable row and finds the wake ALREADY
        # terminal -- zero bytes, the row converges to superseded, and a
        # breadcrumb is journaled.
        seat(bindings)
        sidecar = await registered_sidecar(hub, capabilities)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(sidecar.reader.readline(), timeout=0.3)
        event_row = database.execute(
            "SELECT event_id, state FROM channel_events WHERE packet_id = ?",
            (wake.wake_id,),
        ).fetchone()
        assert str(event_row["state"]) == "superseded"
        breadcrumb = database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = "
            "'channel.send_refused' AND aggregate_id = ?",
            (str(event_row["event_id"]),),
        )
        assert int(breadcrumb) == 1
        await sidecar.close()

    async def test_a_children_completed_op_superseded_then_replayed_sends_nothing(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        """The receipt is ALREADY stale the moment it is recorded (an
        earlier admission pass -- the daemon's own repair tick, or a
        prior ``publish`` -- would have superseded it on sight); a
        ``channel_events`` row queued for it durably BEFORE that
        happens (a genuine race) is exactly what a reconnect
        ``_replay`` must catch: zero bytes, converged to superseded,
        with the coalesced summary recorded under the current revision
        (INFRA-340: ``refreshed_from`` is now the LIST of every stale
        receipt this refresh superseded, here just the one)."""

        seed_active_cell(database)
        control = ControlOperations(database, events=EventStore(database))
        op = control.record(
            kind="children.completed",
            project_key="demo",
            cell_id="cell-demo",
            session_id=SESSION,
            result={"replay_count": 1, "intent_revision": "stale" * 8},
        )
        assert op is not None
        seed_channel_event(
            database,
            event_id="event-children-completed-stale",
            kind="HERMES_CONTROL_READY",
            packet_id=op.operation_id,
            session_id=SESSION,
            state="pending",
            stamp=NOW,
        )

        seat(bindings)
        sidecar = await registered_sidecar(hub, capabilities)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(sidecar.reader.readline(), timeout=0.3)

        assert control.get(op.operation_id).state == "superseded"
        refreshed_row = database.execute(
            "SELECT state, result_json FROM control_operations "
            "WHERE kind = 'children.completed' AND operation_id != ?",
            (op.operation_id,),
        ).fetchone()
        assert refreshed_row is not None
        assert str(refreshed_row["state"]) == "published"
        refreshed_result = json.loads(str(refreshed_row["result_json"]))
        assert refreshed_result["refreshed_from"] == [op.operation_id]

        event_row = database.execute(
            "SELECT state FROM channel_events WHERE event_id = ?",
            ("event-children-completed-stale",),
        ).fetchone()
        assert str(event_row["state"]) == "superseded"
        breadcrumb = database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = "
            "'channel.send_refused' AND aggregate_id = ?",
            ("event-children-completed-stale",),
        )
        assert int(breadcrumb) == 1
        await sidecar.close()

    async def test_a_children_refill_op_superseded_then_replayed_sends_nothing(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        """INFRA-340: the refresh always mints the ONE coalesced
        ``children.completed`` SUMMARY shape, regardless of whether the
        stale receipt it superseded was itself a ``children.completed``
        or a ``children.refill`` -- so the re-mint here is found under
        ``children.completed``, not a second ``children.refill`` row."""

        seed_active_cell(database)
        control = ControlOperations(database, events=EventStore(database))
        op = control.record(
            kind="children.refill",
            project_key="demo",
            cell_id="cell-demo",
            session_id=SESSION,
            result={"outstanding": 1, "intent_revision": "stale" * 8},
        )
        assert op is not None
        seed_channel_event(
            database,
            event_id="event-children-refill-stale",
            kind="HERMES_CONTROL_READY",
            packet_id=op.operation_id,
            session_id=SESSION,
            state="pending",
            stamp=NOW,
        )

        seat(bindings)
        sidecar = await registered_sidecar(hub, capabilities)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(sidecar.reader.readline(), timeout=0.3)

        assert control.get(op.operation_id).state == "superseded"
        refreshed_row = database.execute(
            "SELECT state, result_json FROM control_operations "
            "WHERE kind = 'children.completed' AND operation_id != ?",
            (op.operation_id,),
        ).fetchone()
        assert refreshed_row is not None
        assert str(refreshed_row["state"]) == "published"
        refreshed_result = json.loads(str(refreshed_row["result_json"]))
        assert refreshed_result["refreshed_from"] == [op.operation_id]

        event_row = database.execute(
            "SELECT state FROM channel_events WHERE event_id = ?",
            ("event-children-refill-stale",),
        ).fetchone()
        assert str(event_row["state"]) == "superseded"
        breadcrumb = database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = "
            "'channel.send_refused' AND aggregate_id = ?",
            ("event-children-refill-stale",),
        )
        assert int(breadcrumb) == 1
        await sidecar.close()

    async def test_a_wake_superseded_by_the_fallback_poll_survives_a_restart_then_replays_nothing(  # noqa: E501
        self, tmp_path: Path
    ) -> None:
        """The SAME terminal fact, reached through a wholly DIFFERENT
        boundary: the Stop-hook fallback poll (``LeadIntakePoll.
        next_offer``), never ``ChannelHub``, supersedes the wake. A
        full restart (a fresh ``Database.open`` on the same file)
        later, a channel event seeded for it (a genuine race -- queued
        before the poll ran) still replays to nothing: the terminal
        fact survived the restart intact."""

        db_path = tmp_path / "state.db"
        database = Database.open(db_path)
        try:
            seed_active_cell(database)
            seed_admitted_issue(database, state="queued")
            _seed_active_channel_registration(database)
            wake = commit_stamped_work_ready(database, turn_key="turn-1")
            with database.transaction() as connection:
                connection.execute(
                    "UPDATE admitted_issues SET state = 'cancelled' "
                    "WHERE issue_id = 'ENG-9'"
                )
            poll = LeadIntakePoll(database=database, now=lambda: NOW)
            # Nothing else is offerable for this seat: the only
            # candidate is the now-stale wake, superseded in-line.
            assert poll.next_offer(SESSION) is None
            wake_row = database.execute(
                "SELECT state FROM lead_terminal_wakes WHERE wake_id = ?",
                (wake.wake_id,),
            ).fetchone()
            assert str(wake_row["state"]) == "superseded"

            seed_channel_event(
                database,
                event_id="event-fallback-superseded",
                kind="HERMES_WORK_READY",
                packet_id=wake.wake_id,
                session_id=SESSION,
                state="pending",
                stamp=NOW,
            )
        finally:
            database.close()

        # Restart.
        database = Database.open(db_path)
        try:
            bindings = CmuxSurfaceBindings(
                database=database, events=EventStore(database)
            )
            capabilities = ChannelCapabilities(
                database=database, state_dir=tmp_path / "channel-caps"
            )
            seat(bindings)
            with tempfile.TemporaryDirectory() as short:
                restart_socket_path = Path(short) / "hub.sock"
                hub = hub_for(database, bindings, capabilities, restart_socket_path)
                await hub.start()
                try:
                    sidecar = await registered_sidecar(hub, capabilities)
                    with pytest.raises(asyncio.TimeoutError):
                        await asyncio.wait_for(
                            sidecar.reader.readline(), timeout=0.3
                        )
                    event_row = database.execute(
                        "SELECT state FROM channel_events WHERE event_id = ?",
                        ("event-fallback-superseded",),
                    ).fetchone()
                    assert str(event_row["state"]) == "superseded"
                    breadcrumb = database.scalar(
                        "SELECT COUNT(*) FROM events WHERE event_type = "
                        "'channel.send_refused' AND aggregate_id = ?",
                        ("event-fallback-superseded",),
                    )
                    assert int(breadcrumb) == 1
                    await sidecar.close()
                finally:
                    await hub.stop()
        finally:
            database.close()


@pytest.mark.asyncio
async def test_a_committed_wake_with_a_numeric_leading_team_key_reaches_the_channel(
    database: Database,
    bindings: CmuxSurfaceBindings,
    capabilities: ChannelCapabilities,
    hub: ChannelHub,
) -> None:
    """INFRA-346: the installed ``1ALL`` team's numeric-leading key must
    survive the sidecar's wire-envelope grammar (``_WIRE_ISSUE_ID``) the
    same way a letter-leading key does, through the real commit-to-notify
    path -- not just manifest serialization."""

    from uuid import UUID

    from hermes_orchestrator.channel_hub import ChannelPacketRouter
    from hermes_orchestrator.lead_wakes import LeadTerminalWakes, TerminalWakeInput

    seat(bindings)
    wakes = LeadTerminalWakes(database=database, events=EventStore(database))
    ChannelPacketRouter(hub).attach(wakes)
    sidecar = await registered_sidecar(hub, capabilities)

    wakes.commit(
        TerminalWakeInput(
            project_key="demo",
            issue_id="1ALL-3275",
            cell_id="cell-demo",
            session_id=UUID(SESSION),
            profile_alias="max-b",
            turn_key="turn-numeric-team-key",
            kind="completed",
            reason="turn completed",
        )
    )
    event = await sidecar.receive()

    assert event["op"] == "event"
    assert event["kind"] == "HERMES_WORK_READY"
    assert event["session_id"] == SESSION
    assert event["issue_id"] == "1ALL-3275"
    await sidecar.close()


# ---------------------------------------------------------------------
# INFRA-348 packet 2 (Sol correction e9e57fda): the refreshed
# coordinator brief must travel through the EXISTING normal channel,
# and focused, disposable coverage must prove actual receipt/ACK --
# never merely ``LeadIntakePoll.next_offer`` (an offer, by
# ``lead_intake.py``'s own contract, marks nothing delivered; only a
# later explicit acknowledgement records delivery). That poll-based
# assertion is kept in ``tests/test_assignment_supersede.py`` as
# fallback-only coverage; the tests below are the real
# ChannelHub publish -> receive -> ACK path for the coordinator
# successor.
# ---------------------------------------------------------------------

COORDINATOR_ISSUE_ID = "ENG-9"
COORDINATOR_PACKAGE_HASH = "f" * 64


def seed_full_identity_acknowledged_assignment(
    database: Database,
    *,
    assignment_id: str = ASSIGNMENT_ID,
    issue_id: str = COORDINATOR_ISSUE_ID,
    session_id: str = SESSION,
    package_hash: str = COORDINATOR_PACKAGE_HASH,
) -> None:
    """The full INFRA-297 identity re-proof shape
    ``supersede_with_corrected_instruction`` requires for an
    ACKNOWLEDGED (running) predecessor -- an active worker binding, a
    resolved package snapshot, an active development work claim, and
    an un-reclaimed 'fable' worktree lease, all bound to the exact same
    cell/session/issue -- plus the ``lead_assignments`` row itself
    already ``acknowledged`` (the shape a delegated coordinator refresh
    targets).

    Also seeds the active ``profile_leases`` row the real ACK path's
    own canonical activation (``cells.activate_admitted_issue_in``)
    requires on its ``project_cells`` CAS -- this identity table is
    outside ``assignment_supersede.py``'s own re-proof, but the real
    channel ACK this module exercises still consumes it, since the
    successor carries a worktree lease, package, and seat generation
    and is therefore ACK'd through the same composed-target activation
    an ordinary dispatch is."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO profile_leases("
            "profile_alias, project_key, state, acquired_at) "
            "VALUES ('max-b', 'demo', 'active', ?)",
            (NOW.isoformat(),),
        )
        connection.execute(
            "INSERT INTO worker_bindings("
            "binding_id, cell_id, generation, session_id, "
            "profile_alias, state, bound_at) VALUES "
            "('wb-cell-demo-1', 'cell-demo', 1, ?, 'max-b', 'active', ?)",
            (session_id, NOW.isoformat()),
        )
        connection.execute(
            "INSERT INTO role_package_snapshots("
            "content_hash, package_id, role, canonical_json, created_at) "
            "VALUES (?, 'project-implementer-v1', 'implementer', '{}', ?)",
            (package_hash, NOW.isoformat()),
        )
        connection.execute(
            "INSERT INTO seat_package_bindings("
            "seat_id, generation, content_hash, bound_at) "
            "VALUES ('cell-demo', 1, ?, ?)",
            (package_hash, NOW.isoformat()),
        )
        connection.execute(
            "INSERT INTO work_claims("
            "claim_id, project_key, issue_id, cell_id, role, child_lane, "
            "state, opened_at, closed_at, closed_reason, updated_at) "
            "VALUES ('claim-1', 'demo', ?, 'cell-demo', 'development', "
            "'', 'active', ?, NULL, NULL, ?)",
            (issue_id, NOW.isoformat(), NOW.isoformat()),
        )
        connection.execute(
            "INSERT INTO worktree_leases("
            "lease_id, project_key, issue_id, repo_path, path, branch, "
            "remote, state, writer_role, cleanup_owner, acquired_at, "
            "updated_at) VALUES ('lease-1', 'demo', ?, '/repo', "
            "'/repo/wt', 'feature/x', 'origin', 'active', 'fable', NULL, "
            "?, ?)",
            (issue_id, NOW.isoformat(), NOW.isoformat()),
        )
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, "
            "cell_id, session_id, profile_alias, instruction_id, "
            "queue_transition, state, created_at, updated_at, "
            "acknowledged_at, seat_generation, package_hash, "
            "work_claim_id, worktree_lease_id) VALUES "
            "(?, 1, 'demo', ?, 'cell-demo', ?, 'max-b', 'chat-brief', "
            "'queued->in_development', 'acknowledged', ?, ?, ?, 1, ?, "
            "'claim-1', 'lease-1')",
            (
                assignment_id,
                issue_id,
                session_id,
                NOW.isoformat(),
                NOW.isoformat(),
                NOW.isoformat(),
                package_hash,
            ),
        )


def seed_graph_binding(
    database: Database,
    *,
    node_id: str = "roadmap:infra-348-channel",
    issue_id: str = COORDINATOR_ISSUE_ID,
    project_key: str = "demo",
    deliverable: str | None = None,
    now: datetime = NOW,
) -> int:
    """One durable graph binding through the SUPPORTED composition --
    ``WorkGraphStore.upsert_node`` plus ``graph_lifecycle.bind_node`` --
    INFRA-348's coordinator authorizing act. Calling this again for the
    SAME ``node_id`` with a changed ``deliverable`` renews the binding
    to a new revision, exactly ``work-graph bind``'s own renewal path.
    Returns the resulting binding's revision (1 on a first bind)."""

    from hermes_orchestrator.graph_lifecycle import bind_node
    from hermes_orchestrator.project_work_graph import WorkGraphStore

    if (
        database.execute(
            "SELECT 1 FROM admitted_issues WHERE issue_id=? AND project_key=?",
            (issue_id, project_key),
        ).fetchone()
        is None
    ):
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO admitted_issues("
                "issue_id, project_key, priority, state, admitted_at, "
                "updated_at) VALUES (?, ?, 1, 'in_development', ?, ?)",
                (issue_id, project_key, now.isoformat(), now.isoformat()),
            )
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: now)
    existing = database.execute(
        "SELECT revision FROM work_node_bindings WHERE node_id=?", (node_id,)
    ).fetchone()
    expected_revision = 0 if existing is None else int(existing["revision"])
    store.upsert_node(
        node_id=node_id,
        project_key=project_key,
        title="coordinator brief node",
        issue_id=issue_id,
        deliverable=deliverable,
        state="running",
    )
    binding = bind_node(
        database,
        node_id=node_id,
        execution_node=f"issue:{issue_id}",
        completion={"kind": "manual"},
        expected_revision=expected_revision,
        now=now,
    )
    return int(binding["revision"])


@pytest.mark.asyncio
class TestSupersedeCoordinatorChannelDelivery:
    """INFRA-348 packet 2: the delegated coordinator's refreshed brief,
    published by ``supersede_with_corrected_instruction`` with a
    ``graph_binding_revision`` origin, exercised through the SAME
    registered-session ChannelHub publish/receive/ACK composition
    ``TestAssignmentEvents`` already proves for the ordinary origins."""

    async def test_registered_session_receives_and_acks_the_coordinator_successor(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        seat(bindings)
        seed_active_cell(database)
        seed_full_identity_acknowledged_assignment(database)
        revision = seed_graph_binding(database)
        events_store = EventStore(database)
        assignments = LeadAssignments(database, events=events_store)

        outcome = supersede_with_corrected_instruction(
            database,
            events=events_store,
            assignments=assignments,
            assignment_id=ASSIGNMENT_ID,
            session_id=SESSION,
            instruction="renewed coordinator brief",
            reason="graph binding renewed",
            graph_binding_revision=revision,
        )
        assert outcome.kind == "superseded"
        successor_id = outcome.successor_assignment_id
        assert successor_id is not None

        sidecar = await registered_sidecar(hub, capabilities)
        published = await hub.publish_pending()

        assert published == (f"HERMES_ASSIGNMENT_READY {successor_id}",)
        event = await sidecar.receive()
        assert event["op"] == "event"
        assert event["kind"] == "HERMES_ASSIGNMENT_READY"
        assert event["packet_id"] == successor_id
        assert event["session_id"] == SESSION

        # The superseded predecessor is never published through this
        # channel -- it never even gains a channel_events row.
        predecessor_event = database.execute(
            "SELECT 1 FROM channel_events WHERE packet_id = ?",
            (ASSIGNMENT_ID,),
        ).fetchone()
        assert predecessor_event is None

        await sidecar.send(
            {
                "op": "ack",
                "event_id": event["event_id"],
                "packet_id": successor_id,
                "session_id": SESSION,
            }
        )
        reply = await sidecar.receive()
        assert reply == {"op": "ack_ok", "event_id": event["event_id"]}

        successor_row = database.execute(
            "SELECT state, acknowledged_at FROM lead_assignments "
            "WHERE assignment_id = ?",
            (successor_id,),
        ).fetchone()
        assert str(successor_row["state"]) == "acknowledged"
        assert successor_row["acknowledged_at"] is not None
        predecessor_row = database.execute(
            "SELECT state FROM lead_assignments WHERE assignment_id = ?",
            (ASSIGNMENT_ID,),
        ).fetchone()
        assert str(predecessor_row["state"]) == "superseded"

        await sidecar.close()

    async def test_repeated_identical_refresh_creates_no_new_channel_event(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        hub: ChannelHub,
    ) -> None:
        """A repeated call naming the ORIGINAL assignment id with the
        identical revision and brief is the durable, zero-write
        ``already_superseded`` no-op -- it must never mint a second
        successor or a second channel event."""

        seat(bindings)
        seed_active_cell(database)
        seed_full_identity_acknowledged_assignment(database)
        revision = seed_graph_binding(database)
        events_store = EventStore(database)
        assignments = LeadAssignments(database, events=events_store)

        first = supersede_with_corrected_instruction(
            database,
            events=events_store,
            assignments=assignments,
            assignment_id=ASSIGNMENT_ID,
            session_id=SESSION,
            instruction="renewed coordinator brief",
            reason="graph binding renewed",
            graph_binding_revision=revision,
        )
        sidecar = await registered_sidecar(hub, capabilities)
        await hub.publish_pending()
        event = await sidecar.receive()
        assert event["packet_id"] == first.successor_assignment_id
        channel_events_before = database.scalar("SELECT COUNT(*) FROM channel_events")

        second = supersede_with_corrected_instruction(
            database,
            events=events_store,
            assignments=assignments,
            assignment_id=ASSIGNMENT_ID,
            session_id=SESSION,
            instruction="renewed coordinator brief",
            reason="graph binding renewed",
            graph_binding_revision=revision,
        )

        assert second.kind == "already_superseded"
        assert second.successor_assignment_id == first.successor_assignment_id
        published_again = await hub.publish_pending()
        assert published_again == ()
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(sidecar.reader.readline(), timeout=0.3)
        assert (
            database.scalar("SELECT COUNT(*) FROM channel_events")
            == channel_events_before
        )
        await sidecar.close()

    async def test_reconnect_never_redelivers_the_predecessor_and_lost_ack_replay_is_idempotent(  # noqa: E501
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """Reconnecting after the successor is acknowledged replays
        nothing -- the superseded predecessor was never published at
        all, and the already-acked successor is settled, not
        redelivered. A lost-ACK replay (the sidecar's own ack retried)
        is refused, not double-applied -- exactly-once effective."""

        seat(bindings)
        seed_active_cell(database)
        seed_full_identity_acknowledged_assignment(database)
        revision = seed_graph_binding(database)
        events_store = EventStore(database)
        assignments = LeadAssignments(database, events=events_store)

        outcome = supersede_with_corrected_instruction(
            database,
            events=events_store,
            assignments=assignments,
            assignment_id=ASSIGNMENT_ID,
            session_id=SESSION,
            instruction="renewed coordinator brief",
            reason="graph binding renewed",
            graph_binding_revision=revision,
        )
        successor_id = outcome.successor_assignment_id
        assert successor_id is not None

        first_hub = hub_for(database, bindings, capabilities, socket_path)
        await first_hub.start()
        try:
            sidecar = await registered_sidecar(first_hub, capabilities)
            await first_hub.publish_pending()
            event = await sidecar.receive()
            assert event["packet_id"] == successor_id

            ack_message = {
                "op": "ack",
                "event_id": event["event_id"],
                "packet_id": successor_id,
                "session_id": SESSION,
            }
            await sidecar.send(ack_message)
            first_reply = await sidecar.receive()
            assert first_reply == {"op": "ack_ok", "event_id": event["event_id"]}

            # A lost-ACK replay (the sidecar retries the identical ack,
            # never having seen the first reply): refused, not
            # double-applied.
            await sidecar.send(ack_message)
            second_reply = await sidecar.receive()
            assert second_reply["op"] == "ack_refused"
            assert second_reply["event_id"] == event["event_id"]

            await sidecar.close()
        finally:
            await first_hub.stop()

        successor_row = database.execute(
            "SELECT state FROM lead_assignments WHERE assignment_id = ?",
            (successor_id,),
        ).fetchone()
        assert str(successor_row["state"]) == "acknowledged"

        second_hub = hub_for(database, bindings, capabilities, socket_path)
        await second_hub.start()
        try:
            reconnected = await registered_sidecar(second_hub, capabilities)
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(reconnected.reader.readline(), timeout=0.3)
            await reconnected.close()
        finally:
            await second_hub.stop()

        # The superseded predecessor was never published through the
        # channel at any point across this reconnect.
        predecessor_event = database.execute(
            "SELECT 1 FROM channel_events WHERE packet_id = ?",
            (ASSIGNMENT_ID,),
        ).fetchone()
        assert predecessor_event is None


# --- INFRA-393 slice 2: HARNESS_PACKET_READY (ClaudeCodeSeatAdapter) -------
#
# ``ClaudeCodeSeatAdapter.deliver`` (claude_seat_adapter.py) inserts its
# own pending ``channel_events`` row directly, in the SAME transaction
# as its ``seat_packets`` row -- persist-before-publish -- using the
# identical ``INSERT OR IGNORE`` plus ``UNIQUE(kind, packet_id,
# session_id)`` dedup this hub's own ``publish`` uses. ``publish_pending``'s
# only remaining job for the kind is the PUSH. The kind is deliberately
# ``HARNESS_PACKET_READY`` -- the operator's corrected system name
# (Harness, not Hermes) -- alongside the four untouched legacy
# ``HERMES_`` kinds above.


def _seat_worker_binding(
    database: Database, *, cell_id: str = "cell-demo", session_id: str = SESSION
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
            "session_id, profile_alias, cmux_surface_uuid, state, bound_at) "
            "VALUES (?, ?, 1, ?, 'max-b', NULL, 'active', ?)",
            (f"worker-{cell_id}", cell_id, session_id, NOW.isoformat()),
        )


def _deliver_seat_packet(
    database: Database, *, dispatch_key: str, cell_id: str = "cell-demo",
    session_id: str = SESSION,
) -> str:
    from hermes_orchestrator.agent_seat_port import SeatPacket, SeatRef
    from hermes_orchestrator.claude_seat_adapter import ClaudeCodeSeatAdapter
    from hermes_orchestrator.events import EventStore

    adapter = ClaudeCodeSeatAdapter(database, EventStore(database), now=lambda: NOW)
    ref = SeatRef(
        runtime="claude-code",
        project_key="demo",
        role="merger",
        seat_id=cell_id,
        generation=1,
        session_id=session_id,
    )
    return adapter.deliver(
        ref,
        SeatPacket(
            packet_type="review",
            subject_ref=ref,
            body="hello",
            dispatch_key=dispatch_key,
            # INFRA-393 C3: the adapter's implicit supersede is scoped
            # to the same packet type AND subject, so every packet this
            # helper delivers is about the same unit of work.
            subject="wake:demo:evt-1",
        ),
    )


@pytest.mark.asyncio
async def test_publish_pending_pushes_a_delivered_seat_packet(
    database: Database,
    bindings: CmuxSurfaceBindings,
    capabilities: ChannelCapabilities,
    hub: ChannelHub,
) -> None:
    seed_active_cell(database)
    seat(bindings)
    _seat_worker_binding(database)
    # The sidecar registers FIRST, before the packet is delivered, so the
    # already-live connection has nothing to replay on registration --
    # this proves ``publish_pending``'s own discovery-and-push code path
    # for the kind, not the separate connect-time replay.
    sidecar = await registered_sidecar(hub, capabilities)
    packet_id = _deliver_seat_packet(database, dispatch_key="a" * 40)

    published = await hub.publish_pending()

    assert published == (f"HARNESS_PACKET_READY {packet_id}",)
    event = await sidecar.receive()
    assert event["op"] == "event"
    assert event["kind"] == "HARNESS_PACKET_READY"
    assert event["packet_id"] == packet_id
    assert event["session_id"] == SESSION
    await sidecar.close()


@pytest.mark.asyncio
async def test_publish_pending_acks_a_seat_packet_channel_ack(
    database: Database,
    bindings: CmuxSurfaceBindings,
    capabilities: ChannelCapabilities,
    hub: ChannelHub,
) -> None:
    seed_active_cell(database)
    seat(bindings)
    _seat_worker_binding(database)
    packet_id = _deliver_seat_packet(database, dispatch_key="b" * 40)
    sidecar = await registered_sidecar(hub, capabilities)
    await hub.publish_pending()
    event = await sidecar.receive()

    await sidecar.send(
        {
            "op": "ack",
            "event_id": event["event_id"],
            "packet_id": packet_id,
            "session_id": SESSION,
        }
    )
    reply = await sidecar.receive()

    assert reply == {"op": "ack_ok", "event_id": event["event_id"]}
    row = database.execute(
        "SELECT state FROM channel_events WHERE event_id = ?",
        (event["event_id"],),
    ).fetchone()
    assert row["state"] == "acked"
    await sidecar.close()


@pytest.mark.asyncio
async def test_publish_pending_supersedes_a_stale_event_for_a_superseded_packet(
    database: Database,
    bindings: CmuxSurfaceBindings,
    capabilities: ChannelCapabilities,
    hub: ChannelHub,
) -> None:
    """A second ``deliver`` for the same seat supersedes the first
    packet's own ``seat_packets`` row directly (INFRA-393 slice 2's
    own supersede), so this repair sweep is defense in depth -- but it
    must still converge a not-yet-acked event for any packet that has
    otherwise moved past 'published' to 'superseded'."""

    seed_active_cell(database)
    seat(bindings)
    _seat_worker_binding(database)
    first_id = _deliver_seat_packet(database, dispatch_key="c" * 40)
    _deliver_seat_packet(database, dispatch_key="d" * 40)

    # The first packet's own channel event was already superseded by
    # ``deliver`` itself; force it back to 'pending' to prove the
    # independent repair sweep converges it too.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE channel_events SET state = 'pending' "
            "WHERE packet_id = ? AND kind = 'HARNESS_PACKET_READY'",
            (first_id,),
        )

    await hub.publish_pending()

    row = database.execute(
        "SELECT state FROM channel_events WHERE packet_id = ? "
        "AND kind = 'HARNESS_PACKET_READY'",
        (first_id,),
    ).fetchone()
    assert row["state"] == "superseded"


def test_control_packet_summary_names_a_refill_selection() -> None:
    """INFRA-313: a ``children.refill`` receipt carrying the graph's
    selection renders it after the counts, as the exact ``packet:<id>``
    marker the launch gate accepts (an issue target as ``issue:<id>``);
    a receipt without one renders exactly as before, and a malformed
    ``selected`` value adds nothing."""

    from hermes_orchestrator.channel_hub import control_packet_summary

    packet_id = "a" * 32
    assert control_packet_summary(
        "children.refill",
        {
            "completed": 1,
            "outstanding": 1,
            "selected": [
                {
                    "node_id": f"packet:{packet_id}",
                    "packet_id": packet_id,
                    "issue_id": "INFRA-313",
                },
                {
                    "node_id": "issue:INFRA-314",
                    "packet_id": None,
                    "issue_id": "INFRA-314",
                },
            ],
        },
    ) == (
        f"children.refill: 1 complete, 1 outstanding; selected packet:{packet_id}, "
        "issue:INFRA-314"
    )
    assert control_packet_summary(
        "children.refill", {"completed": 1, "outstanding": 1}
    ) == "children.refill: 1 complete, 1 outstanding"
    assert control_packet_summary(
        "children.refill", {"completed": 1, "outstanding": 1, "selected": "junk"}
    ) == "children.refill: 1 complete, 1 outstanding"
    assert control_packet_summary(
        "children.refill", {"selected": [{"packet_id": packet_id, "issue_id": "X"}]}
    ) == f"children.refill; selected packet:{packet_id}"


def _blocked_for(operations: ControlOperations, session_id: str) -> list[object]:
    """The live ``channel.blocked`` receipts addressed to one session."""

    return [
        operation
        for operation in operations.pending_for_session(session_id)
        if operation.kind == "channel.blocked"
    ]


class TestInfra430ForeignSidecarIdentityIsADurableVisibleFinding:
    """Live 2026-09-21: the lead (its claude process named ITS session)
    hosted a sidecar presenting a seat retired five days earlier. The
    hub refused it every minute, wrote ONE receipt under the PRESENTED
    (dead) session on the first day, de-duplicated every later refusal
    against it, and no surface ever told the lead or the Coordinator.
    The fix is the ADDRESS: the SAME ``channel.blocked`` receipt is
    filed under the seat that actually hosts the sidecar, where the
    lead's own intake offer and the dashboard already look."""

    OLD_CELL = "cell-retired"
    FOREIGN_PID = 1380

    def _lineage(
        self, pid: int
    ) -> tuple[tuple[str, ...], ...] | None:
        # The foreign sidecar's direct parent is the LIVE lead's claude.
        assert pid == self.FOREIGN_PID
        return (SIDECAR_ARGV, SEAT_CLAUDE_ARGV)

    def _foreign_register(self, capabilities: ChannelCapabilities) -> dict[str, object]:
        return register_message(
            issued_capability(capabilities, SESSION_2),
            cell_id=self.OLD_CELL,
            session_id=SESSION_2,
            generation=242,
        )

    @pytest.mark.asyncio
    async def test_one_receipt_under_the_real_seat_naming_a_repair_that_runs(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        operations = ControlOperations(database, events=EventStore(database))
        seat(bindings)
        async with running_hub(
            database,
            bindings,
            capabilities,
            socket_path,
            control=operations,
            peer_pid=sequence_pids(self.FOREIGN_PID),
            lineage=self._lineage,
        ) as hub:
            for _ in range(3):
                sidecar = await Sidecar.connect(hub.socket_path)
                await sidecar.send(self._foreign_register(capabilities))
                reply = await sidecar.receive()
                assert reply == {
                    "op": "refused",
                    "reason": "no active or staged seat binding for this session",
                }
                await sidecar.close()

            # Nothing is filed under the dead, presented session...
            assert _blocked_for(operations, SESSION_2) == []
            # ...exactly one live receipt sits under the REAL seat.
            [receipt] = _blocked_for(operations, SESSION)
            assert receipt.kind == "channel.blocked"
            assert receipt.cell_id == "cell-demo"
            assert receipt.result == {
                "refusal": "no active or staged seat binding for this session",
                "presented_session": SESSION_2,
                "presented_cell_id": self.OLD_CELL,
            }
            # The binding is ACTIVE here, so the named repair is the one
            # whose own precondition is exactly that (``_restore_channel``
            # selects the active lead binding for project+session).
            assert SESSION_2 in receipt.reason
            assert (
                f"restore-channel --project demo --session {SESSION}"
                in receipt.reason
            )
            # Identities and a command only -- never the capability.
            assert "capability" not in json.dumps(receipt.as_dict())

    @pytest.mark.asyncio
    async def test_a_lost_binding_is_named_instead_of_a_command_that_refuses(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """INFRA-430 correction: ``restore-channel``/``rehome-lead``
        share ``_restore_channel``, whose first lookup requires the lead
        binding to be ``active`` (and ``RestoreChannel._measure`` and
        ``RestartStalledLead`` re-gate on ``bindings.active_lead``), so
        a receipt must never tell an agent to run them on a ``lost``
        binding -- the exact live state that produced this incident.

        Critique 3bc84a5b, F2: asserted as the PROPERTY, not as one
        string. Pinning the wording is what let the previous correction
        name ``start-lane``, which for this shape prints
        ``already_running`` and exits 0 without rebinding anything. So:
        every command the receipt RECOMMENDS (each backticked span) must
        be one that can change this state -- no command that refuses
        ``no_active_lead``, no command that is a no-op -- and the
        receipt must point at the issue that owns the repair."""

        operations = ControlOperations(database, events=EventStore(database))
        binding = seat(bindings)
        bindings.mark_lost(binding.binding_id, reason="test: trust unconfirmed")
        async with running_hub(
            database,
            bindings,
            capabilities,
            socket_path,
            control=operations,
            peer_pid=sequence_pids(self.FOREIGN_PID),
            lineage=self._lineage,
        ) as hub:
            sidecar = await Sidecar.connect(hub.socket_path)
            await sidecar.send(self._foreign_register(capabilities))
            assert (await sidecar.receive())["op"] == "refused"
            await sidecar.close()

        [receipt] = _blocked_for(operations, SESSION)
        assert "lead surface binding is lost" in receipt.reason

        recommended = re.findall(r"`([^`]+)`", receipt.reason)
        assert recommended, "a receipt must still name what to do"
        # Nothing that refuses this shape: rehome-lead and adopt-hooks
        # require an ACTIVE lead binding and answer ``no_active_lead``.
        # INFRA-577: restore-channel relinks a lost binding of a provably
        # live seat without a respawn, so it is named -- for this session.
        for refuses in ("rehome-lead", "adopt-hooks"):
            assert not any(refuses in command for command in recommended), (
                f"{refuses} refuses no_active_lead on a lost binding"
            )
        relink = [
            command for command in recommended if "restore-channel" in command
        ]
        assert relink == [
            f"hermes-orchestrator restore-channel --project demo --session {SESSION}"
        ], recommended
        # And nothing that is a no-op: ``start-lane`` measures the very
        # process this receipt proves is alive
        # (``managed_claude_worker_alive``), so it takes the
        # ``already_running`` branch, writes no binding and exits 0.
        assert not any("start-lane" in command for command in recommended)
        # What it must say instead: the relink's condition, and when it
        # cannot apply the clear it names -- a rotation onto a new session.
        assert "INFRA-577" in receipt.reason
        assert "seat_unconfirmed" in receipt.reason
        # INFRA-430 (2026-09-22): the receipt recommends three kinds of
        # thing and NOTHING else -- the rotation (the only command that
        # rebinds this lead), the zero-write listing that finds the
        # static entry, and the BY-HAND removal of that entry. Harness
        # reports the entry and never rewrites a live profile config, so
        # a receipt that named no hand step would leave the cause of the
        # incident with no clearing command at all. Classified by role
        # rather than by wording (F2), and every span must be claimed by
        # exactly one role, so no unvetted command can slip in.
        rotation = [command for command in recommended if "rotate-lead" in command]
        listing = [command for command in recommended if "audit-stores" in command]
        by_hand = [
            command for command in recommended if "claude mcp remove" in command
        ]
        assert len(rotation) == 1 and "--cell cell-demo" in rotation[0]
        # INFRA-394: the control channel presents as ``harness-control``
        # and still answers to ``hermes-control``, so an entry frozen
        # into a profile may carry either name -- the hand step names
        # both, and each accepted spelling is named exactly once.
        assert len(by_hand) == 2, recommended
        assert sorted(
            command.rsplit(" ", 1)[-1].rstrip("`") for command in by_hand
        ) == ["harness-control", "hermes-control"], by_hand
        assert len(listing) == 1, recommended
        assert len(relink) + len(rotation) + len(listing) + len(by_hand) == len(
            recommended
        ), recommended
        # And it must not promise the removal Harness no longer does.
        assert "removes that entry" not in receipt.reason
        assert "DIFFERENT session" in receipt.reason
        assert "no channel repair can run" not in receipt.reason

    @pytest.mark.asyncio
    async def test_a_registered_host_is_never_reported_channel_less(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """A healthy lead with its OWN sidecar registered keeps the
        ordinary receipt address: a stray peer refused under it must
        never make ``status``/intake call it channel-less."""

        operations = ControlOperations(database, events=EventStore(database))
        seat(bindings)
        async with running_hub(
            database,
            bindings,
            capabilities,
            socket_path,
            control=operations,
            peer_pid=sequence_pids(4242, self.FOREIGN_PID),
            lineage=self._lineage,
            seat_proof=seat_proof_over_fake_lineage(
                {4242: (SIDECAR_ARGV, SEAT_CLAUDE_ARGV)}
            ),
        ) as hub:
            own = await registered_sidecar(hub, capabilities)
            foreign = await Sidecar.connect(hub.socket_path)
            await foreign.send(self._foreign_register(capabilities))
            assert (await foreign.receive())["op"] == "refused"
            await foreign.close()
            await own.close()

        assert _blocked_for(operations, SESSION) == []
        [receipt] = _blocked_for(operations, SESSION_2)
        assert receipt.result == {
            "refusal": "no active or staged seat binding for this session"
        }

    @pytest.mark.asyncio
    async def test_the_real_sessions_own_registration_clears_the_receipt(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        operations = ControlOperations(database, events=EventStore(database))
        seat(bindings)
        async with running_hub(
            database,
            bindings,
            capabilities,
            socket_path,
            control=operations,
            peer_pid=sequence_pids(self.FOREIGN_PID),
            lineage=self._lineage,
            seat_proof=seat_proof_over_fake_lineage(
                {self.FOREIGN_PID: (SIDECAR_ARGV, SEAT_CLAUDE_ARGV)}
            ),
        ) as hub:
            foreign = await Sidecar.connect(hub.socket_path)
            await foreign.send(self._foreign_register(capabilities))
            assert (await foreign.receive())["op"] == "refused"
            await foreign.close()
            assert len(_blocked_for(operations, SESSION)) == 1

            # The relaunched seat's sidecar carries ITS OWN identity.
            healed = await registered_sidecar(hub, capabilities)
            await healed.close()

        assert _blocked_for(operations, SESSION) == []

    @pytest.mark.asyncio
    async def test_a_refusal_whose_host_is_unproven_keeps_the_existing_receipt(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """No claude parent naming a bound lead session: nothing is
        re-addressed — the receipt stays exactly as before."""

        operations = ControlOperations(database, events=EventStore(database))
        seat(bindings)
        async with running_hub(
            database,
            bindings,
            capabilities,
            socket_path,
            control=operations,
            peer_pid=sequence_pids(self.FOREIGN_PID),
            lineage=lambda pid: (SIDECAR_ARGV, BACKGROUND_WORKER_ARGV),
        ) as hub:
            sidecar = await Sidecar.connect(hub.socket_path)
            await sidecar.send(self._foreign_register(capabilities))
            assert (await sidecar.receive())["op"] == "refused"
            await sidecar.close()

        [receipt] = _blocked_for(operations, SESSION_2)
        assert receipt.result == {
            "refusal": "no active or staged seat binding for this session"
        }
        assert _blocked_for(operations, SESSION) == []

    @pytest.mark.asyncio
    async def test_a_recurring_refusal_resurfaces_after_the_lead_acknowledges(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
    ) -> None:
        """INFRA-430 correction ec769a6c (acceptance 3): de-duplication
        must not silence an ONGOING mismatch.

        ``channel.blocked`` is lead-actionable, so ``lead_intake``
        acknowledges the receipt on its FIRST Stop-boundary delivery
        (``lead_intake.py`` ``_offer``/ack path). The hub used to compare
        each refusal against the newest ``channel.blocked`` row for the
        session and return early on an equal payload regardless of that
        row's state -- so the acknowledged first receipt silenced the
        incident forever while the sidecar kept being refused every
        minute. Now the only de-duplication is
        ``ControlOperations.record_in``'s one LIVE row per dedup key:
        nothing new is written while the lead still has the receipt, and
        the next refusal AFTER the ack republishes exactly one fresh
        live receipt -- one, not one per retry.
        """

        operations = ControlOperations(database, events=EventStore(database))
        seat(bindings)
        async with running_hub(
            database,
            bindings,
            capabilities,
            socket_path,
            control=operations,
            peer_pid=sequence_pids(self.FOREIGN_PID),
            lineage=self._lineage,
        ) as hub:

            async def refuse() -> None:
                sidecar = await Sidecar.connect(hub.socket_path)
                await sidecar.send(self._foreign_register(capabilities))
                assert (await sidecar.receive())["op"] == "refused"
                await sidecar.close()

            await refuse()
            [first] = _blocked_for(operations, SESSION)

            # Unread: a retry storm adds nothing (record_in's rule).
            for _ in range(3):
                await refuse()
            assert [
                operation.operation_id
                for operation in _blocked_for(operations, SESSION)
            ] == [first.operation_id]

            # The lead reads it at its Stop boundary; the mismatch is
            # unchanged and the sidecar is still being refused.
            assert operations.acknowledge(
                first.operation_id, session_id=SESSION
            )
            for _ in range(5):
                await refuse()

        [live] = _blocked_for(operations, SESSION)
        assert live.operation_id != first.operation_id
        assert live.result == first.result
        assert live.reason == first.reason
        assert [
            (str(row["state"]), str(row["kind"]))
            for row in database.execute(
                "SELECT state, kind FROM control_operations "
                "WHERE session_id = ? ORDER BY created_at, rowid",
                (SESSION,),
            ).fetchall()
        ] == [
            ("acknowledged", "channel.blocked"),
            ("published", "channel.blocked"),
        ]


# INFRA-583: a seat launched on a newer role package than its channel
# trust anchor recorded. The anchor template names the package hash of
# the launch it was captured from; the live seat names the current one.
OLD_PACKAGE_HASH = "e" * 64
NEW_PACKAGE_HASH = "4" * 64
PACKAGE_ANCHOR_ID = "anchor-583"


def _package_seat_argv(
    prompt_path: str, *, flag: str = "--append-system-prompt-file"
) -> tuple[str, ...]:
    return (
        "/Users/x/.local/bin/claude",
        "--session-id",
        SESSION,
        "--model",
        "fable",
        flag,
        prompt_path,
        "--dangerously-load-development-channels",
        "server:harness-control",
    )


def _materialize_package(root: Path, content_hash: str) -> str:
    path = root / content_hash / "instructions.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("role package\n", encoding="utf-8")
    return str(path)


def _insert_package_anchor(database: Database, template: Sequence[str]) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO channel_trust_anchors("
            "anchor_id, cell_id, profile_alias, canonical_entry_path, "
            "entry_owner_uid, entry_sha256, dist_tree_sha256, "
            "manifest_name, manifest_version, channel_entry, build_mtime, "
            "launch_argv_template_json, workspace_uuid, surface_uuid, "
            "session_id, prompt_pattern, state, created_at, retired_at) "
            "VALUES (?, 'cell-demo', 'max-b', '/opt/hermes-control/dist/main.js', "
            "501, 'entry-sha', 'dist-sha', 'hermes-control', '1.0.0', "
            "'server:hermes-control', ?, ?, 'workspace-1', 'surface-1', "
            "?, NULL, 'active', ?, NULL)",
            (
                PACKAGE_ANCHOR_ID,
                NOW.isoformat(),
                json.dumps(list(template)),
                SESSION,
                NOW.isoformat(),
            ),
        )


@pytest.mark.asyncio
class TestInfra583RolePackageSeatReceivesChannelWakes:
    """INFRA-583: an idle seat whose role package changed since its
    channel trust anchor was captured must still register its OWN
    sidecar, so the hub replays the pending seat-packet wake to it."""

    async def test_idle_seat_on_a_new_role_package_receives_its_wake_once(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
        tmp_path: Path,
    ) -> None:
        packages = tmp_path.resolve() / "state" / "packages"
        # The anchor's package may since have been pruned: only the
        # live package is materialized.
        template = _package_seat_argv(
            str(packages / OLD_PACKAGE_HASH / "instructions.md")
        )
        live = _package_seat_argv(_materialize_package(packages, NEW_PACKAGE_HASH))
        seed_active_cell(database)
        seat(bindings)
        _seat_worker_binding(database)
        _insert_package_anchor(database, template)
        # The wake is dispatched while the seat is idle and unregistered.
        packet_id = _deliver_seat_packet(database, dispatch_key="d" * 40)
        [pending] = database.execute(
            "SELECT event_id, state, attempts FROM channel_events "
            "WHERE packet_id = ? AND session_id = ?",
            (packet_id, SESSION),
        ).fetchall()
        assert (pending["state"], pending["attempts"]) == ("pending", 0)

        async with running_hub(
            database,
            bindings,
            capabilities,
            socket_path,
            anchors=ChannelTrustAnchors(database, events=EventStore(database)),
            peer_pid=sequence_pids(4242),
            seat_proof=seat_proof_over_fake_lineage({4242: (SIDECAR_ARGV, live)}),
        ) as active_hub:
            sidecar = await Sidecar.connect(active_hub.socket_path)
            await sidecar.send(register_message(issued_capability(capabilities)))
            assert await sidecar.receive() == {"op": "registered", "proto": 1}

            # The registration replay IS the signal the idle seat gets.
            event = await sidecar.receive()
            assert event["op"] == "event"
            assert event["kind"] == "HARNESS_PACKET_READY"
            assert event["event_id"] == pending["event_id"]
            assert event["packet_id"] == packet_id
            assert event["session_id"] == SESSION

            # A replayed retry (the next daemon tick's publish pass, twice)
            # sends nothing more for this registration.
            assert await active_hub.publish_pending() == ()
            assert await active_hub.publish_pending() == ()
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(sidecar.reader.readline(), timeout=0.3)
            row = database.execute(
                "SELECT state, attempts FROM channel_events WHERE event_id = ?",
                (pending["event_id"],),
            ).fetchone()
            assert (row["state"], row["attempts"]) == ("published", 1)

            await sidecar.send(
                {
                    "op": "ack",
                    "event_id": event["event_id"],
                    "packet_id": packet_id,
                    "session_id": SESSION,
                }
            )
            assert (await sidecar.receive())["op"] == "ack_ok"
            await sidecar.close()

            # Reconnecting after the ack replays nothing.
            again = await Sidecar.connect(active_hub.socket_path)
            await again.send(register_message(issued_capability(capabilities)))
            assert await again.receive() == {"op": "registered", "proto": 1}
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(again.reader.readline(), timeout=0.3)
            await again.close()

        assert database.scalar(
            "SELECT state FROM channel_events WHERE event_id = ?",
            (pending["event_id"],),
        ) == "acked"
        assert database.scalar(
            "SELECT state FROM channel_trust_anchors WHERE anchor_id = ?",
            (PACKAGE_ANCHOR_ID,),
        ) == "active"

    @pytest.mark.parametrize(
        "variant",
        ["other_packages_root", "non_hex_hash", "other_flag", "live_missing"],
    )
    async def test_the_package_slot_stays_bounded(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
        tmp_path: Path,
        variant: str,
    ) -> None:
        packages = tmp_path.resolve() / "state" / "packages"
        flag = "--append-system-prompt-file"
        template_path = str(packages / OLD_PACKAGE_HASH / "instructions.md")
        if variant == "other_packages_root":
            live_path = _materialize_package(
                tmp_path.resolve() / "elsewhere" / "packages", NEW_PACKAGE_HASH
            )
        elif variant == "non_hex_hash":
            live_path = _materialize_package(packages, "Z" * 64)
        elif variant == "other_flag":
            live_path = _materialize_package(packages, NEW_PACKAGE_HASH)
            flag = "--system-prompt-file"
        else:
            live_path = str(packages / NEW_PACKAGE_HASH / "instructions.md")
        template = _package_seat_argv(template_path, flag=flag)
        live = _package_seat_argv(live_path, flag=flag)
        seed_active_cell(database)
        seat(bindings)
        _seat_worker_binding(database)
        _insert_package_anchor(database, template)
        packet_id = _deliver_seat_packet(database, dispatch_key="f" * 40)

        async with running_hub(
            database,
            bindings,
            capabilities,
            socket_path,
            anchors=ChannelTrustAnchors(database, events=EventStore(database)),
            peer_pid=sequence_pids(4242),
            seat_proof=seat_proof_over_fake_lineage({4242: (SIDECAR_ARGV, live)}),
        ) as active_hub:
            sidecar = await Sidecar.connect(active_hub.socket_path)
            await sidecar.send(register_message(issued_capability(capabilities)))
            assert await sidecar.receive() == {
                "op": "refused",
                "reason": SEAT_PROCESS_REFUSAL,
            }
            await sidecar.expect_closed()
            await sidecar.close()

        assert database.scalar(
            "SELECT COUNT(*) FROM channel_registrations WHERE session_id = ?",
            (SESSION,),
        ) == 0
        assert database.scalar(
            "SELECT state FROM channel_events WHERE packet_id = ?", (packet_id,)
        ) == "pending"
