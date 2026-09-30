"""INFRA-361: the exact review-custody fence shared by every terminal
completion, ownership-finalization and lease-reclamation authority.

The live INFRA-284 incident: graph completion marked the issue Done and
authorized reclaiming its worktree lease while the candidate's
``corrections_required`` verdict was still ``submitted`` and its wake
still ``delivered``. The verdict was then unreachable -- the reviewer
channel had gone uncertain, ``MergerTurnService.reconcile_uncertain_
channel`` refused ``verdict_outstanding`` because the row existed, and
``_settle_wake`` refused ``stale_submission`` because the channel was not
ready. Nothing in the system could dispose the verdict; only a manual
operator repair did.

This module is the first half of closing that: ONE durable predicate,
evaluated on the CALLER'S OWN connection inside the very transaction that
would complete, retire or reclaim, naming the exact wake event and
candidate holding custody. The second half is the supported recovery for
a verdict whose custody outlived its channel or lease --
:meth:`hermes_orchestrator.reviews.ReviewService.recover_submitted_verdict`
-- which is what an operator runs when the fence reports custody it can
no longer settle the ordinary way, and what remains available when a
completion legitimately landed first.

Custody vocabulary
------------------

An issue is in EXACT review custody when either durable fact holds for
the issue's current candidate:

* a ``wake_deliveries`` row in :data:`CUSTODY_WAKE_STATES` (``delivered``
  or ``admitted``) -- the reviewer is holding that candidate; or
* a ``submitted_verdicts`` row still ``submitted`` -- a reviewer document
  is persisted and its outcome has not been settled.

Settlement exemption
--------------------

The ordinary approval path completes the issue *as part of* settling its
own verdict: ``ReviewService._settle_proven`` marks the review ``merged``
and only then runs ``_transition_after_merge``'s Done CAS, while the
``submitted_verdicts`` row is still ``submitted`` and the wake still
``admitted`` (both are settled by ``MergerTurnService`` after
``complete_review`` returns). Fencing that would deadlock every merge.

So custody is NOT held by a wake/verdict whose OWN review row --
``review:<project_key>:<event_id>``, the deterministic id
``ReviewService.record_verdict_in`` mints -- is already durably ``merged``
at exactly that candidate with a merge sha. That is a durable, exact
discriminator: the verdict's outcome is already decided and the
completion being fenced IS that verdict's own outcome. Nothing is
inferred from timestamps, and no caller has to thread a "this is my own
settlement" flag through the queue.

Zero writes
-----------

Every function here is strictly read-only. Each fence site turns a
non-``None`` answer into its own typed refusal with no row change:
``graph_lifecycle.complete_bound_node_in`` raises
:class:`ReviewCustodyActive` (rolling back the whole Done transaction it
is composed into), ``terminal_ownership.settle_issue_ownership_in``
returns its ``review_custody_active`` hold, and ``WorktreeLeases``'
cleanup claim raises ``CleanupBlocked``.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any

#: The typed reason every fence site reports. Held-reason strings are
#: ``f"{CUSTODY_HOLD_REASON}:{event_id}"`` so an operator reading a hold
#: gets the exact wake event without a second query.
CUSTODY_HOLD_REASON = "review_custody_active"

#: ``wake_deliveries`` states in which the reviewer is holding a
#: candidate. ``pending`` is queued but not yet handed over, and
#: ``completed``/``deferred``/``rejected``/``review_held`` are terminal or
#: explicitly parked, so none of them hold custody.
CUSTODY_WAKE_STATES = ("delivered", "admitted")


@dataclass(frozen=True, slots=True)
class ReviewCustody:
    """One exact custody fact: which wake event, at which candidate.

    INFRA-361 (Sol correction e2327a29, packet 2): ``verdict_digest`` and
    ``review_id`` carry the rest of the reviewed identity so a lifecycle
    step that runs WHILE this custody is held -- notably
    ``ResidualDispositionStore._apply_new_scope`` -- can journal the exact
    verdict document and review it moved the scope away from, instead of
    leaving the recovery to guess later from an issue-level row. Both are
    ``None`` when the fact does not exist yet (a bare outstanding wake has
    no verdict document; an unsettled verdict usually has no ``reviews``
    row, because ``record_verdict_in`` has not run).
    """

    project_key: str
    issue_id: str
    event_id: str
    candidate_sha: str
    wake_state: str | None
    verdict_state: str | None
    verdict_digest: str | None = None
    review_id: str | None = None

    def as_provenance(self) -> dict[str, str | None]:
        """The canonical journaled shape of this custody fact.

        One dict, sorted-key-stable, written into the
        ``residual_disposition.scope_transferred`` payload and compared
        field-for-field by
        :meth:`~hermes_orchestrator.reviews.ReviewService.
        recover_submitted_verdict`. Keeping the shape here means the
        writer and the reader can never disagree about the key names.
        """

        return {
            "event_id": self.event_id,
            "candidate_sha": self.candidate_sha,
            "wake_state": self.wake_state,
            "verdict_state": self.verdict_state,
            "verdict_digest": self.verdict_digest,
            "review_id": self.review_id,
        }

    @property
    def hold_reason(self) -> str:
        """The typed held-reason string, naming the exact wake event."""

        return f"{CUSTODY_HOLD_REASON}:{self.event_id}"

    def detail(self, action: str) -> str:
        """One operator-readable line explaining the refusal."""

        holds = []
        if self.wake_state is not None:
            holds.append(f"wake {self.wake_state}")
        if self.verdict_state is not None:
            holds.append(f"verdict {self.verdict_state}")
        held_by = ", ".join(holds) if holds else "review custody"
        return (
            f"{action} for issue {self.issue_id!r} in project "
            f"{self.project_key!r} is fenced by {CUSTODY_HOLD_REASON}: "
            f"{held_by} for wake event {self.event_id!r} at candidate "
            f"{self.candidate_sha!r}. Settle the review, or dispose the "
            "verdict through 'hermes verdict-recover --project "
            f"{self.project_key} --event {self.event_id}', then retry."
        )


class ReviewCustodyActive(RuntimeError):
    """A terminal completion refused because exact review custody exists.

    Raised from INSIDE the caller's own transaction (see
    :func:`hermes_orchestrator.graph_lifecycle.complete_bound_node_in`,
    which every admitted-issue Done write composes on its own
    connection), so the refusal rolls the whole completion back: no
    ``admitted_issues`` state change, no ``issue.completed`` /
    ``issue.transitioned`` event, no closed work claims, no roadmap-node
    completion. Byte-for-byte zero writes.
    """

    def __init__(self, custody: ReviewCustody, *, action: str) -> None:
        super().__init__(custody.detail(action))
        self.custody = custody
        self.action = action

    @property
    def reason(self) -> str:
        return CUSTODY_HOLD_REASON

    @property
    def hold_reason(self) -> str:
        return self.custody.hold_reason


def _settlement_authorized_in(
    connection: Any,
    *,
    project_key: str,
    issue_id: str,
    event_id: str,
    candidate_sha: str,
) -> bool:
    """True iff this wake/verdict's OWN review already proves a merge.

    See the module docstring's "Settlement exemption": the review id is
    the deterministic ``review:<project_key>:<event_id>`` that
    ``record_verdict_in`` mints, and every one of project, issue,
    reviewed sha, ``merged`` state and a non-empty merge sha must agree
    -- a review merged for some OTHER candidate of the same issue never
    excuses this candidate's custody.
    """

    row = connection.execute(
        "SELECT 1 FROM reviews WHERE review_id = ? AND project_key = ? "
        "AND issue_id = ? AND reviewed_sha = ? AND state = 'merged' "
        "AND merge_sha IS NOT NULL AND merge_sha <> ''",
        (f"review:{project_key}:{event_id}", project_key, issue_id, candidate_sha),
    ).fetchone()
    return row is not None


def _review_id_in(
    connection: Any,
    *,
    project_key: str,
    issue_id: str,
    event_id: str,
    candidate_sha: str,
) -> str | None:
    """The deterministic review id for this wake, iff that row exists.

    ``review:<project_key>:<event_id>`` is the id
    ``ReviewService.record_verdict_in`` mints; it exists only once a
    verdict has been recorded, so an unsettled submitted verdict
    ordinarily has none. Project, issue and reviewed sha must all agree,
    exactly as :func:`_settlement_authorized_in` requires.
    """

    review_id = f"review:{project_key}:{event_id}"
    row = connection.execute(
        "SELECT 1 FROM reviews WHERE review_id = ? AND project_key = ? "
        "AND issue_id = ? AND reviewed_sha = ?",
        (review_id, project_key, issue_id, candidate_sha),
    ).fetchone()
    return None if row is None else review_id


def outstanding_review_custody_in(
    connection: Any, *, project_key: str, issue_id: str
) -> tuple[ReviewCustody, ...]:
    """EVERY exact review custody fact for the issue, newest first.

    :func:`active_review_custody_in` is the fence's single-answer form of
    this; INFRA-361 (Sol correction e2327a29) needs the whole set so a
    scope transfer applied while custody is held can journal every
    reviewed wake/candidate/verdict it moved the scope away from. One
    entry per wake ``event_id``: a wake that both holds the reviewer and
    carries a submitted verdict is ONE custody fact, reported with both
    states.
    """

    verdict_rows = connection.execute(
        "SELECT v.event_id AS event_id, v.candidate_sha AS candidate_sha, "
        "v.state AS verdict_state, v.verdict_json AS verdict_json, "
        "w.state AS wake_state "
        "FROM submitted_verdicts v "
        "LEFT JOIN wake_deliveries w "
        "ON w.project_key = v.project_key AND w.event_id = v.event_id "
        "WHERE v.project_key = ? AND v.issue_id = ? AND v.state = 'submitted' "
        "ORDER BY v.updated_at DESC, v.rowid DESC",
        (project_key, issue_id),
    ).fetchall()
    placeholders = ",".join("?" for _ in CUSTODY_WAKE_STATES)
    wake_rows = connection.execute(
        "SELECT w.event_id AS event_id, w.candidate_sha AS candidate_sha, "
        "w.state AS wake_state, v.state AS verdict_state, "
        "v.verdict_json AS verdict_json "
        "FROM wake_deliveries w "
        "LEFT JOIN submitted_verdicts v "
        "ON v.project_key = w.project_key AND v.event_id = w.event_id "
        "WHERE w.project_key = ? AND w.issue_id = ? "
        f"AND w.state IN ({placeholders}) "
        "ORDER BY w.updated_at DESC, w.rowid DESC",
        (project_key, issue_id, *CUSTODY_WAKE_STATES),
    ).fetchall()
    custody: list[ReviewCustody] = []
    seen: set[str] = set()
    for row in (*verdict_rows, *wake_rows):
        event_id = str(row["event_id"])
        if event_id in seen:
            continue
        candidate_sha = str(row["candidate_sha"])
        if _settlement_authorized_in(
            connection,
            project_key=project_key,
            issue_id=issue_id,
            event_id=event_id,
            candidate_sha=candidate_sha,
        ):
            continue
        seen.add(event_id)
        wake_state = row["wake_state"]
        verdict_state = row["verdict_state"]
        submitted = verdict_state is not None and str(verdict_state) == "submitted"
        verdict_json = row["verdict_json"]
        custody.append(
            ReviewCustody(
                project_key=project_key,
                issue_id=issue_id,
                event_id=event_id,
                candidate_sha=candidate_sha,
                wake_state=(
                    None
                    if wake_state is None
                    or str(wake_state) not in CUSTODY_WAKE_STATES
                    else str(wake_state)
                ),
                verdict_state=("submitted" if submitted else None),
                verdict_digest=(
                    hashlib.sha256(str(verdict_json).encode("utf-8")).hexdigest()
                    if submitted and verdict_json is not None
                    else None
                ),
                review_id=_review_id_in(
                    connection,
                    project_key=project_key,
                    issue_id=issue_id,
                    event_id=event_id,
                    candidate_sha=candidate_sha,
                ),
            )
        )
    return tuple(custody)


def active_review_custody_in(
    connection: Any, *, project_key: str, issue_id: str
) -> ReviewCustody | None:
    """The issue's exact review custody on ``connection``, or ``None``.

    Strictly read-only, and never opens a transaction of its own: the
    caller composes this inside the same ``BEGIN IMMEDIATE`` as the write
    it authorizes, so a custody fact committed at any point up to that
    write is always honored and there is no separate pre-write read to
    race.

    A still-``submitted`` verdict is reported in preference to a bare
    outstanding wake -- it is the stronger fact (a reviewer document
    exists and its outcome is undecided) and the one the recovery
    consumes. Within each kind the newest row wins, ordered by the
    durable ``updated_at`` and then ``rowid``, never by wall clock.
    """

    return next(
        iter(
            outstanding_review_custody_in(
                connection, project_key=project_key, issue_id=issue_id
            )
        ),
        None,
    )


def require_no_review_custody_in(
    connection: Any, *, project_key: str, issue_id: str, action: str
) -> None:
    """Raise :class:`ReviewCustodyActive` iff custody exists. Zero writes."""

    custody = active_review_custody_in(
        connection, project_key=project_key, issue_id=issue_id
    )
    if custody is not None:
        raise ReviewCustodyActive(custody, action=action)
