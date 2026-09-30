"""Event-scoped ownership of the daemon's Codex App Server connection.

Sol correction 9a512ed7 (P1, Critical): before this module existed the
daemon started the merge flow's ``codex app-server --listen stdio://`` at
process startup and kept the notification listener — and the process-group
lease that comes with it — for the daemon's entire lifetime. While the
bound Sol thread was idle the lease stayed active, so the Codex desktop
app reported the thread as "open in another app" and the operator could
never observe or interact with it.

``MergerSession`` owns the App Server connection's lifecycle instead: it
opens (starts the RPC child, ensures each project's reviewer thread, and
starts a notification listener) only while review work is active, and
releases (cancels the listener, closes the RPC child, which frees the
process lease) the moment nothing is outstanding. "Review work active" is
answered from durable SQLite state only — no RPC call, no model call — so
the check is safe to run on every maintenance tick.

INFRA-342: a candidate that is durably ``pending`` (queued behind an
active reviewer, or queued while the daemon itself was between ticks) is
never revisited once the reviewer goes idle: ``reconcile`` is
release-only (Sol correction a79e9e29) and the deferred-startup half of
``reopen_if_allowed`` runs at most once. :meth:`reopen_if_allowed` now
also runs a bounded "pending-admission catch-up" pass
(:meth:`_admission_catchup`) after its deferred-startup branch, on every
maintenance tick, so an ordinary pending row is retried without a daemon
restart and without turning ``reconcile`` back into something that
opens.

Sol correction eee2db96 (project-scoped catch-up eligibility): that
catch-up's eligibility is evaluated per project
(:meth:`_project_review_active`), not session-wide -- active review
work in one project never withholds an otherwise eligible pending
candidate in a different, idle project. Same-project ordering is
unaffected: ``next_releasable_candidate`` and ``release_next_candidate``
were already project-scoped.
"""

from __future__ import annotations

import asyncio
import json
import sys
import uuid
from collections.abc import Awaitable, Callable, Collection, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from hermes_orchestrator.codex_merger import (
    CHANNEL_RECOVERY_AGGREGATE_TYPE,
    CHANNEL_RECOVERY_ATTEMPT_LOCK_TTL,
    CHANNEL_RECOVERY_ATTEMPTING_EVENT,
    ChannelRecoveryRefused,
    channel_recovery_aggregate_id,
    channel_recovery_claim_resolved_in,
    live_channel_recovery_claim_in,
)
from hermes_orchestrator.codex_queue import (
    ADMISSION_IDENTITY_AMBIGUOUS,
    OWNER_STALE_ENTRY,
    OWNER_UNREADABLE,
    owner_transcript_is_current,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.merger_turns import (
    WAKE_ACTION_ADMITTED,
    WAKE_ACTION_FAILED,
    WAKE_ACTION_REFUSED,
    WAKE_ACTION_REOFFERED,
    WAKE_ACTION_WAIT,
    WAKE_STAGE_DELIVER,
    WakeStepExpectation,
    WakeStepOutcome,
    reconcile_delivery_admission,
)
from hermes_orchestrator.system_winddown import INSPECTION_ONLY_EVENT

if TYPE_CHECKING:
    from hermes_orchestrator.merge_flow import MergeFlow

ListenerFactory = Callable[
    ["MergeFlow", Sequence[str], "MergerSession"], Awaitable[None]
]

#: INFRA-366: the two journal event types the bounded, durable
#: ``uncertain -> ready`` channel-recovery pass appends -- see
#: :meth:`MergerSession._attempt_channel_recovery`. Both are journaled
#: on the ``"merger_session"`` aggregate type, keyed per project
#: (:meth:`MergerSession._channel_recovery_aggregate_id`) so a restart
#: (or a second daemon instance sharing this database) can recompute
#: this project's exact backoff/episode state from the durable events
#: table alone -- never from in-memory state, which
#: :meth:`MergerSession.__init__` never keeps for this feature at all.
CHANNEL_RECOVERY_ATTEMPTED_EVENT = "merger.channel_recovery_attempted"
CHANNEL_RECOVERY_ESCALATED_EVENT = "merger.channel_recovery_escalated"

#: INFRA-380 (F3): a durable, short-lived marker journaled on the SAME
#: ``merger_channel_recovery:<project>`` aggregate, atomically, right
#: before :meth:`MergerSession._attempt_owner_snapshot_recovery` ever
#: calls the opener -- so a second daemon instance or tick racing the
#: exact same channel identity sees this row, freshly committed, and
#: refuses before it ALSO calls the opener. Deliberately excluded from
#: :meth:`MergerSession._last_channel_recovery_event`/
#: :meth:`MergerSession._channel_recovery_gate`'s own queries (both
#: still select only :data:`CHANNEL_RECOVERY_ATTEMPTED_EVENT`/
#: :data:`CHANNEL_RECOVERY_ESCALATED_EVENT`) so this transient claim
#: never perturbs the backoff/attempt-count math those compute from the
#: RESOLVED (recovered/refused/error) history alone.
#:
#: INFRA-380 correction 9f9842ef packet 1: the event name, the claim
#: TTL, the aggregate identity and the live-claim lookup itself are now
#: DEFINED in ``codex_merger`` (:data:`~hermes_orchestrator.codex_merger.
#: CHANNEL_RECOVERY_ATTEMPTING_EVENT`, :func:`~hermes_orchestrator.
#: codex_merger.live_channel_recovery_claim_in`) and only re-exported
#: here, because ``CodexMerger.register_wake`` reads this SAME row
#: inside its own admission transaction, immediately before its
#: pending-to-claimed CAS, and refuses ``recovery_claim_live`` while it
#: is live -- one shared fence, one definition, two ``BEGIN IMMEDIATE``
#: transactions that serialize on it. The imported name above IS this
#: module's ``CHANNEL_RECOVERY_ATTEMPTING_EVENT``.

#: How long an ``attempting`` marker is honored as "another attempt is
#: still in flight" before a later attempt is free to reclaim it -- a
#: process that crashed between claiming the marker and journaling its
#: resolution must not wedge this channel's recovery shut forever. The
#: same TTL ``CodexMerger.register_wake`` honors (see above).
_CHANNEL_RECOVERY_ATTEMPT_LOCK_TTL = CHANNEL_RECOVERY_ATTEMPT_LOCK_TTL

#: Bounded exponential ramp: attempt 1 is immediate, attempt 2 waits
#: one base interval, attempt 3 two, etc., capped at
#: ``_CHANNEL_RECOVERY_MAX_ATTEMPTS`` so the wait never exceeds
#: ``_CHANNEL_RECOVERY_MAX_BACKOFF`` -- recovery keeps retrying
#: indefinitely at that capped cadence rather than giving up forever,
#: so an external fix (e.g. an operator restoring ChatGPT auth) is
#: still picked up without a second CLI invocation; only the escalation
#: JOURNAL entry (:data:`CHANNEL_RECOVERY_ESCALATED_EVENT`) is bounded
#: to exactly once per unchanged-reason streak.
_CHANNEL_RECOVERY_MAX_ATTEMPTS = 5
#: INFRA-403: the floor between two per-tick merge convergence passes.
MERGE_CONVERGENCE_INTERVAL = timedelta(seconds=15.0)
_CHANNEL_RECOVERY_BASE_BACKOFF = timedelta(seconds=60.0)
_CHANNEL_RECOVERY_MAX_BACKOFF = timedelta(hours=1.0)
_CHANNEL_RECOVERY_AGGREGATE_TYPE = CHANNEL_RECOVERY_AGGREGATE_TYPE

#: INFRA-380 (packet 5, correction 0aa2ab24): the literal value of
#: ``codex_queue.ADMISSION_IDENTITY_AMBIGUOUS`` -- a sibling packet's
#: new typed reason for a PERSISTENT, exact-identity ambiguity
#: admission itself cannot resolve (never a transient/unreadable owner
#: snapshot). Recognized here, via
#: ``codex_queue.ADMISSION_IDENTITY_AMBIGUOUS``, as a SECOND
#: durable streak trigger alongside ``OWNER_STALE_ENTRY``/``OWNER_
#: UNREADABLE`` (:meth:`MergerSession._owner_stale_streak_reason`), but
#: routed to the SAME bounded channel-scoped attempt/backoff/escalation
#: journal WITHOUT ever calling the opener
#: (:meth:`MergerSession._attempt_owner_snapshot_recovery`): a refresh
#: cannot resolve a genuine identity ambiguity, only an operator
#: decision or a fresh admission can -- this only ensures the SAME
#: escalation notifies an operator once the streak persists, exactly
#: like every other channel-recovery episode.
_ADMISSION_IDENTITY_AMBIGUOUS = ADMISSION_IDENTITY_AMBIGUOUS


#: The transcript turn statuses that authoritatively prove a turn has
#: ENDED (INFRA-380 P6, correction 0aa2ab24) -- the desktop-transcript
#: mirror of ``codex_queue``'s own App-Server-turn ``_IDLE_TURN_
#: STATUSES``, applied here to ``TranscriptTurn.status``. Missing,
#: null, non-string, ``"inProgress"``, or any other unrecognized value
#: is uncertainty, never proof a turn ended.
_TRANSCRIPT_IDLE_TURN_STATUSES = frozenset({"completed", "interrupted", "failed"})


def _owner_snapshot_turns_all_terminal(transcript: object) -> bool:
    """Every turn ``transcript`` represents has reached a recognized
    terminal status (INFRA-380 P6): the SAME fail-closed predicate is
    used both pre- and post-refresh (:func:`_owner_snapshot_ready_for_
    refresh`, :func:`_owner_snapshot_is_clean`, and
    :meth:`MergerSession._attempt_owner_snapshot_recovery`'s own
    post-refresh check), so a turn whose status is missing, ``None``,
    or any unrecognized string can never be mistaken for idle on
    either side of the refresh."""

    return all(
        turn.status in _TRANSCRIPT_IDLE_TURN_STATUSES for turn in transcript.turns
    )


def _owner_snapshot_ready_for_refresh(transcript: object, thread_id: str) -> bool:
    """The EXACT pre-refresh shape channel-scoped owner-snapshot
    recovery exists for (INFRA-380 F1): a CURRENT, verifiable snapshot
    (:func:`~hermes_orchestrator.codex_queue.owner_transcript_is_current`
    -- the same predicate delivery itself reads by) that is ALSO
    otherwise idle -- every turn terminal (INFRA-380 P6), no queued
    request -- and whose ONLY defect is an unattributable desktop-local
    optimistic entry (``unidentified_entries``).

    Anything else -- unreadable, another thread's snapshot, an open
    newer edge, or a genuinely live/queued request -- is never grounds
    to call the opener; :meth:`MergerSession._attempt_owner_snapshot_
    recovery` refuses ``owner_unreadable`` for every one of those
    shapes rather than guess which one it is. A fully CLEAN snapshot
    (current, idle, unqueued, every turn terminal, and carrying NO
    unidentified entry at all) is a DIFFERENT, narrower shape --
    see :func:`_owner_snapshot_is_clean`, INFRA-380 P1 -- so this
    predicate still requires at least one unidentified entry."""

    if not owner_transcript_is_current(transcript, thread_id):
        return False
    if transcript.runtime_status != "idle":
        return False
    if transcript.queued_texts:
        return False
    if not _owner_snapshot_turns_all_terminal(transcript):
        return False
    return bool(transcript.unidentified_entries)


def _owner_snapshot_is_clean(transcript: object, thread_id: str) -> bool:
    """A fully clean, authoritative pre-read (INFRA-380 P1, correction
    0aa2ab24): current and verifiable, idle, unqueued, every turn
    terminal, and carrying NO unidentified entry at all -- recovery
    already happened (an earlier attempt's opener call cleared the
    stale entry, but the process crashed before ever journaling
    ``recovered``) or was never needed in the first place.

    Deliberately the OPPOSITE of :func:`_owner_snapshot_ready_for_
    refresh`, which requires AT LEAST ONE unidentified entry (the one
    shape the opener call actually fixes): a channel whose next
    authoritative pre-read is simply current and settled must never be
    journaled ``owner_unreadable`` forever just because nothing here
    calls for a refresh -- :meth:`MergerSession._attempt_owner_
    snapshot_recovery` treats this shape as a successful, durable
    no-op recovery instead, with the opener never called."""

    if not owner_transcript_is_current(transcript, thread_id):
        return False
    if transcript.runtime_status != "idle":
        return False
    if transcript.queued_texts:
        return False
    if not _owner_snapshot_turns_all_terminal(transcript):
        return False
    return not transcript.unidentified_entries


async def reconcile_dispatched_admission(
    flow: MergeFlow, project_key: str, event_id: str
) -> bool | None:
    """Commit the ``channel_receipt`` admission for ``event_id`` when its
    seat has durably fetched the dispatched packet (INFRA-393 design
    section (c) O3): ``merger_turns.reconcile_delivery_admission`` on
    ``flow.delivery``, the one implementation ``MergerTurnService.
    advance_owned_wake`` also uses. ``True`` when this call committed it,
    ``False`` when there was nothing to commit yet, ``None`` when this
    project's delivery has no channel-receipt admission at all (an
    owner-driven runtime). Only the absence of that exact method is
    tolerated (INFRA-393 critique M1); anything else propagates.
    """

    return await reconcile_delivery_admission(
        getattr(flow, "delivery", None), project_key, event_id
    )


class OwnerFreeReviewWork:
    """The half of the daemon's review maintenance that needs no App
    Server owner at all (INFRA-393, critique I5).

    Every method here reads and writes durable SQLite state through
    ``flow.turns`` / ``flow.reviews`` only. They were ``MergerSession``
    methods, moved here UNCHANGED so the two daemon owners share one
    implementation: :class:`MergerSession` (a project whose merger
    runtime is driven through the Codex App Server, which must open that
    connection around some of this work) and :class:`SeatReviewDriver`
    (a project whose merger is a seat that receives packets, where no
    such connection exists). Nothing here touches ``flow.rpc``.

    A subclass provides ``flow``, ``_projects``, ``_events``,
    ``_database``, ``_execution_allowed``, ``_paused_projects``,
    ``_is_review_active`` and ``_now``.
    """

    flow: MergeFlow
    _projects: tuple[str, ...]
    _events: EventStore | None
    _database: Database | None
    _execution_allowed: Callable[[], bool] | None
    _paused_projects: Callable[[], Collection[str]] | None
    _is_review_active: Callable[[], bool] | None
    _now: Callable[[], datetime]

    def _execution_currently_allowed(self) -> bool:
        return self._execution_allowed is None or self._execution_allowed()

    def _project_review_active(self, project_key: str) -> bool:
        """True iff review work is live for THIS project alone.

        INFRA-342 (project-scoped catch-up eligibility): unlike
        :meth:`review_active` (which answers for the session as a
        whole, and is left unchanged for its existing callers), this
        answers per project so that :meth:`_admission_catchup` can let
        an idle project's pending candidate through while a different
        configured project's reviewer is genuinely busy --
        ``next_releasable_candidate`` and ``release_next_candidate``
        are already project-scoped; this was the one session-wide
        check standing in their way.

        The ``is_review_active`` override, when supplied, has no
        per-project shape of its own -- it is treated as applying to
        EVERY project alike (matching :meth:`review_active`'s own
        semantics), so a test double that forces review "active"
        forces it active for each project this is asked about, and one
        that forces it inactive clears every project.
        """

        if self._is_review_active is not None:
            return self._is_review_active()
        if self.flow.turns.outstanding_wake(project_key) is not None:
            return True
        return self.flow.turns.has_pending_submission(project_key)

    async def _resume_graph_blocked_settlements(self) -> None:
        """Bounded, App-Server-free pass: see :meth:`reopen_if_allowed`."""

        try:
            await self.flow.turns.resume_graph_blocked_settlements(self._projects)
        except Exception as error:
            print(
                f"graph-blocked settlement resume failed: {error}",
                file=sys.stderr,
            )

    async def _release_and_journal_candidate(
        self,
        turns: Any,
        project_key: str,
        expected_event_id: str | None,
    ) -> None:
        """Release ``expected_event_id`` (or whatever is now the oldest
        eligible candidate, pinned to it) through the ordinary delivery
        adapter and journal ``merger.admission_catchup`` exactly once.

        Extracted (INFRA-380 P3, correction 0aa2ab24) so
        :meth:`_admission_catchup`'s owner-only pre-pass -- which never
        opens the App Server -- and its post-open per-project loop
        report identically, through the exact same duck-typed outcome
        handling (Sol correction c90233bb packet 2)."""

        try:
            outcome = await turns.release_next_candidate(
                project_key, expected_event_id=expected_event_id
            )
        except Exception as error:
            self._journal_release_failure(project_key, expected_event_id, error)
            return
        self._journal_release_outcome(project_key, expected_event_id, outcome)

    def _journal_release_step(
        self, project_key: str, event_id: str, step: WakeStepOutcome
    ) -> None:
        """INFRA-283: report the ``deliver`` stage of
        ``MergerTurnService.advance_owned_wake`` exactly as
        :meth:`_release_and_journal_candidate` reports its own release:
        the same ``merger.admission_catchup`` payloads, from the same
        outcome shapes (the step never raises a release failure; it
        returns it as ``failed`` with the exception as ``result``)."""

        if step.action == WAKE_ACTION_FAILED and isinstance(step.result, BaseException):
            self._journal_release_failure(project_key, event_id, step.result)
            return
        if step.result is None:
            # No release was attempted, or it returned ``None`` (held,
            # graph-blocked, raced closed): nothing to report.
            return
        self._journal_release_outcome(project_key, event_id, step.result)

    def _journal_release_failure(
        self,
        project_key: str,
        expected_event_id: str | None,
        error: BaseException,
    ) -> None:
        self._journal(
            "merger.admission_catchup",
            {
                "project_key": project_key,
                "event_id": expected_event_id,
                "delivered": False,
                "reason": f"error:{type(error).__name__}",
            },
        )
        print(
            f"merger admission catch-up release failed for {project_key}: {error}",
            file=sys.stderr,
        )

    def _journal_release_outcome(
        self,
        project_key: str,
        expected_event_id: str | None,
        outcome: object,
    ) -> None:
        if outcome is None:
            # Raced closed between the eligibility check above and this
            # call (e.g. a hold committed in between, or the candidate
            # settled/superseded already) -- nothing was written,
            # nothing to report.
            return
        # Sol correction c90233bb (packet 2): duck-typed, exactly like
        # ``FakeReleaseOutcome``'s own existing "stand-in for the
        # surface MergerSession reads" contract -- ``merger_turns.
        # ReleaseSkipped`` is the only shape with an ``actual_event_id``
        # field, so its presence alone distinguishes "no delivery was
        # attempted; both identities are named, no success claim" from
        # an ordinary ``merger_turns.ReleaseOutcome`` (or any other
        # outcome shape) attempted/released for its OWN ``event_id`` --
        # never this pass's earlier, separately-read eligibility
        # candidate, so a queue race can never create false delivery
        # causation.
        if hasattr(outcome, "actual_event_id"):
            self._journal(
                "merger.admission_catchup",
                {
                    "project_key": project_key,
                    "event_id": getattr(
                        outcome, "expected_event_id", expected_event_id
                    ),
                    "delivered": False,
                    "reason": getattr(outcome, "reason", "candidate_changed"),
                    "actual_event_id": outcome.actual_event_id,
                },
            )
            return
        self._journal(
            "merger.admission_catchup",
            {
                "project_key": project_key,
                "event_id": getattr(outcome, "event_id", expected_event_id),
                "delivered": bool(getattr(outcome, "delivered", False)),
                "reason": getattr(outcome, "reason", None),
            },
        )

    def _paused_project_keys(self) -> frozenset[str] | None:
        # INFRA-342: with no injected callable, read the durable
        # ``project_pauses`` rows through the existing ``ProjectPauses``
        # service on this session's own database -- the daemon
        # composition passes ``database`` already, so a paused project is
        # skipped by the catch-up with no extra wiring. No database at all
        # (a bare test double) means nobody is paused.
        #
        # Sol correction c90233bb (packet 1): a lookup failure (the
        # injected callable or the default durable ``ProjectPauses``
        # read) is UNAVAILABLE, never "empty" -- returning ``frozenset()``
        # here would tell the caller every project is unpaused and let it
        # release a project the operator durably paused. Returns ``None``
        # so :meth:`_admission_catchup` fails closed for this whole pass.
        try:
            if self._paused_projects is not None:
                return frozenset(self._paused_projects())
            if self._database is None or self._events is None:
                return frozenset()
            from hermes_orchestrator.project_pauses import ProjectPauses

            return frozenset(
                ProjectPauses(self._database, events=self._events).paused_projects()
            )
        except Exception as error:
            print(f"paused-projects lookup failed: {error}", file=sys.stderr)
            return None

    def _surface_stalled_wakes(self) -> None:
        """Journal, but never auto-retry, any wake still ``'stalled'``.

        Sol correction 538f1b4e: a wake stalled without a structured
        verdict has exactly one supported live retry -- the explicit
        operator command (``MergerTurnService.retry_stalled_wake`` /
        ``retry_stalled_wakes_for_issue``, wired to the hermes-command
        ``retry`` intent). This startup/intake recovery boundary must
        never infer a verdict or blindly requeue one on the operator's
        behalf: ``recover_outstanding`` above already never touches a
        ``'stalled'`` row -- its release path (``release_next_candidate``)
        only ever reads durably ``'pending'`` rows -- so nothing here
        changes that. This only makes an already-durable stalled wake
        VISIBLE at the one boundary that runs after every restart, so
        it is never silently lost between a crash and an operator's
        next look. Purely observational: read-only, never raises (a
        listing failure is reported to stderr and skipped, matching
        this method's other tolerant failure handling), and journals at
        most once per project per boundary run.
        """

        for project_key in self._projects:
            try:
                stalled = self.flow.turns.stalled_wakes(project_key)
            except Exception as error:
                print(
                    f"stalled wake listing failed for {project_key}: {error}",
                    file=sys.stderr,
                )
                continue
            if not stalled:
                continue
            self._journal(
                "merger.stalled_wakes_outstanding",
                {
                    "project_key": project_key,
                    "event_ids": [event.event_id for event in stalled],
                },
            )

    def _journal(self, event_type: str, payload: dict[str, object]) -> None:
        if self._events is None or self._database is None:
            return
        aggregate_id = ",".join(self._projects)
        with suppress(Exception), self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type=event_type,
                    aggregate_type="merger_session",
                    aggregate_id=aggregate_id,
                    payload=payload,
                ),
            )


class MergerSession(OwnerFreeReviewWork):
    """Idempotent owner of one daemon's Codex App Server connection.

    ``flow.rpc`` is used only through its ``start``/``close``/
    ``notifications`` surface (duck-typed, so a fake stands in for tests);
    ``review_active`` reads only through ``flow.turns`` (also overridable
    for tests via ``is_review_active``). Every public method is safe to
    call repeatedly: opening an already-open session and releasing an
    already-released one are both no-ops.
    """

    def __init__(
        self,
        flow: MergeFlow,
        projects: Sequence[str],
        *,
        events: EventStore | None = None,
        database: Database | None = None,
        listener_factory: ListenerFactory | None = None,
        is_review_active: Callable[[], bool] | None = None,
        execution_allowed: Callable[[], bool] | None = None,
        paused_projects: Callable[[], Collection[str]] | None = None,
        catchup_interval: float = 60.0,
        now: Callable[[], datetime] | None = None,
        open_thread_in_desktop: Callable[..., Awaitable[None]] | None = None,
    ) -> None:
        self.flow = flow
        self._projects = tuple(projects)
        self._events = events
        self._database = database
        self._listener_factory = listener_factory
        self._is_review_active = is_review_active
        # INFRA-380 (rows D/E): the one orchestrator operation that makes
        # the desktop rebuild a thread's history -- injectable so a test
        # can record/script it without touching ``codex_desktop_ipc``;
        # ``None`` (every production caller today) lazily imports the
        # real ``codex_desktop_ipc.open_thread_in_desktop``. See
        # :meth:`_attempt_owner_snapshot_recovery`.
        self._open_thread_in_desktop = open_thread_in_desktop
        self._open = False
        self._listener: asyncio.Task[None] | None = None
        # INFRA-330: optional so every existing caller (none of which
        # know about the durable system gate) keeps today's behavior --
        # ``None`` means execution is always allowed, matching
        # ``system_winddown.execution_allowed`` itself. When supplied
        # and held at startup, execution-capable recovery (opening the
        # App Server, resuming settlements, recovering outstanding
        # wakes) is deferred rather than run inspection-only; see
        # :meth:`startup` and :meth:`reopen_if_allowed`.
        self._execution_allowed = execution_allowed
        self._startup_pending = False
        self._pending_merges_checked_at: datetime | None = None
        # INFRA-342: optional, same shape as ``scheduler.Scheduler``'s
        # own ``paused_projects`` (``runtime.project_pauses.
        # paused_projects``) -- ``None`` means no project is ever
        # skipped by THIS read, matching today's behavior.
        #
        # Sol correction 22cc6aa7: this is an OPTIMIZATION ONLY, never
        # the authority -- ``CodexMerger.register_wake`` (the shared
        # claim boundary every release path, including this catch-up's
        # own ``MergerTurnService.release_next_candidate`` call, funnels
        # through) enforces the durable ``project_pauses`` row itself,
        # on its own claim transaction, exactly like the durable system
        # hold. Skipping a known-paused project here just avoids the
        # pointless work of opening the App Server and attempting a
        # release that would be refused anyway; a pause that commits
        # AFTER this read (and before the real claim) is still honored,
        # because ``register_wake`` re-checks it on its own connection.
        self._paused_projects = paused_projects
        self._catchup_interval = timedelta(seconds=catchup_interval)
        self._now = now or (lambda: datetime.now(UTC))
        # INFRA-342: durable-free by design -- the fact that matters
        # (a wake row is durably ``pending``) already lives in
        # ``wake_deliveries``; this in-memory map only paces how often
        # an already-known-pending project is re-probed, so losing it
        # on restart just means the next tick retries immediately
        # rather than waiting out a partial interval, never a missed
        # or duplicated release.
        self._last_catchup_at: dict[str, datetime] = {}

    @property
    def is_open(self) -> bool:
        """Report whether the session currently holds the App Server lease."""

        return self._open

    def review_active(self) -> bool:
        """True iff SQLite shows outstanding review work for any project.

        No RPC, no model call: "active" is either a delivered/admitted
        wake (``MergerTurnService.outstanding_wake``) or a durable
        ``submitted_verdicts`` row still in state ``'submitted'``
        (``MergerTurnService.has_pending_submission``).

        INFRA-223: both helpers repair their own durable state before
        answering -- ``outstanding_wake`` retires a settled or superseded
        wake, and ``has_pending_submission`` settles a submission whose
        own wake and own review are already terminal -- so a purely
        historical row can no longer report live review work and hold
        the pinned Sol transcript open behind an App Server.
        """

        if self._is_review_active is not None:
            return self._is_review_active()
        for project_key in self._projects:
            if self.flow.turns.outstanding_wake(project_key) is not None:
                return True
            if self.flow.turns.has_pending_submission(project_key):
                return True
        return False

    async def open(
        self, reason: str, *, projects: Sequence[str] | None = None
    ) -> bool:
        """Start the App Server and the listener; idempotent, fails closed.

        Returns ``False`` without journaling anything when the App Server
        itself cannot start; a per-project channel failure is logged to
        stderr but never blocks opening (matching ``_start_merge_flow``'s
        existing tolerance).

        INFRA-187: each project is ensured through
        ``CodexMerger.ensure_thread_owner_aware`` rather than
        ``ensure_thread`` directly, so an already-``ready`` owner-backed
        channel is never re-probed by this bounded connection's own
        standalone ``thread/read`` (see that method's docstring) --
        the same fix ``cli.py``'s ``_start_merge_flow`` applies on the
        CLI path.

        ``projects`` (INFRA-366, Merger correction 9837c49e): optional,
        defaults to every configured project (today's behavior, unchanged
        for every existing caller -- ``startup``/``reopen_if_allowed`` via
        :meth:`_recover`). :meth:`_admission_catchup` passes the narrower
        subset it actually means to act on this pass, so a project this
        connection has nothing to do for (e.g. one still durably backed
        off) is never probed, never named in the ``merger.session_opened``
        journal, and never contributes a "channel ... unavailable" stderr
        line for work this open was never for. ``self._open``/the
        listener/the journal itself are unaffected -- this only narrows
        the owner-aware ensure loop, exactly the smallest change that
        closes the gap; the session's open/closed state stays session-
        wide, as it already was.
        """

        if self._open:
            return True
        # INFRA-330: authoritative on its own -- every caller today
        # (``startup``/``reopen_if_allowed`` via ``_recover``) already
        # checks ``execution_allowed`` before calling in, but this
        # refusal means ``reconcile`` (or any future caller) can never
        # open a fresh App Server connection while the durable system
        # gate is held, even if that check is ever skipped upstream.
        if not self._execution_currently_allowed():
            return False
        try:
            await self.flow.rpc.start()
        except Exception as error:
            print(f"codex app-server unavailable: {error}", file=sys.stderr)
            return False
        # INFRA-401: PROJECT-SCOPED, not the key-less attribute. A routed
        # multi-runtime delivery answers ``_owner_start`` with ``None``
        # whenever more than one distinct desktop starter exists (it has
        # no honest key-less answer), and a ``None`` probe sends
        # ``ensure_thread_owner_aware`` down the standalone
        # ``ensure_thread`` -> ``_resume_current`` path, which DOES still
        # mark the channel ``uncertain`` on any read failure -- the exact
        # every-tick flip this session's fix exists to stop. The helper is
        # the one every other project-scoped caller already uses.
        from hermes_orchestrator.merge_flow import owner_start_for

        delivery = getattr(self.flow, "delivery", None)
        scope = self._projects if projects is None else tuple(projects)
        for project_key in scope:
            try:
                await self.flow.merger.ensure_thread_owner_aware(
                    project_key,
                    owner_probe=owner_start_for(delivery, project_key),
                )
            except Exception as error:
                print(
                    f"merger channel for {project_key} unavailable: {error}",
                    file=sys.stderr,
                )
        self._open = True
        self._listener = asyncio.create_task(self._listen())
        self._journal(
            "merger.session_opened",
            {"reason": reason, "projects": list(scope)},
        )
        return True

    async def release(self, reason: str) -> None:
        """Stop the listener and close the App Server; idempotent.

        Called from inside the listener task itself (the terminal-idle
        hook), cancelling and awaiting that same task would deadlock, so
        this only cancels+awaits the listener when it is a *different*
        task; the RPC close still runs inline, which unblocks the
        listener's own ``notifications()`` iteration so it returns on its
        own right after this call.
        """

        if not self._open:
            return
        self._open = False
        listener, self._listener = self._listener, None
        if listener is not None and listener is not asyncio.current_task():
            listener.cancel()
            with suppress(asyncio.CancelledError):
                await listener
        await self.flow.rpc.close()
        self._journal("merger.session_released", {"reason": reason})

    async def reconcile(self, reason: str) -> None:
        """Open when work is active and closed; release when it is not.

        Never raises: every failure is contained and reported to stderr,
        since this runs from the unattended maintenance tick and from
        inside the listener task.
        """

        # Sol correction a79e9e29: reconcile is release-only, so nothing
        # about review status is consulted here -- an open helper is
        # released regardless of whether a status lookup would succeed.
        try:
            if (
                self._open
                and self._listener is not None
                and self._listener.done()
                and self._listener is not asyncio.current_task()
            ):
                # The App Server connection ended on its own (child exit
                # or protocol failure): the listener finished while the
                # session still believed it was open. Release first so a
                # still-active review reopens a fresh connection below
                # instead of staying stuck on a dead one.
                await self.release("connection_ended")
            # INFRA-223 (generation-130 ownership recurrence, superseding
            # correction): the daemon never keeps a persistent helper
            # attached to the Sol transcript. Outstanding review work is
            # NOT a reason to open -- a delivered wake is Sol's to review
            # in the Codex app, which must remain the visible owner of the
            # idle task. The only bounded opens are ``startup`` and
            # ``reopen_if_allowed`` (recover, then release); this boundary
            # only ever releases -- and INFRA-330's own guard inside
            # :meth:`open` refuses even that if it were ever called while
            # the durable system gate is held.
            if self._open:
                await self.release(reason)
        except Exception as error:
            print(f"merger session reconcile failed: {error}", file=sys.stderr)

    async def startup(self) -> None:
        """Startup recovery: open, resume settlements, recover, then settle.

        INFRA-330: this is the execution-capable half -- it opens the
        App Server, resumes settlements, recovers outstanding wakes and
        releases queued candidates. It runs only while
        ``execution_allowed`` says so (``None`` means always). While the
        durable system gate is held, no App Server is opened and no
        recovery/release runs; this is startup's own passive
        reconciliation -- there is no DB-only work to do beyond that, so
        it journals ``system.inspection_only`` for this component and
        remembers the deferred startup for :meth:`reopen_if_allowed` to
        run later, exactly once, without a daemon restart.
        """

        if not self._execution_currently_allowed():
            self._startup_pending = True
            self._journal(INSPECTION_ONLY_EVENT, {"component": "merger_session"})
            return
        await self._recover("startup_recovery", "startup")

    async def reopen_if_allowed(self) -> bool:
        """Run the deferred execution-capable startup exactly once, then
        a bounded pending-admission catch-up and the bounded
        graph-blocked resettlement pass every tick.

        INFRA-330: called from the daemon's maintenance tick every pass
        alongside its own ``execution_allowed`` re-check, so an explicit
        ``system-resume`` reopens reviewer startup/recovery on the very
        next tick with no daemon restart. The deferred-startup half
        returns ``False`` when no startup is pending, or the gate is
        still held; the pending flag is cleared before recovery runs,
        so a second call -- even one racing the same tick -- does
        nothing. Existing callers/tests keep today's return semantics:
        ``True`` only when the deferred startup itself ran.

        INFRA-342: when the deferred startup does NOT run this tick
        (nothing pending, or the very first tick that just ran it),
        this also runs :meth:`_admission_catchup` -- never in the same
        tick as the deferred startup, since that already just opened,
        recovered, and released.

        Sol correction 616bccca (packet 2): AFTER that deferred-startup
        (and admission catch-up) work, this same per-tick call is also
        the daemon's live production continuation for a delivered wake
        whose submitted verdict is stuck ``"admission_race"`` on a
        graph readiness refusal (see ``MergerTurnService.
        resume_graph_blocked_settlements``) -- ``recover_outstanding``/
        ``resume_settlements`` only ever run at startup or an explicit
        intake boundary, so without this, nothing periodically
        re-checks a wake like that while the daemon keeps running. That
        settlement path never pulls the Merger's reviewer thread (the
        durable ``submitted_verdicts`` row is the only verdict source,
        exactly as every other settlement here), so it needs no live
        App Server connection -- unlike :meth:`_recover`, this bounded
        call never opens or releases the session. It runs whenever the
        durable system gate is open, independently of whether a
        startup was pending or an admission catch-up ran; it never
        raises (contained and reported to stderr, matching
        :meth:`reconcile`'s own tolerance), since it runs unattended
        from the maintenance tick.
        """

        ran_startup = False
        if self._startup_pending and self._execution_currently_allowed():
            self._startup_pending = False
            await self._recover("resume_recovery", "resume")
            ran_startup = True
        if self._execution_currently_allowed():
            if not ran_startup:
                await self._admission_catchup()
            await self._resume_graph_blocked_settlements()
            await self._resume_pending_merges()
        return ran_startup

    async def _resume_pending_merges(self) -> None:
        """INFRA-403: the per-tick convergence of a merge whose call's
        outcome is not known yet -- one pull-request read per waiting
        review, at most every :data:`MERGE_CONVERGENCE_INTERVAL`, never a
        sleep. App-Server-free and contained like the pass above. (The
        seat driver needs no such pass: its per-tick settlement sweep
        already re-drives a waiting settlement, see
        :meth:`SeatReviewDriver._settlements_step`.)"""

        now = self._now()
        checked_at = self._pending_merges_checked_at
        if checked_at is not None and now - checked_at < MERGE_CONVERGENCE_INTERVAL:
            return
        self._pending_merges_checked_at = now
        for project_key in self._projects:
            try:
                await self.flow.reviews.resume_pending_merges(project_key)
            except Exception as error:
                print(
                    f"pending merge convergence failed for {project_key}: {error}",
                    file=sys.stderr,
                )

    async def _admission_catchup(self) -> None:
        """Bounded catch-up for an ordinary durably ``pending`` wake.

        INFRA-342: the production defect this closes is narrow --
        ``reconcile`` is release-only (Sol correction a79e9e29) and
        ``reopen_if_allowed``'s own recovery runs at most once per
        deferred startup, so a candidate that was ``pending`` while the
        reviewer was active is never revisited once the reviewer goes
        idle, short of an operator's explicit retry or a daemon
        restart. This pass runs on every maintenance tick and opens
        (bounded, exactly like :meth:`_recover`) ONLY when every one of
        these holds:

        * execution is allowed (the durable system gate is open);
        * the session is not already open (an actually active reviewer
          already owns whatever connection is open);
        * for EACH project considered below,
          :meth:`_project_review_active` is False for THAT project
          (no delivered/admitted wake, no pending submission for it --
          this never disturbs a genuinely active reviewer). This is
          evaluated per project, not session-wide: an active reviewer
          in one project never suppresses an otherwise eligible
          candidate in another (INFRA-342 project-scoped catch-up
          eligibility);
        * at least one non-paused, per-project-eligible project has a
          candidate
          ``flow.merger.next_releasable_candidate(project)`` answers
          (``None`` while that project's reviewer is still held, per
          :meth:`CodexMerger.next_releasable_candidate`'s own
          one-candidate-at-a-time fence -- this pass never second-
          guesses that answer); and
        * that project's own catch-up rate limit permits (see
          ``_catchup_interval`` / ``_last_catchup_at`` above).

        A no-work pass opens nothing and journals nothing. Otherwise
        this opens once, then for each eligible project calls
        ``flow.turns.release_next_candidate`` -- the SAME ordinary
        candidate-order release ``recover_outstanding`` already uses,
        so exact-once claiming, admission, and any resource-conflict
        refusal are entirely the existing delivery adapter's concern --
        and journals ``merger.admission_catchup`` once per project with
        that candidate's ``event_id`` and the outcome's own
        ``reason`` (``delivered`` / ``task_active`` /
        ``admission_pending`` / ``admission_uncertain`` / any other
        reason the adapter reports), taken verbatim -- never inferred,
        never retried within this same pass. The connection is always
        released again in a ``finally``, whether or not anything was
        delivered: a delivered/admitted wake is Sol's to review in the
        Codex app (INFRA-223), never a reason for this bounded helper
        to stay attached.

        Sol correction c90233bb:

        * (packet 1) a pause-read failure (:meth:`_paused_project_keys`
          returning ``None``) aborts this WHOLE pass before opening or
          releasing anything -- it is never treated as "nothing is
          paused". The pending row(s) are untouched and no
          ``_last_catchup_at`` stamp advances, so a later tick retries.
        * (packet 2) this pass's own eligibility read and
          ``release_next_candidate``'s independent one can disagree (the
          oldest pending candidate changed in between). ``release_next_
          candidate`` is called with ``expected_event_id`` pinned to
          THIS read's event, and the journal always names the identity
          the *outcome* reports -- a :class:`~hermes_orchestrator.
          merger_turns.ReleaseSkipped` names both ids with no success
          claim, never the eligibility read's id treated as delivered.

        Sol correction 22cc6aa7 (INFRA-342): the ``project_pauses`` read
        (:meth:`_paused_project_keys`) this pass takes above is a
        pre-open OPTIMIZATION only, never the authority -- a pause that
        commits after this read but before ``release_next_candidate``
        reaches ``CodexMerger.register_wake``'s own claim transaction is
        still honored there, exactly like the durable system hold. So
        the journal stays truthful even when this optimization is
        stale: the outcome's own ``reason`` -- taken verbatim, per
        above -- reports ``project_paused`` with ``delivered: false``
        in that race, never a success this pre-open snapshot alone
        would have predicted.
        """

        if not self._execution_currently_allowed():
            return
        if self._open:
            return
        merger = self.flow.merger
        turns = self.flow.turns
        now = self._now()
        paused = self._paused_project_keys()
        if paused is None:
            # Sol correction c90233bb (packet 1): the durable pause state
            # could not be established for this pass -- fail closed for
            # EVERY project rather than mapping the failure to "nothing
            # is paused". Abort quietly before opening the App Server or
            # releasing anything; the pending row(s) stay exactly as they
            # are (no ``_last_catchup_at`` stamp advanced) so a later
            # maintenance tick retries this same bounded lookup.
            return
        due: list[tuple[str, object]] = []
        for project_key in self._projects:
            if project_key in paused:
                continue
            # INFRA-342 (project-scoped catch-up eligibility): skip THIS
            # project only when ITS OWN review work is live -- a busy
            # reviewer in one project must never block an otherwise
            # eligible pending candidate in another. Same-project
            # ordering is unaffected: ``next_releasable_candidate`` and
            # ``release_next_candidate`` are already project-scoped, so
            # this is simply the narrower replacement for the old
            # session-wide ``review_active()`` early return.
            if self._project_review_active(project_key):
                continue
            last = self._last_catchup_at.get(project_key)
            clamped = last is not None and (now - last) < self._catchup_interval
            if clamped:
                # INFRA-380 row E: the ordinary per-project cadence
                # yields to the channel recovery gate's own exponential
                # schedule, but ONLY for a channel currently streaking
                # ``owner_stale_entry``/``owner_unreadable`` -- never for
                # any other reason, so an ordinary pending candidate
                # keeps its unrelated 60s pace exactly as before. Cheap
                # pre-check first: a channel that has never recorded
                # such a failure (``last_delivery_failure_at`` unset) is
                # not worth the extra probe below -- every existing
                # project/test that never touches that column takes the
                # SAME early ``continue`` as before this feature existed.
                try:
                    channel_for_clamp = merger.read_channel(project_key)
                except Exception:
                    channel_for_clamp = None
                if (
                    channel_for_clamp is None
                    or getattr(channel_for_clamp, "state", None) != "ready"
                    or getattr(channel_for_clamp, "last_delivery_failure_at", None)
                    is None
                ):
                    continue
            try:
                event = merger.next_releasable_candidate(project_key)
            except Exception as error:
                print(
                    "merger admission catch-up eligibility check failed "
                    f"for {project_key}: {error}",
                    file=sys.stderr,
                )
                continue
            if event is None:
                continue
            if clamped:
                # Now that the exact candidate is known, confirm the
                # accurate (durable, streak-aware) reason before ever
                # letting this project bypass its own clamp -- the
                # cheap pre-check above is advisory only.
                expected_event_id = getattr(event, "event_id", None)
                streak_reason = None
                if isinstance(expected_event_id, str) and expected_event_id:
                    streak_reason = self._owner_stale_streak_reason(
                        project_key, expected_event_id, channel_for_clamp
                    )
                if streak_reason is None:
                    continue
            due.append((project_key, event))
        if not due:
            return
        # INFRA-366 (Merger correction 9837c49e): before ever deciding to
        # open the App Server, exclude a due project whose channel is
        # durably ``uncertain`` and still inside its recovery backoff
        # window (:meth:`_channel_recovery_gate`) -- a purely advisory
        # pre-open read, exactly like the pause read above, never the
        # authority. Without this, every maintenance tick past the
        # (unrelated) catch-up interval but still inside an unchanged,
        # durable recovery backoff would start and close an App Server
        # helper, repeat the "merger channel ... unavailable" stderr
        # line, and journal a ``merger.session_opened``/``merger.
        # session_released`` pair, for a channel this pass already knows
        # it may not touch yet. The post-open per-project loop below
        # still re-reads the channel and re-runs this same gate
        # atomically before ever attempting recovery -- that re-read
        # stays the authoritative one, unchanged; this is only the cheap
        # filter that decides whether to open AT ALL, and for which
        # projects.
        actionable: list[tuple[str, object]] = []
        for project_key, event in due:
            try:
                channel = merger.read_channel(project_key)
            except Exception:
                # An advisory read failure never excludes a project --
                # the post-open loop performs the SAME read again and is
                # where a genuine failure is reported (once, not twice).
                actionable.append((project_key, event))
                continue
            channel_state = getattr(channel, "state", None)
            if channel is not None and channel_state == "uncertain":
                thread_id = getattr(channel, "thread_id", None)
                generation = getattr(channel, "generation", None)
                if (
                    isinstance(thread_id, str)
                    and thread_id
                    and isinstance(generation, int)
                ):
                    eligible_at = self._channel_recovery_gate(
                        project_key, thread_id=thread_id, generation=generation
                    )
                    if eligible_at is not None and self._now() < eligible_at:
                        # Still durably backed off for this EXACT channel
                        # identity: excluded from this pass entirely,
                        # before ever opening. ``_last_catchup_at`` is
                        # deliberately left untouched (it is only ever
                        # advanced for a project this pass actually
                        # acted on, below) so a later tick cheaply
                        # re-checks this same durable timestamp rather
                        # than waiting out an unrelated interval on top
                        # of it.
                        continue
            elif channel is not None and channel_state == "ready":
                # INFRA-380 row D: the SAME advisory pre-open exclusion,
                # for a channel that was never marked uncertain but
                # whose oldest pending candidate durably streaks
                # ``owner_stale_entry``/``owner_unreadable``. The
                # post-open loop below re-reads and re-decides this
                # exact same question authoritatively; this only avoids
                # opening at all for a project still inside this
                # streak's own backoff window.
                expected_event_id = getattr(event, "event_id", None)
                streak_reason = None
                if isinstance(expected_event_id, str) and expected_event_id:
                    streak_reason = self._owner_stale_streak_reason(
                        project_key, expected_event_id, channel
                    )
                if streak_reason is not None:
                    thread_id = getattr(channel, "thread_id", None)
                    generation = getattr(channel, "generation", None)
                    if (
                        isinstance(thread_id, str)
                        and thread_id
                        and isinstance(generation, int)
                    ):
                        eligible_at = self._channel_recovery_gate(
                            project_key, thread_id=thread_id, generation=generation
                        )
                        if eligible_at is not None and self._now() < eligible_at:
                            continue
            actionable.append((project_key, event))
        if not actionable:
            return

        # INFRA-380 (P3, correction 0aa2ab24): a ready channel's own
        # owner-snapshot stale-streak recovery
        # (:meth:`_attempt_owner_snapshot_recovery`) composes entirely
        # over the owner IPC surface and needs no App Server at all --
        # decide and run it here, on each such project, BEFORE
        # ``self.open`` ever calls ``flow.rpc.start()``, so a down or
        # unavailable App Server can never make this recovery -- or the
        # delivery it unblocks -- unreachable for the rest of this
        # pass. Every OTHER actionable project (an uncertain channel
        # needing its guarded reconcile, or an ordinary ready-but-not-
        # streaking channel) is untouched here and handled exactly as
        # before, in the post-open loop below, scoped to `remaining`.
        remaining: list[tuple[str, object]] = []
        for project_key, event in actionable:
            try:
                channel = merger.read_channel(project_key)
            except Exception:
                # An advisory read failure never excludes a project --
                # the post-open loop performs the SAME read again and is
                # where a genuine failure is reported (once, not twice).
                remaining.append((project_key, event))
                continue
            if getattr(channel, "state", None) != "ready":
                remaining.append((project_key, event))
                continue
            expected_event_id = getattr(event, "event_id", None)
            streak_reason = None
            if isinstance(expected_event_id, str) and expected_event_id:
                streak_reason = self._owner_stale_streak_reason(
                    project_key, expected_event_id, channel
                )
            if streak_reason is None:
                remaining.append((project_key, event))
                continue
            recovery_thread_id = getattr(channel, "thread_id", None)
            recovery_generation = getattr(channel, "generation", None)
            if not (
                isinstance(recovery_thread_id, str)
                and recovery_thread_id
                and isinstance(recovery_generation, int)
            ):
                # Nothing to pin a CAS to (e.g. a bare test double with
                # no ``generation``) -- never guessed; leave this
                # project for the unchanged post-open path below.
                remaining.append((project_key, event))
                continue
            # Recorded before the attempt (success, refusal, or
            # exception alike) so a failing project is retried at its
            # own next eligible tick, never on every tick -- exactly
            # the same bookkeeping the post-open loop below applies to
            # every OTHER project it handles.
            self._last_catchup_at[project_key] = now
            recovered = await self._attempt_owner_snapshot_recovery(
                project_key,
                thread_id=recovery_thread_id,
                generation=recovery_generation,
                trigger_reason=streak_reason,
            )
            if not recovered:
                # Backed off, refused, or erroring -- the recovery
                # attempt (or the silent backoff window) already
                # reported everything there is to report; the queued
                # wake stays untouched, and the App Server is never
                # opened for this project this pass.
                continue
            await self._release_and_journal_candidate(
                turns, project_key, expected_event_id
            )
        # INFRA-404: publication is GitHub + SQLite only, so it runs
        # BEFORE the App Server is opened. A candidate whose pull-request
        # slot has freed is published right here even when Codex is
        # unreachable; a project whose candidates ALL still wait for the
        # slot is dropped from this pass, so an open pull request never
        # costs a session open/release pair per interval.
        still_waits = getattr(turns, "publication_still_waits", None)
        if still_waits is not None:
            unpublished = remaining
            remaining = []
            for project_key, event in unpublished:
                # Stamped BEFORE the step, for the same reason the two
                # loops around it stamp before their attempt: this walk
                # costs a GitHub read and a wake write, so it is paced by
                # ``_catchup_interval`` whatever the answer. Stamping only
                # on ``True`` paced the "still waiting" answer but left the
                # other one to re-run on every 30s tick, because a project
                # that answers ``False`` goes on to ``open()`` below, which
                # returns early whenever the App Server is unreachable --
                # the steady state here -- so the stamp was never reached.
                self._last_catchup_at[project_key] = now
                try:
                    waiting = (await still_waits(project_key)) is True
                except Exception as error:
                    print(
                        "merger admission catch-up publication step failed "
                        f"for {project_key}: {error}",
                        file=sys.stderr,
                    )
                    waiting = False
                if not waiting:
                    remaining.append((project_key, event))
        if not remaining:
            return
        opened = await self.open(
            "admission_catchup", projects=[project_key for project_key, _ in remaining]
        )
        if not opened:
            return
        try:
            for project_key, event in remaining:
                # Recorded before the attempt (success, refusal, or
                # exception alike) so a failing project is retried at
                # its own next eligible tick, never on every tick.
                self._last_catchup_at[project_key] = now
                expected_event_id = getattr(event, "event_id", None)
                # INFRA-366: a durable wake is due, but delivery through
                # the ordinary path below would just report
                # ``channel_unavailable`` again -- the same incident
                # this closes -- while the channel is durably
                # ``uncertain``. Reconcile it, through the EXISTING
                # guarded owner/auth/identity recovery, BEFORE any
                # delivery attempt; a channel read as anything else
                # (``None``, ``ready``, ``configuring``, ...) is left
                # entirely to the unchanged delivery adapter below, and
                # never touched by this recovery pass.
                channel = None
                try:
                    channel = merger.read_channel(project_key)
                except Exception as error:
                    print(
                        "merger channel read failed for "
                        f"{project_key} during admission catch-up: {error}",
                        file=sys.stderr,
                    )
                channel_state = getattr(channel, "state", None)
                if channel is not None and channel_state == "uncertain":
                    recovery_thread_id = getattr(channel, "thread_id", None)
                    recovery_generation = getattr(channel, "generation", None)
                    if (
                        isinstance(recovery_thread_id, str)
                        and recovery_thread_id
                        and isinstance(recovery_generation, int)
                    ):
                        recovered = await self._attempt_channel_recovery(
                            project_key,
                            thread_id=recovery_thread_id,
                            generation=recovery_generation,
                        )
                        if not recovered:
                            # Backed off, refused (every
                            # ``ChannelRecoveryRefused`` reason honored,
                            # zero writes beyond the recovery journal),
                            # or erroring -- never attempt delivery
                            # against a channel already known uncertain
                            # this tick; the recovery attempt (or the
                            # silent backoff window) already reported
                            # everything there is to report.
                            continue
                    # Else: this channel names nothing recovery could
                    # pin a CAS to (e.g. a bare test double with no
                    # ``generation``) -- never guessed; fall through to
                    # the unchanged delivery adapter below, exactly as
                    # before this feature existed.
                elif channel is not None and channel_state == "ready":
                    # INFRA-380 rows D/E: the channel itself is fine,
                    # but the durable record for THIS exact candidate
                    # shows the owner-only path is stuck on a transient,
                    # unreadable/stale native snapshot (S1's
                    # ``owner_unreadable``/``owner_stale_entry``) rather
                    # than a real exact-turn ambiguity. This is the
                    # SAME check the pre-open pass above already made
                    # for this exact project; it is ``None`` here unless
                    # that pass left this project in `remaining` for
                    # lacking a pinnable identity. Recover once, through
                    # the owner IPC surface alone (never the App Server
                    # / ``thread/resume``), BEFORE the ordinary delivery
                    # attempt below.
                    streak_reason = None
                    if isinstance(expected_event_id, str) and expected_event_id:
                        streak_reason = self._owner_stale_streak_reason(
                            project_key, expected_event_id, channel
                        )
                    if streak_reason is not None:
                        recovery_thread_id = getattr(channel, "thread_id", None)
                        recovery_generation = getattr(channel, "generation", None)
                        if (
                            isinstance(recovery_thread_id, str)
                            and recovery_thread_id
                            and isinstance(recovery_generation, int)
                        ):
                            recovered = await self._attempt_owner_snapshot_recovery(
                                project_key,
                                thread_id=recovery_thread_id,
                                generation=recovery_generation,
                                trigger_reason=streak_reason,
                            )
                            if not recovered:
                                # Backed off, refused (still active,
                                # uncertain, held, drifted, or still
                                # unreadable/stale after the refresh),
                                # or erroring -- never attempt delivery
                                # this tick; the recovery attempt (or
                                # the silent backoff window) already
                                # reported everything there is to
                                # report. The queued wake stays
                                # untouched; a later successful recovery
                                # drains it without a restart.
                                continue
                        # Else: nothing to pin a CAS to -- never
                        # guessed; fall through to the unchanged
                        # delivery adapter below.
                await self._release_and_journal_candidate(
                    turns, project_key, expected_event_id
                )
        finally:
            await self.release("admission_catchup_complete")

    async def _attempt_channel_recovery(
        self, project_key: str, *, thread_id: str, generation: int
    ) -> bool:
        """Attempt the EXISTING guarded ``uncertain -> ready`` reconcile
        for one project's channel, honoring durable bounded backoff.

        Called only from :meth:`_admission_catchup`, only when a pending
        wake is due for this project, its channel is durably
        ``uncertain`` (INFRA-366), AND that channel names a usable
        ``(thread_id, generation)`` identity to pin the recovery's CAS
        to. This is never a second scheduler and never a standing
        recovery registry: it reuses the exact App Server connection
        :meth:`_admission_catchup` already opened (``self.open`` above
        it in the call stack) for its own delivery attempt -- never a
        second owner -- and the exact same guarded composition the
        operator's ``merger-channel-reconcile`` CLI drives,
        ``MergerTurnService.reconcile_uncertain_channel`` ->
        ``CodexMerger.resolve_uncertain_channel``: owner-routed
        activity, live ChatGPT auth, exact thread/generation/model/
        provider compare-and-set, and the existing lease/candidate
        consistency and outstanding-verdict checks. It never creates or
        replaces a task and never marks a channel uncertain itself.

        Returns ``True`` only when the channel is now ``ready`` -- the
        caller then runs the ordinary release in THIS SAME tick, so a
        durable pending candidate reaches its recovered Merger without
        a daemon restart or an operator's CLI. Returns ``False`` on a
        still-pending backoff window (nothing attempted, nothing
        journaled -- the durable suppression of tick-by-tick noise),
        every typed :class:`~hermes_orchestrator.codex_merger.
        ChannelRecoveryRefused` reason, a compare-and-set drift
        (:class:`~hermes_orchestrator.codex_merger.StaleChannelError`,
        whose ``.reason`` is ``cas_drift``), or any other exception --
        none of these ever attempt delivery this tick.
        """

        eligible_at = self._channel_recovery_gate(
            project_key, thread_id=thread_id, generation=generation
        )
        if eligible_at is not None and self._now() < eligible_at:
            return False
        expected_held_event_id, held_event_ambiguous = self._held_event_for_channel(
            project_key, thread_id, generation
        )
        if held_event_ambiguous:
            # Fail closed: more than one delivered/admitted wake is
            # bound to this exact thread/generation, an invariant
            # violation this recovery must never guess through by
            # exempting an arbitrary one of them. Refuse before ever
            # contacting the provider -- zero writes beyond this
            # journal, exactly like every other typed refusal.
            self._journal_channel_recovery_attempt(
                project_key,
                thread_id=thread_id,
                generation=generation,
                outcome="refused",
                reason="held_event_ambiguous",
            )
            return False
        try:
            await self.flow.turns.reconcile_uncertain_channel(
                project_key,
                expected_thread_id=thread_id,
                expected_generation=generation,
                expected_held_event_id=expected_held_event_id,
            )
        except ChannelRecoveryRefused as error:
            self._journal_channel_recovery_attempt(
                project_key,
                thread_id=thread_id,
                generation=generation,
                outcome="refused",
                reason=error.reason,
            )
            return False
        except Exception as error:
            reason = getattr(error, "reason", None)
            if isinstance(reason, str) and reason:
                # e.g. ``StaleChannelError.reason == "cas_drift"``: a
                # typed refusal this method did not itself raise but
                # still names truthfully, never folded into a generic
                # ``error:`` bucket.
                self._journal_channel_recovery_attempt(
                    project_key,
                    thread_id=thread_id,
                    generation=generation,
                    outcome="refused",
                    reason=reason,
                )
                return False
            self._journal_channel_recovery_attempt(
                project_key,
                thread_id=thread_id,
                generation=generation,
                outcome="error",
                reason=f"error:{type(error).__name__}",
            )
            print(
                f"merger channel recovery failed for {project_key}: {error}",
                file=sys.stderr,
            )
            return False
        self._journal_channel_recovery_attempt(
            project_key,
            thread_id=thread_id,
            generation=generation,
            outcome="recovered",
            reason=None,
        )
        return True

    def _last_owner_delivery_outcome(
        self, project_key: str, event_id: str
    ) -> tuple[str | None, str | None]:
        """The most recently journaled ``wake_admission.*`` delivery-
        outcome event for this EXACT candidate (INFRA-380), read
        straight from the durable ``wake_delivery`` aggregate
        (``merge_flow.wake_admission_journal``'s own ``aggregate_id =
        wake:<project>:<event_id>``) -- never from memory. Returns
        ``(event_type, reason)``, either element ``None`` when no such
        event exists, the row is unreadable, or ``reason`` is absent/
        not a string.
        """

        if self._database is None:
            return None, None
        row = self._database.execute(
            "SELECT event_type, payload_json FROM events "
            "WHERE aggregate_type = 'wake_delivery' AND aggregate_id = ? "
            "ORDER BY sequence DESC LIMIT 1",
            (f"wake:{project_key}:{event_id}",),
        ).fetchone()
        if row is None:
            return None, None
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError):
            return None, None
        if not isinstance(payload, dict):
            return None, None
        reason = payload.get("reason")
        return row["event_type"], reason if isinstance(reason, str) else None

    def _owner_stale_streak_reason(
        self, project_key: str, event_id: str, channel: object
    ) -> str | None:
        """The durable reason naming a CURRENT ``owner_stale_entry``/
        ``owner_unreadable``/``admission_identity_ambiguous`` streak on
        this otherwise-``ready`` channel (INFRA-380 rows D/E; the third
        reason is packet 5's ``codex_queue.ADMISSION_IDENTITY_
        AMBIGUOUS``, see :data:`_ADMISSION_IDENTITY_AMBIGUOUS`), or
        ``None`` when nothing here warrants :meth:`_attempt_owner_
        snapshot_recovery`.

        Two independent durable facts must agree -- never memory alone:
        the channel's own ``last_delivery_failure_at`` stamp (written
        only by ``CodexMerger.record_delivery_failure`` for the EXACT
        channel identity invoked), and this EXACT candidate's own most
        recently journaled delivery outcome
        (:meth:`_last_owner_delivery_outcome`) naming one of these two
        transient reasons.

        A channel this recovery already fixed is never re-recovered
        just because an OLDER candidate's own historical record still
        says stale: when the last journaled recovery for this exact
        ``(thread_id, generation)`` succeeded (``outcome ==
        "recovered"``) AT OR AFTER the channel's ``last_delivery_
        failure_at`` stamp, that failure predates the fix and this
        returns ``None`` -- the ordinary delivery adapter alone decides
        this candidate's fate. An unparseable timestamp on either side
        fails OPEN (returns the reason found) -- this is only an
        advisory trigger, never the authority; the recovery attempt
        itself re-verifies inactivity, holds, and identity fresh before
        writing anything.
        """

        failure_at = getattr(channel, "last_delivery_failure_at", None)
        if not isinstance(failure_at, str) or not failure_at:
            return None
        event_type, reason = self._last_owner_delivery_outcome(project_key, event_id)
        if event_type != "wake_admission.retry_pending":
            return None
        if reason not in (
            OWNER_STALE_ENTRY,
            OWNER_UNREADABLE,
            _ADMISSION_IDENTITY_AMBIGUOUS,
        ):
            return None
        thread_id = getattr(channel, "thread_id", None)
        generation = getattr(channel, "generation", None)
        has_identity = (
            isinstance(thread_id, str) and thread_id and isinstance(generation, int)
        )
        if not has_identity:
            return reason
        last_recovery = self._last_channel_recovery_event(project_key)
        if (
            last_recovery is not None
            and last_recovery.get("outcome") == "recovered"
            and last_recovery.get("thread_id") == thread_id
            and last_recovery.get("generation") == generation
        ):
            try:
                recovered_at = datetime.fromisoformat(
                    str(last_recovery.get("_occurred_at"))
                )
                failed_at = datetime.fromisoformat(failure_at)
            except ValueError:
                return reason
            if failed_at <= recovered_at:
                return None
        return reason

    def _channel_identity_matches(
        self, project_key: str, thread_id: str, generation: int
    ) -> bool:
        """Fresh CAS-style re-read: ``True`` only when the channel is
        STILL exactly ``(thread_id, generation, state="ready")`` right
        now. Used by :meth:`_attempt_owner_snapshot_recovery` to abort
        with ``cas_drift`` rather than ever trust a stale snapshot
        across its one external side effect."""

        try:
            channel = self.flow.merger.read_channel(project_key)
        except Exception:
            return False
        return (
            channel is not None
            and getattr(channel, "state", None) == "ready"
            and getattr(channel, "thread_id", None) == thread_id
            and getattr(channel, "generation", None) == generation
        )

    async def _attempt_owner_snapshot_recovery(
        self,
        project_key: str,
        *,
        thread_id: str,
        generation: int,
        trigger_reason: str,
    ) -> bool:
        """One bounded, channel-scoped recovery attempt for an
        otherwise-``ready`` channel whose oldest pending candidate is
        durably streaking ``owner_stale_entry``/``owner_unreadable``
        (INFRA-380 rows D/E) -- distinct from
        :meth:`_attempt_channel_recovery` (which recovers a channel
        durably marked ``uncertain`` through the guarded ``reconcile_
        uncertain_channel``/``resolve_uncertain_channel`` composition):
        this channel was never marked uncertain, so there is no such
        CAS-guarded reconcile to reuse. This is composed entirely over
        the owner IPC surface already extracted for :meth:`open`
        (``flow.delivery._owner_start``) -- never the App Server /
        ``thread/resume`` -- so it needs no open session at all.

        Ordered exactly as required by the contract (post-critique, then
        correction 0aa2ab24):

        1. Prove backend inactivity: ``owner_probe.thread_activity(...,
           register=False)`` (INFRA-380 P2) must answer ``active is
           False`` -- ``True`` refuses ``"active"``, ``None`` (no
           authoritative snapshot, including a genuinely unowned
           thread) refuses ``"uncertain"``; neither ever refreshes
           anything, and ``register=False`` means an unowned thread is
           never itself registered (no desktop process, no deep link,
           no owner registration) just by asking. The activity's own
           ``owner_client_id`` is remembered (F7) for the owner-changed
           check below -- inactivity ALONE (which reads only runtime
           status/turns) is never trusted as proof that a refresh is
           safe.
        2. Read the FULL native transcript fresh -- BEFORE the opener is
           ever considered (F1) -- PINNED to step 1's own discovered
           owner (``owner_client_id=owner_before``, INFRA-380 P2) rather
           than a second, independent discovery that could in
           principle diverge. Two shapes are recognized here:

           * A fully CLEAN pre-read (:func:`_owner_snapshot_is_clean`,
             INFRA-380 P1) -- current, idle, unqueued, every turn
             terminal, and no unidentified entry at all -- is itself a
             successful, durable NO-OP recovery: journal exactly one
             ``recovered`` outcome and return ``True`` WITHOUT ever
             calling the opener. This is what lets a transient
             ``owner_unreadable``/``owner_stale_entry`` episode
             converge once the desktop (or an earlier attempt's own
             opener call) has already cleared the entry -- including
             after a crash between that earlier opener call and its
             own ``recovered`` journal, which this same branch
             reconciles on the very next pass.
           * The one shape recovery's OPENER exists to fix
             (:func:`_owner_snapshot_ready_for_refresh`): current and
             verifiable, idle, every turn terminal (INFRA-380 P6), no
             queued request, and AT LEAST ONE unidentified entry.
             Anything else -- unreadable, another thread's snapshot, a
             genuinely queued request, an id-less entry that also
             carries items (already unreadable to the parser itself),
             or any other ambiguous shape -- refuses ``owner_
             unreadable`` here; the opener is NEVER reached for any of
             them.
        3. Prove no held review: :meth:`_held_event_for_channel` (a
           bound delivered/admitted wake, OR ambiguous -> refuse
           ``"held"``) and a fresh ``flow.turns.has_pending_submission``
           read (a submitted verdict awaiting settlement is also
           "held") must both be empty.
        4. :meth:`_begin_owner_snapshot_attempt` (INFRA-380 P4): ONE
           ``BEGIN IMMEDIATE`` transaction, run BEFORE the opener, whose
           identity/outstanding-wake reads are direct SQL on THIS SAME
           connection/transaction -- never a separate top-level read
           beforehand -- so no dispatcher can commit a claim in the gap
           between an earlier read and this transaction's own start.
           Re-verifies the channel's own identity/state fresh (drift ->
           refuse ``"cas_drift"``), re-checks no wake for this project
           is ``delivered``/``admitted``/``claimed`` (-> refuse
           ``"held"``), and durably claims this attempt with a UNIQUELY
           IDENTIFIED (``claim_id``) :data:`CHANNEL_RECOVERY_ATTEMPTING_
           EVENT` marker -- looked up by that identity and its own
           resolution status (:meth:`_live_channel_recovery_claim_in`),
           never "the newest recovery row of any type", so a losing
           racer's own ``attempt_in_progress`` refusal can never shadow
           a still-live claim for a third racer. A second daemon/tick
           racing the SAME channel identity sees that live claim and
           refuses (``"attempt_in_progress"``) before it ALSO calls the
           opener; the claim expires after
           :data:`_CHANNEL_RECOVERY_ATTEMPT_LOCK_TTL` if its owner
           crashes before ever resolving it.
        5. Call ``open_thread_in_desktop(thread_id, cwd=..., owner_known=
           True)`` exactly once for this attempt -- the only
           orchestrator operation that makes the desktop rebuild the
           thread's history; ``owner_known`` skips spawning an
           unnecessary second window now that step 1 already proved one
           owns this thread (F7).
        6. Re-verify identity again (a replacement channel could land
           while that subprocess ran) before ever trusting the re-read.
        7. Re-read the authoritative native transcript through the SAME
           owner probe -- a FRESH, un-pinned discovery this time, so an
           owner change is actually observable. Compare its ``owner_
           client_id`` against step 1's (F7): a changed owner refuses
           ``"owner_changed"`` -- the refresh attached a DIFFERENT
           window than the one this attempt proved inactive, so nothing
           about that window's contents is trusted. Otherwise, success
           -- and ONLY success -- returns ``True``: the transcript
           parsed, carries no ``unidentified_entries``, a verifiable and
           empty queue, an idle runtime, and every turn terminal
           (INFRA-380 P6, the SAME predicate step 2 used). Anything else
           -- unreadable, still carrying the stale entry, or a genuinely
           live turn/queued input that appeared in the meantime -- is
           never discarded and never treated as proof; it refuses with
           the reason that best names what the re-read actually showed,
           and the ordinary owner-only delivery path (S1, unchanged) is
           the one authorized to act on it next.

        Every branch journals exactly once through
        :meth:`_journal_channel_recovery_attempt` (the durable state a
        restart resumes the backoff from) EXCEPT the bounded-backoff
        precheck itself and step 4's own internal drift/held/in-progress
        refusals (each of those commits an EMPTY transaction -- zero
        durable effects -- before this method's own ``_refuse`` journals
        the one attempt row), so a ticking loop stays quiet while
        nothing has changed. Every journaled row here carries ``reason
        = trigger_reason`` (F5): the DURABLE streak this episode is
        recovering from never resets the attempt/backoff count just
        because the specific refusal alternates tick to tick (e.g.
        ``"uncertain"`` one tick, ``"owner_stale_entry"`` the next); the
        specific refusal is carried in the separate ``detail`` field.
        Once step 4's claim succeeds, every subsequent journal call also
        carries ``resolved_claim_id`` (INFRA-380 P4) so that EXACT claim
        -- never "whichever row is newest" -- is what a later claim
        lookup sees as resolved. Reaching the cap appends exactly one
        :data:`CHANNEL_RECOVERY_ESCALATED_EVENT` for this channel (the
        "one channel incident"); the queued wake stays durably pending
        throughout, and a later successful attempt drains it without a
        restart -- all via the SAME shared gate/journal
        :meth:`_attempt_channel_recovery` uses, keyed on the same
        ``merger_channel_recovery:<project>`` aggregate.
        """

        eligible_at = self._channel_recovery_gate(
            project_key, thread_id=thread_id, generation=generation
        )
        if eligible_at is not None and self._now() < eligible_at:
            return False

        # Set once step 4's claim succeeds (INFRA-380 P4); every journal
        # call below closes over this SAME variable, so every branch
        # after the claim resolves EXACTLY it, and every branch before
        # the claim (nothing was ever taken) resolves nothing.
        claim_id: str | None = None

        def _refuse(reason: str) -> bool:
            self._journal_channel_recovery_attempt(
                project_key,
                thread_id=thread_id,
                generation=generation,
                outcome="refused",
                reason=trigger_reason,
                detail=reason,
                resolved_claim_id=claim_id,
            )
            return False

        def _error(error: BaseException) -> bool:
            self._journal_channel_recovery_attempt(
                project_key,
                thread_id=thread_id,
                generation=generation,
                outcome="error",
                reason=trigger_reason,
                detail=f"error:{type(error).__name__}",
                resolved_claim_id=claim_id,
            )
            print(
                "merger owner-snapshot recovery failed for "
                f"{project_key}: {error}",
                file=sys.stderr,
            )
            return False

        if trigger_reason == _ADMISSION_IDENTITY_AMBIGUOUS:
            # Packet 5: a PERSISTENT, exact-identity ambiguity -- never
            # a transient/unreadable owner snapshot -- that no refresh
            # could ever resolve. Refuse through the SAME bounded
            # attempt/backoff/escalation journal as every other streak
            # trigger (so an operator is still notified once this
            # persists), but never touch the owner probe or the opener
            # at all for it.
            return _refuse("identity_ambiguous")

        owner_probe = getattr(
            getattr(self.flow, "delivery", None), "_owner_start", None
        )
        if (
            owner_probe is None
            or not callable(getattr(owner_probe, "thread_activity", None))
            or not callable(getattr(owner_probe, "thread_transcript", None))
        ):
            return _refuse("no_owner")

        # P2: a pure, non-registering read -- an unowned, unavailable,
        # or unreadable thread must never itself spawn/navigate a
        # desktop window just because channel recovery asked about it.
        try:
            activity = await owner_probe.thread_activity(thread_id, register=False)
        except Exception as error:
            return _error(error)
        if activity is None or activity.active is None:
            return _refuse("uncertain")
        if activity.active:
            return _refuse("active")
        owner_before = getattr(activity, "owner_client_id", None)

        # F1/P2: prove, from a FRESH pre-refresh transcript read BEFORE
        # the opener is even considered, and PINNED to the SAME owner
        # step 1 just discovered, that this is exactly a shape recovery
        # exists for -- inactivity alone (above) never looked at queued
        # requests or unidentified entries at all.
        try:
            pre = await owner_probe.thread_transcript(
                thread_id, owner_client_id=owner_before
            )
        except Exception as error:
            return _error(error)

        if _owner_snapshot_is_clean(pre, thread_id):
            # P1: recovery already happened (an earlier attempt's own
            # opener call cleared the entry, but crashed before ever
            # journaling `recovered`) or was never needed at all -- a
            # fully clean, authoritative pre-read is itself a
            # successful, durable no-op recovery. The opener is never
            # called for this shape, and ordinary exact-event delivery
            # resumes in THIS SAME eligible pass via this method's own
            # `True` return.
            self._journal_channel_recovery_attempt(
                project_key,
                thread_id=thread_id,
                generation=generation,
                outcome="recovered",
                reason=trigger_reason,
                detail="already_clean",
                resolved_claim_id=claim_id,
            )
            return True
        if not _owner_snapshot_ready_for_refresh(pre, thread_id):
            return _refuse(OWNER_UNREADABLE)

        # F4: a single normal delivered/admitted wake is just as "held"
        # as the ambiguous multi-wake case -- never only the latter.
        held_id, held_ambiguous = self._held_event_for_channel(
            project_key, thread_id, generation
        )
        if held_id is not None or held_ambiguous:
            return _refuse("held")
        try:
            if self.flow.turns.has_pending_submission(project_key):
                return _refuse("held")
        except Exception as error:
            return _error(error)

        # F3/F4/P4: the one fenced atomic claim, immediately before the
        # opener -- see :meth:`_begin_owner_snapshot_attempt`.
        claim_refusal, claim_id = self._begin_owner_snapshot_attempt(
            project_key, thread_id=thread_id, generation=generation
        )
        if claim_refusal is not None:
            return _refuse(claim_refusal)

        opener = self._open_thread_in_desktop
        if opener is None:
            from hermes_orchestrator.codex_desktop_ipc import (
                open_thread_in_desktop as opener,
            )
        cwd_for_thread = getattr(owner_probe, "_cwd_for_thread", None)
        cwd = cwd_for_thread(thread_id) if callable(cwd_for_thread) else None
        try:
            await opener(
                thread_id, cwd=str(cwd) if cwd is not None else None, owner_known=True
            )
        except Exception as error:
            return _error(error)

        if not self._channel_identity_matches(project_key, thread_id, generation):
            return _refuse("cas_drift")

        try:
            transcript = await owner_probe.thread_transcript(thread_id)
        except Exception as error:
            return _error(error)

        if not owner_transcript_is_current(transcript, thread_id):
            return _refuse(OWNER_UNREADABLE)
        # F7: the refresh must have rebuilt the SAME owning window's
        # history -- a changed owner means nothing about what this
        # read shows was ever proven inactive by step 1 above.
        owner_after = getattr(transcript, "owner_client_id", None)
        if (
            owner_before is not None
            and owner_after is not None
            and owner_after != owner_before
        ):
            return _refuse("owner_changed")
        if transcript.unidentified_entries:
            return _refuse(OWNER_STALE_ENTRY)
        if (
            transcript.runtime_status != "idle"
            or transcript.queued_texts
            or not _owner_snapshot_turns_all_terminal(transcript)
        ):
            # A possibly-live input appeared during the refresh -- never
            # discarded, never treated as proof.
            return _refuse("active")

        self._journal_channel_recovery_attempt(
            project_key,
            thread_id=thread_id,
            generation=generation,
            outcome="recovered",
            reason=trigger_reason,
            detail=None,
            resolved_claim_id=claim_id,
        )
        return True

    def _begin_owner_snapshot_attempt(
        self, project_key: str, *, thread_id: str, generation: int
    ) -> tuple[str | None, str | None]:
        """Claim this one owner-snapshot recovery attempt before ever
        calling the opener (INFRA-380 F3/F4, correction 0aa2ab24 P4).

        Fenced entirely INSIDE one ``BEGIN IMMEDIATE`` transaction on
        this session's own database connection -- never two independent
        top-level reads (``CodexMerger.read_channel``/``MergerTurnService.
        outstanding_wake``, each of which opens -- and can write through
        -- its OWN transaction, and so cannot be nested inside this
        one) followed by a SEPARATE claim transaction. That ordering is
        exactly the window the correction found: a dispatcher could
        commit a delivered/admitted wake, or the channel identity
        itself change, strictly BETWEEN an earlier advisory read and
        this transaction's own start, and the stale read would never
        see it. Both predicates are therefore re-verified fresh, as
        DIRECT SQL on this same connection, inside this SAME
        transaction:

        * ``reviewer_channels`` -- state/thread_id/generation for this
          project must still read exactly ``(thread_id, generation,
          "ready")`` (else ``"cas_drift"``, the same predicate
          :meth:`_channel_identity_matches` applies on its own
          connection).
        * ``wake_deliveries`` -- no row for this project may be in
          ``'delivered'``, ``'admitted'``, or ``'claimed'`` (the same
          three states :mod:`candidate_withdrawal` fences its own
          claim on) -- any such row means a dispatcher's own claim or
          delivery landed inside this exact window (else ``"held"``).

        Only when BOTH hold does this durably claim the attempt with a
        UNIQUELY IDENTIFIED marker (a fresh ``claim_id``) and commit.
        The claim's identity -- never "the newest recovery row of any
        type" -- is what a later contender or refusal row can never
        shadow: :meth:`_live_channel_recovery_claim_in` looks up a live
        claim for this exact channel identity by its OWN ``claim_id``
        and resolution status (:meth:`_channel_recovery_claim_resolved_
        in`), bounded by :data:`_CHANNEL_RECOVERY_ATTEMPT_LOCK_TTL` so a
        crashed claim owner cannot wedge this channel shut forever. A
        losing racer's own ``"attempt_in_progress"`` refusal is journaled
        as an ORDINARY :data:`CHANNEL_RECOVERY_ATTEMPTED_EVENT` row for
        its own (failed) attempt -- never mistaken for the WINNING
        claim's own resolution, which only ever happens when this
        method's caller passes that EXACT ``claim_id`` back as
        ``resolved_claim_id`` (:meth:`_journal_channel_recovery_attempt`)
        after the external action settles.

        Returns ``(None, claim_id)`` on success -- the marker is
        durably written and committed, and the caller resolves EXACTLY
        this ``claim_id`` later; otherwise ``(reason, None)`` with the
        typed refusal (``"cas_drift"``, ``"held"``, or ``"attempt_in_
        progress"``) -- every refusal path here writes nothing (the
        transaction commits empty when it detects one, matching "zero
        writes" for a refusal).

        INFRA-380 correction 9f9842ef packet 1 -- the CONVERSE ordering:
        once this claim is committed, ``CodexMerger.register_wake``
        (the authoritative admission transaction every dispatcher goes
        through) reads this exact live claim
        (:func:`~hermes_orchestrator.codex_merger.live_channel_recovery_
        claim_in`, the same lookup this method uses) inside ITS
        ``BEGIN IMMEDIATE`` immediately before its pending-to-claimed
        CAS, and refuses ``recovery_claim_live`` with zero writes while
        the claim is live and unexpired. So no wake can become claimed/
        delivered between this method's held check and the opener call
        that follows it: the two transactions serialize on the database
        write lock, and whichever commits first is the one winner.
        """

        if self._events is None or self._database is None:
            return "no_owner", None

        fresh_claim_id = uuid.uuid4().hex
        # A safe default: if the transaction body raises before ever
        # reaching the success assignment below, this stays a refusal
        # rather than a false "claimed" result.
        result: str | None = "attempt_in_progress"
        with suppress(Exception), self._database.transaction() as connection:
            result = "attempt_in_progress"
            channel_row = connection.execute(
                "SELECT state, thread_id, generation FROM reviewer_channels "
                "WHERE project_key = ?",
                (project_key,),
            ).fetchone()
            matches = (
                channel_row is not None
                and channel_row["state"] == "ready"
                and channel_row["thread_id"] == thread_id
                and channel_row["generation"] == generation
            )
            if not matches:
                result = "cas_drift"
            else:
                outstanding = connection.execute(
                    "SELECT 1 FROM wake_deliveries WHERE project_key = ? "
                    "AND state IN ('delivered', 'admitted', 'claimed') LIMIT 1",
                    (project_key,),
                ).fetchone()
                if outstanding is not None:
                    result = "held"
                elif (
                    self._live_channel_recovery_claim_in(
                        connection,
                        project_key,
                        thread_id=thread_id,
                        generation=generation,
                    )
                    is not None
                ):
                    result = "attempt_in_progress"
                else:
                    self._append_channel_recovery_event_in(
                        connection,
                        CHANNEL_RECOVERY_ATTEMPTING_EVENT,
                        project_key,
                        {
                            "project_key": project_key,
                            "thread_id": thread_id,
                            "generation": generation,
                            "outcome": "attempting",
                            "claim_id": fresh_claim_id,
                        },
                    )
                    result = None
        if result is None:
            return None, fresh_claim_id
        return result, None

    def _live_channel_recovery_claim_in(
        self,
        connection: Any,
        project_key: str,
        *,
        thread_id: str,
        generation: int,
    ) -> str | None:
        """The still-live, unexpired ``attempting`` claim for this EXACT
        channel identity, if any (INFRA-380 P4) -- looked up by the
        claim's OWN identity and resolution status, never "the newest
        recovery row of any type": a losing racer's own ``attempt_in_
        progress`` REFUSAL is an ordinary :data:`CHANNEL_RECOVERY_
        ATTEMPTED_EVENT` row for its OWN (failed) attempt, journaled
        strictly after the winning claim's :data:`CHANNEL_RECOVERY_
        ATTEMPTING_EVENT` row, and must never be mistaken for that claim
        having resolved. Only an explicit resolution referencing this
        exact ``claim_id`` (:meth:`_channel_recovery_claim_resolved_in`)
        -- or the claim aging past :data:`_CHANNEL_RECOVERY_ATTEMPT_
        LOCK_TTL` -- ever frees this identity for a new claim. Read on
        the CALLER's own open connection/transaction, exactly like
        :meth:`_last_channel_recovery_event_in`, for the same reason:
        used only by :meth:`_begin_owner_snapshot_attempt`'s own atomic
        claim."""

        # INFRA-380 correction 9f9842ef packet 1: the ONE shared lookup
        # ``CodexMerger.register_wake`` also runs, on ITS transaction,
        # before any pending-to-claimed CAS -- never a second, drifting
        # copy of the TTL/resolution rules here.
        return live_channel_recovery_claim_in(
            connection,
            project_key,
            thread_id=thread_id,
            generation=generation,
            now=self._now(),
        )

    def _channel_recovery_claim_resolved_in(
        self, connection: Any, project_key: str, claim_id: str
    ) -> bool:
        """Whether some later channel-recovery journal row for this
        project explicitly names ``claim_id`` as ``resolved_claim_id``
        (:meth:`_journal_channel_recovery_attempt`) -- the ONLY way a
        claim is ever considered resolved (besides TTL expiry). Shared
        with ``codex_merger`` (INFRA-380 correction 9f9842ef)."""

        return channel_recovery_claim_resolved_in(connection, project_key, claim_id)

    def _channel_recovery_aggregate_id(self, project_key: str) -> str:
        return channel_recovery_aggregate_id(project_key)

    def _held_event_for_channel(
        self, project_key: str, thread_id: str, generation: int
    ) -> tuple[str | None, bool]:
        """The one delivered/admitted wake bound to this exact thread
        and generation, if any -- read fresh (never from memory) so
        :meth:`~hermes_orchestrator.merger_turns.MergerTurnService.
        reconcile_uncertain_channel`'s reviewer-held exemption is pinned
        to the true current binding.

        :meth:`_admission_catchup` only ever reaches recovery for a
        project whose review work is already known idle
        (:meth:`_project_review_active` gated the eligibility read
        above it), so this is normally ``None``. It is still re-read
        here, on the durable connection, rather than trusted from that
        earlier check, since a wake can be delivered/admitted in the
        window between that read and this recovery attempt -- the exact
        TOCTOU window :meth:`~hermes_orchestrator.codex_merger.
        CodexMerger.resolve_uncertain_channel` itself re-verifies this
        binding against before ever exempting it.

        Deterministic and fail closed: the query is ordered so a caller
        reading two rows always sees the same pair regardless of
        physical row order, and when MORE than one delivered/admitted
        wake is bound to this exact thread/generation -- an invariant
        violation this method must never paper over by guessing -- no
        event is exempted at all (returns ``(None, True)``, the second
        element naming the ambiguity for the caller to refuse and
        journal honestly) rather than picking an arbitrary one of the
        candidates. Returns ``(event_id_or_None, False)`` otherwise.
        """

        if self._database is None:
            return None, False
        rows = self._database.execute(
            "SELECT event_id FROM wake_deliveries WHERE project_key = ? "
            "AND thread_id = ? AND generation = ? "
            "AND state IN ('delivered', 'admitted') "
            "ORDER BY created_at ASC, event_id ASC LIMIT 2",
            (project_key, thread_id, generation),
        ).fetchall()
        if not rows:
            return None, False
        if len(rows) > 1:
            return None, True
        return str(rows[0]["event_id"]), False

    def _parse_channel_recovery_row(self, row: object) -> dict[str, object] | None:
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError):
            return None
        if not isinstance(payload, dict):
            return None
        payload = dict(payload)
        payload["_event_type"] = row["event_type"]
        payload["_occurred_at"] = row["occurred_at"]
        return payload

    def _last_channel_recovery_event(
        self, project_key: str
    ) -> dict[str, object] | None:
        """The most recent durable channel-recovery journal event for
        this project, read straight from the events table -- never
        memory -- so the backoff schedule and episode identity survive
        a daemon restart (INFRA-366 acceptance 1). ``None`` when no such
        event has ever been journaled for this project.

        The returned mapping is the event's own payload plus
        ``"_event_type"``/``"_occurred_at"`` naming the journal row
        itself, for callers that need to tell an escalation event apart
        from an ordinary attempt, or need the durable timestamp the
        backoff schedule is computed from.

        This is a plain autocommit read, used only for the CHEAP,
        purely advisory backoff pre-check
        (:meth:`_channel_recovery_gate`) -- exactly like every other
        cheap pre-check in this module (e.g. ``release_next_candidate``
        's own), it may be stale by the time the actual attempt runs;
        that is harmless here because the actual journal write
        (:meth:`_journal_channel_recovery_attempt`) re-reads this same
        state INSIDE its own atomic transaction before deciding the
        attempt number and whether to escalate, so a stale pre-check
        can at worst let two writers both attempt recovery (the real
        CAS in ``CodexMerger.resolve_uncertain_channel`` already
        arbitrates that safely) -- never a duplicated escalation.
        """

        if self._database is None:
            return None
        row = self._database.execute(
            "SELECT event_type, occurred_at, payload_json FROM events "
            "WHERE aggregate_type = ? AND aggregate_id = ? "
            "AND event_type IN (?, ?) ORDER BY sequence DESC LIMIT 1",
            (
                _CHANNEL_RECOVERY_AGGREGATE_TYPE,
                self._channel_recovery_aggregate_id(project_key),
                CHANNEL_RECOVERY_ATTEMPTED_EVENT,
                CHANNEL_RECOVERY_ESCALATED_EVENT,
            ),
        ).fetchone()
        if row is None:
            return None
        return self._parse_channel_recovery_row(row)

    def _last_channel_recovery_event_in(
        self, connection: Any, project_key: str
    ) -> dict[str, object] | None:
        """Same read as :meth:`_last_channel_recovery_event`, but on the
        CALLER's own open connection/transaction -- used only by
        :meth:`_journal_channel_recovery_attempt` so its read, its
        attempt/escalation computation, and its write(s) all happen
        inside ONE ``BEGIN IMMEDIATE`` critical section (see that
        method for why this matters)."""

        row = connection.execute(
            "SELECT event_type, occurred_at, payload_json FROM events "
            "WHERE aggregate_type = ? AND aggregate_id = ? "
            "AND event_type IN (?, ?) ORDER BY sequence DESC LIMIT 1",
            (
                _CHANNEL_RECOVERY_AGGREGATE_TYPE,
                self._channel_recovery_aggregate_id(project_key),
                CHANNEL_RECOVERY_ATTEMPTED_EVENT,
                CHANNEL_RECOVERY_ESCALATED_EVENT,
            ),
        ).fetchone()
        if row is None:
            return None
        return self._parse_channel_recovery_row(row)

    def _channel_recovery_gate(
        self, project_key: str, *, thread_id: str, generation: int
    ) -> datetime | None:
        """Return the earliest instant the NEXT recovery attempt on this
        exact uncertain channel identity is due, or ``None`` when
        nothing durable stands in the way of attempting right now -- no
        prior attempt was ever journaled, the last journaled episode
        ended ``"recovered"`` (this uncertain state is a fresh
        episode), or the channel's identity (thread_id, generation)
        differs from the last journaled attempt's (a replacement
        landed -- also a fresh episode). Otherwise this is the SAME
        episode: the wait before the next attempt grows exponentially
        from the last journaled attempt number, capped at
        :data:`_CHANNEL_RECOVERY_MAX_ATTEMPTS` /
        :data:`_CHANNEL_RECOVERY_MAX_BACKOFF` -- bounded ramp-up, then
        an indefinite steady cadence, never a permanent stop.

        A cheap, purely advisory pre-check (see
        :meth:`_last_channel_recovery_event`'s own docstring) -- the
        actual attempt number a caller that proceeds ends up journaled
        under is always recomputed, atomically, by
        :meth:`_journal_channel_recovery_attempt`.
        """

        last = self._last_channel_recovery_event(project_key)
        if last is None or last.get("outcome") == "recovered":
            return None
        if last.get("thread_id") != thread_id or last.get("generation") != generation:
            return None
        attempt = last.get("attempt")
        if not isinstance(attempt, int) or attempt < 1:
            attempt = 1
        try:
            last_at = datetime.fromisoformat(str(last.get("_occurred_at")))
        except ValueError:
            return None
        capped = min(attempt, _CHANNEL_RECOVERY_MAX_ATTEMPTS)
        wait = _CHANNEL_RECOVERY_BASE_BACKOFF * (2 ** (capped - 1))
        if wait > _CHANNEL_RECOVERY_MAX_BACKOFF:
            wait = _CHANNEL_RECOVERY_MAX_BACKOFF
        return last_at + wait

    def _journal_channel_recovery_attempt(
        self,
        project_key: str,
        *,
        thread_id: str,
        generation: int,
        outcome: str,
        reason: str | None,
        detail: str | None = None,
        resolved_claim_id: str | None = None,
    ) -> None:
        """Journal one channel-recovery attempt (INFRA-366 acceptance 6).

        ``outcome`` is ``"recovered"``, ``"refused"`` (a typed
        :class:`~hermes_orchestrator.codex_merger.ChannelRecoveryRefused`
        -- or equivalent, e.g. ``cas_drift`` -- reason), or ``"error"``
        (any other exception, named by its type). This is called at
        most once per ACTUAL attempt -- :meth:`_attempt_channel_recovery`
        never calls in while :meth:`_channel_recovery_gate`'s backoff is
        still pending, so a ticking maintenance loop never repeats this
        while nothing has changed (acceptance 6's noise suppression):
        no journal entry at all is written for a backed-off tick.

        The episode's attempt count resets to 1 whenever the identity or
        the reported ``reason`` differs from the last journaled attempt
        -- a changed channel reason starts a fresh, fast-retrying
        episode rather than inheriting a long-since-earned backoff for
        an unrelated cause. A genuinely unchanged reason at the same
        identity keeps incrementing, capped at
        :data:`_CHANNEL_RECOVERY_MAX_ATTEMPTS`; the escalation event
        (:data:`CHANNEL_RECOVERY_ESCALATED_EVENT`) is appended exactly
        once, on the attempt where the count FIRST reaches that cap for
        this unchanged-reason streak -- never repeated on every
        subsequent capped-cadence retry of the same persisting cause.

        ``detail`` (INFRA-380 F5) is a SEPARATE, purely informational
        payload field, never consulted by the attempt/escalation
        computation above: :meth:`_attempt_owner_snapshot_recovery`
        passes its own durable streak trigger (``owner_stale_entry``/
        ``owner_unreadable``) as ``reason`` -- stable for the WHOLE
        episode -- and the specific refusal that this one attempt
        actually hit (``"active"``, ``"uncertain"``, ``"held"``,
        ``"cas_drift"``, ...) as ``detail``, so an episode that
        alternates between two or more specific refusals still counts
        as ONE streak and still escalates, rather than resetting to
        attempt 1 every time the specific refusal changes. Omitted from
        the payload entirely when ``None`` (every existing caller that
        never passes it, and a successful ``"recovered"`` outcome, keep
        the exact payload shape they always had).

        ``resolved_claim_id`` (INFRA-380 P4) is likewise a SEPARATE,
        purely informational field: :meth:`_attempt_owner_snapshot_
        recovery` passes the EXACT ``claim_id`` :meth:`_begin_owner_
        snapshot_attempt` returned, once that claim succeeded, on every
        journal call for the rest of that same attempt (refusal, error,
        or success alike) -- this is the ONLY way
        :meth:`_channel_recovery_claim_resolved_in` ever considers that
        claim resolved, so a later contender's own lookup
        (:meth:`_live_channel_recovery_claim_in`) never mistakes an
        unrelated row for this claim's own resolution. Omitted from the
        payload when ``None`` (every branch before the claim succeeds,
        and every caller unaware of claims at all, e.g.
        :meth:`_attempt_channel_recovery`).

        Atomic by construction (pre-submission critique finding,
        INFRA-366): the read of the prior state, the attempt/escalation
        computation, and BOTH appends happen inside ONE
        ``BEGIN IMMEDIATE`` transaction on the SAME connection
        (:meth:`_last_channel_recovery_event_in`), never a separate read
        followed by a separate write. Two callers racing this exact
        method (a second daemon instance, or two ticks) are serialized
        by that transaction: the second one's read only ever observes
        the first one's already-committed write, so exactly one of them
        ever appends the escalation event for a given episode -- never
        both computing the same ``attempt == cap`` independently from a
        stale pre-transaction read.
        """

        if self._events is None or self._database is None:
            return
        with suppress(Exception), self._database.transaction() as connection:
            last = self._last_channel_recovery_event_in(connection, project_key)
            attempt = 1
            already_escalated = False
            if (
                last is not None
                and last.get("outcome") != "recovered"
                and last.get("thread_id") == thread_id
                and last.get("generation") == generation
                and last.get("reason") == reason
            ):
                prior_attempt = last.get("attempt")
                if isinstance(prior_attempt, int) and prior_attempt >= 1:
                    attempt = min(prior_attempt + 1, _CHANNEL_RECOVERY_MAX_ATTEMPTS)
                already_escalated = bool(
                    last.get("_event_type") == CHANNEL_RECOVERY_ESCALATED_EVENT
                    or prior_attempt == _CHANNEL_RECOVERY_MAX_ATTEMPTS
                )
            payload: dict[str, object] = {
                "project_key": project_key,
                "thread_id": thread_id,
                "generation": generation,
                "attempt": attempt,
                "outcome": outcome,
                "reason": reason,
            }
            if detail is not None:
                payload["detail"] = detail
            if resolved_claim_id is not None:
                payload["resolved_claim_id"] = resolved_claim_id
            self._append_channel_recovery_event_in(
                connection, CHANNEL_RECOVERY_ATTEMPTED_EVENT, project_key, payload
            )
            if (
                outcome != "recovered"
                and attempt >= _CHANNEL_RECOVERY_MAX_ATTEMPTS
                and not already_escalated
            ):
                escalation_payload = dict(payload)
                escalation_payload["escalated"] = True
                self._append_channel_recovery_event_in(
                    connection,
                    CHANNEL_RECOVERY_ESCALATED_EVENT,
                    project_key,
                    escalation_payload,
                )

    def _append_channel_recovery_event_in(
        self,
        connection: Any,
        event_type: str,
        project_key: str,
        payload: dict[str, object],
    ) -> None:
        """Append one channel-recovery event on the CALLER's own open
        connection/transaction -- never opens its own, so a caller that
        needs multiple appends atomic with a preceding read
        (:meth:`_journal_channel_recovery_attempt`) gets exactly that."""

        self._events.append(
            connection,
            EventInput(
                event_type=event_type,
                aggregate_type=_CHANNEL_RECOVERY_AGGREGATE_TYPE,
                aggregate_id=self._channel_recovery_aggregate_id(project_key),
                payload=payload,
                # The durable backoff schedule
                # (:meth:`_channel_recovery_gate`) is computed FROM this
                # timestamp against ``self._now()`` -- pinned explicitly
                # rather than left to ``EventInput``'s own real-wall-
                # clock default, so an injected test clock (or any
                # future non-wall clock) stays internally consistent.
                occurred_at=self._now().isoformat(),
            ),
        )

    async def _recover(self, open_reason: str, reconcile_reason: str) -> None:
        """Open, resume settlements, recover outstanding wakes, then settle.

        Shared by :meth:`startup` and :meth:`reopen_if_allowed`: opens
        unconditionally (already gated by the caller) to run the two
        boundary recovery passes against a live App Server, then
        reconciles once so the session releases immediately unless that
        recovery left work outstanding.
        """

        opened = await self.open(open_reason)
        if opened:
            try:
                await self.flow.reviews.resume_settlements()
                await self.flow.turns.recover_outstanding(self._projects)
                self._surface_stalled_wakes()
            finally:
                # Bounded: release the transcript as soon as the recovery
                # action is done, whether or not review work is outstanding.
                await self.release(f"{open_reason}_complete")
        await self.reconcile(reconcile_reason)

    async def shutdown(self) -> None:
        """Release unconditionally at daemon shutdown."""

        await self.release("daemon_shutdown")

    async def _listen(self) -> None:
        if self._listener_factory is not None:
            await self._listener_factory(self.flow, self._projects, self)
        else:
            await self._default_listen()

    async def _default_listen(self) -> None:
        """Fallback notification loop used when no factory is supplied.

        Settles a durably submitted verdict on ``turn/completed`` and
        resumes a durably submitted verdict on an idle
        ``thread/status/changed`` (never inferring a verdict from the
        thread itself), then reconciles so the session releases the
        instant nothing is left outstanding.

        INFRA-223 recurrence: ``flow.turns.on_notification`` can itself
        mark a completed/interrupted turn's wake ``'stalled'`` when it
        ended with no structured verdict, and returns a ``TurnOutcome``
        naming that. This loop must ACT on that outcome, not merely
        discard it: a ``'stalled'`` outcome reconciles immediately, the
        same way the idle branch already does, so ``review_active()``
        re-evaluates to false and ``release()`` runs right away instead
        of leaving the bounded helper attached to the now-idle task
        until some later, unrelated boundary happens to reconcile.
        """

        async for notification in self.flow.rpc.notifications():
            if notification.method == "thread/status/changed":
                status = notification.params.get("status")
                status_type = status.get("type") if isinstance(status, dict) else None
                thread_id = notification.params.get("threadId")
                if status_type == "idle" and isinstance(thread_id, str):
                    await self.flow.turns.settle_idle_thread(self._projects, thread_id)
                    await self.reconcile("terminal_idle")
                continue
            outcome = await self.flow.turns.on_notification(notification)
            if outcome is not None and outcome.kind == "stalled":
                await self.reconcile("turn_stalled")


@dataclass(frozen=True, slots=True)
class SeatTickOutcome:
    """What one :meth:`SeatReviewDriver.tick` did for one project.

    ``action`` is one of ``recovered`` (the once-per-process restart
    sweep ran), ``settlements_resumed``, ``settled`` (a durably submitted
    verdict's interrupted settlement was resumed), ``admitted`` (a
    fetched packet's ``channel_receipt`` admission was committed),
    ``released`` (the head pending wake was handed to the delivery
    adapter), ``reoffered`` (INFRA-397: an in-flight candidate whose
    submitting seat was replaced was handed to the seat that now holds
    the channel, so it can re-review and supersede the fenced
    submission), ``offered`` (INFRA-383/584: advance-review offers of
    queued candidates went out; ``reason`` names their dispatch keys),
    ``waiting`` (nothing to do until something outside this
    driver changes; ``reason`` says what), or ``failed`` (one step raised;
    ``reason`` is ``<step>:<ExceptionType>``). A ``waiting`` outcome
    performed no write.
    """

    project_key: str
    action: str
    reason: str | None = None
    event_id: str | None = None


class SeatReviewDriver(OwnerFreeReviewWork):
    """The daemon's per-tick owner of review work for projects whose
    Merger is a seat that receives packets (INFRA-393, critique I5).

    ``MergerSession`` drives pending wakes, admission catch-up, restart
    recovery and settlement resume for a Codex project, but only around
    an open App Server connection, and the daemon never built one when
    ``flow.rpc`` was ``None``. A pure claude-code daemon therefore had no
    driver at all: a first emit refused ``seat_unbound`` stayed pending
    until an operator redelivered it, a fetched packet was admitted only
    by ``submit-review``'s inline reconcile, and a settlement interrupted
    between its durable verdict and its merge waited for a restart that
    then did nothing either. This class is that driver. It shares
    :class:`OwnerFreeReviewWork` with ``MergerSession`` and never reads
    ``flow.rpc``.

    Per project, per tick, in this order, each step isolated from the
    others and from every other project:

    1. **Restart sweep**, once per process per project:
       ``ReviewService.resume_settlements(project)`` (the same boundary
       ``MergerSession._recover`` crosses). On later ticks the sweep runs
       only when ``MergeSettlements.resumable(project)`` is non-empty.
    2. **Interrupted settlement**: an outstanding (delivered/admitted)
       wake with a durably ``submitted`` verdict older than
       ``settle_grace`` is settled through ``MergerTurnService.
       handle_turn``. The grace keeps this tick from racing the
       ``submit-review`` process that is still settling its own verdict.
    3. **Head pending wake**, only when nothing is outstanding and the
       project is not paused. The decision is made from durable reads,
       so the two states a seat can sit in for a long time cost nothing:

       * no ready channel, or no active seat binding: the head's
         PUBLICATION is still retried (:meth:`_publication_first`;
         GitHub + SQLite, never a seat), then ``waiting`` -- zero
         writes unless a waiting pull request could finally be opened
         (``deliver`` would claim, refuse ``seat_unbound`` and release,
         every tick);
       * dispatched to the current binding and the packet is still
         ``published``: ``waiting``, zero writes;
       * dispatched to the current binding and the packet is
         ``received``: commit the ``channel_receipt`` admission;
       * anything else (never dispatched, dispatched to a binding that
         has since moved, or a receipt whose packet is missing or
         superseded): ``MergerTurnService.release_next_candidate``,
         pinned to this exact event, which dispatches, re-inserts or
         re-dispatches through the delivery adapter's own rules.

    4. **Advance-review offers** (INFRA-383/584), unless the project is
       paused or its pause state is unreadable:
       ``MergerTurnService.offer_queued_reviews``, every tick, whether
       or not a wake holds the Reviewer. At a cap of 1 only the tick
       whose head step's release pass ended slot-occupied runs the gated
       walk (so it is paced by that step's ``_due``); every other cap-1
       tick only retires dead unfetched offers, with no git.
    5. ``MergerTurnService.reoffer_refused_merge_parks`` (INFRA-497).
    6. ``MergerTurnService.resume_graph_blocked_settlements``.

    A step that acts is remembered with the exact durable situation it
    acted on. The same situation is not retried before ``retry_interval``
    has passed; a changed one (a seat bound, a packet fetched, a new
    head) acts on the very next tick. That memory is deliberately not
    durable, exactly like ``MergerSession._last_catchup_at``: losing it
    costs one immediate retry after a restart, never a missed or
    duplicated dispatch, because exact-once is the delivery claim's and
    the dispatch key's job, not this pacing's.
    """

    def __init__(
        self,
        flow: MergeFlow,
        projects: Sequence[str],
        *,
        seat_ref_for: Callable[[str], object | None],
        events: EventStore | None = None,
        database: Database | None = None,
        execution_allowed: Callable[[], bool] | None = None,
        paused_projects: Callable[[], Collection[str]] | None = None,
        retry_interval: float = 60.0,
        settle_grace: float = 60.0,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.flow = flow
        self._projects = tuple(projects)
        self._seat_ref_for = seat_ref_for
        self._events = events
        self._database = database
        self._execution_allowed = execution_allowed
        self._paused_projects = paused_projects
        self._is_review_active = None
        self._retry_interval = timedelta(seconds=retry_interval)
        self._settle_grace = timedelta(seconds=settle_grace)
        self._now = now or (lambda: datetime.now(UTC))
        self._recovered: set[str] = set()
        self._stalled_surfaced = False
        self._inspection_journaled = False
        self._last_attempt: dict[tuple[str, str], tuple[object, datetime]] = {}
        self._reported_failures: set[tuple[str, str, str]] = set()

    @property
    def projects(self) -> tuple[str, ...]:
        return self._projects

    async def tick(self) -> tuple[SeatTickOutcome, ...]:
        """One bounded pass over every seat-driven project. Never raises."""

        if not self._execution_currently_allowed():
            if not self._inspection_journaled:
                self._inspection_journaled = True
                self._journal(
                    INSPECTION_ONLY_EVENT, {"component": "merger_seat_driver"}
                )
            return ()
        paused = self._paused_project_keys()
        outcomes: list[SeatTickOutcome] = []
        for project_key in self._projects:
            outcomes.extend(await self._tick_project(project_key, paused))
        if not self._stalled_surfaced and self._recovered >= set(self._projects):
            self._stalled_surfaced = True
            self._surface_stalled_wakes()
        return tuple(outcomes)

    async def _tick_project(
        self, project_key: str, paused: frozenset[str] | None
    ) -> list[SeatTickOutcome]:
        from hermes_orchestrator.role_drift_reconcile import (
            FENCE_PREFIX,
            fence_clear_command,
        )

        channel = self.flow.merger.read_channel(project_key)
        if (
            channel is not None
            and channel.state == "replacing"
            and str(channel.replacement_reason or "").startswith(FENCE_PREFIX)
        ):
            # INFRA-579 S11: a merger runtime switch holds the channel
            # fenced; nothing is settled, released or parked against an
            # identity that is being replaced. The switch clears its own
            # fence (installing or releasing it, or the daemon releases it
            # for a project not opted in); the next tick resumes. A fence
            # nothing clears is released by the named command.
            return [
                SeatTickOutcome(
                    project_key,
                    "waiting",
                    reason=(
                        "merger_switch_fenced: the reviewer channel is fenced "
                        f"by a runtime switch ({channel.replacement_reason}); "
                        "`hermes-orchestrator roles status --project "
                        f"{project_key}` names its step; clear: "
                        f"{fence_clear_command(project_key)} releases the "
                        "fence (the old seat serves again)"
                    ),
                )
            ]
        outcomes: list[SeatTickOutcome] = []
        for step, run in (
            ("settlements", self._settlements_step),
            ("review", self._review_step),
            ("advance_offers", self._advance_offers_step),
            ("refused_parks", self._refused_parks_step),
        ):
            try:
                outcome = await run(project_key, paused)
            except Exception as error:
                outcome = self._failed(project_key, step, error)
            if outcome is not None:
                outcomes.append(outcome)
        try:
            await self.flow.turns.resume_graph_blocked_settlements((project_key,))
        except Exception as error:
            outcomes.append(self._failed(project_key, "graph_blocked", error))
        return outcomes

    # -- step 1: settlement sweep -----------------------------------------

    async def _settlements_step(
        self, project_key: str, paused: frozenset[str] | None
    ) -> SeatTickOutcome | None:
        del paused
        if project_key not in self._recovered:
            if not self._due(project_key, "recover", "restart"):
                return None
            await self.flow.reviews.resume_settlements(project_key)
            # The same orphaned-submission repair ``recover_outstanding``
            # runs at ``MergerSession``'s restart boundary.
            self.flow.turns.reconcile_orphaned_submissions(project_key)
            self._recovered.add(project_key)
            return SeatTickOutcome(project_key, "recovered")
        settlements = getattr(self.flow, "settlements", None)
        if settlements is None:
            return None
        resumable = tuple(
            settlement.settlement_id
            for settlement in settlements.resumable(project_key)
        )
        if not resumable or not self._due(project_key, "settlements", resumable):
            return None
        await self.flow.reviews.resume_settlements(project_key)
        return SeatTickOutcome(project_key, "settlements_resumed")

    # -- INFRA-383/584: advance-review offers of queued candidates -------

    async def _advance_offers_step(
        self, project_key: str, paused: frozenset[str] | None
    ) -> SeatTickOutcome | None:
        """The one production call site of
        ``MergerTurnService.offer_queued_reviews``: every tick, after the
        review step, whether or not a wake holds the Reviewer (the walk
        itself applies the cap-1 rule: gated only right after this tick's
        slot-occupied release pass, retire-only otherwise). Skipped, zero
        writes, while the pause state is unreadable or the project is
        paused -- the same fail-closed read the head step makes."""

        if paused is None or project_key in paused:
            return None
        offered = self.flow.turns.offer_queued_reviews(project_key)
        if not offered:
            return None
        return SeatTickOutcome(
            project_key, "offered", "advance_review:" + ",".join(offered)
        )

    # -- the merge_refused parks a replaced Reviewer left behind ----------

    async def _refused_parks_step(
        self, project_key: str, paused: frozenset[str] | None
    ) -> SeatTickOutcome | None:
        """INFRA-497: beside INFRA-397's ``reoffer_stale_admitted_wake``
        (the admitted-wake case, in :meth:`_review_step`), the completed-
        wake case: a ``merge_refused`` park whose approving Reviewer was
        replaced is offered to the Reviewer that holds the channel now
        (``MergerTurnService.reoffer_refused_merge_parks``). Idempotent
        per dispatch key, so only the first tick after a rotation writes;
        a park with no Reviewer to offer to writes nothing."""

        del paused
        reoffered = self.flow.turns.reoffer_refused_merge_parks(project_key)
        if not reoffered:
            return None
        return SeatTickOutcome(
            project_key, "reoffered", "merge_refused_park:" + ",".join(reoffered)
        )

    # -- steps 2 and 3: the outstanding wake, else the head pending wake --

    async def _review_step(
        self, project_key: str, paused: frozenset[str] | None
    ) -> SeatTickOutcome | None:
        turns = self.flow.turns
        outstanding = turns.outstanding_wake(project_key)
        if outstanding is not None:
            # INFRA-283: the outstanding wake is advanced through the ONE
            # owned-operation step, which keeps this exact order (INFRA-383
            # advance evidence, then the settle grace, then the INFRA-397
            # re-offer BELOW the grace -- critique 2 C-2 -- then pacing,
            # then ``handle_turn``). The daemon's in-memory grace and
            # pacing are injected, so a waiting tick still writes nothing.
            event = outstanding[0]
            step = await turns.advance_owned_wake(
                project_key,
                event.event_id,
                expected=WakeStepExpectation(candidate_sha=event.candidate_sha),
                outstanding=outstanding,
                in_grace=lambda: not self._submission_past_grace(project_key),
                due=lambda name, situation: self._due(project_key, name, situation),
            )
            if step.action == WAKE_ACTION_WAIT or step.action == WAKE_ACTION_REFUSED:
                return SeatTickOutcome(
                    project_key, "waiting", step.reason, event.event_id
                )
            if step.reason == "advance_evidence":
                return SeatTickOutcome(
                    project_key, "settled", "advance_evidence", step.result
                )
            if step.action == WAKE_ACTION_REOFFERED:
                return SeatTickOutcome(
                    project_key, "reoffered", "stale_submission", event.event_id
                )
            return SeatTickOutcome(project_key, "settled", step.reason, event.event_id)
        if paused is None:
            # The durable pause state could not be read: fail closed for
            # releases, exactly as ``MergerSession._admission_catchup``.
            return SeatTickOutcome(project_key, "waiting", "pause_state_unreadable")
        if project_key in paused:
            return SeatTickOutcome(project_key, "waiting", "project_paused")
        return await self._head_step(project_key)

    async def _head_step(self, project_key: str) -> SeatTickOutcome | None:
        merger = self.flow.merger
        event = merger.next_releasable_candidate(project_key)
        if event is None:
            return None
        event_id = str(event.event_id)
        channel = merger.read_channel(project_key)
        if channel is None or channel.state != "ready":
            return await self._publication_first(
                project_key, event_id, "channel_not_ready"
            )
        seat = self._seat_ref_for(project_key)
        if seat is None:
            return await self._publication_first(project_key, event_id, "seat_unbound")
        # INFRA-283: the head is advanced through the ONE owned-operation
        # step. It reads the dispatch receipt and its seat packet itself
        # (``published`` waits, ``received`` reconciles the admission
        # without re-sending), paces on the same situation this tick
        # always paced on -- extended here with the seat's own identity --
        # and otherwise releases through ``release_next_candidate`` pinned
        # to this head, exactly the call this step used to make.
        seat_identity = (
            getattr(seat, "generation", None),
            getattr(seat, "session_id", None),
        )
        step = await self.flow.turns.advance_owned_wake(
            project_key,
            event_id,
            expected=WakeStepExpectation(
                state="pending", candidate_sha=event.candidate_sha
            ),
            due=lambda name, situation: self._due(
                project_key, name, (*situation, *seat_identity)
            ),
        )
        if step.stage != WAKE_STAGE_DELIVER and step.action in (
            WAKE_ACTION_WAIT,
            WAKE_ACTION_REFUSED,
        ):
            return SeatTickOutcome(project_key, "waiting", step.reason, event_id)
        if step.action == WAKE_ACTION_WAIT and step.reason == "retry_paced":
            return SeatTickOutcome(project_key, "waiting", "retry_paced", event_id)
        if step.action == WAKE_ACTION_ADMITTED:
            return SeatTickOutcome(project_key, "admitted", None, event_id)
        self._journal_release_step(project_key, event_id, step)
        return SeatTickOutcome(project_key, "released", None, event_id)

    async def _publication_first(
        self, project_key: str, event_id: str, waiting_reason: str
    ) -> SeatTickOutcome:
        """The head cannot be dispatched this tick (no ready channel, or
        no bound seat). Retry the queue's PUBLICATION anyway, then report
        the wait.

        ``MergerTurnService.publication_still_waits`` is INFRA-404's
        publication-only walk: GitHub and SQLite under the ordinary
        reviewer claim, no seat and no App Server. The release walk is
        reached from :meth:`_head_step` BELOW its two early returns, so
        without this a queued candidate whose pull-request slot had
        freed sat ``pending`` for as long as the Reviewer seat stayed
        unbound, while a fresh ``candidate submit`` published itself
        inline and took the slot.

        Paced like every other retry here (:meth:`_due`): at most once
        per ``retry_interval`` per head candidate, not every daemon
        tick. Never reached with an empty queue. One attempt costs, per
        candidate the walk tries, two GitHub calls and about six write
        transactions (docs/seat-publication-walk-notes.md). It never
        opens a SECOND pull request: publication itself refuses to
        create one while another is open.

        A head that was already DISPATCHED is left alone (zero writes):
        it was published before it was dispatched, and its own open
        pull request holds the slot, so nothing behind it can publish.

        No guard of its own: :meth:`_tick_project` isolates every step
        and :meth:`_failed` reports a raising walk once per error type;
        the settlement step of the same tick has already run.
        """

        if (
            self.flow.merger.wake_dispatch(project_key, event_id) is None
            and self._due(project_key, "publication", event_id)
            and await self.flow.turns.publication_still_waits(project_key) is True
        ):
            return SeatTickOutcome(
                project_key, "waiting", "publication_pending", event_id
            )
        return SeatTickOutcome(project_key, "waiting", waiting_reason, event_id)

    # -- durable reads -----------------------------------------------------

    def _submission_past_grace(self, project_key: str) -> bool:
        if self._database is None or not self._settle_grace:
            return True
        row = self._database.execute(
            "SELECT MAX(updated_at) AS latest FROM submitted_verdicts "
            "WHERE project_key = ? AND state = 'submitted'",
            (project_key,),
        ).fetchone()
        if row is None or row["latest"] is None:
            return True
        try:
            latest = datetime.fromisoformat(str(row["latest"]))
        except ValueError:
            return True
        if latest.tzinfo is None:
            latest = latest.replace(tzinfo=UTC)
        return self._now() - latest >= self._settle_grace

    # -- pacing and diagnostics -------------------------------------------

    def _due(self, project_key: str, step: str, situation: object) -> bool:
        key = (project_key, step)
        now = self._now()
        last = self._last_attempt.get(key)
        if (
            last is not None
            and last[0] == situation
            and now - last[1] < self._retry_interval
        ):
            return False
        self._last_attempt[key] = (situation, now)
        return True

    def _failed(
        self, project_key: str, step: str, error: BaseException
    ) -> SeatTickOutcome:
        """A typed diagnostic for one failed step. stderr every time;
        the journal once per (project, step, error type) per process, so
        a persistent failure cannot grow the event log every tick."""

        reason = f"{step}:{type(error).__name__}"
        print(
            f"merger seat tick failed for {project_key} ({reason}): {error}",
            file=sys.stderr,
        )
        dedup = (project_key, step, type(error).__name__)
        if dedup not in self._reported_failures:
            self._reported_failures.add(dedup)
            self._journal(
                "merger.seat_tick_failed",
                {
                    "project_key": project_key,
                    "step": step,
                    "error": type(error).__name__,
                },
            )
        return SeatTickOutcome(project_key, "failed", reason)
