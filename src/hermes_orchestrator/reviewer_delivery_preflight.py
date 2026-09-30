"""The shared reviewer-delivery preflight (INFRA-393 Slice 3, S3).

Extracted VERBATIM from ``CodexQueueDelivery._deliver_bounded``
(``codex_queue.py``, the manifest/provenance/coordinator-action checks
plus ``register_wake`` state mapping formerly inlined at roughly
L1084-1385): the bounded work every wake delivery does BEFORE anything
is rendered or dispatched, resolving to either a terminal
:class:`~hermes_orchestrator.codex_queue.QueueDeliveryResult` (nothing
further to send this call) or a :class:`ClaimedWake` -- the exact
``(thread_id, generation, claim_token)`` this call may now render and
dispatch against.

This is a pure move, not a rewrite: ``CodexQueueDelivery`` now calls
:func:`claim_for_delivery` instead of running the mapping inline, and
``tests/test_codex_queue.py`` stays green unmodified because the
observable behavior is byte-for-byte identical. The point of the move
is that ``ClaudeMergerDelivery`` (``claude_merger_delivery.py``, INFRA-393
design section (c) O1) shares this IDENTICAL claim logic rather than a
second, drift-prone copy -- the two deliverers differ only in what they
do with a successful :class:`ClaimedWake` (render + invoke ``codex
queue`` vs. render + call :class:`~hermes_orchestrator.agent_seat_port.
AgentSeatPort.deliver`), never in how a wake is claimed.

``QueueDeliveryResult``/``ChannelStore``/``ProvenanceGate``/
``PublicationPort``/``PublicationTarget``/``publication_content`` stay
defined in ``codex_queue.py`` -- several modules outside this slice's
scope (``merge_flow.py``, ``cli.py``, ``merger_session.py``,
``emission.py``, ``legacy_wake_requeue.py``) already import them from
there, and ``tests/test_codex_queue.py`` imports ``publication_content``
from there by name, so this slice must not relocate any of those
names. ``codex_queue.py`` imports :func:`claim_for_delivery`/
:class:`ClaimedWake` from THIS module at its own top level, so the
reverse (this module importing ``codex_queue`` names) would cycle at
import time; :func:`claim_for_delivery` therefore imports them back
deferred, inside its own body, exactly like ``codex_merger.py``'s own
documented cross-module cycle avoidance for ``review_readiness``/
``StackAdmissionBinding``.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from hermes_orchestrator.circleci import sanitize_text
from hermes_orchestrator.manifests import (
    CandidateManifest,
    ManifestError,
    WakeEvent,
    read_manifest_snapshot,
)
from hermes_orchestrator.pull_request_publication import (
    SATISFIED_PUBLICATION_STATES,
    publication_wait_counts_no_attempt,
)
from hermes_orchestrator.role_packages import (
    PROVENANCE_MISSING,
    REQUIRED_IMPLEMENTER_PROVENANCE,
    ProvenanceBlocker,
)
from hermes_orchestrator.transport_state import (
    WAKE_ADMISSION_IDENTITY_AMBIGUOUS,
    WAKE_REGISTRATION_PREDECESSOR_AMBIGUOUS,
    WAKE_REGISTRATION_RECOVERY_CLAIM_LIVE,
)

if TYPE_CHECKING:
    from hermes_orchestrator.codex_queue import (
        ChannelStore,
        CoordinatorActionHook,
        PendingCoordinatorAction,
        ProvenanceGate,
        PublicationPort,
        PublicationTarget,
        QueueDeliveryResult,
    )
    from hermes_orchestrator.publication_narrative import PublicationNarrator

#: INFRA-455: the readable body degrades rather than failing, so the ONLY
#: operator-visible evidence that it degraded is this log. A silent
#: degradation with no log is undetectable -- which is exactly how the
#: NUL-argv bug in the first narrator survived every in-process test.
#: Never a token, never a credential path, never the rendered body.
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ClaimedWake:
    """The exact identity one preflight claim reserved for THIS
    delivery: the ready channel's ``(thread_id, generation)`` and the
    live delivery claim token ``register_wake`` granted for it.

    Nothing beyond this identity is carried forward -- the caller
    renders ``event.render(generation)`` itself and proceeds to
    dispatch/admission exactly as the pre-extraction inline code did.
    """

    thread_id: str
    generation: int
    claim_token: str


class _PolicyStart(Protocol):
    """Structural shape of ``codex_queue._QueuePolicyStart``.

    This module never imports that private dataclass -- it only needs
    these four fields (duck-typed) to compose the same
    ``QueueDeliveryResult`` the pre-extraction duplicate-state branch
    built from it.
    """

    started: bool
    policy_applied: bool
    sandbox: str | None
    reason: str


#: ``(project_key, event_id, thread_id) -> (thread state, start
#: outcome)`` -- ``CodexQueueDelivery`` wires its own bound
#: ``_start_head_if_safe`` (the ONE gate every start of an
#: already-queued head goes through, Sol C03). ``None`` (Claude's own
#: deliverer, which has no queue-policy-start concept at all -- there
#: is no queued-head to start behind) means an identical retry of an
#: already-admitted wake is reported as a plain duplicate with no start
#: ever attempted: ``started=False``/``policy_applied=False``, exactly
#: as if a start outcome were unavailable.
StartHeadIfSafe = Callable[[str, str, str], Awaitable[tuple[Any, _PolicyStart]]]


def _provenance_blocker(
    provenance_gate: ProvenanceGate | None,
    project_key: str,
    event: WakeEvent,
) -> ProvenanceBlocker | None:
    """INFRA-293, moved verbatim from
    ``CodexQueueDelivery._provenance_blocker``: refuse delivery of a
    candidate whose immutable implementer provenance is partial. No
    gate wired keeps the legacy behavior; a gate that cannot be read
    fails closed."""

    if provenance_gate is None:
        return None
    try:
        return provenance_gate(
            project_key=project_key,
            issue_id=event.issue_id,
            candidate_sha=event.candidate_sha,
        )
    except Exception:
        return ProvenanceBlocker(
            reason_code=PROVENANCE_MISSING,
            project_key=project_key,
            issue_id=event.issue_id,
            candidate_sha=event.candidate_sha,
            capture_state=None,
            missing_fields=REQUIRED_IMPLEMENTER_PROVENANCE,
        )


def _publication_refusal(
    project_key: str,
    event: WakeEvent,
    manifest: CandidateManifest,
    *,
    channels: ChannelStore,
    publisher: PublicationPort | None,
    publication_target: PublicationTarget | None,
    claim_token: str | None,
    publication_narrator: PublicationNarrator | None = None,
) -> QueueDeliveryResult | None:
    """INFRA-381, moved verbatim from
    ``CodexQueueDelivery._ensure_publication``: create or verify this
    candidate's own pull request, called immediately after
    ``register_wake`` succeeds and before anything is rendered or
    dispatched. See that method's (now removed) docstring history for
    the full replay/crash/refusal rationale -- unchanged here, only
    relocated.

    ``None`` (no ``publisher``/``publication_target`` wired, or a
    satisfied publication state) is a no-op, preserving every existing
    test and caller byte-for-byte.
    """

    from hermes_orchestrator.codex_queue import QueueDeliveryResult, publication_content
    from hermes_orchestrator.publication_narrative import EMPTY_NARRATIVE

    if publisher is None or publication_target is None:
        return None
    repository, base_ref = publication_target(project_key)
    # INFRA-455: the ONE fallible read boundary for the readable body.
    # The narrator does git and database I/O (see
    # ``publication_narrative``); ``publication_content`` itself is pure
    # and never learns whether a read failed -- it just receives fewer
    # facts and renders the pre-INFRA-455 text.
    narrative = EMPTY_NARRATIVE
    if publication_narrator is not None:
        try:
            narrative = publication_narrator(project_key, event, manifest)
        except Exception:
            _LOG.warning(
                "publication narrative unreadable for %s: rendering the prior "
                "text (project=%s)",
                event.event_id,
                project_key,
                exc_info=True,
            )
            narrative = EMPTY_NARRATIVE
    # INFRA-455: the render is guarded for the same reason the narrator
    # is -- publication must never fail over formatting, and this
    # function's own caller chain
    # (``deliver_with_coordinator_actions`` -> ``deliver_bounded()``)
    # has no guard above it, so a raise here would escape to the tick.
    # ``except Exception`` deliberately: ``CancelledError``,
    # ``KeyboardInterrupt`` and ``SystemExit`` are ``BaseException``
    # and must still reach the tick that asked for them.
    try:
        title, body = publication_content(event, manifest, narrative)
    except Exception:
        _LOG.warning(
            "publication render failed for %s: falling back to the prior "
            "text (project=%s)",
            event.event_id,
            project_key,
            exc_info=True,
        )
        title, body = publication_content(event, manifest)
    try:
        outcome = publisher.ensure(
            project_key,
            repository=repository,
            head_ref=manifest.branch,
            head_sha=manifest.candidate_sha,
            base_ref=base_ref,
            first_event_id=event.event_id,
            title=title,
            body=body,
        )
    except Exception as error:
        if claim_token is not None:
            with suppress(Exception):
                channels.record_wake_attempt_failed(
                    project_key, event.event_id, claim_token=claim_token
                )
        return QueueDeliveryResult(
            delivered=False,
            attempts=0,
            thread_id=None,
            generation=None,
            reason=f"publication_pending:{sanitize_text(str(error))}",
        )
    if outcome.state in SATISFIED_PUBLICATION_STATES:
        return None
    if outcome.state == "refused":
        if claim_token is not None:
            with suppress(Exception):
                channels.record_wake_publication_refused(
                    project_key,
                    event.event_id,
                    claim_token=claim_token,
                    reason=outcome.reason or "refused",
                )
        return QueueDeliveryResult(
            delivered=False,
            attempts=0,
            thread_id=None,
            generation=None,
            reason=f"publication_refused:{outcome.reason}",
        )
    # outcome.state == "pending": retryable -- release the claim back
    # to plain 'pending' for the ordinary maintenance path to retry. An
    # occupied pull-request slot, or a foreign pull request at this exact
    # head (INFRA-532), is a candidate WAITING, not a failed attempt: it
    # does not count one (``candidate-withdraw`` needs ``attempts = 0``).
    # Every other pending reason still does.
    if claim_token is not None:
        with suppress(Exception):
            channels.record_wake_attempt_failed(
                project_key,
                event.event_id,
                claim_token=claim_token,
                attempted=not publication_wait_counts_no_attempt(outcome.reason),
            )
    return QueueDeliveryResult(
        delivered=False,
        attempts=0,
        thread_id=None,
        generation=None,
        reason=f"publication_pending:{outcome.reason}",
        # INFRA-447: non-empty only for ``open_pull_request_occupied`` --
        # the head identity of every local open pull request holding the
        # slot, so the release pass can go straight to the pending wake
        # whose candidate IS one of those heads.
        occupied_heads=outcome.occupied_heads,
    )


async def claim_for_delivery(
    project_key: str,
    event: WakeEvent,
    *,
    channels: ChannelStore,
    manifest_root: Path,
    pinned_binding: tuple[str, int] | None = None,
    provenance_gate: ProvenanceGate | None = None,
    publisher: PublicationPort | None = None,
    publication_target: PublicationTarget | None = None,
    publication_narrator: PublicationNarrator | None = None,
    start_head_if_safe: StartHeadIfSafe | None = None,
) -> QueueDeliveryResult | ClaimedWake:
    """Claim ``event`` for delivery, or return why it cannot be sent yet.

    Moved verbatim from ``CodexQueueDelivery._deliver_bounded`` (the
    portion before rendering): reads and validates the manifest,
    refuses a partial-provenance candidate, registers the wake through
    ``channels.register_wake``, and maps every non-``ready`` outcome to
    its own terminal :class:`~hermes_orchestrator.codex_queue.
    QueueDeliveryResult` -- exactly the reasons ``_deliver_bounded``
    always returned. Only a ``ready`` channel with a live claim token
    reaches the end and returns :class:`ClaimedWake`.

    ``start_head_if_safe`` is consulted ONLY for the ``delivered``/
    ``admitted`` duplicate-registration branch (an identical retry of a
    wake already claimed once) -- see :data:`StartHeadIfSafe`.
    """

    from hermes_orchestrator.codex_queue import QueueDeliveryResult

    try:
        snapshot = read_manifest_snapshot(
            Path(event.manifest_path),
            root=manifest_root,
            expected_digest=event.manifest_digest,
        )
    except ManifestError:
        return QueueDeliveryResult(
            delivered=False,
            attempts=0,
            thread_id=None,
            generation=None,
            reason="manifest_invalid",
        )
    manifest = snapshot.manifest
    blocker = _provenance_blocker(provenance_gate, project_key, event)
    if blocker is not None:
        return QueueDeliveryResult(
            delivered=False,
            attempts=0,
            thread_id=None,
            generation=None,
            reason=blocker.reason_code,
        )
    if (
        manifest.event_id != event.event_id
        or manifest.status != event.status
        or manifest.candidate_sha != event.candidate_sha
        or manifest.base_sha != event.base_sha
        or event.issue_id not in manifest.linear_issues
    ):
        return QueueDeliveryResult(
            delivered=False,
            attempts=0,
            thread_id=None,
            generation=None,
            reason="manifest_invalid",
        )
    registration = channels.register_wake(
        project_key, event, manifest=snapshot, pinned_binding=pinned_binding
    )
    if registration.state == "conflict":
        return QueueDeliveryResult(
            delivered=False,
            attempts=0,
            thread_id=None,
            generation=None,
            reason="event_conflict",
        )
    if registration.state == "binding_mismatch":
        return QueueDeliveryResult(
            delivered=False,
            attempts=0,
            thread_id=None,
            generation=None,
            reason="binding_mismatch",
        )
    if registration.state == "pending":
        publication_refusal = _publication_refusal(
            project_key,
            event,
            manifest,
            channels=channels,
            publisher=publisher,
            publication_target=publication_target,
            claim_token=registration.claim_token,
            publication_narrator=publication_narrator,
        )
        if publication_refusal is not None:
            return publication_refusal
    start_outcome: _PolicyStart | None = None
    if (
        registration.state in ("delivered", "admitted")
        and registration.thread_id is not None
        and start_head_if_safe is not None
    ):
        _, start_outcome = await start_head_if_safe(
            project_key, event.event_id, registration.thread_id
        )
    if registration.state in ("delivered", "admitted", "completed"):
        return QueueDeliveryResult(
            delivered=True,
            attempts=0,
            thread_id=None,
            generation=None,
            reason=f"duplicate_{registration.state}",
            policy_applied=bool(start_outcome and start_outcome.policy_applied),
            policy_sandbox=start_outcome.sandbox if start_outcome else None,
            policy_reason=start_outcome.reason if start_outcome else None,
            started=bool(start_outcome and start_outcome.started),
        )
    if registration.state == "queued":
        return QueueDeliveryResult(
            delivered=False,
            attempts=0,
            thread_id=None,
            generation=None,
            reason="candidate_queued",
        )
    if registration.state == "graph_blocked":
        return QueueDeliveryResult(
            delivered=False,
            attempts=0,
            thread_id=None,
            generation=None,
            reason="graph_blocked",
        )
    if registration.state == "system_held":
        return QueueDeliveryResult(
            delivered=False,
            attempts=0,
            thread_id=None,
            generation=None,
            reason="system_held",
        )
    if registration.state == WAKE_REGISTRATION_PREDECESSOR_AMBIGUOUS:
        return QueueDeliveryResult(
            delivered=False,
            attempts=0,
            thread_id=None,
            generation=None,
            reason=WAKE_REGISTRATION_PREDECESSOR_AMBIGUOUS,
            detail=(
                f"next pending wake {registration.blocked_by} is "
                f"{WAKE_ADMISSION_IDENTITY_AMBIGUOUS}"
            ),
        )
    if registration.state == WAKE_REGISTRATION_RECOVERY_CLAIM_LIVE:
        return QueueDeliveryResult(
            delivered=False,
            attempts=0,
            thread_id=None,
            generation=None,
            reason=WAKE_REGISTRATION_RECOVERY_CLAIM_LIVE,
        )
    if registration.state == "project_paused":
        return QueueDeliveryResult(
            delivered=False,
            attempts=0,
            thread_id=None,
            generation=None,
            reason="project_paused",
        )
    if registration.state == "pending_elsewhere":
        return QueueDeliveryResult(
            delivered=False,
            attempts=0,
            thread_id=None,
            generation=None,
            reason="duplicate_pending",
        )
    if registration.state in ("deferred", "rejected", "publication_refused"):
        return QueueDeliveryResult(
            delivered=False,
            attempts=0,
            thread_id=None,
            generation=None,
            reason=f"candidate_{registration.state}",
        )
    if registration.state == "in_flight":
        return QueueDeliveryResult(
            delivered=False,
            attempts=0,
            thread_id=None,
            generation=None,
            reason="delivery_in_flight",
        )
    if registration.state == "project_decommissioned":
        return QueueDeliveryResult(
            delivered=False,
            attempts=0,
            thread_id=None,
            generation=None,
            reason="project_decommissioned",
        )
    if (
        registration.channel_state != "ready"
        or registration.thread_id is None
        or registration.generation is None
        or registration.claim_token is None
    ):
        return QueueDeliveryResult(
            delivered=False,
            attempts=0,
            thread_id=None,
            generation=None,
            reason="channel_unavailable",
        )
    return ClaimedWake(
        thread_id=registration.thread_id,
        generation=registration.generation,
        claim_token=registration.claim_token,
    )


async def publish_pending(
    project_key: str,
    event: WakeEvent,
    *,
    channels: ChannelStore,
    manifest_root: Path,
    provenance_gate: ProvenanceGate | None = None,
    publisher: PublicationPort | None = None,
    publication_target: PublicationTarget | None = None,
    publication_narrator: PublicationNarrator | None = None,
) -> QueueDeliveryResult | None:
    """INFRA-404: the publication step of a delivery, ALONE -- GitHub and
    SQLite only, nothing rendered or sent, no reviewer runtime needed.

    It is exactly :func:`claim_for_delivery` (so publication stays
    serialized by the same reviewer claim every delivery holds) followed
    by handing the claim straight back: ``None`` when the pull request is
    published/adopted and the wake is ``pending`` again for the ordinary
    release; otherwise the same result :func:`claim_for_delivery`
    returned (``publication_pending:*``, a hold, ...), whose claim it
    already released itself.

    INFRA-455: ``publication_narrator`` is threaded through because this
    is the SECOND production entry point into :func:`claim_for_delivery`
    and, since only one candidate pull request may be open at a time, it
    is the one that publishes in the steady state (a slot frees, the
    walk publishes, no reviewer session has opened yet). A publication's
    title and body are never overwritten on reuse
    (``github.py``/``pull_request_publication``), so a body published
    here without a narrator would be the candidate's body forever."""

    claim = await claim_for_delivery(
        project_key,
        event,
        channels=channels,
        manifest_root=manifest_root,
        provenance_gate=provenance_gate,
        publisher=publisher,
        publication_target=publication_target,
        publication_narrator=publication_narrator,
    )
    if not isinstance(claim, ClaimedWake):
        return claim
    channels.record_wake_attempt_failed(
        project_key, event.event_id, claim_token=claim.claim_token
    )
    return None


class PublishesPending:
    """INFRA-404: the ``publish_pending`` method of BOTH reviewer
    deliverers (``CodexQueueDelivery``, ``ClaudeMergerDelivery``) -- one
    body, because both are built from the same five values and
    publication needs no reviewer runtime at all. It is what
    ``MergerTurnService.publication_still_waits`` looks for: a delivery
    adapter without it makes the publication walk a silent no-op, which
    is what the seat stack had before this was shared."""

    _channels: ChannelStore
    _manifest_root: Path
    _provenance_gate: ProvenanceGate | None
    _publisher: PublicationPort | None
    _publication_target: PublicationTarget | None
    #: INFRA-455. Both deliverers set it in ``__init__``
    #: (``codex_queue.py``, ``claude_merger_delivery.py``); a class
    #: annotation binds no attribute, so it is read with ``getattr``
    #: below rather than assumed present.
    _publication_narrator: PublicationNarrator | None

    async def publish_pending(
        self, project_key: str, event: WakeEvent
    ) -> QueueDeliveryResult | None:
        """The publication step of ``deliver``, ALONE -- see
        :func:`publish_pending`. Lets the tick owner retry a candidate's
        pending pull request with no reviewer seat and no App Server.
        With no publisher wired there is nothing to publish, so nothing
        is claimed either: zero writes."""

        if self._publisher is None or self._publication_target is None:
            return None
        return await publish_pending(
            project_key,
            event,
            channels=self._channels,
            manifest_root=self._manifest_root,
            provenance_gate=self._provenance_gate,
            publisher=self._publisher,
            publication_target=self._publication_target,
            publication_narrator=getattr(self, "_publication_narrator", None),
        )


async def deliver_with_coordinator_actions(
    project_key: str,
    event: WakeEvent,
    *,
    deliver_bounded: Callable[[], Awaitable[QueueDeliveryResult]],
    pending_coordinator_action: PendingCoordinatorAction | None,
    coordinator_action: CoordinatorActionHook | None,
) -> QueueDeliveryResult:
    """The OUTER half of a reviewer ``deliver`` -- moved verbatim from
    ``CodexQueueDelivery.deliver`` (INFRA-339; INFRA-393 I4) so both
    deliverers run the identical coordinator-action lifecycle around
    their own bounded delivery, exactly as they already share
    :func:`claim_for_delivery` inside it.

    BEFORE ``deliver_bounded`` is even called, a pending Merger
    coordinator action for this exact ``(project_key, issue_id,
    event_id)`` refuses ``coordinator_action_pending``: nothing is
    sent, nothing is written, and the post-refusal hook is never
    invoked (that refusal is itself ordinary, never actionable). AFTER
    it, a result that did NOT deliver is handed to
    ``coordinator_action`` exactly once; the hook classifies it, files
    at most one deduplicated coordinator action, journals its own
    failures, and can never alter the already-durable outcome (a
    raising hook is swallowed). ``None`` for either hook keeps that
    half a no-op.
    """

    from hermes_orchestrator.codex_queue import QueueDeliveryResult

    if pending_coordinator_action is not None:
        decision_id = pending_coordinator_action(
            project_key, event.issue_id, event.event_id
        )
        if decision_id is not None:
            return QueueDeliveryResult(
                delivered=False,
                attempts=0,
                thread_id=None,
                generation=None,
                reason="coordinator_action_pending",
            )
    result = await deliver_bounded()
    if not result.delivered and coordinator_action is not None:
        # The hook journals its own failures; a raising hook must
        # never alter the already-durable delivery outcome.
        with suppress(Exception):
            coordinator_action(project_key, event, result)
    return result


__all__ = [
    "ClaimedWake",
    "StartHeadIfSafe",
    "claim_for_delivery",
    "deliver_with_coordinator_actions",
]
