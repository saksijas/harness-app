"""Durable record of each managed lead launch attempt (INFRA-291,
reviewer correction packet 4: "an already-running Seat is not adoption
evidence").

One row per launch ATTEMPT -- an ordinary ``_activate_lead_seat``
launch, or a later causally-verified respawn (``restart-stalled-lead``
or the ``adopt-hooks`` transition) -- naming exactly what that attempt
launched with: the settings.json content hash it read/wrote, the
managed launch env flags it carried, the exact command it sent, and
(when causally known) the live pid it produced. See
``migrations/0078_managed_launches.sql``/``0079_managed_launch_command.sql``
for the full column contract and ``hook_adoption.py`` for how a launch
record is turned into an adoption decision.

This module owns only the WRITE side (:func:`record_managed_launch`);
``hook_adoption.py`` owns the read/decision side so the two stay
independently testable.

Reviewer correction (5c86b7d6 packet 3), "launch-time evidence bound to
the process": :func:`record_managed_launch` never reads or hashes
``settings.json`` itself -- every caller passes the EXACT
``settings_sha256`` it read (once, before the launch/respawn it is
recording), the exact ``env`` it carried, and the exact ``command`` it
sent. A caller that hashed AFTER a respawn (or after the reconnect
wait that follows one) would be recording what settings.json now
contains, not what the launched process actually read -- exactly the
reproduction this correction closes: a concurrent settings rewrite
between the respawn and this call must never be misattributed as the
respawned process's own launch-time evidence.
"""

from __future__ import annotations

import hashlib
import os
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore

#: The one durably-required managed launch env flag -- see
#: ``cmux_surfaces._managed_launch_env``. A launch record whose
#: ``hooks_disabled_env`` is anything else was never actually a
#: managed launch's own environment.
MANAGED_HOOKS_DISABLED_VALUE = "1"


def settings_sha256(settings_path: Path) -> str | None:
    """The SHA-256 hex digest of ``settings_path``'s current bytes, or
    ``None`` when the file does not exist (a launch recorded before the
    profile's settings.json was ever written -- never treated as
    "matches nothing", it fails the adoption comparison honestly).

    A caller recording launch-time evidence calls this EXACTLY ONCE,
    before the launch/respawn it is evidence for, and passes the
    result straight to :func:`record_managed_launch` -- never calls it
    again afterward to "refresh" the same launch's row.
    """

    try:
        data = settings_path.read_bytes()
    except OSError:
        return None
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True, slots=True)
class ManagedLaunchRecord:
    """One durable ``managed_launches`` row, as recorded."""

    launch_id: str
    cell_id: str
    session_id: str
    generation: int
    seat_pid: int | None
    settings_sha256: str | None
    hooks_disabled_env: str | None
    cmux_hook_bin_env: str | None
    launched_at: str
    # Reviewer correction (packet 3): the exact command this launch
    # attempt actually sent to the surface -- placed last, defaulted,
    # for the same backward-compatibility reason every prior addition
    # to this dataclass has used. ``None`` only for a row recorded
    # before this field existed.
    command: str | None = None
    # INFRA-319 (Sol correction C09): the workspace this launch attempt
    # actually launched into, and the process incarnation it causally
    # established. Defaulted and placed last for the same
    # backward-compatibility reason every prior addition has used;
    # ``None`` when this launch established no such fact (and for every
    # row recorded before migration 0093).
    launch_cwd: str | None = None
    launch_pid: int | None = None
    launch_create_time: float | None = None


def record_managed_launch(
    database: Database,
    *,
    cell_id: str,
    session_id: str,
    generation: int,
    settings_sha256: str | None,
    env: Mapping[str, str],
    command: str | None = None,
    seat_pid: int | None = None,
    launch_cwd: str | None = None,
    launch_pid: int | None = None,
    launch_create_time: float | None = None,
    ids: Callable[[], str] | None = None,
    now: Callable[[], datetime] | None = None,
) -> ManagedLaunchRecord:
    """Durably record one managed launch attempt.

    Called from two places: ``cmux_surfaces._activate_lead_seat`` (the
    ordinary managed launch boundary -- ``seat_pid`` always ``None``
    there, since cmux creates the workspace asynchronously and no live
    pid is available synchronously at that call) and a
    causally-verified respawn (``lead_restart.RestartStalledLead`` /
    the ``adopt-hooks`` transition), which DOES already have a verified
    pid (``RestartReport.verified_seat_pid``) by the time it calls
    this.

    ``settings_sha256`` is the caller's OWN already-computed digest
    (:func:`settings_sha256` called once, before the launch/respawn) --
    this function never reads or hashes a settings file itself, so it
    can never record anything but the exact evidence its caller
    actually observed at launch time.

    ``launch_cwd``/``launch_pid``/``launch_create_time`` (INFRA-319,
    Sol correction C09) are the launch-OWNED workspace and process
    incarnation: the directory this attempt handed the surface and,
    only when this attempt causally established one, the pid with its
    OS creation timestamp. They are recorded exactly as the caller
    observed them at launch time and are never derived from a process
    the orchestrator merely finds later; a launch that established no
    such fact records NULL, and
    ``seat_workspaces.reconcile_existing_seat_workspace`` then fails
    closed rather than inventing one.

    Sol correction C09 round 3: the workspace is resolved and frozen
    BEFORE the launch, by the launch boundary itself
    (``cmux_surfaces._activate_lead_seat``), and the identical
    canonical path is what the surface is created in and what is
    recorded here. This function therefore never canonicalizes: a
    ``launch_cwd`` that is not already its own real path (a symlink, a
    relative or unnormalized path) is refused with :class:`ValueError`
    rather than resolved at record time -- resolving here, after the
    launch and its awaited setup, is exactly what let a retargeted
    launch symlink record a workspace the process never ran in.

    Always inserts a NEW row -- ``managed_launches`` is an append-only
    log of launch attempts, never updated in place, so a later,
    causally-verified respawn's record can never silently overwrite an
    earlier attempt's own evidence.
    """

    stamp = (now() if now is not None else datetime.now(UTC)).isoformat()
    launch_id = (ids() if ids is not None else uuid.uuid4().hex)
    # Sol correction C09 round 3: the launch boundary froze the canonical
    # workspace before launching; this only refuses anything else.
    frozen_cwd: str | None = None
    if launch_cwd is not None:
        frozen_cwd = str(launch_cwd)
        if os.path.realpath(frozen_cwd) != frozen_cwd:
            raise ValueError(
                "launch_cwd must be the canonical real path frozen at the "
                "launch boundary; it is never resolved at record time"
            )
    hooks_disabled_env = env.get("CMUX_CLAUDE_HOOKS_DISABLED")
    cmux_hook_bin_env = env.get("CMUX_CLAUDE_HOOK_CMUX_BIN")
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO managed_launches("
            "launch_id, cell_id, session_id, generation, seat_pid, "
            "settings_sha256, hooks_disabled_env, cmux_hook_bin_env, "
            "launched_at, command, launch_cwd, launch_pid, "
            "launch_create_time) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                launch_id,
                cell_id,
                session_id,
                generation,
                seat_pid,
                settings_sha256,
                hooks_disabled_env,
                cmux_hook_bin_env,
                stamp,
                command,
                frozen_cwd,
                None if launch_pid is None else int(launch_pid),
                None if launch_create_time is None else float(launch_create_time),
            ),
        )
    return ManagedLaunchRecord(
        launch_id=launch_id,
        cell_id=cell_id,
        session_id=session_id,
        generation=generation,
        seat_pid=seat_pid,
        settings_sha256=settings_sha256,
        hooks_disabled_env=hooks_disabled_env,
        cmux_hook_bin_env=cmux_hook_bin_env,
        launched_at=stamp,
        command=command,
        launch_cwd=frozen_cwd,
        launch_pid=None if launch_pid is None else int(launch_pid),
        launch_create_time=(
            None if launch_create_time is None else float(launch_create_time)
        ),
    )


def associate_seat_pid(
    database: Database,
    *,
    events: EventStore,
    cell_id: str,
    session_id: str,
    generation: int,
    seat_pid: int,
    evidence: str,
    binding_id: str,
    create_time: float | None = None,
) -> ManagedLaunchRecord | None:
    """Bind the causally verified seat pid to the newest launch record
    for this exact (cell, session, generation) whose ``seat_pid`` is
    still NULL (INFRA-263 reopened: ``rotate-lead``'s ordinary managed
    launch has no pid synchronously, and ``channel-reconnect`` refused
    ``SEAT_NOT_ALIVE`` on that NULL although the seat was live).

    Reviewer correction 60fa01a0: the association is only ever causal
    evidence for the seat that is STILL the active lead. ``binding_id``
    names the exact cmux seat binding the rotation was handed, and the
    write is guarded -- inside this same transaction, so no awaited poll
    can interleave -- by that row still being ``role = 'lead'``,
    ``state = 'active'`` for exactly this cell, session, and generation.
    A binding retired, replaced, or of another role by the time the pid
    is observed writes nothing and returns ``None``; the caller stays
    pending and never reports a false active-seat proof.

    Never overwrites causal evidence: a row that already names a
    DIFFERENT pid is left untouched and ``None`` is returned; a row
    already naming this pid is returned unchanged with no write. The
    one association is journaled as ``managed_launch.seat_pid_associated``.
    """

    if seat_pid <= 0:
        raise ValueError("seat_pid must be a positive process id")
    if not binding_id:
        raise ValueError("binding_id must name the exact active seat binding")
    with database.transaction() as connection:
        if not active_lead_binding_matches_in(
            connection,
            binding_id=binding_id,
            cell_id=cell_id,
            session_id=session_id,
            generation=generation,
        ):
            return None
        row = connection.execute(
            "SELECT launch_id, seat_pid FROM managed_launches "
            "WHERE cell_id = ? AND session_id = ? AND generation = ? "
            "ORDER BY launched_at DESC, rowid DESC LIMIT 1",
            (cell_id, session_id, generation),
        ).fetchone()
        if row is None:
            return None
        if row["seat_pid"] is not None:
            if int(row["seat_pid"]) == seat_pid:
                return newest_launch(
                    database,
                    cell_id=cell_id,
                    session_id=session_id,
                    generation=generation,
                )
            return None
        # INFRA-319 (Sol correction C09): this association IS the
        # causal establishment of the launch's process incarnation, so
        # it records the OS creation time the same proven root carried
        # alongside the pid. Only the pair identifies a process -- a
        # caller that could not read the creation time records neither,
        # leaving the incarnation honestly unproven.
        cursor = connection.execute(
            "UPDATE managed_launches SET seat_pid = ?, launch_pid = ?, "
            "launch_create_time = ? WHERE launch_id = ? AND seat_pid IS NULL",
            (
                seat_pid,
                None if create_time is None else seat_pid,
                None if create_time is None else float(create_time),
                str(row["launch_id"]),
            ),
        )
        if cursor.rowcount != 1:
            return None
        events.append(
            connection,
            EventInput(
                event_type="managed_launch.seat_pid_associated",
                aggregate_type="managed_launch",
                aggregate_id=str(row["launch_id"]),
                payload={
                    "cell_id": cell_id,
                    "session_id": session_id,
                    "generation": generation,
                    "seat_pid": seat_pid,
                    "evidence": evidence,
                },
            ),
        )
    return newest_launch(
        database, cell_id=cell_id, session_id=session_id, generation=generation
    )


# INFRA-302 visible takeover, and INFRA-302 reopened (operator
# correction 2026-09-13) failed-launch reseat: a residual lead row that
# is a STAGED replacement seat, not residue. EITHER its session and
# profile are exactly the identities the cell's newest handoff was
# acknowledged with, under that handoff's still-live first-turn permit,
# OR they are exactly the ``replacement_session_id``/
# ``replacement_profile_alias`` a ``failed_launch_reseats`` row still in
# state 'staged' names for that cell. The reseat clause needs no permit
# and no timestamp -- a failed-launch reseat is deliberately NOT a
# handoff and issues no permit; the reseat row's own 'staged' state is
# its entire liveness proof, and once it moves to transferred/
# completed/abandoned it stops recognizing the row (a transfer promotes
# the row to active anyway, so a residual row naming a non-staged reseat
# is plain residue). Parameter: the current UTC timestamp the handoff
# clause's permit must outlive -- still exactly one ``?``, still only
# for that clause. Nothing else -- never a session-ordered fallback --
# makes a residual row a seat, and the sweeps that reclaim residue skip
# both kinds.
# The acknowledging handoff must be the cell's newest ACKNOWLEDGED one
# (Merger correction 28fdca75 packet 3): only prepare_takeover
# acknowledges, and only under the queue's exclusive ownership, so a
# newer handoff that was merely submitted while the owner is live can
# never make the owner's already-staged, still-permitted seat vanish.
STAGED_REPLACEMENT_SQL = (
    "b.role = 'lead' AND b.state = 'residual' AND ("
    "EXISTS ("
    "SELECT 1 FROM handoffs h JOIN handoff_execution_permits p "
    "ON p.handoff_id = h.handoff_id "
    "WHERE h.cell_id = b.cell_id AND h.state = 'acknowledged' "
    "AND h.replacement_session_id = b.session_id "
    "AND h.replacement_profile_alias = b.profile_alias "
    "AND h.rowid = (SELECT max(rowid) FROM handoffs "
    "WHERE cell_id = b.cell_id AND state = 'acknowledged') "
    "AND p.cell_id = b.cell_id AND p.replacement_session_id = b.session_id "
    "AND p.replacement_profile_alias = b.profile_alias "
    "AND p.state = 'active' AND p.expires_at > ?"
    ") OR EXISTS ("
    "SELECT 1 FROM failed_launch_reseats r "
    "WHERE r.cell_id = b.cell_id "
    "AND r.replacement_session_id = b.session_id "
    "AND r.replacement_profile_alias = b.profile_alias "
    "AND r.state = 'staged'"
    "))"
)


def lead_seat_row(
    connection: Any, cell_id: str, session_id: str, *, now: str | None = None
) -> Any:
    """The durable row for exactly ``session_id``'s lead seat at
    ``cell_id``: the active lead binding when it names that session,
    else that session's staged visible-takeover replacement, else
    ``None``. ``now`` is the UTC timestamp the permit must outlive."""

    return connection.execute(
        "SELECT b.* FROM cmux_surface_bindings b WHERE b.cell_id = ? "
        "AND b.session_id = ? AND ((b.role = 'lead' AND b.state = 'active') "
        f"OR {STAGED_REPLACEMENT_SQL}) LIMIT 1",
        (cell_id, session_id, now or datetime.now(UTC).isoformat()),
    ).fetchone()


def active_lead_binding_matches_in(
    connection: Any,
    *,
    binding_id: str,
    cell_id: str,
    session_id: str,
    generation: int,
) -> bool:
    """True iff ``binding_id`` is, on this connection right now, exactly
    this session's lead cmux seat for this cell at this generation
    (reviewer correction 60fa01a0): the active lead binding, or its
    staged visible-takeover replacement (INFRA-302). A stale, closed,
    lost, ordinary-residual, wrong-role, wrong-generation, or replaced
    binding -- and a binding id that no longer exists -- is ``False``;
    nothing is written here."""

    row = lead_seat_row(connection, cell_id, session_id)
    return (
        row is not None
        and str(row["binding_id"]) == binding_id
        and int(row["generation"]) == int(generation)
    )


def newest_launch(
    database: Database, *, cell_id: str, session_id: str, generation: int
) -> ManagedLaunchRecord | None:
    """The newest recorded launch attempt for this exact (cell,
    session, generation) -- ``None`` when this generation has never
    been recorded at all (a seat predating this migration, or a
    generation whose launch was never wired through
    :func:`record_managed_launch`)."""

    row = database.execute(
        "SELECT launch_id, cell_id, session_id, generation, seat_pid, "
        "settings_sha256, hooks_disabled_env, cmux_hook_bin_env, "
        "launched_at, command, launch_cwd, launch_pid, launch_create_time "
        "FROM managed_launches "
        "WHERE cell_id = ? AND session_id = ? AND generation = ? "
        "ORDER BY launched_at DESC, rowid DESC LIMIT 1",
        (cell_id, session_id, generation),
    ).fetchone()
    if row is None:
        return None
    return ManagedLaunchRecord(
        launch_id=str(row["launch_id"]),
        cell_id=str(row["cell_id"]),
        session_id=str(row["session_id"]),
        generation=int(row["generation"]),
        seat_pid=(None if row["seat_pid"] is None else int(row["seat_pid"])),
        settings_sha256=(
            None if row["settings_sha256"] is None else str(row["settings_sha256"])
        ),
        hooks_disabled_env=(
            None
            if row["hooks_disabled_env"] is None
            else str(row["hooks_disabled_env"])
        ),
        cmux_hook_bin_env=(
            None
            if row["cmux_hook_bin_env"] is None
            else str(row["cmux_hook_bin_env"])
        ),
        launched_at=str(row["launched_at"]),
        command=(None if row["command"] is None else str(row["command"])),
        launch_cwd=(None if row["launch_cwd"] is None else str(row["launch_cwd"])),
        launch_pid=(None if row["launch_pid"] is None else int(row["launch_pid"])),
        launch_create_time=(
            None
            if row["launch_create_time"] is None
            else float(row["launch_create_time"])
        ),
    )
