"""INFRA-401: interim administrative delivery of one registered candidate wake.

A Reviewer wake is normally moved ``claimed -> delivered`` by the daemon's
delivery adapter, which proves that the rendered input was admitted into
the Codex Reviewer task (``CodexMerger.record_wake_delivery_success``).
While the Codex App Server refuses every turn start (no usage), that
transition can never happen: the row oscillates ``pending``/``claimed``
with ``wake_admission.retry_pending`` journal entries, and an interim
Claude Reviewer -- an independent Claude Code session that settles a
``delivered`` wake through ``submit-review --thread --generation`` --
has nothing it is allowed to settle. On 2026-09-20 five such wakes were
repaired by hand (backup plus a guarded ``UPDATE``).

:class:`AdministrativeWakeDeliveries` is the one supported, audited
replacement for that hand edit, on both reviewer routes (a Codex channel
and an INFRA-393 seat channel). It NEVER sends anything, never
starts a turn and never fabricates a Codex admission proof: the row's
``admission_kind``/``admission_proof_json``/``admitted_at`` are left
``NULL`` exactly like the hand repairs (every reader of those columns --
``completed_turn_stall``, ``pending_wake_admission``,
``legacy_wake_requeue`` -- already treats ``NULL`` as "no Codex proof",
and ``completed_turn_stall`` requires the literal kind ``turn_item``, so
a new administrative kind would only add a value no reader understands).

Review contract (docs/review-contract.md), one operation:

* **Entry point.** ``cli.main`` -> ``wake-deliver-administrative`` ->
  :meth:`AdministrativeWakeDeliveries.deliver`;
  ``--restore-channel-only`` -> :meth:`~AdministrativeWakeDeliveries.
  restore_channel` (``uncertain -> ready`` for the same thread and
  generation, one ``reviewer_channel.administratively_restored`` event,
  ``ready`` is a no-op, anything else refuses ``CHANNEL_NOT_READY``);
  ``--list-pending`` -> :meth:`~AdministrativeWakeDeliveries.list_pending`
  (a pure read); ``--requeue-stalled`` ->
  :meth:`~AdministrativeWakeDeliveries.requeue_stalled` (``stalled ->
  pending`` for one exact wake, so the daemon's next pass publishes the
  candidate it could never select while it was ``stalled``).
* **State change.** ONE ``BEGIN IMMEDIATE`` transaction: the exact
  ``(project_key, event_id, candidate_sha)`` row is compared-and-set from
  ``pending``/``claimed``/``stalled`` to ``delivered``, bound to the CURRENT
  channel's ``(thread_id, generation)`` -- an ``uncertain`` channel is
  first restored to ``ready`` (same binding, journaled) in this same
  transaction, the operator's reason being the authority; a still
  ``published`` seat packet under the cleared receipt is superseded; its
  delivery claim
  (``claim_token``/``claim_expires_at``) and any dispatch receipt are
  cleared, so a late daemon success for the old claim loses its own
  compare-and-set (``state = 'claimed' AND claim_token = ?``) and writes
  nothing to the wake row; ``reviewer_channels.last_delivered_*`` is stamped and the
  heartbeat recomputed, exactly as the ordinary success does; one
  ``wake_admission.administrative_delivered`` event records the operator,
  the reason, the prior state, the attempt count, the precondition that
  authorized the delivery and the cleared receipt. Lapsed claims of OTHER
  wakes are invalidated first in the same transaction
  (``_requeue_expired_claims``), the rule every releaser follows. After
  the commit a receipt file is written under
  ``<state_dir>/receipts/administrative-wake-delivery/<delivery_id>.json``.
* **Identity checks.** Configured project; exact event id; full candidate
  sha equal to the row's; the immutable manifest still matches the row
  by CONTENT (its digest and the event/candidate it names, never a stat
  identity that a reboot renumbers);
  the publication-journal row for the candidate's EXACT identity
  (project, repository, head ref, head sha, base ref -- the journal's own
  unique key) names the pull request a verdict would merge; the channel is
  ``ready`` or ``uncertain``; no OTHER wake holds the reviewer (including
  a seat-dispatched pending one); no system
  hold, project pause, decommission, graph block, ambiguous predecessor
  or live channel-recovery claim (the same fences the ordinary claim
  honors); and the authorizing precondition -- the project's merger role
  runtime is not ``codex``, or a delivery failure is journaled for this
  exact event.
* **Replay.** The identical input for a wake this command delivered is a
  no-op returning the recorded result (read back from the journal event)
  and writing no rows; it rewrites the receipt file when a crash lost it.
  A wake ``delivered`` by the ordinary path is refused.
* **Refusal.** :class:`AdministrativeDeliveryRefused` with a typed
  ``reason_code`` and ZERO writes (the transaction rolls back).
"""

from __future__ import annotations

import getpass
import json
import os
import re
import sqlite3
import unicodedata
import uuid
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hermes_orchestrator.codex_merger import (
    CHANNEL_RECOVERY_ATTEMPT_LOCK_TTL,
    MERGE_WINDOW_WAITING_EVENT,
    CodexMerger,
    _ambiguous_predecessor,
    _durable_project_pause,
    _requeue_expired_claims,
    _reviewer_is_held,
    _seat_dispatch_holder,
    live_channel_recovery_claim_in,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.manifests import ManifestError, read_manifest_snapshot
from hermes_orchestrator.project_decommission import project_is_decommissioned
from hermes_orchestrator.reviewer_channel_store import SeatReviewerChannels
from hermes_orchestrator.seat_packet_wakes import unfetched_packets
from hermes_orchestrator.system_winddown import system_hold

ADMINISTRATIVE_DELIVERY_EVENT = "wake_admission.administrative_delivered"

#: Journaled when this command moves an ``uncertain`` reviewer channel back
#: to ``ready`` (same thread and generation), with a delivery or alone.
CHANNEL_RESTORED_EVENT = "reviewer_channel.administratively_restored"

#: Journaled when this command returns one ``stalled`` wake to ``pending``
#: (``--requeue-stalled``) so the ordinary daemon pass publishes it.
ADMINISTRATIVE_REQUEUE_EVENT = "wake_admission.administratively_requeued"

#: Publication-journal states with which a candidate is reviewable AND
#: mergeable: its pull request exists, or it rides the live aggregate.
_PUBLICATION_DONE = ("published", "awaiting_integration_binding")

#: The journal actor of every administrative delivery event; the human or
#: seat that ran the command is named in the payload's ``operator``.
ADMINISTRATIVE_DELIVERY_ACTOR = "administrative_wake_delivery"

RECEIPT_DIRECTORY = ("receipts", "administrative-wake-delivery")

#: The runtime whose Reviewer delivery this command stands in for. A
#: project whose merger role resolves to it needs a journaled delivery
#: failure for the exact event before an administrative delivery.
CODEX_RUNTIME = "codex"

PRECONDITION_RUNTIME_NOT_CODEX = "merger_runtime_not_codex"
PRECONDITION_RECORDED_FAILURE = "recorded_delivery_failure"

MAX_REASON_LENGTH = 500
MAX_OPERATOR_LENGTH = 100

_DELIVERY_ID = re.compile(r"^[0-9a-f]{32}$")

_FULL_SHA = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")

#: ``stalled`` is deliverable too: a wake whose Codex turn ended without a
#: verdict is exactly the stuck state this command exists to clear.
_DELIVERABLE_STATES = ("pending", "claimed", "stalled")

#: The journaled evidence, on the wake's OWN aggregate, that the ordinary
#: delivery did not produce a reviewable wake.
_FAILURE_EVENTS = (
    "wake_admission.retry_pending",
    "merger.turn_stalled",
    "merger.turn_start_failed",
)

#: Every dispatch-receipt and admission column. The administrative
#: delivery leaves ALL of them ``NULL``: the receipt named an input the
#: dead Reviewer never provably admitted, and there is no Codex proof.
_RECEIPT_FIELDS = (
    "dispatch_key",
    "dispatch_thread_id",
    "dispatch_generation",
    "dispatched_at",
    "input_digest",
)
_ADMISSION_FIELDS = ("admission_kind", "admission_proof_json", "admitted_at")


def _publication_row(
    reader: Any,
    project_key: str,
    *,
    repository: str,
    head_ref: str,
    head_sha: str,
    base_ref: str,
) -> sqlite3.Row | None:
    """The publication-journal row for this candidate's EXACT identity, or
    ``None`` when none was ever journaled for it.

    INFRA-381 P5: ``(project_key, repository, head_ref, head_sha,
    base_ref)`` IS the journal's unique key, so this reads at most one row
    and never a stale candidate's: an older head of the same branch is a
    different row and says nothing about this wake. ``reader`` is a
    ``Database`` or the caller's open connection.
    """

    return reader.execute(
        "SELECT state, pr_number, custody_pr_number, reason "
        "FROM candidate_pull_requests WHERE project_key = ? AND "
        "repository = ? AND head_ref = ? AND head_sha = ? AND base_ref = ?",
        (project_key, repository, head_ref, head_sha, base_ref),
    ).fetchone()


def _published_pull_request(publication: sqlite3.Row | None) -> int | None:
    """The number of the pull request an ``approved`` verdict on this
    candidate would merge, or ``None`` when there is none yet.

    ``published`` names its own ``pr_number``; a candidate that rides the
    live aggregate (``awaiting_integration_binding``) names the
    aggregate's ``custody_pr_number`` and keeps ``pr_number`` NULL. Every
    other state -- and a MISSING row -- has no pull request at all.
    """

    if publication is None or str(publication["state"]) not in _PUBLICATION_DONE:
        return None
    number = publication["pr_number"]
    if number is None:
        number = publication["custody_pr_number"]
    return None if number is None else int(number)


def _withdrawable(row: sqlite3.Row) -> bool:
    """Whether ``candidate-withdraw`` would actually take this wake.

    The EXACT precondition of ``CandidateWithdrawal``'s own CAS
    (``candidate_withdrawal.py``: ``state = 'pending' AND attempts = 0 AND
    thread_id IS NULL AND generation IS NULL AND claim_token IS NULL``,
    reason codes ``wake_not_pending`` / ``wake_attempted`` /
    ``wake_bound``). ``--list-pending`` prints the command only when this
    holds: a freshly ``claimed`` wake has ``attempts = 0`` and a live
    claim token, and a ``stalled`` one keeps its ``thread_id`` and
    ``generation`` (``merger_turns`` leaves them deliberately), so
    printing it for either would name a command that refuses.
    """

    return (
        str(row["state"]) == "pending"
        and int(row["attempts"]) == 0
        and row["thread_id"] is None
        and row["generation"] is None
        and row["claim_token"] is None
    )


def publication_pending_clearing(
    *, project_key: str, event_id: str, candidate_sha: str, state: str
) -> str:
    """What actually clears "this exact head has no published pull
    request", for a wake currently in ``state``. ONE function, so the
    refusal detail and ``--list-pending`` can never disagree.

    A publication row is written only by the daemon's own delivery
    preflight (``reviewer_delivery_preflight``), reached from
    ``CodexMerger.claim_for_delivery``, and BOTH selectors that get there
    -- ``next_releasable_candidate`` and ``releasable_exact_candidate`` --
    take ``state = 'pending'`` rows ONLY. So the wait clears by itself for
    a ``pending`` wake and for a ``claimed`` one (a lapsed claim goes back
    to ``pending``, ``_requeue_expired_claims``), under EITHER routing:
    both stacks' delivery adapters expose the publication-only step
    (``reviewer_delivery_preflight.PublishesPending``) and
    ``MergerTurnService.publication_still_waits`` walks the queue with it
    -- from ``SeatReviewDriver._publication_first`` on a seat-driven
    project (paced by ``retry_interval``, Reviewer seat bound or not) and
    from ``MergerSession._admission_catchup`` on a Codex-routed one
    (before the App Server is opened). The manual retry it names is a
    resubmit of the identical head: ``PullPublicationJournal`` keys its
    row on repository/head_ref/head_sha, so that is an idempotent
    publication re-attempt, not a new candidate.

    A ``stalled`` wake is never selected, and nothing returns it to
    ``pending`` by itself, so for it the wait is a DEAD END until
    something requeues it. The one step named here is this same command's
    ``--requeue-stalled`` form: one local guarded transaction, no Codex,
    no App Server and no desktop owner -- unlike the operator ``retry``
    intent (``MergerTurnService.retry_stalled_wake``), which refuses
    ``blocked: <missing owner adapter>`` before its own CAS when no owner
    endpoint answers, and hands the requeued wake straight back to the
    delivery that cannot start a turn.
    """

    if state != "stalled":
        return (
            "nothing to run: the daemon publishes this candidate by itself "
            "once the one open pull-request slot frees -- a seat-driven "
            "project on its seat tick (paced, Reviewer seat bound or not), a "
            "Codex-routed one on the merger session's admission catch-up "
            "(before the App Server is opened); publication reads GitHub, "
            "never the reviewer runtime, and a live claim lapses back to "
            "pending by itself. To retry now, rerun `hermes-orchestrator "
            f"candidate submit <ISSUE>` for {candidate_sha[:12]} from its "
            "issue worktree (resubmitting the identical head is idempotent). "
            "Rerun the delivery afterwards "
            "(--list-pending shows publication_state)"
        )
    return (
        "a stalled wake is NEVER selected by the daemon (both selectors "
        "take pending rows only), so this wait does not clear by itself: "
        "return it to pending with `wake-deliver-administrative --project "
        f"{project_key} --event {event_id} --candidate {candidate_sha} "
        '--requeue-stalled --reason "<why>"` -- one local transaction, no '
        "Codex, App Server or desktop owner needed. The next delivery tick "
        "then publishes the candidate; rerun the delivery afterwards"
    )


class AdministrativeDeliveryRefused(RuntimeError):
    """One predicate failed; nothing was written. Reason codes:
    ``UNKNOWN_PROJECT``, ``REASON_REQUIRED``, ``REASON_INVALID`` (too
    long, or control characters), ``CANDIDATE_NOT_FULL_SHA``,
    ``WAKE_NOT_FOUND``, ``CANDIDATE_MISMATCH``, ``ALREADY_DELIVERED`` (the
    ordinary path, or a different administrative delivery, already
    delivered this wake), ``NOT_DELIVERABLE:<state>`` (``admitted``,
    ``completed``, ``publication_refused`` and every other state than
    ``pending``/``claimed``/``stalled``), ``PUBLICATION_REFUSED`` (the
    publication journal durably refused this candidate),
    ``PUBLICATION_PENDING`` (this exact head has no published pull
    request yet -- a row waiting for its slot, or no publication row at
    all; a wait for a ``pending``/``claimed`` wake, and for a ``stalled``
    one the detail names the ``--requeue-stalled`` step that makes the
    daemon publish it),
    ``NOT_STALLED:<state>`` (``--requeue-stalled`` on a wake that is not
    ``stalled``; ``pending`` is the idempotent no-op, never a refusal),
    ``MANIFEST_INVALID`` (the manifest file is unreadable, mutable or
    outside the state root), ``MANIFEST_MISMATCH`` (its CONTENT changed:
    the recorded digest, event or candidate no longer matches -- never a
    stat/device drift, which is advisory), ``PROJECT_DECOMMISSIONED``,
    ``SYSTEM_HELD``, ``PROJECT_PAUSED``, ``GRAPH_BLOCKED``,
    ``CHANNEL_NOT_READY`` (a wait: a replacement is in flight or no
    channel exists; ``uncertain`` is restored, never refused),
    ``REVIEWER_HELD`` (another wake is delivered, admitted, under a live
    claim or seat-dispatched; ``detail`` names it),
    ``PREDECESSOR_AMBIGUOUS``, ``RECOVERY_CLAIM_LIVE``,
    ``NO_RECORDED_FAILURE`` (codex merger runtime and no journaled
    delivery failure for this exact event) and ``CAS_DRIFT``. Every code
    has a supported clearing command or a bounded wait, listed in
    docs/operations/administrative-wake-delivery.md; none needs a live
    Codex or a hand edit."""

    def __init__(self, reason_code: str, detail: str) -> None:
        super().__init__(f"{reason_code}: {detail}")
        self.reason_code = reason_code
        self.detail = detail


@dataclass(frozen=True, slots=True)
class AdministrativeDeliveryOutcome:
    """``kind`` is ``"delivered"`` (this call moved the row) or
    ``"already_delivered"`` (an identical earlier call did; no row was
    written). ``binding_current`` says whether the recorded
    ``(thread_id, generation)`` is still the project's ready reviewer
    channel NOW (a replay after a channel replacement reports ``False``:
    the wake reopens to ``pending`` at its next registration and is
    delivered again against the new binding). Every other field is the
    recorded delivery, identical on the first call and on every replay."""

    kind: str
    delivery_id: str
    project_key: str
    event_id: str
    issue_id: str
    candidate_sha: str
    thread_id: str
    generation: int
    prior_state: str
    attempts: int
    precondition: str
    delivered_at: str
    reason: str
    operator: str
    os_user: str | None
    binding_current: bool
    receipt_path: str


@dataclass(frozen=True, slots=True)
class ChannelRestoreOutcome:
    """``kind`` is ``"restored"`` (this call moved ``uncertain`` to
    ``ready``) or ``"already_ready"`` (nothing was written)."""

    kind: str
    project_key: str
    thread_id: str
    generation: int
    prior_state: str
    reason: str
    operator: str


@dataclass(frozen=True, slots=True)
class StalledRequeueOutcome:
    """``kind`` is ``"requeued"`` (this call moved ``stalled -> pending``)
    or ``"already_pending"`` (the row is already where the daemon can see
    it; nothing was written). Idempotent by construction: rerunning the
    identical command is the second shape, never a refusal."""

    kind: str
    project_key: str
    event_id: str
    issue_id: str
    candidate_sha: str
    prior_state: str
    reason: str
    operator: str
    os_user: str | None
    requeued_at: str


class AdministrativeReceiptFailed(RuntimeError):
    """The delivery IS committed (``outcome`` is the recorded result) but
    the receipt file could not be written. Nothing is lost: the receipt is
    a pure function of the committed journal event, and rerunning the
    identical command rewrites it."""

    def __init__(self, outcome: AdministrativeDeliveryOutcome, error: OSError) -> None:
        super().__init__(f"receipt not written: {error}")
        self.outcome = outcome
        self.error = error


def _recorded_delivery_of(
    reader: Any, project_key: str, event_id: str, row: Mapping[str, Any] | sqlite3.Row
) -> dict[str, Any] | None:
    """The journal record of THIS command's delivery of the wake, when the
    row still is that delivery: the newest administrative event names the
    row's candidate and the row's own binding, and the row carries no
    dispatch receipt and no admission proof (an ordinary redelivery always
    writes a receipt before it sends). Anything else is another path's
    delivery and is never adopted."""

    if str(row["state"]) not in ("delivered", "admitted", "completed"):
        return None
    if any(row[column] is not None for column in _RECEIPT_FIELDS):
        return None
    if any(row[column] is not None for column in _ADMISSION_FIELDS):
        return None
    event = reader.execute(
        "SELECT payload_json FROM events "
        "WHERE aggregate_type = 'wake_delivery' AND aggregate_id = ? "
        "AND event_type = ? ORDER BY sequence DESC LIMIT 1",
        (f"wake:{project_key}:{event_id}", ADMINISTRATIVE_DELIVERY_EVENT),
    ).fetchone()
    if event is None:
        return None
    try:
        payload = json.loads(event["payload_json"])
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    if (
        payload.get("candidate_sha") != row["candidate_sha"]
        or payload.get("thread_id") != row["thread_id"]
        or payload.get("generation") != row["generation"]
    ):
        return None
    # The delivery id names the receipt file: only this command's own
    # 32-hex id is ever turned into a path.
    if not _DELIVERY_ID.match(str(payload.get("delivery_id"))):
        return None
    return payload


def administratively_delivered(
    reader: Any, project_key: str, event_id: str
) -> dict[str, Any] | None:
    """The recorded administrative delivery of this wake, or ``None``.

    The ONE public predicate for "this wake is currently an administrative
    delivery": the same rule the command's own replay uses
    (:func:`_recorded_delivery_of`). ``reader`` is a ``Database`` or an
    open connection. ``MergerTurnService.handle_turn`` consults it so a
    turn ending on the bound Codex thread never stalls such a wake: an
    administrative delivery has no Codex turn of its own, so no turn end
    can be "its" turn ending without a verdict."""

    row = reader.execute(
        "SELECT state, candidate_sha, thread_id, generation, "
        + ", ".join(_RECEIPT_FIELDS + _ADMISSION_FIELDS)
        + " FROM wake_deliveries WHERE project_key = ? AND event_id = ?",
        (project_key, event_id),
    ).fetchone()
    if row is None:
        return None
    return _recorded_delivery_of(reader, project_key, event_id, row)


def _has_control_character(text: str) -> bool:
    return any(unicodedata.category(character) == "Cc" for character in text)


def _os_user() -> str:
    """The OS account running the command, recorded beside the free-text
    ``--operator`` so the audit does not rest on a spoofable flag."""

    try:
        return getpass.getuser()
    except Exception:
        return f"uid:{os.getuid()}"


def claim_fence_in(
    connection: sqlite3.Connection,
    project_key: str,
    *,
    event_id: str,
    thread_id: str,
    generation: int,
    stamp: str,
    moment: datetime,
) -> tuple[str, str] | None:
    """The ONE place this command decides whether the reviewer is free for
    ``event_id``: ``(reason_code, detail)`` when it is not, else ``None``.
    Same order as ``CodexMerger.register_wake``: requeue lapsed claims ->
    reviewer held (a delivered, admitted or live-claimed wake, or -- on a
    seat-routed project -- the ONE pending wake whose seat packet is out,
    ``_seat_dispatch_holder``) -> ambiguous predecessor -> live
    channel-recovery claim. A wake is never held by itself.

    The requeue is a WRITE on the caller's transaction: it commits with a
    delivery and rolls back with any refusal (the rule every releaser
    follows -- a lapsed claim is invalidated, never merely ignored, so an
    abandoned claimant can never complete afterwards).
    """

    _requeue_expired_claims(connection, project_key, stamp=stamp)
    if _reviewer_is_held(
        connection, project_key, except_event_id=event_id, stamp=stamp
    ):
        holder = connection.execute(
            "SELECT event_id, state FROM wake_deliveries "
            "WHERE project_key = ? AND event_id != ? "
            "AND state IN ('delivered', 'admitted', 'claimed') "
            "ORDER BY created_at ASC, rowid ASC LIMIT 1",
            (project_key, event_id),
        ).fetchone()
        named = (
            "another wake"
            if holder is None
            else f"wake {holder['event_id']!r} ({holder['state']})"
        )
        return (
            "REVIEWER_HELD",
            f"{named} holds the reviewer; one candidate is reviewed at a "
            "time. Settle it with submit-review, or wait for a live "
            "delivery claim to lapse, then rerun",
        )
    seat_holder = _seat_dispatch_holder(connection, project_key)
    if seat_holder is not None and seat_holder != event_id:
        return (
            "REVIEWER_HELD",
            f"wake {seat_holder!r} (pending, its seat packet is out) holds "
            "the reviewer seat; one candidate is reviewed at a time. Deliver "
            "THAT wake with this command (or let the seat fetch its packet "
            "and the daemon admit it), settle it with submit-review, then "
            "rerun",
        )
    predecessor = _ambiguous_predecessor(
        connection, project_key, except_event_id=event_id
    )
    if predecessor is not None:
        return (
            "PREDECESSOR_AMBIGUOUS",
            f"the next pending wake {predecessor!r} may hold a live "
            "Reviewer input; deliver THAT wake with this command first "
            "(it clears the retained input receipt), then this one",
        )
    if (
        live_channel_recovery_claim_in(
            connection,
            project_key,
            thread_id=thread_id,
            generation=generation,
            now=moment,
        )
        is not None
    ):
        return (
            "RECOVERY_CLAIM_LIVE",
            "a channel recovery is in flight for this exact reviewer "
            "binding; it resolves or lapses within "
            f"{int(CHANNEL_RECOVERY_ATTEMPT_LOCK_TTL.total_seconds())} "
            "seconds -- rerun then",
        )
    return None


def _write_receipt(path: Path, document: Mapping[str, object]) -> None:
    """Write-then-rename, fsynced (file, then directory), so a crash
    leaves the old content, the new content, or no file -- never a
    truncated receipt. The file is ``0600`` in a ``0700`` directory."""

    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    temporary = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with open(descriptor, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(document, sort_keys=True, indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


class AdministrativeWakeDeliveries:
    """The administrative ``pending | claimed | stalled -> delivered``
    transition."""

    def __init__(
        self,
        database: Database,
        events: EventStore,
        *,
        projects: Mapping[str, Any],
        merger_runtime: Callable[[str], str],
        manifest_root: Path,
        receipt_root: Path,
        now: Callable[[], datetime] | None = None,
        write_receipt: Callable[[Path, Mapping[str, object]], None] | None = None,
    ) -> None:
        self._database = database
        self._events = events
        self._projects = projects
        self._merger_runtime = merger_runtime
        self._manifest_root = manifest_root
        self._receipt_root = receipt_root
        self._now = now or (lambda: datetime.now(UTC))
        self._write_receipt = write_receipt or _write_receipt

    # -- public ---------------------------------------------------------

    def deliver(
        self,
        *,
        project_key: str,
        event_id: str,
        candidate_sha: str,
        reason: str,
        operator: str = "operator",
    ) -> AdministrativeDeliveryOutcome:
        reason, operator = self._audited(project_key, reason, operator)
        if not _FULL_SHA.match(candidate_sha):
            raise AdministrativeDeliveryRefused(
                "CANDIDATE_NOT_FULL_SHA",
                "the candidate must be the full lowercase commit sha",
            )
        manifest_digest = self._prove_manifest(project_key, event_id, candidate_sha)
        runtime = self._resolved_runtime(project_key)
        moment = self._now()
        stamp = moment.isoformat()
        with self._database.transaction() as connection:
            recorded = self._deliver_in(
                connection,
                project_key=project_key,
                event_id=event_id,
                candidate_sha=candidate_sha,
                manifest_digest=manifest_digest,
                reason=reason,
                operator=operator,
                runtime=runtime,
                moment=moment,
                stamp=stamp,
            )
        kind, payload = recorded
        outcome = self._outcome(kind, payload)
        try:
            self._ensure_receipt(outcome)
        except OSError as error:
            raise AdministrativeReceiptFailed(outcome, error) from error
        return outcome

    def restore_channel(
        self, *, project_key: str, reason: str, operator: str = "operator"
    ) -> ChannelRestoreOutcome:
        """The restore-only form: clear an ``uncertain`` reviewer channel
        when no wake needs delivering. ``ready`` is a no-op (idempotent);
        any other state refuses ``CHANNEL_NOT_READY`` with zero writes."""

        reason, operator = self._audited(project_key, reason, operator)
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            thread_id, generation, prior_state = self._ready_channel_in(
                connection,
                project_key,
                reason=reason,
                operator=operator,
                stamp=stamp,
                event_id=None,
            )
        return ChannelRestoreOutcome(
            kind="restored" if prior_state != "ready" else "already_ready",
            project_key=project_key,
            thread_id=thread_id,
            generation=generation,
            prior_state=prior_state,
            reason=reason,
            operator=operator,
        )

    def requeue_stalled(
        self,
        *,
        project_key: str,
        event_id: str,
        candidate_sha: str,
        reason: str,
        operator: str = "operator",
    ) -> StalledRequeueOutcome:
        """Return ONE exact ``stalled`` wake to ``pending`` so the daemon
        can select it again -- the supported clearing step for a stalled
        wake whose head has no published pull request
        (:func:`publication_pending_clearing`).

        The same CAS ``MergerTurnService._requeue_stalled_wake`` performs
        (``state = 'pending'``, ``claim_token``/``claim_expires_at``
        cleared, the prior ``thread_id``/``generation`` left for the next
        successful delivery to overwrite), in one ``BEGIN IMMEDIATE``
        transaction with one journal event. The difference is what it
        needs: nothing but this database. ``retry_stalled_wake`` refuses
        before its own CAS when no owner endpoint answers, and then hands
        the wake to the delivery adapter that cannot start a turn -- so
        with Codex dead it is not a clearing step at all.

        This never delivers and never binds: the requeued row is picked up
        by the ordinary ``register_wake -> claim_for_delivery`` path,
        which publishes the candidate (GitHub, no Codex) before it renders
        anything. A row that is already ``pending`` is the idempotent
        no-op; any other state refuses ``NOT_STALLED:<state>`` with zero
        writes.
        """

        reason, operator = self._audited(project_key, reason, operator)
        if not _FULL_SHA.match(candidate_sha):
            raise AdministrativeDeliveryRefused(
                "CANDIDATE_NOT_FULL_SHA",
                "the candidate must be the full lowercase commit sha",
            )
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            row = connection.execute(
                "SELECT state, issue_id, candidate_sha FROM wake_deliveries "
                "WHERE project_key = ? AND event_id = ?",
                (project_key, event_id),
            ).fetchone()
            if row is None:
                raise AdministrativeDeliveryRefused(
                    "WAKE_NOT_FOUND",
                    f"no wake {event_id!r} is registered for project "
                    f"{project_key!r}",
                )
            if str(row["candidate_sha"]) != candidate_sha:
                raise AdministrativeDeliveryRefused(
                    "CANDIDATE_MISMATCH",
                    "the wake is registered for a different candidate sha",
                )
            prior_state = str(row["state"])
            issue_id = str(row["issue_id"])
            if prior_state == "pending":
                return StalledRequeueOutcome(
                    kind="already_pending",
                    project_key=project_key,
                    event_id=event_id,
                    issue_id=issue_id,
                    candidate_sha=candidate_sha,
                    prior_state=prior_state,
                    reason=reason,
                    operator=operator,
                    os_user=_os_user(),
                    requeued_at=stamp,
                )
            if prior_state != "stalled":
                raise AdministrativeDeliveryRefused(
                    f"NOT_STALLED:{prior_state}",
                    f"only a stalled wake is requeued; this one is "
                    f"{prior_state}. A claimed wake returns to pending when "
                    "its claim lapses; a delivered or admitted one is "
                    "settled with submit-review; every other state is "
                    "already settled (--list-pending shows which)",
                )
            updated = connection.execute(
                "UPDATE wake_deliveries SET state = 'pending', "
                "claim_token = NULL, claim_expires_at = NULL, updated_at = ? "
                "WHERE project_key = ? AND event_id = ? AND candidate_sha = ? "
                "AND state = 'stalled'",
                (stamp, project_key, event_id, candidate_sha),
            )
            if updated.rowcount != 1:
                raise AdministrativeDeliveryRefused(
                    "CAS_DRIFT", "the wake changed inside the requeue transaction"
                )
            self._events.append(
                connection,
                EventInput(
                    event_type=ADMINISTRATIVE_REQUEUE_EVENT,
                    aggregate_type="wake_delivery",
                    aggregate_id=f"wake:{project_key}:{event_id}",
                    correlation_id=event_id,
                    actor=ADMINISTRATIVE_DELIVERY_ACTOR,
                    payload={
                        "project_key": project_key,
                        "event_id": event_id,
                        "issue_id": issue_id,
                        "candidate_sha": candidate_sha,
                        "prior_state": prior_state,
                        "operator": operator,
                        "os_user": _os_user(),
                        "reason": reason,
                        "requeued_at": stamp,
                    },
                ),
            )
        return StalledRequeueOutcome(
            kind="requeued",
            project_key=project_key,
            event_id=event_id,
            issue_id=issue_id,
            candidate_sha=candidate_sha,
            prior_state=prior_state,
            reason=reason,
            operator=operator,
            os_user=_os_user(),
            requeued_at=stamp,
        )

    def list_pending(self, *, project_key: str) -> dict[str, Any]:
        """A pure read: every ``pending``/``claimed``/``stalled`` wake of
        the project, oldest first, with the evidence that says whether it
        is STALE (it cannot be delivered as it stands) and the supported
        command that clears it; plus, under ``holding``, every wake that is
        not undelivered yet still owns work (``delivered``/``admitted``/
        ``deferred``: it holds the Reviewer or its open pull request holds
        the one pull-request slot) with what it waits for. Writes nothing,
        never refuses a state."""

        if project_key not in self._projects:
            raise AdministrativeDeliveryRefused(
                "UNKNOWN_PROJECT", f"project {project_key!r} is not configured"
            )
        moment = self._now()
        channel = self._database.execute(
            "SELECT state FROM reviewer_channels WHERE project_key = ?",
            (project_key,),
        ).fetchone()
        rows = self._database.execute(
            "SELECT rowid AS wake_rowid, event_id, issue_id, candidate_sha, "
            "branch, state, attempts, created_at, thread_id, generation, "
            "claim_token FROM wake_deliveries "
            "WHERE project_key = ? AND state IN ('pending', 'claimed', 'stalled') "
            "ORDER BY created_at ASC, rowid ASC",
            (project_key,),
        ).fetchall()
        holding = self._database.execute(
            "SELECT event_id, issue_id, candidate_sha, branch, state, "
            "created_at FROM wake_deliveries WHERE project_key = ? "
            "AND state IN ('delivered', 'admitted', 'deferred') "
            "ORDER BY created_at ASC, rowid ASC",
            (project_key,),
        ).fetchall()
        return {
            "project_key": project_key,
            "channel_state": None if channel is None else str(channel["state"]),
            "wakes": [self._pending_wake(project_key, row, moment) for row in rows],
            # INFRA-419: every dispatched-but-unfetched seat packet, and
            # whether its seat was told. "Not woken" never blocks the
            # pull; the row carries the command that clears it.
            # INFRA-420's ``holding`` key is the SIBLING entry below --
            # both are additions to THIS dict (``list_pending``'s return
            # value), never to ``_holding_wake``'s: keep both here.
            "seat_packets": unfetched_packets(
                self._database, project_key, now=moment
            ),
            "holding": [self._holding_wake(project_key, row) for row in holding],
        }

    def _holding_wake(self, project_key: str, row: sqlite3.Row) -> dict[str, Any]:
        """One wake that is NOT undelivered yet still owns work: it holds
        the Reviewer, or its open pull request holds the project's one
        pull-request slot. ``waiting`` names what it waits for and
        ``clearing`` the action that moves it -- "none" when the daemon
        does it."""

        event_id, state = str(row["event_id"]), str(row["state"])
        candidate_sha = str(row["candidate_sha"])
        repository, base_ref = self._publication_identity(project_key)
        pull_request = _published_pull_request(
            _publication_row(
                self._database,
                project_key,
                repository=repository,
                head_ref=str(row["branch"]),
                head_sha=candidate_sha,
                base_ref=base_ref,
            )
        )
        verdict = self._database.execute(
            "SELECT state FROM submitted_verdicts WHERE event_id = ? "
            "AND project_key = ?",
            (event_id, project_key),
        ).fetchone()
        if state == "deferred":
            waiting = "deferred_needs_resubmission"
            clearing = (
                f"`candidate submit` the SAME sha {candidate_sha} again from "
                f"the {row['issue_id']} lane: the fresh event is adopted onto "
                "this wake and it is reviewed again. Nothing re-drives a "
                "deferred wake by itself. A pushed descendant works too: "
                "`candidate submit` retires this wake and queues the new head"
            )
        elif verdict is None or str(verdict["state"]) != "submitted":
            waiting = "awaiting_verdict"
            clearing = "none: the Reviewer holds this candidate"
        elif (
            self._database.execute(
                "SELECT 1 FROM events WHERE event_type = ? AND aggregate_id = ? "
                "LIMIT 1",
                (MERGE_WINDOW_WAITING_EVENT, f"wake:{project_key}:{event_id}"),
            ).fetchone()
            is not None
        ):
            unresolved = self._database.execute(
                "SELECT COUNT(*) FROM ci_merge_ledger WHERE project_key = ? "
                "AND state = 'unresolved'",
                (project_key,),
            ).fetchone()[0]
            waiting = "merge_window_full"
            clearing = (
                "none: approved; the daemon merges it once a prior merged "
                f"candidate resolves ({unresolved} unresolved now). To do it "
                f"by hand: `ci-settle --project {project_key}`, then "
                f"`merger-turn --project {project_key}`. Do not resubmit "
                "this sha. If the count never drops, that `ci-settle` prints "
                "observation_errors (why a prior pipeline cannot be read) "
                "and failed= (a red one: it leaves the window and goes to "
                "the Reviewer's `ci-repair-*` custody). A prior merge whose "
                "CI can never be read stays 'unresolved' forever and is "
                "cleared only by the custody protocol: `ci-repair-begin "
                f"--project {project_key} --unresolved-merge-sha <that merge "
                "sha> --pr <reviewed corrective PR> ...`, then "
                f"`ci-repair-merged --project {project_key}` once it lands, "
                "which corrects that ledger row and frees the window. A "
                "pushed descendant may be submitted: it retires this "
                "approval and is reviewed"
            )
        else:
            waiting = "settlement_retry"
            clearing = (
                "none: the verdict is submitted and its settlement is "
                f"retried; `merger-turn --project {project_key}` retries it "
                "now and prints why it waits"
            )
        return {
            "event_id": event_id,
            "issue_id": str(row["issue_id"]),
            "candidate_sha": candidate_sha,
            "state": state,
            "created_at": str(row["created_at"]),
            "publication_pr_number": pull_request,
            "waiting": waiting,
            "clearing": clearing,
        }

    def _pending_wake(
        self, project_key: str, row: sqlite3.Row, moment: datetime
    ) -> dict[str, Any]:
        event_id, issue_id = str(row["event_id"]), str(row["issue_id"])
        candidate_sha, attempts = str(row["candidate_sha"]), int(row["attempts"])
        newer = self._database.execute(
            "SELECT event_id FROM wake_deliveries WHERE project_key = ? "
            "AND issue_id = ? AND event_id != ? "
            "AND state NOT IN ('rejected', 'publication_refused') "
            "AND (created_at > ? OR (created_at = ? AND rowid > ?)) "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (
                project_key,
                issue_id,
                event_id,
                row["created_at"],
                row["created_at"],
                row["wake_rowid"],
            ),
        ).fetchone()
        lease = self._database.execute(
            "SELECT lease_id, submitted_candidate_sha FROM worktree_leases "
            "WHERE project_key = ? AND issue_id = ? "
            "AND state IN ('active', 'checkpointed') "
            "ORDER BY acquired_at DESC, rowid DESC LIMIT 1",
            (project_key, issue_id),
        ).fetchone()
        repository, base_ref = self._publication_identity(project_key)
        publication = _publication_row(
            self._database,
            project_key,
            repository=repository,
            head_ref=str(row["branch"]),
            head_sha=candidate_sha,
            base_ref=base_ref,
        )
        lease_sha = None if lease is None else lease["submitted_candidate_sha"]
        publication_state = None if publication is None else str(publication["state"])
        reasons: list[str] = []
        clearing: str | None = None
        if newer is not None:
            reasons.append("newer_wake_for_issue")
            clearing = (
                f"superseded by descendant submission (INFRA-389): wake "
                f"{newer['event_id']} is registered for {issue_id}; the next "
                "daemon tick or submit-review retires this one when the newer "
                "sha descends from it. If it does not, deliver this wake "
                "with wake-deliver-administrative and settle it "
                "corrections_required"
            )
        if lease_sha is not None and str(lease_sha) != candidate_sha:
            reasons.append("lease_submitted_sha_differs")
            if clearing is None:
                clearing = (
                    "candidate-withdraw --project "
                    f"{project_key} --issue {issue_id} --event {event_id} "
                    f"--sha {candidate_sha} --lease {lease['lease_id']} ..."
                    if _withdrawable(row)
                    else f"`candidate submit` the current head of {issue_id} "
                    "from its lane: the descendant supersedes this wake "
                    "(INFRA-389); candidate-withdraw only takes a pending "
                    "wake that was never attempted and never bound"
                )
        pull_request = _published_pull_request(publication)
        if publication_state == "refused":
            reasons.append("publication_refused")
            if clearing is None:
                clearing = (
                    f"`candidate submit` a descendant candidate of {issue_id}; "
                    "the refused wake is retired once it is registered "
                    "(INFRA-389)"
                )
        elif pull_request is None:
            # The wall an operator most often hits after INFRA-404: this
            # exact head has no pull request a verdict could settle, so a
            # delivery refuses PUBLICATION_PENDING. Same state-dependent
            # clearing text the refusal itself carries.
            reasons.append("publication_pending")
            if clearing is None:
                clearing = publication_pending_clearing(
                    project_key=project_key,
                    event_id=event_id,
                    candidate_sha=candidate_sha,
                    state=str(row["state"]),
                )
        try:
            age = int(
                (
                    moment - datetime.fromisoformat(str(row["created_at"]))
                ).total_seconds()
            )
        except (TypeError, ValueError):
            age = None
        return {
            "event_id": event_id,
            "issue_id": issue_id,
            "candidate_sha": candidate_sha,
            "state": str(row["state"]),
            "attempts": attempts,
            "created_at": str(row["created_at"]),
            "age_seconds": age,
            "newer_wake_event_id": None if newer is None else str(newer["event_id"]),
            "lease_submitted_sha": None if lease_sha is None else str(lease_sha),
            "publication_state": publication_state,
            "publication_pr_number": pull_request,
            "stale": bool(reasons),
            "stale_reasons": reasons,
            "clearing": clearing,
        }

    # -- zero-write proofs ----------------------------------------------

    def _audited(self, project_key: str, reason: str, operator: str) -> tuple[str, str]:
        """The configured project and the stripped, bounded audit text."""

        if project_key not in self._projects:
            raise AdministrativeDeliveryRefused(
                "UNKNOWN_PROJECT", f"project {project_key!r} is not configured"
            )
        reason = reason.strip()
        operator = operator.strip()
        if not reason or not operator:
            raise AdministrativeDeliveryRefused(
                "REASON_REQUIRED",
                "an administrative delivery names its operator and reason",
            )
        if (
            len(reason) > MAX_REASON_LENGTH
            or len(operator) > MAX_OPERATOR_LENGTH
            or _has_control_character(reason)
            or _has_control_character(operator)
        ):
            raise AdministrativeDeliveryRefused(
                "REASON_INVALID",
                f"the reason is at most {MAX_REASON_LENGTH} characters, the "
                f"operator at most {MAX_OPERATOR_LENGTH}, and neither "
                "contains control characters (one line of plain text)",
            )
        return reason, operator

    def _publication_identity(self, project_key: str) -> tuple[str, str]:
        """The two configured facts that complete a candidate's
        publication identity: the project's repository and the branch
        every candidate is proposed against. The SAME pair
        ``merge_flow``'s ``publication_target`` hands the publisher that
        wrote the row, read from the same project config -- so this
        command looks up the row the ordinary delivery created, never a
        neighbour that merely shares a head sha."""

        project = self._projects[project_key]
        return str(project.github_repo), str(project.integration_branch)

    def _resolved_runtime(self, project_key: str) -> str:
        """The project's merger role runtime. A topology that cannot be
        resolved proves nothing, so it is treated as ``codex``: the
        journaled-failure precondition then decides."""

        try:
            runtime = self._merger_runtime(project_key)
        except Exception:
            return CODEX_RUNTIME
        return runtime if isinstance(runtime, str) and runtime else CODEX_RUNTIME

    def _prove_manifest(
        self, project_key: str, event_id: str, candidate_sha: str
    ) -> str | None:
        """The immutable manifest must still match the registered row --
        ``submit-review`` and ``admit_wake`` both require it, so a wake
        whose manifest no longer proves out would only wedge the
        reviewer. Returns the digest the CAS then pins; ``None`` when the
        row is missing, names another candidate or is not deliverable (the
        transaction refuses, or answers the replay, by name).

        DIGEST-ONLY (INFRA-411): identity is the manifest's CONTENT --
        its sha256 and the event/candidate it names. The recorded stat
        columns (``manifest_device``/``inode``/``size``/``mtime_ns``/
        ``mode``) are advisory and are NOT read here. A reboot renumbers
        device ids without touching a byte of the file, and refusing that
        was the reboot dead end the operator hit: an unchanged manifest
        refused ``MANIFEST_MISMATCH``, whose named remedy re-attests
        nothing the wake is bound to. The file is still read strictly
        (confined to the state root, no symlink, not writable, stable
        across the read -- ``read_manifest_snapshot``); only the
        comparison against the row is content-based, so this works
        unchanged whether ``ManifestIdentity`` still carries stat fields
        or not."""

        row = self._database.execute(
            "SELECT state, candidate_sha, manifest_path, manifest_digest "
            "FROM wake_deliveries WHERE project_key = ? AND event_id = ?",
            (project_key, event_id),
        ).fetchone()
        if (
            row is None
            or str(row["candidate_sha"]) != candidate_sha
            or str(row["state"]) not in _DELIVERABLE_STATES
        ):
            # Refused (or answered as a replay) by name inside the
            # transaction; a replay must not depend on the manifest file.
            return None
        try:
            snapshot = read_manifest_snapshot(
                Path(str(row["manifest_path"])), root=self._manifest_root
            )
        except ManifestError as error:
            raise AdministrativeDeliveryRefused(
                "MANIFEST_INVALID", f"immutable manifest is invalid: {error}"
            ) from error
        manifest = snapshot.manifest
        digest = str(row["manifest_digest"])
        if (
            snapshot.digest != digest
            or manifest.event_id != event_id
            or manifest.candidate_sha != candidate_sha
        ):
            raise AdministrativeDeliveryRefused(
                "MANIFEST_MISMATCH",
                "the immutable manifest's CONTENT no longer matches the "
                "registered wake (content digest, event or candidate); the "
                "wake is bound to content that no longer exists, so submit "
                "a descendant candidate -- nothing re-attests a changed "
                "manifest",
            )
        return digest

    # -- the transaction -------------------------------------------------

    def _deliver_in(
        self,
        connection: sqlite3.Connection,
        *,
        project_key: str,
        event_id: str,
        candidate_sha: str,
        manifest_digest: str | None,
        reason: str,
        operator: str,
        runtime: str,
        moment: datetime,
        stamp: str,
    ) -> tuple[str, dict[str, Any]]:
        from hermes_orchestrator.project_work_graph import review_readiness

        row = connection.execute(
            "SELECT state, issue_id, candidate_sha, branch, thread_id, "
            "generation, attempts, claim_token, claim_expires_at, "
            "manifest_digest, "
            + ", ".join(_RECEIPT_FIELDS + _ADMISSION_FIELDS)
            + " FROM wake_deliveries WHERE project_key = ? AND event_id = ?",
            (project_key, event_id),
        ).fetchone()
        if row is None:
            raise AdministrativeDeliveryRefused(
                "WAKE_NOT_FOUND",
                f"no wake {event_id!r} is registered for project {project_key!r}",
            )
        if str(row["candidate_sha"]) != candidate_sha:
            raise AdministrativeDeliveryRefused(
                "CANDIDATE_MISMATCH",
                "the wake is registered for a different candidate sha",
            )
        prior_state = str(row["state"])
        if prior_state not in _DELIVERABLE_STATES:
            recorded = _recorded_delivery_of(connection, project_key, event_id, row)
            if recorded is not None:
                return "already_delivered", recorded
            if prior_state == "delivered":
                raise AdministrativeDeliveryRefused(
                    "ALREADY_DELIVERED",
                    "the wake is already delivered by another path; an "
                    "administrative delivery never re-binds a delivered wake",
                )
            raise AdministrativeDeliveryRefused(
                f"NOT_DELIVERABLE:{prior_state}",
                f"only a pending, claimed or stalled wake is delivered; this "
                f"one is {prior_state}",
            )
        if manifest_digest is None or str(row["manifest_digest"]) != manifest_digest:
            raise AdministrativeDeliveryRefused(
                "CAS_DRIFT", "the wake changed while its manifest was proven"
            )
        repository, base_ref = self._publication_identity(project_key)
        head_ref = str(row["branch"])
        publication = _publication_row(
            connection,
            project_key,
            repository=repository,
            head_ref=head_ref,
            head_sha=candidate_sha,
            base_ref=base_ref,
        )
        if publication is not None and str(publication["state"]) == "refused":
            # Journal-first: the publication is durably refused even when
            # the wake row has not been told yet (it is still pending).
            raise AdministrativeDeliveryRefused(
                "PUBLICATION_REFUSED",
                "the candidate's pull-request publication is durably refused "
                f"({publication['reason']}); submit a descendant candidate",
            )
        pull_request = _published_pull_request(publication)
        if pull_request is None:
            # INFRA-404: a candidate waiting for its pull-request slot is
            # a COMMON healthy state, and it has no pull request to review
            # against or to merge -- neither has one whose publication was
            # never journaled at all. For a pending or claimed wake both
            # are the same WAIT; for a STALLED one the daemon will never
            # select the row, so the detail names the one step that puts
            # it back where the publisher can reach it.
            recorded = (
                "no publication row exists for this exact head"
                if publication is None
                else f"{publication['state']}: {publication['reason']}"
            )
            raise AdministrativeDeliveryRefused(
                "PUBLICATION_PENDING",
                "the candidate has no published pull request "
                f"({repository} {head_ref} {candidate_sha[:12]} -> "
                f"{base_ref}: {recorded}); "
                + publication_pending_clearing(
                    project_key=project_key,
                    event_id=event_id,
                    candidate_sha=candidate_sha,
                    state=prior_state,
                ),
            )
        if project_is_decommissioned(connection, project_key):
            raise AdministrativeDeliveryRefused(
                "PROJECT_DECOMMISSIONED", "the project is decommissioned"
            )
        hold = system_hold(connection)
        if hold is not None:
            raise AdministrativeDeliveryRefused(
                "SYSTEM_HELD", f"{hold} (cleared by system-resume)"
            )
        pause = _durable_project_pause(connection, project_key)
        if pause is not None:
            raise AdministrativeDeliveryRefused(
                "PROJECT_PAUSED", f"{pause} (cleared by the operator resume intent)"
            )
        readiness = review_readiness(
            connection,
            project_key=project_key,
            issue_id=str(row["issue_id"]),
            now=moment,
        )
        if not readiness.permitted:
            raise AdministrativeDeliveryRefused(
                "GRAPH_BLOCKED",
                "the project work graph currently refuses this review: "
                f"{getattr(readiness, 'reason', None) or 'not permitted'}",
            )
        thread_id, generation, channel_prior_state = self._ready_channel_in(
            connection,
            project_key,
            reason=reason,
            operator=operator,
            stamp=stamp,
            event_id=event_id,
        )
        fence = claim_fence_in(
            connection,
            project_key,
            event_id=event_id,
            thread_id=thread_id,
            generation=generation,
            stamp=stamp,
            moment=moment,
        )
        if fence is not None:
            raise AdministrativeDeliveryRefused(*fence)
        if runtime != CODEX_RUNTIME:
            precondition = PRECONDITION_RUNTIME_NOT_CODEX
            failure: dict[str, Any] | None = None
        else:
            failure = self._recorded_failure(connection, project_key, event_id)
            if failure is None:
                raise AdministrativeDeliveryRefused(
                    "NO_RECORDED_FAILURE",
                    "the project's merger runtime is codex and no delivery "
                    "failure is journaled for this exact event; the ordinary "
                    "delivery owns it",
                )
            precondition = PRECONDITION_RECORDED_FAILURE
        updated = connection.execute(
            "UPDATE wake_deliveries SET state = 'delivered', thread_id = ?, "
            "generation = ?, claim_token = NULL, claim_expires_at = NULL, "
            + ", ".join(
                f"{column} = NULL" for column in _RECEIPT_FIELDS + _ADMISSION_FIELDS
            )
            + ", updated_at = ? WHERE project_key = ? AND event_id = ? "
            "AND candidate_sha = ? AND manifest_digest = ? "
            "AND state IN ('pending', 'claimed', 'stalled')",
            (
                thread_id,
                generation,
                stamp,
                project_key,
                event_id,
                candidate_sha,
                manifest_digest,
            ),
        )
        if updated.rowcount != 1:
            raise AdministrativeDeliveryRefused(
                "CAS_DRIFT", "the wake changed inside the delivery transaction"
            )
        if row["dispatch_key"] is not None:
            # The cleared receipt may name a seat packet that is still out
            # (INFRA-393). Retire it in THIS transaction, as
            # ``clear_wake_dispatch`` does, so the seat can never fetch a
            # packet for a row that no longer carries its receipt. A Codex
            # receipt has no packet: no row matches.
            SeatReviewerChannels._supersede_seat_packet_in(
                connection, str(row["dispatch_key"]), stamp
            )
        bound = connection.execute(
            "UPDATE reviewer_channels SET last_delivered_event_id = ?, "
            "last_delivered_candidate_sha = ?, updated_at = ? "
            "WHERE project_key = ? AND thread_id = ? AND generation = ? "
            "AND state = 'ready'",
            (event_id, candidate_sha, stamp, project_key, thread_id, generation),
        )
        if bound.rowcount != 1:
            raise AdministrativeDeliveryRefused(
                "CAS_DRIFT", "the reviewer channel changed inside the transaction"
            )
        CodexMerger._recompute_heartbeat(connection, project_key, stamp)
        payload: dict[str, Any] = {
            "delivery_id": uuid.uuid4().hex,
            "project_key": project_key,
            "event_id": event_id,
            "issue_id": str(row["issue_id"]),
            "candidate_sha": candidate_sha,
            "thread_id": thread_id,
            "generation": generation,
            "prior_state": prior_state,
            "prior_claim_expires_at": row["claim_expires_at"],
            "prior_claim_held": row["claim_token"] is not None,
            "attempts": int(row["attempts"]),
            "cleared_dispatch_key": row["dispatch_key"],
            "cleared_input_digest": row["input_digest"],
            "publication_state": (
                None if publication is None else str(publication["state"])
            ),
            # The pull request an ``approved`` verdict merges: the
            # candidate's own, or the aggregate it rides.
            "publication_pr_number": pull_request,
            "precondition": precondition,
            "channel_prior_state": channel_prior_state,
            "merger_runtime": runtime,
            "recorded_failure": failure,
            "operator": operator,
            "os_user": _os_user(),
            "operator_reason": reason,
            "delivered_at": stamp,
            "admission_kind": None,
        }
        self._events.append(
            connection,
            EventInput(
                event_type=ADMINISTRATIVE_DELIVERY_EVENT,
                aggregate_type="wake_delivery",
                aggregate_id=f"wake:{project_key}:{event_id}",
                correlation_id=event_id,
                actor=ADMINISTRATIVE_DELIVERY_ACTOR,
                payload=payload,
            ),
        )
        return "delivered", payload

    def _ready_channel_in(
        self,
        connection: sqlite3.Connection,
        project_key: str,
        *,
        reason: str,
        operator: str,
        stamp: str,
        event_id: str | None,
    ) -> tuple[str, int, str]:
        """The project's reviewer channel as ``(thread_id, generation,
        prior_state)``, made ``ready`` on the caller's transaction.

        ``ready`` writes nothing. ``uncertain`` is restored to ``ready``
        for the SAME thread and generation (this command never rebinds a
        channel) and journaled: ``uncertain`` only says an earlier probe of
        the Reviewer's owner was inconclusive, the one ordinary recovery
        needs that same owner alive, and the operator's explicit reason on
        this audited command is the authority to proceed without it. The
        daemon re-proves the owner at its next session open and flips the
        row again if the evidence CONTRADICTS the binding. Every other
        state (a replacement in flight, no channel) has no binding a
        verdict could name: a typed wait, nothing written."""

        channel = connection.execute(
            "SELECT thread_id, generation, state FROM reviewer_channels "
            "WHERE project_key = ?",
            (project_key,),
        ).fetchone()
        if channel is None:
            raise AdministrativeDeliveryRefused(
                "CHANNEL_NOT_READY",
                "the project has no reviewer channel yet; `reviewer-seat "
                "bind` creates a seat-routed one, the daemon's startup a "
                "Codex one",
            )
        prior_state = str(channel["state"])
        thread_id = str(channel["thread_id"])
        generation = int(channel["generation"])
        if prior_state == "ready":
            return thread_id, generation, prior_state
        if prior_state != "uncertain":
            raise AdministrativeDeliveryRefused(
                "CHANNEL_NOT_READY",
                f"the project's reviewer channel is {prior_state}: a "
                "replacement is in flight, so there is no binding a verdict "
                "could name. `reviewer-seat rotate` finishes a seat "
                "replacement, `sol-task-reconcile` a Codex one; rerun then",
            )
        restored = connection.execute(
            "UPDATE reviewer_channels SET state = 'ready', updated_at = ? "
            "WHERE project_key = ? AND thread_id = ? AND generation = ? "
            "AND state = 'uncertain'",
            (stamp, project_key, thread_id, generation),
        )
        if restored.rowcount != 1:
            raise AdministrativeDeliveryRefused(
                "CAS_DRIFT", "the reviewer channel changed inside the transaction"
            )
        self._events.append(
            connection,
            EventInput(
                event_type=CHANNEL_RESTORED_EVENT,
                aggregate_type="reviewer_channel",
                aggregate_id=thread_id,
                correlation_id=event_id,
                actor=ADMINISTRATIVE_DELIVERY_ACTOR,
                payload={
                    "project_key": project_key,
                    "thread_id": thread_id,
                    "generation": generation,
                    "prior_state": prior_state,
                    "delivered_event_id": event_id,
                    "operator": operator,
                    "os_user": _os_user(),
                    "operator_reason": reason,
                    "restored_at": stamp,
                },
            ),
        )
        return thread_id, generation, prior_state

    @staticmethod
    def _recorded_failure(
        connection: sqlite3.Connection, project_key: str, event_id: str
    ) -> dict[str, Any] | None:
        """The journaled delivery failure for this EXACT event: the newest
        ``wake_admission.retry_pending`` (the delivery adapter's record of
        an attempt that did not prove admission -- ``admission_uncertain``,
        ``admission_pending``, an owner refusal, ...),
        ``merger.turn_stalled`` or ``merger.turn_start_failed`` (the Codex
        turn ended, or never started, without a verdict) on the wake's own
        aggregate, or a ``merger.admission_catchup`` that names this
        project and event with ``delivered: false``."""

        retry = connection.execute(
            "SELECT sequence, event_type, occurred_at, payload_json FROM events "
            "WHERE aggregate_type = 'wake_delivery' AND aggregate_id = ? "
            f"AND event_type IN ({', '.join('?' * len(_FAILURE_EVENTS))}) "
            "ORDER BY sequence DESC LIMIT 1",
            (f"wake:{project_key}:{event_id}", *_FAILURE_EVENTS),
        ).fetchone()
        newest = retry
        if newest is None:
            # Only consulted when the wake's own journal is silent: the
            # daemon's session-level record of a failed release.
            newest = connection.execute(
                "SELECT sequence, event_type, occurred_at, payload_json "
                "FROM events WHERE event_type = 'merger.admission_catchup' "
                "AND json_extract(payload_json, '$.project_key') = ? "
                "AND json_extract(payload_json, '$.event_id') = ? "
                "AND json_extract(payload_json, '$.delivered') = 0 "
                "ORDER BY sequence DESC LIMIT 1",
                (project_key, event_id),
            ).fetchone()
        if newest is None:
            return None
        try:
            decoded = json.loads(newest["payload_json"])
        except (TypeError, ValueError):
            decoded = {}
        failure_reason = decoded.get("reason") if isinstance(decoded, dict) else None
        return {
            "sequence": int(newest["sequence"]),
            "event_type": str(newest["event_type"]),
            "occurred_at": str(newest["occurred_at"]),
            "reason": failure_reason if isinstance(failure_reason, str) else None,
        }

    # -- result and receipt ----------------------------------------------

    def _receipt_path(self, delivery_id: str) -> Path:
        return self._receipt_root.joinpath(*RECEIPT_DIRECTORY, f"{delivery_id}.json")

    def _binding_current(self, payload: Mapping[str, Any]) -> bool:
        channel = self._database.execute(
            "SELECT thread_id, generation, state FROM reviewer_channels "
            "WHERE project_key = ?",
            (str(payload["project_key"]),),
        ).fetchone()
        return (
            channel is not None
            and str(channel["state"]) == "ready"
            and channel["thread_id"] == payload["thread_id"]
            and channel["generation"] == payload["generation"]
        )

    def _outcome(
        self, kind: str, payload: Mapping[str, Any]
    ) -> AdministrativeDeliveryOutcome:
        delivery_id = str(payload["delivery_id"])
        return AdministrativeDeliveryOutcome(
            kind=kind,
            delivery_id=delivery_id,
            project_key=str(payload["project_key"]),
            event_id=str(payload["event_id"]),
            issue_id=str(payload["issue_id"]),
            candidate_sha=str(payload["candidate_sha"]),
            thread_id=str(payload["thread_id"]),
            generation=int(payload["generation"]),
            prior_state=str(payload["prior_state"]),
            attempts=int(payload["attempts"]),
            precondition=str(payload["precondition"]),
            delivered_at=str(payload["delivered_at"]),
            reason=str(payload["operator_reason"]),
            operator=str(payload["operator"]),
            os_user=payload.get("os_user"),
            binding_current=self._binding_current(payload),
            receipt_path=str(self._receipt_path(delivery_id)),
        )

    def _ensure_receipt(self, outcome: AdministrativeDeliveryOutcome) -> None:
        """The receipt is a pure function of the committed journal event,
        so writing it again is harmless: a replay after a crash between
        the commit and this write converges on the same file."""

        document = {
            key: value
            for key, value in asdict(outcome).items()
            if key not in ("kind", "binding_current")
        }
        document["receipt"] = "administrative-wake-delivery"
        document["journal_event"] = ADMINISTRATIVE_DELIVERY_EVENT
        path = Path(outcome.receipt_path)
        try:
            if json.loads(path.read_text(encoding="utf-8")) == document:
                return
        except (OSError, ValueError):
            pass
        self._write_receipt(path, document)
