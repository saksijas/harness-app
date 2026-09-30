"""INFRA-393 Slice 3 (S3): :func:`reviewer_delivery_preflight.claim_for_delivery`.

Unit-tests the extracted preflight directly, against a minimal FAKE
``ChannelStore`` that returns canned :class:`WakeRegistration` values --
the mapping from ``register_wake`` state to a terminal
``QueueDeliveryResult`` (or a :class:`ClaimedWake`) is pure, so this
proves it in isolation from ``CodexQueueDelivery``/``CodexMerger``.
``tests/test_codex_queue.py`` (green, unmodified by this slice) is the
existing end-to-end proof that ``CodexQueueDelivery`` calling THIS
exact function is behavior-identical to before the move.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.codex_merger import WakeRegistration
from hermes_orchestrator.codex_queue import CANDIDATE_QUEUED, QueueDeliveryResult
from hermes_orchestrator.manifests import (
    MANIFEST_VERSION,
    CandidateManifest,
    wake_event_for,
    write_manifest,
)
from hermes_orchestrator.reviewer_delivery_preflight import (
    ClaimedWake,
    claim_for_delivery,
)
from hermes_orchestrator.role_packages import ProvenanceBlocker

CANDIDATE = "1" * 40
BASE = "2" * 40
PROJECT = "demo"


def candidate_manifest(event_id: str = "evt-1") -> CandidateManifest:
    return CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id=event_id,
        status="FABLE_READY",
        candidate_sha=CANDIDATE,
        base_sha=BASE,
        branch="feature/eng-9",
        linear_issues=("ENG-9",),
        changed_files=("src/app.py",),
        verification=(("uv run pytest -q", "142 passed"),),
        blockers=(),
        created_at="2026-08-28T12:00:00+00:00",
    )


@pytest.fixture
def manifest_root(tmp_path: Path) -> Path:
    root = tmp_path / "manifests"
    root.mkdir()
    return root


@pytest.fixture
def event(manifest_root: Path) -> Any:
    manifest = candidate_manifest()
    path = manifest_root / "evt-1.json"
    write_manifest(manifest_root, manifest, head_sha=CANDIDATE)
    return wake_event_for(manifest, path)


class FakeChannels:
    """A minimal fake ``ChannelStore`` -- only ``register_wake`` is a
    real collaborator here; the other protocol methods raise if ever
    reached by a test that did not expect them, so a test's own
    assertions about which methods run stay honest.
    """

    def __init__(self, registration: WakeRegistration) -> None:
        self.registration = registration
        self.attempt_failed_calls: list[tuple[str, bool]] = []

    def register_wake(self, project_key, event, *, manifest, pinned_binding=None):
        return self.registration

    def record_wake_attempt_failed(
        self, project_key, event_id, *, claim_token, attempted=True
    ):
        # INFRA-431: ``attempted`` is part of the protocol, so the double
        # takes it and records it. ``_publication_refusal`` releases
        # under ``suppress(Exception)``, so a double whose signature has
        # drifted would swallow the ``TypeError`` and silently skip the
        # release instead of failing a test.
        self.attempt_failed_calls.append((event_id, attempted))

    def record_wake_publication_refused(self, *a, **k):
        raise AssertionError("no publisher wired in this test")

    def record_delivery_failure(self, *a, **k):
        raise NotImplementedError

    def record_wake_delivery_success(self, *a, **k):
        raise NotImplementedError

    def record_wake_dispatch(self, *a, **k):
        raise NotImplementedError

    def wake_dispatch(self, *a, **k):
        raise NotImplementedError

    def clear_wake_dispatch(self, *a, **k):
        raise NotImplementedError

    def ci_repair_wake(self, *a, **k):
        raise NotImplementedError

    def claim_ci_repair_delivery(self, *a, **k):
        raise NotImplementedError

    def mark_ci_repair_delivered(self, *a, **k):
        raise NotImplementedError

    def record_ci_repair_attempt_failed(self, *a, **k):
        raise NotImplementedError

    def record_ci_repair_dispatch(self, *a, **k):
        raise NotImplementedError

    def clear_ci_repair_dispatch(self, *a, **k):
        raise NotImplementedError


READY = WakeRegistration(
    state="pending",
    channel_state="ready",
    thread_id="thread-1",
    generation=3,
    claim_token="token-1",
)


@pytest.mark.asyncio
async def test_ready_registration_returns_a_claimed_wake(
    manifest_root: Path, event: Any
) -> None:
    channels = FakeChannels(READY)

    result = await claim_for_delivery(
        PROJECT, event, channels=channels, manifest_root=manifest_root
    )

    assert result == ClaimedWake(
        thread_id="thread-1", generation=3, claim_token="token-1"
    )


@pytest.mark.asyncio
async def test_manifest_invalid_when_the_manifest_is_missing(
    tmp_path: Path, event: Any
) -> None:
    channels = FakeChannels(READY)
    empty_root = tmp_path / "empty"
    empty_root.mkdir()

    result = await claim_for_delivery(
        PROJECT, event, channels=channels, manifest_root=empty_root
    )

    assert isinstance(result, QueueDeliveryResult)
    assert result.delivered is False
    assert result.reason == "manifest_invalid"


@pytest.mark.asyncio
async def test_provenance_blocker_refuses_before_register_wake(
    manifest_root: Path, event: Any
) -> None:
    channels = FakeChannels(READY)
    blocker = ProvenanceBlocker(
        reason_code="implementer_provenance_partial",
        project_key=PROJECT,
        issue_id=event.issue_id,
        candidate_sha=event.candidate_sha,
        capture_state="partial",
        missing_fields=("implementer_seat_id",),
    )

    result = await claim_for_delivery(
        PROJECT,
        event,
        channels=channels,
        manifest_root=manifest_root,
        provenance_gate=lambda **kwargs: blocker,
    )

    assert isinstance(result, QueueDeliveryResult)
    assert result.reason == "implementer_provenance_partial"


@pytest.mark.parametrize(
    "state,expected_reason",
    [
        ("conflict", "event_conflict"),
        ("binding_mismatch", "binding_mismatch"),
        ("queued", CANDIDATE_QUEUED),
        ("graph_blocked", "graph_blocked"),
        ("system_held", "system_held"),
        ("project_paused", "project_paused"),
        ("pending_elsewhere", "duplicate_pending"),
        ("deferred", "candidate_deferred"),
        ("rejected", "candidate_rejected"),
        ("publication_refused", "candidate_publication_refused"),
        ("in_flight", "delivery_in_flight"),
        ("project_decommissioned", "project_decommissioned"),
    ],
)
@pytest.mark.asyncio
async def test_terminal_registration_states_map_to_their_reason(
    manifest_root: Path, event: Any, state: str, expected_reason: str
) -> None:
    registration = WakeRegistration(
        state=state, channel_state=None, thread_id=None, generation=None
    )
    channels = FakeChannels(registration)

    result = await claim_for_delivery(
        PROJECT, event, channels=channels, manifest_root=manifest_root
    )

    assert isinstance(result, QueueDeliveryResult)
    assert result.delivered is False
    assert result.reason == expected_reason


@pytest.mark.asyncio
async def test_channel_unavailable_when_not_ready(
    manifest_root: Path, event: Any
) -> None:
    registration = WakeRegistration(
        state="pending",
        channel_state="configuring",
        thread_id=None,
        generation=None,
        claim_token=None,
    )
    channels = FakeChannels(registration)

    result = await claim_for_delivery(
        PROJECT, event, channels=channels, manifest_root=manifest_root
    )

    assert isinstance(result, QueueDeliveryResult)
    assert result.reason == "channel_unavailable"


@pytest.mark.asyncio
async def test_duplicate_delivered_without_start_head_if_safe(
    manifest_root: Path, event: Any
) -> None:
    registration = WakeRegistration(
        state="delivered", channel_state="ready", thread_id="thread-1", generation=1
    )
    channels = FakeChannels(registration)

    result = await claim_for_delivery(
        PROJECT,
        event,
        channels=channels,
        manifest_root=manifest_root,
        start_head_if_safe=None,
    )

    assert isinstance(result, QueueDeliveryResult)
    assert result.delivered is True
    assert result.reason == "duplicate_delivered"
    assert result.started is False
    assert result.policy_applied is False


@dataclass(frozen=True, slots=True)
class _FakeThreadState:
    kind: str
    turn_id: str | None = None


@dataclass(frozen=True, slots=True)
class _FakePolicyStart:
    started: bool
    policy_applied: bool
    sandbox: str | None
    reason: str


@pytest.mark.asyncio
async def test_duplicate_delivered_consults_start_head_if_safe_when_given(
    manifest_root: Path, event: Any
) -> None:
    registration = WakeRegistration(
        state="delivered", channel_state="ready", thread_id="thread-1", generation=1
    )
    channels = FakeChannels(registration)
    calls: list[tuple[str, str, str]] = []

    async def start_head_if_safe(project_key: str, event_id: str, thread_id: str):
        calls.append((project_key, event_id, thread_id))
        return _FakeThreadState("idle"), _FakePolicyStart(
            started=True,
            policy_applied=True,
            sandbox="workspace-write",
            reason="started",
        )

    result = await claim_for_delivery(
        PROJECT,
        event,
        channels=channels,
        manifest_root=manifest_root,
        start_head_if_safe=start_head_if_safe,
    )

    assert calls == [(PROJECT, event.event_id, "thread-1")]
    assert result.delivered is True
    assert result.started is True
    assert result.policy_applied is True
    assert result.policy_sandbox == "workspace-write"


@pytest.mark.asyncio
async def test_predecessor_ambiguous_carries_a_detail(
    manifest_root: Path, event: Any
) -> None:
    from hermes_orchestrator.transport_state import (
        WAKE_REGISTRATION_PREDECESSOR_AMBIGUOUS,
    )

    registration = replace(
        WakeRegistration(
            state=WAKE_REGISTRATION_PREDECESSOR_AMBIGUOUS,
            channel_state=None,
            thread_id=None,
            generation=None,
        ),
        blocked_by="evt-0",
    )
    channels = FakeChannels(registration)

    result = await claim_for_delivery(
        PROJECT, event, channels=channels, manifest_root=manifest_root
    )

    assert result.reason == WAKE_REGISTRATION_PREDECESSOR_AMBIGUOUS
    assert result.detail is not None
    assert "evt-0" in result.detail


# --------------------------------------------------------------------------
# INFRA-455: the readable pull-request body is rendered HERE, at the one
# place ``publication_content`` is called, from facts a narrator read for
# this candidate. The narrator is the only fallible part; these two tests
# prove which text reaches ``PublicationPort.ensure`` in each case.
# --------------------------------------------------------------------------


class _RecordingPublisher:
    """A FAKE publication port (never GitHub): records the exact title
    and body it was handed and reports the publication as published."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def ensure(self, project_key: str, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return replace(_PUBLISHED)


@dataclass(frozen=True)
class _Outcome:
    state: str
    reason: str | None = None


_PUBLISHED = _Outcome(state="published")


@pytest.mark.asyncio
async def test_a_narrator_that_raises_publishes_the_prior_text(
    manifest_root: Path, event: Any
) -> None:
    """Acceptance (4): the node lookup and the git read live in the
    narrator, so a narrator that raises for ANY reason costs only the
    readable body -- the publication still goes out, with exactly the
    pre-INFRA-455 text, and the wake is still claimed."""

    channels = FakeChannels(READY)
    publisher = _RecordingPublisher()

    def exploding_narrator(project_key: str, wake: Any, manifest: Any) -> Any:
        raise RuntimeError("the work-graph read and the git log both failed")

    result = await claim_for_delivery(
        PROJECT,
        event,
        channels=channels,
        manifest_root=manifest_root,
        publisher=publisher,
        publication_target=lambda key: ("j-paterson/demo", "main"),
        publication_narrator=exploding_narrator,
    )

    assert result == ClaimedWake(
        thread_id="thread-1", generation=3, claim_token="token-1"
    )
    assert channels.attempt_failed_calls == []
    assert len(publisher.calls) == 1
    assert publisher.calls[0]["title"] == f"ENG-9: candidate {CANDIDATE[:12]}"
    assert publisher.calls[0]["body"] == (
        "Automated candidate submission for ENG-9.\n\n"
        f"event: {event.event_id}\n"
        f"candidate: {CANDIDATE}\n"
        f"base: {BASE}\n"
    )


@pytest.mark.asyncio
async def test_a_narrator_that_reads_publishes_the_readable_text(
    manifest_root: Path, event: Any
) -> None:
    """Acceptance (1): the same call, with a narrator that could read,
    hands the publisher the descriptive title and the four sections --
    and the publication identity it is claimed under
    (``head_ref``/``head_sha``/``base_ref``) is unchanged either way."""

    from hermes_orchestrator.publication_narrative import PublicationNarrative

    channels = FakeChannels(READY)
    publisher = _RecordingPublisher()

    result = await claim_for_delivery(
        PROJECT,
        event,
        channels=channels,
        manifest_root=manifest_root,
        publisher=publisher,
        publication_target=lambda key: ("j-paterson/demo", "main"),
        publication_narrator=lambda key, wake, manifest: PublicationNarrative(
            issue_title="Bound worker memory must be measured, not assumed",
            commits=(("ENG-9: measure bound worker memory", ""),),
            issue_base_url="https://linear.app/jo-solutions/issue",
        ),
    )

    assert isinstance(result, ClaimedWake)
    call = publisher.calls[0]
    assert call["title"] == (
        "ENG-9: Bound worker memory must be measured, not assumed"
    )
    assert "## What changed" in call["body"]
    assert "- measure bound worker memory" in call["body"]
    assert "## Files" in call["body"]
    assert "## Verification" in call["body"]
    assert "<details><summary>Harness identity</summary>" in call["body"]
    # Identity, unchanged by any of this (INFRA-381).
    assert call["repository"] == "j-paterson/demo"
    assert call["head_ref"] == "feature/eng-9"
    assert call["head_sha"] == CANDIDATE
    assert call["base_ref"] == "main"
    assert call["first_event_id"] == event.event_id


# --------------------------------------------------------------------------
# INFRA-455: the SECOND production entry point into ``claim_for_delivery``.
# ``MergerTurnService.publication_still_waits`` runs the INFRA-404
# publication-only walk (reached from ``_publication_first`` and from the
# catch-up pass, BEFORE any reviewer session opens), and since only one
# candidate pull request may be open at a time that walk is the STEADY
# STATE publisher for a queued candidate. ``github.py`` never overwrites a
# body on reuse, so whichever path publishes first fixes the text forever:
# the narrator has to reach this path too, or most pull requests keep the
# pre-INFRA-455 body permanently.
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_publication_only_walk_publishes_the_readable_text(
    manifest_root: Path, event: Any
) -> None:
    """The free :func:`publish_pending` renders the SAME readable body as
    ``deliver``: it is one of the two production entry points into
    ``claim_for_delivery`` and it is the one that publishes in the steady
    state."""

    from hermes_orchestrator.publication_narrative import PublicationNarrative
    from hermes_orchestrator.reviewer_delivery_preflight import publish_pending

    channels = FakeChannels(READY)
    publisher = _RecordingPublisher()

    result = await publish_pending(
        PROJECT,
        event,
        channels=channels,
        manifest_root=manifest_root,
        publisher=publisher,
        publication_target=lambda key: ("j-paterson/demo", "main"),
        publication_narrator=lambda key, wake, manifest: PublicationNarrative(
            issue_title="Bound worker memory must be measured, not assumed",
            commits=(("ENG-9: measure bound worker memory", ""),),
            issue_base_url="https://linear.app/jo-solutions/issue",
        ),
    )

    # The claim is handed straight back (INFRA-404): published, pending.
    # INFRA-431: a publication hand-back is a real attempt (only the
    # slot-occupied hand-back counts none), so the double records True.
    assert result is None
    assert channels.attempt_failed_calls == [(event.event_id, True)]
    call = publisher.calls[0]
    assert call["title"] == (
        "ENG-9: Bound worker memory must be measured, not assumed"
    )
    assert "## What changed" in call["body"]
    assert "- measure bound worker memory" in call["body"]
    assert f"ENG-9: candidate {CANDIDATE[:12]}" != call["title"]


@pytest.mark.asyncio
async def test_publishes_pending_forwards_its_own_narrator(
    manifest_root: Path, event: Any
) -> None:
    """The shared ``PublishesPending.publish_pending`` method -- what
    ``publication_still_waits`` actually calls on BOTH deliverers --
    forwards the ``_publication_narrator`` both deliverers already
    store."""

    from hermes_orchestrator.publication_narrative import PublicationNarrative
    from hermes_orchestrator.reviewer_delivery_preflight import PublishesPending

    publisher = _RecordingPublisher()

    class _Delivery(PublishesPending):
        def __init__(self) -> None:
            self._channels = FakeChannels(READY)
            self._manifest_root = manifest_root
            self._provenance_gate = None
            self._publisher = publisher
            self._publication_target = lambda key: ("j-paterson/demo", "main")
            self._publication_narrator = lambda key, wake, manifest: (
                PublicationNarrative(
                    issue_title="Bound worker memory must be measured",
                    commits=(("ENG-9: measure bound worker memory", ""),),
                )
            )

    assert await _Delivery().publish_pending(PROJECT, event) is None
    assert publisher.calls[0]["title"] == (
        "ENG-9: Bound worker memory must be measured"
    )


@pytest.mark.asyncio
async def test_a_deliverer_without_a_narrator_still_publishes(
    manifest_root: Path, event: Any
) -> None:
    """``_publication_narrator`` is optional on the protocol: a delivery
    adapter that never set it publishes the prior text rather than
    raising ``AttributeError`` on the publication path."""

    from hermes_orchestrator.reviewer_delivery_preflight import PublishesPending

    publisher = _RecordingPublisher()

    class _Delivery(PublishesPending):
        def __init__(self) -> None:
            self._channels = FakeChannels(READY)
            self._manifest_root = manifest_root
            self._provenance_gate = None
            self._publisher = publisher
            self._publication_target = lambda key: ("j-paterson/demo", "main")

    assert await _Delivery().publish_pending(PROJECT, event) is None
    assert publisher.calls[0]["title"] == f"ENG-9: candidate {CANDIDATE[:12]}"


@pytest.mark.asyncio
async def test_a_render_that_raises_publishes_the_prior_text(
    manifest_root: Path, event: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """Acceptance (4) BY CONSTRUCTION, not by argument: the render is the
    other new step on the publication path, and
    ``deliver_with_coordinator_actions`` -> ``deliver_bounded()`` has no
    guard above it, so a raise there would escape to the tick -- the one
    unacceptable outcome for a path that must never fail over
    formatting. A narrative the renderer cannot consume costs the
    readable body and nothing else."""

    from hermes_orchestrator.publication_narrative import PublicationNarrative

    channels = FakeChannels(READY)
    publisher = _RecordingPublisher()

    with caplog.at_level(
        logging.WARNING, logger="hermes_orchestrator.reviewer_delivery_preflight"
    ):
        result = await claim_for_delivery(
            PROJECT,
            event,
            channels=channels,
            manifest_root=manifest_root,
            publisher=publisher,
            publication_target=lambda key: ("j-paterson/demo", "main"),
            # A narrator built in-process (a future one, or a test double)
            # whose commits are not ``(subject, body)`` pairs: the
            # renderer's unpacking raises ``ValueError``.
            publication_narrator=lambda key, wake, manifest: (
                PublicationNarrative(
                    commits=(("only-a-subject",),),  # type: ignore[arg-type]
                )
            ),
        )

    assert isinstance(result, ClaimedWake)
    # A silent degradation with no log is undetectable.
    assert [record.getMessage() for record in caplog.records] == [
        f"publication render failed for {event.event_id}: falling back to "
        f"the prior text (project={PROJECT})"
    ]
    assert publisher.calls[0]["title"] == f"ENG-9: candidate {CANDIDATE[:12]}"
    assert publisher.calls[0]["body"] == (
        "Automated candidate submission for ENG-9.\n\n"
        f"event: {event.event_id}\n"
        f"candidate: {CANDIDATE}\n"
        f"base: {BASE}\n"
    )


@pytest.mark.asyncio
async def test_the_render_guard_does_not_swallow_a_base_exception(
    manifest_root: Path, event: Any
) -> None:
    """The guard is ``except Exception``, deliberately:
    ``asyncio.CancelledError``, ``KeyboardInterrupt`` and ``SystemExit``
    are ``BaseException`` subclasses and must still reach the tick that
    asked for them."""

    channels = FakeChannels(READY)
    publisher = _RecordingPublisher()

    class _Interrupting(str):
        """A commit body whose read raises a ``BaseException`` from
        inside the render itself."""

        def splitlines(self, keepends: bool = False) -> list[str]:
            raise KeyboardInterrupt("the operator pressed ctrl-c")

    from hermes_orchestrator.publication_narrative import PublicationNarrative

    def narrator(key: str, wake: Any, manifest: Any) -> Any:
        return PublicationNarrative(
            commits=(
                ("ENG-9: measure bound worker memory", _Interrupting("body")),
            ),
        )

    with pytest.raises(KeyboardInterrupt):
        await claim_for_delivery(
            PROJECT,
            event,
            channels=channels,
            manifest_root=manifest_root,
            publisher=publisher,
            publication_target=lambda key: ("j-paterson/demo", "main"),
            publication_narrator=narrator,
        )
    assert publisher.calls == []


@dataclass(frozen=True)
class _PendingOutcome:
    state: str
    reason: str
    occupied_heads: tuple[Any, ...] = ()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "attempted"),
    [
        (
            "foreign_pull_request_at_head: #3808 (open, by j-paterson) is at "
            "this exact head and base but the Harness did not open it; clear: "
            "close #3808 on GitHub, or candidate-withdraw this candidate",
            False,
        ),
        ("open_pull_request_occupied", False),
        ("pull_request_already_exists_unresolved", True),
    ],
    ids=["foreign-at-head", "slot-occupied", "unresolved"],
)
async def test_a_publication_wait_counts_no_attempt_but_a_failure_does(
    manifest_root: Path, event: Any, reason: str, attempted: bool
) -> None:
    """INFRA-532 B1: a foreign pull request at the exact head is a WAIT
    (like the occupied slot), so its hand-back counts no attempt and
    ``candidate-withdraw`` (``attempts = 0`` only) stays available."""

    from hermes_orchestrator.reviewer_delivery_preflight import publish_pending

    class _Waiting:
        def ensure(self, project_key: str, **kwargs: Any) -> Any:
            return _PendingOutcome(state="pending", reason=reason)

    channels = FakeChannels(READY)

    result = await publish_pending(
        PROJECT,
        event,
        channels=channels,
        manifest_root=manifest_root,
        publisher=_Waiting(),
        publication_target=lambda key: ("j-paterson/demo", "main"),
    )

    assert result is not None
    assert result.reason == f"publication_pending:{reason}"
    assert channels.attempt_failed_calls == [(event.event_id, attempted)]
