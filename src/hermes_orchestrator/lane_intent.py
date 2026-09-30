"""Intent-explicit lane seating resolver (INFRA-262).

Recovering a stalled or lost lead today means an Implementer working
out, ad hoc, which of ``start-lane``, ``submit-handoff`` + ``rotate-lead``,
or ``restart-stalled-lead`` applies -- and re-deriving that judgment from
scratch, under time pressure, on every recovery. This module is a thin,
PURE resolver over that existing lane lifecycle: the caller declares the
outcome it wants (``recover-existing`` the incumbent lead, or
``seat-fresh`` replace it), and :func:`resolve_lane_intent` returns
whether that outcome is already achieved, a typed reason otherwise, the
exact next supported transition (a command argv naming one of the
existing subcommands -- never a new one), and the durable evidence the
caller must verify after taking it.

This is NOT a second recovery state machine. It never seats, rotates,
restarts, or edits anything -- :func:`observe_lane` only ever reads
durable rows through :meth:`Database.execute`, never
:meth:`Database.transaction`, and :func:`resolve_lane_intent` is a pure
function of an already-observed state. There is no seat-swap protocol
and no capability framework; every transition it names is a command the
lane lifecycle already supports.

Durable sources read by :func:`observe_lane` (never live-measured here):

    project_cells         -- the lane's live cell, if any (see
                              ``_ACTIVE_CELL_STATES`` in ``cells.py`` /
                              ``ProjectCellService._find_active_cell``)
    worker_bindings        -- the cell's active worker generation
    cmux_surface_bindings  -- the newest lead row for that cell
    seat_package_bindings  -- the active generation's bound package
                              identity, joined against
                              role_package_snapshots (see
                              ``role_reconcile.py``'s ``_fetch_package``)
    role_package_snapshots -- the package_id a bound content_hash
                              resolves to
    admitted_issues        -- the highest-priority queued,
                              dependency-ready issue for the project
    lead_restart_claims    -- a LIVE (unexpired) held restart claim for
                              the cell -- the same liveness semantics
                              as ``LeadChildTracker.acquire_restart_claim``
    subagent_packets       -- reserved packets (active children) for
                              the cell
    lead_children          -- started (unfinished) managed children for
                              the cell's active session -- the same
                              authoritative ledger
                              ``LeadChildTracker.acquire_restart_claim``
                              itself reads

Live measurements -- whether the managed worker process is actually up
(``managed_claude_worker_alive`` in ``cmux_surfaces.py``), whether a
stall is corroborated, and whether stored resume metadata is usable --
are never probed here. The caller injects them into :func:`observe_lane`
as tri-state ``None``-default keyword arguments.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

from hermes_orchestrator.channel_hub import (
    ChannelRegistrationStatus,
    channel_registration_status,
)
from hermes_orchestrator.channel_restore import restore_channel_command
from hermes_orchestrator.db import Database
from hermes_orchestrator.hook_adoption import (
    SETTINGS_INVALID,
    HookAdoptionState,
    observe_hook_adoption,
)
from hermes_orchestrator.hook_relaunch import adopt_hooks_command

if TYPE_CHECKING:
    from hermes_orchestrator.profiles import ProfileRegistry

INTENTS = ("recover-existing", "seat-fresh")

# INFRA-278 (slice C): a lane with a healthy binding and an adopted
# package is STILL not intake-ready without an active channel
# registration -- ``lead_intake.LeadIntakePoll`` withholds every
# offer for exactly this reason (``lead_intake.
# CHANNEL_NOT_REGISTERED_REASON``, same literal value, kept as a local
# copy rather than a cross-module import, matching this module's
# existing practice -- see ``_ACTIVE_CELL_STATES`` above).
CHANNEL_NOT_REGISTERED_REASON = "channel_not_registered"

#: The package identity ``recover-existing`` requires for an adopted
#: generation, keyed by ``lane_role``. Mirrors the ``role_package``
#: values ``role_topology.py``/``role_bindings.py`` assign per lane
#: (the development lane's implementer, the harness lane's lead) --
#: kept as a local mapping rather than an import, matching this
#: module's existing practice of local copies over cross-module
#: leading-underscore imports (see ``_ACTIVE_CELL_STATES`` below).
_PROJECT_IMPLEMENTER_PACKAGE_ID = "project-implementer-v1"
_HARNESS_LEAD_PACKAGE_ID = "harness-lead-v1"

_EXPECTED_PACKAGE_ID_BY_LANE_ROLE: dict[str, str] = {
    "development": _PROJECT_IMPLEMENTER_PACKAGE_ID,
    "harness": _HARNESS_LEAD_PACKAGE_ID,
}

#: Mirrors ``cells.py``'s private ``_ACTIVE_CELL_STATES`` verbatim. Kept
#: as a local copy rather than an import of a leading-underscore name
#: across modules -- a live project cell is any row in one of these
#: states.
_ACTIVE_CELL_STATES = ("starting", "active", "handoff_required", "paused")

LaneStateKind = Literal[
    "healthy_active",
    "alive_lost_binding_idle",
    "alive_lost_binding_child_active",
    "stalled_valid_resume",
    "stalled_invalid_resume",
    "dead_worker",
    "empty_runnable",
    "empty_idle",
]

#: INFRA-291 continuation: widened from the original tri-state
#: (``valid``/``missing``/``invalid``) to distinguish an unreadable
#: stored command (the reader itself raised) from one that was read
#: but failed validation, and a blank stored command from one that
#: was never stored at all. Every existing caller that only ever
#: produced ``valid``/``missing``/``invalid`` keeps working unchanged
#: -- the two new members are additive.
ResumeMetadata = Literal["valid", "missing", "empty", "unreadable", "invalid"]

#: The classification :func:`classify_resume_metadata` returns --
#: identical vocabulary to :data:`ResumeMetadata`, but never ``None``:
#: an un-probed (``None``) ``resume_metadata`` classifies as
#: ``"missing"`` (see that function's docstring for why).
ResumeMetadataStatus = ResumeMetadata

_ResultKind = Literal["achieved", "not_achieved", "refused"]


@dataclass(frozen=True)
class ObservedLaneState:
    """A single point-in-time read of one project's lane, blending
    durable rows with the caller's injected live probes. Never mutated,
    never mutates anything itself.
    """

    project_key: str
    lane_role: str
    kind: LaneStateKind
    cell_id: str | None
    session_id: str | None
    cell_state: str | None
    generation: int | None
    worker_alive: bool | None
    binding_state: str | None
    active_children: int
    restart_claim_held: bool
    stalled: bool | None
    resume_metadata: ResumeMetadata | None
    runnable_issue_id: str | None
    package_status: str | None
    # INFRA-278 (slice C): the observed cell/session's newest
    # ``channel_registrations`` row, read via ``channel_hub.
    # channel_registration_status`` -- ``None`` when there is no cell,
    # or no worker binding to name a session for.
    channel_status: ChannelRegistrationStatus | None = None
    # INFRA-291 (slice D): the current live incarnation's hook-adoption
    # read-back -- see ``hook_adoption.py``. ``None`` whenever the
    # caller did not inject a ``profile_registry`` into ``observe_lane``
    # (the overwhelming majority of existing callers, unchanged) OR
    # there is no cell/session to resolve a settings path for; a
    # concrete ``HookAdoptionState`` only when both are true, exactly
    # mirroring ``channel_status``'s own "resolvable or None" shape.
    hook_adoption: HookAdoptionState | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "project_key": self.project_key,
            "lane_role": self.lane_role,
            "kind": self.kind,
            "cell_id": self.cell_id,
            "session_id": self.session_id,
            "cell_state": self.cell_state,
            "generation": self.generation,
            "worker_alive": self.worker_alive,
            "binding_state": self.binding_state,
            "active_children": self.active_children,
            "restart_claim_held": self.restart_claim_held,
            "stalled": self.stalled,
            "resume_metadata": self.resume_metadata,
            "runnable_issue_id": self.runnable_issue_id,
            "package_status": self.package_status,
            "channel_status": (
                None
                if self.channel_status is None
                else {
                    "active": self.channel_status.active,
                    "registration_id": self.channel_status.registration_id,
                    "generation": self.channel_status.generation,
                    "peer_pid": self.channel_status.peer_pid,
                    "registered_at": self.channel_status.registered_at,
                    "closed_at": self.channel_status.closed_at,
                    "close_reason": self.channel_status.close_reason,
                    "reason": self.channel_status.reason,
                }
            ),
            "hook_adoption": (
                None if self.hook_adoption is None else self.hook_adoption.as_dict()
            ),
        }


@dataclass(frozen=True)
class VerificationCheck:
    """One durable fact the caller must confirm after taking
    ``next_command`` -- never a live probe, always named against a
    durable source table or an already-existing read surface.
    """

    name: str
    source: str
    expectation: str

    def as_dict(self) -> dict[str, str]:
        return {
            "name": self.name,
            "source": self.source,
            "expectation": self.expectation,
        }


@dataclass(frozen=True)
class LaneIntentResolution:
    """The resolver's verdict for one intent against one observed lane
    state: whether the outcome is already achieved, and if not, exactly
    what to run next and what to verify afterward.
    """

    intent: str
    observed: ObservedLaneState
    achieved: bool
    result: _ResultKind
    reason: str
    next_transition: str | None
    next_command: tuple[str, ...] | None
    evidence: tuple[VerificationCheck, ...]
    child_safe_boundary_required: bool

    def as_dict(self) -> dict[str, object]:
        return {
            "intent": self.intent,
            "observed": self.observed.as_dict(),
            "achieved": self.achieved,
            "result": self.result,
            "reason": self.reason,
            "next_transition": self.next_transition,
            "next_command": (
                list(self.next_command) if self.next_command is not None else None
            ),
            "evidence": [check.as_dict() for check in self.evidence],
            "child_safe_boundary_required": self.child_safe_boundary_required,
        }


@dataclass(frozen=True)
class ResumeMetadataClassification:
    """The deterministic verdict :func:`classify_resume_metadata`
    returns for one Seat's ``resume_metadata`` (INFRA-291
    continuation). Never itself a live probe: a pure function of the
    already-observed, caller-injected
    ``ObservedLaneState.resume_metadata`` value.
    """

    status: ResumeMetadataStatus
    detail: str


#: Human-readable detail for each :data:`ResumeMetadataStatus`, cited
#: verbatim in the evidence :func:`_resolve_recover_existing` returns
#: so an operator reading ``lane-intent --json`` sees exactly why a
#: Seat did not qualify for ``adopt-hooks``.
_RESUME_METADATA_DETAIL: dict[ResumeMetadataStatus, str] = {
    "valid": "a stored resume command was read and passed validation",
    "missing": "no stored resume command exists for this surface",
    "empty": "the stored resume command was blank",
    "unreadable": "the stored resume command could not be read or decoded",
    "invalid": "the stored resume command failed _validate_resume_command",
}


def classify_resume_metadata(
    resume_metadata: ResumeMetadata | None,
) -> ResumeMetadataClassification:
    """Deterministically classify one Seat's resume metadata for the
    healthy-not-adopted branch of ``recover-existing`` (INFRA-291
    continuation).

    ``None`` -- the caller never probed it, or the probe itself could
    not run -- classifies identically to a durably absent resume
    command (``"missing"``): a Seat this resolver cannot PROVE has a
    usable resume command must never be routed toward ``adopt-hooks``,
    which requires exactly that to succeed (its own resume-read step
    fails closed the same way -- see ``hook_relaunch
    .ADOPT_HOOKS_REFUSAL_REASONS``). This is also the pre-feature
    managed Seat's exact shape: no ``managed_launches`` row and no
    stored cmux resume command at all, so ``resume_metadata`` was
    never even set to anything but ``None``.

    Pure: no I/O, no database access, a total function of its one
    argument. Every other status (``"valid"``, ``"empty"``,
    ``"unreadable"``, ``"invalid"``) passes through unchanged -- the
    caller (``lane_intent.observe_lane``'s CLI wiring, or a test)
    already did the classification work of distinguishing them.
    """

    status: ResumeMetadataStatus = (
        "missing" if resume_metadata is None else resume_metadata
    )
    return ResumeMetadataClassification(
        status=status, detail=_RESUME_METADATA_DETAIL[status]
    )


# --- observation -----------------------------------------------------------


def observe_lane(
    database: Database,
    *,
    project_key: str,
    lane_role: str = "development",
    worker_alive: bool | None = None,
    active_children: int | None = None,
    restart_claim_held: bool | None = None,
    stalled: bool | None = None,
    resume_metadata: ResumeMetadata | None = None,
    now: Callable[[], datetime] | None = None,
    profile_registry: ProfileRegistry | None = None,
) -> ObservedLaneState:
    """Read the durable state of one project's lane and classify it.

    ``profile_registry`` (INFRA-291, slice D) opts into the hook-
    adoption read-back (:mod:`hook_adoption`): when given AND a cell
    with a bound session exists, ``ObservedLaneState.hook_adoption`` is
    populated by resolving that session's settings.json through the
    registry and observing it for real. Omitted (the default, and
    every caller that predates this slice), ``hook_adoption`` stays
    ``None`` and ``resolve_lane_intent`` behaves exactly as before --
    this parameter never changes behavior unless a caller opts in.

    ``worker_alive``, ``stalled``, and ``resume_metadata`` are live
    measurements the caller must supply -- this function never calls
    ``ps`` or cmux itself, and defaults every one of them to ``None``
    (unknown). ``active_children`` and ``restart_claim_held`` are
    normally derived from durable rows (``lead_children`` +
    ``subagent_packets`` / ``lead_restart_claims``); pass either
    explicitly to override that derivation (e.g. with a value already
    gathered by the caller).

    ``now`` supplies the moment a held restart claim's ``expires_at``
    is compared against when deriving ``restart_claim_held`` -- it
    defaults to ``datetime.now(UTC)``, exactly what the CLI caller
    (which passes nothing) gets. Only relevant when
    ``restart_claim_held`` is not injected.

    Only :meth:`Database.execute` is ever called -- never
    :meth:`Database.transaction` -- so this function cannot write
    anything even if it tried.
    """

    moment = now() if now is not None else datetime.now(UTC)

    cell_row = database.execute(
        "SELECT cell_id, state FROM project_cells WHERE project_key = ? "
        "AND lane_role = ? AND state IN ({placeholders}) "
        "ORDER BY updated_at DESC LIMIT 1".format(
            placeholders=",".join("?" for _ in _ACTIVE_CELL_STATES)
        ),
        (project_key, lane_role, *_ACTIVE_CELL_STATES),
    ).fetchone()

    runnable_issue_id = _runnable_issue(database, project_key)

    if cell_row is None:
        kind: LaneStateKind = (
            "empty_runnable" if runnable_issue_id is not None else "empty_idle"
        )
        return ObservedLaneState(
            project_key=project_key,
            lane_role=lane_role,
            kind=kind,
            cell_id=None,
            session_id=None,
            cell_state=None,
            generation=None,
            worker_alive=worker_alive,
            binding_state=None,
            active_children=active_children if active_children is not None else 0,
            restart_claim_held=bool(restart_claim_held),
            stalled=stalled,
            resume_metadata=resume_metadata,
            runnable_issue_id=runnable_issue_id,
            package_status=None,
            channel_status=None,
        )

    cell_id = str(cell_row["cell_id"])
    cell_state = str(cell_row["state"])

    generation, session_id = _worker_binding(database, cell_id)
    binding_state = _binding_state(database, cell_id, lane_role)
    package_status = _package_status(database, cell_id, generation, lane_role)

    if active_children is None:
        active_children = _active_children(database, cell_id, session_id)

    if restart_claim_held is None:
        restart_claim_held = _restart_claim_held(
            database, cell_id, session_id, moment=moment
        )

    # INFRA-278 (slice C): read fresh on every observation, exactly
    # like every other durable read here -- ``None`` only when there
    # is no worker binding at all to name a session for; a cell with a
    # bound session but zero ``channel_registrations`` rows still
    # reads as a concrete (inactive) status, never ``None``.
    channel_status = (
        channel_registration_status(database, cell_id=cell_id, session_id=session_id)
        if session_id is not None
        else None
    )

    # INFRA-291 (slice D): only resolved when the caller injected a
    # ``profile_registry`` AND there is a session to resolve a settings
    # path for -- see ``observe_hook_adoption``'s own module docstring
    # for why ``channel_registrations.registered_at`` is the durable
    # timestamp compared against the settings file's mtime.
    hook_adoption = (
        observe_hook_adoption(
            database,
            project_key=project_key,
            session_id=session_id,
            profile_registry_or_settings_path=profile_registry,
        )
        if profile_registry is not None and session_id is not None
        else None
    )

    kind = _classify(
        cell_present=True,
        worker_alive=worker_alive,
        stalled=stalled,
        resume_metadata=resume_metadata,
        binding_state=binding_state,
        active_children=active_children,
        restart_claim_held=restart_claim_held,
        runnable_issue_id=runnable_issue_id,
    )

    return ObservedLaneState(
        project_key=project_key,
        lane_role=lane_role,
        kind=kind,
        cell_id=cell_id,
        session_id=session_id,
        cell_state=cell_state,
        generation=generation,
        worker_alive=worker_alive,
        binding_state=binding_state,
        active_children=active_children,
        restart_claim_held=bool(restart_claim_held),
        stalled=stalled,
        resume_metadata=resume_metadata,
        runnable_issue_id=runnable_issue_id,
        package_status=package_status,
        channel_status=channel_status,
        hook_adoption=hook_adoption,
    )


def _classify(
    *,
    cell_present: bool,
    worker_alive: bool | None,
    stalled: bool | None,
    resume_metadata: ResumeMetadata | None,
    binding_state: str | None,
    active_children: int,
    restart_claim_held: bool,
    runnable_issue_id: str | None,
) -> LaneStateKind:
    if not cell_present:
        return "empty_runnable" if runnable_issue_id is not None else "empty_idle"
    if worker_alive is False:
        return "dead_worker"
    if stalled is True:
        return (
            "stalled_valid_resume"
            if resume_metadata == "valid"
            else "stalled_invalid_resume"
        )
    if binding_state != "active":
        return (
            "alive_lost_binding_child_active"
            if (active_children > 0 or restart_claim_held)
            else "alive_lost_binding_idle"
        )
    return "healthy_active"


def _runnable_issue(database: Database, project_key: str) -> str | None:
    """The highest-priority QUEUED issue whose prerequisites are
    resolved -- readiness is derived from the work graph (INFRA-280
    correction 042423cd), never the persisted
    ``admitted_issues.dependency_ready`` column, which is no longer a
    live execution gate. Ordering (priority, admission order, id) is
    unchanged; only the readiness test changed.
    """

    from hermes_orchestrator.project_work_graph import issue_dependency_readiness

    rows = database.execute(
        "SELECT issue_id FROM admitted_issues WHERE project_key = ? "
        "AND state = 'queued' "
        "ORDER BY priority ASC, admitted_at ASC, issue_id ASC",
        (project_key,),
    ).fetchall()
    if not rows:
        return None
    readiness = issue_dependency_readiness(
        database, project_key, now=datetime.now(UTC)
    )
    for row in rows:
        issue_id = str(row["issue_id"])
        result = readiness.get(issue_id)
        if result is not None and result.ready:
            return issue_id
    return None


def _worker_binding(database: Database, cell_id: str) -> tuple[int | None, str | None]:
    row = database.execute(
        "SELECT generation, session_id FROM worker_bindings "
        "WHERE cell_id = ? AND state = 'active'",
        (cell_id,),
    ).fetchone()
    if row is None:
        row = database.execute(
            "SELECT generation, session_id FROM worker_bindings "
            "WHERE cell_id = ? ORDER BY generation DESC LIMIT 1",
            (cell_id,),
        ).fetchone()
    if row is None:
        return None, None
    return int(row["generation"]), str(row["session_id"])


def _binding_state(database: Database, cell_id: str, lane_role: str) -> str | None:
    row = database.execute(
        "SELECT state FROM cmux_surface_bindings WHERE role = 'lead' "
        "AND cell_id = ? AND lane_role = ? "
        "ORDER BY (state = 'active') DESC, generation DESC LIMIT 1",
        (cell_id, lane_role),
    ).fetchone()
    return str(row["state"]) if row is not None else None


def _package_status(
    database: Database, cell_id: str, generation: int | None, lane_role: str
) -> str | None:
    """Package IDENTITY, not row existence: ``"adopted"`` only when
    the bound generation's ``content_hash`` resolves (through
    ``role_package_snapshots``) to the package this ``lane_role``
    expects. A missing ``seat_package_bindings`` row is ``"unproven"``;
    a row whose ``content_hash`` has no matching snapshot (a dangling
    hash) is ``"dangling"``; a resolved snapshot for the WRONG package
    is ``"mismatched"`` -- all three make ``recover-existing`` return
    ``package_not_adopted`` exactly like the historical no-row case.
    """

    if generation is None:
        return None
    row = database.execute(
        "SELECT seat_package_bindings.content_hash AS content_hash, "
        "role_package_snapshots.package_id AS package_id "
        "FROM seat_package_bindings "
        "LEFT JOIN role_package_snapshots "
        "ON role_package_snapshots.content_hash = "
        "seat_package_bindings.content_hash "
        "WHERE seat_package_bindings.seat_id = ? "
        "AND seat_package_bindings.generation = ?",
        (cell_id, generation),
    ).fetchone()
    if row is None:
        return "unproven"
    if row["package_id"] is None:
        return "dangling"
    expected = _EXPECTED_PACKAGE_ID_BY_LANE_ROLE.get(
        lane_role, _PROJECT_IMPLEMENTER_PACKAGE_ID
    )
    return "adopted" if str(row["package_id"]) == expected else "mismatched"


def _active_children(
    database: Database, cell_id: str, session_id: str | None
) -> int:
    """``lead_children`` rows with ``state='started'`` for the observed
    active ``session_id`` are the AUTHORITATIVE managed-child ledger --
    the exact one ``LeadChildTracker.acquire_restart_claim`` itself
    reads -- and are used alone whenever any exist. A packet is
    reserved at ``PreToolUse`` and ``lead_children`` records the same
    child's ``SubagentStart`` shortly after, so the two ledgers are NOT
    disjoint: one ordinary child passes through both, and summing them
    would double-count it. ``subagent_packets`` reserved for the cell
    is used only as a conservative presence FALLBACK, for the window
    before a reservation's started row lands (or when it never lands),
    so reservation-only evidence still guards. No tool-use correlation
    between a specific reservation and a specific started row is
    attempted.
    """

    started = 0
    if session_id is not None:
        started = int(
            database.scalar(
                "SELECT count(*) FROM lead_children "
                "WHERE session_id = ? AND state = 'started'",
                (session_id,),
            )
            or 0
        )
    if started > 0:
        return started
    reserved = int(
        database.scalar(
            "SELECT count(*) FROM subagent_packets "
            "WHERE cell_id = ? AND state = 'reserved'",
            (cell_id,),
        )
        or 0
    )
    return reserved


def _parse_iso(value: str) -> datetime | None:
    """Best-effort parse of a durably stored ``isoformat()`` timestamp;
    unparsable content (there should be none) never raises. Mirrors
    ``lead_children.py``'s private ``_parse_iso`` verbatim -- kept as a
    local copy rather than a cross-module import of a leading-
    underscore name, matching this module's existing practice (see
    ``_ACTIVE_CELL_STATES``).
    """

    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _restart_claim_held(
    database: Database,
    cell_id: str,
    session_id: str | None,
    *,
    moment: datetime,
) -> bool:
    """A restart claim only GUARDS while it is LIVE for the EXACT
    observed ``session_id``: ``lead_restart_claims.session_id`` is the
    table's primary key and ``LeadChildTracker.acquire_restart_claim``
    arbitrates strictly by session, never by cell. A ``state='held'``
    row for an old session lingering on a cell that has since moved to
    a new active session must not guard the new session -- so this
    queries by ``session_id`` (``cell_id`` is kept only as an
    additional consistency predicate), with no session at all never
    guarding. The ``expires_at`` strictly-later-than-``moment``
    liveness check is unchanged: the exact semantics
    ``LeadChildTracker.acquire_restart_claim`` uses to decide whether a
    held claim is a live owner (refuse) or a dead one (recoverable).
    An expired held row does not guard.
    """

    if session_id is None:
        return False
    row = database.execute(
        "SELECT expires_at FROM lead_restart_claims "
        "WHERE session_id = ? AND cell_id = ? AND state = 'held'",
        (session_id, cell_id),
    ).fetchone()
    if row is None:
        return False
    expires_at = _parse_iso(str(row["expires_at"]))
    return expires_at is not None and expires_at > moment


# --- resolution --------------------------------------------------------


def _seat_fresh_evidence(observed: ObservedLaneState) -> tuple[VerificationCheck, ...]:
    """The five checks a ``seat-fresh`` transition must ALL satisfy
    before its outcome is accepted -- reused across every seat-fresh
    branch that names ``submit-handoff`` or ``rotate-lead`` as the next
    transition, since both hand off to the same rotation machinery.
    """

    return (
        VerificationCheck(
            name="new_generation",
            source="worker_bindings",
            expectation=f"generation > {observed.generation}",
        ),
        VerificationCheck(
            name="visible_active_surface",
            source="cmux_surface_bindings",
            expectation="state == 'active' for the new session",
        ),
        VerificationCheck(
            name="package_bound",
            source="seat_package_bindings",
            expectation="project-implementer-v1 bound for the new generation",
        ),
        VerificationCheck(
            name="handoff_preserved",
            source="handoffs / worktree lease",
            expectation="inherited handoff and checkpoint unchanged",
        ),
        VerificationCheck(
            name="no_bare_respawn",
            source="control_operations / events",
            expectation="state changed only through rotate-lead, no direct edits",
        ),
    )


def _fresh_seat_evidence() -> tuple[VerificationCheck, ...]:
    """The evidence for a brand-new ``start-lane`` seat (dead-seat
    replacement or an empty lane's first seat): status seated, new
    cell/session, binding active, package adopted.
    """

    return (
        VerificationCheck(
            name="status_seated",
            source="project_cells",
            expectation="state active for the new cell",
        ),
        VerificationCheck(
            name="new_cell_session",
            source="worker_bindings",
            expectation="new session_id bound to the new cell",
        ),
        VerificationCheck(
            name="binding_active",
            source="cmux_surface_bindings",
            expectation="state == 'active' for the new lead",
        ),
        VerificationCheck(
            name="package_adopted",
            source="seat_package_bindings",
            expectation="row present for the new generation",
        ),
    )


def _start_lane_command(
    observed: ObservedLaneState, *, issue: str | None
) -> tuple[str, ...]:
    argv = (
        "start-lane",
        "--project",
        observed.project_key,
        "--lane",
        observed.lane_role,
    )
    if issue is not None:
        argv = (*argv, "--issue", issue)
    return argv


#: Adopting a role package for the active generation is exactly what
#: the daemon's per-tick reconciliation already does (INFRA-215,
#: ``SeatPackageBinder.adopt_active_seats`` at ``cli.py`` ~1806) --
#: idempotent (an already-bound generation is a read) and the only
#: supported repair, so this is the literal ``next_command`` argv for
#: ``package_not_adopted``, mirroring the ``daemon`` subcommand's own
#: argparse definition (``--once`` runs a single reconciliation tick).
_ADOPT_PACKAGE_COMMAND: tuple[str, ...] = ("daemon", "--once")

#: The ``kind`` values for which the child-safety guard below can
#: override a ``seat-fresh``/``recover-existing`` verdict. Restricted
#: to live-cell kinds (never ``empty_runnable``/``empty_idle``, which
#: have no cell and therefore nothing to guard).
_SEAT_FRESH_CHILD_GUARDED_KINDS: tuple[LaneStateKind, ...] = (
    "healthy_active",
    "alive_lost_binding_idle",
    "alive_lost_binding_child_active",
    "stalled_valid_resume",
    "stalled_invalid_resume",
    "dead_worker",
)

#: ``recover-existing`` only ever names a destructive respawn
#: (``restart-stalled-lead``) from ``stalled_valid_resume``
#: (``stalled_restartable``) -- ``restart-stalled-lead`` itself
#: refuses an active managed child or an already-held restart claim,
#: so this mirrors that refusal instead of letting the caller hit it.
#: ``alive_lost_binding_child_active`` is included too since that kind
#: is, by construction, always a child hazard.
_RECOVER_EXISTING_CHILD_GUARDED_KINDS: tuple[LaneStateKind, ...] = (
    "alive_lost_binding_child_active",
    "stalled_valid_resume",
)


def resolve_lane_intent(
    observed: ObservedLaneState, intent: str
) -> LaneIntentResolution:
    """Pure resolution of ``intent`` against an already-observed lane.

    Never touches the database, never mutates anything. Raises
    ``ValueError`` for any ``intent`` not in :data:`INTENTS`.
    """

    if intent not in INTENTS:
        raise ValueError(f"unknown lane intent: {intent!r}")
    if intent == "recover-existing":
        resolution = _resolve_recover_existing(observed)
        guarded_kinds = _RECOVER_EXISTING_CHILD_GUARDED_KINDS
    else:
        resolution = _resolve_seat_fresh(observed)
        guarded_kinds = _SEAT_FRESH_CHILD_GUARDED_KINDS

    # Packet B: applied here, independent of which per-kind branch
    # produced ``resolution``, so no seat-fresh or restart transition
    # against a live cell can bypass the child-safety boundary --
    # never inside a single kind's branch, where it could be missed
    # for a kind added later.
    if observed.kind in guarded_kinds and (
        observed.active_children > 0 or observed.restart_claim_held
    ):
        return _child_safety_guard(observed, resolution)
    return resolution


def _child_safety_guard(
    observed: ObservedLaneState, resolution: LaneIntentResolution
) -> LaneIntentResolution:
    """Block ``resolution``'s transition when the live cell still has
    an active managed child or a held restart claim -- no immediate
    destructive transition is safe until the child finishes or
    checkpoints (or the held restart claim expires)."""

    normal_transition = resolution.next_transition or "the normal transition"
    return LaneIntentResolution(
        intent=resolution.intent,
        observed=observed,
        achieved=False,
        result="not_achieved",
        reason="child_active_wait_for_boundary",
        next_transition=(
            "finish or checkpoint the active child (a held restart "
            "claim can be recovered by restart-stalled-lead once it "
            f"expires), then {normal_transition}"
        ),
        next_command=None,
        evidence=(
            VerificationCheck(
                name="no_active_children",
                source="subagent_packets",
                expectation="count(state='reserved') == 0",
            ),
            VerificationCheck(
                name="no_restart_claim_held",
                source="lead_restart_claims",
                expectation="no row with state == 'held' for this cell",
            ),
        ),
        child_safe_boundary_required=True,
    )


def _resolve_recover_existing(observed: ObservedLaneState) -> LaneIntentResolution:
    cell = observed.cell_id
    kind = observed.kind

    if kind == "healthy_active":
        if observed.package_status != "adopted":
            # Packet A: an active binding with no seat_package_bindings
            # row for its generation -- or one bound to the WRONG
            # package identity (Packet 1: "unproven"/"dangling"/
            # "mismatched") -- is NOT a recovered lane -- the lane IS
            # live (``kind`` stays "healthy_active"), but the package
            # gap is a typed non-success naming the exact,
            # already-idempotent repair.
            expected_package_id = _EXPECTED_PACKAGE_ID_BY_LANE_ROLE.get(
                observed.lane_role, _PROJECT_IMPLEMENTER_PACKAGE_ID
            )
            return LaneIntentResolution(
                intent="recover-existing",
                observed=observed,
                achieved=False,
                result="not_achieved",
                reason="package_not_adopted",
                next_transition=(
                    "adopt the active generation's role package through "
                    "daemon --once"
                ),
                next_command=_ADOPT_PACKAGE_COMMAND,
                evidence=(
                    VerificationCheck(
                        name="package_bound",
                        source="seat_package_bindings",
                        expectation=(
                            f"row present for seat_id == {cell!r}, "
                            f"generation == {observed.generation}"
                        ),
                    ),
                    VerificationCheck(
                        name="snapshot_is_expected_package",
                        source="role_package_snapshots",
                        expectation=(
                            "content_hash resolves to "
                            f"package_id == {expected_package_id!r}"
                        ),
                    ),
                    VerificationCheck(
                        name="roles_status_proven",
                        source="roles status",
                        expectation="no longer reports 'unproven' for this lane",
                    ),
                ),
                child_safe_boundary_required=False,
            )
        # INFRA-278 (slice C): a healthy binding with an adopted
        # package is STILL not a recovered lane without an active
        # channel registration -- ``lead_intake.LeadIntakePoll``
        # withholds every intake offer for exactly this reason, so
        # "recovered" here must agree with "intake-ready" there. A
        # session with no worker binding at all (``channel_status is
        # None``) can never reach ``healthy_active`` in the first
        # place (``binding_state`` would not be ``"active"``), so this
        # only ever fires for a genuinely closed or never-registered
        # channel.
        if observed.channel_status is None or not observed.channel_status.active:
            close_reason = (
                observed.channel_status.close_reason
                if observed.channel_status is not None
                else None
            )
            return LaneIntentResolution(
                intent="recover-existing",
                observed=observed,
                achieved=False,
                result="not_achieved",
                reason=CHANNEL_NOT_REGISTERED_REASON,
                next_transition=(
                    "recover the channel through restore-channel (relaunch "
                    "the same session with the canonical channel-bearing "
                    "command)"
                ),
                next_command=tuple(
                    restore_channel_command(
                        observed.project_key, str(observed.session_id)
                    )
                ),
                evidence=(
                    VerificationCheck(
                        name="channel_registered",
                        source="channel_registrations",
                        expectation=(
                            f"newest row active for cell {cell!r}, session "
                            f"{observed.session_id!r} (last close_reason: "
                            f"{close_reason!r})"
                        ),
                    ),
                ),
                child_safe_boundary_required=False,
            )
        # INFRA-291 (slice D): an active binding with an active channel
        # is STILL not a recovered lane when the running Seat's own
        # settings.json registration was not proven adopted --
        # ``hook_adoption`` stays ``None`` (this whole check is a
        # no-op) whenever the caller never opted ``observe_lane`` into
        # the read-back with a ``profile_registry``, so every caller
        # that predates this slice is unaffected.
        if observed.hook_adoption is not None and not observed.hook_adoption.adopted:
            if observed.hook_adoption.reason == SETTINGS_INVALID:
                return LaneIntentResolution(
                    intent="recover-existing",
                    observed=observed,
                    achieved=False,
                    result="not_achieved",
                    reason="hooks_registration_invalid",
                    next_transition=(
                        "repair the managed hook registration through "
                        "hooks-install"
                    ),
                    next_command=("hooks-install",),
                    evidence=(
                        VerificationCheck(
                            name="settings_registration_valid",
                            source="hook_install.verify_managed_registration",
                            expectation=(
                                "empty diagnostics (was: "
                                f"{observed.hook_adoption.settings_diagnostics!r})"
                            ),
                        ),
                    ),
                    child_safe_boundary_required=False,
                )
            # INFRA-291 continuation: ``adopt-hooks`` reuses
            # ``restart-stalled-lead``'s own resume-read/validate step
            # and fails CLOSED the moment the stored resume command is
            # missing, empty, unreadable, or invalid (``hook_relaunch
            # .ADOPT_HOOKS_REFUSAL_REASONS``'s ``resume_command_*``
            # entries) -- so naming ``adopt-hooks`` for a Seat in any
            # of those states would name a transition GUARANTEED to
            # refuse. A healthy, pre-feature managed Seat is exactly
            # this: it has no ``managed_launches`` row (so
            # ``hook_adoption.reason`` reads ``LAUNCH_NOT_RECORDED``)
            # AND no stored cmux resume command at all
            # (``resume_metadata is None`` -- the probe never even
            # found one to read), so it must classify as "missing",
            # never fall through to ``adopt-hooks``. Classify BEFORE
            # naming anything: only a durably PROVEN-valid resume
            # command may still go through ``adopt-hooks``.
            resume_status = classify_resume_metadata(observed.resume_metadata)
            if resume_status.status != "valid":
                # Every unusable status routes to the SAME supported
                # transition ``stalled_invalid_resume``'s own
                # ``resume_metadata_unusable`` branch above names --
                # ``submit-handoff`` then ``rotate-lead`` -- since a
                # Seat this resolver cannot prove has a usable resume
                # command can never be safely relaunched in place.
                return LaneIntentResolution(
                    intent="recover-existing",
                    observed=observed,
                    achieved=False,
                    result="not_achieved",
                    reason=(
                        "hooks_not_adopted_resume_metadata_"
                        f"{resume_status.status}"
                    ),
                    next_transition=(
                        "seat-fresh via submit-handoff then rotate-lead"
                    ),
                    next_command=("submit-handoff", "--cell", str(cell)),
                    evidence=(
                        VerificationCheck(
                            name="resume_metadata_status",
                            source="observed",
                            expectation=(
                                "resume_metadata classifies as "
                                f"{resume_status.status!r} "
                                f"({resume_status.detail})"
                            ),
                        ),
                        VerificationCheck(
                            name="hooks_not_adopted_reason",
                            source="hook_adoption.observe_hook_adoption",
                            expectation=(
                                f"reason == {observed.hook_adoption.reason!r}"
                            ),
                        ),
                        VerificationCheck(
                            name="handoff_submitted",
                            source="handoffs",
                            expectation=(
                                f"durable handoff recorded for cell {cell!r}"
                            ),
                        ),
                    ),
                    child_safe_boundary_required=observed.active_children > 0,
                )
            # Every other non-adopted reason (SEAT_PREDATES_SETTINGS,
            # LAUNCH_NOT_RECORDED, MANAGED_ENV_MISSING,
            # SEAT_PROCESS_CHANGED -- the causal-proof reasons a
            # HEALTHY, already-running Seat can carry; and the
            # CHANNEL_NOT_REGISTERED/NO_LIVE_SEAT edge cases, which
            # should not arise here since this branch already proved
            # an active binding and an active channel, but are handled
            # identically rather than assumed impossible) name the
            # SAME supported transition: ``adopt-hooks`` for this exact
            # cell/session -- but ONLY once resume metadata classified
            # "valid" above; reviewer correction (packet 4): this
            # branch is, by construction, the HEALTHY (not corroborated
            # stalled) case, and ``restart-stalled-lead``'s own
            # corroborated-stall guard refuses a healthy Seat outright
            # (``not_stalled``), so it can never be the transition named
            # here. ``adopt-hooks`` performs the identical
            # causally-verified respawn path for a HEALTHY Seat and
            # records the launch, then reads adoption back -- never
            # ``rotate-lead``/``start-lane``, which replace the session
            # with a brand-new one and would discard the very
            # conversation this recovery is trying to keep.
            return LaneIntentResolution(
                intent="recover-existing",
                observed=observed,
                achieved=False,
                result="not_achieved",
                reason="hooks_not_adopted",
                next_transition=(
                    "adopt the managed hooks through adopt-hooks so the "
                    "running Seat's causally-verified relaunch reloads the "
                    "merged settings.json"
                ),
                next_command=tuple(
                    adopt_hooks_command(observed.project_key, str(observed.session_id))
                ),
                evidence=(
                    VerificationCheck(
                        name="hooks_adopted",
                        source="hook_adoption.observe_hook_adoption",
                        expectation=(
                            "adopted is True after adopt-hooks's causally-"
                            "verified relaunch "
                            f"(last reason: {observed.hook_adoption.reason!r}; "
                            "diagnostics: "
                            f"{observed.hook_adoption.settings_diagnostics!r})"
                        ),
                    ),
                ),
                child_safe_boundary_required=False,
            )
        return LaneIntentResolution(
            intent="recover-existing",
            observed=observed,
            achieved=True,
            result="achieved",
            reason="already_adopted",
            next_transition=None,
            next_command=None,
            evidence=(
                VerificationCheck(
                    name="cell_active",
                    source="project_cells",
                    expectation=f"state in {_ACTIVE_CELL_STATES}",
                ),
                VerificationCheck(
                    name="binding_active",
                    source="cmux_surface_bindings",
                    expectation="state == 'active'",
                ),
                VerificationCheck(
                    name="package_adopted",
                    source="seat_package_bindings",
                    expectation="row present for the active generation",
                ),
                VerificationCheck(
                    name="worker_alive",
                    source="managed_claude_worker_alive",
                    expectation="True (or None, fail-closed toward alive)",
                ),
                VerificationCheck(
                    name="channel_active",
                    source="channel_registrations",
                    expectation="newest row active for this cell/session",
                ),
            ),
            child_safe_boundary_required=False,
        )

    if kind in ("alive_lost_binding_idle", "alive_lost_binding_child_active"):
        # ``alive_lost_binding_child_active`` computes the identical
        # "normal" transition here -- the generic child-safety guard
        # in resolve_lane_intent (Packet B) is what turns it into a
        # refusal for this kind, since that kind is by construction
        # always a child hazard.
        return LaneIntentResolution(
            intent="recover-existing",
            observed=observed,
            achieved=False,
            result="not_achieved",
            reason="surface_binding_lost",
            next_transition="adopt through start-lane",
            next_command=_start_lane_command(observed, issue=None),
            evidence=(
                VerificationCheck(
                    name="binding_active_again",
                    source="cmux_surface_bindings",
                    expectation="state == 'active'",
                ),
                VerificationCheck(
                    name="same_session",
                    source="worker_bindings",
                    expectation=f"session_id == {observed.session_id!r}",
                ),
                VerificationCheck(
                    name="roles_status_not_stale",
                    source="roles status",
                    expectation="no stale/drift reported for this lane",
                ),
            ),
            child_safe_boundary_required=False,
        )

    if kind == "stalled_valid_resume":
        return LaneIntentResolution(
            intent="recover-existing",
            observed=observed,
            achieved=False,
            result="not_achieved",
            reason="stalled_restartable",
            next_transition="restart through restart-stalled-lead",
            next_command=("restart-stalled-lead", str(cell)),
            evidence=(
                VerificationCheck(
                    name="restart_exit_zero",
                    source="restart-stalled-lead",
                    expectation="process exit code == 0",
                ),
                VerificationCheck(
                    name="same_identity",
                    source="worker_bindings",
                    expectation=(
                        f"session_id == {observed.session_id!r} or "
                        f"generation == {observed.generation}"
                    ),
                ),
                VerificationCheck(
                    name="single_respawn",
                    source="events",
                    expectation="exactly one respawn_surface event recorded",
                ),
            ),
            child_safe_boundary_required=False,
        )

    if kind == "stalled_invalid_resume":
        return LaneIntentResolution(
            intent="recover-existing",
            observed=observed,
            achieved=False,
            result="refused",
            reason="resume_metadata_unusable",
            next_transition="seat-fresh via submit-handoff then rotate-lead",
            next_command=("submit-handoff", "--cell", str(cell)),
            evidence=(
                VerificationCheck(
                    name="resume_metadata_invalid",
                    source="observed",
                    expectation="resume_metadata in ('missing', 'invalid')",
                ),
                VerificationCheck(
                    name="handoff_submitted",
                    source="handoffs",
                    expectation=f"durable handoff recorded for cell {cell!r}",
                ),
            ),
            child_safe_boundary_required=observed.active_children > 0,
        )

    if kind == "dead_worker":
        issue = observed.runnable_issue_id
        return LaneIntentResolution(
            intent="recover-existing",
            observed=observed,
            achieved=False,
            result="refused",
            reason="worker_dead_nothing_to_recover",
            next_transition="retire dead seat and seat replacement",
            next_command=_start_lane_command(observed, issue=issue),
            evidence=(
                VerificationCheck(
                    name="worker_dead_confirmed",
                    source="managed_claude_worker_alive",
                    expectation="worker_alive is False",
                ),
                VerificationCheck(
                    name="prior_cell_retired",
                    source="project_cells",
                    expectation="prior cell no longer in an active state",
                ),
                VerificationCheck(
                    name="new_binding_active",
                    source="cmux_surface_bindings",
                    expectation="state == 'active' for the replacement seat",
                ),
            ),
            child_safe_boundary_required=False,
        )

    if kind == "empty_runnable":
        issue = observed.runnable_issue_id
        return LaneIntentResolution(
            intent="recover-existing",
            observed=observed,
            achieved=False,
            result="refused",
            reason="nothing_to_recover",
            next_transition="seat the runnable issue through start-lane",
            next_command=_start_lane_command(observed, issue=issue),
            evidence=(
                VerificationCheck(
                    name="issue_admitted",
                    source="admitted_issues",
                    expectation=f"issue {issue!r} queued and dependency_ready",
                ),
                VerificationCheck(
                    name="new_cell_active",
                    source="project_cells",
                    expectation="state active for the lane after start-lane",
                ),
            ),
            child_safe_boundary_required=False,
        )

    # kind == "empty_idle"
    return LaneIntentResolution(
        intent="recover-existing",
        observed=observed,
        achieved=False,
        result="refused",
        reason="nothing_to_recover",
        next_transition=None,
        next_command=None,
        evidence=(
            VerificationCheck(
                name="no_runnable_issue",
                source="admitted_issues",
                expectation="no queued, dependency-ready issue for this project",
            ),
        ),
        child_safe_boundary_required=False,
    )


def _resolve_seat_fresh(observed: ObservedLaneState) -> LaneIntentResolution:
    cell = observed.cell_id
    kind = observed.kind

    if kind in (
        "healthy_active",
        "alive_lost_binding_idle",
        "alive_lost_binding_child_active",
    ):
        # ``alive_lost_binding_child_active`` computes the identical
        # "normal" transition here -- the generic child-safety guard
        # in resolve_lane_intent (Packet B) is what turns it (and any
        # of the other two kinds, when a child hazard is present) into
        # a refusal.
        reason = (
            "existing_lead_running"
            if kind == "healthy_active"
            else "existing_lead_running_binding_lost"
        )
        return LaneIntentResolution(
            intent="seat-fresh",
            observed=observed,
            achieved=False,
            result="not_achieved",
            reason=reason,
            next_transition="submit durable handoff, then rotate-lead",
            next_command=("submit-handoff", "--cell", str(cell)),
            evidence=_seat_fresh_evidence(observed),
            child_safe_boundary_required=False,
        )

    if kind in ("stalled_valid_resume", "stalled_invalid_resume"):
        return LaneIntentResolution(
            intent="seat-fresh",
            observed=observed,
            achieved=False,
            result="not_achieved",
            reason="stalled_lead_rotate",
            next_transition=(
                "rotate-lead (awaiting_handoff/pending are non-terminal "
                "continuations)"
            ),
            next_command=("rotate-lead", "--cell", str(cell)),
            evidence=_seat_fresh_evidence(observed),
            child_safe_boundary_required=False,
        )

    if kind == "dead_worker":
        issue = observed.runnable_issue_id
        if issue is None:
            return LaneIntentResolution(
                intent="seat-fresh",
                observed=observed,
                achieved=False,
                result="refused",
                reason="no_issue_to_seat",
                next_transition=None,
                next_command=None,
                evidence=(),
                child_safe_boundary_required=False,
            )
        return LaneIntentResolution(
            intent="seat-fresh",
            observed=observed,
            achieved=False,
            result="not_achieved",
            reason="dead_seat_reseat",
            next_transition="retire dead seat and seat fresh replacement",
            next_command=_start_lane_command(observed, issue=issue),
            evidence=_fresh_seat_evidence(),
            child_safe_boundary_required=False,
        )

    if kind == "empty_runnable":
        issue = observed.runnable_issue_id
        return LaneIntentResolution(
            intent="seat-fresh",
            observed=observed,
            achieved=False,
            result="not_achieved",
            reason="lane_empty_seat_now",
            next_transition="seat the runnable issue through start-lane",
            next_command=_start_lane_command(observed, issue=issue),
            evidence=_fresh_seat_evidence(),
            child_safe_boundary_required=False,
        )

    # kind == "empty_idle"
    return LaneIntentResolution(
        intent="seat-fresh",
        observed=observed,
        achieved=False,
        result="refused",
        reason="no_issue_to_seat",
        next_transition=None,
        next_command=None,
        evidence=(),
        child_safe_boundary_required=False,
    )
