"""Recover, count references for, and retire a duplicate Builder seat.

INFRA-303 (operator correction "duplicate role replacement"). On
2026-09-10 20:01 UTC the Harness state database was clean-reset while a
Claude project lead ("Builder") seat was still visibly alive in cmux —
the exact seat surfaces this module recovers instead of silently
replacing: a workspace titled as this project's Builder lead seat
(``lead_surface_titles`` -- the current ``[<short id>] Builder`` title
INFRA-505 gives it, or the legacy ``f"{project_key} lead"`` title a
seat launched before that change still carries; see
``cmux_surfaces._activate_lead_seat``/``cmux_surfaces
.seat_workspace_title``), its stored resume command naming a
``--resume``/``--session-id`` session, and a live ``claude`` process
root for that session (``process_identity.scan_claude_roots``).

Two things live here, deliberately kept apart:

* :class:`PriorBuilderSeats` — pure reads. ``discover`` finds every
  live workspace titled as this project's lead, resolves the session
  each one's stored resume command names, and proves liveness against
  the live process table. It never writes anything.
* :class:`RetireDuplicateBuilderSeat` — the one owner-scoped write this
  module performs: closing an UNREFERENCED duplicate seat's workspace,
  after an ordered sequence of preconditions refuses before any effect
  (the same refuse-before-any-effect shape
  ``lead_restart.RestartStalledLead`` uses). No database row is ever
  edited or deleted by this transition — the only durable side effects
  are the cmux workspace close and one journaled event.

``builder_references`` is the shared read both the discovery-adjacent
callers and the retirement precondition use to decide whether a
session is still owned by anything durable — every table a live
Builder seat could be bound into (see the module's own docstring
comments below for exactly which column ties each table back to a
session/cell).
"""

from __future__ import annotations

import json
import re
import shlex
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from hermes_orchestrator.channel_names import (
    read_control_env,
    sole_control_server,
)
from hermes_orchestrator.cmux import (
    CmuxControlPort,
    CmuxSurfaceRef,
    resume_command_after_managed_env_prefix,
)
from hermes_orchestrator.cmux_surfaces import (
    RETIRING_PHASE,
    STARTING_REPLACEMENT_PHASE,
    seat_phase_title,
    seat_workspace_title,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.process_identity import ProcessSource, scan_claude_roots
from hermes_orchestrator.project_team_names import TeamColumns
from hermes_orchestrator.writer_roles import (
    BUILDER_WRITER,
    writer_role_sql_in,
)

# INFRA-505: the operator naming scheme's development/Builder title,
# e.g. ``[AO] Builder`` -- composed through ``cmux_surfaces
# .seat_workspace_title``, the SAME function ``_activate_lead_seat``
# uses to title a freshly launched seat, so the two can never drift.
# ``short_id`` is the caller's already-resolved
# ``ProjectConfig.effective_short_id``; ``None`` (every caller that has
# not wired project short ids) falls back to the bare ``project_key``.
_LEGACY_LEAD_TITLE_SUFFIX = "lead"


def lead_surface_title(project_key: str, *, short_id: str | None = None) -> str:
    """The current-scheme lead workspace title cmux carries for
    ``project_key`` -- e.g. ``[AO] Builder`` (INFRA-505)."""

    return seat_workspace_title(short_id or project_key, "development")


def legacy_lead_surface_title(project_key: str) -> str:
    """The pre-INFRA-505 lead workspace title, ``f"{project_key}
    lead"`` -- still recognized by discovery/retirement so a seat
    launched before the operator naming scheme is still recovered."""

    return f"{project_key} {_LEGACY_LEAD_TITLE_SUFFIX}"


def lead_surface_titles(
    project_key: str, *, short_id: str | None = None
) -> frozenset[str]:
    """Every workspace title that names ``project_key``'s Builder lead
    seat: the current ``[<short id>] Builder`` title
    (:func:`lead_surface_title`), the legacy ``<project_key> lead``
    title (:func:`legacy_lead_surface_title`), and -- INFRA-281 -- the
    current title with either INFRA-302 visible-takeover phase suffix
    a rotation in flight cosmetically labels it with
    (``cmux_surfaces.seat_phase_title``). A seat mid-rotation is still
    exactly this project's Builder lead seat, just relabeled for the
    duration; matching drops the label the same way it already
    tolerates the legacy title. Both :meth:`PriorBuilderSeats.discover`
    and :meth:`RetireDuplicateBuilderSeat.run` match against this exact
    set, so a seat launched before or after INFRA-505 -- or caught
    mid-rotation -- is discovered and retired identically.
    """

    current = lead_surface_title(project_key, short_id=short_id)
    return frozenset(
        {
            current,
            legacy_lead_surface_title(project_key),
            seat_phase_title(current, STARTING_REPLACEMENT_PHASE),
            seat_phase_title(current, RETIRING_PHASE),
        }
    )


_SESSION_SELECTOR_FLAGS = ("--resume", "--session-id")

_UUID_FULL = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def session_id_from_resume_command(command: str) -> str | None:
    """The session id a stored resume command names, or ``None``.

    Uses the SAME tokenization ``lead_restart._validate_resume_command``
    uses (``resume_command_after_managed_env_prefix`` over a
    ``shlex.split`` of ``command``), so a command this module reads and
    a command that module validates can never disagree on which tokens
    are the managed-env prefix versus the launch itself. Only the token
    IMMEDIATELY after the first ``--resume``/``--session-id`` flag
    counts, and only when it is UUID-shaped — a session id merely
    present elsewhere (an echoed argument inside a nested shell-quoted
    nonstandard resume command, for instance) never counts, and an
    unparsable or non-UUID token after the flag fails closed to
    ``None`` rather than guessing.
    """

    try:
        tokens = shlex.split(command)
    except ValueError:
        return None
    remainder = resume_command_after_managed_env_prefix(tokens)
    if remainder is None:
        return None
    for index in range(len(remainder) - 1):
        if remainder[index] in _SESSION_SELECTOR_FLAGS:
            candidate = remainder[index + 1]
            return candidate if _UUID_FULL.fullmatch(candidate) else None
    return None


@dataclass(frozen=True)
class PriorBuilderSeat:
    """One live cmux workspace that could be a project's authoritative
    prior Builder — proven or refused liveness, never assumed."""

    project_key: str
    workspace_uuid: str
    surface_uuid: str
    title: str
    session_id: str
    resume_command: str
    seat_pid: int | None
    live: bool
    #: Why ``live`` is ``False`` (empty when ``live`` is ``True``):
    #: ``"no_live_root"`` (the session names no live claude process),
    #: ``"ambiguous_live_roots:<n>"`` (two or more unrelated live roots
    #: — genuine ambiguity, never resolved by guessing),
    #: ``"process_scan_failed"`` (the process table could not be read at
    #: all — outcome ``"unknown"``), or ``"surface_topology:<n>"`` (the
    #: workspace did not resolve to exactly one surface — Sol correction
    #: 32d4c11f/C08 — discovery never attempted a resume read in that
    #: case, so ``session_id``/``resume_command`` are both empty).
    reason: str = ""
    #: Sol correction 32d4c11f (C03/C04/C05): the identity the surviving
    #: process ACTUALLY carries, read from its managed channel config
    #: (``channels/<session>.mcp.json``: ``HARNESS_CONTROL_CELL`` /
    #: ``HARNESS_CONTROL_PROFILE``, or their legacy ``HERMES_CONTROL_*``
    #: spellings) -- ``None`` when unreadable, which
    #: adoption must refuse rather than mint a new identity for the old
    #: process.
    cell_id: str | None = None
    profile_alias: str | None = None
    #: Discovery outcome, distinct from ``live``: ``"live"`` (exactly one
    #: live root), ``"absent"`` (proven no live root), ``"ambiguous"``
    #: (two or more live roots), or ``"unknown"`` (the scan or reads could
    #: not prove either way). Only ``"absent"`` for every seat permits
    #: fresh creation; ``"ambiguous"``/``"unknown"`` must block it.
    outcome: str = "unknown"
    #: Sol correction 13d6e8dd (C02): the surviving process's PROVEN
    #: cmux surface generation, read from the SAME managed channel
    #: config as ``cell_id``/``profile_alias``
    #: (``HARNESS_CONTROL_GENERATION`` -- see
    #: :func:`read_managed_channel_identity`) -- ``None`` when
    #: unreadable or unparsable, which adoption must refuse rather than
    #: assume a reset database implies the live seat ran at generation
    #: 1.
    generation: int | None = None


ResumeReader = Callable[[CmuxSurfaceRef], "str | None"]

#: Session id -> the managed channel config path for that session
#: (``ChannelLauncher.config_path_for`` in production). ``None`` when
#: the caller never wired one, in which case identity is never read.
ChannelConfigPath = Callable[[str], Path]


def read_managed_channel_identity(
    path: Path, *, session_id: str
) -> tuple[str | None, str | None, int | None]:
    """The ``(cell_id, profile_alias, generation)`` a surviving
    process's managed channel config actually carries, or
    ``(None, None, None)``.

    Mirrors the field-by-field discipline
    ``channel_restore.config_matches`` uses to validate this exact
    file: every field stays ``None`` unless ``path`` parses as the
    ``ChannelLauncher.generate`` JSON shape (an object with exactly a
    ``mcpServers.harness-control.env`` mapping), its
    ``HARNESS_CONTROL_SESSION`` (or the legacy ``HERMES_CONTROL_SESSION``)
    equals ``session_id`` (canonicalized the
    same way ``ChannelLauncher.config_path_for`` does, so case in the
    caller's UUID never causes a false negative), and both
    ``HARNESS_CONTROL_CELL``/``HARNESS_CONTROL_PROFILE`` are non-empty
    strings. Absent, unreadable, malformed, or naming a different
    session all fail closed to ``(None, None, None)`` -- never a guess.

    ``generation`` (INFRA-303, Sol correction 13d6e8dd C02): the
    surviving process's PROVEN cmux surface generation, read from the
    SAME config's ``HARNESS_CONTROL_GENERATION`` --
    ``ChannelLauncher.generate`` is the only writer of this file, and
    it always stamps the ACTIVE surface generation into that exact key
    (see ``channel_hub.ChannelLauncher.generate`` and
    ``channel_restore.config_matches``'s ``surface_generation``
    parameter), so it is the one durable, process-observable source of
    the generation the live sidecar was actually launched at -- never
    derived from a database row a reset may have wiped, and never
    assumed to be ``1``. ``None`` when the key is missing or does not
    parse as a positive integer (a reset database must never be read
    as license to guess "1").
    """

    try:
        canonical_session = str(uuid.UUID(str(session_id)))
    except ValueError:
        return None, None, None
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, None, None
    if not isinstance(document, dict):
        return None, None, None
    sole = sole_control_server(document.get("mcpServers"))
    if sole is None:
        return None, None, None
    _, server = sole
    if not isinstance(server, dict):
        return None, None, None
    env = server.get("env")
    if not isinstance(env, dict):
        return None, None, None
    if read_control_env(env, "SESSION") != canonical_session:
        return None, None, None
    cell_id = read_control_env(env, "CELL")
    profile_alias = read_control_env(env, "PROFILE")
    if not isinstance(cell_id, str) or not cell_id:
        return None, None, None
    if not isinstance(profile_alias, str) or not profile_alias:
        return None, None, None
    generation: int | None
    raw_generation = read_control_env(env, "GENERATION")
    try:
        generation = int(str(raw_generation))
    except (TypeError, ValueError):
        generation = None
    else:
        if generation < 1:
            generation = None
    return cell_id, profile_alias, generation


class PriorBuilderSeats:
    """Pure-read discovery of a project's authoritative prior Builder
    seat(s), still visible in cmux after a durable state reset."""

    def __init__(
        self,
        *,
        port: CmuxControlPort,
        resume_reader: ResumeReader,
        processes: ProcessSource | None = None,
        channel_config_path: ChannelConfigPath | None = None,
        # INFRA-505: ``project_key -> ProjectConfig.effective_short_id``.
        # ``None``/omitted for a key falls back to the bare project
        # key, byte-identical to before this field existed.
        project_short_ids: Mapping[str, str] | None = None,
    ) -> None:
        self._port = port
        self._resume_reader = resume_reader
        self._processes = processes
        self._channel_config_path = channel_config_path
        self._project_short_ids = dict(project_short_ids or {})

    async def discover(self, project_key: str) -> tuple[PriorBuilderSeat, ...]:
        """Every live workspace titled as ``project_key``'s Builder lead
        seat -- the current ``[<short id>] Builder`` title or the
        legacy ``<project_key> lead`` title (:func:`lead_surface_titles`)
        -- whose stored resume command names a session — with liveness
        proven per candidate. Never writes anything.

        Sol correction 32d4c11f/C08: a workspace that does not resolve
        to EXACTLY one surface never reaches the resume reader — zero
        or several surfaces is genuine topology ambiguity (a split lead
        workspace, most likely), reported as its own seat
        (``surface_uuid=""``, ``outcome="ambiguous"``,
        ``reason=f"surface_topology:{n}"``, ``live=False``) rather than
        an invalid ``--surface ''`` lookup.
        """

        target_titles = lead_surface_titles(
            project_key, short_id=self._project_short_ids.get(project_key)
        )
        titles = await self._port.workspace_titles()
        found: list[PriorBuilderSeat] = []
        for workspace_uuid, title in titles.items():
            if title not in target_titles:
                continue
            surfaces = await self._port.workspace_surface_uuids(workspace_uuid)
            if len(surfaces) != 1:
                found.append(
                    PriorBuilderSeat(
                        project_key=project_key,
                        workspace_uuid=workspace_uuid,
                        surface_uuid="",
                        title=title,
                        session_id="",
                        resume_command="",
                        seat_pid=None,
                        live=False,
                        reason=f"surface_topology:{len(surfaces)}",
                        outcome="ambiguous",
                    )
                )
                continue
            surface_uuid = next(iter(surfaces))
            resume_command = self._resume_reader(
                CmuxSurfaceRef(
                    workspace_uuid=workspace_uuid, surface_uuid=surface_uuid
                )
            )
            if not resume_command:
                continue
            session_id = session_id_from_resume_command(resume_command)
            if session_id is None:
                continue
            live, seat_pid, reason, outcome = self._liveness(session_id)
            cell_id, profile_alias, generation = self._identity(session_id)
            found.append(
                PriorBuilderSeat(
                    project_key=project_key,
                    workspace_uuid=workspace_uuid,
                    surface_uuid=surface_uuid,
                    title=title,
                    session_id=session_id,
                    resume_command=resume_command,
                    seat_pid=seat_pid,
                    live=live,
                    reason=reason,
                    cell_id=cell_id,
                    profile_alias=profile_alias,
                    outcome=outcome,
                    generation=generation,
                )
            )
        return tuple(found)

    def _identity(
        self, session_id: str
    ) -> tuple[str | None, str | None, int | None]:
        """C03/C04/13d6e8dd-C02: the ACTUAL identity (and PROVEN
        generation) the surviving process's managed channel config
        carries for ``session_id``, or ``(None, None, None)`` when no
        :attr:`_channel_config_path` was wired (the lead must pass
        ``ChannelLauncher.config_path_for``) or the file fails
        :func:`read_managed_channel_identity`. Never guessed."""

        if self._channel_config_path is None:
            return None, None, None
        return read_managed_channel_identity(
            self._channel_config_path(session_id), session_id=session_id
        )

    def _liveness(self, session_id: str) -> tuple[bool, int | None, str, str]:
        """C05: liveness plus the closed-set discovery ``outcome`` --
        ``"live"`` (exactly one live root), ``"absent"`` (a proven scan
        found none), ``"ambiguous"`` (two or more), or ``"unknown"``
        (the process table itself could not be read; ``live`` stays
        ``False`` and is never inferred from an incomplete scan)."""

        try:
            roots = scan_claude_roots(session_id, processes=self._processes)
        except Exception:
            return False, None, "process_scan_failed", "unknown"
        if len(roots) == 1:
            return True, roots[0].pid, "", "live"
        if not roots:
            return False, None, "no_live_root", "absent"
        return False, None, f"ambiguous_live_roots:{len(roots)}", "ambiguous"


# ---------------------------------------------------------------------
# builder_references: is a session still owned by anything durable?
# ---------------------------------------------------------------------

#: The states in which a ``project_cells`` row is a live, occupying
#: cell (``cells._ACTIVE_CELL_STATES``, duplicated here rather than
#: imported since cells.py is off-limits for this slice's edits and
#: importing a private module constant would still couple the two).
_LIVE_CELL_STATES = ("starting", "active", "handoff_required", "paused")

#: ``subagent_packets`` states that are still in flight — mirrors the
#: table's own CHECK constraint (migration 0045) minus its three
#: terminal states (``failed``, ``rejected``, ``accepted``).
_OPEN_PACKET_STATES = ("planned", "reserved", "returned")

#: ``cmux_surface_bindings`` states that still mean SOME durable owner
#: holds the workspace (``cmux_surfaces._TRANSITION_SOURCES``'s own
#: vocabulary minus its two terminal states, ``closed``/``lost`` —
#: duplicated here rather than imported since cmux_surfaces.py is
#: off-limits for this slice's edits). Sol correction 32d4c11f/C07:
#: retirement must protect ANY non-terminal owner of the exact
#: workspace, not only the session it was asked to retire.
_NON_TERMINAL_BINDING_STATES = ("active", "residual", "stale")


@dataclass(frozen=True)
class BuilderReferences:
    """Live/active reference counts for one session across every table
    a durable Builder seat could be bound into."""

    project_cells: int
    worker_bindings: int
    cmux_surface_bindings: int
    work_claims: int
    worktree_leases: int
    lead_assignments: int
    subagent_packets: int
    process_leases: int
    channel_registrations: int
    project_teams: int
    handoff_execution_permits: int
    #: Sol correction 32d4c11f/C07: every ``cmux_surface_bindings`` row
    #: naming ``workspace_uuid`` in a non-terminal state
    #: (:data:`_NON_TERMINAL_BINDING_STATES`), for ANY session/cell —
    #: unlike :attr:`cmux_surface_bindings` above, which only ever sees
    #: the ONE session this read was asked about. Catches the case
    #: stale resume metadata for session A on workspace W would
    #: otherwise miss: W actively/residually owned by a DIFFERENT
    #: session B. ``0`` when ``workspace_uuid`` is ``None``.
    workspace_bindings: int
    #: Pure historical audit trail (``managed_launches`` carries no
    #: lifecycle state at all — one row per launch attempt, forever).
    #: Counted in :attr:`total` for visibility, but deliberately EXCLUDED
    #: from :attr:`referenced`: every seat this Harness ever legitimately
    #: activated has at least one row here, including the exact
    #: duplicate this module exists to retire, so counting it toward
    #: "referenced" would make retirement impossible for any seat ever
    #: launched through ``_activate_lead_seat``.
    managed_launches: int

    @property
    def total(self) -> int:
        return (
            self.project_cells
            + self.worker_bindings
            + self.cmux_surface_bindings
            + self.work_claims
            + self.worktree_leases
            + self.lead_assignments
            + self.subagent_packets
            + self.process_leases
            + self.channel_registrations
            + self.project_teams
            + self.handoff_execution_permits
            + self.workspace_bindings
            + self.managed_launches
        )

    @property
    def referenced(self) -> bool:
        return (
            self.project_cells > 0
            or self.worker_bindings > 0
            or self.cmux_surface_bindings > 0
            or self.work_claims > 0
            or self.worktree_leases > 0
            or self.lead_assignments > 0
            or self.subagent_packets > 0
            or self.process_leases > 0
            or self.channel_registrations > 0
            or self.project_teams > 0
            or self.handoff_execution_permits > 0
            or self.workspace_bindings > 0
        )

    def nonzero(self) -> dict[str, int]:
        """Every non-zero field (``managed_launches`` included), for a
        refusal's detail payload."""

        return {
            name: value
            for name, value in (
                ("project_cells", self.project_cells),
                ("worker_bindings", self.worker_bindings),
                ("cmux_surface_bindings", self.cmux_surface_bindings),
                ("work_claims", self.work_claims),
                ("worktree_leases", self.worktree_leases),
                ("lead_assignments", self.lead_assignments),
                ("subagent_packets", self.subagent_packets),
                ("process_leases", self.process_leases),
                ("channel_registrations", self.channel_registrations),
                ("project_teams", self.project_teams),
                ("handoff_execution_permits", self.handoff_execution_permits),
                ("workspace_bindings", self.workspace_bindings),
                ("managed_launches", self.managed_launches),
            )
            if value
        }


def builder_references(
    database: Database,
    *,
    cell_id: str | None,
    session_id: str,
    workspace_uuid: str | None,
) -> BuilderReferences:
    """Live/active reference counts for ``session_id`` (and, where a
    table has no session column of its own, for ``cell_id``) across
    every table a durable Builder seat could be bound into.

    ``workspace_uuid`` is the join key for :attr:`BuilderReferences
    .workspace_bindings` alone (Sol correction 32d4c11f/C07) — every
    other counted table still keys off ``session_id``/``cell_id``,
    which is the more specific identity (a workspace could in
    principle be reused across generations, a session id never is).
    ``None`` leaves ``workspace_bindings`` at ``0``.
    """

    def count(sql: str, parameters: tuple[object, ...]) -> int:
        value = database.scalar(sql, parameters)
        return int(value) if value is not None else 0

    live_cell_placeholders = ",".join("?" for _ in _LIVE_CELL_STATES)
    project_cells = count(
        "SELECT COUNT(*) FROM project_cells WHERE session_id = ? "
        f"AND state IN ({live_cell_placeholders})",
        (session_id, *_LIVE_CELL_STATES),
    )
    worker_bindings = count(
        "SELECT COUNT(*) FROM worker_bindings "
        "WHERE session_id = ? AND state = 'active'",
        (session_id,),
    )
    cmux_surface_bindings = count(
        "SELECT COUNT(*) FROM cmux_surface_bindings "
        "WHERE session_id = ? AND state = 'active'",
        (session_id,),
    )
    work_claims = (
        count(
            "SELECT COUNT(*) FROM work_claims "
            "WHERE cell_id = ? AND state = 'active'",
            (cell_id,),
        )
        if cell_id is not None
        else 0
    )
    # worktree_leases carries no session/cell column of its own
    # (project_key + issue_id only) — the same join
    # ``processes.durable_lead_cwds`` uses to find a cell's own live
    # fable-writer worktree lease.
    worktree_leases = (
        count(
            "SELECT COUNT(*) FROM work_claims AS c "
            "JOIN worktree_leases AS l "
            "ON l.issue_id = c.issue_id AND l.project_key = c.project_key "
            "WHERE c.cell_id = ? AND c.state = 'active' "
            "AND l.state != 'reclaimed' "
            f"AND l.writer_role IN {writer_role_sql_in(BUILDER_WRITER)}",
            (cell_id,),
        )
        if cell_id is not None
        else 0
    )
    lead_assignments = count(
        "SELECT COUNT(*) FROM lead_assignments "
        "WHERE session_id = ? AND state != 'superseded'",
        (session_id,),
    )
    open_packet_placeholders = ",".join("?" for _ in _OPEN_PACKET_STATES)
    subagent_packets = count(
        "SELECT COUNT(*) FROM subagent_packets WHERE session_id = ? "
        f"AND state IN ({open_packet_placeholders})",
        (session_id, *_OPEN_PACKET_STATES),
    )
    process_leases = count(
        "SELECT COUNT(*) FROM process_leases "
        "WHERE worker_id = ? AND kind = 'claude_lead' AND state = 'active'",
        (session_id,),
    )
    channel_registrations = count(
        "SELECT COUNT(*) FROM channel_registrations "
        "WHERE session_id = ? AND state = 'active'",
        (session_id,),
    )
    project_teams = count(
        "SELECT COUNT(*) FROM project_teams "
        f"WHERE {TeamColumns.BUILDER_SESSION_ID} = ? "
        "AND state NOT IN ('superseded', 'retired')",
        (session_id,),
    )
    handoff_execution_permits = count(
        "SELECT COUNT(*) FROM handoff_execution_permits WHERE state = 'active' "
        "AND (incumbent_session_id = ? OR replacement_session_id = ?)",
        (session_id, session_id),
    )
    non_terminal_binding_placeholders = ",".join(
        "?" for _ in _NON_TERMINAL_BINDING_STATES
    )
    workspace_bindings = (
        count(
            "SELECT COUNT(*) FROM cmux_surface_bindings WHERE workspace_uuid = ? "
            f"AND state IN ({non_terminal_binding_placeholders})",
            (workspace_uuid, *_NON_TERMINAL_BINDING_STATES),
        )
        if workspace_uuid is not None
        else 0
    )
    managed_launches = count(
        "SELECT COUNT(*) FROM managed_launches WHERE session_id = ?",
        (session_id,),
    )
    return BuilderReferences(
        project_cells=project_cells,
        worker_bindings=worker_bindings,
        cmux_surface_bindings=cmux_surface_bindings,
        work_claims=work_claims,
        worktree_leases=worktree_leases,
        lead_assignments=lead_assignments,
        subagent_packets=subagent_packets,
        process_leases=process_leases,
        channel_registrations=channel_registrations,
        project_teams=project_teams,
        handoff_execution_permits=handoff_execution_permits,
        workspace_bindings=workspace_bindings,
        managed_launches=managed_launches,
    )


# ---------------------------------------------------------------------
# RetireDuplicateBuilderSeat: the one owner-scoped write this module
# performs.
# ---------------------------------------------------------------------

#: The closed set of reasons :class:`BuilderSeatRetirementRefused` can
#: carry — mirrors ``lead_restart.RestartRefused``'s own closed-reason
#: shape.
RETIREMENT_REFUSAL_REASONS = frozenset(
    {
        "workspace_not_found",
        "title_mismatch",
        "surface_ambiguous",
        "session_mismatch",
        "seat_is_current",
        "workspace_owned",
        "seat_referenced",
    }
)


class BuilderSeatRetirementRefused(RuntimeError):
    """A duplicate-seat retirement refused before any effect.

    Exactly one ``builder_seat.retire_refused`` event is already
    journaled by the time this is raised — the caller never needs to
    journal the refusal itself.
    """

    def __init__(self, reason: str, detail: str) -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}")


@dataclass(frozen=True)
class BuilderSeatRetirementReport:
    """The outcome of one (possibly idempotent) retirement attempt."""

    project_key: str
    workspace_uuid: str
    surface_uuid: str
    session_id: str
    seat_pid: int | None
    title: str
    already_retired: bool = False


class RetireDuplicateBuilderSeat:
    """Retire ONE unreferenced duplicate Builder seat's cmux workspace.

    Preconditions run in order, every one before any effect (mirrors
    ``lead_restart.RestartStalledLead``'s refuse-before-any-effect
    shape): the workspace is live and titled as this project's lead
    (``workspace_not_found`` / ``title_mismatch``); the workspace
    resolves to EXACTLY one surface, checked BEFORE the resume reader
    is ever called (``surface_ambiguous`` — Sol correction
    32d4c11f/C08, mirrors :meth:`PriorBuilderSeats.discover`'s own
    refusal-over-guessing for a split lead workspace); its resume
    command names exactly ``expected_session_id``
    (``session_mismatch``); the project's current active development
    cell, if any, does not use this session (``seat_is_current``); no
    OTHER durable owner (any session/cell) holds a non-terminal
    ``cmux_surface_bindings`` row on this exact workspace
    (``workspace_owned`` — Sol correction 32d4c11f/C07, catches stale
    resume metadata for one session on a workspace another session
    actively/residually owns); and the session is not itself referenced
    by any durable claim, assignment, lease, binding, registration,
    permit, or packet (``seat_referenced`` — :func:`builder_references`).
    Only then is the single effect run: ``port.close_workspace`` plus
    one journaled ``builder_seat.retired`` event. No database row is
    ever edited or deleted.

    Idempotent: a workspace already gone, with the session
    unreferenced, returns ``already_retired=True`` with zero writes —
    a replayed retirement (the operator re-running the same command,
    a retried caller) never fails and never re-closes anything.
    """

    def __init__(
        self,
        database: Database,
        port: CmuxControlPort,
        *,
        resume_reader: ResumeReader,
        processes: ProcessSource | None = None,
        # INFRA-505: ``project_key -> ProjectConfig.effective_short_id``
        # (see ``PriorBuilderSeats``'s identical parameter). ``None``/
        # omitted for a key falls back to the bare project key.
        project_short_ids: Mapping[str, str] | None = None,
    ) -> None:
        self._database = database
        self._port = port
        self._resume_reader = resume_reader
        self._processes = processes
        self._project_short_ids = dict(project_short_ids or {})
        self._events = EventStore(database)

    async def run(
        self,
        project_key: str,
        *,
        workspace_uuid: str,
        expected_session_id: str,
    ) -> BuilderSeatRetirementReport:
        titles = await self._port.workspace_titles()
        title = titles.get(workspace_uuid)
        if title is None:
            prior = self._already_retired(workspace_uuid, expected_session_id)
            if prior is not None:
                return BuilderSeatRetirementReport(
                    project_key=project_key,
                    workspace_uuid=workspace_uuid,
                    surface_uuid=str(prior.get("surface_uuid") or ""),
                    session_id=expected_session_id,
                    seat_pid=prior.get("seat_pid"),
                    title=str(prior.get("title") or ""),
                    already_retired=True,
                )
            self._refuse(
                project_key,
                workspace_uuid=workspace_uuid,
                session_id=expected_session_id,
                reason="workspace_not_found",
                detail=f"workspace {workspace_uuid!r} is not live",
            )

        expected_titles = lead_surface_titles(
            project_key, short_id=self._project_short_ids.get(project_key)
        )
        if title not in expected_titles:
            self._refuse(
                project_key,
                workspace_uuid=workspace_uuid,
                session_id=expected_session_id,
                reason="title_mismatch",
                detail=(
                    f"workspace {workspace_uuid!r} is titled {title!r}, "
                    f"not one of {sorted(expected_titles)!r}"
                ),
            )

        # Sol correction 32d4c11f/C08: resolve the unique matching
        # surface, or refuse ``surface_ambiguous`` WITHOUT ever calling
        # the resume reader -- an empty ``--surface ''`` lookup is never
        # attempted (mirrors ``PriorBuilderSeats.discover``'s own
        # refusal-over-guessing).
        surfaces = await self._port.workspace_surface_uuids(workspace_uuid)
        if len(surfaces) != 1:
            self._refuse(
                project_key,
                workspace_uuid=workspace_uuid,
                session_id=expected_session_id,
                reason="surface_ambiguous",
                detail=(
                    f"workspace {workspace_uuid!r} does not resolve to "
                    f"exactly one surface: {len(surfaces)}"
                ),
            )
        surface_uuid = next(iter(surfaces))
        resume_command = self._resume_reader(
            CmuxSurfaceRef(workspace_uuid=workspace_uuid, surface_uuid=surface_uuid)
        )
        actual_session_id = (
            session_id_from_resume_command(resume_command)
            if resume_command
            else None
        )
        if actual_session_id != expected_session_id:
            self._refuse(
                project_key,
                workspace_uuid=workspace_uuid,
                session_id=expected_session_id,
                reason="session_mismatch",
                detail=(
                    f"workspace {workspace_uuid!r} resume command names "
                    f"session {actual_session_id!r}, not "
                    f"{expected_session_id!r}"
                ),
            )

        # Sol correction 32d4c11f/C07: retirement must protect every
        # DURABLE owner of this exact workspace, not only the session
        # it was asked to retire -- stale resume metadata for
        # ``expected_session_id`` must never be enough to close a
        # workspace another session actively or residually owns.
        owner = self._workspace_owner(workspace_uuid)
        if owner is not None:
            owner_session_id, owner_cell_id, owner_state = owner
            self._refuse(
                project_key,
                workspace_uuid=workspace_uuid,
                session_id=expected_session_id,
                reason="workspace_owned",
                detail=(
                    f"workspace {workspace_uuid!r} is owned by session "
                    f"{owner_session_id!r} (cell {owner_cell_id!r}) in "
                    f"state {owner_state!r}"
                ),
            )

        current_cell_session = self._current_development_session(project_key)
        if current_cell_session == expected_session_id:
            self._refuse(
                project_key,
                workspace_uuid=workspace_uuid,
                session_id=expected_session_id,
                reason="seat_is_current",
                detail=(
                    f"session {expected_session_id!r} is the project's "
                    "current active development cell"
                ),
            )

        cell_id = self._cell_id_for_session(expected_session_id)
        references = builder_references(
            self._database,
            cell_id=cell_id,
            session_id=expected_session_id,
            workspace_uuid=workspace_uuid,
        )
        if references.referenced:
            self._refuse(
                project_key,
                workspace_uuid=workspace_uuid,
                session_id=expected_session_id,
                reason="seat_referenced",
                detail=f"still referenced: {references.nonzero()!r}",
            )

        seat_pid = self._seat_pid(expected_session_id)
        await self._port.close_workspace(workspace_uuid)
        self._journal(
            "builder_seat.retired",
            project_key=project_key,
            payload={
                "project_key": project_key,
                "workspace_uuid": workspace_uuid,
                "surface_uuid": surface_uuid,
                "session_id": expected_session_id,
                "seat_pid": seat_pid,
                "title": title,
            },
        )
        return BuilderSeatRetirementReport(
            project_key=project_key,
            workspace_uuid=workspace_uuid,
            surface_uuid=surface_uuid,
            session_id=expected_session_id,
            seat_pid=seat_pid,
            title=title,
            already_retired=False,
        )

    def _workspace_owner(
        self, workspace_uuid: str
    ) -> tuple[str | None, str | None, str] | None:
        """The most recent non-terminal ``cmux_surface_bindings`` row
        naming ``workspace_uuid`` -- ``(session_id, cell_id, state)`` --
        for ANY session/cell, or ``None`` when none exists. Backs the
        ``workspace_owned`` refusal's human-readable detail; the
        boolean decision itself is :func:`builder_references`'s
        ``workspace_bindings`` count, so the two can never disagree."""

        placeholders = ",".join("?" for _ in _NON_TERMINAL_BINDING_STATES)
        row = self._database.execute(
            "SELECT session_id, cell_id, state FROM cmux_surface_bindings "
            f"WHERE workspace_uuid = ? AND state IN ({placeholders}) "
            "ORDER BY updated_at DESC LIMIT 1",
            (workspace_uuid, *_NON_TERMINAL_BINDING_STATES),
        ).fetchone()
        if row is None:
            return None
        return row["session_id"], row["cell_id"], str(row["state"])

    def _seat_pid(self, session_id: str) -> int | None:
        roots = scan_claude_roots(session_id, processes=self._processes)
        return roots[0].pid if len(roots) == 1 else None

    def _current_development_session(self, project_key: str) -> str | None:
        row = self._database.execute(
            "SELECT session_id FROM project_cells WHERE project_key = ? "
            "AND lane_role = 'development' AND state IN "
            "('starting', 'active', 'handoff_required', 'paused')",
            (project_key,),
        ).fetchone()
        return None if row is None else str(row["session_id"])

    def _already_retired(
        self, workspace_uuid: str, session_id: str
    ) -> dict[str, object] | None:
        """The payload of a PRIOR ``builder_seat.retired`` event for this
        exact ``(workspace_uuid, session_id)`` pair, or ``None``.

        This is the durable idempotency check: a workspace no longer
        being live is not, by itself, proof this exact retirement ran
        before -- a wrong or stale ``workspace_uuid`` the caller never
        actually retired would (incorrectly) look identical to a
        successful replay if idempotency were decided from current
        unreferenced-ness alone. Requiring THIS module's own event for
        THIS exact pair keeps a genuine caller mistake failing closed
        (``workspace_not_found``) while a true replay of an operation
        this module already completed stays a zero-write no-op.
        """

        row = self._database.execute(
            "SELECT payload_json FROM events "
            "WHERE event_type = 'builder_seat.retired' AND aggregate_id = ? "
            "ORDER BY sequence DESC LIMIT 1",
            (workspace_uuid,),
        ).fetchone()
        if row is None:
            return None
        payload = json.loads(str(row["payload_json"]))
        if payload.get("session_id") != session_id:
            return None
        return payload

    def _cell_id_for_session(self, session_id: str) -> str | None:
        """Any ``project_cells`` row (any state) naming this session —
        the cell identity :func:`builder_references` joins
        ``work_claims``/``worktree_leases`` through. ``None`` when the
        session names no cell row at all, which is exactly the
        clean-reset scenario this module exists for."""

        row = self._database.execute(
            "SELECT cell_id FROM project_cells WHERE session_id = ? "
            "ORDER BY updated_at DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        return None if row is None else str(row["cell_id"])

    def _journal(
        self, event_type: str, *, project_key: str, payload: dict[str, object]
    ) -> None:
        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type=event_type,
                    aggregate_type="builder_seat",
                    aggregate_id=str(payload.get("workspace_uuid") or project_key),
                    payload=payload,
                ),
            )

    def _refuse(
        self,
        project_key: str,
        *,
        workspace_uuid: str,
        session_id: str,
        reason: str,
        detail: str,
    ) -> None:
        self._journal(
            "builder_seat.retire_refused",
            project_key=project_key,
            payload={
                "project_key": project_key,
                "workspace_uuid": workspace_uuid,
                "session_id": session_id,
                "reason": reason,
                "detail": detail,
            },
        )
        raise BuilderSeatRetirementRefused(reason, detail)
