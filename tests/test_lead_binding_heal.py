"""INFRA-421: a lost lead surface binding self-heals (bounded) or raises
ONE non-gating decision, status names it, and a Coordinator instruction
reaches the lead without any pane or channel.

Every test drives a real entry point: the daemon maintenance tick
(``cli._run_daemon``) for the heal, ``cli.main`` for the listing and the
instruction flow. cmux is always a fake port; nothing here can reach a
real cmux."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from hermes_orchestrator.builder_seats import PriorBuilderSeats, lead_surface_title
from hermes_orchestrator.cli import _run_daemon
from hermes_orchestrator.cmux import CmuxSurfaceProcesses, CmuxSurfaceRef
from hermes_orchestrator.cmux_surfaces import CmuxBindingConflict, CmuxSurfaceBindings
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.lead_binding_heal import (
    LOST_LEAD_BINDING_CATEGORY,
    LeadBindingHeal,
    lost_lead_bindings,
)
from hermes_orchestrator.lead_intake import IntakeRefused
from hermes_orchestrator.operator_decisions import (
    GATING_PENDING_DECISION_SQL,
    OperatorDecisions,
    issue_has_gating_pending_decision,
)
from tests.decision_gate_support import write_shape
from tests.test_builder_seats import (
    FakePort,
    claude_candidate,
    managed_command,
    process_source,
    resume_reader,
    write_channel_config,
)
from tests.test_cli import invoke
from tests.test_lead_intake import (
    DELIVER_KWARGS,
    SESSION,
    RecordingPort,
    seed_active_cell,
    seed_packets,
    transport,
)
from tests.test_supervisor import FakeService

OLD = CmuxSurfaceRef(
    workspace_uuid="11111111-1111-4111-8111-111111111111",
    surface_uuid="22222222-2222-4222-8222-222222222222",
)
FAILED_RELAUNCH = CmuxSurfaceRef(
    workspace_uuid="33333333-3333-4333-8333-333333333333",
    surface_uuid="44444444-4444-4444-8444-444444444444",
)
#: The SAME pane after the cmux app restart: new workspace/surface uuids.
RESTARTED = CmuxSurfaceRef(
    workspace_uuid="55555555-5555-4555-8555-555555555555",
    surface_uuid="66666666-6666-4666-8666-666666666666",
)
SECOND = CmuxSurfaceRef(
    workspace_uuid="77777777-7777-4777-8777-777777777777",
    surface_uuid="88888888-8888-4888-8888-888888888888",
)
#: The rotation's replacement seat, staged (residual) for the same cell.
REPLACEMENT = CmuxSurfaceRef(
    workspace_uuid="cccccccc-cccc-4ccc-8ccc-cccccccccccc",
    surface_uuid="dddddddd-dddd-4ddd-8ddd-dddddddddddd",
)
REPLACEMENT_SESSION = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
#: An unrelated workspace cmux lists once it has restored its whole
#: window tree (the operator's own console, say). Its presence is what
#: makes an answer WITHOUT a lead pane a complete listing rather than a
#: restarting app's partial one (INFRA-421 correction).
CONSOLE = CmuxSurfaceRef(
    workspace_uuid="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
    surface_uuid="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
)

#: The lead's live ``claude`` root, and the cmux-attributed shell that
#: is its parent inside the pane (see ``process_identity``'s INFRA-319
#: ``surface_owned_pids``/``surface_owns_process``).
SHELL_PID = 4241
ROOT_PID = 4242

#: Every port method the heal and discovery are allowed to reach: three
#: pure reads. Anything else -- typing, closing, respawning, focusing --
#: fails the test loudly (requirement (e): no test here can reach a real
#: cmux, and the heal is never allowed to touch one destructively).
READS = ("workspace_titles", "workspace_surface_uuids", "workspace_processes")


class PaneProcessPort(FakePort):
    """``FakePort`` plus cmux's own per-surface process accounting.

    ``owned`` maps a surface uuid to the pids cmux attributes to it.
    Any attribute beyond :data:`READS` raises."""

    def __init__(
        self,
        *,
        titles: dict[str, str],
        surfaces: dict[str, frozenset[str]],
        owned: dict[str, tuple[int, ...]] | None = None,
        raises: bool = False,
    ) -> None:
        super().__init__(titles=titles, surfaces=surfaces)
        self.owned = dict(owned or {})
        self.raises = raises
        self.calls: list[str] = []

    async def workspace_titles(self):  # type: ignore[override]
        self.calls.append("workspace_titles")
        return await super().workspace_titles()

    async def workspace_surface_uuids(self, workspace_uuid: str):  # type: ignore[override]
        self.calls.append("workspace_surface_uuids")
        return await super().workspace_surface_uuids(workspace_uuid)

    async def workspace_processes(
        self, workspace_uuid: str
    ) -> tuple[CmuxSurfaceProcesses, ...]:
        self.calls.append("workspace_processes")
        if self.raises:
            raise RuntimeError("cmux is unreachable")
        return tuple(
            CmuxSurfaceProcesses(
                pane_uuid=f"pane-{surface_uuid}",
                surface_uuid=surface_uuid,
                process_names=tuple("zsh" for _ in self.owned.get(surface_uuid, ())),
                process_ids=self.owned.get(surface_uuid, ()),
            )
            for surface_uuid in self.surfaces.get(workspace_uuid, frozenset())
        )

    def __getattr__(self, name: str):
        raise AssertionError(
            f"the heal reached cmux port method {name!r}; only {READS} are allowed"
        )


def _incident(database: Database) -> CmuxSurfaceBindings:
    """The 2026-09-21 shape: generation 1 replaced (``stale``) by a
    restart-recovery relaunch whose channel trust failed (``lost``),
    while the cell still names the same live session."""

    seed_active_cell(database, register_channel=False)
    bindings = CmuxSurfaceBindings(database=database, events=EventStore(database))
    first = bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-a",
        ref=OLD,
    )
    bindings.record_classic(first.binding_id, SESSION)
    successor = bindings.replace(
        first.binding_id, FAILED_RELAUNCH, reason="surface_missing"
    )
    bindings.mark_lost(successor.binding_id, reason="channel_trust_unconfirmed")
    return bindings


def _heal(
    database: Database,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
    panes: tuple[CmuxSurfaceRef, ...],
    *,
    runs_in: CmuxSurfaceRef | None = None,
    port: PaneProcessPort | None = None,
) -> LeadBindingHeal:
    """The heal over a fake cmux showing ``panes`` as this project's lead
    workspaces. ``runs_in`` is the ONE pane whose own process tree cmux
    attributes the live ``claude`` root to (the first pane by default);
    every other pane keeps only its title and stored resume command, the
    stale metadata the incident left behind."""

    config = tmp_path / "channels" / f"{SESSION}.mcp.json"
    write_channel_config(
        config, session_id=SESSION, cell_id="cell-demo", profile_alias="max-a"
    )
    if runs_in is None and panes:
        runs_in = panes[0]
    if port is None:
        port = PaneProcessPort(
            titles={
                CONSOLE.workspace_uuid: "console",
                **{pane.workspace_uuid: lead_surface_title("demo") for pane in panes},
            },
            surfaces={
                CONSOLE.workspace_uuid: frozenset({CONSOLE.surface_uuid}),
                **{
                    pane.workspace_uuid: frozenset({pane.surface_uuid})
                    for pane in panes
                },
            },
            owned={
                pane.surface_uuid: (
                    (SHELL_PID,) if runs_in is not None and pane == runs_in else (9001,)
                )
                for pane in panes
            },
        )
    seats = PriorBuilderSeats(
        port=port,  # type: ignore[arg-type]
        resume_reader=resume_reader(
            {pane.workspace_uuid: managed_command(SESSION) for pane in panes}
        ),
        processes=process_source(
            (claude_candidate(ROOT_PID, SESSION, ppid=SHELL_PID),)
        ),
        channel_config_path=lambda _session: config,
    )
    return LeadBindingHeal(
        database=database,
        bindings=bindings,
        seats=seats,
        decisions=OperatorDecisions(database),
        port=port,  # type: ignore[arg-type]
        processes=process_source(
            (claude_candidate(ROOT_PID, SESSION, ppid=SHELL_PID),)
        ),
    )


async def _tick(database: Database, heal: LeadBindingHeal) -> None:
    await _run_daemon(
        FakeService(),
        once=True,
        interval=60,
        database=database,
        lead_binding_heal=heal,
    )


@pytest.fixture
def database(tmp_path: Path):
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.mark.asyncio
async def test_app_restart_rebinds_once_to_the_live_pane_without_a_relaunch(
    database: Database, tmp_path: Path
) -> None:
    bindings = _incident(database)
    seed_packets(database)
    port = RecordingPort()
    with pytest.raises(IntakeRefused, match="no active seat binding"):
        await transport(database, bindings, port).deliver(**DELIVER_KWARGS)
    heal = _heal(database, bindings, tmp_path, (RESTARTED,))

    await _tick(database, heal)

    active = bindings.active_lead("cell-demo")
    assert active is not None
    assert (active.ref, active.generation, active.session_id) == (RESTARTED, 3, SESSION)
    assert bindings.is_classic(active.binding_id, SESSION)
    assert lost_lead_bindings(database) == ()
    assert database.scalar("SELECT COUNT(*) FROM operator_decisions") == 0
    # Deliveries work again, addressed to the rebound pane.
    outcome = await transport(database, bindings, port).deliver(**DELIVER_KWARGS)
    assert outcome.status == "announced"
    assert outcome.surface_uuid == RESTARTED.surface_uuid

    # A second tick writes nothing at all.
    before = write_shape(database)
    await _tick(database, heal)
    assert write_shape(database) == before
    assert database.scalar("SELECT COUNT(*) FROM operator_decisions") == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("panes", [(), (RESTARTED, SECOND)], ids=["none", "two"])
async def test_an_unprovable_pane_raises_exactly_one_non_gating_decision(
    database: Database, tmp_path: Path, panes: tuple[CmuxSurfaceRef, ...]
) -> None:
    bindings = _incident(database)
    heal = _heal(database, bindings, tmp_path, panes)

    await _tick(database, heal)
    after_first = write_shape(database)
    await _tick(database, heal)
    await _tick(database, heal)

    assert bindings.active_lead("cell-demo") is None
    rows = database.execute(
        "SELECT issue_id, category, status, question, request_key "
        "FROM operator_decisions"
    ).fetchall()
    assert len(rows) == 1
    (row,) = rows
    assert row["category"] == LOST_LEAD_BINDING_CATEGORY
    assert row["status"] == "pending"
    assert f"rehome-lead --project demo --session {SESSION}" in row["question"]
    facts = database.scalar("SELECT options_json FROM operator_decisions")
    assert "RELAUNCHES" in str(facts)
    # Ticks two and three wrote nothing.
    assert write_shape(database) == after_first
    # Non-gating: the one predicate every work gate shares ignores it.
    assert not issue_has_gating_pending_decision(database, str(row["issue_id"]))
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM operator_decisions WHERE "
            + GATING_PENDING_DECISION_SQL
        )
        == 0
    )


@pytest.mark.asyncio
async def test_a_resolved_decision_is_never_asked_again(
    database: Database, tmp_path: Path
) -> None:
    bindings = _incident(database)
    heal = _heal(database, bindings, tmp_path, ())
    await _tick(database, heal)
    with database.transaction() as connection:
        connection.execute("UPDATE operator_decisions SET status = 'rejected'")

    await _tick(database, heal)

    assert database.scalar("SELECT COUNT(*) FROM operator_decisions") == 1


@pytest.mark.asyncio
async def test_a_restarting_cmux_asks_once_and_the_rebind_withdraws_it(
    database: Database, tmp_path: Path
) -> None:
    """The incident's own trigger: the cmux app is restarting, so it
    ANSWERS the workspace listing with the windows it has restored so
    far -- here, none at all.

    Correction a3492c1f packet 3: the previous round made this a WAIT,
    by testing every active or residual binding in every project
    against the listing. One unrelated stale residual row on the live
    host then made that wait unbounded and filed no decision at all.
    An answer with no pane in it is now what it says: right now no pane
    runs this lead, which is exactly the question worth asking once --
    and the question is withdrawn by the heal itself the moment the
    pane comes back, so a transient restart costs nothing but one
    inbox row that closes itself."""

    bindings = _incident(database)
    restarting = PaneProcessPort(titles={}, surfaces={})
    heal = _heal(database, bindings, tmp_path, (RESTARTED,), port=restarting)

    await _tick(database, heal)

    assert database.scalar("SELECT COUNT(*) FROM operator_decisions") == 1
    assert database.scalar("SELECT status FROM operator_decisions") == "pending"
    assert bindings.active_lead("cell-demo") is None

    # cmux finishes restoring its window tree, the pane included.
    restarting.titles[CONSOLE.workspace_uuid] = "console"
    restarting.surfaces[CONSOLE.workspace_uuid] = frozenset({CONSOLE.surface_uuid})
    restarting.titles[RESTARTED.workspace_uuid] = lead_surface_title("demo")
    restarting.surfaces[RESTARTED.workspace_uuid] = frozenset(
        {RESTARTED.surface_uuid}
    )
    restarting.owned[RESTARTED.surface_uuid] = (SHELL_PID,)

    await _tick(database, heal)

    active = bindings.active_lead("cell-demo")
    assert active is not None
    assert (active.ref, active.session_id) == (RESTARTED, SESSION)
    assert lost_lead_bindings(database) == ()
    # The question closed itself: never a second row, never left pending.
    assert database.scalar("SELECT COUNT(*) FROM operator_decisions") == 1
    assert database.scalar("SELECT status FROM operator_decisions") == "rejected"
    assert database.scalar("SELECT actor FROM operator_decisions") == "harness"


@pytest.mark.asyncio
async def test_a_pane_provable_later_heals_although_the_decision_was_raised(
    database: Database, tmp_path: Path
) -> None:
    """The one decision bounds how often the QUESTION is asked, never
    healing: a binding whose pane becomes provable after the decision
    was raised still rebinds itself, so the exhausted state clears
    without the destructive ``rehome-lead``."""

    bindings = _incident(database)
    # A COMPLETE listing that genuinely holds no lead pane.
    port = PaneProcessPort(
        titles={CONSOLE.workspace_uuid: "console"},
        surfaces={CONSOLE.workspace_uuid: frozenset({CONSOLE.surface_uuid})},
    )
    heal = _heal(database, bindings, tmp_path, (RESTARTED,), port=port)

    await _tick(database, heal)

    assert database.scalar("SELECT COUNT(*) FROM operator_decisions") == 1

    port.titles[RESTARTED.workspace_uuid] = lead_surface_title("demo")
    port.surfaces[RESTARTED.workspace_uuid] = frozenset({RESTARTED.surface_uuid})
    port.owned[RESTARTED.surface_uuid] = (SHELL_PID,)

    await _tick(database, heal)

    active = bindings.active_lead("cell-demo")
    assert active is not None
    assert (active.ref, active.session_id) == (RESTARTED, SESSION)
    assert lost_lead_bindings(database) == ()
    # Still exactly one decision row: the bound is on journal noise.
    assert database.scalar("SELECT COUNT(*) FROM operator_decisions") == 1


def test_status_names_the_lost_binding_with_its_age_and_clearing_command(
    configured_repo: tuple[Path, Path],
) -> None:
    repo_root, state_dir = configured_repo
    state_dir.mkdir(parents=True, exist_ok=True)
    database = Database.open(state_dir / "state.db")
    try:
        _incident(database)
    finally:
        database.close()

    result = invoke(
        [
            "--repo-root",
            str(repo_root),
            "--state-dir",
            str(state_dir),
            "status",
            "--json",
        ]
    )

    assert result.exit_code == 0, result.stderr
    (lost,) = json.loads(result.stdout)["lead_bindings_lost"]
    assert (lost["project_key"], lost["state"], lost["generation"]) == (
        "demo",
        "lost",
        2,
    )
    assert lost["session_id"] == SESSION
    assert isinstance(lost["age_seconds"], int)
    assert lost["clearing_command"].endswith(
        f"rehome-lead --project demo --session {SESSION}"
    )
    assert "RELAUNCHES" in lost["clearing_command_warning"]


def test_a_coordinator_instruction_reaches_a_lead_whose_binding_is_lost(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    database = Database.open(state_dir / "state.db")
    try:
        # No active binding AND no channel registration: the pane and the
        # channel are both gone, exactly as in the incident.
        _incident(database)
    finally:
        database.close()
    base = ["--state-dir", str(state_dir)]
    text = "Stop after the current slice and report branch heads."

    queued = invoke(
        [
            *base,
            "lead-instruct",
            "--project",
            "demo",
            "--text",
            text,
            "--json",
        ]
    )
    assert queued.exit_code == 0, queued.stderr
    packet_id = json.loads(queued.stdout)["packet"]
    assert json.loads(queued.stdout)["status"] == "queued"
    # A retried enqueue of the same text is the same packet.
    again = invoke(
        [*base, "lead-instruct", "--project", "demo", "--text", text, "--json"]
    )
    assert json.loads(again.stdout) == {
        "status": "already_queued",
        "packet": packet_id,
        "project": "demo",
        "session": SESSION,
    }

    poll = invoke([*base, "intake-poll", "--session", SESSION])
    assert poll.exit_code == 0 and poll.stdout, poll.stderr
    reason = json.loads(poll.stdout)["reason"]
    match = re.search(
        r"HERMES_CONTROL_READY ([0-9a-f]{32}) — Harness intake offer ([0-9a-f]{32})",
        reason,
    )
    assert match is not None and match.group(1) == packet_id
    token = match.group(2)

    refused = invoke(
        [*base, "intake-fetch", "--session", SESSION, "--packet", packet_id]
    )
    assert refused.exit_code == 1
    fetched = invoke(
        [*base, "intake-fetch", "--session", SESSION, "--packet", packet_id,
         "--offer", token]
    )
    assert fetched.exit_code == 0, fetched.stderr
    body = json.loads(fetched.stdout)
    assert body["instruction"] == text
    # Provenance the CLI can prove: the verb, not a caller's claim.
    assert body["requester"] == {"role": "coordinator", "via": "lead-instruct"}

    acked = invoke(
        [*base, "intake-ack", "--session", SESSION, "--packet", packet_id,
         "--offer", token]
    )
    assert acked.exit_code == 0, acked.stderr
    database = Database.open(state_dir / "state.db")
    try:
        assert (
            database.scalar(
                "SELECT state FROM control_operations WHERE operation_id = ?",
                (packet_id,),
            )
            == "acknowledged"
        )
        # The instruction text never enters the journal.
        assert (
            database.scalar(
                "SELECT COUNT(*) FROM events WHERE payload_json LIKE ?",
                (f"%{text}%",),
            )
            == 0
        )
    finally:
        database.close()
    # --list-pending needs no --text (it would be ignored).
    pending = invoke(
        [*base, "lead-instruct", "--project", "demo", "--list-pending", "--json"]
    )
    assert pending.exit_code == 0, pending.stderr
    assert json.loads(pending.stdout)["pending"] == []


def test_a_pending_instruction_follows_its_seat_across_a_replacement(
    tmp_path: Path,
) -> None:
    """The runbook's own sequence is `lead-instruct` then `rehome-lead`,
    and a rehome replaces the cell's session in place. The instruction
    is addressed to the SEAT, so the replacement session is offered it
    -- once -- and `--list-pending` keeps showing it until it is
    acknowledged."""

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    database = Database.open(state_dir / "state.db")
    try:
        _incident(database)
    finally:
        database.close()
    base = ["--state-dir", str(state_dir)]
    text = "Checkpoint your children before I re-home you."

    queued = invoke(
        [*base, "lead-instruct", "--project", "demo", "--text", text, "--json"]
    )
    assert queued.exit_code == 0, queued.stderr
    packet_id = json.loads(queued.stdout)["packet"]

    # The rehome's own write: the SAME cell, a replacement session.
    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE project_cells SET session_id = ?, updated_at = ? "
                "WHERE cell_id = ?",
                (REPLACEMENT_SESSION, "2026-09-21T19:00:00+00:00", "cell-demo"),
            )
    finally:
        database.close()

    pending = invoke(
        [*base, "lead-instruct", "--project", "demo", "--list-pending", "--json"]
    )
    listed = json.loads(pending.stdout)
    assert listed["session"] == REPLACEMENT_SESSION
    assert [item["packet"] for item in listed["pending"]] == [packet_id]

    poll = invoke([*base, "intake-poll", "--session", REPLACEMENT_SESSION])
    assert poll.exit_code == 0 and poll.stdout, poll.stderr
    match = re.search(
        r"HERMES_CONTROL_READY ([0-9a-f]{32}) — Harness intake offer ([0-9a-f]{32})",
        json.loads(poll.stdout)["reason"],
    )
    assert match is not None and match.group(1) == packet_id
    token = match.group(2)

    fetched = invoke(
        [*base, "intake-fetch", "--session", REPLACEMENT_SESSION, "--packet",
         packet_id, "--offer", token]
    )
    assert fetched.exit_code == 0, fetched.stderr
    assert json.loads(fetched.stdout)["instruction"] == text

    acked = invoke(
        [*base, "intake-ack", "--session", REPLACEMENT_SESSION, "--packet",
         packet_id, "--offer", token]
    )
    assert acked.exit_code == 0, acked.stderr

    # Exactly once: acknowledged, no longer pending, never re-offered.
    cleared = invoke(
        [*base, "lead-instruct", "--project", "demo", "--list-pending", "--json"]
    )
    assert json.loads(cleared.stdout)["pending"] == []
    database = Database.open(state_dir / "state.db")
    try:
        rows = database.execute(
            "SELECT state, session_id FROM control_operations "
            "WHERE kind = 'coordinator.instruction'"
        ).fetchall()
        assert [(r["state"], r["session_id"]) for r in rows] == [
            ("acknowledged", REPLACEMENT_SESSION)
        ]
        assert (
            database.scalar(
                "SELECT COUNT(*) FROM lead_intake_deliveries "
                "WHERE packet_id = ? AND state = 'delivered'",
                (packet_id,),
            )
            == 1
        )
    finally:
        database.close()


def test_an_instruction_carries_no_self_asserted_requester(tmp_path: Path) -> None:
    """Any process that can run the CLI can run ``lead-instruct``, so the
    verb records the fixed role it is FOR and refuses to record a role
    the caller merely asserts; an oversized text is refused whole."""

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    database = Database.open(state_dir / "state.db")
    try:
        _incident(database)
    finally:
        database.close()
    base = ["--state-dir", str(state_dir)]

    claimed = invoke(
        [*base, "lead-instruct", "--project", "demo", "--text", "do this",
         "--requester-role", "operator", "--json"]
    )
    assert claimed.exit_code != 0

    huge = invoke(
        [*base, "lead-instruct", "--project", "demo", "--text", "x" * 8001,
         "--json"]
    )
    assert huge.exit_code == 1
    assert json.loads(huge.stdout)["error"] == "text_too_long"

    missing = invoke([*base, "lead-instruct", "--project", "demo", "--json"])
    assert missing.exit_code == 1
    assert json.loads(missing.stdout)["error"] == "empty_text"

    database = Database.open(state_dir / "state.db")
    try:
        assert (
            database.scalar(
                "SELECT COUNT(*) FROM control_operations "
                "WHERE kind = 'coordinator.instruction'"
            )
            == 0
        )
    finally:
        database.close()


def test_every_other_packet_keeps_the_channel_registration_precondition(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    database = Database.open(state_dir / "state.db")
    try:
        _incident(database)
        seed_packets(database)
    finally:
        database.close()

    poll = invoke(["--state-dir", str(state_dir), "intake-poll", "--session", SESSION])

    assert poll.exit_code == 0 and poll.stdout == ""


@pytest.mark.asyncio
async def test_a_pane_that_does_not_run_the_session_is_never_bound(
    database: Database, tmp_path: Path
) -> None:
    """The wrong-pane case the title and the stored resume command alone
    cannot tell apart: a workspace still titled ``demo lead`` whose own
    ``claude`` died, while the session was resumed somewhere cmux does
    not own (the operator's own terminal, another checkout's seat). The
    host-wide argv scan still finds exactly one live root naming the
    session; cmux attributes it to no pane. Nothing is bound."""

    bindings = _incident(database)
    port = PaneProcessPort(
        titles={RESTARTED.workspace_uuid: lead_surface_title("demo")},
        surfaces={RESTARTED.workspace_uuid: frozenset({RESTARTED.surface_uuid})},
        # The pane's own tree: an idle shell, unrelated to ROOT_PID.
        owned={RESTARTED.surface_uuid: (7777,)},
    )
    heal = _heal(database, bindings, tmp_path, (RESTARTED,), port=port)

    await _tick(database, heal)

    assert bindings.active_lead("cell-demo") is None
    assert len(lost_lead_bindings(database)) == 1
    question = database.scalar("SELECT question FROM operator_decisions")
    assert "not in the candidate pane's own process tree" in str(question)
    assert f"rehome-lead --project demo --session {SESSION}" in str(question)
    # Pure reads only: the heal never typed into, closed or respawned it.
    assert set(port.calls) <= set(READS)


@pytest.mark.asyncio
async def test_a_pane_cmux_attributes_no_process_to_is_never_bound(
    database: Database, tmp_path: Path
) -> None:
    bindings = _incident(database)
    port = PaneProcessPort(
        titles={RESTARTED.workspace_uuid: lead_surface_title("demo")},
        surfaces={RESTARTED.workspace_uuid: frozenset({RESTARTED.surface_uuid})},
        owned={RESTARTED.surface_uuid: ()},
    )

    await _tick(database, _heal(database, bindings, tmp_path, (RESTARTED,), port=port))

    assert bindings.active_lead("cell-demo") is None
    assert "no live process to the candidate pane" in str(
        database.scalar("SELECT question FROM operator_decisions")
    )


@pytest.mark.asyncio
async def test_an_unreadable_pane_process_read_waits_and_asks_nothing(
    database: Database, tmp_path: Path
) -> None:
    """cmux unreachable proves nothing either way: the tick writes
    nothing and never spends the one decision, so the next tick -- once
    cmux answers -- still rebinds."""

    bindings = _incident(database)
    before = write_shape(database)
    unreachable = PaneProcessPort(
        titles={RESTARTED.workspace_uuid: lead_surface_title("demo")},
        surfaces={RESTARTED.workspace_uuid: frozenset({RESTARTED.surface_uuid})},
        raises=True,
    )

    await _tick(
        database, _heal(database, bindings, tmp_path, (RESTARTED,), port=unreachable)
    )

    assert write_shape(database) == before
    assert database.scalar("SELECT COUNT(*) FROM operator_decisions") == 0

    await _tick(database, _heal(database, bindings, tmp_path, (RESTARTED,)))

    active = bindings.active_lead("cell-demo")
    assert active is not None and active.ref == RESTARTED


@pytest.mark.asyncio
async def test_a_staged_rotation_replacement_is_never_raced_into_two_active_bindings(
    database: Database, tmp_path: Path
) -> None:
    """A rotation stages a REPLACEMENT session for the same cell while
    the incumbent's binding reads ``lost`` (the live incident's shape).
    The heal never competes with it: the staged residual takes the cell
    out of the lost listing entirely, and even if it appeared after that
    read, the binding CAS refuses -- ``cmux_bindings_single_active_lead``
    (migration 0129) makes two active lead bindings for one cell
    impossible, and the heal then waits instead of spending its one
    decision on a race the rotation won."""

    bindings = _incident(database)
    intent = bindings.record_intent(
        project_key="demo",
        cell_id="cell-demo",
        session_id=REPLACEMENT_SESSION,
        profile_alias="max-b",
    )
    staged = bindings.bind_intent(intent.intent_id, ref=REPLACEMENT)
    assert staged.state == "residual"

    assert lost_lead_bindings(database) == ()
    before = write_shape(database)
    await _tick(database, _heal(database, bindings, tmp_path, (RESTARTED,)))
    assert write_shape(database) == before
    assert database.scalar("SELECT COUNT(*) FROM operator_decisions") == 0

    # The rotation wins the promotion; the heal's own write is refused.
    promoted = bindings.activate_residual(staged.binding_id)
    assert promoted.state == "active"
    with pytest.raises(CmuxBindingConflict):
        bindings.bind_lead(
            project_key="demo",
            cell_id="cell-demo",
            session_id=SESSION,
            profile_alias="max-a",
            ref=RESTARTED,
        )
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM cmux_surface_bindings WHERE cell_id = 'cell-demo' "
            "AND role = 'lead' AND state = 'active'"
        )
        == 1
    )


@pytest.mark.asyncio
async def test_the_lost_binding_decision_holds_no_dispatch(
    database: Database, tmp_path: Path
) -> None:
    """INFRA-402's own dispatch seam: with the heal's pending decision on
    the books the project's runnable ranking and replenishment targets
    are byte-identical to having no decision at all."""

    from hermes_orchestrator.project_driver import batch_status, replenishment_targets
    from tests.test_project_driver import NOW, seed_issue

    seed_issue(database, "INFRA-1")
    baseline = batch_status(database, "demo", now=NOW, slot_limit=6)
    baseline_targets = replenishment_targets(database, "demo", now=NOW, slot_limit=6)
    bindings = _incident(database)

    await _tick(database, _heal(database, bindings, tmp_path, ()))

    assert (
        database.scalar(
            "SELECT COUNT(*) FROM operator_decisions WHERE category = ? "
            "AND status = 'pending'",
            (LOST_LEAD_BINDING_CATEGORY,),
        )
        == 1
    )
    status = batch_status(database, "demo", now=NOW, slot_limit=6)
    assert status == baseline
    assert status.runnable == ("INFRA-1",) and status.blocker is None
    assert (
        replenishment_targets(database, "demo", now=NOW, slot_limit=6)
        == baseline_targets
        == ("INFRA-1",)
    )


def test_the_lost_binding_decision_holds_no_candidate_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-402's own submit seam, unchanged: candidate submit publishes
    twice with the heal's decision pending exactly as with none."""

    from tests.test_cli import _infra_402_publication_run

    baseline = _infra_402_publication_run(
        tmp_path / "a", monkeypatch, command="submit", category="absent"
    )
    informed = _infra_402_publication_run(
        tmp_path / "b",
        monkeypatch,
        command="submit",
        category=LOST_LEAD_BINDING_CATEGORY,
    )

    assert baseline["exit_codes"] == [0, 0], baseline["stderr"]
    assert informed["exit_codes"] == [0, 0], informed["stderr"]
    for key in ("payloads", "deliveries", "manifests", "shape"):
        assert informed[key] == baseline[key], key


#: The session the live incident's NEWEST lead binding names -- a
#: session that is gone. The cell itself is active on another one.
DEAD_SESSION = "69fde359-d3cc-498f-b393-25de98a62115"
#: The pane that dead binding was minted at.
DEAD_PANE = CmuxSurfaceRef(
    workspace_uuid="12341234-1234-4234-8234-123412341234",
    surface_uuid="43214321-4321-4321-8321-432143214321",
)


def _live_shape(database: Database) -> tuple[CmuxSurfaceBindings, str]:
    """EXACTLY the shape read (read-only) off the live host on
    2026-09-21, the incident this issue was prioritised for: cell
    ``fcf9f909`` is ``active`` on session ``dd1dd2b4`` while its lead
    bindings run generation 6 ``closed`` naming session ``69fde359``
    (gone), then 5 ``lost``, 4 ``stale``, 3 ``lost`` naming
    ``dd1dd2b4`` itself.

    Here: generation 1 ``stale``, 2 ``lost``, 3 ``lost`` naming the
    cell's own session, and the newest, 4, ``closed`` naming a session
    that no longer exists. Returns the bindings and the newest
    binding's id."""

    bindings = _incident(database)
    third = bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-a",
        ref=SECOND,
    )
    bindings.mark_lost(third.binding_id, reason="channel_trust_unconfirmed")
    newest = bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=DEAD_SESSION,
        profile_alias="max-a",
        ref=DEAD_PANE,
    )
    bindings.mark_closed(newest.binding_id, reason="seat_rotated")
    return bindings, newest.binding_id


@pytest.mark.asyncio
async def test_the_live_shape_a_newest_closed_binding_of_a_dead_session_heals(
    database: Database, tmp_path: Path
) -> None:
    """Correction a3492c1f packet 2: the first detector required the
    NEWEST lead binding to be ``lost``/``stale`` AND to name the cell's
    own session, so the live cell -- newest binding ``closed``, naming a
    session that is gone -- was invisible to it: no listing, no rebind,
    no decision, and ``status`` silent. It was a SECOND detector that
    disagreed with main's own chain (``role_reconcile``), which reads
    the newest binding of ANY state and did see this cell. There is one
    rule now, and it lives where main's already did."""

    from hermes_orchestrator.role_reconcile import lead_surface_binding

    bindings, newest_id = _live_shape(database)

    # The one shared rule: this is the binding the cell's identity rests
    # on, for the drift chain and for the heal alike.
    surface = lead_surface_binding(
        database, cell_id="cell-demo", lane_role="development"
    )
    assert surface is not None
    assert str(surface["binding_id"]) == newest_id
    assert str(surface["state"]) == "closed"

    (lost,) = lost_lead_bindings(database)
    assert lost.binding_id == newest_id
    assert (lost.state, lost.generation) == ("closed", 4)
    # The CELL's own live session, never the dead one the binding names:
    # the heal rebinds the seat that is actually running.
    assert lost.session_id == SESSION
    assert lost.profile_alias == "max-a"
    assert f"rehome-lead --project demo --session {SESSION}" in lost.clearing_command

    await _tick(database, _heal(database, bindings, tmp_path, (RESTARTED,)))

    active = bindings.active_lead("cell-demo")
    assert active is not None
    assert (active.ref, active.session_id, active.generation) == (RESTARTED, SESSION, 5)
    assert lost_lead_bindings(database) == ()
    assert database.scalar("SELECT COUNT(*) FROM operator_decisions") == 0

@pytest.mark.asyncio
async def test_an_unrelated_residual_binding_never_blocks_this_cell(
    database: Database, tmp_path: Path
) -> None:
    """Correction a3492c1f packet 3: the previous round's completeness
    guard waited whenever ANY active or residual binding in ANY project
    named a workspace cmux does not list. The live host has exactly one
    such row (an `pr2` lead residual from 2026-09-18), so every tick
    answered "cmux has not restored 1 workspace(s) this harness still
    binds" and the one decision acceptance 1 promises was never
    filed."""

    bindings = _incident(database)
    columns = [
        str(row["name"])
        for row in database.execute(
            "PRAGMA table_info(cmux_surface_bindings)"
        ).fetchall()
    ]
    source = dict(
        database.execute(
            "SELECT * FROM cmux_surface_bindings WHERE role = 'lead' "
            "ORDER BY generation DESC LIMIT 1"
        ).fetchone()
    )
    source.update(
        binding_id="unrelated-residual",
        project_key="other",
        cell_id="cell-other",
        state="residual",
        session_id="12121212-1212-4121-8121-121212121212",
        workspace_uuid="ea0eb6cb-0000-4000-8000-000000000000",
        surface_uuid="ea0eb6cb-1111-4111-8111-111111111111",
    )
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO cmux_surface_bindings({names}) VALUES ({marks})".format(
                names=",".join(columns), marks=",".join("?" * len(columns))
            ),
            [source[name] for name in columns],
        )

    heal = _heal(database, bindings, tmp_path, ())
    outcomes = await heal.tick()

    assert [outcome.outcome for outcome in outcomes] == ["decision_raised"]
    assert outcomes[0].detail == "no live lead pane names this session"
    assert database.scalar("SELECT COUNT(*) FROM operator_decisions") == 1


@pytest.mark.asyncio
async def test_a_transient_process_scan_failure_waits_and_never_asks(
    database: Database, tmp_path: Path
) -> None:
    """Correction a3492c1f packet 3: a transient failure to read the
    process table is exactly the case the ONE decision must not be
    spent on. The pane is there and names this session; only the
    liveness scan failed, so the tick waits, and the next tick -- with
    a readable process table -- rebinds with nothing asked."""

    bindings = _incident(database)
    config = tmp_path / "channels" / f"{SESSION}.mcp.json"
    write_channel_config(
        config, session_id=SESSION, cell_id="cell-demo", profile_alias="max-a"
    )
    port = PaneProcessPort(
        titles={RESTARTED.workspace_uuid: lead_surface_title("demo")},
        surfaces={RESTARTED.workspace_uuid: frozenset({RESTARTED.surface_uuid})},
        owned={RESTARTED.surface_uuid: (SHELL_PID,)},
    )

    def broken_process_table():
        raise OSError("ps timed out")

    heal = LeadBindingHeal(
        database=database,
        bindings=bindings,
        seats=PriorBuilderSeats(
            port=port,  # type: ignore[arg-type]
            resume_reader=resume_reader(
                {RESTARTED.workspace_uuid: managed_command(SESSION)}
            ),
            processes=broken_process_table,
            channel_config_path=lambda _session: config,
        ),
        decisions=OperatorDecisions(database),
        port=port,  # type: ignore[arg-type]
        processes=process_source(
            (claude_candidate(ROOT_PID, SESSION, ppid=SHELL_PID),)
        ),
    )

    before = write_shape(database)
    (outcome,) = await heal.tick()

    assert outcome.outcome == "waiting"
    assert "process_scan_failed" in outcome.detail
    # A wait writes nothing and asks nothing.
    assert write_shape(database) == before
    assert database.scalar("SELECT COUNT(*) FROM operator_decisions") == 0

    (healed,) = await _heal(database, bindings, tmp_path, (RESTARTED,)).tick()
    assert healed.outcome == "rebound"
    assert database.scalar("SELECT COUNT(*) FROM operator_decisions") == 0


@pytest.mark.asyncio
async def test_a_rebind_withdraws_the_question_it_already_asked(
    database: Database, tmp_path: Path
) -> None:
    """Correction a3492c1f packet 3(c): after a rebind the
    ``lead_binding_lost`` decision stayed ``pending`` forever, asking a
    human to relaunch a lead that had already healed -- its own facts
    told the operator to reject it. The heal withdraws its own
    question the moment it is moot; the actor is the harness, never the
    operator."""

    bindings = _incident(database)
    await _tick(database, _heal(database, bindings, tmp_path, ()))
    asked = database.execute(
        "SELECT decision_id, status, actor FROM operator_decisions"
    ).fetchall()
    assert len(asked) == 1 and str(asked[0]["status"]) == "pending"

    await _tick(database, _heal(database, bindings, tmp_path, (RESTARTED,)))

    assert bindings.active_lead("cell-demo") is not None
    (row,) = database.execute(
        "SELECT decision_id, status, actor, answer, applied_at "
        "FROM operator_decisions"
    ).fetchall()
    assert str(row["decision_id"]) == str(asked[0]["decision_id"])
    assert str(row["status"]) == "rejected"
    assert str(row["actor"]) == "harness"
    assert "rebound" in str(row["answer"])
    assert str(row["applied_at"])
    # Nothing is asked again, and nothing else changed on the next tick.
    before = write_shape(database)
    await _tick(database, _heal(database, bindings, tmp_path, (RESTARTED,)))
    assert write_shape(database) == before
    assert database.scalar("SELECT COUNT(*) FROM operator_decisions") == 1
