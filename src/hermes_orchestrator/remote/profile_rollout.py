"""Instance development profile and worker model rollout read model
(INFRA-355, interactive half INFRA-513).

Browser/API integration only. INFRA-282 owns profile versioning,
validation, resolution and rollout (``instance_profiles``, delivered by
INFRA-513 for the ``future_workers`` and ``new_duo_pairs`` scopes, and by
INFRA-515 for ``selected_workers``: one rollout row per selected worker,
shown pending/failed/done; and by INFRA-516 for
``orchestrator_replacement``: one row targeting the active orchestrator
generation, carried out in process by the daemon's tick). This module
only reads; every write goes through the console's prepare/confirm path to
the ``profile_apply``/``profile_retry``/``profile_revert`` Hermes commands
and from there to ``InstanceProfiles``.

* **Desired** configuration comes from the loaded topology and the one
  existing resolver, ``RoleBindingsConfig.resolve(project, role,
  profile=...)``, through the same ``instance_profiles.select_profile``
  selection the launch path uses. No alternative resolution happens here.
* **Effective** configuration is taken from ``role_reconcile.
  observe_roles`` -- the same evidence chain ``roles status`` and the
  dashboard use (active cell -> active worker generation -> active lead
  surface -> that generation's package; ready reviewer channel -> its
  generation's package; active orchestrator surface -> its generation's
  package). Only a live chain with a package for its EXACT live
  generation counts as observed; a live chain without one, or with a
  package back-filled later from current configuration
  (``seat_packages.adopt_active_seats``), is ``unobserved``, and a chain
  that is not live is ``not_running``. Effective is never copied from
  desired, so a changed desired model never labels an old worker as
  already running it.
* **Effective revision** is the ``binding.profile_revision`` of that same
  launched package, and only for an observed launch; a worker launched
  before a profile apply keeps showing the revision (or none) it actually
  launched with.
* Every missing owner operation is reported as ``needs`` text, which the
  console renders as ``unavailable: needs <operation>``.

Views are built field by field. Credential profile aliases, config
directories, prompt text, goals and profile constraints are never read
into a view, and a runtime/model value outside a closed identifier
grammar renders as ``unrecognized`` rather than verbatim.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict

from hermes_orchestrator.db import Database
from hermes_orchestrator.instance_profiles import (
    ORCHESTRATOR_SCOPE,
    WORKER_SCOPE,
    DesiredProfile,
    InstanceProfiles,
    ProfileRefused,
    RevisionCheck,
    Rollout,
    WorkerTarget,
    adoption_mismatches,
    current_rollout,
    current_worker_rollouts,
    duo_pins,
    orchestrator_seat,
    resolve_desired,
    rollout_by_id,
)
from hermes_orchestrator.instance_profiles import SCOPES as PROFILE_SCOPES
from hermes_orchestrator.model_tiers import load_model_tiers
from hermes_orchestrator.project_team_names import TeamColumns
from hermes_orchestrator.role_bindings import ProfileOverlay, RoleBindingsConfig
from hermes_orchestrator.role_reconcile import ObservedRole, observe_roles

ORCHESTRATOR_SEAT_ID = "orchestrator"

#: The four rollout scopes INFRA-282 must support, in display order.
ROLLOUT_SCOPES: tuple[str, ...] = (
    "future_workers",
    "new_duo_pairs",
    "selected_workers",
    "orchestrator_replacement",
)

#: The owner operation each capability needs while it is missing. A
#: capability is available only when its owner operation is wired
#: (:data:`DELIVERED_BY_INSTANCE_PROFILES` with ``InstanceProfiles``),
#: never by guessing.
NEEDS: Mapping[str, str] = {
    "desired_revision": "INFRA-282 versioned instance profile revision",
    "effective_revision": (
        "INFRA-282 effective profile revision recorded on each launched worker"
    ),
    "validate": "INFRA-282 profile validation operation",
    "future_workers": "INFRA-282 apply operation (future workers scope)",
    "new_duo_pairs": "INFRA-282 apply operation (new duo pairs scope)",
    "selected_workers": "INFRA-281 profile-driven worker replacement",
    "orchestrator_replacement": (
        "INFRA-281 orchestrator model replacement by the daemon's tick"
    ),
    "rollout_status": "INFRA-282 rollout status record",
    "retry": "INFRA-282 rollout retry operation",
    "revert": "INFRA-282 rollout revert operation",
}
#: The capabilities ``instance_profiles.InstanceProfiles`` delivers
#: (INFRA-513; ``selected_workers`` INFRA-515; ``orchestrator_replacement``
#: INFRA-516).
DELIVERED_BY_INSTANCE_PROFILES: frozenset[str] = frozenset(
    {
        "desired_revision",
        "effective_revision",
        "validate",
        "future_workers",
        "new_duo_pairs",
        "selected_workers",
        "orchestrator_replacement",
        "rollout_status",
        "retry",
        "revert",
    }
)

#: Display labels for the console page (static text, never data).
SCOPE_LABELS: Mapping[str, str] = {
    "future_workers": "Future workers",
    "new_duo_pairs": "New duo pairs",
    "selected_workers": "Selected existing workers",
    "orchestrator_replacement": "Orchestrator replacement",
}
OPERATION_LABELS: Mapping[str, str] = {
    "desired_revision": "Desired revision",
    "effective_revision": "Effective revision",
    "validate": "Validate",
    "rollout_status": "Rollout status",
    "retry": "Retry failed adoption",
    "revert": "Revert rollout",
}

#: Page text for each observation that yields no effective model.
OBSERVATION_LABELS: Mapping[str, str] = {
    "launched_package": "launched package",
    "no_package_for_generation": (
        "not observed — no package recorded for the live generation"
    ),
    "backfilled_package": (
        "not observed — the generation's package was back-filled later from "
        "configuration, not recorded at launch"
    ),
    "not_running": "not running — no live worker for this role",
    "cell_not_walked": "not observed — cell is not active",
    "team_reviewer_mismatch": (
        "not observed — the duo's reviewer is not the live reviewer channel"
    ),
}

Adoption = Literal[
    "adopted", "not_adopted", "unobserved", "not_running", "desired_unknown"
]
#: A rollout's status: its stored proof (``failed``) or what later rows
#: and observed launches show. ``in_effect`` is a rollout that returned
#: its scope to the base configuration (nothing to observe). ``done``
#: (INFRA-515) is a ``selected_workers`` row whose worker was observed
#: launched on its revision.
RolloutStatus = Literal[
    "pending", "adopted", "failed", "superseded", "reverted", "in_effect", "done"
]
#: Why the effective side is (or is not) known, closed vocabulary.
Observation = Literal[
    "launched_package",  # live chain, package bound for its live generation
    "no_package_for_generation",  # live chain, no package row for it
    "backfilled_package",  # package bound long after the generation began
    "not_running",  # the role's chain is missing or stale
    "cell_not_walked",  # starting/handoff_required/paused cell
    "team_reviewer_mismatch",  # duo's reviewer is not the live channel's
]

_UNRECOGNIZED = "unrecognized"
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/+-]{0,127}")
#: Cell lifecycle states that hold a lane (``cells._ACTIVE_CELL_STATES``).
#: ``role_reconcile`` walks only ``active`` ones; the others are listed
#: with their state and ``cell_not_walked``.
_LIVE_CELL_STATES = ("starting", "active", "handoff_required", "paused")
#: The normal launch path binds a generation's package within the same
#: transaction as the generation itself (milliseconds apart; the
#: orchestrator's package is resolved seconds BEFORE its surface). A
#: package bound more than this long AFTER its generation began was
#: written by ``seat_packages.adopt_active_seats`` (or the orchestrator
#: adoption) from the configuration current at back-fill time, so it
#: says nothing about what that generation was launched with.
BACKFILL_TOLERANCE = timedelta(seconds=60)


def _safe(value: object) -> str | None:
    """A closed-grammar identifier verbatim, ``None`` when absent, and the
    static ``unrecognized`` placeholder for anything else."""

    if value is None:
        return None
    if isinstance(value, str) and _IDENTIFIER.fullmatch(value):
        return value
    return _UNRECOGNIZED


class _View(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ModelSettingView(_View):
    runtime: str | None
    model: str | None


class TemplateView(_View):
    """One role template of the instance profile (desired only)."""

    template: str
    role: str
    runtime: str | None
    model: str | None
    model_tier: str | None
    effort: str | None
    provider: str | None


class WorkerRolloutView(_View):
    seat_id: str
    project_key: str | None
    role: str
    lane_role: str
    #: The lifecycle state of what holds the role: the cell state for a
    #: lane, the channel state for a reviewer, the surface state for the
    #: orchestrator. ``None`` when nothing durable names one.
    lifecycle_state: str | None
    generation: int | None
    package_bound_at: datetime | None
    desired: ModelSettingView | None
    effective: ModelSettingView | None
    observation: Observation
    #: The profile revision a new generation of this role resolves
    #: through (``None``: the base configuration).
    desired_revision: str | None
    #: The profile revision the observed generation's launch package
    #: names; ``None`` when not observed or launched without one.
    effective_revision: str | None
    adoption: Adoption
    #: INFRA-515: the ``selected_workers`` selection token
    #: (``project|role|seat|generation``) for a live Builder or Reviewer
    #: with a known generation; ``None`` when it cannot be selected.
    selection: str | None = None


class DuoRolloutView(_View):
    project_key: str
    team_generation: int
    team_state: str
    updated_at: datetime | None
    implementer: WorkerRolloutView | None
    reviewer: WorkerRolloutView | None


class CapabilityView(_View):
    name: str
    available: bool
    needs: str | None


class RolloutView(_View):
    rollout_id: int
    scope: str
    action: str
    revision_id: str | None
    previous_revision_id: str | None
    reverts_rollout_id: int | None
    status: RolloutStatus
    failure_reason: str | None
    #: The revision's instance-wide implementer model (``None`` for the
    #: base configuration or a per-project-only revision).
    implementer_model: str | None
    created_at: datetime
    #: True for the scope's current rollout -- the only one revert
    #: accepts (retry also accepts a rollout a duo pin names).
    current: bool
    #: Duos pinned to this rollout (they launch on it): a failure here is
    #: shown as ``failed`` and stays retriable even once superseded.
    pinned_duos: int = 0
    #: Launched workers observed on this revision (future workers), or
    #: duos whose both members were (new duo pairs).
    adopted_workers: int
    adopted_duos: int
    #: INFRA-515: the exact worker a ``selected_workers`` row replaces
    #: (``None`` for the broadcast scopes).
    target_project_key: str | None = None
    target_role: str | None = None
    target_seat_id: str | None = None
    target_generation: int | None = None
    #: Why the worker's replacement waits (pending) or what its owner
    #: said when it refused (failed); ``None`` otherwise.
    owner_note: str | None = None
    #: INFRA-516: the daemon tick's journaled step for a pending
    #: ``orchestrator_replacement`` row (``None`` before it starts).
    supervisor_step: str | None = None


class ScopeRevisionView(_View):
    scope: str
    revision_id: str | None
    rollout_id: int | None
    status: RolloutStatus | None


class ValidationIssueView(_View):
    code: str
    field: str


class ProfileValidationView(_View):
    """The typed outcome of validating a proposed profile edit. Writes
    nothing. ``expected_revision`` is the scope's current revision
    (``base`` for none) an apply of this edit must present."""

    scope: str
    implementer_model: str | None
    valid: bool
    revision_id: str | None
    expected_revision: str | None
    issues: tuple[ValidationIssueView, ...]
    #: INFRA-516: the active orchestrator generation an
    #: ``orchestrator_replacement`` apply must present (``None`` for the
    #: other scopes, or when no orchestrator is bound).
    expected_generation: int | None = None


class ProfileRolloutView(_View):
    topology_loaded: bool
    topology_invalid: bool
    #: The ``future_workers`` scope's desired revision (``None``: base).
    desired_revision: str | None
    #: The ``new_duo_pairs`` scope's desired revision (``None``: base).
    new_duo_revision: str | None
    templates: tuple[TemplateView, ...]
    workers: tuple[WorkerRolloutView, ...]
    duos: tuple[DuoRolloutView, ...]
    scopes: tuple[CapabilityView, ...]
    operations: tuple[CapabilityView, ...]
    scope_revisions: tuple[ScopeRevisionView, ...]
    rollouts: tuple[RolloutView, ...]


class ProfileRolloutProvider(Protocol):
    def snapshot(self) -> ProfileRolloutView: ...

    def validate(self, scope: str, implementer_model: str) -> ProfileValidationView: ...


def _parse_time(raw: object) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


class ProfileRolloutService:
    """Read-only :class:`ProfileRolloutProvider` over the live database.

    ``roles`` is the loaded ``Settings.roles`` resolver, ``topology`` the
    loaded ``Settings.topology`` (``None`` for a legacy roles file) and
    ``model_tiers_path`` the config root's ``model-tiers.yaml`` (tier
    default effort; an unreadable file leaves effort ``None``).
    """

    def __init__(
        self,
        database: Database,
        *,
        roles: RoleBindingsConfig,
        topology: Any = None,
        topology_invalid: bool = False,
        model_tiers_path: Path | None = None,
        profiles: InstanceProfiles | None = None,
    ) -> None:
        self._database = database
        self._roles = roles
        self._topology = topology
        self._topology_invalid = topology_invalid
        self._model_tiers_path = model_tiers_path
        self._profiles = profiles

    def _capability(self, name: str) -> CapabilityView:
        needs = NEEDS.get(name)
        if self._profiles is not None and name in DELIVERED_BY_INSTANCE_PROFILES:
            needs = None
        return CapabilityView(name=name, available=needs is None, needs=needs)

    # ------------------------------------------------------------------
    def validate(self, scope: str, implementer_model: str) -> ProfileValidationView:
        """Validate a console edit (the instance-wide implementer model)
        through ``InstanceProfiles.validate``. Zero writes."""

        issues: tuple[ValidationIssueView, ...]
        revision_id: str | None = None
        expected: str | None = None
        generation: int | None = None
        # INFRA-516: the orchestrator scope edits the orchestrator's model.
        role = "orchestrator" if scope == ORCHESTRATOR_SCOPE else "implementer"
        if self._profiles is None:
            issues = (
                ValidationIssueView(code="validate_unavailable", field="profile"),
            )
        else:
            try:
                report = self._profiles.validate(
                    scope, {role: {"model": implementer_model}}
                )
            except ProfileRefused as refused:
                issues = tuple(
                    ValidationIssueView(code=item.code, field=item.field)
                    for item in refused.issues
                ) or (ValidationIssueView(code=refused.code, field="document"),)
            else:
                issues = tuple(
                    ValidationIssueView(code=item.code, field=item.field)
                    for item in report.issues
                )
                revision_id = report.revision_id
            if scope in PROFILE_SCOPES:
                current = self._profiles.current(scope)
                expected = (
                    "base"
                    if current is None or current.revision_id is None
                    else current.revision_id
                )
            if scope == ORCHESTRATOR_SCOPE:
                seat = orchestrator_seat(self._database)
                if seat is None:
                    issues = (
                        *issues,
                        ValidationIssueView(
                            code="orchestrator_unbound", field="orchestrator"
                        ),
                    )
                else:
                    generation = seat.generation
        return ProfileValidationView(
            scope=_safe(scope) or _UNRECOGNIZED,
            implementer_model=_safe(implementer_model),
            valid=not issues,
            revision_id=revision_id,
            expected_revision=expected,
            issues=issues,
            expected_generation=generation,
        )

    # ------------------------------------------------------------------
    def snapshot(self) -> ProfileRolloutView:
        placeholders = ",".join("?" for _ in _LIVE_CELL_STATES)
        with self._database.read_snapshot() as snap:
            project_keys = [
                str(row[0])
                for row in snap.execute(
                    "SELECT project_key FROM project_cells "
                    f"WHERE state IN ({placeholders}) "
                    "UNION SELECT project_key FROM reviewer_channels "
                    "UNION SELECT project_key FROM project_teams "
                    "WHERE state NOT IN ('superseded', 'retired') "
                    "ORDER BY 1",
                    _LIVE_CELL_STATES,
                ).fetchall()
            ]
            observed = observe_roles(snap, project_keys)
            # A lane with no cell at all has nothing to show beside its
            # desired model; every other observation names its holder.
            self._selections: dict[
                tuple[str | None, str], DesiredProfile | None
            ] = {}
            workers = [
                self._worker(snap, role)
                for role in observed
                if role.cell_or_seat_id is not None or role.kind == "orchestrator"
            ]
            cells = snap.execute(
                "SELECT cell_id, project_key, lane_role, state FROM project_cells "
                f"WHERE state IN ({placeholders}) AND state != 'active' "
                "ORDER BY project_key, lane_role, cell_id",
                _LIVE_CELL_STATES,
            ).fetchall()
            teams = snap.execute(
                "SELECT project_key, generation, state, "
                f"{TeamColumns.BUILDER_CELL_ID} AS builder_cell_id, "
                f"{TeamColumns.REVIEWER_THREAD_ID} AS reviewer_thread_id, "
                f"{TeamColumns.REVIEWER_GENERATION} AS reviewer_generation, "
                "updated_at FROM project_teams "
                # one_live_team_per_project: at most one row per project.
                "WHERE state NOT IN ('superseded', 'retired') "
                "ORDER BY project_key"
            ).fetchall()
            for row in cells:
                self._select(snap, str(row["project_key"]), "implementer")
                self._select(snap, str(row["project_key"]), "merger")
            for row in teams:
                self._select(snap, str(row["project_key"]), "merger")
            rollouts: tuple[Rollout, ...] = ()
            pins: dict[str, tuple[int, str | None]] = {}
            overlays: dict[str, ProfileOverlay | None] = {}
            currents: dict[str, int] = {}
            worker_currents: set[int] = set()
            if self._profiles is not None:
                pins = duo_pins(snap)
                # The history list is bounded; each scope's current rollout
                # and every pinned rollout are read by id, whatever their
                # age (correction 3e61578c packet 3).
                listed = {
                    item.rollout_id: item for item in self._profiles.rollouts(snap)
                }
                for scope in (*PROFILE_SCOPES, ORCHESTRATOR_SCOPE):
                    scope_row = current_rollout(snap, scope)
                    if scope_row is not None:
                        currents[scope] = scope_row.rollout_id
                        listed.setdefault(scope_row.rollout_id, scope_row)
                # INFRA-515: every worker's current row, whatever its age,
                # so a pending/failed replacement never scrolls away.
                for worker_row in current_worker_rollouts(snap):
                    worker_currents.add(worker_row.rollout_id)
                    listed.setdefault(worker_row.rollout_id, worker_row)
                for rollout_id, _revision in pins.values():
                    if rollout_id not in listed:
                        pinned = rollout_by_id(snap, rollout_id)
                        if pinned is not None:
                            listed[rollout_id] = pinned
                rollouts = tuple(listed[key] for key in sorted(listed, reverse=True))
                for rollout in rollouts:
                    if rollout.revision_id is not None:
                        overlays[rollout.revision_id] = self._profiles.overlay(
                            rollout.revision_id, snap
                        )

        for row in cells:
            lane_role = str(row["lane_role"])
            workers.append(
                self._unwalked_cell(
                    str(row["cell_id"]),
                    str(row["project_key"]),
                    lane_role,
                    str(row["state"]),
                )
            )
        by_seat = {
            (item.project_key, item.lane_role, item.seat_id): item for item in workers
        }
        channels = {
            item.project_key: item for item in workers if item.lane_role == "merger"
        }

        duos: list[DuoRolloutView] = []
        for row in teams:
            project_key = str(row["project_key"])
            fable_cell = row["builder_cell_id"]
            implementer = (
                None
                if fable_cell is None
                else by_seat.get(
                    (project_key, "development", _safe(str(fable_cell)))
                )
            )
            duos.append(
                DuoRolloutView(
                    project_key=project_key,
                    team_generation=int(row["generation"]),
                    team_state=_safe(row["state"]) or _UNRECOGNIZED,
                    updated_at=_parse_time(row["updated_at"]),
                    implementer=implementer,
                    reviewer=self._team_reviewer(
                        project_key,
                        row["reviewer_thread_id"],
                        row["reviewer_generation"],
                        channels.get(project_key),
                    ),
                )
            )

        rollout_views = _rollout_views(
            rollouts, overlays, workers, duos, pins, currents, worker_currents
        )
        current = {
            view.scope: view
            for view in rollout_views
            if view.current and view.scope not in (WORKER_SCOPE, ORCHESTRATOR_SCOPE)
        }
        return ProfileRolloutView(
            topology_loaded=self._topology is not None,
            topology_invalid=self._topology_invalid,
            desired_revision=_current_revision(current, "future_workers"),
            new_duo_revision=_current_revision(current, "new_duo_pairs"),
            templates=self._templates(self._topology),
            workers=tuple(workers),
            duos=tuple(duos),
            scopes=tuple(self._capability(scope) for scope in ROLLOUT_SCOPES),
            operations=tuple(
                self._capability(name)
                for name in (
                    "desired_revision",
                    "effective_revision",
                    "validate",
                    "rollout_status",
                    "retry",
                    "revert",
                )
            ),
            scope_revisions=(
                ()
                if self._profiles is None
                else tuple(
                    ScopeRevisionView(
                        scope=scope,
                        revision_id=_current_revision(current, scope),
                        rollout_id=(
                            current[scope].rollout_id if scope in current else None
                        ),
                        status=current[scope].status if scope in current else None,
                    )
                    for scope in PROFILE_SCOPES
                )
            ),
            rollouts=rollout_views,
        )

    # ------------------------------------------------------------------
    def _select(self, snap: Any, project_key: str | None, kind: str) -> None:
        """Resolve the desired side of ``(project_key, kind)`` through the
        one desired resolution (``instance_profiles.resolve_desired``, the
        launch path's own selection), memoized per snapshot."""

        key = (project_key, kind)
        if key in self._selections:
            return
        # The resolver has no ``harness`` role (harness lanes bind no
        # package either), so a harness lane's desired model is unknown.
        desired: DesiredProfile | None = None
        if kind in ("orchestrator", "implementer", "merger"):
            check = (
                RevisionCheck(self._roles)
                if self._profiles is None
                else self._profiles.check
            )
            try:
                desired = resolve_desired(snap, check, project_key, kind)
            except ValueError:
                desired = None
        self._selections[key] = desired

    def _desired(
        self, project_key: str | None, kind: str
    ) -> tuple[ModelSettingView | None, str | None]:
        desired = self._selections.get((project_key, kind))
        if desired is None:
            return None, None
        return (
            ModelSettingView(
                runtime=_safe(desired.binding.runtime),
                model=_safe(desired.binding.model),
            ),
            desired.revision_id,
        )

    def _worker(self, snap: Database, role: ObservedRole) -> WorkerRolloutView:
        seat_id = role.cell_or_seat_id or (
            ORCHESTRATOR_SEAT_ID if role.kind == "orchestrator" else None
        )
        self._select(snap, role.project_key, role.kind)
        desired, desired_revision = self._desired(role.project_key, role.kind)
        package_bound_at: datetime | None = None
        effective: ModelSettingView | None = None
        effective_revision: str | None = None
        observation: Observation
        if not role.live:
            observation = "not_running"
        elif role.content_hash is None or seat_id is None or role.generation is None:
            observation = "no_package_for_generation"
        else:
            package_bound_at = _package_bound_at(snap, seat_id, role.generation)
            started_at = _generation_started_at(snap, role, seat_id)
            if (
                package_bound_at is not None
                and started_at is not None
                and package_bound_at - started_at > BACKFILL_TOLERANCE
            ):
                observation = "backfilled_package"
            else:
                observation = "launched_package"
                effective = ModelSettingView(
                    runtime=_safe(role.runtime), model=_safe(role.model)
                )
                effective_revision = _safe(role.profile_revision)
        if role.kind == "implementer" or role.kind == "harness":
            lifecycle = "active" if role.cell_or_seat_id else None
        else:
            lifecycle = _safe(role.surface_state)
        return WorkerRolloutView(
            seat_id=_safe(seat_id) or _UNRECOGNIZED,
            project_key=_safe(role.project_key),
            role=role.kind,
            lane_role=role.lane_role,
            lifecycle_state=lifecycle,
            generation=role.generation,
            package_bound_at=package_bound_at,
            desired=desired,
            effective=effective,
            observation=observation,
            desired_revision=desired_revision,
            effective_revision=effective_revision,
            adoption=_adoption(
                observation, desired, effective, desired_revision, effective_revision
            ),
            selection=_selection(role, seat_id),
        )

    def _unwalked_cell(
        self, cell_id: str, project_key: str, lane_role: str, state: str
    ) -> WorkerRolloutView:
        kind = "implementer" if lane_role == "development" else "harness"
        desired, desired_revision = self._desired(project_key, kind)
        return WorkerRolloutView(
            seat_id=_safe(cell_id) or _UNRECOGNIZED,
            project_key=_safe(project_key),
            role=kind,
            lane_role=lane_role,
            lifecycle_state=_safe(state),
            generation=None,
            package_bound_at=None,
            desired=desired,
            effective=None,
            observation="cell_not_walked",
            desired_revision=desired_revision,
            effective_revision=None,
            adoption="unobserved",
        )

    def _team_reviewer(
        self,
        project_key: str,
        thread_id: object,
        generation: object,
        channel: WorkerRolloutView | None,
    ) -> WorkerRolloutView | None:
        """The duo's reviewer is the team's own ``(sol_thread_id,
        sol_generation)``; it borrows the live channel's observation only
        when the channel names exactly that pair."""

        if thread_id is None:
            return channel
        if (
            channel is not None
            and channel.seat_id == _safe(str(thread_id))
            and channel.generation == generation
        ):
            return channel
        desired, desired_revision = self._desired(project_key, "merger")
        return WorkerRolloutView(
            seat_id=_safe(str(thread_id)) or _UNRECOGNIZED,
            project_key=_safe(project_key),
            role="merger",
            lane_role="merger",
            lifecycle_state=None,
            generation=generation if isinstance(generation, int) else None,
            package_bound_at=None,
            desired=desired,
            effective=None,
            observation="team_reviewer_mismatch",
            desired_revision=desired_revision,
            effective_revision=None,
            adoption="unobserved",
        )

    def _templates(self, topology: Any) -> tuple[TemplateView, ...]:
        if topology is None:
            return ()
        efforts: dict[str, str] = {}
        if self._model_tiers_path is not None:
            try:
                tiers = load_model_tiers(self._model_tiers_path)
            except (OSError, ValueError):
                tiers = {}
            efforts = {name: tier.default_effort for name, tier in tiers.items()}
        views: list[TemplateView] = []
        for name in sorted(topology.templates):
            template = topology.templates[name]
            views.append(
                TemplateView(
                    template=_safe(name) or _UNRECOGNIZED,
                    role=_safe(template.kind) or _UNRECOGNIZED,
                    runtime=_safe(template.runtime),
                    model=_safe(template.model),
                    model_tier=_safe(template.model_tier),
                    effort=_safe(efforts.get(template.model_tier or "")),
                    provider=_safe(template.provider),
                )
            )
        return tuple(views)


def _selection(role: ObservedRole, seat_id: str | None) -> str | None:
    """The selection token of a live Builder/Reviewer (the form value
    ``instance_profiles.parse_worker_tokens`` reads), built only from
    closed-grammar identifiers so it never carries arbitrary text."""

    if not role.live or role.kind not in ("implementer", "merger"):
        return None
    project_key, seat = _safe(role.project_key), _safe(seat_id)
    if role.generation is None or project_key in (None, _UNRECOGNIZED):
        return None
    if seat in (None, _UNRECOGNIZED):
        return None
    return f"{project_key}|{role.kind}|{seat}|{role.generation}"


def _package_bound_at(snap: Database, seat_id: str, generation: int) -> datetime | None:
    return _parse_time(
        snap.scalar(
            "SELECT bound_at FROM seat_package_bindings "
            "WHERE seat_id = ? AND generation = ?",
            (seat_id, generation),
        )
    )


def _generation_started_at(
    snap: Database, role: ObservedRole, seat_id: str
) -> datetime | None:
    """When the observed generation itself began, where a durable row
    records it: the lane's ``worker_bindings.bound_at`` and the
    orchestrator surface's ``created_at``. ``reviewer_channels`` keeps no
    per-generation start, so a reviewer package is never judged
    back-filled (documented limitation)."""

    if role.kind in ("implementer", "harness"):
        raw = snap.scalar(
            "SELECT bound_at FROM worker_bindings WHERE cell_id = ? "
            "AND generation = ?",
            (seat_id, role.generation),
        )
    elif role.kind == "orchestrator":
        raw = snap.scalar(
            "SELECT created_at FROM cmux_surface_bindings "
            "WHERE role = 'orchestrator' AND generation = ? AND state = 'active'",
            (role.generation,),
        )
    else:
        return None
    return _parse_time(raw)


def _adoption(
    observation: Observation,
    desired: ModelSettingView | None,
    effective: ModelSettingView | None,
    desired_revision: str | None = None,
    effective_revision: str | None = None,
) -> Adoption:
    if observation == "not_running":
        return "not_running"
    if effective is None or effective.model in (None, _UNRECOGNIZED):
        return "unobserved"
    if desired is None:
        return "desired_unknown"
    if effective.runtime is not None and effective.runtime != desired.runtime:
        return "not_adopted"
    # INFRA-513: the one adoption predicate ``roles status`` uses too --
    # the desired model AND the desired profile revision.
    if adoption_mismatches(
        desired_model=desired.model,
        desired_revision=desired_revision,
        model=effective.model,
        profile_revision=effective_revision,
    ):
        return "not_adopted"
    return "adopted"


def _target_fields(target: WorkerTarget | None) -> dict[str, Any]:
    if target is None:
        return {}
    return {
        "target_project_key": _safe(target.project_key),
        "target_role": _safe(target.role),
        "target_seat_id": _safe(target.seat_id),
        "target_generation": target.generation,
    }


def _current_revision(current: Mapping[str, RolloutView], scope: str) -> str | None:
    view = current.get(scope)
    return None if view is None else view.revision_id


def _rollout_views(
    rollouts: tuple[Rollout, ...],
    overlays: Mapping[str, ProfileOverlay | None],
    workers: list[WorkerRolloutView],
    duos: list[DuoRolloutView],
    pins: Mapping[str, tuple[int, str | None]],
    currents: Mapping[str, int],
    worker_currents: frozenset[int] | set[int] = frozenset(),
) -> tuple[RolloutView, ...]:
    """Each rollout with its status derived from later rows and observed
    launches -- never from desired configuration. ``currents`` names each
    scope's current rollout (read by id, not from the listed window);
    ``worker_currents`` each worker's current ``selected_workers`` row,
    whose ``done``/``failed``/``pending`` is the row's own recorded
    proof (INFRA-515)."""

    reverted = {r.reverts_rollout_id for r in rollouts if r.reverts_rollout_id}
    views: list[RolloutView] = []
    for rollout in rollouts:
        target = rollout.target
        orchestrator = rollout.scope == ORCHESTRATOR_SCOPE
        current = (
            rollout.rollout_id in worker_currents
            if target is not None and not orchestrator
            else currents.get(rollout.scope) == rollout.rollout_id
        )
        pinned_duos = sum(
            1
            for rollout_id, _revision in pins.values()
            if rollout_id == rollout.rollout_id
        )
        revision = rollout.revision_id
        adopted_workers = 0
        adopted_duos = 0
        if revision is not None:
            adopted_workers = sum(
                1
                for item in workers
                if item.observation == "launched_package"
                and item.effective_revision == revision
            )
            adopted_duos = sum(
                1
                for duo in duos
                if pins.get(duo.project_key, (None,))[0] == rollout.rollout_id
                and duo.implementer is not None
                and duo.reviewer is not None
                and duo.implementer.effective_revision == revision
                and duo.reviewer.effective_revision == revision
            )
        status: RolloutStatus
        if rollout.rollout_id in reverted:
            status = "reverted"
        elif rollout.state == "failed" and (current or pinned_duos):
            # A pinned duo still launches on it: its failure stays shown.
            status = "failed"
        elif not current:
            status = "superseded"
        elif orchestrator:
            # INFRA-516: the daemon tick's recorded outcome (a revert to
            # the base configuration still restarts the orchestrator).
            status = "done" if rollout.state == "done" else "pending"
        elif revision is None:
            status = "in_effect"
        elif target is not None:
            status = "done" if rollout.state == "done" else "pending"
        elif (
            adopted_duos if rollout.scope == "new_duo_pairs" else adopted_workers
        ) > 0:
            status = "adopted"
        else:
            status = "pending"
        overlay = overlays.get(revision) if revision is not None else None
        override = (
            None
            if overlay is None
            else overlay.orchestrator
            if orchestrator
            else overlay.implementer
        )
        model = None if override is None else override.model
        views.append(
            RolloutView(
                rollout_id=rollout.rollout_id,
                scope=rollout.scope,
                action=rollout.action,
                revision_id=_safe(revision),
                previous_revision_id=_safe(rollout.previous_revision_id),
                reverts_rollout_id=rollout.reverts_rollout_id,
                status=status,
                failure_reason=_safe(rollout.failure_reason),
                implementer_model=_safe(model),
                created_at=rollout.created_at,
                current=current,
                pinned_duos=pinned_duos,
                adopted_workers=adopted_workers,
                adopted_duos=adopted_duos,
                owner_note=_safe(rollout.owner_note),
                supervisor_step=rollout.supervisor_step,
                **_target_fields(target),
            )
        )
    return tuple(views)
