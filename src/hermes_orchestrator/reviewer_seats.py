"""Registration of an operator-launched Claude reviewer session as a seat.

INFRA-393 ("interim unmanaged seat"): until managed launch through a
review lane exists (INFRA-396), a project's Claude Reviewer is an
ordinary Claude Code session the operator started by hand. Everything on
the seat path -- ``reviewer-seat bind|rotate``, the deliverer's seat
resolution, ``packet-fetch``, ``review-context``, the self-review gate in
``submit-review`` -- identifies that session through one durable fact:
the ACTIVE ``worker_bindings`` row of the reviewing cell. Nothing created
that row for a hand-launched session. :class:`ReviewerSeatRegistry` does,
and nothing else.

**Identity.** One interim seat per project, under the deterministic cell
id :func:`reviewer_seat_cell_id` (``reviewer-seat:<project_key>``). The
registration is the ``worker_bindings`` row ``(cell_id, generation,
session_id, profile_alias)`` written through the one existing owner of
that table (:class:`~hermes_orchestrator.work_claims.WorkerBindings`),
plus one ``reviewer_seat.registered`` event.

**Why no ``project_cells`` row.** A ``project_cells`` row is what the
managed lead lifecycle keys on: ``one_active_cell_per_project_lane``
admits one live cell per lane, ``execution_occupancy.active_workers``
counts every live cell's session toward the project's worker capacity,
``lead_intake.next_offer`` offers the PROJECT's pending corrections and
assignments to whichever live cell a session owns, the response watchdog,
lead rotation, resource accounting and queue completion all read it. A
hand-launched reviewer must be invisible to every one of them, and it is:
they never see a seat that has no cell row. The seat path itself reads
only ``worker_bindings`` (by ``cell_id``/``session_id``) and needs
nothing more. ``seat_package_bindings`` is not touched here either -- the
reviewer's merger package is bound by ``reviewer-seat bind|rotate`` at the
reviewer CHANNEL key.

**Account separation.** A project's Reviewer must not run on that
project's Builder account. Accounts are compared by profile alias NAME
only (``config/profiles.yaml`` guarantees one config directory per
alias); no credential or config-directory content is ever read.
:func:`builder_profile_aliases` is shared with ``reviewer-seat
bind|rotate`` so a seat bound without ``register`` is held to the same
rule.

**The review gate** (Reviewer correction 7aab5ce7, packet 1 of
INFRA-398). A Reviewer seat exists to review, and the Ponytail review
gate is what stops it committing an unreviewed worktree -- so a seat
bound to a profile whose ``settings.json`` does not register that gate
is not a Reviewer, it is an ungated Claude with the Reviewer's channel.
:func:`refuse_missing_review_gate` refuses exactly that, with zero
writes, before the first write of either entry point that binds a seat
(``reviewer-seat register`` and the managed review lane). It is the ONE
filesystem read in this module: the profile's ``settings.json`` hook
commands, through ``hook_install.review_gate_diagnostics`` -- the same
check ``hooks-verify`` prints, never a second one -- and never a
credential, an account or anything else in that directory. The alias is
resolved to its config directory through ``config/profiles.yaml``, the
one alias -> directory map there is; with no such map (no file, or an
alias outside it, which ``profile_unknown`` already refuses whenever the
file exists at all) there is no settings.json to read and nothing is
proven.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hermes_orchestrator.account_switch import open_switch_for_cell_in
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.project_team_names import LIVE_TEAM_STATES, TeamColumns
from hermes_orchestrator.work_claims import WorkerBindings

#: The cell-id namespace of interim reviewer seats. No ``project_cells``
#: row ever carries such an id (managed cell ids are minted by
#: ``cells.py``), so the two key spaces cannot meet.
REVIEWER_SEAT_CELL_PREFIX = "reviewer-seat:"

SEAT_REGISTERED_EVENT = "reviewer_seat.registered"

_LIVE_CELL_STATES = ("starting", "active", "handoff_required", "paused")
_ALIAS_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]*$")


def reviewer_seat_cell_id(project_key: str) -> str:
    """The one interim reviewer seat's cell id for ``project_key``."""

    return f"{REVIEWER_SEAT_CELL_PREFIX}{project_key}"


class ReviewerSeatRefused(RuntimeError):
    """A registration (or a bind/rotate preflight) was refused with zero
    writes. ``reason`` is the typed code; ``detail`` is for the operator
    and never carries more than ids, generations and alias names."""

    def __init__(self, reason: str, detail: str | None = None) -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(reason if detail is None else f"{reason}: {detail}")


@dataclass(frozen=True, slots=True)
class RegisteredSeat:
    project_key: str
    cell_id: str
    generation: int
    session_id: str
    profile_alias: str
    #: ``False`` for a replay: the identical registration already existed
    #: and nothing was written.
    created: bool
    #: Pending Merger coordinator actions this registration cured
    #: (:func:`cure_seat_coordinator_actions_in`); normally empty.
    resolved_decisions: tuple[str, ...] = ()


def _placeholders(values: Iterable[str]) -> str:
    return ",".join("?" for _ in values)


def builder_profile_aliases(executor: Any, project_key: str) -> frozenset[str]:
    """Every profile alias NAME this project's Builder (development lane)
    currently runs on or holds: its live cell, that cell's active worker
    binding, the live pair's Builder member, and the development-lane
    profile lease. A pure read."""

    aliases: set[str] = set()
    cells = executor.execute(
        "SELECT cell_id, profile_alias FROM project_cells "
        "WHERE project_key = ? AND lane_role = 'development' "
        f"AND state IN ({_placeholders(_LIVE_CELL_STATES)})",
        (project_key, *_LIVE_CELL_STATES),
    ).fetchall()
    for cell in cells:
        if cell["profile_alias"] is not None:
            aliases.add(str(cell["profile_alias"]))
        worker = executor.execute(
            "SELECT profile_alias FROM worker_bindings "
            "WHERE cell_id = ? AND state = 'active'",
            (str(cell["cell_id"]),),
        ).fetchone()
        if worker is not None:
            aliases.add(str(worker["profile_alias"]))
    team = executor.execute(
        f"SELECT {TeamColumns.BUILDER_PROFILE_ALIAS} AS alias FROM project_teams "
        "WHERE project_key = ? "
        f"AND state IN ({_placeholders(LIVE_TEAM_STATES)})",
        (project_key, *LIVE_TEAM_STATES),
    ).fetchone()
    if team is not None and team["alias"] is not None:
        aliases.add(str(team["alias"]))
    for lease in executor.execute(
        "SELECT profile_alias FROM profile_leases "
        "WHERE project_key = ? AND lane_role = 'development'",
        (project_key,),
    ).fetchall():
        aliases.add(str(lease["profile_alias"]))
    return frozenset(aliases)


def builder_session_ids(executor: Any, project_key: str) -> frozenset[str]:
    """Every session id that is this project's Builder right now. A pure
    read, by the same three sources as :func:`builder_profile_aliases`."""

    sessions: set[str] = set()
    cells = executor.execute(
        "SELECT cell_id, session_id FROM project_cells "
        "WHERE project_key = ? AND lane_role = 'development' "
        f"AND state IN ({_placeholders(_LIVE_CELL_STATES)})",
        (project_key, *_LIVE_CELL_STATES),
    ).fetchall()
    for cell in cells:
        if cell["session_id"] is not None:
            sessions.add(str(cell["session_id"]))
        worker = executor.execute(
            "SELECT session_id FROM worker_bindings "
            "WHERE cell_id = ? AND state = 'active'",
            (str(cell["cell_id"]),),
        ).fetchone()
        if worker is not None:
            sessions.add(str(worker["session_id"]))
    team = executor.execute(
        f"SELECT {TeamColumns.BUILDER_SESSION_ID} AS session_id "
        "FROM project_teams WHERE project_key = ? "
        f"AND state IN ({_placeholders(LIVE_TEAM_STATES)})",
        (project_key, *LIVE_TEAM_STATES),
    ).fetchone()
    if team is not None and team["session_id"] is not None:
        sessions.add(str(team["session_id"]))
    return frozenset(sessions)


def refuse_builder_account(
    executor: Any, project_key: str, profile_alias: str | None
) -> None:
    """Raise ``builder_profile_shared`` when ``profile_alias`` is an alias
    this project's Builder runs on. Reads only; alias NAMES only."""

    if profile_alias is None:
        return
    if profile_alias in builder_profile_aliases(executor, project_key):
        raise ReviewerSeatRefused(
            "builder_profile_shared",
            f"profile {profile_alias!r} is the Builder account of project "
            f"{project_key!r}; its Reviewer must run on a different account",
        )


#: The exact command that installs the review gate into a profile the
#: harness knows, named by every refusal below so a refused bind always
#: carries its own clearing step. Run from a Builder or operator shell:
#: a review seat whose runtime rolled back has every Bash call of its
#: own exit 2, this one included.
REVIEW_GATE_INSTALL_COMMAND = "hermes-orchestrator hooks-install"


def review_gate_listing_repair(profile_alias: str) -> str:
    """The ONE repair for an alias ``config/profiles.yaml`` does not map.

    Composed here, and spelled nowhere else: ``hooks-install``'s
    ungated-seat finding (``cli._review_seat_gate_findings``) and the
    ``profile_unknown`` refusal an unlisted Reviewer actually hits
    (critique F8) are the same repair reported from two sides, so they
    can never drift into two different instructions.
    """

    return (
        f"Add `- alias: {profile_alias}` with its config_dir to "
        f"config/profiles.yaml, re-run {REVIEW_GATE_INSTALL_COMMAND}, check "
        f"it with `hermes-orchestrator hooks-verify --profile "
        f"{profile_alias}`, then relaunch that Reviewer"
    )


def refuse_missing_review_gate(
    config_dir: Path | None, profile_alias: str
) -> None:
    """Raise ``review_gate_missing`` when the profile a review seat is
    about to be bound to does not register the Ponytail review gate.

    Reads ``<config_dir>/settings.json`` through the one existing
    checker (``hook_install.review_gate_diagnostics``, exactly what
    ``hooks-verify --profile ALIAS`` prints) and nothing else in that
    directory. A pure read: it writes nothing, here or anywhere.

    ``config_dir is None`` means no directory is known for this alias --
    there is no ``config/profiles.yaml`` in this repo root, or the alias
    is outside it, which ``profile_unknown`` already refuses whenever
    that file exists at all. There is then no settings file to read, so
    nothing is proven and nothing is refused: inventing a second
    unclearable refusal for a repo that configures no profiles at all
    would gate nothing and block every test-shaped caller.
    """

    if config_dir is None:
        return
    settings_path = config_dir / "settings.json"
    from hermes_orchestrator.hook_install import review_gate_diagnostics

    diagnostics = review_gate_diagnostics(settings_path)
    if not diagnostics:
        return
    raise ReviewerSeatRefused(
        "review_gate_missing",
        f"profile {profile_alias!r} does not register the Ponytail review "
        f"gate in {settings_path} ({diagnostics[0]}); a Reviewer seat is "
        f"never bound ungated. Run `{REVIEW_GATE_INSTALL_COMMAND}` from a "
        f"Builder or operator shell, check it with `hermes-orchestrator "
        f"hooks-verify --profile {profile_alias}`, relaunch the seat, then "
        f"register it again",
    )


@dataclass(frozen=True, slots=True)
class ReviewSeatProfile:
    """One durable record that a profile ALIAS holds (or is leased for) a
    review seat right now, with the row that says so."""

    profile_alias: str
    #: The durable source, for an operator-facing report: the reviewer
    #: seat cell id, or the review-lane lease's project key.
    source: str


def review_seat_profile_aliases(executor: Any) -> tuple[ReviewSeatProfile, ...]:
    """Every profile alias a review seat is durably bound to, or leased
    for, right now -- the ACTIVE ``worker_bindings`` row of every
    reviewer-seat cell plus every ``review``-lane ``profile_leases`` row.
    A pure read, in deterministic order.

    Reviewer correction 7aab5ce7 (packet 1): this is the answer to
    "which profiles can actually hold a Reviewer seat", which
    ``config/profiles.yaml`` alone does NOT answer -- the live
    ``agent-orchestration`` Reviewer runs on an alias that file never
    listed, so ``hooks-install``, which iterates that file, installed
    the gate into four profiles and left the one Reviewer ungated.
    ``hooks-install`` reads this and reports every alias it could not
    cover; the seat-bind refusal above is what makes the report
    unnecessary to catch the next one.

    Aliases only, never a config directory or a session: no table
    records a hand-launched seat's config directory, and inventing one
    is what this deliberately does not do.
    """

    seats: dict[str, str] = {}
    for row in executor.execute(
        "SELECT cell_id, profile_alias FROM worker_bindings "
        "WHERE state = 'active' AND cell_id LIKE ? ORDER BY cell_id",
        (f"{REVIEWER_SEAT_CELL_PREFIX}%",),
    ).fetchall():
        seats.setdefault(str(row["profile_alias"]), str(row["cell_id"]))
    for row in executor.execute(
        "SELECT project_key, profile_alias FROM profile_leases "
        "WHERE lane_role = 'review' ORDER BY project_key",
    ).fetchall():
        seats.setdefault(
            str(row["profile_alias"]),
            f"review lane of project {row['project_key']}",
        )
    return tuple(
        ReviewSeatProfile(profile_alias=alias, source=source)
        for alias, source in sorted(seats.items())
    )


def cure_seat_coordinator_actions_in(
    connection: sqlite3.Connection,
    events: EventStore,
    database: Database,
    project_key: str,
    *,
    cured_by: str,
) -> list[str]:
    """After a seat operation's own writes, on its open transaction:
    when the project's reviewer channel is now ``ready`` and names
    exactly the ACTIVE worker binding of its cell -- the one condition
    under which no delivery can refuse ``seat_unbound`` or
    ``seat_generation_stale`` -- resolve the pending Merger coordinator
    actions filed for those two blockers
    (:func:`~hermes_orchestrator.coordinator_actions.
    resolve_cured_merger_actions_in`, which is the operation contract).
    Returns the resolved decision ids; when the condition does not hold,
    or nothing is pending, it writes nothing.

    ``register`` alone usually leaves the channel on its previous
    binding, so this finds nothing to cure until ``bind``/``rotate``
    runs; it is called from all three so whichever command actually
    completes the seat also releases the wake.
    """

    from hermes_orchestrator.coordinator_actions import (
        SEAT_CURED_BLOCKER_CODES,
        resolve_cured_merger_actions_in,
    )
    from hermes_orchestrator.operator_decisions import OperatorDecisions
    from hermes_orchestrator.reviewer_channel_store import seat_matches_channel

    channel = connection.execute(
        "SELECT thread_id, generation, state FROM reviewer_channels "
        "WHERE project_key = ?",
        (project_key,),
    ).fetchone()
    if channel is None or str(channel["state"]) != "ready":
        return []
    active = connection.execute(
        "SELECT generation, session_id FROM worker_bindings "
        "WHERE cell_id = ? AND state = 'active'",
        (str(channel["thread_id"]),),
    ).fetchone()
    if active is None or not seat_matches_channel(
        connection,
        project_key,
        thread_id=str(channel["thread_id"]),
        channel_generation=int(channel["generation"]),
        cell_id=str(channel["thread_id"]),
        worker_generation=int(active["generation"]),
        session_id=str(active["session_id"]),
    ):
        return []
    return resolve_cured_merger_actions_in(
        connection,
        decisions=OperatorDecisions(database),
        events=events,
        project_key=project_key,
        blocker_codes=SEAT_CURED_BLOCKER_CODES,
        cured_by=cured_by,
    )


class ReviewerSeatRegistry:
    """``reviewer-seat register``: make a hand-launched Claude session the
    project's interim reviewer seat.

    **Entry point.** ``cli._reviewer_seat_register``.

    **State change, ONE transaction.** No active binding on the seat
    cell: one ``worker_bindings`` row at the cell's next generation (1
    the first time) plus ``worker_binding.bound`` and
    ``reviewer_seat.registered``. A different session already active and
    ``expected_generation`` naming exactly that active generation: the
    active row is retired and the next generation bound, as
    ``WorkerBindings.swap_in``'s one compare-and-swap (the reviewer
    session was restarted; ``reviewer-seat rotate`` then moves the
    channel onto it). Nothing else is written -- no cell, lease, surface,
    channel registration, package, claim or team row.

    **Identity checks, all inside the transaction before the first
    write.** The alias is well-formed and, when a profile registry is
    known, configured; the session is not the project's Builder
    (``builder_session``); the session is not any live managed cell's or
    any other cell's active session (``session_managed_elsewhere``); the
    alias is not the project's Builder account
    (``builder_profile_shared``); and the alias's own ``settings.json``
    registers the Ponytail review gate (``review_gate_missing``, see
    :func:`refuse_missing_review_gate`) -- the last check a replay
    passes through too, so an ungated seat is never re-confirmed.

    **Coordinator actions.** Before the commit,
    :func:`cure_seat_coordinator_actions_in` resolves the project's
    pending ``seat_unbound``/``seat_generation_stale`` Merger actions
    when (and only when) the ready channel now names this active seat.

    **Replay.** The identical ``(session, alias)`` already active on the
    seat cell returns it with zero writes. **Competing mutation.** Two
    connections serialize on the write lock; the second sees the first's
    row and is a replay or ``seat_occupied``. **Refusal.**
    :class:`ReviewerSeatRefused`, zero writes.
    """

    def __init__(
        self,
        database: Database,
        events: EventStore,
        *,
        known_profiles: Iterable[str] | None = None,
        profile_config_dirs: Mapping[str, Path] | None = None,
        now: Callable[[], datetime] | None = None,
        ids: Callable[[], str] | None = None,
    ) -> None:
        self._database = database
        self._events = events
        self._known_profiles = (
            None if known_profiles is None else frozenset(known_profiles)
        )
        # Reviewer correction 7aab5ce7 (packet 1): the alias -> launch
        # config directory map (``config/profiles.yaml``, the one place
        # that mapping exists), so the registration can read the
        # profile's own settings.json and refuse an ungated seat. Empty
        # -- a repo root that configures no profiles -- proves nothing
        # and refuses nothing, exactly like ``known_profiles``.
        self._config_dirs = dict(profile_config_dirs or {})
        self._bindings = WorkerBindings(database, events=events, ids=ids, now=now)
        self._now = now or (lambda: datetime.now(UTC))

    def profile_config_dir(self, profile_alias: str) -> Path | None:
        """The launch config directory this registry knows for
        ``profile_alias``, or ``None`` when none is configured.

        The one accessor the managed review lane needs to pre-prove the
        review gate BEFORE it launches, exactly as it pre-proves the
        Builder-account separation with ``refuse_builder_account`` -- so
        the gate is resolved from the same map the registration itself
        will use, never from a second source that could disagree.
        """

        return self._config_dirs.get(profile_alias)

    def register(
        self,
        project_key: str,
        *,
        session_id: str,
        profile_alias: str,
        expected_generation: int | None = None,
    ) -> RegisteredSeat:
        """One registration, in its OWN transaction -- what
        ``reviewer-seat register`` commits.

        INFRA-396 (critique C-2): the body moved verbatim to
        :meth:`register_in` so the managed review lane can commit the
        registration, the channel rotation, the pair member and its
        event in ONE transaction. This wrapper is byte-identical in
        behaviour for every existing caller.
        """

        with self._database.transaction() as connection:
            return self.register_in(
                connection,
                project_key,
                session_id=session_id,
                profile_alias=profile_alias,
                expected_generation=expected_generation,
            )

    def register_in(
        self,
        connection: sqlite3.Connection,
        project_key: str,
        *,
        session_id: str,
        profile_alias: str,
        expected_generation: int | None = None,
    ) -> RegisteredSeat:
        """:meth:`register`, on a caller's open transaction.

        Every identity check still runs before the first write, and
        every write still lands on ``connection`` -- so a caller that
        already holds the write lock commits the registration
        together with whatever else it is installing, or not at all.
        """

        if not session_id or not session_id.strip():
            raise ReviewerSeatRefused("session_invalid", "session id is empty")
        if not _ALIAS_PATTERN.fullmatch(profile_alias):
            raise ReviewerSeatRefused(
                "profile_invalid", "profile alias must be opaque lowercase text"
            )
        if self._known_profiles and profile_alias not in self._known_profiles:
            # This is the refusal the live ungated Reviewer actually
            # hits -- an alias outside config/profiles.yaml is refused
            # here, long before ``review_gate_missing`` -- so it carries
            # that repair itself (critique F8), in the one spelling
            # ``hooks-install``'s own finding uses.
            raise ReviewerSeatRefused(
                "profile_unknown",
                f"profile {profile_alias!r} is not configured in "
                f"profiles.yaml, so the harness has no config_dir to install "
                f"or verify the Ponytail review gate in. "
                f"{review_gate_listing_repair(profile_alias)}, then register "
                f"it again",
            )
        cell_id = reviewer_seat_cell_id(project_key)
        self._refuse_foreign_session(connection, project_key, cell_id, session_id)
        refuse_builder_account(connection, project_key, profile_alias)
        # Reviewer correction 7aab5ce7 (packet 1): still before the first
        # write, and on the identical replay path -- a seat already
        # registered on an ungated profile is refused too, so an
        # ungated Reviewer can never be re-confirmed as one.
        refuse_missing_review_gate(
            self._config_dirs.get(profile_alias), profile_alias
        )
        active = connection.execute(
            "SELECT generation, session_id, profile_alias FROM worker_bindings "
            "WHERE cell_id = ? AND state = 'active'",
            (cell_id,),
        ).fetchone()
        if active is not None and str(active["session_id"]) == session_id:
            if str(active["profile_alias"]) != profile_alias:
                raise ReviewerSeatRefused(
                    "seat_profile_conflict",
                    f"session {session_id!r} is registered on profile "
                    f"{active['profile_alias']!r}, not {profile_alias!r}",
                )
            return RegisteredSeat(
                project_key=project_key,
                cell_id=cell_id,
                generation=int(active["generation"]),
                session_id=session_id,
                profile_alias=profile_alias,
                created=False,
                resolved_decisions=tuple(
                    cure_seat_coordinator_actions_in(
                        connection,
                        self._events,
                        self._database,
                        project_key,
                        cured_by="reviewer-seat register",
                    )
                ),
            )
        # INFRA-537: an unfinished account switch froze this seat's exact
        # worker binding. A new binding would make every later phase of
        # that switch (resume and abandon alike) refuse identity_mismatch
        # forever, so the switch must close first. Zero writes.
        open_switch = open_switch_for_cell_in(connection, cell_id)
        if open_switch is not None:
            raise ReviewerSeatRefused(
                "account_switch_in_progress",
                f"seat {cell_id!r} has an unfinished account switch "
                f"{open_switch}; finish it with `account-switch resume "
                f"--switch-id {open_switch}` or close it with `account-switch "
                f"abandon --switch-id {open_switch} --by <who> --reason <why>`, "
                "then register again -- nothing was written",
            )
        if active is None:
            if expected_generation is not None:
                raise ReviewerSeatRefused(
                    "seat_generation_stale",
                    f"seat {cell_id!r} has no active registration to replace",
                )
            binding = self._bindings.bind_in(
                connection,
                cell_id=cell_id,
                session_id=session_id,
                profile_alias=profile_alias,
            )
            replaced: int | None = None
        else:
            if expected_generation is None:
                raise ReviewerSeatRefused(
                    "seat_occupied",
                    f"seat {cell_id!r} is registered to session "
                    f"{active['session_id']!r} at generation "
                    f"{active['generation']}; pass --expected-generation "
                    f"{active['generation']} to replace it",
                )
            if int(active["generation"]) != expected_generation:
                raise ReviewerSeatRefused(
                    "seat_generation_stale",
                    f"seat {cell_id!r} is at generation "
                    f"{active['generation']}, not {expected_generation}",
                )
            replaced = int(active["generation"])
            binding = self._bindings.swap_in(
                connection,
                cell_id=cell_id,
                expected_session_id=str(active["session_id"]),
                session_id=session_id,
                profile_alias=profile_alias,
                reason="reviewer_seat_reregistered",
            )
        self._events.append(
            connection,
            EventInput(
                event_type=SEAT_REGISTERED_EVENT,
                aggregate_type="reviewer_seat",
                aggregate_id=f"reviewer_seat:{project_key}",
                correlation_id=project_key,
                actor="reviewer_seats",
                payload={
                    "project_key": project_key,
                    "cell_id": cell_id,
                    "generation": binding.generation,
                    "session_id": session_id,
                    "profile_alias": profile_alias,
                    "replaced_generation": replaced,
                },
            ),
        )
        resolved = cure_seat_coordinator_actions_in(
            connection,
            self._events,
            self._database,
            project_key,
            cured_by="reviewer-seat register",
        )
        return RegisteredSeat(
        project_key=project_key,
        cell_id=cell_id,
        generation=binding.generation,
        session_id=session_id,
        profile_alias=profile_alias,
        created=True,
        resolved_decisions=tuple(resolved),
        )

    @staticmethod
    def _refuse_foreign_session(
        connection: sqlite3.Connection,
        project_key: str,
        cell_id: str,
        session_id: str,
    ) -> None:
        if session_id in builder_session_ids(connection, project_key):
            raise ReviewerSeatRefused(
                "builder_session",
                f"session {session_id!r} is the Builder of project "
                f"{project_key!r}; a project's Reviewer is never its Builder",
            )
        managed = connection.execute(
            "SELECT cell_id FROM project_cells WHERE session_id = ? "
            f"AND state IN ({_placeholders(_LIVE_CELL_STATES)}) LIMIT 1",
            (session_id, *_LIVE_CELL_STATES),
        ).fetchone()
        if managed is None:
            managed = connection.execute(
                "SELECT cell_id FROM worker_bindings WHERE session_id = ? "
                "AND state = 'active' AND cell_id != ? LIMIT 1",
                (session_id, cell_id),
            ).fetchone()
        if managed is not None:
            raise ReviewerSeatRefused(
                "session_managed_elsewhere",
                f"session {session_id!r} is already the active session of "
                f"cell {managed['cell_id']!r}",
            )
