"""Gate an issue's Done transition on a resolved completion check (INFRA-274).

``residual_completion.py`` observes an issue's blocking residuals and
resolves an operator's (or an already-accepted scope's) decision about
them into ``done`` / ``same_scope`` / ``new_scope`` / ``obsolete`` /
``scope_required`` -- but it is a PURE pair that never writes anything,
and it never durably records a completion-check outcome for a caller to
find again. ``residual_dispositions.py`` durably applies an already-
accepted decision, exactly once per idempotency key, but never decides
FOR ITSELF whether a decision is even required.

:class:`CompletionBarrier` is the seam that composes the two into the
one check ``reviews.py``'s ``_project_after_merge`` and ``queue.py``'s
``complete`` both gate on: :meth:`CompletionBarrier.check_in` observes
the issue's current residuals and its latest applied disposition (if
any) ON THE CALLER'S OWN CONNECTION -- never opening a transaction of
its own -- so a caller can compose it inside the SAME ``BEGIN
IMMEDIATE`` that performs an issue's Done compare-and-swap.
:meth:`CompletionBarrier.dispose_in` is the operator-facing write: it
resolves a freshly supplied decision against the issue's current
residuals first, refusing with zero writes when the decision does not
actually resolve them, and only then durably applies it through
``ResidualDispositionStore.apply_in`` on the same caller-supplied
connection.

Neither method ever closes a claim, supersedes an assignment, or writes
anything the two modules above do not already know how to write --
this module owns no new domain state beyond the ``completion.
scope_required`` event it appends (durable ONLY as a diagnostic trail;
the row of record for "is this issue allowed to be Done right now" is
always re-derived live from ``residual_completion.observe_residuals``
and ``residual_dispositions.latest_applied``, never read back from this
event).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.residual_completion import (
    NonterminalResidual,
    ResidualDecision,
    ResidualInventory,
    ResolutionResult,
    observe_residuals,
    resolve_residual_disposition,
)
from hermes_orchestrator.residual_dispositions import (
    DispositionOutcome,
    DispositionRecord,
    FollowUpSpec,
    ResidualDispositionStore,
)

#: The one refusal code every caller of this module branches on: a
#: barrier verdict, a queue completion refusal, and a candidate-intake
#: rejection are all reported under this same literal so an operator
#: (or a script) sees one vocabulary across every surface.
SCOPE_REQUIRED = "scope_required"

#: The event type appended (at most once per distinct blocking
#: inventory) whenever :meth:`CompletionBarrier.check_in` holds an
#: issue short of Done for lack of a resolving disposition.
SCOPE_REQUIRED_EVENT = "completion.scope_required"

BarrierResult = Literal["done", "same_scope", "scope_required"]


@dataclass(frozen=True, slots=True)
class BarrierVerdict:
    """The result of one :meth:`CompletionBarrier.check_in` call.

    ``result`` is the only field a caller needs to branch on: ``"done"``
    means the issue's Done transition is legal right now (no blocking
    residuals, or an applied ``new_scope``/``obsolete`` disposition);
    ``"same_scope"`` means the parent must stay active (an applied
    ``same_scope`` disposition); ``"scope_required"`` means hold --
    there are blocking residuals and no disposition resolves them yet.
    ``reason`` is :mod:`residual_completion`'s own reason constant for
    the underlying resolution; ``inventory`` and ``disposition`` are
    the exact observed rows the verdict was computed from.
    """

    result: BarrierResult
    reason: str
    inventory: ResidualInventory
    disposition: DispositionRecord | None


class CompletionRefused(ValueError):
    """A :meth:`CompletionBarrier.dispose_in` decision does not resolve
    the issue's current blocking residuals; zero writes occur.

    ``reason`` is always one of :mod:`residual_completion`'s fixed
    reason constants (e.g. ``FOLLOW_UP_REQUIRED``, ``EVIDENCE_REQUIRED``,
    ``DECIDER_REQUIRED``, ``UNDISPOSITIONED_RESIDUALS``), so a caller can
    branch on it without matching a free-form message.
    """

    def __init__(self, reason: str, *, detail: str | None = None) -> None:
        self.reason = reason
        super().__init__(detail or reason)


def _default_now() -> datetime:
    return datetime.now(UTC)


def _default_ids() -> str:
    return uuid.uuid4().hex


def _decision_from_record(record: DispositionRecord | None) -> ResidualDecision | None:
    """The already-applied disposition, recast as a decision.

    :func:`~hermes_orchestrator.residual_completion.resolve_residual_disposition`
    takes a decision, never a stored record -- this is the thin
    translation so a REPLAY of :meth:`CompletionBarrier.check_in` (no
    fresh decision offered) still resolves against whatever an operator
    already durably decided.
    """

    if record is None:
        return None
    return ResidualDecision(
        kind=record.disposition,
        decided_by=record.decided_by,
        evidence=record.evidence,
        follow_up_issue_id=record.follow_up_issue_id,
    )


def _barrier_result(result: ResolutionResult) -> BarrierResult:
    if result == "same_scope":
        return "same_scope"
    if result in ("done", "new_scope", "obsolete"):
        return "done"
    return "scope_required"


#: Reviewer correction (coverage binding): the latest applied
#: disposition exists, but does not cover every residual currently
#: blocking the issue -- a residual that appeared (or changed identity)
#: after the disposition was decided can never inherit its waiver.
UNCOVERED_RESIDUALS = "uncovered_residuals"


@dataclass(frozen=True, slots=True)
class BarrierEvaluation:
    """The pure read-and-classify half of :meth:`CompletionBarrier.check_in`,
    with ZERO writes.

    ``verdict`` is exactly the :class:`BarrierVerdict` ``check_in``
    returns -- the one thing every OTHER caller needs (e.g. ``explain.py``,
    read-only by contract, calls :func:`evaluate_barrier_in` directly and
    only ever reads ``.verdict``). ``uncovered``/``covered_residuals`` are
    populated only when the verdict is ``scope_required`` because of the
    coverage-binding check (see :func:`_uncovered_residuals`) -- they are
    what ``check_in`` needs to journal the right diagnostic detail on its
    own event append; both are ``None`` for every other verdict.
    """

    verdict: BarrierVerdict
    uncovered: tuple[NonterminalResidual, ...] | None = None
    covered_residuals: tuple[dict[str, str], ...] | None = None


def evaluate_barrier_in(
    reader: sqlite3.Connection,
    *,
    project_key: str,
    issue_id: str,
    inventory: ResidualInventory,
) -> BarrierEvaluation:
    """Classify ``issue_id``'s current completion state against
    ``inventory`` -- the ONE pure half of :meth:`CompletionBarrier.check_in`,
    reused unchanged by ``explain.py`` so a diagnosis surface and the
    actual Done gate never disagree.

    The exact sequence :meth:`CompletionBarrier.check_in` used to run
    inline, now shared: the latest applied disposition via
    :meth:`~hermes_orchestrator.residual_dispositions.ResidualDispositionStore.latest_applied`
    (a ``@staticmethod`` -- no write-capable store construction needed),
    then :func:`_uncovered_residuals`, then :func:`_decision_from_record`,
    then :func:`~hermes_orchestrator.residual_completion.resolve_residual_disposition`,
    then :func:`_barrier_result`. Writes nothing -- ``inventory`` must
    already be observed by the caller (``check_in`` composes this with
    its own ``observe_residuals`` call, done first so it can also feed
    ``reconcile_in``; ``explain.py`` observes it the same way, without
    ``reconcile_in``, staying read-only).
    """

    record = ResidualDispositionStore.latest_applied(
        reader, project_key=project_key, issue_id=issue_id
    )
    # Reviewer correction (coverage binding): an ``obsolete``/
    # ``new_scope`` disposition resolves only the EXACT residual
    # inventory it was decided against -- newly appeared (or
    # re-identified) blocking work is never silently waived by an old
    # record. Checked BEFORE the ordinary resolver below, so an
    # otherwise-authorizing disposition never masks it. ``same_scope``
    # is exempt: see :meth:`CompletionBarrier.check_in`'s own docstring
    # for why.
    if record is not None and record.disposition != "same_scope":
        uncovered = _uncovered_residuals(record, inventory.blocking)
        if uncovered:
            return BarrierEvaluation(
                verdict=BarrierVerdict(
                    result="scope_required",
                    reason=UNCOVERED_RESIDUALS,
                    inventory=inventory,
                    disposition=record,
                ),
                uncovered=uncovered,
                covered_residuals=record.covered_residuals,
            )
    decision = _decision_from_record(record)
    resolution = resolve_residual_disposition(inventory, decision)
    result = _barrier_result(resolution.result)
    return BarrierEvaluation(
        verdict=BarrierVerdict(
            result=result,
            reason=resolution.reason,
            inventory=inventory,
            disposition=record,
        ),
    )


def _uncovered_residuals(
    record: DispositionRecord, blocking: tuple[NonterminalResidual, ...]
) -> tuple[NonterminalResidual, ...]:
    """Blocking residuals the disposition's frozen inventory never named
    -- OR names under a since-changed revision.

    Reviewer correction (revision fingerprint): coverage is by
    ``(kind, identity, revision)`` -- a brand-new identity is uncovered
    exactly as before, but a residual whose ``(kind, identity)`` the
    disposition DID name is now also uncovered if its content has
    materially changed since (e.g. a roadmap work node re-scoped with
    new required content and moved out of ``planned``). ``state`` alone
    is deliberately never part of the comparison beyond what a kind's
    own ``revision`` digest already includes (see each ``_observe_*``
    function in :mod:`residual_completion`) -- a change this module
    should ignore (e.g. an assignment's own bookkeeping) never appears
    in that digest to begin with.
    """

    covered_revisions = {
        (str(item["kind"]), str(item["identity"])): str(item.get("revision", ""))
        for item in record.covered_residuals
    }
    return tuple(
        residual
        for residual in blocking
        if covered_revisions.get((residual.kind, residual.identity))
        != residual.revision
    )


def _residual_hash(inventory: ResidualInventory) -> str:
    """A stable digest of exactly the residuals currently blocking.

    Two inventories with the same blocking ``(kind, identity, state)``
    triples hash identically regardless of observation order or of any
    non-blocking residual present alongside them -- the dedup this
    supports (see :meth:`CompletionBarrier.check_in`) cares only about
    what is actually holding the issue back.
    """

    identities = sorted(
        f"{residual.kind}:{residual.identity}:{residual.state}"
        for residual in inventory.blocking
    )
    return hashlib.sha256("|".join(identities).encode("utf-8")).hexdigest()


class CompletionBarrier:
    """Gate an issue's Done compare-and-swap on an explicit, durable check."""

    def __init__(
        self,
        database: Database,
        *,
        events: EventStore,
        dispositions: ResidualDispositionStore,
        ids: Callable[[], str] | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._database = database
        self._events = events
        self._dispositions = dispositions
        self._ids = ids or _default_ids
        self._now = now or _default_now

    def check_in(
        self,
        connection: sqlite3.Connection,
        *,
        project_key: str,
        issue_id: str,
    ) -> BarrierVerdict:
        """Whether ``issue_id`` may reach Done right now, on ``connection``.

        Observes residuals and the latest applied disposition on THIS
        connection -- never opening a transaction of its own -- so a
        caller composes this inside the same ``BEGIN IMMEDIATE`` that
        performs the issue's own Done CAS, and the two can never
        observe different durable snapshots. A ``scope_required``
        verdict appends ``completion.scope_required`` at most once per
        distinct blocking inventory (see :func:`_residual_hash`);
        replaying this call with the identical blocking set writes
        nothing new.
        """

        from hermes_orchestrator.graph_lifecycle import reconcile_in

        reconcile_in(
            connection, project_key=project_key, issue_id=issue_id, now=self._now()
        )
        inventory = observe_residuals(
            connection, project_key=project_key, issue_id=issue_id, now=self._now
        )
        # Reviewer correction (one shared classifier): the actual
        # decision -- latest applied disposition, coverage binding,
        # resolution -- is the ONE pure function ``explain.py`` also
        # calls; this method only adds the durable event append a
        # ``scope_required`` verdict gets, never a second classification.
        evaluation = evaluate_barrier_in(
            connection, project_key=project_key, issue_id=issue_id, inventory=inventory
        )
        verdict = evaluation.verdict
        if verdict.result == "scope_required":
            self._append_scope_required_once(
                connection,
                project_key=project_key,
                issue_id=issue_id,
                inventory=inventory,
                uncovered=evaluation.uncovered,
                covered_residuals=evaluation.covered_residuals,
            )
        return verdict

    def guard_done_in(
        self,
        connection: sqlite3.Connection,
        *,
        project_key: str,
        issue_id: str,
    ) -> BarrierVerdict:
        """The one canonical Done-transition gate, named for its calling
        convention.

        Reviewer correction (every Done path guarded): a pure alias for
        :meth:`check_in`, composed on the SAME connection immediately
        before EVERY authoritative Done compare-and-swap this codebase
        performs -- ``ReviewService._project_after_merge``'s ordinary
        branch, its missing-intent recovery
        (``_reconstruct_missing_after_merge_intents``), and every
        acceptance-satisfaction completion
        (``ReviewService.reconcile_acceptance`` and the ``cli.py``
        ``satisfy_acceptance`` command). There is exactly ONE
        implementation of "may this issue reach Done right now"; every
        call site composes it here rather than re-deriving its own.
        """

        return self.check_in(connection, project_key=project_key, issue_id=issue_id)

    def dispose_in(
        self,
        connection: sqlite3.Connection,
        *,
        project_key: str,
        issue_id: str,
        decision: ResidualDecision,
        idempotency_key: str,
        brief: str | None = None,
        follow_up: FollowUpSpec | None = None,
        reason: str | None = None,
    ) -> DispositionOutcome:
        """Apply an operator's decision, refusing first when it does not resolve.

        Observes the issue's current residuals on ``connection`` and
        resolves ``decision`` against them; a ``scope_required``
        resolution (a missing follow-up spec, missing evidence, a
        missing decider, or no decision at all) raises
        :class:`CompletionRefused` with ZERO writes -- the durable
        ``ResidualDispositionStore.apply_in`` write below never runs.
        Any other resolution (including a replayed ``idempotency_key``,
        which ``apply_in`` itself recognizes) proceeds to the durable
        write on this SAME connection, so a caller can compose this
        with, e.g., the parent issue's own Done transition atomically.
        """

        inventory = observe_residuals(
            connection, project_key=project_key, issue_id=issue_id, now=self._now
        )
        resolution = resolve_residual_disposition(inventory, decision)
        if resolution.result == "scope_required":
            raise CompletionRefused(resolution.reason)
        return self._dispositions.apply_in(
            connection,
            project_key=project_key,
            issue_id=issue_id,
            decision=decision,
            idempotency_key=idempotency_key,
            brief=brief,
            follow_up=follow_up,
            reason=reason,
        )

    def _append_scope_required_once(
        self,
        connection: sqlite3.Connection,
        *,
        project_key: str,
        issue_id: str,
        inventory: ResidualInventory,
        uncovered: tuple[NonterminalResidual, ...] | None = None,
        covered_residuals: tuple[dict[str, str], ...] | None = None,
    ) -> None:
        digest = _residual_hash(inventory)
        newest = connection.execute(
            "SELECT payload_json FROM events WHERE event_type = ? "
            "AND aggregate_type = 'issue' AND aggregate_id = ? "
            "ORDER BY sequence DESC LIMIT 1",
            (SCOPE_REQUIRED_EVENT, issue_id),
        ).fetchone()
        if newest is not None:
            existing_payload = json.loads(str(newest["payload_json"]))
            if existing_payload.get("residual_hash") == digest:
                return
        payload: dict[str, object] = {
            "project_key": project_key,
            "issue_id": issue_id,
            "residual_hash": digest,
            "residuals": [
                {
                    "kind": residual.kind,
                    "identity": residual.identity,
                    "state": residual.state,
                }
                for residual in inventory.blocking
            ],
        }
        if uncovered is not None:
            # Reviewer correction (revision fingerprint): a durable
            # trail of exactly what changed under a disposition's
            # frozen coverage -- ``old_revision`` is ``None`` for a
            # brand-new identity the disposition never named at all.
            covered_by_key = {
                (str(item["kind"]), str(item["identity"])): str(
                    item.get("revision", "")
                )
                for item in (covered_residuals or ())
            }
            payload["uncovered_residuals"] = [
                {
                    "kind": residual.kind,
                    "identity": residual.identity,
                    "old_revision": covered_by_key.get(
                        (residual.kind, residual.identity)
                    ),
                    "new_revision": residual.revision,
                }
                for residual in uncovered
            ]
        self._events.append(
            connection,
            EventInput(
                event_type=SCOPE_REQUIRED_EVENT,
                aggregate_type="issue",
                aggregate_id=issue_id,
                actor="orchestrator",
                payload=payload,
            ),
        )
