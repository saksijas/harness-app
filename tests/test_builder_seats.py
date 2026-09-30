from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from hermes_orchestrator.builder_seats import (
    BuilderSeatRetirementRefused,
    PriorBuilderSeat,
    PriorBuilderSeats,
    RetireDuplicateBuilderSeat,
    builder_references,
    lead_surface_title,
    read_managed_channel_identity,
    session_id_from_resume_command,
)
from hermes_orchestrator.cmux import CmuxSurfaceRef
from hermes_orchestrator.db import Database
from hermes_orchestrator.lead_restart import build_cli_resume_reader
from hermes_orchestrator.process_identity import ProcessCandidate

SESSION_A = "aaaaaaaa-1111-4222-8333-444444444444"
SESSION_B = "bbbbbbbb-1111-4222-8333-444444444444"
WORKSPACE_A = "aaaaaaaa-2222-4333-8444-555555555555"
WORKSPACE_B = "bbbbbbbb-2222-4333-8444-555555555555"
SURFACE_A = "aaaaaaaa-3333-4444-8555-666666666666"
SURFACE_B = "bbbbbbbb-3333-4444-8555-666666666666"


def managed_command(session_id: str) -> str:
    """The production managed resume command shape
    (``cmux_surfaces.compose_managed_resume_command`` / see
    ``tests/test_channel_restore.py::Fixture.managed_command``)."""

    return (
        "env CMUX_CLAUDE_HOOKS_DISABLED=1 "
        "CMUX_CLAUDE_HOOK_CMUX_BIN=/opt/homebrew/bin/cmux "
        f"claude --resume {session_id} --dangerously-skip-permissions "
        "--append-system-prompt-file /state/prompts/claude-lead.md "
        "--mcp-config /state/channels/config.json "
        "--dangerously-load-development-channels server:hermes-control"
    )


def live_cmux_resume_binding(cwd: str, session_id: str) -> str:
    """The unmanaged ``agent-hook`` resume shape cmux itself can store
    (see ``tests/test_channel_restore.py::live_cmux_resume_binding``):
    the session id is nested inside a single shell-quoted argument, not
    a top-level ``--resume``/UUID token pair."""

    return (
        f"cd -- '{cwd}' 2>/dev/null || [ ! -d '{cwd}' ] && "
        '/bin/sh -c \'"$([ -x "${CMUX_CLAUDE_WRAPPER_SHIM:-}" ] && '
        "printf '\\''%s'\\'' \"$CMUX_CLAUDE_WRAPPER_SHIM\" || printf claude)\" "
        f"'\\''--resume'\\'' '\\''{session_id}'\\'' "
        "'\\''--permission-mode'\\'' '\\''bypassPermissions'\\'''"
    )


class FakePort:
    """A ``CmuxControlPort`` double exposing only the metadata reads and
    the single write this module ever calls."""

    def __init__(
        self,
        *,
        titles: dict[str, str] | None = None,
        surfaces: dict[str, frozenset[str]] | None = None,
    ) -> None:
        self.titles: dict[str, str] = dict(titles or {})
        self.surfaces: dict[str, frozenset[str]] = dict(surfaces or {})
        self.closed: list[str] = []

    async def workspace_titles(self) -> dict[str, str]:
        return dict(self.titles)

    async def workspace_surface_uuids(self, workspace_uuid: str) -> frozenset[str]:
        return self.surfaces.get(workspace_uuid, frozenset())

    async def close_workspace(self, workspace_uuid: str) -> None:
        self.closed.append(workspace_uuid)
        self.titles.pop(workspace_uuid, None)
        self.surfaces.pop(workspace_uuid, None)


def write_channel_config(
    path: Path,
    *,
    session_id: str,
    cell_id: str,
    profile_alias: str,
    generation: int | str = 1,
) -> None:
    """The exact ``ChannelLauncher.generate`` JSON shape (see
    ``channel_hub.py``), trimmed to the fields
    ``read_managed_channel_identity`` inspects.

    ``generation`` (INFRA-303, Sol correction 13d6e8dd C02) defaults to
    ``1`` -- every existing caller keeps writing exactly what it always
    has -- but accepts a higher int (a surviving generation greater
    than 1) or an arbitrary string (an unparsable/malformed value, to
    prove ``read_managed_channel_identity`` fails generation closed to
    ``None`` without touching ``cell_id``/``profile_alias``)."""

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "hermes-control": {
                        "type": "stdio",
                        "command": "/usr/bin/node",
                        "args": ["/opt/hermes-control/dist/main.js"],
                        "env": {
                            "HERMES_CONTROL_SOCKET": "/state/hub.sock",
                            "HERMES_CONTROL_PROJECT": "pr2",
                            "HERMES_CONTROL_CELL": cell_id,
                            "HERMES_CONTROL_SESSION": session_id,
                            "HERMES_CONTROL_PROFILE": profile_alias,
                            "HERMES_CONTROL_GENERATION": str(generation),
                            "HERMES_CONTROL_CAPABILITY_FILE": "/state/cap.json",
                        },
                    }
                }
            }
        )
    )


def resume_reader(commands: dict[str, str]):
    def _read(ref: CmuxSurfaceRef) -> str | None:
        return commands.get(ref.workspace_uuid)

    return _read


def process_source(candidates: tuple[ProcessCandidate, ...]):
    def _source() -> tuple[ProcessCandidate, ...]:
        return candidates

    return _source


def claude_candidate(pid: int, session_id: str, ppid: int = 1) -> ProcessCandidate:
    return ProcessCandidate(
        pid=pid,
        ppid=ppid,
        argv=("claude", "--resume", session_id, "--dangerously-skip-permissions"),
    )


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def events_for(database: Database, event_type: str) -> list[dict]:
    rows = database.execute(
        "SELECT payload_json FROM events WHERE event_type = ? ORDER BY sequence",
        (event_type,),
    ).fetchall()
    return [json.loads(str(row["payload_json"])) for row in rows]


# ---------------------------------------------------------------------
# session_id_from_resume_command
# ---------------------------------------------------------------------


def test_session_id_from_resume_command_managed_shape() -> None:
    assert session_id_from_resume_command(managed_command(SESSION_A)) == SESSION_A


def test_session_id_from_resume_command_plain_shape() -> None:
    command = f"claude --session-id {SESSION_A} --dangerously-skip-permissions"
    assert session_id_from_resume_command(command) == SESSION_A


def test_session_id_from_resume_command_rejects_nested_shell_wrapper() -> None:
    # The session id is present in the string but not as a top-level
    # --resume/--session-id token pair -- it must never match.
    command = live_cmux_resume_binding("/repos/demo", SESSION_A)
    assert session_id_from_resume_command(command) is None


def test_session_id_from_resume_command_rejects_non_uuid_token() -> None:
    assert session_id_from_resume_command("claude --resume not-a-uuid") is None


def test_session_id_from_resume_command_rejects_unparsable_command() -> None:
    assert session_id_from_resume_command("claude --resume 'unterminated") is None


# ---------------------------------------------------------------------
# PriorBuilderSeats.discover
# ---------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("project_key", ["agent-orchestration", "pr2"])
async def test_discover_finds_the_project_titled_live_seat(project_key: str) -> None:
    port = FakePort(
        titles={
            WORKSPACE_A: lead_surface_title(project_key),
            WORKSPACE_B: lead_surface_title("some-other-project"),
        },
        surfaces={WORKSPACE_A: frozenset({SURFACE_A})},
    )
    reader = resume_reader({WORKSPACE_A: managed_command(SESSION_A)})
    seats = PriorBuilderSeats(
        port=port,
        resume_reader=reader,
        processes=process_source((claude_candidate(4242, SESSION_A),)),
    )

    found = await seats.discover(project_key)

    assert found == (
        PriorBuilderSeat(
            project_key=project_key,
            workspace_uuid=WORKSPACE_A,
            surface_uuid=SURFACE_A,
            title=lead_surface_title(project_key),
            session_id=SESSION_A,
            resume_command=managed_command(SESSION_A),
            seat_pid=4242,
            live=True,
            reason="",
            cell_id=None,
            profile_alias=None,
            outcome="live",
        ),
    )


@pytest.mark.asyncio
async def test_discover_ignores_other_titles_and_other_projects() -> None:
    port = FakePort(
        titles={
            WORKSPACE_A: "agent-orchestration lead",
            WORKSPACE_B: "agent-orchestration",  # not the exact lead title
        },
    )
    seats = PriorBuilderSeats(
        port=port, resume_reader=resume_reader({}), processes=process_source(())
    )

    found = await seats.discover("pr2")

    assert found == ()


@pytest.mark.asyncio
async def test_discover_finds_both_the_current_scheme_and_legacy_titled_seats() -> (
    None
):
    """INFRA-505: discovery accepts the current ``[<short id>] Builder``
    title alongside the legacy ``<project_key> lead`` title, so a seat
    launched before the operator naming scheme AND one launched after
    it are both recovered -- two distinct live workspaces, over the
    real ``workspace_titles``/``workspace_surface_uuids`` cmux listing
    shape (never a mock of the title function itself)."""

    port = FakePort(
        titles={
            WORKSPACE_A: "[AO] Builder",
            WORKSPACE_B: "agent-orchestration lead",
        },
        surfaces={
            WORKSPACE_A: frozenset({SURFACE_A}),
            WORKSPACE_B: frozenset({SURFACE_B}),
        },
    )
    reader = resume_reader(
        {
            WORKSPACE_A: managed_command(SESSION_A),
            WORKSPACE_B: managed_command(SESSION_B),
        }
    )
    seats = PriorBuilderSeats(
        port=port,
        resume_reader=reader,
        processes=process_source(
            (
                claude_candidate(4242, SESSION_A),
                claude_candidate(4343, SESSION_B),
            )
        ),
        project_short_ids={"agent-orchestration": "AO"},
    )

    found = await seats.discover("agent-orchestration")

    assert {seat.workspace_uuid for seat in found} == {WORKSPACE_A, WORKSPACE_B}
    assert {seat.title for seat in found} == {
        "[AO] Builder",
        "agent-orchestration lead",
    }
    assert all(seat.live for seat in found)


@pytest.mark.asyncio
async def test_discover_finds_a_seat_labeled_with_either_rotation_phase_suffix() -> (
    None
):
    """INFRA-281: an INFRA-302 staged visible-takeover cosmetically
    relabels the live workspace while a rotation is in flight -- the
    staged replacement's pane is titled "... (starting replacement)"
    and the still-active incumbent's pane is titled "... (retiring)"
    (``cmux_surfaces.seat_phase_title``/``CmuxLeadSeater.stage``).
    Discovery must still find BOTH under ``lead_surface_titles``, the
    exact same matching a plain unrotated title gets, never treat a
    mid-rotation seat as an unrelated/foreign workspace."""

    from hermes_orchestrator.cmux_surfaces import (
        RETIRING_PHASE,
        STARTING_REPLACEMENT_PHASE,
        seat_phase_title,
    )

    port = FakePort(
        titles={
            WORKSPACE_A: seat_phase_title(
                lead_surface_title("agent-orchestration"), RETIRING_PHASE
            ),
            WORKSPACE_B: seat_phase_title(
                lead_surface_title("agent-orchestration"), STARTING_REPLACEMENT_PHASE
            ),
        },
        surfaces={
            WORKSPACE_A: frozenset({SURFACE_A}),
            WORKSPACE_B: frozenset({SURFACE_B}),
        },
    )
    reader = resume_reader(
        {
            WORKSPACE_A: managed_command(SESSION_A),
            WORKSPACE_B: managed_command(SESSION_B),
        }
    )
    seats = PriorBuilderSeats(
        port=port,
        resume_reader=reader,
        processes=process_source(
            (
                claude_candidate(4242, SESSION_A),
                claude_candidate(4343, SESSION_B),
            )
        ),
    )

    found = await seats.discover("agent-orchestration")

    assert {seat.workspace_uuid for seat in found} == {WORKSPACE_A, WORKSPACE_B}
    assert all(seat.live for seat in found)


@pytest.mark.asyncio
async def test_discover_skips_a_candidate_with_no_resume_command() -> None:
    port = FakePort(
        titles={WORKSPACE_A: "pr2 lead"},
        surfaces={WORKSPACE_A: frozenset({SURFACE_A})},
    )
    seats = PriorBuilderSeats(
        port=port, resume_reader=resume_reader({}), processes=process_source(())
    )

    assert await seats.discover("pr2") == ()


@pytest.mark.asyncio
async def test_discover_marks_a_dead_session_not_live() -> None:
    port = FakePort(
        titles={WORKSPACE_A: "pr2 lead"},
        surfaces={WORKSPACE_A: frozenset({SURFACE_A})},
    )
    seats = PriorBuilderSeats(
        port=port,
        resume_reader=resume_reader({WORKSPACE_A: managed_command(SESSION_A)}),
        processes=process_source(()),  # nothing live
    )

    found = await seats.discover("pr2")

    assert found == (
        PriorBuilderSeat(
            project_key="pr2",
            workspace_uuid=WORKSPACE_A,
            surface_uuid=SURFACE_A,
            title="pr2 lead",
            session_id=SESSION_A,
            resume_command=managed_command(SESSION_A),
            seat_pid=None,
            live=False,
            reason="no_live_root",
            cell_id=None,
            profile_alias=None,
            outcome="absent",
        ),
    )


@pytest.mark.asyncio
async def test_discover_marks_ambiguous_live_roots_not_live() -> None:
    port = FakePort(
        titles={WORKSPACE_A: "pr2 lead"},
        surfaces={WORKSPACE_A: frozenset({SURFACE_A})},
    )
    # Two unrelated live claude roots for the same session -- genuine
    # ambiguity, never resolved by guessing.
    candidates = (
        claude_candidate(111, SESSION_A, ppid=1),
        claude_candidate(222, SESSION_A, ppid=1),
    )
    seats = PriorBuilderSeats(
        port=port,
        resume_reader=resume_reader({WORKSPACE_A: managed_command(SESSION_A)}),
        processes=process_source(candidates),
    )

    found = await seats.discover("pr2")

    assert found == (
        PriorBuilderSeat(
            project_key="pr2",
            workspace_uuid=WORKSPACE_A,
            surface_uuid=SURFACE_A,
            title="pr2 lead",
            session_id=SESSION_A,
            resume_command=managed_command(SESSION_A),
            seat_pid=None,
            live=False,
            reason="ambiguous_live_roots:2",
            cell_id=None,
            profile_alias=None,
            outcome="ambiguous",
        ),
    )


@pytest.mark.asyncio
async def test_discover_marks_scan_failure_unknown() -> None:
    port = FakePort(
        titles={WORKSPACE_A: "pr2 lead"},
        surfaces={WORKSPACE_A: frozenset({SURFACE_A})},
    )

    def _raising_source() -> tuple[ProcessCandidate, ...]:
        raise OSError("process table unavailable")

    seats = PriorBuilderSeats(
        port=port,
        resume_reader=resume_reader({WORKSPACE_A: managed_command(SESSION_A)}),
        processes=_raising_source,
    )

    found = await seats.discover("pr2")

    assert found == (
        PriorBuilderSeat(
            project_key="pr2",
            workspace_uuid=WORKSPACE_A,
            surface_uuid=SURFACE_A,
            title="pr2 lead",
            session_id=SESSION_A,
            resume_command=managed_command(SESSION_A),
            seat_pid=None,
            live=False,
            reason="process_scan_failed",
            cell_id=None,
            profile_alias=None,
            outcome="unknown",
        ),
    )


# ---------------------------------------------------------------------
# PriorBuilderSeats.discover -- surface topology (Sol correction
# 32d4c11f/C08): a workspace must resolve to EXACTLY one surface before
# any resume read is attempted.
# ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_discover_split_surfaces_refuses_ambiguous() -> None:
    port = FakePort(
        titles={WORKSPACE_A: "pr2 lead"},
        surfaces={WORKSPACE_A: frozenset({SURFACE_A, SURFACE_B})},
    )
    calls: list[CmuxSurfaceRef] = []

    def _reader(ref: CmuxSurfaceRef) -> str | None:
        calls.append(ref)
        return managed_command(SESSION_A)

    seats = PriorBuilderSeats(
        port=port, resume_reader=_reader, processes=process_source(())
    )

    found = await seats.discover("pr2")

    assert found == (
        PriorBuilderSeat(
            project_key="pr2",
            workspace_uuid=WORKSPACE_A,
            surface_uuid="",
            title="pr2 lead",
            session_id="",
            resume_command="",
            seat_pid=None,
            live=False,
            reason="surface_topology:2",
            cell_id=None,
            profile_alias=None,
            outcome="ambiguous",
        ),
    )
    assert calls == []


@pytest.mark.asyncio
async def test_discover_zero_surfaces_refuses_ambiguous() -> None:
    port = FakePort(titles={WORKSPACE_A: "pr2 lead"}, surfaces={})
    calls: list[CmuxSurfaceRef] = []

    def _reader(ref: CmuxSurfaceRef) -> str | None:
        calls.append(ref)
        return managed_command(SESSION_A)

    seats = PriorBuilderSeats(
        port=port, resume_reader=_reader, processes=process_source(())
    )

    found = await seats.discover("pr2")

    assert len(found) == 1
    assert found[0].outcome == "ambiguous"
    assert found[0].reason == "surface_topology:0"
    assert calls == []


@pytest.mark.asyncio
async def test_discover_split_surfaces_never_sends_an_empty_surface_argument() -> None:
    """C08's production-shaped guard: over the REAL ``cmux surface
    resume get`` argv builder (``build_cli_resume_reader``), a split
    lead workspace must never trigger a ``--surface ''`` lookup."""

    port = FakePort(
        titles={WORKSPACE_A: "pr2 lead"},
        surfaces={WORKSPACE_A: frozenset({SURFACE_A, SURFACE_B})},
    )
    seen: list[list[str]] = []

    class _Result:
        returncode = 0
        stdout = "null"
        stderr = ""

    def _runner(argv: list[str]) -> _Result:
        seen.append(argv)
        return _Result()

    reader = build_cli_resume_reader(["cmux"], runner=_runner)  # type: ignore[arg-type]
    seats = PriorBuilderSeats(
        port=port, resume_reader=reader, processes=process_source(())
    )

    found = await seats.discover("pr2")

    assert len(found) == 1
    assert found[0].outcome == "ambiguous"
    assert found[0].surface_uuid == ""
    assert seen == []  # the CLI runner is never invoked


@pytest.mark.asyncio
async def test_discover_single_surface_sends_the_concrete_surface_argument() -> None:
    """The companion, healthy-topology half of the same guard: exactly
    one surface DOES reach the production reader, with the real surface
    uuid -- never an empty string -- as the ``--surface`` value."""

    port = FakePort(
        titles={WORKSPACE_A: "pr2 lead"},
        surfaces={WORKSPACE_A: frozenset({SURFACE_A})},
    )
    seen: list[list[str]] = []

    class _Result:
        returncode = 0
        stdout = json.dumps({"shell": managed_command(SESSION_A)})
        stderr = ""

    def _runner(argv: list[str]) -> _Result:
        seen.append(argv)
        return _Result()

    reader = build_cli_resume_reader(["cmux"], runner=_runner)  # type: ignore[arg-type]
    seats = PriorBuilderSeats(
        port=port, resume_reader=reader, processes=process_source(())
    )

    found = await seats.discover("pr2")

    assert len(found) == 1
    assert found[0].session_id == SESSION_A
    assert found[0].surface_uuid == SURFACE_A
    assert seen == [
        [
            "cmux",
            "surface",
            "resume",
            "get",
            "--json",
            "--workspace",
            WORKSPACE_A,
            "--surface",
            SURFACE_A,
        ]
    ]
    assert "" not in seen[0]


# ---------------------------------------------------------------------
# read_managed_channel_identity / PriorBuilderSeats identity (Sol
# correction 32d4c11f/C03/C04): the surviving process's ACTUAL cell and
# profile, read from its managed channel config -- never guessed.
# ---------------------------------------------------------------------


def test_read_managed_channel_identity_valid_file(tmp_path: Path) -> None:
    path = tmp_path / "channels" / f"{SESSION_A}.mcp.json"
    write_channel_config(
        path, session_id=SESSION_A, cell_id="cell-live", profile_alias="max-a"
    )

    assert read_managed_channel_identity(path, session_id=SESSION_A) == (
        "cell-live",
        "max-a",
        1,
    )


def test_read_managed_channel_identity_reads_a_higher_generation(
    tmp_path: Path,
) -> None:
    """Sol correction 13d6e8dd (C02): a surviving seat's config may
    record ANY proven generation, never just 1 -- read verbatim, never
    reset."""

    path = tmp_path / "channels" / f"{SESSION_A}.mcp.json"
    write_channel_config(
        path,
        session_id=SESSION_A,
        cell_id="cell-live",
        profile_alias="max-a",
        generation=2,
    )

    assert read_managed_channel_identity(path, session_id=SESSION_A) == (
        "cell-live",
        "max-a",
        2,
    )


def test_read_managed_channel_identity_generation_unparsable_fails_closed(
    tmp_path: Path,
) -> None:
    """Sol correction 13d6e8dd (C02): an unparsable/non-positive
    generation fails ONLY the generation field closed to ``None`` --
    never guessed as 1 -- while the identity fields it did prove still
    come back."""

    path = tmp_path / "channels" / f"{SESSION_A}.mcp.json"
    write_channel_config(
        path,
        session_id=SESSION_A,
        cell_id="cell-live",
        profile_alias="max-a",
        generation="not-a-number",
    )

    assert read_managed_channel_identity(path, session_id=SESSION_A) == (
        "cell-live",
        "max-a",
        None,
    )


def test_read_managed_channel_identity_missing_file(tmp_path: Path) -> None:
    path = tmp_path / "channels" / f"{SESSION_A}.mcp.json"

    assert read_managed_channel_identity(path, session_id=SESSION_A) == (
        None,
        None,
        None,
    )


def test_read_managed_channel_identity_malformed_file(tmp_path: Path) -> None:
    path = tmp_path / "channels" / f"{SESSION_A}.mcp.json"
    path.parent.mkdir(parents=True)
    path.write_text("not json at all")

    assert read_managed_channel_identity(path, session_id=SESSION_A) == (
        None,
        None,
        None,
    )


def test_read_managed_channel_identity_other_session(tmp_path: Path) -> None:
    path = tmp_path / "channels" / f"{SESSION_A}.mcp.json"
    # The file on disk genuinely belongs to SESSION_B -- naming SESSION_A
    # when asked about SESSION_A must never guess it's close enough.
    write_channel_config(
        path, session_id=SESSION_B, cell_id="cell-b", profile_alias="max-a"
    )

    assert read_managed_channel_identity(path, session_id=SESSION_A) == (
        None,
        None,
        None,
    )


@pytest.mark.asyncio
async def test_discover_reads_the_actual_identity_for_the_discovered_session(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "channels" / f"{SESSION_A}.mcp.json"
    write_channel_config(
        config_path, session_id=SESSION_A, cell_id="cell-live", profile_alias="max-a"
    )
    port = FakePort(
        titles={WORKSPACE_A: "pr2 lead"},
        surfaces={WORKSPACE_A: frozenset({SURFACE_A})},
    )
    seats = PriorBuilderSeats(
        port=port,
        resume_reader=resume_reader({WORKSPACE_A: managed_command(SESSION_A)}),
        processes=process_source((claude_candidate(4242, SESSION_A),)),
        channel_config_path=lambda session_id: tmp_path
        / "channels"
        / f"{session_id}.mcp.json",
    )

    found = await seats.discover("pr2")

    assert len(found) == 1
    assert found[0].cell_id == "cell-live"
    assert found[0].profile_alias == "max-a"
    assert found[0].generation == 1


@pytest.mark.asyncio
async def test_discover_identity_stays_none_without_a_wired_channel_config_path() -> (
    None
):
    """The lead must wire ``channel_config_path`` -- without it, C03/C04
    identity never populates, even though everything else about the
    seat is discovered normally."""

    port = FakePort(
        titles={WORKSPACE_A: "pr2 lead"},
        surfaces={WORKSPACE_A: frozenset({SURFACE_A})},
    )
    seats = PriorBuilderSeats(
        port=port,
        resume_reader=resume_reader({WORKSPACE_A: managed_command(SESSION_A)}),
        processes=process_source((claude_candidate(4242, SESSION_A),)),
    )

    found = await seats.discover("pr2")

    assert len(found) == 1
    assert found[0].cell_id is None
    assert found[0].profile_alias is None


@pytest.mark.asyncio
async def test_discover_identity_none_when_config_names_a_different_session(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "channels" / f"{SESSION_A}.mcp.json"
    # Stale config left over from a prior generation for this same path,
    # naming a different session -- must fail closed, never guess.
    write_channel_config(
        config_path, session_id=SESSION_B, cell_id="cell-stale", profile_alias="max-a"
    )
    port = FakePort(
        titles={WORKSPACE_A: "pr2 lead"},
        surfaces={WORKSPACE_A: frozenset({SURFACE_A})},
    )
    seats = PriorBuilderSeats(
        port=port,
        resume_reader=resume_reader({WORKSPACE_A: managed_command(SESSION_A)}),
        processes=process_source((claude_candidate(4242, SESSION_A),)),
        channel_config_path=lambda session_id: tmp_path
        / "channels"
        / f"{session_id}.mcp.json",
    )

    found = await seats.discover("pr2")

    assert len(found) == 1
    assert found[0].cell_id is None
    assert found[0].profile_alias is None


# ---------------------------------------------------------------------
# builder_references
# ---------------------------------------------------------------------


def _seed_project_cell(
    database: Database,
    *,
    cell_id: str,
    project_key: str,
    session_id: str,
    state: str = "active",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at"
            ") VALUES (?, ?, ?, 'max-a', ?, 'development', 't', 't')",
            (cell_id, project_key, state, session_id),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("project_key", ["agent-orchestration", "pr2"])
async def test_builder_references_counts_every_table(
    database: Database, project_key: str
) -> None:
    cell_id = "cell-1"
    issue_id = "ISSUE-1"
    _seed_project_cell(
        database, cell_id=cell_id, project_key=project_key, session_id=SESSION_A
    )
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues(issue_id, project_key, priority, state) "
            "VALUES (?, ?, 1, 'in_development')",
            (issue_id, project_key),
        )
        connection.execute(
            "INSERT INTO worker_bindings("
            "binding_id, cell_id, generation, session_id, profile_alias, "
            "state, bound_at"
            ") VALUES ('wb-1', ?, 1, ?, 'max-a', 'active', 't')",
            (cell_id, SESSION_A),
        )
        connection.execute(
            "INSERT INTO cmux_surface_bindings("
            "binding_id, role, project_key, cell_id, session_id, profile_alias, "
            "workspace_uuid, surface_uuid, generation, state, created_at, updated_at"
            ") VALUES ('cb-1', 'lead', ?, ?, ?, 'max-a', ?, ?, 1, 'active', 't', 't')",
            (project_key, cell_id, SESSION_A, WORKSPACE_A, SURFACE_A),
        )
        connection.execute(
            "INSERT INTO work_claims("
            "claim_id, project_key, issue_id, cell_id, role, child_lane, state, "
            "opened_at, updated_at"
            ") VALUES ('wc-1', ?, ?, ?, 'development', '', 'active', 't', 't')",
            (project_key, issue_id, cell_id),
        )
        connection.execute(
            "INSERT INTO worktree_leases("
            "lease_id, project_key, issue_id, repo_path, path, branch, remote, "
            "state, acquired_at, updated_at"
            ") VALUES ('wl-1', ?, ?, '/repo', '/repo/.worktrees/wl-1', "
            "'feature/x', 'origin', 'active', 't', 't')",
            (project_key, issue_id),
        )
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, cell_id, "
            "session_id, profile_alias, instruction_id, queue_transition, state, "
            "created_at, updated_at"
            ") VALUES ('la-1', 1, ?, ?, ?, ?, 'max-a', 'instr-1', "
            "'queued->in_development', 'published', 't', 't')",
            (project_key, issue_id, cell_id, SESSION_A),
        )
        connection.execute(
            "INSERT INTO subagent_packets("
            "packet_id, issue_id, project_key, cell_id, session_id, generation, "
            "model_tier, effort, allowed_files_json, worktree, depends_on_json, "
            "red_test, verification_json, invariants, resource_note, state, "
            "created_at, updated_at"
            ") VALUES ('sp-1', ?, ?, ?, ?, 1, 'high', 'medium', '[]', '/repo', "
            "'[]', 'pytest -k x', '[]', 'inv', 'note', 'reserved', 't', 't')",
            (issue_id, project_key, cell_id, SESSION_A),
        )
        connection.execute(
            "INSERT INTO process_leases("
            "lease_id, worker_id, project_key, kind, pid, pgid, create_time, "
            "state, acquired_at, updated_at"
            ") VALUES "
            "('pl-1', ?, ?, 'claude_lead', 4242, 4242, 1.0, 'active', 't', 't')",
            (SESSION_A, project_key),
        )
        connection.execute(
            "INSERT INTO channel_registrations("
            "registration_id, project_key, cell_id, session_id, profile_alias, "
            "generation, state, connected_at"
            ") VALUES ('cr-1', ?, ?, ?, 'max-a', 1, 'active', 't')",
            (project_key, cell_id, SESSION_A),
        )
        connection.execute(
            "INSERT INTO project_teams("
            "project_key, generation, state, repo_path, integration_branch, "
            "fable_session_id, fable_generation, created_at, updated_at"
            ") VALUES (?, 1, 'ready', '/repo', 'main', ?, 1, 't', 't')",
            (project_key, SESSION_A),
        )
        connection.execute(
            "INSERT INTO handoff_execution_permits("
            "permit_id, handoff_id, cell_id, project_key, incumbent_session_id, "
            "replacement_session_id, replacement_profile_alias, state, "
            "issued_at, expires_at"
            ") VALUES ('hp-1', 'ho-1', ?, ?, ?, ?, 'max-a', 'active', 't', 't')",
            (cell_id, project_key, SESSION_A, SESSION_A),
        )
        connection.execute(
            "INSERT INTO managed_launches("
            "launch_id, cell_id, session_id, generation, launched_at"
            ") VALUES ('ml-1', ?, ?, 1, 't')",
            (cell_id, SESSION_A),
        )

    references = builder_references(
        database, cell_id=cell_id, session_id=SESSION_A, workspace_uuid=WORKSPACE_A
    )

    assert references.project_cells == 1
    assert references.worker_bindings == 1
    assert references.cmux_surface_bindings == 1
    assert references.work_claims == 1
    assert references.worktree_leases == 1
    assert references.lead_assignments == 1
    assert references.subagent_packets == 1
    assert references.process_leases == 1
    assert references.channel_registrations == 1
    assert references.project_teams == 1
    assert references.handoff_execution_permits == 1
    # The cb-1 row seeded above (workspace_uuid=WORKSPACE_A, state
    # 'active') is itself a non-terminal binding on WORKSPACE_A, so it
    # is counted here too -- workspace_bindings is a workspace-scoped
    # count, independent of cmux_surface_bindings' session-scoped one.
    assert references.workspace_bindings == 1
    assert references.managed_launches == 1
    assert references.total == 13
    assert references.referenced is True


def test_builder_references_all_zero_for_unknown_session(database: Database) -> None:
    references = builder_references(
        database, cell_id=None, session_id=SESSION_B, workspace_uuid=None
    )
    assert references.total == 0
    assert references.referenced is False


def test_builder_references_managed_launches_alone_is_not_referenced(
    database: Database,
) -> None:
    cell_id = "cell-2"
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO managed_launches("
            "launch_id, cell_id, session_id, generation, launched_at"
            ") VALUES ('ml-2', ?, ?, 1, 't')",
            (cell_id, SESSION_B),
        )
    references = builder_references(
        database, cell_id=cell_id, session_id=SESSION_B, workspace_uuid=None
    )
    assert references.managed_launches == 1
    assert references.total == 1
    assert references.referenced is False


def test_builder_references_workspace_bindings_counts_any_session(
    database: Database,
) -> None:
    """Sol correction 32d4c11f/C07: a non-terminal binding for a
    DIFFERENT session on the same workspace still counts -- the whole
    point of ``workspace_bindings`` is to see owners the session-scoped
    ``cmux_surface_bindings`` count above would miss."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO cmux_surface_bindings("
            "binding_id, role, project_key, cell_id, session_id, profile_alias, "
            "workspace_uuid, surface_uuid, generation, state, created_at, updated_at"
            ") VALUES ('cb-owner', 'lead', 'pr2', 'cell-b', ?, 'max-a', ?, ?, 1, "
            "'residual', 't', 't')",
            (SESSION_B, WORKSPACE_A, SURFACE_A),
        )
    references = builder_references(
        database, cell_id=None, session_id=SESSION_A, workspace_uuid=WORKSPACE_A
    )
    assert references.cmux_surface_bindings == 0  # not SESSION_A's own row
    assert references.workspace_bindings == 1
    assert references.referenced is True


def test_builder_references_workspace_bindings_ignores_terminal_states(
    database: Database,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO cmux_surface_bindings("
            "binding_id, role, project_key, cell_id, session_id, profile_alias, "
            "workspace_uuid, surface_uuid, generation, state, created_at, updated_at"
            ") VALUES ('cb-closed', 'lead', 'pr2', 'cell-b', ?, 'max-a', ?, ?, 1, "
            "'closed', 't', 't')",
            (SESSION_B, WORKSPACE_A, SURFACE_A),
        )
    references = builder_references(
        database, cell_id=None, session_id=SESSION_A, workspace_uuid=WORKSPACE_A
    )
    assert references.workspace_bindings == 0
    assert references.referenced is False


# ---------------------------------------------------------------------
# RetireDuplicateBuilderSeat
# ---------------------------------------------------------------------


@dataclass
class Harness:
    database: Database
    port: FakePort
    resume_commands: dict[str, str] = field(default_factory=dict)
    live_candidates: tuple[ProcessCandidate, ...] = ()

    def retirement(self) -> RetireDuplicateBuilderSeat:
        return RetireDuplicateBuilderSeat(
            self.database,
            self.port,
            resume_reader=resume_reader(self.resume_commands),
            processes=process_source(self.live_candidates),
        )


@pytest.fixture
def harness(database: Database) -> Harness:
    return Harness(database=database, port=FakePort())


@pytest.mark.asyncio
@pytest.mark.parametrize("project_key", ["agent-orchestration", "pr2"])
async def test_retire_closes_exactly_one_workspace_with_full_payload(
    harness: Harness, project_key: str
) -> None:
    harness.port.titles = {WORKSPACE_A: lead_surface_title(project_key)}
    harness.port.surfaces = {WORKSPACE_A: frozenset({SURFACE_A})}
    harness.resume_commands = {WORKSPACE_A: managed_command(SESSION_A)}
    harness.live_candidates = (claude_candidate(4242, SESSION_A),)

    report = await harness.retirement().run(
        project_key, workspace_uuid=WORKSPACE_A, expected_session_id=SESSION_A
    )

    assert report.already_retired is False
    assert report.seat_pid == 4242
    assert harness.port.closed == [WORKSPACE_A]
    assert WORKSPACE_A not in harness.port.titles

    retired = events_for(harness.database, "builder_seat.retired")
    assert retired == [
        {
            "project_key": project_key,
            "workspace_uuid": WORKSPACE_A,
            "surface_uuid": SURFACE_A,
            "session_id": SESSION_A,
            "seat_pid": 4242,
            "title": lead_surface_title(project_key),
        }
    ]
    assert events_for(harness.database, "builder_seat.retire_refused") == []


@pytest.mark.asyncio
async def test_retire_refuses_workspace_not_found_before_any_effect(
    harness: Harness,
) -> None:
    # Nothing live and nothing references the session -- but the
    # workspace itself was never proven live, so a fresh (non-replay)
    # call still refuses rather than silently declaring success.
    with pytest.raises(BuilderSeatRetirementRefused) as excinfo:
        await harness.retirement().run(
            "pr2", workspace_uuid=WORKSPACE_A, expected_session_id=SESSION_A
        )
    assert excinfo.value.reason == "workspace_not_found"
    assert harness.port.closed == []
    assert events_for(harness.database, "builder_seat.retired") == []
    refusals = events_for(harness.database, "builder_seat.retire_refused")
    assert len(refusals) == 1
    assert refusals[0]["reason"] == "workspace_not_found"


@pytest.mark.asyncio
async def test_retire_refuses_title_mismatch_before_any_effect(
    harness: Harness,
) -> None:
    harness.port.titles = {WORKSPACE_A: "some-other-project lead"}

    with pytest.raises(BuilderSeatRetirementRefused) as excinfo:
        await harness.retirement().run(
            "pr2", workspace_uuid=WORKSPACE_A, expected_session_id=SESSION_A
        )

    assert excinfo.value.reason == "title_mismatch"
    assert harness.port.closed == []
    assert len(events_for(harness.database, "builder_seat.retire_refused")) == 1


@pytest.mark.asyncio
async def test_retire_refuses_session_mismatch_before_any_effect(
    harness: Harness,
) -> None:
    harness.port.titles = {WORKSPACE_A: "pr2 lead"}
    harness.port.surfaces = {WORKSPACE_A: frozenset({SURFACE_A})}
    harness.resume_commands = {WORKSPACE_A: managed_command(SESSION_B)}

    with pytest.raises(BuilderSeatRetirementRefused) as excinfo:
        await harness.retirement().run(
            "pr2", workspace_uuid=WORKSPACE_A, expected_session_id=SESSION_A
        )

    assert excinfo.value.reason == "session_mismatch"
    assert harness.port.closed == []
    assert len(events_for(harness.database, "builder_seat.retire_refused")) == 1


@pytest.mark.asyncio
async def test_retire_refuses_seat_is_current(harness: Harness) -> None:
    harness.port.titles = {WORKSPACE_A: "pr2 lead"}
    harness.port.surfaces = {WORKSPACE_A: frozenset({SURFACE_A})}
    harness.resume_commands = {WORKSPACE_A: managed_command(SESSION_A)}
    _seed_project_cell(
        harness.database,
        cell_id="cell-current",
        project_key="pr2",
        session_id=SESSION_A,
    )

    with pytest.raises(BuilderSeatRetirementRefused) as excinfo:
        await harness.retirement().run(
            "pr2", workspace_uuid=WORKSPACE_A, expected_session_id=SESSION_A
        )

    assert excinfo.value.reason == "seat_is_current"
    assert harness.port.closed == []
    assert len(events_for(harness.database, "builder_seat.retire_refused")) == 1


@pytest.mark.asyncio
async def test_retire_refuses_seat_referenced(harness: Harness) -> None:
    harness.port.titles = {WORKSPACE_A: "pr2 lead"}
    harness.port.surfaces = {WORKSPACE_A: frozenset({SURFACE_A})}
    harness.resume_commands = {WORKSPACE_A: managed_command(SESSION_A)}
    with harness.database.transaction() as connection:
        connection.execute(
            "INSERT INTO worker_bindings("
            "binding_id, cell_id, generation, session_id, profile_alias, "
            "state, bound_at"
            ") VALUES ('wb-dup', 'cell-dup', 1, ?, 'max-a', 'active', 't')",
            (SESSION_A,),
        )

    with pytest.raises(BuilderSeatRetirementRefused) as excinfo:
        await harness.retirement().run(
            "pr2", workspace_uuid=WORKSPACE_A, expected_session_id=SESSION_A
        )

    assert excinfo.value.reason == "seat_referenced"
    assert "worker_bindings" in excinfo.value.detail
    assert harness.port.closed == []
    refusals = events_for(harness.database, "builder_seat.retire_refused")
    assert len(refusals) == 1


@pytest.mark.asyncio
async def test_retire_is_idempotent_on_replay(harness: Harness) -> None:
    harness.port.titles = {WORKSPACE_A: "pr2 lead"}
    harness.port.surfaces = {WORKSPACE_A: frozenset({SURFACE_A})}
    harness.resume_commands = {WORKSPACE_A: managed_command(SESSION_A)}
    harness.live_candidates = (claude_candidate(4242, SESSION_A),)

    first = await harness.retirement().run(
        "pr2", workspace_uuid=WORKSPACE_A, expected_session_id=SESSION_A
    )
    assert first.already_retired is False
    assert harness.port.closed == [WORKSPACE_A]

    # Replay: the workspace is now gone and nothing references the
    # session -- zero further writes, zero further closes.
    second = await harness.retirement().run(
        "pr2", workspace_uuid=WORKSPACE_A, expected_session_id=SESSION_A
    )

    assert second.already_retired is True
    assert harness.port.closed == [WORKSPACE_A]
    assert len(events_for(harness.database, "builder_seat.retired")) == 1
    assert events_for(harness.database, "builder_seat.retire_refused") == []


# ---------------------------------------------------------------------
# RetireDuplicateBuilderSeat -- Sol correction 32d4c11f/C08: a workspace
# must resolve to EXACTLY one surface before the resume reader is ever
# called.
# ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_retire_refuses_surface_ambiguous_before_reading_resume_command(
    harness: Harness,
) -> None:
    harness.port.titles = {WORKSPACE_A: "pr2 lead"}
    harness.port.surfaces = {WORKSPACE_A: frozenset({SURFACE_A, SURFACE_B})}
    calls: list[CmuxSurfaceRef] = []

    def _reader(ref: CmuxSurfaceRef) -> str | None:
        calls.append(ref)
        return managed_command(SESSION_A)

    operation = RetireDuplicateBuilderSeat(
        harness.database,
        harness.port,
        resume_reader=_reader,
        processes=process_source(()),
    )

    with pytest.raises(BuilderSeatRetirementRefused) as excinfo:
        await operation.run(
            "pr2", workspace_uuid=WORKSPACE_A, expected_session_id=SESSION_A
        )

    assert excinfo.value.reason == "surface_ambiguous"
    assert calls == []
    assert harness.port.closed == []
    refusals = events_for(harness.database, "builder_seat.retire_refused")
    assert len(refusals) == 1
    assert refusals[0]["reason"] == "surface_ambiguous"


@pytest.mark.asyncio
async def test_retire_surface_ambiguous_never_calls_the_production_reader(
    harness: Harness,
) -> None:
    """C08's production-shaped guard on the retirement side: the REAL
    argv-building resume reader must never even be invoked for a split
    workspace -- there is no valid ``--surface`` value to give it."""

    harness.port.titles = {WORKSPACE_A: "pr2 lead"}
    harness.port.surfaces = {WORKSPACE_A: frozenset()}

    def _runner(argv: list[str]) -> None:
        raise AssertionError(f"the CLI runner must never be invoked: {argv}")

    reader = build_cli_resume_reader(["cmux"], runner=_runner)  # type: ignore[arg-type]
    operation = RetireDuplicateBuilderSeat(
        harness.database,
        harness.port,
        resume_reader=reader,
        processes=process_source(()),
    )

    with pytest.raises(BuilderSeatRetirementRefused) as excinfo:
        await operation.run(
            "pr2", workspace_uuid=WORKSPACE_A, expected_session_id=SESSION_A
        )

    assert excinfo.value.reason == "surface_ambiguous"
    assert harness.port.closed == []


# ---------------------------------------------------------------------
# RetireDuplicateBuilderSeat -- Sol correction 32d4c11f/C07: retirement
# must protect every DURABLE owner of the exact workspace, including
# residual ownership, not only the session it was asked to retire.
# ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_retire_refuses_workspace_owned_by_an_active_binding(
    harness: Harness,
) -> None:
    # Stale resume metadata still names SESSION_A, but the workspace is
    # ACTIVELY owned by a completely different session (SESSION_B) --
    # closing it would destroy session B's own workspace.
    harness.port.titles = {WORKSPACE_A: "pr2 lead"}
    harness.port.surfaces = {WORKSPACE_A: frozenset({SURFACE_A})}
    harness.resume_commands = {WORKSPACE_A: managed_command(SESSION_A)}
    with harness.database.transaction() as connection:
        connection.execute(
            "INSERT INTO cmux_surface_bindings("
            "binding_id, role, project_key, cell_id, session_id, profile_alias, "
            "workspace_uuid, surface_uuid, generation, state, created_at, "
            "updated_at"
            ") VALUES ('cb-owner', 'lead', 'pr2', 'cell-b', ?, 'max-a', ?, ?, 1, "
            "'active', 't', 't')",
            (SESSION_B, WORKSPACE_A, SURFACE_A),
        )

    with pytest.raises(BuilderSeatRetirementRefused) as excinfo:
        await harness.retirement().run(
            "pr2", workspace_uuid=WORKSPACE_A, expected_session_id=SESSION_A
        )

    assert excinfo.value.reason == "workspace_owned"
    assert SESSION_B in excinfo.value.detail
    assert "active" in excinfo.value.detail
    assert harness.port.closed == []
    refusals = events_for(harness.database, "builder_seat.retire_refused")
    assert len(refusals) == 1
    assert refusals[0]["reason"] == "workspace_owned"


@pytest.mark.asyncio
async def test_retire_refuses_workspace_owned_by_a_residual_binding(
    harness: Harness,
) -> None:
    harness.port.titles = {WORKSPACE_A: "pr2 lead"}
    harness.port.surfaces = {WORKSPACE_A: frozenset({SURFACE_A})}
    harness.resume_commands = {WORKSPACE_A: managed_command(SESSION_A)}
    with harness.database.transaction() as connection:
        connection.execute(
            "INSERT INTO cmux_surface_bindings("
            "binding_id, role, project_key, cell_id, session_id, profile_alias, "
            "workspace_uuid, surface_uuid, generation, state, created_at, "
            "updated_at"
            ") VALUES ('cb-owner', 'lead', 'pr2', 'cell-b', ?, 'max-a', ?, ?, 1, "
            "'residual', 't', 't')",
            (SESSION_B, WORKSPACE_A, SURFACE_A),
        )

    with pytest.raises(BuilderSeatRetirementRefused) as excinfo:
        await harness.retirement().run(
            "pr2", workspace_uuid=WORKSPACE_A, expected_session_id=SESSION_A
        )

    assert excinfo.value.reason == "workspace_owned"
    assert harness.port.closed == []
    refusals = events_for(harness.database, "builder_seat.retire_refused")
    assert len(refusals) == 1
    assert refusals[0]["reason"] == "workspace_owned"


@pytest.mark.asyncio
async def test_retire_permits_a_closed_binding_on_the_same_workspace(
    harness: Harness,
) -> None:
    """A TERMINAL binding (closed/lost) is not a durable owner -- it
    must never block retirement by itself."""

    harness.port.titles = {WORKSPACE_A: "pr2 lead"}
    harness.port.surfaces = {WORKSPACE_A: frozenset({SURFACE_A})}
    harness.resume_commands = {WORKSPACE_A: managed_command(SESSION_A)}
    harness.live_candidates = (claude_candidate(4242, SESSION_A),)
    with harness.database.transaction() as connection:
        connection.execute(
            "INSERT INTO cmux_surface_bindings("
            "binding_id, role, project_key, cell_id, session_id, profile_alias, "
            "workspace_uuid, surface_uuid, generation, state, created_at, "
            "updated_at"
            ") VALUES ('cb-old', 'lead', 'pr2', 'cell-b', ?, 'max-a', ?, ?, 1, "
            "'closed', 't', 't')",
            (SESSION_B, WORKSPACE_A, SURFACE_A),
        )

    report = await harness.retirement().run(
        "pr2", workspace_uuid=WORKSPACE_A, expected_session_id=SESSION_A
    )

    assert report.already_retired is False
    assert harness.port.closed == [WORKSPACE_A]
