"""Versioned instance development profiles and their scoped rollouts
(INFRA-282 operations 1-4, delivered by INFRA-513).

One state database is one Harness instance, so everything here is that
instance's profile; two instances never share a revision or a rollout.

* **Revision** (operation 1). A profile revision is an immutable
  :class:`~hermes_orchestrator.role_bindings.ProfileOverlay` stored in
  canonical JSON under a content-derived ``revision_id``. Precedence lives
  in the one resolver, ``RoleBindingsConfig.resolve(..., profile=...)``;
  nothing here resolves a role.
* **Effective revision** (operation 2). Launches resolve through
  :func:`select_profile` inside ``SeatPackageBinder``; the chosen revision
  id rides the bound package's ``binding.profile_revision`` so it is part
  of the content hash and ``role_reconcile`` observes it from the exact
  launched package. With no revision in effect the key is absent and every
  package hash is byte-identical to before profiles existed.
* **Validate** (operation 3). :func:`validate_profile` is pure: typed
  :class:`ValidationIssue` codes, no reads of the database and no writes.
* **Apply / retry / revert** (operation 4). :class:`InstanceProfiles`
  owns the only writes. A scope's CURRENT rollout is its highest
  ``rollout_id``; its revision is the scope's desired revision. Apply is a
  compare-and-set on that revision inside one ``BEGIN IMMEDIATE``
  transaction, keyed by an idempotency key; repeating the same request
  writes nothing, and applying the revision already in effect writes only
  its key's no-op journal row (so a replay stays ``unchanged``).

Scopes: ``future_workers`` (every implementer/merger generation
launched from now on), ``new_duo_pairs`` (only duos commissioned from
now on; both members, and later replacements of either, resolve the
revision pinned when the first member launched) and, since INFRA-515
(operation 5), ``selected_workers``: named live workers are REPLACED
through their existing owners (``request_checkpoint`` -> ``rotate-lead``
for a Builder, ``replace_reviewer_member`` via the review-seat relaunch
for a Reviewer) and each is tracked by its own rollout row until its
launched package names the revision (see :meth:`InstanceProfiles.
apply_workers` and :meth:`InstanceProfiles.drive_workers`), and, since
INFRA-516 (operation 6), ``orchestrator_replacement``: the orchestrator
is moved onto a revision's ``orchestrator.model`` by the daemon's own
tick (``orchestrator_replacement.OrchestratorReplacement``:
``adopt_binding(expected_generation)`` in process, then a self-restart
that the next daemon process verifies),
tracked by one rollout row (see :meth:`InstanceProfiles.
apply_orchestrator`). In the worker scopes only the implementer's
``model`` may change; in the orchestrator scope only the orchestrator's
``model``. Runtime/provider and merger changes are refused, because
other readers (merge dispatch, reviewer identity) still resolve without
a profile.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, cast

from pydantic import ValidationError

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.launch_packages import MODEL_PATTERN
from hermes_orchestrator.model_tiers import load_model_tiers
from hermes_orchestrator.project_team_names import TeamColumns
from hermes_orchestrator.role_bindings import (
    ProfileOverlay,
    RoleBinding,
    RoleBindingOverride,
    RoleBindingsConfig,
)

#: The broadcast scopes (one current rollout per scope), display order.
SCOPES: tuple[str, ...] = ("future_workers", "new_duo_pairs")
#: INFRA-515: the per-worker scope. Its rows carry a :class:`WorkerTarget`
#: and a worker's CURRENT row is the highest ``rollout_id`` for its
#: ``(project_key, role)``; there is no scope-wide current rollout.
WORKER_SCOPE = "selected_workers"
#: INFRA-516: the orchestrator scope. ONE row per apply, targeting the
#: orchestrator seat's active generation; the scope's current row (its
#: highest ``rollout_id``) is what the orchestrator's next generation
#: resolves (:func:`select_profile`).
ORCHESTRATOR_SCOPE = "orchestrator_replacement"
#: The orchestrator's seat id, role and (empty) project key on its rows.
ORCHESTRATOR_SEAT = "orchestrator"
ORCHESTRATOR_ROLE = "orchestrator"
#: Scopes another owner delivers; refused here with ``scope_needs_owner``.
#: Empty since INFRA-516 delivered the last one.
OWNER_SCOPES: Mapping[str, str] = {}
#: The daemon tick's durable steps on a pending orchestrator row, in
#: order (``orchestrator_replacement.OrchestratorReplacement``).
SUPERVISOR_STEPS: tuple[str, ...] = ("adopting", "restarting")
#: Roles whose launches resolve through a profile revision.
PROFILE_ROLES: tuple[str, ...] = ("implementer", "merger")
#: The one role input a revision may change in this slice.
CHANGEABLE_FIELDS: frozenset[str] = frozenset({"model"})
#: ``binding`` key of a launched package naming its profile revision.
PACKAGE_REVISION_KEY = "profile_revision"
#: Idempotency-key namespace reserved for reverts; apply refuses it.
REVERT_KEY_PREFIX = "revert:"

_FIELD_CODES: Mapping[str, str] = {
    "runtime": "unsupported_runtime_change",
    "provider": "unsupported_provider_change",
}
_LIVE_TEAM_EXCLUDED = ("superseded", "retired")


def _utc_now() -> datetime:
    return datetime.now(UTC)


# ---------------------------------------------------------------------------
# Documents and revisions


@dataclass(frozen=True, slots=True)
class ValidationIssue:
    """One typed validation failure. ``field`` names the document path;
    ``code`` is closed vocabulary. Neither carries a submitted value."""

    code: str
    field: str

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code, "field": self.field}


class ProfileRefused(ValueError):
    """A refused profile operation; nothing was written.

    ``str(error)`` is the static code, so the strict command boundary can
    report it as a ``rejected`` reason without leaking any value."""

    def __init__(self, code: str, issues: Iterable[ValidationIssue] = ()) -> None:
        super().__init__(code)
        self.code = code
        self.issues = tuple(issues)


def parse_document(raw: object) -> ProfileOverlay:
    """A proposed profile document as a :class:`ProfileOverlay`, or
    :class:`ProfileRefused` ``invalid_document``."""

    if isinstance(raw, ProfileOverlay):
        return raw
    try:
        return ProfileOverlay.model_validate(raw)
    except ValidationError:
        raise ProfileRefused(
            "invalid_document", (ValidationIssue("invalid_document", "document"),)
        ) from None


def _prune(value: Any) -> Any:
    if isinstance(value, dict):
        pruned = {key: _prune(item) for key, item in value.items()}
        return {key: item for key, item in pruned.items() if item not in ({}, None)}
    return value


def canonical_document(overlay: ProfileOverlay) -> str:
    """Deterministic JSON of the fields a revision actually sets."""

    return json.dumps(
        _prune(overlay.model_dump(mode="json", exclude_none=True)),
        sort_keys=True,
        separators=(",", ":"),
    )


def revision_id_for(overlay: ProfileOverlay) -> str:
    digest = hashlib.sha256(canonical_document(overlay).encode("utf-8")).hexdigest()
    return f"pr-{digest[:20]}"


def _overrides(
    overlay: ProfileOverlay,
) -> Iterable[tuple[str | None, str, RoleBindingOverride]]:
    for role in ("orchestrator", "implementer", "merger"):
        override = getattr(overlay, role)
        if override is not None:
            yield None, role, override
    for project_key, project in overlay.projects.items():
        for role in ("implementer", "merger"):
            override = getattr(project, role)
            if override is not None:
                yield project_key, role, override


def _set_fields(override: RoleBindingOverride) -> list[str]:
    return [
        name
        for name, value in override.model_dump(exclude_none=True).items()
        if value is not None
    ]


def validate_profile(
    document: ProfileOverlay,
    *,
    scope: str,
    roles: RoleBindingsConfig,
    known_projects: Collection[str] | None = None,
    known_models: Collection[str] | None = None,
) -> tuple[ValidationIssue, ...]:
    """Every reason ``document`` cannot be applied with ``scope``.

    Pure: reads only its arguments. ``known_projects``/``known_models``
    ``None`` skips those membership checks (the launch-time re-check uses
    that, since the configured sets are an apply-time concern)."""

    if scope == ORCHESTRATOR_SCOPE:
        return _orchestrator_issues(document, roles, known_models)
    issues: list[ValidationIssue] = []
    if scope in OWNER_SCOPES:
        issues.append(ValidationIssue("scope_needs_owner", "scope"))
    elif scope not in SCOPES and scope != WORKER_SCOPE:
        issues.append(ValidationIssue("unknown_scope", "scope"))

    entries = list(_overrides(document))
    if not entries:
        issues.append(ValidationIssue("empty_profile", "document"))
    for project_key, role, override in entries:
        path = role if project_key is None else f"projects.{project_key}.{role}"
        if (
            project_key is not None
            and known_projects is not None
            and (project_key not in known_projects)
        ):
            issues.append(ValidationIssue("unknown_project", path))
        if role != "implementer":
            issues.append(ValidationIssue("unsupported_role", path))
            continue
        issues.extend(_override_issues(override, path, known_models))

    if not issues:
        issues.extend(_resolution_issues(document, roles, known_projects))
    return tuple(issues)


def _override_issues(
    override: RoleBindingOverride,
    path: str,
    known_models: Collection[str] | None,
) -> list[ValidationIssue]:
    """One role override's field and model issues (model-only today)."""

    issues: list[ValidationIssue] = []
    fields = _set_fields(override)
    if not fields:
        issues.append(ValidationIssue("empty_override", path))
    for name in sorted(fields):
        if name not in CHANGEABLE_FIELDS:
            issues.append(
                ValidationIssue(
                    _FIELD_CODES.get(name, "unsupported_field"), f"{path}.{name}"
                )
            )
    model = override.model
    if model is None:
        return issues
    if MODEL_PATTERN.fullmatch(model) is None:
        issues.append(ValidationIssue("invalid_model", f"{path}.model"))
    elif known_models is not None and model not in known_models:
        issues.append(ValidationIssue("unknown_model", f"{path}.model"))
    return issues


def _orchestrator_issues(
    document: ProfileOverlay,
    roles: RoleBindingsConfig,
    known_models: Collection[str] | None,
) -> tuple[ValidationIssue, ...]:
    """INFRA-516: the orchestrator scope admits exactly one override --
    the top-level ``orchestrator`` model -- and only for a CONFIGURED
    orchestrator role (an unconfigured one launches the legacy command,
    which no package, and so no revision, ever reaches:
    ``orchestrator_unconfigured``). Every other role is
    ``unsupported_role``; the result must resolve through the one
    resolver (``binding_invalid``)."""

    issues: list[ValidationIssue] = []
    entries = list(_overrides(document))
    if not entries:
        issues.append(ValidationIssue("empty_profile", "document"))
    for project_key, role, override in entries:
        path = role if project_key is None else f"projects.{project_key}.{role}"
        if role != ORCHESTRATOR_ROLE:
            issues.append(ValidationIssue("unsupported_role", path))
            continue
        issues.extend(_override_issues(override, path, known_models))
    if roles.orchestrator is None:
        issues.append(ValidationIssue("orchestrator_unconfigured", "orchestrator"))
    if not issues:
        try:
            roles.resolve(None, ORCHESTRATOR_ROLE, profile=document)
        except ValueError:
            issues.append(ValidationIssue("binding_invalid", "orchestrator"))
    return tuple(issues)


def _resolution_issues(
    document: ProfileOverlay,
    roles: RoleBindingsConfig,
    known_projects: Collection[str] | None,
) -> list[ValidationIssue]:
    """Resolve every implementer the revision can reach through the one
    resolver; a binding it rejects is ``binding_invalid``."""

    projects: set[str | None] = {None, *roles.projects, *document.projects}
    if known_projects is not None:
        projects.update(known_projects)
    issues: list[ValidationIssue] = []
    for project_key in sorted(projects, key=lambda key: key or ""):
        try:
            roles.resolve(project_key, "implementer", profile=document)
        except ValueError:
            path = "implementer" if project_key is None else f"projects.{project_key}"
            issues.append(ValidationIssue("binding_invalid", path))
    return issues


def known_models_from(path: Path | None) -> frozenset[str] | None:
    """The models ``config/model-tiers.yaml`` declares, or ``None`` when
    the file is absent or unreadable (the membership check is skipped)."""

    if path is None:
        return None
    try:
        tiers = load_model_tiers(path)
    except (OSError, ValueError):
        return None
    return frozenset(tier.model for tier in tiers.values())


@dataclass(frozen=True, slots=True)
class RevisionCheck:
    """The ONE definition of "a revision resolves" (correction 3e61578c
    packet 0): retry, revert, a launch's selection and the desired readers
    all ask :meth:`issues`, so a rollout retry reports failed is never
    adopted by a launch and a revision a launch adopts is never reported
    failed. ``known_projects``/``model_tiers_path`` ``None`` skip those
    membership checks (only desired readers with no configuration root
    do that; a failure a launch records is then what they read, since a
    ``failed`` rollout never resolves -- see :func:`select_profile`)."""

    roles: RoleBindingsConfig
    known_projects: frozenset[str] | None = None
    model_tiers_path: Path | None = None

    @classmethod
    def from_settings(cls, settings: Any) -> RevisionCheck:
        """The check a runtime composed from ``settings`` applies: its
        roles, its configured projects and ``config/model-tiers.yaml``."""

        roles: RoleBindingsConfig = settings.roles
        return cls(
            roles,
            frozenset(settings.projects) | frozenset(roles.projects),
            Path(settings.repo_root) / "config" / "model-tiers.yaml",
        )

    def issues(
        self, overlay: ProfileOverlay, scope: str
    ) -> tuple[ValidationIssue, ...]:
        return validate_profile(
            overlay,
            scope=scope,
            roles=self.roles,
            known_projects=(
                None
                if self.known_projects is None
                else self.known_projects | frozenset(self.roles.projects)
            ),
            known_models=known_models_from(self.model_tiers_path),
        )


# ---------------------------------------------------------------------------
# Durable rollouts


class _Reader(Protocol):
    def execute(self, sql: str, parameters: tuple[Any, ...] = ...) -> Any: ...


@dataclass(frozen=True, slots=True)
class WorkerTarget:
    """INFRA-515: one exact worker a ``selected_workers`` row replaces.

    ``seat_id`` is the Builder's development cell id or the Reviewer's
    seat thread id (``reviewer-seat:<project>``); ``generation`` is the
    live generation the requester saw (the cell's worker generation, or
    the reviewer channel's generation -- the key its launch package is
    bound under); ``session_id`` is that generation's session, filled in
    from durable rows at apply/retry time (``None`` when a reviewer
    channel names no seat session)."""

    project_key: str
    role: str
    seat_id: str
    generation: int
    session_id: str | None = None

    @property
    def token(self) -> str:
        """The selection token a console form carries for this worker."""

        return f"{self.project_key}|{self.role}|{self.seat_id}|{self.generation}"

    def as_dict(self) -> dict[str, Any]:
        return {
            "project_key": self.project_key,
            "role": self.role,
            "seat_id": self.seat_id,
            "generation": self.generation,
            "session_id": self.session_id,
        }


def parse_worker_tokens(raw: str) -> tuple[WorkerTarget, ...]:
    """The comma-separated ``project|role|seat|generation`` selection, or
    :class:`ProfileRefused` ``invalid_worker_selection`` (empty, malformed,
    a role no profile resolves, or one ``(project, role)`` named twice --
    a launch selects per project and role, so two rows would compete)."""

    targets: list[WorkerTarget] = []
    for token in (part.strip() for part in raw.split(",")):
        fields = token.split("|")
        if len(fields) != 4 or not all(fields) or not fields[3].isdigit():
            raise ProfileRefused("invalid_worker_selection")
        project_key, role, seat_id, generation = fields
        if role not in PROFILE_ROLES:
            raise ProfileRefused("invalid_worker_selection")
        targets.append(WorkerTarget(project_key, role, seat_id, int(generation)))
    if len({(t.project_key, t.role) for t in targets}) != len(targets):
        raise ProfileRefused("invalid_worker_selection")
    return tuple(targets)


@dataclass(frozen=True, slots=True)
class Rollout:
    rollout_id: int
    scope: str
    action: str
    revision_id: str | None
    previous_revision_id: str | None
    reverts_rollout_id: int | None
    state: str
    failure_reason: str | None
    requested_by: str
    created_at: datetime
    updated_at: datetime
    #: INFRA-515: set for and only for ``selected_workers`` rows.
    target: WorkerTarget | None = None
    request_key: str | None = None
    owner_note: str | None = None
    #: INFRA-516: the daemon tick's journal on a pending orchestrator row.
    supervisor_step: str | None = None
    supervisor_step_at: str | None = None

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "rollout_id": self.rollout_id,
            "scope": self.scope,
            "action": self.action,
            "revision_id": self.revision_id,
            "previous_revision_id": self.previous_revision_id,
            "reverts_rollout_id": self.reverts_rollout_id,
            "state": self.state,
            "failure_reason": self.failure_reason,
        }
        if self.target is not None:
            # Only a worker row carries it, so every broadcast-scope
            # payload stays byte-identical to INFRA-513's.
            payload["target"] = self.target.as_dict()
            payload["owner_note"] = self.owner_note
        if self.scope == ORCHESTRATOR_SCOPE:
            payload["supervisor_step"] = self.supervisor_step
        return payload


@dataclass(frozen=True, slots=True)
class RolloutOutcome:
    """``code``: ``applied``, ``replayed``, ``unchanged``, ``retried``,
    ``reverted``. ``next_command``: set only on a Builder worker revert
    that lands after the row's checkpoint was filed -- the rotation that
    checkpoint started is no longer driven by the rollout, so the command
    that finishes it is named."""

    code: str
    rollout: Rollout
    next_command: str | None = None

    def as_dict(self) -> dict[str, Any]:
        payload = {"outcome": self.code, **self.rollout.as_dict()}
        if self.next_command is not None:
            payload["next_command"] = self.next_command
        return payload


@dataclass(frozen=True, slots=True)
class WorkerRolloutOutcome:
    """INFRA-515: a ``selected_workers`` apply -- one row per worker.
    ``code``: ``applied`` or ``replayed``."""

    code: str
    revision_id: str
    rollouts: tuple[Rollout, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.code,
            "scope": WORKER_SCOPE,
            "revision_id": self.revision_id,
            "rollouts": [rollout.as_dict() for rollout in self.rollouts],
        }


@dataclass(frozen=True, slots=True)
class WorkerStep:
    """What one :meth:`InstanceProfiles.drive_workers` pass did for one
    worker row: ``done``/``failed`` (recorded), ``replacing`` (the owner
    accepted or is progressing it; ``code`` is its wait reason, if any)
    or ``waiting`` (the worker is not the targeted generation and not yet
    observed on the revision, or the row changed under this pass). An
    owner that RAISED is ``failed`` with code ``owner_error`` and the
    exception in ``detail``."""

    rollout_id: int
    status: str
    code: str | None = None
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class ValidationReport:
    revision_id: str | None
    issues: tuple[ValidationIssue, ...]

    @property
    def valid(self) -> bool:
        return not self.issues


def _rollout(row: Any) -> Rollout:
    return Rollout(
        rollout_id=int(row["rollout_id"]),
        scope=str(row["scope"]),
        action=str(row["action"]),
        revision_id=row["revision_id"],
        previous_revision_id=row["previous_revision_id"],
        reverts_rollout_id=(
            None
            if row["reverts_rollout_id"] is None
            else int(row["reverts_rollout_id"])
        ),
        state=str(row["state"]),
        failure_reason=row["failure_reason"],
        requested_by=str(row["requested_by"]),
        created_at=datetime.fromisoformat(str(row["created_at"])),
        updated_at=datetime.fromisoformat(str(row["updated_at"])),
        target=(
            None
            if row["target_project_key"] is None
            else WorkerTarget(
                project_key=str(row["target_project_key"]),
                role=str(row["target_role"]),
                seat_id=str(row["target_seat_id"]),
                generation=int(row["target_generation"]),
                session_id=row["target_session_id"],
            )
        ),
        request_key=row["request_key"],
        owner_note=row["owner_note"],
        supervisor_step=row["supervisor_step"],
        supervisor_step_at=row["supervisor_step_at"],
    )


def current_rollout(reader: _Reader, scope: str) -> Rollout | None:
    """The scope's current rollout: its highest ``rollout_id``."""

    row = reader.execute(
        "SELECT * FROM profile_rollouts WHERE scope = ? "
        "ORDER BY rollout_id DESC LIMIT 1",
        (scope,),
    ).fetchone()
    return None if row is None else _rollout(row)


def rollout_by_id(reader: _Reader, rollout_id: int) -> Rollout | None:
    row = reader.execute(
        "SELECT * FROM profile_rollouts WHERE rollout_id = ?", (rollout_id,)
    ).fetchone()
    return None if row is None else _rollout(row)


def current_worker_rollout(
    reader: _Reader, project_key: str, role: str
) -> Rollout | None:
    """INFRA-515: the worker's CURRENT ``selected_workers`` row -- its
    highest ``rollout_id`` for ``(project_key, role)`` -- or ``None``."""

    # The scope is a literal, never a parameter, so SQLite can use the
    # partial ``profile_rollouts_target`` index (its WHERE names it).
    row = reader.execute(
        "SELECT * FROM profile_rollouts WHERE scope = 'selected_workers' "
        "AND target_project_key = ? AND target_role = ? "
        "ORDER BY rollout_id DESC LIMIT 1",
        (project_key, role),
    ).fetchone()
    return None if row is None else _rollout(row)


def current_worker_rollouts(reader: _Reader) -> tuple[Rollout, ...]:
    """Every worker's current ``selected_workers`` row, oldest first."""

    rows = reader.execute(
        "SELECT * FROM profile_rollouts AS r "
        "WHERE r.scope = 'selected_workers' "
        "AND r.rollout_id = (SELECT MAX(l.rollout_id) FROM profile_rollouts "
        "AS l WHERE l.scope = 'selected_workers' "
        "AND l.target_project_key = r.target_project_key "
        "AND l.target_role = r.target_role) ORDER BY r.rollout_id"
    ).fetchall()
    return tuple(_rollout(row) for row in rows)


@dataclass(frozen=True, slots=True)
class LiveWorker:
    """INFRA-515: the worker durably holding ``(project_key, role)`` now,
    as ``role_reconcile`` observes it (the chain /console/profiles lists).

    ``live``: the walk reached a live stage (``seat_unproven``/``ready``)
    -- for a Builder that includes its ACTIVE lead surface binding.
    ``bound``: a launch package is recorded for exactly this generation,
    and ``profile_revision`` is what that package names."""

    seat_id: str
    generation: int
    session_id: str | None
    live: bool
    bound: bool
    profile_revision: str | None

    def is_incumbent(self, target: WorkerTarget) -> bool:
        """True while the exact generation a row targets still runs."""

        return (
            self.live
            and self.seat_id == target.seat_id
            and self.generation == target.generation
            and self.session_id == target.session_id
        )


def live_worker(
    reader: _Reader, project_key: str, role: str, *, checkpointing: bool = False
) -> LiveWorker | None:
    """The worker holding ``(project_key, role)``, walked by
    ``role_reconcile``'s OWN chain walkers (cell -> active worker binding
    -> active lead surface -> package; reviewer channel -> package), so
    the console that offers a worker and the driver that replaces it
    agree. ``None`` when nothing holds the role.

    ``checkpointing``: also walk a ``handoff_required`` Builder cell. A
    checkpoint request (the Builder replacement's first step) moves the
    cell there while its incumbent still runs, so the driver and a retry
    must still see that incumbent; selection (apply) does not."""

    # role_reconcile imports this module; import its walkers lazily.
    from hermes_orchestrator.role_reconcile import (
        _LIVE_STAGES,
        _walk_lane,
        _walk_merger,
        _walk_orchestrator,
    )

    database = cast(Database, reader)
    if role == ORCHESTRATOR_ROLE:
        # INFRA-516: the ONE active orchestrator surface binding and the
        # package bound for its generation (``roles status``' own walk).
        chain = _walk_orchestrator(database)
        if chain.generation is None or chain.surface_state != "active":
            return None
        return LiveWorker(
            seat_id=ORCHESTRATOR_SEAT,
            generation=chain.generation,
            session_id=chain.session_id,
            live=chain.stage in _LIVE_STAGES,
            bound=chain.stage == "ready",
            profile_revision=chain.profile_revision,
        )
    if role == "implementer":
        states = ("active", "handoff_required") if checkpointing else ("active",)
        chain = _walk_lane(database, project_key, "development", cell_states=states)
    elif role == "merger":
        chain = _walk_merger(database, project_key)
    else:
        return None
    if chain.cell_or_seat_id is None or chain.generation is None:
        return None
    session = chain.session_id
    if role == "merger":
        # The channel walk names no session; the seat's active binding does.
        seat = reader.execute(
            "SELECT session_id FROM worker_bindings WHERE cell_id = ? "
            "AND state = 'active'",
            (chain.cell_or_seat_id,),
        ).fetchone()
        session = None if seat is None else str(seat["session_id"])
    return LiveWorker(
        seat_id=chain.cell_or_seat_id,
        generation=chain.generation,
        session_id=session,
        live=chain.stage in _LIVE_STAGES,
        bound=chain.stage == "ready",
        profile_revision=chain.profile_revision,
    )


@dataclass(frozen=True, slots=True)
class OwnerAnswer:
    """What the replacing owner said about one worker this tick.

    ``failure``: the owner REFUSED this exact worker, or its replacement
    is blocked for good (a static code; the row is recorded ``failed``
    and cleared by the code's remedy plus a retry). ``None`` is progress:
    requested, queued, waiting on a handoff, a lease or a switch --
    driven again next tick. ``note``: the owner's own reason text (why it
    waits, or the detail behind ``failure``), kept on the row as
    ``owner_note`` for the console."""

    failure: str | None = None
    note: str | None = None


class WorkerReplacer(Protocol):
    """INFRA-515 port: replace ONE exact worker through its existing owner.

    A raise is recorded as ``failed`` ``owner_error`` (retryable). The
    production implementation is ``cli._ProfileWorkerReplacer``; the
    owners it calls re-check the exact session/generation themselves."""

    async def replace(self, target: WorkerTarget) -> OwnerAnswer: ...


def load_overlay(reader: _Reader, revision_id: str) -> ProfileOverlay | None:
    """The stored revision's document, ``None`` when missing or corrupt."""

    raw = reader.execute(
        "SELECT document_json FROM profile_revisions WHERE revision_id = ?",
        (revision_id,),
    ).fetchone()
    if raw is None:
        return None
    try:
        overlay = ProfileOverlay.model_validate(json.loads(str(raw[0])))
    except (ValueError, ValidationError):
        return None
    return overlay if revision_id_for(overlay) == revision_id else None


def _event(
    connection: sqlite3.Connection,
    events: EventStore,
    event_type: str,
    rollout: Rollout,
    actor: str,
) -> None:
    events.append(
        connection,
        EventInput(
            event_type=event_type,
            aggregate_type="profile_rollout",
            aggregate_id=str(rollout.rollout_id),
            payload=rollout.as_dict(),
            actor=actor,
        ),
    )


#: The ``handoff_requests`` reason a Builder replacement files through
#: ``request_rotation`` (session kind: stored verbatim).
CHECKPOINT_REASON = "profile_rollout"


def _filed_checkpoint_command(
    reader: _Reader, rollout: Rollout
) -> str | None:
    """The ``rotate-lead`` command that finishes a Builder rotation this
    worker row started, when the row is reverted after its checkpoint was
    filed and the cell still waits in ``handoff_required``; else ``None``.
    (A queued or attempted rotation is resumed by the daemon on its own;
    running the command is then harmless.)"""

    target = rollout.target
    if target is None or target.role != "implementer" or rollout.action != "apply":
        return None
    filed = reader.execute(
        "SELECT 1 FROM project_cells AS c WHERE c.cell_id = ? "
        "AND c.state = 'handoff_required' AND EXISTS (SELECT 1 FROM "
        "handoff_requests AS r WHERE r.cell_id = c.cell_id AND r.reason = ? "
        "AND r.requested_at >= ?)",
        (target.seat_id, CHECKPOINT_REASON, rollout.created_at.isoformat()),
    ).fetchone()
    if filed is None:
        return None
    return f"hermes-orchestrator rotate-lead --cell {target.seat_id}"


#: The longest owner note kept on a row (an exception or a rotation's
#: refusal text; display only).
_NOTE_LIMIT = 500


def _bounded(note: str | None) -> str | None:
    return None if not note else note[:_NOTE_LIMIT]


def _worker_key(request_key: str, target: WorkerTarget) -> str:
    """A worker row's own idempotency key: the request's key plus the
    worker exactly as REQUESTED (a retry re-binds the row's target, never
    this key, so a replay still recognises its request)."""

    return f"{request_key}#{target.token}"


#: The compare-and-set every driver write to a worker row makes: the row
#: is still pending, still bound to the same target generation (seat,
#: generation, session) and still the worker's CURRENT row. Bind with
#: :func:`_worker_row_identity`.
_WORKER_ROW_CURRENT = (
    "rollout_id = ? AND state = 'pending' "
    "AND target_seat_id = ? AND target_generation = ? "
    "AND target_session_id IS ? AND rollout_id = ("
    "SELECT MAX(rollout_id) FROM profile_rollouts "
    "WHERE scope = 'selected_workers' "
    "AND target_project_key = ? AND target_role = ?)"
)


def _worker_row_identity(
    rollout_id: int, target: WorkerTarget
) -> tuple[int, str, int, str | None, str, str]:
    return (
        rollout_id,
        target.seat_id,
        target.generation,
        target.session_id,
        target.project_key,
        target.role,
    )


#: INFRA-516: the compare-and-set every daemon-tick write to an
#: orchestrator row makes: still pending, still bound to the same target
#: generation and session, still the scope's CURRENT row, and still at the
#: step the writer read (``supervisor_step IS ?``). Bind with
#: :func:`_orchestrator_row_identity`.
_ORCHESTRATOR_ROW_CURRENT = (
    "rollout_id = ? AND state = 'pending' AND target_generation = ? "
    "AND target_session_id IS ? AND supervisor_step IS ? AND rollout_id = ("
    "SELECT MAX(rollout_id) FROM profile_rollouts "
    "WHERE scope = 'orchestrator_replacement')"
)


def _orchestrator_row_identity(
    rollout: Rollout,
) -> tuple[int, int, str | None, str | None]:
    target = rollout.target
    assert target is not None
    return (
        rollout.rollout_id,
        target.generation,
        target.session_id,
        rollout.supervisor_step,
    )


def current_orchestrator_rollout(reader: _Reader) -> Rollout | None:
    """INFRA-516: the orchestrator scope's current row, or ``None``."""

    return current_rollout(reader, ORCHESTRATOR_SCOPE)


def orchestrator_seat(reader: _Reader) -> LiveWorker | None:
    """INFRA-516: the orchestrator holding the active surface binding now
    (generation, session and the revision its bound package names)."""

    return live_worker(reader, "", ORCHESTRATOR_ROLE)


@dataclass(frozen=True, slots=True)
class SupervisorStep:
    """What one daemon-tick write did: ``advanced`` (the row moved to the
    requested step), ``done``/``failed`` (settled; ``code`` for a failure) or
    ``lost`` (the compare-and-set matched nothing: a retry, revert or
    newer apply changed the row under the tick)."""

    rollout_id: int
    status: str
    code: str | None = None


def _outranked_by(reader: _Reader, rollout: Rollout) -> Rollout | None:
    """INFRA-515: the broadcast rollout that wins ``rollout``'s worker's
    launch selection over ``rollout`` itself, or ``None`` when ``rollout``
    would win (or nothing competes). Uses :func:`select_profile` -- the
    function a launch resolves through -- and, for a row that is not a
    candidate now (a ``failed`` one being retried), ranks it as it would
    compete once re-armed: at its own ``rollout_id``. A winner that sets
    no revision (base) is no competitor, and neither is one a launch
    resolves to this row's own revision (the replacement lands it)."""

    target = rollout.target
    assert target is not None
    selection = select_profile(reader, target.project_key, target.role)
    if selection is None or selection.rollout_id == rollout.rollout_id:
        return None
    if selection.revision_id == rollout.revision_id:
        return None
    winner = rollout_by_id(reader, selection.rollout_id)
    # ``selection`` names an existing rollout with a revision (a base
    # winner resolves no revision, which never equals this row's).
    assert winner is not None
    return winner if _rank(reader, winner) > rollout.rollout_id else None


def _owner_started(reader: _Reader, target: WorkerTarget) -> bool:
    """INFRA-515 (critique of df7c9fc7): the owner has begun replacing
    ``target`` -- a Builder whose cell is ``handoff_required`` (a
    checkpoint is filed; its rotation must finish, or the cell strands).
    A Reviewer replacement is one owner call, so it never has begun."""

    if target.role != "implementer":
        return False
    row = reader.execute(
        "SELECT state FROM project_cells WHERE cell_id = ?", (target.seat_id,)
    ).fetchone()
    return row is not None and str(row["state"]) == "handoff_required"


def _request_rows(reader: _Reader, request_key: str) -> list[Rollout]:
    rows = reader.execute(
        "SELECT * FROM profile_rollouts WHERE request_key = ? ORDER BY rollout_id",
        (request_key,),
    ).fetchall()
    return [_rollout(row) for row in rows]


class InstanceProfiles:
    """The INFRA-282 owner of profile revisions and rollouts for one
    instance (one state database).

    Review contract (docs/review-contract.md), per operation:

    * **validate** -- entry: this method (console ``GET /console/profiles``
      and ``GET /api/profile-rollout/validate``). No reads of rollout
      state beyond none, no writes.
    * **apply** -- entry: the ``profile_apply`` Hermes command the console
      confirm route executes. One ``BEGIN IMMEDIATE`` transaction: replay
      lookup by idempotency key, validation, compare-and-set of the scope's
      current revision against ``expected_revision``, then the revision
      row (if new), the rollout row and one ``profile_rollout.applied``
      event. Replay of the same key and request returns the stored
      rollout (``replayed``), a different request under the key refuses
      ``idempotency_key_conflict``, a stale expected revision refuses
      ``stale_revision``, and applying the revision already in effect is
      ``unchanged`` (its key journaled in ``profile_noop_applies``, so a
      replay after a competing apply is ``unchanged`` again with zero
      writes); every refusal writes nothing. There is no external
      effect: workers adopt a revision at their next launch.
    * **retry** -- re-validates the scope's CURRENT rollout, or one a duo
      pin still names, with the same :class:`RevisionCheck` a launch
      uses, and records ``pending``/``failed`` only when that changes
      (else ``unchanged``). Relaunches nothing.
    * **revert** -- appends a rollout returning the scope to the reverted
      rollout's previous revision, once (a second revert of the same
      rollout is ``replayed`` by the unique ``reverts_rollout_id``), and
      moves every duo pin naming the reverted rollout onto the revert in
      the same transaction. Only the current rollout of a scope may be
      reverted (``rollout_not_current``), so a competing apply that
      landed first makes the loser refuse with zero writes.

    INFRA-515, operation 5 (``selected_workers``), per operation:

    * **apply_workers** -- entry: the same ``profile_apply`` command with
      ``scope=selected_workers`` and a ``workers`` selection (console
      ``/console/profiles``). State change: in ONE ``BEGIN IMMEDIATE``
      transaction, the revision row (if new), one ``pending`` row per
      worker carrying its exact target (project, role, seat id, live
      generation, and that generation's session read from the durable
      binding) and one ``profile_rollout.applied`` event per row. No
      owner is called here. Identity: every worker must be the one
      holding its role NOW at exactly the named seat and generation
      (``stale_worker``). Replay: the request key is stored on every row
      and each row's key is ``<key>#<worker token>``; the same key and
      request is ``replayed`` with zero writes, a different request
      ``idempotency_key_conflict`` -- as is any request key or row key
      already taken by an apply of any scope. Competing mutation: a worker whose
      current row is still a pending apply refuses
      ``worker_rollout_in_flight`` (clear: wait for it, or revert that
      rollout); the transaction serialises two applies. Zero-write
      refusals: ``idempotency_key_required``/``_reserved``,
      ``invalid_worker_selection``, ``invalid_profile``,
      ``stale_worker``, ``worker_rollout_in_flight``,
      ``idempotency_key_conflict``.
    * **drive_workers** -- entry: the daemon maintenance tick
      (``cli._drive_profile_worker_rollouts``). Calls the owners
      (Builder: ``ProjectCellService.request_rotation`` bound to the
      target session, i.e. ``request_checkpoint``, then ``LeadRotation.
      rotate`` once the incumbent's handoff is submitted -- exactly
      ``rotate-lead``; Reviewer: ``ReviewSeatRecovery.replace``, whose
      install transaction calls ``replace_reviewer_member``) only while
      the targeted generation itself still runs and the row still wins
      the worker's launch selection (``rollout_outranked`` otherwise,
      without an owner call -- checked only before the owner began: once
      a Builder checkpoint is filed the rotation finishes and the row
      settles ``replacement_not_adopted``), and records ``done``/``failed`` -- and the
      owner's wait note -- by one compare-and-set (pending, same target
      seat/generation/session, still the worker's current row). The
      daemon skips the step under a system hold. A crash between the apply's commit
      and an owner call, or between an owner call and its record, is
      harmless: the rows say what is owed, the owners are idempotent on
      the exact session (a second checkpoint request is
      ``already_in_flight``; a rotation resumes; a Reviewer relaunch
      re-checks the channel generation and session), and adoption is
      re-observed from the launched package, never assumed.
    * **retry** of a worker row -- only a ``failed`` apply is re-armed:
      its revision is re-validated and its target re-bound to the worker
      holding the role now (``worker_not_running`` when none, and
      ``rollout_outranked`` when a newer broadcast rollout would win the
      worker's launch -- both zero writes). ``pending``/``done`` rows are
      ``unchanged``. Entry: console, or ``hermes-command``
      ``profile_retry``.
    * **revert** of a worker row -- appends a revert row for the same
      worker; the worker's row stops competing in launch selection, so
      its NEXT launch follows the broadcast scopes. Relaunches nothing.
      Entry: console, or ``hermes-command`` ``profile_revert``. Only the
    worker's current row is revertible (``rollout_not_current``).
    """

    def __init__(
        self,
        database: Database,
        *,
        roles: RoleBindingsConfig,
        known_projects: Collection[str] = (),
        model_tiers_path: Path | None = None,
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._database = database
        self._check = RevisionCheck(
            roles, frozenset(known_projects), model_tiers_path
        )
        self._now = now
        self._events = EventStore(database)

    @property
    def check(self) -> RevisionCheck:
        """The check every operation here and the page's desired side use."""

        return self._check

    # -- reads ---------------------------------------------------------
    def validate(self, scope: str, document: object) -> ValidationReport:
        overlay = parse_document(document)
        issues = self._issues(overlay, scope)
        return ValidationReport(
            revision_id=None if issues else revision_id_for(overlay), issues=issues
        )

    def current(self, scope: str, reader: _Reader | None = None) -> Rollout | None:
        return current_rollout(reader or self._database, scope)

    def rollouts(
        self, reader: _Reader | None = None, *, limit: int = 20
    ) -> tuple[Rollout, ...]:
        rows = (
            (reader or self._database)
            .execute(
                "SELECT * FROM profile_rollouts ORDER BY rollout_id DESC LIMIT ?",
                (limit,),
            )
            .fetchall()
        )
        return tuple(_rollout(row) for row in rows)

    def overlay(
        self, revision_id: str, reader: _Reader | None = None
    ) -> ProfileOverlay | None:
        return load_overlay(reader or self._database, revision_id)

    def _issues(
        self, overlay: ProfileOverlay, scope: str
    ) -> tuple[ValidationIssue, ...]:
        return self._check.issues(overlay, scope)

    # -- writes --------------------------------------------------------
    def apply(
        self,
        *,
        scope: str,
        document: object,
        expected_revision: str | None,
        idempotency_key: str,
        requested_by: str,
    ) -> RolloutOutcome:
        overlay = parse_document(document)
        revision_id = revision_id_for(overlay)
        if not idempotency_key.strip():
            raise ProfileRefused("idempotency_key_required")
        if idempotency_key.startswith(REVERT_KEY_PREFIX):
            # The revert namespace is internal (``revert:{rollout_id}``);
            # a caller key there would collide with a later revert.
            raise ProfileRefused("idempotency_key_reserved")
        with self._database.transaction() as connection:
            prior = connection.execute(
                "SELECT * FROM profile_rollouts WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if prior is not None:
                replayed = _rollout(prior)
                if (
                    replayed.action == "apply"
                    and replayed.scope == scope
                    and replayed.revision_id == revision_id
                    and replayed.previous_revision_id == expected_revision
                ):
                    return RolloutOutcome("replayed", replayed)
                raise ProfileRefused("idempotency_key_conflict")
            if _request_rows(connection, idempotency_key):
                # INFRA-515: the key already names a selected-workers
                # request; a broadcast apply may never reuse it.
                raise ProfileRefused("idempotency_key_conflict")
            noop = connection.execute(
                "SELECT scope, revision_id, rollout_id FROM profile_noop_applies "
                "WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if noop is not None:
                # An apply of the revision already in effect is journaled
                # too, so its replay is ``unchanged`` again even after a
                # competing apply moved the scope (correction 3e61578c
                # packet 4). Such a request's expected revision IS its
                # revision, so (scope, revision) is the whole request.
                if (noop["scope"], noop["revision_id"]) != (
                    scope,
                    revision_id,
                ) or expected_revision != revision_id:
                    raise ProfileRefused("idempotency_key_conflict")
                unchanged = rollout_by_id(connection, int(noop["rollout_id"]))
                assert unchanged is not None
                return RolloutOutcome("unchanged", unchanged)
            issues = (
                # INFRA-516: the orchestrator scope applies only through
                # :meth:`apply_orchestrator` (its rows carry a target).
                (ValidationIssue("unknown_scope", "scope"),)
                if scope == ORCHESTRATOR_SCOPE
                else self._issues(overlay, scope)
            )
            if issues:
                raise ProfileRefused("invalid_profile", issues)
            current = current_rollout(connection, scope)
            current_revision = None if current is None else current.revision_id
            if current_revision != expected_revision:
                raise ProfileRefused("stale_revision")
            stamp = self._now().isoformat()
            if current is not None and current_revision == revision_id:
                connection.execute(
                    "INSERT INTO profile_noop_applies(idempotency_key, scope, "
                    "revision_id, rollout_id, created_at) VALUES (?, ?, ?, ?, ?)",
                    (idempotency_key, scope, revision_id, current.rollout_id, stamp),
                )
                return RolloutOutcome("unchanged", current)
            connection.execute(
                "INSERT INTO profile_revisions(revision_id, document_json, "
                "created_at) VALUES (?, ?, ?) ON CONFLICT(revision_id) DO NOTHING",
                (revision_id, canonical_document(overlay), stamp),
            )
            rollout = self._insert_rollout(
                connection,
                idempotency_key=idempotency_key,
                scope=scope,
                action="apply",
                revision_id=revision_id,
                previous_revision_id=current_revision,
                reverts_rollout_id=None,
                requested_by=requested_by,
                stamp=stamp,
            )
            _event(
                connection,
                self._events,
                "profile_rollout.applied",
                rollout,
                requested_by,
            )
        return RolloutOutcome("applied", rollout)

    def apply_workers(
        self,
        *,
        document: object,
        workers: Sequence[WorkerTarget],
        idempotency_key: str,
        requested_by: str,
    ) -> WorkerRolloutOutcome:
        """INFRA-515 (operation 5): record the replacement of exactly
        ``workers`` onto ``document``'s revision -- one pending
        ``selected_workers`` row per worker, in one transaction. Launches
        nothing: :meth:`drive_workers` (the daemon's maintenance tick)
        calls the owners. See the class docstring for the contract."""

        overlay = parse_document(document)
        revision_id = revision_id_for(overlay)
        if not idempotency_key.strip():
            raise ProfileRefused("idempotency_key_required")
        if idempotency_key.startswith(REVERT_KEY_PREFIX):
            raise ProfileRefused("idempotency_key_reserved")
        # ``workers`` is :func:`parse_worker_tokens`' result -- the one
        # place the selection is validated (non-empty, a profile role,
        # one row per project and role); it is not re-checked here.
        keys = {_worker_key(idempotency_key, target) for target in workers}
        with self._database.transaction() as connection:
            prior = _request_rows(connection, idempotency_key)
            if prior:
                prior_keys = {
                    str(row[0])
                    for row in connection.execute(
                        "SELECT idempotency_key FROM profile_rollouts "
                        "WHERE request_key = ?",
                        (idempotency_key,),
                    ).fetchall()
                }
                if prior_keys == keys and all(
                    row.action == "apply" and row.revision_id == revision_id
                    for row in prior
                ):
                    return WorkerRolloutOutcome("replayed", revision_id, tuple(prior))
                raise ProfileRefused("idempotency_key_conflict")
            for key in (idempotency_key, *sorted(keys)):
                # The request key AND every per-worker row key must be
                # unused by any apply (a broadcast apply may have taken
                # ``<request>#<token>`` verbatim): a collision is the
                # typed conflict, never an IntegrityError.
                if connection.execute(
                    "SELECT 1 FROM profile_rollouts WHERE idempotency_key = ? "
                    "UNION ALL SELECT 1 FROM profile_noop_applies "
                    "WHERE idempotency_key = ?",
                    (key, key),
                ).fetchone():
                    raise ProfileRefused("idempotency_key_conflict")
            issues = self._issues(overlay, WORKER_SCOPE)
            if issues:
                raise ProfileRefused("invalid_profile", issues)
            bound: list[tuple[WorkerTarget, str | None]] = []
            for target in workers:
                worker = live_worker(connection, target.project_key, target.role)
                if (
                    worker is None
                    or not worker.live
                    or worker.seat_id != target.seat_id
                    or worker.generation != target.generation
                ):
                    raise ProfileRefused("stale_worker")
                current = current_worker_rollout(
                    connection, target.project_key, target.role
                )
                if (
                    current is not None
                    and current.action == "apply"
                    and current.state == "pending"
                ):
                    raise ProfileRefused("worker_rollout_in_flight")
                desired = select_profile(connection, target.project_key, target.role)
                bound.append(
                    (
                        WorkerTarget(
                            target.project_key,
                            target.role,
                            target.seat_id,
                            target.generation,
                            worker.session_id,
                        ),
                        None if desired is None else desired.revision_id,
                    )
                )
            stamp = self._now().isoformat()
            connection.execute(
                "INSERT INTO profile_revisions(revision_id, document_json, "
                "created_at) VALUES (?, ?, ?) ON CONFLICT(revision_id) DO NOTHING",
                (revision_id, canonical_document(overlay), stamp),
            )
            rollouts: list[Rollout] = []
            for target, previous in bound:
                rollout = self._insert_rollout(
                    connection,
                    idempotency_key=_worker_key(idempotency_key, target),
                    scope=WORKER_SCOPE,
                    action="apply",
                    revision_id=revision_id,
                    previous_revision_id=previous,
                    reverts_rollout_id=None,
                    requested_by=requested_by,
                    stamp=stamp,
                    target=target,
                    request_key=idempotency_key,
                )
                _event(
                    connection,
                    self._events,
                    "profile_rollout.applied",
                    rollout,
                    requested_by,
                )
                rollouts.append(rollout)
        return WorkerRolloutOutcome("applied", revision_id, tuple(rollouts))

    def apply_orchestrator(
        self,
        *,
        document: object,
        expected_generation: int,
        idempotency_key: str,
        requested_by: str,
    ) -> RolloutOutcome:
        """INFRA-516 (operation 6): record the orchestrator's replacement
        onto ``document``'s revision -- ONE pending
        ``orchestrator_replacement`` row targeting the ACTIVE orchestrator
        generation ``expected_generation`` (and its session), in one
        transaction. Replaces nothing itself: the daemon's maintenance tick
        (``orchestrator_replacement.OrchestratorReplacement``) drives the
        row. Zero-write refusals: ``idempotency_key_required``/
        ``_reserved``/``_conflict``, ``invalid_profile``,
        ``orchestrator_unbound`` (no active orchestrator binding),
        ``binding_generation_stale`` (the active generation is not
        ``expected_generation``) and ``orchestrator_rollout_in_flight``
        (the scope's current row is still pending)."""

        overlay = parse_document(document)
        revision_id = revision_id_for(overlay)
        if not idempotency_key.strip():
            raise ProfileRefused("idempotency_key_required")
        if idempotency_key.startswith(REVERT_KEY_PREFIX):
            raise ProfileRefused("idempotency_key_reserved")
        with self._database.transaction() as connection:
            prior = connection.execute(
                "SELECT * FROM profile_rollouts WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if prior is not None:
                replayed = _rollout(prior)
                # A replay is the same key for the same revision. The
                # generation is the apply's precondition, not its
                # identity: a retry re-targets the row to the live
                # generation, and the original request replayed after
                # that must still answer ``replayed``, never
                # ``idempotency_key_conflict``.
                if (
                    replayed.action == "apply"
                    and replayed.scope == ORCHESTRATOR_SCOPE
                    and replayed.revision_id == revision_id
                ):
                    return RolloutOutcome("replayed", replayed)
                raise ProfileRefused("idempotency_key_conflict")
            if _request_rows(connection, idempotency_key) or connection.execute(
                "SELECT 1 FROM profile_noop_applies WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone():
                raise ProfileRefused("idempotency_key_conflict")
            issues = self._issues(overlay, ORCHESTRATOR_SCOPE)
            if issues:
                raise ProfileRefused("invalid_profile", issues)
            seat = orchestrator_seat(connection)
            if seat is None:
                raise ProfileRefused("orchestrator_unbound")
            if seat.generation != expected_generation:
                raise ProfileRefused("binding_generation_stale")
            current = current_orchestrator_rollout(connection)
            if current is not None and current.state == "pending":
                raise ProfileRefused("orchestrator_rollout_in_flight")
            desired = select_profile(connection, "", ORCHESTRATOR_ROLE)
            stamp = self._now().isoformat()
            connection.execute(
                "INSERT INTO profile_revisions(revision_id, document_json, "
                "created_at) VALUES (?, ?, ?) ON CONFLICT(revision_id) DO NOTHING",
                (revision_id, canonical_document(overlay), stamp),
            )
            rollout = self._insert_rollout(
                connection,
                idempotency_key=idempotency_key,
                scope=ORCHESTRATOR_SCOPE,
                action="apply",
                revision_id=revision_id,
                previous_revision_id=(
                    None if desired is None else desired.revision_id
                ),
                reverts_rollout_id=None,
                requested_by=requested_by,
                stamp=stamp,
                target=WorkerTarget(
                    "",
                    ORCHESTRATOR_ROLE,
                    ORCHESTRATOR_SEAT,
                    seat.generation,
                    seat.session_id,
                ),
            )
            _event(
                connection,
                self._events,
                "profile_rollout.applied",
                rollout,
                requested_by,
            )
        return RolloutOutcome("applied", rollout)

    def orchestrator_step(self, rollout: Rollout, step: str) -> SupervisorStep:
        """INFRA-516: journal the daemon tick entering ``step`` on a
        pending orchestrator row, stamped now (compare-and-set, see
        :data:`_ORCHESTRATOR_ROW_CURRENT`; no event -- the rollout state
        did not change). The ``restarting`` stamp opens the window a
        newer ``daemon.started`` must fall in."""

        assert step in SUPERVISOR_STEPS
        now = self._now().isoformat()
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE profile_rollouts SET supervisor_step = ?, "
                "supervisor_step_at = ?, updated_at = ? "
                f"WHERE {_ORCHESTRATOR_ROW_CURRENT}",
                (
                    step,
                    now,
                    now,
                    *_orchestrator_row_identity(rollout),
                ),
            )
        if cursor.rowcount != 1:
            return SupervisorStep(rollout.rollout_id, "lost")
        return SupervisorStep(rollout.rollout_id, "advanced")

    def settle_orchestrator(
        self, rollout: Rollout, failure: str | None, *, note: str | None = None
    ) -> SupervisorStep:
        """INFRA-516: record ``done`` (``failure`` ``None``) or ``failed``
        for a pending orchestrator row and clear its journal
        (compare-and-set), with one ``profile_rollout.{state}`` event."""

        state = "done" if failure is None else "failed"
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE profile_rollouts SET state = ?, failure_reason = ?, "
                "owner_note = ?, supervisor_step = NULL, "
                "supervisor_step_at = NULL, updated_at = ? "
                f"WHERE {_ORCHESTRATOR_ROW_CURRENT}",
                (
                    state,
                    failure,
                    _bounded(note),
                    self._now().isoformat(),
                    *_orchestrator_row_identity(rollout),
                ),
            )
            if cursor.rowcount != 1:
                return SupervisorStep(rollout.rollout_id, "lost")
            settled = rollout_by_id(connection, rollout.rollout_id)
            assert settled is not None
            _event(
                connection,
                self._events,
                f"profile_rollout.{state}",
                settled,
                "daemon",
            )
        return SupervisorStep(rollout.rollout_id, state, code=failure)

    def _retry_orchestrator(
        self,
        connection: sqlite3.Connection,
        rollout: Rollout,
        requested_by: str,
    ) -> RolloutOutcome:
        """INFRA-516: only a ``failed`` orchestrator row is re-armed. Its
        revision (``None``: base) is re-validated and its target re-bound
        to the orchestrator generation active NOW (the one the daemon tick
        must replace); ``orchestrator_unbound`` when none (zero writes).
        The daemon tick starts over from its first step."""

        if rollout.state != "failed":
            return RolloutOutcome("unchanged", rollout)
        self._check_orchestrator_revision(connection, rollout.revision_id)
        seat = orchestrator_seat(connection)
        if seat is None:
            raise ProfileRefused("orchestrator_unbound")
        connection.execute(
            "UPDATE profile_rollouts SET state = 'pending', failure_reason = NULL, "
            "owner_note = NULL, target_generation = ?, target_session_id = ?, "
            "supervisor_step = NULL, supervisor_step_at = NULL, updated_at = ? "
            "WHERE rollout_id = ? AND state = 'failed'",
            (
                seat.generation,
                seat.session_id,
                self._now().isoformat(),
                rollout.rollout_id,
            ),
        )
        updated = rollout_by_id(connection, rollout.rollout_id)
        assert updated is not None
        _event(
            connection, self._events, "profile_rollout.retried", updated, requested_by
        )
        return RolloutOutcome("retried", updated)

    def _revert_orchestrator(
        self,
        connection: sqlite3.Connection,
        rollout: Rollout,
        requested_by: str,
    ) -> RolloutOutcome:
        """INFRA-516: a revert of the orchestrator's current row is a NEW
        pending row returning the orchestrator to the reverted row's
        previous revision (``None``: base), targeting the generation
        active now -- the daemon tick replaces the orchestrator back. A
        row the tick is still driving refuses
        ``orchestrator_rollout_in_flight`` (zero writes)."""

        if rollout.state == "pending":
            raise ProfileRefused("orchestrator_rollout_in_flight")
        target = rollout.previous_revision_id
        self._check_orchestrator_revision(connection, target)
        seat = orchestrator_seat(connection)
        if seat is None:
            raise ProfileRefused("orchestrator_unbound")
        reverted = self._insert_rollout(
            connection,
            idempotency_key=f"{REVERT_KEY_PREFIX}{rollout.rollout_id}",
            scope=ORCHESTRATOR_SCOPE,
            action="revert",
            revision_id=target,
            previous_revision_id=rollout.revision_id,
            reverts_rollout_id=rollout.rollout_id,
            requested_by=requested_by,
            stamp=self._now().isoformat(),
            target=WorkerTarget(
                "",
                ORCHESTRATOR_ROLE,
                ORCHESTRATOR_SEAT,
                seat.generation,
                seat.session_id,
            ),
        )
        _event(
            connection,
            self._events,
            "profile_rollout.reverted",
            reverted,
            requested_by,
        )
        return RolloutOutcome("reverted", reverted)

    def _check_orchestrator_revision(
        self, connection: sqlite3.Connection, revision_id: str | None
    ) -> None:
        if revision_id is None:
            return
        overlay = load_overlay(connection, revision_id)
        issues = (
            (ValidationIssue("revision_unreadable", "revision"),)
            if overlay is None
            else self._issues(overlay, ORCHESTRATOR_SCOPE)
        )
        if issues:
            raise ProfileRefused("invalid_profile", issues)

    async def drive_workers(self, replacer: WorkerReplacer) -> tuple[WorkerStep, ...]:
        """INFRA-515: advance every worker's current pending apply row one
        step. Called by the daemon's maintenance tick, so it resumes from
        the rows alone after a restart. Per row:

        * the worker holding the role is observed (a launch package bound
          for its live generation) on the row's revision -> ``done``;
        * the exact targeted generation (seat, generation, session) still
          runs -> the row is re-read (a revert, retry or newer apply that
          landed since wins); when a newer broadcast rollout outranks it
          in the worker's launch selection BEFORE the owner has begun (no
          Builder checkpoint filed) it is settled ``failed``
          ``rollout_outranked`` without calling the owner (once begun,
          the rotation finishes and the row settles
          ``replacement_not_adopted``); otherwise
          ``replacer.replace`` (the owner) is called: a ``failure`` is
          recorded ``failed``, progress keeps the row pending with the
          owner's note, and a RAISE is recorded ``failed``
          ``owner_error`` with the exception as the note;
        * another generation is observed on a DIFFERENT revision ->
          ``failed`` ``replacement_not_adopted`` (the owner replaced it,
          but a newer rollout outranks this one, or a failed revision
          fell back to base);
        * otherwise (mid-rotation, unbound, not live) -> wait, no write.

        Every write is a compare-and-set on the row still being pending,
        still current for its worker and still bound to the same target
        generation, so a concurrent retry/revert/apply wins cleanly and
        this pass writes nothing for it."""

        steps: list[WorkerStep] = []
        for rollout in current_worker_rollouts(self._database):
            target = rollout.target
            if target is None or rollout.action != "apply":
                continue
            if rollout.state != "pending":
                continue
            worker = live_worker(
                self._database, target.project_key, target.role, checkpointing=True
            )
            if (
                worker is not None
                and worker.live
                and worker.bound
                and worker.profile_revision == rollout.revision_id
            ):
                steps.append(self._settle(rollout, None))
            elif worker is not None and worker.is_incumbent(target):
                steps.append(await self._replace(rollout, target, replacer))
            elif worker is not None and worker.live and worker.bound:
                steps.append(self._settle(rollout, "replacement_not_adopted"))
            else:
                steps.append(WorkerStep(rollout.rollout_id, "waiting"))
        return tuple(steps)

    async def _replace(
        self, rollout: Rollout, target: WorkerTarget, replacer: WorkerReplacer
    ) -> WorkerStep:
        fresh = current_worker_rollout(
            self._database, target.project_key, target.role
        )
        if (
            fresh is None
            or fresh.rollout_id != rollout.rollout_id
            or fresh.state != "pending"
            or fresh.target != target
        ):
            # Changed since this pass listed it: the newer row decides.
            return WorkerStep(rollout.rollout_id, "waiting")
        if (
            not _owner_started(self._database, target)
            and _outranked_by(self._database, fresh) is not None
        ):
            # A newer broadcast rollout now outranks this row: a launch
            # would resolve ITS revision, so replacing the worker cannot
            # land this one. Settle without calling the owner (no
            # checkpoint, no rotation). Once a checkpoint is filed the
            # rotation is let finish instead: its new generation binds
            # the winner and the row settles ``replacement_not_adopted``.
            return self._settle(rollout, "rollout_outranked")
        try:
            answer = await replacer.replace(target)
        except Exception as error:
            detail = f"{type(error).__name__}: {error}"
            step = self._settle(rollout, "owner_error", note=detail)
            return WorkerStep(step.rollout_id, step.status, step.code, detail)
        if answer.failure is not None:
            return self._settle(rollout, answer.failure, note=answer.note)
        self._note(rollout, answer.note)
        return WorkerStep(rollout.rollout_id, "replacing", answer.note)

    def _note(self, rollout: Rollout, note: str | None) -> None:
        """Keep the owner's latest wait reason on a still-pending row
        (compare-and-set; no event -- the state did not change). A bare
        reason never replaces the same reason's detailed form
        (``"<note>: <detail>"``, e.g. the exception a journaled rotation
        attempt raised), so that detail survives later ticks."""

        target = rollout.target
        assert target is not None
        with self._database.transaction() as connection:
            connection.execute(
                "UPDATE profile_rollouts SET owner_note = ?, updated_at = ? "
                f"WHERE {_WORKER_ROW_CURRENT} AND owner_note IS NOT ? "
                "AND NOT (? IS NOT NULL AND owner_note IS NOT NULL "
                "AND substr(owner_note, 1, length(?) + 1) = ? || ':')",
                (
                    _bounded(note),
                    self._now().isoformat(),
                    *_worker_row_identity(rollout.rollout_id, target),
                    _bounded(note),
                    _bounded(note),
                    _bounded(note),
                    _bounded(note),
                ),
            )

    def _settle(
        self, rollout: Rollout, failure: str | None, *, note: str | None = None
    ) -> WorkerStep:
        """Record ``done`` (``failure`` ``None``) or ``failed`` for a
        pending worker row, compare-and-set (see :meth:`drive_workers`)."""

        target = rollout.target
        assert target is not None
        state = "done" if failure is None else "failed"
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE profile_rollouts SET state = ?, failure_reason = ?, "
                f"owner_note = ?, updated_at = ? WHERE {_WORKER_ROW_CURRENT}",
                (
                    state,
                    failure,
                    _bounded(note),
                    self._now().isoformat(),
                    *_worker_row_identity(rollout.rollout_id, target),
                ),
            )
            if cursor.rowcount != 1:
                return WorkerStep(rollout.rollout_id, "waiting")
            settled = rollout_by_id(connection, rollout.rollout_id)
            assert settled is not None
            _event(
                connection,
                self._events,
                f"profile_rollout.{state}",
                settled,
                "profile_rollout_driver",
            )
        return WorkerStep(rollout.rollout_id, state, failure)

    def _retry_worker(
        self,
        connection: sqlite3.Connection,
        rollout: Rollout,
        requested_by: str,
    ) -> RolloutOutcome:
        """Retry of a worker row: only a ``failed`` apply is re-armed. Its
        revision is re-validated, and its target is RE-BOUND to the worker
        holding the role now (the one a replacement must replace), so the
        driver resumes against a live identity; ``worker_not_running``
        when none holds it (zero writes)."""

        if rollout.action != "apply" or rollout.state != "failed":
            return RolloutOutcome("unchanged", rollout)
        target = rollout.target
        assert target is not None and rollout.revision_id is not None
        overlay = load_overlay(connection, rollout.revision_id)
        issues = (
            (ValidationIssue("revision_unreadable", "revision"),)
            if overlay is None
            else self._issues(overlay, WORKER_SCOPE)
        )
        if issues:
            raise ProfileRefused("invalid_profile", issues)
        worker = live_worker(
            connection, target.project_key, target.role, checkpointing=True
        )
        if worker is None or not worker.live:
            raise ProfileRefused("worker_not_running")
        if _outranked_by(connection, rollout) is not None:
            # Re-arming it could never land its revision: a newer
            # broadcast rollout wins the worker's launch selection.
            raise ProfileRefused("rollout_outranked")
        connection.execute(
            "UPDATE profile_rollouts SET state = 'pending', failure_reason = NULL, "
            "owner_note = NULL, target_seat_id = ?, target_generation = ?, "
            "target_session_id = ?, "
            "updated_at = ? WHERE rollout_id = ? AND state = 'failed'",
            (
                worker.seat_id,
                worker.generation,
                worker.session_id,
                self._now().isoformat(),
                rollout.rollout_id,
            ),
        )
        updated = rollout_by_id(connection, rollout.rollout_id)
        assert updated is not None
        _event(
            connection,
            self._events,
            "profile_rollout.retried",
            updated,
            requested_by,
        )
        return RolloutOutcome("retried", updated)

    def retry(self, rollout_id: int, *, requested_by: str) -> RolloutOutcome:
        with self._database.transaction() as connection:
            rollout = self._current_or_refuse(connection, rollout_id, pinned=True)
            if rollout.scope == ORCHESTRATOR_SCOPE:
                return self._retry_orchestrator(connection, rollout, requested_by)
            if rollout.target is not None:
                return self._retry_worker(connection, rollout, requested_by)
            issues: tuple[ValidationIssue, ...] = ()
            if rollout.revision_id is not None:
                overlay = load_overlay(connection, rollout.revision_id)
                issues = (
                    (ValidationIssue("revision_unreadable", "revision"),)
                    if overlay is None
                    else self._issues(overlay, rollout.scope)
                )
            state = "failed" if issues else "pending"
            reason = issues[0].code if issues else None
            if (state, reason) == (rollout.state, rollout.failure_reason):
                return RolloutOutcome("unchanged", rollout)
            stamp = self._now().isoformat()
            connection.execute(
                "UPDATE profile_rollouts SET state = ?, failure_reason = ?, "
                "updated_at = ? WHERE rollout_id = ? AND state = ? "
                "AND failure_reason IS ?",
                (
                    state,
                    reason,
                    stamp,
                    rollout_id,
                    rollout.state,
                    rollout.failure_reason,
                ),
            )
            updated = rollout_by_id(connection, rollout_id)
            assert updated is not None
            _event(
                connection,
                self._events,
                "profile_rollout.retried",
                updated,
                requested_by,
            )
        return RolloutOutcome("retried", updated)

    def revert(self, rollout_id: int, *, requested_by: str) -> RolloutOutcome:
        with self._database.transaction() as connection:
            prior = connection.execute(
                "SELECT * FROM profile_rollouts WHERE reverts_rollout_id = ?",
                (rollout_id,),
            ).fetchone()
            if prior is not None:
                return RolloutOutcome("replayed", _rollout(prior))
            rollout = self._current_or_refuse(connection, rollout_id)
            if rollout.scope == ORCHESTRATOR_SCOPE:
                return self._revert_orchestrator(connection, rollout, requested_by)
            if rollout.target is not None and rollout.action == "revert":
                # A worker revert row already takes the worker out of
                # launch selection; there is nothing further to revert.
                return RolloutOutcome("unchanged", rollout)
            if rollout.target is not None:
                # INFRA-515: a worker revert drops the worker's own row
                # out of launch selection (a revert row is never a
                # candidate), so its next launch follows the broadcast
                # scopes again. It relaunches nothing -- and stops
                # driving: a Builder checkpoint this row already filed is
                # left to ``rotate-lead``, named in the outcome.
                reverted = self._insert_rollout(
                    connection,
                    idempotency_key=f"{REVERT_KEY_PREFIX}{rollout_id}",
                    scope=WORKER_SCOPE,
                    action="revert",
                    revision_id=None,
                    previous_revision_id=rollout.revision_id,
                    reverts_rollout_id=rollout_id,
                    requested_by=requested_by,
                    stamp=self._now().isoformat(),
                    target=rollout.target,
                )
                _event(
                    connection,
                    self._events,
                    "profile_rollout.reverted",
                    reverted,
                    requested_by,
                )
                return RolloutOutcome(
                    "reverted",
                    reverted,
                    _filed_checkpoint_command(connection, rollout),
                )
            target = rollout.previous_revision_id
            if target is not None:
                overlay = load_overlay(connection, target)
                if overlay is None:
                    raise ProfileRefused("revision_unreadable")
                issues = self._issues(overlay, rollout.scope)
                if issues:
                    raise ProfileRefused("invalid_profile", issues)
            reverted = self._insert_rollout(
                connection,
                idempotency_key=f"{REVERT_KEY_PREFIX}{rollout_id}",
                scope=rollout.scope,
                action="revert",
                revision_id=target,
                previous_revision_id=rollout.revision_id,
                reverts_rollout_id=rollout_id,
                requested_by=requested_by,
                stamp=self._now().isoformat(),
            )
            # Duos pinned to the reverted rollout follow the revert, in
            # this transaction (correction 3e61578c packet 1): their next
            # launch resolves what the scope had before the reverted
            # rollout, exactly as a newly commissioned duo does.
            connection.execute(
                "UPDATE profile_duo_pins SET rollout_id = ?, revision_id = ?, "
                "pinned_at = ? WHERE rollout_id = ?",
                (
                    reverted.rollout_id,
                    reverted.revision_id,
                    reverted.created_at.isoformat(),
                    rollout_id,
                ),
            )
            _event(
                connection,
                self._events,
                "profile_rollout.reverted",
                reverted,
                requested_by,
            )
        return RolloutOutcome("reverted", reverted)

    def _current_or_refuse(
        self,
        connection: sqlite3.Connection,
        rollout_id: int,
        *,
        pinned: bool = False,
    ) -> Rollout:
        """The rollout, when it is its scope's current one -- or, with
        ``pinned``, one a duo pin still names (a pinned duo launches on
        it, so its failure must stay retriable)."""

        rollout = rollout_by_id(connection, rollout_id)
        if rollout is None:
            raise ProfileRefused("unknown_rollout")
        if rollout.target is not None and rollout.scope != ORCHESTRATOR_SCOPE:
            # INFRA-515: a worker row is current for ITS worker only.
            current = current_worker_rollout(
                connection, rollout.target.project_key, rollout.target.role
            )
            if current is not None and current.rollout_id == rollout_id:
                return rollout
            raise ProfileRefused("rollout_not_current")
        current = current_rollout(connection, rollout.scope)
        if current is not None and current.rollout_id == rollout.rollout_id:
            return rollout
        if pinned and rollout_id in pinned_rollout_ids(connection):
            return rollout
        raise ProfileRefused("rollout_not_current")

    @staticmethod
    def _insert_rollout(
        connection: sqlite3.Connection,
        *,
        idempotency_key: str,
        scope: str,
        action: str,
        revision_id: str | None,
        previous_revision_id: str | None,
        reverts_rollout_id: int | None,
        requested_by: str,
        stamp: str,
        target: WorkerTarget | None = None,
        request_key: str | None = None,
    ) -> Rollout:
        cursor = connection.execute(
            "INSERT INTO profile_rollouts(idempotency_key, scope, action, "
            "revision_id, previous_revision_id, reverts_rollout_id, state, "
            "failure_reason, requested_by, created_at, updated_at, "
            "request_key, target_project_key, target_role, target_seat_id, "
            "target_generation, target_session_id) "
            "VALUES (?, ?, ?, ?, ?, ?, 'pending', NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                idempotency_key,
                scope,
                action,
                revision_id,
                previous_revision_id,
                reverts_rollout_id,
                requested_by,
                stamp,
                stamp,
                request_key,
                None if target is None else target.project_key,
                None if target is None else target.role,
                None if target is None else target.seat_id,
                None if target is None else target.generation,
                None if target is None else target.session_id,
            ),
        )
        rollout = rollout_by_id(connection, int(cursor.lastrowid or 0))
        assert rollout is not None
        return rollout


# ---------------------------------------------------------------------------
# Launch-time selection (operation 2)


@dataclass(frozen=True, slots=True)
class ProfileSelection:
    """The revision a launch of ``(project_key, role)`` resolves through.

    ``overlay``/``revision_id`` are ``None`` for a rollout that returned
    its scope to the base configuration. ``new_pin`` is the duo pin the
    launch must record in its own binding transaction (whichever scope
    won the selection); ``failure`` a
    static code when the revision no longer resolves, in which case the
    launch resolves the base configuration and records the failure."""

    scope: str
    rollout_id: int
    revision_id: str | None
    overlay: ProfileOverlay | None
    new_pin: tuple[str, int, str | None] | None = None
    failure: str | None = None


def _commissioning_new_duo(reader: _Reader, project_key: str) -> bool:
    """True when ``project_key`` has no live duo, or only a reserved team
    with no member bound yet: the launch being bound starts a new pair."""

    row = reader.execute(
        "SELECT state, "
        f"{TeamColumns.BUILDER_CELL_ID} AS builder_cell_id, "
        f"{TeamColumns.REVIEWER_THREAD_ID} AS reviewer_thread_id "
        "FROM project_teams WHERE project_key = ? AND state NOT IN (?, ?) "
        "ORDER BY generation DESC LIMIT 1",
        (project_key, *_LIVE_TEAM_EXCLUDED),
    ).fetchone()
    if row is None:
        return True
    return (
        str(row["state"]) == "reserved"
        and row["builder_cell_id"] is None
        and row["reviewer_thread_id"] is None
    )


def _rank(reader: _Reader, rollout: Rollout) -> int:
    """Where ``rollout`` ranks when its scope's revision competes with the
    other scope's (correction 3e61578c packet 1): an apply at its own
    ``rollout_id``; a revert at the rank of the rollout it RESTORES (the
    scope's rollout just before the reverted one), so reverting a rollout
    restores the selection in effect before it rather than outranking
    everything applied in between."""

    while rollout.action == "revert" and rollout.reverts_rollout_id is not None:
        row = reader.execute(
            "SELECT * FROM profile_rollouts WHERE scope = ? AND rollout_id < ? "
            "ORDER BY rollout_id DESC LIMIT 1",
            (rollout.scope, rollout.reverts_rollout_id),
        ).fetchone()
        if row is None:
            break
        rollout = _rollout(row)
    return rollout.rollout_id


def select_profile(
    reader: _Reader,
    project_key: str | None,
    role: str,
    *,
    check: RevisionCheck | None = None,
) -> ProfileSelection | None:
    """The profile revision the next launch of ``(project_key, role)``
    resolves through, or ``None`` when no rollout applies to it. A pure
    read; the caller records ``new_pin``/``failure`` with
    :func:`record_selection_in` inside its binding transaction.

    Of the ``future_workers`` current rollout, the project's duo pin
    (existing, or created now when this launch commissions a new duo
    under the ``new_duo_pairs`` current rollout) and (INFRA-515) the
    role's own current ``selected_workers`` apply row while it is
    ``pending``/``done``, the higher-ranked rollout wins (:func:`_rank`:
    a revert ranks at the rollout it restores; a worker row at its own
    ``rollout_id``).

    The winner resolves only when it is not recorded ``failed`` and
    ``check`` (the one :class:`RevisionCheck` retry uses) finds no issue;
    otherwise the selection carries ``failure`` and the launch resolves
    the base configuration. A ``failed`` rollout is recovered only by
    retry (or revert / a newer rollout), so a launch never adopts what
    the rollout reports failed.

    A scope whose revision is base (a revert of its first rollout, or a
    duo pinned while its scope was base) sets nothing, so it is not a
    candidate: it never overrides the other scope's revision. A new duo's
    pin is recorded whichever scope wins, so a later revert of
    ``future_workers`` returns the duo to its own pinned revision."""

    if role == ORCHESTRATOR_ROLE:
        return _orchestrator_selection(reader, check)
    if role not in PROFILE_ROLES or not project_key:
        return None
    candidates: list[tuple[int, Rollout]] = []
    future = current_rollout(reader, "future_workers")
    if future is not None and future.revision_id is not None:
        candidates.append((_rank(reader, future), future))
    pin = reader.execute(
        "SELECT rollout_id FROM profile_duo_pins WHERE project_key = ?",
        (project_key,),
    ).fetchone()
    pinned = None if pin is None else rollout_by_id(reader, int(pin["rollout_id"]))
    duo = current_rollout(reader, "new_duo_pairs")
    new_pin: tuple[str, int, str | None] | None = None
    if (
        duo is not None
        and (pinned is None or pinned.rollout_id < duo.rollout_id)
        and _commissioning_new_duo(reader, project_key)
    ):
        new_pin = (project_key, duo.rollout_id, duo.revision_id)
        pinned = duo
    if pinned is not None and pinned.revision_id is not None:
        candidates.append((_rank(reader, pinned), pinned))
    worker = current_worker_rollout(reader, project_key, role)
    if (
        worker is not None
        and worker.action == "apply"
        and worker.state in ("pending", "done")
    ):
        # INFRA-515: the worker's own selected-workers row competes at
        # its own rollout_id. A failed or reverted one is no candidate,
        # so the worker follows the broadcast scopes again.
        candidates.append((worker.rollout_id, worker))
    if not candidates:
        if new_pin is None:
            return None
        return ProfileSelection("new_duo_pairs", new_pin[1], None, None, new_pin)
    _, winner = max(candidates, key=lambda c: (c[0], c[1].rollout_id))
    assert winner.revision_id is not None
    overlay = load_overlay(reader, winner.revision_id)
    failure: str | None = None
    if winner.state == "failed":
        failure = winner.failure_reason or "failed"
    elif overlay is None:
        failure = "revision_unreadable"
    elif check is not None:
        issues = check.issues(overlay, winner.scope)
        failure = issues[0].code if issues else None
    if failure is not None:
        return ProfileSelection(
            winner.scope, winner.rollout_id, None, None, new_pin, failure
        )
    return ProfileSelection(
        winner.scope, winner.rollout_id, winner.revision_id, overlay, new_pin
    )


def _orchestrator_selection(
    reader: _Reader, check: RevisionCheck | None
) -> ProfileSelection | None:
    """INFRA-516: the revision the orchestrator's NEXT generation resolves
    through -- the orchestrator scope's current row: its revision while
    ``pending``/``done`` (a revert row's revision is the one it restores;
    ``None``, base, selects nothing), and while ``failed`` the revision
    in effect before it (``previous_revision_id``), so an unplanned
    rebuild after a failed replacement never adopts what the rollout
    reports failed. A revision that no longer resolves carries
    ``failure`` (the launch resolves base and a pending row is recorded
    ``failed`` by :func:`record_selection_in`)."""

    current = current_orchestrator_rollout(reader)
    if current is None:
        return None
    revision_id = (
        current.previous_revision_id
        if current.state == "failed"
        else current.revision_id
    )
    if revision_id is None:
        return None
    overlay = load_overlay(reader, revision_id)
    failure: str | None = None
    if overlay is None:
        failure = "revision_unreadable"
    elif check is not None:
        issues = check.issues(overlay, ORCHESTRATOR_SCOPE)
        failure = issues[0].code if issues else None
    if failure is not None:
        return ProfileSelection(
            ORCHESTRATOR_SCOPE, current.rollout_id, None, None, None, failure
        )
    return ProfileSelection(
        ORCHESTRATOR_SCOPE, current.rollout_id, revision_id, overlay
    )


def record_selection_in(
    connection: sqlite3.Connection,
    selection: ProfileSelection,
    *,
    events: EventStore,
    now: Callable[[], datetime] = _utc_now,
) -> None:
    """Record what a launch's selection proved, on the launch's own
    binding transaction: the new duo pin (only ever moved forward to a
    later rollout) and, when the revision failed to resolve, the rollout's
    ``failed`` state (once) with its ``profile_rollout.failed`` event."""

    stamp = now().isoformat()
    if selection.new_pin is not None:
        project_key, rollout_id, revision_id = selection.new_pin
        connection.execute(
            "INSERT INTO profile_duo_pins(project_key, rollout_id, revision_id, "
            "pinned_at) VALUES (?, ?, ?, ?) ON CONFLICT(project_key) DO UPDATE "
            "SET rollout_id = excluded.rollout_id, revision_id = "
            "excluded.revision_id, pinned_at = excluded.pinned_at "
            "WHERE excluded.rollout_id > profile_duo_pins.rollout_id",
            (project_key, rollout_id, revision_id, stamp),
        )
    if selection.failure is not None:
        cursor = connection.execute(
            # INFRA-516: an orchestrator row's tick journal only
            # exists while pending (0138 CHECK), so it is cleared here too.
            "UPDATE profile_rollouts SET state = 'failed', failure_reason = ?, "
            "supervisor_step = NULL, supervisor_step_at = NULL, "
            "updated_at = ? WHERE rollout_id = ? AND state = 'pending'",
            (selection.failure, stamp, selection.rollout_id),
        )
        if cursor.rowcount == 1:
            failed = rollout_by_id(connection, selection.rollout_id)
            assert failed is not None
            _event(connection, events, "profile_rollout.failed", failed, "launch")


@dataclass(frozen=True, slots=True)
class DesiredProfile:
    """What the next launch of a role resolves to: the binding and the
    profile revision its package would name (``None``: base)."""

    binding: RoleBinding
    revision_id: str | None


def resolve_desired(
    reader: _Reader, check: RevisionCheck, project_key: str | None, role: str
) -> DesiredProfile:
    """The ONE desired resolution (correction 3e61578c packet 5): the one
    resolver through the launch path's own :func:`select_profile`. Every
    desired reader -- ``roles status`` (``role_reconcile``), the dashboard
    batch bindings and the profile rollout page -- uses this. Raises the
    resolver's ``ValueError`` for an unknown role or a configuration the
    resolver rejects."""

    selection = select_profile(reader, project_key, role, check=check)
    if selection is None or selection.overlay is None:
        return DesiredProfile(check.roles.resolve(project_key, role), None)
    return DesiredProfile(
        check.roles.resolve(project_key, role, profile=selection.overlay),
        selection.revision_id,
    )


def adoption_mismatches(
    *,
    desired_model: str | None,
    desired_revision: str | None,
    model: str | None,
    profile_revision: str | None,
) -> list[str]:
    """The ONE adoption predicate (correction 3e61578c packet 5): a worker
    runs its desired profile only when its launched package names the
    desired model AND the desired profile revision (``None``: base).
    Empty when adopted; otherwise the reasons, in ``roles status``
    wording. ``roles status`` and the profile rollout page both decide
    adoption here."""

    mismatches: list[str] = []
    if desired_model != model:
        mismatches.append(f"model: desired {desired_model} observed {model}")
    if desired_revision != profile_revision:
        mismatches.append(
            f"profile_revision: desired {desired_revision or 'base'} "
            f"observed {profile_revision or 'base'}"
        )
    return mismatches


def pinned_rollout_ids(reader: _Reader) -> frozenset[int]:
    """Every rollout a duo pin names (a pinned duo launches on it)."""

    return frozenset(
        int(row[0])
        for row in reader.execute(
            "SELECT DISTINCT rollout_id FROM profile_duo_pins"
        ).fetchall()
    )


def duo_pins(reader: _Reader) -> dict[str, tuple[int, str | None]]:
    rows = reader.execute(
        "SELECT project_key, rollout_id, revision_id FROM profile_duo_pins"
    ).fetchall()
    return {
        str(row["project_key"]): (int(row["rollout_id"]), row["revision_id"])
        for row in rows
    }
