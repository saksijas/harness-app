"""Durable Fable+Sol pair coordinator, one execution unit per project.

INFRA-187: a project's execution unit is exactly one Fable work lead
plus one Sol merge lead. Team identity is ``(project_key, generation)``.
Members are never duplicated state -- ``fable_*`` columns reference the
exact ``project_cells`` row (``cells.py``) that IS the Fable lead, and
``sol_*`` columns reference the exact ``reviewer_channels`` thread
generation (``codex_merger.py``) that IS the Sol reviewer channel. This
module only binds and validates those identities; it never writes to
``project_cells``, and writes to ``reviewer_channels`` in exactly one
place: :meth:`ProjectTeamService.replace_reviewer_member` stamps a
seat-runtime channel's ``model_verified_at`` from the merger package
binding that proves it (INFRA-393), in the same transaction that binds
the member.

INFRA-393: the ``sol_*`` columns name the project's *reviewer member*
whatever runtime reviews for it. Which model/provider/runtime that member
must carry is resolved per project from the merger role's topology
binding (``merger_binding``), never from a constant: a runtime whose
adapter pins a model (Codex) is proven exactly as before, and a runtime
with no pin (a Claude Code seat) is proven by the merger role package
bound to the channel's exact ``(thread_id, generation)``.

Every mutation is a compare-and-swap on the live row at an exact
``expected_generation``: a mismatch (the row moved, or a caller is
racing against a rotation/replacement) raises :class:`StaleTeamGeneration`
and writes nothing. Binding a member additionally cross-checks its
identity against the owning table -- a cross-project or non-live cell,
a stale or foreign reviewer-channel thread, or a Sol model/provider
other than the one authenticated boundary all refuse fail-closed with
no write.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hermes_orchestrator.db import Database
from hermes_orchestrator.project_decommission import (
    SOL_TASK_EXTERNAL_CLOSE_KIND,
    ExternalCloseInFlight,
    refuse_if_external_close_pending,
)
from hermes_orchestrator.project_team_names import (
    BUILDER_BOUND,
    READY,
    REVIEWER_BOUND,
    TeamColumns,
    minted_team_state,
)
from hermes_orchestrator.role_runtime_adapters import (
    resolve as resolve_role_runtime_adapter,
)

# The exact ``project_cells`` states a Fable cell may be bound from
# (mirrors ``cells.py``'s ``_ACTIVE_CELL_STATES``, restated here rather
# than imported so this module never depends on ``cells.py`` internals
# beyond the documented row shape).
_LIVE_CELL_STATES = ("starting", "active", "handoff_required", "paused")

# The single App Server model-provider identity this coordinator ever binds.
# Authentication is checked separately through ``account/read`` and must be a
# ChatGPT account; ``thread/read.modelProvider`` is ``openai``.
# Restated here (rather than imported from ``codex_merger.py``) so this
# module has no import-time dependency on that concurrently-edited
# module -- sourced instead from the registered ``("merger", "codex")``
# adapter (``role_runtime_adapters.py``, INFRA-393), the one place that
# now owns this pin; see ``codex_merger.MERGER_MODEL`` for the OTHER
# restatement of the exact same adapter value.
_SOL_IDENTITY_POLICY = resolve_role_runtime_adapter("merger", "codex").identity_policy
#: INFRA-522 (INFRA-400 slice 8 state A): renamed from ``SOL_MODEL``.
#: INFRA-529 (state B): the deprecated ``SOL_MODEL`` alias is retired --
#: every importer now uses this name. Only the Python constant name was
#: ever model-named -- the value itself has always been derived from the
#: adapter's identity policy above, never a durable persisted value --
#: so this rename carries no migration.
REVIEWER_REQUIRED_MODEL = _SOL_IDENTITY_POLICY.required_model
#: INFRA-522: renamed from ``SOL_PROVIDER``; INFRA-529: alias retired.
#: See ``REVIEWER_REQUIRED_MODEL``.
REVIEWER_REQUIRED_PROVIDER = _SOL_IDENTITY_POLICY.required_provider
assert REVIEWER_REQUIRED_MODEL is not None
assert REVIEWER_REQUIRED_PROVIDER is not None

# INFRA-519: member columns are named only through ``TeamColumns``.
_C = TeamColumns
#: Every member column, in the order the full-row INSERT binds them.
_MEMBER_COLUMNS = (
    _C.BUILDER_CELL_ID,
    _C.BUILDER_SESSION_ID,
    _C.BUILDER_PROFILE_ALIAS,
    _C.BUILDER_GENERATION,
    _C.REVIEWER_THREAD_ID,
    _C.REVIEWER_GENERATION,
    _C.REVIEWER_MODEL,
    _C.REVIEWER_PROVIDER,
)
#: A successor generation carrying both members (rotation/replacement).
_INSERT_FULL_TEAM = (
    "INSERT INTO project_teams(project_key, generation, state, repo_path, "
    f"integration_branch, {', '.join(_MEMBER_COLUMNS)}, created_at, "
    "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


class TeamMemberMismatch(ValueError):
    """A bound member's identity disagrees with its owning table."""

    #: The typed refusal code a CLI handler reports (INFRA-393). Every
    #: refusal :meth:`ProjectTeamService.replace_reviewer_member` raises
    #: carries one, so a caller never has to parse a message.
    refusal = "member_mismatch"


class SolModelMismatch(ValueError):
    """The Sol member is not the one authenticated model/provider."""

    refusal = "identity_mismatch"


class ReviewerMemberUnproven(SolModelMismatch):
    """A seat-runtime reviewer member has no durable merger-package proof.

    INFRA-393: a runtime with no adapter model pin is proven by the
    ``seat_package_bindings`` row for the channel's exact ``(thread_id,
    generation)`` -- role ``merger``, the bound runtime and model, and a
    snapshot whose content hash still matches its JSON. A subclass of
    :class:`SolModelMismatch` so every existing fail-closed handler of an
    unproven identity keeps treating it as one.
    """

    refusal = "member_unproven"


class ReviewerSeatCollision(TeamMemberMismatch):
    """The reviewing seat's ``(seat_id, generation)`` package key is, or
    will be, owned by another role's package.

    ``seat_package_bindings`` is keyed ``(seat_id, generation)`` with no
    role. A seat reviewer's ``thread_id`` is its ``cell_id``, and its
    merger package is bound at the CHANNEL generation, while a
    development-lane cell's implementer packages are bound at its WORKER
    generations -- two independent counters in one key space. A
    development-lane cell is therefore refused as a reviewer member, and
    so is any key already holding a non-merger package.
    """

    refusal = "seat_package_collision"


class StaleTeamGeneration(ValueError):
    """A write's ``expected_generation`` no longer names the live row."""

    refusal = "stale_team"


class StaleTeamMember(ValueError):
    """A supplied member identity disagrees with the ready team's own."""

    refusal = "stale_member"


class TeamUncertain(ValueError):
    """The live team is ``uncertain``: only ``resolve_uncertain`` may act.

    Ambiguous remote thread/session creation must leave the pair
    uncertain and admission closed rather than ever risking a
    duplicate -- so every write that could invoke a creation callable
    or move the pair past ``uncertain`` refuses immediately, before
    touching anything, once the live row is uncertain. Carries the
    stored ``reason`` from the ``mark_uncertain`` call that produced it.
    """

    refusal = "team_uncertain"


class RetirementEvidenceRequired(ValueError):
    """Retirement was requested without proof of merge and cleanup."""


class TeamAdmissionRefused(ValueError):
    """A brand-new team may not be admitted right now."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class ProjectTeam:
    """One durable (project_key, generation) Fable+Sol execution unit."""

    project_key: str
    generation: int
    state: str
    repo_path: str
    integration_branch: str
    fable_cell_id: str | None
    fable_session_id: str | None
    fable_profile_alias: str | None
    fable_generation: int
    sol_thread_id: str | None
    sol_generation: int | None
    sol_model: str | None
    sol_provider: str | None
    reason: str | None
    created_at: str
    updated_at: str
    retired_at: str | None


class _LegacyMergerRuntimeBinding:
    """The implicit binding every existing caller gets when it never
    wires ``merger_binding`` (INFRA-393): the runtime this coordinator
    has only ever bound, ``"codex"`` -- byte-identical to the pre-393
    behavior where ``_verify_sol_identity``/``_verify_sol_channel``
    always read the Codex adapter's identity policy directly."""

    runtime = "codex"


@dataclass(frozen=True, slots=True)
class _ReviewerIdentity:
    """What a project's reviewer member must be, resolved from the
    merger role's topology binding (INFRA-393).

    ``pinned`` is True when the bound runtime's adapter pins the model
    (Codex): ``model``/``provider`` are then the adapter's pin and the
    member is proven by the channel's own verified stamp, exactly as
    before. Otherwise they are the binding's configured model and its
    provider override (``None`` for a runtime that configures none), and
    the member is proven by its merger package binding.
    """

    runtime: str
    pinned: bool
    model: str | None
    provider: str | None


#: :meth:`ProjectTeamService._replace_reviewer_in`'s "the caller compares
#: the team generation instead" marker for ``expected_previous``.
_UNCHECKED: Any = object()


class ProjectTeamService:
    """Reserve, bind, rotate, and retire the per-project pair team."""

    def __init__(
        self,
        database: Database,
        *,
        now: Callable[[], datetime] = _utc_now,
        merger_binding: Callable[[str], Any] | None = None,
        package_binder: Any | None = None,
    ) -> None:
        self._database = database
        self._now = now
        # INFRA-393: the role-package binder (``SeatPackageBinder``,
        # duck-typed -- only ``bind_seat_in`` is called) that binds a
        # seat reviewer's merger package on the caller's own transaction
        # in :meth:`replace_reviewer_member`. ``None`` binds nothing: the
        # proof row must then already exist.
        self._package_binder = package_binder
        # INFRA-393 design section (c) O4/(a) item 5: which runtime's
        # identity policy ``_verify_sol_identity``/``_verify_sol_channel``
        # read, per project -- duck-typed (only ``.runtime`` is read),
        # exactly like ``CodexMerger._merger_binding``. ``None`` (every
        # existing caller) keeps today's behavior byte-for-byte: always
        # the Codex adapter, on every project.
        self._merger_binding: Callable[[str], Any] = merger_binding or (
            lambda project_key: _LegacyMergerRuntimeBinding()
        )

    # -- reads ----------------------------------------------------------

    def live_team(self, project_key: str) -> ProjectTeam | None:
        """The one row whose state is not superseded/retired, if any."""

        row = self._database.execute(
            "SELECT * FROM project_teams WHERE project_key = ? "
            "AND state NOT IN ('superseded', 'retired') "
            "ORDER BY generation DESC LIMIT 1",
            (project_key,),
        ).fetchone()
        return None if row is None else self._record(row)

    def ready_team(self, project_key: str) -> ProjectTeam | None:
        """The live team, only if it has reached ``ready``."""

        team = self.live_team(project_key)
        return team if team is not None and team.state == "ready" else None

    def ready_projects(self) -> frozenset[str]:
        """Every project whose live team is currently ``ready``."""

        rows = self._database.execute(
            "SELECT DISTINCT project_key FROM project_teams WHERE state = 'ready'"
        ).fetchall()
        return frozenset(str(row["project_key"]) for row in rows)

    def resolve(
        self,
        project_key: str,
        *,
        fable_cell_id: str | None = None,
        fable_generation: int | None = None,
        sol_thread_id: str | None = None,
        sol_generation: int | None = None,
    ) -> ProjectTeam:
        """The ready team, iff every supplied identity matches exactly."""

        team = self.ready_team(project_key)
        if team is None:
            raise StaleTeamMember(f"no ready team for project {project_key!r}")
        if fable_cell_id is not None and fable_cell_id != team.fable_cell_id:
            raise StaleTeamMember(
                f"fable cell {fable_cell_id!r} is not the ready team's "
                f"{team.fable_cell_id!r} for project {project_key!r}"
            )
        if fable_generation is not None and fable_generation != team.fable_generation:
            raise StaleTeamMember(
                f"fable generation {fable_generation} is not the ready "
                f"team's {team.fable_generation} for project {project_key!r}"
            )
        if sol_thread_id is not None and sol_thread_id != team.sol_thread_id:
            raise StaleTeamMember(
                f"sol thread {sol_thread_id!r} is not the ready team's "
                f"{team.sol_thread_id!r} for project {project_key!r}"
            )
        if sol_generation is not None and sol_generation != team.sol_generation:
            raise StaleTeamMember(
                f"sol generation {sol_generation} is not the ready team's "
                f"{team.sol_generation} for project {project_key!r}"
            )
        return team

    # -- reservation ------------------------------------------------------

    def reserve(
        self,
        project_key: str,
        *,
        repo_path: str | Path,
        integration_branch: str,
    ) -> ProjectTeam:
        """Create the project's first live team, or converge on it.

        Duplicate activation must never race two live rows into
        existence: if a live team already exists it is returned
        unchanged, and a concurrent insert racing this one is resolved
        by re-reading rather than by erroring.
        """

        existing = self.live_team(project_key)
        if existing is not None:
            return existing
        next_generation = int(
            self._database.scalar(
                "SELECT coalesce(max(generation), 0) + 1 "
                "FROM project_teams WHERE project_key = ?",
                (project_key,),
            )
            or 1
        )
        stamp = self._now().isoformat()
        try:
            with self._database.transaction() as connection:
                connection.execute(
                    "INSERT INTO project_teams("
                    "project_key, generation, state, repo_path, "
                    f"integration_branch, {_C.BUILDER_GENERATION}, "
                    "created_at, updated_at) "
                    "VALUES (?, ?, 'reserved', ?, ?, 0, ?, ?)",
                    (
                        project_key,
                        next_generation,
                        str(repo_path),
                        integration_branch,
                        stamp,
                        stamp,
                    ),
                )
        except sqlite3.IntegrityError:
            pass
        existing = self.live_team(project_key)
        if existing is None:
            raise RuntimeError(f"failed to reserve a project team for {project_key!r}")
        return existing

    # -- member binding ---------------------------------------------------

    def bind_fable(
        self,
        project_key: str,
        *,
        expected_generation: int,
        cell_id: str,
        session_id: str,
        profile_alias: str,
    ) -> ProjectTeam:
        """CAS-bind the exact Fable cell as this generation's work lead."""

        team = self._require_live(project_key, expected_generation)
        self._refuse_if_uncertain(team)
        self._verify_fable_cell(
            project_key, cell_id, session_id=session_id, profile_alias=profile_alias
        )
        if team.fable_cell_id is None:
            new_fable_generation = 1
        elif cell_id != team.fable_cell_id:
            new_fable_generation = team.fable_generation + 1
        else:
            new_fable_generation = team.fable_generation
        new_state = _state_with_builder(team)
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            cursor = connection.execute(
                f"UPDATE project_teams SET {_C.BUILDER_CELL_ID} = ?, "
                f"{_C.BUILDER_SESSION_ID} = ?, {_C.BUILDER_PROFILE_ALIAS} = ?, "
                f"{_C.BUILDER_GENERATION} = ?, state = ?, updated_at = ? "
                "WHERE project_key = ? AND generation = ? AND state = ?",
                (
                    cell_id,
                    session_id,
                    profile_alias,
                    new_fable_generation,
                    new_state,
                    stamp,
                    project_key,
                    expected_generation,
                    team.state,
                ),
            )
            if cursor.rowcount != 1:
                raise StaleTeamGeneration(
                    f"project team {project_key!r} generation "
                    f"{expected_generation} changed underneath bind_fable"
                )
        return self._team_at(project_key, expected_generation)

    def refresh_fable_in(
        self,
        connection: sqlite3.Connection,
        project_key: str,
        *,
        cell_id: str,
        session_id: str,
        profile_alias: str,
    ) -> ProjectTeam | None:
        """CAS-refresh the bound Fable member's session/profile in place.

        INFRA-233: a lead rotation can keep the SAME ``project_cells``
        row -- only its ``session_id``/``profile_alias`` change (a
        same-cell account/session rotation) -- and that must rebind the
        team's Fable identity in the exact SAME transaction as the rest
        of the transfer, so this is always called from inside the
        caller's own ``connection`` and never opens its own transaction:
        a refusal here (``StaleTeamGeneration``) propagates out of the
        caller's transaction and rolls back the whole rotation, rather
        than leaving ``project_cells``/``worker_bindings`` pointing at a
        new identity while ``project_teams`` still names the retired
        one.

        Returns ``None`` (no write) when there is no live team for
        ``project_key``, or the live team's ``fable_cell_id`` is not
        ``cell_id`` -- a DIFFERENT cell rotating in is
        :meth:`rotate_fable`'s business, not this method's. Returns the
        team unchanged (no write) when the session/profile already
        match. Otherwise CAS-updates ``fable_session_id`` and
        ``fable_profile_alias`` on the live row, leaving
        ``fable_generation`` and ``state`` untouched -- this is the SAME
        Fable member, only its underlying session/profile refreshed, so
        a ready team stays ready.
        """

        row = connection.execute(
            "SELECT * FROM project_teams WHERE project_key = ? "
            "AND state NOT IN ('superseded', 'retired') "
            "ORDER BY generation DESC LIMIT 1",
            (project_key,),
        ).fetchone()
        if row is None:
            return None
        team = self._record(row)
        if team.fable_cell_id != cell_id:
            return None
        if (
            team.fable_session_id == session_id
            and team.fable_profile_alias == profile_alias
        ):
            return team
        stamp = self._now().isoformat()
        cursor = connection.execute(
            f"UPDATE project_teams SET {_C.BUILDER_SESSION_ID} = ?, "
            f"{_C.BUILDER_PROFILE_ALIAS} = ?, updated_at = ? "
            "WHERE project_key = ? AND generation = ? "
            f"AND {_C.BUILDER_CELL_ID} = ? AND {_C.BUILDER_SESSION_ID} = ?",
            (
                session_id,
                profile_alias,
                stamp,
                project_key,
                team.generation,
                cell_id,
                team.fable_session_id,
            ),
        )
        if cursor.rowcount != 1:
            raise StaleTeamGeneration(
                f"project team {project_key!r} generation {team.generation} "
                "changed underneath refresh_fable_in"
            )
        return self._team_at(project_key, team.generation)

    def refresh_fable(
        self,
        project_key: str,
        *,
        cell_id: str,
        session_id: str,
        profile_alias: str,
    ) -> ProjectTeam | None:
        """Standalone wrapper around :meth:`refresh_fable_in`."""

        with self._database.transaction() as connection:
            return self.refresh_fable_in(
                connection,
                project_key,
                cell_id=cell_id,
                session_id=session_id,
                profile_alias=profile_alias,
            )

    def bind_sol(
        self,
        project_key: str,
        *,
        expected_generation: int,
        thread_id: str,
        sol_generation: int,
        model: str,
        provider: str,
    ) -> ProjectTeam:
        """CAS-bind the exact Sol reviewer channel as this generation's
        merge lead. Refuses with no write unless it is the one
        authenticated model/provider."""

        self._verify_sol_identity(project_key, model, provider)
        team = self._require_live(project_key, expected_generation)
        self._refuse_if_uncertain(team)
        self._verify_sol_channel(
            project_key, thread_id, sol_generation, model=model, provider=provider
        )
        new_state = _state_with_reviewer(team)
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            self._refuse_fenced_sol_thread(connection, thread_id)
            cursor = connection.execute(
                f"UPDATE project_teams SET {_C.REVIEWER_THREAD_ID} = ?, "
                f"{_C.REVIEWER_GENERATION} = ?, {_C.REVIEWER_MODEL} = ?, "
                f"{_C.REVIEWER_PROVIDER} = ?, state = ?, updated_at = ? "
                "WHERE project_key = ? AND generation = ? AND state = ?",
                (
                    thread_id,
                    sol_generation,
                    model,
                    provider,
                    new_state,
                    stamp,
                    project_key,
                    expected_generation,
                    team.state,
                ),
            )
            if cursor.rowcount != 1:
                raise StaleTeamGeneration(
                    f"project team {project_key!r} generation "
                    f"{expected_generation} changed underneath bind_sol"
                )
        return self._team_at(project_key, expected_generation)

    # -- reconciliation from existing members ------------------------------

    def reconcile_existing(
        self,
        project_key: str,
        *,
        repo_path: str | Path,
        integration_branch: str,
        cell: tuple[str, str, str] | None,
        channel: tuple[str, int, str | None, str | None] | None,
        channel_proven: bool,
    ) -> ProjectTeam | None:
        """Idempotently derive a team from members that already exist.

        INFRA-187 wave 2: a scheduler active-project check must consult
        a *ready pair*, not infer completeness from a live Fable cell
        alone -- and a pre-existing reviewer channel needs an explicit
        migration/reconciliation proof before its pair becomes ready.
        This converges the durable team onto whatever members are
        already live, without ever inventing a new remote cell or
        channel itself (see :meth:`activate` for that saga).

        ``cell`` is the observed live development cell as
        ``(cell_id, session_id, profile_alias)``; ``channel`` is the
        observed reviewer channel as
        ``(thread_id, generation, model, provider)``. Either may be
        ``None`` when that member does not currently exist.

        - Neither member exists: writes nothing and returns ``None``.
        - The live team is ``uncertain``: returned unchanged, no
          binding is attempted (only :meth:`resolve_uncertain` may
          reopen it).
        - A member that is not yet bound is bound if observed. The Sol
          member is only ever bound here when ``channel_proven`` is
          True, the observed model/provider are the identity the
          project's merger role resolves to (INFRA-393: the adapter's
          pin for Codex -- the one authenticated Sol identity, exactly
          as before -- or the binding's configured model for a seat
          runtime), AND the persisted ``reviewer_channels`` row
          itself already carries that same proven identity --
          ``channel_proven`` is a caller hint, never trusted on its
          own, since the actual CAS bind re-derives proof from the
          owning row (see ``_channel_is_proven``). Otherwise the
          member is left unbound and the pair stays not-ready until
          the merger's recovery-time reconciliation
          (``CodexMerger.model_proven``) proves the model.
        - A member that IS already bound but disagrees with what was
          observed (e.g. the live cell has a different ``cell_id``, or
          the channel has a different thread/generation) is never
          silently rebound: the team is marked ``uncertain`` naming the
          mismatch and returned. Rotation must go through
          :meth:`rotate_fable`/:meth:`replace_sol` explicitly.
        - INFRA-393, seat runtimes only (no adapter model pin; a Codex
          project never takes this branch): a reviewer channel that is
          the bound member's own recorded successor -- the owning row's
          ``prior_thread_id`` is the bound thread and its generation is
          the bound generation plus one -- and that is proven by its
          merger package is the durable trace of an explicit seat
          rotation whose pair re-bind has not landed (the rotation's
          process died, or this reconcile ran between its commits). It
          converges through :meth:`replace_reviewer_member`'s own checks
          instead of closing admission, and a pair this same mismatch
          already left ``uncertain`` recovers the same way. Any other
          disagreement -- a broken lineage, an unproven channel, a
          refused re-bind -- is still marked ``uncertain``.

        Reserves (converging on the live row, never creating a second
        one) before binding, so repeated calls with the same observed
        members are idempotent no-ops once the pair is settled.
        """

        if cell is None and channel is None:
            return None
        if cell is not None:
            # INFRA-233: project_cells is kept byte-compatible with
            # worker_bindings by cells.py's ``_finalize_transfer``, so
            # in the common case these agree exactly -- but
            # worker_bindings is the durable identity and the authority
            # whenever they do not.
            cell = self._observed_fable_cell(cell)
        team = self.reserve(
            project_key,
            repo_path=repo_path,
            integration_branch=integration_branch,
        )
        if (
            team.state == "uncertain"
            and channel is not None
            and self._is_reviewer_mismatch_reason(team)
            and self._reviewer_successor_is_unambiguous(
                team, channel, channel_proven
            )
        ):
            team = self._converge_reviewer_successor(team, channel) or team
        if team.state == "uncertain":
            if (
                cell is None
                or team.fable_cell_id == cell[0]
                or not self._is_fable_mismatch_reason(
                    team.reason, team.fable_cell_id
                )
                or not self._fable_replacement_is_unambiguous(team, cell)
            ):
                return team
            team = self._rotate_fable_member(team, *cell)
        if cell is not None:
            cell_id, session_id, profile_alias = cell
            if team.fable_cell_id is not None and team.fable_cell_id != cell_id:
                if self._fable_replacement_is_unambiguous(team, cell):
                    team = self._rotate_fable_member(team, *cell)
                else:
                    return self.mark_uncertain(
                        project_key,
                        expected_generation=team.generation,
                        reason=self._fable_mismatch_reason(
                            team.fable_cell_id, cell_id
                        ),
                    )
            elif team.fable_cell_id == cell_id and (
                team.fable_session_id != session_id
                or team.fable_profile_alias != profile_alias
            ):
                # The SAME cell is still the Fable member, but its
                # session/profile changed underneath (a same-cell
                # account/session rotation) -- rebind in place rather
                # than silently keeping the stale identity (the live
                # INFRA-233 defect).
                team = (
                    self.refresh_fable(
                        project_key,
                        cell_id=cell_id,
                        session_id=session_id,
                        profile_alias=profile_alias,
                    )
                    or team
                )
            if team.fable_cell_id is None:
                team = self.bind_fable(
                    project_key,
                    expected_generation=team.generation,
                    cell_id=cell_id,
                    session_id=session_id,
                    profile_alias=profile_alias,
                )
        if channel is not None:
            thread_id, sol_generation, model, provider = channel
            if team.sol_thread_id is not None and (
                team.sol_thread_id != thread_id
                or team.sol_generation != sol_generation
            ):
                converged = (
                    self._converge_reviewer_successor(team, channel)
                    if self._reviewer_successor_is_unambiguous(
                        team, channel, channel_proven
                    )
                    else None
                )
                if converged is None:
                    return self.mark_uncertain(
                        project_key,
                        expected_generation=team.generation,
                        reason=self._reviewer_mismatch_reason(
                            team, thread_id, sol_generation
                        ),
                    )
                team = converged
            if (
                team.sol_thread_id is None
                and channel_proven
                and self._is_expected_reviewer_identity(project_key, model, provider)
                and self._channel_is_proven(project_key)
            ):
                team = self.bind_sol(
                    project_key,
                    expected_generation=team.generation,
                    thread_id=thread_id,
                    sol_generation=sol_generation,
                    model=model,
                    provider=provider,
                )
        return team

    # -- uncertainty --------------------------------------------------------

    def mark_uncertain(
        self,
        project_key: str,
        *,
        expected_generation: int,
        reason: str,
    ) -> ProjectTeam:
        """CAS the live row to ``uncertain``; admission stays closed."""

        team = self._require_live(project_key, expected_generation)
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE project_teams SET state = 'uncertain', reason = ?, "
                "updated_at = ? "
                "WHERE project_key = ? AND generation = ? AND state = ?",
                (reason, stamp, project_key, expected_generation, team.state),
            )
            if cursor.rowcount != 1:
                raise StaleTeamGeneration(
                    f"project team {project_key!r} generation "
                    f"{expected_generation} changed underneath mark_uncertain"
                )
        return self._team_at(project_key, expected_generation)

    def resolve_uncertain(
        self,
        project_key: str,
        *,
        expected_generation: int,
    ) -> ProjectTeam:
        """Operator reconciliation entry point: uncertain -> reserved,
        keeping whichever members were already bound."""

        team = self._require_live(project_key, expected_generation)
        if team.state != "uncertain":
            raise StaleTeamGeneration(
                f"project team {project_key!r} generation "
                f"{expected_generation} is {team.state!r}, not 'uncertain'"
            )
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE project_teams SET state = 'reserved', reason = NULL, "
                "updated_at = ? "
                "WHERE project_key = ? AND generation = ? AND state = "
                "'uncertain'",
                (stamp, project_key, expected_generation),
            )
            if cursor.rowcount != 1:
                raise StaleTeamGeneration(
                    f"project team {project_key!r} generation "
                    f"{expected_generation} changed underneath "
                    "resolve_uncertain"
                )
        return self._team_at(project_key, expected_generation)

    # -- rotation / replacement ---------------------------------------------

    def rotate_fable(
        self,
        project_key: str,
        *,
        expected_generation: int,
        cell_id: str,
        session_id: str,
        profile_alias: str,
    ) -> ProjectTeam:
        """Supersede the live row and insert generation+1 with a new
        Fable member, preserving the Sol counterpart untouched."""

        team = self._require_live(project_key, expected_generation)
        self._refuse_if_uncertain(team)
        self._verify_fable_cell(
            project_key, cell_id, session_id=session_id, profile_alias=profile_alias
        )
        return self._rotate_fable_member(
            team, cell_id, session_id, profile_alias
        )

    def _rotate_fable_member(
        self,
        team: ProjectTeam,
        cell_id: str,
        session_id: str,
        profile_alias: str,
    ) -> ProjectTeam:
        new_generation = team.generation + 1
        new_fable_generation = team.fable_generation + 1
        new_state = _state_with_builder(team)
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            if team.sol_thread_id is not None:
                # INFRA-331 (Sol correction 91985f59): a Fable rotation
                # copies the SAME sol_thread_id forward into a NEW live
                # generation, which is exactly as much "introducing" a
                # live team bound to that thread as bind_sol/replace_sol
                # are, so it must consult the identical fence.
                self._refuse_fenced_sol_thread(connection, team.sol_thread_id)
            self._supersede(connection, team, stamp)
            connection.execute(
                _INSERT_FULL_TEAM,
                (
                    team.project_key,
                    new_generation,
                    new_state,
                    team.repo_path,
                    team.integration_branch,
                    cell_id,
                    session_id,
                    profile_alias,
                    new_fable_generation,
                    team.sol_thread_id,
                    team.sol_generation,
                    team.sol_model,
                    team.sol_provider,
                    stamp,
                    stamp,
                ),
            )
        return self._team_at(team.project_key, new_generation)

    def _fable_replacement_is_unambiguous(
        self,
        team: ProjectTeam,
        cell: tuple[str, str, str],
    ) -> bool:
        """True when a failed bound cell has exactly one live successor."""

        cell_id, session_id, profile_alias = cell
        self._verify_fable_cell(
            team.project_key,
            cell_id,
            session_id=session_id,
            profile_alias=profile_alias,
        )
        bound = self._database.execute(
            "SELECT state FROM project_cells WHERE cell_id = ?",
            (team.fable_cell_id,),
        ).fetchone()
        if bound is None or str(bound["state"]) in _LIVE_CELL_STATES:
            return False
        placeholders = ",".join("?" for _ in _LIVE_CELL_STATES)
        rows = self._database.execute(
            f"SELECT cell_id FROM project_cells WHERE project_key = ? "
            f"AND lane_role = 'development' AND state IN ({placeholders})",
            (team.project_key, *_LIVE_CELL_STATES),
        ).fetchall()
        return len(rows) == 1 and str(rows[0]["cell_id"]) == cell_id

    @staticmethod
    def _fable_mismatch_reason(bound_cell_id: str | None, live_cell_id: str) -> str:
        return (
            "reconciliation observed live fable cell "
            f"{live_cell_id!r} but the bound member is {bound_cell_id!r}"
        )

    @staticmethod
    def _is_fable_mismatch_reason(
        reason: str | None, bound_cell_id: str | None
    ) -> bool:
        return bool(
            reason
            and reason.startswith("reconciliation observed live fable cell ")
            and reason.endswith(f" but the bound member is {bound_cell_id!r}")
        )

    def _observed_fable_cell(
        self, cell: tuple[str, str, str]
    ) -> tuple[str, str, str]:
        """Prefer the exact active ``worker_bindings`` identity for
        ``cell_id`` over a caller-supplied session/profile, when a
        binding exists and disagrees.

        INFRA-233: ``cells.py``'s ``_finalize_transfer`` keeps
        ``project_cells`` byte-compatible with ``worker_bindings`` on
        every rotation, so in the ordinary case these agree exactly --
        but ``worker_bindings`` (``WorkerBindings.active_for_cell``) is
        the durable cell IDENTITY and the authority whenever a caller's
        observed ``project_cells`` tuple disagrees with it (e.g. a
        caller reading a stale snapshot).
        """

        cell_id = cell[0]
        row = self._database.execute(
            "SELECT session_id, profile_alias FROM worker_bindings "
            "WHERE cell_id = ? AND state = 'active'",
            (cell_id,),
        ).fetchone()
        if row is None:
            return cell
        bound_session = _opt_str(row["session_id"])
        bound_profile = _opt_str(row["profile_alias"])
        if bound_session is None or bound_profile is None:
            return cell
        return (cell_id, bound_session, bound_profile)

    def replace_sol(
        self,
        project_key: str,
        *,
        expected_generation: int,
        thread_id: str,
        sol_generation: int,
        model: str,
        provider: str,
    ) -> ProjectTeam:
        """Supersede the live row and insert generation+1 with a new
        Sol member, preserving the Fable counterpart untouched.

        A thin wrapper over the same core as
        :meth:`replace_reviewer_member`, in its own transaction, whose
        compare-and-swap is the team's ``expected_generation`` (its
        historical contract) rather than the previous member identity.
        """

        with self._database.transaction() as connection:
            team = self._replace_reviewer_in(
                connection,
                project_key,
                thread_id=thread_id,
                generation=sol_generation,
                runtime=None,
                model=model,
                provider=provider,
                expected_previous=_UNCHECKED,
                expected_generation=expected_generation,
            )
        assert team is not None
        return team

    def replace_reviewer_member(
        self,
        connection: sqlite3.Connection,
        project_key: str,
        *,
        thread_id: str,
        generation: int,
        runtime: str,
        model: str,
        provider: str,
        expected_previous: tuple[str, int] | None,
    ) -> ProjectTeam | None:
        """Prove and bind the project's reviewer member, on the CALLER's
        open transaction (INFRA-393) -- the one method ``reviewer-seat
        bind|rotate`` calls so the channel, its package proof and the
        pair commit or roll back together.

        ``(thread_id, generation)`` is the reviewer channel's CURRENT
        identity -- for a seat, the reviewing ``cell_id`` and the
        CHANNEL generation (never the seat's worker generation).
        ``runtime``/``model``/``provider`` are what the caller persisted
        on that channel row. ``expected_previous`` is the exact
        ``(thread_id, generation)`` the pair must still name as its
        reviewer member -- the channel identity the rotation started
        from -- or ``None`` when the pair must have no reviewer member
        yet (a first bind).

        In order, every check reading through ``connection``:

        1. ``runtime`` and ``model``/``provider`` must be what the
           project's merger role resolves to (the adapter's pin, else
           the binding's configured model and provider override).
        2. The live pair: ``uncertain`` refuses; a pair that already
           names exactly this member is a replay -- returned unchanged,
           nothing written; otherwise its reviewer member must equal
           ``expected_previous`` exactly.
        3. The owning ``reviewer_channels`` row must be this exact
           ``(thread_id, generation)`` carrying this model/provider.
        4. Proof. A pinned runtime (Codex) needs the row's verified
           stamp, as ever. A seat runtime needs its merger package: a
           development-lane cell, or a key already holding another
           role's package, refuses (:class:`ReviewerSeatCollision`);
           the wired binder binds the merger package for this exact key
           (idempotent); the bound snapshot must be role ``merger`` for
           this runtime and model with an intact content hash; and only
           then is a NULL ``model_verified_at`` stamped -- with the
           package binding's own ``bound_at``, the instant the proof
           became durable, never the wall clock.
        5. The pair: the live row is superseded and generation+1
           inserted with the new member (the Fable member untouched), or
           -- for ``expected_previous=None`` -- the member is bound in
           place like :meth:`bind_sol`.

        Returns the new live team; ``None`` when the project has no live
        pair at all (steps 3-4 still ran, so the daemon's
        :meth:`reconcile_existing` binds the proven channel once a pair
        exists). Every refusal is typed (``.refusal``):
        :class:`SolModelMismatch`, :class:`TeamUncertain`,
        :class:`StaleTeamMember`, :class:`TeamMemberMismatch`,
        :class:`ReviewerSeatCollision`, :class:`ReviewerMemberUnproven`,
        :class:`StaleTeamGeneration`. A refusal writes NOTHING: this
        method's own writes sit inside a savepoint that is rolled back
        before the refusal propagates, so even a caller that catches it
        and commits keeps none of them. With two connections, the
        second writer's transaction starts after the first commits and
        then sees either its own replay or a stale ``expected_previous``.
        """

        if not connection.in_transaction:
            raise RuntimeError(
                "replace_reviewer_member runs on the caller's open transaction"
            )
        connection.execute("SAVEPOINT project_teams_reviewer_member")
        try:
            team = self._replace_reviewer_in(
                connection,
                project_key,
                thread_id=thread_id,
                generation=generation,
                runtime=runtime,
                model=model,
                provider=provider,
                expected_previous=expected_previous,
            )
        except BaseException:
            # A refusal (or any failure) keeps none of this method's own
            # writes, whatever the caller then does with its transaction.
            # SQLite may already have unwound the whole transaction on a
            # hard error, taking the savepoint with it.
            with suppress(sqlite3.OperationalError):
                connection.execute("ROLLBACK TO project_teams_reviewer_member")
                connection.execute("RELEASE project_teams_reviewer_member")
            raise
        connection.execute("RELEASE project_teams_reviewer_member")
        return team

    def _replace_reviewer_in(
        self,
        connection: sqlite3.Connection,
        project_key: str,
        *,
        thread_id: str,
        generation: int,
        runtime: str | None,
        model: str,
        provider: str,
        expected_previous: Any,
        expected_generation: int | None = None,
        recover_uncertain: bool = False,
    ) -> ProjectTeam | None:
        """The one reviewer-member write path; see
        :meth:`replace_reviewer_member`. ``expected_previous=_UNCHECKED``
        with an ``expected_generation`` is :meth:`replace_sol`'s
        historical compare-and-swap. ``recover_uncertain`` is
        :meth:`reconcile_existing`'s recovery of a pair its own reviewer
        mismatch left ``uncertain``."""

        identity = self._reviewer_identity(project_key)
        if runtime is not None and runtime != identity.runtime:
            raise SolModelMismatch(
                f"reviewer member for project {project_key!r} runs on "
                f"runtime {runtime!r}, but its merger role is bound to "
                f"{identity.runtime!r}"
            )
        self._verify_sol_identity(project_key, model, provider)
        team = self._live_team_in(connection, project_key)
        if expected_generation is not None and (
            team is None or team.generation != expected_generation
        ):
            raise StaleTeamGeneration(
                f"no live project team for {project_key!r} at generation "
                f"{expected_generation}"
            )
        if team is not None:
            if not recover_uncertain:
                self._refuse_if_uncertain(team)
            if expected_previous is not _UNCHECKED:
                if (
                    team.sol_thread_id == thread_id
                    and team.sol_generation == generation
                    and team.sol_model == model
                    and team.sol_provider == provider
                ):
                    return team
                bound = (
                    None
                    if team.sol_thread_id is None
                    else (team.sol_thread_id, team.sol_generation)
                )
                if bound != expected_previous:
                    raise StaleTeamMember(
                        f"project team {project_key!r} names reviewer member "
                        f"{bound!r}, not the expected {expected_previous!r}"
                    )
        self._verify_sol_channel(
            project_key,
            thread_id,
            generation,
            model=model,
            provider=provider,
            connection=connection,
            establish_proof=True,
        )
        if team is None:
            return None
        stamp = self._now().isoformat()
        # INFRA-331 (Sol correction 91985f59): the same transaction-
        # local fence bind_sol consults -- a replacement thread whose
        # task archive is still executing under a decommission
        # receipt cannot become a NEW live generation's merge lead.
        self._refuse_fenced_sol_thread(connection, thread_id)
        if team.sol_thread_id is None and expected_previous is None:
            new_state = _state_with_reviewer(team)
            cursor = connection.execute(
                f"UPDATE project_teams SET {_C.REVIEWER_THREAD_ID} = ?, "
                f"{_C.REVIEWER_GENERATION} = ?, {_C.REVIEWER_MODEL} = ?, "
                f"{_C.REVIEWER_PROVIDER} = ?, state = ?, updated_at = ? "
                "WHERE project_key = ? AND generation = ? AND state = ? "
                f"AND {_C.REVIEWER_THREAD_ID} IS NULL",
                (
                    thread_id,
                    generation,
                    model,
                    provider,
                    new_state,
                    stamp,
                    project_key,
                    team.generation,
                    team.state,
                ),
            )
            if cursor.rowcount != 1:
                raise StaleTeamGeneration(
                    f"project team {project_key!r} generation "
                    f"{team.generation} changed underneath "
                    "replace_reviewer_member"
                )
            return self._team_in(connection, project_key, team.generation)
        new_generation = team.generation + 1
        new_state = _state_with_reviewer(team)
        self._supersede(connection, team, stamp)
        connection.execute(
            _INSERT_FULL_TEAM,
            (
                project_key,
                new_generation,
                new_state,
                team.repo_path,
                team.integration_branch,
                team.fable_cell_id,
                team.fable_session_id,
                team.fable_profile_alias,
                team.fable_generation,
                thread_id,
                generation,
                model,
                provider,
                stamp,
                stamp,
            ),
        )
        return self._team_in(connection, project_key, new_generation)

    # -- reviewer successor convergence (INFRA-393) ---------------------

    @staticmethod
    def _reviewer_mismatch_reason(
        team: ProjectTeam, thread_id: str, generation: int
    ) -> str:
        return (
            "reconciliation observed reviewer channel "
            f"{thread_id!r} generation {generation} but "
            f"the bound member is {team.sol_thread_id!r} "
            f"generation {team.sol_generation}"
        )

    @staticmethod
    def _is_reviewer_mismatch_reason(team: ProjectTeam) -> bool:
        return bool(
            team.reason
            and team.sol_thread_id is not None
            and team.reason.startswith("reconciliation observed reviewer channel ")
            and team.reason.endswith(
                f" but the bound member is {team.sol_thread_id!r} "
                f"generation {team.sol_generation}"
            )
        )

    def _reviewer_successor_is_unambiguous(
        self,
        team: ProjectTeam,
        channel: tuple[str, int, str | None, str | None],
        channel_proven: bool,
    ) -> bool:
        """True when the observed channel is the bound member's own
        recorded successor on a seat runtime, and is proven.

        The lineage is read from the owning ``reviewer_channels`` row --
        the rotation's compare-and-swap wrote ``prior_thread_id`` and
        bumped the generation by exactly one -- never inferred from the
        observed tuple alone. A pinned runtime (Codex) is never
        converged here: its replacement has its own journaled owner
        (``sol_task_reconcile``), and its behavior stays exactly as it
        was.
        """

        if team.sol_thread_id is None or team.sol_generation is None:
            return False
        if not channel_proven or self._reviewer_identity(team.project_key).pinned:
            return False
        thread_id, generation, model, provider = channel
        row = self._database.execute(
            "SELECT thread_id, generation, prior_thread_id FROM "
            "reviewer_channels WHERE project_key = ?",
            (team.project_key,),
        ).fetchone()
        return (
            row is not None
            and model is not None
            and provider is not None
            and str(row["thread_id"]) == thread_id
            and int(row["generation"]) == generation
            and _opt_str(row["prior_thread_id"]) == team.sol_thread_id
            and generation == team.sol_generation + 1
            and self._channel_is_proven(team.project_key)
        )

    def _converge_reviewer_successor(
        self,
        team: ProjectTeam,
        channel: tuple[str, int, str | None, str | None],
    ) -> ProjectTeam | None:
        """Re-bind the pair to its reviewer's proven successor through
        the ordinary member write path, or ``None`` (nothing written)
        when that path refuses -- the caller then marks the pair
        ``uncertain`` exactly as it always has."""

        thread_id, generation, model, provider = channel
        assert team.sol_thread_id is not None and team.sol_generation is not None
        assert model is not None and provider is not None
        try:
            with self._database.transaction() as connection:
                return self._replace_reviewer_in(
                    connection,
                    team.project_key,
                    thread_id=thread_id,
                    generation=generation,
                    runtime=None,
                    model=model,
                    provider=provider,
                    expected_previous=(team.sol_thread_id, team.sol_generation),
                    expected_generation=team.generation,
                    recover_uncertain=team.state == "uncertain",
                )
        except (
            TeamMemberMismatch,
            SolModelMismatch,
            StaleTeamMember,
            StaleTeamGeneration,
            TeamUncertain,
        ):
            return None

    @staticmethod
    def _refuse_fenced_sol_thread(
        connection: sqlite3.Connection, thread_id: str
    ) -> None:
        """Refuse (no write) when ``thread_id`` has a destructive close
        in flight under a decommission receipt (INFRA-331 Sol
        corrections 34d01be0/91985f59).

        This is the ONE fence idiom every writer that can make
        ``thread_id`` a live team's ``sol_thread_id`` must consult, in
        its own transaction, immediately before the write that would do
        so: :meth:`bind_sol`, :meth:`replace_sol`, and the Fable-
        rotation copy in :meth:`_rotate_fable_member` (which carries the
        prior generation's ``sol_thread_id`` forward into a NEW live
        row). A caller-supplied ``ExternalCloseInFlight`` is always
        mapped to :class:`TeamUncertain` -- the same admission-closed
        posture as any other ambiguous remote state -- never left to
        propagate as the decommission module's own exception type.
        """

        try:
            refuse_if_external_close_pending(
                connection,
                kind=SOL_TASK_EXTERNAL_CLOSE_KIND,
                ref=thread_id,
                what="Sol thread",
            )
        except ExternalCloseInFlight as error:
            raise TeamUncertain(str(error)) from error

    def _supersede(
        self,
        connection: sqlite3.Connection,
        team: ProjectTeam,
        stamp: str,
    ) -> None:
        cursor = connection.execute(
            "UPDATE project_teams SET state = 'superseded', updated_at = ? "
            "WHERE project_key = ? AND generation = ? AND state = ?",
            (stamp, team.project_key, team.generation, team.state),
        )
        if cursor.rowcount != 1:
            raise StaleTeamGeneration(
                f"project team {team.project_key!r} generation "
                f"{team.generation} changed underneath rotation"
            )

    # -- retirement -----------------------------------------------------

    def retire(
        self,
        project_key: str,
        *,
        expected_generation: int,
        merge_checkpoint_sha: str,
        cleanup_evidence: str,
    ) -> ProjectTeam:
        """Retire the live row, refusing with no write unless proof of
        the merge checkpoint and cleanup was supplied."""

        if not merge_checkpoint_sha.strip() or not cleanup_evidence.strip():
            raise RetirementEvidenceRequired(
                f"retiring project team {project_key!r} requires both a "
                "merge checkpoint sha and cleanup evidence"
            )
        team = self._require_live(project_key, expected_generation)
        stamp = self._now().isoformat()
        reason = (
            f"merge_checkpoint_sha={merge_checkpoint_sha} "
            f"cleanup_evidence={cleanup_evidence}"
        )
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE project_teams SET state = 'retired', reason = ?, "
                "retired_at = ?, updated_at = ? "
                "WHERE project_key = ? AND generation = ? AND state = ?",
                (
                    reason,
                    stamp,
                    stamp,
                    project_key,
                    expected_generation,
                    team.state,
                ),
            )
            if cursor.rowcount != 1:
                raise StaleTeamGeneration(
                    f"project team {project_key!r} generation "
                    f"{expected_generation} changed underneath retire"
                )
        return self._team_at(project_key, expected_generation)

    # -- the recoverable activation saga ------------------------------------

    async def activate(
        self,
        project_key: str,
        *,
        repo_path: str | Path,
        integration_branch: str,
        ensure_fable: Callable[[], tuple[str, str, str]],
        ensure_sol: Callable[[], Awaitable[tuple[str, int, str, str]]],
        can_admit: Callable[[], bool],
    ) -> ProjectTeam:
        """Reserve, then bind each member exactly once, resuming cleanly
        after a failure between the two binds.

        A brand-new team is refused outright when ``can_admit()`` is
        False; an already-live team (mid-saga, or already ready) is
        always resumed regardless of ``can_admit`` -- admission gates
        starting a new unit of work, never finishing one already
        underway. Each member is only ever created once: if it is
        already bound on the live row, the matching ``ensure_*``
        callable is never invoked again.

        A live team that is ``uncertain`` refuses immediately with
        :class:`TeamUncertain`, WITHOUT calling ``ensure_fable`` or
        ``ensure_sol`` -- an earlier ambiguous remote creation already
        left the pair uncertain and admission closed, so retrying here
        would risk exactly the duplicate remote thread/session creation
        that state exists to prevent. Only an explicit
        :meth:`resolve_uncertain` reopens the saga.
        """

        team = self.live_team(project_key)
        if team is not None and team.state == "uncertain":
            raise TeamUncertain(
                team.reason
                or f"project team {project_key!r} is uncertain and "
                "requires resolve_uncertain before activation may resume"
            )
        if team is None and not can_admit():
            raise TeamAdmissionRefused(
                f"admission refused for a new project team on {project_key!r}"
            )
        team = self.reserve(
            project_key,
            repo_path=repo_path,
            integration_branch=integration_branch,
        )
        if team.fable_cell_id is None:
            cell_id, session_id, profile_alias = ensure_fable()
            team = self.bind_fable(
                project_key,
                expected_generation=team.generation,
                cell_id=cell_id,
                session_id=session_id,
                profile_alias=profile_alias,
            )
        if team.sol_thread_id is None:
            try:
                thread_id, sol_generation, model, provider = await ensure_sol()
                team = self.bind_sol(
                    project_key,
                    expected_generation=team.generation,
                    thread_id=thread_id,
                    sol_generation=sol_generation,
                    model=model,
                    provider=provider,
                )
            except SolModelMismatch:
                self.mark_uncertain(
                    project_key,
                    expected_generation=team.generation,
                    reason="reviewer model/provider mismatch",
                )
                raise
            except Exception as error:
                if "Uncertain" in type(error).__name__:
                    self.mark_uncertain(
                        project_key,
                        expected_generation=team.generation,
                        reason=str(error) or type(error).__name__,
                    )
                raise
        ready = self.ready_team(project_key)
        if ready is None:
            raise TeamAdmissionRefused(
                f"project team {project_key!r} did not reach 'ready'"
            )
        return ready

    # -- internals --------------------------------------------------------

    def _require_live(self, project_key: str, expected_generation: int) -> ProjectTeam:
        team = self.live_team(project_key)
        if team is None or team.generation != expected_generation:
            raise StaleTeamGeneration(
                f"no live project team for {project_key!r} at generation "
                f"{expected_generation}"
            )
        return team

    @staticmethod
    def _refuse_if_uncertain(team: ProjectTeam) -> None:
        if team.state == "uncertain":
            raise TeamUncertain(
                team.reason
                or f"project team {team.project_key!r} generation "
                f"{team.generation} is uncertain and requires "
                "resolve_uncertain before it can be written to"
            )

    def _live_team_in(
        self, connection: sqlite3.Connection, project_key: str
    ) -> ProjectTeam | None:
        """:meth:`live_team`, read on the caller's own connection."""

        row = connection.execute(
            "SELECT * FROM project_teams WHERE project_key = ? "
            "AND state NOT IN ('superseded', 'retired') "
            "ORDER BY generation DESC LIMIT 1",
            (project_key,),
        ).fetchone()
        return None if row is None else self._record(row)

    def _team_in(
        self, connection: sqlite3.Connection, project_key: str, generation: int
    ) -> ProjectTeam:
        """:meth:`_team_at`, read on the caller's own connection -- so a
        row this transaction just wrote is visible to it whichever
        ``Database`` handle the connection belongs to."""

        row = connection.execute(
            "SELECT * FROM project_teams WHERE project_key = ? AND generation = ?",
            (project_key, generation),
        ).fetchone()
        if row is None:
            raise StaleTeamGeneration(
                f"no project team row for {project_key!r} generation {generation}"
            )
        return self._record(row)

    def _team_at(self, project_key: str, generation: int) -> ProjectTeam:
        row = self._database.execute(
            "SELECT * FROM project_teams WHERE project_key = ? AND generation = ?",
            (project_key, generation),
        ).fetchone()
        if row is None:
            raise StaleTeamGeneration(
                f"no project team row for {project_key!r} generation {generation}"
            )
        return self._record(row)

    def _verify_fable_cell(
        self,
        project_key: str,
        cell_id: str,
        *,
        session_id: str,
        profile_alias: str,
    ) -> None:
        """Refuse (no write) unless the FULL supplied Fable identity --
        project, lane, live state, session, and profile -- matches the
        owning ``project_cells`` row exactly. A caller-supplied
        ``session_id``/``profile_alias`` is never trusted merely
        because ``cell_id`` names a live development cell."""

        row = self._database.execute(
            "SELECT project_key, lane_role, state, session_id, profile_alias "
            "FROM project_cells WHERE cell_id = ?",
            (cell_id,),
        ).fetchone()
        if (
            row is None
            or str(row["project_key"]) != project_key
            or str(row["lane_role"]) != "development"
            or str(row["state"]) not in _LIVE_CELL_STATES
            or _opt_str(row["session_id"]) != session_id
            or _opt_str(row["profile_alias"]) != profile_alias
        ):
            raise TeamMemberMismatch(
                f"fable cell {cell_id!r} is not a live development cell "
                f"for project {project_key!r} with session {session_id!r} "
                f"and profile {profile_alias!r}"
            )

    def _verify_sol_channel(
        self,
        project_key: str,
        thread_id: str,
        sol_generation: int,
        *,
        model: str,
        provider: str,
        connection: sqlite3.Connection | None = None,
        establish_proof: bool = False,
    ) -> None:
        """Refuse (no write) unless the owning ``reviewer_channels`` row
        matches the FULL supplied Sol identity -- project, thread,
        generation, AND the persisted, previously-verified model/
        provider. A caller-supplied ``model``/``provider`` is never
        trusted merely because ``thread_id``/``generation`` name the
        live channel: a NULL or non-Sol persisted model/provider, or
        one that disagrees with what was supplied, both refuse.

        INFRA-393 design section (c) O4/(a) item 5: the CONSTANT this
        checks against is no longer always ``REVIEWER_REQUIRED_MODEL``/
        ``REVIEWER_REQUIRED_PROVIDER`` -- it is resolved from the
        project's currently BOUND merger runtime
        (``self._merger_binding(project_key)``), read through
        the SAME ``role_runtime_adapters`` policy
        :meth:`_verify_sol_identity` uses. For the Codex adapter (the
        only one ever bound before this slice) that policy still names
        exactly ``REVIEWER_REQUIRED_MODEL``/``REVIEWER_REQUIRED_PROVIDER``,
        so this stays
        byte-identical for every existing caller. For a runtime with NO
        model pin (e.g. the Claude merger), there is no fixed constant
        to check the persisted row against; instead, the persisted
        model/provider must equal both the SUPPLIED model/provider (as
        before) and the runtime's currently configured BINDING
        (``binding.model``/``binding.provider`` -- the operator's
        current configuration for this project's merger role), so an
        unpinned identity is still proven against something durable and
        current, never accepted merely because it was supplied.

        For such an unpinned (seat) runtime the row's verified stamp is
        not the whole proof: the merger role package bound to this exact
        ``(thread_id, generation)`` is (see
        :meth:`_reviewer_package_state`). ``connection`` runs every read
        on the caller's transaction; ``establish_proof`` (only
        :meth:`_replace_reviewer_in`, only with a ``connection``) lets an
        unpinned runtime's still-unstamped row through so the wired
        binder can bind the package and the stamp can be written from
        that binding -- a pinned runtime never establishes anything here
        and stays byte-for-byte as it was.
        """

        identity = self._reviewer_identity(project_key)
        reader: Any = self._database if connection is None else connection
        row = reader.execute(
            "SELECT project_key, thread_id, generation, model, provider, "
            "model_verified_at FROM reviewer_channels WHERE project_key = ?",
            (project_key,),
        ).fetchone()
        if (
            row is None
            or str(row["project_key"]) != project_key
            or str(row["thread_id"]) != thread_id
            or int(row["generation"]) != sol_generation
        ):
            raise TeamMemberMismatch(
                f"sol thread {thread_id!r} generation {sol_generation} is "
                f"not the live reviewer channel for project {project_key!r}"
            )
        persisted_model = _opt_str(row["model"])
        persisted_provider = _opt_str(row["provider"])
        required_model = identity.model
        required_provider = identity.provider
        verified = row["model_verified_at"] is not None
        if (
            not (verified or (establish_proof and not identity.pinned))
            or persisted_model is None
            or persisted_provider is None
            or persisted_model != required_model
            or (
                required_provider is not None
                and persisted_provider != required_provider
            )
            or persisted_model != model
            or persisted_provider != provider
        ):
            raise SolModelMismatch(
                f"reviewer channel for project {project_key!r} has "
                f"persisted model {persisted_model!r} on provider "
                f"{persisted_provider!r}, which is not the proven "
                f"{required_model!r} on {required_provider!r} matching the "
                f"supplied model {model!r} on provider {provider!r}"
            )
        if identity.pinned:
            return
        # INFRA-393: a seat runtime has no provider-side identity read.
        # Its proof is the merger role package bound to this exact
        # channel key -- checked here even when the row is already
        # stamped, since the stamp only ever recorded this same proof.
        if self._is_development_cell(reader, thread_id):
            raise ReviewerSeatCollision(
                f"reviewer seat {thread_id!r} is a development-lane cell: "
                "its implementer packages are bound at its worker "
                "generations under the same (seat_id, generation) key the "
                f"merger package for channel generation {sol_generation} "
                "needs"
            )
        state, bound_at = self._reviewer_package_state(
            reader, thread_id, sol_generation, runtime=identity.runtime, model=model
        )
        if (
            state == "missing"
            and establish_proof
            and connection is not None
            and self._package_binder is not None
        ):
            self._package_binder.bind_seat_in(
                connection, thread_id, sol_generation, project_key, "merger"
            )
            state, bound_at = self._reviewer_package_state(
                reader,
                thread_id,
                sol_generation,
                runtime=identity.runtime,
                model=model,
            )
        if state == "foreign_role":
            raise ReviewerSeatCollision(
                f"seat {thread_id!r} generation {sol_generation} already "
                "holds another role's package, so the reviewer's merger "
                "package cannot be bound to that key"
            )
        if state != "proven":
            raise ReviewerMemberUnproven(
                f"reviewer seat {thread_id!r} generation {sol_generation} for "
                f"project {project_key!r} has no intact merger package bound "
                f"for runtime {identity.runtime!r} model {model!r} ({state})"
            )
        if not verified:
            assert connection is not None and bound_at is not None
            connection.execute(
                "UPDATE reviewer_channels SET model_verified_at = ?, "
                "updated_at = ? WHERE project_key = ? AND thread_id = ? "
                "AND generation = ? AND model_verified_at IS NULL",
                (
                    bound_at,
                    self._now().isoformat(),
                    project_key,
                    thread_id,
                    sol_generation,
                ),
            )

    @staticmethod
    def _is_development_cell(reader: Any, thread_id: str) -> bool:
        """True when ``thread_id`` names a development-lane cell -- the
        one lane whose worker generations carry their own (implementer)
        packages (``cells.py`` binds a seat package for no other lane),
        so the only seat whose ``(seat_id, generation)`` package key a
        merger package can collide with, now or at a later worker
        generation."""

        lane = reader.execute(
            "SELECT lane_role FROM project_cells WHERE cell_id = ?",
            (thread_id,),
        ).fetchone()
        return lane is not None and str(lane["lane_role"]) == "development"

    def reviewer_seat_collision(self, thread_id: str, generation: int) -> str | None:
        """Read-only preflight for a caller about to make ``thread_id``
        a seat reviewer at channel ``generation``: the reason
        :meth:`replace_reviewer_member` would refuse it with
        :class:`ReviewerSeatCollision`, or ``None``. Lets ``reviewer-seat
        bind|rotate`` refuse before its channel compare-and-swap rather
        than after it."""

        if self._is_development_cell(self._database, thread_id):
            return "development_lane_seat"
        row = self._database.execute(
            "SELECT r.role AS package_role FROM seat_package_bindings AS p "
            "JOIN role_package_snapshots AS r ON r.content_hash = p.content_hash "
            "WHERE p.seat_id = ? AND p.generation = ?",
            (thread_id, generation),
        ).fetchone()
        if row is not None and str(row["package_role"]) != "merger":
            return "package_key_held_by_another_role"
        return None

    @staticmethod
    def _reviewer_package_state(
        reader: Any,
        thread_id: str,
        generation: int,
        *,
        runtime: str,
        model: str,
    ) -> tuple[str, str | None]:
        """The merger-package proof for one exact channel key, read from
        ``seat_package_bindings`` joined to its immutable snapshot.

        ``("proven", bound_at)`` only when the bound snapshot is role
        ``merger``, names this ``runtime`` and ``model``, and its stored
        JSON still hashes to its content hash. Otherwise ``"missing"``
        (no row), ``"foreign_role"`` (the key holds another role's
        package -- the ``(seat_id, generation)`` collision),
        ``"corrupt"`` or ``"identity_mismatch"``, each with ``None``.
        """

        row = reader.execute(
            "SELECT p.content_hash AS content_hash, p.bound_at AS bound_at, "
            "r.role AS package_role, r.canonical_json AS package_json "
            "FROM seat_package_bindings AS p "
            "JOIN role_package_snapshots AS r ON r.content_hash = p.content_hash "
            "WHERE p.seat_id = ? AND p.generation = ?",
            (thread_id, generation),
        ).fetchone()
        if row is None:
            return "missing", None
        if str(row["package_role"]) != "merger":
            return "foreign_role", None
        package_json = str(row["package_json"])
        digest = hashlib.sha256(package_json.encode("utf-8")).hexdigest()
        if digest != str(row["content_hash"]):
            return "corrupt", None
        try:
            package = json.loads(package_json)
        except ValueError:
            return "corrupt", None
        bound = package.get("binding") if isinstance(package, dict) else None
        if (
            not isinstance(bound, dict)
            or bound.get("runtime") != runtime
            or bound.get("model") != model
        ):
            return "identity_mismatch", None
        return "proven", str(row["bound_at"])

    def _reviewer_identity(self, project_key: str) -> _ReviewerIdentity:
        """Resolve what this project's reviewer member must be from its
        merger role's topology binding -- the one place the expected
        runtime/model/provider come from (INFRA-393)."""

        binding = self._merger_binding(project_key)
        runtime = str(binding.runtime)
        policy = resolve_role_runtime_adapter("merger", runtime).identity_policy
        if policy.required_model is not None:
            return _ReviewerIdentity(
                runtime=runtime,
                pinned=True,
                model=policy.required_model,
                provider=policy.required_provider,
            )
        # No model pin: the binding's OWN currently configured identity
        # is the only durable constant to check against -- a
        # caller-supplied value alone would prove nothing. A runtime
        # whose provider is its own login (claude-code: not
        # provider-selectable, no adapter pin) configures NO provider at
        # all, while ``SeatReviewerChannels`` persists its own identity
        # label for it. ``None`` therefore means "no configured provider
        # to compare against", never "the persisted provider must be
        # None".
        return _ReviewerIdentity(
            runtime=runtime,
            pinned=False,
            model=getattr(binding, "model", None),
            provider=getattr(binding, "provider", None) or policy.required_provider,
        )

    def _is_expected_reviewer_identity(
        self, project_key: str, model: str | None, provider: str | None
    ) -> bool:
        """True when an OBSERVED model/provider is the identity the
        project's merger role resolves to -- for Codex, exactly
        ``REVIEWER_REQUIRED_MODEL`` on ``REVIEWER_REQUIRED_PROVIDER``."""

        identity = self._reviewer_identity(project_key)
        return (
            model is not None
            and provider is not None
            and model == identity.model
            and (identity.provider is None or provider == identity.provider)
        )

    def _channel_is_proven(self, project_key: str) -> bool:
        """True only when the owning ``reviewer_channels`` row for
        ``project_key`` itself already carries the verified identity its
        merger role resolves to -- read directly from the row rather
        than trusted from any caller-supplied value. For Codex that is
        exactly the verified ``REVIEWER_REQUIRED_MODEL``/
        ``REVIEWER_REQUIRED_PROVIDER`` row it always
        was; a seat runtime additionally needs its merger package proof
        for the row's own ``(thread_id, generation)`` (INFRA-393)."""

        row = self._database.execute(
            "SELECT thread_id, generation, model, provider, model_verified_at "
            "FROM reviewer_channels WHERE project_key = ?",
            (project_key,),
        ).fetchone()
        if row is None or row["model_verified_at"] is None:
            return False
        model = _opt_str(row["model"])
        if not self._is_expected_reviewer_identity(
            project_key, model, _opt_str(row["provider"])
        ):
            return False
        identity = self._reviewer_identity(project_key)
        if identity.pinned:
            return True
        assert model is not None
        if self._is_development_cell(self._database, str(row["thread_id"])):
            return False
        state, _ = self._reviewer_package_state(
            self._database,
            str(row["thread_id"]),
            int(row["generation"]),
            runtime=identity.runtime,
            model=model,
        )
        return state == "proven"

    def _verify_sol_identity(self, project_key: str, model: str, provider: str) -> None:
        """Refuse unless ``model``/``provider`` satisfy the identity
        policy of the project's currently BOUND merger runtime.

        INFRA-393: reads the constraint from ``self._merger_binding
        (project_key).runtime``'s own adapter policy rather than always
        resolving ``"codex"`` directly -- every existing caller (no
        ``merger_binding`` wired) still resolves ``"codex"``
        (:class:`_LegacyMergerRuntimeBinding`), so this is byte-for-byte
        the prior behavior for them. When the resolved policy has no
        model pin at all (e.g. the Claude merger), ANY ``model``/
        ``provider`` satisfies this structural check -- the actual
        proof that they are durable and current is
        :meth:`_verify_sol_channel`'s job (persisted row equals supplied
        equals the binding's own configured identity).
        """

        binding = self._merger_binding(project_key)
        policy = resolve_role_runtime_adapter("merger", binding.runtime).identity_policy
        required_model = policy.required_model
        required_provider = policy.required_provider
        if required_model is None:
            return
        if model != required_model or provider != required_provider:
            raise SolModelMismatch(
                f"reviewer member must be model {required_model!r} on provider "
                f"{required_provider!r}, got model {model!r} on provider "
                f"{provider!r}"
            )

    @staticmethod
    def _record(row: sqlite3.Row) -> ProjectTeam:
        return ProjectTeam(
            project_key=str(row["project_key"]),
            generation=int(row["generation"]),
            state=str(row["state"]),
            repo_path=str(row["repo_path"]),
            integration_branch=str(row["integration_branch"]),
            fable_cell_id=_opt_str(row[_C.BUILDER_CELL_ID]),
            fable_session_id=_opt_str(row[_C.BUILDER_SESSION_ID]),
            fable_profile_alias=_opt_str(row[_C.BUILDER_PROFILE_ALIAS]),
            fable_generation=int(row[_C.BUILDER_GENERATION]),
            sol_thread_id=_opt_str(row[_C.REVIEWER_THREAD_ID]),
            sol_generation=(
                None
                if row[_C.REVIEWER_GENERATION] is None
                else int(row[_C.REVIEWER_GENERATION])
            ),
            sol_model=_opt_str(row[_C.REVIEWER_MODEL]),
            sol_provider=_opt_str(row[_C.REVIEWER_PROVIDER]),
            reason=_opt_str(row["reason"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            retired_at=_opt_str(row["retired_at"]),
        )


def _state_with_builder(team: ProjectTeam) -> str:
    """The state a builder bind leaves ``team`` in, in the minted spelling."""

    if team.sol_thread_id is not None:
        return READY
    return minted_team_state(BUILDER_BOUND)


def _state_with_reviewer(team: ProjectTeam) -> str:
    """The state a reviewer bind leaves ``team`` in, in the minted spelling."""

    if team.fable_cell_id is not None:
        return READY
    return minted_team_state(REVIEWER_BOUND)


def _opt_str(value: Any) -> str | None:
    return None if value is None else str(value)


__all__ = [
    "REVIEWER_REQUIRED_MODEL",
    "REVIEWER_REQUIRED_PROVIDER",
    "ProjectTeam",
    "ProjectTeamService",
    "RetirementEvidenceRequired",
    "ReviewerMemberUnproven",
    "ReviewerSeatCollision",
    "SolModelMismatch",
    "StaleTeamGeneration",
    "StaleTeamMember",
    "TeamAdmissionRefused",
    "TeamMemberMismatch",
    "TeamUncertain",
]
