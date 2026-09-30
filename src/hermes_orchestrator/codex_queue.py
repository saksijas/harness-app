"""Argv-safe local delivery of typed wake events to the Merger queue."""

from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import signal
import sqlite3
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from hermes_orchestrator.circleci import sanitize_text
from hermes_orchestrator.codex_merger import (
    SANDBOX_MODE,
    AdmissionProof,
    CiRepairWake,
    ReviewerChannel,
    StaleCiRepairClaim,
    WakeDispatch,
    WakeRegistration,
    parse_admission_moment,
    wake_input_digest,
)
from hermes_orchestrator.codex_ponytail_guard import session_guard_config
from hermes_orchestrator.codex_rpc import MISSING_OWNER_ADAPTER
from hermes_orchestrator.host_boot import read_host_boot_time
from hermes_orchestrator.manifests import (
    WAKE_STATUSES as WAKE_STATUSES,
)
from hermes_orchestrator.manifests import (
    CandidateManifest,
    ManifestSnapshot,
)
from hermes_orchestrator.manifests import (
    WakeEvent as WakeEvent,
)
from hermes_orchestrator.processes import ProcessRegistry, register_spawned
from hermes_orchestrator.publication_narrative import (
    PublicationNarrative,
    PublicationNarrator,
    candidate_pull_request_title,
)
from hermes_orchestrator.pull_request_publication import (
    PublicationOutcome,
)
from hermes_orchestrator.reviewer_delivery_preflight import (
    ClaimedWake,
    PublishesPending,
    claim_for_delivery,
    deliver_with_coordinator_actions,
)
from hermes_orchestrator.reviewer_seat_port import ReviewerSeatPort
from hermes_orchestrator.role_packages import (
    ProvenanceBlocker,
)
from hermes_orchestrator.transport_state import (
    WAKE_ADMISSION_IDENTITY_AMBIGUOUS,
)

CODEX_QUEUE_BINARY = "/Applications/Codex.app/Contents/Resources/codex"

#: Delivery reason for a candidate held behind the one-at-a-time reviewer
#: gate (INFRA-221). Not a failure: the candidate is durably queued in
#: ``wake_deliveries`` and is released and woken by the same delivery path
#: once the current candidate's verdict settles.
CANDIDATE_QUEUED = "candidate_queued"

#: INFRA-223: the observed blocker was exactly this -- ``codex queue
#: --thread`` persisted the envelope for the idle pinned Sol thread, but
#: the queued turn never started. These are the App Server methods the
#: bounded start below uses, and the only ones it is allowed to use.
THREAD_QUEUE_LIST = "thread/queue/list"
THREAD_TURNS_LIST = "thread/turns/list"
THREAD_ITEMS_LIST = "thread/items/list"
#: Page size for the exactly-once dispatch probe's turn listing.
_DISPATCH_PROBE_TURNS = 25
#: Hard cap on pages per listing the probe will follow before declaring
#: the history unverifiable (never "absent").
_DISPATCH_PROBE_MAX_PAGES = 200
_MALFORMED_CURSOR: Any = object()
#: Turn fields that may carry a creation timestamp (ISO-8601), consulted
#: only to stop paginating once every remaining turn predates the receipt.
_TURN_TIMESTAMP_FIELDS = ("createdAt", "created_at", "startedAt", "started_at")


def _next_cursor(page: dict[str, Any]) -> Any:
    """The page's continuation cursor: ``None`` when the listing is
    complete, the cursor string to continue, or ``_MALFORMED_CURSOR`` for
    a present-but-invalid value (a cursor gap the caller must fail on)."""

    if "nextCursor" not in page:
        return None
    cursor = page.get("nextCursor")
    if cursor is None or cursor == "":
        return None
    if not isinstance(cursor, str):
        return _MALFORMED_CURSOR
    return cursor


def _turn_predates(turn: dict[str, Any], dispatched_at: str | None) -> bool:
    """True only when the turn carries a parseable, aware timestamp
    strictly older than the dispatch receipt; anything unparseable never
    short-circuits the scan."""

    receipt = parse_admission_moment(dispatched_at)
    if receipt is None:
        return False
    moment = parse_admission_moment(_turn_timestamp(turn))
    if moment is None:
        return False
    return moment < receipt


class _InvalidTimestamp:
    """Sentinel: a temporal field is PRESENT but not a usable string
    (a number, an object, ``null``, an empty string). Sol 1eab7d17 C01:
    present-but-invalid metadata is uncertainty about THIS item and
    must never be discarded as if the field were absent -- in
    particular it never falls back to a turn's creation time."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "<invalid timestamp>"


_INVALID_TIMESTAMP = _InvalidTimestamp()

#: A raw temporal read: the string carried, ``None`` when NO timestamp
#: field is present at all, or :data:`_INVALID_TIMESTAMP` when one is
#: present but unusable.
_TimestampRead = str | _InvalidTimestamp | None


def _read_timestamp(record: dict[str, Any]) -> _TimestampRead:
    """The first timestamp field ``record`` carries (``createdAt`` /
    ``created_at`` / ``startedAt`` / ``started_at``): its string value,
    :data:`_INVALID_TIMESTAMP` when the first such field present holds
    anything but a non-empty string, or ``None`` when none is present.
    A malformed STRING is returned as-is -- :func:`parse_admission_moment`
    rejects it -- so both shapes of bad evidence end up uncertain."""

    for field in _TURN_TIMESTAMP_FIELDS:
        if field in record:
            value = record[field]
            if isinstance(value, str) and value:
                return value
            return _INVALID_TIMESTAMP
    return None


def _turn_timestamp(turn: dict[str, Any]) -> _TimestampRead:
    """The creation timestamp a turn carries (see :func:`_read_timestamp`)
    -- the raw value :class:`AdmissionProof` stores as
    ``turn_created_at`` (INFRA-303 Gap 2) when it is a string."""

    return _read_timestamp(turn)


def _entry_timestamp(entry: dict[str, Any]) -> _TimestampRead:
    """The timestamp carried by one ``thread/items/list`` entry
    (INFRA-301 item 1) -- read on the entry itself and, only when the
    entry carries NO timestamp field at all, on its nested ``item``
    (the App Server does not document a fixed location). A
    present-but-invalid value at either level is
    :data:`_INVALID_TIMESTAMP`, never skipped."""

    stamp = _read_timestamp(entry)
    if stamp is not None:
        return stamp
    item = entry.get("item")
    if isinstance(item, dict):
        return _read_timestamp(item)
    return None


def _item_timestamp(item: dict[str, Any]) -> _TimestampRead:
    """The timestamp a delivery-queue item carries on itself -- the
    queue receipt's own admission time (Sol C02); see
    :func:`_read_timestamp` for the absent/invalid distinction."""

    return _read_timestamp(item)


def _admission_verdict(
    item_stamp: _TimestampRead,
    turn_stamp: _TimestampRead,
    dispatched_at: str | None,
) -> Literal["admitted", "predates", "uncertain"]:
    """Whether an exact-text downstream item was admitted AFTER the
    dispatch receipt (Sol C02; Sol 1eab7d17 C01). The item's own
    timestamp is authoritative whenever the item CARRIES a temporal
    field: parseable and aware and at or after the dispatch ->
    ``"admitted"``; parseable and aware but earlier -> ``"predates"``
    (an earlier attempt's item); present but invalid or unparseable ->
    ``"uncertain"`` -- never a fallback to the turn. Only an item with
    NO temporal field at all falls back to its turn's creation time,
    which proves admission only when the turn itself was created at or
    after the dispatch -- a steer into an older turn cannot be dated
    that way, so it is ``"uncertain"``. An unparseable dispatch receipt
    is always ``"uncertain"``."""

    dispatched = parse_admission_moment(dispatched_at)
    if dispatched is None:
        return "uncertain"
    if item_stamp is not None:
        moment = parse_admission_moment(item_stamp)
        if moment is None:
            return "uncertain"
        return "admitted" if moment >= dispatched else "predates"
    if turn_stamp is None:
        return "uncertain"
    created = parse_admission_moment(turn_stamp)
    if created is None or created < dispatched:
        return "uncertain"
    return "admitted"


#: Turn statuses the App Server reports for a turn that has ENDED -- the
#: only statuses that authoritatively prove the thread idle (Sol
#: 1eab7d17 C02). ``inProgress`` is the live status; anything else
#: (missing, null, non-string, or an unrecognized value) is uncertainty
#: and classifies as ``"active"`` -- never started over, never
#: interrupted.
_IDLE_TURN_STATUSES = frozenset({"completed", "interrupted", "failed"})


#: Fixed tolerance a bounded connection close may add past the single
#: admission deadline (Sol C04) -- cleanup, never a second budget.
_ADMISSION_CLEANUP_SECONDS = 0.5


#: INFRA-380: the owner-only delivery reasons for two transient, never
#: fatal-to-the-queue owner states, distinguished from a genuine
#: exact-turn ambiguity (``admission_uncertain``) so a channel-scoped
#: recovery can retry them without filing a per-candidate operator
#: decision. An unreadable snapshot (the parser returned ``None``, or
#: any other read failure/expiry) -- never proof of anything, retried
#: exactly like ``admission_uncertain`` was before, but distinguishable
#: from it.
OWNER_UNREADABLE = "owner_unreadable"
#: A readable snapshot whose ONLY defect is an unattributable
#: desktop-local optimistic entry (``ThreadTranscript.
#: unidentified_entries``) while the runtime is idle and no request is
#: queued: never delivery proof (an id-less entry never is) and never
#: grounds for a fresh start either -- refused distinctly so a retry
#: after the desktop clears the entry can proceed without a decision.
OWNER_STALE_ENTRY = "owner_stale_entry"

#: INFRA-380 packet 5: a DURABLE identity ambiguity in the owner
#: transcript's exact-text evidence, distinguished from
#: ``admission_uncertain``'s transient admission-visibility gaps
#: (deadline exhaustion mid-attempt, a per-item/turn timestamp that is
#: momentarily unparseable, a retained receipt whose landing is not yet
#: visible). Every shape below repeats identically on every retry and
#: restart because the SAME native evidence is re-read each time, so it
#: can never self-resolve the way ``admission_uncertain`` does -- it
#: stamps the channel's ``record_delivery_failure`` exactly like
#: ``OWNER_UNREADABLE``/``OWNER_STALE_ENTRY`` so channel-scoped recovery
#: sees the streak, but the wake itself stays pending (never resent,
#: never discarded -- the possibly-live input might still land). The
#: four shapes, named in ``QueueDeliveryResult.detail``/the
#: ``wake_admission.retry_pending`` journal entry:
#:
#: - more than one exact-text turn is simultaneously relevant (a live
#:   turn plus an ended one the retained receipt also reaches, or two
#:   live turns);
#: - an exact-text turn (live or ended) that a retained receipt cannot
#:   bind a proof to at all -- no receipt to bind it to, or the item/
#:   turn evidence itself will never qualify;
#: - more than one ended exact-text turn lands in the receipt's window;
#: - an exact-text item carrying no item id, or one the native snapshot
#:   attributes to another task's turn (:meth:`CodexQueueDelivery.
#:   _owner_evidence_defect`).
#: Defined in ``transport_state`` (the leaf vocabulary module) so
#: ``codex_merger`` -- which this module imports -- can read the same
#: literal for its predecessor fence (INFRA-380 correction 9f9842ef
#: packet 2, ``codex_merger._ambiguous_predecessor``).
ADMISSION_IDENTITY_AMBIGUOUS = WAKE_ADMISSION_IDENTITY_AMBIGUOUS


def owner_transcript_is_current(transcript: Any, thread_id: str) -> bool:
    """The exact delivery-time readability predicate (INFRA-380 F1),
    extracted from :meth:`CodexQueueDelivery._read_owner_transcript` so
    channel-scoped owner-snapshot recovery (``MergerSession._attempt_
    owner_snapshot_recovery``) can apply the SAME test to its own
    pre-refresh and post-refresh reads rather than a re-implemented
    (and possibly weaker) copy. ``True`` only when ``transcript`` is a
    readable, current, verifiable snapshot of ``thread_id`` -- this
    alone is never proof of anything else about the snapshot's
    contents (idleness, queued input, ...); callers decide that."""

    return (
        transcript is not None
        and transcript.thread_id == thread_id
        and transcript.newest_loaded
        and getattr(transcript, "queue_verifiable", True)
    )


class _DeadlineExpired(Exception):
    """The single admission deadline (Sol C04) ran out mid-attempt."""


class _AdmissionDeadline:
    """One monotonic deadline for one admission attempt (Sol C04):
    every connect, scan, page, poll and bounded cleanup of the attempt
    is given only what remains of it, never its own full timeout."""

    __slots__ = ("_expires_at", "_monotonic")

    def __init__(self, monotonic: Callable[[], float], budget: float) -> None:
        self._monotonic = monotonic
        self._expires_at = monotonic() + budget

    def remaining(self) -> float:
        return self._expires_at - self._monotonic()

    def expired(self) -> bool:
        return self.remaining() <= 0


THREAD_QUEUE_START = "thread/queue/start"

#: INFRA-223 recurrence (INFRA-227): starting the queued head is not
#: enough on its own -- a recovered turn can still be resumed by Codex
#: under a stale read-only/network-restricted sandbox. ``thread/resume``
#: is the same recoverable configuration path the persistent Merger
#: channel already uses (see ``codex_merger._load_persisted_thread``) to
#: reapply the primary Sol task's required write/network/no-prompt
#: policy, and it is sent on this same bounded connection immediately
#: before ``thread/queue/start`` so the queued turn never runs outside
#: that policy.
THREAD_RESUME = "thread/resume"

#: INFRA-301: stale-turn recovery through supported Codex task control
#: only -- the exact proven-stale turn is interrupted before the wake
#: is queued/steered into the same Reviewer task. Never used on a
#: genuinely active turn.
TURN_INTERRUPT = "turn/interrupt"

#: ``_invoke`` outcomes that PROVE the enqueue never happened (Sol C05;
#: Sol 1eab7d17 C04): only a process that never spawned. A non-zero or
#: signalled exit (a child killed after its queue write reports -9), a
#: timeout, and a post-spawn registration failure are NOT refusals --
#: the enqueue may have happened, so the receipt is retained and
#: reconciled. The ``codex queue`` CLI has no documented structured
#: refusal; if one is ever added it belongs here, nothing weaker.
_DEFINITIVE_QUEUE_REFUSALS = frozenset({"spawn_failed"})

ProcessFactory = Callable[..., Awaitable[asyncio.subprocess.Process]]


class QueueRpc(Protocol):
    """The short-lived App Server connection the bounded start needs."""

    async def start(self) -> None: ...

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]: ...

    async def close(self) -> None: ...


#: Builds one short-lived App Server connection. ``None`` means the caller
#: wired no connection, and the bounded start is simply not attempted.
RpcFactory = Callable[[], QueueRpc]

#: INFRA-301 audit journal: ``(project_key, event_type, correlation_id,
#: payload) -> None``. Best-effort -- a broken or unwired sink never
#: affects delivery (see :meth:`CodexQueueDelivery._emit`).
JournalSink = Callable[[str, str, str, dict[str, Any]], None]


def _queue_items(result: object) -> list[dict[str, Any]]:
    if not isinstance(result, dict):
        return []
    items = result.get("items")
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict)]


def _own_queue_head(result: object, event_id: str) -> str | None:
    """Return the head item id when the head is provably this wake's.

    The only identity used is one that is ALREADY durable: the wake's own
    event id, which :meth:`WakeEvent.render` writes into the queued
    envelope text as ``event=<event_id> generation=<n>``. Nothing weaker
    counts -- an empty queue, a head with no id, a head whose text is not
    exposed, or a head carrying someone else's event id all return
    ``None`` and nothing is started.
    """

    if not isinstance(result, dict):
        return None
    items = result.get("items")
    if not isinstance(items, list) or not items:
        return None
    head = items[0]
    if not isinstance(head, dict):
        return None
    item_id = head.get("id")
    text = head.get("text")
    if not isinstance(item_id, str) or not item_id:
        return None
    if not isinstance(text, str) or f" event={event_id} " not in text:
        return None
    return item_id


#: Bounds applied to the packet fields rendered into a CI-repair wake
#: message, matching ``ci_window._failure_packet``'s own bounds for the
#: exact fields it sanitizes at the same names (``required_correction``
#: at 400, ``evidence`` at 600) -- a stored packet is already sanitized
#: at these bounds, so re-applying them here is a defensive, idempotent
#: second pass, never a place a longer value could slip through.
_CI_REPAIR_FAILURE_LIMIT = 400
_CI_REPAIR_EVIDENCE_LIMIT = 600


def _render_ci_repair(project_key: str, wake: CiRepairWake, generation: int) -> str:
    """Render one CI-repair wake envelope for the exact generation invoked.

    Mirrors :meth:`~hermes_orchestrator.manifests.WakeEvent.render`'s own
    shape: bounded, sanitized free text, with the invoked channel
    generation named last.
    """

    failure = sanitize_text(wake.packet.required_correction, _CI_REPAIR_FAILURE_LIMIT)
    evidence = sanitize_text(wake.packet.evidence, _CI_REPAIR_EVIDENCE_LIMIT)
    return (
        f"CI_REPAIR_REQUIRED project={project_key} merge={wake.merge_sha} "
        f"pr={wake.pr_number} branch={wake.candidate_branch} "
        f"candidate={wake.candidate_sha} failure={failure} "
        f"evidence={evidence} event={ci_repair_event_id(wake)} "
        f"generation={generation}"
    )


def ci_repair_event_id(wake: CiRepairWake) -> str:
    """The envelope's ``event=`` token for one CI-repair wake: the same
    proof key ``_own_queue_head`` requires to bind a queued head to its
    exact envelope, so the bounded resume-and-start proof engages for
    CI-repair wakes exactly as it does for candidate wakes."""

    return f"ci-repair:{wake.merge_sha}"


class ProvenanceGate(Protocol):
    """INFRA-293: ``(project_key, issue_id, candidate_sha)`` -> the typed
    :class:`~hermes_orchestrator.role_packages.ProvenanceBlocker`, or
    ``None`` when the candidate's implementer provenance is complete."""

    def __call__(
        self, *, project_key: str, issue_id: str, candidate_sha: str
    ) -> ProvenanceBlocker | None: ...


class PublicationPort(Protocol):
    """INFRA-381: the ``PullRequestPublisher.ensure`` surface this
    delivery adapter depends on -- a Protocol, not a direct dependency on
    the concrete publisher, so a test double never needs the real
    journal/GitHub collaborators."""

    def ensure(
        self,
        project_key: str,
        *,
        repository: str,
        head_ref: str,
        head_sha: str,
        base_ref: str,
        first_event_id: str,
        title: str,
        body: str,
    ) -> PublicationOutcome: ...


#: INFRA-381: ``project_key -> (repository, integration_branch)`` -- the
#: two configured facts ``PublicationPort.ensure`` needs that live on
#: ``Settings.projects``, never on the manifest/wake identity itself.
#: Production wires ``lambda project_key: (settings.projects[project_key]
#: .github_repo, settings.projects[project_key].integration_branch)`` in
#: ``merge_flow.py``.
PublicationTarget = Callable[[str], tuple[str, str]]


#: INFRA-455 bounds, all of them so a hostile or merely enormous
#: candidate cannot produce an unusable pull request: a GitHub title is
#: hard-capped far above this, but a title nobody can read in a list is
#: no better than today's sha; and the live maximum ``changed_files`` is
#: 1459 entries, which nobody reads either.
_TITLE_LIMIT = 120
_SUBJECT_LIMIT = 120
_SUBJECT_COUNT = 30
_FILE_COUNT = 30
_BODY_LIMIT = 4000

#: INFRA-455 M2: the pieces the manifest schema leaves UNBOUNDED, and the
#: ceiling on the joined body. ``verification`` is unbounded in both count
#: and entry length (``manifests._validate`` requires only non-empty
#: strings) and a ``changed_files`` path is unbounded in length, so 40
#: entries of 5000+5000 characters rendered a body of ~300,000
#: characters. GitHub refuses a pull-request body over 65,536, that
#: ``GitHubError`` is caught by ``pull_request_publication.ensure`` and
#: becomes a retryable ``publication_pending``, and the publication then
#: retries FOREVER with no clearing command and no operator-visible
#: reason. Each section truncates with its own explicit marker; the total
#: is a last-resort ceiling for an input no per-section bound covers
#: (``linear_issues`` is unbounded in count and renders one link line
#: each), and above it the prior text -- bounded by construction --
#: publishes instead of a body GitHub will never accept.
#: INFRA-455: ``publication_content`` stays pure in the sense its
#: docstring means -- no journal, GitHub, git or database access -- but a
#: degradation nobody can observe is undetectable, so the one branch that
#: silently discards the readable body says so.
_LOG = logging.getLogger(__name__)

_VERIFICATION_COUNT = 30
_VERIFICATION_LIMIT = 200
_PATH_LIMIT = 200
_BODY_TOTAL_LIMIT = 60000

#: A commit subject carrying its own issue prefix (``INFRA-455: ...``),
#: matched ONCE so ``INFRA-455: INFRA-455: x`` keeps the second one --
#: that doubling is information about the commit, not noise to strip
#: greedily. Same id shape as ``remote/views.py``'s own.
_ISSUE_PREFIX = re.compile(r"^[A-Z][A-Z0-9]*-[0-9]+\s*:\s*")

#: Subjects that are not readable prose. Merge commits are already
#: excluded at the source (``git log --no-merges``); these catch the
#: rest, and anything caught here is simply not listed.
_UNREADABLE_SUBJECT = re.compile(
    r"^(fixup!|squash!|amend!|merge branch|merge pull request|"
    r"merge remote-tracking|merge commit)",
    re.IGNORECASE,
)
_PLACEHOLDER_SUBJECT = frozenset({"wip", "tmp", "temp", "todo", "notes", ""})

#: Commit-message trailers are not prose either: a candidate's first
#: commit body is very often nothing BUT these.
_TRAILER = re.compile(r"^[A-Za-z][A-Za-z-]*-(?:by|By):\s", re.IGNORECASE)

#: The four tokens that would break the folded identity block if they
#: appeared in borrowed prose. Neutralized, never dropped.
_FOLD_TOKEN = re.compile(r"<(/?)(details|summary)(>?)", re.IGNORECASE)

#: The OTHER way borrowed prose swallows the rest of the body: under
#: CommonMark (GitHub's renderer) an HTML block opened by ``<!--`` and
#: never closed by ``-->`` runs to the end of the document, so a single
#: bare ``<!--`` in a commit message would render ``## Files``,
#: ``## Verification`` and the entire folded identity block as nothing.
#: Neutralized, never dropped, exactly like the fold tokens.
_COMMENT_TOKEN = re.compile(r"<!--|-->")

#: The heading of the folded machine-identity block.
IDENTITY_SUMMARY = "<details><summary>Harness identity</summary>"


def publication_content(
    event: WakeEvent,
    manifest: CandidateManifest,
    narrative: PublicationNarrative | None = None,
) -> tuple[str, str]:
    """INFRA-381/INFRA-455: the pull-request title/body one candidate
    publication derives from its wake event, its manifest, and the
    readable facts its caller was able to read for it. A pure function
    (no journal/GitHub/git/database access) so a test can compute the
    exact identity ``PullPublicationJournal.claim`` binds a fresh row
    to, without duplicating this formatting inline.

    INFRA-455 changes what this renders, never what it identifies:
    publication identity is ``(project, repository, head_ref, head_sha,
    base_ref)`` and INFRA-381 already proves a different body for the
    same identity is not a conflict, so no caller and no stored row
    sees a behavior change.

    ``narrative`` absent, or carrying no readable commit subject at all,
    renders the pre-INFRA-455 title and body byte for byte: a
    publication is never failed, and never half-written, over
    formatting. See :mod:`hermes_orchestrator.publication_narrative` for
    where each field comes from and how each read degrades.
    """

    issues = ", ".join(manifest.linear_issues) or event.issue_id
    legacy = (
        candidate_pull_request_title(
            manifest.linear_issues or (event.issue_id,), manifest.candidate_sha
        ),
        f"Automated candidate submission for {issues}.\n\n"
        f"event: {event.event_id}\n"
        f"candidate: {manifest.candidate_sha}\n"
        f"base: {manifest.base_sha}\n",
    )
    if narrative is None:
        return legacy
    readable = [
        (subject, body)
        for subject, body in (
            (_readable_subject(subject), body)
            for subject, body in narrative.commits
        )
        if subject
    ]
    if not readable:
        return legacy

    told = narrative.issue_title.strip() if narrative.issue_title else ""
    headline = _bounded(_fold_safe(told) if told else readable[0][0], _TITLE_LIMIT)
    title = f"{issues}: {headline}"

    lines: list[str] = []
    # The discovered base is data (a ``work_nodes.deliverable`` the
    # operator wrote), and ``_LINEAR_BASE``'s ``[^\s/]+`` workspace
    # segment admits ``<``, so it gets the same treatment as every other
    # borrowed string rather than being trusted because it matched.
    base = _flat(narrative.issue_base_url, _PATH_LIMIT).rstrip("/")
    for issue in manifest.linear_issues or (event.issue_id,):
        lines.append(f"{issue}: {base}/{issue}" if base else issue)

    lines += ["", "## What changed", ""]
    lines += [f"- {subject}" for subject, _ in readable[:_SUBJECT_COUNT]]
    if len(readable) > _SUBJECT_COUNT:
        lines.append(f"- +{len(readable) - _SUBJECT_COUNT} more commits")
    lead = _readable_body(readable[0][1])
    if lead:
        lines += ["", _quoted(lead)]

    if manifest.changed_files:
        lines += ["", "## Files", ""]
        lines += [
            f"- {_flat(path, _PATH_LIMIT)}"
            for path in manifest.changed_files[:_FILE_COUNT]
        ]
        if len(manifest.changed_files) > _FILE_COUNT:
            lines.append(f"- +{len(manifest.changed_files) - _FILE_COUNT} more files")

    if manifest.verification:
        lines += ["", "## Verification", ""]
        lines += [
            f"- {_bounded(_fold_safe(command), _VERIFICATION_LIMIT)}: "
            f"{_bounded(_fold_safe(outcome), _VERIFICATION_LIMIT)}"
            for command, outcome in manifest.verification[:_VERIFICATION_COUNT]
        ]
        if len(manifest.verification) > _VERIFICATION_COUNT:
            lines.append(
                f"- +{len(manifest.verification) - _VERIFICATION_COUNT} "
                "more checks"
            )

    lines += [
        "",
        IDENTITY_SUMMARY,
        "",
        f"event: {event.event_id}",
        f"candidate: {manifest.candidate_sha}",
        f"base: {manifest.base_sha}",
    ]
    corrects = _corrected_candidate(manifest.correction_binding)
    if corrects:
        lines.append(corrects)
    lines += ["", "</details>", ""]
    body = "\n".join(lines)
    if len(body) > _BODY_TOTAL_LIMIT:
        _LOG.warning(
            "publication body for %s is %d characters, over the %d ceiling: "
            "publishing the prior text",
            event.event_id,
            len(body),
            _BODY_TOTAL_LIMIT,
        )
        return legacy
    return title, body


def _readable_subject(subject: str) -> str:
    """One commit subject as a prose bullet, or ``""`` when it is not
    prose at all (a fixup/squash marker, a merge, a WIP placeholder, or
    nothing but its own issue prefix)."""

    text = " ".join(subject.split())
    if not text or _UNREADABLE_SUBJECT.match(text):
        return ""
    text = _ISSUE_PREFIX.sub("", text, count=1).strip()
    if text.lower().strip(".:!") in _PLACEHOLDER_SUBJECT:
        return ""
    return _bounded(_fold_safe(text), _SUBJECT_LIMIT)


def _readable_body(body: str) -> str:
    """One commit body as quotable prose: trailer lines removed, fold
    tokens neutralized, bounded. ``""`` when nothing prose is left."""

    kept = [
        line.rstrip()
        for line in body.splitlines()
        if not _TRAILER.match(line.strip())
    ]
    text = "\n".join(kept).strip()
    if not text:
        return ""
    text = _fold_safe(text)
    if len(text) > _BODY_LIMIT:
        text = text[:_BODY_LIMIT].rstrip() + "\n\n(truncated)"
    return text


def _quoted(text: str) -> str:
    """Borrowed prose as a Markdown blockquote.

    The lead commit body is the one multi-line borrowed string in the
    body, and emitted as raw Markdown it could forge ``## Files``,
    ``## Verification`` or an identity-shaped ``candidate:`` line ABOVE
    the real ones. A heading inside a blockquote cannot forge a
    top-level section, and nothing is dropped -- the reader still sees
    every line, marked as quoted from the commit it came from.
    """

    return "\n".join(f"> {line}" if line else ">" for line in text.splitlines())


def _corrected_candidate(binding: Mapping[str, str] | None) -> str:
    """The one line a resubmission adds to the folded block, naming the
    candidate it corrects in the same sha vocabulary as ``candidate:``
    and ``base:``. The manifest's binding stores the reviewed sha and
    the correction id -- there is no prior event id in it, and one is
    not invented here."""

    if not binding:
        return ""
    reviewed = str(binding.get("reviewedSha") or "").strip()
    correction = str(binding.get("correctionId") or "").strip()
    if not reviewed:
        return ""
    if correction:
        return f"resubmission of candidate {reviewed} (correction {correction})"
    return f"resubmission of candidate {reviewed}"


def _flat(text: str | None, limit: int) -> str:
    """One borrowed string as exactly one bounded, fold-safe line.

    A ``changed_files`` path may contain a newline (``manifests._validate``
    only forbids an absolute path and ``..``), which would break the
    bullet list it is rendered into, and is unbounded in length.
    """

    if not text:
        return ""
    return _bounded(_fold_safe(" ".join(text.split())), limit)


def _fold_safe(text: str) -> str:
    text = _COMMENT_TOKEN.sub(
        lambda found: found.group(0).replace("<", "&lt;").replace(">", "&gt;"),
        text,
    )
    return _FOLD_TOKEN.sub(
        lambda found: "&lt;"
        + found.group(1)
        + found.group(2)
        + ("&gt;" if found.group(3) else ""),
        text,
    )


def _bounded(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 3].rstrip() + "..."


class ChannelStore(Protocol):
    """The reviewer-channel surface the delivery adapter depends on."""

    def read_channel(self, project_key: str) -> ReviewerChannel | None: ...

    def is_seat_runtime_thread(self, thread_id: str) -> bool: ...

    def record_delivery_failure(
        self, project_key: str, *, thread_id: str, generation: int
    ) -> bool: ...

    def register_wake(
        self,
        project_key: str,
        event: WakeEvent,
        *,
        manifest: ManifestSnapshot,
        pinned_binding: tuple[str, int] | None = None,
    ) -> WakeRegistration: ...

    def record_wake_delivery_success(
        self,
        project_key: str,
        *,
        thread_id: str,
        generation: int,
        event_id: str,
        claim_token: str,
        candidate_sha: str | None = None,
        admission: AdmissionProof | None = None,
    ) -> bool: ...

    def record_wake_attempt_failed(
        self,
        project_key: str,
        event_id: str,
        *,
        claim_token: str,
        attempted: bool = True,
    ) -> None: ...

    #: INFRA-381 correction e60dcbc8 packet 1: the exact-wake terminal
    #: transition for a DURABLY PROVEN permanent publication refusal --
    #: distinct from ``record_wake_attempt_failed`` (which returns the
    #: row to the ordinary retryable ``pending`` FIFO). See
    #: ``CodexMerger.record_wake_publication_refused``.
    def record_wake_publication_refused(
        self, project_key: str, event_id: str, *, claim_token: str, reason: str
    ) -> None: ...

    #: INFRA-303 Gap 2: the candidate-wake dispatch receipt, mirroring the
    #: CI-repair receipt surface below one-for-one.
    def record_wake_dispatch(
        self,
        project_key: str,
        event_id: str,
        *,
        claim_token: str,
        thread_id: str,
        generation: int,
        input_digest: str,
    ) -> WakeDispatch | None: ...

    def wake_dispatch(
        self, project_key: str, event_id: str
    ) -> WakeDispatch | None: ...

    def clear_wake_dispatch(
        self,
        project_key: str,
        event_id: str,
        *,
        claim_token: str,
        connection: sqlite3.Connection | None = None,
    ) -> bool: ...

    def ci_repair_wake(
        self, project_key: str, merge_sha: str
    ) -> CiRepairWake | None: ...

    def claim_ci_repair_delivery(
        self, project_key: str, merge_sha: str
    ) -> str | None | StaleCiRepairClaim: ...

    def mark_ci_repair_delivered(
        self,
        project_key: str,
        merge_sha: str,
        *,
        thread_id: str,
        generation: int,
        token: str,
        dispatch_key: str,
    ) -> bool: ...

    def record_ci_repair_attempt_failed(
        self, project_key: str, merge_sha: str, *, reason: str, token: str
    ) -> None: ...

    def record_ci_repair_dispatch(
        self,
        project_key: str,
        merge_sha: str,
        *,
        token: str,
        dispatch_key: str,
        thread_id: str,
        generation: int,
    ) -> bool: ...

    def clear_ci_repair_dispatch(
        self, project_key: str, merge_sha: str, *, token: str, reason: str
    ) -> bool: ...


@dataclass(frozen=True, slots=True)
class QueueDeliveryResult:
    """Bounded outcome of one wake delivery; never claims false success."""

    delivered: bool
    attempts: int
    thread_id: str | None
    generation: int | None
    reason: str
    #: INFRA-223 recurrence: whether the bounded queue/start below actually
    #: reapplied the primary Sol task's write/network/no-prompt policy
    #: (``thread/resume`` accepted) before the queued turn was started.
    #: ``False`` on every path that never reached a queued head, including
    #: when nothing needed starting.
    policy_applied: bool = False
    #: The sandbox mode carried by that ``thread/resume``, when attempted.
    policy_sandbox: str | None = None
    #: Outcome of the bounded resume-then-start attempt, when one was
    #: made -- e.g. ``"started"`` or ``"policy_resume_failed: <detail>"``.
    #: ``None`` when ``_start_queued_head`` was never invoked for this
    #: delivery.
    policy_reason: str | None = None
    #: INFRA-223 (generation-132 start-proof blocker): True only when the
    #: bounded queue/start proved the exact owned head started; queue
    #: persistence alone never sets it.
    started: bool = False
    #: INFRA-380 packet 5: which shape of durable identity ambiguity
    #: produced ``reason=ADMISSION_IDENTITY_AMBIGUOUS`` (e.g. "multiple
    #: relevant exact turns match this input", an
    #: ``_owner_evidence_defect`` message naming an id-less or foreign
    #: item, or an unbindable live/ended exact turn). INFRA-380
    #: correction 9f9842ef packet 2: also set for
    #: ``reason=transport_state.WAKE_REGISTRATION_PREDECESSOR_AMBIGUOUS``,
    #: naming the older pending wake that fences this one. ``None`` for
    #: every other reason, including the ordinary ``admission_uncertain``.
    detail: str | None = None
    #: INFRA-447: for ``reason=PUBLICATION_SLOT_OCCUPIED`` ONLY, the
    #: ``(head_ref, head_sha)`` head identity of every open pull request
    #: in this repository that holds the one publication slot, straight
    #: off :attr:`~hermes_orchestrator.pull_request_publication.
    #: PublicationOutcome.occupied_heads`. The release pass matches a
    #: pending wake's ``(branch, candidate_sha)`` against these to reach
    #: the candidate that OWNS an open pull request without walking the
    #: queue for it. Empty for every other reason.
    occupied_heads: tuple[tuple[str, str], ...] = ()


#: INFRA-339: ``(project_key, event, refused_result) -> None``; see
#: :meth:`CodexQueueDelivery.deliver`.
CoordinatorActionHook = Callable[[str, WakeEvent, QueueDeliveryResult], None]

#: INFRA-339 packet 1 (Sol correction 03f54358): ``(project_key,
#: issue_id, event_id) -> decision_id | None`` -- a read-only lookup of
#: whether a pending Merger-role coordinator action (``operator_
#: decisions``, category ``"coordinator_action"``, status ``"pending"``,
#: ``paused_scope`` equal to the exact ``event_id``) still names this
#: exact work. See :meth:`CodexQueueDelivery.deliver`.
PendingCoordinatorAction = Callable[[str, str, str], "str | None"]


@dataclass(frozen=True, slots=True)
class _QueuePolicyStart:
    """Outcome of one bounded resume-then-start attempt on a queue head."""

    started: bool
    policy_applied: bool
    sandbox: str | None
    reason: str


@dataclass(frozen=True, slots=True)
class DispatchProof:
    """Evidence of whether a receipted CI-repair envelope reached its
    downstream thread, and SEPARATELY whether a turn was ever started
    from it (INFRA-249 correction, Reviewer packet 1(a)).

    A queue-list hit proves ONLY that the envelope landed -- it is never
    proof that no turn started, since the same event can still be
    visible in the queue while its user message is already in the turn
    history (a lost-response or visibility race). A turn-history
    (userMessage) hit proves the turn started. ``started=False`` is
    returned only after a COMPLETE, well-formed turn-history scan finds
    no matching user message; anything less is unverifiable (``None``
    from ``_ci_repair_dispatched``), never "not started"."""

    landed: bool
    started: bool


@dataclass(frozen=True, slots=True)
class _TurnItemMatch:
    """One admitted ``userMessage`` item located by
    :meth:`CodexQueueDelivery._find_admitted_turn_item` (INFRA-303 Gap
    2) -- the identity and metadata an :class:`AdmissionProof` of kind
    ``"turn_item"`` is built from. ``admitted_at`` is the authoritative
    admission time (Sol C02) and ``text`` the COMPLETE observed text
    (Sol C01)."""

    turn_id: str
    item_id: str | None
    turn_created_at: str | None
    turn_status: str | None
    admitted_at: str | None = None
    text: str = ""


@dataclass(frozen=True, slots=True)
class _QueueItemMatch:
    """One delivery-queue item located by
    :meth:`CodexQueueDelivery._scan_queue_for_item` whose COMPLETE text
    equals the dispatched input and whose own timestamp proves
    post-dispatch admission (Sol C01/C02)."""

    item_id: str | None
    admitted_at: str | None
    text: str


@dataclass(frozen=True, slots=True)
class _ThreadState:
    """Stale-versus-genuinely-active classification of a thread's
    newest turn (INFRA-301 item 1). ``"idle"`` -- no turn at all, or
    the newest turn is not ``inProgress`` -- is eligible for an
    owner-started turn exactly as before. ``"stale"`` is a pre-reboot
    ``inProgress`` marker PROVEN stale by both persisted-progress and
    owner-activity evidence, and carries the exact turn id to
    interrupt. ``"active"`` covers both a genuinely in-progress turn
    AND every case this cannot conclusively prove stale -- no
    ``rpc_factory``, a refused connection, a malformed listing, no
    boot-time reader, a turn created at/after boot or with no
    interpretable creation time, an unverifiable or undatable items
    scan, or an inconclusive/unavailable owner-activity snapshot (Sol
    C06). Fail-closed:
    treating an ambiguous read as stale risks interrupting real work,
    so anything short of proof is "active" (never interrupted, never
    owner-started -- queued instead)."""

    kind: Literal["idle", "stale", "active"]
    turn_id: str | None = None


class CodexQueueDelivery(PublishesPending):
    """Queue one wake event onto the current Merger thread without a shell.

    The adapter only ever invokes ``codex queue``; it must never invoke
    ``codex exec resume``, which can start a competing execution instead of
    queuing a message onto the existing Merger session.
    """

    def __init__(
        self,
        *,
        channels: ChannelStore,
        manifest_root: Path,
        binary: str = CODEX_QUEUE_BINARY,
        process_factory: ProcessFactory = asyncio.create_subprocess_exec,
        timeout: float = 10.0,
        termination_timeout: float = 5.0,
        processes: ProcessRegistry | None = None,
        rpc_factory: RpcFactory | None = None,
        owner_start: ReviewerSeatPort | None = None,
        cwd_for_project: Any = None,
        cwd_for_event: Any = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        boot_time: Callable[[], datetime | None] = read_host_boot_time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        admission_wait_seconds: float = 15.0,
        admission_poll_seconds: float = 1.0,
        journal: JournalSink | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        superseded_turn: Callable[[str, str, int], str | None] | None = None,
        provenance_gate: ProvenanceGate | None = None,
        coordinator_action: CoordinatorActionHook | None = None,
        pending_coordinator_action: PendingCoordinatorAction | None = None,
        publisher: PublicationPort | None = None,
        publication_target: PublicationTarget | None = None,
        publication_narrator: PublicationNarrator | None = None,
    ) -> None:
        if timeout <= 0:
            raise ValueError("delivery timeout must be positive")
        self._processes = processes
        # INFRA-339 (Sol correction 616bccca, packet 1): the Merger-side
        # coordinator-action hook. Called exactly once per ``deliver``
        # that did NOT deliver, with the refused result, so an
        # actionable intake failure (``coordinator_actions.
        # actionable_merger_blocker``) is recorded as one deduplicated
        # coordinator action on the existing decision ledger. Ordinary
        # waits are classified away by the hook itself; a raising hook
        # never changes the delivery outcome.
        self._coordinator_action = coordinator_action
        # INFRA-339 packet 1 (Sol correction 03f54358): the exact-
        # dependency pre-check this delivery entry point runs BEFORE
        # ``_deliver_bounded`` on every call -- a brand-new admission, a
        # queued release, and every recovery/redelivery path alike. A
        # pending Merger coordinator action for this exact
        # ``(project_key, issue_id, event_id)`` refuses with
        # ``"coordinator_action_pending"`` and sends nothing, with the
        # post-refusal hook above never even invoked (that reason is
        # ordinary, not actionable, so invoking it would be pure
        # overhead). ``None`` (the default) keeps every existing test
        # and caller byte-compatible -- production wires a real reader
        # in ``merge_flow.py``.
        self._pending_coordinator_action = pending_coordinator_action
        # INFRA-293: the typed implementer-provenance gate (production
        # wires ``RolePackageStore.implementer_blocker``). Every wake this
        # adapter delivers -- a fresh admission or any later redelivery/
        # recovery -- is refused before anything is sent when the exact
        # candidate's immutable implementer identity is partial.
        self._provenance_gate = provenance_gate
        if termination_timeout <= 0:
            raise ValueError("termination timeout must be positive")
        self._channels = channels
        self._manifest_root = manifest_root
        self._binary = binary
        self._process_factory = process_factory
        self._timeout = timeout
        self._termination_timeout = termination_timeout
        self._rpc_factory = rpc_factory
        self._owner_start = owner_start
        self._cwd_for_project = cwd_for_project
        # INFRA-223: ``(project_key, event) -> str | Path | None``, the
        # exact Sol-owned lane worktree for this wake, when one exists.
        # Consulted before ``cwd_for_project`` in ``_cwd_for``; a raised
        # exception or a ``None`` result falls back to the project
        # checkout exactly as if this were never wired.
        self._cwd_for_event = cwd_for_event
        # INFRA-303 Gap 2: injectable clock, host-boot reader, and sleep
        # for the admission-proof surface below -- ``now``/``boot_time``
        # are called synchronously (never awaited), ``sleep`` is the
        # bounded owner-start admission poll's only wait.
        self._now = now
        self._boot_time = boot_time
        self._sleep = sleep
        if admission_wait_seconds <= 0:
            raise ValueError("admission wait window must be positive")
        if admission_poll_seconds <= 0:
            raise ValueError("admission poll interval must be positive")
        self._admission_wait_seconds = admission_wait_seconds
        self._admission_poll_seconds = admission_poll_seconds
        # Sol C04: the monotonic clock the single admission deadline is
        # measured on -- injectable so tests can prove the bound.
        self._monotonic = monotonic
        # INFRA-301: best-effort audit journal for the admission
        # transitions below (``wake_admission.*``); ``None`` is a no-op,
        # never a delivery failure.
        self._journal = journal
        # INFRA-320: ``(project_key, thread_id, generation) -> turn_id |
        # None`` -- a pure, read-only lookup of the durable
        # ``reviewer.terminal_turn_superseded`` marker for this exact
        # identity. ``None`` (the default) keeps today's behaviour exactly
        # -- the eligibility step below never treats anything as stale.
        # Injected rather than imported directly to keep this module free
        # of a dependency on ``terminal_turn_reconcile``; wired in
        # ``merge_flow.py`` to that module's helper bound to the database.
        self._superseded_turn = superseded_turn
        # INFRA-381: the durable per-candidate GitHub pull-request
        # publisher, called immediately after ``register_wake`` succeeds
        # and before anything is rendered or dispatched. ``None`` (the
        # default) preserves every existing test and caller
        # byte-for-byte -- no publication is attempted at all.
        self._publisher = publisher
        self._publication_target = publication_target
        self._publication_narrator = publication_narrator

    def _emit(
        self, project_key: str, event_type: str, correlation_id: str, **payload: Any
    ) -> None:
        """Best-effort ``wake_admission.*`` audit journal (INFRA-301): a
        broken or unwired sink must never affect delivery."""

        if self._journal is None:
            return
        with suppress(Exception):
            self._journal(project_key, event_type, correlation_id, payload)


    async def deliver(
        self,
        project_key: str,
        event: WakeEvent,
        *,
        pinned_binding: tuple[str, int] | None = None,
    ) -> QueueDeliveryResult:
        """Deliver one wake (see :meth:`_deliver_bounded`) and, when it
        was refused, hand the refusal to the coordinator-action hook.

        INFRA-339: this is the Merger's production intake entry point --
        a brand-new admission, a queued release and every recovery path
        arrive here -- so it is the one place an actionable intake
        failure is turned into coordinator work. The hook runs after the
        delivery's own transactions have committed (the refusal is
        durable either way) and can never alter the returned result.

        INFRA-339 packet 1 (Sol correction 03f54358): BEFORE any of
        that, a pending Merger coordinator action for this exact wake
        refuses delivery outright -- nothing is sent, ``_deliver_bounded``
        is never even called, and the post-refusal hook is never
        invoked (this refusal is itself ordinary, never actionable). A
        durable dependency this exact -- keyed on ``event.event_id``,
        the wake's own work_ref -- is the only thing that can hold a
        real admission or redelivery hostage; every unrelated wake and
        every unrelated project keeps delivering exactly as before.
        """

        # INFRA-533: a Codex stack never handles a seat-runtime
        # channel's wake. A single-runtime flow wires this deliverer
        # directly (no ``_StackRouter``), and on 2026-09-23 it claimed a
        # Claude seat's wake, re-rendered it in Codex form, found the
        # digest different and cleared the receipt of a packet the seat
        # had already received (``_deliver_owner_only``,
        # ``owner_unreadable``). Refuse BEFORE any claim, receipt read
        # or write, with zero writes -- the same rule the router uses.
        seat_thread = self._seat_runtime_thread(project_key)
        if seat_thread is not None:
            return QueueDeliveryResult(
                delivered=False,
                attempts=0,
                thread_id=seat_thread[0],
                generation=seat_thread[1],
                reason="seat_runtime_thread",
            )
        # INFRA-393 I4: the lifecycle itself lives in the shared
        # preflight module so ``ClaudeMergerDelivery.deliver`` runs the
        # IDENTICAL one -- a pure move, byte-for-byte the same behavior.
        return await deliver_with_coordinator_actions(
            project_key,
            event,
            deliver_bounded=lambda: self._deliver_bounded(
                project_key, event, pinned_binding=pinned_binding
            ),
            pending_coordinator_action=self._pending_coordinator_action,
            coordinator_action=self._coordinator_action,
        )

    def _seat_runtime_thread(self, project_key: str) -> tuple[str, int] | None:
        """The channel's ``(thread_id, generation)`` when its thread is
        a seat-runtime cell (``codex_merger.is_seat_runtime_identity``),
        else ``None``. Pure reads only."""

        channel = self._channels.read_channel(project_key)
        if channel is None or not self._channels.is_seat_runtime_thread(
            channel.thread_id
        ):
            return None
        return channel.thread_id, channel.generation

    async def _deliver_bounded(
        self,
        project_key: str,
        event: WakeEvent,
        *,
        pinned_binding: tuple[str, int] | None = None,
    ) -> QueueDeliveryResult:
        """Deliver one wake with at most one reload-and-rebuild retry.

        Every attempt renders the envelope against the channel generation it
        actually invokes, and success is recorded with a compare-and-swap on
        that exact thread and generation, so a wake that landed on a replaced
        thread is never claimed on the new channel. ``pinned_binding``
        (INFRA-314, Sol 4e011da4) confines an identity-scoped recovery to
        the exact ``(thread_id, generation)`` it asserts: the registration
        refuses ``binding_mismatch`` atomically, with the row's receipt and
        proof intact and nothing sent, when the live channel or the row's
        binding differs.
        """

        claim = await claim_for_delivery(
            project_key,
            event,
            channels=self._channels,
            manifest_root=self._manifest_root,
            pinned_binding=pinned_binding,
            provenance_gate=self._provenance_gate,
            publisher=self._publisher,
            publication_target=self._publication_target,
            publication_narrator=self._publication_narrator,
            start_head_if_safe=self._start_head_if_safe,
        )
        if not isinstance(claim, ClaimedWake):
            return claim
        thread_id = claim.thread_id
        generation = claim.generation
        claim_token = claim.claim_token

        # INFRA-303 Gap 2: from here on, "delivered" means the rendered
        # input is DURABLY PROVEN to have reached the preserved Reviewer
        # task -- never merely that a transport call returned success.
        # This mirrors ``deliver_ci_repair``'s receipt-before-invoke,
        # reconcile-from-receipt precedent one for one.
        rendered = event.render(generation)
        digest = wake_input_digest(rendered)

        if self._rpc_factory is None:
            if self._owner_transcript_reader() is not None:
                # INFRA-318: no App Server proof surface, but the managed
                # Desktop owner can both start the turn and prove its
                # exact input from its own transcript.
                return await self._deliver_owner_only(
                    project_key,
                    event,
                    thread_id,
                    generation,
                    claim_token,
                    rendered,
                    digest,
                )
            # No downstream surface to prove admission against at all:
            # never invoke on a guess. Release the claim; the wake stays
            # pending and actionable.
            self._channels.record_wake_attempt_failed(
                project_key, event.event_id, claim_token=claim_token
            )
            return QueueDeliveryResult(
                delivered=False,
                attempts=0,
                thread_id=thread_id,
                generation=generation,
                reason="admission_unprovable",
            )

        receipt = self._channels.wake_dispatch(project_key, event.event_id)
        if receipt is not None:
            if (
                receipt.thread_id != thread_id
                or receipt.generation != generation
                or receipt.input_digest != digest
            ):
                # Either the live binding moved on, or the candidate's
                # content changed under the same event (a reviewer-fix
                # successor rebinding this row) -- whatever landed under
                # the OLD receipt is orphaned with it.
                self._channels.clear_wake_dispatch(
                    project_key, event.event_id, claim_token=claim_token
                )
            else:
                probe = await self._reconcile_wake_admission(
                    project_key, event, thread_id, generation, rendered, receipt
                )
                if isinstance(probe, AdmissionProof):
                    # INFRA-301 item 5: crash safety -- a prior admission
                    # found on retry, reconciled from the exact
                    # correlation (dispatch_key + exact input) without a
                    # second send.
                    self._emit(
                        project_key,
                        "wake_admission.reconciled",
                        event.event_id,
                        thread_id=thread_id,
                        generation=generation,
                        kind=probe.kind,
                    )
                    if probe.kind != "queue_receipt":
                        # A turn-item hit proves a turn already started
                        # from this exact input -- never a second start.
                        return self._commit_admission(
                            project_key,
                            event,
                            thread_id,
                            generation,
                            claim_token,
                            probe,
                            reason="reconciled_admitted",
                        )
                    # Queue evidence alone is NEVER proof a turn started
                    # (mirrors deliver_ci_repair's own reconciliation
                    # precedent): the bounded start is still owed before
                    # this can be marked delivered, unless the thread is
                    # genuinely busy with another turn (or cannot be
                    # proven otherwise), in which case it stays queued on
                    # purpose -- through the same gate as every other
                    # start (Sol C03).
                    state, start_outcome = await self._start_head_if_safe(
                        project_key, event.event_id, thread_id
                    )
                    if state.kind == "active":
                        return self._commit_admission(
                            project_key,
                            event,
                            thread_id,
                            generation,
                            claim_token,
                            probe,
                            reason="reconciled_admitted",
                            started_override=False,
                        )
                    if not start_outcome.started:
                        # The claim is released with the attempt
                        # recorded, but the receipt stays: the next
                        # claimant reconciles from it and retries the
                        # bounded start WITHOUT a second enqueue.
                        self._channels.record_wake_attempt_failed(
                            project_key, event.event_id, claim_token=claim_token
                        )
                        self._emit(
                            project_key,
                            "wake_admission.retry_pending",
                            event.event_id,
                            thread_id=thread_id,
                            reason=start_outcome.reason,
                        )
                        return QueueDeliveryResult(
                            delivered=False,
                            attempts=0,
                            thread_id=thread_id,
                            generation=generation,
                            reason=start_outcome.reason,
                            policy_applied=start_outcome.policy_applied,
                            policy_sandbox=start_outcome.sandbox,
                            policy_reason=start_outcome.reason,
                        )
                    return self._commit_admission(
                        project_key,
                        event,
                        thread_id,
                        generation,
                        claim_token,
                        probe,
                        reason="reconciled_admitted",
                        policy_applied=start_outcome.policy_applied,
                        policy_sandbox=start_outcome.sandbox,
                        policy_reason=start_outcome.reason,
                        started_override=True,
                    )
                # Sol C05: a COMPLETE scan that finds nothing yet is
                # "not yet visible", never authoritative refusal -- the
                # downstream may have accepted the request and not
                # published it. The receipt is RETAINED and reconciled
                # again on the next claim; nothing is ever resent on
                # the strength of an empty listing. Only an explicit
                # definitive refusal at send time (below) clears a
                # receipt. Unverifiable scans keep the receipt too.
                pending_reason = (
                    "admission_pending" if probe is False else "admission_uncertain"
                )
                self._channels.record_wake_attempt_failed(
                    project_key, event.event_id, claim_token=claim_token
                )
                self._emit(
                    project_key,
                    "wake_admission.retry_pending",
                    event.event_id,
                    thread_id=thread_id,
                    reason=pending_reason,
                )
                return QueueDeliveryResult(
                    delivered=False,
                    attempts=0,
                    thread_id=thread_id,
                    generation=generation,
                    reason=pending_reason,
                )

        # Fresh dispatch: the receipt is durable BEFORE any external call.
        dispatch = self._channels.record_wake_dispatch(
            project_key,
            event.event_id,
            claim_token=claim_token,
            thread_id=thread_id,
            generation=generation,
            input_digest=digest,
        )
        if dispatch is None:
            self._channels.record_wake_attempt_failed(
                project_key, event.event_id, claim_token=claim_token
            )
            return QueueDeliveryResult(
                delivered=False,
                attempts=0,
                thread_id=thread_id,
                generation=generation,
                reason="redelivery_required",
            )

        state = await self._classify_thread_state(thread_id)
        active = state.kind != "idle"

        if state.kind == "stale":
            # INFRA-301 items 1-2: a pre-reboot ``inProgress`` marker
            # PROVEN stale (persisted progress predates the host boot
            # AND the owner-routed snapshot reports no live activity)
            # is recovered through supported Codex task control only --
            # interrupt exactly this turn, then fall through to the
            # queue path below, into the SAME Reviewer task. Never an
            # owner-started turn on top of it, never a new thread.
            assert state.turn_id is not None
            await self._interrupt_stale_turn(thread_id, state.turn_id)
            self._emit(
                project_key,
                "wake_admission.stale_turn_recovered",
                event.event_id,
                thread_id=thread_id,
                turn_id=state.turn_id,
            )
        elif state.kind == "active":
            # INFRA-301 item 3: a genuinely active turn (or anything
            # this cannot conclusively prove stale) is never
            # interrupted -- the wake is queued/steered below, with its
            # own durable receipt for later admission.
            self._emit(
                project_key,
                "wake_admission.queued",
                event.event_id,
                thread_id=thread_id,
            )

        if self._owner_start is not None and not active:
            # INFRA-223 + INFRA-303 Gap 2: the desktop app owns the
            # thread, so the envelope is delivered as a turn the OWNER
            # starts. A start reported as ``False`` is NOT proof no turn
            # landed (a lost response after the owner accepted), so the
            # bounded admission probe below runs regardless of
            # ``outcome.started`` -- and never a second ``start`` here.
            self._emit(
                project_key,
                "wake_admission.requested",
                event.event_id,
                thread_id=thread_id,
                path="owner_start",
            )
            outcome = await self._owner_start.start(
                thread_id, rendered, cwd=self._cwd_for(project_key, event)
            )
            if getattr(outcome, "refused", False):
                # Sol C05: an AUTHORITATIVE refusal (the owner discovery
                # itself proved no window owns the thread, so no turn
                # can have been started from this request) is the one
                # send-time outcome that makes a resend provably safe:
                # the receipt is cleared, the claim released, and the
                # wake stays retryable. Nothing is probed -- there is
                # nothing downstream to find.
                self._channels.clear_wake_dispatch(
                    project_key, event.event_id, claim_token=claim_token
                )
                self._channels.record_delivery_failure(
                    project_key, thread_id=thread_id, generation=generation
                )
                self._channels.record_wake_attempt_failed(
                    project_key, event.event_id, claim_token=claim_token
                )
                self._emit(
                    project_key,
                    "wake_admission.retry_pending",
                    event.event_id,
                    thread_id=thread_id,
                    reason="owner_start_refused",
                )
                return QueueDeliveryResult(
                    delivered=False,
                    attempts=1,
                    thread_id=thread_id,
                    generation=generation,
                    reason="owner_start_refused",
                    policy_reason=outcome.reason,
                )
            proof = await self._probe_admission_bounded(
                project_key, event, thread_id, generation, rendered, dispatch
            )
            if isinstance(proof, AdmissionProof):
                self._emit(
                    project_key,
                    "wake_admission.admitted",
                    event.event_id,
                    thread_id=thread_id,
                    kind=proof.kind,
                )
                return self._commit_admission(
                    project_key,
                    event,
                    thread_id,
                    generation,
                    claim_token,
                    proof,
                    reason="owner_started",
                    attempts=1,
                    policy_applied=True,
                    policy_sandbox="thread_settings",
                    policy_reason=outcome.reason,
                )
            self._channels.record_delivery_failure(
                project_key, thread_id=thread_id, generation=generation
            )
            self._channels.record_wake_attempt_failed(
                project_key, event.event_id, claim_token=claim_token
            )
            owner_reason = (
                "admission_unproven" if proof is False else "admission_uncertain"
            )
            self._emit(
                project_key,
                "wake_admission.retry_pending",
                event.event_id,
                thread_id=thread_id,
                reason=owner_reason,
            )
            return QueueDeliveryResult(
                delivered=False,
                attempts=1,
                thread_id=thread_id,
                generation=generation,
                reason=owner_reason,
                policy_reason=outcome.reason,
            )

        # Queue path (INFRA-303 Gap 2 item 7; INFRA-301 items 2-3): no
        # owner-routed start wired, the thread is genuinely active, or
        # the stale turn just interrupted above -- every one of these
        # must never be handed to a competing owner-started turn.
        self._emit(
            project_key,
            "wake_admission.requested",
            event.event_id,
            thread_id=thread_id,
            path="queue",
        )
        failure = await self._invoke(thread_id, rendered, project_key=project_key)
        if failure is not None:
            if failure in _DEFINITIVE_QUEUE_REFUSALS:
                # Sol C05 / 1eab7d17 C04: only a process that never
                # spawned proves the enqueue never happened -- the
                # receipt is cleared and the next attempt may send
                # again. A non-zero or signalled exit, a timeout, or a
                # registration failure after the spawn is NOT a
                # refusal: the enqueue may have happened, so the
                # receipt stays and the next claim reconciles.
                self._channels.clear_wake_dispatch(
                    project_key, event.event_id, claim_token=claim_token
                )
            self._channels.record_delivery_failure(
                project_key, thread_id=thread_id, generation=generation
            )
            self._channels.record_wake_attempt_failed(
                project_key, event.event_id, claim_token=claim_token
            )
            self._emit(
                project_key,
                "wake_admission.retry_pending",
                event.event_id,
                thread_id=thread_id,
                reason=failure,
            )
            return QueueDeliveryResult(
                delivered=False,
                attempts=1,
                thread_id=thread_id,
                generation=generation,
                reason=failure,
            )
        proof = await self._probe_queue_admission(
            project_key, event, thread_id, generation, rendered, dispatch
        )
        if not isinstance(proof, AdmissionProof):
            # ``codex queue`` reported success but the receipt cannot be
            # proven from the downstream queue: never claim delivered on
            # that alone. The claim is released, the receipt is KEPT,
            # and the next claimant reconciles from it without a second
            # enqueue.
            self._channels.record_wake_attempt_failed(
                project_key, event.event_id, claim_token=claim_token
            )
            self._emit(
                project_key,
                "wake_admission.retry_pending",
                event.event_id,
                thread_id=thread_id,
                reason="admission_unproven",
            )
            return QueueDeliveryResult(
                delivered=False,
                attempts=1,
                thread_id=thread_id,
                generation=generation,
                reason="admission_unproven",
            )
        self._emit(
            project_key,
            "wake_admission.admitted",
            event.event_id,
            thread_id=thread_id,
            kind=proof.kind,
        )
        recorded = self._channels.record_wake_delivery_success(
            project_key,
            thread_id=thread_id,
            generation=generation,
            event_id=event.event_id,
            claim_token=claim_token,
            candidate_sha=event.candidate_sha,
            admission=proof,
        )
        if not recorded:
            # The input was proven admitted, but the channel CAS itself
            # missed (a replacement raced the invoke): the claim is
            # released so the next tick redelivers on the live binding
            # immediately, exactly as a CLI/RPC failure above would.
            self._channels.record_delivery_failure(
                project_key, thread_id=thread_id, generation=generation
            )
            self._channels.record_wake_attempt_failed(
                project_key, event.event_id, claim_token=claim_token
            )
            return QueueDeliveryResult(
                delivered=False,
                attempts=1,
                thread_id=thread_id,
                generation=generation,
                reason="redelivery_required",
            )
        if state.kind == "active":
            # INFRA-221/INFRA-301/INFRA-303: the input is durably
            # admitted, but the thread is genuinely busy with another
            # turn (or this could not be proven otherwise) -- never
            # started out from under it. It stays queued; the release
            # path wakes it exactly as any other released candidate
            # would. A just-interrupted stale turn (``state.kind ==
            # "stale"``) falls through instead -- the slot it held is
            # now free, so the queued head is started below exactly as
            # a fresh idle thread's would be.
            return QueueDeliveryResult(
                delivered=True,
                attempts=1,
                thread_id=thread_id,
                generation=generation,
                reason="queued_behind_active_turn",
                started=False,
            )
        # INFRA-223: `codex queue` exiting 0 only persisted the envelope
        # onto the idle pinned thread. Start that exact queued head now,
        # then let go of the thread again.
        start_outcome = await self._start_queued_head(thread_id, event.event_id)
        return QueueDeliveryResult(
            delivered=True,
            attempts=1,
            thread_id=thread_id,
            generation=generation,
            reason="delivered",
            policy_applied=start_outcome.policy_applied,
            policy_sandbox=start_outcome.sandbox,
            policy_reason=start_outcome.reason,
            started=start_outcome.started,
        )

    async def deliver_ci_repair(
        self, project_key: str, wake: CiRepairWake
    ) -> QueueDeliveryResult:
        """Invoke one CI-repair wake into the READY reviewer thread.

        No manifest is involved -- the wake is already durably registered
        in ``ci_repair_wakes`` (INFRA-249 A3) before this is ever called.
        This reuses the exact rpc/owner-start invocation path a candidate
        wake uses (:meth:`_ready_channel`, :meth:`_invoke`,
        :meth:`_start_queued_head`, the owner-start branch), and CASes the
        wake 'pending' -> 'delivered' with the exact thread/generation
        actually invoked. A channel that is not ready leaves the row
        untouched ('channel_not_ready', no rpc call); an rpc/CLI failure
        records the attempt and leaves the row 'pending' for a later
        retry; a wake no longer 'pending' (already delivered, repaired,
        or escalated) is a no-op the caller can safely repeat.

        INFRA-249 correction (Reviewer packet 1(a)): on every QUEUE-based
        path (a fresh ``codex queue`` enqueue, or a queued-but-unstarted
        reconciliation), the bounded ``thread/queue/start`` runs BEFORE
        the wake is ever CASed to 'delivered' -- an enqueued envelope is
        never, on its own, proof that Sol's turn started (INFRA-223).
        When the start does not prove itself, the claim is released with
        the attempt recorded but the dispatch receipt is deliberately
        KEPT, so the next claimant reconciles queue-vs-turn from it and
        retries the bounded start without a second enqueue. The
        owner-start path is unaffected: its own ``started`` IS the turn,
        so it already gates 'delivered' on it.
        """

        current = self._channels.ci_repair_wake(project_key, wake.merge_sha)
        if current is None:
            return QueueDeliveryResult(
                delivered=False,
                attempts=0,
                thread_id=None,
                generation=None,
                reason="ci_repair_missing",
            )
        if current.state != "pending":
            # Already delivered, repaired, or escalated: a durable no-op,
            # never a second invoke into the thread.
            return QueueDeliveryResult(
                delivered=True,
                attempts=0,
                thread_id=current.thread_id,
                generation=current.generation,
                reason=f"duplicate_{current.state}",
            )
        channel = self._ready_channel(project_key)
        if channel is None:
            return QueueDeliveryResult(
                delivered=False,
                attempts=0,
                thread_id=None,
                generation=None,
                reason="channel_not_ready",
            )
        thread_id = channel.thread_id
        generation = channel.generation
        # Operator review: the exclusive delivery claim is taken BEFORE
        # any external invoke. A claim live elsewhere (a concurrent
        # tick, or a deliverer that crashed after its invoke and whose
        # bounded lease has not lapsed) returns ``in_flight`` with no
        # invoke and no write; the lapsed claim is requeued durably by
        # the next claimant and redelivered exactly once.
        #
        # INFRA-375 correction 183f12dd (Sol packet 2): a
        # :class:`StaleCiRepairClaim` is checked FIRST, and distinctly
        # from ``None`` -- a concurrent successful successor or reviewer
        # repair already corrected this exact ledger identity, so this
        # wake is non-actionable, not merely contended. Treated exactly
        # like a not-ready channel: no invoke, no write, no retirement
        # side effect here (retirement is the tick's own named lifecycle
        # operation). Checked before the ``token is None`` branch so a
        # stale result -- a dataclass, never a bare token string -- is
        # never mistaken for one and threaded into the dispatch below.
        claim = self._channels.claim_ci_repair_delivery(project_key, wake.merge_sha)
        if isinstance(claim, StaleCiRepairClaim):
            return QueueDeliveryResult(
                delivered=False,
                attempts=0,
                thread_id=thread_id,
                generation=generation,
                reason="ci_repair_stale",
            )
        if claim is None:
            return QueueDeliveryResult(
                delivered=False,
                attempts=0,
                thread_id=thread_id,
                generation=generation,
                reason="in_flight",
            )
        token = claim
        dispatch_key = ci_repair_event_id(wake)
        # Operator review (exactly-once external dispatch): a receipt left
        # by a deliverer that died AFTER its invoke is reconciled against
        # the exact downstream thread it named, never re-invoked blindly.
        claimed = self._channels.ci_repair_wake(project_key, wake.merge_sha)
        if claimed is not None and claimed.dispatch_key is not None:
            if (
                claimed.dispatch_thread_id != thread_id
                or claimed.dispatch_generation != generation
            ):
                # The dispatched thread is no longer the ready reviewer
                # channel: whatever landed there is orphaned with that
                # binding. Clear the receipt and dispatch to the live one.
                self._channels.clear_ci_repair_dispatch(
                    project_key,
                    wake.merge_sha,
                    token=token,
                    reason="binding_retired",
                )
            else:
                proof = await self._ci_repair_dispatched(
                    thread_id,
                    claimed.dispatch_key,
                    dispatched_at=claimed.dispatch_attempted_at,
                )
                if proof is None:
                    # Cannot prove either way: never invoke again on a
                    # guess. Release the claim; the receipt stays for the
                    # next reconciliation.
                    self._channels.record_ci_repair_attempt_failed(
                        project_key,
                        wake.merge_sha,
                        reason="dispatch_unverifiable",
                        token=token,
                    )
                    return QueueDeliveryResult(
                        delivered=False,
                        attempts=0,
                        thread_id=thread_id,
                        generation=generation,
                        reason="dispatch_unverifiable",
                    )
                if proof.landed:
                    if proof.started:
                        # The turn history already proves a turn was
                        # started from this exact envelope -- never a
                        # second bounded start for the same dispatch.
                        recorded = self._channels.mark_ci_repair_delivered(
                            project_key,
                            wake.merge_sha,
                            thread_id=thread_id,
                            generation=generation,
                            token=token,
                            dispatch_key=claimed.dispatch_key,
                        )
                        if not recorded:
                            self._channels.record_ci_repair_attempt_failed(
                                project_key,
                                wake.merge_sha,
                                reason="redelivery_required",
                                token=token,
                            )
                            return QueueDeliveryResult(
                                delivered=False,
                                attempts=0,
                                thread_id=thread_id,
                                generation=generation,
                                reason="redelivery_required",
                            )
                        return QueueDeliveryResult(
                            delivered=True,
                            attempts=0,
                            thread_id=thread_id,
                            generation=generation,
                            reason="reconciled",
                            started=True,
                        )
                    # Queue-list evidence proves the envelope landed but
                    # NOT that any turn ever started from it (INFRA-223
                    # recurrence, Reviewer packet 1(a)). The bounded
                    # start is still owed, and it must complete BEFORE
                    # the wake is marked delivered -- never mark
                    # delivery complete merely because the envelope is
                    # queued. If the start does not prove itself (no
                    # owned head, a policy resume failure, an rpc
                    # error), the claim is released with the attempt
                    # recorded, but the dispatch receipt is deliberately
                    # KEPT: the next claimant reconciles queue-vs-turn
                    # from it and retries the bounded start WITHOUT a
                    # second enqueue.
                    start_outcome = await self._start_queued_head(
                        thread_id, claimed.dispatch_key
                    )
                    if not start_outcome.started:
                        self._channels.record_ci_repair_attempt_failed(
                            project_key,
                            wake.merge_sha,
                            reason=start_outcome.reason,
                            token=token,
                        )
                        return QueueDeliveryResult(
                            delivered=False,
                            attempts=0,
                            thread_id=thread_id,
                            generation=generation,
                            reason=start_outcome.reason,
                            policy_applied=start_outcome.policy_applied,
                            policy_sandbox=start_outcome.sandbox,
                            policy_reason=start_outcome.reason,
                        )
                    recorded = self._channels.mark_ci_repair_delivered(
                        project_key,
                        wake.merge_sha,
                        thread_id=thread_id,
                        generation=generation,
                        token=token,
                        dispatch_key=claimed.dispatch_key,
                    )
                    if not recorded:
                        self._channels.record_ci_repair_attempt_failed(
                            project_key,
                            wake.merge_sha,
                            reason="redelivery_required",
                            token=token,
                        )
                        return QueueDeliveryResult(
                            delivered=False,
                            attempts=0,
                            thread_id=thread_id,
                            generation=generation,
                            reason="redelivery_required",
                        )
                    return QueueDeliveryResult(
                        delivered=True,
                        attempts=0,
                        thread_id=thread_id,
                        generation=generation,
                        reason="reconciled",
                        policy_applied=start_outcome.policy_applied,
                        policy_sandbox=start_outcome.sandbox,
                        policy_reason=start_outcome.reason,
                        started=True,
                    )
                self._channels.clear_ci_repair_dispatch(
                    project_key,
                    wake.merge_sha,
                    token=token,
                    reason="not_found_downstream",
                )
        # Fresh dispatch: the receipt is durable BEFORE the invoke.
        if not self._channels.record_ci_repair_dispatch(
            project_key,
            wake.merge_sha,
            token=token,
            dispatch_key=dispatch_key,
            thread_id=thread_id,
            generation=generation,
        ):
            self._channels.record_ci_repair_attempt_failed(
                project_key,
                wake.merge_sha,
                reason="dispatch_receipt_refused",
                token=token,
            )
            return QueueDeliveryResult(
                delivered=False,
                attempts=0,
                thread_id=thread_id,
                generation=generation,
                reason="dispatch_receipt_refused",
            )
        text = _render_ci_repair(project_key, wake, generation)
        if self._owner_start is not None:
            outcome = await self._owner_start.start(
                thread_id, text, cwd=self._cwd_for(project_key)
            )
            if outcome.started:
                recorded = self._channels.mark_ci_repair_delivered(
                    project_key,
                    wake.merge_sha,
                    thread_id=thread_id,
                    generation=generation,
                    token=token,
                    dispatch_key=dispatch_key,
                )
                if not recorded:
                    self._channels.record_ci_repair_attempt_failed(
                        project_key,
                        wake.merge_sha,
                        reason="redelivery_required",
                        token=token,
                    )
                return QueueDeliveryResult(
                    delivered=bool(recorded),
                    attempts=1,
                    thread_id=thread_id,
                    generation=generation,
                    reason="owner_started" if recorded else "redelivery_required",
                    policy_applied=True,
                    policy_sandbox="thread_settings",
                    policy_reason=outcome.reason,
                    started=bool(recorded),
                )
            # Operator review: ``started=False`` is NOT proof that no turn
            # landed -- the owner maps any transport loss, including a
            # response lost AFTER it accepted the request, to ``False``.
            # The receipt therefore stays; the claim is released with the
            # attempt recorded, and the next claimant reconciles the
            # exact thread before it ever starts another turn.
            self._channels.record_ci_repair_attempt_failed(
                project_key, wake.merge_sha, reason=outcome.reason, token=token
            )
            return QueueDeliveryResult(
                delivered=False,
                attempts=1,
                thread_id=thread_id,
                generation=generation,
                reason=outcome.reason,
                policy_reason=outcome.reason,
            )
        failure = await self._invoke(thread_id, text, project_key=project_key)
        if failure is None:
            # INFRA-249 correction (Reviewer packet 1(a)): the bounded
            # start must complete BEFORE the wake is marked delivered --
            # never mark delivery complete merely because the envelope
            # is queued. A start that does not prove itself releases the
            # claim with the attempt recorded but KEEPS the dispatch
            # receipt already written above: the next claimant
            # reconciles queue-vs-turn from it and retries the bounded
            # start WITHOUT a second enqueue (exactly one ``codex
            # queue`` invocation, ever, for this receipt).
            start_outcome = await self._start_queued_head(thread_id, dispatch_key)
            if not start_outcome.started:
                self._channels.record_ci_repair_attempt_failed(
                    project_key,
                    wake.merge_sha,
                    reason=start_outcome.reason,
                    token=token,
                )
                return QueueDeliveryResult(
                    delivered=False,
                    attempts=1,
                    thread_id=thread_id,
                    generation=generation,
                    reason=start_outcome.reason,
                    policy_applied=start_outcome.policy_applied,
                    policy_sandbox=start_outcome.sandbox,
                    policy_reason=start_outcome.reason,
                )
            recorded = self._channels.mark_ci_repair_delivered(
                project_key,
                wake.merge_sha,
                thread_id=thread_id,
                generation=generation,
                token=token,
                dispatch_key=dispatch_key,
            )
            if not recorded:
                self._channels.record_ci_repair_attempt_failed(
                    project_key,
                    wake.merge_sha,
                    reason="redelivery_required",
                    token=token,
                )
                return QueueDeliveryResult(
                    delivered=False,
                    attempts=1,
                    thread_id=thread_id,
                    generation=generation,
                    reason="redelivery_required",
                )
            return QueueDeliveryResult(
                delivered=True,
                attempts=1,
                thread_id=thread_id,
                generation=generation,
                reason="delivered",
                policy_applied=start_outcome.policy_applied,
                policy_sandbox=start_outcome.sandbox,
                policy_reason=start_outcome.reason,
                started=True,
            )
        # ``codex queue`` reported failure, so nothing was enqueued under
        # this receipt -- but a failure AFTER the CLI accepted the item is
        # indistinguishable here, so the receipt is kept and reconciled by
        # the next claimant rather than cleared on this report alone.
        self._channels.record_ci_repair_attempt_failed(
            project_key, wake.merge_sha, reason=failure, token=token
        )
        return QueueDeliveryResult(
            delivered=False,
            attempts=1,
            thread_id=thread_id,
            generation=generation,
            reason=failure,
        )

    @property
    def owner_endpoint_available(self) -> bool:
        """True when a desktop-owned path backs turn starts: the desktop
        IPC owner adapter, or a control-socket proxy factory."""

        return self._owner_start is not None or self._rpc_factory is not None

    def _cwd_for(
        self, project_key: str, event: WakeEvent | None = None
    ) -> str | None:
        if self._cwd_for_event is not None and event is not None:
            try:
                exact = self._cwd_for_event(project_key, event)
            except Exception:
                exact = None
            if exact is not None:
                return str(exact)
        if self._cwd_for_project is None:
            return None
        try:
            value = self._cwd_for_project(project_key)
        except Exception:
            return None
        return None if value is None else str(value)

    async def _ci_repair_dispatched(
        self,
        thread_id: str,
        dispatch_key: str,
        *,
        dispatched_at: str | None,
    ) -> DispatchProof | None:
        """Prove from the exact downstream thread whether an envelope
        carrying ``dispatch_key`` already landed there, and SEPARATELY
        whether a turn was ever started from it (operator review,
        exactly-once external dispatch; INFRA-249 correction, Reviewer
        packet 1(a)).

        Reads, over one short-lived App Server connection, the thread's
        whole queue (``thread/queue/list``, paginated to the end) and
        the user messages of its turns (``thread/turns/list`` newest
        first + ``thread/items/list``), paginated until either the token
        is found, the history is provably exhausted, or every remaining
        turn is older than the recorded dispatch receipt
        (``dispatched_at``).

        A queue-list hit is NEVER, on its own, proof that no turn has
        started: a lost-response or listing-visibility race can leave
        the SAME envelope visible in the queue at the same moment its
        userMessage already exists in turn history, so the API gives no
        durable mutual-exclusion between the two. Started evidence
        therefore DOMINATES -- the turn history is always consulted too,
        never skipped just because the queue already hit -- and a
        turn-history (userMessage) hit returns
        ``DispatchProof(landed=True, started=True)``: never a second
        bounded start for the same dispatch. Only once the turn-history
        scan is itself valid and COMPLETE with no such hit does a
        queue-list hit resolve to ``DispatchProof(landed=True,
        started=False)`` -- enqueue evidence only, so the caller still
        owes the bounded ``thread/queue/start``. Neither hit, with both
        scans COMPLETE, returns ``DispatchProof(landed=False,
        started=False)``. ``None``: the thread could not be proven
        either way -- a connection or request failure, a malformed or
        missing response shape, a cursor gap or cycle, or coverage that
        ran out before the history did -- and the caller must NOT invoke
        (or start) on that: a truncated history is never proof of
        absence, and a duplicate Reviewer wake is exactly what this
        proof exists to prevent.

        The guarantee this supports is exactly-once dispatch PER READY
        REVIEWER BINDING: a wake whose receipt names a since-retired
        thread/generation is deliberately dispatched once more to the
        live binding (the retired thread can no longer act on it), so a
        channel replacement mid-flight yields one wake per binding, never
        two on the same binding.
        """

        factory = self._rpc_factory
        if factory is None:
            return None
        needle = f" event={dispatch_key} "
        try:
            client = factory()
            await client.start()
        except Exception:
            return None
        try:
            queued = await self._scan_queue_for(client, thread_id, needle)
            if queued is None:
                return None
            # Always consult the turn history too, even on a queue hit:
            # started evidence dominates (see the docstring above).
            started = await self._scan_turns_for(
                client, thread_id, needle, dispatched_at=dispatched_at
            )
            if started is None:
                return None
            if started:
                return DispatchProof(landed=True, started=True)
            if queued:
                return DispatchProof(landed=True, started=False)
            return DispatchProof(landed=False, started=False)
        except Exception:
            return None
        finally:
            with suppress(Exception):
                await client.close()

    async def _scan_queue_for(
        self, client: Any, thread_id: str, needle: str
    ) -> bool | None:
        """Every queued item of the thread, paginated to the end. ``None``
        on any malformed page, item, cursor gap/cycle, or page-cap hit."""

        seen_cursors: set[str] = set()
        cursor: str | None = None
        for _ in range(_DISPATCH_PROBE_MAX_PAGES):
            params: dict[str, Any] = {"threadId": thread_id}
            if cursor is not None:
                params["cursor"] = cursor
            listing = await client.request(THREAD_QUEUE_LIST, params, self._timeout)
            if not isinstance(listing, dict):
                return None
            items = listing.get("items")
            if not isinstance(items, list):
                return None
            for item in items:
                if not isinstance(item, dict):
                    return None
                text = item.get("text")
                if not isinstance(text, str):
                    return None
                if needle in f" {text} ":
                    return True
            cursor = _next_cursor(listing)
            if cursor is _MALFORMED_CURSOR:
                return None
            if cursor is None:
                return False
            if cursor in seen_cursors:
                return None
            seen_cursors.add(cursor)
        return None

    async def _scan_turns_for(
        self,
        client: Any,
        thread_id: str,
        needle: str,
        *,
        dispatched_at: str | None,
    ) -> bool | None:
        """Every turn's user messages, newest first, until the token is
        found, the history is exhausted, or every remaining turn provably
        predates the dispatch receipt. ``None`` on any malformed page,
        turn, entry, item, cursor gap/cycle, or page-cap hit."""

        seen_cursors: set[str] = set()
        cursor: str | None = None
        for _ in range(_DISPATCH_PROBE_MAX_PAGES):
            params: dict[str, Any] = {
                "threadId": thread_id,
                "limit": _DISPATCH_PROBE_TURNS,
                "sortDirection": "desc",
            }
            if cursor is not None:
                params["cursor"] = cursor
            turns_result = await client.request(
                THREAD_TURNS_LIST, params, self._timeout
            )
            if not isinstance(turns_result, dict):
                return None
            turns = turns_result.get("data")
            if not isinstance(turns, list):
                return None
            for turn in turns:
                if not isinstance(turn, dict):
                    return None
                turn_id = turn.get("id")
                if not isinstance(turn_id, str) or not turn_id:
                    return None
                landed = await self._scan_turn_items_for(
                    client, thread_id, turn_id, needle
                )
                if landed is None or landed:
                    return landed
                if _turn_predates(turn, dispatched_at):
                    # Newest-first: every remaining turn is older than the
                    # receipt, so the envelope cannot be among them.
                    return False
            cursor = _next_cursor(turns_result)
            if cursor is _MALFORMED_CURSOR:
                return None
            if cursor is None:
                return False
            if cursor in seen_cursors:
                return None
            seen_cursors.add(cursor)
        return None

    async def _scan_turn_items_for(
        self, client: Any, thread_id: str, turn_id: str, needle: str
    ) -> bool | None:
        seen_cursors: set[str] = set()
        cursor: str | None = None
        for _ in range(_DISPATCH_PROBE_MAX_PAGES):
            params: dict[str, Any] = {"threadId": thread_id, "turnId": turn_id}
            if cursor is not None:
                params["cursor"] = cursor
            items_result = await client.request(
                THREAD_ITEMS_LIST, params, self._timeout
            )
            if not isinstance(items_result, dict):
                return None
            data = items_result.get("data")
            if not isinstance(data, list):
                return None
            for entry in data:
                if not isinstance(entry, dict):
                    return None
                item = entry.get("item")
                if not isinstance(item, dict):
                    return None
                if item.get("type") != "userMessage":
                    continue
                text = item.get("text")
                if not isinstance(text, str):
                    return None
                if needle in f" {text} ":
                    return True
            cursor = _next_cursor(items_result)
            if cursor is _MALFORMED_CURSOR:
                return None
            if cursor is None:
                return False
            if cursor in seen_cursors:
                return None
            seen_cursors.add(cursor)
        return None

    # -- INFRA-318: owner-only admission proof from the Desktop transcript
    #
    # When no App Server proof surface exists (no owner-control proxy
    # socket) but the managed Desktop-owner adapter does, the exact task
    # is delivered and PROVEN through that adapter alone: its transcript
    # (:meth:`OwnerTurnStarter.thread_transcript`) decides eligibility
    # before any start, ``OwnerTurnStarter.start`` is the only start, and
    # the same transcript, polled under the single admission deadline,
    # supplies the ``turn_item`` proof -- a NEW turn (absent from the
    # pre-start transcript) whose ``userMessage`` carries the COMPLETE
    # rendered input and started at or after the dispatch receipt. Every
    # refusal keeps the receipt and leaves the wake retryable without a
    # resend; a retry reconciles a live exact turn without a second
    # start. The RPC-backed path above is untouched.

    def _owner_transcript_reader(self) -> Any:
        """The managed owner adapter's transcript surface, or ``None``
        when no proof-capable owner adapter is wired."""

        owner = self._owner_start
        if owner is None:
            return None
        reader = getattr(owner, "thread_transcript", None)
        return reader if callable(reader) else None

    async def _read_owner_transcript(
        self, thread_id: str, deadline: _AdmissionDeadline
    ) -> Any:
        """One bounded transcript read (``None`` on any failure, expiry,
        another thread's snapshot, an open newer edge, or an unreadable
        queue -- all uncertainty)."""

        reader = self._owner_transcript_reader()
        remaining = deadline.remaining()
        if reader is None or remaining <= 0:
            return None
        try:
            transcript = await asyncio.wait_for(reader(thread_id), timeout=remaining)
        except Exception:
            return None
        if not owner_transcript_is_current(transcript, thread_id):
            return None
        return transcript

    @staticmethod
    def _exact_turn_items(transcript: Any, rendered: str) -> list[tuple[Any, Any]]:
        """Every ``(turn, item)`` whose ``userMessage`` text is exactly
        ``rendered`` -- id-less items INCLUDED (Sol 44fdc2ba C07): an
        unidentifiable exact match is uncertainty that must be counted
        before any proof is attempted, never filtered away to
        manufacture uniqueness."""

        hits: list[tuple[Any, Any]] = []
        for turn in transcript.turns:
            for item in turn.items:
                if item.kind == "userMessage" and item.text == rendered:
                    hits.append((turn, item))
        return hits

    @staticmethod
    def _owner_evidence_defect(
        hits: list[tuple[Any, Any]], thread_id: str
    ) -> str | None:
        """Why the exact matches under consideration cannot bind a proof
        (Sol 44fdc2ba C06/C07): an item with no id, or an item observed
        in a turn the native snapshot attributes to ANOTHER task. The
        requested task identity is never substituted over contradictory
        native evidence."""

        for turn, item in hits:
            if not item.item_id:
                return "an exact user item carries no item id"
            if turn.thread_id is not None and turn.thread_id != thread_id:
                return f"an exact user item sits in another task's turn {turn.turn_id}"
        return None

    def _consumed_turn_ids(self, project_key: str, event_id: str) -> frozenset[str]:
        """Provider turns an explicitly authorized strict continuation
        (INFRA-317 ``wake-stall-completed-turn``) has already CONSUMED
        for this wake, read from the durable stall markers. Ordinary
        reconciliation never binds a receipt to one of them again (Sol
        44fdc2ba C04), and an owner-only fresh start never counts one
        as the new turn."""

        reader = getattr(self._channels, "consumed_turn_ids", None)
        if not callable(reader):
            return frozenset()
        return frozenset(str(turn_id) for turn_id in reader(project_key, event_id))

    def _owner_turn_proof(
        self,
        project_key: str,
        event: WakeEvent,
        thread_id: str,
        generation: int,
        receipt: WakeDispatch,
        turn: Any,
        item: Any,
    ) -> AdmissionProof | None:
        """A ``turn_item`` proof from an owner-transcript turn: admitted
        at the turn's own start, which must be parseable and at or after
        the receipt (Sol C02); the turn must carry an item id and must
        not be attributed by the native snapshot to another task (Sol
        44fdc2ba C06); ``None`` otherwise."""

        verdict = _admission_verdict(turn.started_at, None, receipt.dispatched_at)
        if verdict != "admitted" or not isinstance(turn.started_at, str):
            return None
        if not item.item_id or (
            turn.thread_id is not None and turn.thread_id != thread_id
        ):
            return None
        return AdmissionProof(
            kind="turn_item",
            project_key=project_key,
            event_id=event.event_id,
            issue_id=event.issue_id,
            candidate_sha=event.candidate_sha,
            thread_id=thread_id,
            generation=generation,
            input_digest=wake_input_digest(item.text),
            dispatch_key=receipt.dispatch_key,
            dispatched_at=receipt.dispatched_at,
            observed_at=self._now().isoformat(),
            turn_id=turn.turn_id,
            item_id=item.item_id,
            turn_created_at=turn.started_at,
            turn_status=turn.status,
            admitted_at=turn.started_at,
        )

    def _stale_activity_superseded(
        self,
        project_key: str,
        thread_id: str,
        generation: int,
        transcript: Any,
    ) -> bool:
        """True only when a durable INFRA-320 supersession marker for this
        EXACT identity names a turn that this CURRENT, live transcript
        still proves terminal, newest, and uncontested -- re-verifying
        every predicate here rather than trusting the marker alone, so a
        turn that has since become genuinely active again (a new turn, a
        newly queued request) is never treated as stale."""

        if self._superseded_turn is None:
            return False
        if transcript.queued_texts:
            return False
        turns = list(transcript.turns)
        if not turns:
            return False
        try:
            marker_turn_id = self._superseded_turn(project_key, thread_id, generation)
        except Exception:
            return False
        if not marker_turn_id:
            return False
        named = next(
            (turn for turn in turns if turn.turn_id == marker_turn_id), None
        )
        if named is None or named.status not in _IDLE_TURN_STATUSES:
            return False
        for turn in turns:
            if turn.turn_id == marker_turn_id:
                continue
            if turn.status == "inProgress":
                return False
            if (
                named.started_at is not None
                and turn.started_at is not None
                and turn.started_at > named.started_at
            ):
                return False
        return True

    def _owner_only_pending(
        self,
        project_key: str,
        event: WakeEvent,
        thread_id: str,
        generation: int,
        claim_token: str,
        *,
        reason: str,
        attempts: int = 0,
        policy_reason: str | None = None,
        failure: bool = False,
        detail: str | None = None,
    ) -> QueueDeliveryResult:
        """Release the claim (recording a delivery failure only after an
        actual send), journal the retry reason, keep the receipt.

        ``detail`` (INFRA-380 packet 5) names which shape produced an
        ``ADMISSION_IDENTITY_AMBIGUOUS`` reason -- carried onto both the
        journal entry and the returned result so a caller (and the
        queue-status projection) can report the blocked reason
        explicitly rather than the bare, shape-less reason string.
        """

        if failure:
            self._channels.record_delivery_failure(
                project_key, thread_id=thread_id, generation=generation
            )
        self._channels.record_wake_attempt_failed(
            project_key, event.event_id, claim_token=claim_token
        )
        self._emit(
            project_key,
            "wake_admission.retry_pending",
            event.event_id,
            thread_id=thread_id,
            reason=reason,
            **({"detail": detail} if detail is not None else {}),
        )
        return QueueDeliveryResult(
            delivered=False,
            attempts=attempts,
            thread_id=thread_id,
            generation=generation,
            reason=reason,
            policy_reason=policy_reason,
            detail=detail,
        )

    async def _deliver_owner_only(
        self,
        project_key: str,
        event: WakeEvent,
        thread_id: str,
        generation: int,
        claim_token: str,
        rendered: str,
        digest: str,
    ) -> QueueDeliveryResult:
        deadline = self._admission_deadline()
        receipt = self._channels.wake_dispatch(project_key, event.event_id)
        if receipt is not None and (
            receipt.thread_id != thread_id
            or receipt.generation != generation
            or receipt.input_digest != digest
        ):
            # The binding or the candidate's content moved on; whatever
            # landed under the old receipt is orphaned with it.
            self._channels.clear_wake_dispatch(
                project_key, event.event_id, claim_token=claim_token
            )
            receipt = None

        transcript = await self._read_owner_transcript(thread_id, deadline)
        if transcript is None:
            # A transient, unreadable owner snapshot (INFRA-380): never
            # proof of anything, but distinct from a real exact-turn
            # ambiguity so channel-scoped recovery can see the streak.
            return self._owner_only_pending(
                project_key,
                event,
                thread_id,
                generation,
                claim_token,
                reason=OWNER_UNREADABLE,
                failure=True,
            )

        hits = self._exact_turn_items(transcript, rendered)
        consumed = self._consumed_turn_ids(project_key, event.event_id)

        # 1. Reconcile a LIVE exact turn: the input is already running
        #    in the task (a lost start response) -- never start over it.
        #    ALL relevant evidence is counted together first (Sol 8a318b17
        #    C07): every live exact match plus, under a retained receipt,
        #    every ended exact match started at or after that receipt; an
        #    unidentified or foreign match anywhere in that set, or more
        #    than one match, is uncertainty -- never "the live one wins".
        live = [(turn, item) for turn, item in hits if turn.status == "inProgress"]
        relevant = list(live)
        if receipt is not None:
            for turn, item in hits:
                if turn.status == "inProgress" or turn.turn_id in consumed:
                    continue
                verdict = _admission_verdict(
                    turn.started_at, None, receipt.dispatched_at
                )
                if verdict == "admitted":
                    relevant.append((turn, item))
                elif verdict == "uncertain":
                    return self._owner_only_pending(
                        project_key,
                        event,
                        thread_id,
                        generation,
                        claim_token,
                        reason="admission_uncertain",
                    )
        relevant_defect = self._owner_evidence_defect(relevant, thread_id)
        if len(relevant) > 1 or relevant_defect is not None:
            # INFRA-380 packet 5: this is DURABLE identity ambiguity, not
            # a transient visibility gap -- the same native evidence
            # (a foreign/id-less item, or more than one relevant exact
            # turn) re-reads identically on every retry and restart, so
            # it can never self-resolve the way ``admission_uncertain``
            # does. Stamp the channel like the owner_* reasons so
            # channel-scoped recovery sees the streak; the wake stays
            # pending, never resent, never discarded.
            return self._owner_only_pending(
                project_key,
                event,
                thread_id,
                generation,
                claim_token,
                reason=ADMISSION_IDENTITY_AMBIGUOUS,
                detail=relevant_defect
                or "multiple relevant exact turns match this input",
                failure=True,
            )
        if live:
            turn, item = live[0]
            proof = (
                None
                if receipt is None
                else self._owner_turn_proof(
                    project_key, event, thread_id, generation, receipt, turn, item
                )
            )
            if proof is None:
                # A live exact turn this attempt cannot bind a proof to
                # (no receipt at all, or the item/turn evidence itself
                # will never qualify): DURABLE identity ambiguity
                # (INFRA-380 packet 5), never a second start on top of
                # it and never "uncertain" -- the same unbindable
                # evidence re-reads identically on every retry.
                return self._owner_only_pending(
                    project_key,
                    event,
                    thread_id,
                    generation,
                    claim_token,
                    reason=ADMISSION_IDENTITY_AMBIGUOUS,
                    detail="a live exact turn has no bindable receipt",
                    failure=True,
                )
            self._emit(
                project_key,
                "wake_admission.reconciled",
                event.event_id,
                thread_id=thread_id,
                generation=generation,
                kind=proof.kind,
            )
            return self._commit_admission(
                project_key,
                event,
                thread_id,
                generation,
                claim_token,
                proof,
                reason="reconciled_admitted",
                policy_applied=True,
                policy_sandbox="thread_settings",
                started_override=True,
            )

        # 2. A retained receipt with no live exact turn: the earlier send
        #    either never landed or its turn already ENDED. An ended exact
        #    turn started at or after the receipt IS this receipt's
        #    admission (a lost start response whose turn has since
        #    finished) and is reconciled with no further start -- one
        #    total start per receipt, ever (Sol 44fdc2ba C04). Completed
        #    evidence never authorizes a fresh start: the only supported
        #    continuation is the explicitly authorized strict one
        #    (INFRA-317), which retires this receipt durably first. No
        #    visible landing at all is "not yet visible" and never a
        #    resend (Sol C05).
        if receipt is not None:
            ended: list[tuple[Any, Any]] = []
            for turn, item in hits:
                if turn.status == "inProgress" or turn.turn_id in consumed:
                    continue
                verdict = _admission_verdict(
                    turn.started_at, None, receipt.dispatched_at
                )
                if verdict == "uncertain":
                    return self._owner_only_pending(
                        project_key,
                        event,
                        thread_id,
                        generation,
                        claim_token,
                        reason="admission_uncertain",
                    )
                if verdict == "admitted":
                    ended.append((turn, item))
            ended_defect = self._owner_evidence_defect(ended, thread_id)
            if len(ended) > 1 or ended_defect:
                # INFRA-380 packet 5: durable identity ambiguity -- see
                # the identical reasoning above for ``relevant``.
                return self._owner_only_pending(
                    project_key,
                    event,
                    thread_id,
                    generation,
                    claim_token,
                    reason=ADMISSION_IDENTITY_AMBIGUOUS,
                    detail=ended_defect
                    or "multiple ended exact turns match this input",
                    failure=True,
                )
            if ended:
                turn, item = ended[0]
                proof = self._owner_turn_proof(
                    project_key, event, thread_id, generation, receipt, turn, item
                )
                if proof is None:
                    # Durable identity ambiguity (INFRA-380 packet 5):
                    # an ended exact turn this receipt cannot bind a
                    # proof to -- the only supported continuation is the
                    # explicitly authorized strict one (INFRA-317).
                    return self._owner_only_pending(
                        project_key,
                        event,
                        thread_id,
                        generation,
                        claim_token,
                        reason=ADMISSION_IDENTITY_AMBIGUOUS,
                        detail="an ended exact turn has no bindable receipt",
                        failure=True,
                    )
                self._emit(
                    project_key,
                    "wake_admission.reconciled",
                    event.event_id,
                    thread_id=thread_id,
                    generation=generation,
                    kind=proof.kind,
                )
                return self._commit_admission(
                    project_key,
                    event,
                    thread_id,
                    generation,
                    claim_token,
                    proof,
                    reason="reconciled_admitted",
                    policy_applied=True,
                    policy_sandbox="thread_settings",
                    started_override=True,
                )

        # 3. Eligibility for a FRESH start: the exact task must be idle now,
        #    UNLESS the exact non-idle reading is itself proven stale
        #    (INFRA-320): a durable ``reviewer.terminal_turn_superseded``
        #    marker names a turn that IS present on this live transcript,
        #    IS terminal right now, is the newest turn on the thread, and
        #    no OTHER turn is in progress and no request is queued. Any
        #    other shape -- no marker, a marker for a different turn, a
        #    genuinely in-progress named turn, a newer turn, or queued
        #    input -- stays exactly ``task_active`` as before.
        if (
            transcript.runtime_status != "idle"
            or any(turn.status == "inProgress" for turn in transcript.turns)
            or transcript.queued_texts
        ) and not self._stale_activity_superseded(
            project_key, thread_id, generation, transcript
        ):
            return self._owner_only_pending(
                project_key,
                event,
                thread_id,
                generation,
                claim_token,
                reason="task_active",
            )

        # 3.5. A readable snapshot whose only defect is an unattributable
        #    desktop-local optimistic entry (INFRA-380: ``turnId=null``,
        #    no items), while the runtime is idle and no request is
        #    queued: an id-less entry is never delivery proof (kept from
        #    C06/C07 above -- it never even reaches ``hits``), and it is
        #    never grounds for a fresh start either. Refused distinctly
        #    from ``task_active``/``admission_uncertain`` so a
        #    channel-scoped recovery can retry once the desktop clears
        #    the entry, without filing a per-candidate decision.
        if (
            transcript.unidentified_entries
            and transcript.runtime_status == "idle"
            and not transcript.queued_texts
        ):
            return self._owner_only_pending(
                project_key,
                event,
                thread_id,
                generation,
                claim_token,
                reason=OWNER_STALE_ENTRY,
                failure=True,
            )

        # 4. A retained receipt whose landing is not yet visible is "not yet
        #    visible", never a resend (Sol C05) and never a fresh start
        #    (Sol 44fdc2ba C04): only the explicitly authorized strict
        #    continuation (INFRA-317) retires a receipt.
        if receipt is not None:
            return self._owner_only_pending(
                project_key,
                event,
                thread_id,
                generation,
                claim_token,
                reason="admission_pending",
            )

        # 5. Start through the owner, under a durable receipt, inside the
        #    SAME single admission deadline (Sol 44fdc2ba C08): a budget
        #    already spent on eligibility never starts anything.
        if deadline.remaining() <= 0:
            return self._owner_only_pending(
                project_key,
                event,
                thread_id,
                generation,
                claim_token,
                reason="admission_uncertain",
            )
        dispatch = self._channels.record_wake_dispatch(
            project_key,
            event.event_id,
            claim_token=claim_token,
            thread_id=thread_id,
            generation=generation,
            input_digest=digest,
        )
        if dispatch is None:
            self._channels.record_wake_attempt_failed(
                project_key, event.event_id, claim_token=claim_token
            )
            return QueueDeliveryResult(
                delivered=False,
                attempts=0,
                thread_id=thread_id,
                generation=generation,
                reason="redelivery_required",
            )
        known_turns = {turn.turn_id for turn in transcript.turns}
        self._emit(
            project_key,
            "wake_admission.requested",
            event.event_id,
            thread_id=thread_id,
            path="owner_only",
        )
        assert self._owner_start is not None
        try:
            outcome = await asyncio.wait_for(
                self._owner_start.start(
                    thread_id, rendered, cwd=self._cwd_for(project_key, event)
                ),
                timeout=max(deadline.remaining(), 0.0),
            )
        except asyncio.CancelledError:
            # Cancelled after a possible admission: the receipt stays and
            # the claim is released, so a retry reconciles exactly.
            self._channels.record_wake_attempt_failed(
                project_key, event.event_id, claim_token=claim_token
            )
            self._emit(
                project_key,
                "wake_admission.retry_pending",
                event.event_id,
                thread_id=thread_id,
                reason="owner_start_cancelled",
            )
            raise
        except TimeoutError:
            # The single budget expired inside the owner start: the
            # owner may still have admitted the turn. Receipt retained;
            # never a second start on the strength of a timeout.
            outcome = None
            outcome_reason = "owner_start_timeout"
        except Exception as error:
            # A lost response: the owner may have started the turn.
            outcome = None
            outcome_reason = f"owner_start_failed: {error}"
        else:
            outcome_reason = getattr(outcome, "reason", None)
        if outcome is not None and getattr(outcome, "refused", False):
            # The receipt is RETAINED (Sol 44fdc2ba C04): a refusal is
            # not proof nothing was admitted, and an ordinary retry
            # without new proof must never start again on its own.
            return self._owner_only_pending(
                project_key,
                event,
                thread_id,
                generation,
                claim_token,
                reason="owner_start_refused",
                attempts=1,
                policy_reason=outcome_reason,
                failure=True,
            )

        # 6. Prove the NEW exact turn from the transcript, bounded.
        proof, last = await self._poll_owner_admission(
            project_key,
            event,
            thread_id,
            generation,
            rendered,
            dispatch,
            known_turns,
            deadline,
        )
        if proof is not None:
            self._emit(
                project_key,
                "wake_admission.admitted",
                event.event_id,
                thread_id=thread_id,
                kind=proof.kind,
            )
            return self._commit_admission(
                project_key,
                event,
                thread_id,
                generation,
                claim_token,
                proof,
                reason="owner_started",
                attempts=1,
                policy_applied=True,
                policy_sandbox="thread_settings",
                policy_reason=outcome_reason,
            )
        return self._owner_only_pending(
            project_key,
            event,
            thread_id,
            generation,
            claim_token,
            reason="admission_unproven" if last is False else "admission_uncertain",
            attempts=1,
            policy_reason=outcome_reason,
            failure=True,
        )

    async def _poll_owner_admission(
        self,
        project_key: str,
        event: WakeEvent,
        thread_id: str,
        generation: int,
        rendered: str,
        dispatch: WakeDispatch,
        known_turns: set[str],
        deadline: _AdmissionDeadline,
    ) -> tuple[AdmissionProof | None, Literal[False] | None]:
        """Poll the owner transcript, every ``admission_poll_seconds``
        and never past ``deadline``, for ONE new turn (absent from the
        pre-start transcript) whose ``userMessage`` carries the complete
        rendered input and started at or after the receipt. Returns the
        proof, else ``(None, False)`` when the last complete read showed
        no such turn and ``(None, None)`` when the last read was
        unverifiable (the deadline included)."""

        attempts = max(
            1, math.ceil(self._admission_wait_seconds / self._admission_poll_seconds)
        )
        last: Literal[False] | None = None
        for attempt in range(attempts):
            transcript = await self._read_owner_transcript(thread_id, deadline)
            if transcript is None:
                last = None
            else:
                fresh = [
                    (turn, item)
                    for turn, item in self._exact_turn_items(transcript, rendered)
                    if turn.turn_id not in known_turns
                ]
                if len(fresh) > 1 or (
                    fresh and self._owner_evidence_defect(fresh, thread_id) is not None
                ):
                    last = None
                elif fresh:
                    turn, item = fresh[0]
                    proof = self._owner_turn_proof(
                        project_key, event, thread_id, generation, dispatch, turn, item
                    )
                    if proof is not None:
                        return proof, None
                    last = None
                else:
                    last = False
            if attempt < attempts - 1:
                remaining = deadline.remaining()
                if remaining <= 0:
                    return None, None
                await self._sleep(min(self._admission_poll_seconds, remaining))
        if deadline.remaining() <= 0 and last is False:
            return None, None
        return None, last

    # -- INFRA-303 Gap 2 / INFRA-301: provider-task input admission proof
    #
    # Everything below proves that a candidate wake's rendered INPUT
    # actually reached the preserved Reviewer task, mirroring the
    # CI-repair dispatch-receipt precedent above (``_ci_repair_dispatched``,
    # ``_scan_queue_for``, ``_scan_turns_for``, ``_scan_turn_items_for``,
    # ``_turn_predates``): a receipt written BEFORE any external call,
    # reconciliation from that receipt on every retry, and a bounded proof
    # before a delivery is ever marked complete. Nothing here is ever
    # "absent" from an incomplete or malformed scan -- only from a
    # COMPLETE one.
    #
    # Sol correction 1ac287d8 (INFRA-301):
    #   C01 -- a match is the COMPLETE observed text equal to the exact
    #          dispatched input (contract prefix included), never a
    #          substring carrying the event id; the proof's digest is
    #          computed from the observed text and must equal the
    #          receipt's.
    #   C02 -- a match counts only with an authoritative, parseable,
    #          aware admission timestamp at or after the dispatch
    #          receipt: the item's own timestamp, or its turn's creation
    #          time when the item carries none and the turn itself was
    #          created after the dispatch (a steer into an older turn
    #          needs the item's own timestamp). Missing/unparseable/
    #          naive evidence is uncertainty, never proof.
    #   C04 -- one monotonic deadline (``admission_wait_seconds``) spans
    #          every connect, scan, page, poll and bounded cleanup of an
    #          admission attempt; on expiry the attempt reports
    #          uncertainty, keeps the receipt, and releases the claim.
    #   C05 -- a complete-but-empty scan is never authoritative refusal:
    #          the receipt is retained and reconciled on every retry;
    #          only an explicit definitive refusal at send time clears
    #          it so a resend is provably safe.

    def _commit_admission(
        self,
        project_key: str,
        event: WakeEvent,
        thread_id: str,
        generation: int,
        claim_token: str,
        proof: AdmissionProof,
        *,
        reason: str,
        attempts: int = 0,
        policy_applied: bool = False,
        policy_sandbox: str | None = None,
        policy_reason: str | None = None,
        started_override: bool | None = None,
    ) -> QueueDeliveryResult:
        """Persist one proven :class:`AdmissionProof` atomically with the
        claimed -> delivered CAS, and report the bounded outcome. A CAS
        miss (the claim lapsed, the channel moved under us, or the
        proof does not bind to the row's receipt/candidate -- Sol C01)
        reports ``redelivery_required`` rather than a false success --
        the receipt and proof were never wasted, since the next claimant
        reconciles from the still-durable receipt. ``started_override``
        names the true started state when it differs from "the CAS
        itself succeeded" -- e.g. a queue-receipt reconciliation left
        queued behind a genuinely active turn, never started on
        purpose."""

        recorded = self._channels.record_wake_delivery_success(
            project_key,
            thread_id=thread_id,
            generation=generation,
            event_id=event.event_id,
            claim_token=claim_token,
            candidate_sha=event.candidate_sha,
            admission=proof,
        )
        started = bool(recorded)
        if recorded and started_override is not None:
            started = started_override
        return QueueDeliveryResult(
            delivered=bool(recorded),
            attempts=attempts,
            thread_id=thread_id,
            generation=generation,
            reason=reason if recorded else "redelivery_required",
            policy_applied=policy_applied,
            policy_sandbox=policy_sandbox,
            policy_reason=policy_reason,
            started=started,
        )

    async def _start_head_if_safe(
        self, project_key: str, event_id: str, thread_id: str
    ) -> tuple[_ThreadState, _QueuePolicyStart]:
        """The ONE gate every start of an already-queued head goes
        through (Sol C03): a fresh dispatch, an identical retry of a
        delivered/admitted wake, and a queue-receipt reconciliation
        alike. ``"active"`` (a live turn, or anything that cannot be
        proven otherwise) performs NO external action at all -- no
        ``thread/resume``, no ``thread/queue/start``, no
        ``turn/interrupt`` -- and leaves the head queued. ``"stale"``
        (proven by :meth:`_classify_thread_state`) interrupts exactly
        that turn first. Only an idle thread, or one just recovered,
        reaches the bounded start, which starts the owned head at most
        once (a head already started is no longer in the queue)."""

        state = await self._classify_thread_state(thread_id)
        if state.kind == "active":
            return state, _QueuePolicyStart(
                started=False,
                policy_applied=False,
                sandbox=None,
                reason="queued_behind_active_turn",
            )
        if state.kind == "stale":
            assert state.turn_id is not None
            await self._interrupt_stale_turn(thread_id, state.turn_id)
            self._emit(
                project_key,
                "wake_admission.stale_turn_recovered",
                event_id,
                thread_id=thread_id,
                turn_id=state.turn_id,
            )
        return state, await self._start_queued_head(thread_id, event_id)

    async def _classify_thread_state(self, thread_id: str) -> _ThreadState:
        """Stale-versus-genuinely-active classification of a thread's
        newest turn (INFRA-301 item 1; Sol C06).

        No turn at all, or a newest turn whose status is one of the
        recognized ENDED statuses (:data:`_IDLE_TURN_STATUSES`), is
        ``"idle"`` -- eligible for an owner-started turn exactly as
        before INFRA-301; a missing, null, non-string or unrecognized
        status is uncertainty and classifies as ``"active"`` (Sol
        1eab7d17 C02). An ``inProgress`` turn is ``"stale"`` only
        when THREE independent pieces of evidence agree: the turn's own
        creation timestamp is parseable, aware and strictly BEFORE the
        host's boot time (a pre-reboot turn, never a post-boot one);
        its PERSISTED PROGRESS (every ``thread/items/list`` entry's
        timestamp) is fully interpretable and never reaches the boot
        time; AND the desktop's OWNER-ROUTED activity snapshot
        (:meth:`OwnerTurnStarter.thread_activity` ->
        ``conversation_is_active``) explicitly reports no live
        activity.

        Everything short of that proof -- no ``rpc_factory``, a
        refused connection, a malformed listing, no boot-time reader,
        a turn with no parseable/aware creation time, a post-boot turn
        (even with an empty history), any progress entry whose
        timestamp is missing, malformed or naive, an unverifiable items
        scan, or an inconclusive/unavailable owner-activity snapshot --
        classifies as ``"active"``: a genuinely active task must never
        be interrupted, and neither must one this cannot fully prove
        stale, so everything ambiguous fails closed toward "active"
        (the queue path), never toward an interrupt or an owner-start
        that could clobber real work.
        """

        factory = self._rpc_factory
        if factory is None:
            return _ThreadState(kind="active")
        try:
            client = factory()
            await client.start()
        except Exception:
            return _ThreadState(kind="active")
        try:
            result = await client.request(
                THREAD_TURNS_LIST,
                {"threadId": thread_id, "limit": 1, "sortDirection": "desc"},
                self._timeout,
            )
        except Exception:
            return _ThreadState(kind="active")
        finally:
            with suppress(Exception):
                await client.close()
        if not isinstance(result, dict):
            return _ThreadState(kind="active")
        turns = result.get("data")
        if not isinstance(turns, list):
            return _ThreadState(kind="active")
        if not turns:
            return _ThreadState(kind="idle")
        newest = turns[0]
        if not isinstance(newest, dict):
            return _ThreadState(kind="active")
        status = newest.get("status")
        if not isinstance(status, str):
            # Sol 1eab7d17 C02: a missing, null or non-string status (a
            # number, an object) is never an idle state -- uncertain.
            return _ThreadState(kind="active")
        if status in _IDLE_TURN_STATUSES:
            return _ThreadState(kind="idle")
        if status != "inProgress":
            # Sol 1eab7d17 C02: a missing, null, non-string or
            # unrecognized status is not an authoritative idle state --
            # uncertain, so queued, never started over or interrupted.
            return _ThreadState(kind="active")
        turn_id = newest.get("id")
        if not isinstance(turn_id, str) or not turn_id:
            return _ThreadState(kind="active")

        boot = self._boot_time()
        if boot is None:
            return _ThreadState(kind="active")
        # Sol C06: authoritative pre-boot evidence for the EXACT turn
        # first -- a turn created at or after boot is live by
        # construction, and a turn whose creation time cannot be
        # interpreted is uncertain; neither is ever interrupted.
        created = parse_admission_moment(_turn_timestamp(newest))
        if created is None or created >= boot:
            return _ThreadState(kind="active")

        try:
            items_client = factory()
            await items_client.start()
        except Exception:
            return _ThreadState(kind="active")
        try:
            progress = await self._turn_progress_after_boot(
                items_client, thread_id, turn_id, boot
            )
        except Exception:
            progress = None
        finally:
            with suppress(Exception):
                await items_client.close()
        if progress is not False:
            # True (real progress after boot) or None (unverifiable):
            # never stale.
            return _ThreadState(kind="active")

        owner = self._owner_start
        activity = None
        if owner is not None and hasattr(owner, "thread_activity"):
            try:
                activity = await owner.thread_activity(thread_id)
            except Exception:
                activity = None
        if activity is None or activity.active is not False:
            # No owner wired, no snapshot, a live snapshot, or an
            # inconclusive one (``active is None``): fail closed.
            return _ThreadState(kind="active")
        return _ThreadState(kind="stale", turn_id=turn_id)

    async def _turn_progress_after_boot(
        self, client: Any, thread_id: str, turn_id: str, boot: datetime
    ) -> bool | None:
        """Persisted-progress evidence for :meth:`_classify_thread_state`
        (INFRA-301 item 1; Sol C06): ``True`` iff the turn's
        ``thread/items/list`` history carries at least one parseable,
        aware timestamp at or after ``boot`` -- real progress that could
        not have happened before this reboot. ``False`` only once the
        WHOLE item history is proven to carry nothing newer, with EVERY
        entry's timestamp interpretable; ``None`` (unverifiable) on
        anything malformed, a cursor gap, the page cap, or any entry
        whose timestamp is missing, unparseable or naive -- an entry
        that cannot be dated is never discarded as "no progress"."""

        seen_cursors: set[str] = set()
        cursor: str | None = None
        for _ in range(_DISPATCH_PROBE_MAX_PAGES):
            params: dict[str, Any] = {"threadId": thread_id, "turnId": turn_id}
            if cursor is not None:
                params["cursor"] = cursor
            try:
                items_result = await client.request(
                    THREAD_ITEMS_LIST, params, self._timeout
                )
            except Exception:
                return None
            if not isinstance(items_result, dict):
                return None
            data = items_result.get("data")
            if not isinstance(data, list):
                return None
            for entry in data:
                if not isinstance(entry, dict):
                    return None
                moment = parse_admission_moment(_entry_timestamp(entry))
                if moment is None:
                    return None
                if moment >= boot:
                    return True
            cursor = _next_cursor(items_result)
            if cursor is _MALFORMED_CURSOR:
                return None
            if cursor is None:
                return False
            if cursor in seen_cursors:
                return None
            seen_cursors.add(cursor)
        return None

    async def _interrupt_stale_turn(self, thread_id: str, turn_id: str) -> bool:
        """Interrupt exactly the proven-stale turn (INFRA-301 item 2),
        through supported Codex task control only (``turn/interrupt``,
        via the rpc factory). Best-effort: a refused or failed
        interrupt never blocks the recovery queue/steer that follows --
        Codex itself already treats a pre-reboot ``inProgress`` marker
        as abandoned, so this clears the App Server's own bookkeeping
        rather than gating the recovery on it. Returns whether the
        interrupt request was sent and acknowledged."""

        factory = self._rpc_factory
        if factory is None:
            return False
        try:
            client = factory()
            await client.start()
        except Exception:
            return False
        try:
            await client.request(
                TURN_INTERRUPT,
                {"threadId": thread_id, "turnId": turn_id},
                self._timeout,
            )
            return True
        except Exception:
            return False
        finally:
            with suppress(Exception):
                await client.close()

    # -- the single admission deadline (Sol C04) ------------------------

    def _admission_deadline(self) -> _AdmissionDeadline:
        return _AdmissionDeadline(self._monotonic, self._admission_wait_seconds)

    async def _bounded_connect(self, deadline: _AdmissionDeadline) -> Any:
        """Open one App Server connection within the remaining budget.
        Raises :class:`_DeadlineExpired` once the budget is spent (a
        ``wait_for`` timeout included); any other failure propagates."""

        factory = self._rpc_factory
        assert factory is not None
        remaining = deadline.remaining()
        if remaining <= 0:
            raise _DeadlineExpired
        client = factory()
        task = asyncio.ensure_future(client.start())
        done, _ = await asyncio.wait({task}, timeout=remaining)
        if task in done:
            task.result()  # re-raises a failed start
            return client
        # Sol 1eab7d17 C03: expiry mid-handshake must not let the
        # client's own cancellation path spend an independent
        # termination grace -- the process group is killed and reaped
        # first (``abort``), which makes the pending handshake fail
        # immediately; a plain double without ``abort`` is cancelled.
        await self._abort_client(client, task)
        raise _DeadlineExpired

    async def _bounded_request(
        self,
        client: Any,
        method: str,
        params: dict[str, Any],
        deadline: _AdmissionDeadline,
    ) -> Any:
        """One RPC call given only the SMALLER of the per-call timeout and
        the deadline's remaining budget -- never its own full timeout on
        top of the budget. Raises :class:`_DeadlineExpired` when the
        budget is already spent or runs out during the call."""

        remaining = deadline.remaining()
        if remaining <= 0:
            raise _DeadlineExpired
        timeout = min(self._timeout, remaining)
        try:
            return await asyncio.wait_for(
                client.request(method, params, timeout), timeout=timeout
            )
        except TimeoutError:
            raise _DeadlineExpired from None

    async def _bounded_close(self, client: Any) -> None:
        """Release a connection within a small fixed cleanup tolerance,
        so a slow close cannot extend the attempt past the deadline by
        more than :data:`_ADMISSION_CLEANUP_SECONDS` -- WITHOUT ever
        abandoning a live child (Sol 1eab7d17 C03): a close that does
        not finish inside the tolerance is followed by the client's
        ``abort`` (SIGKILL of the whole process group, reap, registry
        settlement), so cutting the graceful path short never leaves
        the process, its group, or its lease behind."""

        try:
            await asyncio.wait_for(client.close(), timeout=_ADMISSION_CLEANUP_SECONDS)
        except Exception:
            await self._abort_client(client, None)

    async def _abort_client(
        self, client: Any, task: asyncio.Future[Any] | None
    ) -> None:
        """Forced, bounded teardown of one admission connection: the
        client's ``abort`` (the production :class:`CodexRpcClient`
        kills its process group at once, reaps it and settles its
        lease) when it has one, then the still-pending ``start`` task,
        if any, is given the same tolerance to unwind (it fails fast
        once the process is gone; a double is cancelled)."""

        abort = getattr(client, "abort", None)
        if callable(abort):
            with suppress(Exception):
                await asyncio.wait_for(abort(), timeout=_ADMISSION_CLEANUP_SECONDS)
        else:
            # No forced path: cancel the pending start, then give the
            # ordinary close the same bounded tolerance.
            if task is not None and not task.done():
                task.cancel()
                await asyncio.wait({task}, timeout=_ADMISSION_CLEANUP_SECONDS)
            with suppress(Exception):
                await asyncio.wait_for(
                    client.close(), timeout=_ADMISSION_CLEANUP_SECONDS
                )
        if task is not None and not task.done():
            await asyncio.wait({task}, timeout=_ADMISSION_CLEANUP_SECONDS)
            if not task.done():
                task.cancel()
                await asyncio.wait({task}, timeout=_ADMISSION_CLEANUP_SECONDS)

    # -- exact-input, post-dispatch scans (Sol C01 / C02) ---------------

    async def _scan_queue_for_item(
        self,
        client: Any,
        thread_id: str,
        expected: str,
        *,
        dispatched_at: str,
        deadline: _AdmissionDeadline,
    ) -> _QueueItemMatch | Literal[False] | None:
        """The delivery queue's item whose COMPLETE text equals
        ``expected`` and whose own timestamp is parseable, aware and at
        or after ``dispatched_at``. ``False`` only once the WHOLE queue
        is proven to carry no such item, ``None`` on anything malformed
        or unverifiable -- including an exact-text item whose timestamp
        cannot be interpreted (uncertainty, never absence). An
        exact-text item dated BEFORE the dispatch is an earlier
        attempt's, never this one's."""

        seen_cursors: set[str] = set()
        cursor: str | None = None
        undated_match = False
        for _ in range(_DISPATCH_PROBE_MAX_PAGES):
            params: dict[str, Any] = {"threadId": thread_id}
            if cursor is not None:
                params["cursor"] = cursor
            listing = await self._bounded_request(
                client, THREAD_QUEUE_LIST, params, deadline
            )
            if not isinstance(listing, dict):
                return None
            items = listing.get("items")
            if not isinstance(items, list):
                return None
            for item in items:
                if not isinstance(item, dict):
                    return None
                text = item.get("text")
                if not isinstance(text, str):
                    return None
                if text != expected:
                    continue
                stamp = _item_timestamp(item)
                verdict = _admission_verdict(stamp, None, dispatched_at)
                if verdict == "uncertain":
                    undated_match = True
                    continue
                if verdict == "predates":
                    continue
                assert isinstance(stamp, str)
                item_id = item.get("id")
                return _QueueItemMatch(
                    item_id=item_id if isinstance(item_id, str) else None,
                    admitted_at=stamp,
                    text=text,
                )
            cursor = _next_cursor(listing)
            if cursor is _MALFORMED_CURSOR:
                return None
            if cursor is None:
                return None if undated_match else False
            if cursor in seen_cursors:
                return None
            seen_cursors.add(cursor)
        return None

    async def _scan_turn_items_for_item(
        self,
        client: Any,
        thread_id: str,
        turn_id: str,
        expected: str,
        *,
        deadline: _AdmissionDeadline,
    ) -> tuple[str | None, _TimestampRead] | Literal[False] | None:
        """The turn's ``userMessage`` item whose COMPLETE text equals
        ``expected``: ``(item_id, item_timestamp)`` on a hit (the id may
        be ``None`` when the item carries none; the timestamp read keeps
        the absent/invalid distinction -- the caller decides what that
        means), ``False`` only once the WHOLE item history is proven to
        carry no such item, ``None`` on anything malformed or
        unverifiable."""

        seen_cursors: set[str] = set()
        cursor: str | None = None
        for _ in range(_DISPATCH_PROBE_MAX_PAGES):
            params: dict[str, Any] = {"threadId": thread_id, "turnId": turn_id}
            if cursor is not None:
                params["cursor"] = cursor
            items_result = await self._bounded_request(
                client, THREAD_ITEMS_LIST, params, deadline
            )
            if not isinstance(items_result, dict):
                return None
            data = items_result.get("data")
            if not isinstance(data, list):
                return None
            for entry in data:
                if not isinstance(entry, dict):
                    return None
                item = entry.get("item")
                if not isinstance(item, dict):
                    return None
                if item.get("type") != "userMessage":
                    continue
                text = item.get("text")
                if not isinstance(text, str):
                    return None
                if text == expected:
                    item_id = item.get("id")
                    return (
                        item_id if isinstance(item_id, str) else None,
                        _entry_timestamp(entry),
                    )
            cursor = _next_cursor(items_result)
            if cursor is _MALFORMED_CURSOR:
                return None
            if cursor is None:
                return False
            if cursor in seen_cursors:
                return None
            seen_cursors.add(cursor)
        return None

    async def _find_admitted_turn_item(
        self,
        client: Any,
        thread_id: str,
        expected: str,
        *,
        dispatched_at: str,
        deadline: _AdmissionDeadline,
        excluded_turn_ids: frozenset[str] = frozenset(),
    ) -> _TurnItemMatch | Literal[False] | None:
        """Newest first, the turn item whose COMPLETE text equals
        ``expected`` and whose authoritative admission time is at or
        after ``dispatched_at`` (Sol C01/C02): the item's own timestamp
        when it carries one; otherwise its turn's creation time, but
        only when that turn was itself created at or after the dispatch
        (an item steered into an OLDER turn can only be proven by its
        own timestamp). ``False`` once the WHOLE history is proven to
        carry no such post-dispatch item (exact-text items dated before
        the dispatch are earlier attempts' and are skipped); turn
        creation order never ends the scan early, since supported
        steering can admit a later item into an older turn (Sol
        1eab7d17 C01); ``None`` (unverifiable) on anything malformed, a
        cursor gap/cycle, the page cap, the deadline, or an exact-text
        item whose admission time is present but cannot be
        interpreted."""

        seen_cursors: set[str] = set()
        cursor: str | None = None
        for _ in range(_DISPATCH_PROBE_MAX_PAGES):
            params: dict[str, Any] = {
                "threadId": thread_id,
                "limit": _DISPATCH_PROBE_TURNS,
                "sortDirection": "desc",
            }
            if cursor is not None:
                params["cursor"] = cursor
            turns_result = await self._bounded_request(
                client, THREAD_TURNS_LIST, params, deadline
            )
            if not isinstance(turns_result, dict):
                return None
            turns = turns_result.get("data")
            if not isinstance(turns, list):
                return None
            for turn in turns:
                if not isinstance(turn, dict):
                    return None
                turn_id = turn.get("id")
                if not isinstance(turn_id, str) or not turn_id:
                    return None
                if turn_id in excluded_turn_ids:
                    # Consumed by an explicitly authorized earlier
                    # continuation (INFRA-317): never this receipt's.
                    continue
                hit = await self._scan_turn_items_for_item(
                    client, thread_id, turn_id, expected, deadline=deadline
                )
                if hit is None:
                    return None
                if hit is not False:
                    item_id, item_stamp = hit
                    turn_stamp = _turn_timestamp(turn)
                    verdict = _admission_verdict(item_stamp, turn_stamp, dispatched_at)
                    if verdict == "uncertain":
                        return None
                    if verdict == "predates":
                        # An earlier attempt's item; keep looking --
                        # supported steering can admit a later item
                        # into an older turn, so turn order alone never
                        # closes the scan (Sol 1eab7d17 C01).
                        continue
                    status = turn.get("status")
                    admitted_at = (
                        item_stamp if isinstance(item_stamp, str) else turn_stamp
                    )
                    assert isinstance(admitted_at, str)
                    return _TurnItemMatch(
                        turn_id=turn_id,
                        item_id=item_id,
                        turn_created_at=(
                            turn_stamp if isinstance(turn_stamp, str) else None
                        ),
                        turn_status=status if isinstance(status, str) else None,
                        admitted_at=admitted_at,
                        text=expected,
                    )
                # Sol 1eab7d17 C01: a turn created before the dispatch
                # does NOT end the scan -- an item steered into an
                # older turn is dated by its own timestamp, so every
                # turn in the (deadline- and page-bounded) history is
                # inspected.
            cursor = _next_cursor(turns_result)
            if cursor is _MALFORMED_CURSOR:
                return None
            if cursor is None:
                return False
            if cursor in seen_cursors:
                return None
            seen_cursors.add(cursor)
        return None

    def _turn_item_proof(
        self,
        project_key: str,
        event: WakeEvent,
        thread_id: str,
        generation: int,
        receipt: WakeDispatch,
        match: _TurnItemMatch,
    ) -> AdmissionProof | None:
        """Build a ``turn_item`` proof from what was OBSERVED (Sol C01):
        the digest of the observed text must equal the receipt's, or
        this is not this dispatch's admission at all."""

        digest = wake_input_digest(match.text)
        if digest != receipt.input_digest or not match.admitted_at:
            return None
        return AdmissionProof(
            kind="turn_item",
            project_key=project_key,
            event_id=event.event_id,
            issue_id=event.issue_id,
            candidate_sha=event.candidate_sha,
            thread_id=thread_id,
            generation=generation,
            input_digest=digest,
            dispatch_key=receipt.dispatch_key,
            dispatched_at=receipt.dispatched_at,
            observed_at=self._now().isoformat(),
            turn_id=match.turn_id,
            item_id=match.item_id,
            turn_created_at=match.turn_created_at,
            turn_status=match.turn_status,
            admitted_at=match.admitted_at,
        )

    def _queue_receipt_proof(
        self,
        project_key: str,
        event: WakeEvent,
        thread_id: str,
        generation: int,
        receipt: WakeDispatch,
        match: _QueueItemMatch,
    ) -> AdmissionProof | None:
        """Build a ``queue_receipt`` proof from what was OBSERVED (Sol
        C01/C02): observed-text digest equal to the receipt's, and the
        queue item's own admission timestamp."""

        digest = wake_input_digest(match.text)
        if digest != receipt.input_digest or not match.admitted_at:
            return None
        return AdmissionProof(
            kind="queue_receipt",
            project_key=project_key,
            event_id=event.event_id,
            issue_id=event.issue_id,
            candidate_sha=event.candidate_sha,
            thread_id=thread_id,
            generation=generation,
            input_digest=digest,
            dispatch_key=receipt.dispatch_key,
            dispatched_at=receipt.dispatched_at,
            observed_at=self._now().isoformat(),
            queue_item_id=match.item_id,
            admitted_at=match.admitted_at,
        )

    async def _reconcile_wake_admission(
        self,
        project_key: str,
        event: WakeEvent,
        thread_id: str,
        generation: int,
        rendered: str,
        receipt: WakeDispatch,
    ) -> AdmissionProof | Literal[False] | None:
        """Prove, from the exact receipted thread/generation, whether
        ``receipt``'s input already landed there (INFRA-303 Gap 2,
        mirroring :meth:`_ci_repair_dispatched`'s exactly-once dispatch
        precedent), within one admission deadline. A turn-item hit
        DOMINATES a queue-only hit exactly as for CI-repair -- it is
        checked first -- since the same envelope can be visible in the
        queue at the same moment its user message already exists in
        turn history. Returns the winning :class:`AdmissionProof`,
        ``False`` only once BOTH scans complete with no post-dispatch
        hit (which the caller treats as "not yet visible", never as
        authoritative refusal -- Sol C05), or ``None`` when either is
        unverifiable (a connection failure or the deadline included):
        never invoke again on a guess."""

        if self._rpc_factory is None:
            return None
        deadline = self._admission_deadline()
        try:
            client = await self._bounded_connect(deadline)
        except Exception:
            return None
        try:
            queue_hit = await self._scan_queue_for_item(
                client,
                thread_id,
                rendered,
                dispatched_at=receipt.dispatched_at,
                deadline=deadline,
            )
            if queue_hit is None:
                return None
            turn_match = await self._find_admitted_turn_item(
                client,
                thread_id,
                rendered,
                dispatched_at=receipt.dispatched_at,
                deadline=deadline,
                excluded_turn_ids=self._consumed_turn_ids(
                    project_key, event.event_id
                ),
            )
            if turn_match is None:
                return None
            if turn_match:
                return self._turn_item_proof(
                    project_key, event, thread_id, generation, receipt, turn_match
                )
            if queue_hit:
                return self._queue_receipt_proof(
                    project_key, event, thread_id, generation, receipt, queue_hit
                )
            return False
        except Exception:
            return None
        finally:
            await self._bounded_close(client)

    async def _probe_queue_admission(
        self,
        project_key: str,
        event: WakeEvent,
        thread_id: str,
        generation: int,
        rendered: str,
        dispatch: WakeDispatch,
    ) -> AdmissionProof | Literal[False] | None:
        """Prove a freshly-invoked ``codex queue`` enqueue actually
        landed (INFRA-303 Gap 2 item 7): a queue-list hit only, since the
        CLI's own success is transport acceptance, never turn-start
        proof. ``AdmissionProof(kind="queue_receipt", ...)`` on a hit,
        ``False`` once the whole queue is proven to carry nothing for
        this dispatch, ``None`` when unverifiable."""

        if self._rpc_factory is None:
            return None
        deadline = self._admission_deadline()
        try:
            client = await self._bounded_connect(deadline)
        except Exception:
            return None
        try:
            hit = await self._scan_queue_for_item(
                client,
                thread_id,
                rendered,
                dispatched_at=dispatch.dispatched_at,
                deadline=deadline,
            )
        except Exception:
            hit = None
        finally:
            await self._bounded_close(client)
        if hit is None:
            return None
        if hit is False:
            return False
        return self._queue_receipt_proof(
            project_key, event, thread_id, generation, dispatch, hit
        )

    async def _probe_admission_bounded(
        self,
        project_key: str,
        event: WakeEvent,
        thread_id: str,
        generation: int,
        rendered: str,
        dispatch: WakeDispatch,
    ) -> AdmissionProof | Literal[False] | None:
        """Bounded owner-start admission probe (INFRA-303 Gap 2 item 6;
        Sol C04): poll, every ``admission_poll_seconds`` (via the
        injectable ``sleep``) and never past ONE monotonic deadline of
        ``admission_wait_seconds`` spanning every connect, scan, page,
        poll and bounded cleanup, for a ``userMessage`` item whose
        complete text equals the dispatched input inside a turn that
        does not predate ``dispatch.dispatched_at`` -- a lost owner-start
        response may still have admitted the input downstream. Returns
        the last poll's outcome once the window is spent: an
        :class:`AdmissionProof`, ``False`` (a complete scan found
        nothing), or ``None`` (the last poll was unverifiable, including
        no ``rpc_factory``, a refused connection, or the deadline
        expiring mid-scan)."""

        if self._rpc_factory is None:
            return None
        deadline = self._admission_deadline()
        attempts = max(
            1, math.ceil(self._admission_wait_seconds / self._admission_poll_seconds)
        )
        last: Literal[False] | None = False
        for attempt in range(attempts):
            try:
                client = await self._bounded_connect(deadline)
            except _DeadlineExpired:
                return None
            except Exception:
                client = None
            if client is not None:
                try:
                    match = await self._find_admitted_turn_item(
                        client,
                        thread_id,
                        rendered,
                        dispatched_at=dispatch.dispatched_at,
                        deadline=deadline,
                        excluded_turn_ids=self._consumed_turn_ids(
                            project_key, event.event_id
                        ),
                    )
                except Exception:
                    match = None
                finally:
                    await self._bounded_close(client)
                if match:
                    proof = self._turn_item_proof(
                        project_key, event, thread_id, generation, dispatch, match
                    )
                    if proof is not None:
                        return proof
                    match = None
                last = match
            else:
                last = None
            if attempt < attempts - 1:
                remaining = deadline.remaining()
                if remaining <= 0:
                    return None
                await self._sleep(min(self._admission_poll_seconds, remaining))
        return last

    # -- INFRA-314: legacy-wake requeue absence proof --------------------

    async def prove_legacy_absence(
        self, thread_id: str, *, event_id: str, candidate_sha: str
    ) -> Literal["absent", "input_exists", "active"] | None:
        """Prove, through the supported Reviewer RPC under the single
        admission deadline, that the exact Candidate/event identity has
        NO input anywhere in the preserved task -- not queued, not
        persisted in any turn under any contract prefix or timestamp --
        and that the task has no active turn. Keyed to the IMMUTABLE
        identity tokens ``event=<event_id>`` / ``candidate=<sha>`` that
        every rendering of the wake carries, never to today's rendered
        text and never with a timestamp short-circuit: every advertised
        page of the queue, of the turn list and of each turn's items is
        exhausted, and EVERY listed turn's own activity status is read
        inside that same bounded scan (Sol 949ad6d4 C03): an in-progress
        turn anywhere in the listing -- not only the newest -- is
        ``"active"``; a missing, null, non-string or unrecognized status
        is uncertainty. ``"absent"`` only from a COMPLETE scan that found
        nothing and classified every turn ended; ``"input_exists"`` when
        any queued or persisted input carries the identity; ``None``
        (uncertainty -- callers refuse) when there is no RPC surface, a
        connection or listing fails, the deadline expires, pagination is
        malformed, cyclic or capped, or any text/item/status is
        unreadable. No separate newest-turn classifier is consulted."""

        if self._rpc_factory is None:
            return None
        deadline = self._admission_deadline()
        needles = (f"event={event_id}", f"candidate={candidate_sha}")
        try:
            client = await self._bounded_connect(deadline)
        except Exception:
            return None
        try:
            queued = await self._scan_queue_for_identity(
                client, thread_id, needles, deadline
            )
            if queued is None:
                return None
            if queued:
                return "input_exists"
            persisted = await self._scan_turns_for_identity(
                client, thread_id, needles, deadline
            )
            if persisted is None:
                return None
            return persisted
        except Exception:
            return None
        finally:
            await self._bounded_close(client)

    async def _scan_queue_for_identity(
        self,
        client: Any,
        thread_id: str,
        needles: tuple[str, ...],
        deadline: _AdmissionDeadline,
    ) -> bool | None:
        seen_cursors: set[str] = set()
        cursor: str | None = None
        for _ in range(_DISPATCH_PROBE_MAX_PAGES):
            params: dict[str, Any] = {"threadId": thread_id}
            if cursor is not None:
                params["cursor"] = cursor
            listing = await self._bounded_request(
                client, THREAD_QUEUE_LIST, params, deadline
            )
            if not isinstance(listing, dict):
                return None
            items = listing.get("items")
            if not isinstance(items, list):
                return None
            for item in items:
                if not isinstance(item, dict):
                    return None
                text = item.get("text")
                if not isinstance(text, str):
                    return None
                if any(needle in text for needle in needles):
                    return True
            cursor = _next_cursor(listing)
            if cursor is _MALFORMED_CURSOR:
                return None
            if cursor is None:
                return False
            if cursor in seen_cursors:
                return None
            seen_cursors.add(cursor)
        return None

    async def _scan_turns_for_identity(
        self,
        client: Any,
        thread_id: str,
        needles: tuple[str, ...],
        deadline: _AdmissionDeadline,
    ) -> Literal["absent", "input_exists", "active"] | None:
        """Every advertised page of the turn list: each turn's status
        must be a recognized ENDED status (``_IDLE_TURN_STATUSES``) --
        ``"active"`` for any in-progress turn, ``None`` for a status
        that cannot be classified -- and each turn's items are scanned
        for the identity tokens. Activity is decided on the COMPLETE
        listing, never a newest-turn shortcut (Sol 949ad6d4 C03)."""

        seen_cursors: set[str] = set()
        active = False
        cursor: str | None = None
        for _ in range(_DISPATCH_PROBE_MAX_PAGES):
            params: dict[str, Any] = {
                "threadId": thread_id,
                "limit": _DISPATCH_PROBE_TURNS,
                "sortDirection": "desc",
            }
            if cursor is not None:
                params["cursor"] = cursor
            turns_result = await self._bounded_request(
                client, THREAD_TURNS_LIST, params, deadline
            )
            if not isinstance(turns_result, dict):
                return None
            turns = turns_result.get("data")
            if not isinstance(turns, list):
                return None
            for turn in turns:
                if not isinstance(turn, dict):
                    return None
                turn_id = turn.get("id")
                if not isinstance(turn_id, str) or not turn_id:
                    return None
                status = turn.get("status")
                if not isinstance(status, str) or not status:
                    return None
                if status == "inProgress":
                    active = True
                elif status not in _IDLE_TURN_STATUSES:
                    return None
                found = await self._scan_turn_items_for_identity(
                    client, thread_id, turn_id, needles, deadline
                )
                if found is None:
                    return None
                if found:
                    return "input_exists"
            cursor = _next_cursor(turns_result)
            if cursor is _MALFORMED_CURSOR:
                return None
            if cursor is None:
                return "active" if active else "absent"
            if cursor in seen_cursors:
                return None
            seen_cursors.add(cursor)
        return None

    async def _scan_turn_items_for_identity(
        self,
        client: Any,
        thread_id: str,
        turn_id: str,
        needles: tuple[str, ...],
        deadline: _AdmissionDeadline,
    ) -> bool | None:
        seen_cursors: set[str] = set()
        cursor: str | None = None
        for _ in range(_DISPATCH_PROBE_MAX_PAGES):
            params: dict[str, Any] = {"threadId": thread_id, "turnId": turn_id}
            if cursor is not None:
                params["cursor"] = cursor
            items_result = await self._bounded_request(
                client, THREAD_ITEMS_LIST, params, deadline
            )
            if not isinstance(items_result, dict):
                return None
            data = items_result.get("data")
            if not isinstance(data, list):
                return None
            for entry in data:
                if not isinstance(entry, dict):
                    return None
                item = entry.get("item")
                if not isinstance(item, dict):
                    return None
                if item.get("type") != "userMessage":
                    continue
                text = item.get("text")
                if not isinstance(text, str):
                    return None
                if any(needle in text for needle in needles):
                    return True
            cursor = _next_cursor(items_result)
            if cursor is _MALFORMED_CURSOR:
                return None
            if cursor is None:
                return False
            if cursor in seen_cursors:
                return None
            seen_cursors.add(cursor)
        return None

    async def _start_queued_head(
        self, thread_id: str, event_id: str
    ) -> _QueuePolicyStart:
        """Start the exact head just queued, then disconnect immediately.

        One bounded action, no state of its own: connect, list the thread
        queue, reapply the primary Sol task's required write/network/
        no-prompt policy via ``thread/resume`` on the head that provably
        carries this wake's event id, then start it, disconnect. The
        connection is released in ``finally`` on every path, so it can
        never stay attached to an idle Sol.

        INFRA-223 recurrence (INFRA-227): a recovered turn started by the
        bounded head-start alone can still run under a stale read-only/
        network-restricted sandbox, leaving Sol unable to create the PR or
        submit an approved verdict. ``thread/resume`` -- the same
        recoverable configuration path the persistent Merger channel
        already uses -- is sent on this same short-lived connection right
        before ``thread/queue/start`` so the queued turn is never started
        outside the policy the primary Sol task requires. If that resume
        fails, the turn is fail-closed: nothing is started.

        Every other path fails closed and silent, exactly as before --
        no connection wired, a connection that will not start, an empty
        queue, a head that is not this candidate's, an App Server that
        does not implement these methods (a refused call is signal
        enough), or any other RPC error. In each case nothing is started,
        nothing is written, and the caller sees exactly today's
        behaviour, save for the reason now recorded in the returned
        outcome.
        """

        factory = self._rpc_factory
        if factory is None:
            return _QueuePolicyStart(
                started=False,
                policy_applied=False,
                sandbox=None,
                reason=f"blocked: {MISSING_OWNER_ADAPTER}",
            )
        try:
            client = factory()
        except Exception as exc:
            return _QueuePolicyStart(
                started=False,
                policy_applied=False,
                sandbox=None,
                reason=f"rpc_connect_failed: {exc}",
            )
        try:
            await client.start()
            listing = await client.request(
                THREAD_QUEUE_LIST, {"threadId": thread_id}, self._timeout
            )
            item_id = _own_queue_head(listing, event_id)
            if item_id is None:
                return _QueuePolicyStart(
                    started=False,
                    policy_applied=False,
                    sandbox=None,
                    reason="no_owned_head",
                )
            try:
                await client.request(
                    THREAD_RESUME,
                    {
                        "threadId": thread_id,
                        "sandbox": SANDBOX_MODE,
                        "approvalPolicy": "never",
                        "config": session_guard_config(),
                    },
                    self._timeout,
                )
            except Exception as exc:
                # Fail closed: never start a turn whose policy could not
                # be reapplied.
                return _QueuePolicyStart(
                    started=False,
                    policy_applied=False,
                    sandbox=SANDBOX_MODE,
                    reason=f"policy_resume_failed: {exc}",
                )
            await client.request(
                THREAD_QUEUE_START,
                {"threadId": thread_id, "queueItemId": item_id},
                self._timeout,
            )
            return _QueuePolicyStart(
                started=True,
                policy_applied=True,
                sandbox=SANDBOX_MODE,
                reason="started",
            )
        except Exception as exc:
            return _QueuePolicyStart(
                started=False,
                policy_applied=False,
                sandbox=None,
                reason=f"rpc_error: {exc}",
            )
        finally:
            with suppress(Exception):
                await client.close()

    def _ready_channel(self, project_key: str) -> ReviewerChannel | None:
        channel = self._channels.read_channel(project_key)
        if channel is None or channel.state != "ready":
            return None
        return channel

    async def _invoke(
        self, thread_id: str, message: str, *, project_key: str = "merger"
    ) -> str | None:
        try:
            process = await self._process_factory(
                self._binary,
                "queue",
                "--thread",
                thread_id,
                "--message",
                message,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError:
            return "spawn_failed"
        try:
            lease_id = await register_spawned(
                self._processes,
                process,
                project_key=project_key,
                kind="codex_queue",
                worker_id=thread_id,
                executable=self._binary,
                terminate=self._terminate_group,
            )
        except RuntimeError:
            return "registration_failed"
        try:
            returncode = await asyncio.wait_for(
                process.wait(), timeout=self._timeout
            )
        except TimeoutError:
            await self._terminate_group(process)
            returncode = process.returncode
            self._settle(lease_id, returncode)
            return "delivery_timeout"
        except asyncio.CancelledError:
            await self._terminate_group(process)
            self._settle(lease_id, process.returncode)
            raise
        self._settle(lease_id, returncode)
        return None if returncode == 0 else "queue_cli_failed"

    def _settle(self, lease_id: str | None, returncode: int | None) -> None:
        if lease_id is not None and self._processes is not None:
            self._processes.mark_exited(lease_id, exit_code=returncode)

    async def _terminate_group(
        self, process: asyncio.subprocess.Process
    ) -> None:
        """Stop the whole owned process group: TERM, bounded wait, then KILL.

        SIGKILL is always sent to the group after the bounded TERM window,
        even when the leader has already exited, so a descendant that ignored
        SIGTERM cannot survive or deliver late.
        """

        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
        with suppress(TimeoutError):
            await asyncio.wait_for(
                process.wait(), timeout=self._termination_timeout
            )
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        await process.wait()
