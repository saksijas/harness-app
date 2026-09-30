"""INFRA-613: an ambiguous merge activation reaches the Coordinator once.

An ``activate:<merge_sha>`` intent that settles ``ambiguous`` means
nothing proved which runtime is live after a merge: the applier exited
without a terminal record, its claim never completed, or neither the new
nor the restored runtime reported healthy. Nothing retries it on its
own. It used to be visible only in ``activation_applies``.

Delivery reuses the operator/Coordinator decision inbox exactly as the
other daemon-raised, informational notices do (``stray_report``,
``identity_notice``, ``lead_rotation``'s ``rotation_abandon_required``):
one ``operator_decisions`` row in :data:`ACTIVATION_AMBIGUOUS_CATEGORY`,
non-gating and laneless, with its ``operator_decision.raised`` journal
entry. Its ``issue_id`` is the fixed ``activate:<merge_sha>``
coordinate, not a real issue.

Raised once per ambiguous settle: :func:`raise_ambiguous_activation_in`
runs only inside the compare-and-set that moves the intent INTO
``ambiguous`` (``PostMergeAdvance._mark_intent``, and
``activation.settle_merge_intent`` for an operator re-attempt whose own
apply ended ambiguous), on that same transaction. A replayed tick finds
no ``intended`` row and raises nothing. The dedup is the decision
inbox's own: at most one PENDING notice per merge sha. A second
ambiguous re-attempt while the notice is still pending adds nothing; one
after the notice was answered or withdrawn is a new ambiguous outcome
and raises a new notice. A re-attempt that settles the intent in a
proven state (``verified`` or ``rolled_back``) withdraws a still-pending
notice (:func:`withdraw_ambiguous_activation_in`). So does a later merge
that contains it: when that merge's intent settles ``verified`` (the
post-merge advance, or a re-attempt), every ``ambiguous`` intent it
provably contains settles ``verified`` in the same transaction and its
notice is withdrawn (:func:`settle_contained_ambiguous_in`). Every
withdrawal writes an ``operator_decision.auto_resolved`` receipt.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from hermes_orchestrator.command_names import render as render_command
from hermes_orchestrator.decision_inbox import raised_event
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.operator_decisions import (
    ACTIVATION_AMBIGUOUS_CATEGORY,
    URGENCY_HIGH,
    DecisionOption,
    DecisionRefused,
    DecisionRequest,
    OperatorDecisions,
)

_LOG = logging.getLogger(__name__)

NOTICE_PROJECT_KEY = "hermes"
NOTICE_CELL_ID = "daemon"
NOTICE_SESSION_ID = "runtime-activation"
RUNBOOK = "docs/operations/runtime-reattempt.md"


def request_key(merge_sha: str) -> str:
    return f"{ACTIVATION_AMBIGUOUS_CATEGORY}:{merge_sha}"


def reattempt_command(merge_sha: str) -> str:
    """The one supported re-attempt, as the runbook spells it."""

    return render_command("runtime-activate", "--apply", "--merge-sha", merge_sha)


def _request(merge_sha: str, *, project_key: str, reason: str) -> DecisionRequest:
    command = reattempt_command(merge_sha)
    return DecisionRequest(
        issue_id=f"activate:{merge_sha}",
        project_key=project_key,
        cell_id=NOTICE_CELL_ID,
        session_id=NOTICE_SESSION_ID,
        requesting_role="daemon",
        question=(
            f"The runtime activation of merge {merge_sha[:12]} is ambiguous: "
            f"{reason}. Nothing proved which runtime is live, and nothing "
            f"retries it on its own. Re-attempt it with `{command}` "
            f"(run from checkouts/<sha>, see {RUNBOOK})?"
        ),
        authority_reason=(
            "a re-attempt restarts the daemon fleet, so the harness never "
            "runs it on its own"
        ),
        facts=(
            f"intent activate:{merge_sha}",
            reason,
            "this notice gates no dispatch, candidate submit or launch",
            "a re-attempt that verifies withdraws this notice itself",
            "so does the verified activation of a later merge containing it",
        ),
        options=(
            DecisionOption(
                label=f"Will re-attempt: run `{command}` by hand",
                tradeoffs=(
                    "answering runs nothing; the command, run from "
                    "checkouts/<sha>, restarts the fleet on this merge and "
                    "a failed probe rolls back to the prior runtime again"
                ),
            ),
            DecisionOption(
                label="Reject: leave the harness one merge behind",
                tradeoffs="the next self-host merge activates a newer main",
            ),
        ),
        recommendation=f"Run `{command}` from checkouts/<sha> ({RUNBOOK}).",
        delay_impact=(
            "the harness may be running an older runtime than main until "
            "the next activation verifies"
        ),
        paused_scope="nothing",
        urgency=URGENCY_HIGH,
        category=ACTIVATION_AMBIGUOUS_CATEGORY,
        request_key=request_key(merge_sha),
    )


_SAVEPOINT = "activation_notice"


@contextmanager
def notice_savepoint(
    connection: sqlite3.Connection, *, merge_sha: str
) -> Iterator[None]:
    """Fence the notice's writes so they can never block the settle.

    INFRA-613: the notice rides the compare-and-set that moves the
    intent into (or out of) ``ambiguous``, but that fail-closed state
    change matters more than the notice. A :class:`DecisionRefused` or
    ``sqlite3.IntegrityError`` from the inbox rolls back to this
    SAVEPOINT -- undoing only the notice's own partial writes -- and is
    logged; the caller's transaction then commits the state change.
    Anything else still propagates and rolls the whole settle back.
    """

    connection.execute(f"SAVEPOINT {_SAVEPOINT}")
    try:
        yield
    except (DecisionRefused, sqlite3.IntegrityError) as error:
        connection.execute(f"ROLLBACK TO SAVEPOINT {_SAVEPOINT}")
        connection.execute(f"RELEASE SAVEPOINT {_SAVEPOINT}")
        _LOG.warning(
            "activation_ambiguous notice for merge %s not written; the "
            "intent's state change commits without it: %s",
            merge_sha,
            error,
        )
        return
    except BaseException:
        connection.execute(f"ROLLBACK TO SAVEPOINT {_SAVEPOINT}")
        connection.execute(f"RELEASE SAVEPOINT {_SAVEPOINT}")
        raise
    connection.execute(f"RELEASE SAVEPOINT {_SAVEPOINT}")


def raise_ambiguous_activation_in(
    connection: sqlite3.Connection,
    decisions: OperatorDecisions,
    events: EventStore,
    *,
    merge_sha: str,
    reason: str,
) -> str | None:
    """Raise the notice on the caller's transaction.

    Returns the new decision id, or ``None`` when a notice for this merge
    sha is still pending (the inbox's pending ``request_key`` dedup). An
    answered or withdrawn notice does not suppress a new one.
    """

    row = connection.execute(
        "SELECT project_key FROM reviews WHERE merge_sha = ? "
        "ORDER BY updated_at DESC LIMIT 1",
        (merge_sha,),
    ).fetchone()
    project_key = NOTICE_PROJECT_KEY if row is None else str(row["project_key"])
    decision, created = decisions.raise_request_in(
        connection, _request(merge_sha, project_key=project_key, reason=reason)
    )
    if not created:
        return None
    events.append(connection, raised_event(decision))
    return decision.decision_id


def withdraw_ambiguous_activation_in(
    connection: sqlite3.Connection,
    decisions: OperatorDecisions,
    events: EventStore,
    *,
    merge_sha: str,
    answer: str,
    reason: str,
) -> bool:
    """Withdraw a still-pending notice for this sha; ``False`` when none.

    The withdrawal and its ``operator_decision.auto_resolved`` receipt
    (``reason`` is the receipt's machine reason) commit on the caller's
    transaction, the same shape as the response watchdog's
    ``settle_moot_decisions``. A notice an operator already answered is
    not pending, so it is left alone and no receipt is written.
    """

    pending = connection.execute(
        "SELECT decision_id, request_key, project_key, issue_id, cell_id, "
        "session_id FROM operator_decisions "
        "WHERE request_key = ? AND status = 'pending'",
        (request_key(merge_sha),),
    ).fetchone()
    if pending is None:
        return False
    decision_id = str(pending["decision_id"])
    if not decisions.withdraw_request_in(
        connection,
        decision_id=decision_id,
        category=ACTIVATION_AMBIGUOUS_CATEGORY,
        answer=answer,
    ):
        return False
    events.append(
        connection,
        EventInput(
            event_type="operator_decision.auto_resolved",
            aggregate_type="operator_decision",
            aggregate_id=decision_id,
            correlation_id=str(pending["request_key"]),
            actor="harness",
            payload={
                "reason": reason,
                "status": "rejected",
                "category": ACTIVATION_AMBIGUOUS_CATEGORY,
                "project_key": str(pending["project_key"]),
                "issue_id": str(pending["issue_id"]),
                "cell_id": str(pending["cell_id"]),
                "session_id": str(pending["session_id"]),
            },
        ),
    )
    return True


def contained_ambiguous_shas(
    reader: Any, *, verified_sha: str, contained: Callable[[str], bool]
) -> tuple[str, ...]:
    """Ambiguous merge intents the newly verified ``verified_sha`` contains.

    ``contained(merge_sha)`` is the post-merge advance's own proof
    against ``verified_sha`` (exact equality or verified ancestry,
    ``post_merge.proven_in_active_generation``); a git error is "not
    contained". Read BEFORE the settling transaction so no git process
    runs inside it: containment of two fixed shas never changes, and the
    settle's own compare-and-set re-checks the intent is still
    ``ambiguous``.
    """

    rows = reader.execute(
        "SELECT apply_id FROM activation_applies "
        "WHERE apply_id LIKE 'activate:%' AND state = 'ambiguous' "
        "ORDER BY updated_at, apply_id"
    ).fetchall()
    shas = (str(row["apply_id"]).removeprefix("activate:") for row in rows)
    return tuple(sha for sha in shas if sha != verified_sha and contained(sha))


def settle_contained_ambiguous_in(
    connection: sqlite3.Connection,
    decisions: OperatorDecisions,
    events: EventStore,
    *,
    merge_shas: tuple[str, ...],
    verified_sha: str,
    stamp: str,
) -> tuple[str, ...]:
    """Settle ambiguous intents a verified activation contains (INFRA-613).

    Runs on the transaction that journals ``activate:<verified_sha>``
    verified. Each ``activate:<sha>`` in ``merge_shas``
    (:func:`contained_ambiguous_shas`) moves ``ambiguous -> verified``
    by compare-and-set with its ``activation.verified`` event: the
    verified runtime carries that merge, so it is no longer ambiguous.
    Its pending notice is withdrawn with an
    ``operator_decision.auto_resolved`` receipt inside
    :func:`notice_savepoint`, so a refused withdrawal never blocks
    either settle. An intent a competing settle already moved is
    skipped with zero writes. Returns the shas this call settled.
    """

    settled: list[str] = []
    for merge_sha in merge_shas:
        apply_id = f"activate:{merge_sha}"
        reason = f"contained in verified activation of {verified_sha[:12]}"
        cursor = connection.execute(
            "UPDATE activation_applies SET state = 'verified', reason = ?, "
            "updated_at = ? WHERE apply_id = ? AND state = 'ambiguous'",
            (reason, stamp, apply_id),
        )
        if cursor.rowcount == 0:
            continue
        events.append(
            connection,
            EventInput(
                event_type="activation.verified",
                aggregate_type="activation_apply",
                aggregate_id=apply_id,
                payload={"reason": reason, "contained_in": verified_sha},
            ),
        )
        with notice_savepoint(connection, merge_sha=merge_sha):
            withdraw_ambiguous_activation_in(
                connection,
                decisions,
                events,
                merge_sha=merge_sha,
                answer=(
                    f"the verified activation of {verified_sha[:12]} "
                    f"contains merge {merge_sha[:12]}"
                ),
                reason="contained_in_verified_activation",
            )
        settled.append(merge_sha)
    return tuple(settled)


def pending_notice_ids(connection: Any) -> dict[str, str]:
    """merge sha -> pending notice decision id, for status and explain."""

    prefix = f"{ACTIVATION_AMBIGUOUS_CATEGORY}:"
    return {
        str(row["request_key"]).removeprefix(prefix): str(row["decision_id"])
        for row in connection.execute(
            "SELECT request_key, decision_id FROM operator_decisions "
            "WHERE category = ? AND status = 'pending'",
            (ACTIVATION_AMBIGUOUS_CATEGORY,),
        ).fetchall()
    }


def ambiguous_activations(reader: Any) -> list[dict[str, object]]:
    """Every ``activate:<sha>`` intent now ``ambiguous``, oldest first.

    ``status`` lists these; ``explain`` names the one of an issue's own
    merge. ``reader`` is a :class:`Database` or a read-only connection.
    Each row carries the intent's reason, its pending notice (``None``
    once answered or withdrawn) and the one supported re-attempt.

    An intent whose sha IS the active runtime's is left out: that
    runtime is live. One an ancestor of a later merge is not filtered
    here: the post-merge advance settles it ``verified`` (and withdraws
    its notice) when that later merge verifies
    (:func:`settle_contained_ambiguous_in`), so every reader -- status,
    explain with or without a repo root, the board, seat next -- sees
    the same durable row without its own git proof.
    """

    rows = reader.execute(
        "SELECT apply_id, reason, updated_at FROM activation_applies "
        "WHERE apply_id LIKE 'activate:%' AND state = 'ambiguous' "
        "ORDER BY updated_at, apply_id"
    ).fetchall()
    if not rows:
        return []
    active = reader.execute(
        "SELECT git_sha FROM runtime_activations WHERE state = 'active'"
    ).fetchone()
    active_sha = None if active is None else str(active["git_sha"])
    pending = pending_notice_ids(reader)
    result: list[dict[str, object]] = []
    for row in rows:
        merge_sha = str(row["apply_id"]).removeprefix("activate:")
        if merge_sha == active_sha:
            continue
        result.append(
            {
                "merge_sha": merge_sha,
                "reason": None if row["reason"] is None else str(row["reason"]),
                "updated_at": str(row["updated_at"]),
                "decision_id": pending.get(merge_sha),
                "clearing_command": reattempt_command(merge_sha),
                "runbook": RUNBOOK,
            }
        )
    return result
