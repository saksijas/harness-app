"""Tests for the hook-adoption read-back (INFRA-291, slice D).

Reviewer correction (packet 4): adoption is now proven causally, tied
to the ACTUAL LAUNCHED PROCESS INCARNATION recorded in
``managed_launches`` -- never inferred from
``channel_registrations.registered_at`` alone, which a mere reconnect
(INFRA-278) changes without the underlying process ever restarting.
See ``hook_adoption.py``'s module docstring for the full reason
vocabulary and exactly what each of the four causal conditions checks.

``hook_install.effective_hook_registration``/``verify_managed_
registration`` are stubbed onto the ``hook_install`` module directly
(monkeypatch) so these tests exercise only the READ-BACK logic in
isolation; everything else (the durable rows ``observe_hook_adoption``
reads: bindings, registrations, launches) is seeded for real through a
real :class:`Database`.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

import pytest

from hermes_orchestrator import hook_install
from hermes_orchestrator.db import Database
from hermes_orchestrator.hook_adoption import (
    CHANNEL_NOT_REGISTERED,
    HOOKS_ADOPTED,
    LAUNCH_NOT_RECORDED,
    MANAGED_ENV_MISSING,
    MANAGED_ENV_NOT_APPLIED,
    NO_LIVE_SEAT,
    SEAT_PREDATES_SETTINGS,
    SEAT_PROCESS_CHANGED,
    SETTINGS_INVALID,
    HookAdoptionState,
    observe_hook_adoption,
)
from hermes_orchestrator.managed_launches import settings_sha256

PROJECT = "demo"
CELL = "cell-1"
SESSION = "session-1"
OLD = "2026-01-01T00:00:00+00:00"
NEW = "2026-01-02T00:00:00+00:00"
NEWER = "2026-01-03T00:00:00+00:00"
PID = 4242
OTHER_PID = 9999


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def settings_path(tmp_path: Path) -> Path:
    path = tmp_path / "settings.json"
    path.write_text("{}", encoding="utf-8")
    _set_mtime(path, OLD)
    return path


def _set_mtime(path: Path, iso: str) -> None:
    epoch = datetime.fromisoformat(iso).timestamp()
    os.utime(path, (epoch, epoch))


def _stub_hook_install(
    monkeypatch: pytest.MonkeyPatch, *, diagnostics: tuple[str, ...] = ()
) -> None:
    monkeypatch.setattr(
        hook_install,
        "effective_hook_registration",
        lambda _path: "stub-registration",
        raising=False,
    )
    monkeypatch.setattr(
        hook_install,
        "verify_managed_registration",
        lambda _path: diagnostics,
        raising=False,
    )


def _seed_binding(
    database: Database,
    *,
    project_key: str = PROJECT,
    cell_id: str = CELL,
    session_id: str = SESSION,
    profile_alias: str = "max-a",
    state: str = "active",
    generation: int = 1,
) -> None:
    database.execute(
        "INSERT INTO cmux_surface_bindings("
        "binding_id, role, project_key, cell_id, session_id, profile_alias, "
        "workspace_uuid, surface_uuid, generation, state, created_at, "
        "updated_at) VALUES "
        "(?, 'lead', ?, ?, ?, ?, 'ws-1', 'sf-1', ?, ?, ?, ?)",
        (
            f"sb-{cell_id}-{generation}",
            project_key,
            cell_id,
            session_id,
            profile_alias,
            generation,
            state,
            OLD,
            OLD,
        ),
    )


def _seed_channel_registration(
    database: Database,
    *,
    project_key: str = PROJECT,
    cell_id: str = CELL,
    session_id: str = SESSION,
    generation: int = 1,
    state: str = "active",
    connected_at: str = NEW,
    registration_id: str = "reg-1",
    seat_pid: int | None = None,
) -> None:
    database.execute(
        "INSERT INTO channel_registrations("
        "registration_id, project_key, cell_id, session_id, profile_alias, "
        "generation, state, connected_at, closed_at, close_reason, peer_pid, "
        "seat_pid) VALUES (?, ?, ?, ?, 'max-a', ?, ?, ?, NULL, NULL, NULL, ?)",
        (
            registration_id,
            project_key,
            cell_id,
            session_id,
            generation,
            state,
            connected_at,
            seat_pid,
        ),
    )


#: Sentinel default for ``_seed_managed_launch``'s ``command`` -- means
#: "auto-build a command that literally carries whatever
#: ``hooks_disabled_env``/``cmux_hook_bin_env`` this row records",
#: distinct from an explicit ``None`` (a pre-5c86b7d6-packet-3 launch
#: row with no command evidence at all, which must fail closed).
_AUTO_COMMAND = object()


def _command_carrying(
    hooks_disabled_env: str | None, cmux_hook_bin_env: str | None
) -> str:
    """A resume command literally embedding the given env flags -- the
    exact shape ``hook_adoption._managed_env_applied`` checks for."""

    parts = ["env"]
    if hooks_disabled_env is not None:
        parts.append(f"CMUX_CLAUDE_HOOKS_DISABLED={hooks_disabled_env}")
    if cmux_hook_bin_env is not None:
        parts.append(f"CMUX_CLAUDE_HOOK_CMUX_BIN={cmux_hook_bin_env}")
    parts.extend(["claude", "--resume", "any-session"])
    return " ".join(parts)


def _seed_managed_launch(
    database: Database,
    *,
    launch_id: str = "launch-1",
    cell_id: str = CELL,
    session_id: str = SESSION,
    generation: int = 1,
    seat_pid: int | None = None,
    settings_sha256_value: str | None,
    hooks_disabled_env: str | None = "1",
    cmux_hook_bin_env: str | None = None,
    launched_at: str = OLD,
    command: object = _AUTO_COMMAND,
) -> None:
    resolved_command = (
        _command_carrying(hooks_disabled_env, cmux_hook_bin_env)
        if command is _AUTO_COMMAND
        else command
    )
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO managed_launches("
            "launch_id, cell_id, session_id, generation, seat_pid, "
            "settings_sha256, hooks_disabled_env, cmux_hook_bin_env, "
            "launched_at, command) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                launch_id,
                cell_id,
                session_id,
                generation,
                seat_pid,
                settings_sha256_value,
                hooks_disabled_env,
                cmux_hook_bin_env,
                launched_at,
                resolved_command,
            ),
        )


def _seed_adopted_seat(
    database: Database,
    settings_path: Path,
    *,
    seat_pid_on_launch: int | None,
    earliest_registration_pid: int | None,
    current_registration_pid: int | None,
) -> None:
    """A fully wired active binding + registered channel + a launch
    record whose settings hash matches ``settings_path``'s CURRENT
    content -- the healthy baseline every reason-specific test
    perturbs exactly one input away from."""

    _seed_binding(database, state="active")
    _seed_managed_launch(
        database,
        seat_pid=seat_pid_on_launch,
        settings_sha256_value=settings_sha256(settings_path),
    )
    if earliest_registration_pid is not None or seat_pid_on_launch is None:
        _seed_channel_registration(
            database,
            registration_id="reg-first",
            connected_at=OLD,
            state="superseded" if current_registration_pid is not None else "active",
            seat_pid=earliest_registration_pid,
        )
    if current_registration_pid is not None:
        _seed_channel_registration(
            database,
            registration_id="reg-current",
            connected_at=NEW,
            state="active",
            seat_pid=current_registration_pid,
        )


# --- SETTINGS_INVALID: checked before everything else -------------------


def test_settings_invalid_when_diagnostics_are_non_empty(
    database: Database, settings_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_hook_install(monkeypatch, diagnostics=("stop_hook_duplicated",))
    _seed_binding(database)
    _seed_channel_registration(database, connected_at=NEW)

    state = observe_hook_adoption(
        database,
        project_key=PROJECT,
        session_id=SESSION,
        profile_registry_or_settings_path=settings_path,
    )

    assert state.adopted is False
    assert state.reason == SETTINGS_INVALID
    assert state.settings_diagnostics == ("stop_hook_duplicated",)


def test_settings_invalid_wins_even_when_everything_else_would_adopt(
    database: Database, settings_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Diagnostics are checked FIRST -- a structurally broken settings
    file is never reported adopted no matter how favorable everything
    else looks."""

    _stub_hook_install(monkeypatch, diagnostics=("missing_stop_callback",))
    _seed_adopted_seat(
        database,
        settings_path,
        seat_pid_on_launch=PID,
        earliest_registration_pid=None,
        current_registration_pid=PID,
    )

    state = observe_hook_adoption(
        database,
        project_key=PROJECT,
        session_id=SESSION,
        profile_registry_or_settings_path=settings_path,
    )

    assert state.reason == SETTINGS_INVALID
    assert state.adopted is False


# --- NO_LIVE_SEAT ---------------------------------------------------------


def test_no_live_seat_when_no_binding_row_exists_at_all(
    database: Database, settings_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_hook_install(monkeypatch, diagnostics=())
    # deliberately no cmux_surface_bindings row

    state = observe_hook_adoption(
        database,
        project_key=PROJECT,
        session_id=SESSION,
        profile_registry_or_settings_path=settings_path,
    )

    assert state.adopted is False
    assert state.reason == NO_LIVE_SEAT
    assert state.channel is None
    assert state.seat_launched_at is None


def test_no_live_seat_when_the_newest_binding_is_not_active(
    database: Database, settings_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_hook_install(monkeypatch, diagnostics=())
    _seed_binding(database, state="lost")
    _seed_channel_registration(database, connected_at=NEW, state="active")

    state = observe_hook_adoption(
        database,
        project_key=PROJECT,
        session_id=SESSION,
        profile_registry_or_settings_path=settings_path,
    )

    assert state.adopted is False
    assert state.reason == NO_LIVE_SEAT


# --- CHANNEL_NOT_REGISTERED ------------------------------------------------


def test_channel_not_registered_when_no_registration_row_exists(
    database: Database, settings_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_hook_install(monkeypatch, diagnostics=())
    _seed_binding(database, state="active")
    # deliberately no channel_registrations row

    state = observe_hook_adoption(
        database,
        project_key=PROJECT,
        session_id=SESSION,
        profile_registry_or_settings_path=settings_path,
    )

    assert state.adopted is False
    assert state.reason == CHANNEL_NOT_REGISTERED
    assert state.channel is not None
    assert state.channel.active is False


def test_channel_not_registered_when_the_newest_registration_is_closed(
    database: Database, settings_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_hook_install(monkeypatch, diagnostics=())
    _seed_binding(database, state="active")
    _seed_channel_registration(database, connected_at=NEW, state="closed")

    state = observe_hook_adoption(
        database,
        project_key=PROJECT,
        session_id=SESSION,
        profile_registry_or_settings_path=settings_path,
    )

    assert state.adopted is False
    assert state.reason == CHANNEL_NOT_REGISTERED


def test_adopted_requires_an_active_channel_even_when_the_launch_is_perfect(
    database: Database, settings_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_hook_install(monkeypatch, diagnostics=())
    _seed_binding(database, state="active")
    _seed_managed_launch(
        database, seat_pid=PID, settings_sha256_value=settings_sha256(settings_path)
    )
    _seed_channel_registration(
        database, connected_at=NEW, state="closed", seat_pid=PID
    )

    state = observe_hook_adoption(
        database,
        project_key=PROJECT,
        session_id=SESSION,
        profile_registry_or_settings_path=settings_path,
    )

    assert state.adopted is False
    assert state.reason == CHANNEL_NOT_REGISTERED


def test_adopted_requires_a_live_binding_even_when_a_stale_channel_row_is_active(
    database: Database, settings_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_hook_install(monkeypatch, diagnostics=())
    _seed_binding(database, state="lost")
    _seed_channel_registration(database, connected_at=NEW, state="active")

    state = observe_hook_adoption(
        database,
        project_key=PROJECT,
        session_id=SESSION,
        profile_registry_or_settings_path=settings_path,
    )

    assert state.adopted is False
    assert state.reason == NO_LIVE_SEAT


# --- LAUNCH_NOT_RECORDED ----------------------------------------------------


def test_launch_not_recorded_when_no_managed_launches_row_exists(
    database: Database, settings_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A live, registered Seat whose generation was never recorded in
    ``managed_launches`` at all -- a pre-packet-4 seat, or a generation
    this launch-recording path was never wired for -- cannot be proven
    adopted; there is nothing to prove causality against."""

    _stub_hook_install(monkeypatch, diagnostics=())
    _seed_binding(database, state="active")
    _seed_channel_registration(database, connected_at=NEW, state="active", seat_pid=PID)
    # deliberately no managed_launches row

    state = observe_hook_adoption(
        database,
        project_key=PROJECT,
        session_id=SESSION,
        profile_registry_or_settings_path=settings_path,
    )

    assert state.adopted is False
    assert state.reason == LAUNCH_NOT_RECORDED
    assert state.launch is None


# --- MANAGED_ENV_MISSING -----------------------------------------------------


@pytest.mark.parametrize("hooks_disabled_env", [None, "0", "true"])
def test_managed_env_missing_when_the_launch_never_disabled_the_wrapper(
    database: Database,
    settings_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hooks_disabled_env: str | None,
) -> None:
    _stub_hook_install(monkeypatch, diagnostics=())
    _seed_binding(database, state="active")
    _seed_managed_launch(
        database,
        seat_pid=PID,
        settings_sha256_value=settings_sha256(settings_path),
        hooks_disabled_env=hooks_disabled_env,
    )
    _seed_channel_registration(database, connected_at=NEW, state="active", seat_pid=PID)

    state = observe_hook_adoption(
        database,
        project_key=PROJECT,
        session_id=SESSION,
        profile_registry_or_settings_path=settings_path,
    )

    assert state.adopted is False
    assert state.reason == MANAGED_ENV_MISSING


# --- MANAGED_ENV_NOT_APPLIED (5c86b7d6 packet 3) ----------------------------


def test_managed_env_not_applied_when_the_recorded_flag_is_absent_from_the_command(
    database: Database, settings_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's exact reproduction: ``hooks_disabled_env='1'`` is
    durably recorded, but the row's own ``command`` text (the exact
    command actually sent to the surface) never carries
    ``CMUX_CLAUDE_HOOKS_DISABLED=1`` at all -- the launch record and
    the real command sent have drifted apart, so this can never read
    back adopted even though the simpler ``MANAGED_ENV_MISSING`` check
    alone would have missed it."""

    _stub_hook_install(monkeypatch, diagnostics=())
    _seed_binding(database, state="active")
    _seed_managed_launch(
        database,
        seat_pid=PID,
        settings_sha256_value=settings_sha256(settings_path),
        hooks_disabled_env="1",
        # The actual command sent never carried the recorded flag --
        # exactly the reviewer's reproduction.
        command="claude --resume some-session",
    )
    _seed_channel_registration(database, connected_at=NEW, state="active", seat_pid=PID)

    state = observe_hook_adoption(
        database,
        project_key=PROJECT,
        session_id=SESSION,
        profile_registry_or_settings_path=settings_path,
    )

    assert state.adopted is False
    assert state.reason == MANAGED_ENV_NOT_APPLIED


def test_managed_env_not_applied_when_no_command_evidence_was_ever_recorded(
    database: Database, settings_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A launch row from before this correction -- ``command`` is
    ``None`` -- fails closed rather than being silently treated as
    having applied the env it claims."""

    _stub_hook_install(monkeypatch, diagnostics=())
    _seed_binding(database, state="active")
    _seed_managed_launch(
        database,
        seat_pid=PID,
        settings_sha256_value=settings_sha256(settings_path),
        hooks_disabled_env="1",
        command=None,
    )
    _seed_channel_registration(database, connected_at=NEW, state="active", seat_pid=PID)

    state = observe_hook_adoption(
        database,
        project_key=PROJECT,
        session_id=SESSION,
        profile_registry_or_settings_path=settings_path,
    )

    assert state.adopted is False
    assert state.reason == MANAGED_ENV_NOT_APPLIED


def test_managed_env_applied_when_both_flags_are_literal_substrings_of_the_command(
    database: Database, settings_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The positive case: both recorded env flags are literal
    substrings of the row's own command -- this check passes and
    (with everything else healthy) the seat reads back adopted."""

    _stub_hook_install(monkeypatch, diagnostics=())
    _seed_binding(database, state="active")
    _seed_managed_launch(
        database,
        seat_pid=PID,
        settings_sha256_value=settings_sha256(settings_path),
        hooks_disabled_env="1",
        cmux_hook_bin_env="/opt/cmux/bin/cmux",
        command=(
            "env CMUX_CLAUDE_HOOKS_DISABLED=1 "
            "CMUX_CLAUDE_HOOK_CMUX_BIN=/opt/cmux/bin/cmux "
            "claude --resume some-session"
        ),
    )
    _seed_channel_registration(database, connected_at=NEW, state="active", seat_pid=PID)

    state = observe_hook_adoption(
        database,
        project_key=PROJECT,
        session_id=SESSION,
        profile_registry_or_settings_path=settings_path,
    )

    assert state.adopted is True
    assert state.reason == HOOKS_ADOPTED


# --- SEAT_PREDATES_SETTINGS: the causal hash compare -----------------------


def test_seat_predates_settings_when_the_launch_hash_no_longer_matches(
    database: Database, settings_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The settings file was rewritten AFTER this launch recorded its
    own hash -- the running Seat's process never re-read it."""

    _stub_hook_install(monkeypatch, diagnostics=())
    _seed_binding(database, state="active")
    _seed_managed_launch(
        database, seat_pid=PID, settings_sha256_value="stale-hash-before-rewrite"
    )
    _seed_channel_registration(database, connected_at=NEW, state="active", seat_pid=PID)

    state = observe_hook_adoption(
        database,
        project_key=PROJECT,
        session_id=SESSION,
        profile_registry_or_settings_path=settings_path,
    )

    assert state.adopted is False
    assert state.reason == SEAT_PREDATES_SETTINGS


def test_old_process_settings_rewrite_then_reconnect_stays_not_adopted(
    database: Database, settings_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's exact reproduction: an unchanged binding launched
    Jan1 (settings hash recorded then), settings rewritten Jan2, and
    the channel only RECONNECTS (a fresh registration row, the SAME
    unchanged pid, INFRA-278) Jan3 -- must remain NOT adopted. Before
    this correction, ``channel.registered_at`` (Jan3, newer than the
    settings mtime) alone made this read HOOKS_ADOPTED=True; the causal
    hash comparison never lets a mere reconnect stand in for a restart.
    """

    _stub_hook_install(monkeypatch, diagnostics=())
    _seed_binding(database, state="active")
    # Launched Jan1 against the settings.json content AS IT WAS THEN.
    original_hash = settings_sha256(settings_path)
    _seed_managed_launch(
        database, seat_pid=PID, settings_sha256_value=original_hash, launched_at=OLD
    )
    # The FIRST connection since that launch: the SAME process, pid
    # unchanged.
    _seed_channel_registration(
        database,
        registration_id="reg-first",
        connected_at=OLD,
        state="superseded",
        seat_pid=PID,
    )
    # Settings rewritten Jan2 -- a genuinely different file now.
    settings_path.write_text(
        '{"hooks": {"Stop": [{"matcher": "*", "hooks": []}]}}', encoding="utf-8"
    )
    _set_mtime(settings_path, NEW)
    assert settings_sha256(settings_path) != original_hash
    # Jan3: the SAME process merely reconnects (hub restart, INFRA-278)
    # -- a fresh registration row, the identical pid, nothing restarted.
    _seed_channel_registration(
        database,
        registration_id="reg-reconnect",
        connected_at=NEWER,
        state="active",
        seat_pid=PID,
    )

    state = observe_hook_adoption(
        database,
        project_key=PROJECT,
        session_id=SESSION,
        profile_registry_or_settings_path=settings_path,
    )

    assert state.adopted is False
    assert state.reason == SEAT_PREDATES_SETTINGS
    # The reconnect's OWN registered_at is exposed for diagnostics, but
    # never consulted to decide the reason above -- it reads as the
    # newest (reconnect) timestamp regardless.
    assert state.seat_launched_at == NEWER


# --- SEAT_PROCESS_CHANGED: pid causal check ---------------------------------


def test_seat_process_changed_when_the_live_pid_does_not_match_the_launch(
    database: Database, settings_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A launch recorded ``seat_pid=PID`` (a causally-verified
    respawn), but the CURRENT live registration answers with a
    DIFFERENT pid -- some other process is running for this exact
    generation without any recorded managed launch producing it."""

    _stub_hook_install(monkeypatch, diagnostics=())
    _seed_binding(database, state="active")
    _seed_managed_launch(
        database, seat_pid=PID, settings_sha256_value=settings_sha256(settings_path)
    )
    _seed_channel_registration(
        database, connected_at=NEW, state="active", seat_pid=OTHER_PID
    )

    state = observe_hook_adoption(
        database,
        project_key=PROJECT,
        session_id=SESSION,
        profile_registry_or_settings_path=settings_path,
    )

    assert state.adopted is False
    assert state.reason == SEAT_PROCESS_CHANGED


def test_seat_process_changed_when_the_launch_pid_is_unconfirmed_and_none_registered(
    database: Database, settings_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ordinary launch never confirmed a pid (``seat_pid=NULL``),
    and no registration for this generation has ever recorded one
    either -- there is nothing to prove the live process is the one
    this launch produced, so it fails closed rather than assuming."""

    _stub_hook_install(monkeypatch, diagnostics=())
    _seed_binding(database, state="active")
    _seed_managed_launch(
        database, seat_pid=None, settings_sha256_value=settings_sha256(settings_path)
    )
    _seed_channel_registration(
        database, connected_at=NEW, state="active", seat_pid=None
    )

    state = observe_hook_adoption(
        database,
        project_key=PROJECT,
        session_id=SESSION,
        profile_registry_or_settings_path=settings_path,
    )

    assert state.adopted is False
    assert state.reason == SEAT_PROCESS_CHANGED


# --- HOOKS_ADOPTED: every causal condition holds ----------------------------


def test_hooks_adopted_with_a_causally_verified_launch_pid(
    database: Database, settings_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A causally-verified respawn (restart-stalled-lead/adopt-hooks)
    recorded its own confirmed pid -- adoption compares directly
    against it, independent of registration history."""

    _stub_hook_install(monkeypatch, diagnostics=())
    _seed_adopted_seat(
        database,
        settings_path,
        seat_pid_on_launch=PID,
        earliest_registration_pid=None,
        current_registration_pid=PID,
    )

    state = observe_hook_adoption(
        database,
        project_key=PROJECT,
        session_id=SESSION,
        profile_registry_or_settings_path=settings_path,
    )

    assert state.adopted is True
    assert state.reason == HOOKS_ADOPTED
    assert isinstance(state, HookAdoptionState)
    assert state.launch is not None
    assert state.launch.seat_pid == PID


def test_hooks_adopted_falls_back_to_the_earliest_registration_pid(
    database: Database, settings_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ordinary ``_activate_lead_seat`` launch never confirms a pid
    synchronously (``seat_pid=NULL``) -- the FIRST-ever registration
    for this generation stands in for it, and later reconnects of that
    SAME process (matching pid) still adopt."""

    _stub_hook_install(monkeypatch, diagnostics=())
    _seed_adopted_seat(
        database,
        settings_path,
        seat_pid_on_launch=None,
        earliest_registration_pid=PID,
        current_registration_pid=PID,
    )

    state = observe_hook_adoption(
        database,
        project_key=PROJECT,
        session_id=SESSION,
        profile_registry_or_settings_path=settings_path,
    )

    assert state.adopted is True
    assert state.reason == HOOKS_ADOPTED


def test_positive_causally_proven_managed_relaunch_adopts(
    database: Database, settings_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A genuine relaunch: the OLD launch's stale hash/pid are
    superseded by a NEWER ``managed_launches`` row (the newest one for
    this generation wins), matching the current settings and the
    current live pid."""

    _stub_hook_install(monkeypatch, diagnostics=())
    _seed_binding(database, state="active")
    _seed_managed_launch(
        database,
        launch_id="launch-old",
        seat_pid=OTHER_PID,
        settings_sha256_value="stale-hash",
        launched_at=OLD,
    )
    _seed_managed_launch(
        database,
        launch_id="launch-relaunch",
        seat_pid=PID,
        settings_sha256_value=settings_sha256(settings_path),
        launched_at=NEW,
    )
    _seed_channel_registration(
        database, connected_at=NEWER, state="active", seat_pid=PID
    )

    state = observe_hook_adoption(
        database,
        project_key=PROJECT,
        session_id=SESSION,
        profile_registry_or_settings_path=settings_path,
    )

    assert state.adopted is True
    assert state.reason == HOOKS_ADOPTED
    assert state.launch is not None
    assert state.launch.launch_id == "launch-relaunch"


# --- as_dict is JSON-serialisable -------------------------------------------


def test_as_dict_is_json_serialisable(
    database: Database, settings_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    _stub_hook_install(monkeypatch, diagnostics=())
    _seed_adopted_seat(
        database,
        settings_path,
        seat_pid_on_launch=PID,
        earliest_registration_pid=None,
        current_registration_pid=PID,
    )

    state = observe_hook_adoption(
        database,
        project_key=PROJECT,
        session_id=SESSION,
        profile_registry_or_settings_path=settings_path,
    )

    payload = json.dumps(state.as_dict())
    reloaded = json.loads(payload)
    assert reloaded["adopted"] is True
    assert reloaded["reason"] == HOOKS_ADOPTED
    assert reloaded["launch"]["seat_pid"] == PID


# --- ProfileRegistry resolution path (no explicit settings_path) ---------


class _FakeProfileConfig:
    def __init__(self, config_dir: Path) -> None:
        self.config_dir = config_dir


class _FakeProfileRegistry:
    """Mirrors ``profiles.ProfileRegistry.get`` just enough to exercise
    ``_resolve_settings_path``'s ProfileRegistry branch without needing
    the real YAML-backed registry."""

    def __init__(self, config_dir: Path) -> None:
        self._config_dir = config_dir

    def get(self, alias: str) -> _FakeProfileConfig:
        assert alias == "max-a"
        return _FakeProfileConfig(self._config_dir)


def test_resolves_settings_path_from_a_profile_registry_via_the_bound_alias(
    database: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_dir = tmp_path / "profile-config"
    config_dir.mkdir()
    settings_file = config_dir / "settings.json"
    settings_file.write_text("{}", encoding="utf-8")
    _set_mtime(settings_file, OLD)

    _stub_hook_install(monkeypatch, diagnostics=())
    _seed_binding(database, state="active", profile_alias="max-a")
    _seed_managed_launch(
        database, seat_pid=PID, settings_sha256_value=settings_sha256(settings_file)
    )
    _seed_channel_registration(database, connected_at=NEW, state="active", seat_pid=PID)

    state = observe_hook_adoption(
        database,
        project_key=PROJECT,
        session_id=SESSION,
        profile_registry_or_settings_path=_FakeProfileRegistry(config_dir),
    )

    assert state.adopted is True
    assert state.reason == HOOKS_ADOPTED
    assert state.settings_mtime is not None


def test_profile_registry_without_a_resolvable_binding_raises(
    database: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_hook_install(monkeypatch, diagnostics=())
    # deliberately no cmux_surface_bindings row -- profile_alias is
    # unknowable, so a ProfileRegistry cannot resolve a settings path.

    with pytest.raises(ValueError):
        observe_hook_adoption(
            database,
            project_key=PROJECT,
            session_id=SESSION,
            profile_registry_or_settings_path=_FakeProfileRegistry(tmp_path),
        )
