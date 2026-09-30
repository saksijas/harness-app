"""Durable cmux surface bindings, reconciliation, and hibernation gating.

INFRA-185: Harness binds each orchestration seat — the Orchestrator pane
and one workspace per active Claude project lead — to exact cmux
workspace/surface UUIDs in durable state. Every lifecycle transition
(bound, replaced, closed, lost) journals a replay-safe event; ownership
never transfers silently and reconciliation validates the exact live
surface rather than adopting terminals by cwd or title. Terminal
visibility stays observational: nothing in this module reads screens or
advances issue state, and hibernation clearance derives only from durable
cell, lease, and checkpoint-safety evidence.

INFRA-370 amendment: :class:`CmuxAdoptionBarrier` at the bottom of this
file is the one narrow, deliberate exception -- a production
``account_switch.AdoptionBarrierPort`` that sends the one fixed
adoption-probe line (``CmuxControlPort.send_adoption_probe``) and reads
the seat's own pane screen back (``CmuxControlPort.read_screen``) purely
to classify a still-capped seat from a freshly healthy one before an
account switch is allowed to complete. It touches no binding,
reconciliation, or hibernation state in this module and changes nothing
else here. Sol correction f53b8ff7 packet 2: it sends the probe ONLY
while holding a ``cmux.PaneInputToken`` from an injected
``cmux.PaneInputOwnership`` port; the production composition has none
(cmux offers no input lock or compare-and-send), so in production the
probe is never sent and the barrier answers ``"probe_unavailable"``.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, TypeVar

import psutil

from hermes_orchestrator.account_switch import (
    AdoptionOutcome,
    AuthStatus,
    sleep_wait_for_cache,
)
from hermes_orchestrator.attribution_source import (
    ORDINARY_EXPERIMENT_ID,
    ORDINARY_VARIANT_ID,
)
from hermes_orchestrator.channel_names import (
    CHANNEL_ENTRIES,
    channel_entry_pattern,
)
from hermes_orchestrator.channel_trust import (
    ChannelTrustAnchors,
    ChannelTrustGate,
    TrustVerdict,
)
from hermes_orchestrator.cmux import (
    AUTO_COMPACT_WINDOW_ENV,
    CHANNEL_ENTRY,
    MAX_COMMAND_PATH_LENGTH,
    SKIP_PERMISSIONS_FLAG,
    CmuxControlPort,
    CmuxError,
    CmuxSurfaceRef,
    PaneInputOwnership,
    PaneInputToken,
    adoption_probe_reply,
    auto_compact_window_token,
    managed_resume_env_prefix,
    staged_draft_line,
    validate_respawn_command,
)
from hermes_orchestrator.codex_ponytail_guard import (
    LANE_ROLE_ENV,
    REVIEW_LANE_ROLE,
)
from hermes_orchestrator.codex_seat import CodexSeatLauncher
from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.launch_packages import (
    FrozenReplacementPackage,
    FrozenReplacementPackages,
    LaunchPackage,
    LaunchPackageError,
    LaunchPackagePreview,
)
from hermes_orchestrator.managed_launches import (
    STAGED_REPLACEMENT_SQL,
    lead_seat_row,
    newest_launch,
    record_managed_launch,
)
from hermes_orchestrator.managed_launches import (
    settings_sha256 as _launch_settings_sha256,
)
from hermes_orchestrator.profiles import (
    LAUNCH_ENV_OVERRIDES,
    JsonCommand,
    SubprocessJsonCommand,
)
from hermes_orchestrator.project_decommission import (
    ExternalCloseInFlight,
    refuse_if_external_close_pending,
)
from hermes_orchestrator.provider_sessions import (
    STAGED_TAKEOVER_GENERATION,
    ProviderSessionReceipts,
    staged_takeover_seat_id,
)
from hermes_orchestrator.work_claims import WorkClaims
from hermes_orchestrator.worktrees import CleanupBlocked, WorktreeLeases

CMUX_WORKSPACE_ID_ENV = "CMUX_WORKSPACE_ID"
CMUX_SURFACE_ID_ENV = "CMUX_SURFACE_ID"

ORCHESTRATOR_TITLE = "Orchestrator"

_RUNNING_LEASE_STATES = ("active", "stopping")

# Which prior lifecycle state may enter each target state. 'residual'
# holds ownership evidence for a workspace that is not (or not yet) the
# active seat: a write-ahead activation or an unconfirmed close. It
# resolves forward to active (promotion), closed, or lost only.
_TRANSITION_SOURCES: Mapping[str, tuple[str, ...]] = {
    "active": ("residual",),
    "stale": ("active",),
    "residual": ("active",),
    "closed": ("active", "residual"),
    "lost": ("active", "residual"),
}


def _refuse_fenced_workspace(connection: Any, workspace_uuid: str) -> None:
    """INFRA-331 (Sol correction 34d01be0): a workspace whose destructive
    close is still executing under a decommission receipt cannot acquire
    a new binding or be rebound to; the fence is the ``pending``
    ``external_effects`` row the close holds, read on this same write
    connection."""

    try:
        refuse_if_external_close_pending(
            connection, kind="cmux_surface", ref=workspace_uuid, what="workspace"
        )
    except ExternalCloseInFlight as error:
        raise CmuxBindingConflict(str(error)) from error


#: INFRA-577: the event a no-respawn relink of a live seat journals.
RELINKED_EVENT = "cmux_binding.relinked"
#: INFRA-577: a live, proven seat whose ACTIVE binding names a surface
#: cmux no longer has, and whose current surface could not be found or
#: taken. The board fences the binding until a later
#: :data:`SURFACE_CLEARING_EVENTS` event names where the seat is.
UNATTRIBUTED_EVENT = "cmux_binding.surface_unattributed"
#: Events that settle an :data:`UNATTRIBUTED_EVENT`: the binding was
#: followed, relinked, rebound or re-bound to a surface, or its own
#: surface was seen alive again.
SURFACE_CLEARING_EVENTS = (
    "cmux_binding.surface_followed",
    "cmux_binding.surface_attributed",
    "cmux_binding.surface_rebound",
    "cmux_binding.bound",
    RELINKED_EVENT,
)
#: INFRA-577: the ``lost`` reason of a binding whose session is still
#: running but cannot be proven to be the confirmed seat. A restart
#: records it instead of relaunching a duplicate ``--resume``.
LIVE_SEAT_UNPROVEN = "live_seat_unproven"


def _same_surface(left: CmuxSurfaceRef, right: CmuxSurfaceRef) -> bool:
    return (
        left.workspace_uuid.lower() == right.workspace_uuid.lower()
        and left.surface_uuid.lower() == right.surface_uuid.lower()
    )


def newest_seat_registration(
    reader: Any, *, cell_id: str, session_id: str
) -> Any:
    """The newest ``channel_registrations`` row of exactly this cell and
    session, active or not (the order ``channel_registration_status``
    reads), or ``None`` (INFRA-577)."""

    return reader.execute(
        "SELECT registration_id, profile_alias, generation, seat_pid, state, "
        "connected_at FROM channel_registrations "
        "WHERE cell_id = ? AND session_id = ? "
        "ORDER BY connected_at DESC, rowid DESC LIMIT 1",
        (cell_id, session_id),
    ).fetchone()


def registration_proves_seat(
    registration: Any,
    binding: CmuxBinding,
    *,
    seat_pid: int | None,
    seat_started: float | None = None,
) -> bool:
    """Whether ``registration`` is this binding's own prior, confirmed
    channel registration AND names ``seat_pid`` as its seat: the same
    profile and generation, and a recorded seat pid equal to the live
    root. A registration only exists after the hub accepted the seat's
    classic evidence at that generation, so this is the prior
    confirmation a live seat's trust carries on (INFRA-577).

    ``seat_started`` is the live root's start time (epoch seconds), when
    known: a process that started after the registration was accepted
    cannot be the process it recorded, whatever its pid (pid reuse)."""

    if registration is None or seat_pid is None:
        return False
    recorded = registration["seat_pid"]
    if (
        recorded is None
        or int(recorded) != int(seat_pid)
        or int(registration["generation"]) != int(binding.generation)
        or str(registration["profile_alias"]) != str(binding.profile_alias)
    ):
        return False
    if seat_started is None:
        return True
    try:
        connected = datetime.fromisoformat(str(registration["connected_at"]))
    except (IndexError, KeyError, ValueError):
        return True
    if connected.tzinfo is None:
        connected = connected.replace(tzinfo=UTC)
    return float(seat_started) <= connected.timestamp()


def _live_root_or_ambiguous(session_id: str) -> object | None:
    """``process_identity.live_claude_root`` with genuine ambiguity read
    as the sentinel ``True`` -- the convention every ``RootProbe`` in
    this codebase follows (``lead_restart.default_root_probe``): the
    session is alive, but no single root is the seat (INFRA-577)."""

    from hermes_orchestrator.process_identity import (
        ClaudeRootAmbiguous,
        live_claude_root,
    )

    try:
        return live_claude_root(session_id)
    except ClaudeRootAmbiguous:
        return True


@dataclass(frozen=True, slots=True)
class SeatSurfaceLookup:
    """Where cmux's own process accounting puts a live seat's root.

    ``ref`` is the one surface found. Otherwise ``outer`` is the claude
    process the root runs under (a nested child or tool call, never a
    seat), or the root is in no surface: ``listed`` is whether cmux
    listed its workspaces at all and ``answered`` how many it read."""

    ref: CmuxSurfaceRef | None = None
    outer: Any = None
    listed: bool = True
    answered: int = 0


async def locate_seat_surface(
    port: CmuxControlPort,
    root: Any,
    *,
    session_id: str,
    bound_workspace_uuid: str,
    processes: Iterable[Any],
) -> SeatSurfaceLookup:
    """The cmux surface whose process tree contains ``root`` (INFRA-577).

    The ONE locator the restart reconciler and ``restore-channel`` share.
    A claude under another claude (``processes`` is the full process
    table) is that claude's child or tool call and is never located
    (INFRA-475 critique B1, check 1). The bound workspace is tried
    first, then every live one; a workspace cmux cannot list (the stored
    UUID after a cmux restore) is skipped, as is one where more than one
    surface claims the root. Port reads only."""

    from hermes_orchestrator.process_identity import (
        enclosing_claude,
        surface_owned_pids,
        surface_owns_process,
    )

    outer = enclosing_claude(root, processes, session_id=session_id)
    if outer is not None:
        return SeatSurfaceLookup(outer=outer)
    order = [bound_workspace_uuid]
    listed = True
    try:
        live = await port.live_workspace_uuids()
    except CmuxError:
        # Correction c230cc9a, packet 2: an unreadable cmux is not
        # "outside cmux" (right after a cmux restart or a reboot the
        # socket may not answer yet).
        listed = False
        live = frozenset()
    order.extend(
        sorted(u for u in live if u.lower() != bound_workspace_uuid.lower())
    )
    answered = 0
    for workspace_uuid in order:
        try:
            surfaces = tuple(await port.workspace_processes(workspace_uuid))
        except CmuxError:
            continue
        answered += 1
        owners = [
            surface
            for surface in surfaces
            if surface_owns_process(
                root,
                surface_owned_pids(
                    (surface,), surface_uuid=str(surface.surface_uuid)
                ),
            )
        ]
        if len(owners) == 1:
            return SeatSurfaceLookup(
                ref=CmuxSurfaceRef(
                    workspace_uuid=workspace_uuid,
                    surface_uuid=str(owners[0].surface_uuid),
                ),
                answered=answered,
            )
    return SeatSurfaceLookup(listed=listed, answered=answered)


def unattributed_live_bindings(reader: Any) -> tuple[Any, ...]:
    """INFRA-577: every ACTIVE lead binding whose newest surface event is
    an :data:`UNATTRIBUTED_EVENT` -- a live seat a restart kept active on
    a surface that is gone. A pure read; ``board`` fences each."""

    marks = ", ".join("?" for _ in SURFACE_CLEARING_EVENTS)
    return tuple(
        reader.execute(
            "SELECT b.binding_id, b.project_key, b.cell_id, b.lane_role, "
            "b.session_id, b.generation, e.occurred_at, e.payload_json "
            "FROM cmux_surface_bindings b JOIN events e "
            "ON e.aggregate_type = 'cmux_binding' AND e.aggregate_id = b.binding_id "
            "WHERE b.role = 'lead' AND b.state = 'active' AND e.event_type = ? "
            "AND e.sequence = (SELECT MAX(x.sequence) FROM events x "
            "WHERE x.aggregate_type = 'cmux_binding' "
            "AND x.aggregate_id = b.binding_id "
            f"AND x.event_type IN (?, {marks})) "
            "ORDER BY e.sequence ASC",
            (UNATTRIBUTED_EVENT, UNATTRIBUTED_EVENT, *SURFACE_CLEARING_EVENTS),
        ).fetchall()
    )


def _rebind_anchor_in(
    anchors: ChannelTrustAnchors,
    connection: sqlite3.Connection,
    anchor: Any,
    *,
    cell_id: str,
    ref: CmuxSurfaceRef,
) -> None:
    """Re-mint ``anchor`` at ``ref`` on the caller's open transaction --
    the one anchor carry ``restore_lead``, ``follow_live_surface`` and
    ``relink_live_seat`` share. Every refusal is a
    :class:`CmuxBindingConflict`, so the caller's write rolls back."""

    entry_path = Path(anchor.canonical_entry_path)
    try:
        anchors._rebind_in(
            connection,
            cell_id=cell_id,
            profile_alias=anchor.profile_alias,
            entry_path=entry_path,
            package_root=entry_path.parents[2],
            channel_entry=anchor.channel_entry,
            launch_argv_template=anchor.launch_argv_template,
            workspace_uuid=ref.workspace_uuid,
            surface_uuid=ref.surface_uuid,
            session_id=anchor.session_id,
        )
    except Exception as error:
        raise CmuxBindingConflict(
            f"the anchor cannot follow the seat: {error}"
        ) from error


def _cell_names_seat(connection: sqlite3.Connection, binding: Any) -> bool:
    """Whether ``binding``'s cell still names exactly its seat (INFRA-577,
    ``restore_lead``'s Sol finding 2): a Builder cell's active
    ``project_cells`` row, or -- a Reviewer seat has none -- its active
    ``worker_bindings`` row, with this session and profile."""

    from hermes_orchestrator.reviewer_seats import REVIEWER_SEAT_CELL_PREFIX

    if str(binding.cell_id).startswith(REVIEWER_SEAT_CELL_PREFIX):
        row = connection.execute(
            "SELECT 1 FROM worker_bindings WHERE cell_id = ? "
            "AND state = 'active' AND session_id = ? AND profile_alias = ?",
            (binding.cell_id, binding.session_id, binding.profile_alias),
        ).fetchone()
    else:
        row = connection.execute(
            "SELECT 1 FROM project_cells WHERE cell_id = ? AND state = 'active' "
            "AND session_id = ? AND profile_alias = ? AND lane_role = ?",
            (
                binding.cell_id,
                binding.session_id,
                binding.profile_alias,
                binding.lane_role,
            ),
        ).fetchone()
    return row is not None


class CmuxBindingConflict(RuntimeError):
    """A live binding already owns this seat; replacement must be explicit."""


class ReplacementPackageDrift(CmuxBindingConflict):
    """A staged visible-takeover's replacement package no longer matches
    what preflight froze for it (INFRA-302): the resolver now yields a
    different content hash, or nothing was ever frozen at all. The
    staged seat is refused outright, unlaunched -- the incumbent stays
    authoritative and no workspace is ever created for it."""


class CmuxSurfaceHeld(CmuxBindingConflict):
    """The surface a binding would follow is held by ANOTHER active
    binding -- the Coordinator, another lead, or a Builder seat
    (INFRA-475 security critique B1). Following it would respawn that
    seat's surface. ``holder`` is the holding row: its ``role``,
    ``lane_role``, ``cell_id`` and ``session_id``."""

    def __init__(self, message: str, holder: dict[str, object]) -> None:
        super().__init__(message)
        self.holder = holder


class SeatAuthRefused(RuntimeError):
    """The leased profile's auth probe did not prove the intended
    first-party Max account; no seat is created and no lead may start."""


class PriorSeatUnrestorable(RuntimeError):
    """INFRA-303 (Sol correction 0bbc3600 C03): a recovered prior
    Builder seat's capability/classic-seat authentication could not be
    restored -- its channel config is missing, unreadable, names
    another cell/session/profile, or its capability token could not be
    adopted. The caller (``cells._adopt_prior_seat``) must create no
    cell for this refusal; the surviving process remains the sole
    owner of its session either way."""


# INFRA-215 (role-packages plan Task 3): the launch-consumption seam a
# classic seat's composer (``CmuxLeadSeater``/``CmuxSurfaceReconciler``)
# calls to resolve a bound seat generation's exact instructions/model,
# in place of the legacy ``prompt_files`` lookup. ``seat_id`` is the
# cell id; ``generation`` is the worker generation currently occupying
# it. Returning ``None`` means "this seat has no role-package binding"
# -- the caller falls back to today's ``prompt_files`` behavior
# unchanged; every other failure (unsupported runtime adapter, invalid
# model, tampered materialized file, ...) is expected to raise
# ``hermes_orchestrator.launch_packages.LaunchPackageError`` rather
# than return ``None``, so a genuinely broken binding fails the launch
# instead of silently downgrading to the wrong package.
LaunchPackageResolver = Callable[[str, int], LaunchPackage | None]
#: INFRA-295: ``(project_key, cell_id) -> LaunchPackagePreview`` for the
#: package a NEW seat generation of that cell would be bound to RIGHT
#: NOW -- computed without materializing or binding -- or ``None`` when
#: the cell would launch legacy prompt files (no package binder). The
#: SAME callable a staged takeover's launch (INFRA-302) re-invokes to
#: detect drift: its ``content_hash`` is what a frozen preflight
#: resolution is compared against, never just its instructions path/
#: model (two distinct snapshots can render to different content at
#: the same nominal path only across a content-addressed root change,
#: but the hash is the one identity comparison that can never be
#: fooled by a coincidental path/model match).
ReplacementPackagePreview = Callable[[str, str], LaunchPackagePreview | None]
#: INFRA-302: ``(project_key, cell_id, content_hash) -> LaunchPackage``,
#: materializing (writing, if not already written) the FROZEN
#: replacement package a staged takeover's launch actually consumes --
#: re-resolving live configuration and raising
#: ``hermes_orchestrator.launch_packages.LaunchPackageError`` when it no
#: longer matches ``content_hash`` (defense in depth alongside the
#: caller's own frozen-vs-live comparison), rather than silently
#: materializing a different package. ``None`` (unwired) falls back to
#: a package built directly from the frozen preview's own fields --
#: launchable, but missing the capabilities/skills/goal a full
#: materialization would attach to a provider-session receipt.
ReplacementPackageMaterializer = Callable[[str, str, str], LaunchPackage]
# The generation lookup a launch-packages resolver needs but neither
# composer otherwise has: ``CmuxLeadSeater``/``CmuxSurfaceReconciler``
# only know cmux surface identity, never the worker-binding generation
# ``seat_packages.SeatPackageBinder`` bound a package under. Returns
# ``None`` when the cell has no known generation (nothing to resolve
# against), in which case the launch-packages resolver above is never
# called.
WorkerGenerationLookup = Callable[[str], int | None]
#: INFRA-495: ``(cell_id, session_id) -> channel generation`` -- the key a
#: review-lane seat's merger package is bound under
#: (``reviewer_channel_store.review_package_generation``), never the seat
#: cell's worker generation. ``None`` when no reviewer channel names that
#: session.
ReviewPackageGenerationLookup = Callable[[str, str], int | None]


def _review_lane_package(
    launch_packages: LaunchPackageResolver | None,
    review_generations: ReviewPackageGenerationLookup | None,
    cell_id: str,
    session_id: str,
) -> LaunchPackage:
    """INFRA-495: the merger package a review-lane seat resumes under.

    Resolved ONLY by the reviewer channel generation that names this
    exact session. Worker and channel generations share the
    ``seat_package_bindings`` key space, so the worker-generation lookup
    every other lane uses can name an OLDER channel generation's package
    -- resuming with it would be a stale launch. Every other outcome
    (nothing composed, no channel names the session, nothing bound at
    that generation) refuses with :class:`CmuxBindingConflict`, which
    the callers treat exactly like any other unlaunchable binding: the
    seat is recorded lost and ``start-lane --lane review`` (or the
    daemon's review-lane recovery) relaunches it fresh.
    """

    if launch_packages is None or review_generations is None:
        raise CmuxBindingConflict(
            "a review-lane seat resumes only on its channel-keyed merger "
            "package, and no channel package lookup is composed"
        )
    generation = review_generations(cell_id, session_id)
    if generation is None:
        raise CmuxBindingConflict(
            f"no reviewer channel names session {session_id!r} of seat "
            f"{cell_id!r}; its merger package cannot be resolved"
        )
    package = launch_packages(cell_id, generation)
    if package is None:
        raise CmuxBindingConflict(
            f"no merger package is bound at seat {cell_id!r} channel "
            f"generation {generation}"
        )
    return package

# INFRA-215 Slice A (hardening): the project-aware live cohort a
# provider-session receipt attributes a launch to -- ``project_key ->
# (experiment_id, variant_id)``, or ``None`` when no experiment is
# configured/active for that project. Mirrors ``attribution_source.
# LiveAttributionSource.experiment_for`` exactly (the SAME source the
# rest of the codebase resolves candidate attribution from), resolved
# and handed in by the caller at the receipt-recording call site --
# never read from live config inside this module. ``None`` (no
# resolver wired) falls back to the explicit ordinary/no-experiment
# cohort, same as an unconfigured project would.
CohortResolver = Callable[[str], tuple[str, str] | None]

# INFRA-215 Slice A (hardening per re-review of 858a92b): the actual
# provider/session acknowledgement boundary a classic seat's receipt
# requires. A confirmed channel-trust verdict proves the exact MCP/
# development-channel session REGISTERED -- it does NOT prove the
# underlying Claude model session was itself provider-acknowledged.
# Given the requested (caller/session-store-chosen) session UUID, this
# callable returns the PROVIDER-OBSERVED sanitized session reference
# (e.g. read from the exact profile's Claude session store for that
# UUID) or ``None`` when no such acknowledgement exists -- including
# when the store's record does not match the requested UUID. ``None``
# (unwired), a raised exception, a timeout, or an empty/mismatched
# result are all treated identically: no acknowledgement, no receipt.
SessionAcknowledger = Callable[[str], Awaitable[str | None]]


# The complete grammar of a classic in-pane lead command: the native
# interactive Claude TUI addressing exactly one session, optionally extended
# by the controller-resolved project-lead prompt — never caller-supplied
# prompt text, flag soup, or a credential. Immediately after the session UUID
# sits the fixed ``--dangerously-skip-permissions`` literal (INFRA-197
# operator decision infra-197-managed-claude-skip-permissions-20260830-
# v1: every Harness-managed classic launch carries it) — it is not
# caller-supplied, sits before any channel extension so every extended
# command inherits it by construction, and no grammar position lets a
# caller express a different or additional flag there. Immediately after
# THAT (INFRA-215, role-packages plan Task 3) an optional ``--model``
# value may follow -- a bound role package's exact model, never an
# arbitrary caller string, validated against the same syntactic
# "safe bare CLI argument" pattern the package materializer itself
# checks a bound model against before it ever reaches this grammar.
# The system-prompt extension after that now accepts either of two
# shapes: the legacy durable prompt asset (``prompts/claude-(lead|
# harness).md``) or a materialized role-package instructions file
# (``packages/<64-hex-content-hash>/instructions.md``) -- the exact
# immutable, content-addressed path
# ``LaunchPackageMaterializer.for_seat`` writes. Exactly two more
# extensions are permitted after it, mutually exclusive: the
# controller-generated session-scoped MCP config plus the fixed
# harness-control development-channel entry — the one production
# extension (Sol correction b4b545f3, v5) — or the fixed official
# fakechat channel plugin literal, retained in the grammar only so
# historical v4 commands still validate-or-refuse exactly; no
# production path composes the fakechat form any more. Arbitrary
# flags, commands, and user-selected paths remain structurally
# impossible.
_UUID_PATTERN = (
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
# INFRA-295: ``CHANNEL_ENTRY`` and ``SKIP_PERMISSIONS_FLAG`` now live in
# ``cmux`` (imported above, still exported here) so the ONE derived
# command bound is computed from the same literals this module builds
# commands from.
FAKECHAT_CHANNEL_ENTRY = "plugin:fakechat@claude-plugins-official"
# A bound role package's model, as a bare CLI argument: no spaces,
# quotes, or shell/argv metacharacters -- exactly what
# ``launch_packages.MODEL_PATTERN`` requires of a package's model
# before it is ever materialized for launch.
_MODEL_VALUE_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}"
# The two accepted shapes of a classic seat's system-prompt file: the
# legacy durable prompt asset, or a materialized role-package
# instructions file named by its exact content hash.
_INSTRUCTIONS_PATH_PATTERN = (
    r"/[A-Za-z0-9._/-]+/prompts/claude-(?:lead|harness)\.md"
    r"|/[A-Za-z0-9._/-]+/packages/[0-9a-f]{64}/instructions\.md"
)
_CLASSIC_COMMAND = re.compile(
    r"^claude --(resume|session-id) " + _UUID_PATTERN
    + " " + re.escape(SKIP_PERMISSIONS_FLAG)
    + r"( --model " + _MODEL_VALUE_PATTERN + r")?"
    + r"( --append-system-prompt-file (?:" + _INSTRUCTIONS_PATH_PATTERN
    + r"))?("
    r" --mcp-config /[A-Za-z0-9._/-]+/" + _UUID_PATTERN + r"\.mcp\.json"
    r"( --strict-mcp-config)?"
    r" --dangerously-load-development-channels " + channel_entry_pattern()
    + r"| --channels " + re.escape(FAKECHAT_CHANNEL_ENTRY)
    + r")?$"
)
# The config path may hold nothing a shell, cmux, or argv parser could
# reinterpret — no spaces, quotes, or metacharacters.
_CHANNEL_CONFIG_PATH = re.compile(r"^/[A-Za-z0-9._/-]+$")
_LEAD_PROMPT_PATH = re.compile(r"^(?:" + _INSTRUCTIONS_PATH_PATTERN + r")$")
_MODEL_VALUE = re.compile(r"^" + _MODEL_VALUE_PATTERN + r"$")
# INFRA-250 (Sol correction 34fc7619): the durable Hermes chat-session
# name an Orchestrator generation's lower pane resumes via
# ``hermes chat --continue <name>`` -- identical shape to
# ``_MODEL_VALUE_PATTERN`` above and to
# ``orchestrator_workspace._NAME`` (the lifecycle's own pre-check on
# the same value): one bounded token, no whitespace, quotes, or
# argv/shell metacharacters.
_ORCHESTRATOR_SESSION_ID = re.compile(r"^" + _MODEL_VALUE_PATTERN + r"$")


def _validate_orchestrator_session_id(session_id: str | None) -> str | None:
    """Reject anything but one bounded token; ``None`` passes through.

    Legacy callers that never name a Hermes session keep the column
    NULL exactly as before -- only a caller that supplies a name pays
    for its validation.
    """

    if session_id is None:
        return None
    if _ORCHESTRATOR_SESSION_ID.fullmatch(session_id) is None:
        raise CmuxBindingConflict(
            "only a validated Hermes session name may bind an "
            "Orchestrator seat's session_id"
        )
    return session_id


def classic_resume_command(
    session_id: str,
    *,
    resume: bool,
    prompt_file: Path | None = None,
    model: str | None = None,
) -> str:
    """The sanitized native command that runs the classic TUI in-pane.

    ``--resume`` reattaches an existing session; ``--session-id`` starts
    a new one under the exact preassigned identity. The session id must
    parse as a UUID, so nothing else can ever ride along. The fixed
    ``--dangerously-skip-permissions`` literal (INFRA-197 operator
    decision infra-197-managed-claude-skip-permissions-20260830-v1)
    always follows the UUID, before any channel extension, so every
    Hermes-managed classic launch — and every command built on top of
    this one — carries it by construction; it is never caller-supplied.

    ``model`` (INFRA-215, role-packages plan Task 3) is a bound role
    package's exact model identifier, appended immediately after the
    skip-permissions literal and before any prompt-file extension; it
    must match the same safe bare-argument pattern a package's model is
    already checked against when materialized, or the command is
    refused before it exists. ``prompt_file`` now accepts either the
    legacy durable prompt asset or a materialized role-package
    instructions file (``.../packages/<content-hash>/instructions.md``).
    """

    canonical = str(uuid.UUID(str(session_id)))
    flag = "--resume" if resume else "--session-id"
    command = f"claude {flag} {canonical} {SKIP_PERMISSIONS_FLAG}"
    if model is not None:
        if _MODEL_VALUE.fullmatch(model) is None:
            raise CmuxBindingConflict(
                "only a validated model identifier may extend a classic seat"
            )
        command = f"{command} --model {model}"
    if prompt_file is None:
        return command
    path = str(prompt_file)
    if (
        _LEAD_PROMPT_PATH.fullmatch(path) is None
        or len(path) > MAX_COMMAND_PATH_LENGTH
    ):
        raise CmuxBindingConflict(
            "only a resolved Claude lead prompt or a materialized "
            "role-package instructions file may extend a classic seat"
        )
    return f"{command} --append-system-prompt-file {path}"


def classic_channel_command(
    session_id: str,
    *,
    resume: bool,
    channel_config: Path,
    prompt_file: Path | None = None,
    model: str | None = None,
    strict: bool = False,
) -> str:
    """The classic command extended with exactly one channel load.

    Accepts only the controller-generated session config — an absolute
    metacharacter-free path whose filename is exactly this session's
    canonical UUID plus ``.mcp.json`` — and the fixed
    ``server:harness-control`` entry (INFRA-394: the pre-rename
    spelling is the same entry and is still accepted wherever a
    command composed earlier is re-validated). Anything else refuses
    before any
    command exists. The base command from :func:`classic_resume_command`
    already carries the fixed ``--dangerously-skip-permissions`` literal
    (and any validated ``model``) ahead of this extension.

    INFRA-556 Token S4: ``strict=True`` (from ``config.PolicyConfig
    .worker_strict_mcp_config``, default off) inserts
    ``--strict-mcp-config`` right after ``--mcp-config <path>``. Per
    ``claude --help`` this restricts the launched session to only the
    MCP servers named in the passed ``--mcp-config`` file, ignoring
    user/project/local-scope MCP configuration entirely -- the actual
    lever that keeps a worker seat off the operator profile's
    user-scope servers (e.g. Notion), since ``harness-control`` is
    always written into the generated ``--mcp-config`` file itself and
    so is never dropped. See ``docs/infra-556-candidate-notes.md``.
    """

    base = classic_resume_command(
        session_id, resume=resume, prompt_file=prompt_file, model=model
    )
    canonical = str(uuid.UUID(str(session_id)))
    path = str(channel_config)
    if (
        _CHANNEL_CONFIG_PATH.fullmatch(path) is None
        or len(path) > MAX_COMMAND_PATH_LENGTH
        or channel_config.name != f"{canonical}.mcp.json"
    ):
        raise CmuxBindingConflict(
            "only the controller-generated session-scoped config may "
            "load a development channel"
        )
    strict_flag = " --strict-mcp-config" if strict else ""
    return (
        f"{base} --mcp-config {path}{strict_flag} "
        f"--dangerously-load-development-channels {CHANNEL_ENTRY}"
    )


def classic_fakechat_command(session_id: str, *, resume: bool) -> str:
    """The classic command extended with the fixed fakechat channel.

    Retired from production (Sol correction b4b545f3, v5): no seat
    composition calls this builder any more — the harness-control
    channel launch in :func:`classic_channel_command` is the one
    production extension. The builder survives, still grammar-exact,
    only so the historical v4 command shape remains constructible for
    validation and tests; nothing about it is caller-supplied beyond
    the session id round-tripping through
    :func:`classic_resume_command`.
    """

    base = classic_resume_command(session_id, resume=resume)
    return f"{base} --channels {FAKECHAT_CHANNEL_ENTRY}"


@dataclass(frozen=True, slots=True)
class CmuxActivationIntent:
    """One write-ahead workspace activation, committed before the create.

    The intent_id is the durable unique operation identity: it travels
    inside the created workspace's title, so an interruption anywhere
    between the external create and the durable UUID bind still leaves
    the exact workspace correlatable to this row and to nothing else.
    """

    intent_id: str
    project_key: str
    cell_id: str
    session_id: str
    profile_alias: str
    # INFRA-219 R5 (Sol correction 110ed759): the lane this activation
    # belongs to ('development' or 'harness'), carried from the intent
    # through to the residual/active binding it produces so restart
    # recovery can resolve the harness lane's OWN dedicated worktree
    # instead of the development lead_cwd.
    lane_role: str
    state: str
    binding_id: str | None
    created_at: str
    updated_at: str

    @property
    def title_marker(self) -> str:
        return f"[hermes:{self.intent_id}]"


@dataclass(frozen=True, slots=True)
class CmuxBinding:
    """One durable seat binding to an exact cmux workspace and surface."""

    binding_id: str
    role: str
    project_key: str | None
    cell_id: str | None
    session_id: str | None
    profile_alias: str | None
    # INFRA-219 R5 (Sol correction 110ed759): which lane this seat
    # belongs to ('development' or 'harness'), defaulting to
    # 'development' at the schema level (migration 0056) so every
    # binding predating this packet is unambiguously the development
    # lane. An 'orchestrator' binding carries the schema default too —
    # it has no lane of its own.
    lane_role: str
    workspace_uuid: str
    surface_uuid: str
    generation: int
    state: str
    created_at: str
    updated_at: str

    @property
    def ref(self) -> CmuxSurfaceRef:
        return CmuxSurfaceRef(
            workspace_uuid=self.workspace_uuid,
            surface_uuid=self.surface_uuid,
        )


@dataclass(frozen=True, slots=True)
class RetiredSurface:
    """One lead binding whose managed cmux surface is retired or
    retiring -- durable classification for status reporting.

    INFRA-233: 'residual' rows are exactly :class:`CmuxResidualSweep`'s
    own candidates (an unconfirmed close still owning a workspace).
    'stale' lead rows are listed too even though the sweep never
    touches them: by the time :meth:`CmuxSurfaceBindings.replace` or
    :meth:`CmuxSurfaceBindings.activate_residual` retires a generation
    into 'stale', its exact workspace is already confirmed missing, and
    ``_TRANSITION_SOURCES`` admits no further transition out of 'stale'
    here -- there is nothing left to close. ``reason`` and
    ``updated_at`` come from durable rows alone (the binding's own
    ``updated_at`` and the most recent event it recorded, since the
    state itself carries no dedicated reason column) -- no cmux
    connection is opened to produce this.
    """

    binding_id: str
    cell_id: str | None
    project_key: str | None
    workspace_uuid: str
    state: str
    reason: str | None
    updated_at: str


class ProfileDirectory(Protocol):
    """Resolve a profile alias to its exact CLAUDE_CONFIG_DIR."""

    def config_dir(self, alias: str) -> Path: ...


#: INFRA-406: the best-effort seed the managed launch boundary runs for
#: a slot alias immediately before it builds the launch env, so a seat
#: whose seat-private store is missing or stale comes up logged in
#: (``seat_store.launch_seeder``). It NEVER blocks a launch: a refusal
#: or an exception leaves the seat to start on the login screen, which
#: ``response_watchdog``'s existing ``login_expired`` path already
#: reports. Unwired (``None``), and on a disabled layout, a launch is
#: exactly what it was before ``config/seats.yaml`` existed.
#:
#: It is given the ``config_dir`` this launch ALREADY resolved -- one
#: launch resolves the layout ONCE -- and answers the directory the
#: launch must use: the same one, or the slot's ``profiles.yaml``
#: directory when a private launch would be worse than today's (no
#: stored login to mirror, or no launcher to hook).
SeatStoreLaunchSeeder = Callable[[str, Path], Awaitable[Path]]


class ChannelLaunchSource(Protocol):
    """Generate and retire session-scoped channel launch material."""

    def generate(
        self,
        *,
        project_key: str,
        cell_id: str,
        session_id: str,
        profile_alias: str,
        generation: int,
    ) -> Path: ...

    def cleanup(self, session_id: str) -> None: ...

    def config_path_for(self, session_id: str) -> Path:
        """The deterministic config path ``generate`` would write for
        ``session_id`` (INFRA-295: lets a preflight compose the exact
        launch command without writing anything)."""
        ...

    def capability_path_for(self, session_id: str) -> Path:
        """The mode-0600 capability file path ``generate`` names in the
        session's config (INFRA-303: lets ``adopt_prior_seat`` verify
        an existing config's identity without writing anything)."""
        ...

    def adopt_capability(self, session_id: str) -> bool:
        """Restore the session's capability DB row from its OWN already
        -issued token file, without rotating it (INFRA-303 C03). See
        ``channel_hub.ChannelCapabilities.adopt_existing``."""
        ...

    @property
    def state_dir(self) -> Path:
        """The private state directory this source writes under."""
        ...

    @property
    def sidecar_entry(self) -> Path:
        """The ACTIVE runtime's sidecar entry this source generates for."""
        ...


class CmuxSurfaceBindings:
    """Own the durable seat-to-surface identity map and its lifecycle."""

    def __init__(
        self,
        *,
        database: Database,
        events: EventStore,
        now: Callable[[], datetime] | None = None,
        ids: Callable[[], str] | None = None,
    ) -> None:
        self._database = database
        self._events = events
        self._now = now or (lambda: datetime.now(UTC))
        self._ids = ids or (lambda: uuid.uuid4().hex)

    @property
    def database(self) -> Database:
        """The durable database this instance reads and writes.

        INFRA-291 (packet 4): exposed so ``_activate_lead_seat`` can
        record a ``managed_launches`` row on the SAME database its
        caller already threaded through ``bindings``, without a
        separate database handle traveling the whole call chain.
        """

        return self._database

    def bind_orchestrator(
        self, ref: CmuxSurfaceRef, *, session_id: str | None = None
    ) -> CmuxBinding:
        """Bind the single Orchestrator seat; duplicates reuse the row.

        A second activation against the same live surface returns the
        existing binding unchanged. A different surface while one is
        active is an ownership conflict: the caller must go through
        :meth:`replace` with an explicit reason.

        ``session_id`` (INFRA-250 Sol correction 34fc7619), when given,
        is the exact durable Hermes chat-session name the lifecycle
        launched this generation's lower pane against (``hermes chat
        --continue <name>``), validated as one bounded token and
        recorded on the new row -- durable proof of the daemon's
        current Orchestrator owner identity. A caller that never names
        a session (every legacy/unmanaged seat) leaves the column NULL,
        exactly as before.
        """

        validated_session_id = _validate_orchestrator_session_id(session_id)
        existing = self.active_orchestrator()
        if existing is not None:
            if existing.ref == ref:
                return existing
            raise CmuxBindingConflict(
                "an active Orchestrator binding already owns another surface"
            )
        return self._insert(
            role="orchestrator",
            project_key=None,
            cell_id=None,
            session_id=validated_session_id,
            profile_alias=None,
            ref=ref,
            generation=self.next_orchestrator_generation(),
            lane_role="development",
        )

    def bind_lead(
        self,
        *,
        project_key: str,
        cell_id: str,
        session_id: str,
        profile_alias: str,
        ref: CmuxSurfaceRef,
        lane_role: str = "development",
        generation: int | None = None,
    ) -> CmuxBinding:
        """Bind one lead cell's seat; duplicate activation reuses the row.

        INFRA-219 R5 (Sol correction 110ed759): ``lane_role`` defaults
        to ``'development'`` so every existing call site (development
        is the only lane a cell_id has ever carried) behaves exactly as
        before; a harness cell's dedicated ``cell_id`` binds its own
        row carrying ``lane_role='harness'``.

        ``generation`` (INFRA-303, Sol correction 13d6e8dd C02), when
        given, binds this EXACT generation -- bypassing
        :meth:`next_lead_generation` -- rather than the next
        sequential value. Used ONLY by prior-seat adoption
        (``cells._adopt_prior_seat``), which proves the surviving
        seat's OWN generation from its own on-disk channel config
        before ever calling here; passing it explicitly is the
        supported ownership transition that lets a surviving
        generation GREATER than 1 be preserved rather than silently
        reset. Refused as :class:`CmuxBindingConflict` when it is
        lower than any generation this cell has ever recorded -- the
        caller proved a specific generation, never license to move
        the cell's generation ledger backwards.
        """

        existing = self.active_lead(cell_id)
        if existing is not None:
            if existing.ref == ref and existing.session_id == session_id:
                return existing
            raise CmuxBindingConflict(
                "an active binding already owns this cell's surface"
            )
        next_generation = self._next_generation(cell_id=cell_id)
        if generation is None:
            resolved_generation = next_generation
        else:
            highest_recorded = next_generation - 1
            if generation < highest_recorded:
                raise CmuxBindingConflict(
                    "generation is lower than an existing binding for this cell"
                )
            resolved_generation = generation
        return self._insert(
            role="lead",
            project_key=project_key,
            cell_id=cell_id,
            session_id=session_id,
            profile_alias=profile_alias,
            ref=ref,
            generation=resolved_generation,
            lane_role=lane_role,
        )

    def replace(
        self,
        binding_id: str,
        ref: CmuxSurfaceRef,
        *,
        reason: str,
        session_id: str | None = None,
        successor_generation: int | None = None,
    ) -> CmuxBinding:
        """Retire one binding as stale and activate its next generation.

        Both generations commit in one transaction: no failure or
        interruption can leave the old generation terminal without its
        durable successor.

        ``session_id`` (INFRA-250 Sol correction 34fc7619), when given,
        replaces the successor generation's durable ``session_id`` with
        this validated Hermes session name -- an Orchestrator rebuild
        relaunches the exact same ``--continue <name>``, so the caller
        passes that same name here to keep the successor row naming it.
        Omitted (the default), the successor keeps the current
        generation's ``session_id`` unchanged, exactly as before.

        ``successor_generation`` (INFRA-395), when given, is the exact
        generation the successor row commits under instead of
        ``current.generation + 1`` -- the Coordinator's
        ``adopt_binding`` steps over a never-launched generation whose
        write-ahead role package disagrees with the topology. It must
        be strictly greater than the current generation (a generation
        is never reused or moved backwards); omitted, the successor is
        ``current.generation + 1`` exactly as before.
        """

        current = self.get(binding_id)
        if current.state != "active":
            raise CmuxBindingConflict(f"a {current.state} binding cannot be replaced")
        if successor_generation is None:
            successor_generation = current.generation + 1
        elif (
            isinstance(successor_generation, bool)
            or not isinstance(successor_generation, int)
            or successor_generation <= current.generation
        ):
            raise CmuxBindingConflict(
                f"successor generation {successor_generation!r} must be "
                f"greater than the current generation {current.generation}"
            )
        successor_session_id = (
            current.session_id
            if session_id is None
            else _validate_orchestrator_session_id(session_id)
        )
        successor_id = self._ids()
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            self._write_transition(
                connection,
                current,
                "stale",
                event="replaced",
                reason=reason,
                stamp=stamp,
            )
            self._write_insert(
                connection,
                successor_id,
                role=current.role,
                project_key=current.project_key,
                cell_id=current.cell_id,
                session_id=successor_session_id,
                profile_alias=current.profile_alias,
                ref=ref,
                generation=successor_generation,
                state="active",
                event="bound",
                reason=None,
                stamp=stamp,
                lane_role=current.lane_role,
            )
        return self.get(successor_id)

    def rebind_surface(
        self,
        binding_id: str,
        ref: CmuxSurfaceRef,
        *,
        reason: str,
        within_transaction: Callable[[Any], None] | None = None,
    ) -> CmuxBinding:
        """Move an ACTIVE binding's bound surface within its current
        workspace and generation -- no state transition, no generation
        advance, no successor row.

        INFRA-341: the Orchestrator binding's bound surface names the
        console browser pane. When that exact surface is missing (an
        operator closed it) or is a legacy terminal being migrated to
        the browser layout, a NEW surface in the SAME workspace takes
        over that identity while the coordinator pane and its durable
        session are untouched -- this is a narrower operation than
        :meth:`replace` (which always retires the current generation
        and mints a successor): only ``surface_uuid`` moves, in one
        transaction, so a crash between the cmux mutation and this
        write can never be observed as a torn binding.

        Checked ``rebind``/``restore_lead`` first (INFRA-341 design):
        neither moves a binding's ``surface_uuid`` in place --
        :meth:`restore_lead` explicitly REFUSES a restored seat unless
        its surface is unchanged, and the anchor ``_rebind_in`` moves
        only ``workspace_uuid``. This is genuinely new.

        ``within_transaction`` (INFRA-341 Sol correction a2dcdd61
        packet 3), when given, is invoked with the SAME connection
        this call's own UPDATE and event append commit on -- so a
        caller (``OrchestratorWorkspaceLifecycle._restore_console``)
        can complete its own durable ``external_effects`` open-intent
        row in the exact same transaction as the surface move, never
        as a separate, independently-committable write. Any exception
        it raises aborts this whole transaction, exactly like a
        failure in the UPDATE itself.
        """

        current = self.get(binding_id)
        if current.state != "active":
            raise CmuxBindingConflict(
                f"a {current.state} binding cannot be rebound"
            )
        if ref.workspace_uuid.lower() != current.workspace_uuid.lower():
            raise CmuxBindingConflict(
                "rebind_surface must keep the same workspace"
            )
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            updated = connection.execute(
                "UPDATE cmux_surface_bindings SET surface_uuid = ?, "
                "updated_at = ? WHERE binding_id = ? AND state = 'active'",
                (ref.surface_uuid, stamp, current.binding_id),
            )
            if updated.rowcount != 1:
                raise CmuxBindingConflict(
                    "the binding changed state before it could be rebound"
                )
            payload = _identity_payload(
                role=current.role,
                project_key=current.project_key,
                cell_id=current.cell_id,
                session_id=current.session_id,
                profile_alias=current.profile_alias,
                ref=ref,
                generation=current.generation,
                lane_role=current.lane_role,
            )
            payload["reason"] = reason
            payload["previous_surface_uuid"] = current.surface_uuid
            self._events.append(
                connection,
                EventInput(
                    event_type="cmux_binding.surface_rebound",
                    aggregate_type="cmux_binding",
                    aggregate_id=current.binding_id,
                    payload=payload,
                ),
            )
            if within_transaction is not None:
                within_transaction(connection)
        return self.get(binding_id)

    def follow_live_surface(
        self, binding_id: str, ref: CmuxSurfaceRef, *, reason: str
    ) -> CmuxBinding:
        """Point an ACTIVE lead binding at the cmux surface its session
        is running in NOW (INFRA-475).

        cmux mints new workspace and surface UUIDs when it restores its
        windows after a crash or reboot, so the stored pair names
        nothing. The caller found the session's own live process
        in ``ref`` from cmux's process accounting, which makes ``ref``
        a fact about where the seat is, not a choice. Same generation,
        same session, and no successor row: only the two UUIDs move,
        in one transaction. A workspace whose decommission close is
        still in flight is refused, as for every other rebind, and so
        is a surface another active binding holds
        (:class:`CmuxSurfaceHeld`): that is another seat, never this
        one's new home. The seat's active trust anchor follows in the
        same transaction (:meth:`_carry_anchor_in`, INFRA-577)."""

        current = self.get(binding_id)
        if current.state != "active":
            raise CmuxBindingConflict(
                f"a {current.state} binding cannot follow a live surface"
            )
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            _refuse_fenced_workspace(connection, ref.workspace_uuid)
            holder = connection.execute(
                "SELECT role, lane_role, cell_id, session_id "
                "FROM cmux_surface_bindings WHERE state = 'active' "
                "AND binding_id != ? AND lower(surface_uuid) = lower(?) LIMIT 1",
                (current.binding_id, ref.surface_uuid),
            ).fetchone()
            if holder is not None:
                raise CmuxSurfaceHeld(
                    f"surface {ref.surface_uuid} is held by the active "
                    f"{holder['role']} binding of cell {holder['cell_id']!r} "
                    f"(session {holder['session_id']!r})",
                    dict(holder),
                )
            updated = connection.execute(
                "UPDATE cmux_surface_bindings SET workspace_uuid = ?, "
                "surface_uuid = ?, updated_at = ? "
                "WHERE binding_id = ? AND state = 'active'",
                (ref.workspace_uuid, ref.surface_uuid, stamp, current.binding_id),
            )
            if updated.rowcount != 1:
                raise CmuxBindingConflict(
                    "the binding changed state before it could follow its surface"
                )
            self._carry_anchor_in(connection, current, ref)
            payload = _identity_payload(
                role=current.role,
                project_key=current.project_key,
                cell_id=current.cell_id,
                session_id=current.session_id,
                profile_alias=current.profile_alias,
                ref=ref,
                generation=current.generation,
                lane_role=current.lane_role,
            )
            payload["reason"] = reason
            payload["previous_workspace_uuid"] = current.workspace_uuid
            payload["previous_surface_uuid"] = current.surface_uuid
            self._events.append(
                connection,
                EventInput(
                    event_type="cmux_binding.surface_followed",
                    aggregate_type="cmux_binding",
                    aggregate_id=current.binding_id,
                    payload=payload,
                    occurred_at=stamp,
                ),
            )
        return self.get(binding_id)

    def relink_live_seat(
        self,
        binding_id: str,
        ref: CmuxSurfaceRef,
        *,
        seat_pid: int,
        reason: str,
        seat_started: float | None = None,
    ) -> CmuxBinding:
        """Re-activate a ``stale``/``lost`` lead binding whose session is
        STILL RUNNING, at the surface it runs in now (INFRA-577).

        No relaunch, no new generation: the seat's sidecar carries its
        generation in a fixed environment variable, so only the binding
        it was launched for can ever accept its registration again. The
        carry is bound to exact identity, all re-read inside this one
        transaction: the same binding (so the same session, seat and
        generation), classic-seat evidence recorded for that binding and
        session, and a prior registration of exactly this cell, session,
        profile and generation whose ``seat_pid`` is the live root the
        caller found (and that started before it registered). The cell
        must still name exactly this seat -- the Builder cell's
        ``project_cells`` row, or a Reviewer seat's active
        ``worker_bindings`` row: same session and profile -- as
        ``restore_lead`` re-proves it (Sol finding 2). The seat's active
        trust anchor follows it to ``ref`` in the same transaction.
        Refused -- with nothing written -- when another lead binding of
        the cell is active or residual, the workspace is fenced, or
        another active binding holds the surface
        (:class:`CmuxSurfaceHeld`). A binding already active at ``ref``
        is returned unchanged (replay)."""

        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM cmux_surface_bindings WHERE binding_id = ?",
                (binding_id,),
            ).fetchone()
            if row is None:
                raise KeyError(binding_id)
            current = _row_to_binding(row)
            if current.role != "lead" or not current.session_id:
                raise CmuxBindingConflict(
                    "only a lead binding with a session can be relinked"
                )
            if current.state == "active":
                if _same_surface(current.ref, ref):
                    return current
                raise CmuxBindingConflict(
                    "the binding is already active at another surface"
                )
            if current.state not in ("stale", "lost"):
                raise CmuxBindingConflict(
                    f"a {current.state} binding cannot be relinked"
                )
            if not _cell_names_seat(connection, current):
                raise CmuxBindingConflict(
                    f"cell {current.cell_id!r} no longer names session "
                    f"{current.session_id!r} on profile {current.profile_alias!r}"
                )
            other = connection.execute(
                "SELECT binding_id, session_id, state FROM cmux_surface_bindings "
                "WHERE role = 'lead' AND cell_id = ? AND binding_id != ? "
                "AND state IN ('active', 'residual') LIMIT 1",
                (current.cell_id, current.binding_id),
            ).fetchone()
            if other is not None:
                raise CmuxBindingConflict(
                    f"cell {current.cell_id!r} already has a {other['state']} "
                    f"lead binding (session {other['session_id']!r})"
                )
            classic = connection.execute(
                "SELECT 1 FROM cmux_classic_seats "
                "WHERE binding_id = ? AND session_id = ?",
                (current.binding_id, current.session_id),
            ).fetchone()
            if classic is None:
                raise CmuxBindingConflict(
                    "the binding has no classic-seat evidence for its session"
                )
            registration = newest_seat_registration(
                connection,
                cell_id=str(current.cell_id),
                session_id=str(current.session_id),
            )
            if not registration_proves_seat(
                registration, current, seat_pid=seat_pid, seat_started=seat_started
            ):
                raise CmuxBindingConflict(
                    "no prior registration of this seat's generation names "
                    f"seat pid {seat_pid}"
                )
            _refuse_fenced_workspace(connection, ref.workspace_uuid)
            holder = connection.execute(
                "SELECT role, lane_role, cell_id, session_id "
                "FROM cmux_surface_bindings WHERE state = 'active' "
                "AND binding_id != ? AND lower(surface_uuid) = lower(?) LIMIT 1",
                (current.binding_id, ref.surface_uuid),
            ).fetchone()
            if holder is not None:
                raise CmuxSurfaceHeld(
                    f"surface {ref.surface_uuid} is held by the active "
                    f"{holder['role']} binding of cell {holder['cell_id']!r} "
                    f"(session {holder['session_id']!r})",
                    dict(holder),
                )
            updated = connection.execute(
                "UPDATE cmux_surface_bindings SET workspace_uuid = ?, "
                "surface_uuid = ?, state = 'active', updated_at = ? "
                "WHERE binding_id = ? AND state = ?",
                (
                    ref.workspace_uuid,
                    ref.surface_uuid,
                    stamp,
                    current.binding_id,
                    current.state,
                ),
            )
            if updated.rowcount != 1:
                raise CmuxBindingConflict(
                    "the binding changed state before it could be relinked"
                )
            self._carry_anchor_in(connection, current, ref)
            payload = _identity_payload(
                role=current.role,
                project_key=current.project_key,
                cell_id=current.cell_id,
                session_id=current.session_id,
                profile_alias=current.profile_alias,
                ref=ref,
                generation=current.generation,
                lane_role=current.lane_role,
            )
            payload["reason"] = reason
            payload["previous_state"] = current.state
            payload["previous_workspace_uuid"] = current.workspace_uuid
            payload["previous_surface_uuid"] = current.surface_uuid
            payload["seat_pid"] = int(seat_pid)
            payload["registration_id"] = str(registration["registration_id"])
            self._events.append(
                connection,
                EventInput(
                    event_type=RELINKED_EVENT,
                    aggregate_type="cmux_binding",
                    aggregate_id=current.binding_id,
                    payload=payload,
                    occurred_at=stamp,
                ),
            )
        return self.get(binding_id)

    def _carry_anchor_in(
        self,
        connection: sqlite3.Connection,
        binding: CmuxBinding,
        ref: CmuxSurfaceRef,
    ) -> None:
        """Carry the seat's active trust anchor onto ``ref`` inside the
        caller's transaction (INFRA-577; the ``restore_lead`` re-mint,
        Sol finding 1). Only the cell's active anchor of exactly this
        session and profile moves, and only when its surface or workspace
        differs; ``ChannelTrustAnchors._rebind_in`` re-measures every
        content fact, and any refusal rolls the caller's write back with
        it. A seat with no such anchor has nothing to carry."""

        row = connection.execute(
            "SELECT anchor_id FROM channel_trust_anchors WHERE state = 'active' "
            "AND cell_id = ? AND session_id = ? AND profile_alias = ?",
            (binding.cell_id, binding.session_id, binding.profile_alias),
        ).fetchone()
        if row is None:
            return
        anchors = ChannelTrustAnchors(self._database, events=self._events)
        anchor = anchors.get(str(row["anchor_id"]))
        if _same_surface(
            CmuxSurfaceRef(
                workspace_uuid=str(anchor.workspace_uuid),
                surface_uuid=str(anchor.surface_uuid),
            ),
            ref,
        ):
            return
        _rebind_anchor_in(
            anchors, connection, anchor, cell_id=str(binding.cell_id), ref=ref
        )

    def note_surface_unattributed(
        self, binding_id: str, *, reason: str, detail: str
    ) -> None:
        """Journal that this ACTIVE binding's live seat is on a surface
        the binding does not name (:data:`UNATTRIBUTED_EVENT`); ``board``
        fences it until a :data:`SURFACE_CLEARING_EVENTS` event."""

        current = self.get(binding_id)
        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type=UNATTRIBUTED_EVENT,
                    aggregate_type="cmux_binding",
                    aggregate_id=current.binding_id,
                    payload={
                        "project_key": current.project_key,
                        "cell_id": current.cell_id,
                        "session_id": current.session_id,
                        "lane_role": current.lane_role,
                        "generation": current.generation,
                        "reason": reason,
                        "detail": detail[:400],
                    },
                    occurred_at=self._now().isoformat(),
                ),
            )

    def note_surface_attributed(self, binding_id: str, *, reason: str) -> None:
        """Settle an outstanding :data:`UNATTRIBUTED_EVENT`: the binding's
        own surface was seen holding the seat again. A no-op when none
        is outstanding."""

        flagged = {
            str(row["binding_id"])
            for row in unattributed_live_bindings(self._database)
        }
        if binding_id not in flagged:
            return
        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type="cmux_binding.surface_attributed",
                    aggregate_type="cmux_binding",
                    aggregate_id=binding_id,
                    payload={"reason": reason},
                    occurred_at=self._now().isoformat(),
                ),
            )

    def activate_residual(
        self,
        binding_id: str,
        *,
        replacing: str | None = None,
        reason: str | None = None,
    ) -> CmuxBinding:
        """Atomically commit a write-ahead residual as the active seat.

        The replaced predecessor (when given) retires in the same
        transaction as the promotion, so an interruption can never leave
        a terminal old generation without a durable successor, and the
        pending row itself was already recoverable ownership evidence.
        """

        pending = self.get(binding_id)
        if pending.state != "residual":
            raise CmuxBindingConflict("only a residual binding can be activated")
        predecessor = None if replacing is None else self.get(replacing)
        if predecessor is not None and predecessor.state != "active":
            raise CmuxBindingConflict(
                f"a {predecessor.state} binding cannot be replaced"
            )
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            if predecessor is not None:
                self._write_transition(
                    connection,
                    predecessor,
                    "stale",
                    event="replaced",
                    reason=reason or "replaced",
                    stamp=stamp,
                )
            self._write_transition(
                connection,
                pending,
                "active",
                event="bound",
                reason=None,
                stamp=stamp,
            )
        return self.get(binding_id)

    def mark_closed(self, binding_id: str, *, reason: str) -> CmuxBinding:
        """Record the seat's explicit terminal closure."""

        return self._transition(
            self.get(binding_id), "closed", event="closed", reason=reason
        )

    def close_within(
        self,
        connection: Any,
        binding: CmuxBinding,
        *,
        reason: str,
        stamp: str,
    ) -> None:
        """Close ``binding`` inside a transaction the caller already owns.

        INFRA-271: ``mark_closed`` opens its own ``self._database.transaction()``,
        which cannot nest inside another (``Database.transaction()`` uses
        ``BEGIN IMMEDIATE``). A caller that must close a binding as one
        atomic unit with other durable writes -- e.g.
        :class:`CmuxDeadLeadSweep`'s single cell-retirement transaction --
        uses this connection-scoped primitive instead of reaching into
        the private :meth:`_write_transition`.
        """

        self._write_transition(
            connection, binding, "closed", event="closed", reason=reason, stamp=stamp
        )

    def mark_lost(self, binding_id: str, *, reason: str) -> CmuxBinding:
        """Record that the seat's exact surface no longer exists."""

        return self._transition(
            self.get(binding_id), "lost", event="lost", reason=reason
        )

    def mark_residual(self, binding_id: str, *, reason: str) -> CmuxBinding:
        """Hold a seat whose workspace close was never confirmed.

        The binding leaves the active set but keeps its exact workspace
        identity as ownership evidence: reconciliation retries the close
        and hibernation stays blocked until the residue is resolved.
        """

        return self._transition(
            self.get(binding_id), "residual", event="residual", reason=reason
        )

    def record_residual_reclaim_attempt(
        self, binding_id: str, *, reason: str
    ) -> CmuxBinding:
        """Journal one more failed reclaim attempt against a binding
        that is ALREADY residual, with no state transition.

        INFRA-233: :meth:`mark_residual` goes through :meth:`_transition`,
        whose same-state short-circuit (``if binding.state == state:
        return binding``) makes a repeat call to the SAME target state a
        correct no-op for every other caller -- but it means
        ``mark_residual`` can never record a fresh classification for a
        binding that is already residual, which is exactly what
        :class:`CmuxResidualSweep` needs on every failed retry: a durable,
        incrementing receipt that tells a transient miss from a stuck
        one, without ever leaving the 'residual' state (there is nowhere
        else for it to go until cmux confirms the close).
        """

        binding = self.get(binding_id)
        if binding.state != "residual":
            raise CmuxBindingConflict(
                f"a {binding.state} binding cannot record a residual "
                "reclaim attempt"
            )
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            connection.execute(
                "UPDATE cmux_surface_bindings SET updated_at = ? "
                "WHERE binding_id = ?",
                (stamp, binding_id),
            )
            payload = _identity_payload(
                role=binding.role,
                project_key=binding.project_key,
                cell_id=binding.cell_id,
                session_id=binding.session_id,
                profile_alias=binding.profile_alias,
                ref=binding.ref,
                generation=binding.generation,
                lane_role=binding.lane_role,
            )
            payload["reason"] = reason
            self._events.append(
                connection,
                EventInput(
                    event_type="cmux_binding.residual",
                    aggregate_type="cmux_binding",
                    aggregate_id=binding_id,
                    payload=payload,
                ),
            )
        return self.get(binding_id)

    def record_residual(
        self,
        *,
        project_key: str,
        cell_id: str,
        session_id: str,
        profile_alias: str,
        ref: CmuxSurfaceRef,
        reason: str,
        lane_role: str = "development",
    ) -> CmuxBinding:
        """Persist ownership of a created workspace that never activated.

        Compensating a failed activation may itself fail; this records the
        exact live workspace as a residual binding so startup
        reconciliation can close it instead of leaking an untracked seat.
        """

        return self._insert(
            role="lead",
            project_key=project_key,
            cell_id=cell_id,
            session_id=session_id,
            profile_alias=profile_alias,
            ref=ref,
            generation=self._next_generation(cell_id=cell_id),
            state="residual",
            event="residual",
            reason=reason,
            lane_role=lane_role,
        )

    def record_intent(
        self,
        *,
        project_key: str,
        cell_id: str,
        session_id: str,
        profile_alias: str,
        lane_role: str = "development",
    ) -> CmuxActivationIntent:
        """Commit the activation's durable identity before any external
        create, so no later interruption can orphan the workspace.

        INFRA-219 R5 (Sol correction 110ed759): ``lane_role`` travels
        with the intent so the residual/active binding it eventually
        produces (:meth:`bind_intent`) carries the SAME lane identity —
        never silently defaulting a harness activation's successor
        binding back to development.
        """

        intent_id = self._ids()
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            connection.execute(
                "INSERT INTO cmux_activation_intents("
                "intent_id, project_key, cell_id, session_id, "
                "profile_alias, lane_role, state, binding_id, "
                "created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, 'pending', NULL, ?, ?)",
                (
                    intent_id,
                    project_key,
                    cell_id,
                    session_id,
                    profile_alias,
                    lane_role,
                    stamp,
                    stamp,
                ),
            )
            self._events.append(
                connection,
                EventInput(
                    event_type="cmux_intent.recorded",
                    aggregate_type="cmux_intent",
                    aggregate_id=intent_id,
                    payload={
                        "project_key": project_key,
                        "cell_id": cell_id,
                        "session_id": session_id,
                        "profile_alias": profile_alias,
                        "lane_role": lane_role,
                    },
                ),
            )
        return self.get_intent(intent_id)

    def bind_intent(self, intent_id: str, *, ref: CmuxSurfaceRef) -> CmuxBinding:
        """Atomically bind the returned workspace identities to their
        write-ahead intent as a residual (not yet active) seat.

        The binding insert and the intent's pending → bound transition
        commit in one transaction: from this point the binding lifecycle
        owns the workspace and the intent can never resolve again.
        """

        intent = self._pending_intent(intent_id, action="bind a workspace")
        binding_id = self._ids()
        stamp = self._now().isoformat()
        generation = self._next_generation(cell_id=intent.cell_id)
        with self._database.transaction() as connection:
            self._write_insert(
                connection,
                binding_id,
                role="lead",
                project_key=intent.project_key,
                cell_id=intent.cell_id,
                session_id=intent.session_id,
                profile_alias=intent.profile_alias,
                ref=ref,
                generation=generation,
                state="residual",
                event="residual",
                reason="activation_pending",
                stamp=stamp,
                lane_role=intent.lane_role,
            )
            self._write_intent_transition(
                connection,
                intent,
                "bound",
                event="bound",
                binding_id=binding_id,
                stamp=stamp,
                extra={"workspace_uuid": ref.workspace_uuid},
            )
        return self.get(binding_id)

    def abort_intent(self, intent_id: str, *, reason: str) -> CmuxActivationIntent:
        """Record that no workspace ever carried this intent's identity."""

        intent = self._pending_intent(intent_id, action="be aborted")
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            self._write_intent_transition(
                connection,
                intent,
                "aborted",
                event="aborted",
                binding_id=None,
                stamp=stamp,
                extra={"reason": reason},
            )
        return self.get_intent(intent_id)

    def reclaim_intent(
        self,
        intent_id: str,
        *,
        workspace_uuids: tuple[str, ...],
        reason: str,
    ) -> CmuxActivationIntent:
        """Record that the intent's unbound workspace was closed by exact
        identity after cmux confirmed the close."""

        intent = self._pending_intent(intent_id, action="be reclaimed")
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            self._write_intent_transition(
                connection,
                intent,
                "reclaimed",
                event="reclaimed",
                binding_id=None,
                stamp=stamp,
                extra={
                    "workspace_uuids": list(workspace_uuids),
                    "reason": reason,
                },
            )
        return self.get_intent(intent_id)

    def pending_intents(self) -> tuple[CmuxActivationIntent, ...]:
        rows = self._database.execute(
            "SELECT * FROM cmux_activation_intents "
            "WHERE state = 'pending' ORDER BY created_at ASC, rowid ASC"
        ).fetchall()
        return tuple(_row_to_intent(row) for row in rows)

    def pending_intents_for_cell(
        self, cell_id: str
    ) -> tuple[CmuxActivationIntent, ...]:
        rows = self._database.execute(
            "SELECT * FROM cmux_activation_intents "
            "WHERE state = 'pending' AND cell_id = ? "
            "ORDER BY created_at ASC, rowid ASC",
            (cell_id,),
        ).fetchall()
        return tuple(_row_to_intent(row) for row in rows)

    def get_intent(self, intent_id: str) -> CmuxActivationIntent:
        row = self._database.execute(
            "SELECT * FROM cmux_activation_intents WHERE intent_id = ?",
            (intent_id,),
        ).fetchone()
        if row is None:
            raise KeyError(intent_id)
        return _row_to_intent(row)

    def _pending_intent(self, intent_id: str, *, action: str) -> CmuxActivationIntent:
        intent = self.get_intent(intent_id)
        if intent.state != "pending":
            raise CmuxBindingConflict(
                f"a {intent.state} activation intent cannot {action}"
            )
        return intent

    def _write_intent_transition(
        self,
        connection: Any,
        intent: CmuxActivationIntent,
        state: str,
        *,
        event: str,
        binding_id: str | None,
        stamp: str,
        extra: Mapping[str, Any],
    ) -> None:
        connection.execute(
            "UPDATE cmux_activation_intents "
            "SET state = ?, binding_id = ?, updated_at = ? "
            "WHERE intent_id = ? AND state = 'pending'",
            (state, binding_id, stamp, intent.intent_id),
        )
        payload: dict[str, Any] = {
            "project_key": intent.project_key,
            "cell_id": intent.cell_id,
            "session_id": intent.session_id,
            "profile_alias": intent.profile_alias,
        }
        if binding_id is not None:
            payload["binding_id"] = binding_id
        payload.update(extra)
        self._events.append(
            connection,
            EventInput(
                event_type=f"cmux_intent.{event}",
                aggregate_type="cmux_intent",
                aggregate_id=intent.intent_id,
                payload=payload,
            ),
        )

    def record_classic(self, binding_id: str, session_id: str) -> None:
        """Durably record that this seat runs the classic TUI in-pane.

        The lead-intake transport refuses any surface without this
        evidence, so envelopes can never be typed into a pane that is
        not the classic interactive lead.
        """

        with self._database.transaction() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO cmux_classic_seats("
                "binding_id, session_id, recorded_at) VALUES (?, ?, ?)",
                (binding_id, session_id, self._now().isoformat()),
            )

    def newest_registration(self, binding: CmuxBinding) -> Any:
        """This binding's cell/session's newest channel registration, or
        ``None`` (:func:`newest_seat_registration`)."""

        if binding.cell_id is None or binding.session_id is None:
            return None
        return newest_seat_registration(
            self._database,
            cell_id=str(binding.cell_id),
            session_id=str(binding.session_id),
        )

    def is_classic(self, binding_id: str, session_id: str) -> bool:
        row = self._database.execute(
            "SELECT 1 FROM cmux_classic_seats WHERE binding_id = ? AND session_id = ?",
            (binding_id, session_id),
        ).fetchone()
        return row is not None

    def active(self) -> tuple[CmuxBinding, ...]:
        rows = self._database.execute(
            "SELECT * FROM cmux_surface_bindings WHERE state = 'active' "
            "ORDER BY created_at ASC, rowid ASC"
        ).fetchall()
        return tuple(_row_to_binding(row) for row in rows)

    def residual(self) -> tuple[CmuxBinding, ...]:
        """Residue to reclaim: every residual row except a staged
        visible-takeover seat (INFRA-302)."""

        rows = self._database.execute(
            "SELECT b.* FROM cmux_surface_bindings b WHERE b.state = 'residual' "
            f"AND NOT ({STAGED_REPLACEMENT_SQL}) "
            "ORDER BY b.created_at ASC, b.rowid ASC",
            (self._now().isoformat(),),
        ).fetchall()
        from hermes_orchestrator.handoff_recovery import pending_replacement

        return tuple(binding for row in rows
                     if not pending_replacement(self._database,
                                                binding := _row_to_binding(row)))

    def residual_for_cell(self, cell_id: str) -> tuple[CmuxBinding, ...]:
        rows = self._database.execute(
            "SELECT b.* FROM cmux_surface_bindings b "
            "WHERE b.state = 'residual' AND b.cell_id = ? "
            f"AND NOT ({STAGED_REPLACEMENT_SQL}) "
            "ORDER BY b.created_at ASC, b.rowid ASC",
            (cell_id, self._now().isoformat()),
        ).fetchall()
        from hermes_orchestrator.handoff_recovery import pending_replacement

        return tuple(binding for row in rows
                     if not pending_replacement(self._database,
                                                binding := _row_to_binding(row)))

    def takeover_residual_for_cell(self, cell_id: str) -> tuple[CmuxBinding, ...]:
        """The genuinely takeover-retired lead binding(s) for this cell:
        residual rows whose ``cmux_binding`` event history CONTAINS the
        ``"takeover_close_pending"`` transition ``swap_within`` writes
        the instant a visible takeover commits (INFRA-302).

        INFRA-281 review correction eebec598 packet 2: matching only the
        LATEST reason lost the row as soon as anything journaled after
        that transition -- a failed :class:`CmuxResidualSweep` tick's
        ``retired_surface_close_failed:<n>`` receipt, or a staged-draft
        hold -- so ``LeadRotation._resolve_incumbent_close`` quietly
        stopped retrying a still-open retired incumbent. A binding
        stays matched for exactly as long as it stays 'residual',
        whatever has been appended since.

        This is narrower than :meth:`residual_for_cell`, which also
        matches an ordinary ``ensure()`` write-ahead residual (reason
        ``"activation_pending"``, written by ``bind_intent`` before a
        seat promotes) for a seat still mid-launch -- a row that never
        carries the takeover transition, is not a retired incumbent,
        and must never be touched by a caller resolving a takeover's
        own close-out (INFRA-281 pre-submit critique)."""

        rows = self._database.execute(
            "SELECT b.* FROM cmux_surface_bindings b "
            "WHERE b.state = 'residual' AND b.role = 'lead' AND b.cell_id = ? "
            f"AND {_TAKEOVER_HISTORY_PREDICATE} "
            "ORDER BY b.created_at ASC, b.rowid ASC",
            (cell_id,),
        ).fetchall()
        return tuple(_row_to_binding(row) for row in rows)

    def is_takeover_retired(self, binding_id: str) -> bool:
        """Whether ``binding_id``'s event history contains the
        ``"takeover_close_pending"`` transition -- the exact predicate
        :meth:`takeover_residual_for_cell` matches on.

        INFRA-281 correction eebec598 follow-up: :class:`CmuxResidualSweep`
        applies the takeover draft hold ONLY to such bindings; every
        other retired residual lead keeps its pre-INFRA-281 close."""

        return bool(
            self._database.scalar(
                "SELECT 1 FROM cmux_surface_bindings b "
                f"WHERE b.binding_id = ? AND {_TAKEOVER_HISTORY_PREDICATE}",
                (binding_id,),
            )
        )

    def latest_reason(self, binding_id: str) -> str | None:
        """The reason on ``binding_id``'s most recent ``cmux_binding``
        event -- read the same way :meth:`retired_surfaces` reads it."""

        value = self._database.scalar(
            "SELECT json_extract(payload_json, '$.reason') FROM events "
            "WHERE aggregate_type = 'cmux_binding' AND aggregate_id = ? "
            "ORDER BY sequence DESC LIMIT 1",
            (binding_id,),
        )
        return None if value is None else str(value)

    def retired_surfaces(self) -> tuple[RetiredSurface, ...]:
        """Residual and stale lead bindings, classified for status.

        Reads durable rows only -- never opens cmux. See
        :class:`RetiredSurface` for exactly what each state means and
        why 'stale' is reported but never swept.
        """

        rows = self._database.execute(
            "SELECT b.binding_id AS binding_id, b.cell_id AS cell_id, "
            "b.project_key AS project_key, "
            "b.workspace_uuid AS workspace_uuid, b.state AS state, "
            "b.updated_at AS updated_at, "
            "(SELECT json_extract(e.payload_json, '$.reason') FROM events e "
            " WHERE e.aggregate_type = 'cmux_binding' "
            " AND e.aggregate_id = b.binding_id "
            " ORDER BY e.sequence DESC LIMIT 1) AS reason "
            "FROM cmux_surface_bindings b "
            "WHERE b.role = 'lead' AND b.state IN ('residual', 'stale') "
            "ORDER BY b.updated_at ASC, b.rowid ASC"
        ).fetchall()
        return tuple(
            RetiredSurface(
                binding_id=str(row["binding_id"]),
                cell_id=(None if row["cell_id"] is None else str(row["cell_id"])),
                project_key=(
                    None if row["project_key"] is None else str(row["project_key"])
                ),
                workspace_uuid=str(row["workspace_uuid"]),
                state=str(row["state"]),
                reason=(None if row["reason"] is None else str(row["reason"])),
                updated_at=str(row["updated_at"]),
            )
            for row in rows
        )

    def active_orchestrator(self) -> CmuxBinding | None:
        row = self._database.execute(
            "SELECT * FROM cmux_surface_bindings "
            "WHERE role = 'orchestrator' AND state = 'active'"
        ).fetchone()
        return None if row is None else _row_to_binding(row)

    def active_lead(self, cell_id: str) -> CmuxBinding | None:
        row = self._database.execute(
            "SELECT * FROM cmux_surface_bindings "
            "WHERE role = 'lead' AND cell_id = ? AND state = 'active'",
            (cell_id,),
        ).fetchone()
        return None if row is None else _row_to_binding(row)

    def lead_rows_for_session(
        self, cell_id: str, session_id: str
    ) -> tuple[CmuxBinding, ...]:
        """Every still-open (``active`` or ``residual``) lead row for
        EXACTLY ``cell_id`` + ``session_id``, with no staged-permit
        filter (INFRA-579 S6: an abandoned replacement's seat must stay
        findable after its permit is revoked)."""

        rows = self._database.execute(
            "SELECT * FROM cmux_surface_bindings WHERE role = 'lead' "
            "AND cell_id = ? AND session_id = ? "
            "AND state IN ('active', 'residual') "
            "ORDER BY created_at ASC, rowid ASC",
            (cell_id, session_id),
        ).fetchall()
        return tuple(_row_to_binding(row) for row in rows)

    def lead_seat_for(self, cell_id: str, session_id: str) -> CmuxBinding | None:
        """Exactly ``session_id``'s seat at ``cell_id`` (see
        :func:`lead_seat_row`); ``None`` for any other session."""

        row = lead_seat_row(
            self._database, cell_id, session_id, now=self._now().isoformat()
        )
        return None if row is None else _row_to_binding(row)

    def swap_within(
        self,
        connection: Any,
        *,
        staged: CmuxBinding,
        incumbent: CmuxBinding,
        stamp: str,
    ) -> None:
        """Promote a staged visible-takeover seat and retire the incumbent
        inside the caller's transaction (INFRA-302). The incumbent leaves
        'active' as residual -- its workspace is closed only after the
        caller commits, and an unconfirmed close leaves it to the residual
        sweep -- and the staged residual becomes the cell's one active lead.
        Either row not being exactly what it must be refuses the whole
        transaction."""

        if (
            staged.role != "lead"
            or incumbent.role != "lead"
            or staged.cell_id != incumbent.cell_id
            or staged.lane_role != incumbent.lane_role
        ):
            raise CmuxBindingConflict(
                "a staged seat may only take over the active seat of its own cell"
            )
        for binding, state, event, reason in (
            (incumbent, "residual", "residual", "takeover_close_pending"),
            (staged, "active", "bound", "takeover"),
        ):
            if binding.state not in _TRANSITION_SOURCES[state]:
                raise CmuxBindingConflict(
                    f"a {binding.state} binding cannot become {state}"
                )
            self._write_transition(
                connection, binding, state, event=event, reason=reason, stamp=stamp
            )
            if connection.execute(
                "SELECT 1 FROM cmux_surface_bindings "
                "WHERE binding_id = ? AND state = ?",
                (binding.binding_id, state),
            ).fetchone() is None:
                raise CmuxBindingConflict(
                    f"binding {binding.binding_id} was no longer {binding.state}"
                )

    def restorable_relaunched_leads(self) -> tuple[tuple[CmuxBinding, str], ...]:
        """Stale lead bindings with no active sibling whose fully-proven
        active anchor still names exactly their session and surface: the
        reboot-relaunched seat a failed recovery retired (INFRA-198)."""

        rows = self._database.execute(
            "SELECT b.*, a.anchor_id AS selected_anchor_id "
            "FROM cmux_surface_bindings b "
            "JOIN channel_trust_anchors a ON a.cell_id = b.cell_id "
            "AND a.state = 'active' AND a.prompt_pattern IS NOT NULL "
            "AND a.session_id = b.session_id "
            "AND a.surface_uuid = b.surface_uuid "
            # Sol finding 2: a stale anchored session and its live
            # process can outlive the cell that named them, so the
            # current cell must still name exactly this seat.
            "JOIN project_cells c ON c.cell_id = b.cell_id "
            "AND c.state = 'active' "
            "AND c.session_id = b.session_id "
            "AND c.profile_alias = b.profile_alias "
            "AND c.lane_role = b.lane_role "
            "WHERE b.role = 'lead' AND b.state IN ('active', 'stale') "
            "AND NOT EXISTS (SELECT 1 FROM cmux_surface_bindings "
            "WHERE role = 'lead' AND state = 'active' "
            "AND cell_id = b.cell_id AND binding_id != b.binding_id)"
        ).fetchall()
        return tuple(
            (_row_to_binding(row), str(row["selected_anchor_id"])) for row in rows
        )

    def recoverable_failed_leads(
        self, project_key: str, lane_role: str = "development"
    ) -> tuple[CmuxBinding, ...]:
        """Return exact surviving-seat candidates retired by the old sweep.

        This is deliberately narrower than generic terminal-state revival.
        The failed cell, closed classic cmux binding, and the cell's one
        still-active worker binding must name the same session, profile,
        and surface; the binding must be the cell's NEWEST lead surface
        generation (the generation its channel registers at); and the
        close must be the dead-worker sweep's own action. Process and
        live-surface checks remain the caller's responsibility.

        INFRA-491: ``worker_bindings.generation`` and
        ``cmux_surface_bindings.generation`` are separate counters -- a
        surface rotation (or a lost seat) advances the surface counter
        alone -- so they are never compared. The worker side is exact
        by the one-active-binding-per-cell index; the surface side is
        exact by being the cell's newest lead generation.
        """

        rows = self._database.execute(
            "SELECT b.* FROM cmux_surface_bindings b "
            "JOIN project_cells c ON c.cell_id = b.cell_id "
            "AND c.project_key = b.project_key "
            "AND c.session_id = b.session_id "
            "AND c.profile_alias = b.profile_alias "
            "AND c.lane_role = b.lane_role "
            "JOIN worker_bindings wb ON wb.cell_id = b.cell_id "
            "AND wb.state = 'active' "
            "AND wb.session_id = b.session_id "
            "AND wb.profile_alias = b.profile_alias "
            "AND (wb.cmux_surface_uuid IS NULL "
            "OR wb.cmux_surface_uuid = b.surface_uuid) "
            "JOIN cmux_classic_seats cs ON cs.binding_id = b.binding_id "
            "AND cs.session_id = b.session_id "
            "WHERE b.role = 'lead' AND b.state = 'closed' "
            "AND b.project_key = ? AND b.lane_role = ? "
            "AND c.state = 'failed' "
            "AND b.generation = (SELECT MAX(newest.generation) "
            "FROM cmux_surface_bindings newest "
            "WHERE newest.role = 'lead' AND newest.cell_id = b.cell_id) "
            "AND EXISTS (SELECT 1 FROM events e "
            "WHERE e.aggregate_type = 'cmux_binding' "
            "AND e.aggregate_id = b.binding_id "
            "AND e.event_type = 'cmux_binding.closed' "
            "AND json_extract(e.payload_json, '$.reason') = ?) "
            "AND NOT EXISTS (SELECT 1 FROM project_cells live "
            "WHERE live.project_key = b.project_key "
            "AND live.lane_role = b.lane_role "
            "AND live.state IN ('starting', 'active', 'handoff_required', 'paused')) "
            "AND NOT EXISTS (SELECT 1 FROM cmux_surface_bindings live_binding "
            "WHERE live_binding.role = 'lead' "
            "AND live_binding.cell_id = b.cell_id "
            "AND live_binding.state = 'active') "
            "ORDER BY b.updated_at DESC, b.rowid DESC",
            (project_key, lane_role, _DEAD_LEAD_BINDING_REASON),
        ).fetchall()
        return tuple(_row_to_binding(row) for row in rows)

    def adopt_failed_lead(
        self,
        binding_id: str,
        *,
        ref: CmuxSurfaceRef,
        reason: str,
    ) -> CmuxBinding:
        """Atomically re-adopt one exact surviving failed lead seat.

        The caller has proved that the recorded worker process and surface
        still live. This method rechecks every durable identity under the
        write lock, restores the cell and profile lease, and keeps the same
        generation so the running sidecar remains valid.
        """

        if not reason.strip():
            raise ValueError("lead adoption reason is required")
        current = self.get(binding_id)
        if current not in self.recoverable_failed_leads(
            str(current.project_key), current.lane_role
        ):
            raise CmuxBindingConflict("this failed lead is not recoverable")
        if ref.surface_uuid != current.surface_uuid:
            raise CmuxBindingConflict("a recovered seat must keep its surface")
        assert current.cell_id is not None
        assert current.project_key is not None
        assert current.session_id is not None
        assert current.profile_alias is not None
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            cell = connection.execute(
                "SELECT created_at FROM project_cells WHERE cell_id = ? "
                "AND project_key = ? AND lane_role = ? AND state = 'failed' "
                "AND session_id = ? AND profile_alias = ?",
                (
                    current.cell_id,
                    current.project_key,
                    current.lane_role,
                    current.session_id,
                    current.profile_alias,
                ),
            ).fetchone()
            # INFRA-491: the worker counter is not the surface counter;
            # the cell's one active worker binding must name this seat.
            worker = connection.execute(
                "SELECT 1 FROM worker_bindings WHERE cell_id = ? "
                "AND session_id = ? AND profile_alias = ? "
                "AND state = 'active' AND (cmux_surface_uuid IS NULL "
                "OR cmux_surface_uuid = ?)",
                (
                    current.cell_id,
                    current.session_id,
                    current.profile_alias,
                    current.surface_uuid,
                ),
            ).fetchone()
            newest = connection.execute(
                "SELECT MAX(generation) AS generation "
                "FROM cmux_surface_bindings "
                "WHERE role = 'lead' AND cell_id = ?",
                (current.cell_id,),
            ).fetchone()
            classic = connection.execute(
                "SELECT 1 FROM cmux_classic_seats WHERE binding_id = ? "
                "AND session_id = ?",
                (current.binding_id, current.session_id),
            ).fetchone()
            conflicts = connection.execute(
                "SELECT 1 FROM project_cells WHERE project_key = ? "
                "AND lane_role = ? AND state IN "
                "('starting', 'active', 'handoff_required', 'paused')",
                (current.project_key, current.lane_role),
            ).fetchone()
            profile = connection.execute(
                "SELECT project_key, lane_role FROM profile_leases "
                "WHERE profile_alias = ?",
                (current.profile_alias,),
            ).fetchone()
            if (
                cell is None
                or worker is None
                or classic is None
                or conflicts
                or newest is None
                or newest["generation"] != current.generation
            ):
                raise CmuxBindingConflict("this failed lead no longer names one seat")
            if profile is not None and (
                str(profile["project_key"]) != current.project_key
                or str(profile["lane_role"]) != current.lane_role
            ):
                raise CmuxBindingConflict("the lead profile is leased elsewhere")
            lane_profile = connection.execute(
                "SELECT profile_alias FROM profile_leases WHERE project_key = ? "
                "AND lane_role = ?",
                (current.project_key, current.lane_role),
            ).fetchone()
            if lane_profile is not None and str(lane_profile["profile_alias"]) != (
                current.profile_alias
            ):
                raise CmuxBindingConflict("the project lane is leased elsewhere")
            updated_cell = connection.execute(
                "UPDATE project_cells SET state = 'active', updated_at = ? "
                "WHERE cell_id = ? AND state = 'failed'",
                (stamp, current.cell_id),
            )
            _refuse_fenced_workspace(connection, ref.workspace_uuid)
            updated_binding = connection.execute(
                "UPDATE cmux_surface_bindings SET state = 'active', "
                "workspace_uuid = ?, updated_at = ? "
                "WHERE binding_id = ? AND state = 'closed'",
                (ref.workspace_uuid, stamp, current.binding_id),
            )
            if updated_cell.rowcount != 1 or updated_binding.rowcount != 1:
                raise CmuxBindingConflict("lead adoption lost a concurrent transition")
            if profile is None:
                connection.execute(
                    "INSERT INTO profile_leases("
                    "profile_alias, project_key, lane_role, state, acquired_at) "
                    "VALUES (?, ?, ?, 'active', ?)",
                    (
                        current.profile_alias,
                        current.project_key,
                        current.lane_role,
                        str(cell["created_at"]),
                    ),
                )
            payload = _identity_payload(
                role=current.role,
                project_key=current.project_key,
                cell_id=current.cell_id,
                session_id=current.session_id,
                profile_alias=current.profile_alias,
                ref=ref,
                generation=current.generation,
                lane_role=current.lane_role,
            )
            payload["reason"] = reason
            self._events.append(
                connection,
                EventInput(
                    event_type="cmux_binding.readopted",
                    aggregate_type="cmux_binding",
                    aggregate_id=current.binding_id,
                    payload=payload,
                ),
            )
            self._events.append(
                connection,
                EventInput(
                    event_type="project_cell.readopted",
                    aggregate_type="project_cell",
                    aggregate_id=current.cell_id,
                    payload={
                        "project_key": current.project_key,
                        "session_id": current.session_id,
                        "profile_alias": current.profile_alias,
                        "lane_role": current.lane_role,
                        "binding_id": current.binding_id,
                    },
                ),
            )
        return self.get(binding_id)

    def restore_lead(
        self,
        binding_id: str,
        *,
        ref: CmuxSurfaceRef,
        reason: str,
        anchor_id: str,
    ) -> CmuxBinding:
        """Flip one stale lead binding back to active at ``ref`` while
        its cell has no active lead; the caller proved the seat alive.
        A reboot re-mints only the WORKSPACE uuid around the surviving
        surface, so workspace drift is absorbed and the same generation
        keeps the running sidecar's capability valid; surface drift
        refuses."""

        current = self.get(binding_id)
        if current.role != "lead" or current.state not in ("stale", "active"):
            raise CmuxBindingConflict(f"a {current.state} binding cannot be restored")
        active = self.active_lead(str(current.cell_id))
        if current.cell_id is None or (active and active.binding_id != binding_id):
            raise CmuxBindingConflict("an active binding already owns this cell")
        if ref.surface_uuid != current.surface_uuid:
            raise CmuxBindingConflict("a restored seat must keep its surface")
        cell_id = str(current.cell_id)
        identity = (
            cell_id,
            current.session_id,
            current.profile_alias,
            current.lane_role,
        )
        cell_names_seat = (
            "SELECT 1 FROM project_cells WHERE cell_id = ? "
            "AND state = 'active' AND session_id = ? "
            "AND profile_alias = ? AND lane_role = ?"
        )
        # Sol finding 2: this cell must still name exactly this seat.
        if self._database.execute(cell_names_seat, identity).fetchone() is None:
            raise CmuxBindingConflict("this cell no longer names this seat")
        # Sol finding 1: the reboot re-mints the workspace, so the
        # anchor must be carried onto the workspace this binding is
        # restored into, or the gate compares the live workspace against
        # the anchor's original one and the seat is unregisterable
        # either way. ``rebind`` is that contract, re-measuring every
        # content fact and refusing a pending prompt pattern.
        anchors = ChannelTrustAnchors(self._database, events=self._events)
        anchor = anchors.get(anchor_id)
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            # Both ownership facts re-proved under the write lock: a
            # concurrent rotation or rebinding cannot race restoration
            # into two active owners or an obsolete one.
            if (
                connection.execute(
                    cell_names_seat + " AND NOT EXISTS "
                    "(SELECT 1 FROM cmux_surface_bindings WHERE role = 'lead' "
                    "AND state = 'active' AND cell_id = ? AND binding_id != ?)",
                    (*identity, cell_id, binding_id),
                ).fetchone()
                is None
            ):
                raise CmuxBindingConflict("this cell no longer names this seat")
            selected_anchor = connection.execute(
                "SELECT 1 FROM channel_trust_anchors WHERE anchor_id = ? "
                "AND state = 'active' AND cell_id = ? AND session_id = ? "
                "AND profile_alias = ? AND surface_uuid = ?",
                (
                    anchor_id,
                    cell_id,
                    current.session_id,
                    current.profile_alias,
                    current.surface_uuid,
                ),
            ).fetchone()
            if selected_anchor is None:
                raise CmuxBindingConflict(
                    "the selected anchor no longer names this seat"
                )
            # The anchor re-mint rides THIS transaction, so the anchor
            # and the binding reach the new workspace together or
            # neither does; a refusal here rolls both back.
            if anchor.workspace_uuid != ref.workspace_uuid:
                _rebind_anchor_in(
                    anchors,
                    connection,
                    anchor,
                    cell_id=cell_id,
                    ref=CmuxSurfaceRef(
                        workspace_uuid=ref.workspace_uuid,
                        surface_uuid=anchor.surface_uuid,
                    ),
                )
            _refuse_fenced_workspace(connection, ref.workspace_uuid)
            connection.execute(
                "UPDATE cmux_surface_bindings SET workspace_uuid = ? "
                "WHERE binding_id = ?",
                (ref.workspace_uuid, binding_id),
            )
            self._write_transition(
                connection,
                current,
                "active",
                event="bound",
                reason=reason,
                stamp=stamp,
            )
        return self.get(binding_id)

    def active_lead_for_project(
        self, project_key: str, lane_role: str = "development"
    ) -> CmuxBinding | None:
        """The project's active lead binding within one lane.

        INFRA-219 R5 (Sol correction 110ed759): with a harness binding
        now able to coexist with the development one for the SAME
        project, a project-only lookup would be ambiguous — the
        ``ORDER BY created_at DESC LIMIT 1`` used to silently prefer
        whichever bound most recently. ``lane_role`` defaults to
        ``'development'`` so every existing zero-argument caller keeps
        exactly today's single-lane answer.
        """

        row = self._database.execute(
            "SELECT * FROM cmux_surface_bindings "
            "WHERE role = 'lead' AND project_key = ? AND lane_role = ? "
            "AND state = 'active' "
            "ORDER BY created_at DESC LIMIT 1",
            (project_key, lane_role),
        ).fetchone()
        return None if row is None else _row_to_binding(row)

    def get(self, binding_id: str) -> CmuxBinding:
        row = self._database.execute(
            "SELECT * FROM cmux_surface_bindings WHERE binding_id = ?",
            (binding_id,),
        ).fetchone()
        if row is None:
            raise KeyError(binding_id)
        return _row_to_binding(row)

    def next_lead_generation(self, cell_id: str) -> int:
        """The generation the cell's next created binding will carry."""

        return self._next_generation(cell_id=cell_id)

    def next_orchestrator_generation(self) -> int:
        """The generation the next Orchestrator binding will carry.

        INFRA-260 correction 4: exactly what :meth:`bind_orchestrator`
        assigns -- ``MAX(generation)`` across every historical
        orchestrator row (bound, replaced, or retired/stale alike)
        plus one, or ``1`` when the ledger holds no orchestrator row
        at all. Exposed as one shared, public helper so a caller
        needing to know the ledger's next orchestrator generation
        BEFORE a surface actually binds (INFRA-260's no-active-surface
        recovery in ``runtime.resolve_orchestrator_package`` and
        ``OrchestratorWorkspaceLifecycle._create``) can never diverge
        from what this same method will in fact commit: a stale
        generation-35 row with no active successor yields ``36`` here,
        never a hard-coded ``1``.
        """

        return self._next_generation(role="orchestrator")

    def _next_generation(
        self, *, role: str = "lead", cell_id: str | None = None
    ) -> int:
        if cell_id is not None:
            highest = self._database.scalar(
                "SELECT max(generation) FROM cmux_surface_bindings WHERE cell_id = ?",
                (cell_id,),
            )
        else:
            highest = self._database.scalar(
                "SELECT max(generation) FROM cmux_surface_bindings WHERE role = ?",
                (role,),
            )
        return int(highest or 0) + 1

    def _insert(
        self,
        *,
        role: str,
        project_key: str | None,
        cell_id: str | None,
        session_id: str | None,
        profile_alias: str | None,
        ref: CmuxSurfaceRef,
        generation: int,
        state: str = "active",
        event: str = "bound",
        reason: str | None = None,
        lane_role: str = "development",
    ) -> CmuxBinding:
        binding_id = self._ids()
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            self._write_insert(
                connection,
                binding_id,
                role=role,
                project_key=project_key,
                cell_id=cell_id,
                session_id=session_id,
                profile_alias=profile_alias,
                ref=ref,
                generation=generation,
                state=state,
                event=event,
                reason=reason,
                stamp=stamp,
                lane_role=lane_role,
            )
        return self.get(binding_id)

    def _write_insert(
        self,
        connection: Any,
        binding_id: str,
        *,
        role: str,
        project_key: str | None,
        cell_id: str | None,
        session_id: str | None,
        profile_alias: str | None,
        ref: CmuxSurfaceRef,
        generation: int,
        state: str,
        event: str,
        reason: str | None,
        stamp: str,
        lane_role: str = "development",
    ) -> None:
        _refuse_fenced_workspace(connection, ref.workspace_uuid)
        connection.execute(
            "INSERT INTO cmux_surface_bindings("
            "binding_id, role, project_key, cell_id, session_id, "
            "profile_alias, workspace_uuid, surface_uuid, generation, "
            "state, lane_role, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                binding_id,
                role,
                project_key,
                cell_id,
                session_id,
                profile_alias,
                ref.workspace_uuid,
                ref.surface_uuid,
                generation,
                state,
                lane_role,
                stamp,
                stamp,
            ),
        )
        payload = _identity_payload(
            role=role,
            project_key=project_key,
            cell_id=cell_id,
            session_id=session_id,
            profile_alias=profile_alias,
            ref=ref,
            generation=generation,
            lane_role=lane_role,
        )
        if reason is not None:
            payload["reason"] = reason
        self._events.append(
            connection,
            EventInput(
                event_type=f"cmux_binding.{event}",
                aggregate_type="cmux_binding",
                aggregate_id=binding_id,
                payload=payload,
            ),
        )

    def _transition(
        self,
        binding: CmuxBinding,
        state: str,
        *,
        event: str,
        reason: str,
    ) -> CmuxBinding:
        if binding.state == state:
            return binding
        if binding.state not in _TRANSITION_SOURCES[state]:
            raise CmuxBindingConflict(
                f"a {binding.state} binding cannot become {state}"
            )
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            self._write_transition(
                connection,
                binding,
                state,
                event=event,
                reason=reason,
                stamp=stamp,
            )
        return self.get(binding.binding_id)

    def _write_transition(
        self,
        connection: Any,
        binding: CmuxBinding,
        state: str,
        *,
        event: str,
        reason: str | None,
        stamp: str,
    ) -> None:
        if state == "active":
            # INFRA-331 (Sol correction 91985f59): every path that makes a
            # binding active -- not just bind/rebind -- must refuse while
            # this workspace still has a pending decommission close in
            # flight. This is the shared boundary for activate_residual
            # and swap_within's staged->active promotion; a fence hit
            # raises before the UPDATE below, so the caller's transaction
            # rolls back with zero writes.
            _refuse_fenced_workspace(connection, binding.workspace_uuid)
        connection.execute(
            "UPDATE cmux_surface_bindings SET state = ?, updated_at = ? "
            "WHERE binding_id = ? AND state = ?",
            (state, stamp, binding.binding_id, binding.state),
        )
        payload = _identity_payload(
            role=binding.role,
            project_key=binding.project_key,
            cell_id=binding.cell_id,
            session_id=binding.session_id,
            profile_alias=binding.profile_alias,
            ref=binding.ref,
            generation=binding.generation,
            lane_role=binding.lane_role,
        )
        if reason is not None:
            payload["reason"] = reason
        self._events.append(
            connection,
            EventInput(
                event_type=f"cmux_binding.{event}",
                aggregate_type="cmux_binding",
                aggregate_id=binding.binding_id,
                payload=payload,
            ),
        )


@dataclass(frozen=True, slots=True)
class CmuxReconciliationReport:
    """The outcome of one startup pass over the seat bindings.

    ``available`` records whether the socket answered the initial ping;
    ``completed`` whether the whole pass finished without a cmux failure.
    A partial pass (``available`` without ``completed``) left every
    unfinished binding in a recoverable state for the next startup — it
    never aborts the daemon.
    """

    available: bool
    completed: bool = True
    verified: tuple[str, ...] = ()
    replaced: tuple[str, ...] = ()
    lost: tuple[str, ...] = ()
    reclaimed: tuple[str, ...] = ()
    intents_reclaimed: tuple[str, ...] = ()
    intents_aborted: tuple[str, ...] = ()
    intents_ambiguous: tuple[str, ...] = ()
    #: INFRA-577: active lead bindings whose confirmed session was still
    #: running, followed to the surface it runs in now (no relaunch).
    followed: tuple[str, ...] = ()
    #: INFRA-577: active lead bindings whose confirmed session was proven
    #: still running but whose surface cmux could not attribute (or
    #: another binding holds) this pass; left active, never relaunched as
    #: a duplicate, and journaled ``UNATTRIBUTED_EVENT`` for ``board``.
    kept_live: tuple[str, ...] = ()



def _lane_cwd(
    project_paths: Mapping[str, Path],
    lane_project_paths: Mapping[tuple[str, str], Path],
    project_key: str,
    lane_role: str,
) -> Path | None:
    """Resolve one lane's checkout, falling back to the project's own.

    INFRA-219 R5b (Sol correction 110ed759): the seater and the
    reconciler resolved a seat's cwd by project alone, so a HARNESS
    binding was restored into the DEVELOPMENT lead's worktree — the
    exact defect Sol reported, and the reason lane identity on
    ``CmuxBinding`` alone was not enough. A lane-keyed override wins
    when present; every lane without one falls back to the historical
    project mapping, so development behavior is byte-compatible with
    today whenever no harness lane is configured.
    """

    override = lane_project_paths.get((project_key, lane_role))
    if override is not None:
        return override
    return project_paths.get(project_key)


class CmuxSurfaceReconciler:
    """Restore visible seats from durable identity before accepting work.

    Each active binding is validated against the exact live workspace and
    surface UUIDs. A missing lead surface is replaced with one new
    generation whose workspace carries the recorded project cwd, the
    profile's CLAUDE_CONFIG_DIR, and the same role-prompted,
    channel-enabled classic launch command normal seating composes (Sol
    correction a06cbce0) — never caller-supplied prompt text, a credential,
    or a blank terminal: when the channel
    launch cannot be built, the seat is recorded lost with one durable
    ``channel.blocked`` receipt instead of an active binding over an
    empty pane. A missing Orchestrator seat is rebound only to this
    process's own cmux seat (from the environment cmux itself injected);
    otherwise it is recorded lost and the operator relaunches the pane,
    so ownership never transfers silently. When the socket denies or
    fails, durable state is left untouched.

    Sol correction c5600e31: a channel-launched recovered lead must
    complete the exact same bounded channel-trust confirmation and
    registration path normal seating runs (:class:`CmuxLeadSeater`)
    BEFORE durable state may call it usable — UNLIKE the seater's
    best-effort, fire-and-forget one-shot trigger, restart recovery
    FAILS CLOSED on the outcome. ``ChannelTrustGate.evaluate``
    (``channel_trust.py``) never produces a confirmed
    :class:`~hermes_orchestrator.channel_trust.TrustVerdict` without a
    freshly re-read, exactly matching development-channel dialog on the
    live surface — there is no persistent-trust bypass anywhere in that
    gate, so a dialog that never appears inside the confirmer's bounded
    watch window is exactly as unproven as one the gate explicitly
    refuses. ``channel_trust.confirm_seat`` returning ``None``, a
    non-confirmed verdict, or raising are therefore all handled
    identically: the successor binding is recorded lost (never left
    active/classic) with one durable ``channel.blocked`` receipt naming
    why, so ``rotate-lead`` can reseat the cell once an operator
    resolves it. A reconciler composed with a launcher but no
    ``channel_trust`` trigger can never obtain that proof either, so it
    fails exactly the same way.

    Sol correction 57c46faa (packet 2): the successor's classic-seat
    evidence (``cmux_classic_seats``) is written only once a confirmed
    verdict actually comes back — never up front — and a failed or
    unproven confirmation closes the exact newly created workspace
    through the same compensated-closure lifecycle used elsewhere in
    this module before the binding is marked lost, so a failed or
    unproven trust decision can never leave stale classic evidence or
    an unowned live cmux surface behind. When cmux cannot confirm that
    close, the binding is held as residual ownership evidence instead
    of being marked lost outright, so the exact surface is reclaimed by
    a later reconciliation pass rather than leaked.
    """

    def __init__(
        self,
        *,
        bindings: CmuxSurfaceBindings,
        port: CmuxControlPort,
        project_paths: Mapping[str, Path],
        lane_project_paths: Mapping[tuple[str, str], Path] | None = None,
        prompt_files: Mapping[str, Path] | None = None,
        # INFRA-505: ``project_key -> ProjectConfig.effective_short_id``,
        # so a reseated lead's title carries the operator's configured
        # short id (``[AO] Builder``) rather than the bare project key.
        # ``None``/omitted for a key (every caller/test that does not
        # wire this) falls back to the project key, byte-identical to
        # before this field existed.
        project_short_ids: Mapping[str, str] | None = None,
        profile_dirs: ProfileDirectory,
        environ: Mapping[str, str],
        channel_launch: ChannelLaunchSource | None = None,
        control: ControlOperations | None = None,
        channel_trust: ChannelTrustTrigger | None = None,
        worker_alive: Callable[[str], bool | None] | None = None,
        launch_packages: LaunchPackageResolver | None = None,
        worker_generations: WorkerGenerationLookup | None = None,
        provider_sessions: ProviderSessionReceipts | None = None,
        software_revision: str | None = None,
        cohort: CohortResolver | None = None,
        session_acknowledger: SessionAcknowledger | None = None,
        cmux_cli: str | None = None,
        seat_store: SeatStoreLaunchSeeder | None = None,
        auto_compact_window: int | None = None,
        review_package_generations: ReviewPackageGenerationLookup | None = None,
        worker_strict_mcp_config: bool = False,
        seat_credential_prefix: SeatCredentialPrefix | None = None,
        root_probe: Callable[[str], object | None] | None = None,
        processes: Callable[[], Iterable[Any]] | None = None,
    ) -> None:
        # INFRA-577: the live ``claude`` root of a session, ``True`` when
        # several unrelated roots name it, or ``None`` when none does;
        # and the full process table (the nested-claude check). Seams
        # only: the defaults are the real process-table measurements.
        self._root_probe = (
            root_probe if root_probe is not None else _live_root_or_ambiguous
        )
        if processes is None:
            from hermes_orchestrator.process_identity import default_processes

            processes = default_processes
        self._processes = processes
        # INFRA-436: the context ceiling every seat this object
        # launches carries (``CLAUDE_CODE_AUTO_COMPACT_WINDOW``).
        # ``None``/``0`` launch with no ceiling at all -- exactly
        # today's behaviour -- so no existing caller or test needs
        # wiring; production names the policy's ceiling here.
        self._auto_compact_window = auto_compact_window
        # INFRA-556 Token S4: ``config.PolicyConfig
        # .worker_strict_mcp_config`` -- off by default, byte-identical
        # restart-recovery command -- threaded onto every
        # ``classic_channel_command`` call this reconciler makes.
        self._worker_strict_mcp_config = worker_strict_mcp_config
        # INFRA-587: cell -> the closed seat-credential wrapper a granted
        # seat's command starts with (``None``: no grant). Unwired, every
        # command is byte-identical to before.
        self._seat_credential_prefix = seat_credential_prefix
        # INFRA-495: a review-lane binding resumes on the merger package
        # of the channel generation that names its session; unwired, a
        # review-lane restart fails closed (recorded lost).
        self._review_package_generations = review_package_generations
        # Seam only: the default IS the real measurement, so no
        # composition site needs wiring and tests need no live ``ps``.
        self._worker_alive = (
            worker_alive if worker_alive is not None else managed_claude_worker_alive
        )
        self._bindings = bindings
        self._port = port
        self._project_paths = dict(project_paths)
        # INFRA-219 R5b: lane-keyed checkout overrides, so a harness
        # seat/binding never resolves into the development worktree.
        self._lane_project_paths = dict(lane_project_paths or {})
        self._prompt_files = dict(prompt_files or {})
        # INFRA-505: see the constructor parameter's docstring above.
        self._project_short_ids = dict(project_short_ids or {})
        self._profile_dirs = profile_dirs
        self._environ = dict(environ)
        # INFRA-406: best-effort seat-store seed at the launch boundary.
        self._seat_store = seat_store
        self._channel_launch = channel_launch
        self._control = control
        self._channel_trust = channel_trust
        # INFRA-215 (role-packages plan Task 3): optional so every
        # existing caller/test that does not pass them is
        # byte-compatible -- restart recovery falls back to
        # ``prompt_files`` exactly as before whenever either is absent
        # or the cell has no known worker generation.
        self._launch_packages = launch_packages
        self._worker_generations = worker_generations
        # INFRA-215 Slice A: optional so every existing caller/test
        # that does not pass it is byte-compatible -- a restart
        # recovery composed without this collaborator records no
        # provider-session receipt, exactly as before.
        self._provider_sessions = provider_sessions
        # INFRA-215 Slice A (hardening): the immutable, pre-launch
        # software revision that launched this seat -- passed in by
        # the launcher, NEVER sampled from ``runtime_activations``
        # (or anywhere else) inside this module. ``cohort`` resolves
        # the live experiment/variant a receipt attributes a launch
        # to, keyed by project -- ``None`` (unwired) records the
        # explicit ordinary/no-experiment cohort.
        self._software_revision = software_revision
        self._cohort = cohort
        # INFRA-215 Slice A (hardening per re-review of 858a92b):
        # channel trust proves channel REGISTRATION, never a provider-
        # observed Claude session acknowledgement -- this callable is
        # the actual acknowledgement boundary. ``None`` (unwired) means
        # this composer can never record a receipt at all, regardless
        # of how thoroughly the channel/pane proof otherwise succeeds.
        self._session_acknowledger = session_acknowledger
        # INFRA-291 Slice B: the configured cmux CLI executable
        # (``cmux.cli[0]``), threaded into every managed launch's
        # ``CMUX_CLAUDE_HOOK_CMUX_BIN`` -- see ``_managed_launch_env``.
        # ``None`` (unwired) falls back to ``CMUX_BUNDLED_CLI_PATH``
        # from ``environ``, exactly as before this parameter existed.
        self._cmux_cli = cmux_cli

    def _resolve_launch_package(self, cell_id: str) -> LaunchPackage | None:
        """The bound role package for ``cell_id``'s current generation.

        ``None`` means "nothing to consume here" -- either no resolver
        is configured, or the cell has no known worker generation, or
        the resolver itself reports ``seat_unbound`` (via returning
        ``None``): every one of those is the legacy-seat case, so the
        caller falls back to ``prompt_files``. Any other failure the
        resolver raises (a genuinely broken binding) propagates so the
        seat fails closed instead of silently launching the wrong
        package.
        """

        if self._launch_packages is None or self._worker_generations is None:
            return None
        generation = self._worker_generations(cell_id)
        if generation is None:
            return None
        return self._launch_packages(cell_id, generation)

    def own_seat(self) -> CmuxSurfaceRef | None:
        """The cmux seat this very process runs in, if any."""

        workspace = self._environ.get(CMUX_WORKSPACE_ID_ENV, "").strip()
        surface = self._environ.get(CMUX_SURFACE_ID_ENV, "").strip()
        if not workspace or not surface:
            return None
        return CmuxSurfaceRef(workspace_uuid=workspace, surface_uuid=surface)

    async def reconcile(self) -> CmuxReconciliationReport:
        try:
            await self._port.ping()
        except CmuxError:
            # Denial or unavailability fails closed: durable bindings are
            # the truth and stay untouched until cmux is reachable.
            return CmuxReconciliationReport(available=False, completed=False)
        verified: list[str] = []
        replaced: list[str] = []
        lost: list[str] = []
        reclaimed: list[str] = []
        intents_reclaimed: list[str] = []
        intents_aborted: list[str] = []
        intents_ambiguous: list[str] = []
        followed: list[str] = []
        kept_live: list[str] = []
        completed = True
        try:
            # Interrupted activations resolve first: each pending
            # write-ahead intent either reclaims the exact workspace its
            # unique identity created, is aborted, or is surfaced as
            # ambiguous, before any binding is verified or replaced.
            await _resolve_pending_intents(
                self._port,
                self._bindings,
                self._bindings.pending_intents(),
                reclaimed=intents_reclaimed,
                aborted=intents_aborted,
                ambiguous=intents_ambiguous,
            )
            await self._reclaim_residuals(reclaimed, lost)
            # Reboot can change only the workspace UUID around a surviving
            # surface. Recover that identity before considering any relaunch.
            await self._restore_relaunched_trusted_leads(replaced)
            for binding in self._bindings.active():
                if await self._port.surface_alive(binding.ref):
                    verified.append(binding.binding_id)
                    self._bindings.note_surface_attributed(
                        binding.binding_id, reason="restart_surface_verified"
                    )
                    continue
                if binding.role == "orchestrator":
                    self._reconcile_orchestrator(binding, replaced, lost)
                elif not await self._follow_live_seat(
                    binding, followed, kept_live, lost
                ):
                    await self._reconcile_lead(binding, replaced, lost)
            seat = self.own_seat()
            if seat is not None and self._bindings.active_orchestrator() is None:
                self._bindings.bind_orchestrator(seat)
            await self._restore_relaunched_trusted_leads(replaced)
        except CmuxError:
            # cmux failed mid-pass. Visibility is optional: every
            # unfinished binding keeps its recoverable durable state, no
            # further cmux mutation is attempted, and the partial report
            # lets daemon startup continue; the next pass retries.
            completed = False
        return CmuxReconciliationReport(
            available=True,
            # An ambiguous intent is unresolved ownership evidence: the
            # pass is honestly incomplete until an operator resolves it.
            completed=completed and not intents_ambiguous,
            verified=tuple(verified),
            replaced=tuple(replaced),
            lost=tuple(lost),
            reclaimed=tuple(reclaimed),
            intents_reclaimed=tuple(intents_reclaimed),
            intents_aborted=tuple(intents_aborted),
            intents_ambiguous=tuple(intents_ambiguous),
            followed=tuple(followed),
            kept_live=tuple(kept_live),
        )

    async def _follow_live_seat(
        self,
        binding: CmuxBinding,
        followed: list[str],
        kept_live: list[str],
        lost: list[str],
    ) -> bool:
        """Never relaunch a lead whose session is STILL RUNNING (INFRA-577).

        Before this, a missing surface always meant a relaunch: a second
        ``--resume`` of a session that was still running, whose trust
        confirmation then returned nothing and recorded the successor
        lost -- the seat kept running with no usable binding, and its
        channel config had already been regenerated at the new
        generation. Now the process table is read first:

        * no live root: ``False`` -- the ordinary restart recovery runs.
        * a live root PROVEN to be this binding's confirmed seat (its
          classic evidence for the session, and its prior registration
          at this cell, session, profile and generation names the root's
          pid, which started before it registered), not nested under
          another claude, in the one surface cmux attributes it to: the
          binding follows that surface (same row, same generation).
          Proven but not attributable, or the surface is another
          binding's: kept active and journaled unattributed for
          ``board``.
        * live but NOT proven (several roots, a nested ``claude -p
          --resume`` of the same id, an unrecorded seat pid, another
          process or generation): marked ``lost`` as
          :data:`LIVE_SEAT_UNPROVEN`, with nothing regenerated or
          relaunched; ``board`` names the clearing command.

        ``True`` means this method decided the binding."""

        if binding.session_id is None or binding.cell_id is None:
            return False
        session_id = str(binding.session_id)
        root = self._root_probe(session_id)
        if root is None:
            return False
        pid = getattr(root, "pid", None)
        lookup = None
        if (
            root is not True
            and isinstance(pid, int)
            and self._bindings.is_classic(binding.binding_id, session_id)
            and registration_proves_seat(
                self._bindings.newest_registration(binding),
                binding,
                seat_pid=pid,
                seat_started=getattr(root, "create_time", None),
            )
        ):
            lookup = await locate_seat_surface(
                self._port,
                root,
                session_id=session_id,
                bound_workspace_uuid=str(binding.workspace_uuid),
                processes=self._processes(),
            )
        if lookup is None or lookup.outer is not None:
            self._bindings.mark_lost(binding.binding_id, reason=LIVE_SEAT_UNPROVEN)
            lost.append(binding.binding_id)
            return True
        if lookup.ref is None:
            self._bindings.note_surface_unattributed(
                binding.binding_id,
                reason="restart_live_seat_unattributed",
                detail=f"no single cmux surface owns the seat's root pid {pid}",
            )
            kept_live.append(binding.binding_id)
            return True
        try:
            self._bindings.follow_live_surface(
                binding.binding_id,
                lookup.ref,
                reason="restart_live_seat_followed",
            )
        except CmuxBindingConflict as error:
            self._bindings.note_surface_unattributed(
                binding.binding_id,
                reason="restart_live_seat_unattributed",
                detail=f"the seat's surface {lookup.ref.surface_uuid}: {error}",
            )
            kept_live.append(binding.binding_id)
            return True
        followed.append(binding.binding_id)
        return True

    async def _reclaim_residuals(self, reclaimed: list[str], lost: list[str]) -> None:
        """Resolve workspaces whose earlier close was never confirmed.

        Each residual row is ownership evidence for an exact workspace
        UUID. One that is no longer live is recorded lost; a live one is
        closed and journaled. A cmux failure leaves the row residual —
        still owned, still blocking hibernation — for the next startup.
        """

        await _resolve_residual_bindings(
            self._port,
            self._bindings,
            self._bindings.residual(),
            reclaimed=reclaimed,
            lost=lost,
        )

    def _reconcile_orchestrator(
        self,
        binding: CmuxBinding,
        replaced: list[str],
        lost: list[str],
    ) -> None:
        seat = self.own_seat()
        if seat is not None:
            successor = self._bindings.replace(
                binding.binding_id, seat, reason="orchestrator_reseated"
            )
            replaced.append(successor.binding_id)
        else:
            self._bindings.mark_lost(
                binding.binding_id, reason="orchestrator_surface_missing"
            )
            lost.append(binding.binding_id)

    async def _restore_relaunched_trusted_leads(self, replaced: list[str]) -> None:
        """Restore a reboot-relaunched, still-trusted seat that a failed
        recovery attempt left behind (INFRA-198, observed 2026-09-01):
        the relaunched pane, its managed process, its capability config,
        and its stale binding all still exist — only the successor
        attempt's early trust measurement raced and failed — so when the
        exact seat the proven anchor names is demonstrably alive, its
        own binding flips back to active and the already-running sidecar
        registers with the generation it already carries. No relaunch,
        no new capability, no keypress; a seat not provably alive stays
        exactly as it is."""

        for binding, anchor_id in self._bindings.restorable_relaunched_leads():
            if binding.session_id is None:
                continue
            if binding.state == "active" and await self._port.surface_alive(
                binding.ref
            ):
                continue
            try:
                alive = self._worker_alive(str(binding.session_id))
            except Exception:
                alive = None
            if alive is not True:
                continue
            # The surviving surface is located in whatever live
            # workspace holds it today — port reads only, never a create.
            refs = []
            for workspace_uuid in sorted(await self._port.live_workspace_uuids()):
                candidate = CmuxSurfaceRef(
                    workspace_uuid=workspace_uuid,
                    surface_uuid=binding.ref.surface_uuid,
                )
                if await self._port.surface_alive(candidate):
                    refs.append(candidate)
            if len(refs) != 1:
                continue
            ref = refs[0]
            try:
                restored = self._bindings.restore_lead(
                    binding.binding_id,
                    ref=ref,
                    reason="relaunched_seat_restored",
                    anchor_id=anchor_id,
                )
            except CmuxBindingConflict:
                continue
            replaced.append(restored.binding_id)

    async def _reconcile_lead(
        self,
        binding: CmuxBinding,
        replaced: list[str],
        lost: list[str],
    ) -> None:
        assert binding.project_key is not None
        assert binding.profile_alias is not None
        cwd = _lane_cwd(
            self._project_paths,
            self._lane_project_paths,
            binding.project_key,
            getattr(binding, "lane_role", "development"),
        )
        try:
            config_dir = self._profile_dirs.config_dir(binding.profile_alias)
        except (KeyError, ValueError):
            config_dir = None
        if cwd is None or config_dir is None:
            # The recorded identity can no longer be satisfied exactly;
            # adopting a different project path or profile would break
            # isolation, so the seat is recorded lost instead.
            self._bindings.mark_lost(
                binding.binding_id,
                reason=("project_missing" if cwd is None else "profile_missing"),
            )
            lost.append(binding.binding_id)
            return
        if (
            getattr(binding, "lane_role", "development") == REVIEW_LANE_ROLE
            and not cwd.is_dir()
        ):
            # INFRA-490 correction e93e66e1: once ``worktree_root`` is set
            # the review lane resolves to its own checkout inside the
            # project folder, which only ``ReviewSeatRecovery._relaunch``
            # provisions. Resuming the recorded session in a directory
            # that does not exist (and whose transcript lives under the
            # old cwd's project folder) cannot work, so the seat is
            # recorded lost and no launch is attempted; the review lane's
            # own recovery (``start-lane --lane review``) provisions the
            # checkout and launches a fresh session there.
            self._bindings.mark_lost(binding.binding_id, reason="checkout_missing")
            lost.append(binding.binding_id)
            return
        cell_id = str(binding.cell_id)
        session_id = str(binding.session_id)
        # Sol correction a06cbce0: restart recovery relaunches the same
        # managed channel-enabled classic seat normal seating composes.
        # The session-scoped config is stamped with the generation the
        # successor binding will carry — the predecessor is still the
        # cell's highest generation, so ``next_lead_generation`` reports
        # exactly the successor's — and only the sanitized extension
        # grammar can carry it, so the hub's generation check passes for
        # the reseated lead and for nothing else.
        try:
            if self._channel_launch is None:
                raise CmuxBindingConflict(
                    "no channel launcher is composed for restart recovery"
                )
            config = self._channel_launch.generate(
                project_key=binding.project_key,
                cell_id=cell_id,
                session_id=session_id,
                profile_alias=binding.profile_alias,
                generation=self._bindings.next_lead_generation(cell_id),
            )
            # INFRA-215 (role-packages plan Task 3): the SAME bound
            # generation's exact instructions/model relaunches this
            # seat on restart recovery -- a genuinely broken binding
            # (unsupported runtime adapter, invalid model, tampered
            # materialized file) raises here and is caught below,
            # recording the seat lost rather than silently falling back
            # to a different (legacy) prompt. Only "no binding at all"
            # (``None``) falls back to ``prompt_files``.
            lane_role = getattr(binding, "lane_role", "development")
            # INFRA-495: a review-lane seat's package is keyed by its
            # reviewer CHANNEL generation; the worker-generation lookup
            # below could name an older channel generation's package.
            package = (
                _review_lane_package(
                    self._launch_packages,
                    self._review_package_generations,
                    cell_id,
                    session_id,
                )
                if lane_role == REVIEW_LANE_ROLE
                else self._resolve_launch_package(cell_id)
            )
            if package is not None:
                prompt_file: Path | None = package.instructions_path
                model: str | None = package.model
            else:
                prompt_file = self._prompt_files.get(lane_role)
                model = None
            command = classic_channel_command(
                session_id,
                resume=True,
                channel_config=config,
                prompt_file=prompt_file,
                model=model,
                strict=self._worker_strict_mcp_config,
            )
            # INFRA-587 (correction 760829dc packet 11(5)): inside this
            # try, so a grant-resolver failure is recorded as a lost
            # seat below instead of escaping the reconciler.
            # Critique B1 of correction 57590d49: the id this launch's
            # managed_launches row is recorded under, named by its
            # wrapper before the pane can run.
            launch_id = uuid.uuid4().hex
            command = with_seat_credential(
                self._seat_credential_prefix, cell_id, command, launch_id=launch_id
            )
        except Exception as error:
            # Fail closed: no launch command, no replacement seat. An
            # active binding over a blank terminal would satisfy the
            # ledger while running no Claude process and registering no
            # channel, so the seat is recorded lost — never silently:
            # one durable, actionable channel.blocked receipt records
            # exactly why, and rotate-lead reseats the cell once the
            # sidecar build or launcher composition is repaired.
            if self._control is not None:
                with suppress(Exception):
                    self._control.record(
                        kind="channel.blocked",
                        project_key=binding.project_key,
                        cell_id=cell_id,
                        session_id=session_id,
                        result={"launcher_error": str(error)[:200]},
                        reason=(
                            "the channel-enabled classic launch command "
                            "(or its seat-credential wrapper) could not "
                            "be built during restart recovery; the seat "
                            "is recorded lost instead of an active "
                            "binding over a blank terminal — repair the "
                            "sidecar build, launcher composition or "
                            "account grant, then rotate-lead reseats the "
                            "cell"
                        ),
                    )
            self._bindings.mark_lost(
                binding.binding_id, reason="channel_launch_unavailable"
            )
            lost.append(binding.binding_id)
            return
        # INFRA-215 Slice A (hardening per independent review of
        # d5d44af): the live experiment/variant cohort is resolved and
        # FROZEN here -- strictly BEFORE the launch itself
        # (``_activate_lead_seat`` below) -- never re-resolved at the
        # trust-confirmation/receipt point. A concurrent attribution
        # change after this point can never be stamped onto this
        # launch's eventual receipt.
        frozen_experiment_id, frozen_variant_id = _resolved_cohort(
            self._cohort, str(binding.project_key)
        )
        successor = await _activate_lead_seat(
            self._port,
            self._bindings,
            project_key=binding.project_key,
            cwd=cwd,
            config_dir=config_dir,
            cell_id=cell_id,
            session_id=session_id,
            profile_alias=binding.profile_alias,
            # INFRA-505: the durable binding's own lane -- already
            # resolved above for the prompt-file lookup -- so a
            # recovered review/harness lead's title carries its actual
            # role word instead of silently defaulting to "Builder".
            lane_role=lane_role,
            short_id=self._project_short_ids.get(
                binding.project_key, binding.project_key
            ),
            replacing=binding.binding_id,
            replace_reason="surface_missing",
            command=command,
            cmux_cli=self._cmux_cli,
            environ=self._environ,
            seed_seat=self._seat_store,
            auto_compact_window=self._auto_compact_window,
            launch_id=launch_id,
        )
        # Sol correction 57c46faa (packet 2): classic evidence is
        # deferred until trust is actually confirmed. Recording it
        # up front (as normal seating does) let a failed or unproven
        # confirmation leave a stale ``cmux_classic_seats`` row behind
        # for a seat whose active ownership was about to be
        # relinquished. Deferring cannot deadlock the sidecar's
        # registration: the development channel — and therefore the
        # sidecar that registers over it — only actually loads once
        # this exact gate presses Enter on the dialog, which is the
        # same synchronous call whose confirmed return is required
        # below before classic evidence is written; no registration
        # can arrive first.
        #
        # Sol correction c5600e31: restart recovery fails closed on
        # trust — see the class docstring for the exact contract.
        # ``confirm_seat`` runs the same bounded watch-then-gate path
        # normal seating triggers, for this exact successor binding;
        # only an explicit confirmed verdict retains the active/classic
        # seat.
        verdict: TrustVerdict | None = None
        trust_error: str | None = None
        try:
            if self._channel_trust is None:
                raise CmuxBindingConflict(
                    "no channel-trust trigger is composed for restart "
                    "recovery"
                )
            verdict = await self._channel_trust.confirm_seat(successor)
        except Exception as error:
            trust_error = str(error)[:200]
        if verdict is not None and verdict.confirmed:
            # The classic-seat evidence the lead-intake transport and
            # the channel hub both require, recorded exactly as normal
            # seating records it — but only now that trust is actually
            # proven, never before.
            self._bindings.record_classic(successor.binding_id, session_id)
            # INFRA-215 Slice A (hardened per re-review of 858a92b): a
            # confirmed channel-trust verdict proves the exact MCP/
            # development-channel session registered -- it is a
            # PREREQUISITE, never itself a provider-observed Claude
            # session acknowledgement. The receipt is recorded only
            # once :func:`_acknowledge_classic_session` ALSO returns a
            # genuine provider-observed reference; that reference (not
            # the requested UUID) is what gets persisted.
            if package is not None:
                acknowledged_session_ref = await _acknowledge_classic_session(
                    self._session_acknowledger, session_id
                )
                if acknowledged_session_ref is not None:
                    _record_classic_provider_session(
                        self._provider_sessions,
                        cell_id=cell_id,
                        worker_generations=self._worker_generations,
                        package=package,
                        session_ref=acknowledged_session_ref,
                        software_revision=self._software_revision,
                        experiment_id=frozen_experiment_id,
                        variant_id=frozen_variant_id,
                    )
            replaced.append(successor.binding_id)
            return
        # Unconfirmed, refused, ambiguous, or never-attempted: durable
        # state may not call this seat usable, and no classic evidence
        # was ever written for it. The exact newly created workspace is
        # closed through the same compensated-closure lifecycle used
        # elsewhere in this module (``_release_pending_seat``) so a
        # failed or unproven trust decision never leaves an unowned
        # live cmux surface behind: only once cmux confirms the close
        # is the binding marked lost. When the close itself cannot be
        # confirmed, the binding is held as residual ownership evidence
        # instead — never active, never classic — so a later
        # reconciliation pass (``_reclaim_residuals``) reclaims the
        # exact surface rather than leaking it.
        try:
            await self._port.close_workspace(successor.workspace_uuid)
        except CmuxError:
            self._bindings.mark_residual(
                successor.binding_id,
                reason="channel_trust_unconfirmed_close_uncertain",
            )
        else:
            self._bindings.mark_lost(
                successor.binding_id, reason="channel_trust_unconfirmed"
            )
            lost.append(successor.binding_id)
        # The gate itself already records its own receipt for a refusal
        # it actually reached (e.g. ``channel.approval_required``); this
        # receipt is the seat-level record that restart recovery could
        # not hand off a usable lead, covering the timeout/no-trigger/
        # closure-ambiguous cases the gate never sees too.
        if self._control is not None:
            with suppress(Exception):
                self._control.record(
                    kind="channel.blocked",
                    project_key=binding.project_key,
                    cell_id=cell_id,
                    session_id=session_id,
                    result={
                        "successor_binding_id": successor.binding_id,
                        "first_failure": (
                            verdict.first_failure
                            if verdict is not None
                            else None
                        ),
                        "trigger_error": trust_error,
                    },
                    reason=(
                        "CHANNEL TRUST UNCONFIRMED: the restart-recovered "
                        "lead seat did not complete the bounded channel-"
                        "trust confirmation and registration path within "
                        "the window; the seat is recorded lost instead "
                        "of an active binding over an unconfirmed "
                        "channel — confirm the development-channel "
                        "dialog manually, then rotate-lead reseats the "
                        "cell"
                    ),
                )


def _resolved_cohort(
    cohort: CohortResolver | None, project_key: str
) -> tuple[str, str]:
    """The live experiment cohort for ``project_key``, resolved through
    the caller-supplied resolver -- the SAME source
    ``attribution_source.LiveAttributionSource`` uses -- falling back
    to the explicit ordinary/no-experiment cohort when no resolver is
    wired or it reports no active experiment for this project."""

    if cohort is not None:
        with suppress(Exception):
            resolved = cohort(project_key)
            if resolved is not None:
                return resolved
    return (ORDINARY_EXPERIMENT_ID, ORDINARY_VARIANT_ID)


async def _acknowledge_classic_session(
    session_acknowledger: SessionAcknowledger | None, session_id: str
) -> str | None:
    """The provider-observed sanitized session reference for the
    requested classic session UUID, or ``None``.

    INFRA-215 Slice A (hardening per re-review of 858a92b): a confirmed
    channel-trust verdict proves the exact MCP/development-channel
    session REGISTERED -- it does NOT prove the underlying Claude model
    session was itself provider-acknowledged. With no
    ``session_acknowledger`` wired, there is no way to obtain that
    proof, so this returns ``None`` unconditionally (never a receipt
    from channel trust alone). A wired acknowledger that raises, times
    out, or returns ``None``/empty is treated identically to a
    mismatched or absent provider record -- no acknowledgement, no
    receipt.
    """

    if session_acknowledger is None:
        return None
    try:
        acknowledged = await session_acknowledger(session_id)
    except Exception as error:
        print(
            "session_acknowledger failed for classic session "
            f"{session_id!r}: {error}",
            file=sys.stderr,
        )
        return None
    return acknowledged or None


def _record_classic_provider_session(
    provider_sessions: ProviderSessionReceipts | None,
    *,
    cell_id: str,
    worker_generations: WorkerGenerationLookup | None,
    package: LaunchPackage,
    session_ref: str,
    software_revision: str | None,
    experiment_id: str,
    variant_id: str,
    staged_session_id: str | None = None,
) -> None:
    """Best-effort provider-session receipt for a classic seat that
    just launched with a bound role package and was BOTH channel-trust
    confirmed AND provider-acknowledged (INFRA-215 Slice A, Task 2;
    hardened per re-review of 858a92b -- the caller only reaches this
    function once it already holds a genuine, non-``None`` provider-
    observed ``session_ref`` from :func:`_acknowledge_classic_session`;
    ``experiment_id``/``variant_id`` are the cohort the caller already
    froze, via :func:`_resolved_cohort`, BEFORE the launch itself --
    never re-resolved here). ``session_ref`` is the PROVIDER-OBSERVED
    reference, never the requested session UUID. Never allowed to fail
    the seat itself: a broken or unconfigured collaborator, a refused
    (malformed/secret-shaped) session reference, or a genuinely failed
    write, is logged to stderr and otherwise swallowed.

    ``staged_session_id`` (INFRA-302 packet 5), when given, names a
    replacement session that is STILL BEING STAGED beside its
    still-active incumbent: ``worker_generations(cell_id)`` would
    resolve the INCUMBENT's own current generation (the replacement
    has no worker generation of its own until the transfer commits),
    so the receipt is filed instead under the dedicated staged-
    takeover aggregate (``provider_sessions.staged_takeover_seat_id``/
    ``STAGED_TAKEOVER_GENERATION``) and never attributed to the
    incumbent generation. ``ProjectCellService._finalize_transfer``
    carries it onto the replacement's committed generation via
    :meth:`~hermes_orchestrator.provider_sessions.
    ProviderSessionReceipts.reattribute_staged` once that transfer's
    worker-binding swap actually commits.
    """

    if provider_sessions is None:
        return
    if staged_session_id is not None:
        seat_id = staged_takeover_seat_id(cell_id, staged_session_id)
        generation = STAGED_TAKEOVER_GENERATION
    else:
        if worker_generations is None:
            return
        generation = worker_generations(cell_id)
        if generation is None:
            return
        seat_id = cell_id
    try:
        provider_sessions.record(
            role=package.role,
            seat_id=seat_id,
            generation=generation,
            package=package,
            runtime=package.runtime,
            provider=package.provider,
            model=package.model,
            software_revision=software_revision,
            experiment_id=experiment_id,
            variant_id=variant_id,
            session_ref=session_ref,
            transport="cmux_classic",
        )
    except Exception as error:  # never fail the seat
        print(
            "provider_sessions.record failed for cell "
            f"{cell_id!r} generation {generation}: {error}",
            file=sys.stderr,
        )


#: The inherited environment variable a cmux surface already carries
#: even when the wrapper's own ``CMUX_CLAUDE_HOOK_CMUX_BIN`` export is
#: suppressed (verified live, INFRA-291 Slice B): the bundled cmux CLI
#: path cmux itself sets up for every surface it creates.
_CMUX_BUNDLED_CLI_PATH_ENV = "CMUX_BUNDLED_CLI_PATH"


#: INFRA-587: ``(cell_id[, launch_id])`` -> the closed seat-credential
#: wrapper (``cmux.seat_credential_prefix``) that cell's launch command
#: starts with, or ``None`` when the cell has no grant. ``launch_id`` is
#: the ``managed_launches`` id the launch will be recorded under
#: (``account_credentials.seat_credential_prefix_for``).
SeatCredentialPrefix = Callable[..., "Sequence[str] | None"]


def with_seat_credential(
    resolver: SeatCredentialPrefix | None,
    cell_id: str,
    command: str | None,
    *,
    launch_id: str | None = None,
) -> str | None:
    """``command`` behind the cell's seat-credential wrapper, when it has
    a grant (INFRA-587). The wrapper names the cell, the grant's event
    id and ``launch_id`` (identities, never a secret); the credential is
    read at exec time and reaches the child's environment alone, so
    nothing composed here -- the command, the ``--env`` pairs, the
    stored resume command, the managed launch record -- ever carries it.
    A resolver failure propagates: a granted seat never silently
    launches on another account.

    ``launch_id``: the id :func:`_activate_lead_seat` records this
    launch's row under, pre-allocated so a pane that refuses before the
    row commits is keyed to it exactly (critique B1 of correction
    57590d49). ``None`` only for a composition that launches nothing
    (``preflight_resume_command``)."""

    if resolver is None or command is None:
        return command
    prefix = resolver(cell_id) if launch_id is None else resolver(cell_id, launch_id)
    if not prefix:
        return command
    return f"{shlex.join(list(prefix))} {command}"


def _managed_launch_env(
    config_dir: Path,
    *,
    cmux_cli: str | None,
    environ: Mapping[str, str] | None,
    lane_role: str | None = None,
    auto_compact_window: int | None = None,
) -> dict[str, str]:
    """The exact environment every managed lead launch carries.

    INFRA-291 Slice B: ``_activate_lead_seat`` is the ONLY managed
    launch boundary (a legacy/unmanaged seat is never created through
    it), so ``CMUX_CLAUDE_HOOKS_DISABLED`` is unconditional here --
    verified live, cmux 0.64.20's ``cmux-claude-wrapper`` otherwise
    injects a whole lifecycle of hooks (plus
    ``preferredNotifChannel: "notifications_disabled"``) into any
    Claude it launches inside a cmux surface; with this variable set it
    injects NOTHING, so Harness's own managed ``settings.json``
    (``hook_install.py``'s ``CMUX_EQUIVALENT_HOOKS``) must supply every
    one of those hooks itself. Every one of those hooks still shells
    out to the SAME cmux binary the wrapper itself would have used,
    expanding ``CMUX_CLAUDE_HOOK_CMUX_BIN`` with a bare ``cmux``
    PATH-lookup fallback -- so this resolves the identical executable,
    highest precedence first:

    1. ``cmux_cli`` -- the caller's own configured ``cmux.cli[0]``
       (the seat launcher's cmux CLI configuration), when threaded
       through.
    2. ``CMUX_BUNDLED_CLI_PATH`` from ``environ`` -- verified live: the
       wrapper never exports ``CMUX_CLAUDE_HOOK_CMUX_BIN`` itself on
       the disabled path, but leaves this variable in place inside a
       cmux surface's own inherited environment.

    Neither resolves: the key is omitted entirely, and each hook
    command's own ``${CMUX_CLAUDE_HOOK_CMUX_BIN:-cmux}`` shell fallback
    resolves ``cmux`` from ``PATH`` at hook-run time -- exactly like
    the wrapper does when it is not itself bundled.
    """

    env: dict[str, str] = {
        "CLAUDE_CONFIG_DIR": str(config_dir),
        "CMUX_CLAUDE_HOOKS_DISABLED": "1",
        **LAUNCH_ENV_OVERRIDES,
    }
    # INFRA-398: WHICH ROLE this seat plays, exported for the one hook
    # that has to know -- the Ponytail review gate, installed uniformly
    # into every managed profile and decided at run time from exactly
    # this variable (``codex_ponytail_guard.review_lane_hook_command``).
    # Set for the review lane alone: every other lane's launch env, and
    # therefore its stored resume command and its recorded launch row,
    # is byte-identical to before. This is the same rule
    # ``CMUX_CLAUDE_HOOKS_DISABLED`` already establishes -- one
    # settings.json per profile, an env check to tell the launch modes
    # (here, the roles) apart.
    if lane_role == REVIEW_LANE_ROLE:
        env[LANE_ROLE_ENV] = REVIEW_LANE_ROLE
    # INFRA-436: the context ceiling this seat launches under. Claude
    # Code reads it at process start, so a seat already running keeps
    # whatever ceiling it was launched with until its next launch --
    # this boundary can never change a live lead's behaviour mid-turn.
    # The ceiling is the CALLER's fact, never this function's default:
    # ``None`` (no caller named one) and ``0`` (policy turned it off)
    # both omit the key entirely, so such a launch is byte-identical to
    # every launch before this existed. Production names it --
    # ``runtime`` and ``cli`` both pass
    # ``settings.policy.lead_context_ceiling_tokens``.
    if auto_compact_window_token(auto_compact_window) is not None:
        env[AUTO_COMPACT_WINDOW_ENV] = str(auto_compact_window)
    resolved_cmux_bin = cmux_cli or (environ or {}).get(_CMUX_BUNDLED_CLI_PATH_ENV)
    if resolved_cmux_bin:
        env["CMUX_CLAUDE_HOOK_CMUX_BIN"] = resolved_cmux_bin
    return env


def compose_managed_resume_command(
    command: str | None, session_id: str, env: Mapping[str, str]
) -> str:
    """The exact resume command a managed seat stores: the ``--resume``
    form of the launched ``command`` (or the plain classic resume
    command), carrying the managed env prefix when it can be safely
    expressed -- VALIDATED by the shared bound before it is returned.

    INFRA-295: this is the one composer every managed launch/rotation
    path runs, and it validates AFTER full composition and BEFORE any
    replacement state is allocated (``CmuxLeadSeater.
    preflight_resume_command``, ``_activate_lead_seat``). A refusal
    raises :class:`cmux.RespawnCommandRefused`.
    """

    # A restore must always RESUME the session: the launched command's
    # ``--session-id`` form (fresh session) maps to ``--resume`` while
    # keeping the exact channel extension.
    plain_resume_command = (
        classic_resume_command(session_id, resume=True)
        if command is None
        else command.replace(
            f"--session-id {session_id}", f"--resume {session_id}", 1
        )
    )
    # Reviewer correction (5c86b7d6 packet 3): the stored resume command
    # itself must carry the managed environment -- ``respawn_surface``
    # has no separate env parameter, so a later respawn (restart-
    # stalled-lead/adopt-hooks) that simply resends whatever is stored
    # can only carry ``CMUX_CLAUDE_HOOKS_DISABLED``/
    # ``CMUX_CLAUDE_HOOK_CMUX_BIN`` if this string does. When the env
    # cannot be safely expressed as a prefix (an unresolvable cmux
    # CLI), the plain command is stored exactly as before.
    resume_prefix = managed_resume_env_prefix(env)
    resume_command = (
        f"{resume_prefix} {plain_resume_command}"
        if resume_prefix is not None
        else plain_resume_command
    )
    return validate_respawn_command(
        resume_command, what="a composed managed resume command"
    )


#: INFRA-505 (operator naming scheme): the role word a seat's title
#: carries for each lane role -- ``"[<short id>] <word>"``. Keyed by the
#: same lane-role vocabulary the rest of this module already reads
#: (``REVIEW_LANE_ROLE`` == ``"review"``; ``"development"``/``"harness"``
#: are the other two lanes a managed seat ever launches into -- see
#: ``cells.DEVELOPMENT_LANE``/``cells.HARNESS_LANE``, duplicated here as
#: bare strings rather than imported since ``cells.py`` imports THIS
#: module).
_SEAT_ROLE_TITLE_WORDS: Mapping[str, str] = {
    "development": "Builder",
    REVIEW_LANE_ROLE: "Reviewer",
    "harness": "Harness",
}


def seat_workspace_title(short_id: str, lane_role: str) -> str:
    """The managed cmux workspace title for a seat playing ``lane_role``
    inside the project ``short_id`` identifies -- e.g. ``[AO] Builder``.

    INFRA-505 (operator naming scheme, replacing ``f"{project_key}
    lead"``): the ONE function both the launcher (``_activate_lead_seat``
    below) and prior-Builder-seat discovery
    (``builder_seats.PriorBuilderSeats.discover``,
    ``builder_seats.RetireDuplicateBuilderSeat``) use to compose or
    match a seat's title, so the two can never drift the way this
    module's title and ``builder_seats._LEAD_TITLE_SUFFIX`` used to
    before this change. An unrecognized ``lane_role`` still produces a
    title rather than raising -- title-casing the role itself -- since a
    cosmetic rename must never be the reason a launch fails.
    """

    role_word = _SEAT_ROLE_TITLE_WORDS.get(lane_role, lane_role.capitalize())
    return f"[{short_id}] {role_word}"


#: INFRA-281 (visible rotation phase labels): the exact suffix words a
#: seat's title temporarily carries while an INFRA-302 staged
#: visible-takeover is in flight -- appended by :func:`seat_phase_title`
#: and stripped back off by ``builder_seats.lead_surface_titles`` so
#: matching still finds the seat under either title.
STARTING_REPLACEMENT_PHASE = "starting replacement"
RETIRING_PHASE = "retiring"


def seat_phase_title(base: str, phase: str) -> str:
    """``base`` (a :func:`seat_workspace_title` result, or any other
    seat title) with a transient rotation-phase marker appended, e.g.
    ``"[AO] Builder (retiring)"`` (INFRA-281). Purely cosmetic: a
    rename to this title is always best-effort and never blocks or
    fails the rotation it labels."""

    return f"{base} ({phase})"


#: INFRA-459: the ``set_status`` key a failed/skipped/unresolved group
#: placement is recorded under -- a visible, non-fatal marker on the
#: workspace itself (cmux's own status display), never a durable row
#: and never anything that blocks or retries the launch.
_GROUP_PLACEMENT_STATUS_KEY = "cmux_group"


async def _join_project_group(
    port: CmuxControlPort, *, workspace_uuid: str, project_key: str
) -> None:
    """Best-effort: place a freshly bound seat workspace inside its
    project's cmux folder (group), by exact name (INFRA-459).

    Coordinator's live, read-only characterization: the real CLI's
    ``workspace-group add`` takes a group's ``ref``, not a bare name
    (``new-workspace --group`` documents accepting an ``id|ref``, and a
    NAME is not proven accepted here either) -- so this resolves
    ``project_key`` to its group's exact ``ref`` via
    :meth:`CmuxControlPort.workspace_groups` first, and only ever calls
    ``add`` with that ref. This function NEVER creates or deletes a
    group; an operator-managed group that does not exist is left
    missing, visibly.

    Never blocks or fails the launch that already durably bound
    ``workspace_uuid`` -- every failure mode below sets the SAME
    visible, non-fatal ``cmux_group`` status marker on the workspace
    (best-effort itself) and returns:

    - the listing call itself fails (:class:`CmuxError`, or a
      malformed response the adapter already turned into
      :class:`CmuxProtocolError` -- a subclass of :class:`CmuxError`)
      -- marker ``"list_failed"``.
    - no live group's ``name`` matches ``project_key`` EXACTLY (never a
      prefix or substring match) -- marker ``"not_found:<project_key>"``.
    - the resolved group already lists ``workspace_uuid`` among its
      ``member_workspace_refs`` -- a replayed/duplicate launch pass, or
      cmux itself already placed it -- no ``add`` call is made at all
      (idempotent short-circuit; no marker either, since nothing is
      wrong).
    - the ``add`` call itself fails (:class:`CmuxError`) -- marker
      ``"add_failed"``.
    """

    try:
        groups = await port.workspace_groups()
    except CmuxError:
        with suppress(CmuxError):
            await port.set_status(
                workspace_uuid, _GROUP_PLACEMENT_STATUS_KEY, "list_failed"
            )
        return
    group = next(
        (candidate for candidate in groups if candidate.name == project_key), None
    )
    if group is None:
        with suppress(CmuxError):
            await port.set_status(
                workspace_uuid,
                _GROUP_PLACEMENT_STATUS_KEY,
                f"not_found:{project_key}",
            )
        return
    if workspace_uuid in group.member_workspace_refs:
        # Already a member -- an idempotent replay of this exact launch,
        # or cmux placed it there itself. Calling ``add`` again is
        # never necessary and never attempted.
        return
    try:
        await port.add_workspace_to_group(workspace_uuid, group.ref)
    except CmuxError:
        with suppress(CmuxError):
            await port.set_status(
                workspace_uuid, _GROUP_PLACEMENT_STATUS_KEY, "add_failed"
            )


async def _activate_lead_seat(
    port: CmuxControlPort,
    bindings: CmuxSurfaceBindings,
    *,
    project_key: str,
    cwd: Path,
    config_dir: Path,
    cell_id: str,
    session_id: str,
    profile_alias: str,
    lane_role: str = "development",
    short_id: str | None = None,
    replacing: str | None = None,
    replace_reason: str | None = None,
    command: str | None = None,
    cmux_cli: str | None = None,
    environ: Mapping[str, str] | None = None,
    activate: bool = True,
    seed_seat: SeatStoreLaunchSeeder | None = None,
    auto_compact_window: int | None = None,
    launch_id: str | None = None,
) -> CmuxBinding:
    """Create, prepare, and durably bind one lead seat as a write-ahead
    compensated activation from durable identity alone. ``activate=False``
    (INFRA-302) stops at the bound residual: a staged visible-takeover
    seat the cell transfer later promotes.

    The activation intent — a durable unique operation identity — commits
    before the external create, and the create carries that identity
    inside the workspace title. The workspace carries the recorded
    project cwd and the profile's exact CLAUDE_CONFIG_DIR; its native
    resume command is the ``--resume`` form of the exact, already
    grammar-validated ``command`` that was launched (so a restored pane
    keeps its channel extension), or the sanitized plain
    ``claude --resume <session>`` when none was given — never a prompt
    or credential. This IS the managed launch boundary -- the only
    place any launch env is built (a legacy/unmanaged seat is never
    created here) -- so its env also always carries
    ``CMUX_CLAUDE_HOOKS_DISABLED`` and, when resolvable,
    ``CMUX_CLAUDE_HOOK_CMUX_BIN``; see ``_managed_launch_env``. Once
    cmux returns, the identities bind
    atomically to the intent as a residual row, then promote to the
    active seat (retiring ``replacing`` in the same transaction). A
    failure or crash at any point therefore leaves either nothing, a
    pending intent whose marker finds the exact workspace, or a
    recoverable residual — never an untracked live workspace.
    """

    # INFRA-505: the operator naming scheme, ``[<short id>] <role
    # word>`` -- ``short_id`` is the caller's already-resolved
    # ``ProjectConfig.effective_short_id`` (``None`` falls back to the
    # bare ``project_key``, exactly like an unconfigured project's
    # ``effective_short_id`` does).
    title = seat_workspace_title(short_id or project_key, lane_role)
    # INFRA-406: the one launch-path edit. Best-effort, before the launch
    # env and the settings hash below are read off ``config_dir``, so a
    # slot moving to its seat-private directory for the first time finds
    # the directory made and its mirror current. A failure never refuses
    # the launch (see ``SeatStoreLaunchSeeder``).
    #
    # Second critique, findings 3 and 5: the seed is given the
    # ``config_dir`` this launch already resolved -- it never resolves
    # one of its own -- and may answer the slot's legacy directory
    # instead, which is then what the env, the settings hash and the
    # recorded launch below all describe. One launch, one directory.
    if seed_seat is not None:
        with suppress(Exception):
            config_dir = Path(await seed_seat(profile_alias, config_dir))
    # INFRA-295: compose and VALIDATE the stored resume command first --
    # before the write-ahead intent, the workspace, and the binding
    # exist -- so a command the Harness cannot store never allocates
    # any replacement state at all.
    env = _managed_launch_env(
        config_dir,
        cmux_cli=cmux_cli,
        environ=environ,
        lane_role=lane_role,
        auto_compact_window=auto_compact_window,
    )
    resume_command = compose_managed_resume_command(command, session_id, env)
    # INFRA-214 (observed live 2026-09-01): the lane never reached the
    # activation intent, so BOTH failed harness seats persisted as
    # ``lane_role=development`` and their residue could not be told
    # apart from the development lane's own binding. ``record_intent``
    # has always accepted the lane; the seat simply never passed it.
    intent = bindings.record_intent(
        project_key=project_key,
        cell_id=cell_id,
        session_id=session_id,
        profile_alias=profile_alias,
        lane_role=lane_role,
    )
    # The marker resolves cmux 0.64.22's short mutation acknowledgement
    # (``OK workspace:<n>``) to exactly one workspace through the
    # metadata listing; zero or multiple matches fail closed inside the
    # adapter.
    launch_settings_hash = _launch_settings_sha256(config_dir / "settings.json")
    # INFRA-319 (Sol correction C09 round 3): the launch OWNS its
    # workspace, so the workspace is resolved and FROZEN here -- before
    # the create, not after the awaited resume/rename setup -- and the
    # one canonical path is both what cmux launches in and what the
    # managed launch record names. A symlinked launch location that is
    # retargeted during or after the create can move neither.
    launch_cwd = cwd if cwd is None else Path(os.path.realpath(str(cwd)))
    ref = await port.create_workspace(
        title=f"{title} {intent.title_marker}",
        cwd=launch_cwd,
        command=command,
        env=env,
        resolve_marker=intent.title_marker,
    )
    try:
        pending = bindings.bind_intent(intent.intent_id, ref=ref)
    except Exception:
        # The returned identities could not be durably bound; closing the
        # workspace keeps every live seat inside durable ownership, and
        # an unconfirmed close leaves the pending intent to find it again.
        with suppress(CmuxError):
            await port.close_workspace(ref.workspace_uuid)
        raise
    # The resume command was composed and validated above, before any
    # replacement state existed; it is stored exactly as composed.
    try:
        await port.set_surface_resume(ref, resume_command)
        active = (
            bindings.activate_residual(
                pending.binding_id, replacing=replacing, reason=replace_reason
            )
            if activate
            else pending
        )
    except Exception:
        await _release_pending_seat(port, bindings, pending)
        raise
    if activate:
        with suppress(CmuxError):
            # The marker's correlation job ended when the identities
            # bound; the visible title is cosmetic. INFRA-281: a staged
            # (``activate=False``) visible-takeover replacement is NOT
            # renamed here -- ``CmuxLeadSeater._apply_stage_phase_
            # labels`` labels it (and its incumbent) from the binding
            # pair, the one place both phase labels are derived.
            await port.rename_workspace(ref.workspace_uuid, title)
    # INFRA-459 (operator correction, "[SHORT] Role inside the project
    # folder"): group placement by the same identity the rename above
    # uses -- the workspace this launch just durably bound (``ref``),
    # never a workspace merely titled something. ``project_key`` (e.g.
    # "agent-orchestration", "pr2-reboot") is the project's own cmux
    # folder NAME -- distinct from the bracketed ``short_id`` the title
    # above carries -- so every seat this project ever launches
    # (Builder, Reviewer, Harness, and a reconciler's restart-recovery
    # launch, which all funnel through this one managed launch
    # boundary) resolves and joins the SAME folder without a second
    # per-project key. Entirely best-effort, like the rename above:
    # see ``_join_project_group``'s own docstring for exactly what
    # never blocks or fails an already-durably-bound launch.
    await _join_project_group(
        port, workspace_uuid=ref.workspace_uuid, project_key=project_key
    )
    # INFRA-291 (packet 4): this IS the managed launch boundary -- the
    # ONE place any managed launch env is built (see ``_managed_launch_
    # env`` above) -- so it is also the one place an ordinary launch's
    # ``managed_launches`` row is recorded: the settings.json hash and
    # env flags THIS launch actually carried, causal proof
    # ``hook_adoption.observe_hook_adoption`` reads back later. No live
    # pid is available synchronously here (cmux creates the workspace
    # asynchronously); a later causally-verified respawn (``restart-
    # stalled-lead``/``adopt-hooks``) records its own row with a
    # verified pid. Best-effort: a durable seat activation must never
    # be undone by a failure to record its OWN launch metadata.
    with suppress(Exception):
        record_managed_launch(
            bindings.database,
            cell_id=cell_id,
            session_id=session_id,
            generation=active.generation,
            settings_sha256=launch_settings_hash,
            env=env,
            command=resume_command,
            # INFRA-319 (Sol correction C09): the launch OWNS its
            # workspace. This is the exact canonical directory frozen
            # above and handed to cmux, so a later historical
            # reconciliation can prove a live seat's cwd against what
            # was actually launched -- never against what it merely
            # observes on the candidate it is being asked to authorize.
            launch_cwd=None if launch_cwd is None else str(launch_cwd),
            # INFRA-587 (critique B1 of correction 57590d49): the id the
            # caller pre-allocated and put in the seat-credential
            # wrapper's ``--launch``, so a pane that refused before this
            # row existed is keyed to exactly this row.
            ids=None if launch_id is None else (lambda: launch_id),
        )
    return active


async def _release_pending_seat(
    port: CmuxControlPort,
    bindings: CmuxSurfaceBindings,
    pending: CmuxBinding,
) -> None:
    """Compensate a write-ahead seat whose activation did not finish.

    The exact workspace is closed by UUID and its row retired; if cmux
    cannot confirm the close, the row simply stays residual — recoverable
    ownership that blocks hibernation until reconciliation resolves it.
    """

    try:
        await port.close_workspace(pending.workspace_uuid)
    except CmuxError:
        return
    bindings.mark_closed(pending.binding_id, reason="activation_abandoned")


async def _resolve_pending_intents(
    port: CmuxControlPort,
    bindings: CmuxSurfaceBindings,
    intents: tuple[CmuxActivationIntent, ...],
    *,
    reclaimed: list[str] | None = None,
    aborted: list[str] | None = None,
    ambiguous: list[str] | None = None,
) -> None:
    """Resolve write-ahead activations that never bound their identities.

    Correlation is only through each intent's unique title marker, and a
    workspace is reclaimed only when exactly one live workspace carries
    it: the intent's single create can own one workspace, so a second
    exact match (operator duplication, copied metadata) means ownership
    cannot be uniquely proven and nothing is closed — the intent stays
    pending, blocking hibernation, until an operator resolves it. With
    ``ambiguous`` given, the ambiguity is recorded there and resolution
    continues; without it, the ambiguity raises
    :class:`CmuxBindingConflict` and refuses the caller's activation. No
    match means the create never happened (or its workspace already
    vanished) and the intent is aborted. Unrelated workspaces are never
    adopted or closed, and a cmux failure propagates with the intent
    still pending — still owned, still blocking hibernation — for the
    next pass.
    """

    for intent in intents:
        matches = await port.find_workspace_uuids(title_marker=intent.title_marker)
        if not matches:
            bindings.abort_intent(
                intent.intent_id, reason="no_workspace_carries_identity"
            )
            if aborted is not None:
                aborted.append(intent.intent_id)
            continue
        if len(matches) > 1:
            if ambiguous is None:
                raise CmuxBindingConflict(
                    "multiple workspaces carry one activation intent's "
                    "identity; ownership requires operator resolution"
                )
            ambiguous.append(intent.intent_id)
            continue
        [workspace_uuid] = matches
        await port.close_workspace(workspace_uuid)
        bindings.reclaim_intent(
            intent.intent_id,
            workspace_uuids=(workspace_uuid,),
            reason="unbound_workspace_reclaimed",
        )
        if reclaimed is not None:
            reclaimed.append(intent.intent_id)


async def _resolve_residual_bindings(
    port: CmuxControlPort,
    bindings: CmuxSurfaceBindings,
    residuals: tuple[CmuxBinding, ...],
    *,
    reclaimed: list[str] | None = None,
    lost: list[str] | None = None,
) -> None:
    """Resolve workspaces whose earlier lifecycle was never confirmed.

    Each residual row is ownership evidence for an exact workspace UUID.
    One that is no longer live is recorded lost; a live one is closed and
    journaled. A cmux failure propagates with the row still residual —
    still owned, still blocking hibernation — for the caller's boundary.
    """

    if not residuals:
        return
    live = await port.live_workspace_uuids()
    for binding in residuals:
        if binding.workspace_uuid not in live:
            bindings.mark_lost(binding.binding_id, reason="residual_workspace_vanished")
            if lost is not None:
                lost.append(binding.binding_id)
            continue
        await port.close_workspace(binding.workspace_uuid)
        bindings.mark_closed(binding.binding_id, reason="residual_reclaimed")
        if reclaimed is not None:
            reclaimed.append(binding.binding_id)


#: The bounded per-tick sweep of RESIDUAL lead surfaces defaults to
#: closing at most this many per tick -- generous enough to drain a
#: normal backlog quickly, small enough that one tick's cmux calls
#: never dominate the maintenance cadence.
_RESIDUAL_SWEEP_DEFAULT_MAX_PER_TICK = 3
#: The binding-closure reason a swept retired surface carries once cmux
#: confirms the close, so the journal distinguishes this sweep from the
#: original rotation, retirement, or reconciliation event.
_RESIDUAL_SWEEP_CLOSE_REASON = "retired_surface_swept"
#: The residual reason prefix recorded when the sweep's own close
#: attempt fails; the trailing counter is how many CONSECUTIVE sweep
#: attempts have failed for this exact binding, so the journal shows
#: whether a residue is transient or stuck.
# The project-cell live-state vocabulary (mirrors ``cells._ACTIVE_CELL_STATES``;
# cells.py imports this module, so the tuple is restated here and pinned equal
# by tests/test_cmux_surfaces.py rather than imported).
_LIVE_CELL_STATES: tuple[str, ...] = (
    "starting",
    "active",
    "handoff_required",
    "paused",
)
_RESIDUAL_SWEEP_FAIL_REASON_PREFIX = "retired_surface_close_failed"
#: INFRA-281 correction eebec598 (packet 3): the residual
#: reclaim-attempt reasons (journaled via ``CmuxSurfaceBindings.
#: record_residual_reclaim_attempt``, no state change) that HOLD a
#: retiring lead pane's close instead of discarding what may be on it:
#: its screen still shows a staged, unsubmitted operator draft
#: (``cmux.staged_draft_line``), or its screen could not be read at
#: all, so no draft can be ruled out. The binding stays exactly
#: 'residual' either way; only an operator clears the hold (agents
#: cannot type into panes) by submitting or clearing the draft.
# INFRA-281 correction eebec598: a binding ``b`` is takeover-retired
# when its ``cmux_binding`` history CONTAINS the transition
# ``swap_within`` writes as a visible takeover commits.
_TAKEOVER_HISTORY_PREDICATE = (
    "EXISTS (SELECT 1 FROM events e "
    " WHERE e.aggregate_type = 'cmux_binding' "
    " AND e.aggregate_id = b.binding_id "
    " AND json_extract(e.payload_json, '$.reason') "
    "   = 'takeover_close_pending')"
)
_TAKEOVER_DRAFT_PENDING_REASON = "takeover_draft_pending"
_TAKEOVER_DRAFT_UNVERIFIED_REASON = "takeover_draft_unverified"


def takeover_close_hold(latest_reason: str | None) -> str:
    """The operator-facing hold on a still-pending takeover close,
    derived from the retired binding's latest ``cmux_binding`` reason
    (:meth:`CmuxSurfaceBindings.latest_reason`): ``"draft_pending"``,
    ``"draft_unverified"``, or ``"close_failed"`` for anything else (a
    close cmux has not confirmed yet, or a crash before it ran)."""

    if latest_reason == _TAKEOVER_DRAFT_PENDING_REASON:
        return "draft_pending"
    if latest_reason == _TAKEOVER_DRAFT_UNVERIFIED_REASON:
        return "draft_unverified"
    return "close_failed"


def _next_close_fail_reason(database: Database, binding_id: str) -> str:
    """The next numbered ``retired_surface_close_failed:<n>`` receipt for
    ``binding_id`` -- one counter shared by every retired-pane close."""

    count = database.scalar(
        "SELECT count(*) FROM events WHERE aggregate_type = 'cmux_binding' "
        "AND aggregate_id = ? "
        "AND json_extract(payload_json, '$.reason') LIKE ?",
        (binding_id, f"{_RESIDUAL_SWEEP_FAIL_REASON_PREFIX}:%"),
    )
    return f"{_RESIDUAL_SWEEP_FAIL_REASON_PREFIX}:{int(count or 0) + 1}"


async def _workspace_proven_gone(
    port: CmuxControlPort, workspace_uuid: str
) -> bool:
    """True only when cmux answers its live-workspace listing and
    ``workspace_uuid`` is not in it; any listing failure is False."""

    try:
        live = await port.live_workspace_uuids()
    except CmuxError:
        return False
    return workspace_uuid not in live


async def _draft_close_hold(
    port: CmuxControlPort,
    bindings: CmuxSurfaceBindings,
    binding: CmuxBinding,
    *,
    lines: int = 200,
) -> str | None:
    """Whether a retiring lead pane's close must be HELD, and why.

    INFRA-281 correction eebec598: the one check both
    :meth:`CmuxLeadSeater.close_retired` and :class:`CmuxResidualSweep`
    run before closing a retired lead workspace, so neither silently
    discards an operator draft. Returns
    ``"takeover_draft_pending"`` when the pane shows a staged draft
    (the same detector :class:`CmuxAdoptionBarrier` uses),
    ``"takeover_draft_unverified"`` when the screen read itself fails
    (read and close are separate cmux calls, so a failed read never
    implies a failed close -- it fails CLOSED here), or ``None`` when
    the close may proceed.

    A read failure is NOT a hold when cmux positively lists its live
    workspaces and this one is absent: there is no pane left, so no
    draft can be lost, and the close/reclaim proceeds (the same
    vanished-workspace evidence :func:`_resolve_residual_bindings`
    uses; cmux has no typed not-found error). Only an ambiguous
    failure -- the listing also fails, or still shows the workspace --
    holds as unverified.

    A hold is journaled only when it differs from the binding's latest
    reason, so a draft held across many sweep ticks or replays writes
    one receipt, not one per pass."""

    try:
        screen = await port.read_screen(binding.ref, lines=lines)
    except CmuxError:
        hold: str | None = (
            None
            if await _workspace_proven_gone(port, binding.workspace_uuid)
            else _TAKEOVER_DRAFT_UNVERIFIED_REASON
        )
    else:
        hold = (
            None
            if staged_draft_line(screen) is None
            else _TAKEOVER_DRAFT_PENDING_REASON
        )
    if hold is not None and bindings.latest_reason(binding.binding_id) != hold:
        with suppress(CmuxBindingConflict):
            bindings.record_residual_reclaim_attempt(binding.binding_id, reason=hold)
    return hold


@dataclass(frozen=True, slots=True)
class ResidualSweepReport:
    """The outcome of one bounded pass over retired residual seats."""

    closed: tuple[str, ...] = ()
    still_residual: tuple[tuple[str, str], ...] = ()


class CmuxResidualSweep:
    """Bounded per-tick cleanup of RETIRED managed lead surfaces.

    INFRA-233 (observed live): after a Fable rotation whose old
    workspace close cmux could not confirm, ``_retire_rotated_seat``
    (:class:`CmuxLeadSeater`) correctly holds the seat 'residual' --
    ownership evidence, still blocking hibernation -- but never retries
    itself: ``active_lead(cell_id)`` no longer returns the retired row
    once the rotation's replacement (or nothing) occupies the cell, so
    nothing revisits it. Until this packet the ONLY reclaimers were
    :meth:`CmuxSurfaceReconciler.reconcile` (once, at daemon startup)
    or reseating the exact same cell (:meth:`CmuxLeadSeater.ensure`
    resolves a cell's own residuals before creating its next seat) --
    so a cell that never gets ensure()'d again (its project rotated
    away, or a different cell now carries the active work) left its
    retired workspace VISIBLE beside the active one indefinitely. This
    is the per-tick sweep that closes that gap for RESIDUAL lead
    bindings, the same way :class:`CmuxDeadLeadSweep` closes the
    dead-worker gap.

    Scope is 'residual' only -- never 'stale'. A 'stale' lead binding
    is produced only by :meth:`CmuxSurfaceBindings.replace` (the
    reconciler replacing a lead whose EXACT workspace is already
    confirmed missing) or :meth:`CmuxSurfaceBindings.activate_residual`
    (a write-ahead promotion retiring the generation it supersedes,
    whose workspace close already ran) -- by construction its
    workspace no longer exists to close, and ``_TRANSITION_SOURCES``
    admits no closed/lost/residual transition FROM 'stale' in any
    case. :meth:`CmuxSurfaceBindings.retired_surfaces` still reports
    'stale' rows for classification; this sweep leaves them untouched.

    A residual binding is swept only once its cell has genuinely moved
    on: either a DIFFERENT lead binding is now active for the cell (a
    later rotation succeeded) or the cell itself is no longer live (no
    'active' ``project_cells`` row). A residual binding that is still
    its cell's only or current seat -- e.g. an in-flight write-ahead
    activation :meth:`CmuxLeadSeater.ensure` will resolve on its own --
    is left completely untouched here; sweeping it would race the
    seater. The cell's actual active binding (never itself 'residual')
    is by definition never a candidate.

    Every step fails closed: a denied or unreachable socket retires
    nothing this tick (the next tick retries), and a close that cmux
    cannot confirm keeps the row 'residual' with a new, durable
    ``retired_surface_close_failed:<n>`` reason recorded via
    :meth:`CmuxSurfaceBindings.record_residual_reclaim_attempt` -- never
    raised into the tick.
    """

    def __init__(
        self,
        *,
        bindings: CmuxSurfaceBindings,
        port: CmuxControlPort,
        database: Database,
        now: Callable[[], datetime] | None = None,
        max_per_tick: int = _RESIDUAL_SWEEP_DEFAULT_MAX_PER_TICK,
    ) -> None:
        self._bindings = bindings
        self._port = port
        self._database = database
        self._now = now or (lambda: datetime.now(UTC))
        self._max_per_tick = max_per_tick

    async def tick(self) -> ResidualSweepReport:
        """Close up to ``max_per_tick`` retired residual lead seats."""

        try:
            await self._port.ping()
        except CmuxError:
            # Denial or unavailability fails closed: nothing is swept
            # until cmux is reachable again.
            return ResidualSweepReport()
        closed: list[str] = []
        still_residual: list[tuple[str, str]] = []
        attempted = 0
        for binding in self._bindings.residual():
            if attempted >= self._max_per_tick:
                break
            if binding.role != "lead" or not self._is_retired(binding):
                continue
            # INFRA-281 correction eebec598: this sweep closes retired
            # lead panes WITHOUT going through ``CmuxLeadSeater.
            # close_retired``, so it runs the same draft hold. A held
            # pane is NOT a close attempt: it never counts toward
            # ``max_per_tick`` (a long-held draft must not starve other
            # residual reclaims) and re-journals only when its hold
            # reason changes.
            # Follow-up: ONLY takeover-retired bindings (history holds
            # ``takeover_close_pending``) are draft-checked; every other
            # retired residual lead keeps its pre-INFRA-281 close.
            hold = (
                await _draft_close_hold(self._port, self._bindings, binding)
                if self._bindings.is_takeover_retired(binding.binding_id)
                else None
            )
            if hold is not None:
                still_residual.append((binding.binding_id, hold))
                continue
            attempted += 1
            try:
                await self._port.close_workspace(binding.workspace_uuid)
            except CmuxError:
                reason = _next_close_fail_reason(self._database, binding.binding_id)
                self._bindings.record_residual_reclaim_attempt(
                    binding.binding_id, reason=reason
                )
                still_residual.append((binding.binding_id, reason))
                continue
            self._bindings.mark_closed(
                binding.binding_id, reason=_RESIDUAL_SWEEP_CLOSE_REASON
            )
            closed.append(binding.binding_id)
        return ResidualSweepReport(
            closed=tuple(closed), still_residual=tuple(still_residual)
        )

    def _is_retired(self, binding: CmuxBinding) -> bool:
        """Whether ``binding``'s cell has genuinely moved on from it.

        The cell's own active binding is never itself 'residual', so
        this can never answer True for the seat currently in use --
        that invariant is enforced structurally, not just checked here.
        """

        if binding.cell_id is None:
            return False
        from hermes_orchestrator.handoff_recovery import pending_replacement

        if pending_replacement(self._database, binding):
            return False
        active = self._bindings.active_lead(binding.cell_id)
        if active is not None:
            return active.binding_id != binding.binding_id
        return not self._cell_is_live(binding.cell_id)

    def _cell_is_live(self, cell_id: str) -> bool:
        """Whether the logical cell still occupies any live state.

        Sol correction 39bb7195 (INFRA-233): a cell is live in every
        state ``ProjectCellService`` treats as occupancy -- ``starting``,
        ``active``, ``handoff_required`` and ``paused`` -- not only
        ``active``. A sole residual seat of a cell in any of those
        states may be an in-flight activation or a paused/handing-off
        lead whose workspace must survive; only a cell that has left
        every live state (or is absent) has genuinely retired it.
        """

        placeholders = ", ".join("?" for _ in _LIVE_CELL_STATES)
        row = self._database.execute(
            "SELECT 1 FROM project_cells WHERE cell_id = ? "
            f"AND state IN ({placeholders})",
            (cell_id, *_LIVE_CELL_STATES),
        ).fetchone()
        return row is not None


#: The project-cell states a dead lead's cell may be retired FROM, and
#: the state it is retired INTO. INFRA-271 (observed live): a dead
#: managed lead's cell can be caught in any state the runtime treats as
#: occupied/live -- not only 'active' -- e.g. 'handoff_required'; the
#: old exact-'active'-only CAS left such a cell occupying the
#: project/lane uniqueness slot and its profile lease forever, so no
#: replacement could ever be seated by ``start-lane``. This restates
#: ``_LIVE_CELL_STATES`` (retiring the old single-state
#: ``_DEAD_LEAD_CELL_STATE`` constant) rather than diverging from it --
#: every live cell state is retirable dead-lead evidence. 'failed' is
#: the vocabulary's existing non-occupying terminal
#: (``ProjectCellService._fail_unconfirmed_start`` writes exactly it),
#: so retiring into it releases the one-active-cell-per-lane index and
#: a deliberate ``start-lane`` can seat the replacement.
_DEAD_LEAD_CELL_STATES: tuple[str, ...] = _LIVE_CELL_STATES
_DEAD_LEAD_RETIRED_CELL_STATE = "failed"
#: The binding-closure reason a dead worker's seat carries, so the
#: journal distinguishes this retirement from a rotation or a close.
_DEAD_LEAD_BINDING_REASON = "dead_worker_surface_missing"
#: Which of the two independent probes condemned a seat, recorded on
#: the retirement receipt so an operator reading the journal can tell
#: "the workspace was closed" from "the workspace is still open but
#: the worker inside it exited".
_DEAD_LEAD_SIGNAL_SURFACE = "surface_absent"
_DEAD_LEAD_SIGNAL_WORKER = "worker_absent"


class CmuxDeadLeadSweep:
    """Retire lead seats whose worker is provably gone.

    INFRA-198: :meth:`CmuxSurfaceReconciler.reconcile` runs exactly once,
    before the supervisor starts, so a lead whose workspace was closed
    (or whose Claude process exited) MID-RUN stayed durably active until
    the next daemon restart — observed live as a cell and binding still
    reading ``active`` on a dead workspace more than two ticks later,
    blocking the replacement launch. This is the per-tick sweep that
    closes that gap, and it retires rather than relaunches: startup
    recovery deliberately keeps replacing a missing seat, while the
    mid-run case hands the cell back so ``start-lane`` seats the
    replacement.

    Every step fails closed, in the same order and for the same reason
    the reconciler's pass does:

    * ``ping()`` first. On :class:`CmuxError` NOTHING is retired — an
      unreachable or denying socket must never read as "every worker
      died", which would tear down healthy seats on a transient hiccup.
    * Surface absence must come from a SUCCESSFUL ``surface_alive`` probe,
      never from an exception. A stale workspace UUID is not independently
      destructive evidence because cmux may preserve the same surface and
      worker while rebuilding its workspace.
    * A provably absent worker retires that exact identity and only it:
      its binding is closed, its cell leaves ``active`` under a
      compare-and-swap on the exact cell id AND the state just observed
      (so a concurrent transition is never clobbered), any cleanup claim
      held on that cell's issue worktree lease is released, and one
      durable control receipt names the retired cell, binding and
      workspace.
    * A :class:`CmuxError` mid-pass ends the sweep with the remaining
      bindings untouched; the next tick re-derives everything.

    INFRA-198 (observed live): the surface probe alone is not enough.
    Workspace C39EBCDC / surface F5B1BD55 still EXISTED while the
    worker inside it — ``claude --resume 9b539c86`` — had exited with
    "No conversation found", leaving a bare shell prompt in the pane.
    ``surface_alive`` answered True forever, so the seat was never
    retired and ``start-lane`` kept reporting ``already_running`` for a
    dead worker. A seat is therefore dead only when
    :func:`managed_claude_worker_alive` returns exactly ``False``. Its
    ``None`` (``ps`` failed, or ambiguous matches) is UNKNOWN, and
    ``True`` protects a running worker even when its recorded workspace
    identity is stale after a cmux restart.
    """

    def __init__(
        self,
        *,
        bindings: CmuxSurfaceBindings,
        port: CmuxControlPort,
        database: Database,
        events: EventStore,
        control: ControlOperations | None = None,
        leases: WorktreeLeases | None = None,
        profiles: Any | None = None,
        now: Callable[[], datetime] | None = None,
        worker_alive: Callable[[str], bool | None] | None = None,
    ) -> None:
        self._bindings = bindings
        self._port = port
        self._database = database
        self._events = events
        self._control = control
        self._leases = leases
        self._profiles = profiles
        self._now = now or (lambda: datetime.now(UTC))
        # Seam only: the default IS the real measurement, so production
        # composition needs no wiring and tests need no live ``ps``.
        self._worker_alive = (
            worker_alive if worker_alive is not None else managed_claude_worker_alive
        )
        # INFRA-233: composed here, sharing this exact ``bindings`` and
        # ``port``, so production wiring adds nothing new to construct
        # or thread through -- wherever this sweep is already ticked, a
        # missing cmux port disables the residual sweep exactly the way
        # it already disables this one, and nowhere else needs to know
        # this collaborator exists to reach it.
        self.residual_sweep = CmuxResidualSweep(
            bindings=bindings, port=port, database=database
        )

    async def tick(self) -> tuple[str, ...]:
        """Retire every active lead binding whose seat is provably dead.

        INFRA-330: this sweep only ever retires -- see the class
        docstring -- so it needs no ``execution_allowed`` gate of its
        own and keeps running unconditionally while the system is
        durably wound down/off/blocked/resuming; retiring a dead cell's
        binding is exactly the kind of "safely off" progress wind-down
        wants (it never seats, binds, or launches a replacement here).
        The replacement is seated later, by a SEPARATE, explicit
        ``start-lane`` dispatch outside this sweep -- that dispatch
        path is where the "spawn a replacement" half of the contract is
        held, not here.
        """

        try:
            await self._port.ping()
        except CmuxError:
            # Denial or unavailability fails closed: durable bindings are
            # the truth and stay untouched until cmux is reachable.
            return ()
        retired: list[str] = []
        try:
            for binding in self._bindings.active():
                if binding.role != "lead":
                    continue
                signal = await self._condemning_signal(binding)
                if signal is None:
                    continue
                if self._retire(binding, signal=signal):
                    retired.append(binding.binding_id)
        except CmuxError:
            # cmux failed mid-pass. Absence is only ever a successful
            # probe's answer, so every unprobed binding keeps its durable
            # state and the next tick retries.
            return tuple(retired)
        return tuple(retired)

    async def _condemning_signal(self, binding: CmuxBinding) -> str | None:
        """Which probe proves this seat dead, or ``None`` for "alive".

        The surface probe contributes the diagnostic reason, but only a
        definitive missing worker condemns the seat. This prevents a cmux
        workspace rebuild from retiring the surviving exact Claude session.
        """

        surface_alive = await self._port.surface_alive(binding.ref)
        try:
            alive = self._worker_alive(str(binding.session_id))
        except Exception:
            # A probe that could not run is not evidence of a dead
            # worker; the seat keeps its durable state for the next tick.
            alive = None
        if alive is False:
            return (
                _DEAD_LEAD_SIGNAL_WORKER
                if surface_alive
                else _DEAD_LEAD_SIGNAL_SURFACE
            )
        # True (alive) and None (unknown, therefore treated as alive)
        # both leave the seat exactly as found.
        return None

    def _retire(self, binding: CmuxBinding, *, signal: str) -> bool:
        """Retire one exact dead identity, in the fail-closed order.

        INFRA-271: retirement itself is now the single transactional
        compare-and-set in :meth:`_retire_cell`, which also closes the
        matching binding and releases the matching profile lease. A CAS
        loser (or any refusal -- terminal cell state, missing row,
        FOREIGN row) performs ZERO dependent cleanup: the worktree-lease
        release and the control receipt below run only once retirement
        has actually succeeded, and the caller's ``retired`` tally only
        grows on that same success.
        """

        project_key = str(binding.project_key)
        cell_id = str(binding.cell_id)
        session_id = str(binding.session_id)
        if not self._retire_cell(cell_id, binding):
            return False
        lease_id = self._release_issue_lease(project_key, cell_id, session_id)
        if self._control is None:
            return True
        with suppress(Exception):
            self._control.record(
                kind="lead.dead_worker_retired",
                project_key=project_key,
                cell_id=cell_id,
                session_id=session_id,
                result={
                    "cell_id": cell_id,
                    "binding_id": binding.binding_id,
                    "workspace_uuid": binding.workspace_uuid,
                    "surface_uuid": binding.surface_uuid,
                    "lane_role": binding.lane_role,
                    "cell_retired": True,
                    "worktree_lease_released": lease_id,
                    "condemning_signal": signal,
                },
                reason=(
                    (
                        "the lead's cmux surface is provably gone"
                        if signal == _DEAD_LEAD_SIGNAL_SURFACE
                        else "the lead's cmux surface still exists but its "
                        "managed claude worker is provably gone"
                    )
                    + "; its binding is closed and the cell released so a "
                    "deliberate start-lane can seat the replacement"
                ),
            )
        return True

    def _retire_cell(self, cell_id: str, binding: CmuxBinding) -> bool:
        """Retire the dead lead's cell in one CAS'd transaction, or refuse.

        INFRA-271 (observed live): a dead managed lead's cell can be
        caught in any state the runtime treats as occupied/live --
        ``_DEAD_LEAD_CELL_STATES`` (``starting``, ``active``,
        ``handoff_required``, ``paused``) -- not only ``active``. The
        old exact-``active``-only CAS left such a cell occupying the
        project/lane uniqueness slot and its profile lease forever, so
        no replacement could ever be seated by ``start-lane``.

        The state is read first and then required to be unchanged by the
        UPDATE, so a rotation, handoff or failure that landed between the
        probe and this write wins instead of being clobbered -- a CAS
        loser (``cursor.rowcount != 1``) is refused with zero writes,
        exactly like a terminal state or a missing row. A cell row whose
        ``project_key`` differs from the binding's, or whose non-null
        ``session_id`` differs from the binding's, is FOREIGN -- the
        worker that was probed is not the one occupying this cell -- and
        is refused the same way.

        Retirement is ONE compare-and-set over cell id + observed state,
        inside ONE ``self._database.transaction()`` block, which also:
        re-reads the matching lead binding by id and closes it (via
        :meth:`CmuxSurfaceBindings.close_within`) only if it is still
        ``active``; releases the matching ``profile_leases`` row; and
        appends the ``project_cell.dead_worker_retired`` event carrying
        ``previous_state`` == the observed source state. No caller may
        observe a partial result: a CAS loser closes no binding, deletes
        no lease, and appends no event.
        """

        row = self._database.execute(
            "SELECT state, project_key, profile_alias, lane_role, session_id "
            "FROM project_cells WHERE cell_id = ?",
            (cell_id,),
        ).fetchone()
        if row is None:
            return False
        observed = str(row["state"])
        if observed not in _DEAD_LEAD_CELL_STATES:
            # Only an occupied cell is retired; anything else is already
            # someone else's transition and stays exactly as found.
            return False
        cell_project_key = str(row["project_key"])
        cell_session_id = row["session_id"]
        if cell_project_key != str(binding.project_key):
            # FOREIGN: this cell no longer belongs to the probed
            # binding's project -- never retire someone else's occupancy.
            return False
        if cell_session_id is not None and str(cell_session_id) != str(
            binding.session_id
        ):
            # FOREIGN: the worker that was probed is not the one
            # occupying this cell.
            return False
        observed_profile_alias = row["profile_alias"]
        observed_lane_role = row["lane_role"]
        cell_profile_alias = str(observed_profile_alias or "")
        cell_lane_role = str(observed_lane_role or "development")
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            from hermes_orchestrator.handoff_recovery import pending_handoff

            # Incumbent exit is expected during a staged takeover. The
            # handoff owns recovery, even if its permit needs renewal.
            if pending_handoff(connection, cell_id) is not None:
                return False
            # Merger correction 953f96a4: the predicate covers EVERY
            # observed field the dependent cleanup below derives from,
            # not only the state -- a rotation can replace the cell's
            # session or profile while it stays 'active', and the
            # profile-lease delete and binding close must never act on
            # stale pre-transaction identity. ``IS`` is NULL-safe, so a
            # NULL session/profile/lane observed above must still be
            # NULL here.
            cursor = connection.execute(
                "UPDATE project_cells SET state = ?, updated_at = ? "
                "WHERE cell_id = ? AND state = ? AND project_key = ? "
                "AND session_id IS ? AND profile_alias IS ? "
                "AND lane_role IS ?",
                (
                    _DEAD_LEAD_RETIRED_CELL_STATE,
                    stamp,
                    cell_id,
                    observed,
                    cell_project_key,
                    cell_session_id,
                    observed_profile_alias,
                    observed_lane_role,
                ),
            )
            if cursor.rowcount != 1:
                # Concurrently changed between the read above and this
                # CAS -- state OR identity: refuse with zero further
                # writes.
                return False
            binding_row = connection.execute(
                "SELECT * FROM cmux_surface_bindings WHERE binding_id = ?",
                (binding.binding_id,),
            ).fetchone()
            if binding_row is not None and str(binding_row["state"]) == "active":
                self._bindings.close_within(
                    connection,
                    _row_to_binding(binding_row),
                    reason=_DEAD_LEAD_BINDING_REASON,
                    stamp=stamp,
                )
            # Sol correction cde70842: retiring the cell alone is not
            # enough. The profile lease outlives it, so the replacement
            # _create_cell() reuses the same (project, lane) affinity,
            # its own lease insert then conflicts, and with no active
            # cell left to recover, start-lane FAILS instead of seating
            # the replacement -- defeating the entire point of the
            # sweep. The exact project/lane lease is released here, in
            # the same transaction that retires the cell, so the two can
            # never disagree.
            connection.execute(
                "DELETE FROM profile_leases WHERE project_key = ? "
                "AND profile_alias = ? AND lane_role = ?",
                (cell_project_key, cell_profile_alias, cell_lane_role),
            )
            self._events.append(
                connection,
                EventInput(
                    event_type="project_cell.dead_worker_retired",
                    aggregate_type="project_cell",
                    aggregate_id=cell_id,
                    payload={
                        "project_key": binding.project_key,
                        "session_id": binding.session_id,
                        "lane_role": binding.lane_role,
                        "binding_id": binding.binding_id,
                        "workspace_uuid": binding.workspace_uuid,
                        "previous_state": observed,
                        "state": _DEAD_LEAD_RETIRED_CELL_STATE,
                    },
                ),
            )
        # The in-memory pool must agree with the durable row it just
        # lost, or the next _create_cell() hands back the retired
        # affinity from cache and conflicts all over again.
        if self._profiles is not None and cell_profile_alias:
            with suppress(Exception):
                self._profiles.release(
                    cell_project_key,
                    _DEAD_LEAD_BINDING_REASON,
                    lane_role=cell_lane_role,
                )
        return True

    def retire_dead_lead_cell(self, cell_id: str) -> bool:
        """Retire one cell's dead lead seat for a caller outside a tick.

        INFRA-330: retirement only -- exactly like :meth:`tick` -- so
        this proceeds unconditionally while the system is durably
        wound down/off/blocked/resuming; it never itself seats, binds,
        or launches the replacement ``start-lane`` seats afterward in
        its own separate dispatch, which is where that half of the
        contract is held.

        INFRA-219 (observed live): ``start-lane`` measures a dead
        worker directly for a cell whose lead binding is no longer
        ``active`` -- e.g. ``stale`` after seat-restore correctly
        refused a dead worker -- so the cell is invisible to
        :meth:`tick`, which only iterates ACTIVE lead bindings. This
        exposes the exact same retirement for that cell-scoped caller
        instead of leaving the lane stuck behind a manual teardown.

        The cell's most recent lead binding in ANY state is looked up
        as the identity evidence; :meth:`_retire_cell` closes it, inside
        its own single transaction, ONLY if it is currently ``active``.
        Retirement itself is the exact ``_retire_cell`` and
        ``_release_issue_lease`` calls :meth:`tick` uses -- zero
        duplicated transaction logic -- and never touches
        ``lead_assignments``. Returns False (and changes nothing) when
        the cell's row is missing, its state is not one of
        ``_DEAD_LEAD_CELL_STATES`` (INFRA-271: every state the runtime
        treats as occupied/live, not only ``active``), it is FOREIGN to
        this binding, or its state changed concurrently:
        ``_retire_cell`` re-checks the cell's state under its own CAS
        before any write, so a cell that has already moved on is left
        exactly as found.
        """

        row = self._database.execute(
            "SELECT * FROM cmux_surface_bindings WHERE role = 'lead' "
            "AND cell_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (cell_id,),
        ).fetchone()
        if row is None:
            return False
        binding = _row_to_binding(row)
        if not self._retire_cell(cell_id, binding):
            return False
        lease_id = self._release_issue_lease(
            str(binding.project_key), cell_id, str(binding.session_id)
        )
        if self._control is not None:
            with suppress(Exception):
                self._control.record(
                    kind="lead.dead_worker_retired",
                    project_key=str(binding.project_key),
                    cell_id=cell_id,
                    session_id=str(binding.session_id),
                    result={
                        "cell_id": cell_id,
                        "binding_id": binding.binding_id,
                        "workspace_uuid": binding.workspace_uuid,
                        "surface_uuid": binding.surface_uuid,
                        "lane_role": binding.lane_role,
                        "cell_retired": True,
                        "worktree_lease_released": lease_id,
                        "condemning_signal": _DEAD_LEAD_SIGNAL_WORKER,
                    },
                    reason=(
                        "start-lane measured the lead's managed claude "
                        "worker provably gone for a cell whose lead "
                        "binding was not active; its binding is closed "
                        "and the cell released so start-lane can seat "
                        "the replacement in the same invocation"
                    ),
                )
        return True

    def _release_issue_lease(
        self, project_key: str, cell_id: str, session_id: str
    ) -> str | None:
        """Release the cleanup claim held on this cell's issue lane.

        The lane lease itself is NOT reclaimed: reclamation requires a
        checkpoint plus a proven remote (:class:`WorktreeCustodian`), and
        a dead worker is exactly the case whose work may be unpushed, so
        inventing a release here would destroy it. What a dead worker CAN
        leave behind is a cleanup claim — while a lease is 'reclaiming'
        the registry refuses every new attachment to its path, so the
        replacement lead could not use the lane at all. That claim is
        released back to 'checkpointed' through the same
        ``release_cleanup`` transition the custodian's own failure paths
        use, under the owner token durably recorded on the row.

        INFRA-222: the issue-lane whose claim is released is read from
        the cell's own durable work claim first -- ``lead_assignments``
        is a delivery ledger, and its newest row for this cell/session
        may point at an issue this cell no longer owns (superseded, or
        simply the newest of several packets) or, per-issue supersession
        being what it is, may even point at the RIGHT issue for the
        wrong reason. Only a cell with no work claim at all yet (a
        pre-backfill row) falls back to that assignment read.
        """

        if self._leases is None:
            return None
        claim = WorkClaims(self._database, events=self._events).current_for_cell(
            cell_id
        )
        if claim is not None:
            issue_id = claim.issue_id
        else:
            row = self._database.execute(
                "SELECT issue_id FROM lead_assignments "
                "WHERE cell_id = ? AND session_id = ? AND state != 'superseded' "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (cell_id, session_id),
            ).fetchone()
            if row is None:
                return None
            issue_id = str(row["issue_id"])
        for lease in self._leases.active(project_key):
            if lease.issue_id != issue_id:
                continue
            owner = lease.cleanup_owner
            if lease.state != "reclaiming" or not owner:
                return None
            try:
                self._leases.release_cleanup(
                    lease.lease_id,
                    owner=owner,
                    reason=_DEAD_LEAD_BINDING_REASON,
                )
            except CleanupBlocked:
                # The claim moved under us; whoever holds it now owns
                # the outcome and nothing here overrides them.
                return None
            return lease.lease_id
        return None


def _managed_claude_process_lines(session_id: str) -> list[str] | None:
    """The ``ps`` lines of managed ``claude`` processes for one session.

    The single measurement and the single matching predicate both
    :func:`live_claude_argv` and :func:`managed_claude_worker_alive`
    read, so the argv the trust gate compares and the liveness the
    dead-lead sweep decides on can never disagree about what "the
    managed worker for this session" means. ``None`` means the
    measurement itself failed (``ps`` unavailable, denied, or timed
    out) and is therefore no evidence at all — distinct from an empty
    list, which is a successful ``ps`` that found nothing.
    """

    try:
        listing = subprocess.run(
            ["ps", "-axo", "args="],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return [
        line.strip()
        for line in listing.splitlines()
        if session_id in line
        and "claude" in line
        and (" --resume " in line or " --session-id " in line)
        and "ps -axo" not in line
    ]


def live_claude_argv(session_id: str) -> list[str]:
    """The live ``claude`` process argv for one exact session.

    Read as an argv vector at trust-gate time so a settings JSON token
    containing spaces stays one token. Zero or two matching processes
    both return an empty argv — the gate then fails closed rather than
    guessing.
    """

    matches: list[list[str]] = []
    for process in psutil.process_iter(["cmdline"]):
        try:
            argv = [str(token) for token in (process.info["cmdline"] or [])]
        except (psutil.AccessDenied, psutil.NoSuchProcess, psutil.ZombieProcess):
            continue
        if (
            session_id in argv
            and any(flag in argv for flag in ("--resume", "--session-id"))
            and any("claude" in Path(token).name.lower() for token in argv[:2])
        ):
            matches.append(argv)
    if len(matches) != 1:
        return []
    return matches[0]


def managed_claude_worker_alive(session_id: str) -> bool | None:
    """Tri-state: is this session's managed ``claude`` root process up?

    INFRA-198 (observed live): cmux workspace C39EBCDC / surface
    F5B1BD55 still EXISTED while ``claude --resume 9b539c86`` had
    exited with "No conversation found", leaving a bare shell prompt in
    the pane. A surface-existence probe therefore proves nothing about
    the worker: the seat was alive by that measure and dead in fact, so
    the per-tick sweep never retired it and ``start-lane`` reported
    ``already_running`` for a corpse. A seat is live only when its
    exact managed Claude root process for that exact session is live.

    :func:`live_claude_argv` cannot answer this, because it collapses
    "no such process" and "the measurement failed or was ambiguous"
    into the same empty list. Retirement destroys durable state, so it
    needs those kept apart:

    * ``True``  — ``ps`` succeeded and exactly one managed ``claude``
      process carries this session id. Definitively alive.
    * ``False`` — ``ps`` succeeded and ZERO matched. This is the only
      definitive absence, and the only answer a caller may retire on.
    * ``None``  — unknown, THEREFORE TREAT AS ALIVE. Either ``ps``
      raised (``OSError``/``SubprocessError``), or two or more
      processes matched and no single root can be identified. Retiring
      on an unknown would tear down healthy seats every time ``ps``
      hiccups — on every tick, across every seat at once — so an
      unknown must always fail closed toward leaving the seat alone.
    """

    matches = _managed_claude_process_lines(session_id)
    if matches is None:
        return None
    if len(matches) == 1:
        return True
    if not matches:
        return False
    return None


def _managed_hooks_disabled(database: Database, binding: CmuxBinding) -> bool:
    """Whether this seat's newest managed launch record proves a MANAGED
    launch (``CMUX_CLAUDE_HOOKS_DISABLED=1``) for its exact generation
    (INFRA-263 reopened) -- read from the durable ``managed_launches``
    row, never from the live argv."""

    if binding.cell_id is None or binding.session_id is None:
        return False
    launch = newest_launch(
        database,
        cell_id=str(binding.cell_id),
        session_id=str(binding.session_id),
        generation=int(binding.generation),
    )
    return launch is not None and launch.hooks_disabled_env == "1"


class TrustWatchExpired(RuntimeError):
    """INFRA-300: the shared deadline passed before the gate's bounded
    read or press could run (or complete); no key was sent."""


class TrustWatchRefused(RuntimeError):
    """INFRA-300: the caller's effect guard refused the gate's final
    boundary (the restore's frozen identity no longer holds); no key
    was sent."""


class SeatReadiness(Protocol):
    """A two-phase seat readiness proof for ``ChannelTrustConfirmer.
    confirm_seat`` (INFRA-319, Sol correction C10 round 4).

    ``attribution`` returns the awaitable that reads cmux's own
    per-surface process attribution for the seat's workspace -- the one
    external call the proof needs -- and ``prove`` is the synchronous,
    calling-thread judgement over that attribution (its database and
    process-table work). The gate owns the clock: at its watch poll the
    attribution is awaited under the shared deadline's remaining budget
    (so cancellation lands in it and a timeout reaps it), and at its
    final and press boundaries it runs through the gate's bounded
    helper-thread runner exactly like the final live read. A plain
    ``Callable[[], bool]`` remains accepted as a one-phase proof.
    """

    def attribution(self) -> Awaitable[Iterable[object]]: ...

    def prove(self, surfaces: Iterable[object]) -> bool: ...


_Attribution = Callable[[], Awaitable[Iterable[object]]]
_Proof = Callable[[Iterable[object]], bool]


def _two_phase(ready: object) -> tuple[_Attribution, _Proof] | None:
    attribution = getattr(ready, "attribution", None)
    prove = getattr(ready, "prove", None)
    if callable(attribution) and callable(prove):
        return attribution, prove
    return None


async def _readiness_awaited(
    ready: Callable[[], bool] | SeatReadiness | None,
    *,
    budget: float,
) -> bool:
    """The watch-poll readiness proof, under the remaining shared budget."""

    if ready is None:
        return True
    phases = _two_phase(ready)
    if phases is None:
        return bool(ready())  # type: ignore[operator]
    attribution, prove = phases
    if budget <= 0:
        return False
    try:
        # ``wait_for`` cancels and JOINS the attribution on timeout, and
        # an outer cancellation lands here and is propagated: the lookup
        # never outlives the gate's window and is never orphaned.
        surfaces = await asyncio.wait_for(attribution(), timeout=budget)
    except TimeoutError:
        return False
    except Exception:
        surfaces = ()
    return bool(prove(surfaces))


def _readiness_bounded(
    ready: Callable[[], bool] | SeatReadiness | None,
    run_bounded: Callable[[Callable[[], Awaitable[Any]]], Any],
) -> bool:
    """The final/press-boundary readiness proof: the attribution runs
    through the gate's bounded runner (its own short-lived loop on a
    helper thread, cut off at the shared deadline -- a ``TrustWatchExpired``
    propagates exactly as for a slow final read), then the proof itself
    runs on the calling thread."""

    if ready is None:
        return True
    phases = _two_phase(ready)
    if phases is None:
        return bool(ready())  # type: ignore[operator]
    attribution, prove = phases
    try:
        surfaces = run_bounded(attribution)
    except TrustWatchExpired:
        raise
    except Exception:
        surfaces = ()
    return bool(prove(surfaces))


class ChannelTrustConfirmer:
    """Bounded, single-shot channel-trust trigger for one managed seat.

    Sol correction f0a5a403 (packet 4): the
    :class:`~hermes_orchestrator.channel_trust.ChannelTrustGate` was
    previously reachable only through the manually invoked
    ``channel-trust-confirm`` CLI command, so a newly seated trusted
    launch still required a human. This collaborator is composed by
    ``open_runtime`` and injected into :class:`CmuxLeadSeater`, which
    triggers it exactly once for each newly created channel-launched
    binding: one bounded watch for the development-channel dialog on
    the exact bound surface, then one gate evaluation. The gate is
    reused as-is — claim-before-Enter CAS, mismatch refusal, and
    explicit ambiguous outcomes all hold, so repeated or concurrent
    triggers for one launch (this trigger and the CLI included) still
    send at most one Enter. A watcher timeout is an absent dialog, not
    a trust refusal: zero keys and no durable trust receipt.

    Sol correction a9cc6d5f (packet 3): the watch snapshot is only the
    trigger and initial evidence — the gate's ``read_screen``
    collaborator is wired to a live bounded re-read of the exact bound
    surface, so the gate's last-moment verify re-reads that surface
    immediately before the Enter and sends no key when the dialog is
    no longer freshly, uniquely, and identically present.
    """

    def __init__(
        self,
        *,
        database: Database,
        events: EventStore,
        control: ControlOperations,
        port: CmuxControlPort,
        entry_resolver: Callable[[], Path],
        live_argv: Callable[[str], list[str]] | None = None,
        wait_seconds: int = 90,
        poll_seconds: float = 2.0,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._database = database
        self._events = events
        self._control = control
        self._port = port
        self._entry_resolver = entry_resolver
        self._live_argv = live_argv if live_argv is not None else live_claude_argv
        self._wait_seconds = wait_seconds
        self._poll_seconds = poll_seconds
        self._clock = clock if clock is not None else time.monotonic
        self._sleep = sleep if sleep is not None else asyncio.sleep

    async def confirm_seat(
        self,
        binding: CmuxBinding,
        *,
        wait_seconds: int | None = None,
        allow_rebind: bool = True,
        effect_guard: Callable[[], None] | None = None,
        ready: Callable[[], bool] | SeatReadiness | None = None,
    ) -> TrustVerdict | None:
        """Watch for the dialog on the exact bound surface, then run
        one gate evaluation. ``None`` means the dialog never appeared
        within the bounded window — nothing was pressed and no durable
        trust receipt exists; any pressed-or-refused outcome is the
        gate's own :class:`TrustVerdict` with its durable receipt.

        INFRA-300 (Sol correction 01676fe1): ONE elapsed-time deadline,
        ``wait_seconds`` from this call, governs the watch, the gate's
        final live read, the press, and the caller's own registration
        wait. The gate runs on this loop's thread (the sqlite connection
        is single-threaded), so its blocking cmux operations are each
        bounded by the deadline's REMAINING budget and the final read
        boundary re-checks that deadline -- and the caller's
        ``effect_guard`` -- immediately before and after the read. A
        read that outlives the budget, an expired deadline, or a guard
        refusal ends as the gate's own no-key ``final_read_failed``
        refusal and is then raised to the caller as
        :class:`TrustWatchExpired` / :class:`TrustWatchRefused` so the
        outcome is explicit. ``allow_rebind=False`` disables the
        rotation carry-forward and sibling adoption entirely: the caller
        has already proven the anchor for exactly this seat and no other
        seat may be authorized on its behalf. ``ready`` (Sol correction
        ff1fe964, packet 2) is the caller's TRANSIENT readiness -- the
        managed seat process being visible -- which the watch waits for
        within the same budget alongside the dialog, and which the final
        and press boundaries then require; unlike ``effect_guard`` it
        never refuses immediately, because a just-respawned seat is not
        yet in the process table when the respawn RPC returns."""

        if binding.cell_id is None or binding.session_id is None:
            return None
        session_id = str(binding.session_id)
        if self._database.execute(
            "SELECT 1 FROM channel_registrations "
            "WHERE session_id = ? AND state = 'active' LIMIT 1",
            (session_id,),
        ).fetchone() is not None:
            return None
        ref = binding.ref
        # Bounded watch, mirroring the CLI's pattern: the dialog either
        # appears within the window or this trigger does nothing at all.
        budget = self._wait_seconds if wait_seconds is None else wait_seconds
        deadline = self._clock() + max(1, budget)

        def _remaining() -> float:
            return deadline - self._clock()

        screen = ""
        while True:
            try:
                screen = await self._port.read_screen(ref, lines=200)
            except CmuxError:
                screen = ""
            # Attribution can consume the budget; check expiry again after it.
            now = self._clock()
            if (
                "Loading development channels" in screen
                and any(entry in screen for entry in CHANNEL_ENTRIES)
                and await _readiness_awaited(ready, budget=deadline - now)
            ):
                break
            if self._clock() >= deadline:
                return None
            await self._sleep(self._poll_seconds)
        entry_path = self._entry_resolver()
        launch_argv = self._live_argv(session_id)

        # INFRA-208: a managed rotation seats the replacement lead with
        # a new session/surface (and, on a generation bump, a new
        # canonical entry path) — the exact facts the gate below
        # requires to match the anchor exactly. Carry an already-proven
        # anchor forward to this seat's live identity BEFORE the gate
        # runs, so the rotated seat can still auto-confirm; a rotation
        # this trigger never sees (no anchor, or one that already
        # matches) never attempts a rebind. Any refusal — content
        # drift, a still-pending predecessor's prompt evidence, or a
        # concurrent change — is a genuinely new trust decision, not a
        # rotation carry-forward: it is recorded and this call falls
        # through to evaluate() unchanged, so the existing manual-
        # dialog fallback and its receipts stay exactly as they are.
        anchors = ChannelTrustAnchors(self._database, events=self._events)
        canonical_session = str(uuid.UUID(session_id))
        # INFRA-263 (reopened): a MANAGED launch (INFRA-291's
        # ``CMUX_CLAUDE_HOOKS_DISABLED=1``, recorded on the seat's own
        # managed launch row) legitimately lacks the cmux wrapper's
        # injected ``--settings`` pair the pre-INFRA-291 trusted
        # template carried; that durable fact is what lets the rebind
        # recognize the retired pair as the one bounded launch-shape
        # substitution -- never inferred from the argv itself.
        wrapper_settings_retired = _managed_hooks_disabled(self._database, binding)
        active_anchor = anchors.active_for_cell(str(binding.cell_id))
        if not allow_rebind:
            # The caller froze this seat's identity and anchor: any
            # mismatch is the gate's own refusal below, never a
            # carry-forward onto whatever seat is active now.
            pass
        elif active_anchor is not None and (
            active_anchor.session_id != canonical_session
            or active_anchor.surface_uuid != binding.surface_uuid
        ):
            try:
                anchors.rebind(
                    cell_id=str(binding.cell_id),
                    profile_alias=str(binding.profile_alias),
                    entry_path=entry_path,
                    package_root=entry_path.parents[2],
                    channel_entry=CHANNEL_ENTRY,
                    launch_argv_template=launch_argv,
                    workspace_uuid=binding.workspace_uuid,
                    surface_uuid=binding.surface_uuid,
                    session_id=session_id,
                    wrapper_settings_retired=wrapper_settings_retired,
                )
            except Exception as error:
                with suppress(Exception):
                    self._control.record(
                        kind="channel.rebind_refused",
                        project_key=binding.project_key or "",
                        cell_id=str(binding.cell_id),
                        session_id=session_id,
                        result={
                            "error": str(error)[:200],
                            "wrapper_settings_retired": wrapper_settings_retired,
                        },
                        reason=(
                            "CHANNEL REBIND REFUSED: the rotated seat's "
                            "trust anchor could not be carried forward "
                            "automatically; the operator must confirm the "
                            "development-channel dialog manually for this "
                            "seat"
                        ),
                    )
        elif active_anchor is None:
            # INFRA-198 blocker 1 (observed live 2026-09-01):
            # ``start-lane`` created visible harness cell 8369559d with
            # no anchor of its own, and every existing anchor belonged
            # to the development cell — so ``anchor_present`` refused on
            # every attempt with no path to ever succeed. ``capture``
            # records a MANUAL trust event, so nothing here may mint one.
            #
            # What the operator proved is a PROGRAM identity, not a
            # property of a cell, so a sibling cell's already-proven
            # anchor is carried onto this one BEFORE the gate runs.
            # ``adopt`` re-measures every content fact and re-checks the
            # argv against the trusted template, so a drifted or
            # unproven candidate is refused rather than trusted. Exactly
            # as with the rotation carry-forward above, a refusal is a
            # genuinely new trust decision: it is recorded and this call
            # falls through to evaluate() unchanged, leaving the manual-
            # dialog fallback and its receipts as they are.
            #
            # INFRA-187 (reopened): when this project has no proven
            # sibling of its own (a brand-new project's first cell),
            # ``proven_source_cell`` widens to a proven anchor held by an
            # active cell of ANOTHER project — still only ever a
            # candidate name; ``adopt`` decides.
            source_cell_ids = anchors.proven_source_cells(
                binding.project_key or "", exclude_cell_id=str(binding.cell_id)
            )
            last_error: Exception | None = None
            attempted_source_cell_ids: list[str] = []
            for source_cell_id in source_cell_ids:
                attempted_source_cell_ids.append(source_cell_id)
                try:
                    anchors.adopt(
                        source_cell_id=source_cell_id,
                        cell_id=str(binding.cell_id),
                        profile_alias=str(binding.profile_alias),
                        entry_path=entry_path,
                        package_root=entry_path.parents[2],
                        channel_entry=CHANNEL_ENTRY,
                        launch_argv_template=launch_argv,
                        workspace_uuid=binding.workspace_uuid,
                        surface_uuid=binding.surface_uuid,
                        session_id=session_id,
                        wrapper_settings_retired=wrapper_settings_retired,
                    )
                    last_error = None
                    break
                except Exception as error:
                    last_error = error
            if last_error is not None:
                with suppress(Exception):
                    self._control.record(
                        kind="channel.adopt_refused",
                        project_key=binding.project_key or "",
                        cell_id=str(binding.cell_id),
                        session_id=session_id,
                        result={
                            "error": str(last_error)[:200],
                            "source_cell_ids": attempted_source_cell_ids,
                        },
                        reason=(
                            "CHANNEL ADOPT REFUSED: no proven trust anchor "
                            "matched this seat; the operator must confirm "
                            "the development-channel dialog manually"
                        ),
                    )

        boundary_failure: list[Exception] = []

        def _run_bounded(operation: Callable[[], Awaitable[Any]]) -> Any:
            # The gate calls its collaborators synchronously between
            # its durable claim and its completion receipt, while this
            # coroutine's own event loop is blocked inside
            # ``gate.evaluate`` — so each bounded cmux operation runs
            # its own loop on a short-lived helper thread; any failure
            # re-raises into the gate's fail-closed handling. The
            # operation is bounded by the shared deadline's remaining
            # budget: it can never stretch the caller past that deadline,
            # and a cmux child it started is reaped on that timeout.
            budget = _remaining()
            if budget <= 0:
                raise TrustWatchExpired("the shared deadline passed")
            outcome: list[Any] = []
            failure: list[BaseException] = []

            def _runner() -> None:
                try:
                    outcome.append(
                        asyncio.run(asyncio.wait_for(operation(), timeout=budget))
                    )
                except TimeoutError:
                    failure.append(
                        TrustWatchExpired(
                            "the shared deadline passed during a bounded "
                            "cmux operation"
                        )
                    )
                except BaseException as error:
                    failure.append(error)

            worker = threading.Thread(target=_runner, daemon=True)
            worker.start()
            worker.join()
            if failure:
                raise failure[0]
            return outcome[0]

        def _final_boundary_check() -> None:
            # Re-checked immediately before AND after the final read:
            # the deadline, then the caller's frozen-identity guard, then
            # the readiness proof, using the budget left AFTER the guard.
            remaining = _remaining()
            if remaining <= 0:
                raise TrustWatchExpired("the shared deadline passed")
            if effect_guard is not None:
                try:
                    effect_guard()
                except Exception as error:
                    raise TrustWatchRefused(str(error)[:400]) from error
            if not _readiness_bounded(
                ready, _run_bounded
            ):
                raise TrustWatchRefused("the managed seat process is not present")

        def _read_live() -> str:
            # Sol correction a9cc6d5f (packet 3): the gate's
            # last-moment verify re-reads the EXACT bound surface live
            # immediately before the Enter — never the watch snapshot
            # above, which is only the trigger evidence
            # (``screen_text``). A replaced or vanished surface fails
            # this bounded read and the gate then sends no key. Any
            # failure here is recorded so the caller learns WHY no key
            # went out, not just that the gate refused.
            try:
                _final_boundary_check()
                text = str(
                    _run_bounded(lambda: self._port.read_screen(ref, lines=200))
                )
                _final_boundary_check()
            except (TrustWatchExpired, TrustWatchRefused) as error:
                boundary_failure.append(error)
                raise
            return text

        def _press() -> None:
            # The one non-parameterizable Enter; a failure re-raises
            # into the gate's explicit ambiguous-outcome handling. The
            # shared deadline and the caller's frozen-identity guard are
            # re-checked HERE, immediately before the key is started, so
            # nothing that drifted between the final read and the press
            # is confirmed: a refusal at this point sends no key and is
            # recorded by the gate as its fail-closed ambiguous keypress
            # state (the claim stays, no blind retry), while the caller
            # is told the explicit cause.
            try:
                _final_boundary_check()
            except (TrustWatchExpired, TrustWatchRefused) as error:
                boundary_failure.append(error)
                raise
            _run_bounded(lambda: self._port.confirm_channel_dialog(ref))

        gate = ChannelTrustGate(
            self._database,
            self._events,
            anchors,
            self._control,
            _read_live,
            _press,
        )
        verdict = gate.evaluate(
            cell_id=str(binding.cell_id),
            session_id=session_id,
            workspace_uuid=binding.workspace_uuid,
            surface_uuid=binding.surface_uuid,
            profile_alias=str(binding.profile_alias),
            entry_path=entry_path,
            package_root=entry_path.parents[2],
            launch_argv=launch_argv,
            screen_text=screen,
        )
        if boundary_failure and not verdict.confirmed:
            # The gate recorded its own definite no-key refusal
            # (``final_read_failed``); the explicit cause is the
            # caller's to report and act on.
            raise boundary_failure[0]
        return verdict


class ChannelTrustTrigger(Protocol):
    """The seater-facing shape of :class:`ChannelTrustConfirmer`."""

    async def confirm_seat(self, binding: CmuxBinding) -> TrustVerdict | None: ...


def _launch_package_from_frozen(frozen: FrozenReplacementPackage) -> LaunchPackage:
    """A launchable :class:`LaunchPackage` built directly from a
    :class:`FrozenReplacementPackage`'s own fields (INFRA-302) -- the
    fallback used when no ``replacement_package_materializer`` is
    wired. Carries the exact identity (``content_hash``, ``role``,
    ``runtime``, ``model``, ``instructions_path``) preflight froze and
    validated, so command composition and the content-hash a
    provider-session receipt attributes to are always correct; the
    provenance-only fields a full materialization would supply
    (capabilities, required/optional skills, goal) are left at their
    empty defaults."""

    return LaunchPackage(
        content_hash=frozen.content_hash,
        role=frozen.role,
        runtime=frozen.runtime,
        model=frozen.model,
        capabilities=(),
        instructions_path=frozen.instructions_path,
        required_skills=(),
        optional_skills=(),
        goal="",
    )


class CmuxLeadSeater:
    """Ensure each confirmed lead session owns exactly one visible seat.

    Called from the dispatch path once a session is confirmed: a cell
    that already holds an active binding for the same session reuses it
    untouched; otherwise one workspace is created and durably bound. The
    profile alias must still resolve to its exact config directory before
    a seat is created — a vanished profile creates nothing.
    """

    def __init__(
        self,
        *,
        bindings: CmuxSurfaceBindings,
        port: CmuxControlPort,
        project_paths: Mapping[str, Path],
        lane_project_paths: Mapping[tuple[str, str], Path] | None = None,
        prompt_files: Mapping[str, Path] | None = None,
        # INFRA-505: ``project_key -> ProjectConfig.effective_short_id``
        # (see ``CmuxSurfaceReconciler``'s identical parameter above) --
        # a freshly launched lead's title carries the operator's
        # configured short id rather than the bare project key.
        project_short_ids: Mapping[str, str] | None = None,
        profile_dirs: ProfileDirectory,
        auth_probe: Callable[[str], bool] | None = None,
        channel_launch: ChannelLaunchSource | None = None,
        control: ControlOperations | None = None,
        channel_trust: ChannelTrustTrigger | None = None,
        launch_packages: LaunchPackageResolver | None = None,
        worker_generations: WorkerGenerationLookup | None = None,
        provider_sessions: ProviderSessionReceipts | None = None,
        software_revision: str | None = None,
        cohort: CohortResolver | None = None,
        session_acknowledger: SessionAcknowledger | None = None,
        cmux_cli: str | None = None,
        environ: Mapping[str, str] | None = None,
        replacement_packages: ReplacementPackagePreview | None = None,
        replacement_package_materializer: ReplacementPackageMaterializer
        | None = None,
        seat_store: SeatStoreLaunchSeeder | None = None,
        auto_compact_window: int | None = None,
        worker_strict_mcp_config: bool = False,
        seat_credential_prefix: SeatCredentialPrefix | None = None,
        codex_seats: CodexSeatLauncher | None = None,
    ) -> None:
        # Codex seats: seats leased onto a ``provider: codex`` slot launch
        # through ``codex-seat-exec`` instead of ``claude``. ``None`` (no
        # Codex slot configured) leaves every launch exactly as before.
        self._codex_seats = codex_seats
        # INFRA-436: the context ceiling every seat this object
        # launches carries (``CLAUDE_CODE_AUTO_COMPACT_WINDOW``).
        # ``None``/``0`` launch with no ceiling at all -- exactly
        # today's behaviour -- so no existing caller or test needs
        # wiring; production names the policy's ceiling here.
        self._auto_compact_window = auto_compact_window
        # INFRA-556 Token S4: ``config.PolicyConfig
        # .worker_strict_mcp_config`` -- off by default, byte-identical
        # seat launch command -- threaded onto every
        # ``classic_channel_command`` call this seater makes.
        self._worker_strict_mcp_config = worker_strict_mcp_config
        # INFRA-587: cell -> the closed seat-credential wrapper a granted
        # seat's command starts with (``None``: no grant). Unwired, every
        # command is byte-identical to before.
        self._seat_credential_prefix = seat_credential_prefix
        self._bindings = bindings
        self._port = port
        self._replacement_packages = replacement_packages
        self._replacement_package_materializer = replacement_package_materializer
        # INFRA-302: durable carrier for the replacement package a
        # staged visible-takeover freezes at preflight time -- built
        # eagerly (unconditionally, not optional/None-defaulted like
        # every collaborator above) from ``bindings.database``, the
        # SAME database every other durable effect in this class
        # already writes through, so no separate wiring is needed for
        # every existing caller/test to get a real, working freeze/read
        # carrier. Inert for a caller that never wires
        # ``replacement_packages``: nothing is ever frozen, so
        # ``stage``'s drift check never has anything to compare against
        # and the seat composes exactly today's ``_seat_command_parts``
        # output.
        self._frozen_packages = FrozenReplacementPackages(bindings.database)
        self._project_paths = dict(project_paths)
        # INFRA-219 R5b: lane-keyed checkout overrides, so a harness
        # seat/binding never resolves into the development worktree.
        self._lane_project_paths = dict(lane_project_paths or {})
        self._prompt_files = dict(prompt_files or {})
        # INFRA-505: see the constructor parameter's docstring above.
        self._project_short_ids = dict(project_short_ids or {})
        self._profile_dirs = profile_dirs
        # INFRA-406: best-effort seat-store seed at the launch boundary.
        self._seat_store = seat_store
        self._auth_probe = auth_probe
        self._channel_launch = channel_launch
        self._control = control
        self._channel_trust = channel_trust
        # INFRA-215 (role-packages plan Task 3): optional so every
        # existing caller/test that does not pass them is
        # byte-compatible -- a seat with no resolver, or no known
        # worker generation, composes exactly today's ``prompt_files``
        # command.
        self._launch_packages = launch_packages
        self._worker_generations = worker_generations
        # INFRA-215 Slice A: optional so every existing caller/test
        # that does not pass it is byte-compatible -- a seat composed
        # without this collaborator records no provider-session
        # receipt, exactly as before.
        self._provider_sessions = provider_sessions
        # INFRA-215 Slice A (hardening): the immutable, pre-launch
        # software revision that launched this seat -- passed in by
        # the launcher, NEVER sampled from ``runtime_activations``
        # (or anywhere else) inside this module. ``cohort`` resolves
        # the live experiment/variant a receipt attributes a launch
        # to, keyed by project -- ``None`` (unwired) records the
        # explicit ordinary/no-experiment cohort.
        self._software_revision = software_revision
        self._cohort = cohort
        # INFRA-215 Slice A (hardening per re-review of 858a92b):
        # channel trust proves channel REGISTRATION, never a provider-
        # observed Claude session acknowledgement -- this callable is
        # the actual acknowledgement boundary. ``None`` (unwired) means
        # this composer can never record a receipt at all, regardless
        # of how thoroughly the channel/pane proof otherwise succeeds.
        self._session_acknowledger = session_acknowledger
        # INFRA-291 Slice B: same precedence and purpose as
        # ``CmuxSurfaceReconciler._cmux_cli``/``_environ`` -- see
        # ``_managed_launch_env``. ``environ`` defaults to ``{}``
        # (never the real process environment) so an existing caller
        # that does not pass it keeps resolving no
        # ``CMUX_CLAUDE_HOOK_CMUX_BIN`` at all, exactly as before this
        # parameter existed.
        self._cmux_cli = cmux_cli
        self._environ = dict(environ or {})


    async def surface_processes(self, workspace_uuid: str) -> tuple[object, ...]:
        """cmux's own per-surface process attribution for ``workspace_uuid``
        (INFRA-319, Sol correction C09 round 3): the positive, launch-owned
        evidence ``LeadRotation`` requires before a scanned root may become
        a managed launch's recorded incarnation. A plain pass-through of
        ``CmuxControlPort.workspace_processes`` on the seater's own port.
        """

        return tuple(await self._port.workspace_processes(workspace_uuid))
    def _resolve_launch_package(self, cell_id: str) -> LaunchPackage | None:
        """The bound role package for ``cell_id``'s current generation.

        See ``CmuxSurfaceReconciler._resolve_launch_package`` for the
        exact same fallback/fail-closed contract.
        """

        if self._launch_packages is None or self._worker_generations is None:
            return None
        generation = self._worker_generations(cell_id)
        if generation is None:
            return None
        return self._launch_packages(cell_id, generation)

    async def retire_failed_seat(
        self, *, cell_id: str, session_id: str, reason: str
    ) -> bool:
        """Remove a failed seat's residue, in the safe order -- the ONE
        failed-seat retire path, shared by a failed lead start (INFRA-214)
        and a rotation replacement that never came up (INFRA-579 S6:
        ``rotate-lead --abandon`` and the bounded replacement relaunch).

        INFRA-214 (observed live 2026-09-01): the two failed harness
        starts left TWO dead visible cmux workspaces plus active binding
        residue, so an immediate retry could not start clean. Marking
        only the durable row closed would HIDE that residue rather than
        remove it — the workspace would still be on screen and the
        session's channel config still on disk.

        Only lead rows for EXACTLY ``cell_id`` + ``session_id`` are
        touched (:meth:`CmuxSurfaceBindings.lead_rows_for_session`, which
        needs no staged permit -- an abandoned replacement's seat stays
        findable after its permit is revoked -- and never reaches another
        session's seat at the same cell). Order matters and mirrors the
        established idiom in ``_close_unconfirmed_channel_trust``: close
        each exact workspace FIRST; mark its binding closed only after a
        confirmed close; when the close cannot be confirmed, hold the
        binding RESIDUAL (reason ``<reason>_close_uncertain``; an
        already-residual row records a reclaim attempt) as ownership
        evidence so :class:`CmuxResidualSweep` reclaims the exact surface
        rather than leaking it. Channel configuration is cleaned last,
        once every surface it belongs to is gone. When another session is
        the cell's active lead (a rotation incumbent), its "(retiring)"
        title is restored best-effort.

        Returns True when at least one seat was found and every close was
        confirmed. Never raises: the caller is already on a cleanup path.
        """

        bindings = self._bindings.lead_rows_for_session(cell_id, session_id)
        closed_all = True
        for binding in bindings:
            try:
                await self._port.close_workspace(binding.workspace_uuid)
            except CmuxError:
                closed_all = False
                with suppress(Exception):
                    if binding.state != "residual":
                        self._bindings.mark_residual(
                            binding.binding_id,
                            reason=f"{reason}_close_uncertain",
                        )
                    else:
                        self._bindings.record_residual_reclaim_attempt(
                            binding.binding_id,
                            reason=f"{reason}_close_uncertain",
                        )
                continue
            with suppress(Exception):
                self._bindings.mark_closed(binding.binding_id, reason=reason)
        # Sol correction d85c374d: cleanup is GATED on the surface
        # actually being gone. An unconfirmed close may have left the
        # workspace alive, and a live surface stripped of its channel
        # configuration is worse than the residue itself: it survives
        # on screen with no way to reach it, and the residual binding
        # that reconciliation relies on can no longer be resolved.
        # Holding the configuration keeps the surface reclaimable.
        #
        # With NO binding there is no surface to retain, so the orphaned
        # configuration is safe -- and correct -- to remove.
        if self._channel_launch is not None and closed_all:
            with suppress(Exception):
                self._channel_launch.cleanup(session_id)
        incumbent = self._bindings.active_lead(cell_id)
        if incumbent is not None and incumbent.session_id != session_id:
            with suppress(Exception):
                await self._port.rename_workspace(
                    incumbent.workspace_uuid, self._plain_seat_title(incumbent)
                )
        return bool(bindings) and closed_all

    async def adopt_prior_seat(
        self,
        *,
        project_key: str,
        cell_id: str,
        session_id: str,
        profile_alias: str,
        ref: CmuxSurfaceRef,
        seat_pid: int | None,
        resume_command: str | None = None,
    ) -> CmuxBinding:
        """Restore capability and classic-seat authentication for an
        ALREADY-live prior Builder seat, without launching anything
        (INFRA-303, Sol correction 0bbc3600 C03).

        A dedicated method rather than teaching :meth:`ensure`'s reuse
        branch to special-case adoption: ``ensure`` reuse is the
        ordinary fast path for every already-active seat (a routine
        redispatch, a rotation preflight, ...) and must stay a cheap,
        non-verifying lookup — re-running full config/capability
        verification on every one of those calls would be needless
        work and a needless new way for an otherwise-healthy running
        seat to start refusing. Adoption is a ONE-TIME transition (it
        only ever runs from ``cells._adopt_prior_seat``, itself gated
        to run once per recovered seat, before any cell exists for
        it), so it gets its own explicit, heavier seam.

        The cell's surface binding is looked up (never created here —
        the caller binds it via ``CmuxSurfaceBindings.bind_lead``
        first; ``ref`` is only cross-checked as defense in depth) and
        then this records exactly what :func:`_activate_lead_seat`
        plus ``record_classic`` record for a brand-new classic seat —
        EXCEPT the launch itself: no workspace is created, no resume
        command is sent, and the channel config is never regenerated
        (the surviving sidecar already loaded its OWN original config
        into memory; a fresh ``generate()`` would mint a NEW capability
        token the sidecar has never seen and can never present).

        1. The on-disk channel config for this exact identity is
           verified field-for-field (``channel_restore.config_matches``)
           — refused when it is missing, unreadable, or names another
           cell/session/profile/generation/entry.
        2. The capability DB row is restored from the surviving token
           file (``ChannelLaunchSource.adopt_capability``) without
           rotating the token.
        3. Classic-seat evidence is recorded (``record_classic``) and
           one ``managed_launches`` row is written carrying the LIVE
           ``seat_pid`` — the same durable proof an ordinary launch
           leaves, so ``_managed_hooks_disabled`` reads back a managed
           launch for this generation.

        Raises :class:`PriorSeatUnrestorable` — with nothing but the
        surface binding itself left durable — when any restoration
        step fails. Only ever called for a classic seat (C06: adoption's
        reuse semantics exist for classic dispatch alone).
        """

        binding = self._bindings.active_lead(cell_id)
        if (
            binding is None
            or binding.session_id != session_id
            or binding.workspace_uuid != ref.workspace_uuid
            or binding.surface_uuid != ref.surface_uuid
        ):
            raise PriorSeatUnrestorable(
                "no surface binding names this exact recovered identity"
            )
        if self._channel_launch is None:
            raise PriorSeatUnrestorable(
                "no channel launch source is configured; the surviving "
                "seat's authentication cannot be restored"
            )
        config_path = self._channel_launch.config_path_for(session_id)
        try:
            document = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise PriorSeatUnrestorable(
                f"the surviving channel config is unreadable: {error}"
            ) from error
        # Lazy import: ``channel_restore`` imports ``cmux_surfaces``, so
        # a module-level import here would be circular.
        from hermes_orchestrator.channel_restore import config_matches

        mismatch = config_matches(
            document,
            state_dir=self._channel_launch.state_dir,
            project_key=project_key,
            cell_id=cell_id,
            session_id=session_id,
            profile_alias=profile_alias,
            surface_generation=binding.generation,
            canonical_entry_path=str(self._channel_launch.sidecar_entry),
            capability_path=self._channel_launch.capability_path_for(session_id),
        )
        if mismatch is not None:
            raise PriorSeatUnrestorable(mismatch)
        if not self._channel_launch.adopt_capability(session_id):
            raise PriorSeatUnrestorable(
                "the surviving session's capability token could not be "
                "restored from its own file"
            )
        self._bindings.record_classic(binding.binding_id, session_id)
        try:
            config_dir = self._profile_dirs.config_dir(profile_alias)
        except (KeyError, ValueError) as error:
            raise PriorSeatUnrestorable(
                f"profile {profile_alias!r} does not resolve to a config "
                f"directory: {error}"
            ) from error
        settings_hash = _launch_settings_sha256(config_dir / "settings.json")
        env = _managed_launch_env(
            config_dir,
            cmux_cli=self._cmux_cli,
            environ=self._environ,
            # INFRA-398: the adopted process read its own env at ITS
            # launch; this records what that env was, by the binding's
            # own durable lane -- never a re-derivation.
            lane_role=binding.lane_role,
        )
        with suppress(Exception):
            record_managed_launch(
                self._bindings.database,
                cell_id=cell_id,
                session_id=session_id,
                generation=binding.generation,
                settings_sha256=settings_hash,
                env=env,
                command=resume_command,
                seat_pid=seat_pid,
            )
        return binding

    def _seat_command_parts(
        self,
        *,
        cell_id: str,
        session_id: str,
        classic_command: str | None,
        lane_role: str,
        frozen_package: LaunchPackage | None = None,
    ) -> tuple[str | None, Path | None, str | None, LaunchPackage | None]:
        """The classic command a seat launches (before any channel
        extension) plus the prompt file, model, and launch package it
        resolved to.

        INFRA-215 (role-packages plan Task 3): a seat bound to a role
        package uses its exact materialized instructions/model in
        place of the legacy ``prompt_files`` lookup entirely -- a
        genuinely broken binding (unsupported runtime adapter,
        invalid model, tampered materialized file) raises here rather
        than falling back to the wrong prompt; only "no binding at
        all" reaches the legacy branch. Shared by :meth:`ensure` and
        :meth:`preflight_resume_command` (INFRA-295) so the preflight
        composes exactly what the launch composes.

        ``frozen_package`` (INFRA-302), when given, is used in place of
        :meth:`_resolve_launch_package`'s CURRENT (incumbent) generation
        resolution -- a staged visible-takeover's replacement package,
        already resolved and drift-checked by
        :meth:`_staged_seat_command_parts`, composes through the exact
        same rendering below rather than a parallel code path, so the
        actual launched command is byte-identical in shape to what an
        ordinary bound-package launch would produce.
        """

        if (
            lane_role == REVIEW_LANE_ROLE
            and frozen_package is None
            and classic_command is not None
        ):
            # INFRA-495: a Reviewer launches only on the merger package
            # its caller resolved (``ReviewSeatRecovery`` passes it as
            # ``launch_package``). The worker-generation lookup below can
            # name a stale channel generation's package, and the legacy
            # ``claude-merger.md`` prompt file is not in the classic
            # grammar -- both were the two live refusals.
            raise CmuxBindingConflict(
                "a review-lane seat launches only on its caller-resolved "
                "merger package"
            )
        prompt_file = self._prompt_files.get(lane_role)
        model: str | None = None
        package = (
            frozen_package
            if frozen_package is not None
            else (
                self._resolve_launch_package(cell_id)
                if classic_command is not None
                else None
            )
        )
        if package is not None:
            prompt_file = package.instructions_path
            model = package.model
            classic_command = classic_resume_command(
                session_id,
                resume="--resume" in classic_command,
                prompt_file=prompt_file,
                model=model,
            )
        elif classic_command is not None and self._prompt_files:
            if prompt_file is None:
                raise CmuxBindingConflict(
                    f"no classic lead prompt is configured for lane {lane_role!r}"
                )
            classic_command = classic_resume_command(
                session_id,
                resume="--resume" in classic_command,
                prompt_file=prompt_file,
            )
        return classic_command, prompt_file, model, package

    def _staged_seat_command_parts(
        self,
        *,
        project_key: str,
        cell_id: str,
        session_id: str,
        classic_command: str,
        lane_role: str,
    ) -> tuple[str | None, Path | None, str | None, LaunchPackage | None]:
        """The staged visible-takeover replacement's command, prompt
        file, model, and launch package (INFRA-302) -- resolved from
        the package FROZEN at preflight time
        (:meth:`preflight_resume_command`), never re-derived from the
        cell's CURRENT (incumbent) worker generation the way
        :meth:`_seat_command_parts`'s ordinary ``_resolve_launch_package``
        resolution would (the exact regression this method exists to
        close: see cmux_surfaces.py's INFRA-302 packet 7 correction).

        Refuses with :class:`ReplacementPackageDrift` -- before
        anything launches -- when a LIVE re-resolution of the
        replacement's package (:attr:`_replacement_packages`, the same
        callable :meth:`preflight_resume_command` used) no longer
        names the exact ``content_hash`` that was frozen, or when
        nothing was ever frozen for this ``(cell_id, session_id)`` staged
        takeover while a live resolution now names one. Only when BOTH
        agree on "no package at all" (an unmanaged project with no role
        package configured, consistently, at preflight and now) does
        this fall through to :meth:`_seat_command_parts`'s ordinary
        legacy-prompt-file resolution, unchanged.
        """

        current = self._replacement_packages(project_key, cell_id)
        current_hash = current.content_hash if current is not None else None
        frozen = self._frozen_packages.get(cell_id, session_id)
        frozen_hash = frozen.content_hash if frozen is not None else None
        if current_hash != frozen_hash:
            raise ReplacementPackageDrift(
                f"cell {cell_id!r}'s replacement package for the staged "
                f"takeover drifted: preflight froze {frozen_hash!r}, "
                f"live resolution now names {current_hash!r}; refusing "
                "the staged launch rather than launching or "
                "attributing another package"
            )
        if frozen is None:
            return self._seat_command_parts(
                cell_id=cell_id,
                session_id=session_id,
                classic_command=classic_command,
                lane_role=lane_role,
            )
        if self._replacement_package_materializer is not None:
            try:
                package = self._replacement_package_materializer(
                    project_key, cell_id, frozen.content_hash
                )
            except LaunchPackageError as error:
                raise ReplacementPackageDrift(
                    f"cell {cell_id!r}'s frozen replacement package "
                    f"{frozen.content_hash!r} could not be materialized "
                    f"for the staged takeover: {error}"
                ) from error
        else:
            package = _launch_package_from_frozen(frozen)
        return self._seat_command_parts(
            cell_id=cell_id,
            session_id=session_id,
            classic_command=classic_command,
            lane_role=lane_role,
            frozen_package=package,
        )

    def preflight_resume_command(
        self,
        *,
        project_key: str,
        cell_id: str,
        session_id: str,
        profile_alias: str,
        classic_command: str,
        lane_role: str = "development",
    ) -> str:
        """Compose -- and validate against the shared bound -- the EXACT
        managed resume command :meth:`ensure` would store for this seat,
        WITHOUT allocating anything (INFRA-295).

        Runs before a rotation reserves a profile, starts a replacement
        session, or transfers the cell (``cells.rotate``'s ``preflight``
        hook). It resolves the same launch package, prompt, model,
        channel config path (``config_path_for`` -- never ``generate``,
        which writes), and managed env the real launch resolves, then
        :func:`compose_managed_resume_command` validates the result.
        Raises :class:`cmux.RespawnCommandRefused` (or the composition's
        own refusal) with nothing durable changed -- no profile, session,
        or binding is ever reserved here, on refusal or success alike.

        INFRA-302: on SUCCESS only, the resolved replacement package (if
        any) is frozen -- once -- as the exact identity a later staged
        visible-takeover launch (:meth:`stage`) must consume; see
        :class:`~hermes_orchestrator.launch_packages.
        FrozenReplacementPackages`. This is content-addressed
        attribution bookkeeping, never a reservation: it allocates no
        profile, session, or binding, and a refused preflight freezes
        nothing.

        INFRA-302 packet 5: a REPEAT preflight for the same
        ``(cell_id, session_id)`` never silently overwrites an
        already-frozen row. When the live resolution here disagrees
        with what is already frozen, this checks whether a staged seat
        already exists for this exact session
        (``CmuxSurfaceBindings.lead_seat_for``): if it does, the
        frozen identity was already LAUNCHED, so this raises
        :class:`ReplacementPackageDrift` -- exactly the refusal
        :meth:`stage` itself would raise -- and leaves the frozen row
        and the running seat completely untouched. With nothing staged
        yet, the stale row is a harmless leftover from an earlier,
        never-launched preflight and is superseded (``force=True``).
        """

        if (
            _CLASSIC_COMMAND.fullmatch(classic_command) is None
            or session_id not in classic_command
        ):
            raise CmuxBindingConflict(
                "only the sanitized classic command for this exact "
                "session may run in a lead seat"
            )
        if lane_role == REVIEW_LANE_ROLE:
            # INFRA-495: this preflight previews the IMPLEMENTER package
            # a Builder rotation binds; a Reviewer is never rotated here
            # (``start-lane --lane review`` relaunches it on its merger
            # package), so composing one would be the wrong package.
            raise CmuxBindingConflict(
                "the review lane is relaunched by start-lane --lane review, "
                "never through a Builder rotation preflight"
            )
        if self._codex_seats is not None and self._codex_seats.is_codex(
            profile_alias
        ):
            # Codex seats: the stored command is ``codex-seat-exec``,
            # which resolves prompt, model and native session at exec
            # time -- composed and validated here, nothing written.
            codex_home = self._profile_dirs.config_dir(profile_alias)
            try:
                codex_command = self._codex_seats.command(
                    seat_session=session_id, codex_home=codex_home
                )
            except ValueError as error:
                raise CmuxBindingConflict(str(error)) from error
            return compose_managed_resume_command(
                codex_command,
                session_id,
                _managed_launch_env(
                    codex_home,
                    cmux_cli=self._cmux_cli,
                    environ=self._environ,
                    lane_role=lane_role,
                ),
            )
        # The REPLACEMENT generation's package -- what ``bind_seat`` will
        # bind after the transfer -- never the incumbent generation's
        # (``_seat_command_parts`` resolves the cell's CURRENT binding,
        # which is the seat being rotated away). With no package binder
        # wired the replacement launches the legacy prompt file, exactly
        # as ``ensure`` does for an unbound seat.
        prompt_file: Path | None
        model: str | None
        preview: LaunchPackagePreview | None = None
        if self._replacement_packages is not None:
            preview = self._replacement_packages(project_key, cell_id)
            if preview is not None:
                prompt_file, model = preview.instructions_path, preview.model
            else:
                prompt_file, model = self._prompt_files.get(lane_role), None
        else:
            prompt_file, model = self._prompt_files.get(lane_role), None
        if self._prompt_files and prompt_file is None:
            raise CmuxBindingConflict(
                f"no classic lead prompt is configured for lane {lane_role!r}"
            )
        command = classic_resume_command(
            session_id, resume=True, prompt_file=prompt_file, model=model
        )
        config_path_for = getattr(self._channel_launch, "config_path_for", None)
        if self._channel_launch is not None and config_path_for is not None:
            command = classic_channel_command(
                session_id,
                resume="--resume" in command,
                channel_config=Path(config_path_for(session_id)),
                prompt_file=prompt_file,
                model=model,
                strict=self._worker_strict_mcp_config,
            )
        config_dir = self._profile_dirs.config_dir(profile_alias)
        env = _managed_launch_env(
            config_dir,
            cmux_cli=self._cmux_cli,
            environ=self._environ,
            lane_role=lane_role,
            auto_compact_window=self._auto_compact_window,
        )
        command = with_seat_credential(
            self._seat_credential_prefix, cell_id, command
        )
        composed = compose_managed_resume_command(command, session_id, env)
        # INFRA-302: resolved and validated (everything above raises on
        # refusal before reaching here) -- frozen NOW, once, so the
        # staged takeover's actual launch (``stage``) consumes this
        # exact replacement package rather than re-resolving the cell's
        # (by-then-still-incumbent) current generation. A preview-less
        # preflight (no package binder wired, or no package configured
        # for this project) freezes nothing -- the staged launch falls
        # back to its own ordinary (legacy) resolution unchanged.
        if preview is not None:
            existing = self._frozen_packages.get(cell_id, session_id)
            force = False
            if existing is not None and existing.content_hash != preview.content_hash:
                if self._bindings.lead_seat_for(cell_id, session_id) is not None:
                    raise ReplacementPackageDrift(
                        f"cell {cell_id!r}'s replacement package for the "
                        f"staged takeover already launched under "
                        f"{existing.content_hash!r}; live resolution now "
                        f"names {preview.content_hash!r}; refusing to "
                        "replace the frozen identity of an already-staged "
                        "seat"
                    )
                force = True
            self._frozen_packages.freeze(
                cell_id=cell_id,
                session_id=session_id,
                project_key=project_key,
                role=preview.role,
                preview=preview,
                force=force,
            )
        return composed

    async def ensure(
        self,
        *,
        project_key: str,
        cell_id: str,
        session_id: str,
        profile_alias: str,
        issue_id: str | None = None,
        classic_command: str | None = None,
        lane_role: str = "development",
        launch_package: LaunchPackage | None = None,
    ) -> CmuxBinding | None:
        """Seat ``session_id`` in ``cell_id``'s one visible workspace.

        ``launch_package`` (INFRA-495) is an already-materialized role
        package the CALLER resolved for this exact launch. It composes
        through :meth:`_seat_command_parts`'s ``frozen_package`` seam --
        the same rendering and the same command grammar a bound package
        gets -- in place of the cell's CURRENT worker generation's
        binding. The managed review lane needs this: a Reviewer's merger
        package is keyed by its reviewer CHANNEL generation, never by
        the seat cell's worker generation, so resolving "the cell's
        current generation" launched whatever package (or none) that
        unrelated key happened to name. It is refused without a classic
        command (nothing to extend) before any workspace exists.
        """

        if launch_package is not None and classic_command is None:
            raise CmuxBindingConflict(
                "a launch package extends only a classic seat command"
            )
        self._admit(classic_command, session_id=session_id, profile_alias=profile_alias)
        existing = self._bindings.active_lead(cell_id)
        if existing is not None:
            if existing.session_id == session_id:
                return await self._reuse(existing, issue_id, classic_command)
            # The cell rotated to a new session: the old seat's exact
            # workspace is closed and its binding retired before any
            # replacement carries the new identity.
            await self._retire_rotated_seat(existing)
        return await self._launch(
            project_key=project_key,
            cell_id=cell_id,
            session_id=session_id,
            profile_alias=profile_alias,
            issue_id=issue_id,
            classic_command=classic_command,
            lane_role=lane_role,
            activate=True,
            launch_package=launch_package,
        )

    async def stage(
        self,
        *,
        project_key: str,
        cell_id: str,
        session_id: str,
        profile_alias: str,
        issue_id: str | None = None,
        classic_command: str | None = None,
        lane_role: str = "development",
    ) -> CmuxBinding | None:
        """Stage ``session_id``'s VISIBLE replacement seat beside the cell's
        still-active incumbent (INFRA-302 operator correction).

        The seat is created as the write-ahead residual binding and left
        there: the cell transfer promotes it (:meth:`CmuxSurfaceBindings.
        swap_within`) and only after that commit is the incumbent's
        workspace closed (:meth:`close_retired`). Idempotent on the exact
        staged -- or already promoted -- seat for this session. With no
        active incumbent seat at all there is nothing to overlap, and
        the replacement is seated directly."""

        self._admit(classic_command, session_id=session_id, profile_alias=profile_alias)
        existing = self._bindings.lead_seat_for(cell_id, session_id)
        if existing is not None:
            reused = await self._reuse(existing, issue_id, classic_command)
            # INFRA-281 correction: a retried stage() (e.g. after a
            # refused transfer resets the incumbent's title back to
            # plain, lead_rotation.py's own recovery path) takes this
            # early-return branch and must relabel exactly like a
            # fresh stage -- both labels are re-derived from the
            # current staged/active binding pair every time, not just
            # on first launch.
            await self._apply_stage_phase_labels(cell_id, reused)
            return reused
        incumbent = self._bindings.active_lead(cell_id)
        try:
            staged = await self._launch(
                project_key=project_key,
                cell_id=cell_id,
                session_id=session_id,
                profile_alias=profile_alias,
                issue_id=issue_id,
                classic_command=classic_command,
                lane_role=lane_role,
                activate=incumbent is None,
                staged=True,
            )
        except Exception:
            # The replacement never staged. A prior stage of this same
            # rotation may have left the incumbent "(retiring)", which
            # no longer describes anything in flight -- best-effort
            # restore its plain title before the failure propagates.
            if incumbent is not None:
                with suppress(Exception):
                    await self._port.rename_workspace(
                        incumbent.workspace_uuid, self._plain_seat_title(incumbent)
                    )
            raise
        if staged is not None:
            # INFRA-281 correction eebec598 packet 4: the fresh stage
            # labels through the same helper as the reused one above.
            await self._apply_stage_phase_labels(cell_id, staged)
        return staged

    async def close_retired(self, retired: CmuxBinding) -> bool:
        """Close a taken-over incumbent's workspace after the transfer
        committed. An unconfirmed close leaves the row residual for the
        residual sweep; returns whether cmux confirmed the close.

        INFRA-281 correction eebec598: before closing, the retiring
        pane is checked by :func:`_draft_close_hold` (shared with
        :class:`CmuxResidualSweep`). A staged draft, or a screen that
        cannot be read, HOLDS the close: nothing is closed, the binding
        stays 'residual' with a ``takeover_draft_pending`` /
        ``takeover_draft_unverified`` receipt, and ``LeadRotation``
        keeps reporting ``incumbent_close_pending=True`` with that hold
        until an operator submits or clears the draft in the retiring
        pane and rotate-lead is rerun (or the sweep ticks). A cmux
        close denial journals the shared numbered
        ``retired_surface_close_failed:<n>`` receipt, so the binding's
        latest reason always names the current blocker."""

        if await _draft_close_hold(self._port, self._bindings, retired) is not None:
            return False
        try:
            await self._port.close_workspace(retired.workspace_uuid)
        except CmuxError:
            with suppress(Exception):
                self._bindings.record_residual_reclaim_attempt(
                    retired.binding_id,
                    reason=_next_close_fail_reason(
                        self._bindings.database, retired.binding_id
                    ),
                )
            return False
        self._bindings.mark_closed(retired.binding_id, reason="takeover_retired")
        if self._channel_launch is not None and retired.session_id:
            with suppress(Exception):
                self._channel_launch.cleanup(retired.session_id)
        return True

    def _plain_seat_title(self, binding: CmuxBinding) -> str:
        """The un-suffixed operator title (INFRA-505) for ``binding``'s
        own project/lane, resolved through this seater's configured
        short-id map exactly like a fresh launch's title (INFRA-281)."""

        project_key = binding.project_key or ""
        short_id = self._project_short_ids.get(project_key, project_key)
        return seat_workspace_title(short_id, binding.lane_role)

    async def relabel_promoted(self, binding: CmuxBinding) -> None:
        """Best-effort: restore the plain operator title once a staged
        visible-takeover's replacement is promoted to active (INFRA-281).

        Called by ``LeadRotation._completion_report`` right after
        ``cells.rotate`` commits the transfer -- ``binding`` is the
        SAME row, now active, that ``stage`` left labeled "(starting
        replacement)". A rename failure here is cosmetic only and must
        never fail or retry the rotation that already committed."""

        with suppress(Exception):
            await self._port.rename_workspace(
                binding.workspace_uuid, self._plain_seat_title(binding)
            )

    def _admit(
        self, classic_command: str | None, *, session_id: str, profile_alias: str
    ) -> None:
        # The pane runs exactly the sanitized native TUI command for
        # this exact session; anything else is refused before any
        # workspace exists.
        if classic_command is not None and (
            _CLASSIC_COMMAND.fullmatch(classic_command) is None
            or session_id not in classic_command
        ):
            raise CmuxBindingConflict(
                "only the sanitized classic command for this exact "
                "session may run in a lead seat"
            )
        if self._auth_probe is not None and not self._auth_probe(profile_alias):
            # The probe is a read-only `claude auth status` under the
            # leased profile's exact CLAUDE_CONFIG_DIR: it never starts
            # an OAuth flow, and anything short of a logged-in
            # first-party Max account refuses the seat before creation.
            raise SeatAuthRefused(
                f"profile {profile_alias!r} did not prove the intended "
                "first-party Max account"
            )

    async def _apply_stage_phase_labels(
        self, cell_id: str, staged: CmuxBinding
    ) -> None:
        """Best-effort: derive the INFRA-281 rotation-phase labels from
        ``cell_id``'s current staged/active binding pair -- the staged
        successor '(starting replacement)', the active incumbent
        '(retiring)'. The ONE place both labels are applied: a fresh
        :meth:`stage` calls it right after its launch, and a reused one
        (a retry after a refused transfer restored the incumbent's plain
        title, or a rerun after a restart) calls it again, so the labels
        always re-derive from durable state.

        A no-op once ``staged`` is no longer residual (it was promoted,
        or never staged): there is no longer a replacement beside an
        incumbent. Purely cosmetic, like every other rename in this
        class -- never fails or blocks the caller."""

        if staged.state != "residual":
            return
        incumbent = self._bindings.active_lead(cell_id)
        if incumbent is not None and incumbent.binding_id != staged.binding_id:
            with suppress(Exception):
                await self._port.rename_workspace(
                    incumbent.workspace_uuid,
                    seat_phase_title(self._plain_seat_title(incumbent), RETIRING_PHASE),
                )
        with suppress(Exception):
            await self._port.rename_workspace(
                staged.workspace_uuid,
                seat_phase_title(
                    self._plain_seat_title(staged), STARTING_REPLACEMENT_PHASE
                ),
            )

    async def _reuse(
        self, existing: CmuxBinding, issue_id: str | None, classic_command: str | None
    ) -> CmuxBinding:
        await self._show_issue(existing, issue_id)
        if (
            classic_command is not None
            and self._channel_launch is not None
            and self._channel_trust is not None
        ):
            # A prior activation may have bound the pane before its
            # trust check could confirm. Recovery reuses the pane and
            # retries that bounded transition; registered sessions
            # return immediately in ChannelTrustConfirmer.
            with suppress(Exception):
                await self._channel_trust.confirm_seat(existing)
        return existing

    async def _launch(
        self,
        *,
        project_key: str,
        cell_id: str,
        session_id: str,
        profile_alias: str,
        issue_id: str | None,
        classic_command: str | None,
        lane_role: str,
        activate: bool,
        staged: bool = False,
        launch_package: LaunchPackage | None = None,
    ) -> CmuxBinding | None:
        # Any unresolved residual workspace or interrupted write-ahead
        # activation for this cell must be confirmed closed, lost, or
        # aborted first — a replacement seat while a prior workspace is
        # still owned-but-unresolved would let one cell operate two live
        # seats. A cmux failure here propagates and refuses the seat; the
        # unresolved evidence keeps blocking hibernation.
        await _resolve_residual_bindings(
            self._port,
            self._bindings,
            self._bindings.residual_for_cell(cell_id),
        )
        await _resolve_pending_intents(
            self._port,
            self._bindings,
            self._bindings.pending_intents_for_cell(cell_id),
        )
        # INFRA-396 (critique I-1): the lane-keyed checkout override the
        # constructor has stored since INFRA-219 R5b and nothing ever
        # read. Without it EVERY lane resolved to the development
        # lead's ``lead_cwd``, so a managed Reviewer would have opened
        # ``claude --dangerously-skip-permissions`` inside the Builder's
        # live worktree. Development is unaffected: no ``development``
        # key is ever put in this mapping, so it falls through to the
        # exact same ``_project_paths`` lookup as before.
        cwd = self._lane_project_paths.get(
            (project_key, lane_role), self._project_paths.get(project_key)
        )
        if cwd is None:
            return None
        try:
            config_dir = self._profile_dirs.config_dir(profile_alias)
        except (KeyError, ValueError):
            return None
        if self._codex_seats is not None and self._codex_seats.is_codex(
            profile_alias
        ):
            return await self._launch_codex(
                project_key=project_key,
                cell_id=cell_id,
                session_id=session_id,
                profile_alias=profile_alias,
                issue_id=issue_id,
                classic_command=classic_command,
                lane_role=lane_role,
                activate=activate,
                staged=staged,
                launch_package=launch_package,
                cwd=cwd,
                codex_home=config_dir,
            )
        if (staged and classic_command is not None
                and classic_command.startswith("claude --session-id ")):
            canonical_session = str(uuid.UUID(session_id))
            transcripts = [path for path in config_dir.glob(
                f"projects/*/{canonical_session}.jsonl"
            ) if path.is_file() and path.stat().st_size > 0]
            if len(transcripts) > 1:
                raise CmuxBindingConflict(
                    "multiple transcripts match the staged replacement"
                )
            if transcripts:
                prior = self._bindings.database.execute(
                    "SELECT 1 FROM managed_launches m JOIN cmux_surface_bindings b "
                    "ON b.cell_id=m.cell_id AND b.session_id=m.session_id "
                    "AND b.generation=m.generation WHERE b.cell_id=? "
                    "AND b.session_id=? AND b.profile_alias=? "
                    "AND b.state IN ('closed','lost') LIMIT 1",
                    (cell_id, canonical_session, profile_alias),
                ).fetchone()
                if prior is None:
                    raise CmuxBindingConflict(
                        "replacement transcript has no exact managed ownership"
                    )
                # Preserve the exact identity and frozen package; only choose
                # resume instead of attempting to create an existing session.
                classic_command = classic_command.replace(
                    "claude --session-id ", "claude --resume ", 1,
                )
        # Sol correction b4b545f3 (v5): the fakechat seat-command
        # substitution is retired — the harness-control channel launch
        # below is the one production extension path for a classic
        # seat, with the documented plain-classic fallback.
        channel_launched = False
        if (
            staged
            and self._replacement_packages is not None
            and classic_command is not None
        ):
            # INFRA-302: a staged visible-takeover's replacement command
            # is composed from the package FROZEN at preflight time,
            # never ``_seat_command_parts``'s ordinary
            # ``_resolve_launch_package`` -- which would resolve the
            # cell's CURRENT (incumbent) worker generation, the exact
            # regression this method closes. Refuses outright, before
            # ``port.create_workspace`` is ever called below, on drift.
            classic_command, prompt_file, model, package = (
                self._staged_seat_command_parts(
                    project_key=project_key,
                    cell_id=cell_id,
                    session_id=session_id,
                    classic_command=classic_command,
                    lane_role=lane_role,
                )
            )
        else:
            classic_command, prompt_file, model, package = self._seat_command_parts(
                cell_id=cell_id,
                session_id=session_id,
                classic_command=classic_command,
                lane_role=lane_role,
                frozen_package=launch_package,
            )
        if classic_command is not None and self._channel_launch is not None:
            # Channel attachment for the new pane: the session-scoped
            # config and capability are generated under the private
            # state directory and only the sanitized extension grammar
            # can carry them. A launcher failure still falls back to
            # the plain classic command — a seat without its channel
            # drains through the Stop-hook poll — but never silently:
            # one durable, actionable channel.blocked receipt records
            # exactly why the channel is absent.
            try:
                config = self._channel_launch.generate(
                    project_key=project_key,
                    cell_id=cell_id,
                    session_id=session_id,
                    profile_alias=profile_alias,
                    generation=self._bindings.next_lead_generation(cell_id),
                )
                classic_command = classic_channel_command(
                    session_id,
                    resume="--resume" in classic_command,
                    channel_config=config,
                    prompt_file=prompt_file,
                    model=model,
                    strict=self._worker_strict_mcp_config,
                )
                channel_launched = True
            except Exception as error:
                if self._control is not None:
                    with suppress(Exception):
                        self._control.record(
                            kind="channel.blocked",
                            project_key=project_key,
                            cell_id=cell_id,
                            session_id=session_id,
                            result={"launcher_error": str(error)[:200]},
                            reason=(
                                "the channel config could not be "
                                "generated for this seat; the lead "
                                "runs channel-less on the Stop-hook "
                                "drain until hooks or the sidecar "
                                "build are repaired"
                            ),
                        )
        # INFRA-215 Slice A (hardening per independent review of
        # d5d44af): the live experiment/variant cohort is resolved and
        # FROZEN here -- strictly BEFORE the launch itself
        # (``_activate_lead_seat`` below) -- never re-resolved at the
        # trust-confirmation/receipt point. A concurrent attribution
        # change after this point can never be stamped onto this
        # launch's eventual receipt.
        frozen_experiment_id, frozen_variant_id = _resolved_cohort(
            self._cohort, project_key
        )
        # Critique B1 of correction 57590d49: pre-allocated, named by the
        # seat-credential wrapper and recorded as this launch's row id.
        launch_id = uuid.uuid4().hex
        bound = await _activate_lead_seat(
            self._port,
            self._bindings,
            project_key=project_key,
            cwd=cwd,
            config_dir=config_dir,
            cell_id=cell_id,
            session_id=session_id,
            profile_alias=profile_alias,
            lane_role=lane_role,
            short_id=self._project_short_ids.get(project_key, project_key),
            command=with_seat_credential(
                self._seat_credential_prefix,
                cell_id,
                classic_command,
                launch_id=launch_id,
            ),
            cmux_cli=self._cmux_cli,
            environ=self._environ,
            activate=activate,
            seed_seat=self._seat_store,
            auto_compact_window=self._auto_compact_window,
            launch_id=launch_id,
        )
        if classic_command is not None:
            self._bindings.record_classic(bound.binding_id, session_id)
        await self._show_issue(bound, issue_id)
        trust_verdict: TrustVerdict | None = None
        if channel_launched and self._channel_trust is not None:
            # Sol correction f0a5a403 (packet 4): one bounded, single-
            # shot trust-gate trigger for the exact newly created
            # channel-launched binding — no manual channel-trust-confirm
            # invocation required. The gate's durable claim CAS keeps
            # concurrent or repeated triggers for this one launch at
            # at most one Enter, and no trigger failure may break the
            # already-bound seat. A seat composed without the
            # collaborator behaves exactly as before.
            with suppress(Exception):
                trust_verdict = await self._channel_trust.confirm_seat(bound)
        # INFRA-215 Slice A (hardened per re-review of 858a92b):
        # pane/workspace creation is NOT a provider acknowledgement,
        # neither is a PRE-launch ``claude auth status`` probe pass
        # (account eligibility only), and NEITHER is a confirmed
        # channel-trust verdict by itself -- that proves the exact MCP/
        # development-channel session REGISTERED, never that the
        # underlying Claude model session was itself provider-
        # acknowledged. Channel trust is a PREREQUISITE, checked first;
        # the receipt is recorded only once
        # :func:`_acknowledge_classic_session` ALSO returns a genuine
        # provider-observed reference (never ``None``, never a mismatch
        # the acknowledger itself detects) -- that reference, not the
        # requested UUID, is what gets persisted. A channel-less launch
        # never records at all.
        channel_trust_confirmed = (
            channel_launched
            and trust_verdict is not None
            and trust_verdict.confirmed
        )
        if package is not None and channel_trust_confirmed:
            acknowledged_session_ref = await _acknowledge_classic_session(
                self._session_acknowledger, session_id
            )
            if acknowledged_session_ref is not None:
                _record_classic_provider_session(
                    self._provider_sessions,
                    cell_id=cell_id,
                    worker_generations=self._worker_generations,
                    package=package,
                    session_ref=acknowledged_session_ref,
                    software_revision=self._software_revision,
                    experiment_id=frozen_experiment_id,
                    variant_id=frozen_variant_id,
                    # INFRA-302 packet 5: a staged visible-takeover's
                    # replacement has no worker generation of its own
                    # yet -- ``worker_generations(cell_id)`` would name
                    # the still-active INCUMBENT's -- so this receipt
                    # is filed under the dedicated staged aggregate,
                    # never the incumbent's, and carried onto the
                    # replacement's own committed generation at the
                    # transfer transition (``_finalize_transfer`` via
                    # ``ProviderSessionReceipts.reattribute_staged``).
                    # INFRA-495: a caller-supplied ``launch_package``
                    # (the review lane's Reviewer) has no worker
                    # generation either until the caller registers the
                    # seat AFTER this launch, so it files under the same
                    # staged aggregate; ``ReviewSeatRecovery._install``
                    # reattributes it at the registration.
                    staged_session_id=(
                        session_id
                        if staged or launch_package is not None
                        else None
                    ),
                )
        return bound

    async def _launch_codex(
        self,
        *,
        project_key: str,
        cell_id: str,
        session_id: str,
        profile_alias: str,
        issue_id: str | None,
        classic_command: str | None,
        lane_role: str,
        activate: bool,
        staged: bool,
        launch_package: LaunchPackage | None,
        cwd: Path,
        codex_home: Path,
    ) -> CmuxBinding:
        """Launch one seat on a Codex slot (Codex seats slice 4).

        The package, prompt and model resolve exactly as a Claude seat's
        do (the same :meth:`_seat_command_parts` /
        :meth:`_staged_seat_command_parts` rules); only the rendering
        differs. The channel config is generated the same way and its
        servers go into the seat's Codex profile. The pane runs
        ``codex-seat-exec``, which is also the stored resume command.

        Claude-only steps are skipped by design: seat-store seeding and
        the seat-credential wrapper (both Claude logins), the
        development-channel trust dialog (Codex has none) and the Claude
        provider-session acknowledgement.
        """

        assert self._codex_seats is not None
        if classic_command is None:
            raise CmuxBindingConflict("a Codex seat launches only with a session")
        if staged and self._replacement_packages is not None:
            _, prompt_file, model, _package = self._staged_seat_command_parts(
                project_key=project_key,
                cell_id=cell_id,
                session_id=session_id,
                classic_command=classic_command,
                lane_role=lane_role,
            )
        else:
            _, prompt_file, model, _package = self._seat_command_parts(
                cell_id=cell_id,
                session_id=session_id,
                classic_command=classic_command,
                lane_role=lane_role,
                frozen_package=launch_package,
            )
        channel_config: Path | None = None
        if self._channel_launch is not None:
            try:
                channel_config = self._channel_launch.generate(
                    project_key=project_key,
                    cell_id=cell_id,
                    session_id=session_id,
                    profile_alias=profile_alias,
                    generation=self._bindings.next_lead_generation(cell_id),
                )
            except Exception as error:
                if self._control is not None:
                    with suppress(Exception):
                        self._control.record(
                            kind="channel.blocked",
                            project_key=project_key,
                            cell_id=cell_id,
                            session_id=session_id,
                            result={"launcher_error": str(error)[:200]},
                            reason=(
                                "the channel config could not be generated "
                                "for this Codex seat; it runs channel-less on "
                                "the Stop-hook drain"
                            ),
                        )
        try:
            command = self._codex_seats.prepare(
                seat_session=session_id,
                codex_home=codex_home,
                instructions_path=prompt_file,
                model=model,
                channel_config=channel_config,
                cwd=cwd,
            )
        except (OSError, ValueError) as error:
            raise CmuxBindingConflict(str(error)) from error
        bound = await _activate_lead_seat(
            self._port,
            self._bindings,
            project_key=project_key,
            cwd=cwd,
            config_dir=codex_home,
            cell_id=cell_id,
            session_id=session_id,
            profile_alias=profile_alias,
            lane_role=lane_role,
            short_id=self._project_short_ids.get(project_key, project_key),
            command=command,
            cmux_cli=self._cmux_cli,
            environ=self._environ,
            activate=activate,
            seed_seat=None,
            auto_compact_window=None,
            launch_id=uuid.uuid4().hex,
        )
        self._bindings.record_classic(bound.binding_id, session_id)
        await self._show_issue(bound, issue_id)
        return bound

    async def _retire_rotated_seat(self, existing: CmuxBinding) -> None:
        """Close the rotated-away workspace by exact identity.

        The binding leaves 'active' only after cmux confirms the close.
        An unconfirmed close holds the seat as residual — still owned and
        blocking hibernation — and stops this activation until startup
        reconciliation resolves the residue.
        """

        try:
            await self._port.close_workspace(existing.workspace_uuid)
        except CmuxError:
            self._bindings.mark_residual(
                existing.binding_id,
                reason="session_rotated_close_uncertain",
            )
            raise
        self._bindings.mark_closed(existing.binding_id, reason="session_rotated")
        if self._channel_launch is not None and existing.session_id:
            # The rotated-away session is safely retired: its channel
            # config and capability may now be removed.
            with suppress(Exception):
                self._channel_launch.cleanup(existing.session_id)

    async def _show_issue(self, binding: CmuxBinding, issue_id: str | None) -> None:
        """Display the seat's current issue id; cosmetic, never binding."""

        if issue_id is None:
            return
        try:
            await self._port.set_status(binding.workspace_uuid, "issue", issue_id)
        except CmuxError:
            return


@dataclass(frozen=True, slots=True)
class HibernationDecision:
    """Whether every visible lead seat may hibernate, with any blockers."""

    clear: bool
    blockers: tuple[str, ...] = ()


class SafetyEvidenceSource(Protocol):
    def current(self, cell_id: str, session_id: str) -> object | None: ...


class CmuxHibernationGate:
    """Permit cmux hibernation only for idle, restorable, safe leads.

    cmux's hibernation toggle is app-wide, so clearance requires every
    active lead binding to be provably safe from durable state alone: no
    live process lease for its session (idle), a current checkpoint-safety
    boundary bound to its exact session (protected), and a cell state that
    a resume can restore. Any running, needs-input, or uncheckpointed lead
    blocks hibernation entirely.
    """

    def __init__(
        self,
        *,
        database: Database,
        bindings: CmuxSurfaceBindings,
        safety: SafetyEvidenceSource,
    ) -> None:
        self._database = database
        self._bindings = bindings
        self._safety = safety

    def decide(self) -> HibernationDecision:
        blockers: list[str] = []
        for binding in self._bindings.active():
            if binding.role != "lead":
                continue
            assert binding.cell_id is not None
            assert binding.session_id is not None
            placeholders = ",".join("?" for _ in _RUNNING_LEASE_STATES)
            running = self._database.scalar(
                f"SELECT count(*) FROM process_leases "
                f"WHERE worker_id = ? AND state IN ({placeholders})",
                (binding.session_id, *_RUNNING_LEASE_STATES),
            )
            if int(running or 0):
                blockers.append(f"{binding.cell_id}:running")
                continue
            cell_state = self._database.scalar(
                "SELECT state FROM project_cells WHERE cell_id = ?",
                (binding.cell_id,),
            )
            if str(cell_state or "") != "active":
                blockers.append(f"{binding.cell_id}:unrestorable")
                continue
            evidence = self._safety.current(binding.cell_id, binding.session_id)
            if evidence is None:
                blockers.append(f"{binding.cell_id}:uncheckpointed")
        for binding in self._bindings.residual():
            # A residual workspace is owned but not confirmed closed;
            # app-wide hibernation waits until reconciliation resolves it.
            blockers.append(f"{binding.cell_id}:residual")
        for intent in self._bindings.pending_intents():
            # A pending intent may own a live workspace whose identities
            # were never bound; hibernation waits for its resolution.
            blockers.append(f"{intent.cell_id}:activation_intent")
        return HibernationDecision(clear=not blockers, blockers=tuple(blockers))


class RegistryProfileDirectory:
    """Resolve profile aliases through the validated profile registry.

    ``registry`` may be a CALLABLE returning one, in which case it is
    resolved on EVERY question (INFRA-406 findings 2/3). The daemon
    wires it that way because a managed launch execs ``claude-launch
    --route <alias>``, which re-reads ``config/seats.yaml`` for itself:
    if the daemon answered from a registry composed at start-up, a
    seats.yaml written while it runs would put seats on private
    directories the daemon never seeded and whose seat root it would
    then refuse to prove.
    """

    def __init__(self, registry: Any) -> None:
        self._registry = registry

    def _current(self) -> Any:
        return self._registry() if callable(self._registry) else self._registry

    def config_dir(self, alias: str) -> Path:
        return Path(self._current().get(alias).config_dir)

    def launch_dirs(self, alias: str) -> tuple[Path, ...]:
        """INFRA-406: every directory a seat of ``alias`` may
        legitimately be RUNNING on -- the directory a new launch uses
        plus, once ``config/seats.yaml`` has moved the slot, the
        ``profiles.yaml`` directory it launched from before. A running
        seat is never restarted to move it, so the live-process
        seat-root proof (``seat_capacity.prove_seat_root``) accepts
        either; nothing else uses this."""

        profile = self._current().get(alias)
        legacy = getattr(profile, "legacy_config_dir", None)
        dirs = [Path(profile.config_dir)]
        if legacy is not None and Path(legacy) != dirs[0]:
            dirs.append(Path(legacy))
        return tuple(dirs)


class CmuxWakeAnnouncer:
    """Mirror committed lead wakes onto their cmux seats, event-driven.

    Subscribes to the durable wake outbox: each commit schedules one
    metadata-only status/notification push for the wake's bound seat.
    There is no polling and no model involvement, publication failures are
    swallowed (the durable wake row is the truth and the pane is only a
    view), and outside a running event loop the push is skipped entirely.
    """

    def __init__(
        self,
        *,
        bindings: CmuxSurfaceBindings,
        port: CmuxControlPort,
    ) -> None:
        self._bindings = bindings
        self._port = port
        self._tasks: set[asyncio.Task[None]] = set()

    def attach(self, wakes: Any) -> None:
        wakes.subscribe(self._on_commit)

    def _on_commit(self, wake: Any) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._publish(wake))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _publish(self, wake: Any) -> None:
        binding = self._bindings.active_lead(str(wake.cell_id))
        if binding is None:
            return
        try:
            await self._port.set_status(
                binding.workspace_uuid,
                "wake",
                f"{wake.kind}:{wake.reason}",
            )
            await self._port.notify(
                binding.workspace_uuid,
                f"{wake.issue_id}: {wake.kind}",
                wake.reason,
            )
        except CmuxError:
            return


class CmuxHibernationDriver:
    """Apply the hibernation gate's decision to cmux, on change only."""

    def __init__(
        self,
        *,
        gate: CmuxHibernationGate,
        port: CmuxControlPort,
        database: Database,
        events: EventStore,
    ) -> None:
        self._gate = gate
        self._port = port
        self._database = database
        self._events = events
        self._last: bool | None = None

    async def tick(self) -> None:
        decision = self._gate.decide()
        if decision.clear == self._last:
            return
        try:
            await self._port.set_hibernation(decision.clear)
        except CmuxError:
            # The toggle stays unacknowledged; the next tick retries with
            # a freshly derived decision.
            return
        self._last = decision.clear
        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type="cmux.hibernation",
                    aggregate_type="cmux_binding",
                    aggregate_id="hibernation",
                    payload={
                        "enabled": decision.clear,
                        "blockers": list(decision.blockers),
                    },
                ),
            )


def _identity_payload(
    *,
    role: str,
    project_key: str | None,
    cell_id: str | None,
    session_id: str | None,
    profile_alias: str | None,
    ref: CmuxSurfaceRef,
    generation: int,
    lane_role: str = "development",
) -> dict[str, Any]:
    return {
        "role": role,
        "project_key": project_key,
        "cell_id": cell_id,
        "session_id": session_id,
        "profile_alias": profile_alias,
        "workspace_uuid": ref.workspace_uuid,
        "surface_uuid": ref.surface_uuid,
        "generation": generation,
        "lane_role": lane_role,
    }


def _row_to_intent(row: Any) -> CmuxActivationIntent:
    return CmuxActivationIntent(
        intent_id=str(row["intent_id"]),
        project_key=str(row["project_key"]),
        cell_id=str(row["cell_id"]),
        session_id=str(row["session_id"]),
        profile_alias=str(row["profile_alias"]),
        lane_role=str(row["lane_role"]),
        state=str(row["state"]),
        binding_id=(None if row["binding_id"] is None else str(row["binding_id"])),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _row_to_binding(row: Any) -> CmuxBinding:
    return CmuxBinding(
        binding_id=str(row["binding_id"]),
        role=str(row["role"]),
        project_key=(None if row["project_key"] is None else str(row["project_key"])),
        cell_id=(None if row["cell_id"] is None else str(row["cell_id"])),
        session_id=(None if row["session_id"] is None else str(row["session_id"])),
        profile_alias=(
            None if row["profile_alias"] is None else str(row["profile_alias"])
        ),
        lane_role=str(row["lane_role"]),
        workspace_uuid=str(row["workspace_uuid"]),
        surface_uuid=str(row["surface_uuid"]),
        generation=int(row["generation"]),
        state=str(row["state"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _trailing_content_line(text: str) -> str | None:
    """The last non-blank line of ``text``, stripped, or ``None``.

    Used only to classify a fresh probe reply against the screen
    DELTA, never for cap classification (that stays entirely on
    ``seat_capacity.parse_seat_capacity_screen``'s own quote-aware
    parser). Deliberately narrower than that parser: the probe's reply
    word is a per-call nonce-suffixed literal chosen so it cannot
    appear as ordinary chrome or collide with cap vocabulary, so a
    plain trailing-line match is sufficient here -- no fence/quote
    state machine is needed to tell it apart from prose about a usage
    limit.
    """

    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if stripped:
            return stripped
    return None


# INFRA-370 correction (2026-09-17 operator live-test finding): a real
# pane's screen legitimately ends with UI footer/status chrome (a
# shortcut hint, a mode/status line, box-drawing borders) below any
# actual content, and stale cap prose from an earlier turn can still be
# on screen above the live composer. Neither ``cmux.py`` nor
# ``seat_capacity.py`` exports a footer/status-line detector for
# general reuse (``seat_capacity._CHROME_LINE`` is private and scoped
# to that module's own quote-aware cap parser), so this is this
# module's own bounded heuristic, documented here: it mirrors that
# module's already-validated chrome vocabulary for this exact pane
# format -- blank, box-drawing/rule chrome, an unfilled bare prompt,
# and the shortcut/mode hint lines -- extended narrowly with a
# ``shift+`` hint. Over-matching here (treating real content as
# footer) can only drop a line from delta consideration, which can
# never manufacture a spurious "healthy" or "capped" result -- it can
# only push a real one to "ambiguous", the fail-closed default.
_FOOTER_OR_EMPTY_PROMPT_LINE = re.compile(
    r"^(?:[\s─━═╭╮╰╯│┃┌┐└┘├┤┬┴┼·…\-_=]*|[>❯$%]\s*|\?.*|⏵.*"  # noqa: RUF001
    r"|esc .*|ctrl\+.*|shift\+.*)$"
)

# The live composer/prompt glyph, in this exact pane format's own
# established convention (``seat_capacity._OPEN_BLOCK_MARKER_LINE``'s
# documented distinction, which this deliberately mirrors rather than
# reinvents): the live-composer chevron opens the still-uncommitted
# composer a human has not yet submitted; a bare ">" is Claude Code's
# own render of an ALREADY-SUBMITTED, complete prior turn, never a
# live draft. Only the former can be a staged operator draft this
# barrier must never submit. INFRA-370 defect 1 (2026-09-17): the
# detector itself now lives in ``cmux.staged_draft_line`` (imported
# above) so this module's own early bail and
# ``CmuxCliAdapter.send_adoption_probe_if_empty``'s pre-send recheck
# share one detector that can never drift into two answers for the
# same screen.


def _content_lines(screen: str) -> list[str]:
    """Non-blank, non-footer/chrome, non-empty-prompt lines from
    ``screen``, in on-screen order, with each line's original leading
    whitespace preserved (``parse_seat_capacity_screen`` needs it for
    its own column-zero check)."""

    lines: list[str] = []
    for raw in screen.splitlines():
        stripped = raw.strip()
        if not stripped or _FOOTER_OR_EMPTY_PROMPT_LINE.match(stripped):
            continue
        lines.append(raw)
    return lines


def _screen_delta(pre_screen: str, post_screen: str) -> list[str]:
    """Content lines in ``post_screen`` that were absent from
    ``pre_screen`` -- requirement (1)'s screen DELTA.

    Membership is by stripped text, so an unrelated whitespace-only
    redraw difference is never mistaken for new content. Pre-existing
    text -- including stale cap prose still on screen only because it
    was never scrolled away -- can never appear here, by construction.
    """

    pre_stripped = {line.strip() for line in _content_lines(pre_screen)}
    return [
        raw for raw in _content_lines(post_screen) if raw.strip() not in pre_stripped
    ]


_T = TypeVar("_T")


class DeadlineExpired(Exception):
    """Raised when a :class:`Deadline`'s shared budget is exhausted --
    either already spent before an operation starts, or spent while
    awaiting one. INFRA-370 defect 2 (2026-09-17 operator live-test
    correction)."""


class Deadline:
    """One monotonic, end-to-end remaining-time budget, shared across
    every wait and every cmux round trip an operation makes.

    INFRA-370 defect 2 (2026-09-17 operator live-test correction): the
    adoption operation's cache sleeps, its cmux reads/sends, its
    inference polling, and its auth-status probe must all draw down the
    SAME budget, so total elapsed time can never exceed the configured
    deadline no matter how many steps run. Both the clock and the async
    sleep primitive :meth:`sleep` awaits are injectable, so a test can
    prove exhaustion and a bounded total elapsed time deterministically.
    Every wait here is an ``await`` -- never ``time.sleep`` -- so a
    concurrent task (a daemon heartbeat, for instance) keeps running
    while an operation under this deadline is in flight.

    Deliberately small and dependency-free so ``account_switch.py`` --
    which owns ``AdoptionBarrierPort.wait_for_cache`` and today blocks
    on ``time.sleep`` (``sleep_wait_for_cache``) -- can adopt it for its
    own cache wait without importing anything else from this module.
    See this INFRA-370 slice's report for the exact signature it would
    need.
    """

    def __init__(
        self,
        budget_seconds: float,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock = clock
        self._deadline_at = clock() + max(0.0, budget_seconds)

    def remaining(self) -> float:
        """Seconds left in the budget -- floored at ``0.0``, never
        negative."""

        return max(0.0, self._deadline_at - self._clock())

    @property
    def expired(self) -> bool:
        return self.remaining() <= 0.0

    async def sleep(
        self,
        seconds: float,
        *,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        """Await the lesser of ``seconds`` and the remaining budget.

        Never sleeps past the deadline: a caller whose budget is
        already exhausted returns immediately without sleeping at all.
        ``sleep`` is the async primitive to await (default
        ``asyncio.sleep``) -- never ``time.sleep``, so this never
        blocks the event loop.
        """

        bounded = min(max(0.0, seconds), self.remaining())
        if bounded <= 0.0:
            return
        await (sleep or asyncio.sleep)(bounded)

    async def run(self, factory: Callable[[], Awaitable[_T]]) -> _T:
        """Call ``factory`` and await its result, cut off at the
        remaining budget.

        ``factory`` -- not an already-created awaitable -- so the
        coroutine is built only once this method has confirmed there is
        budget left to run it; passing an already-created coroutine
        that then never gets awaited (because the budget was already
        spent) leaves it dangling and Python warns about it. Mirrors
        this module's own ``ChannelTrustConfirmer._run_bounded``
        convention.

        Raises :class:`DeadlineExpired` when the budget is already
        exhausted before ``factory`` is called, or when the awaitable it
        returns does not complete within the remaining time -- so one
        slow cmux read or send can never by itself stretch total
        elapsed time past the configured deadline.
        """

        remaining = self.remaining()
        if remaining <= 0.0:
            raise DeadlineExpired("the shared deadline was already exhausted")
        try:
            return await asyncio.wait_for(factory(), timeout=remaining)
        except TimeoutError as error:
            raise DeadlineExpired(
                "the shared deadline passed while awaiting a bounded operation"
            ) from error


class CmuxAdoptionBarrier:
    """Production ``account_switch.AdoptionBarrierPort`` (INFRA-370).

    ``wait_for_cache`` blocks the proven credential-store cache TTL;
    ``auth_status`` probes ``claude auth status --json`` in the seat's
    own launch environment, exactly the ``JsonCommand`` shape
    ``profiles.ClaudeProfileProbe`` already uses, with every identity
    field discarded past ``loggedIn``/``authMethod``/``apiProvider``/
    ``subscriptionType``.

    ``bounded_inference`` (2026-09-17 operator live-test correction):
    the original one-shot "send the fixed probe, then immediately read
    the last non-blank line" round trip misclassified a real pane whose
    screen legitimately ends with UI footer/status chrome below stale,
    pre-existing cap text and (separately observed) a staged operator
    draft. This version:

    1. Reads the pane BEFORE sending anything (the pre-probe
       snapshot). If the live composer already carries a non-empty
       staged draft (``cmux.staged_draft_line``), the probe is refused
       outright -- ``send_adoption_probe`` types text ending in Return,
       which would submit that draft -- and nothing is sent. This
       returns ``"ambiguous"`` without probing. A distinct typed
       outcome (e.g. ``"draft_present"``) is not used here: the
       ``AdoptionOutcome`` literal is owned by ``account_switch.py``,
       outside this INFRA-370 slice's four claimed files, and
       ``"ambiguous"`` already carries the correct fail-closed
       semantics for ``AccountSwitch``'s barrier phase (never complete
       a switch on unverified evidence) without widening that
       interface.
    2. Otherwise -- and ONLY while holding a ``cmux.PaneInputToken``
       from the injected ``input_ownership`` port (Sol correction
       f53b8ff7 packet 2) -- sends exactly ONE per-call probe carrying
       a fresh correlation nonce (``cmux.adoption_probe_text``/
       ``adoption_probe_reply`` -- the nonce is the sole variable that
       verb accepts) through ``cmux.CmuxControlPort.
       send_adoption_probe_if_empty``. That method is two cmux round
       trips (its own composer re-read, then the send) and is NOT
       atomic: the cmux boundary offers no compare-and-send and no
       input lock, so the token's exclusive ownership of the pane's
       input for the whole check-and-send interval is the only thing
       that keeps an operator draft from landing between them. The
       token is released right after the send (or the refusal); the
       polls below need no exclusivity. FAIL CLOSED: with no
       ``input_ownership`` port (the production composition --
       ``account_switch._default_factory`` and
       ``response_watchdog.build_response_watchdog`` wire none, and
       ``CmuxCliAdapter`` implements none) or when the port declines
       to grant a token, NOTHING is read or sent and the answer is the
       typed ``"probe_unavailable"``: ``AccountSwitch._run_barrier``
       then rests adoption on the non-probe evidence alone (the
       incumbent's fresh post-switch usage-cache refresh naming the
       login-artifact identity, plus a healthy auth status) and, when
       that evidence does not arrive in budget, reports the typed
       ``adoption_uncertain`` -- never a blind success. A draft found
       by the adapter's own recheck (``"draft_present"``) is
       ``"ambiguous"``, with nothing sent. Otherwise this then polls
       the pane up to ``probe_poll_attempts`` times (``probe_poll_
       interval`` seconds apart; both constructor-injectable, and the
       sleep itself is injectable as ``sleep`` for tests) for the
       fresh, correlated reply. Total added latency is bounded by
       ``(probe_poll_attempts - 1) * probe_poll_interval`` -- and, when
       a shared ``deadline`` is given to :meth:`bounded_inference`
       (INFRA-370 defect 2), by whatever remains of that budget,
       whichever is smaller.
    3. Each poll classifies the screen DELTA against the pre-probe
       snapshot (:func:`_screen_delta`), never the raw screen: a cap
       banner is trusted only when it is the delta's own trailing
       content line, via the same closed, quote-aware parser the
       seat-capacity sweep uses (``seat_capacity.
       parse_seat_capacity_screen``, imported locally to avoid a module
       cycle -- ``seat_capacity`` already imports FROM this module at
       its own top level) -- so stale cap text visible only in the
       pre-probe snapshot can never yield ``"capped"``. ``"healthy"``
       is returned only when the delta's trailing content line is
       exactly THIS call's own expected reply (nonce-correlated, so a
       stale reply to a different call's probe, or none at all, is
       never accepted).
    4. Exhausting every poll without a positive delta classification
       -- including a footer-only redraw with no real delta at all, or
       the shared ``deadline`` running out at any step -- is
       ``"ambiguous"``: no switch is ever completed on unverified
       evidence.
    """

    #: Fixed slack folded into the PRIVATE per-call deadline built when
    #: ``bounded_inference`` is called without a shared ``deadline``
    #: (INFRA-370 defect 2) -- generous headroom for the reads/sends
    #: themselves so a caller configured with ``probe_poll_interval=0``
    #: (a real, previously supported configuration) never gets a
    #: near-zero budget that times out before it can run at all.
    _DEFAULT_DEADLINE_SLACK_SECONDS = 30.0

    def __init__(
        self,
        port: CmuxControlPort,
        *,
        command: JsonCommand | None = None,
        screen_lines: int = 40,
        probe_poll_attempts: int = 5,
        probe_poll_interval: float = 1.5,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        nonce_factory: Callable[[], str] | None = None,
        input_ownership: PaneInputOwnership | None = None,
    ) -> None:
        if probe_poll_attempts < 1:
            raise ValueError("probe_poll_attempts must be at least 1")
        self._port = port
        # Sol correction f53b8ff7 packet 2: ``None`` (the production
        # default -- no cmux composition can grant exclusive pane-input
        # ownership) means the probe is NEVER sent.
        self._input_ownership = input_ownership
        self._command = command or SubprocessJsonCommand()
        self._screen_lines = screen_lines
        self._probe_poll_attempts = probe_poll_attempts
        self._probe_poll_interval = probe_poll_interval
        self._sleep = sleep or asyncio.sleep
        self._nonce_factory = nonce_factory or (lambda: uuid.uuid4().hex[:12])

    def wait_for_cache(self, seconds: float) -> None:
        sleep_wait_for_cache(seconds)

    def auth_status(self, profile_env: Mapping[str, str]) -> AuthStatus:
        result = self._command.run_json(
            ["claude", "auth", "status", "--json"], dict(profile_env)
        )
        auth_method = result.get("authMethod")
        api_provider = result.get("apiProvider")
        subscription_type = result.get("subscriptionType")
        return AuthStatus(
            logged_in=result.get("loggedIn") is True,
            auth_method=auth_method if isinstance(auth_method, str) else None,
            api_provider=api_provider if isinstance(api_provider, str) else None,
            subscription_type=(
                subscription_type if isinstance(subscription_type, str) else None
            ),
        )

    async def _probe_under_token(
        self, pane_ref: CmuxSurfaceRef, token: PaneInputToken, budget: Deadline
    ) -> tuple[AdoptionOutcome | None, str | None, str | None]:
        """The check-and-send interval, run entirely while ``token`` is
        held: the pre-probe snapshot, the draft bail, and the adapter's
        own recheck-then-send. Returns ``(outcome, None, None)`` when
        the probe was NOT sent (the typed early answer), else
        ``(None, pre_screen, nonce)`` for the polling that follows once
        the token has been released."""

        try:
            pre_screen = await budget.run(
                lambda: self._port.read_screen(pane_ref, lines=self._screen_lines)
            )
        except DeadlineExpired:
            return "ambiguous", None, None
        if staged_draft_line(pre_screen) is not None:
            # Refuse to probe: a "send" types text ending in Return,
            # which would submit the staged draft. The pane is never
            # touched and the draft is preserved byte-for-byte.
            return "ambiguous", None, None
        nonce = self._nonce_factory()
        try:
            result = await budget.run(
                lambda: self._port.send_adoption_probe_if_empty(
                    pane_ref, nonce, ownership=token, lines=self._screen_lines
                )
            )
        except DeadlineExpired:
            return "ambiguous", None, None
        if result == "probe_unavailable":
            return "probe_unavailable", None, None
        if result != "sent":
            # ``draft_present``: the adapter's own recheck, taken as late
            # as possible before the send, found a draft -- the probe
            # was never sent and the draft is untouched.
            return "ambiguous", None, None
        return None, pre_screen, nonce

    async def bounded_inference(
        self,
        pane_ref: CmuxSurfaceRef,
        *,
        deadline: Deadline | None = None,
    ) -> AdoptionOutcome:
        """Classify the seat's live pane as healthy/capped/ambiguous.

        ``deadline`` (INFRA-370 defect 2, 2026-09-17 operator live-test
        correction) is the ONE shared, monotonic, end-to-end remaining-
        time budget for this call and every other step of the caller's
        wider adoption operation (cache sleeps, other cmux calls, the
        auth-status probe): every read, send, and poll sleep this
        method performs consults it, so this call alone can never run
        past whatever remains of that budget. When omitted (a caller
        not yet passing one), a fresh, private deadline covering only
        this one call is used, sized from ``probe_poll_attempts``/
        ``probe_poll_interval`` -- the same bound this method already
        documented before ``deadline`` existed -- so an existing caller
        keeps its current behavior. Exhausting the budget at any point
        is ``"ambiguous"``, the same fail-closed default as every other
        unresolved case here. Without an ``input_ownership`` port, or
        when it grants no token, nothing is read or sent and the answer
        is ``"probe_unavailable"`` (Sol correction f53b8ff7 packet 2).
        """

        from hermes_orchestrator.seat_capacity import parse_seat_capacity_screen

        # No caller-supplied deadline: build a private one sized from
        # the poll bound plus a generous fixed slack for the reads and
        # sends themselves (never just ``interval * attempts``, which
        # degrades to a near-zero budget when ``probe_poll_interval``
        # is 0 -- a real, previously supported configuration -- and
        # would then time out every cmux round trip before it can ever
        # run).
        budget = deadline or Deadline(
            self._probe_poll_interval * self._probe_poll_attempts
            + self._DEFAULT_DEADLINE_SLACK_SECONDS
        )

        ownership = self._input_ownership
        if ownership is None:
            # Fail closed (Sol correction f53b8ff7 packet 2): no
            # exclusive pane-input ownership exists at this boundary,
            # so the two-round-trip probe is never attempted. Nothing
            # is read, nothing is sent; the caller must rest adoption
            # on its non-probe evidence.
            return "probe_unavailable"
        try:
            token = await budget.run(lambda: ownership.acquire(pane_ref))
        except DeadlineExpired:
            return "ambiguous"
        if token is None:
            return "probe_unavailable"
        try:
            outcome, pre_screen, nonce = await self._probe_under_token(
                pane_ref, token, budget
            )
        finally:
            # Release even when the budget expired mid-probe: the token
            # must never outlive the check-and-send interval it covers.
            with suppress(Exception):
                await asyncio.shield(ownership.release(token))
        if outcome is not None:
            return outcome
        assert pre_screen is not None and nonce is not None
        expected_reply = adoption_probe_reply(nonce)

        for attempt in range(self._probe_poll_attempts):
            if budget.expired:
                break
            if attempt:
                await budget.sleep(self._probe_poll_interval, sleep=self._sleep)
                if budget.expired:
                    break
            try:
                screen = await budget.run(
                    lambda: self._port.read_screen(
                        pane_ref, lines=self._screen_lines
                    )
                )
            except DeadlineExpired:
                break
            delta = _screen_delta(pre_screen, screen)
            if not delta:
                continue
            delta_text = "\n".join(delta)
            if parse_seat_capacity_screen(delta_text) is not None:
                return "capped"
            if _trailing_content_line(delta_text) == expected_reply:
                return "healthy"
        return "ambiguous"
