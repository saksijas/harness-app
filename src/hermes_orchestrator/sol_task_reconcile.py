"""``reconcile-sol-task``/``retire-sol-task`` -- the one supported owner-
scoped correction for the INFRA-303 incident (operator correction
"duplicate role replacement"), reworked under Sol correction 32d4c11f
for durable crash-replay AND concurrency-safe operation.

Incident shape (2026-09-10 20:01 UTC, both managed projects): a clean
database reset dropped every ``reviewer_channels`` row while the
authoritative, still-readable ``Reviewer: <project>`` Codex threads
stayed live and unreferenced by the reset database. Startup recovery
(``CodexMerger._adopt_or_create``) then minted a fresh ``Merger:
<project>`` thread for each project -- a brand-new, history-free
duplicate -- and bound it as the project's live ``project_teams``
generation, while the authoritative task with every wake, review,
candidate, and correction on it sat unreferenced.

Reviewer and Merger name ONE Sol role: there must be exactly one visible
task per project. Recovering that invariant requires an explicit,
supported, owner-scoped transition -- never a raw database edit and
never direct provider/UI manipulation -- that:

* discovers the authoritative prior task through the same App Server
  RPCs ``CodexMerger`` already uses for startup adoption;
* replaces the live channel's thread identity in place through the
  existing compare-and-swap ``begin_replacement``/``complete_replacement``
  pair (never a raw UPDATE), preserving claims, leases, assignments, and
  every generation counter;
* updates the live ``project_teams`` row through
  ``ProjectTeamService.replace_sol`` (never touching ``project_cells`` or
  the Fable member); and
* retires -- archives, never deletes -- ONLY the now-unreferenced
  duplicate the reset created, refusing outright if it turns out to
  still own any wake, candidate, review, correction, or active team
  generation.

:class:`SolTaskReconcile` composes the first three; :class:`
RetireDuplicateSolTask` is the fourth, also usable directly against any
discovered duplicate. Every precondition below is proven BEFORE any
effect (fail closed, zero writes on refusal beyond the one journaled
refusal event); every attempt -- refusal or success -- journals exactly
one event.

Sol correction 32d4c11f hardens both transitions:

* :class:`SolTaskReconcile` durably claims its chosen target -- one
  ``sol_task_reconciliations`` row, phase-tracked (``claimed`` ->
  ``replaced`` -> ``configured`` -> ``team_rebound`` -> ``completed``)
  -- BEFORE ``begin_replacement`` ever runs, and a crash at ANY
  post-commit boundary resumes toward that exact recorded target on
  retry, never re-discovering or re-picking one (C09).
* Current-task authority is assessed across EVERY generation of the
  channel's own thread, never only the current one (C15), and a
  channel already showing a completed adoption is recognized as
  idempotently authoritative without discovery, and discovery for
  adoption excludes any thread id this project has ever recorded a
  ``sol_task_retirements`` row for (C10).
* :class:`RetireDuplicateSolTask` takes a mutation fence against a live
  reconciliation for the same project, and re-proves current-identity,
  team-binding, and every historical reference in the SAME transaction
  that records retirement INTENT -- immediately before the one external
  archive effect is ever dispatched (C13), and separates that intent
  from the archive's completion and from the audit row/event's own
  finalization, so a crash between any of the three replays to exactly
  one archive and exactly one receipt/event, never two (C16).

Sol correction 0bbc3600 reworks two further corrections:

* :meth:`SolTaskReconcile._drive` resuming from ``replaced`` never
  strands itself behind a ready-only configuration guard: when the
  channel is found ``uncertain`` at the exact recorded target, it calls
  ``CodexMerger.configure_adopted_thread`` with ``recover_uncertain=
  True`` to re-prove -- rather than re-discover -- that target, and a
  transient configuration failure journals ``sol_task_reconcile.
  retry_pending`` and leaves the operation at its recorded phase for a
  later retry, never re-discovering, reversing a replacement, or
  inflating a generation (C04).
* Retirement intent and reconciliation claim/adoption now exclude each
  other atomically for the affected target: the retirement intent
  transaction refuses (``reconcile_in_progress``) when an open
  ``sol_task_reconciliations`` row for the project names the thread
  being retired as its ``target_thread_id`` or (while not yet
  ``completed``) its ``current_thread_id`` -- except the owning
  operation's own retirement of its former duplicate -- and the
  reconciliation claim, and the resumed drive immediately before
  ``begin_replacement``, both refuse (``target_reserved_for_
  retirement``) when the module-level :func:`retirement_reserved`
  helper finds an unfinalized ``sol_task_retirements`` row naming the
  target (C06).
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any

from hermes_orchestrator.codex_merger import (
    CodexMerger,
    ReviewerChannel,
    ThreadReferences,
)
from hermes_orchestrator.codex_rpc import CodexRequestFailed
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import (
    REVIEWER_TASK_AGGREGATE,
    REVIEWER_TASK_RECONCILE_AGGREGATE,
    REVIEWER_TASK_RECONCILE_COMPLETED_EVENT,
    REVIEWER_TASK_RECONCILE_REFUSED_EVENT,
    REVIEWER_TASK_RECONCILE_RETRY_PENDING_EVENT,
    REVIEWER_TASK_RETIRE_REFUSED_EVENT,
    REVIEWER_TASK_RETIRED_EVENT,
    EventInput,
    EventStore,
    minted_reviewer_task_aggregate,
    minted_reviewer_task_event,
)
from hermes_orchestrator.project_team_names import TeamColumns
from hermes_orchestrator.project_teams import ProjectTeamService

#: The reason ``begin_replacement``/``complete_replacement`` are always
#: invoked under for this transition, and the reason every
#: ``sol_task_reconciliations`` row is recorded under -- also the marker
#: :meth:`SolTaskReconcile.run` reads back off the channel itself
#: (``replacement_reason`` + a non-NULL ``prior_thread_id``) to recognize
#: a channel showing a COMPLETED prior adoption (C10 idempotency).
ADOPT_PRIOR_SOL_TASK_REASON = "adopt_prior_sol_task"

#: The reason recorded on every successful :class:`RetireDuplicateSolTask`
#: retirement -- the one case this transition ever archives a task for.
DUPLICATE_UNREFERENCED_REASON = "bootstrap_duplicate_unreferenced"

#: The ordered phases a :class:`SolTaskReconcile` operation row moves
#: through. ``completed``/``refused`` are the only terminal ones -- the
#: partial unique index on ``sol_task_reconciliations`` only ever allows
#: at most one row outside those two per project.
RECONCILE_OPERATION_PHASES = (
    "claimed",
    "replaced",
    "configured",
    "team_rebound",
    "completed",
    "refused",
)

#: The closed set of reasons either transition's refusal can carry -- one
#: exact failed precondition, never a free-text classification.
SOL_TASK_REFUSAL_REASONS = (
    # SolTaskReconcile
    "channel_not_ready",
    "team_missing",
    "team_uncertain",
    "prior_task_ambiguous",
    # RetireDuplicateSolTask
    "task_is_current",
    "task_bound_to_team",
    "task_not_sol_role",
    "task_unreadable",
    "task_referenced",
    # Shared mutation fence (C13)
    "reconcile_in_progress",
    # Reciprocal exclusion (Sol correction 0bbc3600, C06)
    "target_reserved_for_retirement",
)


class SolTaskReconcileRefused(RuntimeError):
    """One ordered precondition failed; no effect was produced beyond
    the one journaled refusal event this attempt records.

    ``reason`` is one of :data:`SOL_TASK_REFUSAL_REASONS`, shared by
    both :class:`SolTaskReconcile` and :class:`RetireDuplicateSolTask`.
    """

    def __init__(self, reason: str, detail: str) -> None:
        if reason not in SOL_TASK_REFUSAL_REASONS:
            raise ValueError(f"unknown sol-task refusal reason {reason!r}")
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


class _RetireFenceFailed(Exception):
    """Internal-only: raised INSIDE the retirement mutation-fence
    transaction (C13) to unwind it via rollback before the ordinary
    ``_refuse`` (which itself needs its own fresh transaction) runs."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


class _ReconcileFenceFailed(Exception):
    """Internal-only: raised INSIDE :meth:`SolTaskReconcile._claim_operation`'s
    claim transaction (Sol correction 0bbc3600, C06) to unwind it via
    rollback before the ordinary ``_refuse`` (which itself needs its own
    fresh transaction) runs."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True, slots=True)
class SolTaskReconcileReport:
    """What one :meth:`SolTaskReconcile.run` attempt proved and did."""

    project_key: str
    outcome: str  # already_authoritative | adopted | nothing_to_adopt
    current_thread_id: str
    current_generation: int
    other_candidates: tuple[str, ...] = ()
    adopted_thread_id: str | None = None
    adopted_generation: int | None = None
    retired_thread_id: str | None = None
    retirement_outcome: str | None = None


@dataclass(frozen=True, slots=True)
class SolTaskRetirementReport:
    """What one :meth:`RetireDuplicateSolTask.run` attempt proved and did."""

    project_key: str
    thread_id: str
    outcome: str  # retired | already_retired
    task_name: str | None
    retirement_id: str | None
    references: ThreadReferences


def _now_iso(now: Callable[[], datetime]) -> str:
    return now().isoformat()


class RetireDuplicateSolTask:
    """Archive ONE unreferenced duplicate Sol task (INFRA-303).

    The only supported owner-scoped retirement of a Sol task: refuses
    before any effect unless the thread is proven Sol-role for this
    project, is not the project's current reviewer-channel thread, owns
    no live ``project_teams`` generation, and carries no historical
    reference (a wake, CI-repair wake, candidate, verdict, settlement,
    reattestation, or review) -- see
    :attr:`~hermes_orchestrator.codex_merger.ThreadReferences.historical_referenced`.

    A ``reviewer_channels.prior_thread_id`` back-reference to this
    thread is deliberately NEVER by itself a bar to retirement (Sol
    correction 32d4c11f, reading C14's spirit): it merely records
    provenance of the CURRENT channel's own history, and every duplicate
    :class:`SolTaskReconcile` ever retires carries one by construction
    (it names the very thread being retired). Only a GENUINE historical
    binding -- a wake, review, candidate, verdict, settlement, or
    reattestation actually naming this thread -- counts toward
    ``task_referenced``; the thread being the CHANNEL'S CURRENT identity
    is checked separately, and exclusively, as ``task_is_current``.

    The one supported provider effect is ``CodexMerger.archive_task``.
    Recording a retirement is a three-step durable intent (C16):
    ``intended`` (proven and recorded, in one transaction, immediately
    before the archive is ever dispatched) -> ``archived`` (the external
    effect is known to have succeeded) -> ``finalized`` (the audit row
    and its ``sol_task.retired`` event are durably complete). A crash
    between any two of those replays forward from exactly where it left
    off -- re-proving the external archive state rather than ever
    blindly re-archiving -- so retry always produces exactly one archive
    and exactly one event. A thread found archived with NO row at all
    is a pre-existing external archive: ``already_retired``, zero
    writes.
    """

    def __init__(
        self,
        database: Database,
        events: EventStore,
        merger: CodexMerger,
        *,
        now: Callable[[], datetime] | None = None,
        ids: Callable[[], str] | None = None,
    ) -> None:
        self._database = database
        self._events = events
        self._merger = merger
        self._now = now or (lambda: datetime.now(UTC))
        self._ids = ids or (lambda: uuid.uuid4().hex)

    async def run(
        self,
        project_key: str,
        *,
        thread_id: str,
        operation_id: str | None = None,
    ) -> SolTaskRetirementReport:
        """Retire ``thread_id``. ``operation_id`` is supplied ONLY by
        :class:`SolTaskReconcile` calling this as the fourth step of its
        own operation -- it names that operation's own row so the
        mutation fence below does not refuse itself.
        """

        self._fence(project_key, thread_id, operation_id)

        existing = self._open_retirement_row(project_key, thread_id)
        if existing is not None:
            return await self._replay(
                project_key, thread_id, existing, operation_id=operation_id
            )

        channel = self._merger.read_channel(project_key)
        if channel is not None and channel.thread_id == thread_id:
            self._refuse(
                project_key,
                thread_id,
                "task_is_current",
                f"thread {thread_id!r} is the current reviewer channel "
                f"thread for project {project_key!r}",
            )

        discovered = await self._merger.discover_existing_sol_tasks(project_key)
        match = next((task for task in discovered if task.thread_id == thread_id), None)
        if match is None:
            try:
                await self._merger.thread_status(thread_id)
            except CodexRequestFailed as error:
                self._refuse(
                    project_key,
                    thread_id,
                    "task_unreadable",
                    f"thread {thread_id!r} could not be read: {error}",
                )
            else:
                self._refuse(
                    project_key,
                    thread_id,
                    "task_not_sol_role",
                    f"thread {thread_id!r} does not denote a Sol task for "
                    f"project {project_key!r}",
                )
            raise AssertionError("unreachable: _refuse always raises")

        if match.archived:
            # No row for this (project, thread) exists (the replay branch
            # above would have caught one) -- a pre-existing EXTERNAL
            # archive this transition never itself dispatched.
            return SolTaskRetirementReport(
                project_key=project_key,
                thread_id=thread_id,
                outcome="already_retired",
                task_name=match.name,
                retirement_id=None,
                references=self._merger.thread_references(
                    project_key, thread_id, None
                ),
            )

        retirement_id = self._ids()
        intended_stamp = _now_iso(self._now)
        fence_failure: _RetireFenceFailed | None = None
        try:
            with self._database.transaction() as connection:
                row = connection.execute(
                    "SELECT thread_id, generation FROM reviewer_channels "
                    "WHERE project_key = ?",
                    (project_key,),
                ).fetchone()
                if row is not None and row["thread_id"] == thread_id:
                    raise _RetireFenceFailed(
                        "task_is_current",
                        f"thread {thread_id!r} became the current reviewer "
                        f"channel thread for project {project_key!r} while "
                        "retirement was pending",
                    )
                # C06 (Sol correction 0bbc3600): the initial `_fence` above
                # only proves no OTHER reconciliation was open at the very
                # START of this call -- a fresh claim can land during the
                # discovery await just completed. Re-check the SAME
                # exclusion here, inside the transaction that records
                # retirement intent, narrowed to a row that actually names
                # THIS thread (never a blanket "any open row" refusal),
                # excusing only the owning operation's own retirement of
                # its former duplicate.
                conflicting = connection.execute(
                    "SELECT operation_id FROM sol_task_reconciliations WHERE "
                    "project_key = ? AND phase NOT IN ('completed', "
                    "'refused') AND (target_thread_id = ? OR "
                    "current_thread_id = ?)",
                    (project_key, thread_id, thread_id),
                ).fetchone()
                if conflicting is not None and (
                    str(conflicting["operation_id"]) != operation_id
                ):
                    raise _RetireFenceFailed(
                        "reconcile_in_progress",
                        f"an in-progress reconciliation "
                        f"({conflicting['operation_id']}) claims thread "
                        f"{thread_id!r} as its target or current identity "
                        f"for project {project_key!r}",
                    )
                team_bound = connection.execute(
                    "SELECT COUNT(*) FROM project_teams WHERE "
                    f"project_key = ? AND {TeamColumns.REVIEWER_THREAD_ID} = ? "
                    "AND state NOT IN ('superseded', 'retired')",
                    (project_key, thread_id),
                ).fetchone()[0]
                if team_bound:
                    raise _RetireFenceFailed(
                        "task_bound_to_team",
                        f"thread {thread_id!r} is bound to {team_bound} "
                        "live project team generation(s)",
                    )
                references = _references_in_transaction(
                    connection, project_key, thread_id
                )
                if references.historical_referenced:
                    nonzero = {
                        field: value
                        for field, value in asdict(references).items()
                        if field not in ("project_teams", "seat_package_bindings")
                        and isinstance(value, int)
                        and value > 0
                    }
                    raise _RetireFenceFailed(
                        "task_referenced",
                        f"thread {thread_id!r} is still referenced: {nonzero}",
                    )
                references_json = json.dumps(
                    asdict(references), sort_keys=True, separators=(",", ":")
                )
                connection.execute(
                    "INSERT INTO sol_task_retirements("
                    "retirement_id, project_key, thread_id, task_name, "
                    "reason, current_thread_id, current_generation, "
                    "references_json, archived_at, recorded_at, state, "
                    "intended_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, 'intended', ?)",
                    (
                        retirement_id,
                        project_key,
                        thread_id,
                        match.name,
                        DUPLICATE_UNREFERENCED_REASON,
                        row["thread_id"] if row is not None else None,
                        row["generation"] if row is not None else None,
                        references_json,
                        intended_stamp,
                        intended_stamp,
                    ),
                )
        except _RetireFenceFailed as failure:
            fence_failure = failure
        if fence_failure is not None:
            self._refuse(
                project_key, thread_id, fence_failure.reason, fence_failure.detail
            )
            raise AssertionError("unreachable: _refuse always raises")

        await self._merger.archive_task(thread_id)
        self._mark_archived(retirement_id)
        return self._finalize(project_key, thread_id, retirement_id, match.name)

    async def _replay(
        self,
        project_key: str,
        thread_id: str,
        row: sqlite3.Row,
        *,
        operation_id: str | None = None,
    ) -> SolTaskRetirementReport:
        retirement_id = str(row["retirement_id"])
        task_name = row["task_name"]
        if row["state"] == "intended":
            # The crash could have landed before OR after the external
            # archive actually ran -- re-prove the real state rather
            # than ever blindly re-issuing it (C16: exactly one archive).
            discovered = await self._merger.discover_existing_sol_tasks(project_key)
            match = next(
                (task for task in discovered if task.thread_id == thread_id), None
            )
            already_archived = match is not None and match.archived
            if not already_archived:
                # INFRA-303 Sol correction 13d6e8dd (C04): the discovery
                # await just completed is exactly the window a competing
                # adoption claim can land in -- re-validate, under a
                # transaction, that this thread has not become the
                # channel's CURRENT identity or an open reconciliation's
                # target/current since intent was recorded, immediately
                # before ever re-issuing the one external archive effect.
                self._refuse_replay_if_superseded(
                    project_key, thread_id, retirement_id, operation_id
                )
                await self._merger.archive_task(thread_id)
            self._mark_archived(retirement_id)
        return self._finalize(project_key, thread_id, retirement_id, task_name)

    def _refuse_replay_if_superseded(
        self,
        project_key: str,
        thread_id: str,
        retirement_id: str,
        operation_id: str | None,
    ) -> None:
        """Re-check, under one transaction, that ``thread_id`` has not
        become the channel's CURRENT thread or an open reconciliation's
        target/current identity since retirement intent was recorded
        (INFRA-303 Sol correction 13d6e8dd, C04) -- the exact exclusion
        the initial ``run()`` blanket ``_fence`` and mutation-fence
        transaction already apply, re-proven here for the race window
        this replay's own discovery await just opened.

        A violation closes this retirement out (``state = 'superseded'``
        -- the only CHECK-allowed terminal value migration 0087 permits;
        no new state is added) WITHOUT ever archiving and WITHOUT ever
        journaling ``sol_task.retired`` (that event means a real archive
        happened) -- only the same ``sol_task.retire_refused`` this
        class already journals for every other precondition failure, so
        the audit trail shows a genuine refusal, never a fabricated
        retirement, and raises :class:`SolTaskReconcileRefused`.
        """

        reason: str | None = None
        detail = ""
        with self._database.transaction() as connection:
            channel_row = connection.execute(
                "SELECT thread_id FROM reviewer_channels WHERE "
                "project_key = ?",
                (project_key,),
            ).fetchone()
            if channel_row is not None and channel_row["thread_id"] == thread_id:
                reason = "task_is_current"
                detail = (
                    f"thread {thread_id!r} became the current reviewer "
                    f"channel thread for project {project_key!r} before "
                    "retirement replay could re-issue its archive"
                )
            else:
                conflicting = connection.execute(
                    "SELECT operation_id FROM sol_task_reconciliations "
                    "WHERE project_key = ? AND phase NOT IN ('completed', "
                    "'refused') AND (target_thread_id = ? OR "
                    "current_thread_id = ?)",
                    (project_key, thread_id, thread_id),
                ).fetchone()
                if conflicting is not None and (
                    str(conflicting["operation_id"]) != operation_id
                ):
                    reason = "reconcile_in_progress"
                    detail = (
                        f"an in-progress reconciliation "
                        f"({conflicting['operation_id']}) claims thread "
                        f"{thread_id!r} as its target or current identity "
                        f"for project {project_key!r} before retirement "
                        "replay could re-issue its archive"
                    )
            if reason is None:
                return
            connection.execute(
                "UPDATE sol_task_retirements SET state = 'superseded' "
                "WHERE retirement_id = ? AND state = 'intended'",
                (retirement_id,),
            )
            self._events.append(
                connection,
                EventInput(
                    event_type=minted_reviewer_task_event(
                        REVIEWER_TASK_RETIRE_REFUSED_EVENT
                    ),
                    aggregate_type=minted_reviewer_task_aggregate(
                        REVIEWER_TASK_AGGREGATE
                    ),
                    aggregate_id=thread_id,
                    payload={
                        "project_key": project_key,
                        "thread_id": thread_id,
                        "reason": reason,
                        "detail": detail[:600],
                        "retirement_id": retirement_id,
                        "superseded": True,
                    },
                ),
            )
        raise SolTaskReconcileRefused(reason, detail)

    def _mark_archived(self, retirement_id: str) -> None:
        stamp = _now_iso(self._now)
        with self._database.transaction() as connection:
            connection.execute(
                "UPDATE sol_task_retirements SET state = 'archived', "
                "archived_at = ? WHERE retirement_id = ? AND state = 'intended'",
                (stamp, retirement_id),
            )

    def _finalize(
        self,
        project_key: str,
        thread_id: str,
        retirement_id: str,
        task_name: str | None,
    ) -> SolTaskRetirementReport:
        with self._database.transaction() as connection:
            row = connection.execute(
                "SELECT current_thread_id, current_generation, "
                "references_json, state FROM sol_task_retirements "
                "WHERE retirement_id = ?",
                (retirement_id,),
            ).fetchone()
            assert row is not None
            if row["state"] != "finalized":
                connection.execute(
                    "UPDATE sol_task_retirements SET state = 'finalized' "
                    "WHERE retirement_id = ?",
                    (retirement_id,),
                )
                self._events.append(
                    connection,
                    EventInput(
                        event_type=minted_reviewer_task_event(
                            REVIEWER_TASK_RETIRED_EVENT
                        ),
                        aggregate_type=minted_reviewer_task_aggregate(
                            REVIEWER_TASK_AGGREGATE
                        ),
                        aggregate_id=thread_id,
                        payload={
                            "project_key": project_key,
                            "thread_id": thread_id,
                            "task_name": task_name,
                            "reason": DUPLICATE_UNREFERENCED_REASON,
                            "current_thread_id": row["current_thread_id"],
                            "current_generation": row["current_generation"],
                            "retirement_id": retirement_id,
                        },
                    ),
                )
            references = ThreadReferences(**json.loads(row["references_json"]))
        return SolTaskRetirementReport(
            project_key=project_key,
            thread_id=thread_id,
            outcome="retired",
            task_name=task_name,
            retirement_id=retirement_id,
            references=references,
        )

    def _open_retirement_row(
        self, project_key: str, thread_id: str
    ) -> sqlite3.Row | None:
        return self._database.execute(
            "SELECT * FROM sol_task_retirements WHERE project_key = ? AND "
            "thread_id = ? AND state NOT IN ('finalized', 'superseded')",
            (project_key, thread_id),
        ).fetchone()

    def _fence(
        self, project_key: str, thread_id: str, operation_id: str | None
    ) -> None:
        if operation_id is not None:
            row = self._database.execute(
                "SELECT operation_id FROM sol_task_reconciliations WHERE "
                "project_key = ? AND phase NOT IN ('completed', 'refused') "
                "AND operation_id != ?",
                (project_key, operation_id),
            ).fetchone()
        else:
            row = self._database.execute(
                "SELECT operation_id FROM sol_task_reconciliations WHERE "
                "project_key = ? AND phase NOT IN ('completed', 'refused')",
                (project_key,),
            ).fetchone()
        if row is not None:
            self._refuse(
                project_key,
                thread_id,
                "reconcile_in_progress",
                f"a reconciliation is already in progress for project "
                f"{project_key!r}",
            )

    def _refuse(
        self, project_key: str, thread_id: str, reason: str, detail: str
    ) -> None:
        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type=minted_reviewer_task_event(
                        REVIEWER_TASK_RETIRE_REFUSED_EVENT
                    ),
                    aggregate_type=minted_reviewer_task_aggregate(
                        REVIEWER_TASK_AGGREGATE
                    ),
                    aggregate_id=thread_id,
                    payload={
                        "project_key": project_key,
                        "thread_id": thread_id,
                        "reason": reason,
                        "detail": detail[:600],
                    },
                ),
            )
        raise SolTaskReconcileRefused(reason, detail)


def retirement_reserved(
    connection: sqlite3.Connection, project_key: str, thread_id: str
) -> bool:
    """True iff ``thread_id`` is currently reserved for retirement for
    ``project_key`` (Sol correction 0bbc3600, C06): an unfinalized
    ``sol_task_retirements`` row (``state != 'finalized'``) already
    names it.

    A pure, read-only predicate -- no writes, no provider calls -- so it
    is safe to call from inside an already-open transaction (the
    reconciliation claim, and ``CodexMerger`` discovery excluding a
    reserved thread from adoption candidates) or as a plain read outside
    one. ``connection`` need only support ``execute(sql, parameters) ->
    Cursor``, which both a raw :class:`sqlite3.Connection` and a
    :class:`~hermes_orchestrator.db.Database` satisfy identically -- the
    exact re-check :meth:`SolTaskReconcile._drive` runs immediately
    before ``begin_replacement`` passes the latter.
    """

    row = connection.execute(
        "SELECT 1 FROM sol_task_retirements WHERE project_key = ? AND "
        "thread_id = ? AND state NOT IN ('finalized', 'superseded') LIMIT 1",
        (project_key, thread_id),
    ).fetchone()
    return row is not None


def _references_in_transaction(
    connection: sqlite3.Connection, project_key: str, thread_id: str
) -> ThreadReferences:
    """Recompute :class:`ThreadReferences` for ``thread_id`` using an
    ALREADY-OPEN transaction connection (INFRA-303 C13).

    ``CodexMerger.thread_references`` cannot be called from inside the
    retirement mutation-fence transaction -- it opens its own, and
    SQLite refuses to nest one on the same connection. This mirrors that
    method's exact table/column mapping, always across EVERY generation
    (``generation=None`` semantics), matching the all-generation
    authority :class:`SolTaskReconcile` now uses (C15).
    """

    def count(sql: str, *params: Any) -> int:
        return int(connection.execute(sql, params).fetchone()[0])

    return ThreadReferences(
        wake_deliveries=count(
            # Sol correction 32d4c11f C14: COMPLETE retained history, every
            # state -- a rejected or completed wake still binds the task.
            "SELECT COUNT(*) FROM wake_deliveries WHERE project_key = ? AND "
            "thread_id = ?",
            project_key,
            thread_id,
        ),
        ci_repair_wakes=count(
            "SELECT COUNT(*) FROM ci_repair_wakes WHERE project_key = ? AND "
            "(thread_id = ? OR dispatch_thread_id = ?)",
            project_key,
            thread_id,
            thread_id,
        ),
        candidate_provenance=count(
            "SELECT COUNT(*) FROM candidate_provenance WHERE project_key = ? "
            "AND merger_thread_id = ?",
            project_key,
            thread_id,
        ),
        submitted_verdicts=count(
            "SELECT COUNT(*) FROM submitted_verdicts WHERE project_key = ? "
            "AND reviewed_thread_id = ?",
            project_key,
            thread_id,
        ),
        merge_settlements=count(
            "SELECT COUNT(*) FROM merge_settlements WHERE project_key = ? "
            "AND thread_id = ?",
            project_key,
            thread_id,
        ),
        wake_reattestations=count(
            "SELECT COUNT(*) FROM wake_reattestations WHERE project_key = ? "
            "AND thread_id = ?",
            project_key,
            thread_id,
        ),
        project_teams=count(
            "SELECT COUNT(*) FROM project_teams WHERE project_key = ? AND "
            f"{TeamColumns.REVIEWER_THREAD_ID} = ? "
            "AND state NOT IN ('superseded', 'retired')",
            project_key,
            thread_id,
        ),
        seat_package_bindings=count(
            "SELECT COUNT(*) FROM seat_package_bindings WHERE seat_id = ?",
            thread_id,
        ),
        reviews=count(
            "SELECT COUNT(*) FROM reviews WHERE project_key = ? AND "
            "event_id IN (SELECT event_id FROM wake_deliveries WHERE "
            "project_key = ? AND thread_id = ?)",
            project_key,
            project_key,
            thread_id,
        ),
    )


class SolTaskReconcile:
    """Reconcile one project to exactly one visible Sol task (INFRA-303).

    See the module docstring for the full contract. Composes, in order,
    the existing compare-and-swap ``CodexMerger.begin_replacement`` /
    ``complete_replacement`` / ``configure_adopted_thread`` and
    ``ProjectTeamService.replace_sol`` -- never a raw write to
    ``reviewer_channels`` or ``project_teams`` -- and finally
    :class:`RetireDuplicateSolTask` for the now-superseded duplicate.

    Sol correction 32d4c11f: the chosen target is durably bound in a
    ``sol_task_reconciliations`` row BEFORE ``begin_replacement`` ever
    runs, and ``phase`` advances after each durable boundary
    (``replaced`` after ``complete_replacement``, ``configured`` after
    ``configure_adopted_thread``, ``team_rebound`` after
    ``replace_sol``, ``completed`` after retirement is attempted and
    reported). A crash at any point resumes an unfinished row from its
    recorded phase toward its recorded target -- never re-discovering,
    never re-picking a different one -- and a durable effect found
    already applied (the channel already ``ready`` at the target; the
    team already bound to it) is recognized rather than re-attempted.
    """

    def __init__(
        self,
        database: Database,
        events: EventStore,
        merger: CodexMerger,
        teams: ProjectTeamService,
        *,
        now: Callable[[], datetime] | None = None,
        ids: Callable[[], str] | None = None,
    ) -> None:
        self._database = database
        self._events = events
        self._merger = merger
        self._teams = teams
        self._now = now or (lambda: datetime.now(UTC))
        self._ids = ids or (lambda: uuid.uuid4().hex)
        self._retire = RetireDuplicateSolTask(
            database, events, merger, now=self._now, ids=self._ids
        )

    async def run(self, project_key: str) -> SolTaskReconcileReport:
        channel = self._merger.read_channel(project_key)
        if channel is None:
            self._refuse(
                project_key,
                "channel_not_ready",
                f"no reviewer channel exists for project {project_key!r}",
            )
        assert channel is not None

        operation = self._open_operation(project_key)
        if operation is None:
            claimed = await self._claim_fresh(project_key, channel)
            if isinstance(claimed, SolTaskReconcileReport):
                # already_authoritative/nothing_to_adopt: already
                # journaled inside _claim_fresh, nothing left to drive.
                return claimed
            operation = claimed
        return await self._drive(project_key, operation)

    # -- fresh-path target selection ---------------------------------

    async def _claim_fresh(
        self, project_key: str, channel: ReviewerChannel
    ) -> dict[str, Any] | SolTaskReconcileReport:
        """Validate preconditions, pick a target, and durably claim it.

        Returns the freshly-claimed operation dict to hand to
        :meth:`_drive`. For an outcome that never needs an operation row
        at all (already authoritative, nothing to adopt), this journals
        the completed report itself and returns THAT report directly --
        callers must treat a :class:`SolTaskReconcileReport` return as
        "already handled, nothing left to drive."
        """

        if channel.state != "ready":
            self._refuse(
                project_key,
                "channel_not_ready",
                f"reviewer channel for {project_key!r} is "
                f"{channel.state!r}, not 'ready'",
            )

        team = self._teams.live_team(project_key)
        if team is None:
            self._refuse(
                project_key,
                "team_missing",
                f"no live project team exists for project {project_key!r}",
            )
        assert team is not None
        if team.state == "uncertain":
            self._refuse(
                project_key,
                "team_uncertain",
                team.reason or f"project team for {project_key!r} is uncertain",
            )

        current_thread_id = channel.thread_id
        current_generation = channel.generation

        # C10 idempotency: a channel already showing a COMPLETED prior
        # adoption is authoritative by construction -- never re-discover,
        # never risk re-adopting the very duplicate just retired.
        if (
            channel.replacement_reason == ADOPT_PRIOR_SOL_TASK_REASON
            and channel.prior_thread_id is not None
        ):
            report = SolTaskReconcileReport(
                project_key=project_key,
                outcome="already_authoritative",
                current_thread_id=current_thread_id,
                current_generation=current_generation,
            )
            self._journal_completed(report)
            return report

        candidates = await self._merger.discover_readable_sol_candidates(project_key)
        retired_ids = self._retired_thread_ids(project_key)
        others = tuple(
            candidate
            for candidate in candidates
            if candidate.thread_id != current_thread_id
            and candidate.thread_id not in retired_ids
        )

        # C15: authority spans EVERY generation this thread has ever run
        # under, never only the current one.
        references = self._merger.thread_references(
            project_key, current_thread_id, None
        )
        if references.historical_referenced:
            report = SolTaskReconcileReport(
                project_key=project_key,
                outcome="already_authoritative",
                current_thread_id=current_thread_id,
                current_generation=current_generation,
                other_candidates=tuple(candidate.thread_id for candidate in others),
            )
            self._journal_completed(report)
            return report

        if not others:
            report = SolTaskReconcileReport(
                project_key=project_key,
                outcome="nothing_to_adopt",
                current_thread_id=current_thread_id,
                current_generation=current_generation,
            )
            self._journal_completed(report)
            return report

        reviewer_named = tuple(
            candidate for candidate in others if candidate.name.startswith("Reviewer: ")
        )
        if len(reviewer_named) == 1:
            prior = reviewer_named[0]
        elif len(others) == 1:
            prior = others[0]
        else:
            names = ", ".join(
                f"{candidate.name} ({candidate.thread_id})" for candidate in others
            )
            self._refuse(
                project_key,
                "prior_task_ambiguous",
                f"multiple candidate Sol tasks for {project_key!r} could "
                f"not be narrowed to one: {names}",
            )
            raise AssertionError("unreachable: _refuse always raises")

        return self._claim_operation(
            project_key, current_thread_id, current_generation, prior.thread_id
        )

    def _claim_operation(
        self,
        project_key: str,
        current_thread_id: str,
        current_generation: int,
        target_thread_id: str,
    ) -> dict[str, Any]:
        operation_id = self._ids()
        stamp = _now_iso(self._now)
        fence_failure: _ReconcileFenceFailed | None = None
        try:
            with self._database.transaction() as connection:
                # C06 (Sol correction 0bbc3600): reciprocal exclusion
                # against a live retirement intent for this exact target,
                # checked inside the SAME transaction that reserves the
                # claim -- fail closed before the target is ever durably
                # recorded, let alone published as current.
                if retirement_reserved(connection, project_key, target_thread_id):
                    raise _ReconcileFenceFailed(
                        "target_reserved_for_retirement",
                        f"thread {target_thread_id!r} is reserved for "
                        f"retirement for project {project_key!r}",
                    )
                connection.execute(
                    "INSERT INTO sol_task_reconciliations(operation_id, "
                    "project_key, current_thread_id, current_generation, "
                    "target_thread_id, phase, reason, created_at, "
                    "updated_at) VALUES (?, ?, ?, ?, ?, 'claimed', ?, ?, ?)",
                    (
                        operation_id,
                        project_key,
                        current_thread_id,
                        current_generation,
                        target_thread_id,
                        ADOPT_PRIOR_SOL_TASK_REASON,
                        stamp,
                        stamp,
                    ),
                )
        except sqlite3.IntegrityError:
            # A concurrent caller already claimed this project's
            # operation -- never infer a second target; resume theirs.
            pass
        except _ReconcileFenceFailed as failure:
            fence_failure = failure
        if fence_failure is not None:
            self._refuse(project_key, fence_failure.reason, fence_failure.detail)
            raise AssertionError("unreachable: _refuse always raises")
        resumed = self._open_operation(project_key)
        assert resumed is not None
        return resumed

    # -- resume/drive: identical for a fresh claim and a resumed row -----

    def _open_operation(self, project_key: str) -> dict[str, Any] | None:
        row = self._database.execute(
            "SELECT operation_id, current_thread_id, current_generation, "
            "target_thread_id, phase FROM sol_task_reconciliations WHERE "
            "project_key = ? AND phase NOT IN ('completed', 'refused')",
            (project_key,),
        ).fetchone()
        if row is None:
            return None
        return {
            "operation_id": str(row["operation_id"]),
            "current_thread_id": str(row["current_thread_id"]),
            "current_generation": int(row["current_generation"]),
            "target_thread_id": str(row["target_thread_id"]),
            "phase": str(row["phase"]),
        }

    def _advance_phase(self, operation_id: str, phase: str) -> str:
        stamp = _now_iso(self._now)
        with self._database.transaction() as connection:
            connection.execute(
                "UPDATE sol_task_reconciliations SET phase = ?, "
                "updated_at = ? WHERE operation_id = ?",
                (phase, stamp, operation_id),
            )
        return phase

    def _complete_operation(self, operation_id: str) -> None:
        stamp = _now_iso(self._now)
        with self._database.transaction() as connection:
            connection.execute(
                "UPDATE sol_task_reconciliations SET phase = 'completed', "
                "updated_at = ?, completed_at = ? WHERE operation_id = ?",
                (stamp, stamp, operation_id),
            )

    def _retired_thread_ids(self, project_key: str) -> frozenset[str]:
        rows = self._database.execute(
            "SELECT DISTINCT thread_id FROM sol_task_retirements WHERE "
            "project_key = ? AND state != 'superseded'",
            (project_key,),
        ).fetchall()
        return frozenset(str(row["thread_id"]) for row in rows)

    async def _drive(
        self, project_key: str, operation: dict[str, Any]
    ) -> SolTaskReconcileReport:
        operation_id = operation["operation_id"]
        current_thread_id = operation["current_thread_id"]
        current_generation = operation["current_generation"]
        target = operation["target_thread_id"]
        phase = operation["phase"]

        if phase == "claimed":
            channel = self._merger.read_channel(project_key)
            assert channel is not None
            if (
                channel.thread_id == target
                and channel.state == "ready"
                and channel.configured_at is not None
            ):
                # complete_replacement's AND configure_adopted_thread's
                # commits both landed, and configuration genuinely
                # finished (C03, Sol correction 13d6e8dd:
                # ``configured_at`` is the durable proof -- ``ready``
                # alone is not), but a crash stopped us before we
                # recorded either (C09; C05 -- complete_replacement now
                # lands 'configuring').
                phase = self._advance_phase(operation_id, "configured")
            elif channel.thread_id == target and channel.state == "ready":
                # (C03) ``ready`` without ``configured_at``: either
                # ``configure_adopted_thread``'s old publish-before-
                # configuring bug left this behind, or a legacy row
                # predates migration 0088. Resume through ``replaced``
                # so the block below re-runs the remaining idempotent
                # configuration effects before this operation is ever
                # advanced past them -- never inferred complete from
                # ``ready`` alone.
                phase = self._advance_phase(operation_id, "replaced")
            elif channel.thread_id == target and channel.state == "configuring":
                # complete_replacement's commit landed but a crash
                # stopped us before we recorded it (C09; C05).
                phase = self._advance_phase(operation_id, "replaced")
            else:
                # C06 (Sol correction 0bbc3600): re-run the retirement-
                # reservation check immediately before `target` is ever
                # published as the channel's new identity -- a retirement
                # could have reserved it AFTER this operation's own claim
                # was durably recorded.
                if retirement_reserved(self._database, project_key, target):
                    self._refuse(
                        project_key,
                        "target_reserved_for_retirement",
                        f"thread {target!r} is reserved for retirement for "
                        f"project {project_key!r}",
                    )
                if channel.state == "ready" and channel.thread_id == current_thread_id:
                    self._merger.begin_replacement(
                        project_key,
                        expected_thread_id=current_thread_id,
                        expected_generation=current_generation,
                        reason=ADOPT_PRIOR_SOL_TASK_REASON,
                    )
                # Re-prove the exact candidate we are about to commit to
                # is readable RIGHT NOW, immediately before it becomes
                # the channel's new identity -- an RPC failure here
                # propagates uncaught and leaves the channel safely
                # 'replacing' under our own durably-claimed target, for a
                # later call to resume from exactly this point.
                await self._merger.thread_status(target)
                self._merger.complete_replacement(
                    project_key,
                    expected_thread_id=current_thread_id,
                    expected_generation=current_generation,
                    new_thread_id=target,
                )
                phase = self._advance_phase(operation_id, "replaced")

        if phase == "replaced":
            # C04 (Sol correction 0bbc3600): a channel found `uncertain`
            # at the exact recorded target (a prior transient
            # configuration read failure) is re-proven, never
            # re-discovered -- `recover_uncertain=True` re-proves it and
            # returns it to `ready`. A transient failure here journals
            # `sol_task_reconcile.retry_pending` and leaves the operation
            # at this same phase for a later retry: never re-discover,
            # never reverse the replacement, never inflate a generation.
            resume_channel = self._merger.read_channel(project_key)
            assert resume_channel is not None
            if (
                resume_channel.thread_id == target
                and resume_channel.state == "ready"
                and resume_channel.configured_at is not None
            ):
                # configure_adopted_thread's commit already landed AND
                # configuration genuinely finished (C03: ``configured_at``
                # is the proof) but a crash stopped us before we
                # recorded it (C05).
                phase = self._advance_phase(operation_id, "configured")
            else:
                recover_uncertain = (
                    resume_channel.state == "uncertain"
                    and resume_channel.thread_id == target
                )
                try:
                    await self._merger.configure_adopted_thread(
                        project_key,
                        expected_thread_id=target,
                        recover_uncertain=recover_uncertain,
                    )
                except Exception as error:
                    self._journal_retry_pending(
                        operation_id,
                        project_key,
                        target,
                        reason=f"{type(error).__name__}: {error}",
                    )
                    raise
                phase = self._advance_phase(operation_id, "configured")

        if phase == "configured":
            installed = self._merger.read_channel(project_key)
            assert installed is not None and installed.thread_id == target
            live = self._teams.live_team(project_key)
            if live is None:
                raise RuntimeError(
                    f"project team for {project_key!r} disappeared during "
                    "sol-task reconciliation"
                )
            if not (
                live.sol_thread_id == target
                and live.sol_generation == installed.generation
            ):
                assert installed.model is not None and installed.provider is not None
                self._teams.replace_sol(
                    project_key,
                    expected_generation=live.generation,
                    thread_id=installed.thread_id,
                    sol_generation=installed.generation,
                    model=installed.model,
                    provider=installed.provider,
                )
            phase = self._advance_phase(operation_id, "team_rebound")

        if phase == "team_rebound":
            retirement_outcome: str
            try:
                retirement = await self._retire.run(
                    project_key,
                    thread_id=current_thread_id,
                    operation_id=operation_id,
                )
                retirement_outcome = retirement.outcome
            except SolTaskReconcileRefused:
                # The former current thread turned out to still be
                # referenced (or otherwise unretireable) -- leave it
                # readable rather than ever silently swallowing that
                # mismatch.
                retirement_outcome = "duplicate_left_readable"
            self._complete_operation(operation_id)
        else:
            retirement_outcome = None

        final_channel = self._merger.read_channel(project_key)
        assert final_channel is not None
        report = SolTaskReconcileReport(
            project_key=project_key,
            outcome="adopted",
            current_thread_id=final_channel.thread_id,
            current_generation=final_channel.generation,
            adopted_thread_id=target,
            adopted_generation=final_channel.generation,
            retired_thread_id=current_thread_id,
            retirement_outcome=retirement_outcome,
        )
        self._journal_completed(report)
        return report

    def _refuse(self, project_key: str, reason: str, detail: str) -> None:
        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type=minted_reviewer_task_event(
                        REVIEWER_TASK_RECONCILE_REFUSED_EVENT
                    ),
                    aggregate_type=minted_reviewer_task_aggregate(
                        REVIEWER_TASK_RECONCILE_AGGREGATE
                    ),
                    aggregate_id=project_key,
                    payload={
                        "project_key": project_key,
                        "reason": reason,
                        "detail": detail[:600],
                    },
                ),
            )
        raise SolTaskReconcileRefused(reason, detail)

    def _journal_retry_pending(
        self,
        operation_id: str,
        project_key: str,
        target_thread_id: str,
        *,
        reason: str,
    ) -> None:
        """Record a transient, retryable failure at the ``replaced``
        phase (Sol correction 0bbc3600, C04) -- the operation row itself
        is left untouched (still ``replaced``) so a later call resumes
        from exactly this point; this event is purely observational."""

        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type=minted_reviewer_task_event(
                        REVIEWER_TASK_RECONCILE_RETRY_PENDING_EVENT
                    ),
                    aggregate_type=minted_reviewer_task_aggregate(
                        REVIEWER_TASK_RECONCILE_AGGREGATE
                    ),
                    aggregate_id=project_key,
                    payload={
                        "project_key": project_key,
                        "operation_id": operation_id,
                        "phase": "replaced",
                        "target_thread_id": target_thread_id,
                        "reason": reason[:600],
                    },
                ),
            )

    def _journal_completed(self, report: SolTaskReconcileReport) -> None:
        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type=minted_reviewer_task_event(
                        REVIEWER_TASK_RECONCILE_COMPLETED_EVENT
                    ),
                    aggregate_type=minted_reviewer_task_aggregate(
                        REVIEWER_TASK_RECONCILE_AGGREGATE
                    ),
                    aggregate_id=report.project_key,
                    payload={
                        "project_key": report.project_key,
                        "outcome": report.outcome,
                        "current_thread_id": report.current_thread_id,
                        "current_generation": report.current_generation,
                        "other_candidates": list(report.other_candidates),
                        "adopted_thread_id": report.adopted_thread_id,
                        "adopted_generation": report.adopted_generation,
                        "retired_thread_id": report.retired_thread_id,
                        "retirement_outcome": report.retirement_outcome,
                    },
                ),
            )


__all__ = [
    "ADOPT_PRIOR_SOL_TASK_REASON",
    "DUPLICATE_UNREFERENCED_REASON",
    "RECONCILE_OPERATION_PHASES",
    "SOL_TASK_REFUSAL_REASONS",
    "RetireDuplicateSolTask",
    "SolTaskReconcile",
    "SolTaskReconcileRefused",
    "SolTaskReconcileReport",
    "SolTaskRetirementReport",
    "retirement_reserved",
]
