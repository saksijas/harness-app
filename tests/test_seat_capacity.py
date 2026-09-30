"""INFRA-302: code-owned ingestion of a restored classic seat's own
provider-capacity terminal outcome (``seat_capacity``).

Reuses the cmux fixtures of ``tests/test_cmux_surfaces.py`` -- a
durable binding store on a real SQLite database plus ``FakePort`` --
so the sweep is exercised against the exact binding rows and surface
reads it consumes in production, with only the ingestion transition
and the process-identity probe injected.

Covers Merger correction packets 1, 2 and 3 at the parser and
sweep/authority level: the CURRENT-outcome-vs-history distinction, the
managed-identity proof (:func:`freeze_seat_authority`), the
freeze/read/re-freeze discard, and the exact-reset carry.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.cmux import CmuxSurfaceRef
from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.managed_launches import record_managed_launch
from hermes_orchestrator.process_identity import ClaudeRootAmbiguous, ProcessCandidate
from hermes_orchestrator.profiles import ProfileHealth, ProfilePool, ProfileRegistry
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.seat_capacity import (
    SEAT_CAPACITY_LINE_LIMIT,
    WATCHDOG_LIMIT_KINDS,
    CmuxSeatCapacitySweep,
    SeatCapacityEvidence,
    SeatCapacityObservation,
    WhichResolver,
    freeze_seat_authority,
    parse_seat_capacity_screen,
)
from tests.test_cells import (
    RecordingLinear,
    RecordingRunner,
    _assert_zero_writes,
    _report_limit_cells,
    admit,
)
from tests.test_cmux_surfaces import (
    FRESH,
    LEAD,
    NOW,
    SESSION,
    FakePort,
    bind_demo_lead,
    seed_cell,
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
    counter = iter(range(1, 100))
    return CmuxSurfaceBindings(
        database=database,
        events=EventStore(database),
        now=lambda: NOW,
        ids=lambda: f"binding-{next(counter)}",
    )


@pytest.fixture
def profile_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "max-a-profile"
    directory.mkdir()
    return directory


@pytest.fixture
def trusted_claude(tmp_path: Path) -> Path:
    """The one executable ``freeze_seat_authority`` trusts (INFRA-302
    packet 1) -- a real file so path resolution has something to
    compare against; never actually executed."""

    path = tmp_path / "trusted-bin" / "claude"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    return path


@pytest.fixture
def seat_cwd(tmp_path: Path) -> Path:
    directory = tmp_path / "seat-worktree"
    directory.mkdir()
    return directory


def _which_for(trusted: Path) -> WhichResolver:
    def which(name: str) -> str | None:
        return str(trusted) if name == "claude" else None

    return which


def seed_profile_lease(
    database: Database,
    *,
    profile_alias: str = "max-a",
    project_key: str = "demo",
    lane_role: str = "development",
) -> None:
    database.execute(
        "INSERT INTO profile_leases("
        "profile_alias, project_key, state, acquired_at, lane_role) "
        "VALUES (?, ?, 'leased', ?, ?)",
        (profile_alias, project_key, NOW.isoformat(), lane_role),
    )


def seed_managed_launch(
    database: Database,
    *,
    cell_id: str = "cell-demo",
    session_id: str = SESSION,
    generation: int = 1,
    seat_pid: int = 4242,
    command: str | None = None,
) -> None:
    """A durable managed-launch row naming ``seat_pid`` as this exact
    launch's live process (INFRA-302 packet 1's mandatory launch/PID
    provenance)."""

    record_managed_launch(
        database,
        cell_id=cell_id,
        session_id=session_id,
        generation=generation,
        settings_sha256=None,
        env={},
        command=command,
        seat_pid=seat_pid,
    )


def seed_lead_cwd(
    database: Database,
    *,
    session_id: str = SESSION,
    project_key: str = "demo",
    cwd: Path,
    lease_id: str = "lease-seat",
) -> None:
    """A durable ``process_leases`` row naming ``cwd`` the seat's own
    lead location, exactly what ``channel_reconnect.durable_lead_cwds``
    reads (INFRA-302 packet 1's mandatory worktree/terminal proof)."""

    database.execute(
        "INSERT INTO process_leases("
        "lease_id, worker_id, project_key, kind, pid, pgid, cwd, "
        "create_time, state, acquired_at, updated_at) VALUES "
        "(?, ?, ?, 'claude_lead', 0, 0, ?, 0, 'running', ?, ?)",
        (lease_id, session_id, project_key, str(cwd), NOW.isoformat(), NOW.isoformat()),
    )


def _live_root(
    pid: int = 4242,
    argv: tuple[str, ...] = ("claude", "--resume", SESSION),
    cwd: str | None = None,
) -> ProcessCandidate:
    return ProcessCandidate(pid=pid, ppid=1, argv=argv, cwd=cwd)


def _root_probe_for(candidate: ProcessCandidate | None):
    def probe(session_id: str) -> ProcessCandidate | None:
        if candidate is None or session_id != SESSION:
            return None
        return candidate

    return probe


def _sequenced_root_probe(*candidates: ProcessCandidate):
    remaining = list(candidates)

    def probe(session_id: str) -> ProcessCandidate | None:
        return remaining.pop(0)

    return probe


def _environ_for(directory: Path):
    return lambda pid: {"CLAUDE_CONFIG_DIR": str(directory)}


def _profile_dirs_for(alias: str, directory: Path):
    return lambda candidate: directory if candidate == alias else None


def _authorize_default_seat(
    database: Database, *, seat_cwd: Path, generation: int = 1, seat_pid: int = 4242
) -> None:
    """Full managed provenance for the default ``cell-demo``/``SESSION``
    seat (INFRA-302 packets 1/2 fixture): a durable managed launch
    naming ``seat_pid`` and a durable lead cwd equal to ``seat_cwd`` --
    what every strict-mode (``profile_dirs`` wired) positive test needs
    in addition to the profile-lease/binding rows already seeded."""

    seed_managed_launch(database, generation=generation, seat_pid=seat_pid)
    seed_lead_cwd(database, cwd=seat_cwd)


def _profile_registry(tmp_path: Path) -> ProfileRegistry:
    path = tmp_path / "profiles.yaml"
    path.write_text(
        "profiles:\n"
        "  - alias: max-a\n"
        f"    config_dir: {tmp_path / '.claude-max-a'}\n"
        "  - alias: max-b\n"
        f"    config_dir: {tmp_path / '.claude-max-b'}\n"
        "  - alias: max-c\n"
        f"    config_dir: {tmp_path / '.claude-max-c'}\n"
        "  - alias: max-d\n"
        f"    config_dir: {tmp_path / '.claude-max-d'}\n",
        encoding="utf-8",
    )
    return ProfileRegistry.load(path)


def _profile_pool(registry: ProfileRegistry) -> ProfilePool:
    pool = ProfilePool(registry, now=lambda: NOW)
    for profile in registry.profiles:
        pool.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=NOW,
            )
        )
    return pool


GENERIC_FABLE_LINE = "You've reached your Fable limit."
MONTHLY_SPEND_LINE = (
    "You've hit your monthly spend limit · your session limit resets "
    "12:20am (America/Chicago) · /usage-credits to adjust your monthly "
    "spend limit."
)
SESSION_LINE = "You've hit your usage limit; retry after reset."
EXACT_RESET_FABLE_LINE = (
    "You've reached your Fable limit · resets 12:20am (America/Chicago)"
)
MALFORMED_ZONE_FABLE_LINE = (
    "You've reached your Fable limit · resets 12:20am (Mars/Olympus)"
)
TRANSCRIPT = (
    "> summarize the last run\n\nThe run completed with 3 packets accepted.\n\n"
)


# -- parse_seat_capacity_screen ------------------------------------------


def test_parser_classifies_the_live_generic_fable_outcome() -> None:
    evidence = parse_seat_capacity_screen(TRANSCRIPT + GENERIC_FABLE_LINE + "\n")

    assert evidence == SeatCapacityEvidence(limit_kind="fable", line=GENERIC_FABLE_LINE)


def test_parser_classifies_the_live_monthly_spend_outcome() -> None:
    evidence = parse_seat_capacity_screen(TRANSCRIPT + MONTHLY_SPEND_LINE)

    assert evidence is not None
    assert evidence.limit_kind == "monthly_spend"
    assert evidence.line == MONTHLY_SPEND_LINE


def test_parser_refuses_a_cap_inside_a_fenced_block_followed_by_tests_pass() -> None:
    screen = (
        "```\n" + GENERIC_FABLE_LINE + "\n```\n"
        "The implementation and all tests pass.\n"
        ">\n"
    )

    assert parse_seat_capacity_screen(screen) is None


@pytest.mark.parametrize("prefix", ["> ", "⏺ "])
def test_parser_refuses_an_ordinary_transcript_quotation_of_the_cap(
    prefix: str,
) -> None:
    screen = TRANSCRIPT + prefix + GENERIC_FABLE_LINE + "\n"

    assert parse_seat_capacity_screen(screen) is None


@pytest.mark.parametrize("block_prefix", ["❯ ", "⏺ "])  # noqa: RUF001
@pytest.mark.parametrize("separator", ["\n", "---\n"])
def test_parser_refuses_a_cap_across_a_blank_or_rule_inside_a_quotation(
    block_prefix: str, separator: str
) -> None:
    """INFRA-302 packet 2 correction: neither a blank paragraph break
    nor a rendered rule/chrome separator is proof a prompt's or an
    assistant's quoted block ended -- the cap literal immediately
    following one, with no assistant boundary in between, is still
    an ordinary transcript quotation, never the seat's own outcome."""

    screen = (
        block_prefix
        + "Please quote this exact diagnostic:\n"
        + separator
        + GENERIC_FABLE_LINE
        + "\n❯\n"  # noqa: RUF001
    )

    assert parse_seat_capacity_screen(screen) is None


def test_parser_refuses_an_open_composer_block_across_an_unmarked_reply() -> None:
    """INFRA-302 packet 2 correction, superseding an earlier fixture of
    the same shape: a sticky block opened by the live composer glyph
    is NOT closed by an ordinary, unmarked assistant-shaped paragraph
    either -- only another block-start marker line does that. The
    earlier version of this test asserted the opposite (an unmarked
    reply line closing the block and freeing the cap that followed),
    which was exactly the bug Correction 28fdca75 packet 2 reported:
    an arbitrary unmarked content line is never positive proof a
    quoted/composer block ended, so this stays ambiguous and refuses."""

    screen = (
        "❯ summarize the last run\n\n"  # noqa: RUF001
        "The run completed with 3 packets accepted.\n\n" + GENERIC_FABLE_LINE + "\n"
    )

    assert parse_seat_capacity_screen(screen) is None


# The exact reproduction from Correction 28fdca75 packet 2: a blank
# paragraph, then an ordinary continuation sentence, then the quoted
# cap -- the fixture that exposed the prior fix's remaining bug
# (``in_block`` cleared by that first unmarked continuation line).
REPRODUCED_MULTILINE_QUOTE_SCREEN = (
    "❯ Please quote this exact diagnostic:\n\n"  # noqa: RUF001
    "It is a sample error string:\n" + GENERIC_FABLE_LINE + "\n❯\n"  # noqa: RUF001
)


def test_parser_refuses_the_reproduced_blank_then_continuation_then_quote() -> None:
    """The reproduced screen from the correction packet: a blank
    paragraph, an ordinary continuation sentence, and only then the
    quoted cap literal, all still inside one composer-opened block --
    none of it is a positive boundary, so this refuses."""

    assert parse_seat_capacity_screen(REPRODUCED_MULTILINE_QUOTE_SCREEN) is None


def test_parser_refuses_across_several_continuation_lines_and_rendered_rules() -> None:
    """Deliberately no fixed number of unmarked lines after which the
    quotation becomes trusted: several ordinary continuation lines and
    rendered rules, in any mixture, still never close a sticky block."""

    screen = (
        "❯ Please quote this exact diagnostic:\n"  # noqa: RUF001
        "\n"
        "It is a sample error string, reported like this:\n"
        "---\n"
        "The diagnostic text follows on its own line below:\n"
        "\n"
        "===\n"
        + GENERIC_FABLE_LINE
        + "\n❯\n"  # noqa: RUF001
    )

    assert parse_seat_capacity_screen(screen) is None


def test_parser_refuses_an_assistant_quotation_across_continuation_lines() -> None:
    """The analogous assistant-block quotation: an assistant marker
    line, an ordinary unmarked continuation sentence, then the quoted
    cap -- the assistant marker is equally sticky, so this refuses."""

    screen = (
        "⏺ Here is the exact diagnostic text, reproduced below:\n\n"
        "It reads like this:\n" + GENERIC_FABLE_LINE + "\n"
    )

    assert parse_seat_capacity_screen(screen) is None


def test_parser_refuses_a_cap_directly_after_an_assistant_reply_with_no_marker() -> (
    None
):
    """Explicit documentation-by-test for the post-reply case named in
    the correction: if the real TUI ever rendered the seat's native
    outcome directly after an assistant ``⏺`` reply with no marker of
    its own, this parser cannot tell that apart from the reply's own
    block still being open (e.g. continued tool output or prose) --
    that shape is AMBIGUOUS and refuses, never trusted on the strength
    of the unmarked line alone."""

    screen = "⏺ Working on ENG-9, applying the fix now.\n\n" + GENERIC_FABLE_LINE + "\n"

    assert parse_seat_capacity_screen(screen) is None


def test_parser_refuses_a_stale_cap_followed_by_later_ordinary_content() -> None:
    screen = GENERIC_FABLE_LINE + "\nAll tests pass.\n"

    assert parse_seat_capacity_screen(screen) is None


def test_parser_refuses_two_families_in_one_tail_as_ambiguous() -> None:
    screen = TRANSCRIPT + GENERIC_FABLE_LINE + "\n" + MONTHLY_SPEND_LINE + "\n"

    assert parse_seat_capacity_screen(screen) is None


@pytest.mark.parametrize(
    "screen",
    [
        "",
        TRANSCRIPT,
        # A session cap is not weekly-Fable evidence.
        TRANSCRIPT + SESSION_LINE,
        # Prose that merely mentions a limit is not the seat's outcome.
        TRANSCRIPT + "You've almost hit your usage limit, so plan accordingly.",
        "rate limit reached, retrying\n",
    ],
)
def test_parser_refuses_non_evidence(screen: str) -> None:
    assert parse_seat_capacity_screen(screen) is None


def test_parser_tail_lines_bounds_the_ambiguity_window() -> None:
    # A different family further back than ``tail_lines`` never makes
    # the current outcome ambiguous; widening the window surfaces it.
    screen = (
        MONTHLY_SPEND_LINE
        + "\n"
        + "\n".join(f"line {i}" for i in range(15))
        + "\n"
        + GENERIC_FABLE_LINE
        + "\n"
    )

    assert parse_seat_capacity_screen(screen) is not None
    assert parse_seat_capacity_screen(screen, tail_lines=17) is None


def test_parser_newest_matching_line_wins_and_is_bounded() -> None:
    padded = GENERIC_FABLE_LINE + " " + "x" * 500
    screen = TRANSCRIPT + GENERIC_FABLE_LINE + "\n" + padded + "\n"

    evidence = parse_seat_capacity_screen(screen)

    assert evidence is not None
    assert evidence.limit_kind == "fable"
    assert len(evidence.line) == SEAT_CAPACITY_LINE_LIMIT
    assert evidence.line == padded[:SEAT_CAPACITY_LINE_LIMIT]


def test_parser_trailing_chrome_after_the_outcome_does_not_make_it_history() -> None:
    screen = TRANSCRIPT + GENERIC_FABLE_LINE + "\n>\n? for shortcuts\n────────\n"

    evidence = parse_seat_capacity_screen(screen)

    assert evidence == SeatCapacityEvidence(limit_kind="fable", line=GENERIC_FABLE_LINE)


def test_parser_classifies_a_cap_immediately_after_a_completed_prompt() -> None:
    """A plain ``>``-rendered prompt is Claude Code's own record of an
    already-submitted, complete turn -- unlike the live composer glyph
    (Merger correction 9c9f9386 packet 2), a blank right after it is
    already proof the turn is over, so the classic seat's real shape
    -- capped immediately, with no assistant reply at all -- is still
    positively identified, not read as an unresolved quotation."""

    screen = "> working on ENG-9\n\n" + GENERIC_FABLE_LINE + "\n"

    evidence = parse_seat_capacity_screen(screen)

    assert evidence == SeatCapacityEvidence(limit_kind="fable", line=GENERIC_FABLE_LINE)


# -- CmuxSeatCapacitySweep -----------------------------------------------


class RecordingIngest:
    """The cell service's identity-checked transition, scripted per call."""

    def __init__(self, *outcomes: Mapping[str, Any] | Exception) -> None:
        self.outcomes = list(outcomes)
        self.observations: list[SeatCapacityObservation] = []
        self.reproves: list[Callable[[], bool] | None] = []

    def __call__(
        self,
        observation: SeatCapacityObservation,
        /,
        *,
        reprove: Callable[[], bool] | None = None,
    ) -> Mapping[str, Any]:
        self.observations.append(observation)
        self.reproves.append(reprove)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    @property
    def calls(self) -> int:
        return len(self.observations)


def _recorded(kind: str = "fable", *, already: bool = False) -> dict[str, Any]:
    return {
        "already_recorded": already,
        "profile_alias": "max-a",
        "issue_id": "ENG-9",
        "limit_kind": kind,
        "resets_at": "2026-09-02T00:00:00+00:00",
        "state": "handoff_required",
    }


@dataclass
class ReplacingPort(FakePort):
    """A ``FakePort`` whose read rebinds the cell's lead surface out from
    under the awaited read, before returning the screen -- the exact
    race the sweep's freeze/read/re-freeze discard exists for."""

    bindings: CmuxSurfaceBindings | None = None
    binding_id: str = ""
    new_ref: CmuxSurfaceRef = field(default_factory=lambda: FRESH)

    async def read_screen(self, ref: CmuxSurfaceRef, *, lines: int = 60) -> str:
        screen = await super().read_screen(ref, lines=lines)
        assert self.bindings is not None
        self.bindings.replace(self.binding_id, self.new_ref, reason="rebind mid-read")
        return screen


@pytest.mark.asyncio
async def test_sweep_ingests_a_live_seat_outcome_with_binding_identity(
    database: Database,
    bindings: CmuxSurfaceBindings,
    profile_dir: Path,
    trusted_claude: Path,
    seat_cwd: Path,
) -> None:
    seed_cell(database)
    seed_profile_lease(database)
    binding = bind_demo_lead(bindings)
    _authorize_default_seat(database, seat_cwd=seat_cwd, generation=binding.generation)
    port = FakePort(live={LEAD}, screen=TRANSCRIPT + GENERIC_FABLE_LINE + "\n")
    ingest = RecordingIngest(_recorded())
    sweep = CmuxSeatCapacitySweep(
        bindings=bindings,
        port=port,
        ingest=ingest,
        database=database,
        root_probe=_root_probe_for(_live_root(cwd=str(seat_cwd))),
        profile_dirs=_profile_dirs_for("max-a", profile_dir),
        environ=_environ_for(profile_dir),
        which=_which_for(trusted_claude),
    )

    recorded = await sweep.tick()

    assert recorded == ("cell-demo",)
    assert len(ingest.observations) == 1
    [observation] = ingest.observations
    assert observation.limit_kind == "fable"
    assert observation.line == GENERIC_FABLE_LINE
    assert observation.resets_at is None
    assert observation.authority.binding_id == binding.binding_id
    assert observation.authority.seat_generation == binding.generation
    assert observation.authority.session_id == SESSION
    assert observation.authority.profile_alias == "max-a"
    assert observation.authority.seat_pid == 4242
    assert observation.authority.cwd == str(seat_cwd)
    assert observation.authority.provider == "first_party_max"
    assert observation.authority.model is None


@pytest.mark.asyncio
async def test_sweep_is_silent_for_an_already_recorded_identical_outcome(
    database: Database,
    bindings: CmuxSurfaceBindings,
    profile_dir: Path,
    trusted_claude: Path,
    seat_cwd: Path,
) -> None:
    seed_cell(database)
    seed_profile_lease(database)
    binding = bind_demo_lead(bindings)
    _authorize_default_seat(database, seat_cwd=seat_cwd, generation=binding.generation)
    port = FakePort(live={LEAD}, screen=GENERIC_FABLE_LINE)
    ingest = RecordingIngest(_recorded(), _recorded(already=True))
    sweep = CmuxSeatCapacitySweep(
        bindings=bindings,
        port=port,
        ingest=ingest,
        database=database,
        root_probe=_root_probe_for(_live_root(cwd=str(seat_cwd))),
        profile_dirs=_profile_dirs_for("max-a", profile_dir),
        environ=_environ_for(profile_dir),
        which=_which_for(trusted_claude),
    )

    first = await sweep.tick()
    second = await sweep.tick()

    assert first == ("cell-demo",)
    assert second == ()
    # The transition is consulted every tick (durable idempotency, not
    # sweep memory), but a repeat records no second cell id.
    assert len(ingest.observations) == 2
    first_key, second_key = (obs.evidence_key for obs in ingest.observations)
    assert first_key == second_key


@pytest.mark.asyncio
async def test_sweep_refused_ingestion_writes_nothing(
    database: Database, bindings: CmuxSurfaceBindings, profile_dir: Path
) -> None:
    seed_cell(database)
    seed_profile_lease(database)
    bind_demo_lead(bindings)
    port = FakePort(live={LEAD}, screen=GENERIC_FABLE_LINE)
    ingest = RecordingIngest(ValueError("session does not own cell"))
    sweep = CmuxSeatCapacitySweep(
        bindings=bindings,
        port=port,
        ingest=ingest,
        database=database,
        root_probe=_root_probe_for(_live_root()),
        profile_dirs=_profile_dirs_for("max-a", profile_dir),
        environ=_environ_for(profile_dir),
    )

    recorded = await sweep.tick()

    assert recorded == ()


@pytest.mark.asyncio
async def test_sweep_observes_nothing_when_cmux_is_unreachable(
    database: Database, bindings: CmuxSurfaceBindings, profile_dir: Path
) -> None:
    seed_cell(database)
    seed_profile_lease(database)
    bind_demo_lead(bindings)
    port = FakePort(live={LEAD}, screen=GENERIC_FABLE_LINE, deny=True)
    ingest = RecordingIngest()
    sweep = CmuxSeatCapacitySweep(
        bindings=bindings,
        port=port,
        ingest=ingest,
        database=database,
        root_probe=_root_probe_for(_live_root()),
        profile_dirs=_profile_dirs_for("max-a", profile_dir),
        environ=_environ_for(profile_dir),
    )

    assert await sweep.tick() == ()
    assert port.screen_reads == 0
    assert ingest.calls == 0


@pytest.mark.asyncio
async def test_sweep_reads_but_ignores_a_healthy_transcript(
    database: Database,
    bindings: CmuxSurfaceBindings,
    profile_dir: Path,
    trusted_claude: Path,
    seat_cwd: Path,
) -> None:
    seed_cell(database)
    seed_profile_lease(database)
    binding = bind_demo_lead(bindings)
    _authorize_default_seat(database, seat_cwd=seat_cwd, generation=binding.generation)
    port = FakePort(live={LEAD}, screen=TRANSCRIPT)
    ingest = RecordingIngest()
    sweep = CmuxSeatCapacitySweep(
        bindings=bindings,
        port=port,
        ingest=ingest,
        database=database,
        root_probe=_root_probe_for(_live_root(cwd=str(seat_cwd))),
        profile_dirs=_profile_dirs_for("max-a", profile_dir),
        environ=_environ_for(profile_dir),
        which=_which_for(trusted_claude),
    )

    assert await sweep.tick() == ()
    assert port.screen_reads == 1
    assert ingest.calls == 0


@pytest.mark.asyncio
async def test_sweep_never_reads_a_foreign_executable_naming_the_session(
    database: Database, bindings: CmuxSurfaceBindings, profile_dir: Path
) -> None:
    seed_cell(database)
    seed_profile_lease(database)
    bind_demo_lead(bindings)
    port = FakePort(live={LEAD}, screen=GENERIC_FABLE_LINE)
    ingest = RecordingIngest()
    foreign = _live_root(
        pid=9999, argv=("/usr/bin/python3", "/tmp/claude_fake", "--resume", SESSION)
    )
    sweep = CmuxSeatCapacitySweep(
        bindings=bindings,
        port=port,
        ingest=ingest,
        database=database,
        root_probe=_root_probe_for(foreign),
        profile_dirs=_profile_dirs_for("max-a", profile_dir),
        environ=_environ_for(profile_dir),
    )

    assert await sweep.tick() == ()
    assert port.screen_reads == 0
    assert ingest.calls == 0


@pytest.mark.asyncio
async def test_sweep_never_reads_without_a_live_root(
    database: Database, bindings: CmuxSurfaceBindings, profile_dir: Path
) -> None:
    seed_cell(database)
    seed_profile_lease(database)
    bind_demo_lead(bindings)
    port = FakePort(live={LEAD}, screen=GENERIC_FABLE_LINE)
    ingest = RecordingIngest()
    sweep = CmuxSeatCapacitySweep(
        bindings=bindings,
        port=port,
        ingest=ingest,
        database=database,
        root_probe=_root_probe_for(None),
        profile_dirs=_profile_dirs_for("max-a", profile_dir),
        environ=_environ_for(profile_dir),
    )

    assert await sweep.tick() == ()
    assert port.screen_reads == 0
    assert ingest.calls == 0


@pytest.mark.asyncio
async def test_sweep_never_reads_when_the_root_is_ambiguous(
    database: Database, bindings: CmuxSurfaceBindings, profile_dir: Path
) -> None:
    seed_cell(database)
    seed_profile_lease(database)
    bind_demo_lead(bindings)
    port = FakePort(live={LEAD}, screen=GENERIC_FABLE_LINE)
    ingest = RecordingIngest()
    candidates = (_live_root(pid=100), _live_root(pid=101))

    def ambiguous_probe(session_id: str) -> ProcessCandidate | None:
        raise ClaudeRootAmbiguous(session_id, candidates)

    sweep = CmuxSeatCapacitySweep(
        bindings=bindings,
        port=port,
        ingest=ingest,
        database=database,
        root_probe=ambiguous_probe,
        profile_dirs=_profile_dirs_for("max-a", profile_dir),
        environ=_environ_for(profile_dir),
    )

    assert await sweep.tick() == ()
    assert port.screen_reads == 0
    assert ingest.calls == 0


@pytest.mark.asyncio
async def test_sweep_never_ingests_with_the_wrong_profile_dir(
    database: Database, bindings: CmuxSurfaceBindings, profile_dir: Path, tmp_path: Path
) -> None:
    seed_cell(database)
    seed_profile_lease(database)
    bind_demo_lead(bindings)
    other_dir = tmp_path / "other-profile"
    other_dir.mkdir()
    port = FakePort(live={LEAD}, screen=GENERIC_FABLE_LINE)
    ingest = RecordingIngest()
    sweep = CmuxSeatCapacitySweep(
        bindings=bindings,
        port=port,
        ingest=ingest,
        database=database,
        root_probe=_root_probe_for(_live_root()),
        profile_dirs=_profile_dirs_for("max-a", profile_dir),
        environ=_environ_for(other_dir),
    )

    assert await sweep.tick() == ()
    assert port.screen_reads == 0
    assert ingest.calls == 0


@pytest.mark.asyncio
async def test_sweep_never_ingests_with_a_missing_config_dir_env(
    database: Database, bindings: CmuxSurfaceBindings, profile_dir: Path
) -> None:
    seed_cell(database)
    seed_profile_lease(database)
    bind_demo_lead(bindings)
    port = FakePort(live={LEAD}, screen=GENERIC_FABLE_LINE)
    ingest = RecordingIngest()
    sweep = CmuxSeatCapacitySweep(
        bindings=bindings,
        port=port,
        ingest=ingest,
        database=database,
        root_probe=_root_probe_for(_live_root()),
        profile_dirs=_profile_dirs_for("max-a", profile_dir),
        environ=lambda pid: {},
    )

    assert await sweep.tick() == ()
    assert port.screen_reads == 0
    assert ingest.calls == 0


@pytest.mark.asyncio
async def test_sweep_observes_nothing_without_a_profile_directory_resolver(
    database: Database,
    bindings: CmuxSurfaceBindings,
    profile_dir: Path,
    trusted_claude: Path,
    seat_cwd: Path,
) -> None:
    """Merger correction 9c9f9386 packet 1: missing or foreign process/
    launch/profile/route authority must refuse before any capacity or
    lifecycle effects, including when a profile-directory resolver
    fails -- an unwired ``profile_dirs`` (``None``) is exactly that
    failure, even for an otherwise fully proven seat."""

    seed_cell(database)
    seed_profile_lease(database)
    binding = bind_demo_lead(bindings)
    _authorize_default_seat(database, seat_cwd=seat_cwd, generation=binding.generation)
    port = FakePort(live={LEAD}, screen=GENERIC_FABLE_LINE)
    ingest = RecordingIngest()
    sweep = CmuxSeatCapacitySweep(
        bindings=bindings,
        port=port,
        ingest=ingest,
        database=database,
        root_probe=_root_probe_for(_live_root(cwd=str(seat_cwd))),
        profile_dirs=None,
        environ=_environ_for(profile_dir),
        which=_which_for(trusted_claude),
    )

    assert await sweep.tick() == ()
    assert port.screen_reads == 0
    assert ingest.calls == 0

    authority = freeze_seat_authority(
        database,
        binding,
        root_probe=_root_probe_for(_live_root(cwd=str(seat_cwd))),
        profile_dirs=None,
        environ=_environ_for(profile_dir),
        which=_which_for(trusted_claude),
    )
    assert authority is None


@pytest.mark.asyncio
async def test_sweep_never_ingests_a_lease_belonging_to_another_project(
    database: Database, bindings: CmuxSurfaceBindings, profile_dir: Path
) -> None:
    seed_cell(database)
    seed_profile_lease(database, project_key="other-project")
    bind_demo_lead(bindings)
    port = FakePort(live={LEAD}, screen=GENERIC_FABLE_LINE)
    ingest = RecordingIngest()
    sweep = CmuxSeatCapacitySweep(
        bindings=bindings,
        port=port,
        ingest=ingest,
        database=database,
        root_probe=_root_probe_for(_live_root()),
        profile_dirs=_profile_dirs_for("max-a", profile_dir),
        environ=_environ_for(profile_dir),
    )

    assert await sweep.tick() == ()
    assert port.screen_reads == 0
    assert ingest.calls == 0


@pytest.mark.asyncio
async def test_sweep_discards_a_read_across_a_binding_replacement(
    database: Database,
    bindings: CmuxSurfaceBindings,
    profile_dir: Path,
    trusted_claude: Path,
    seat_cwd: Path,
) -> None:
    seed_cell(database)
    seed_profile_lease(database)
    binding = bind_demo_lead(bindings)
    _authorize_default_seat(database, seat_cwd=seat_cwd, generation=binding.generation)
    ingest = RecordingIngest()
    port = ReplacingPort(
        live={LEAD, FRESH},
        screen=GENERIC_FABLE_LINE,
        bindings=bindings,
        binding_id=binding.binding_id,
        new_ref=FRESH,
    )
    sweep = CmuxSeatCapacitySweep(
        bindings=bindings,
        port=port,
        ingest=ingest,
        database=database,
        root_probe=_root_probe_for(_live_root(cwd=str(seat_cwd))),
        profile_dirs=_profile_dirs_for("max-a", profile_dir),
        environ=_environ_for(profile_dir),
        which=_which_for(trusted_claude),
    )

    assert await sweep.tick() == ()
    assert ingest.calls == 0
    # The replacement itself is durable even though its evidence was
    # discarded.
    current = bindings.active_lead("cell-demo")
    assert current is not None
    assert current.generation == binding.generation + 1


@pytest.mark.asyncio
async def test_sweep_discards_a_read_across_a_root_pid_change(
    database: Database, bindings: CmuxSurfaceBindings, profile_dir: Path
) -> None:
    seed_cell(database)
    seed_profile_lease(database)
    bind_demo_lead(bindings)
    port = FakePort(live={LEAD}, screen=GENERIC_FABLE_LINE)
    ingest = RecordingIngest()
    sweep = CmuxSeatCapacitySweep(
        bindings=bindings,
        port=port,
        ingest=ingest,
        database=database,
        root_probe=_sequenced_root_probe(_live_root(pid=100), _live_root(pid=200)),
        profile_dirs=_profile_dirs_for("max-a", profile_dir),
        environ=_environ_for(profile_dir),
    )

    assert await sweep.tick() == ()
    assert ingest.calls == 0


@pytest.mark.asyncio
async def test_sweep_carries_the_exact_reset_the_provider_printed(
    database: Database,
    bindings: CmuxSurfaceBindings,
    profile_dir: Path,
    trusted_claude: Path,
    seat_cwd: Path,
) -> None:
    seed_cell(database)
    seed_profile_lease(database)
    binding = bind_demo_lead(bindings)
    _authorize_default_seat(database, seat_cwd=seat_cwd, generation=binding.generation)
    port = FakePort(live={LEAD}, screen=TRANSCRIPT + EXACT_RESET_FABLE_LINE + "\n")
    ingest = RecordingIngest(_recorded())
    fixed_now = datetime(2026, 8, 26, 0, 0, tzinfo=UTC)
    sweep = CmuxSeatCapacitySweep(
        bindings=bindings,
        port=port,
        ingest=ingest,
        database=database,
        now=lambda: fixed_now,
        root_probe=_root_probe_for(_live_root(cwd=str(seat_cwd))),
        profile_dirs=_profile_dirs_for("max-a", profile_dir),
        environ=_environ_for(profile_dir),
        which=_which_for(trusted_claude),
    )

    recorded = await sweep.tick()

    assert recorded == ("cell-demo",)
    [observation] = ingest.observations
    assert observation.limit_kind == "fable"
    assert observation.resets_at == datetime(2026, 8, 26, 5, 20, tzinfo=UTC)


@pytest.mark.asyncio
async def test_sweep_generic_fable_line_carries_no_reset(
    database: Database,
    bindings: CmuxSurfaceBindings,
    profile_dir: Path,
    trusted_claude: Path,
    seat_cwd: Path,
) -> None:
    seed_cell(database)
    seed_profile_lease(database)
    binding = bind_demo_lead(bindings)
    _authorize_default_seat(database, seat_cwd=seat_cwd, generation=binding.generation)
    port = FakePort(live={LEAD}, screen=GENERIC_FABLE_LINE)
    ingest = RecordingIngest(_recorded())
    sweep = CmuxSeatCapacitySweep(
        bindings=bindings,
        port=port,
        ingest=ingest,
        database=database,
        root_probe=_root_probe_for(_live_root(cwd=str(seat_cwd))),
        profile_dirs=_profile_dirs_for("max-a", profile_dir),
        environ=_environ_for(profile_dir),
        which=_which_for(trusted_claude),
    )

    recorded = await sweep.tick()

    assert recorded == ("cell-demo",)
    [observation] = ingest.observations
    assert observation.resets_at is None


# -- CmuxSeatCapacitySweep reprove (INFRA-302 HEAD) -----------------------
#
# The sweep hands the ingest its own ``reprove`` -- a re-freeze of the
# managed seat authority, including the live ``claude`` root process --
# for the ingest to consult from inside its mutation transaction, well
# after this tick's own freeze/read/re-freeze. These tests capture the
# exact callable the real sweep constructed (via RecordingIngest) and
# call it after mutating durable state out from under it, the same way
# the ingest would call it later from inside its own transaction.


@pytest.mark.asyncio
async def test_sweep_reprove_answers_true_when_the_managed_seat_is_unchanged(
    database: Database,
    bindings: CmuxSurfaceBindings,
    profile_dir: Path,
    trusted_claude: Path,
    seat_cwd: Path,
) -> None:
    seed_cell(database)
    seed_profile_lease(database)
    binding = bind_demo_lead(bindings)
    _authorize_default_seat(database, seat_cwd=seat_cwd, generation=binding.generation)
    port = FakePort(live={LEAD}, screen=GENERIC_FABLE_LINE)
    ingest = RecordingIngest(_recorded())
    sweep = CmuxSeatCapacitySweep(
        bindings=bindings,
        port=port,
        ingest=ingest,
        database=database,
        root_probe=_root_probe_for(_live_root(cwd=str(seat_cwd))),
        profile_dirs=_profile_dirs_for("max-a", profile_dir),
        environ=_environ_for(profile_dir),
        which=_which_for(trusted_claude),
    )

    recorded = await sweep.tick()

    assert recorded == ("cell-demo",)
    reprove = ingest.reproves[-1]
    assert reprove is not None
    assert reprove() is True


@pytest.mark.asyncio
async def test_sweep_reprove_answers_false_after_the_lead_binding_is_rebound(
    database: Database,
    bindings: CmuxSurfaceBindings,
    profile_dir: Path,
    trusted_claude: Path,
    seat_cwd: Path,
) -> None:
    """A rebind that advances the lead binding's generation, landing
    after this tick's own observation, must be visible to the captured
    ``reprove``: it re-freezes the CURRENT managed seat, never the one
    this tick froze."""

    seed_cell(database)
    seed_profile_lease(database)
    binding = bind_demo_lead(bindings)
    _authorize_default_seat(database, seat_cwd=seat_cwd, generation=binding.generation)
    port = FakePort(live={LEAD}, screen=GENERIC_FABLE_LINE)
    ingest = RecordingIngest(_recorded())
    sweep = CmuxSeatCapacitySweep(
        bindings=bindings,
        port=port,
        ingest=ingest,
        database=database,
        root_probe=_root_probe_for(_live_root(cwd=str(seat_cwd))),
        profile_dirs=_profile_dirs_for("max-a", profile_dir),
        environ=_environ_for(profile_dir),
        which=_which_for(trusted_claude),
    )

    recorded = await sweep.tick()
    assert recorded == ("cell-demo",)
    reprove = ingest.reproves[-1]
    assert reprove is not None

    bindings.replace(binding.binding_id, FRESH, reason="rebind after observation")

    assert reprove() is False


@pytest.mark.asyncio
async def test_sweep_reprove_answers_false_after_the_root_process_disappears(
    database: Database,
    bindings: CmuxSurfaceBindings,
    profile_dir: Path,
    trusted_claude: Path,
    seat_cwd: Path,
) -> None:
    """A root-process teardown landing after this tick's own observation
    must also be visible to the captured ``reprove``: it re-runs the
    full live-process proof, not merely a durable-row check."""

    seed_cell(database)
    seed_profile_lease(database)
    binding = bind_demo_lead(bindings)
    _authorize_default_seat(database, seat_cwd=seat_cwd, generation=binding.generation)
    port = FakePort(live={LEAD}, screen=GENERIC_FABLE_LINE)
    ingest = RecordingIngest(_recorded())
    live_root: ProcessCandidate | None = _live_root(cwd=str(seat_cwd))

    def mutable_root_probe(session_id: str) -> ProcessCandidate | None:
        if live_root is None or session_id != SESSION:
            return None
        return live_root

    sweep = CmuxSeatCapacitySweep(
        bindings=bindings,
        port=port,
        ingest=ingest,
        database=database,
        root_probe=mutable_root_probe,
        profile_dirs=_profile_dirs_for("max-a", profile_dir),
        environ=_environ_for(profile_dir),
        which=_which_for(trusted_claude),
    )

    recorded = await sweep.tick()
    assert recorded == ("cell-demo",)
    reprove = ingest.reproves[-1]
    assert reprove is not None

    live_root = None  # the seat's live claude root process has exited

    assert reprove() is False


@pytest.mark.asyncio
async def test_sweep_fails_closed_on_a_malformed_reset_zone(
    database: Database, bindings: CmuxSurfaceBindings, profile_dir: Path
) -> None:
    seed_cell(database)
    seed_profile_lease(database)
    bind_demo_lead(bindings)
    port = FakePort(live={LEAD}, screen=TRANSCRIPT + MALFORMED_ZONE_FABLE_LINE + "\n")
    ingest = RecordingIngest()
    sweep = CmuxSeatCapacitySweep(
        bindings=bindings,
        port=port,
        ingest=ingest,
        database=database,
        root_probe=_root_probe_for(_live_root()),
        profile_dirs=_profile_dirs_for("max-a", profile_dir),
        environ=_environ_for(profile_dir),
    )

    assert await sweep.tick() == ()
    assert ingest.calls == 0


# -- Real observer-to-ingestion path (INFRA-302 packets 1 and 2) ---------
#
# The tests above exercise ``freeze_seat_authority``/``parse_seat_
# capacity_screen`` through the real sweep but a scripted ``ingest``
# double. The reviewer's evidence for both packets drove the real
# ``CmuxSeatCapacitySweep`` through a real ``ProjectCellService`` on an
# isolated database -- the tests below do the same, modeled on
# ``tests/test_cells.py``'s own
# ``test_seat_capacity_sweep_ingests_the_live_seat_outcome_end_to_end``
# (read-only there; reproduced here for full ownership).


async def _dispatch_fully_proven_seat(
    database: Database,
    tmp_path: Path,
    trusted_claude: Path,
    *,
    screen: str,
) -> tuple[CmuxSeatCapacitySweep, str]:
    """A real ``ProjectCellService`` dispatch plus a real sweep wired
    with EVERY axis of managed provenance proven: trusted executable,
    durable managed launch naming the live pid, a durable lead cwd
    equal to the live process's own, the profile's exact
    ``CLAUDE_CONFIG_DIR`` with no foreign provider overrides, and a
    matching ``--model``. Returns the sweep (reading ``screen``) and
    the dispatched cell id."""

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
    bindings = CmuxSurfaceBindings(
        database=database,
        events=EventStore(database),
        now=lambda: NOW,
        ids=lambda: "binding-1",
    )
    binding = bindings.bind_lead(
        project_key="demo",
        cell_id=cell_id,
        session_id=session_id,
        profile_alias="max-a",
        ref=LEAD,
    )
    seat_cwd = tmp_path / "seat-worktree"
    seat_cwd.mkdir()
    seed_lead_cwd(database, session_id=session_id, project_key="demo", cwd=seat_cwd)
    command = f"claude --resume {session_id} --model sonnet"
    seed_managed_launch(
        database,
        cell_id=cell_id,
        session_id=session_id,
        generation=binding.generation,
        seat_pid=4242,
        command=command,
    )
    config_dir = registry.get("max-a").config_dir
    root = ProcessCandidate(
        pid=4242,
        ppid=1,
        argv=("claude", "--resume", session_id, "--model", "sonnet"),
        cwd=str(seat_cwd),
    )

    def root_probe(candidate_session: str) -> ProcessCandidate | None:
        return root if candidate_session == session_id else None

    port = FakePort(live={LEAD}, screen=screen)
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
    return sweep, cell_id


@pytest.mark.asyncio
async def test_seat_capacity_sweep_ingests_a_fully_proven_seat_end_to_end(
    database: Database, tmp_path: Path, trusted_claude: Path
) -> None:
    """INFRA-302 packet 1, required test 2: the exact current managed
    seat -- process, terminal, session, profile and intended
    first-party route all proven -- still supplies Fable-cap evidence
    end to end through the real sweep and the real service."""

    sweep, cell_id = await _dispatch_fully_proven_seat(
        database, tmp_path, trusted_claude, screen=GENERIC_FABLE_LINE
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


@pytest.mark.asyncio
async def test_seat_capacity_sweep_zero_effects_for_a_foreign_candidate_end_to_end(
    database: Database, tmp_path: Path, trusted_claude: Path
) -> None:
    """INFRA-302 packet 1, required test 1: a candidate combining every
    missing axis of managed provenance -- an interpreter running a
    script named ``claude``, no managed-launch/PID proof, an unrelated
    cwd/terminal, no profile resolution, and foreign Bedrock
    provider/model overrides -- must never reach the real service:
    zero cap events, observations, cooldown changes, handoffs, or
    queue items."""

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
    bindings = CmuxSurfaceBindings(
        database=database,
        events=EventStore(database),
        now=lambda: NOW,
        ids=lambda: "binding-1",
    )
    bindings.bind_lead(
        project_key="demo",
        cell_id=cell_id,
        session_id=session_id,
        profile_alias="max-a",
        ref=LEAD,
    )
    unrelated_cwd = tmp_path / "unrelated-terminal"
    unrelated_cwd.mkdir()
    foreign = ProcessCandidate(
        pid=9999,
        ppid=1,
        argv=("/usr/bin/python3", "/tmp/claude", "--resume", session_id),
        cwd=str(unrelated_cwd),
    )

    def foreign_root(candidate_session: str) -> ProcessCandidate | None:
        return foreign if candidate_session == session_id else None

    port = FakePort(live={LEAD}, screen=GENERIC_FABLE_LINE)
    sweep = CmuxSeatCapacitySweep(
        bindings=bindings,
        port=port,
        ingest=service.report_provider_limit,
        database=database,
        root_probe=foreign_root,
        # Missing profile resolution: the resolver is wired but never
        # finds a directory for any alias.
        profile_dirs=lambda alias: None,
        environ=lambda pid: {
            "CLAUDE_CONFIG_DIR": str(tmp_path / "unrelated-config"),
            "CLAUDE_CODE_USE_BEDROCK": "1",
            "AWS_PROFILE": "foreign",
        },
        which=_which_for(trusted_claude),
    )

    assert await sweep.tick() == ()
    assert port.screen_reads == 0
    _assert_zero_writes(database, cell_id)


MULTILINE_PROMPT_QUOTE_SCREEN = (
    "❯ Please quote this exact diagnostic:\n"  # noqa: RUF001
    "  " + GENERIC_FABLE_LINE + "\n"
    "❯\n"  # noqa: RUF001
)
# The opening fence fell outside this bounded 40-line read; only the
# cap literal and the closing fence are visible.
FENCED_QUOTE_TAIL_SCREEN = "some earlier output\n" + GENERIC_FABLE_LINE + "\n```\n"
# A blank paragraph inside the quotation, not an indented continuation
# line: the prior parser bug (Merger correction 9c9f9386 packet 2)
# let the blank close the prompt block and read the cap literal free.
BLANK_PARAGRAPH_QUOTE_SCREEN = (
    "❯ Please quote this exact diagnostic:\n\n"  # noqa: RUF001
    + GENERIC_FABLE_LINE
    + "\n❯\n"  # noqa: RUF001
)
# Same shape, a rendered rule in place of the blank paragraph.
RULE_SEPARATOR_QUOTE_SCREEN = (
    "❯ Please quote this exact diagnostic:\n---\n"  # noqa: RUF001
    + GENERIC_FABLE_LINE
    + "\n❯\n"  # noqa: RUF001
)
# The analogous assistant-block quotation, across a blank paragraph.
ASSISTANT_BLOCK_QUOTE_SCREEN = (
    "⏺ Here is the exact diagnostic text:\n\n" + GENERIC_FABLE_LINE + "\n"
)
# Several unmarked continuation lines and rendered rules mixed
# together, deliberately not a fixed count -- still one open block.
SEVERAL_CONTINUATION_LINES_QUOTE_SCREEN = (
    "❯ Please quote this exact diagnostic:\n"  # noqa: RUF001
    "\n"
    "It is a sample error string, reported like this:\n"
    "---\n"
    "The diagnostic text follows on its own line below:\n"
    "\n"
    "===\n" + GENERIC_FABLE_LINE + "\n❯\n"  # noqa: RUF001
)
# The exact reproduction from Correction 28fdca75 packet 2 (module-
# level ``REPRODUCED_MULTILINE_QUOTE_SCREEN`` above): a blank
# paragraph, an ordinary continuation sentence, then the quoted cap.
# Sol correction 3d730c76 (fd958696 packet 2, remaining): a NESTED
# blockquote line inside the composer/assistant quotation used to
# replace the sticky block with a non-sticky one, whose next blank
# closed it and let the later quoted cap literal read as native; a
# balanced fence interlude cleared the enclosing block outright. Both
# shapes, with both prefixes, are the exact reproduced screens.
NESTED_BLOCKQUOTE_COMPOSER_SCREEN = (
    "❯ Please quote this exact diagnostic:\n"  # noqa: RUF001
    "\n"
    "> This is a quoted example\n"
    "\n"
    "It is a sample error string:\n" + GENERIC_FABLE_LINE + "\n❯\n"  # noqa: RUF001
)
NESTED_BLOCKQUOTE_ASSISTANT_SCREEN = NESTED_BLOCKQUOTE_COMPOSER_SCREEN.replace(
    "❯ Please", "⏺ Please", 1,  # noqa: RUF001
)
BALANCED_FENCE_COMPOSER_SCREEN = (
    "❯ Please quote this exact diagnostic:\n"  # noqa: RUF001
    "\n"
    "```text\n"
    "Example context\n"
    "```\n"
    "It is a sample error string:\n" + GENERIC_FABLE_LINE + "\n❯\n"  # noqa: RUF001
)
BALANCED_FENCE_ASSISTANT_SCREEN = BALANCED_FENCE_COMPOSER_SCREEN.replace(
    "❯ Please", "⏺ Please", 1,  # noqa: RUF001
)


def test_parser_refuses_nested_blockquotes_and_fences_inside_quotations() -> None:
    """Sol correction 3d730c76: neither a nested ``>`` line nor a balanced
    fence inside an open composer/assistant quotation is a positive
    current-outcome boundary; the later quoted cap literal refuses."""

    for screen in (
        NESTED_BLOCKQUOTE_COMPOSER_SCREEN,
        NESTED_BLOCKQUOTE_ASSISTANT_SCREEN,
        BALANCED_FENCE_COMPOSER_SCREEN,
        BALANCED_FENCE_ASSISTANT_SCREEN,
    ):
        assert parse_seat_capacity_screen(screen) is None, screen


def test_parser_accepts_a_native_outcome_after_a_completed_prompt_and_fence() -> None:
    """Positive control for the same correction: a completed ``>`` prompt
    closed at its blank, a balanced fence at top level, then the genuine
    current outcome -- still positively identified, with no reliance on
    a fixed line count."""

    screen = (
        "> implement the thing\n"
        "\n"
        "```text\n"
        "some tool output\n"
        "more output\n"
        "```\n"
        "\n" + GENERIC_FABLE_LINE + "\n❯\n"  # noqa: RUF001
    )
    evidence = parse_seat_capacity_screen(screen)
    assert evidence is not None and evidence.limit_kind == "fable"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "screen",
    [
        MULTILINE_PROMPT_QUOTE_SCREEN,
        FENCED_QUOTE_TAIL_SCREEN,
        BLANK_PARAGRAPH_QUOTE_SCREEN,
        RULE_SEPARATOR_QUOTE_SCREEN,
        ASSISTANT_BLOCK_QUOTE_SCREEN,
        REPRODUCED_MULTILINE_QUOTE_SCREEN,
        SEVERAL_CONTINUATION_LINES_QUOTE_SCREEN,
        NESTED_BLOCKQUOTE_COMPOSER_SCREEN,
        NESTED_BLOCKQUOTE_ASSISTANT_SCREEN,
        BALANCED_FENCE_COMPOSER_SCREEN,
        BALANCED_FENCE_ASSISTANT_SCREEN,
    ],
)
async def test_seat_capacity_sweep_zero_effects_for_ambiguous_quotations_end_to_end(
    database: Database, tmp_path: Path, trusted_claude: Path, screen: str
) -> None:
    """INFRA-302 packet 2, required test 1: a multiline user-prompt
    quotation of the cap literal, a fenced quotation whose opening
    fence is outside the bounded read, a blank paragraph or rendered
    rule inside a prompt's quotation, the analogous assistant
    quotation, the exact reproduced blank/continuation-sentence/quote
    screen from Correction 28fdca75 packet 2, and several mixed
    unmarked continuation lines and rendered rules, must never become
    evidence even though every managed-identity axis is fully proven
    -- zero cap events, observations, cooldown changes, handoffs, or
    queue items."""

    sweep, cell_id = await _dispatch_fully_proven_seat(
        database, tmp_path, trusted_claude, screen=screen
    )

    assert await sweep.tick() == ()
    _assert_zero_writes(database, cell_id)


@pytest.mark.parametrize(
    "mutation", ["historical", "missing_status", "clock_mismatch"]
)
def test_session_footer_requires_a_current_pane_and_matching_status(
    mutation: str,
) -> None:
    screen = (
        Path(__file__).parent / "fixtures/watchdog/session-limit-with-agent-footer.txt"
    ).read_text()
    if mutation == "historical":
        screen += "\n❯ continue\nAll tests passed.\n❯\n"  # noqa: RUF001
    elif mutation == "missing_status":
        screen = screen.replace("⚠ /usage-credits to continue now", "normal status")
    else:
        screen = screen.replace(
            "⚠ Usage limit reached · continuing automatically at 1:50pm",
            "⚠ Usage limit reached · continuing automatically at 2:50pm",
        )
    assert parse_seat_capacity_screen(screen, limit_kinds=WATCHDOG_LIMIT_KINDS) is None


def test_session_cap_requires_watchdog_opt_in() -> None:
    screen = "You've hit your session limit · resets 1:50pm (America/Chicago)"
    assert parse_seat_capacity_screen(screen) is None
    result = parse_seat_capacity_screen(screen, limit_kinds=WATCHDOG_LIMIT_KINDS)
    assert result is not None and result.limit_kind == "session"


# -- INFRA-382 packet 1 correction: native-footer recognition integrated
# with the parser's own structural currentness proof, rather than an
# independent raw-screen regex ---------------------------------------

_FOOTER_RULE = "─" * 20


def _footer_block(clock: str = "1:50pm", composer: str = "❯ ") -> str:  # noqa: RUF001
    return (
        f"{_FOOTER_RULE}\n"
        f"{composer}\n"
        f"{_FOOTER_RULE}\n"
        f"⚠ Usage limit reached · continuing automatically at {clock} · esc to cancel\n"
        "⚠ /usage-credits to continue now\n"
    )


def _native_session_line(clock: str = "1:50pm", zone: str = "America/Chicago") -> str:
    return f"  ⎿  You've hit your session limit · resets {clock} ({zone})\n"


@pytest.mark.parametrize(
    "prefix",
    [
        "❯ Please inspect this pasted terminal screen:\n",  # noqa: RUF001
        "⏺ Here is the captured terminal footer:\n",
    ],
)
def test_session_footer_refuses_when_wrapped_in_an_open_quotation(
    prefix: str,
) -> None:
    """P1: the footer's structural currentness proof is integrated with
    the parser's OWN open-composer/open-assistant bookkeeping -- a
    footer pasted inside a still-open draft or assistant explanation is
    exactly as untrustworthy as any other quoted cap literal, never a
    hit on the strength of an independent raw-screen regex."""

    screen = prefix + _footer_block()

    assert parse_seat_capacity_screen(screen, limit_kinds=WATCHDOG_LIMIT_KINDS) is None


@pytest.mark.parametrize(
    "newer_work",
    [
        "⏺ Continued after reset; actively working now.\n",
        "Build completed successfully.\n",
    ],
)
def test_session_footer_refuses_when_superseded_by_newer_work(
    newer_work: str,
) -> None:
    """P1: newer assistant or ordinary work appended after an otherwise
    valid footer makes it historical -- the same fail-closed result as
    a quoted footer, never a stale positive."""

    screen = _native_session_line() + "\n" + _footer_block() + "\n" + newer_work

    assert parse_seat_capacity_screen(screen, limit_kinds=WATCHDOG_LIMIT_KINDS) is None


def test_session_footer_permits_its_own_trailing_status_chrome() -> None:
    """Positive control alongside the refusal above: the TUI's own
    fixed post-footer status area -- the bypass-permission/shell-count
    line, the current-branch indicator, and a subagent status row --
    is permitted chrome, never superseding work."""

    screen = (
        _native_session_line()
        + "\n"
        + _footer_block()
        + "  ⏵⏵ bypass permissions on · 4 shells · ← 1 agent · ↓ to manage"
        "        ✔ Update installed · Restart to update\n\n"
        "  ⏺ main\n"
        "  ◯ general-purpose  Inspecting neighbouring commit c51c3dcd87"
        "                      41m 14s · ↓ 329.2k tokens\n"
    )

    result = parse_seat_capacity_screen(screen, limit_kinds=WATCHDOG_LIMIT_KINDS)

    assert result == SeatCapacityEvidence(
        limit_kind="session",
        line="You've hit your session limit · resets 1:50pm (America/Chicago)",
    )


# -- INFRA-382 critique of 75c6fe15: F1 (a quoted capped pane below a
# live input box), F5 (a non-empty composer) and F2 (the apostrophe
# class) ---------------------------------------------------------------

_LIVE_INPUT_BOX = (
    f"{_FOOTER_RULE}\n"
    "❯ \n"  # noqa: RUF001
    f"{_FOOTER_RULE}\n"
    "  ? for shortcuts\n"
)
#: How a control-channel message the seat was DELIVERED renders at the
#: top of its own pane -- column zero, opening no block of its own.
_CONTROL_MESSAGE = (
    "← hermes-control: Corrections 6209fa098cc74cac93a559d1607a064e ready.\n"
)


def _indented(text: str, width: int = 2) -> str:
    return "".join(" " * width + line + "\n" for line in text.splitlines())


@pytest.mark.parametrize(
    "quoted",
    [
        pytest.param(
            _CONTROL_MESSAGE + _native_session_line() + _footer_block(),
            id="column_zero",
        ),
        pytest.param(
            _CONTROL_MESSAGE
            + _indented(_native_session_line() + _footer_block()),
            id="indented_user_message_render",
        ),
    ],
)
def test_session_footer_refuses_when_a_live_input_box_follows_it(
    quoted: str,
) -> None:
    """F1 (Blocker): a control message that QUOTES a capped pane renders
    at column zero and opens no block, so nothing above the footer
    disqualifies it. What proves the seat is not itself capped is the
    pane's own live input box rendered BELOW the quotation: a seat
    waiting out its own cap has no second composer under the footer.
    Every row of that box matches ``_CHROME_LINE`` individually, so only
    the whole rule/composer/rule shape, checked before the generic
    chrome rule, can see it.

    This is a hard refusal, not a fall-through: the general per-line
    classifier must not then pick the quoted literal up either.
    """

    assert (
        parse_seat_capacity_screen(
            quoted + _LIVE_INPUT_BOX, limit_kinds=WATCHDOG_LIMIT_KINDS
        )
        is None
    )


def test_session_footer_still_classifies_with_its_own_trailing_rule() -> None:
    """Positive control for the check above: a LONE rule below a genuine
    footer -- the TUI draws them freely -- is still ordinary chrome. Only
    a complete box, composer row included, is newer work."""

    screen = (
        _native_session_line()
        + "\n"
        + _footer_block()
        + f"{_FOOTER_RULE}\n"
        + "  ⏵⏵ bypass permissions on · 4 shells · ← 1 agent · ↓ to manage\n"
    )

    result = parse_seat_capacity_screen(screen, limit_kinds=WATCHDOG_LIMIT_KINDS)

    assert result is not None and result.limit_kind == "session"


@pytest.mark.parametrize(
    "composer",
    [
        pytest.param("❯ ", id="empty"),  # noqa: RUF001
        pytest.param("❯ continue please", id="typed_but_unsubmitted"),  # noqa: RUF001
        pytest.param("❯ quoted limit in operator draft", id="draft"),  # noqa: RUF001
    ],
)
def test_session_footer_classifies_whatever_the_composer_holds(
    composer: str,
) -> None:
    """F5 (Major): requiring an EXACTLY empty composer meant one typed
    character -- an operator keystroke, a partially delivered nudge --
    produced no footer index at all and the pane fell through to
    ``uncertain``. Since the trailing-banner path does not classify a
    realistic live pane, that was the whole detector failing. The two
    ``⚠`` rows below the box carry the proof; the composer's contents
    carry none."""

    screen = _native_session_line() + "\n" + _footer_block(composer=composer)

    assert parse_seat_capacity_screen(screen, limit_kinds=WATCHDOG_LIMIT_KINDS) == (
        SeatCapacityEvidence(
            limit_kind="session",
            line="You've hit your session limit · resets 1:50pm (America/Chicago)",
        )
    )


@pytest.mark.parametrize(
    ("apostrophe", "classifies"),
    [
        pytest.param("'", True, id="ascii"),
        pytest.param("\u2019", True, id="typographic"),
        pytest.param("2", False, id="digit_is_not_an_apostrophe"),
        pytest.param("u", False, id="letter_is_not_an_apostrophe"),
    ],
)
def test_session_native_outcome_accepts_exactly_the_two_apostrophes(
    apostrophe: str, classifies: bool
) -> None:
    """F2 (Major): the character class was written inside a RAW string as
    ``['\\u2019]``, so it matched the literal characters of the
    escape sequence and missed U+2019 itself. It is now
    ``claude.LIMIT_APOSTROPHE_CLASS`` -- the one definition
    ``classify_limit_text`` already used -- so the footer classifier and
    the general classifier can never disagree on the same provider copy.
    A smart-quote copy change no longer silently reverts this repair to
    ``uncertain``."""

    line = (
        f"  ⎿  You{apostrophe}ve hit your session limit · "
        "resets 1:50pm (America/Chicago)\n"
    )
    screen = line + "\n" + _footer_block()

    result = parse_seat_capacity_screen(screen, limit_kinds=WATCHDOG_LIMIT_KINDS)

    assert (result is not None and result.limit_kind == "session") is classifies


def test_session_footer_newest_fable_outcome_before_it_wins() -> None:
    """P1 family precedence: a newer Fable outcome, found after the
    last matching session line, wins outright over the session family
    the footer itself would otherwise imply."""

    screen = (
        _native_session_line()
        + "\n"
        + "You've reached your Fable limit.\n\n"
        + _footer_block()
    )

    result = parse_seat_capacity_screen(screen, limit_kinds=WATCHDOG_LIMIT_KINDS)

    assert result == SeatCapacityEvidence(
        limit_kind="fable", line="You've reached your Fable limit."
    )


def test_session_footer_newest_monthly_spend_outcome_before_it_wins() -> None:
    """P1 family precedence, the horizonless family: a newer monthly-
    spend outcome wins outright, and stays horizonless (its own line
    carries a session-reset clock that must never be mistaken for the
    monthly-spend cap's own reset -- there is none)."""

    screen = (
        _native_session_line()
        + "\n"
        + MONTHLY_SPEND_LINE
        + "\n\n"
        + _footer_block()
    )

    result = parse_seat_capacity_screen(screen, limit_kinds=WATCHDOG_LIMIT_KINDS)

    assert result == SeatCapacityEvidence(
        limit_kind="monthly_spend", line=MONTHLY_SPEND_LINE
    )


def test_session_footer_refuses_a_conflicting_reset_clock_before_it() -> None:
    """P1: the newest applicable session-family line before the footer
    must name the SAME reset the footer itself displays -- a
    conflicting clock refuses outright rather than trusting either the
    footer or the stale/foreign line it disagrees with."""

    screen = _native_session_line(clock="2:50pm") + "\n" + _footer_block(clock="1:50pm")

    assert parse_seat_capacity_screen(screen, limit_kinds=WATCHDOG_LIMIT_KINDS) is None


def test_session_footer_selects_the_last_of_two_matching_footers() -> None:
    """P1: ``re.search`` picking the FIRST footer occurrence was itself
    a bug -- a historical footer followed later by a genuinely current
    one must select the current (last) one, cross-validated against
    ITS OWN nearest matching native outcome, never the earlier one."""

    screen = (
        _native_session_line(clock="1:50pm")
        + "\n"
        + _footer_block(clock="1:50pm")
        + "\n⏺ Continued after reset; actively working now.\n\n"
        + _native_session_line(clock="2:50pm")
        + "\n"
        + _footer_block(clock="2:50pm")
    )

    result = parse_seat_capacity_screen(screen, limit_kinds=WATCHDOG_LIMIT_KINDS)

    assert result == SeatCapacityEvidence(
        limit_kind="session",
        line="You've hit your session limit · resets 2:50pm (America/Chicago)",
    )


# -- INFRA-382 correction 423324f1 packet 1: the footer/pre-footer scan
# shares ONE quote/fence/current-tail state proof, and a native
# ✻/⎿ marker is never an unconditional quotation closer -----------------

_OPEN_QUOTE_PREFIXES = [
    "❯ Please inspect this pasted terminal screen:\n",  # noqa: RUF001
    "⏺ Here is the captured terminal footer:\n",
]


def test_session_footer_parses_the_exact_committed_fixture_positive() -> None:
    """Retained positive control: the real, unmodified, COMPLETE
    committed fixture -- several full native session/status turns, a
    hermes-control readiness notice, and a real submitted prompt/
    assistant-reply pair, all resolved turn over turn -- still
    positively identifies its own current footer's session outcome."""

    screen = (
        Path(__file__).parent / "fixtures/watchdog/session-limit-with-agent-footer.txt"
    ).read_text()

    result = parse_seat_capacity_screen(screen, limit_kinds=WATCHDOG_LIMIT_KINDS)

    assert result == SeatCapacityEvidence(
        limit_kind="session",
        line="You've hit your session limit · resets 1:50pm (America/Chicago)",
    )


def _fixture_pre_footer_text() -> str:
    """The COMPLETE committed fixture's OWN real content strictly
    before its fixed five-line native footer -- reused as genuine
    established history so the wrapped-footer tests below exercise a
    screen that already carries real evidence to classify, rather than
    the bare, nothing-to-classify screen Sol's critique named
    (``prefix + _footer_block()`` alone passes vacuously: there is no
    matching outcome before the footer either way)."""

    fixture = (
        Path(__file__).parent / "fixtures/watchdog/session-limit-with-agent-footer.txt"
    ).read_text()
    lines = fixture.splitlines(keepends=True)
    for index, raw in enumerate(lines):
        stripped = raw.strip()
        if len(stripped) >= 10 and set(stripped) == {"─"}:
            return "".join(lines[:index])
    raise AssertionError("fixture footer rule not found")  # pragma: no cover


@pytest.mark.parametrize("prefix", _OPEN_QUOTE_PREFIXES)
def test_session_footer_refuses_when_wrapped_with_real_evidence_present(
    prefix: str,
) -> None:
    """P1: unlike ``prefix + _footer_block()`` alone (nothing to
    classify either way), a genuine native session outcome sits right
    before the wrapped footer here -- the quote-detection must still
    refuse rather than let the native marker unconditionally close the
    still-open draft/explanation and expose it."""

    screen = prefix + _native_session_line() + _footer_block()

    assert parse_seat_capacity_screen(screen, limit_kinds=WATCHDOG_LIMIT_KINDS) is None


@pytest.mark.parametrize("prefix", _OPEN_QUOTE_PREFIXES)
def test_session_footer_refuses_when_the_complete_fixtures_footer_is_wrapped(
    prefix: str,
) -> None:
    """P1, the strongest form: the COMPLETE committed fixture's own
    real pre-footer history (several genuine resolved turns) precedes
    a FRESH footer wrapped in an open draft/explanation -- the rich,
    already-resolved history must never let the wrapped footer itself
    be trusted; refusal, not a fall-through to the real history's own
    (now historical) outcome."""

    screen = _fixture_pre_footer_text() + prefix + _footer_block()

    assert parse_seat_capacity_screen(screen, limit_kinds=WATCHDOG_LIMIT_KINDS) is None


def _complete_fixture_text() -> str:
    """The COMPLETE committed fixture, byte-identical and unmodified,
    footer and all -- unlike ``_fixture_pre_footer_text`` above, which
    strips the fixture's own footer off so a fresh one can be appended
    after the prefix."""

    return (
        Path(__file__).parent / "fixtures/watchdog/session-limit-with-agent-footer.txt"
    ).read_text()


@pytest.mark.parametrize("prefix", _OPEN_QUOTE_PREFIXES)
def test_session_footer_refuses_when_prefixed_onto_the_complete_fixture(
    prefix: str,
) -> None:
    """P1 follow-up (top-lock rule): unlike prepending the prefix AFTER
    the fixture's own real history (above, already refused), prepending
    it BEFORE the COMPLETE, byte-identical, unmodified fixture -- its
    OWN footer, internal native markers, and real submitted-prompt/
    reply pair all still in place -- is the caveat's strongest,
    previously-unsolved form: the fixture's internal composer/assistant
    glyphs would otherwise open fresh sticky spans with no memory of the outer
    wrapper, closing it and leaking the fixture's own (real) session
    outcome through. The wrapper marker is the absolute first line of
    the read here, so the top-lock rule applies and refuses instead."""

    screen = prefix + _complete_fixture_text()

    assert parse_seat_capacity_screen(screen, limit_kinds=WATCHDOG_LIMIT_KINDS) is None


@pytest.mark.parametrize(
    "quoted_literal",
    [
        "You've reached your Fable limit.",
        "You've hit your monthly spend limit · your session limit resets "
        "4:00pm (America/Chicago)",
    ],
)
def test_session_footer_quoted_family_literal_never_wins_over_real_outcome(
    quoted_literal: str,
) -> None:
    """P1: a real native session outcome, then an assistant's open
    quotation of a monthly-spend or Fable literal, then a genuine
    native status line and the current footer -- the quoted family
    must never win; the real (earlier) session outcome does, because
    the quotation between them was never classified as applicable
    evidence in the first place."""

    screen = (
        _native_session_line()
        + "\n"
        + "⏺ Here is the pasted output for context:\n"
        + quoted_literal
        + "\n"
        + "\n"
        + "✻ Cooked for 1s · done 12:32 PM · 4 shells still running\n"
        + "\n"
        + _footer_block()
    )

    result = parse_seat_capacity_screen(screen, limit_kinds=WATCHDOG_LIMIT_KINDS)

    assert result == SeatCapacityEvidence(
        limit_kind="session",
        line="You've hit your session limit · resets 1:50pm (America/Chicago)",
    )


# --- INFRA-402: the watchdog's recognised banner set ------------------------

INFRA_402_MONTHLY_BANNER = (
    "You've hit your monthly spend limit · raise it at "
    "claude.ai/settings/usage?from=cc_cli_limit_message · your session "
    "limit resets 3:10pm (America/Chicago)"
)
INFRA_402_SESSION_BANNER = (
    "You've hit your session limit · resets 6:20pm (America/Chicago)"
)


def _watchdog_parse(screen: str) -> SeatCapacityEvidence | None:
    return parse_seat_capacity_screen(screen, limit_kinds=WATCHDOG_LIMIT_KINDS)


def _wrap_rows(text: str, width: int) -> str:
    """Word-wrap the way a TUI does: break at spaces only, drop them."""

    rows: list[str] = []
    for word in text.split(" "):
        if rows and len(rows[-1]) + 1 + len(word) <= width:
            rows[-1] += " " + word
        else:
            rows.append(word)
    return "\n".join(rows)


def test_infra_402_session_banner_is_a_watchdog_limit_only() -> None:
    """The rotation sweep's default set still leaves the session family
    out (it must never make a profile rotation-ineligible); the
    watchdog's own set recognises it."""

    screen = TRANSCRIPT + INFRA_402_SESSION_BANNER + "\n"

    assert parse_seat_capacity_screen(screen) is None
    evidence = _watchdog_parse(screen)
    assert evidence == SeatCapacityEvidence(
        limit_kind="session", line=INFRA_402_SESSION_BANNER
    )


@pytest.mark.parametrize(
    "single_token_reply",
    [
        "⏺ Done\n",
        "⏺ Rebased\n",
    ],
)
def test_session_footer_single_token_assistant_reply_never_mistaken_for_branch(
    single_token_reply: str,
) -> None:
    """P1: a single-token assistant reply shares the branch indicator's
    own glyph and shape, but never its FIXED POSITION (directly after
    the bypass-permission line) -- with no bypass line preceding it,
    it is newer work, not permitted chrome, and makes the footer
    historical."""

    screen = _native_session_line() + "\n" + _footer_block() + single_token_reply

    assert parse_seat_capacity_screen(screen, limit_kinds=WATCHDOG_LIMIT_KINDS) is None


@pytest.mark.parametrize(
    ("banner", "kind"),
    [
        (INFRA_402_MONTHLY_BANNER, "monthly_spend"),
        (INFRA_402_SESSION_BANNER, "session"),
        ("You've hit your monthly spend limit", "monthly_spend"),
        ("You've hit your session limit", "session"),
        ("You've hit your usage limit", "session"),
        ("You've reached your Fable limit · resets 12:20am (America/Chicago)", "fable"),
        (MONTHLY_SPEND_LINE, "monthly_spend"),
    ],
)
def test_infra_402_current_banners_classify_on_one_row(banner: str, kind: str) -> None:
    chrome = "\n\n────\n❯ \n────\n"  # noqa: RUF001
    evidence = _watchdog_parse(TRANSCRIPT + banner + chrome)

    assert evidence is not None
    assert evidence.limit_kind == kind
    assert evidence.line == banner[:SEAT_CAPACITY_LINE_LIMIT]


@pytest.mark.parametrize("width", [60, 80, 100, 120])
@pytest.mark.parametrize(
    "banner", [INFRA_402_MONTHLY_BANNER, MONTHLY_SPEND_LINE, INFRA_402_SESSION_BANNER]
)
def test_infra_402_a_word_wrapped_banner_is_rejoined(banner: str, width: int) -> None:
    wrapped = _wrap_rows(banner, width)

    evidence = _watchdog_parse(TRANSCRIPT + wrapped + "\n")

    assert evidence is not None
    assert evidence.line == banner[:SEAT_CAPACITY_LINE_LIMIT]
    # The default (rotation sweep) call rejoins a wrapped banner of ITS
    # families too, and still refuses the session family.
    default = parse_seat_capacity_screen(TRANSCRIPT + wrapped + "\n")
    if banner is INFRA_402_SESSION_BANNER:
        assert default is None
    else:
        assert default is not None and default.line == evidence.line


def test_infra_402_a_hard_wrapped_banner_still_classifies_with_its_reset() -> None:
    """A pane that hard-wraps mid-token: the rows are joined with a
    space (never guessed back together), the first row classifies, and
    the quoted reset still parses."""

    from datetime import UTC, datetime

    from hermes_orchestrator.provider_routes import parse_banner_reset

    wrapped = INFRA_402_MONTHLY_BANNER[:97] + "\n" + INFRA_402_MONTHLY_BANNER[97:]
    assert not INFRA_402_MONTHLY_BANNER[96:98].count(" ")

    evidence = _watchdog_parse(TRANSCRIPT + wrapped + "\n")

    assert evidence == SeatCapacityEvidence(
        limit_kind="monthly_spend",
        line=INFRA_402_MONTHLY_BANNER[:97] + " " + INFRA_402_MONTHLY_BANNER[97:],
    )
    assert parse_banner_reset(
        evidence.line, now=datetime(2026, 9, 17, 12, 0, tzinfo=UTC)
    ) == datetime(2026, 9, 17, 20, 10, tzinfo=UTC)


@pytest.mark.parametrize(
    "banner",
    [
        "You've hit your session limit · resets 6:20pm (America/Chicago) · "
        "/usage-credits to buy 5 more hours",
        "You've hit your monthly spend limit · raise it at "
        "claude.ai/settings/usage · /upgrade or /extra-usage to keep going",
        "You've hit your session limit · resets 6:20pm (America/Chicago) · "
        "Ask your admin (workspace owner) to raise the limit",
    ],
)
def test_infra_402_a_wrapped_banner_with_an_unlisted_clause_still_classifies(
    banner: str,
) -> None:
    """The tail is deliberately not parsed: provider copy the code has
    never seen classifies the same wrapped at 80 columns as on one row,
    instead of becoming a silent ``uncertain``."""

    one_row = _watchdog_parse(TRANSCRIPT + banner + "\n")
    wrapped = _watchdog_parse(TRANSCRIPT + _wrap_rows(banner, 80) + "\n")

    assert one_row is not None and wrapped is not None
    assert wrapped.limit_kind == one_row.limit_kind
    assert wrapped.line == banner


@pytest.mark.parametrize(
    "screen",
    [
        # A task-notification summary, on one row and wrapped so that
        # its continuation row begins with the banner text.
        TRANSCRIPT
        + "failed: Agent terminated early due to an API error: You've hit "
        "your session limit · resets 6:20pm\n",
        TRANSCRIPT
        + "failed: Agent terminated early due to an API error:\n"
        "You've hit your monthly spend limit · raise it at\n"
        "claude.ai/settings/usage?from=cc_cli_limit_message\n",
        # The lead quoting the banner inside a paragraph of its own output.
        "⏺ The child stopped. Its last line was\n"
        "You've hit your session limit · resets 6:20pm (America/Chicago)\n"
        "so I will retry it after the reset.\n",
        "⏺ The child stopped. Its last line was:\n\n"
        "You've hit your session limit · resets 6:20pm (America/Chicago)\n",
        TRANSCRIPT
        + "The pane said You've hit your session limit · resets 6:20pm "
        "(America/Chicago) and nothing else.\n",
        # A diff that adds the banner as a fixture.
        TRANSCRIPT
        + "+You've hit your session limit · resets 6:20pm (America/Chicago)\n",
        TRANSCRIPT
        + "```diff\n"
        "+You've hit your session limit · resets 6:20pm (America/Chicago)\n"
        "```\n",
        TRANSCRIPT
        + "    You've hit your session limit · resets 6:20pm (America/Chicago)\n",
        # A COMPLETE cap line followed by later output is a stale cap.
        TRANSCRIPT + "You've hit your session limit.\nRetrying the child now.\n",
        TRANSCRIPT + GENERIC_FABLE_LINE + "\nAll tests pass.\n",
        # More rows than any banner wraps to.
        TRANSCRIPT + _wrap_rows(INFRA_402_MONTHLY_BANNER, 24) + "\n",
    ],
)
def test_infra_402_a_banner_that_is_not_the_panes_own_outcome_is_refused(
    screen: str,
) -> None:
    assert _watchdog_parse(screen) is None


def test_infra_402_a_one_row_cap_under_an_unmarked_row_classifies_as_on_main() -> None:
    """No extra anchor for the watchdog: a one-row cap directly under
    an unmarked content row classifies exactly as it did before
    INFRA-402, for both callers. A quoted banner in real output sits
    under a marker block, which the parser refuses on its own."""

    screen = "some earlier output\n" + GENERIC_FABLE_LINE + "\n"

    assert parse_seat_capacity_screen(screen) is not None
    assert _watchdog_parse(screen) == parse_seat_capacity_screen(screen)
