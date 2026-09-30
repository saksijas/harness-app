"""Immutable role-package snapshots and seat bindings.

INFRA-215 (role-packages plan Task 1). Design doc: docs/superpowers/specs/
2026-09-06-role-runtime-experimentation-design.md, section "Assignable
role packages":

    Instructions, skills, and goals are independently assignable, but
    Harness resolves them into one immutable package snapshot when it
    provisions or rotates a seat. An active seat does not silently
    change behavior when a source file changes. Applying a new package
    occurs at a bounded transition, increments the seat generation, and
    records the old and new package hashes.

A :class:`RolePackageSource` is the caller-assembled, pre-hash
description of how a role should be exercised: full instruction text
(not a path -- the *content* is what gets hashed, not wherever it
happened to be loaded from), an ordered skill manifest, a goal
template, and JSON-serializable policy/binding mappings.
:func:`resolve_snapshot` turns that into a :class:`RolePackageSnapshot`
carrying a canonical JSON representation and its sha256 content hash.

Skill order is part of the hashed content, not just display order.
Skills are an ordered manifest applied in sequence -- a later skill can
refine or override guidance a required-but-earlier skill established
(the same way instruction text is order-sensitive), so two packages
that name the same skills in a different sequence are different
packages and must not collide on one hash.

:class:`RolePackageStore` persists snapshots (write-once, keyed by
content hash -- storing the same hash twice is a no-op, and the row is
never updated) and seat-generation bindings (one immutable hash per
``(seat_id, generation)``; rebinding a generation to a different hash
raises :class:`RolePackageConflict` and changes nothing, matching the
design doc's "An active seat does not silently change behavior").
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hermes_orchestrator.db import Database

_SCHEMA_VERSION = 1
_ROLES = frozenset({"orchestrator", "implementer", "merger"})


class RolePackageConflict(ValueError):
    """A seat generation is already bound to a different package hash."""


class AttributionIncomplete(ValueError):
    """A candidate's provenance was captured only partially.

    Raised by :meth:`RolePackageStore.record_attribution` when a
    :class:`CandidateProvenance` row exists for the candidate's key but
    is itself ``'partial'`` (or carries a null implementer/merger
    package hash): recording an attribution from it would mean
    recording a null/ambiguous producer identity as if it were
    trustworthy. The caller (``ReviewService.record_verdict_in``) is
    expected to journal this and continue -- attribution never blocks
    a verdict -- but it must never be silently swallowed as an
    ordinary conflict.
    """


def _require(value: str, field_name: str) -> str:
    if not value or not value.strip():
        raise ValueError(f"{field_name} must not be blank")
    return value


def _json_safe(value: Any) -> Any:
    """Normalize a caller-supplied JSON-serializable value for hashing.

    Any ``Mapping`` (not just plain ``dict``, e.g. ``MappingProxyType``
    or an ``OrderedDict``) becomes a plain ``dict`` and any list/tuple
    becomes a plain ``list``, recursively. Combined with
    ``json.dumps(..., sort_keys=True)`` this makes the resulting hash
    depend only on represented content -- key order and mapping type
    never matter -- while list/tuple order is preserved, since some of
    it (skill order) is meaningful.
    """

    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_json_safe(item) for item in value]
    return value


def policy_hash(policy: Mapping[str, Any]) -> str:
    """Sha256 hex digest of ``policy``'s canonical JSON.

    Reuses :func:`_json_safe` and the same ``sort_keys``, compact-
    separator, ``ensure_ascii=False`` encoding :func:`resolve_snapshot`
    hashes a package's ``policy``/``binding`` fields with, so a policy
    hashed here and a policy hashed as part of a role package snapshot
    are computed identically -- key order and mapping type never
    matter, only represented content.
    """

    canonical = json.dumps(
        _json_safe(policy), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class RolePackageSource:
    """The pre-hash description of how a seat should exercise a role."""

    package_id: str
    role: str
    instructions: str
    required_skills: tuple[str, ...]
    optional_skills: tuple[str, ...]
    goal: str
    policy: Mapping[str, Any]
    binding: Mapping[str, Any]
    #: Explicit inference-provider selection (INFRA-215 Slice A,
    #: alternate-provider canary) -- ``None`` (the default, and the only
    #: value every caller before this passed implicitly) means "no
    #: override". Kept as its own field rather than folded into the
    #: caller-assembled ``binding`` mapping so a role binding's provider
    #: is a real, typed role input (see ``role_bindings.RoleBinding.
    #: provider``), not just opaque data riding along in ``binding``.
    #: ``resolve_snapshot`` merges a non-``None`` value into the hashed
    #: ``binding`` material (never a top-level payload key) so it flows
    #: through to :class:`~hermes_orchestrator.launch_packages.
    #: LaunchPackage.provider` via the exact ``binding.provider`` lookup
    #: that already exists there -- and so that leaving this ``None``
    #: (every source before this slice, and every source that never sets
    #: a provider) produces byte-identical canonical JSON/content hashes
    #: to before this field existed.
    provider: str | None = None


@dataclass(frozen=True, slots=True)
class RolePackageSnapshot:
    """One resolved, content-addressed role package."""

    package_id: str
    role: str
    content_hash: str
    canonical_json: str

    def as_dict(self) -> dict[str, object]:
        return {
            "package_id": self.package_id,
            "role": self.role,
            "content_hash": self.content_hash,
            "canonical_json": self.canonical_json,
        }


@dataclass(frozen=True, slots=True)
class SeatPackageBinding:
    """One immutable ``(seat_id, generation) -> content_hash`` binding."""

    seat_id: str
    generation: int
    content_hash: str
    bound_at: str

    def as_dict(self) -> dict[str, object]:
        return {
            "seat_id": self.seat_id,
            "generation": self.generation,
            "content_hash": self.content_hash,
            "bound_at": self.bound_at,
        }


#: The fixed shape of a CONTINUATION LINEAGE seat id (INFRA-304, Sol
#: correction ce7bed08). A launch seat id is always a bare durable
#: identifier -- a ``project_cells.cell_id`` or a merger
#: ``reviewer_channels.thread_id`` -- so no real seat generation can ever
#: be spelled this way, and a continuation binding therefore can never
#: shadow, pre-empt, or collide with one.
_CONTINUATION_SUFFIX = "#continuation"


def continuation_seat_id(seat_id: str, generation: int) -> str:
    """The append-only CONTINUATION LINEAGE id for one running seat
    generation (INFRA-304, Sol correction ce7bed08).

    A seat generation's own ``seat_package_bindings`` row is the
    immutable record of what it was LAUNCHED with, and rewriting it is
    exactly the bounded-transition violation
    :class:`RolePackageConflict` exists to refuse. Adoption at a
    supported safe continuation therefore APPENDS a successor binding in
    this derived lineage instead: generation 1, 2, 3 ... of the lineage
    are the successive packages this running generation has adopted,
    newest last, with the launch binding still intact underneath.

    Why a derived id rather than ``(seat_id, generation + 1)``: an
    implementer seat keeps ONE ``cell_id`` across rotations and its
    ``worker_bindings.generation`` simply increments, so a successor row
    written at ``generation + 1`` would be picked up by the next REAL
    worker generation -- silently attributing a package it was not
    launched with, or (once live configuration has moved on again)
    raising :class:`RolePackageConflict` from inside the rotation /
    transfer transaction that calls ``bind_seat``. The lineage id keeps
    the two namespaces disjoint, so ``bound``, ``history``,
    ``package_binding.bound_package_in`` and every provider-session
    receipt keep naming exactly the launch package, unchanged.
    """

    return f"{seat_id}@{generation}{_CONTINUATION_SUFFIX}"


def _binding_from_row(row: sqlite3.Row) -> SeatPackageBinding:
    return SeatPackageBinding(
        seat_id=str(row["seat_id"]),
        generation=int(row["generation"]),
        content_hash=str(row["content_hash"]),
        bound_at=str(row["bound_at"]),
    )


#: Anything that answers ``execute(sql, parameters)`` with a cursor: the
#: module's own :class:`~hermes_orchestrator.db.Database` (a plain read on
#: its shared connection) or a caller's open ``sqlite3.Connection`` (the
#: same read INSIDE that caller's transaction). The two binding reads
#: below are shared between both shapes so a standalone read and a
#: transaction-scoped one can never drift apart.
_Executor = Any


def _bound_with(
    executor: _Executor, seat_id: str, generation: int
) -> SeatPackageBinding | None:
    row = executor.execute(
        "SELECT seat_id, generation, content_hash, bound_at "
        "FROM seat_package_bindings WHERE seat_id = ? AND generation = ?",
        (seat_id, generation),
    ).fetchone()
    return None if row is None else _binding_from_row(row)


def _snapshot_with(
    executor: _Executor, content_hash: str
) -> RolePackageSnapshot | None:
    row = executor.execute(
        "SELECT content_hash, package_id, role, canonical_json "
        "FROM role_package_snapshots WHERE content_hash = ?",
        (content_hash,),
    ).fetchone()
    if row is None:
        return None
    return RolePackageSnapshot(
        package_id=str(row["package_id"]),
        role=str(row["role"]),
        content_hash=str(row["content_hash"]),
        canonical_json=str(row["canonical_json"]),
    )


def _latest_binding_with(
    executor: _Executor, seat_id: str
) -> SeatPackageBinding | None:
    """The highest-generation binding recorded for ``seat_id``."""

    row = executor.execute(
        "SELECT seat_id, generation, content_hash, bound_at "
        "FROM seat_package_bindings WHERE seat_id = ? "
        "ORDER BY generation DESC LIMIT 1",
        (seat_id,),
    ).fetchone()
    return None if row is None else _binding_from_row(row)


@dataclass(frozen=True, slots=True)
class AttributionContext:
    """The experiment/policy/software context a candidate was produced under.

    All fields are optional -- a caller with no live experiment still
    supplies ``None`` for everything except (nothing; the constructor
    takes no non-optional fields at all), so a bare
    ``AttributionContext(None, None, None, None)`` records a
    :class:`CandidateAttribution` carrying just the candidate's identity
    and recording time, which is exactly what recording with
    ``context=None`` also produces.
    """

    software_revision: str | None
    policy: Mapping[str, Any] | None
    experiment_id: str | None
    variant_id: str | None


#: A candidate's live production context, resolved for exactly ONE named
#: project (INFRA-215 integration fix). ``CandidateEmitter``'s
#: ``attribution_context`` and ``ReviewService``'s ``attribution`` are
#: both always called as ``resolver(project_key)`` -- never with zero
#: arguments and never dispatched by inspecting the callable's shape --
#: so a single collaborator built once and shared across every
#: configured project (as ``merge_flow.build_merge_flow`` does) always
#: resolves the CALLING candidate's own project, never another
#: project's cohort and never a project-less default. A caller with a
#: legacy, genuinely project-less source adapts it explicitly at
#: construction with a small closure that ignores the argument, e.g.
#: ``lambda project_key: legacy_zero_arg_source()`` -- never through
#: runtime signature introspection, which cannot safely distinguish "a
#: callable that wants project_key" from "a callable with some other,
#: unrelated positional parameter."
AttributionContextResolver = Callable[[str], "AttributionContext | None"]


@dataclass(frozen=True, slots=True)
class CandidateAttribution:
    """One durable record of what produced a reviewed candidate.

    Keyed by ``(candidate_sha, project_key, issue_id)`` -- the natural
    identity of "the candidate that was reviewed for this issue in this
    project" -- rather than by ``reviews.review_id``, which is derived
    from ``(project_key, event_id)`` and can differ across a
    resubmission of the exact same candidate SHA. See migration 0067
    for the full identity rationale.

    ``attribution_source`` (migration 0068) names WHERE the two package
    hashes came from: ``'provenance'`` when they were carried forward
    from a prospectively captured :class:`CandidateProvenance` row for
    this exact key, ``'unknown'`` when no such row existed and they
    were (at best) inferred from whatever ``implementer_seat``/
    ``merger_seat`` the caller supplied directly -- including every
    legacy row recorded before this column existed, which reads
    ``'unknown'`` explicitly rather than silently implying a basis it
    never had.
    """

    candidate_sha: str
    project_key: str
    issue_id: str
    software_revision: str | None
    policy_hash: str | None
    experiment_id: str | None
    variant_id: str | None
    implementer_package_hash: str | None
    merger_package_hash: str | None
    attribution_source: str
    recorded_at: str

    def as_dict(self) -> dict[str, object]:
        return {
            "candidate_sha": self.candidate_sha,
            "project_key": self.project_key,
            "issue_id": self.issue_id,
            "software_revision": self.software_revision,
            "policy_hash": self.policy_hash,
            "experiment_id": self.experiment_id,
            "variant_id": self.variant_id,
            "implementer_package_hash": self.implementer_package_hash,
            "merger_package_hash": self.merger_package_hash,
            "attribution_source": self.attribution_source,
            "recorded_at": self.recorded_at,
        }


@dataclass(frozen=True, slots=True)
class CandidateProvenance:
    """One durable, PROSPECTIVE capture of what is producing a candidate.

    Recorded at emission time -- never reconstructed later from
    whatever configuration happens to be live at review time (the
    live problem this fixes: operator comment 295da57e). Keyed
    identically to :class:`CandidateAttribution` -- ``(project_key,
    issue_id, candidate_sha)`` -- so a review-time lookup for "does
    this exact candidate already have provenance captured" is a single
    row lookup.

    ``capture_state`` is ``'captured'`` only when EVERY one of the six
    implementer/merger identity fields AND ``software_revision``/
    ``policy_hash``/``experiment_id``/``variant_id`` resolved at
    emission; ``'partial'`` when any of those ten fields could not be.
    A partial row is still durably recorded -- incompleteness is
    visible, never silent -- but :meth:`RolePackageStore.record_attribution`
    refuses to treat a partial (or null-field) row as a trustworthy
    attribution basis, and once a row exists it is the SOLE authority
    for all ten fields -- review-time context can neither overwrite
    nor fill in what it carries.
    """

    candidate_sha: str
    project_key: str
    issue_id: str
    event_id: str
    implementer_seat_id: str | None
    implementer_generation: int | None
    implementer_package_hash: str | None
    merger_thread_id: str | None
    merger_generation: int | None
    merger_package_hash: str | None
    software_revision: str | None
    policy_hash: str | None
    experiment_id: str | None
    variant_id: str | None
    capture_state: str
    captured_at: str

    def as_dict(self) -> dict[str, object]:
        return {
            "candidate_sha": self.candidate_sha,
            "project_key": self.project_key,
            "issue_id": self.issue_id,
            "event_id": self.event_id,
            "implementer_seat_id": self.implementer_seat_id,
            "implementer_generation": self.implementer_generation,
            "implementer_package_hash": self.implementer_package_hash,
            "merger_thread_id": self.merger_thread_id,
            "merger_generation": self.merger_generation,
            "merger_package_hash": self.merger_package_hash,
            "software_revision": self.software_revision,
            "policy_hash": self.policy_hash,
            "experiment_id": self.experiment_id,
            "variant_id": self.variant_id,
            "capture_state": self.capture_state,
            "captured_at": self.captured_at,
        }


@dataclass(frozen=True, slots=True)
class CandidateProvenanceAttempt:
    """One additive, append-only record of a capture ATTEMPT (INFRA-340).

    :meth:`RolePackageStore.record_provenance_in` writes one of these for
    every call that resolves to the SAME immutable implementer identity
    (:data:`REQUIRED_IMPLEMENTER_PROVENANCE`) as an existing
    :class:`CandidateProvenance` row for the same ``(project_key,
    issue_id, candidate_sha)`` key -- the original capture and every
    later same-SHA retry alike, keyed by the exact wake event id each
    attempt was captured under. The canonical provenance row is never
    rewritten by a later attempt; this is where that attempt's own
    event id and attempt-scoped runtime context (which may legitimately
    differ from the original -- a new orchestrator ``software_revision``,
    a rebound merger channel, a different live experiment cohort) are
    durably recorded instead, so the full delivery history stays
    visible without ever disturbing the immutable original.
    """

    project_key: str
    issue_id: str
    candidate_sha: str
    event_id: str
    software_revision: str | None
    policy_hash: str | None
    experiment_id: str | None
    variant_id: str | None
    merger_thread_id: str | None
    merger_generation: int | None
    merger_package_hash: str | None
    recorded_at: str

    def as_dict(self) -> dict[str, object]:
        return {
            "project_key": self.project_key,
            "issue_id": self.issue_id,
            "candidate_sha": self.candidate_sha,
            "event_id": self.event_id,
            "software_revision": self.software_revision,
            "policy_hash": self.policy_hash,
            "experiment_id": self.experiment_id,
            "variant_id": self.variant_id,
            "merger_thread_id": self.merger_thread_id,
            "merger_generation": self.merger_generation,
            "merger_package_hash": self.merger_package_hash,
            "recorded_at": self.recorded_at,
        }


#: INFRA-293: the immutable implementer identity every protected Candidate
#: boundary requires before a candidate may be admitted, woken, reviewed,
#: approved, published, or merged.
REQUIRED_IMPLEMENTER_PROVENANCE = (
    "implementer_seat_id",
    "implementer_generation",
    "implementer_package_hash",
)
#: Typed blocker reason codes (INFRA-293), stable for operator read-back
#: and Core follow-up.
PROVENANCE_PARTIAL = "provenance_partial"
PROVENANCE_MISSING = "provenance_missing"
#: The one supported recovery for a blocked candidate: never a backfill of
#: the write-once row, always an attributable append-only successor.
PROVENANCE_RECOVERY = (
    "submit a successor candidate from the bound implementer seat so its "
    "provenance is captured complete; the partial candidate's row is "
    "preserved as evidence and is never backfilled"
)


@dataclass(frozen=True, slots=True)
class ProvenanceBlocker:
    """Why one exact candidate cannot pass a protected boundary (INFRA-293).

    ``reason_code`` is :data:`PROVENANCE_PARTIAL` when a provenance row
    exists but its immutable implementer identity is incomplete, or
    :data:`PROVENANCE_MISSING` when a boundary that required a capture
    found no row at all. ``missing_fields`` names exactly which of
    :data:`REQUIRED_IMPLEMENTER_PROVENANCE` are absent; ``recovery`` is
    the supported, typed recovery reason.
    """

    reason_code: str
    project_key: str
    issue_id: str
    candidate_sha: str
    capture_state: str | None
    missing_fields: tuple[str, ...]
    recovery: str = PROVENANCE_RECOVERY

    @property
    def detail(self) -> str:
        missing = ", ".join(self.missing_fields) or "none"
        state = self.capture_state or "no row"
        return (
            f"candidate {self.candidate_sha!r} for issue {self.issue_id!r} in "
            f"project {self.project_key!r} has {self.reason_code.replace('_', ' ')} "
            f"(capture_state={state}; missing: {missing}); {self.recovery}"
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "reason_code": self.reason_code,
            "project_key": self.project_key,
            "issue_id": self.issue_id,
            "candidate_sha": self.candidate_sha,
            "capture_state": self.capture_state,
            "missing_fields": list(self.missing_fields),
            "recovery": self.recovery,
        }


class ProvenanceIncomplete(RuntimeError):
    """A protected boundary refused a candidate with partial or missing
    immutable implementer provenance (INFRA-293)."""

    def __init__(self, blocker: ProvenanceBlocker) -> None:
        super().__init__(blocker.detail)
        self.blocker = blocker

    @property
    def reason_code(self) -> str:
        return self.blocker.reason_code


def implementer_provenance_blocker_in(
    connection: sqlite3.Connection,
    *,
    project_key: str,
    issue_id: str,
    candidate_sha: str,
    require_row: bool = False,
) -> ProvenanceBlocker | None:
    """The typed blocker for one exact candidate, or ``None`` when its
    immutable implementer provenance is complete (INFRA-293).

    Reads the write-once ``candidate_provenance`` row on the caller's own
    connection so a boundary can decide inside the same transaction it
    settles in. A row whose implementer seat, generation, or package
    hash is NULL (or whose generation is not a positive integer) blocks
    with :data:`PROVENANCE_PARTIAL`; the row's overall ``capture_state``
    is reported for read-back but merger/cohort gaps alone never block.
    No row at all blocks with :data:`PROVENANCE_MISSING` at EVERY
    boundary (Sol correction fdcbbeb4 C01): complete immutable producing
    provenance must exist before review, publication, or merge
    authority is granted, and its absence is never treated as a safe
    historical exception. ``require_row`` is accepted for compatibility
    and has no relaxing effect.
    """

    row = connection.execute(
        "SELECT implementer_seat_id, implementer_generation, "
        "implementer_package_hash, capture_state FROM candidate_provenance "
        "WHERE project_key = ? AND issue_id = ? AND candidate_sha = ?",
        (project_key, issue_id, candidate_sha),
    ).fetchone()
    if row is None:
        # Sol correction fdcbbeb4 C01: absence is never evidence of a safe
        # legacy exception. A candidate with no captured producing
        # authority cannot cross any protected boundary; ``require_row``
        # is retained for callers but no longer relaxes anything.
        del require_row
        return ProvenanceBlocker(
            reason_code=PROVENANCE_MISSING,
            project_key=project_key,
            issue_id=issue_id,
            candidate_sha=candidate_sha,
            capture_state=None,
            missing_fields=REQUIRED_IMPLEMENTER_PROVENANCE,
        )
    missing = tuple(
        field for field in REQUIRED_IMPLEMENTER_PROVENANCE if row[field] is None
    )
    generation = row["implementer_generation"]
    if (
        "implementer_generation" not in missing
        and (not isinstance(generation, int) or generation < 1)
    ):
        missing = (*missing, "implementer_generation")
    capture_state = str(row["capture_state"])
    if not missing:
        # The merger/cohort fields may legitimately lag (a reviewer
        # binding that does not exist yet); only the IMPLEMENTER identity
        # is the immutable producing authority this gate protects.
        return None
    return ProvenanceBlocker(
        reason_code=PROVENANCE_PARTIAL,
        project_key=project_key,
        issue_id=issue_id,
        candidate_sha=candidate_sha,
        capture_state=capture_state,
        missing_fields=missing,
    )


def implementer_provenance_blocker(
    database: Database,
    *,
    project_key: str,
    issue_id: str,
    candidate_sha: str,
    require_row: bool = False,
) -> ProvenanceBlocker | None:
    """Standalone wrapper around :func:`implementer_provenance_blocker_in`."""

    with database.transaction() as connection:
        return implementer_provenance_blocker_in(
            connection,
            project_key=project_key,
            issue_id=issue_id,
            candidate_sha=candidate_sha,
            require_row=require_row,
        )


def require_implementer_provenance_in(
    connection: sqlite3.Connection,
    *,
    project_key: str,
    issue_id: str,
    candidate_sha: str,
    require_row: bool = False,
) -> None:
    """Raise :class:`ProvenanceIncomplete` unless the candidate's immutable
    implementer provenance is complete (INFRA-293)."""

    blocker = implementer_provenance_blocker_in(
        connection,
        project_key=project_key,
        issue_id=issue_id,
        candidate_sha=candidate_sha,
        require_row=require_row,
    )
    if blocker is not None:
        raise ProvenanceIncomplete(blocker)


def resolve_snapshot(source: RolePackageSource) -> RolePackageSnapshot:
    """Resolve a source into its immutable, content-addressed snapshot.

    ``canonical_json`` is ``json.dumps`` with ``sort_keys=True``,
    ``separators=(",", ":")``, and ``ensure_ascii=False`` over a dict
    carrying a fixed ``"schema"`` key plus every field of ``source``.
    ``content_hash`` is the sha256 hex digest of that JSON's UTF-8
    bytes. Identical inputs always produce identical output; changing
    any byte of the instruction text, goal text, skill order, or any
    policy/binding value changes the hash. ``source.provider`` is
    merged into the hashed ``binding`` material when set (never a
    top-level key -- see ``RolePackageSource.provider``), so setting
    it changes the hash exactly like any other binding value; leaving
    it ``None`` (every source before INFRA-215 Slice A) changes
    nothing about the hashed material.
    """

    _require(source.package_id, "package_id")
    _require(source.role, "role")
    if source.role not in _ROLES:
        raise ValueError(
            f"unknown role {source.role!r}, expected one of {sorted(_ROLES)}"
        )

    binding_payload = _json_safe(source.binding)
    if source.provider is not None:
        # Merge (rather than add a sibling top-level payload key) so
        # this rides the same "binding" hashed material
        # ``launch_packages.LaunchPackageMaterializer`` already reads
        # ``provider`` from -- a source that never sets ``provider``
        # (every one before this slice) hashes a "binding" object
        # byte-identical to before this field existed.
        binding_payload = {**binding_payload, "provider": source.provider}

    payload: dict[str, object] = {
        "schema": _SCHEMA_VERSION,
        "package_id": source.package_id,
        "role": source.role,
        "instructions": source.instructions,
        "required_skills": list(source.required_skills),
        "optional_skills": list(source.optional_skills),
        "goal": source.goal,
        "policy": _json_safe(source.policy),
        "binding": binding_payload,
    }
    canonical_json = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    content_hash = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()
    return RolePackageSnapshot(
        package_id=source.package_id,
        role=source.role,
        content_hash=content_hash,
        canonical_json=canonical_json,
    )


def load_source(
    repo_root: Path | str,
    *,
    package_id: str,
    role: str,
    instructions_path: Path | str,
    skills: Mapping[str, Sequence[str]],
    goal_path: Path | str,
    policy: Mapping[str, Any],
    binding: Mapping[str, Any],
) -> RolePackageSource:
    """Build a :class:`RolePackageSource` from files, per the spec's YAML.

    ``instructions_path`` and ``goal_path`` are resolved relative to
    ``repo_root`` (an absolute path is used as-is) and read into text
    immediately -- the returned source carries the file *content*, not
    the path. A source built this way therefore only produces a new
    hash the next time a caller resolves it (typically at the next seat
    generation); editing the file afterwards does not retroactively
    change any snapshot or binding already resolved from an earlier
    read.

    ``skills`` mirrors the spec's ``skills: {required: [...], optional:
    [...]}`` shape; ``optional`` defaults to an empty list when absent.
    """

    root = Path(repo_root)
    instructions = (root / instructions_path).read_text(encoding="utf-8")
    goal = (root / goal_path).read_text(encoding="utf-8")
    return RolePackageSource(
        package_id=package_id,
        role=role,
        instructions=instructions,
        required_skills=tuple(skills.get("required", ())),
        optional_skills=tuple(skills.get("optional", ())),
        goal=goal,
        policy=policy,
        binding=binding,
    )


class RolePackageStore:
    """Persist immutable role-package snapshots and seat bindings."""

    def __init__(
        self,
        database: Database,
        *,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._database = database
        self._now = now or (lambda: datetime.now(UTC))

    @property
    def database(self) -> Database:
        """The database this store writes (INFRA-513: the seat binder
        reads the instance profile selection from the same one)."""

        return self._database

    def _store_in(
        self, connection: sqlite3.Connection, snapshot: RolePackageSnapshot
    ) -> RolePackageSnapshot:
        existing = connection.execute(
            "SELECT content_hash FROM role_package_snapshots WHERE content_hash = ?",
            (snapshot.content_hash,),
        ).fetchone()
        if existing is None:
            connection.execute(
                "INSERT INTO role_package_snapshots("
                "content_hash, package_id, role, canonical_json, created_at"
                ") VALUES (?, ?, ?, ?, ?)",
                (
                    snapshot.content_hash,
                    snapshot.package_id,
                    snapshot.role,
                    snapshot.canonical_json,
                    self._now().isoformat(),
                ),
            )
        return snapshot

    def store(self, snapshot: RolePackageSnapshot) -> RolePackageSnapshot:
        """Idempotently persist ``snapshot``.

        Storing the same content hash twice is a no-op: the existing
        row (including its original ``created_at``) is never updated.
        """

        with self._database.transaction() as connection:
            return self._store_in(connection, snapshot)

    def store_in(
        self, connection: sqlite3.Connection, snapshot: RolePackageSnapshot
    ) -> RolePackageSnapshot:
        """Connection-scoped :meth:`store` (INFRA-304): identical
        write-once idempotence, but through the CALLER's own transaction
        rather than opening ``BEGIN IMMEDIATE`` itself -- so a caller that
        must record a package identity atomically with the durable fact
        naming it (``CodexMerger.record_contract_delivered`` stamping a
        channel's adopted contract) can persist the exact snapshot that
        identity refers to in the SAME transaction, instead of a second
        write that a crash could lose. Mirrors :meth:`bind_in`'s
        relationship to :meth:`bind` exactly.
        """

        return self._store_in(connection, snapshot)

    def bind_in(
        self,
        connection: sqlite3.Connection,
        seat_id: str,
        generation: int,
        snapshot: RolePackageSnapshot,
    ) -> SeatPackageBinding:
        """Connection-scoped :meth:`bind` (INFRA-302 packet 3): identical
        idempotence/conflict logic, but runs through the CALLER's own
        transaction instead of opening ``BEGIN IMMEDIATE`` itself -- so a
        seat-package binding can commit atomically with the transfer or
        provisioning transaction that produces the seat generation it
        names, rather than as a separate write after the fact. See
        :meth:`bind` for the full contract this mirrors exactly.
        """

        _require(seat_id, "seat_id")
        if generation < 1:
            raise ValueError("generation must be a positive integer")

        self._store_in(connection, snapshot)
        existing = connection.execute(
            "SELECT seat_id, generation, content_hash, bound_at "
            "FROM seat_package_bindings WHERE seat_id = ? AND generation = ?",
            (seat_id, generation),
        ).fetchone()
        if existing is not None:
            existing_hash = str(existing["content_hash"])
            if existing_hash != snapshot.content_hash:
                raise RolePackageConflict(
                    f"seat {seat_id!r} generation {generation} is already "
                    f"bound to {existing_hash!r}; cannot rebind to "
                    f"{snapshot.content_hash!r}"
                )
            return SeatPackageBinding(
                seat_id=str(existing["seat_id"]),
                generation=int(existing["generation"]),
                content_hash=existing_hash,
                bound_at=str(existing["bound_at"]),
            )

        stamp = self._now().isoformat()
        connection.execute(
            "INSERT INTO seat_package_bindings("
            "seat_id, generation, content_hash, bound_at"
            ") VALUES (?, ?, ?, ?)",
            (seat_id, generation, snapshot.content_hash, stamp),
        )
        return SeatPackageBinding(
            seat_id=seat_id,
            generation=generation,
            content_hash=snapshot.content_hash,
            bound_at=stamp,
        )

    def bind(
        self, seat_id: str, generation: int, snapshot: RolePackageSnapshot
    ) -> SeatPackageBinding:
        """Bind ``(seat_id, generation)`` to ``snapshot``, idempotently.

        The snapshot is stored as part of the same transaction, so a
        caller need not call :meth:`store` first. Binding an
        already-bound generation to the *same* hash again is a no-op
        that returns the existing (equal) binding. Binding it to a
        *different* hash raises :class:`RolePackageConflict` and
        changes nothing -- neither the binding nor the conflicting
        snapshot's own row is persisted.
        """

        with self._database.transaction() as connection:
            return self.bind_in(connection, seat_id, generation, snapshot)

    def bound(self, seat_id: str, generation: int) -> SeatPackageBinding | None:
        return _bound_with(self._database, seat_id, generation)

    def bound_in(
        self, connection: sqlite3.Connection, seat_id: str, generation: int
    ) -> SeatPackageBinding | None:
        """Connection-scoped :meth:`bound` (INFRA-304): the same read of
        the seat generation's own immutable LAUNCH binding, run on the
        caller's open transaction so an adoption can consult it inside
        the very transaction that appends its successor."""

        return _bound_with(connection, seat_id, generation)

    def continuation_head_in(
        self, connection: sqlite3.Connection, seat_id: str, generation: int
    ) -> SeatPackageBinding | None:
        """The newest continuation binding this running seat generation
        has adopted (INFRA-304), or ``None`` when it has adopted none.

        Read on the caller's own connection, against the derived lineage
        :func:`continuation_seat_id` names -- never the seat's own
        ``(seat_id, generation)`` launch row.
        """

        return _latest_binding_with(
            connection, continuation_seat_id(seat_id, generation)
        )

    def operative_in(
        self, connection: sqlite3.Connection, seat_id: str, generation: int
    ) -> SeatPackageBinding | None:
        """The package this seat generation is OPERATING under right now
        (INFRA-304, Sol correction ce7bed08): the newest binding of its
        continuation lineage when it has adopted one at a supported safe
        continuation, else its own immutable launch binding, else
        ``None`` for a genuinely unbound seat.

        This -- not :meth:`bound` -- is what a contract/instruction
        rendering path must resolve, so a restart, resume, or
        post-compaction render reproduces exactly the body that was
        actually adopted rather than reverting to the pre-adoption
        package while a version receipt claims otherwise. Attribution
        reads (``bound``, ``history``, provider-session receipts,
        ``package_binding.bound_package_in``) deliberately keep naming
        the LAUNCH package, which is the truthful answer to "what was
        this generation started with".
        """

        head = self.continuation_head_in(connection, seat_id, generation)
        if head is not None:
            return head
        return _bound_with(connection, seat_id, generation)

    def operative(self, seat_id: str, generation: int) -> SeatPackageBinding | None:
        """Standalone read of :meth:`operative_in`."""

        head = _latest_binding_with(
            self._database, continuation_seat_id(seat_id, generation)
        )
        if head is not None:
            return head
        return _bound_with(self._database, seat_id, generation)

    def continuation_history(
        self, seat_id: str, generation: int
    ) -> list[SeatPackageBinding]:
        """Every package this running seat generation has adopted at a
        safe continuation, oldest first -- the append-only adoption
        lineage that sits on top of its untouched launch binding."""

        return self.history(continuation_seat_id(seat_id, generation))

    def adopt_continuation_in(
        self,
        connection: sqlite3.Connection,
        seat_id: str,
        generation: int,
        snapshot: RolePackageSnapshot,
    ) -> SeatPackageBinding:
        """Make ``snapshot`` this running seat generation's operative
        package by APPENDING it to the generation's continuation lineage
        (INFRA-304, Sol correction ce7bed08).

        Runs entirely on the caller's own transaction, so the adoption
        commits atomically with the durable fact that records it (the
        Merger's ``reviewer_channels.contract_version`` stamp, the
        Implementer's continuation journal entry) -- a crash can never
        leave a receipt claiming a package that was never made
        operative.

        Nothing existing is ever rewritten: the seat generation's own
        ``seat_package_bindings`` row and every earlier lineage row stay
        byte-identical, and the successor is appended at the lineage's
        next generation. Idempotent in both directions -- re-adopting
        the package that is ALREADY operative (whether that is the head
        of the lineage or the untouched launch binding) appends nothing
        and returns the existing binding, so a replay of the same
        continuation writes no second row.
        """

        _require(seat_id, "seat_id")
        if generation < 1:
            raise ValueError("generation must be a positive integer")

        head = self.continuation_head_in(connection, seat_id, generation)
        if head is not None and head.content_hash == snapshot.content_hash:
            self._store_in(connection, snapshot)
            return head
        if head is None:
            launch = _bound_with(connection, seat_id, generation)
            if launch is not None and launch.content_hash == snapshot.content_hash:
                self._store_in(connection, snapshot)
                return launch
        return self.bind_in(
            connection,
            continuation_seat_id(seat_id, generation),
            1 if head is None else head.generation + 1,
            snapshot,
        )

    def snapshot(self, content_hash: str) -> RolePackageSnapshot | None:
        return _snapshot_with(self._database, content_hash)

    def snapshot_in(
        self, connection: sqlite3.Connection, content_hash: str
    ) -> RolePackageSnapshot | None:
        """:meth:`snapshot`, read on the CALLER's own connection.

        INFRA-304 (Sol correction 6fd70b63): a snapshot stored by
        :meth:`adopt_continuation_in` inside a caller's still-open
        transaction is only visible on that same connection, so a
        rendering path that adopts and then reads back within one
        transaction must use this rather than the standalone read.
        """

        return _snapshot_with(connection, content_hash)

    def history(self, seat_id: str) -> list[SeatPackageBinding]:
        """Return every binding for ``seat_id``, ordered by generation.

        This lets an outcome analysis walk a seat's exact package
        lineage and attribute any generation to the package snapshot
        that produced it.
        """

        rows = self._database.execute(
            "SELECT seat_id, generation, content_hash, bound_at "
            "FROM seat_package_bindings WHERE seat_id = ? ORDER BY generation ASC",
            (seat_id,),
        ).fetchall()
        return [
            SeatPackageBinding(
                seat_id=str(row["seat_id"]),
                generation=int(row["generation"]),
                content_hash=str(row["content_hash"]),
                bound_at=str(row["bound_at"]),
            )
            for row in rows
        ]

    # -- candidate provenance (prospective capture, INFRA-215) -----------

    def record_provenance_in(
        self,
        connection: sqlite3.Connection,
        *,
        candidate_sha: str,
        project_key: str,
        issue_id: str,
        event_id: str,
        implementer_seat_id: str | None = None,
        implementer_generation: int | None = None,
        implementer_package_hash: str | None = None,
        merger_thread_id: str | None = None,
        merger_generation: int | None = None,
        merger_package_hash: str | None = None,
        software_revision: str | None = None,
        policy_hash: str | None = None,
        experiment_id: str | None = None,
        variant_id: str | None = None,
    ) -> CandidateProvenance:
        """Write-once record of one candidate's PROSPECTIVE provenance.

        Runs on the caller's own connection/transaction -- never opens
        one of its own -- so it can be recorded in the same
        transaction as the durable registration that produced it, when
        one is available.

        ``capture_state`` is computed HERE, never trusted from a
        caller: ``'captured'`` only when EVERY one of
        ``implementer_seat_id``, ``implementer_generation``,
        ``implementer_package_hash``, ``merger_thread_id``,
        ``merger_generation``, ``merger_package_hash``,
        ``software_revision``, ``policy_hash``, ``experiment_id``, and
        ``variant_id`` is not ``None``; anything short of that is
        ``'partial'`` -- still recorded durably, never fabricated to
        look complete. Once recorded, this row is the SOLE authority
        for all ten of those fields for this candidate --
        :meth:`record_attribution` reads them verbatim from here and
        never lets review-time context overwrite or fill in what a
        provenance row already carries.

        Recording the same ``(project_key, issue_id, candidate_sha)``
        key twice with identical resolved values is a no-op that
        returns the existing row unchanged (including its original
        ``captured_at``).

        INFRA-340 (same-SHA retry regression): recording it again with
        the SAME immutable implementer identity
        (:data:`REQUIRED_IMPLEMENTER_PROVENANCE` --
        ``implementer_seat_id``, ``implementer_generation``,
        ``implementer_package_hash``) but a DIFFERENT ``event_id`` or
        attempt-scoped context (``merger_thread_id``,
        ``merger_generation``, ``merger_package_hash``,
        ``software_revision``, ``policy_hash``, ``experiment_id``,
        ``variant_id``) is a new delivery ATTEMPT of the SAME
        candidate -- e.g. an operator's ``candidate submit`` retry of
        an unchanged sha after the orchestrator's own runtime advanced
        -- never a conflict: the original row is returned UNCHANGED
        (never backfilled or overwritten) and the attempt's own event
        id and runtime context are recorded additively via
        :meth:`_record_attempt_in` / :meth:`attempts`. Recording it
        again with a DIFFERENT implementer identity for the same
        candidate sha -- a genuinely different producer -- still
        raises :class:`RolePackageConflict` and changes nothing.
        """

        _require(candidate_sha, "candidate_sha")
        _require(project_key, "project_key")
        _require(issue_id, "issue_id")
        _require(event_id, "event_id")

        capture_state = (
            "captured"
            if (
                implementer_seat_id is not None
                and implementer_generation is not None
                and implementer_package_hash is not None
                and merger_thread_id is not None
                and merger_generation is not None
                and merger_package_hash is not None
                and software_revision is not None
                and policy_hash is not None
                and experiment_id is not None
                and variant_id is not None
            )
            else "partial"
        )

        existing = connection.execute(
            "SELECT candidate_sha, project_key, issue_id, event_id, "
            "implementer_seat_id, implementer_generation, "
            "implementer_package_hash, merger_thread_id, merger_generation, "
            "merger_package_hash, software_revision, policy_hash, "
            "experiment_id, variant_id, capture_state, captured_at "
            "FROM candidate_provenance "
            "WHERE candidate_sha = ? AND project_key = ? AND issue_id = ?",
            (candidate_sha, project_key, issue_id),
        ).fetchone()
        if existing is not None:
            existing_provenance = _row_to_provenance(existing)
            candidate = CandidateProvenance(
                candidate_sha=candidate_sha,
                project_key=project_key,
                issue_id=issue_id,
                event_id=event_id,
                implementer_seat_id=implementer_seat_id,
                implementer_generation=implementer_generation,
                implementer_package_hash=implementer_package_hash,
                merger_thread_id=merger_thread_id,
                merger_generation=merger_generation,
                merger_package_hash=merger_package_hash,
                software_revision=software_revision,
                policy_hash=policy_hash,
                experiment_id=experiment_id,
                variant_id=variant_id,
                capture_state=capture_state,
                captured_at=existing_provenance.captured_at,
            )
            if candidate == existing_provenance:
                self._record_attempt_in(
                    connection,
                    project_key=project_key,
                    issue_id=issue_id,
                    candidate_sha=candidate_sha,
                    event_id=event_id,
                    merger_thread_id=merger_thread_id,
                    merger_generation=merger_generation,
                    merger_package_hash=merger_package_hash,
                    software_revision=software_revision,
                    policy_hash=policy_hash,
                    experiment_id=experiment_id,
                    variant_id=variant_id,
                )
                return existing_provenance
            same_implementer_identity = (
                implementer_seat_id == existing_provenance.implementer_seat_id
                and implementer_generation
                == existing_provenance.implementer_generation
                and implementer_package_hash
                == existing_provenance.implementer_package_hash
            )
            if not same_implementer_identity:
                raise RolePackageConflict(
                    f"candidate {candidate_sha!r} for issue {issue_id!r} in "
                    f"project {project_key!r} already has provenance "
                    f"recorded as {existing_provenance.as_dict()!r}; cannot "
                    f"re-record as {candidate.as_dict()!r}"
                )
            # INFRA-340: same candidate sha, same implementer identity --
            # a new delivery ATTEMPT (a fresh event id and/or advanced
            # attempt-scoped context), not a conflicting candidate. The
            # canonical row stays exactly as originally captured; only
            # the attempt itself is recorded, additively.
            self._record_attempt_in(
                connection,
                project_key=project_key,
                issue_id=issue_id,
                candidate_sha=candidate_sha,
                event_id=event_id,
                merger_thread_id=merger_thread_id,
                merger_generation=merger_generation,
                merger_package_hash=merger_package_hash,
                software_revision=software_revision,
                policy_hash=policy_hash,
                experiment_id=experiment_id,
                variant_id=variant_id,
            )
            return existing_provenance

        stamp = self._now().isoformat()
        connection.execute(
            "INSERT INTO candidate_provenance("
            "project_key, issue_id, candidate_sha, event_id, "
            "implementer_seat_id, implementer_generation, "
            "implementer_package_hash, merger_thread_id, merger_generation, "
            "merger_package_hash, software_revision, policy_hash, "
            "experiment_id, variant_id, capture_state, captured_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                project_key,
                issue_id,
                candidate_sha,
                event_id,
                implementer_seat_id,
                implementer_generation,
                implementer_package_hash,
                merger_thread_id,
                merger_generation,
                merger_package_hash,
                software_revision,
                policy_hash,
                experiment_id,
                variant_id,
                capture_state,
                stamp,
            ),
        )
        provenance = CandidateProvenance(
            candidate_sha=candidate_sha,
            project_key=project_key,
            issue_id=issue_id,
            event_id=event_id,
            implementer_seat_id=implementer_seat_id,
            implementer_generation=implementer_generation,
            implementer_package_hash=implementer_package_hash,
            merger_thread_id=merger_thread_id,
            merger_generation=merger_generation,
            merger_package_hash=merger_package_hash,
            software_revision=software_revision,
            policy_hash=policy_hash,
            experiment_id=experiment_id,
            variant_id=variant_id,
            capture_state=capture_state,
            captured_at=stamp,
        )
        # The original capture is itself attempt #1 of this candidate's
        # delivery history, so ``attempts()`` always has at least one row
        # for any candidate that ever recorded provenance.
        self._record_attempt_in(
            connection,
            project_key=project_key,
            issue_id=issue_id,
            candidate_sha=candidate_sha,
            event_id=event_id,
            merger_thread_id=merger_thread_id,
            merger_generation=merger_generation,
            merger_package_hash=merger_package_hash,
            software_revision=software_revision,
            policy_hash=policy_hash,
            experiment_id=experiment_id,
            variant_id=variant_id,
        )
        return provenance

    def _record_attempt_in(
        self,
        connection: sqlite3.Connection,
        *,
        project_key: str,
        issue_id: str,
        candidate_sha: str,
        event_id: str,
        merger_thread_id: str | None,
        merger_generation: int | None,
        merger_package_hash: str | None,
        software_revision: str | None,
        policy_hash: str | None,
        experiment_id: str | None,
        variant_id: str | None,
    ) -> None:
        """Additively record one capture attempt (INFRA-340).

        Idempotent by exact identity, including ``event_id``: recording
        the same event's attempt twice (a genuine replay) writes
        nothing new the second time.
        """

        existing = connection.execute(
            "SELECT 1 FROM candidate_provenance_attempts WHERE "
            "project_key = ? AND issue_id = ? AND candidate_sha = ? "
            "AND event_id = ?",
            (project_key, issue_id, candidate_sha, event_id),
        ).fetchone()
        if existing is not None:
            return
        connection.execute(
            "INSERT INTO candidate_provenance_attempts("
            "project_key, issue_id, candidate_sha, event_id, "
            "software_revision, policy_hash, experiment_id, variant_id, "
            "merger_thread_id, merger_generation, merger_package_hash, "
            "recorded_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                project_key,
                issue_id,
                candidate_sha,
                event_id,
                software_revision,
                policy_hash,
                experiment_id,
                variant_id,
                merger_thread_id,
                merger_generation,
                merger_package_hash,
                self._now().isoformat(),
            ),
        )

    def attempts(
        self, candidate_sha: str, project_key: str, issue_id: str
    ) -> tuple[CandidateProvenanceAttempt, ...]:
        """Every recorded capture attempt for this candidate, oldest first.

        Argument order matches :meth:`provenance`. Always has at least
        one row once :meth:`record_provenance_in` has ever succeeded
        for this key -- the original capture is itself recorded as the
        first attempt.
        """

        rows = self._database.execute(
            "SELECT project_key, issue_id, candidate_sha, event_id, "
            "software_revision, policy_hash, experiment_id, variant_id, "
            "merger_thread_id, merger_generation, merger_package_hash, "
            "recorded_at FROM candidate_provenance_attempts "
            "WHERE project_key = ? AND issue_id = ? AND candidate_sha = ? "
            "ORDER BY recorded_at ASC, rowid ASC",
            (project_key, issue_id, candidate_sha),
        ).fetchall()
        return tuple(_row_to_attempt(row) for row in rows)

    def implementer_blocker(
        self,
        *,
        project_key: str,
        issue_id: str,
        candidate_sha: str,
        require_row: bool = False,
    ) -> ProvenanceBlocker | None:
        """The INFRA-293 typed blocker for one exact candidate, or ``None``
        when its immutable implementer provenance is complete; see
        :func:`implementer_provenance_blocker`."""

        return implementer_provenance_blocker(
            self._database,
            project_key=project_key,
            issue_id=issue_id,
            candidate_sha=candidate_sha,
            require_row=require_row,
        )

    def record_provenance(
        self,
        *,
        candidate_sha: str,
        project_key: str,
        issue_id: str,
        event_id: str,
        implementer_seat_id: str | None = None,
        implementer_generation: int | None = None,
        implementer_package_hash: str | None = None,
        merger_thread_id: str | None = None,
        merger_generation: int | None = None,
        merger_package_hash: str | None = None,
        software_revision: str | None = None,
        policy_hash: str | None = None,
        experiment_id: str | None = None,
        variant_id: str | None = None,
    ) -> CandidateProvenance:
        """Standalone wrapper around :meth:`record_provenance_in`.

        Opens its own transaction, for a caller (such as
        ``CandidateEmitter``) with no open connection of its own to
        record onto.
        """

        with self._database.transaction() as connection:
            return self.record_provenance_in(
                connection,
                candidate_sha=candidate_sha,
                project_key=project_key,
                issue_id=issue_id,
                event_id=event_id,
                implementer_seat_id=implementer_seat_id,
                implementer_generation=implementer_generation,
                implementer_package_hash=implementer_package_hash,
                merger_thread_id=merger_thread_id,
                merger_generation=merger_generation,
                merger_package_hash=merger_package_hash,
                software_revision=software_revision,
                policy_hash=policy_hash,
                experiment_id=experiment_id,
                variant_id=variant_id,
            )

    def provenance(
        self, candidate_sha: str, project_key: str, issue_id: str
    ) -> CandidateProvenance | None:
        row = self._database.execute(
            "SELECT candidate_sha, project_key, issue_id, event_id, "
            "implementer_seat_id, implementer_generation, "
            "implementer_package_hash, merger_thread_id, merger_generation, "
            "merger_package_hash, software_revision, policy_hash, "
            "experiment_id, variant_id, capture_state, captured_at "
            "FROM candidate_provenance "
            "WHERE candidate_sha = ? AND project_key = ? AND issue_id = ?",
            (candidate_sha, project_key, issue_id),
        ).fetchone()
        if row is None:
            return None
        return _row_to_provenance(row)

    # -- candidate attribution -------------------------------------------

    def record_attribution(
        self,
        connection: sqlite3.Connection,
        *,
        candidate_sha: str,
        project_key: str,
        issue_id: str,
        context: AttributionContext | None,
        implementer_seat: tuple[str, int] | None,
        merger_seat: tuple[str, int] | None,
    ) -> CandidateAttribution:
        """Idempotently record one candidate's attribution, IN ``connection``.

        Runs on the caller's own connection/transaction -- never opens
        one of its own -- so a caller such as
        ``ReviewService.record_verdict_in`` can record this in the SAME
        transaction that inserts the candidate's durable ``reviews`` row.

        INFRA-215 (provenance-first): when a :class:`CandidateProvenance`
        row already exists for this exact key (recorded prospectively
        at emission -- see :meth:`record_provenance_in`), it is the
        SOLE authority for ALL of ``software_revision``, ``policy_hash``,
        ``experiment_id``, ``variant_id``, ``implementer_package_hash``,
        and ``merger_package_hash`` -- every one of those six is used
        HERE VERBATIM from that row, and ``context``/``implementer_seat``/
        ``merger_seat`` are IGNORED outright; review-time state can
        neither overwrite nor fill in what was captured at emission.
        ``attribution_source`` is recorded as ``'provenance'``. If that
        provenance row is ``'partial'`` -- or, defensively, carries a
        null value in any of those six fields despite being labeled
        ``'captured'`` -- this raises :class:`AttributionIncomplete`
        instead: a null/ambiguous producer identity, revision, policy,
        or cohort is never recorded as if it were trustworthy.

        When NO provenance row exists for this key, this is a LEGACY
        candidate -- one nobody prospectively captured provenance for
        at emission -- and there is no trustworthy historical evidence
        of who produced it or under what runtime/policy/cohort it ran.
        Every one of ``software_revision``, ``policy_hash``,
        ``experiment_id``, ``variant_id``, ``implementer_package_hash``,
        and ``merger_package_hash`` is recorded as ``None`` and
        ``attribution_source`` is ``'unknown'`` -- explicit, never
        fabricated. ``context``, ``implementer_seat``, and
        ``merger_seat`` are accepted here ONLY for call-signature
        compatibility with the provenance-first path above; on this
        legacy path they are NEVER read. In particular, the current
        (review-time) software revision, live throughput policy, and
        whatever seat happens to be bound RIGHT NOW are current runtime
        facts, not historical evidence of what actually produced this
        specific candidate, and recording them as if they were would
        fabricate a false attribution.

        Recording the same ``(candidate_sha, project_key, issue_id)``
        key twice with identical resolved values is a no-op that
        returns the existing row unchanged (including its original
        ``recorded_at``). Recording it again with ANY different
        resolved value raises :class:`RolePackageConflict` and changes
        nothing -- attribution facts for one candidate do not silently
        drift. Because the legacy path above is now fully deterministic
        per key (it reads nothing but the absence of a provenance row),
        a conflict on this path can only arise from a genuine
        provenance TRANSITION: a candidate already attributed
        ``'unknown'`` and later given a provenance row would resolve
        differently on a second call, and that second call still
        raises rather than silently overwriting the original
        ``'unknown'`` record.
        """

        _require(candidate_sha, "candidate_sha")
        _require(project_key, "project_key")
        _require(issue_id, "issue_id")

        provenance_row = connection.execute(
            "SELECT implementer_package_hash, merger_package_hash, "
            "software_revision, policy_hash, experiment_id, variant_id, "
            "capture_state FROM candidate_provenance "
            "WHERE candidate_sha = ? AND project_key = ? AND issue_id = ?",
            (candidate_sha, project_key, issue_id),
        ).fetchone()

        if provenance_row is not None:
            if (
                str(provenance_row["capture_state"]) != "captured"
                or provenance_row["implementer_package_hash"] is None
                or provenance_row["merger_package_hash"] is None
                or provenance_row["software_revision"] is None
                or provenance_row["policy_hash"] is None
                or provenance_row["experiment_id"] is None
                or provenance_row["variant_id"] is None
            ):
                raise AttributionIncomplete(
                    f"candidate {candidate_sha!r} for issue {issue_id!r} "
                    f"in project {project_key!r} has only partial "
                    "provenance captured at emission -- refusing to "
                    "record an attribution with a null/ambiguous "
                    "producer, revision, policy, or cohort identity"
                )
            implementer_package_hash = str(
                provenance_row["implementer_package_hash"]
            )
            merger_package_hash = str(provenance_row["merger_package_hash"])
            software_revision = str(provenance_row["software_revision"])
            policy_hash_value = str(provenance_row["policy_hash"])
            experiment_id = str(provenance_row["experiment_id"])
            variant_id = str(provenance_row["variant_id"])
            attribution_source = "provenance"
        else:
            # Legacy candidate: no candidate_provenance row exists, so
            # there is no trustworthy historical record of who produced
            # this candidate or under what runtime/policy/cohort it
            # ran. ``context``/``implementer_seat``/``merger_seat`` are
            # deliberately never read here -- current review-time
            # runtime, policy, and seat bindings are not historical
            # producer evidence, and recording them would fabricate an
            # origin this candidate never actually had.
            implementer_package_hash = None
            merger_package_hash = None
            software_revision = None
            policy_hash_value = None
            experiment_id = None
            variant_id = None
            attribution_source = "unknown"

        existing = connection.execute(
            "SELECT candidate_sha, project_key, issue_id, software_revision, "
            "policy_hash, experiment_id, variant_id, implementer_package_hash, "
            "merger_package_hash, attribution_source, recorded_at "
            "FROM candidate_attributions "
            "WHERE candidate_sha = ? AND project_key = ? AND issue_id = ?",
            (candidate_sha, project_key, issue_id),
        ).fetchone()
        if existing is not None:
            existing_attribution = _row_to_attribution(existing)
            candidate = CandidateAttribution(
                candidate_sha=candidate_sha,
                project_key=project_key,
                issue_id=issue_id,
                software_revision=software_revision,
                policy_hash=policy_hash_value,
                experiment_id=experiment_id,
                variant_id=variant_id,
                implementer_package_hash=implementer_package_hash,
                merger_package_hash=merger_package_hash,
                attribution_source=attribution_source,
                recorded_at=existing_attribution.recorded_at,
            )
            if candidate == existing_attribution:
                return existing_attribution
            raise RolePackageConflict(
                f"candidate {candidate_sha!r} for issue {issue_id!r} in "
                f"project {project_key!r} is already attributed to "
                f"{existing_attribution.as_dict()!r}; cannot re-record as "
                f"{candidate.as_dict()!r}"
            )

        stamp = self._now().isoformat()
        connection.execute(
            "INSERT INTO candidate_attributions("
            "candidate_sha, project_key, issue_id, software_revision, "
            "policy_hash, experiment_id, variant_id, implementer_package_hash, "
            "merger_package_hash, attribution_source, recorded_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                candidate_sha,
                project_key,
                issue_id,
                software_revision,
                policy_hash_value,
                experiment_id,
                variant_id,
                implementer_package_hash,
                merger_package_hash,
                attribution_source,
                stamp,
            ),
        )
        return CandidateAttribution(
            candidate_sha=candidate_sha,
            project_key=project_key,
            issue_id=issue_id,
            software_revision=software_revision,
            policy_hash=policy_hash_value,
            experiment_id=experiment_id,
            variant_id=variant_id,
            implementer_package_hash=implementer_package_hash,
            merger_package_hash=merger_package_hash,
            attribution_source=attribution_source,
            recorded_at=stamp,
        )

    def attribution(
        self, candidate_sha: str, project_key: str, issue_id: str
    ) -> CandidateAttribution | None:
        row = self._database.execute(
            "SELECT candidate_sha, project_key, issue_id, software_revision, "
            "policy_hash, experiment_id, variant_id, implementer_package_hash, "
            "merger_package_hash, attribution_source, recorded_at "
            "FROM candidate_attributions "
            "WHERE candidate_sha = ? AND project_key = ? AND issue_id = ?",
            (candidate_sha, project_key, issue_id),
        ).fetchone()
        if row is None:
            return None
        return _row_to_attribution(row)

    def attributions_for_project(self, project_key: str) -> list[CandidateAttribution]:
        """Every attribution recorded for ``project_key``, oldest first.

        Lets a later outcome comparison walk every attributed candidate
        for one project without querying by candidate SHA one at a
        time.
        """

        rows = self._database.execute(
            "SELECT candidate_sha, project_key, issue_id, software_revision, "
            "policy_hash, experiment_id, variant_id, implementer_package_hash, "
            "merger_package_hash, attribution_source, recorded_at "
            "FROM candidate_attributions "
            "WHERE project_key = ? ORDER BY recorded_at ASC, candidate_sha ASC",
            (project_key,),
        ).fetchall()
        return [_row_to_attribution(row) for row in rows]


def _row_to_attribution(row: sqlite3.Row) -> CandidateAttribution:
    return CandidateAttribution(
        candidate_sha=str(row["candidate_sha"]),
        project_key=str(row["project_key"]),
        issue_id=str(row["issue_id"]),
        software_revision=(
            None
            if row["software_revision"] is None
            else str(row["software_revision"])
        ),
        policy_hash=(None if row["policy_hash"] is None else str(row["policy_hash"])),
        experiment_id=(
            None if row["experiment_id"] is None else str(row["experiment_id"])
        ),
        variant_id=(None if row["variant_id"] is None else str(row["variant_id"])),
        implementer_package_hash=(
            None
            if row["implementer_package_hash"] is None
            else str(row["implementer_package_hash"])
        ),
        merger_package_hash=(
            None
            if row["merger_package_hash"] is None
            else str(row["merger_package_hash"])
        ),
        attribution_source=str(row["attribution_source"]),
        recorded_at=str(row["recorded_at"]),
    )


def _row_to_provenance(row: sqlite3.Row) -> CandidateProvenance:
    return CandidateProvenance(
        candidate_sha=str(row["candidate_sha"]),
        project_key=str(row["project_key"]),
        issue_id=str(row["issue_id"]),
        event_id=str(row["event_id"]),
        implementer_seat_id=(
            None
            if row["implementer_seat_id"] is None
            else str(row["implementer_seat_id"])
        ),
        implementer_generation=(
            None
            if row["implementer_generation"] is None
            else int(row["implementer_generation"])
        ),
        implementer_package_hash=(
            None
            if row["implementer_package_hash"] is None
            else str(row["implementer_package_hash"])
        ),
        merger_thread_id=(
            None if row["merger_thread_id"] is None else str(row["merger_thread_id"])
        ),
        merger_generation=(
            None
            if row["merger_generation"] is None
            else int(row["merger_generation"])
        ),
        merger_package_hash=(
            None
            if row["merger_package_hash"] is None
            else str(row["merger_package_hash"])
        ),
        software_revision=(
            None
            if row["software_revision"] is None
            else str(row["software_revision"])
        ),
        policy_hash=(None if row["policy_hash"] is None else str(row["policy_hash"])),
        experiment_id=(
            None if row["experiment_id"] is None else str(row["experiment_id"])
        ),
        variant_id=(None if row["variant_id"] is None else str(row["variant_id"])),
        capture_state=str(row["capture_state"]),
        captured_at=str(row["captured_at"]),
    )


def _row_to_attempt(row: sqlite3.Row) -> CandidateProvenanceAttempt:
    return CandidateProvenanceAttempt(
        project_key=str(row["project_key"]),
        issue_id=str(row["issue_id"]),
        candidate_sha=str(row["candidate_sha"]),
        event_id=str(row["event_id"]),
        software_revision=(
            None
            if row["software_revision"] is None
            else str(row["software_revision"])
        ),
        policy_hash=(None if row["policy_hash"] is None else str(row["policy_hash"])),
        experiment_id=(
            None if row["experiment_id"] is None else str(row["experiment_id"])
        ),
        variant_id=(None if row["variant_id"] is None else str(row["variant_id"])),
        merger_thread_id=(
            None if row["merger_thread_id"] is None else str(row["merger_thread_id"])
        ),
        merger_generation=(
            None
            if row["merger_generation"] is None
            else int(row["merger_generation"])
        ),
        merger_package_hash=(
            None
            if row["merger_package_hash"] is None
            else str(row["merger_package_hash"])
        ),
        recorded_at=str(row["recorded_at"]),
    )
