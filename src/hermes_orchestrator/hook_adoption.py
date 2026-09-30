"""Observing whether a running classic Seat's hooks match the merged
managed settings.json it was actually launched with (INFRA-291, slice
D).

Claude Code reads ``settings.json`` once, at process launch. Merging a
new managed hook registration into a profile's ``settings.json`` (a
sibling change: exactly one ``... stop-callback`` Stop hook, the
cmux-equivalent non-Stop hooks supplied by Harness, and
``CMUX_CLAUDE_HOOKS_DISABLED=1`` in the launch environment) therefore
does nothing at all for a Seat that was already running before the
merge landed -- that Seat keeps whatever hooks it read at ITS launch
until it goes through a supported restart/adoption transition. An
already-running Seat is not evidence either way: it proves the process
is alive, never which hook set it is actually running.

Reviewer correction (packet 4), "causal adoption proof and production
wiring": the original design inferred a live Seat's launch moment from
``channel_registrations.registered_at`` -- the newest registration's
own connection time. INFRA-278 lets a Seat's sidecar RECONNECT to a
restarted hub without the underlying claude process ever restarting,
so a reconnect alone minted a fresh ``registered_at`` for a process
that never re-read ``settings.json`` at all: reproduced live, an
unchanged binding launched before a settings rewrite, whose channel
merely reconnected afterward, read back ``HOOKS_ADOPTED=True`` with
empty diagnostics. A hub reconnect is not launch/readback proof.

:func:`observe_hook_adoption` replaces that inference with causal proof
tied to the ACTUAL LAUNCHED PROCESS INCARNATION, read from the durable
``managed_launches`` log (:mod:`hermes_orchestrator.managed_launches`,
migration ``0078_managed_launches.sql``) -- one row per launch ATTEMPT
(an ordinary ``cmux_surfaces._activate_lead_seat`` launch, or a later
causally-verified respawn via ``restart-stalled-lead``/``adopt-hooks``)
-- rather than the mutable, reconnect-sensitive registration timestamp.
It remains a pure, read-only observation -- it never inspects a live
process's environment or argv, and it never writes anything. All of
the following must hold for ``adopted`` to be True:

    (a) the managed profile's settings.json itself verifies --
        ``hook_install.verify_managed_registration`` reports no
        diagnostics;
    (b) the CURRENT active binding's generation has a recorded
        ``managed_launches`` row (:data:`LAUNCH_NOT_RECORDED` if not)
        whose ``hooks_disabled_env`` reads exactly ``"1"``
        (:data:`MANAGED_ENV_MISSING` if not) and whose
        ``settings_sha256`` equals the settings.json file's CURRENT
        content hash (:data:`SEAT_PREDATES_SETTINGS` if not -- a
        settings rewrite after that launch, regardless of how many
        times the channel has reconnected since);
    (c) the live seat process's pid -- read straight from
        ``channel_registrations`` (never a claim this module invents)
        -- equals the launch record's own confirmed pid: either the
        causally-verified ``managed_launches.seat_pid`` a
        restart-stalled-lead/adopt-hooks respawn recorded, or, when
        that launch never had one recorded (an ordinary
        ``_activate_lead_seat`` launch: cmux creates the workspace
        asynchronously, so no pid is available synchronously at that
        call), the EARLIEST ``channel_registrations`` row's own
        ``seat_pid`` for this exact generation -- the pid a plain,
        never-restarted launch's own first-ever connection recorded.
        A mismatch (:data:`SEAT_PROCESS_CHANGED`) means some OTHER
        process is now answering for this generation without any
        recorded managed launch producing it -- an out-of-band
        respawn, never trusted; and
    (d) the channel is actively registered right now
        (:data:`CHANNEL_NOT_REGISTERED`) for an active binding
        (:data:`NO_LIVE_SEAT` otherwise).

A hub reconnect changes NONE of (a)-(c): the settings hash, the env
flags, and the confirmed pid are all fixed at the moment of an actual
launch/respawn, never at connection time -- exactly what closes the
reviewer's reproduction (old process + settings rewrite + reconnect
stays :data:`SEAT_PREDATES_SETTINGS`, never adopted).

Reason vocabulary (closed set, one of these -- see :data:`HOOK_ADOPTION_REASONS`):

    HOOKS_ADOPTED           -- every condition above holds.
    SETTINGS_INVALID        -- the managed settings.json itself does
                               not verify; ``settings_diagnostics``
                               carries why.
    NO_LIVE_SEAT            -- there is no active lead binding for
                               this (project_key, session_id) at all,
                               so there is nothing to adopt hooks FOR.
    CHANNEL_NOT_REGISTERED  -- settings verify and there IS a live
                               binding, but its channel is not
                               actively registered right now.
    LAUNCH_NOT_RECORDED     -- settings verify, the channel is active,
                               but no ``managed_launches`` row exists
                               for this exact (cell, session,
                               generation) -- nothing to prove
                               causality against.
    MANAGED_ENV_MISSING     -- a launch record exists, but it never
                               carried ``CMUX_CLAUDE_HOOKS_DISABLED=1``
                               -- it was not actually a managed
                               launch's own environment.
    SEAT_PREDATES_SETTINGS  -- the launch record's settings hash does
                               not match the settings.json file's
                               CURRENT content -- a managed restart
                               (or ``adopt-hooks``) is required.
    SEAT_PROCESS_CHANGED    -- the live registration's pid does not
                               match the launch record's own confirmed
                               pid -- some other process answered for
                               this generation without a recorded
                               managed launch.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from hermes_orchestrator import hook_install
from hermes_orchestrator.channel_hub import (
    ChannelRegistrationStatus,
    channel_registration_status,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.managed_launches import (
    MANAGED_HOOKS_DISABLED_VALUE,
    ManagedLaunchRecord,
    newest_launch,
)
from hermes_orchestrator.managed_launches import settings_sha256 as _file_sha256

if TYPE_CHECKING:
    from hermes_orchestrator.profiles import ProfileRegistry

# Reason vocabulary -- see the module docstring for exactly what each
# one means. Kept as plain string constants (never free-text) so a
# caller (``lane_intent.py``, ``lead_restart.py``) can branch on them
# without importing a literal.
HOOKS_ADOPTED = "HOOKS_ADOPTED"
SETTINGS_INVALID = "SETTINGS_INVALID"
SEAT_PREDATES_SETTINGS = "SEAT_PREDATES_SETTINGS"
CHANNEL_NOT_REGISTERED = "CHANNEL_NOT_REGISTERED"
NO_LIVE_SEAT = "NO_LIVE_SEAT"
# Reviewer correction (packet 4): new causal-proof reasons.
LAUNCH_NOT_RECORDED = "LAUNCH_NOT_RECORDED"
MANAGED_ENV_MISSING = "MANAGED_ENV_MISSING"
SEAT_PROCESS_CHANGED = "SEAT_PROCESS_CHANGED"
# Reviewer correction (5c86b7d6 packet 3): the launch record's OWN
# ``hooks_disabled_env``/``cmux_hook_bin_env`` columns can never be
# trusted alone -- they are exactly what the reviewer's reproduction
# showed can be recorded correctly while the command actually sent to
# the surface never carried them. This reason fires when the recorded
# env values are not literally present, as ``KEY=value`` substrings,
# in the SAME row's own ``command`` text -- the exact command that
# launch attempt actually sent.
MANAGED_ENV_NOT_APPLIED = "MANAGED_ENV_NOT_APPLIED"

HOOK_ADOPTION_REASONS = (
    HOOKS_ADOPTED,
    SETTINGS_INVALID,
    SEAT_PREDATES_SETTINGS,
    CHANNEL_NOT_REGISTERED,
    NO_LIVE_SEAT,
    LAUNCH_NOT_RECORDED,
    MANAGED_ENV_MISSING,
    MANAGED_ENV_NOT_APPLIED,
    SEAT_PROCESS_CHANGED,
)


def _managed_env_applied(launch: ManagedLaunchRecord) -> bool:
    """Whether ``launch``'s own recorded env flags are literally
    present, as exact ``KEY=value`` substrings, in the SAME row's
    ``command`` text -- the exact command that launch attempt actually
    sent to the surface (``cmux_surfaces._activate_lead_seat``'s
    ``set_surface_resume`` call, or ``lead_restart.RestartStalledLead``
    /``AdoptHooks``'s ``respawn_surface`` call).

    A launch recorded before this correction (``command`` is ``None``)
    fails closed here rather than being silently treated as applied --
    there is no evidence at all for what that launch's actual command
    carried.
    """

    if launch.command is None:
        return False
    if f"CMUX_CLAUDE_HOOKS_DISABLED={launch.hooks_disabled_env}" not in launch.command:
        return False
    return launch.cmux_hook_bin_env is None or (
        f"CMUX_CLAUDE_HOOK_CMUX_BIN={launch.cmux_hook_bin_env}" in launch.command
    )


@dataclass(frozen=True, slots=True)
class HookAdoptionState:
    """One point-in-time, read-only observation of hook adoption for
    one (project_key, session_id) lead.

    ``settings_registration`` and ``settings_diagnostics`` are exactly
    what ``hook_install.effective_hook_registration``/
    ``verify_managed_registration`` returned for the resolved
    settings.json. ``channel`` is the newest ``channel_registrations``
    status for this lead's cell/session (``None`` only when there is
    no live binding to resolve a cell for at all -- see
    :data:`NO_LIVE_SEAT`). ``seat_launched_at`` is that same channel
    status's ``registered_at`` and ``settings_mtime`` is the
    settings.json file's own last-modified time, both ISO-8601 --
    KEPT for diagnostics/back-compat, but reviewer correction (packet
    4): NEITHER is consulted to decide ``reason``/``adopted`` any more
    (a reconnect changes ``registered_at`` without the underlying
    process ever restarting -- see the module docstring). ``launch``
    is the causal ``managed_launches`` row the decision was actually
    proven against, when one was resolved. Never mutated, never
    mutates anything.
    """

    settings_registration: hook_install.HookRegistration
    settings_diagnostics: tuple[str, ...]
    channel: ChannelRegistrationStatus | None
    seat_launched_at: str | None
    settings_mtime: str | None
    adopted: bool
    reason: str
    # Reviewer correction (packet 4): placed last, defaulted, for the
    # same backward-compatibility reason every other addition to this
    # dataclass has been -- existing positional/keyword construction
    # (tests, ``lane_intent.py`` fakes) keeps working unchanged.
    launch: ManagedLaunchRecord | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "settings_registration": _registration_as_dict(
                self.settings_registration
            ),
            "settings_diagnostics": list(self.settings_diagnostics),
            "channel": (
                None
                if self.channel is None
                else {
                    "active": self.channel.active,
                    "registration_id": self.channel.registration_id,
                    "generation": self.channel.generation,
                    "peer_pid": self.channel.peer_pid,
                    "registered_at": self.channel.registered_at,
                    "closed_at": self.channel.closed_at,
                    "close_reason": self.channel.close_reason,
                    "reason": self.channel.reason,
                }
            ),
            "seat_launched_at": self.seat_launched_at,
            "settings_mtime": self.settings_mtime,
            "adopted": self.adopted,
            "reason": self.reason,
            "launch": (
                None if self.launch is None else dataclasses.asdict(self.launch)
            ),
        }


def _registration_as_dict(registration: object) -> object:
    """Best-effort JSON-friendly rendering of whatever
    ``hook_install.effective_hook_registration`` returned -- a real
    ``HookRegistration`` is a plain dataclass (``dataclasses.asdict``
    handles it), but this module never asserts its exact shape, so any
    other object (a test double, or ``None``) falls back to ``repr``
    rather than raising out of ``as_dict``."""

    try:
        return dataclasses.asdict(registration)  # type: ignore[call-overload]
    except TypeError:
        return repr(registration)


def _resolve_lead_binding(
    database: Database, project_key: str, session_id: str
) -> object | None:
    """The newest ``cmux_surface_bindings`` row (any state) for this
    exact (role='lead', project_key, session_id) -- read regardless of
    ``state`` so ``profile_alias``/``cell_id``/``generation`` stay
    resolvable even for a binding that is no longer active;
    :data:`NO_LIVE_SEAT` is decided separately, from this same row's
    ``state``."""

    return database.execute(
        "SELECT cell_id, profile_alias, state, generation "
        "FROM cmux_surface_bindings "
        "WHERE role = 'lead' AND project_key = ? AND session_id = ? "
        "ORDER BY generation DESC LIMIT 1",
        (project_key, session_id),
    ).fetchone()


def _resolve_settings_path(
    profile_registry_or_settings_path: ProfileRegistry | Path,
    profile_alias: str | None,
) -> Path:
    if isinstance(profile_registry_or_settings_path, Path):
        return profile_registry_or_settings_path
    if profile_alias is None:
        raise ValueError(
            "cannot resolve a settings.json path from a ProfileRegistry "
            "without a known profile_alias for this (project_key, "
            "session_id) -- either pass an already-resolved settings "
            "path, or only call observe_hook_adoption once a "
            "cmux_surface_bindings row names this lead's profile"
        )
    config_dir = profile_registry_or_settings_path.get(profile_alias).config_dir
    return config_dir / "settings.json"


def _settings_mtime(settings_path: Path) -> str | None:
    try:
        mtime = settings_path.stat().st_mtime
    except OSError:
        return None
    return datetime.fromtimestamp(mtime, tz=UTC).isoformat()


def _registration_seat_pid(
    database: Database,
    *,
    cell_id: str,
    session_id: str,
    generation: int | None = None,
    newest: bool,
) -> int | None:
    """The ``seat_pid`` of one ``channel_registrations`` row for this
    exact (cell, session) -- the NEWEST row (any state -- the currently
    active or most recently active connection) when ``newest`` is
    True, else the EARLIEST row for the given ``generation`` (the very
    first connection this generation ever recorded). ``None`` when no
    matching row exists, or the matching row never recorded a pid.
    """

    if newest:
        row = database.execute(
            "SELECT seat_pid FROM channel_registrations "
            "WHERE cell_id = ? AND session_id = ? "
            "ORDER BY connected_at DESC, rowid DESC LIMIT 1",
            (cell_id, session_id),
        ).fetchone()
    else:
        row = database.execute(
            "SELECT seat_pid FROM channel_registrations "
            "WHERE cell_id = ? AND session_id = ? AND generation = ? "
            "ORDER BY connected_at ASC, rowid ASC LIMIT 1",
            (cell_id, session_id, generation),
        ).fetchone()
    if row is None or row["seat_pid"] is None:
        return None
    return int(row["seat_pid"])


def observe_hook_adoption(
    database: Database,
    *,
    project_key: str,
    session_id: str,
    profile_registry_or_settings_path: ProfileRegistry | Path,
) -> HookAdoptionState:
    """Read-only: is the CURRENT live incarnation of this lead actually
    running the managed hook registration?

    ``profile_registry_or_settings_path`` is either an already-resolved
    settings.json ``Path`` (a caller that already knows exactly which
    file), or a ``profiles.ProfileRegistry`` -- in which case the
    profile alias is resolved from the durable
    ``cmux_surface_bindings`` row for this (project_key, session_id)
    (``ValueError`` if no such row exists at all: there is nothing to
    resolve a profile from).

    Never opens a transaction, never writes -- every read goes through
    ``Database.execute``.
    """

    binding_row = _resolve_lead_binding(database, project_key, session_id)
    cell_id = str(binding_row["cell_id"]) if binding_row is not None else None
    profile_alias = (
        str(binding_row["profile_alias"]) if binding_row is not None else None
    )
    binding_state = str(binding_row["state"]) if binding_row is not None else None
    generation = (
        int(binding_row["generation"]) if binding_row is not None else None
    )

    settings_path = _resolve_settings_path(
        profile_registry_or_settings_path, profile_alias
    )
    settings_registration = hook_install.effective_hook_registration(settings_path)
    settings_diagnostics = tuple(
        hook_install.verify_managed_registration(settings_path)
    )
    settings_mtime = _settings_mtime(settings_path)

    channel = (
        channel_registration_status(database, cell_id=cell_id, session_id=session_id)
        if cell_id is not None
        else None
    )
    seat_launched_at = channel.registered_at if channel is not None else None

    launch: ManagedLaunchRecord | None = None
    if settings_diagnostics:
        reason = SETTINGS_INVALID
    elif binding_state != "active":
        reason = NO_LIVE_SEAT
    elif channel is None or not channel.active:
        reason = CHANNEL_NOT_REGISTERED
    else:
        assert cell_id is not None and generation is not None  # active binding
        launch = newest_launch(
            database, cell_id=cell_id, session_id=session_id, generation=generation
        )
        if launch is None:
            reason = LAUNCH_NOT_RECORDED
        elif launch.hooks_disabled_env != MANAGED_HOOKS_DISABLED_VALUE:
            reason = MANAGED_ENV_MISSING
        elif not _managed_env_applied(launch):
            reason = MANAGED_ENV_NOT_APPLIED
        else:
            current_hash = _file_sha256(settings_path)
            if current_hash is None or launch.settings_sha256 != current_hash:
                reason = SEAT_PREDATES_SETTINGS
            else:
                confirmed_pid = launch.seat_pid
                if confirmed_pid is None:
                    confirmed_pid = _registration_seat_pid(
                        database,
                        cell_id=cell_id,
                        session_id=session_id,
                        generation=generation,
                        newest=False,
                    )
                current_pid = _registration_seat_pid(
                    database, cell_id=cell_id, session_id=session_id, newest=True
                )
                if (
                    confirmed_pid is None
                    or current_pid is None
                    or confirmed_pid != current_pid
                ):
                    reason = SEAT_PROCESS_CHANGED
                else:
                    reason = HOOKS_ADOPTED

    return HookAdoptionState(
        settings_registration=settings_registration,
        settings_diagnostics=settings_diagnostics,
        channel=channel,
        seat_launched_at=seat_launched_at,
        settings_mtime=settings_mtime,
        adopted=reason == HOOKS_ADOPTED,
        reason=reason,
        launch=launch,
    )
