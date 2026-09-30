"""Task-local delivery evidence and recovery visibility (INFRA-354).

A pure read model. For one ``(project_key, issue_id)`` it joins the facts
each existing owner already records durably -- admission, attempts and
claims, candidate SHAs, review delivery, pull requests, reviews and
corrections, integration membership, CI, merge and activation -- into one
task-local disclosure, plus a bounded history of the journal events on
exactly those owners' aggregate ids.

Rules this module keeps:

* Every fact comes from its own owner's row, joined on an exact durable
  identity (an assignment's ``work_claim_id``, a candidate's SHA, a
  merge's ``activate:<merge_sha>`` intent). One fact is never derived
  from another: a merged review does not imply an activation, a verified
  activation does not imply a receipt, an absent row reads ``pending`` or
  ``none recorded`` -- never a guess.
* Nothing here writes, schedules or decides. There is no dashboard state
  machine and no recovery policy: ``status`` is a closed presentation
  word mapped from each owner's own state vocabulary, and "attention" is
  only a filter over those owners' failure, wait, conflict and stale
  states.
* Everything is read at ONE :meth:`Database.read_snapshot` cut, so the
  disclosure never mixes two committed states.

Entry points: :func:`read_task_evidence` (the console task page and its
JSON twin in ``remote/``).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import (
    REVIEWER_TASK_RECONCILE_REFUSED_EVENT,
    REVIEWER_TASK_RECONCILE_RETRY_PENDING_EVENT,
    canonical_actor,
    canonical_reviewer_task_event,
)

# ---------------------------------------------------------------------------
# Closed presentation vocabulary
# ---------------------------------------------------------------------------

#: ``EvidenceItem.status`` values. ``observed`` = the owner recorded the
#: fact as done; ``pending`` = the owner has an open, non-failed record
#: (or the next fact has no record yet); ``failed`` = the owner recorded a
#: failure/refusal; ``superseded`` = replaced by a later record of the
#: same owner; ``unavailable`` = the owner could not be read;
#: ``not_applicable`` = the owner never records this fact for this task
#: (an activation for a project that does not self-host).
STATUSES = (
    "observed",
    "pending",
    "failed",
    "superseded",
    "unavailable",
    "not_applicable",
)

#: ``AttentionItem.kind`` values (INFRA-354: attention only for these).
ATTENTION_KINDS = ("failure", "actionable_wait", "conflict", "stale_observation")

HISTORY_LIMIT = 60
CANDIDATE_LIMIT = 10
ATTEMPT_LIMIT = 10

#: INFRA-253's intervention definition: events by these actors count as
#: human rescue/intervention (``baseline_scorecard._OPERATOR_ACTORS``).
OPERATOR_ACTORS = frozenset({"operator", "operator-breakglass"})

# Owner state vocabularies mapped onto the presentation words. Anything
# not named here keeps its raw state and reads ``pending`` (an unknown
# state is never promoted to ``observed``).
_ASSIGNMENT_STATUS = {
    "published": "pending",
    "acknowledged": "observed",
    "superseded": "superseded",
    "retired": "superseded",
}
_WAKE_DONE = frozenset({"completed"})
_WAKE_FAILED = frozenset({"rejected", "publication_refused", "stalled"})
_WAKE_SUPERSEDED = frozenset({"superseded"})
_REVIEW_OBSERVED = frozenset({"merged", "externally_integrated", "approved"})
_REVIEW_FAILED = frozenset(
    {"qa_rejected", "corrections_required", "reconciliation_required", "rejected"}
)
_CORRECTION_DONE = frozenset({"resolved"})
_SETTLEMENT_DONE = frozenset({"settled"})
_SETTLEMENT_FAILED = frozenset({"failed"})
_CI_DONE = frozenset({"resolved", "corrected"})
_CI_FAILED = frozenset({"failed"})
_ACTIVATION_FAILED = frozenset({"refused", "rolled_back", "ambiguous"})
_PR_FAILED = frozenset({"refused"})

#: Open-obligation states that are a blocked wait rather than progress.
_BLOCKED_STATES = frozenset(
    {
        "stalled",
        "publication_refused",
        "failed",
        "refused",
        "rolled_back",
        "ambiguous",
        "reconciliation_required",
        "corrections_required",
        "paused",
        "blocked",
    }
)

#: Presentation order of delivery stages (not a state machine: the most
#: downstream OPEN obligation names the current stage).
STAGE_ORDER = (
    "admission",
    "attempt",
    "correction",
    "delivery",
    "review",
    "integration",
    "ci",
    "merge",
    "activation",
)


#: Journal event types that record a refusal, hold or failure worth naming
#: as a task's "last refusal" -- an explicit allowlist taken from the live
#: journal's own event types, never a substring guess. Routine holds that
#: only restate a deliberate operator state (``continuation.held_paused``,
#: ``continuation.held_system``, ``merger.release_held_system``) and the
#: routine retirement of a finished rework packet (``subagent_packet.
#: rejected``) are deliberately absent.
REFUSAL_EVENT_TYPES = frozenset(
    {
        "activation.ambiguous",
        "activation.refused",
        "activation.rolled_back",
        "assignment.replay_held",
        "candidate.publication_refused",
        "channel.assignment_held",
        "channel.reconnect_refused",
        "channel.recovery_refused",
        "channel.send_refused",
        "channel_event.fallback_refused",
        "ci_repair.attempt_failed",
        "cmux.seat_failed",
        "continuation.held_unreconciled",
        "lead_child.invocation_ambiguous",
        "lead_restart.refused",
        "merger.turn_stalled",
        "project_cell.start_failed",
        "redaction_failure",
        "review.ci_settlement_blocked",
        "review.qa_rejected",
        "settlement.failed",
        REVIEWER_TASK_RECONCILE_REFUSED_EVENT,
        "wake.completed_turn_stalled",
        "wake.graph_blocked",
        "wake_admission.publication_refused",
    }
)

#: Waits that are worth surfacing in history beside the refusals.
WAIT_EVENT_TYPES = frozenset(
    {
        "wake_admission.retry_pending",
        REVIEWER_TASK_RECONCILE_RETRY_PENDING_EVENT,
        "issue.failed_launch_recovery_pending",
    }
)


def _refusal_event(event_type: str) -> bool:
    event_type = canonical_reviewer_task_event(event_type)
    return event_type in REFUSAL_EVENT_TYPES


def _attention_event(event_type: str) -> bool:
    event_type = canonical_reviewer_task_event(event_type)
    return event_type in REFUSAL_EVENT_TYPES or event_type in WAIT_EVENT_TYPES


# ---------------------------------------------------------------------------
# Result shapes
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class EvidenceItem:
    """One fact, exactly as its owner recorded it."""

    kind: str
    ref: str
    label: str
    state: str
    status: str
    at: str | None
    source: str
    link: str | None = None
    #: The owner's own free-text reason column, verbatim (a surface
    #: screens it); ``label`` is built only from closed vocabulary.
    detail: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "ref": self.ref,
            "label": self.label,
            "state": self.state,
            "status": self.status,
            "at": self.at,
            "source": self.source,
            "link": self.link,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class WorkerFact:
    """The worker that holds (or held) one attempt, from real sources."""

    session_id: str | None
    cell_id: str | None
    profile_alias: str | None
    role: str | None
    runtime: str | None
    model: str | None
    slot_limit: int | None
    cell_state: str | None
    binding_generation: int | None
    live_workers: int | None
    unavailable: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "cell_id": self.cell_id,
            "profile_alias": self.profile_alias,
            "role": self.role,
            "runtime": self.runtime,
            "model": self.model,
            "slot_limit": self.slot_limit,
            "cell_state": self.cell_state,
            "binding_generation": self.binding_generation,
            "live_workers": self.live_workers,
            "unavailable": list(self.unavailable),
        }


@dataclass(frozen=True, slots=True)
class AttemptEvidence:
    """One assignment with its own claim, branch and worker."""

    assignment_id: str
    kind: str
    state: str
    status: str
    live: bool
    created_at: str | None
    acknowledged_at: str | None
    claim: EvidenceItem | None
    branch: EvidenceItem | None
    worker: WorkerFact

    def as_dict(self) -> dict[str, Any]:
        return {
            "assignment_id": self.assignment_id,
            "kind": self.kind,
            "state": self.state,
            "status": self.status,
            "live": self.live,
            "created_at": self.created_at,
            "acknowledged_at": self.acknowledged_at,
            "claim": None if self.claim is None else self.claim.as_dict(),
            "branch": None if self.branch is None else self.branch.as_dict(),
            "worker": self.worker.as_dict(),
        }


@dataclass(frozen=True, slots=True)
class CandidateEvidence:
    """One submitted candidate SHA and every downstream owner's record."""

    candidate_sha: str
    event_id: str | None
    captured_at: str | None
    latest: bool
    items: tuple[EvidenceItem, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "candidate_sha": self.candidate_sha,
            "event_id": self.event_id,
            "captured_at": self.captured_at,
            "latest": self.latest,
            "items": [item.as_dict() for item in self.items],
        }


@dataclass(frozen=True, slots=True)
class Obligation:
    """One open record some owner still has to finish."""

    stage: str
    ref: str
    owner: str
    state: str
    since: str | None
    blocked: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "ref": self.ref,
            "owner": self.owner,
            "state": self.state,
            "since": self.since,
            "blocked": self.blocked,
        }


@dataclass(frozen=True, slots=True)
class HistoryEntry:
    sequence: int
    event_type: str
    aggregate_type: str
    aggregate_id: str
    occurred_at: str
    actor: str | None
    attention: bool
    intervention: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "sequence": self.sequence,
            "event_type": self.event_type,
            "aggregate_type": self.aggregate_type,
            "aggregate_id": self.aggregate_id,
            "occurred_at": self.occurred_at,
            "actor": self.actor,
            "attention": self.attention,
            "intervention": self.intervention,
        }


@dataclass(frozen=True, slots=True)
class AttentionItem:
    """One reason to look. ``fingerprint`` changes exactly when the
    underlying owner record's identity or state changes, so a surface
    alerts once per meaningful change and never repeats an unchanged
    alert."""

    kind: str
    ref: str
    reason: str
    since: str | None
    fingerprint: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "ref": self.ref,
            "reason": self.reason,
            "since": self.since,
            "fingerprint": self.fingerprint,
        }


@dataclass(frozen=True, slots=True)
class RecoveryFacts:
    stage: str | None
    owner: str | None
    obligations: tuple[Obligation, ...]
    oldest_blocked_since: str | None
    oldest_blocked_age_seconds: int | None
    next_retry_at: str | None
    next_retry_source: str | None
    last_refusal: HistoryEntry | None
    admission_proof: str | None
    final_outcome: EvidenceItem | None
    interventions: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "owner": self.owner,
            "obligations": [item.as_dict() for item in self.obligations],
            "oldest_blocked_since": self.oldest_blocked_since,
            "oldest_blocked_age_seconds": self.oldest_blocked_age_seconds,
            "next_retry_at": self.next_retry_at,
            "next_retry_source": self.next_retry_source,
            "last_refusal": (
                None if self.last_refusal is None else self.last_refusal.as_dict()
            ),
            "admission_proof": self.admission_proof,
            "final_outcome": (
                None if self.final_outcome is None else self.final_outcome.as_dict()
            ),
            "interventions": self.interventions,
        }


@dataclass(frozen=True, slots=True)
class ControlState:
    """Project pause and system on/off, as their owners record them."""

    project_paused: bool
    pause_reason: str | None
    pause_actor: str | None
    paused_at: str | None
    system_intent: str
    system_phase: str
    execution_allowed: bool
    admitted_state: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "project_paused": self.project_paused,
            "pause_reason": self.pause_reason,
            "pause_actor": self.pause_actor,
            "paused_at": self.paused_at,
            "system_intent": self.system_intent,
            "system_phase": self.system_phase,
            "execution_allowed": self.execution_allowed,
            "admitted_state": self.admitted_state,
        }


@dataclass(frozen=True, slots=True)
class TaskEvidence:
    project_key: str
    issue_id: str
    title: str | None
    revision: int
    generated_at: str
    linear_url: str | None
    admission: EvidenceItem | None
    attempts: tuple[AttemptEvidence, ...]
    candidates: tuple[CandidateEvidence, ...]
    recovery: RecoveryFacts
    attention: tuple[AttentionItem, ...]
    history: tuple[HistoryEntry, ...]
    history_total: int
    control: ControlState
    unavailable: tuple[str, ...] = field(default_factory=tuple)

    @property
    def history_truncated(self) -> bool:
        return self.history_total > len(self.history)

    def as_dict(self) -> dict[str, Any]:
        return {
            "project_key": self.project_key,
            "issue_id": self.issue_id,
            "title": self.title,
            "revision": self.revision,
            "generated_at": self.generated_at,
            "linear_url": self.linear_url,
            "admission": None if self.admission is None else self.admission.as_dict(),
            "attempts": [item.as_dict() for item in self.attempts],
            "candidates": [item.as_dict() for item in self.candidates],
            "recovery": self.recovery.as_dict(),
            "attention": [item.as_dict() for item in self.attention],
            "history": [item.as_dict() for item in self.history],
            "history_total": self.history_total,
            "history_truncated": self.history_truncated,
            "control": self.control.as_dict(),
            "unavailable": list(self.unavailable),
        }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text if text else None


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _short(sha: str | None) -> str:
    return (sha or "")[:12]


def _fingerprint(*parts: object) -> str:
    joined = "\x1f".join("" if part is None else str(part) for part in parts)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]


def _rows(snap: Database, sql: str, params: Sequence[Any] = ()) -> list[Any]:
    return list(snap.execute(sql, tuple(params)).fetchall())


def _in(values: Iterable[str]) -> tuple[str, tuple[str, ...]]:
    ordered = tuple(dict.fromkeys(values))
    return ",".join("?" * len(ordered)), ordered


def _pr_link(repo: str | None, number: object) -> str | None:
    if not repo or number is None:
        return None
    try:
        value = int(number)
    except (TypeError, ValueError):
        return None
    if value <= 0 or repo.count("/") != 1:
        return None
    return f"https://github.com/{repo}/pull/{value}"


def _package_binding(
    snap: Database, package_hash: str | None
) -> tuple[str | None, str | None, str | None, int | None]:
    """``(role, runtime, model, max_slices)`` from the role package the
    assignment was published under; ``None`` fields when unrecorded."""

    if not package_hash:
        return None, None, None, None
    row = snap.execute(
        "SELECT role, canonical_json FROM role_package_snapshots "
        "WHERE content_hash = ?",
        (package_hash,),
    ).fetchone()
    if row is None:
        return None, None, None, None
    try:
        document = json.loads(str(row["canonical_json"]))
    except ValueError:
        document = {}
    binding = document.get("binding") if isinstance(document, dict) else None
    binding = binding if isinstance(binding, dict) else {}
    slots = binding.get("max_slices")
    return (
        _text(row["role"]),
        _text(binding.get("runtime")),
        _text(binding.get("model")),
        slots if isinstance(slots, int) and not isinstance(slots, bool) else None,
    )


# ---------------------------------------------------------------------------
# The read model
# ---------------------------------------------------------------------------


def read_task_evidence(
    database: Database,
    *,
    project_key: str,
    issue_id: str,
    github_repo: str | None = None,
    linear_base_url: Callable[[Database, str], str | None] | None = None,
    now: datetime | None = None,
    history_limit: int = HISTORY_LIMIT,
    self_host: bool | None = None,
) -> TaskEvidence:
    """Join every owner's record for one task at one read cut.

    ``self_host`` is the project's configured ``self_host`` flag: only a
    self-host project's merges get an ``activate:<merge_sha>`` intent
    (``post_merge``), so for ``False`` activation reads "not applicable"
    and for ``None`` (setting unavailable) an absent intent reads
    "unavailable" rather than a pending that would never resolve."""

    current = now or datetime.now(UTC)
    with database.read_snapshot() as snap:
        return _Reader(
            snap,
            project_key=project_key,
            issue_id=issue_id,
            github_repo=github_repo,
            linear_base_url=linear_base_url,
            now=current,
            history_limit=history_limit,
            self_host=self_host,
        ).read()


class _Reader:
    def __init__(
        self,
        snap: Database,
        *,
        project_key: str,
        issue_id: str,
        github_repo: str | None,
        linear_base_url: Callable[[Database, str], str | None] | None,
        now: datetime,
        history_limit: int,
        self_host: bool | None = None,
    ) -> None:
        self.self_host = self_host
        self.snap = snap
        self.project_key = project_key
        self.issue_id = issue_id
        self.github_repo = github_repo
        self.linear_base_url = linear_base_url
        self.now = now
        self.history_limit = max(1, history_limit)
        self.unavailable: list[str] = []
        self.aggregate_ids: set[str] = {issue_id}

    # -- orchestration -----------------------------------------------------

    def read(self) -> TaskEvidence:
        revision = int(
            self.snap.scalar("SELECT coalesce(max(sequence), 0) FROM events") or 0
        )
        title = self._title()
        admission, admitted_state = self._admission()
        attempts = self._attempts()
        candidates = self._candidates()
        control = self._control(admitted_state)
        history, history_total = self._history()
        recovery = self._recovery(admission, attempts, candidates, history, control)
        attention = self._attention(attempts, candidates, recovery, control)
        return TaskEvidence(
            project_key=self.project_key,
            issue_id=self.issue_id,
            title=title,
            revision=revision,
            generated_at=self.now.isoformat(),
            linear_url=self._linear_url(),
            admission=admission,
            attempts=attempts,
            candidates=candidates,
            recovery=recovery,
            attention=attention,
            history=history,
            history_total=history_total,
            control=control,
            unavailable=tuple(self.unavailable),
        )

    def _guarded(self, name: str, read: Callable[[], Any], default: Any) -> Any:
        try:
            return read()
        except Exception as error:  # an owner that cannot be read is named
            self.unavailable.append(f"{name}:{type(error).__name__}")
            return default

    # -- identity ----------------------------------------------------------

    def _title(self) -> str | None:
        def read() -> str | None:
            rows = _rows(
                self.snap,
                "SELECT node_id, title FROM work_nodes "
                "WHERE project_key = ? AND issue_id = ? ORDER BY node_id",
                (self.project_key, self.issue_id),
            )
            for row in rows:
                self.aggregate_ids.add(str(row["node_id"]))
            titles = [str(row["title"]) for row in rows if row["title"]]
            return titles[0] if titles else None

        return self._guarded("work_nodes", read, None)

    def _linear_url(self) -> str | None:
        if self.linear_base_url is None:
            return None
        base = self._guarded(
            "linear_base_url",
            lambda: self.linear_base_url(self.snap, self.project_key),
            None,
        )
        return f"{base}/{self.issue_id}" if base else None

    # -- admission ---------------------------------------------------------

    def _admission(self) -> tuple[EvidenceItem | None, str | None]:
        def read() -> tuple[EvidenceItem | None, str | None]:
            row = self.snap.execute(
                "SELECT state, admitted_at, updated_at, instruction_id "
                "FROM admitted_issues WHERE issue_id = ? AND project_key = ?",
                (self.issue_id, self.project_key),
            ).fetchone()
            if row is None:
                return None, None
            state = str(row["state"])
            status = "failed" if state in ("blocked",) else "observed"
            return (
                EvidenceItem(
                    kind="admission",
                    ref=self.issue_id,
                    label=f"Admitted; queue state {state}",
                    state=state,
                    status=status,
                    at=_text(row["admitted_at"]),
                    source="admitted_issues",
                ),
                state,
            )

        return self._guarded("admitted_issues", read, (None, None))

    # -- attempts ----------------------------------------------------------

    def _attempts(self) -> tuple[AttemptEvidence, ...]:
        rows = self._guarded(
            "lead_assignments",
            lambda: _rows(
                self.snap,
                "SELECT assignment_id, cell_id, session_id, profile_alias, "
                "state, assignment_kind, created_at, acknowledged_at, "
                "package_hash, work_claim_id, worktree_lease_id "
                "FROM lead_assignments WHERE issue_id = ? AND project_key = ? "
                "ORDER BY created_at DESC, assignment_id LIMIT ?",
                (self.issue_id, self.project_key, ATTEMPT_LIMIT),
            ),
            [],
        )
        occupancy = self._occupancy()
        attempts: list[AttemptEvidence] = []
        for row in rows:
            assignment_id = str(row["assignment_id"])
            self.aggregate_ids.add(assignment_id)
            state = str(row["state"])
            live = state in ("published", "acknowledged")
            claim = self._claim(_text(row["work_claim_id"]))
            branch = self._branch(_text(row["worktree_lease_id"]))
            attempts.append(
                AttemptEvidence(
                    assignment_id=assignment_id,
                    kind=str(row["assignment_kind"] or "assignment"),
                    state=state,
                    status=_ASSIGNMENT_STATUS.get(state, "pending"),
                    live=live,
                    created_at=_text(row["created_at"]),
                    acknowledged_at=_text(row["acknowledged_at"]),
                    claim=claim,
                    branch=branch,
                    worker=self._worker(row, occupancy),
                )
            )
        # Claims opened for this issue without an assignment link still
        # belong to it (history needs their ids).
        for claim_row in self._guarded(
            "work_claims",
            lambda: _rows(
                self.snap,
                "SELECT claim_id FROM work_claims WHERE issue_id = ? "
                "AND project_key = ?",
                (self.issue_id, self.project_key),
            ),
            [],
        ):
            self.aggregate_ids.add(str(claim_row["claim_id"]))
        return tuple(attempts)

    def _claim(self, claim_id: str | None) -> EvidenceItem | None:
        if claim_id is None:
            return None
        self.aggregate_ids.add(claim_id)
        row = self._guarded(
            "work_claims",
            lambda: self.snap.execute(
                "SELECT claim_id, role, state, opened_at, closed_at, "
                "closed_reason FROM work_claims WHERE claim_id = ?",
                (claim_id,),
            ).fetchone(),
            None,
        )
        if row is None:
            return EvidenceItem(
                kind="claim",
                ref=claim_id,
                label="Claim record not found",
                state="missing",
                status="unavailable",
                at=None,
                source="work_claims",
            )
        state = str(row["state"])
        return EvidenceItem(
            kind="claim",
            ref=claim_id,
            label=f"{row['role']} claim {state}",
            state=state,
            status="pending" if state == "active" else "observed",
            at=_text(row["closed_at"]) or _text(row["opened_at"]),
            source="work_claims",
            detail=_text(row["closed_reason"]),
        )

    def _branch(self, lease_id: str | None) -> EvidenceItem | None:
        if lease_id is None:
            return None
        self.aggregate_ids.add(lease_id)
        row = self._guarded(
            "worktree_leases",
            lambda: self.snap.execute(
                "SELECT branch, state, updated_at, cleanup_next_after "
                "FROM worktree_leases WHERE lease_id = ?",
                (lease_id,),
            ).fetchone(),
            None,
        )
        if row is None:
            return None
        state = str(row["state"])
        return EvidenceItem(
            kind="branch",
            ref=str(row["branch"]),
            label=f"Branch {row['branch']} (worktree lease {state})",
            state=state,
            status="pending" if state == "active" else "observed",
            at=_text(row["updated_at"]),
            source="worktree_leases",
        )

    def _occupancy(self) -> dict[str, int] | None:
        from hermes_orchestrator.execution_occupancy import active_workers

        def read() -> dict[str, int]:
            workers = active_workers(self.snap, project_key=self.project_key)
            return {item.session_id: item.workers for item in workers.sessions}

        return self._guarded("execution_occupancy", read, None)

    def _worker(self, row: Any, occupancy: dict[str, int] | None) -> WorkerFact:
        missing: list[str] = []
        session_id = _text(row["session_id"])
        cell_id = _text(row["cell_id"])
        role, runtime, model, slots = self._guarded(
            "role_package_snapshots",
            lambda: _package_binding(self.snap, _text(row["package_hash"])),
            (None, None, None, None),
        )
        if role is None:
            missing.append("role")
        if runtime is None:
            missing.append("runtime")
        if model is None:
            missing.append("model")
        if slots is None:
            missing.append("capacity")
        cell_state: str | None = None
        generation: int | None = None
        if cell_id is not None:
            cell = self._guarded(
                "project_cells",
                lambda: self.snap.execute(
                    "SELECT state, session_id FROM project_cells WHERE cell_id = ?",
                    (cell_id,),
                ).fetchone(),
                None,
            )
            cell_state = None if cell is None else _text(cell["state"])
            binding = self._guarded(
                "worker_bindings",
                lambda: self.snap.execute(
                    "SELECT generation FROM worker_bindings "
                    "WHERE cell_id = ? AND session_id = ? AND state = 'active' "
                    "ORDER BY generation DESC LIMIT 1",
                    (cell_id, session_id),
                ).fetchone(),
                None,
            )
            generation = None if binding is None else int(binding["generation"])
        if cell_state is None:
            missing.append("cell")
        live_workers: int | None = None
        if occupancy is None:
            missing.append("occupancy")
        elif session_id is not None:
            live_workers = occupancy.get(session_id, 0)
        return WorkerFact(
            session_id=session_id,
            cell_id=cell_id,
            profile_alias=_text(row["profile_alias"]),
            role=role,
            runtime=runtime,
            model=model,
            slot_limit=slots,
            cell_state=cell_state,
            binding_generation=generation,
            live_workers=live_workers,
            unavailable=tuple(missing),
        )

    # -- candidates --------------------------------------------------------

    def _candidates(self) -> tuple[CandidateEvidence, ...]:
        provenance = self._guarded(
            "candidate_provenance",
            lambda: _rows(
                self.snap,
                "SELECT candidate_sha, event_id, captured_at "
                "FROM candidate_provenance WHERE issue_id = ? AND project_key = ? "
                "ORDER BY captured_at DESC, candidate_sha LIMIT ?",
                (self.issue_id, self.project_key, CANDIDATE_LIMIT),
            ),
            [],
        )
        # A reviewed SHA with no provenance row is still a candidate this
        # issue submitted; it is listed, never dropped.
        shas: dict[str, tuple[str | None, str | None]] = {}
        for row in provenance:
            shas[str(row["candidate_sha"])] = (
                _text(row["event_id"]),
                _text(row["captured_at"]),
            )
        reviews = self._guarded(
            "reviews",
            lambda: _rows(
                self.snap,
                "SELECT review_id, event_id, pr_number, reviewed_sha, state, "
                "merge_sha, reason, created_at, updated_at, stack_state, "
                "aggregate_pr_number FROM reviews "
                "WHERE issue_id = ? AND project_key = ? ORDER BY created_at",
                (self.issue_id, self.project_key),
            ),
            [],
        )
        for row in reviews:
            self.aggregate_ids.add(str(row["review_id"]))
            self.aggregate_ids.add(f"merge:{row['review_id']}")
            sha = str(row["reviewed_sha"])
            if sha not in shas:
                shas[sha] = (_text(row["event_id"]), _text(row["created_at"]))
        wakes = self._guarded(
            "wake_deliveries",
            lambda: _rows(
                self.snap,
                "SELECT event_id, status, state, thread_id, attempts, "
                "candidate_sha, created_at, updated_at, dispatched_at, "
                "admission_kind, admitted_at, claim_expires_at "
                "FROM wake_deliveries WHERE issue_id = ? AND project_key = ? "
                "ORDER BY created_at",
                (self.issue_id, self.project_key),
            ),
            [],
        )
        corrections = self._guarded(
            "lead_corrections",
            lambda: _rows(
                self.snap,
                "SELECT correction_id, source, reviewed_sha, state, "
                "created_at, acknowledged_at FROM lead_corrections "
                "WHERE issue_id = ? AND project_key = ? ORDER BY created_at",
                (self.issue_id, self.project_key),
            ),
            [],
        )
        settlements = self._guarded(
            "merge_settlements",
            lambda: _rows(
                self.snap,
                "SELECT settlement_id, pr_number, candidate_sha, state, "
                "merge_sha, reason, created_at, updated_at, lease_expires_at "
                "FROM merge_settlements WHERE issue_id = ? AND project_key = ? "
                "ORDER BY created_at",
                (self.issue_id, self.project_key),
            ),
            [],
        )
        stack = self._guarded(
            "aggregate_stack_members",
            lambda: _rows(
                self.snap,
                "SELECT pr_number, candidate_sha, stacked_head_sha, position, "
                "state, stacked_at, updated_at FROM aggregate_stack_members "
                "WHERE issue_id = ? AND project_key = ?",
                (self.issue_id, self.project_key),
            ),
            [],
        )
        packets = self._guarded(
            "subagent_packets",
            lambda: _rows(
                self.snap,
                "SELECT packet_id FROM subagent_packets "
                "WHERE issue_id = ? AND project_key = ?",
                (self.issue_id, self.project_key),
            ),
            [],
        )
        for row in packets:
            self.aggregate_ids.add(str(row["packet_id"]))
        for row in corrections:
            self.aggregate_ids.add(str(row["correction_id"]))
        for row in settlements:
            self.aggregate_ids.add(str(row["settlement_id"]))
        for row in wakes:
            self.aggregate_ids.add(f"wake:{self.project_key}:{row['event_id']}")
        for event_id, _ in shas.values():
            if event_id:
                self.aggregate_ids.add(f"verdict:{self.project_key}:{event_id}")

        ordered = sorted(
            shas.items(), key=lambda item: (item[1][1] or "", item[0]), reverse=True
        )[:CANDIDATE_LIMIT]
        result: list[CandidateEvidence] = []
        for index, (sha, (event_id, captured_at)) in enumerate(ordered):
            items: list[EvidenceItem] = []
            items.extend(self._wake_items(sha, wakes))
            items.extend(self._pr_items(sha))
            items.extend(self._review_items(sha, reviews))
            items.extend(self._correction_items(sha, corrections))
            items.extend(self._integration_items(sha, stack))
            items.extend(self._ci_items(sha))
            merge_shas: list[str] = []
            for item in self._merge_items(sha, settlements):
                items.append(item)
                if item.status == "observed" and item.kind == "merge":
                    merge_shas.append(item.ref)
            for review in reviews:
                if str(review["reviewed_sha"]) == sha and review["merge_sha"]:
                    merge_sha = str(review["merge_sha"])
                    if merge_sha not in merge_shas:
                        merge_shas.append(merge_sha)
            for merge_sha in merge_shas:
                items.extend(self._activation_items(merge_sha))
            result.append(
                CandidateEvidence(
                    candidate_sha=sha,
                    event_id=event_id,
                    captured_at=captured_at,
                    latest=index == 0,
                    items=tuple(items),
                )
            )
        return tuple(result)

    def _wake_items(self, sha: str, wakes: list[Any]) -> list[EvidenceItem]:
        items: list[EvidenceItem] = []
        for row in wakes:
            if str(row["candidate_sha"]) != sha:
                continue
            state = str(row["state"])
            if state in _WAKE_DONE:
                # A wake is also completed when its candidate is
                # resubmitted before any verdict (cli candidate submit),
                # so "verdict recorded" is claimed only from the verdict
                # owners' own rows for this exact event.
                if self._verdict_recorded(str(row["event_id"])):
                    status, phase = "observed", "wake completed; verdict recorded"
                else:
                    status, phase = "superseded", "wake completed; no verdict recorded"
            elif state in _WAKE_FAILED:
                status, phase = "failed", f"not delivered ({state})"
            elif state in _WAKE_SUPERSEDED:
                status, phase = "superseded", "superseded"
            elif row["admitted_at"]:
                status, phase = "pending", "admitted, awaiting verdict"
            elif row["dispatched_at"]:
                status, phase = "pending", "delivered, admission unproven"
            else:
                status, phase = "pending", "queued, not yet delivered"
            label = (
                f"Review submission {row['status']}: {phase}; "
                f"{row['attempts']} delivery attempt(s)"
            )
            if row["admitted_at"]:
                label += f"; admitted via {row['admission_kind'] or 'unrecorded'}"
            items.append(
                EvidenceItem(
                    kind="delivery",
                    ref=str(row["event_id"]),
                    label=label,
                    state=state,
                    status=status,
                    at=_text(row["admitted_at"])
                    or _text(row["dispatched_at"])
                    or _text(row["created_at"]),
                    source="wake_deliveries",
                )
            )
        return items

    def _verdict_recorded(self, event_id: str) -> bool:
        def read() -> bool:
            verdict = self.snap.execute(
                "SELECT 1 FROM submitted_verdicts WHERE project_key = ? "
                "AND event_id = ?",
                (self.project_key, event_id),
            ).fetchone()
            if verdict is not None:
                return True
            review = self.snap.execute(
                "SELECT 1 FROM reviews WHERE project_key = ? AND event_id = ?",
                (self.project_key, event_id),
            ).fetchone()
            return review is not None

        return bool(self._guarded("submitted_verdicts", read, False))

    def _pr_items(self, sha: str) -> list[EvidenceItem]:
        rows = self._guarded(
            "candidate_pull_requests",
            lambda: _rows(
                self.snap,
                "SELECT publication_id, head_ref, state, pr_number, reason, "
                "updated_at FROM candidate_pull_requests "
                "WHERE project_key = ? AND head_sha = ? ORDER BY created_at",
                (self.project_key, sha),
            ),
            [],
        )
        items: list[EvidenceItem] = []
        for row in rows:
            self.aggregate_ids.add(str(row["publication_id"]))
            state = str(row["state"])
            number = row["pr_number"]
            label = (
                f"Pull request #{number} {state}" if number else f"Pull request {state}"
            )
            items.append(
                EvidenceItem(
                    kind="pull_request",
                    ref=str(row["publication_id"]),
                    label=label,
                    state=state,
                    status=(
                        "failed"
                        if state in _PR_FAILED
                        else "observed"
                        if state == "published"
                        else "pending"
                    ),
                    at=_text(row["updated_at"]),
                    source="candidate_pull_requests",
                    detail=_text(row["reason"]),
                    link=_pr_link(self.github_repo, number),
                )
            )
        return items

    def _review_items(self, sha: str, reviews: list[Any]) -> list[EvidenceItem]:
        items: list[EvidenceItem] = []
        for row in reviews:
            if str(row["reviewed_sha"]) != sha:
                continue
            state = str(row["state"])
            if state in _REVIEW_OBSERVED:
                status = "observed"
            elif state in _REVIEW_FAILED:
                status = "failed"
            elif state == "superseded":
                status = "superseded"
            else:
                status = "pending"
            label = f"Review {state}"
            items.append(
                EvidenceItem(
                    kind="review",
                    ref=str(row["review_id"]),
                    label=label,
                    state=state,
                    status=status,
                    at=_text(row["updated_at"]),
                    source="reviews",
                    detail=_text(row["reason"]),
                    link=_pr_link(self.github_repo, row["pr_number"]),
                )
            )
        return items

    def _correction_items(self, sha: str, corrections: list[Any]) -> list[EvidenceItem]:
        items: list[EvidenceItem] = []
        for row in corrections:
            if str(row["reviewed_sha"]) != sha:
                continue
            state = str(row["state"])
            label = f"Correction from {row['source']} {state}"
            if row["acknowledged_at"]:
                label += f"; confirmed {row['acknowledged_at']}"
            items.append(
                EvidenceItem(
                    kind="correction",
                    ref=str(row["correction_id"]),
                    label=label,
                    state=state,
                    status="observed" if state in _CORRECTION_DONE else "pending",
                    at=_text(row["created_at"]),
                    source="lead_corrections",
                )
            )
        return items

    def _integration_items(self, sha: str, stack: list[Any]) -> list[EvidenceItem]:
        items: list[EvidenceItem] = []
        for row in stack:
            if str(row["candidate_sha"]) != sha:
                continue
            state = str(row["state"])
            head = self._guarded(
                "aggregate_pull_requests",
                lambda number=row["pr_number"]: self.snap.execute(
                    "SELECT head_sha, state FROM aggregate_pull_requests "
                    "WHERE project_key = ? AND pr_number = ?",
                    (self.project_key, number),
                ).fetchone(),
                None,
            )
            label = (
                f"Integration #{row['pr_number']} member {state} "
                f"at position {row['position']}; stacked head "
                f"{_short(_text(row['stacked_head_sha']))}"
            )
            if head is not None:
                label += (
                    f"; integration head {_short(_text(head['head_sha']))} "
                    f"({head['state']})"
                )
            items.append(
                EvidenceItem(
                    kind="integration",
                    ref=f"#{row['pr_number']}",
                    label=label,
                    state=state,
                    status="observed" if state == "integrated" else "pending",
                    at=_text(row["updated_at"]) or _text(row["stacked_at"]),
                    source="aggregate_stack_members",
                    link=_pr_link(self.github_repo, row["pr_number"]),
                )
            )
        return items

    def _ci_items(self, sha: str) -> list[EvidenceItem]:
        rows = self._guarded(
            "ci_merge_ledger",
            lambda: _rows(
                self.snap,
                "SELECT merge_sha, pr_number, integration_branch, state, reason, "
                "updated_at FROM ci_merge_ledger "
                "WHERE project_key = ? AND candidate_sha = ? ORDER BY recorded_at",
                (self.project_key, sha),
            ),
            [],
        )
        items: list[EvidenceItem] = []
        for row in rows:
            self.aggregate_ids.add(str(row["merge_sha"]))
            state = str(row["state"])
            label = f"CI on {row['integration_branch']} {state}"
            items.append(
                EvidenceItem(
                    kind="ci",
                    ref=str(row["merge_sha"]),
                    label=label,
                    state=state,
                    status=(
                        "observed"
                        if state in _CI_DONE
                        else "failed"
                        if state in _CI_FAILED
                        else "pending"
                    ),
                    at=_text(row["updated_at"]),
                    source="ci_merge_ledger",
                    detail=_text(row["reason"]),
                )
            )
        return items

    def _merge_items(self, sha: str, settlements: list[Any]) -> list[EvidenceItem]:
        items: list[EvidenceItem] = []
        for row in settlements:
            if str(row["candidate_sha"]) != sha:
                continue
            state = str(row["state"])
            merge_sha = _text(row["merge_sha"])
            if state in _SETTLEMENT_DONE and merge_sha:
                status = "observed"
            elif state in _SETTLEMENT_FAILED:
                status = "failed"
            else:
                status = "pending"
            label = f"Merge settlement {state}"
            if merge_sha:
                label += f"; merge {_short(merge_sha)}"
            items.append(
                EvidenceItem(
                    kind="merge",
                    ref=merge_sha or str(row["settlement_id"]),
                    label=label,
                    state=state,
                    status=status,
                    at=_text(row["updated_at"]),
                    source="merge_settlements",
                    detail=_text(row["reason"]),
                    link=_pr_link(self.github_repo, row["pr_number"]),
                )
            )
        return items

    def _activation_items(self, merge_sha: str) -> list[EvidenceItem]:
        apply_id = f"activate:{merge_sha}"
        self.aggregate_ids.add(apply_id)
        intent = self._guarded(
            "activation_applies",
            lambda: self.snap.execute(
                "SELECT state, reason, updated_at FROM activation_applies "
                "WHERE apply_id = ?",
                (apply_id,),
            ).fetchone(),
            None,
        )
        receipt = self._guarded(
            "control_operations",
            lambda: self.snap.execute(
                "SELECT operation_id, state, result_json, created_at "
                "FROM control_operations WHERE kind = 'merge.activated' "
                "AND dedup_key = ?",
                (f"merge.activated:{merge_sha}",),
            ).fetchone(),
            None,
        )
        items: list[EvidenceItem] = []
        if intent is None and receipt is None and self.self_host is False:
            return [
                EvidenceItem(
                    kind="activation",
                    ref=apply_id,
                    label="Activation not applicable (project does not self-host)",
                    state="not_applicable",
                    status="not_applicable",
                    at=None,
                    source="project configuration",
                )
            ]
        if intent is None and self.self_host is None:
            items.append(
                EvidenceItem(
                    kind="activation",
                    ref=apply_id,
                    label="Activation unknown: no intent recorded and the "
                    "project's self-host setting is unavailable",
                    state="none",
                    status="unavailable",
                    at=None,
                    source="activation_applies",
                )
            )
        elif intent is None:
            items.append(
                EvidenceItem(
                    kind="activation",
                    ref=apply_id,
                    label="Activation pending: no activation intent recorded yet",
                    state="none",
                    status="pending",
                    at=None,
                    source="activation_applies",
                )
            )
        else:
            state = str(intent["state"])
            if state == "verified":
                status = "observed"
                label = "Activation intent verified"
            elif state in _ACTIVATION_FAILED:
                status = "failed"
                label = f"Activation {state}"
            else:
                status = "pending"
                label = f"Activation pending ({state})"
            items.append(
                EvidenceItem(
                    kind="activation",
                    ref=apply_id,
                    label=label,
                    state=state,
                    status=status,
                    at=_text(intent["updated_at"]),
                    source="activation_applies",
                    detail=_text(intent["reason"]),
                )
            )
        if receipt is None and intent is None and self.self_host is None:
            pass
        elif receipt is None:
            items.append(
                EvidenceItem(
                    kind="outcome",
                    ref=f"merge.activated:{merge_sha}",
                    label="Activation receipt not recorded",
                    state="none",
                    status="pending",
                    at=None,
                    source="control_operations",
                )
            )
        else:
            self.aggregate_ids.add(str(receipt["operation_id"]))
            try:
                result = json.loads(str(receipt["result_json"]))
            except ValueError:
                result = {}
            generation = (
                result.get("activated_generation") if isinstance(result, dict) else None
            )
            label = "Merge activated"
            if generation is not None:
                label += f" in runtime generation {generation}"
            items.append(
                EvidenceItem(
                    kind="outcome",
                    ref=f"merge.activated:{merge_sha}",
                    label=label,
                    state=str(receipt["state"]),
                    status="observed",
                    at=_text(result.get("activated_at"))
                    if isinstance(result, dict)
                    else _text(receipt["created_at"]),
                    source="control_operations",
                )
            )
        return items

    # -- control -----------------------------------------------------------

    def _control(self, admitted_state: str | None) -> ControlState:
        from hermes_orchestrator.project_pauses import read_pause
        from hermes_orchestrator.system_winddown import current_system_state

        pause = self._guarded(
            "project_pauses", lambda: read_pause(self.snap, self.project_key), None
        )
        system = self._guarded(
            "system_operating_state", lambda: current_system_state(self.snap), None
        )
        return ControlState(
            project_paused=pause is not None,
            pause_reason=None if pause is None else pause.reason,
            pause_actor=None if pause is None else pause.actor,
            paused_at=None if pause is None else pause.paused_at,
            system_intent="unavailable" if system is None else system.intent,
            system_phase="unavailable" if system is None else system.phase,
            # An unreadable system state is never read as "on".
            execution_allowed=False if system is None else system.execution_allowed,
            admitted_state=admitted_state,
        )

    # -- history -----------------------------------------------------------

    def _history(self) -> tuple[tuple[HistoryEntry, ...], int]:
        placeholders, ids = _in(sorted(self.aggregate_ids))

        def read() -> tuple[tuple[HistoryEntry, ...], int]:
            total = int(
                self.snap.scalar(
                    "SELECT count(*) FROM events "
                    f"WHERE aggregate_id IN ({placeholders})",
                    ids,
                )
                or 0
            )
            rows = _rows(
                self.snap,
                "SELECT sequence, event_type, aggregate_type, aggregate_id, "
                "occurred_at, actor FROM events "
                f"WHERE aggregate_id IN ({placeholders}) "
                "ORDER BY sequence DESC LIMIT ?",
                (*ids, self.history_limit),
            )
            entries = []
            for row in reversed(rows):
                raw_actor = _text(row["actor"])
                entries.append(
                    HistoryEntry(
                        sequence=int(row["sequence"]),
                        event_type=str(row["event_type"]),
                        aggregate_type=str(row["aggregate_type"]),
                        aggregate_id=str(row["aggregate_id"]),
                        occurred_at=str(row["occurred_at"]),
                        # INFRA-521: display the canonical role name for
                        # a provenance actor that names a model or tool
                        # (``codex_merger``/``sol`` -> ``reviewer``,
                        # etc.); the stored ``events.actor`` value
                        # itself is never rewritten.
                        actor=None if raw_actor is None else canonical_actor(raw_actor),
                        attention=_attention_event(str(row["event_type"])),
                        intervention=raw_actor in OPERATOR_ACTORS,
                    )
                )
            entries = tuple(entries)
            return entries, total

        return self._guarded("events", read, ((), 0))

    # -- recovery ----------------------------------------------------------

    def _obligations(
        self,
        admission: EvidenceItem | None,
        attempts: tuple[AttemptEvidence, ...],
        candidates: tuple[CandidateEvidence, ...],
    ) -> list[Obligation]:
        open_items: list[Obligation] = []
        if admission is not None and admission.state in ("paused", "blocked"):
            open_items.append(
                Obligation(
                    stage="admission",
                    ref=admission.ref,
                    owner="queue",
                    state=admission.state,
                    since=admission.at,
                    blocked=True,
                )
            )
        for attempt in attempts:
            if attempt.live:
                open_items.append(
                    Obligation(
                        stage="attempt",
                        ref=attempt.assignment_id,
                        owner=f"session {attempt.worker.session_id or 'unrecorded'}",
                        state=attempt.state,
                        since=attempt.acknowledged_at or attempt.created_at,
                        blocked=False,
                    )
                )
        stage_for = {
            "correction": "correction",
            "delivery": "delivery",
            "pull_request": "review",
            "review": "review",
            "integration": "integration",
            "ci": "ci",
            "merge": "merge",
            "activation": "activation",
            "outcome": "activation",
        }
        owner_for = {
            "correction": "implementer",
            "delivery": "review intake",
            "pull_request": "pull request publication",
            "review": "reviewer",
            "integration": "reviewer integration",
            "ci": "CI settlement",
            "merge": "merge settlement",
            "activation": "post-merge activation",
            "outcome": "post-merge activation",
        }
        for candidate in candidates:
            if not candidate.latest:
                continue
            for item in candidate.items:
                if item.status not in ("pending", "failed"):
                    continue
                open_items.append(
                    Obligation(
                        stage=stage_for.get(item.kind, item.kind),
                        ref=item.ref,
                        owner=owner_for.get(item.kind, item.source),
                        state=item.state,
                        since=item.at,
                        blocked=item.status == "failed"
                        or item.state in _BLOCKED_STATES,
                    )
                )
        return open_items

    def _next_retry(
        self, candidates: tuple[CandidateEvidence, ...]
    ) -> tuple[str | None, str | None]:
        """The earliest future instant any owner recorded for an open
        record: a settlement lease or wake claim lease expiry (after which
        the owner may retry), or a worktree cleanup's next attempt. The
        source label says which; a lease expiry is never called a retry.
        ``(None, None)`` when no owner recorded one."""

        found: list[tuple[datetime, str, str]] = []

        def consider(value: object, source: str) -> None:
            parsed = _parse(_text(value))
            if parsed is not None and parsed > self.now:
                found.append((parsed, str(value), source))

        latest = next((item for item in candidates if item.latest), None)
        if latest is not None:
            for row in self._guarded(
                "merge_settlements",
                lambda: _rows(
                    self.snap,
                    "SELECT lease_expires_at FROM merge_settlements "
                    "WHERE issue_id = ? AND project_key = ? AND candidate_sha = ? "
                    "AND state NOT IN ('settled', 'failed')",
                    (self.issue_id, self.project_key, latest.candidate_sha),
                ),
                [],
            ):
                consider(row["lease_expires_at"], "merge settlement lease expires")
            for row in self._guarded(
                "wake_deliveries",
                lambda: _rows(
                    self.snap,
                    "SELECT claim_expires_at FROM wake_deliveries "
                    "WHERE issue_id = ? AND project_key = ? AND candidate_sha = ? "
                    "AND state NOT IN ('completed', 'rejected', 'superseded')",
                    (self.issue_id, self.project_key, latest.candidate_sha),
                ),
                [],
            ):
                consider(row["claim_expires_at"], "review delivery claim lease expires")
        for row in self._guarded(
            "worktree_leases",
            lambda: _rows(
                self.snap,
                "SELECT cleanup_next_after FROM worktree_leases "
                "WHERE issue_id = ? AND project_key = ? AND state != 'reclaimed'",
                (self.issue_id, self.project_key),
            ),
            [],
        ):
            consider(row["cleanup_next_after"], "worktree cleanup next attempt")
        if not found:
            return None, None
        found.sort()
        return found[0][1], found[0][2]

    def _admission_proof(self, candidates: tuple[CandidateEvidence, ...]) -> str | None:
        latest = next((item for item in candidates if item.latest), None)
        if latest is None:
            return None
        row = self._guarded(
            "wake_deliveries",
            lambda: self.snap.execute(
                "SELECT event_id, admission_kind, admitted_at FROM wake_deliveries "
                "WHERE issue_id = ? AND project_key = ? AND candidate_sha = ? "
                "AND admitted_at IS NOT NULL ORDER BY admitted_at DESC LIMIT 1",
                (self.issue_id, self.project_key, latest.candidate_sha),
            ).fetchone(),
            None,
        )
        if row is None:
            return None
        return (
            f"{row['admission_kind'] or 'unrecorded'} at {row['admitted_at']} "
            f"for {row['event_id']}"
        )

    def _recovery(
        self,
        admission: EvidenceItem | None,
        attempts: tuple[AttemptEvidence, ...],
        candidates: tuple[CandidateEvidence, ...],
        history: tuple[HistoryEntry, ...],
        control: ControlState,
    ) -> RecoveryFacts:
        obligations = self._obligations(admission, attempts, candidates)
        stage: str | None = None
        owner: str | None = None
        if obligations:
            current = max(
                obligations,
                key=lambda item: (
                    STAGE_ORDER.index(item.stage) if item.stage in STAGE_ORDER else -1
                ),
            )
            stage, owner = current.stage, current.owner
        blocked = [
            (parsed, item.since)
            for item in obligations
            if item.blocked and (parsed := _parse(item.since)) is not None
        ]
        oldest_since: str | None = None
        oldest_age: int | None = None
        if blocked:
            blocked.sort()
            oldest_since = blocked[0][1]
            oldest_age = max(0, int((self.now - blocked[0][0]).total_seconds()))
        next_retry_at, next_retry_source = self._next_retry(candidates)
        last_refusal = next(
            (entry for entry in reversed(history) if _refusal_event(entry.event_type)),
            None,
        )
        final_outcome: EvidenceItem | None = None
        latest = next((item for item in candidates if item.latest), None)
        if latest is not None:
            for item in latest.items:
                if item.kind == "outcome" and item.status == "observed":
                    final_outcome = item
            if final_outcome is None and any(
                item.kind == "activation" and item.status == "not_applicable"
                for item in latest.items
            ):
                # No activation exists for this project: the merge is the
                # final outcome its own owner records.
                final_outcome = next(
                    (
                        item
                        for item in latest.items
                        if item.kind == "merge" and item.status == "observed"
                    ),
                    None,
                )
        return RecoveryFacts(
            stage=stage,
            owner=owner,
            obligations=tuple(obligations),
            oldest_blocked_since=oldest_since,
            oldest_blocked_age_seconds=oldest_age,
            next_retry_at=next_retry_at,
            next_retry_source=next_retry_source,
            last_refusal=last_refusal,
            admission_proof=self._admission_proof(candidates),
            final_outcome=final_outcome,
            interventions=sum(1 for entry in history if entry.intervention),
        )

    # -- attention ---------------------------------------------------------

    def _attention(
        self,
        attempts: tuple[AttemptEvidence, ...],
        candidates: tuple[CandidateEvidence, ...],
        recovery: RecoveryFacts,
        control: ControlState,
    ) -> tuple[AttentionItem, ...]:
        items: list[AttentionItem] = []
        for obligation in recovery.obligations:
            if not obligation.blocked:
                continue
            kind = (
                "actionable_wait"
                if obligation.state in ("paused", "blocked", "stalled")
                else "failure"
            )
            items.append(
                AttentionItem(
                    kind=kind,
                    ref=obligation.ref,
                    reason=f"{obligation.stage} {obligation.state} "
                    f"(owner: {obligation.owner})",
                    since=obligation.since,
                    fingerprint=_fingerprint(
                        kind, obligation.stage, obligation.ref, obligation.state
                    ),
                )
            )
        live = [attempt for attempt in attempts if attempt.live]
        claims = {
            attempt.claim.ref
            for attempt in live
            if attempt.claim is not None and attempt.claim.state == "active"
        }
        if len(live) > 1:
            refs = ",".join(sorted(attempt.assignment_id for attempt in live))
            items.append(
                AttentionItem(
                    kind="conflict",
                    ref=refs,
                    reason=f"{len(live)} live assignments for one task",
                    since=max((a.created_at or "" for a in live), default=None),
                    fingerprint=_fingerprint("conflict", "assignments", refs),
                )
            )
        elif len(claims) > 1:
            refs = ",".join(sorted(claims))
            items.append(
                AttentionItem(
                    kind="conflict",
                    ref=refs,
                    reason=f"{len(claims)} active claims for one task",
                    since=None,
                    fingerprint=_fingerprint("conflict", "claims", refs),
                )
            )
        for attempt in live:
            cell_state = attempt.worker.cell_state
            if cell_state is not None and cell_state not in ("active", "starting"):
                items.append(
                    AttentionItem(
                        kind="stale_observation",
                        ref=attempt.assignment_id,
                        reason=(
                            f"assignment {attempt.state} but its cell is {cell_state}"
                        ),
                        since=attempt.acknowledged_at or attempt.created_at,
                        fingerprint=_fingerprint(
                            "stale", attempt.assignment_id, attempt.state, cell_state
                        ),
                    )
                )
        latest = next((item for item in candidates if item.latest), None)
        if latest is not None:
            for item in latest.items:
                if item.kind != "delivery" or item.status != "pending":
                    continue
                expired = self._guarded(
                    "wake_deliveries",
                    lambda ref=item.ref: self.snap.execute(
                        "SELECT claim_expires_at FROM wake_deliveries "
                        "WHERE project_key = ? AND event_id = ? "
                        "AND state = 'claimed'",
                        (self.project_key, ref),
                    ).fetchone(),
                    None,
                )
                lease = (
                    None
                    if expired is None
                    else _parse(_text(expired["claim_expires_at"]))
                )
                if lease is not None and lease <= self.now:
                    items.append(
                        AttentionItem(
                            kind="stale_observation",
                            ref=item.ref,
                            reason="review delivery claim lease expired "
                            f"at {expired['claim_expires_at']}",
                            since=_text(expired["claim_expires_at"]),
                            fingerprint=_fingerprint(
                                "stale", item.ref, expired["claim_expires_at"]
                            ),
                        )
                    )
        return tuple(items)
