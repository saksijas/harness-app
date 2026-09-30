"""INFRA-302 packets 1/2/3 correction: complete the producer-to-
consumer lifecycle for the new mandatory managed-launch PID proof --
tied to the ACCEPTED REGISTRATION'S OWN proven identity, never to an
independent session scan alone.

``freeze_seat_authority`` (``seat_capacity.py``) refuses an otherwise-
fully-proven seat unless ``managed_launches.seat_pid`` equals the live
claude root's pid. The ordinary classic seater (``CmuxLeadSeater.
ensure`` -> ``_activate_lead_seat``) records that launch with
``seat_pid=None`` -- cmux creates the workspace asynchronously, so no
live pid is available synchronously at seat time. Only
``LeadRotation._associate_seat_pid`` or a verified restart populated it
before this packet, so an ordinary managed seat's very FIRST Fable-cap
observation could never be ingested without first running the rotation
that observation is supposed to initiate.

Reviewer correction 28fdca75 packet 1: the first fix at the real,
supported readiness proof (an ordinary seat's own channel registration)
used the registration merely as a TRIGGER for an independent session
scan (``self._seat_root_probe(session_id)``), then accepted ANY
positive pid it returned as the launch's immutable causal evidence --
so a registration proving one live process could poison the launch
with a wholly unrelated process's pid. This module now proves the
association is tied to the registration's OWN proven identity (the
sidecar peer's direct parent, the SAME lineage
``_seat_process_conflict``/``seat_process_proof`` proved before the
registration was ever accepted, durably recorded as
``channel_registrations.seat_pid``) AND the shared per-process proof
(:func:`hermes_orchestrator.seat_capacity.prove_seat_root`) -- never a
foreign root, no matter how positive it looks.

The real ``CmuxLeadSeater.ensure`` (over the fake cmux port copied from
``tests/test_cmux_surfaces.py``), the real ``ChannelHub`` registration
path, and the real ``CmuxSeatCapacitySweep``/``ProjectCellService``
(the end-to-end shape copied from
``tests/test_seat_capacity.py::test_seat_capacity_sweep_ingests_a_
fully_proven_seat_end_to_end``) are all exercised for real; only the
process-identity probes (the registration's own proven parent pid, and
the separate live-root scan) are fakes -- these tests run inside a
single real process, so both would otherwise be real, unrelated OS
evidence, exactly the shape the reviewer correction requires these
tests to control precisely.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path

import pytest

from hermes_orchestrator.channel_hub import ChannelCapabilities, ChannelHub
from hermes_orchestrator.cmux import CmuxWorkspaceGroup
from hermes_orchestrator.cmux_surfaces import (
    CmuxLeadSeater,
    CmuxSurfaceBindings,
    CmuxSurfaceRef,
    classic_resume_command,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.managed_launches import associate_seat_pid, newest_launch
from hermes_orchestrator.process_identity import ClaudeRootAmbiguous, ProcessCandidate
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.seat_capacity import CmuxSeatCapacitySweep
from tests.test_cells import (
    RecordingLinear,
    RecordingRunner,
    _report_limit_cells,
    admit,
)
from tests.test_seat_capacity import (
    GENERIC_FABLE_LINE,
    _profile_pool,
    _profile_registry,
    _which_for,
    seed_lead_cwd,
)

# The one live workspace the fake cmux port hands back to the real
# seater -- the exact same shape ``tests/test_cmux_surfaces.py`` uses.
LEAD = CmuxSurfaceRef(workspace_uuid="w" * 8, surface_uuid="s" * 8)


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def trusted_claude(tmp_path: Path) -> Path:
    """The one executable ``freeze_seat_authority``/``prove_seat_root``
    trusts -- copied from ``tests/test_seat_capacity.py``'s fixture of
    the same name: a real file so path resolution has something to
    compare against, never actually executed."""

    path = tmp_path / "trusted-bin" / "claude"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    return path


@pytest.fixture
def socket_path() -> Iterator[Path]:
    # Unix socket paths have a hard ~104-byte limit on macOS; pytest's
    # tmp_path can exceed it, so the socket lives in a short tempdir
    # (copied from ``tests/test_channel_hub.py``'s fixture).
    with tempfile.TemporaryDirectory() as short:
        yield Path(short) / "hub.sock"


class FakePort:
    """A minimal fake cmux port -- the exact subset of
    ``tests/test_cmux_surfaces.py``'s ``FakePort`` the real
    ``CmuxLeadSeater.ensure`` and ``CmuxSeatCapacitySweep`` need for
    one classic seat's full lifecycle: create, resume, rename, status,
    and a screen read."""

    def __init__(self, *, next_refs: list[CmuxSurfaceRef]) -> None:
        self._next_refs = list(next_refs)
        self.live: set[CmuxSurfaceRef] = set()
        self.created: list[dict[str, object]] = []
        self.resumes: list[tuple[CmuxSurfaceRef, str]] = []
        self.screen: str = ""
        self.screen_reads = 0

    async def ping(self) -> None:
        return None

    async def create_workspace(
        self,
        *,
        title: str,
        cwd: Path,
        command: str | None = None,
        env: dict[str, str] | None = None,
        resolve_marker: str | None = None,
    ) -> CmuxSurfaceRef:
        self.created.append({"title": title, "cwd": cwd, "command": command})
        ref = self._next_refs.pop(0)
        self.live.add(ref)
        return ref

    async def live_workspace_uuids(self) -> frozenset[str]:
        return frozenset(ref.workspace_uuid for ref in self.live)

    async def surface_alive(self, ref: CmuxSurfaceRef) -> bool:
        return ref in self.live

    async def close_workspace(self, workspace_uuid: str) -> None:
        self.live = {ref for ref in self.live if ref.workspace_uuid != workspace_uuid}

    async def set_surface_resume(self, ref: CmuxSurfaceRef, command: str) -> None:
        self.resumes.append((ref, command))

    async def set_status(self, workspace_uuid: str, key: str, value: str) -> None:
        return None

    async def rename_workspace(self, workspace_uuid: str, title: str) -> None:
        return None

    async def workspace_groups(self) -> tuple[CmuxWorkspaceGroup, ...]:
        return ()

    async def add_workspace_to_group(self, workspace_uuid: str, group: str) -> None:
        return None

    async def read_screen(self, ref: CmuxSurfaceRef, *, lines: int = 60) -> str:
        self.screen_reads += 1
        return self.screen

    async def confirm_channel_dialog(self, ref: CmuxSurfaceRef) -> None:
        return None

    async def find_workspace_uuids(self, *, title_marker: str) -> frozenset[str]:
        return frozenset()


class FakeProfileDirs:
    def __init__(self, dirs: dict[str, Path]) -> None:
        self._dirs = dirs

    def config_dir(self, alias: str) -> Path:
        return self._dirs[alias]


class Sidecar:
    """A protocol-exact fake of the hermes-control sidecar -- copied
    from ``tests/test_channel_hub.py``."""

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

    async def receive(self) -> dict[str, object]:
        line = await asyncio.wait_for(self.reader.readline(), timeout=2)
        assert line, "connection closed while a reply was expected"
        return json.loads(line)

    async def close(self) -> None:
        self.writer.close()
        with suppress(BrokenPipeError, ConnectionResetError):
            await self.writer.wait_closed()


def _accept_seat_proof(
    peer_pid: int, session_id: str, anchor: object | None
) -> bool:
    """A deterministic ``seat_proof`` fake that accepts every
    registration these tests drive, independent of the real OS process
    tree running the test process (both the sidecar and the hub live
    in this same real process). These tests are about the ASSOCIATION
    a registration's readiness proof attempts, never about whether the
    registration itself is accepted or refused -- that admission
    decision is ``tests/test_channel_hub.py``'s own territory."""

    return True


async def _seat_a_fresh_ordinary_lead(
    database: Database, tmp_path: Path
) -> tuple[str, str, CmuxSurfaceBindings, FakePort, Path, int, object]:
    """Dispatch a real cell and seat it through the real ordinary
    classic seater -- the exact ``CmuxLeadSeater.ensure`` boundary
    production's ``_ensure_lead_seat`` calls, with the exact fresh
    classic command it composes (``classic_resume_command(session_id,
    resume=False)`` -> ``claude --session-id <session>
    --dangerously-skip-permissions``). The resulting managed launch
    carries ``seat_pid=None`` -- exactly the packet 1 reproduction --
    since cmux creates the workspace asynchronously.

    Returns ``(cell_id, session_id, bindings, port, config_dir,
    generation, service)`` -- ``service`` is the real
    ``ProjectCellService`` the dispatch ran through, reused afterward
    as the sweep's ``ingest`` (``service.report_provider_limit``).
    """

    registry = _profile_registry(tmp_path)
    pool = _profile_pool(registry)
    queue = QueueService(database, EventStore(database), {"demo"})
    admit(queue, "ENG-9")
    service, _sink = _report_limit_cells(
        database, queue, pool, RecordingRunner(), RecordingLinear(), tmp_path
    )
    dispatched = await service.dispatch("ENG-9")
    assert dispatched.status == "working"
    session_id = str(dispatched.session_id)
    cell_id = dispatched.cell_id

    config_dir = registry.get("max-a").config_dir
    bindings = CmuxSurfaceBindings(
        database=database, events=EventStore(database)
    )
    port = FakePort(next_refs=[LEAD])
    seater = CmuxLeadSeater(
        bindings=bindings,
        port=port,
        project_paths={"demo": tmp_path},
        profile_dirs=FakeProfileDirs({"max-a": config_dir}),
    )
    bound = await seater.ensure(
        project_key="demo",
        cell_id=cell_id,
        session_id=session_id,
        profile_alias="max-a",
        issue_id="ENG-9",
        # The exact fresh-session command production composes
        # (``cells._ensure_lead_seat``, ``resume=False`` on first
        # dispatch): the reproduction's own evidence, verbatim.
        classic_command=classic_resume_command(session_id, resume=False),
    )
    assert bound is not None
    assert port.created[0]["command"] == (
        f"claude --session-id {session_id} --dangerously-skip-permissions"
    )
    launch = newest_launch(
        database, cell_id=cell_id, session_id=session_id, generation=bound.generation
    )
    assert launch is not None
    assert launch.seat_pid is None  # the packet 1 reproduction, exactly

    seat_cwd = tmp_path / "seat-worktree"
    seat_cwd.mkdir()
    seed_lead_cwd(database, session_id=session_id, project_key="demo", cwd=seat_cwd)

    return cell_id, session_id, bindings, port, config_dir, bound.generation, service


def _live_root(session_id: str, *, pid: int, cwd: Path) -> ProcessCandidate:
    return ProcessCandidate(
        pid=pid,
        ppid=1,
        argv=("claude", "--session-id", session_id, "--dangerously-skip-permissions"),
        cwd=str(cwd),
    )


def _hub_for(
    *,
    database: Database,
    bindings: CmuxSurfaceBindings,
    capabilities: ChannelCapabilities,
    socket_path: Path,
    seat_root_probe,
    registered_pid: int,
    config_dir: Path,
    trusted_claude: Path,
) -> ChannelHub:
    """One ``ChannelHub`` wired exactly as production wires it (packets
    2/3): ``profile_dirs``/``environ``/``which`` for the shared
    per-process proof, plus ``parent_pid`` faked so the registration's
    OWN proven identity (``channel_registrations.seat_pid``) is the
    deterministic ``registered_pid`` regardless of this real process's
    own OS lineage, and ``seat_proof`` faked to accept unconditionally
    (see :func:`_accept_seat_proof`)."""

    return ChannelHub(
        database=database,
        bindings=bindings,
        capabilities=capabilities,
        socket_path=socket_path,
        seat_root_probe=seat_root_probe,
        parent_pid=lambda _peer_pid: registered_pid,
        seat_proof=_accept_seat_proof,
        profile_dirs=lambda alias: config_dir if alias == "max-a" else None,
        environ=lambda pid: {"CLAUDE_CONFIG_DIR": str(config_dir)},
        which=_which_for(trusted_claude),
    )


async def _register_once(hub: ChannelHub, capabilities: ChannelCapabilities,
                          session_id: str, cell_id: str, generation: int) -> None:
    """One real ``register``/``registered`` round-trip over the hub's
    live socket -- copied in shape from ``tests/test_channel_hub.py``'s
    ``registered_sidecar``, kept local and minimal here since these
    tests never need the ack/replay machinery that helper also
    drives."""

    token_path = capabilities.issue(session_id)
    sidecar = await Sidecar.connect(hub.socket_path)
    try:
        await sidecar.send(
            {
                "op": "register",
                "proto": 1,
                "project": "demo",
                "cell_id": cell_id,
                "session_id": session_id,
                "profile": "max-a",
                "generation": generation,
                "capability": token_path.read_text(encoding="ascii"),
            }
        )
        reply = await sidecar.receive()
        assert reply == {"op": "registered", "proto": 1}
    finally:
        await sidecar.close()


async def _run_sweep_and_assert_one_cap(
    database: Database,
    *,
    bindings: CmuxSurfaceBindings,
    port: FakePort,
    service: object,
    cell_id: str,
    root_probe,
    config_dir: Path,
    trusted_claude: Path,
) -> None:
    """The real ``CmuxSeatCapacitySweep``/``ProjectCellService`` tail
    every fully-proven test below shares: exactly one cap, observation,
    handoff and rotation-queue item recorded."""

    port.screen = GENERIC_FABLE_LINE
    sweep = CmuxSeatCapacitySweep(
        bindings=bindings,
        port=port,
        ingest=service.report_provider_limit,
        database=database,
        root_probe=root_probe,
        profile_dirs=lambda alias: config_dir if alias == "max-a" else None,
        environ=lambda pid: {"CLAUDE_CONFIG_DIR": str(config_dir)},
        which=_which_for(trusted_claude),
    )
    recorded = await sweep.tick()
    assert recorded == (cell_id,)
    assert (
        database.scalar(
            "SELECT state FROM project_cells WHERE cell_id = ?", (cell_id,)
        )
        == "handoff_required"
    )
    assert (
        database.scalar(
            "SELECT state FROM profile_leases WHERE profile_alias = 'max-a'"
        )
        == "capped"
    )
    rotation_rows = database.execute(
        "SELECT cell_id, handoff_id FROM rotation_queue ORDER BY position"
    ).fetchall()
    assert [(str(row["cell_id"]), row["handoff_id"]) for row in rotation_rows] == [
        (cell_id, None)
    ]
    cap_events = database.execute(
        "SELECT 1 FROM events WHERE event_type = 'provider.limit' "
        "AND aggregate_id = ?",
        (cell_id,),
    ).fetchall()
    assert len(cap_events) == 1


@pytest.mark.asyncio
async def test_ordinary_seat_registration_ingests_its_first_cap_with_no_rotation(
    database: Database, tmp_path: Path, socket_path: Path, trusted_claude: Path
) -> None:
    """Required test 1 (baseline): the real ordinary classic seater
    seats a fresh session; its genuine channel registration -- proving
    exactly the pid the separate live-root probe also, genuinely,
    returns -- is the readiness proof that associates the managed
    launch's seat pid; the real sweep then records exactly one cap,
    observation, handoff and queue item -- with no prior rotate/
    restart command anywhere in this test."""

    cell_id, session_id, bindings, port, config_dir, generation, service = (
        await _seat_a_fresh_ordinary_lead(database, tmp_path)
    )
    seat_cwd = tmp_path / "seat-worktree"
    live_pid = 42424
    root = _live_root(session_id, pid=live_pid, cwd=seat_cwd)

    def seat_root_probe(candidate_session: str) -> ProcessCandidate | None:
        return root if candidate_session == session_id else None

    capabilities = ChannelCapabilities(database=database, state_dir=tmp_path / "state")
    hub = _hub_for(
        database=database,
        bindings=bindings,
        capabilities=capabilities,
        socket_path=socket_path,
        seat_root_probe=seat_root_probe,
        registered_pid=live_pid,
        config_dir=config_dir,
        trusted_claude=trusted_claude,
    )
    await hub.start()
    try:
        await _register_once(hub, capabilities, session_id, cell_id, generation)
    finally:
        await hub.stop()

    # The registration's own readiness proof already associated the
    # live pid -- no rotation or restart ran anywhere above.
    launch = newest_launch(
        database, cell_id=cell_id, session_id=session_id, generation=generation
    )
    assert launch is not None
    assert launch.seat_pid == live_pid
    assert (
        database.scalar("SELECT count(*) FROM managed_launches") == 1
    )  # an UPDATE in place, never a second (restart-shaped) row
    associations = database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'managed_launch.seat_pid_associated'"
    ).fetchall()
    assert len(associations) == 1
    assert json.loads(str(associations[0]["payload_json"]))["seat_pid"] == live_pid

    await _run_sweep_and_assert_one_cap(
        database,
        bindings=bindings,
        port=port,
        service=service,
        cell_id=cell_id,
        root_probe=seat_root_probe,
        config_dir=config_dir,
        trusted_claude=trusted_claude,
    )


@pytest.mark.asyncio
async def test_absent_root_at_registration_associates_nothing(
    database: Database, tmp_path: Path, socket_path: Path, trusted_claude: Path
) -> None:
    """Required test 3: no live claude root observed at registration
    time leaves the launch's ``seat_pid`` unassociated -- the sweep
    (with the genuinely correct root wired) still refuses."""

    def absent(candidate_session: str) -> ProcessCandidate | None:
        return None

    cell_id, session_id, bindings, port, config_dir, generation, service = (
        await _seat_a_fresh_ordinary_lead(database, tmp_path)
    )
    capabilities = ChannelCapabilities(database=database, state_dir=tmp_path / "state")
    hub = _hub_for(
        database=database,
        bindings=bindings,
        capabilities=capabilities,
        socket_path=socket_path,
        seat_root_probe=absent,
        registered_pid=13131,
        config_dir=config_dir,
        trusted_claude=trusted_claude,
    )
    await hub.start()
    try:
        await _register_once(hub, capabilities, session_id, cell_id, generation)
    finally:
        await hub.stop()

    launch = newest_launch(
        database, cell_id=cell_id, session_id=session_id, generation=generation
    )
    assert launch is not None and launch.seat_pid is None

    port.screen = GENERIC_FABLE_LINE
    real_root = _live_root(session_id, pid=42424, cwd=tmp_path / "seat-worktree")
    sweep = CmuxSeatCapacitySweep(
        bindings=bindings,
        port=port,
        ingest=service.report_provider_limit,
        database=database,
        root_probe=lambda candidate: real_root if candidate == session_id else None,
        profile_dirs=lambda alias: config_dir if alias == "max-a" else None,
        environ=lambda pid: {"CLAUDE_CONFIG_DIR": str(config_dir)},
        which=_which_for(trusted_claude),
    )
    assert await sweep.tick() == ()
    assert port.screen_reads == 0


@pytest.mark.asyncio
async def test_ambiguous_root_at_registration_associates_nothing(
    database: Database, tmp_path: Path, socket_path: Path, trusted_claude: Path
) -> None:
    """Required test 3: an ambiguous live root (the probe raising
    ``ClaudeRootAmbiguous``, exactly as ``live_claude_root`` itself
    does) leaves the launch's ``seat_pid`` unassociated -- the sweep
    still refuses."""

    def ambiguous(candidate_session: str) -> ProcessCandidate | None:
        one = _live_root(candidate_session, pid=111, cwd=tmp_path / "a")
        two = _live_root(candidate_session, pid=222, cwd=tmp_path / "b")
        raise ClaudeRootAmbiguous(candidate_session, (one, two))

    cell_id, session_id, bindings, port, config_dir, generation, service = (
        await _seat_a_fresh_ordinary_lead(database, tmp_path)
    )
    capabilities = ChannelCapabilities(database=database, state_dir=tmp_path / "state")
    hub = _hub_for(
        database=database,
        bindings=bindings,
        capabilities=capabilities,
        socket_path=socket_path,
        seat_root_probe=ambiguous,
        registered_pid=13131,
        config_dir=config_dir,
        trusted_claude=trusted_claude,
    )
    await hub.start()
    try:
        await _register_once(hub, capabilities, session_id, cell_id, generation)
    finally:
        await hub.stop()

    launch = newest_launch(
        database, cell_id=cell_id, session_id=session_id, generation=generation
    )
    assert launch is not None and launch.seat_pid is None

    port.screen = GENERIC_FABLE_LINE
    real_root = _live_root(session_id, pid=42424, cwd=tmp_path / "seat-worktree")
    sweep = CmuxSeatCapacitySweep(
        bindings=bindings,
        port=port,
        ingest=service.report_provider_limit,
        database=database,
        root_probe=lambda candidate: real_root if candidate == session_id else None,
        profile_dirs=lambda alias: config_dir if alias == "max-a" else None,
        environ=lambda pid: {"CLAUDE_CONFIG_DIR": str(config_dir)},
        which=_which_for(trusted_claude),
    )
    assert await sweep.tick() == ()
    assert port.screen_reads == 0


@pytest.mark.asyncio
async def test_foreign_probe_leaves_unassociated_then_a_genuine_registration_associates(
    database: Database, tmp_path: Path, socket_path: Path, trusted_claude: Path
) -> None:
    """Required tests 1 and 2: a registration whose OWN proven identity
    is pid A never acquires an unrelated positive pid B the separate
    live-root probe happens to return (a foreign cwd included, exactly
    the shape the reviewer correction reproduced) -- the launch stays
    unassociated and the sweep records nothing. A LATER registration on
    the same still-running hub (a reconnecting sidecar, no rotation or
    restart) -- the SAME proven identity A, this time matched by a
    genuinely correct probe result for A -- then associates it, and the
    fully proven sweep records exactly one cap, observation, handoff
    and queue item off the SAME, never-restarted, managed launch."""

    proven_pid = 42424  # "A" -- the registration's own proven identity,
    # constant across BOTH registrations below.
    foreign_pid = 9999  # "B" -- an unrelated, merely positive root.

    cell_id, session_id, bindings, port, config_dir, generation, service = (
        await _seat_a_fresh_ordinary_lead(database, tmp_path)
    )
    seat_cwd = tmp_path / "seat-worktree"
    foreign_root = _live_root(session_id, pid=foreign_pid, cwd=tmp_path / "foreign-cwd")
    genuine_root = _live_root(session_id, pid=proven_pid, cwd=seat_cwd)
    remaining_roots = [foreign_root, genuine_root]

    def sequenced_probe(candidate_session: str) -> ProcessCandidate | None:
        return remaining_roots.pop(0) if candidate_session == session_id else None

    capabilities = ChannelCapabilities(database=database, state_dir=tmp_path / "state")
    hub = _hub_for(
        database=database,
        bindings=bindings,
        capabilities=capabilities,
        socket_path=socket_path,
        seat_root_probe=sequenced_probe,
        registered_pid=proven_pid,
        config_dir=config_dir,
        trusted_claude=trusted_claude,
    )
    await hub.start()
    try:
        # First registration: the registration itself proves A, but
        # the (buggy/foreign) probe call returns B.
        await _register_once(hub, capabilities, session_id, cell_id, generation)
        launch = newest_launch(
            database, cell_id=cell_id, session_id=session_id, generation=generation
        )
        assert launch is not None and launch.seat_pid is None
        assert (
            database.execute(
                "SELECT count(*) AS n FROM events "
                "WHERE event_type = 'managed_launch.seat_pid_associated'"
            ).fetchone()["n"]
            == 0
        )

        # A reconnecting sidecar's second registration -- same proven
        # identity A, no rotation/restart -- this time the probe
        # genuinely, correctly, returns A.
        await _register_once(hub, capabilities, session_id, cell_id, generation)
    finally:
        await hub.stop()

    launch = newest_launch(
        database, cell_id=cell_id, session_id=session_id, generation=generation
    )
    assert launch is not None
    assert launch.seat_pid == proven_pid
    assert (
        database.scalar("SELECT count(*) FROM managed_launches") == 1
    )  # an UPDATE in place, never a second (restart-shaped) row
    associations = database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'managed_launch.seat_pid_associated'"
    ).fetchall()
    assert len(associations) == 1
    assert json.loads(str(associations[0]["payload_json"]))["seat_pid"] == proven_pid

    await _run_sweep_and_assert_one_cap(
        database,
        bindings=bindings,
        port=port,
        service=service,
        cell_id=cell_id,
        root_probe=lambda candidate: (
            genuine_root if candidate == session_id else None
        ),
        config_dir=config_dir,
        trusted_claude=trusted_claude,
    )


@pytest.mark.asyncio
async def test_registration_never_overwrites_an_existing_seat_pid(
    database: Database, tmp_path: Path, socket_path: Path, trusted_claude: Path
) -> None:
    """Required test 3 (immutable existing-pid guard): a launch whose
    seat pid already, causally, names a DIFFERENT live process (e.g. a
    prior genuine association) is never overwritten by a later
    registration's own -- otherwise fully genuine -- readiness proof.
    ``prove_seat_root``'s shared launch/pid contradiction guard refuses
    before ``managed_launches.associate_seat_pid``'s own immutability
    is ever reached, so no write, and no second association event, is
    ever attempted."""

    cell_id, session_id, bindings, _port, config_dir, generation, _service = (
        await _seat_a_fresh_ordinary_lead(database, tmp_path)
    )
    binding = bindings.lead_seat_for(cell_id, session_id)
    assert binding is not None
    existing_pid = 5150
    seeded = associate_seat_pid(
        database,
        events=EventStore(database),
        cell_id=cell_id,
        session_id=session_id,
        generation=generation,
        seat_pid=existing_pid,
        evidence="test:pre_seeded",
        binding_id=str(binding.binding_id),
    )
    assert seeded is not None and seeded.seat_pid == existing_pid

    seat_cwd = tmp_path / "seat-worktree"
    new_pid = 42424
    genuine_root = _live_root(session_id, pid=new_pid, cwd=seat_cwd)

    def seat_root_probe(candidate_session: str) -> ProcessCandidate | None:
        return genuine_root if candidate_session == session_id else None

    capabilities = ChannelCapabilities(database=database, state_dir=tmp_path / "state")
    hub = _hub_for(
        database=database,
        bindings=bindings,
        capabilities=capabilities,
        socket_path=socket_path,
        seat_root_probe=seat_root_probe,
        registered_pid=new_pid,
        config_dir=config_dir,
        trusted_claude=trusted_claude,
    )
    await hub.start()
    try:
        await _register_once(hub, capabilities, session_id, cell_id, generation)
    finally:
        await hub.stop()

    launch = newest_launch(
        database, cell_id=cell_id, session_id=session_id, generation=generation
    )
    assert launch is not None
    assert launch.seat_pid == existing_pid  # unchanged: never overwritten
    associations = database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'managed_launch.seat_pid_associated'"
    ).fetchall()
    assert len(associations) == 1  # only the pre-seed; none from registration


@pytest.mark.asyncio
async def test_seat_relaunched_with_a_different_model_is_associated_and_observed(
    database: Database, tmp_path: Path, socket_path: Path, trusted_claude: Path
) -> None:
    """INFRA-491: the operator relaunches the same session with a
    different ``--model`` than the durable managed launch command
    carried (here: the launch named no model, the live root runs
    ``--model opus``). The model is not seat identity -- the channel's
    seat proof already lets it differ -- so the registration still
    associates the live root's pid and the capacity sweep still records
    the cap, instead of both silently observing nothing forever."""

    cell_id, session_id, bindings, port, config_dir, generation, service = (
        await _seat_a_fresh_ordinary_lead(database, tmp_path)
    )
    live_pid = 42425
    root = ProcessCandidate(
        pid=live_pid,
        ppid=1,
        argv=(
            "claude",
            "--session-id",
            session_id,
            "--dangerously-skip-permissions",
            "--model",
            "opus",
        ),
        cwd=str(tmp_path / "seat-worktree"),
    )

    def seat_root_probe(candidate_session: str) -> ProcessCandidate | None:
        return root if candidate_session == session_id else None

    capabilities = ChannelCapabilities(database=database, state_dir=tmp_path / "state")
    hub = _hub_for(
        database=database,
        bindings=bindings,
        capabilities=capabilities,
        socket_path=socket_path,
        seat_root_probe=seat_root_probe,
        registered_pid=live_pid,
        config_dir=config_dir,
        trusted_claude=trusted_claude,
    )
    await hub.start()
    try:
        await _register_once(hub, capabilities, session_id, cell_id, generation)
    finally:
        await hub.stop()

    launch = newest_launch(
        database, cell_id=cell_id, session_id=session_id, generation=generation
    )
    assert launch is not None
    assert "--model" not in str(launch.command)
    assert launch.seat_pid == live_pid

    await _run_sweep_and_assert_one_cap(
        database,
        bindings=bindings,
        port=port,
        service=service,
        cell_id=cell_id,
        root_probe=seat_root_probe,
        config_dir=config_dir,
        trusted_claude=trusted_claude,
    )
