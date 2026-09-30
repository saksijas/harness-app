"""Read-only status and diagnosis: ``explain issue`` and ``board`` (INFRA-543).

Agents rebuilt issue status from raw ``sqlite3`` reads of the state
database. This module composes the reads the owning modules already
expose into one typed view per issue, so that status and diagnosis never
need a hand-written query:

* ``scheduler.graph_snapshot`` -- admission-derived graph node,
  prerequisites, parked reason, dispatch eligibility, project pause;
* ``account_switch.open_switch_identity_in`` -- the open-switch fence;
* ``terminal_ownership.projection_drift_issues`` -- settled merges whose
  projection lags;
* ``residual_completion.observe_residuals`` to observe residuals, and
  ``completion_barrier.evaluate_barrier_in`` -- the SAME pure classifier
  :meth:`CompletionBarrier.check_in` uses -- to classify them, so explain
  never runs a second, possibly-disagreeing Done/residual decision.

Everything else (claims, seats, leases, wakes, assignments, packets,
reviews, settlements, harness-owned PRs, CI ledger) is read in ONE query
per table per project, never per issue, so ``board`` stays a fixed
handful of queries however many issues a project has. The only
per-issue read is ``observe_residuals``, and it runs only for issues
that merged but have not reached Done.

Nothing here writes. Every function only calls ``.execute`` (and the
``SAVEPOINT``/``RELEASE`` pair ``graph_snapshot`` wraps its reads in) on
the reader it is given; the CLI hands it a ``mode=ro`` connection.

:func:`derive_next` is the ONE next-action derivation: ``explain``'s
``Next:`` line and ``board``'s per-issue reason both come from it. It
names only commands the CLI parser accepts today, and says so plainly
when there is none.
"""

from __future__ import annotations

import json
import shlex
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from hermes_orchestrator.account_switch import (
    _latest_bound_for_seat,
    open_switch_identity_in,
)
from hermes_orchestrator.activation_notice import ambiguous_activations
from hermes_orchestrator.cells import _graph_eligible_issue
from hermes_orchestrator.ci_window import (
    _decoded_packet,
    _packet_groups,
    _red_base_basis,
    failure_group_packets,
)
from hermes_orchestrator.command_names import render as render_command
from hermes_orchestrator.completion_barrier import evaluate_barrier_in
from hermes_orchestrator.config import PolicyConfig
from hermes_orchestrator.git import WorktreeGit
from hermes_orchestrator.lead_outbox import UNRESOLVED_CORRECTION_STATES
from hermes_orchestrator.lost_work import LOST_WORK_CATEGORY
from hermes_orchestrator.operator_decisions import (
    GATING_PENDING_DECISION_SQL,
    SEAT_SCOPED_WATCHDOG_DECISION_CATEGORIES,
)
from hermes_orchestrator.post_merge_ab import (
    CODE_ATTEMPTS_EXHAUSTED as AB_CODE_ATTEMPTS_EXHAUSTED,
)
from hermes_orchestrator.post_merge_ab import EXHAUSTED as AB_EXHAUSTED
from hermes_orchestrator.post_merge_ab import RETRY_GRANTED as AB_RETRY_GRANTED
from hermes_orchestrator.project_driver import PENDING_CANDIDATE_WAKE_STATES
from hermes_orchestrator.project_pauses import PROJECT_PATH_PAUSE_ACTOR
from hermes_orchestrator.project_work_graph import (
    WorkNode,
    issue_node_id,
    packet_node_id,
)
from hermes_orchestrator.pull_request_publication import (
    FOREIGN_PULL_REQUEST_AT_HEAD,
)
from hermes_orchestrator.queue import TERMINAL_ISSUE_STATES
from hermes_orchestrator.red_run import held_settlements, open_red_rows
from hermes_orchestrator.refusals import (
    INTEGRATION_HEAD_CLEAR_COMMAND,
    PENDING_CLEAR,
    REFUSALS,
    operator_only_text,
    render_clear,
)
from hermes_orchestrator.residual_completion import observe_residuals
from hermes_orchestrator.resources import LatestSample, latest_resource_sample
from hermes_orchestrator.scheduler import (
    WorkerShortfall,
    graph_snapshot,
    worker_shortfall,
)
from hermes_orchestrator.settlement import REVOKED_FOR_REWORK
from hermes_orchestrator.target_expiry import (
    DEFAULT_TARGET_ACK_TIMEOUT_MINUTES,
    TARGET_EXPIRED_EVENT,
    TargetAckStatus,
    TargetExpiry,
    expiry_blocker_in,
    unacknowledged_targets_in,
)
from hermes_orchestrator.terminal_ownership import projection_drift_issues
from hermes_orchestrator.worktrees import GitPort, cleanup_reason_is_wait

NO_COMMAND = "no supported command; ask the Coordinator"

#: Board sections, in display order. ``done`` issues older than the
#: merged window and ``not_admitted`` never appear on the board.
STAGES = (
    "queued_ready",
    "queued_not_ready",
    "claimed",
    "in_review",
    "merged",
    "blocked",
)

_MERGED_REVIEW_STATES = ("merged", "externally_integrated")
#: Reviewer correction (one definition of a pending candidate wake):
#: ``'superseded'`` is not a real ``wake_deliveries.state`` value (see
#: ``transport_state.WakeDeliveryState``) and never occurs, so it is
#: never excluded here. Every OTHER non-terminal state (``deferred``,
#: ``stalled``, ``review_held``, ``publication_refused`` -- as well as
#: :data:`PENDING_CANDIDATE_WAKE_STATES`) is loaded so it can be
#: rendered under its own name (see ``_wake_reason`` below); only
#: ``completed``/``rejected`` are excluded as genuinely done with.
_OPEN_WAKE_EXCLUDED = ("completed", "rejected")
_LIVE_ASSIGNMENT_STATES = ("published", "acknowledged")
_OPEN_PACKET_STATES = ("planned", "reserved", "returned")
_MERGED_ADMISSION_STATES = ("qa", "post_merge_acceptance")
#: INFRA-569: a paused admission's newest hold-relevant event as a JSON
#: ``[event_type, to, reason]`` -- ``issue.parked`` (a ``work park`` hold),
#: ``issue.unparked`` or ``issue.transitioned``. Correlated on
#: ``admitted_issues a``; parsed by :func:`_hold`.
_HOLD_EVENT = (
    "CASE WHEN a.state = 'paused' THEN (SELECT json_array(e.event_type, "
    "json_extract(e.payload_json, '$.to'), "
    "json_extract(e.payload_json, '$.reason')) FROM events e "
    "WHERE e.aggregate_type = 'issue' AND e.aggregate_id = a.issue_id "
    "AND e.event_type IN ('issue.parked', 'issue.unparked', "
    "'issue.transitioned') ORDER BY e.sequence DESC LIMIT 1) END"
)

#: INFRA-544: the fence code of an open account switch, and the sharper
#: one when its newest journaled event is ``account_switch.
#: adoption_uncertain`` (the switch wrote the destination credential but
#: could not prove adoption; it stays open and fenced).
SWITCH_OPEN = "account_switch_in_progress"
SWITCH_ADOPTION_UNCERTAIN = "adoption_uncertain"


# -- typed facts -------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Admission:
    state: str
    priority: int
    admitted_at: str
    updated_at: str
    #: INFRA-569: why a paused admission is held -- the newest
    #: ``issue.parked`` receipt's or paused ``issue.transitioned``
    #: event's reason; ``None`` when not paused or none was journaled.
    hold_reason: str | None = None
    #: INFRA-569: ``"parked"`` while a ``work park`` receipt is the
    #: newest hold event (``work unpark`` clears it), ``"paused"`` for
    #: any other journaled pause, else ``None``.
    hold_kind: str | None = None


@dataclass(frozen=True, slots=True)
class GraphFact:
    node_id: str
    state: str
    prerequisites: tuple[str, ...]
    dependency_ready: bool
    dispatch_eligible: bool
    parked_reason: str | None


@dataclass(frozen=True, slots=True)
class Seat:
    cell_id: str
    role: str
    account: str | None
    session_id: str | None
    state: str
    #: INFRA-546 correction db8ffa36 packet 1: the turn journal's answer
    #: (``lead_wakes.seat_is_idle`` negated) -- a Stop newer than the last
    #: turn start is idle. Held claims are NOT activity: see ``claims``.
    busy: bool
    #: INFRA-563 (critique S5): open, gating seat-scoped watchdog
    #: decisions for THIS cell's current session (a logged-out seat, a
    #: refused or unverified switch destination). They describe the
    #: seat, so they are shown here, never as a blocker of whatever issue
    #: the seat's newest assignment names.
    decisions: tuple[PendingDecision, ...] = ()
    #: INFRA-546: active ``work_claims`` rows the cell holds (assigned
    #: work), reported beside ``busy``, never folded into it.
    claims: int = 0
    #: INFRA-587: the seat alias's newest journaled account binding
    #: (:func:`hermes_orchestrator.account_bindings.latest_bindings`),
    #: or ``None`` when the seat alias was never bound.
    binding: SeatAccountBinding | None = None
    #: INFRA-587: the account grant in force for this cell, or ``None``.
    #: When set it is what ``board``/``explain`` show as the seat's
    #: account, so the grant and a stored-login binding never disagree
    #: on screen.
    grant: SeatGrantView | None = None


@dataclass(frozen=True, slots=True)
class SeatGrantView:
    """INFRA-587: one cell's grant on ``board``/``explain``."""

    account_alias: str
    #: ``"cell"`` or ``"role"``.
    scope: str
    granted_at: str
    #: ``account_grant.launch_status``: ``"effective"`` (the newest
    #: launch carries this grant and its seat is proven running),
    #: ``"pending_relaunch"``, ``"unverified"`` (no proof yet that the
    #: launch is running), ``"credential_missing"`` or
    #: ``"credential_unreadable"`` (the wrapper refused that launch).
    status: str
    #: The supported command sequence that settles a non-effective
    #: status; ``None`` when effective.
    clear: str | None = None


def _shown_account(seat: Seat) -> str | None:
    """The account the seat runs as: the granted alias only once a launch
    carries the grant; until then the seat is still on its stored login."""

    grant = seat.grant
    if grant is not None and grant.status == "effective":
        return grant.account_alias
    return seat.account


def _grant_note(seat: Seat) -> str:
    grant = seat.grant
    if grant is None or grant.status == "effective":
        return ""
    return f" [grant {grant.account_alias} {grant.status.replace('_', ' ')}]"


def _seat_account_text(seat: Seat) -> str:
    grant = seat.grant
    if grant is None:
        return _binding_text(seat.binding)
    return (
        f"granted {grant.account_alias} ({grant.scope} grant, "
        f"{grant.status.replace('_', ' ')}) since {grant.granted_at}"
        + (f"; clear: {grant.clear}" if grant.clear else "")
    )


@dataclass(frozen=True, slots=True)
class SeatAccountBinding:
    """INFRA-587: the non-secret summary of one seat's account binding
    shown on ``board``/``explain`` (no fingerprints)."""

    seat_alias: str
    account_alias: str | None
    #: ``"recorded"``, ``"derived"`` or ``None``; see ``account_bindings``.
    account_alias_source: str | None
    reason: str | None
    bound_at: str
    #: The seat was reseeded onto its own login after this binding.
    handed_back: bool = False


def _binding_text(binding: SeatAccountBinding | None) -> str:
    if binding is None:
        return "unbound"
    account = binding.account_alias or "unknown"
    source = (
        f" ({binding.account_alias_source})" if binding.account_alias_source else ""
    )
    ended = " (handed back)" if binding.handed_back else ""
    return f"{binding.seat_alias}->{account}{source} since {binding.bound_at}{ended}"


@dataclass(frozen=True, slots=True)
class Claim:
    claim_id: str
    cell_id: str
    role: str
    opened_at: str
    seat: Seat | None


@dataclass(frozen=True, slots=True)
class Lease:
    lease_id: str
    branch: str
    path: str
    state: str
    submitted_candidate_sha: str | None


@dataclass(frozen=True, slots=True)
class Wake:
    event_id: str
    status: str
    state: str
    candidate_sha: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class Packet:
    kind: str
    packet_id: str
    state: str


@dataclass(frozen=True, slots=True)
class PendingTargetAck:
    """INFRA-593: the explain view of ``target_expiry.TargetAckStatus`` --
    a composed target (claim + lease + ``published`` package) still waiting
    for its exact-session ACK. Past ``timeout_minutes`` the daemon expires
    it. Age and expiry are computed only by ``TargetAckStatus``.

    ``ack_refusal`` is why activation would refuse the ACK, judged by
    ``cells._graph_eligible_issue`` -- the exact predicate the ACK's
    commit-time recheck runs, on the same snapshot -- or ``None``.
    ``expiry_outcome``/``expiry_detail`` are set only for a due target the
    daemon cannot expire: the no-op ``target_expiry.expiry_blocker_in``
    returns from ``expire_target``'s own predicate code."""

    assignment_id: str
    cell_id: str
    session_id: str
    published_at: str
    age_seconds: int
    timeout_minutes: int
    expires_at: str
    expired: bool
    ack_refusal: str | None = None
    expiry_outcome: str | None = None
    expiry_detail: str | None = None

    @classmethod
    def of(
        cls,
        status: TargetAckStatus,
        *,
        ack_refusal: str | None = None,
        blocker: TargetExpiry | None = None,
    ) -> PendingTargetAck:
        return cls(
            assignment_id=status.target.assignment_id,
            cell_id=status.target.cell_id,
            session_id=status.target.session_id,
            published_at=status.target.published_at.isoformat(),
            age_seconds=status.age_seconds,
            timeout_minutes=status.timeout_minutes,
            expires_at=status.expires_at.isoformat(),
            expired=status.expired,
            ack_refusal=ack_refusal,
            expiry_outcome=None if blocker is None else blocker.outcome,
            expiry_detail=None if blocker is None else blocker.detail,
        )


@dataclass(frozen=True, slots=True)
class ExpiredTarget:
    """INFRA-593: the issue's latest ``issue_target.expired`` whose lease
    the custodian has not reclaimed yet, with the lease's own
    ``cleanup_last_reason`` (why the last reclaim attempt deferred)."""

    assignment_id: str
    lease_id: str
    lease_state: str
    expired_at: str
    cleanup_last_reason: str | None


@dataclass(frozen=True, slots=True)
class Review:
    review_id: str
    event_id: str
    state: str
    reviewed_sha: str
    pr_number: int
    merge_sha: str | None
    reason: str | None
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class SettlementFact:
    settlement_id: str
    state: str
    candidate_sha: str
    merge_sha: str | None
    reason: str | None
    #: INFRA-578 packet 3: while the pre-merge hold defers this approved
    #: review with ``integration_head_red`` (``red_run.held_settlements``),
    #: the first red merge it reads and that merge's branch.
    held_red_merge_sha: str | None = None
    held_red_branch: str | None = None


@dataclass(frozen=True, slots=True)
class PullRequest:
    publication_id: str
    pr_number: int | None
    state: str
    head_sha: str
    reason: str | None


@dataclass(frozen=True, slots=True)
class CiEntry:
    merge_sha: str
    candidate_sha: str
    pr_number: int
    state: str
    reason: str | None
    #: INFRA-578: while this row is part of an open red run on its
    #: repository's integration branch (``red_run.open_red_rows``, via
    #: ``_ci_red_chain``), the merge sha its failing
    #: jobs are red since: its ``red_base.base_merge_sha``, else the
    #: earliest row in the open run that failed any of the same jobs
    #: (this row's own sha when none did). ``None`` outside an open run.
    red_since: str | None = None
    #: This row's OWN failing job names (its packet groups unioned with
    #: its ``red_base`` basis), in stored order; a row with no decodable
    #: failure of its own carries the run's first row's jobs instead.
    #: ``()`` outside an open run.
    failing_jobs: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Correction:
    correction_id: str
    state: str
    branch: str
    reviewed_sha: str


@dataclass(frozen=True, slots=True)
class Fence:
    kind: str
    identity: str
    detail: str
    #: INFRA-544: the registered refusal code this fence reports
    #: (``refusals.REFUSALS``/``PENDING_CLEAR``).
    code: str | None = None
    #: INFRA-577: the command that clears this fence, when the fence
    #: itself names it (``board`` prints it; ``stuck`` reports it).
    clear: str | None = None


@dataclass(frozen=True, slots=True)
class AmbiguousActivation:
    """INFRA-613: this issue's merge whose runtime activation is ambiguous.

    Read from the ``activate:<merge_sha>`` intent
    (``activation_notice.ambiguous_activations``): nothing proved which
    runtime is live after the merge, and nothing retries it on its own.
    """

    merge_sha: str
    reason: str | None
    updated_at: str


@dataclass(frozen=True, slots=True)
class PendingDecision:
    """INFRA-563: one open, gating ``operator_decisions`` row for an issue.

    Read-only projection -- nothing here raises or resolves a decision;
    that stays ``operator_decisions``'s job. ``answer_command`` is the
    operator's ``apply_operator_decision`` command, precomputed with this
    decision's id so ``board``/``explain`` never build it twice.
    """

    decision_id: str
    issue_id: str
    category: str | None
    question: str | None
    answer_command: str
    #: Critique S3: ``answer_command`` is the operator's command, never an
    #: agent's next step -- the same flag ``stuck`` carries.
    operator_only: bool = True
    #: Correction e8be1591 packet 4(3): what ``build_board`` orders by --
    #: the inbox's own order, most urgent first, then oldest.
    urgency: int = 2
    recorded_at: str = ""

    @property
    def operator_text(self) -> str:
        """The ``operator decision: ...`` rendering of the answer
        command, exactly as ``derive_next``/``stuck`` word it. INFRA-592:
        a lost-work hold is not operator-only; its text is its clear."""

        if not self.operator_only:
            return self.answer_command
        return operator_only_text(
            "operator_decision_pending", decision_id=self.decision_id
        )


@dataclass(frozen=True, slots=True)
class StaleBinding:
    """Correction e8be1591 packet 3: one roadmap alias bound to the issue
    and parked on ``graph_lifecycle.STALE_BINDING_REASON``.

    ``revision`` is the binding's CURRENT revision -- the CAS token the
    explicit ``work-graph bind`` needs -- and ``refusal`` the newest
    automatic renewal refusal the Merger journaled for this node on a
    ``wake.graph_blocked`` event (``None`` when none was journaled).
    """

    node_id: str
    issue_id: str
    revision: int
    completion_json: str
    refusal: str | None = None

    def clear_context(self) -> dict[str, object]:
        return {
            "node": self.node_id,
            "issue": self.issue_id,
            "completion": shlex.quote(self.completion_json),
            "revision": self.revision,
        }

    @property
    def command(self) -> str:
        return render_clear("binding_renewal_required", **self.clear_context()) or ""

    @property
    def text(self) -> str:
        return (
            f"binding {self.node_id} stale at revision {self.revision}"
            + (
                f" (auto-renewal refused: {self.refusal})"
                if self.refusal
                else ""
            )
            + ": "
            + operator_only_text("binding_renewal_required", **self.clear_context())
        )


@dataclass(frozen=True, slots=True)
class Residuals:
    blocking: tuple[str, ...]
    disposition: str | None
    reason: str


@dataclass(frozen=True, slots=True)
class NextAction:
    stage: str
    reason: str
    command: str | None
    #: INFRA-544: the refusal code of a blocked stage, keyed into
    #: ``refusals.REFUSALS`` (or ``refusals.PENDING_CLEAR`` when no
    #: supported command clears it); ``None`` for a moving stage.
    code: str | None = None
    #: INFRA-544: the review a ``review_blocked`` clear names, so ``stuck``
    #: renders the Merger's ``merge-settle --review`` with the real id.
    review_id: str | None = None
    #: INFRA-563: the ``operator_decisions`` row an ``operator_decision_pending``
    #: clear names, so ``stuck`` renders the real decision id.
    decision_id: str | None = None
    #: Correction e8be1591 packet 3: the stale binding a ``binding_renewal_required``
    #: clear names, so ``stuck`` renders the bind at its current revision.
    binding: StaleBinding | None = None

    @property
    def line(self) -> str:
        if self.command is not None:
            return self.command
        if self.stage == "done":
            # INFRA-567: a terminal issue is never "no supported command;
            # ask the Coordinator" -- there is nothing pending to name.
            return "nothing to do"
        if self.code == "operator_decision_pending" and self.decision_id:
            # Correction e8be1591 packet 2: name the decision and the
            # exact answer command, marked operator-only exactly as the
            # reason words it -- never "ask the Coordinator".
            return operator_only_text(
                "operator_decision_pending", decision_id=self.decision_id
            )
        if self.code == "binding_renewal_required" and self.binding is not None:
            return operator_only_text(
                "binding_renewal_required", **self.binding.clear_context()
            )
        return NO_COMMAND


@dataclass(frozen=True, slots=True)
class DispatchBlock:
    """INFRA-595: one project-wide or system-wide condition that keeps
    an eligible issue from actually dispatching, invisible to the
    per-issue lifecycle state ``derive_next`` otherwise reads alone.

    Composed once per :func:`load_project_facts` call by
    :func:`dispatch_blocks` and attached to every issue's
    :class:`IssueFacts` (and to the :class:`ProjectBoard` itself), so
    ``explain issue`` and ``board`` read the exact same list and can
    never disagree about what is blocking dispatch.
    """

    #: A short, stable name: ``"admission"``, ``"host_pressure"``,
    #: ``"daemon_tick"``, or ``"daemon_crash_loop"``.
    name: str
    #: Human-readable detail naming the condition and its evidence.
    detail: str
    #: The exact CLI (or ``launchctl``) command that clears it.
    clear: str
    #: A stable code, parallel to ``NextAction.code``.
    code: str


@dataclass(frozen=True, slots=True)
class LaunchdStatus:
    """launchd's own view of the daemon job (``launchctl print``).

    ``running`` reflects its ``state = running`` line; ``last_exit_code``
    its ``last exit code = N`` line (``None`` when absent or unparsed).
    The CLI's injectable probe builds this; nothing here calls
    ``launchctl`` -- this module only ever reads a value it is handed.
    """

    running: bool
    last_exit_code: int | None
    #: INFRA-613: the ``runs = N`` launch counter, so the activation
    #: probe can tell a run that ended AFTER it started watching from the
    #: exit it inherited (``None`` when absent or unparsed).
    runs: int | None = None

    @property
    def crash_looping(self) -> bool:
        # Relaunched by launchd (not running right now) after a nonzero
        # exit -- never a clean stop (exit 0) or a job never yet run.
        return not self.running and bool(self.last_exit_code)


@dataclass(frozen=True, slots=True)
class IssueFacts:
    issue_id: str
    project_key: str | None
    admission: Admission | None = None
    graph: GraphFact | None = None
    claims: tuple[Claim, ...] = ()
    lease: Lease | None = None
    wakes: tuple[Wake, ...] = ()
    packets: tuple[Packet, ...] = ()
    reviews: tuple[Review, ...] = ()
    settlements: tuple[SettlementFact, ...] = ()
    pull_requests: tuple[PullRequest, ...] = ()
    ci: tuple[CiEntry, ...] = ()
    fences: tuple[Fence, ...] = ()
    corrections: tuple[Correction, ...] = ()
    residuals: Residuals | None = None
    projection_drift: bool = False
    #: INFRA-563: open, gating ``operator_decisions`` rows for this issue
    #: (``operator_decisions.GATING_PENDING_DECISION_SQL``). Read-only.
    decisions: tuple[PendingDecision, ...] = ()
    #: Correction e8be1591 packet 3: roadmap aliases bound to this issue
    #: and parked on a stale binding the automatic renewal did not cure.
    stale_bindings: tuple[StaleBinding, ...] = ()
    #: INFRA-595: project-wide/system-wide conditions keeping dispatch
    #: closed right now (see :class:`DispatchBlock`), the SAME tuple for
    #: every issue in the project this call loaded.
    dispatch_blocks: tuple[DispatchBlock, ...] = ()
    #: INFRA-593: the issue's composed target still awaiting its ACK.
    unacknowledged_target: PendingTargetAck | None = None
    #: INFRA-593: an expired target whose lease is still unreclaimed.
    expired_target: ExpiredTarget | None = None
    #: INFRA-613: this issue's merges whose runtime activation is ambiguous.
    ambiguous_activations: tuple[AmbiguousActivation, ...] = ()

    @property
    def latest_review(self) -> Review | None:
        return self.reviews[0] if self.reviews else None

    @property
    def candidate_shas(self) -> tuple[str, ...]:
        shas: list[str] = []
        if self.lease is not None and self.lease.submitted_candidate_sha:
            shas.append(self.lease.submitted_candidate_sha)
        shas.extend(wake.candidate_sha for wake in self.wakes)
        shas.extend(review.reviewed_sha for review in self.reviews)
        return tuple(dict.fromkeys(sha for sha in shas if sha))


#: INFRA-620: the per-candidate CI states, in lifecycle order:
#: ``working -> pr_open -> ci_watching <-> ci_fixing -> done | needs_input``.
CI_STATES = ("working", "pr_open", "ci_watching", "ci_fixing", "done", "needs_input")


@dataclass(frozen=True, slots=True)
class CandidateCiState:
    """INFRA-620: where an issue's candidate stands in its CI lifecycle.

    Derived by :func:`candidate_ci_state` from the facts ``explain`` and
    ``board`` already load -- the claim and lease, the published
    ``candidate_pull_requests`` row, the review's ``merge_sha`` and that
    merge's ``ci_merge_ledger`` row (``red_run.open_red_rows`` decides
    red), and the issue's gating operator decisions. Nothing is stored:
    the CI settlement tick (``ci_settlement.CiSettlementTick``) moves the
    ledger, and this state follows it on the next read.
    """

    state: str
    detail: str
    pr_number: int | None = None
    merge_sha: str | None = None


@dataclass(frozen=True, slots=True)
class IssueExplanation:
    facts: IssueFacts
    next: NextAction
    ci_state: CandidateCiState | None = None

    def as_dict(self) -> dict[str, Any]:
        payload = asdict(self.facts)
        payload["candidate_shas"] = list(self.facts.candidate_shas)
        payload["next"] = {**asdict(self.next), "line": self.next.line}
        payload["ci_state"] = None if self.ci_state is None else asdict(self.ci_state)
        return payload


@dataclass(frozen=True, slots=True)
class BoardEntry:
    issue_id: str
    priority: int | None
    next: NextAction
    ci_state: CandidateCiState | None = None


@dataclass(frozen=True, slots=True)
class ProjectBoard:
    project_key: str
    sections: Mapping[str, tuple[BoardEntry, ...]]
    seats: tuple[Seat, ...]
    fences: tuple[Fence, ...]
    #: INFRA-563: the project's open, gating decisions on non-terminal
    #: admitted issues, most urgent then oldest first (``build_board``
    #: orders these; ``render_board`` prints them at the top of the
    #: project's section, ahead of ``fences``).
    decisions: tuple[PendingDecision, ...] = ()
    #: INFRA-601: active workers below the slot target while bindable
    #: ready work is eligible, naming what holds the free slots (``None``
    #: when there is no shortfall). ``name``/``detail``/``clear``/``code``
    #: match INFRA-595's dispatch-block shape.
    workers_below_target: WorkerShortfall | None = None
    #: INFRA-595: the same project-wide/system-wide dispatch blocks every
    #: issue's :attr:`IssueFacts.dispatch_blocks` carries, printed once at
    #: the top of the board ahead of ``decisions``/``fences``.
    dispatch_blocks: tuple[DispatchBlock, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "project_key": self.project_key,
            "workers_below_target": (
                None
                if self.workers_below_target is None
                else self.workers_below_target.as_dict()
            ),
            "dispatch_blocks": [asdict(block) for block in self.dispatch_blocks],
            "sections": {
                stage: [
                    {
                        "issue_id": entry.issue_id,
                        "priority": entry.priority,
                        "reason": entry.next.reason,
                        "next": entry.next.line,
                        "ci_state": (
                            None if entry.ci_state is None else entry.ci_state.state
                        ),
                    }
                    for entry in self.sections.get(stage, ())
                ]
                for stage in STAGES
            },
            "seats": [asdict(seat) for seat in self.seats],
            "fences": [asdict(fence) for fence in self.fences],
            "decisions": [asdict(decision) for decision in self.decisions],
        }


# -- project-wide/system-wide dispatch blocks (INFRA-595) -------------------
#
# For two days ``explain issue`` said "eligible; the daemon dispatches
# it" for a queued, dispatch-eligible issue while nothing actually
# dispatched: startup admission was closed, then host pressure was red,
# then the daemon was crash-looping, then it simply stopped ticking.
# Every one of those was true and readable somewhere, but never on the
# read surface a caller actually looked at. ``dispatch_blocks`` composes
# the four EXISTING sources of that evidence into one ordered tuple,
# reused by both ``explain`` and ``board`` (attached to every issue's
# ``IssueFacts`` and to the ``ProjectBoard`` itself) so the two can never
# disagree, and by ``_derive_next`` so a "the daemon dispatches it" reason
# is only ever given when nothing here says otherwise.


def _fmt_age(delta: timedelta) -> str:
    minutes = max(int(delta.total_seconds() // 60), 0)
    return f"{minutes}m" if minutes < 120 else f"{minutes // 60}h{minutes % 60:02d}m"


def _restart_command() -> str:
    # INFRA-626: the one supported restart, the same text the
    # runtime re-attempt refusal gives, so the two never say the restart
    # two ways. ``launchctl kickstart -k`` left the daemon.lock holder
    # orphaned and the new daemon crash-looping (INFRA-616).
    return render_command("restart")


@dataclass(frozen=True, slots=True)
class DaemonAdmission:
    """The admission decision the running daemon itself took when its
    supervisor reconciled at startup (``service.record_daemon_admission``).

    ``reason`` is why it is closed (``None`` when open)."""

    open: bool
    reason: str | None


def daemon_admission(reader: Any) -> DaemonAdmission | None:
    """INFRA-595: the ONE admission reader ``explain``/``board``
    (:func:`dispatch_blocks`) and ``status`` share.

    Reads the newest ``reconciliation_runs`` row the daemon's own startup
    reconcile recorded its decision on (``daemon_admission_open`` is
    non-NULL only there), never simply the newest row: a CLI
    ``reconcile`` writes a clean row without touching the daemon's
    in-memory admission. The recorded value is the daemon's own result,
    so observe mode and any finding on the string-findings path read as
    closed exactly as ``OrchestratorService.start`` decided. ``None``
    when no daemon has recorded a decision yet.

    A restart that crashes before its own recording still reads the
    previous daemon's decision here (stale, but not absent) -- the
    stale-tick and crash-loop blocks are what name that condition."""

    rows = _rows(
        reader,
        "SELECT daemon_admission_open, daemon_admission_reason "
        "FROM reconciliation_runs WHERE daemon_admission_open IS NOT NULL "
        "ORDER BY started_at DESC, rowid DESC LIMIT 1",
        (),
    )
    if not rows:
        return None
    reason = rows[0]["daemon_admission_reason"]
    return DaemonAdmission(
        open=bool(rows[0]["daemon_admission_open"]),
        reason=None if reason is None else str(reason),
    )


def _admission_block(reader: Any) -> DispatchBlock | None:
    """Closed daemon admission (:func:`daemon_admission`). Only a daemon
    restart re-runs startup reconciliation, so the clear is the restart
    (``reconcile`` alone never reopens the running daemon's admission)."""

    admission = daemon_admission(reader)
    if admission is not None and admission.open:
        return None
    detail = (
        "daemon startup admission closed: "
        f"{admission.reason or 'reconciliation not clean'}"
        if admission is not None
        else "no daemon startup reconciliation recorded"
    )
    return DispatchBlock(
        name="admission",
        detail=detail,
        clear=_restart_command(),
        code="admission_closed",
    )


def _host_pressure_block(sample: LatestSample | None) -> DispatchBlock | None:
    """From the same ``resource_samples`` row ``resources.read_host_pressure``
    reads (INFRA-477): anything but green holds new children there, so
    anything but green is named here too, with the sample's age alongside
    it -- the same age that decided whether a dispatch could trust it."""

    if sample is None or sample.pressure.lower() == "green":
        return None
    return DispatchBlock(
        name="host_pressure",
        detail=(
            f"host pressure {sample.pressure} (sample age {_fmt_age(sample.age)})"
        ),
        clear=_cmd("host-pressure", "--wait"),
        code="host_pressure_red",
    )


def _stale_tick_block(
    sample: LatestSample | None, *, policy: PolicyConfig
) -> DispatchBlock | None:
    """The daemon's own tick inserts a ``resource_samples`` row every
    tick (``service.tick``), so its age IS the time since the daemon's
    last completed tick. The threshold is a multiple of the existing
    ``resource_sample_freshness_minutes`` policy default (never a magic
    number, never a live edit): comfortably past a stalled sampler, far
    short of the retention window."""

    if sample is None:
        return None
    threshold = timedelta(minutes=3 * policy.resource_sample_freshness_minutes)
    if sample.age <= threshold:
        return None
    return DispatchBlock(
        name="daemon_tick",
        detail=(
            f"daemon has not completed a tick in {_fmt_age(sample.age)} "
            f"(no resource sample newer than that)"
        ),
        clear=_restart_command(),
        code="daemon_tick_stale",
    )


def _crash_loop_block(status: LaunchdStatus | None) -> DispatchBlock | None:
    """From launchd's own job state (``launchctl print``), read through
    the CLI's injectable probe -- never called from here."""

    if status is None or not status.crash_looping:
        return None
    return DispatchBlock(
        name="daemon_crash_loop",
        detail=(
            "daemon crash-looping: launchd relaunched it after exit code "
            f"{status.last_exit_code}"
        ),
        clear=_restart_command(),
        code="daemon_crash_loop",
    )


def dispatch_blocks(
    reader: Any,
    *,
    now: datetime,
    policy: PolicyConfig | None = None,
    launchd_status: LaunchdStatus | None = None,
) -> tuple[DispatchBlock, ...]:
    """Every project-wide/system-wide condition closing dispatch right
    now: startup admission, host pressure, a stale daemon tick, and a
    launchd crash loop -- in that order. Reuses the exact sources those
    four conditions are already computed/read from elsewhere; adds no
    table and no probe of its own. ``policy`` defaults to
    ``PolicyConfig()`` (config default only -- never a live read) so the
    stale-tick threshold is always the shipped default absent an
    explicit override."""

    effective_policy = policy or PolicyConfig()
    sample = latest_resource_sample(reader, now=now)
    blocks = (
        _admission_block(reader),
        _host_pressure_block(sample),
        _stale_tick_block(sample, policy=effective_policy),
        _crash_loop_block(launchd_status),
    )
    return tuple(block for block in blocks if block is not None)


# -- the one next-action derivation -----------------------------------------


def _hold(raw: object) -> dict[str, str | None]:
    """INFRA-569: ``hold_kind``/``hold_reason`` from a ``_HOLD_EVENT``."""

    if raw is None:
        return {"hold_kind": None, "hold_reason": None}
    event_type, to, reason = json.loads(str(raw))
    if event_type == "issue.parked":
        kind: str | None = "parked"
    elif event_type == "issue.transitioned" and to == "paused":
        kind = "paused"
    else:
        kind = None
    return {
        "hold_kind": kind,
        "hold_reason": None if kind is None or reason is None else str(reason),
    }


def _cmd(*parts: str) -> str:
    return render_command(*parts)


def _wake_reason(wake: Wake) -> str:
    """The ``Next:``/board reason for an open candidate wake.

    Reviewer correction (one definition of a pending candidate wake): a
    wake still in :data:`PENDING_CANDIDATE_WAKE_STATES` -- the same set
    ``project_driver.batch_status`` counts as pending -- is the ordinary
    in-flight path, reported as "awaiting merger verdict". Any OTHER
    non-terminal state (``deferred``, ``stalled``, ``review_held``,
    ``publication_refused``) is a distinct condition, named directly by
    its own state rather than folded into "awaiting merger verdict".
    """

    if wake.state in PENDING_CANDIDATE_WAKE_STATES:
        return (
            f"candidate {wake.candidate_sha[:12]} awaiting merger verdict "
            f"(wake {wake.state})"
        )
    return f"wake {wake.state}"


def _publication_blocked(
    facts: IssueFacts, wake: Wake, *, project: str
) -> NextAction | None:
    """INFRA-566: the candidate's publication, when it is what holds the
    wake -- so ``explain`` names the supported command instead of "ask the
    Coordinator".

    * ``foreign_pull_request_at_head`` (a ``pending`` row): a pull request
      no Harness record names sits at this exact head. A MERGED foreign
      pull request clears with ``candidate-withdraw`` for this wake (the
      wait counts no attempt, so the withdrawal's ``attempts = 0``
      precondition holds); an OPEN one still follows the lease branch, so
      withdrawing does not remove it -- its author or the Coordinator
      closes it on GitHub instead (INFRA-566 critic follow-up), so no
      command is offered.
    * ``pull_request_publication_mismatch`` (a ``refused`` row): the
      pull request that create opened stays Harness-owned, so a new
      commit on the lease branch plus ``candidate submit`` adopts it.
    """

    issue = facts.issue_id
    for pr in facts.pull_requests:
        if pr.head_sha != wake.candidate_sha:
            continue
        reason = pr.reason or ""
        if pr.state == "pending" and reason.startswith(FOREIGN_PULL_REQUEST_AT_HEAD):
            merged = "(merged," in reason
            command = None
            if merged:
                lease = facts.lease.lease_id if facts.lease is not None else None
                command = render_clear(
                    FOREIGN_PULL_REQUEST_AT_HEAD,
                    project=project,
                    issue=issue,
                    event=wake.event_id,
                    sha=wake.candidate_sha,
                    lease=lease,
                )
            return NextAction(
                "blocked",
                f"candidate {wake.candidate_sha[:12]} publication waits: "
                + _short(reason, 200)
                + (
                    ""
                    if merged
                    else "; Coordinator decision: its author or the "
                    "Coordinator closes the pull request on GitHub "
                    "(`gh pr close <n>`), then the daemon publishes this "
                    "candidate by itself"
                ),
                command,
                FOREIGN_PULL_REQUEST_AT_HEAD,
            )
        if pr.state == "refused" and reason == "pull_request_publication_mismatch":
            owned = f" #{pr.pr_number}" if pr.pr_number is not None else ""
            return NextAction(
                "blocked",
                f"candidate {wake.candidate_sha[:12]} publication refused "
                f"(pull_request_publication_mismatch); the pull request{owned} "
                "that create opened stays Harness-owned and a newer head on "
                "the lease branch adopts it: push a new commit, then",
                _cmd("candidate", "submit", issue),
                "pull_request_publication_mismatch",
            )
    return None


def derive_next(facts: IssueFacts) -> NextAction:
    """The issue's lifecycle stage, why, and the exact next command.

    Correction e8be1591 packet 3: a stale binding on a live issue adds
    its explicit ``work-graph bind`` (at the binding's current revision)
    to the reason. A stage that already blocks, or already names a
    command, keeps its stage and command; any other live stage (a review
    waiting on a graph_blocked wake) becomes ``blocked``/``binding_renewal_required``.
    """

    action = _derive_next(facts)
    admission = facts.admission
    if (
        not facts.stale_bindings
        or admission is None
        or admission.state in TERMINAL_ISSUE_STATES
        or action.stage in ("merged", "not_admitted")
    ):
        return action
    reason = "; ".join(
        [action.reason, *(binding.text for binding in facts.stale_bindings)]
    )
    if action.stage == "blocked" or action.command is not None:
        return replace(action, reason=reason)
    return NextAction(
        "blocked",
        reason,
        None,
        "binding_renewal_required",
        binding=facts.stale_bindings[0],
    )


def _derive_next(facts: IssueFacts) -> NextAction:
    """:func:`derive_next` before the stale-binding note.

    Shared by ``explain`` (its ``Next:`` line) and ``board`` (the one-line
    reason per issue). ``command`` is ``None`` when no supported command
    moves the issue forward (the daemon or another seat owns the next
    step, or only a Coordinator decision can).
    """

    issue = facts.issue_id
    project = facts.project_key or "<project>"
    admission = facts.admission
    if admission is None:
        return NextAction("not_admitted", "not in the admission queue", None)

    for fence in facts.fences:
        if fence.kind == "account_switch":
            return NextAction(
                "blocked",
                f"account switch {fence.identity[:12]} open: {fence.detail}",
                _cmd("account-switch", "resume", "--switch-id", fence.identity),
                fence.code or SWITCH_OPEN,
            )
        if fence.kind == "project_pause" and admission.state == "queued":
            if fence.detail.startswith(f"paused by {PROJECT_PATH_PAUSE_ACTOR}:"):
                # INFRA-591 reviewer-fix: the daemon's own missing-path
                # pause is not cleared by ``resume`` -- the next tick
                # pauses it again while the path is missing. It lifts by
                # itself once the configured repo_path is a directory.
                return NextAction(
                    "blocked",
                    f"project {fence.detail}; restore the folder, or point "
                    "the project's repo_path at the right folder and restart "
                    "the daemon; the pause lifts by itself once the path is "
                    "back (resume is undone on the next tick while it is "
                    "missing)",
                    None,
                    "project_paused",
                )
            # INFRA-544 correction 85b5532d packet 2: a project pause is
            # an operator decision -- never an agent's next command.
            return NextAction(
                "blocked",
                f"project {fence.detail}; "
                + operator_only_text("project_paused", project=project),
                None,
                "project_paused",
            )

    if facts.decisions and admission.state not in TERMINAL_ISSUE_STATES:
        # INFRA-563: a pending Coordinator/operator decision (for example
        # a graph_blocked escalation) blocks the issue until the operator
        # answers it. Never an agent's next command -- same operator-only
        # rendering as the project_pause fence above.
        decision = facts.decisions[0]
        if decision.category == LOST_WORK_CATEGORY:
            # INFRA-592: a vanished checkout holds only this issue; its
            # clear is the reviewed ``worktree-restore``, an agent's
            # command (the hold names it), never an operator answer.
            return NextAction(
                "blocked",
                f"lost-work finding {decision.decision_id[:12]} holds the "
                "issue: "
                + (decision.question or "the issue checkout is missing"),
                decision.answer_command,
                LOST_WORK_CATEGORY,
                decision_id=decision.decision_id,
            )
        return NextAction(
            "blocked",
            f"operator decision {decision.decision_id[:12]} pending"
            + (f" ({decision.category})" if decision.category else "")
            + ": "
            + (decision.question or "coordinator action required")
            + "; "
            + operator_only_text(
                "operator_decision_pending", decision_id=decision.decision_id
            ),
            None,
            "operator_decision_pending",
            decision_id=decision.decision_id,
        )

    review = facts.latest_review
    settlement = _settlement_for(facts, review)
    if review is not None and (
        review.state == "reconciliation_required"
        or (
            # A settlement also fails for a stale/blocked verdict that never
            # merged; only an approved or merged review has a merge to
            # reconcile.
            review.state in ("approved", "merged")
            and settlement is not None
            and settlement.state == "failed"
            and not (settlement.reason or "").startswith(REVOKED_FOR_REWORK)
        )
    ):
        why = (settlement.reason if settlement is not None else None) or (
            review.reason or review.state
        )
        return NextAction(
            "blocked",
            f"settlement failed after merge attempt: {_short(why)}",
            _cmd(
                "merge-reconcile",
                "--project",
                project,
                "--issue",
                issue,
                "--event",
                review.event_id,
                "--pr",
                str(review.pr_number),
                "--resolve",
            ),
            "settlement_failed_after_merge",
        )

    # INFRA-578: the issue's own merged review may not be
    # ``facts.latest_review`` -- a post-merge rework (opened once
    # integration CI on this merge went red) reads as a NEWER, unmerged
    # review or correction, and would otherwise route this merged issue
    # into the in-development/rework classification below. Scan every
    # review (not just the latest) for the one that actually merged, and
    # report red integration CI on it before anything downstream ever
    # reads it as unmerged rework -- checked BEFORE the ``done`` branch,
    # never gated on the admission state, because a merge covered by an
    # earlier red base can reach ``done`` while the branch it landed on
    # is still red (the one-repair rule never opens a rework issue for
    # it, so ``done`` is the only admission state it will ever have).
    merged_ci_red = _merged_review_ci_red(facts)
    if merged_ci_red is not None:
        return merged_ci_red
    if facts.ambiguous_activations:
        # INFRA-613: merged, but nothing proved which runtime is live;
        # checked before ``done`` for the same reason as red CI above --
        # the merge's issue reaches ``done`` regardless.
        ambiguous = facts.ambiguous_activations[0]
        return NextAction(
            "blocked",
            f"merged {ambiguous.merge_sha[:12]}, but its runtime activation "
            f"is ambiguous since {ambiguous.updated_at}: "
            f"{ambiguous.reason or 'no reason recorded'}; nothing retries "
            "it on its own; "
            + operator_only_text(
                "activation_ambiguous", merge_sha=ambiguous.merge_sha
            ),
            None,
            "activation_ambiguous",
        )

    if admission.state == "done":
        # INFRA-567: a terminal issue (Linear's own "Canceled"/"Duplicate"
        # statuses collapse to this SAME ``done`` row -- see
        # ``queue.TERMINAL_ISSUE_STATES`` -- so there is no separate
        # cancelled/obsolete branch to add here) reports how and when it
        # finished, never the bare word "done" again.
        return NextAction("done", _terminal_reason(facts, review, settlement), None)
    if admission.state in _MERGED_ADMISSION_STATES:
        return NextAction("merged", f"merged; admission is {admission.state}", None)

    if review is not None and review.state in _MERGED_REVIEW_STATES:
        if facts.residuals is not None and facts.residuals.blocking:
            return NextAction(
                "blocked",
                "merged but undispositioned residuals: "
                + ", ".join(facts.residuals.blocking[:3])
                + (" ..." if len(facts.residuals.blocking) > 3 else ""),
                _cmd(
                    "completion-dispose",
                    issue,
                    "--project",
                    project,
                    "--disposition",
                    "<same_scope|new_scope|obsolete>",
                    "--decided-by",
                    "<name>",
                ),
                "undispositioned_residuals",
            )
        if facts.projection_drift:
            return NextAction(
                "merged",
                "merge settled; admission projection pending (the daemon converges it)",
                None,
            )
        open_ci = [
            entry for entry in facts.ci if entry.state in ("pending", "unresolved")
        ]
        if open_ci or (settlement is not None and settlement.state == "merged"):
            return NextAction(
                "merged",
                "merged; CI settlement pending"
                + (f" ({open_ci[0].state})" if open_ci else ""),
                _cmd("ci-settle", "--project", project),
            )
        return NextAction("merged", "merged", None)

    if admission.state == "paused" and admission.hold_kind == "parked":
        # One clear per hold: a work park is released by work unpark.
        return NextAction(
            "blocked",
            f"parked: {admission.hold_reason}; "
            + operator_only_text("admission_work_parked", issue=issue),
            None,
            "admission_work_parked",
        )
    if admission.state in ("blocked", "paused"):
        reason = (
            f"paused: {admission.hold_reason}"
            if admission.hold_kind == "paused" and admission.hold_reason
            else facts.graph.parked_reason
            if facts.graph is not None and facts.graph.parked_reason
            else f"admission is {admission.state}"
        )
        return NextAction(
            "blocked",
            f"{reason}; " + operator_only_text("admission_parked", issue=issue),
            None,
            "admission_parked",
        )

    # A verdict binds only the sha it reviewed. A newer candidate waiting
    # on an open wake makes an older verdict history: the stage follows
    # the newest candidate, whatever the admission row still says.
    newest = next((w for w in facts.wakes if w.status == "CANDIDATE_READY"), None)
    if newest is not None and (
        review is None or review.reviewed_sha != newest.candidate_sha
    ):
        return _publication_blocked(facts, newest, project=project) or NextAction(
            "in_review", _wake_reason(newest), None
        )

    if review is not None and review.state == "approved":
        held = next(
            (
                each
                for each in facts.settlements
                if each.settlement_id == review.review_id
                and each.held_red_merge_sha is not None
            ),
            None,
        )
        if held is not None:
            # INFRA-578 packet 3: the pre-merge hold is deferring this
            # merge; name the code, the red merge it reads and the one
            # clearing command (refusals.INTEGRATION_HEAD_CLEAR_COMMAND).
            return NextAction(
                "blocked",
                f"approved; merge held: integration_head_red -- merge "
                f"{held.held_red_merge_sha} on {held.held_red_branch} failed "
                "CI; merges wait until its repair lands green or its head's "
                "CI is re-run green",
                INTEGRATION_HEAD_CLEAR_COMMAND.format(project=project),
                "integration_head_red",
                review.review_id,
            )
        # Reviewer correction (never print a merge-performing command):
        # ``merge-settle`` executes the merge, and the Merger is the sole
        # merge authority -- explain must never hand an operator a command
        # that performs one.
        return NextAction(
            "in_review",
            "approved; the Merger/daemon settles it "
            f"(merge-settle --review {review.review_id} is Merger-only)",
            None,
        )
    if review is not None and review.state == "blocked":
        return NextAction(
            "blocked",
            f"review blocked: {_short(review.reason or 'no reason')}; "
            + operator_only_text(
                "review_blocked", project=project, review=review.review_id
            ),
            None,
            "review_blocked",
            review.review_id,
        )

    active_claims = [claim for claim in facts.claims if claim.role != "review"]
    if admission.state == "review":
        wake = next((w for w in facts.wakes if w.status == "CANDIDATE_READY"), None)
        if wake is not None:
            return _publication_blocked(facts, wake, project=project) or NextAction(
                "in_review", _wake_reason(wake), None
            )
        # A wake is one per (project, status, candidate sha): only a NEW
        # commit re-arms review, so the clear is a retry, not a command
        # to run as-is (INFRA-544 correction 85b5532d).
        return NextAction(
            "blocked",
            "in review with no open candidate wake or live verdict; "
            + str(render_clear("review_without_wake", issue=issue)),
            None,
            "review_without_wake",
        )

    if admission.state == "in_development":
        if not active_claims and not facts.corrections:
            return NextAction(
                "blocked",
                "in development with no active work claim",
                render_clear(
                    "development_without_claim", project=project, issue=issue
                ),
                "development_without_claim",
            )
        if active_claims:
            claim = active_claims[0]
            holder = claim.cell_id
            if claim.seat is not None and _shown_account(claim.seat):
                holder = f"{claim.cell_id} ({_shown_account(claim.seat)})"
            reason = f"claimed by {holder}"
        else:
            # INFRA-544 correction 85b5532d: after a verdict returns the
            # issue for rework, the unresolved correction (and its rework
            # packet) carries the work, not a work claim -- the lead's
            # next step is the correction-bound submission, not a repair.
            reason = "rework with no work claim (the correction carries it)"
        if review is not None and review.state == "corrections_required":
            reason += f"; corrections required on {review.reviewed_sha[:12]}"
        # ``candidate submit`` refuses ``correction_binding_required``
        # while any correction on the lease branch is unresolved, so the
        # command must name it. Which one a candidate implements is the
        # lead's call: with several, the reason lists them and the
        # command keeps a placeholder rather than picking one.
        corrections = [c.correction_id for c in facts.corrections]
        if len(corrections) == 1:
            reason += f"; unresolved correction {corrections[0]}"
            return NextAction(
                "claimed",
                reason,
                _cmd("candidate", "submit", issue, "--correction", corrections[0]),
            )
        if corrections:
            reason += (
                f"; unresolved corrections {', '.join(corrections)}"
                " (name the one this candidate implements)"
            )
            return NextAction(
                "claimed",
                reason,
                _cmd("candidate", "submit", issue, "--correction", "<correction_id>"),
            )
        return NextAction("claimed", reason, _cmd("candidate", "submit", issue))

    if admission.state == "queued" and facts.unacknowledged_target is not None:
        # INFRA-593: the target's lease parks the graph node as already
        # leased; name the packet, its age and what clears it. The ACK is
        # recommended only when activation would accept it (N5): never
        # re-run an ACK that refuses the same way again.
        return _pending_target_next(issue, facts.unacknowledged_target)

    if admission.state == "queued":
        graph = facts.graph
        if graph is None:
            return NextAction(
                "blocked",
                "queued but absent from the work graph",
                None,
                "not_in_work_graph",
            )
        if not graph.dependency_ready:
            reason = graph.parked_reason or "prerequisites unresolved"
            prerequisite = _first_issue_prerequisite(graph)
            return NextAction(
                "queued_not_ready",
                reason,
                None
                if prerequisite is None
                else _cmd("explain", "issue", prerequisite),
            )
        if not graph.dispatch_eligible:
            reason = f"ready, not dispatchable: {graph.parked_reason or 'unknown'}"
            return NextAction("queued_ready", reason, None)
        if facts.dispatch_blocks:
            # INFRA-595: eligible is necessary but not sufficient -- name
            # the condition actually keeping it from dispatching (and its
            # clear command) instead of the generic "the daemon dispatches
            # it", which said nothing when admission was closed, host
            # pressure was red, or the daemon had stopped ticking.
            block = facts.dispatch_blocks[0]
            return NextAction(
                "queued_ready",
                f"eligible, but {block.detail}",
                block.clear,
                block.code,
            )
        return NextAction("queued_ready", "eligible; the daemon dispatches it", None)

    return NextAction(
        "blocked",
        f"unknown admission state {admission.state}",
        None,
        "unknown_admission_state",
    )


def _pending_target_next(issue: str, target: PendingTargetAck) -> NextAction:
    """The next step for a queued issue holding a composed target that is
    still waiting for its ACK (INFRA-593)."""

    age = f"{target.age_seconds // 60}m"
    head = f"target {target.assignment_id} to cell {target.cell_id}"
    ack = _cmd("target-issue-ack", target.assignment_id, "--session", target.session_id)
    if target.expired and target.expiry_outcome is None:
        return NextAction(
            "queued_ready",
            f"{head} unacknowledged for {age}, past the "
            f"{target.timeout_minutes}m ack timeout; the daemon expires it "
            "and requeues the issue on its next tick",
            None,
        )
    if target.expired:
        # The daemon's expiry is a no-op here: name its blocking
        # predicate and the supported command that clears it.
        blocker = target.expiry_outcome or ""
        if target.expiry_detail:
            blocker += f": {target.expiry_detail}"
        head = (
            f"{head} unacknowledged for {age}, past the "
            f"{target.timeout_minutes}m ack timeout, cannot be expired: {blocker}"
        )
        if target.ack_refusal is None:
            return NextAction("queued_ready", f"{head}; its seat acknowledges it", ack)
        return NextAction(
            "queued_not_ready",
            f"{head}; activation would refuse: {target.ack_refusal}",
            _park_clear(issue, target),
        )
    if target.ack_refusal is not None:
        return NextAction(
            "queued_not_ready",
            f"{head} awaiting its ACK for {age}, but activation would "
            f"refuse: {target.ack_refusal}; the daemon expires it at "
            f"{target.expires_at}",
            None,
        )
    return NextAction(
        "queued_ready",
        f"{head} awaiting its ACK for {age} (timeout "
        f"{target.timeout_minutes}m, expires {target.expires_at}); its seat "
        "acknowledges it",
        ack,
    )


#: The ``issue-requeue`` live-work reasons ``work park`` tolerates (its
#: ``_IDLE_HOLDS``) plus the checkout blockers park never probes: for
#: these ``work park`` clears the unexpirable target.
_PARK_CLEARS = frozenset(
    {
        "requeue_live_claim",
        "requeue_live_assignment",
        "checkout_modified",
        "checkout_unprovable",
    }
)


def _park_clear(issue: str, target: PendingTargetAck) -> str | None:
    """The command that clears a due target the daemon cannot expire and
    activation would refuse: ``work park`` (it supersedes the published
    packet) when park's own predicate accepts the blocker, else the
    blocking holder's registered clear -- never a park that refuses."""

    detail = target.expiry_detail
    if target.expiry_outcome != "live_work" or detail in _PARK_CLEARS:
        return _cmd("work", "park", issue, "--reason", "<reason>")
    return None if detail is None else render_clear(detail, issue=issue)


def _settlement_for(facts: IssueFacts, review: Review | None) -> SettlementFact | None:
    if review is None:
        return None
    for settlement in facts.settlements:
        if settlement.settlement_id == review.review_id:
            return settlement
    return None


def candidate_ci_state(facts: IssueFacts) -> CandidateCiState | None:
    """INFRA-620: the issue's per-candidate CI state (:data:`CI_STATES`).

    In order, first match wins:

    * ``needs_input`` -- a gating operator decision is open on a
      non-terminal issue (``derive_next`` reports the same decision);
    * ``ci_fixing`` -- any merge of this issue is part of an open red run
      (``CiEntry.red_since``: the one ``red_run.open_red_rows`` rule),
      until a later green merge closes the run;
    * the newest review, when it merged: ``ci_watching`` while its ledger
      row is ``unresolved`` (or not recorded yet), else ``done``;
    * ``pr_open`` -- a review or a published candidate pull request that
      has not merged. The pull request head's own CI is never waited on
      before a merge (operator ruling 2026-09-27; ``ci_pre_merge_gate``);
      it is read once merged, under the ``github_pull_request`` authority;
    * ``working`` -- a claim or worktree lease and no pull request yet.

    ``None`` when the issue has no work at all.
    """

    admission = facts.admission
    if facts.decisions and (
        admission is None or admission.state not in TERMINAL_ISSUE_STATES
    ):
        decision = facts.decisions[0]
        return CandidateCiState(
            "needs_input",
            f"operator decision {decision.decision_id[:12]} pending",
        )
    ci_by_merge = {entry.merge_sha: entry for entry in facts.ci}
    for review in facts.reviews:
        entry = ci_by_merge.get(review.merge_sha or "")
        if entry is not None and entry.red_since is not None:
            jobs = ", ".join(entry.failing_jobs) or entry.reason or "unknown"
            return CandidateCiState(
                "ci_fixing",
                f"integration CI red since {entry.red_since[:12]} ({jobs})",
                pr_number=review.pr_number,
                merge_sha=review.merge_sha,
            )
    latest = facts.latest_review
    if latest is not None and latest.merge_sha is not None:
        entry = ci_by_merge.get(latest.merge_sha)
        if entry is None or entry.state == "unresolved":
            detail = "merged; CI not recorded yet"
            if entry is not None:
                detail = "merged; CI not settled yet"
                if entry.reason:
                    detail += f" ({_short(entry.reason, 80)})"
            return CandidateCiState(
                "ci_watching",
                detail,
                pr_number=latest.pr_number,
                merge_sha=latest.merge_sha,
            )
        return CandidateCiState(
            "done",
            f"CI {entry.state}"
            + (f" ({_short(entry.reason, 280)})" if entry.reason else ""),
            pr_number=latest.pr_number,
            merge_sha=latest.merge_sha,
        )
    published = next(
        (pr for pr in facts.pull_requests if pr.pr_number is not None),
        None,
    )
    if latest is not None or published is not None:
        number = published.pr_number if published is not None else None
        if number is None and latest is not None and latest.pr_number:
            number = latest.pr_number
        return CandidateCiState(
            "pr_open",
            "pull request open; its CI is read once merged",
            pr_number=number,
        )
    if facts.claims or facts.lease is not None:
        return CandidateCiState("working", "no pull request yet")
    return None


def _merged_review_ci_red(facts: IssueFacts) -> NextAction | None:
    """INFRA-578: ``merged``, naming the failing jobs, for the newest
    review among ``facts.reviews`` (never just ``facts.latest_review``)
    that carries a ``merge_sha`` whose ``ci_merge_ledger`` row is still
    part of an open red run on its branch (``_ci_red_chain``: ``'failed'``
    or ``'corrected'`` with no ``'resolved'`` row after it).

    The review's own state is not consulted: a merge is a merge. The red
    base's merged review is moved on (for example to ``qa_rejected``)
    once CI escalation opens its repair correction, and gating on
    ``_MERGED_REVIEW_STATES`` would then show that merge as rework and
    undercount the board's merged section. The issue's unresolved
    correction (the repair) is named in the reason and, when it is the
    only one, in the ``candidate submit`` command, so the repair owner
    stays visible; a repair candidate already waiting on review is named
    instead of a command. ``None`` when no merge's CI is red -- the
    caller falls through to its ordinary classification, whatever the
    issue's own admission state (a merge covered by someone else's red
    base can reach ``done`` while its branch is still red).
    """

    for review in facts.reviews:
        if review.merge_sha is None:
            continue
        entry = next((e for e in facts.ci if e.merge_sha == review.merge_sha), None)
        if entry is None or entry.red_since is None:
            # No ledger row, or one outside any still-open red run.
            continue
        since = entry.red_since[:12]
        jobs = ", ".join(entry.failing_jobs) if entry.failing_jobs else (
            entry.reason or "unknown failure"
        )
        reason = (
            f"merged #{review.pr_number}, integration CI red since {since} "
            f"({jobs})"
        )
        corrections = [c.correction_id for c in facts.corrections]
        if corrections:
            reason += f"; repair: correction {', '.join(corrections)}"
        repair = next(
            (
                w
                for w in facts.wakes
                if w.status == "CANDIDATE_READY"
                and w.candidate_sha != review.reviewed_sha
            ),
            None,
        )
        command: str | None = None
        if repair is not None:
            reason += f"; repair candidate {repair.candidate_sha[:12]} in review"
        elif len(corrections) == 1:
            command = _cmd(
                "candidate", "submit", facts.issue_id, "--correction", corrections[0]
            )
        elif corrections:
            reason += " (name the one the repair candidate implements)"
            command = _cmd(
                "candidate", "submit", facts.issue_id, "--correction", "<correction_id>"
            )
        return NextAction("merged", reason, command)
    return None


def _date(stamp: str) -> str:
    """The calendar date of an ISO-8601 timestamp, for a compact "on
    <date>" reading. Falls back to the raw stamp on anything that does
    not parse -- the same permissive shape :func:`_after` already uses."""

    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return stamp
    return moment.date().isoformat()


def _terminal_reason(
    facts: IssueFacts, review: Review | None, settlement: SettlementFact | None
) -> str:
    """INFRA-567: the ``stage: done -- ...`` reason for a terminal issue --
    what merged, as what sha, when, and its settlement/CI status -- never
    the bare word ``done`` a second time (``stage: done -- done``).

    ``review.updated_at`` is the same merge-time proxy
    :func:`build_board` already uses for its 24h merged window, so the
    board and this reason never disagree about when an issue finished.
    A merge with no CI ledger row (never reconciled, or merged before CI
    tracking existed) falls back to the settlement's own state; a done
    issue with neither (its completion predates both, or was Linear-only)
    just says so, rather than inventing a status.
    """

    if review is None or review.merge_sha is None:
        return "done" if settlement is None else f"done ({settlement.state})"
    ci_entry = next(
        (entry for entry in facts.ci if entry.merge_sha == review.merge_sha), None
    )
    if ci_entry is not None:
        status = f"CI {ci_entry.state}"
    elif settlement is not None:
        status = f"settlement {settlement.state}"
    else:
        status = "no settlement record"
    return (
        f"merged #{review.pr_number} as {review.merge_sha[:8]} "
        f"on {_date(review.updated_at)} ({status})"
    )


def _first_issue_prerequisite(graph: GraphFact) -> str | None:
    for node_id in graph.prerequisites:
        if node_id.startswith("issue:"):
            return node_id[len("issue:") :]
    return None


def _short(text: str, limit: int = 80) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


# -- bulk loading: one query per table per project ---------------------------


#: Code-owned literal list (never caller input), inlined like
#: ``operator_decisions.GATING_PENDING_DECISION_SQL``.
_SEAT_SCOPED_CATEGORIES_SQL = ", ".join(
    f"'{name}'" for name in sorted(SEAT_SCOPED_WATCHDOG_DECISION_CATEGORIES)
)


def _in(values: Sequence[str]) -> str:
    return ",".join("?" for _ in values)


def _rows(reader: Any, sql: str, params: Iterable[object]) -> list[Any]:
    return list(reader.execute(sql, tuple(params)).fetchall())


def _job_names(groups: Iterable[dict[str, Any]]) -> tuple[str, ...]:
    """The failing job names off already-decoded root-cause ``groups`` --
    every group's ``failure_signature.job``, in stored order, deduplicated."""

    jobs: list[str] = []
    for group in groups:
        signature = group.get("failure_signature")
        job = signature.get("job") if isinstance(signature, dict) else None
        if isinstance(job, str) and job and job not in jobs:
            jobs.append(job)
    return tuple(jobs)


def _failing_jobs(packet_json: Any) -> tuple[str, ...]:
    """INFRA-578: the failing job names off a stored ``ci_merge_ledger``
    row's ``packet_json`` -- every root-cause group's ``failure_signature
    .job`` (:func:`ci_window.failure_group_packets` reads both the
    single- and multi-group stored shapes), in stored order, deduplicated."""

    return _job_names(failure_group_packets(packet_json))


def _row_jobs(decoded: dict[str, Any]) -> tuple[str, ...]:
    """INFRA-578: one ledger row's OWN failing job names -- the union of
    the groups its stored packet holds now and its ``red_base`` basis
    (:func:`ci_window._red_base_basis`: the full failure a partially
    covered packet keeps under ``red_base.original``, plus any group that
    reached the row later), in stored order, deduplicated."""

    return _job_names(
        (*_packet_groups(_red_base_basis(decoded)), *_packet_groups(decoded))
    )


def _ci_red_chain(
    open_rows: Sequence[Any],
) -> dict[str, tuple[str | None, tuple[str, ...]]]:
    """INFRA-578: for every row of an open red run, the merge sha its
    failure is red since and the row's failing job names.

    ``open_rows`` is exactly :func:`hermes_orchestrator.red_run.
    open_red_rows` (recording order): the ONE open-red-run rule the merge
    hold and the stall surface use too. This only derives each row's root
    and jobs, per ``(repository, integration_branch)`` run -- a second
    repository's run on the same branch name is never mixed in.

    Each row reports its OWN failing jobs (:func:`_row_jobs`), never the
    run's first row's. Its root ("red since") is, in order:

    * its packet's ``red_base.base_merge_sha`` -- ``CiWindow
      .cover_by_red_base``'s own record of which earlier merge covers the
      jobs it failed (the true root even after that base row left
      ``'failed'``);
    * else the earliest row in the open run that failed any of the same
      jobs (the row itself when none did) -- so a later merge that fails
      different jobs than the run's first row gets its own root;
    * else, for a row with no decodable failure of its own (a merge that
      landed on an already-red branch), the run's first row and that
      row's jobs.
    """

    chain: dict[str, tuple[str | None, tuple[str, ...]]] = {}
    #: (repository, branch) -> the open run's rows, oldest first:
    #: (merge sha, own jobs).
    runs: dict[tuple[str, str], list[tuple[str, tuple[str, ...]]]] = {}
    for row in open_rows:
        key = (str(row["repository"]), str(row["integration_branch"]))
        sha = str(row["merge_sha"])
        decoded = _decoded_packet(row["packet_json"])
        jobs = _row_jobs(decoded)
        run = runs.setdefault(key, [])
        red_base = decoded.get("red_base")
        base_sha = (
            red_base.get("base_merge_sha") if isinstance(red_base, dict) else None
        )
        if base_sha:
            root: str = str(base_sha)
        elif not jobs and run:
            root, jobs = run[0][0], run[0][1]
        else:
            wanted = set(jobs)
            root = next((member for member, seen in run if wanted & set(seen)), sha)
        chain[sha] = (root, jobs)
        run.append((sha, jobs))
    return chain


def _issue_filter(issue_id: str | None) -> tuple[str, tuple[object, ...]]:
    if issue_id is None:
        return "", ()
    return " AND issue_id = ?", (issue_id,)


def seat_account(reader: Any, profile_alias: str | None) -> str | None:
    """The account a seat runs: the destination of the newest
    ``account_switch.bound`` for its profile alias (a completed switch
    re-binds the seat), else the profile alias itself. INFRA-546
    correction db8ffa36 packet 1: the one derivation ``explain``,
    ``board`` and ``seat-state`` share."""

    if profile_alias is None:
        return None
    bound = _latest_bound_for_seat(reader, profile_alias) or {}
    destination = bound.get("destination_alias")
    return str(destination) if destination else profile_alias


def load_seats(
    reader: Any, project_key: str, *, cell_id: str | None = None
) -> tuple[Seat, ...]:
    """The project's active seats (or just ``cell_id``'s) -- the ONE
    place a seat's account, busy and pending decisions are computed
    (INFRA-546 correction db8ffa36 packet 1); ``explain``/``board`` and
    ``seat-state`` all read it.

    ``busy`` is the turn journal's idle predicate
    (:func:`~hermes_orchestrator.lead_wakes.seat_is_idle`), never a second
    definition of idleness; ``claims`` counts the active claims the cell
    holds, which describe assigned work, not current activity."""

    from hermes_orchestrator.account_bindings import latest_bindings
    from hermes_orchestrator.account_grant import grant_status
    from hermes_orchestrator.lead_wakes import seat_is_idle

    bindings = latest_bindings(reader)
    cell_filter = "" if cell_id is None else " AND cell_id = ?"
    cell_params: tuple[object, ...] = () if cell_id is None else (cell_id,)
    claim_counts = {
        str(row["cell_id"]): int(row["held"])
        for row in _rows(
            reader,
            "SELECT cell_id, COUNT(*) AS held FROM work_claims "
            f"WHERE project_key = ? AND state = 'active'{cell_filter} "
            "GROUP BY cell_id",
            (project_key, *cell_params),
        )
    }
    # INFRA-563 (critique S5): seat-scoped watchdog decisions attach to
    # the seat whose exact (cell, session) raised them.
    seat_decisions: dict[tuple[str, str], list[PendingDecision]] = {}
    for row in _rows(
        reader,
        "SELECT decision_id, issue_id, project_key, category, question, "
        "urgency, recorded_at, cell_id, session_id "
        "FROM operator_decisions WHERE project_key = ? "
        f"AND {GATING_PENDING_DECISION_SQL} "
        f"AND category IN ({_SEAT_SCOPED_CATEGORIES_SQL}){cell_filter} "
        "ORDER BY recorded_at ASC, rowid ASC",
        (project_key, *cell_params),
    ):
        seat_decisions.setdefault(
            (str(row["cell_id"]), str(row["session_id"])), []
        ).append(_pending_decision(row))
    seats: list[Seat] = []
    for row in _rows(
        reader,
        "SELECT cell_id, lane_role, profile_alias, session_id, state "
        "FROM project_cells WHERE project_key = ? AND state = 'active'"
        f"{cell_filter} ORDER BY lane_role, cell_id",
        (project_key, *cell_params),
    ):
        session = None if row["session_id"] is None else str(row["session_id"])
        alias = None if row["profile_alias"] is None else str(row["profile_alias"])
        seats.append(
            Seat(
                cell_id=str(row["cell_id"]),
                role=str(row["lane_role"]),
                account=seat_account(reader, alias),
                session_id=session,
                state=str(row["state"]),
                busy=session is not None and not seat_is_idle(reader, session),
                decisions=tuple(
                    seat_decisions.get((str(row["cell_id"]), str(session)), ())
                ),
                claims=claim_counts.get(str(row["cell_id"]), 0),
                binding=_seat_binding(bindings.get(alias or "")),
                grant=_seat_grant(grant_status(reader, str(row["cell_id"]))),
            )
        )
    return tuple(seats)


def _seat_grant(status: dict[str, Any] | None) -> SeatGrantView | None:
    if status is None:
        return None
    return SeatGrantView(
        account_alias=str(status["account_alias"]),
        scope=str(status["scope"]),
        granted_at=str(status["granted_at"]),
        status=str(status["status"]),
        clear=status.get("clear"),
    )


def _seat_binding(binding: Any) -> SeatAccountBinding | None:
    if binding is None:
        return None
    return SeatAccountBinding(
        seat_alias=binding.alias,
        account_alias=binding.account_alias,
        account_alias_source=binding.account_alias_source,
        reason=binding.reason,
        bound_at=binding.bound_at,
        handed_back=binding.handed_back,
    )


def load_project_facts(
    reader: Any,
    project_key: str,
    *,
    now: datetime,
    slot_limit: int,
    issue_id: str | None = None,
    policy: PolicyConfig | None = None,
    launchd_status: LaunchdStatus | None = None,
    target_ack_timeout_minutes: int = DEFAULT_TARGET_ACK_TIMEOUT_MINUTES,
    integration_branch: str | None = None,
    git: GitPort | None = None,
    snapshot: tuple[Any, Any] | None = None,
) -> tuple[
    dict[str, IssueFacts],
    tuple[Seat, ...],
    tuple[Fence, ...],
    tuple[DispatchBlock, ...],
]:
    """Every admitted issue's facts for ``project_key`` (or just
    ``issue_id``'s), plus the project's seats, project-wide fences, and
    INFRA-595's system-wide :func:`dispatch_blocks` (computed once here,
    the SAME tuple attached to every issue below).

    A fixed number of reads regardless of issue count: the graph
    snapshot, one query per table, one open-switch read per project cell,
    and ``observe_residuals`` only for merged-not-Done issues.
    """

    blocks = dispatch_blocks(
        reader, now=now, policy=policy, launchd_status=launchd_status
    )
    # INFRA-601: ``snapshot`` lets ``build_board`` read the graph ONCE for
    # both the facts and its worker-shortfall line.
    graph, _selection = (
        snapshot
        if snapshot is not None
        else graph_snapshot(reader, project_key, now=now, slot_limit=slot_limit)
    )
    issue_nodes: dict[str, WorkNode] = {
        node.issue_id: node
        for node in graph.nodes
        if node.kind == "issue" and node.issue_id is not None
    }
    extra, params = _issue_filter(issue_id)
    scope = (project_key, *params)
    stale_bindings = _stale_bindings(reader, graph.nodes)

    admissions = {
        str(row["issue_id"]): Admission(
            state=str(row["state"]),
            priority=int(row["priority"]),
            admitted_at=str(row["admitted_at"]),
            updated_at=str(row["updated_at"]),
            **_hold(row["hold_event"]),
        )
        for row in _rows(
            reader,
            "SELECT a.issue_id, a.state, a.priority, a.admitted_at, "
            f"a.updated_at, {_HOLD_EVENT} AS hold_event "
            f"FROM admitted_issues a WHERE a.project_key = ?{extra}",
            scope,
        )
    }

    claim_rows = _rows(
        reader,
        "SELECT claim_id, issue_id, cell_id, role, opened_at FROM work_claims "
        f"WHERE project_key = ? AND state = 'active'{extra} "
        "ORDER BY opened_at DESC, rowid DESC",
        scope,
    )
    seats = load_seats(reader, project_key)
    seat_by_cell = {seat.cell_id: seat for seat in seats}
    claims: dict[str, list[Claim]] = {}
    for row in claim_rows:
        claims.setdefault(str(row["issue_id"]), []).append(
            Claim(
                claim_id=str(row["claim_id"]),
                cell_id=str(row["cell_id"]),
                role=str(row["role"]),
                opened_at=str(row["opened_at"]),
                seat=seat_by_cell.get(str(row["cell_id"])),
            )
        )

    # One open-switch read per ACTIVE project cell (bounded by seats, not
    # issues), through account_switch's own fence query.
    switches = {
        seat.cell_id: found
        for seat in seats
        if (found := open_switch_identity_in(reader, seat.cell_id)) is not None
    }
    claim_cells = {row["cell_id"] for row in claim_rows}
    for cell_id in claim_cells - set(switches):
        found = open_switch_identity_in(reader, str(cell_id))
        if found is not None:
            switches[str(cell_id)] = found
    switch_codes = {
        found.switch_id: _switch_code(reader, found.switch_id)
        for found in switches.values()
    }
    project_fences: list[Fence] = [
        Fence(
            "account_switch",
            found.switch_id,
            f"cell {cell_id}",
            switch_codes[found.switch_id],
        )
        for cell_id, found in switches.items()
    ]
    pause_fence: tuple[Fence, ...] = ()
    if graph.pause is not None:
        pause_fence = (
            Fence(
                "project_pause",
                project_key,
                f"paused by {graph.pause.actor}: {graph.pause.reason}",
                "project_paused",
            ),
        )
        project_fences.extend(pause_fence)
    project_fences.extend(_post_merge_ab_fences(reader, project_key))
    project_fences.extend(_seat_binding_fences(reader, project_key))
    project_fences.extend(_seat_channel_fences(reader, project_key))
    project_fences.extend(_worktree_reclaim_stuck_fences(reader, project_key))

    leases: dict[str, Lease] = {}
    for row in _rows(
        reader,
        "SELECT lease_id, issue_id, branch, path, state, submitted_candidate_sha "
        f"FROM worktree_leases WHERE project_key = ? AND state != 'reclaimed'{extra} "
        "ORDER BY acquired_at ASC, rowid ASC",
        scope,
    ):
        leases[str(row["issue_id"])] = Lease(
            lease_id=str(row["lease_id"]),
            branch=str(row["branch"]),
            path=str(row["path"]),
            state=str(row["state"]),
            submitted_candidate_sha=(
                None
                if row["submitted_candidate_sha"] is None
                else str(row["submitted_candidate_sha"])
            ),
        )

    wakes: dict[str, list[Wake]] = {}
    for row in _rows(
        reader,
        "SELECT issue_id, event_id, status, state, candidate_sha, updated_at "
        "FROM wake_deliveries WHERE project_key = ? "
        f"AND state NOT IN ({_in(_OPEN_WAKE_EXCLUDED)}){extra} "
        "ORDER BY created_at DESC",
        (project_key, *_OPEN_WAKE_EXCLUDED, *params),
    ):
        wakes.setdefault(str(row["issue_id"]), []).append(
            Wake(
                event_id=str(row["event_id"]),
                status=str(row["status"]),
                state=str(row["state"]),
                candidate_sha=str(row["candidate_sha"]),
                updated_at=str(row["updated_at"]),
            )
        )

    packets: dict[str, list[Packet]] = {}
    for row in _rows(
        reader,
        "SELECT issue_id, assignment_id, state FROM lead_assignments "
        f"WHERE project_key = ? AND state IN ({_in(_LIVE_ASSIGNMENT_STATES)})"
        f"{extra} ORDER BY created_at DESC",
        (project_key, *_LIVE_ASSIGNMENT_STATES, *params),
    ):
        packets.setdefault(str(row["issue_id"]), []).append(
            Packet("assignment", str(row["assignment_id"]), str(row["state"]))
        )
    for row in _rows(
        reader,
        "SELECT issue_id, packet_id, state FROM subagent_packets "
        f"WHERE project_key = ? AND state IN ({_in(_OPEN_PACKET_STATES)})"
        f"{extra} ORDER BY created_at DESC",
        (project_key, *_OPEN_PACKET_STATES, *params),
    ):
        packets.setdefault(str(row["issue_id"]), []).append(
            Packet("subagent", str(row["packet_id"]), str(row["state"]))
        )

    reviews: dict[str, list[Review]] = {}
    for row in _rows(
        reader,
        "SELECT review_id, issue_id, event_id, state, reviewed_sha, pr_number, "
        "merge_sha, reason, created_at, updated_at FROM reviews "
        f"WHERE project_key = ?{extra} ORDER BY created_at DESC, rowid DESC",
        scope,
    ):
        reviews.setdefault(str(row["issue_id"]), []).append(
            Review(
                review_id=str(row["review_id"]),
                event_id=str(row["event_id"]),
                state=str(row["state"]),
                reviewed_sha=str(row["reviewed_sha"]),
                pr_number=int(row["pr_number"]),
                merge_sha=None if row["merge_sha"] is None else str(row["merge_sha"]),
                reason=None if row["reason"] is None else str(row["reason"]),
                created_at=str(row["created_at"]),
                updated_at=str(row["updated_at"]),
            )
        )

    held = {
        entry["settlement_id"]: entry
        for entry in held_settlements(reader, project_key=project_key)
    }
    settlements: dict[str, list[SettlementFact]] = {}
    for row in _rows(
        reader,
        "SELECT settlement_id, issue_id, state, candidate_sha, merge_sha, reason "
        f"FROM merge_settlements WHERE project_key = ?{extra} "
        "ORDER BY created_at DESC, rowid DESC",
        scope,
    ):
        settlements.setdefault(str(row["issue_id"]), []).append(
            SettlementFact(
                settlement_id=str(row["settlement_id"]),
                state=str(row["state"]),
                candidate_sha=str(row["candidate_sha"]),
                merge_sha=None if row["merge_sha"] is None else str(row["merge_sha"]),
                reason=None if row["reason"] is None else str(row["reason"]),
                held_red_merge_sha=(
                    held[str(row["settlement_id"])]["red_merge_sha"]
                    if str(row["settlement_id"]) in held
                    else None
                ),
                held_red_branch=(
                    held[str(row["settlement_id"])]["red_branch"]
                    if str(row["settlement_id"]) in held
                    else None
                ),
            )
        )

    # Harness-owned PRs: ``candidate_pull_requests`` is Harness's own
    # publication ledger; rows are matched to an issue by candidate sha.
    prs_by_sha: dict[str, list[PullRequest]] = {}
    for row in _rows(
        reader,
        # INFRA-566: a refused row keeps the number of the pull request
        # its create opened only in ``response_json`` (``pr_number`` is
        # NULL off ``published``); name it, since it is still ours.
        "SELECT publication_id, head_sha, state, reason, "
        "COALESCE(pr_number, CASE WHEN json_valid(response_json) "
        "THEN json_extract(response_json, '$.number') END) AS pr_number "
        "FROM candidate_pull_requests WHERE project_key = ? "
        "ORDER BY created_at DESC",
        (project_key,),
    ):
        prs_by_sha.setdefault(str(row["head_sha"]), []).append(
            PullRequest(
                publication_id=str(row["publication_id"]),
                pr_number=None if row["pr_number"] is None else int(row["pr_number"]),
                state=str(row["state"]),
                head_sha=str(row["head_sha"]),
                reason=None if row["reason"] is None else str(row["reason"]),
            )
        )

    ci_rows = list(
        _rows(
            reader,
            "SELECT merge_sha, candidate_sha, pr_number, state, reason, "
            "repository, integration_branch, packet_json FROM ci_merge_ledger "
            "WHERE project_key = ? ORDER BY recorded_at ASC, rowid ASC",
            (project_key,),
        )
    )
    red_chain = _ci_red_chain(open_red_rows(reader, project_key=project_key))
    ci_by_merge: dict[str, CiEntry] = {
        str(row["merge_sha"]): CiEntry(
            merge_sha=str(row["merge_sha"]),
            candidate_sha=str(row["candidate_sha"]),
            pr_number=int(row["pr_number"]),
            state=str(row["state"]),
            reason=None if row["reason"] is None else str(row["reason"]),
            red_since=red_chain.get(str(row["merge_sha"]), (None, ()))[0],
            failing_jobs=red_chain.get(str(row["merge_sha"]), (None, ()))[1],
        )
        for row in ci_rows
    }

    # Same set ``lead_outbox.active_correction_ids_in`` binds a submission
    # against (unresolved states), read once per project; narrowed to the
    # issue's lease branch below, exactly as ``candidate submit`` scopes it.
    corrections: dict[str, list[Correction]] = {}
    for row in _rows(
        reader,
        "SELECT correction_id, issue_id, branch, reviewed_sha, state "
        "FROM lead_corrections WHERE project_key = ? "
        f"AND state IN ({_in(UNRESOLVED_CORRECTION_STATES)}){extra} "
        "ORDER BY correction_id",
        (project_key, *UNRESOLVED_CORRECTION_STATES, *params),
    ):
        corrections.setdefault(str(row["issue_id"]), []).append(
            Correction(
                correction_id=str(row["correction_id"]),
                state=str(row["state"]),
                branch=str(row["branch"]),
                reviewed_sha=str(row["reviewed_sha"]),
            )
        )

    # INFRA-563: open, GATING operator decisions only (a non-gating category
    # -- ``operator_decisions.NON_GATING_DECISION_CATEGORIES`` -- never
    # blocks an issue, so it never appears here or on the board). Read
    # only; nothing here raises or resolves a decision.
    # Critique S5: a seat-scoped watchdog category is NOT an issue's
    # blocker (its issue id is only the seat's newest assignment); it is
    # shown on its seat above instead.
    decisions: dict[str, list[PendingDecision]] = {}
    for row in _rows(
        reader,
        "SELECT decision_id, issue_id, project_key, category, question, "
        "urgency, recorded_at "
        f"FROM operator_decisions WHERE project_key = ? "
        f"AND {GATING_PENDING_DECISION_SQL} AND (category IS NULL OR "
        f"category NOT IN ({_SEAT_SCOPED_CATEGORIES_SQL})){extra} "
        "ORDER BY recorded_at ASC, rowid ASC",
        scope,
    ):
        decisions.setdefault(str(row["issue_id"]), []).append(
            _pending_decision(row)
        )

    drifted = {
        record.issue_id
        for record in projection_drift_issues(reader, project_key=project_key)
    }

    unacknowledged: dict[str, PendingTargetAck] = {}
    for target in unacknowledged_targets_in(
        reader, project_key=project_key, issue_id=issue_id
    ):
        if target.issue_id in unacknowledged:
            continue
        status = target.status(now, target_ack_timeout_minutes)
        # N5: the SAME eligibility predicate the ACK's commit-time
        # recheck runs (the graph's eligible set mapped through
        # ``execution_node``, with the target's own lease exempt).
        eligible, refusal = _graph_eligible_issue(
            reader,
            project_key=project_key,
            issue_id=target.issue_id,
            now=now,
            slot_limit=slot_limit,
        )
        # A due target: would ``expire_target`` expire it? Its own
        # predicate code, read-only.
        blocker = (
            expiry_blocker_in(
                reader,
                assignment_id=target.assignment_id,
                now=now,
                timeout_minutes=target_ack_timeout_minutes,
                git=git if git is not None else WorktreeGit(),
                integration_branch=integration_branch,
            )
            if status.expired
            else None
        )
        unacknowledged[target.issue_id] = PendingTargetAck.of(
            status, ack_refusal=None if eligible else refusal, blocker=blocker
        )
    # INFRA-593 (N3): the newest expiry per issue whose lease is still
    # unreclaimed, with the custodian's last deferral reason.
    expired_targets: dict[str, ExpiredTarget] = {}
    for row in reader.execute(
        "SELECT e.aggregate_id AS issue_id, e.occurred_at, "
        "json_extract(e.payload_json, '$.assignment_id') AS assignment_id, "
        "l.lease_id, l.state AS lease_state, l.cleanup_last_reason "
        "FROM events e JOIN worktree_leases l "
        "ON l.lease_id = json_extract(e.payload_json, '$.worktree_lease_id') "
        "WHERE e.event_type = ? AND e.aggregate_type = 'issue' "
        "AND json_extract(e.payload_json, '$.project_key') = ? "
        "AND l.state != 'reclaimed' "
        + ("AND e.aggregate_id = ? " if issue_id is not None else "")
        + "ORDER BY e.sequence DESC",
        (TARGET_EXPIRED_EVENT, project_key)
        + ((issue_id,) if issue_id is not None else ()),
    ).fetchall():
        expired_targets.setdefault(
            str(row["issue_id"]),
            ExpiredTarget(
                assignment_id=str(row["assignment_id"]),
                lease_id=str(row["lease_id"]),
                lease_state=str(row["lease_state"]),
                expired_at=str(row["occurred_at"]),
                cleanup_last_reason=(
                    None
                    if row["cleanup_last_reason"] is None
                    else str(row["cleanup_last_reason"])
                ),
            ),
        )
    ambiguous_by_sha = {
        str(item["merge_sha"]): AmbiguousActivation(
            merge_sha=str(item["merge_sha"]),
            reason=None if item["reason"] is None else str(item["reason"]),
            updated_at=str(item["updated_at"]),
        )
        for item in ambiguous_activations(reader)
    }
    issue_ids = set(admissions) | ({issue_id} if issue_id is not None else set())
    result: dict[str, IssueFacts] = {}
    for current in sorted(issue_ids):
        node = issue_nodes.get(current)
        issue_reviews = tuple(reviews.get(current, ()))
        issue_claims = tuple(claims.get(current, ()))
        fences = (
            tuple(
                Fence(
                    "account_switch",
                    switches[claim.cell_id].switch_id,
                    f"cell {claim.cell_id} "
                    f"({switches[claim.cell_id].source_alias} -> "
                    f"{switches[claim.cell_id].destination_alias})",
                    switch_codes[switches[claim.cell_id].switch_id],
                )
                for claim in issue_claims
                if claim.cell_id in switches
            )
            + pause_fence
        )
        partial = IssueFacts(
            issue_id=current,
            project_key=project_key if current in admissions else None,
            admission=admissions.get(current),
            graph=None
            if node is None
            else GraphFact(
                node_id=node.node_id,
                state=node.state,
                prerequisites=node.prerequisites,
                dependency_ready=node.dependency_ready,
                dispatch_eligible=node.dispatch_eligible,
                parked_reason=node.parked_reason,
            ),
            claims=issue_claims,
            lease=leases.get(current),
            wakes=tuple(wakes.get(current, ())),
            packets=tuple(packets.get(current, ())),
            reviews=issue_reviews,
            settlements=tuple(settlements.get(current, ())),
            fences=fences,
            corrections=_branch_corrections(
                corrections.get(current, ()), leases.get(current)
            ),
            projection_drift=current in drifted,
            decisions=tuple(decisions.get(current, ())),
            stale_bindings=tuple(stale_bindings.get(current, ())),
            dispatch_blocks=blocks,
            unacknowledged_target=unacknowledged.get(current),
            expired_target=expired_targets.get(current),
        )
        shas = partial.candidate_shas
        merge_shas = [r.merge_sha for r in issue_reviews if r.merge_sha]
        result[current] = _with(
            partial,
            ambiguous_activations=tuple(
                ambiguous_by_sha[sha] for sha in merge_shas if sha in ambiguous_by_sha
            ),
            pull_requests=tuple(pr for sha in shas for pr in prs_by_sha.get(sha, ())),
            ci=tuple(ci_by_merge[sha] for sha in merge_shas if sha in ci_by_merge),
            residuals=_residuals(reader, partial, project_key, now),
        )
    return result, seats, tuple(project_fences), blocks


def _seat_binding_fences(reader: Any, project_key: str) -> list[Fence]:
    """INFRA-577: the project's lead seats whose cmux binding cannot carry
    pane and channel deliveries, each with its clearing command. It
    fences no issue.

    * ``seat_binding_lost``: a Builder cell or Reviewer seat with no
      active (and no staged) lead binding, read through the SAME
      detectors the lead heal uses (``lead_binding_heal
      .lost_lead_bindings``, and ``lost_reviewer_seat_bindings`` for the
      seats that have no ``project_cells`` row). Where a no-respawn
      relink can apply, the clear is ``restore-channel``.
    * ``seat_surface_unattributed``: an ACTIVE binding a restart kept on
      a surface that is gone because its live seat could not be placed
      (``cmux_surfaces.unattributed_live_bindings``); ``restore-channel``
      points it at the seat's surface."""

    from hermes_orchestrator.cmux_surfaces import unattributed_live_bindings
    from hermes_orchestrator.lead_binding_heal import (
        lost_lead_bindings,
        lost_reviewer_seat_bindings,
    )
    from hermes_orchestrator.reviewer_seats import REVIEWER_SEAT_CELL_PREFIX

    def seat(cell_id: str, lane_role: str | None) -> str:
        reviewer = lane_role == "review" or cell_id.startswith(
            REVIEWER_SEAT_CELL_PREFIX
        )
        return f"{'reviewer' if reviewer else 'lead'} seat {cell_id}"

    fences = [
        Fence(
            "seat_binding_lost",
            lost.binding_id,
            f"{seat(lost.cell_id, lost.lane_role)} session {lost.session_id} "
            f"binding generation {lost.generation} is {lost.state}"
            + (f" ({lost.lost_reason})" if lost.lost_reason else "")
            + f" since {lost.since}",
            clear=lost.relink_command or lost.clearing_command,
        )
        for lost in (
            *lost_lead_bindings(reader),
            *lost_reviewer_seat_bindings(reader),
        )
        if lost.project_key == project_key
    ]
    for row in unattributed_live_bindings(reader):
        if str(row["project_key"]) != project_key:
            continue
        detail = str(json.loads(str(row["payload_json"])).get("detail") or "")
        fences.append(
            Fence(
                "seat_surface_unattributed",
                str(row["binding_id"]),
                f"{seat(str(row['cell_id']), row['lane_role'])} session "
                f"{row['session_id']} binding generation {row['generation']} "
                f"is active on a surface that is gone since {row['occurred_at']}"
                + (f": {detail}" if detail else ""),
                clear=(
                    f"hermes-orchestrator restore-channel --project "
                    f"{project_key} --session {row['session_id']}"
                ),
            )
        )
    return fences


SEAT_CHANNEL_UNREGISTERED = "seat_channel_unregistered"


def _seat_channel_fences(reader: Any, project_key: str) -> list[Fence]:
    """INFRA-583: the project's actively bound lead seats that have a
    channel wake waiting (a ``pending`` ``channel_events`` row for the
    bound session) while the hub holds no live registration for that
    cell and session. The hub publishes a pending event only to a
    registered sidecar, so such a wake reaches an idle seat only
    through its stop hook, which an idle session never fires.
    ``restore-channel`` relaunches the same session on the canonical
    channel command. The fence clears once a registration goes live
    (the hub then replays the pending events) or the events are acked.
    It fences no issue."""

    from hermes_orchestrator.channel_hub import channel_registration_status
    from hermes_orchestrator.reviewer_seats import REVIEWER_SEAT_CELL_PREFIX

    fences: list[Fence] = []
    for row in _rows(
        reader,
        "SELECT b.binding_id, b.cell_id, b.session_id, b.generation, "
        "b.lane_role, COUNT(e.event_id) AS pending, "
        "MIN(e.created_at) AS oldest_at "
        "FROM cmux_surface_bindings b JOIN channel_events e "
        "ON e.session_id = b.session_id AND e.cell_id = b.cell_id "
        "AND e.state = 'pending' "
        "WHERE b.role = 'lead' AND b.state = 'active' AND b.project_key = ? "
        "GROUP BY b.binding_id ORDER BY b.cell_id ASC, b.lane_role ASC",
        (project_key,),
    ):
        cell_id = str(row["cell_id"])
        session_id = str(row["session_id"])
        status = channel_registration_status(
            reader, cell_id=cell_id, session_id=session_id
        )
        if status.active:
            continue
        oldest = _rows(
            reader,
            "SELECT packet_id FROM channel_events WHERE cell_id = ? "
            "AND session_id = ? AND state = 'pending' "
            "ORDER BY created_at ASC, rowid ASC LIMIT 1",
            (cell_id, session_id),
        )
        reviewer = row["lane_role"] == "review" or cell_id.startswith(
            REVIEWER_SEAT_CELL_PREFIX
        )
        fences.append(
            Fence(
                SEAT_CHANNEL_UNREGISTERED,
                str(row["binding_id"]),
                f"{'reviewer' if reviewer else 'lead'} seat {cell_id} session "
                f"{session_id} binding generation {row['generation']} has "
                f"{row['pending']} undelivered channel event(s) (oldest packet "
                f"{oldest[0]['packet_id'] if oldest else '?'} since "
                f"{row['oldest_at']}) and no live channel registration "
                f"({status.reason}"
                + (f": {status.close_reason}" if status.close_reason else "")
                + ")",
                clear=(
                    f"hermes-orchestrator restore-channel --project "
                    f"{project_key} --session {session_id}"
                ),
            )
        )
    return fences


#: INFRA-610: failed automatic reclaim attempts after which a requested
#: lease is surfaced as stuck instead of retried silently.
WORKTREE_RECLAIM_STUCK_ATTEMPTS = 5
WORKTREE_RECLAIM_STUCK = "worktree_reclaim_stuck"


def _worktree_reclaim_stuck_fences(reader: Any, project_key: str) -> list[Fence]:
    """INFRA-610: every requested, still-live lease of ``project_key``
    whose automatic reclaim FAILED at least
    :data:`WORKTREE_RECLAIM_STUCK_ATTEMPTS` times, with its typed
    ``cleanup_last_reason``. Before this, the attempt backed off to its
    60-minute cap and retried forever, visible only in
    ``worktree-cleanup --report``.

    ``cleanup_attempts`` (the counter ``WorktreeLeases.defer_cleanup``
    keeps) also counts obligation WAITS -- a bound process, a Sol writer,
    a pending review or wake -- and nothing resets it, so it is only the
    cheap pre-filter here. A lease fences when its LAST reason is a
    failure and at least the threshold of its ``worktree.cleanup_deferred``
    events SINCE its most recent wait-class deferral carry a failure
    reason (:func:`~hermes_orchestrator.worktrees.cleanup_reason_is_wait`
    is false). A lease merely waiting on an obligation never fences. It
    fences no issue; it clears when the lease reclaims, or when its last
    deferral records a wait again."""

    fences: list[Fence] = []
    for row in _rows(
        reader,
        "SELECT lease_id, issue_id, path, cleanup_attempts, "
        "cleanup_last_reason, cleanup_next_after FROM worktree_leases "
        "WHERE project_key = ? AND state IN ('active', 'checkpointed') "
        "AND cleanup_requested_at IS NOT NULL AND cleanup_attempts >= ? "
        "ORDER BY cleanup_attempts DESC, lease_id ASC",
        (project_key, WORKTREE_RECLAIM_STUCK_ATTEMPTS),
    ):
        last_reason = row["cleanup_last_reason"]
        if last_reason is None or cleanup_reason_is_wait(str(last_reason)):
            continue
        # Only the failures since the lease's most recent wait count: a
        # wait means the attempt got as far as an obligation, so older
        # failures are no longer evidence it is stuck.
        failures = 0
        for event in _rows(
            reader,
            "SELECT json_extract(payload_json, '$.reason') AS reason "
            "FROM events WHERE event_type = 'worktree.cleanup_deferred' "
            "AND aggregate_type = 'worktree_lease' AND aggregate_id = ? "
            "ORDER BY sequence",
            (row["lease_id"],),
        ):
            if cleanup_reason_is_wait(event["reason"]):
                failures = 0
            else:
                failures += 1
        if failures < WORKTREE_RECLAIM_STUCK_ATTEMPTS:
            continue
        fences.append(
            Fence(
                WORKTREE_RECLAIM_STUCK,
                str(row["lease_id"]),
                f"issue {row['issue_id']} checkout {row['path']}: "
                f"{failures} failed reclaim attempts, last "
                f"reason {row['cleanup_last_reason'] or 'none recorded'} "
                f"(next automatic attempt {row['cleanup_next_after'] or 'now'})",
                WORKTREE_RECLAIM_STUCK,
            )
        )
    return fences


def _post_merge_ab_fences(reader: Any, project_key: str) -> list[Fence]:
    """INFRA-551: the newest merge whose post-merge A/B attempts are
    exhausted (``post_merge_ab.EXHAUSTED``, journalled once per merge and
    retry grant), until ``post-merge-ab-retry`` grants more or a newer
    merge lands on the branch. It fences no issue: the comparison never
    gates a merge or intake; the fence only names the clear."""

    return [
        Fence(
            "post_merge_ab_exhausted",
            str(row["merge_sha"]),
            f"post-merge A/B of merge {str(row['merge_sha'])[:12]} errored on "
            f"all {row['attempts']} attempts",
            AB_CODE_ATTEMPTS_EXHAUSTED,
        )
        for row in _rows(
            reader,
            "SELECT e.aggregate_id AS merge_sha, "
            "json_extract(e.payload_json, '$.attempts') AS attempts "
            "FROM events e WHERE e.event_type = ? "
            "AND e.aggregate_type = 'ci_merge_ledger' "
            "AND json_extract(e.payload_json, '$.project_key') = ? "
            "AND NOT EXISTS (SELECT 1 FROM events g WHERE g.event_type = ? "
            "AND g.aggregate_type = 'ci_merge_ledger' "
            "AND g.aggregate_id = e.aggregate_id AND g.sequence > e.sequence "
            "AND json_extract(g.payload_json, '$.project_key') = ?) "
            "AND e.aggregate_id = (SELECT l.merge_sha FROM ci_merge_ledger l "
            "WHERE l.project_key = ? AND l.integration_branch = "
            "json_extract(e.payload_json, '$.integration_branch') "
            "ORDER BY l.rowid DESC LIMIT 1) "
            "ORDER BY e.sequence ASC",
            (AB_EXHAUSTED, project_key, AB_RETRY_GRANTED, project_key, project_key),
        )
    ]


def _stale_bindings(
    reader: Any, nodes: Iterable[WorkNode]
) -> dict[str, list[StaleBinding]]:
    """Correction e8be1591 packet 3: issue id -> the roadmap aliases
    bound to it (``work_node_bindings.execution_node = 'issue:<id>'``)
    that the graph parks on ``STALE_BINDING_REASON``, with the binding's
    current revision and the newest journaled automatic-renewal refusal.
    Two reads, and none when no node is parked on a stale binding."""

    from hermes_orchestrator.codex_merger import MERGER_GRAPH_BLOCKED_EVENT
    from hermes_orchestrator.graph_lifecycle import STALE_BINDING_REASON

    stale = sorted(
        {node.node_id for node in nodes if node.parked_reason == STALE_BINDING_REASON}
    )
    if not stale:
        return {}
    marks = ", ".join("?" for _ in stale)
    refusals: dict[str, str] = {}
    for row in _rows(
        reader,
        "SELECT json_extract(payload_json, '$.auto_renewal.node_id') AS node_id, "
        "json_extract(payload_json, '$.auto_renewal.refusal') AS refusal "
        "FROM events WHERE event_type = ? "
        f"AND json_extract(payload_json, '$.auto_renewal.node_id') IN ({marks}) "
        "ORDER BY sequence DESC",
        (MERGER_GRAPH_BLOCKED_EVENT, *stale),
    ):
        if row["refusal"] is not None:
            refusals.setdefault(str(row["node_id"]), str(row["refusal"]))
    result: dict[str, list[StaleBinding]] = {}
    for row in _rows(
        reader,
        "SELECT node_id, execution_node, revision, completion_json "
        f"FROM work_node_bindings WHERE node_id IN ({marks}) "
        "AND execution_node LIKE 'issue:%' ORDER BY node_id",
        stale,
    ):
        issue = str(row["execution_node"]).removeprefix("issue:")
        node_id = str(row["node_id"])
        result.setdefault(issue, []).append(
            StaleBinding(
                node_id=node_id,
                issue_id=issue,
                revision=int(row["revision"]),
                completion_json=str(row["completion_json"]),
                refusal=refusals.get(node_id),
            )
        )
    return result


def _pending_decision(row: Any) -> PendingDecision:
    decision_id = str(row["decision_id"])
    category = None if row["category"] is None else str(row["category"])
    if category == LOST_WORK_CATEGORY:
        answer_command = render_clear(
            LOST_WORK_CATEGORY,
            project=row["project_key"],
            issue=row["issue_id"],
            decision_id=decision_id,
        )
        operator_only = False
    else:
        answer_command = render_clear(
            "operator_decision_pending", decision_id=decision_id
        )
        operator_only = True
    return PendingDecision(
        decision_id=decision_id,
        issue_id=str(row["issue_id"]),
        category=category,
        question=None if row["question"] is None else str(row["question"]),
        answer_command=answer_command or "",
        operator_only=operator_only,
        urgency=2 if row["urgency"] is None else int(row["urgency"]),
        recorded_at=str(row["recorded_at"] or ""),
    )


def _switch_code(reader: Any, switch_id: str) -> str:
    """:data:`SWITCH_ADOPTION_UNCERTAIN` when the open switch's newest
    journaled event is ``account_switch.adoption_uncertain``, else
    :data:`SWITCH_OPEN`. One indexed read per OPEN switch (bounded by
    seats, not issues)."""

    row = reader.execute(
        "SELECT event_type FROM events WHERE aggregate_type = 'account_switch' "
        "AND aggregate_id = ? ORDER BY sequence DESC LIMIT 1",
        (switch_id,),
    ).fetchone()
    if row is not None and row["event_type"] == "account_switch.adoption_uncertain":
        return SWITCH_ADOPTION_UNCERTAIN
    return SWITCH_OPEN


def _branch_corrections(
    corrections: Iterable[Correction], lease: Lease | None
) -> tuple[Correction, ...]:
    if lease is None:
        return tuple(corrections)
    return tuple(c for c in corrections if c.branch == lease.branch)


def _with(facts: IssueFacts, **changes: Any) -> IssueFacts:
    values = {name: getattr(facts, name) for name in facts.__dataclass_fields__}
    values.update(changes)
    return IssueFacts(**values)


def _residuals(
    reader: Any,
    facts: IssueFacts,
    project_key: str,
    now: datetime,
) -> Residuals | None:
    """Undispositioned residuals, observed only where they gate progress:
    a merged review whose issue has not reached a terminal admission.

    Reviewer correction (one shared Done/residual decision): the actual
    classification -- latest applied disposition, coverage binding,
    resolution -- is :func:`completion_barrier.evaluate_barrier_in`, the
    SAME pure function :meth:`CompletionBarrier.check_in` calls. ``explain``
    never runs a second classifier that could disagree with it.
    """

    review = facts.latest_review
    if (
        facts.admission is None
        or review is None
        or review.state not in _MERGED_REVIEW_STATES
        or facts.admission.state in ("done", *_MERGED_ADMISSION_STATES)
    ):
        return None
    inventory = observe_residuals(
        reader, project_key=project_key, issue_id=facts.issue_id, now=lambda: now
    )
    evaluation = evaluate_barrier_in(
        reader,
        project_key=project_key,
        issue_id=facts.issue_id,
        inventory=inventory,
    )
    verdict = evaluation.verdict
    unresolved = verdict.result == "scope_required"
    return Residuals(
        blocking=tuple(
            f"{residual.kind}:{residual.identity[:12]}"
            for residual in inventory.blocking
        )
        if unresolved
        else (),
        disposition=None
        if verdict.disposition is None
        else verdict.disposition.disposition,
        reason=verdict.reason,
    )


# -- public reads ------------------------------------------------------------


def issue_project(reader: Any, issue_id: str) -> str | None:
    """Which project an issue belongs to, from its admission row or,
    failing that, any claim, lease or review naming it."""

    for table in ("admitted_issues", "work_claims", "worktree_leases", "reviews"):
        row = reader.execute(
            f"SELECT project_key FROM {table} WHERE issue_id = ? LIMIT 1",
            (issue_id,),
        ).fetchone()
        if row is not None:
            return str(row["project_key"])
    return None


def explain_issue(
    reader: Any,
    issue_id: str,
    *,
    now: datetime,
    slot_limit: int,
    policy: PolicyConfig | None = None,
    launchd_status: LaunchdStatus | None = None,
    target_ack_timeout_minutes: int = DEFAULT_TARGET_ACK_TIMEOUT_MINUTES,
    integration_branch: str | None = None,
    git: GitPort | None = None,
) -> IssueExplanation:
    project_key = issue_project(reader, issue_id)
    if project_key is None:
        facts = IssueFacts(issue_id=issue_id, project_key=None)
    else:
        loaded, _seats, _fences, _blocks = load_project_facts(
            reader,
            project_key,
            now=now,
            slot_limit=slot_limit,
            issue_id=issue_id,
            policy=policy,
            launchd_status=launchd_status,
            target_ack_timeout_minutes=target_ack_timeout_minutes,
            integration_branch=integration_branch,
            git=git,
        )
        facts = loaded[issue_id]
    return IssueExplanation(
        facts=facts, next=derive_next(facts), ci_state=candidate_ci_state(facts)
    )


def project_keys(reader: Any) -> tuple[str, ...]:
    return tuple(
        str(row["project_key"])
        for row in reader.execute(
            "SELECT DISTINCT project_key FROM admitted_issues ORDER BY project_key"
        ).fetchall()
    )


def completion_stamp(
    review_state: str | None,
    review_updated_at: str | None,
    admission_updated_at: str | None,
) -> str:
    """When a finished issue completed: its latest review's merge or
    settlement time when that review merged (or was externally
    integrated), else its admission row's last transition -- the done
    transition. ``""`` when neither is known. The board's merged window
    and the console's History timeline (INFRA-565) share this one rule."""

    if review_state in _MERGED_REVIEW_STATES and review_updated_at:
        return review_updated_at
    return admission_updated_at or ""


def completion_times(reader: Any, project_key: str) -> dict[str, str]:
    """Work-graph node id -> completion time for ``project_key``'s
    finished work (INFRA-565): every admitted issue by
    :func:`completion_stamp` (the caller keeps only nodes the graph
    reports ``done``), every accepted subagent packet by its settlement
    (``subagent_packets.updated_at``), and every ``done`` roadmap node by
    its own last transition (``work_nodes.updated_at``)."""

    times: dict[str, str] = {}
    for row in _rows(
        reader,
        "SELECT a.issue_id, a.updated_at, r.state AS review_state, "
        "r.updated_at AS review_updated_at FROM admitted_issues a "
        "LEFT JOIN reviews r ON r.rowid = ("
        "SELECT r2.rowid FROM reviews r2 WHERE r2.project_key = a.project_key "
        "AND r2.issue_id = a.issue_id ORDER BY r2.created_at DESC, r2.rowid DESC "
        "LIMIT 1) WHERE a.project_key = ?",
        (project_key,),
    ):
        stamp = completion_stamp(
            row["review_state"], row["review_updated_at"], row["updated_at"]
        )
        if stamp:
            times[issue_node_id(str(row["issue_id"]))] = stamp
    for row in _rows(
        reader,
        "SELECT packet_id, updated_at FROM subagent_packets "
        "WHERE project_key = ? AND state = 'accepted'",
        (project_key,),
    ):
        times[packet_node_id(str(row["packet_id"]))] = str(row["updated_at"])
    for row in _rows(
        reader,
        "SELECT node_id, updated_at FROM work_nodes "
        "WHERE project_key = ? AND state = 'done'",
        (project_key,),
    ):
        times[str(row["node_id"])] = str(row["updated_at"])
    return times


def build_board(
    reader: Any,
    project_key: str,
    *,
    now: datetime,
    slot_limit: int,
    merged_window: timedelta = timedelta(hours=24),
    policy: PolicyConfig | None = None,
    launchd_status: LaunchdStatus | None = None,
    target_ack_timeout_minutes: int = DEFAULT_TARGET_ACK_TIMEOUT_MINUTES,
    integration_branch: str | None = None,
    git: GitPort | None = None,
) -> ProjectBoard:
    snapshot = graph_snapshot(reader, project_key, now=now, slot_limit=slot_limit)
    loaded, seats, fences, blocks = load_project_facts(
        reader,
        project_key,
        now=now,
        slot_limit=slot_limit,
        policy=policy,
        launchd_status=launchd_status,
        target_ack_timeout_minutes=target_ack_timeout_minutes,
        integration_branch=integration_branch,
        git=git,
        snapshot=snapshot,
    )
    cutoff = now - merged_window
    sections: dict[str, list[BoardEntry]] = {stage: [] for stage in STAGES}
    # Correction e8be1591 packet 4(1)/(3): only a live blocker is listed
    # -- a decision naming a terminal (or unadmitted) issue blocks
    # nothing, exactly as ``derive_next`` already skips it -- ordered as
    # the inbox orders them: most urgent first, then oldest.
    board_decisions = tuple(
        sorted(
            (
                decision
                for facts in loaded.values()
                if facts.admission is not None
                and facts.admission.state not in TERMINAL_ISSUE_STATES
                for decision in facts.decisions
            ),
            key=lambda decision: (
                decision.urgency,
                decision.recorded_at,
                decision.decision_id,
            ),
        )
    )
    for facts in loaded.values():
        action = derive_next(facts)
        stage = action.stage
        if stage == "done":
            review = facts.latest_review
            stamp = completion_stamp(
                None if review is None else review.state,
                None if review is None else review.updated_at,
                facts.admission.updated_at if facts.admission else None,
            )
            if not _after(stamp, cutoff):
                continue
            stage = "merged"
        if stage not in sections:
            continue
        sections[stage].append(
            BoardEntry(
                issue_id=facts.issue_id,
                priority=None if facts.admission is None else facts.admission.priority,
                next=action,
                ci_state=candidate_ci_state(facts),
            )
        )
    return ProjectBoard(
        project_key=project_key,
        sections={
            stage: tuple(
                sorted(
                    entries,
                    key=lambda entry: (
                        entry.priority if entry.priority is not None else 99,
                        entry.issue_id,
                    ),
                )
            )
            for stage, entries in sections.items()
        },
        seats=seats,
        fences=fences,
        decisions=board_decisions,
        workers_below_target=worker_shortfall(*snapshot),
        dispatch_blocks=blocks,
    )


def _after(stamp: str, cutoff: datetime) -> bool:
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return False
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=cutoff.tzinfo)
    return moment >= cutoff


# -- text renderers ----------------------------------------------------------


def render_issue(explanation: IssueExplanation) -> str:
    facts = explanation.facts
    lines = [f"{facts.issue_id}  project={facts.project_key or '-'}"]
    # INFRA-595: project-wide/system-wide dispatch blocks print BEFORE
    # any per-issue state -- exactly what was missing when admission was
    # closed, host pressure was red, or the daemon stopped ticking with
    # nothing on this surface saying so.
    for block in facts.dispatch_blocks:
        lines.append(f"BLOCK {block.name}: {block.detail} -> {block.clear}")
    admission = facts.admission
    lines.append(
        "admission: none"
        if admission is None
        else f"admission: {admission.state} P{admission.priority} "
        f"(since {admission.updated_at})"
    )
    graph = facts.graph
    if graph is not None:
        prereq = ", ".join(graph.prerequisites) or "none"
        lines.append(
            f"graph: {graph.node_id} {graph.state} deps={prereq} "
            f"ready={_yn(graph.dependency_ready)} "
            f"eligible={_yn(graph.dispatch_eligible)}"
            + (
                f" parked={_short(graph.parked_reason, 60)}"
                if graph.parked_reason
                else ""
            )
        )
    for claim in facts.claims:
        seat = claim.seat
        lines.append(
            f"claim: {claim.claim_id} {claim.role} cell={claim.cell_id}"
            + (
                f" seat={seat.role}/{_shown_account(seat) or '-'} "
                f"session={seat.session_id or '-'} "
                f"binding={_seat_account_text(seat)}"
                if seat is not None
                else " seat=none"
            )
        )
    if facts.lease is not None:
        lease = facts.lease
        lines.append(f"worktree: {lease.state} {lease.branch} {lease.path}")
    target = facts.unacknowledged_target
    if target is not None:
        lines.append(
            f"unacknowledged target: {target.assignment_id} cell={target.cell_id} "
            f"session={target.session_id} published={target.published_at} "
            f"age={target.age_seconds // 60}m timeout={target.timeout_minutes}m "
            + ("expired" if target.expired else f"expires={target.expires_at}")
        )
    expired = facts.expired_target
    if expired is not None:
        lines.append(
            f"expired target: {expired.assignment_id} at {expired.expired_at}; "
            f"lease {expired.lease_id} {expired.lease_state} awaiting reclaim, "
            "last cleanup reason: "
            + (expired.cleanup_last_reason or "none recorded yet")
        )
    for wake in facts.wakes[:3]:
        lines.append(
            f"wake: {wake.status} {wake.state} {wake.candidate_sha[:12]} "
            f"event={wake.event_id}"
        )
    if facts.packets:
        lines.append(
            "packets: "
            + ", ".join(
                f"{p.kind}:{p.packet_id[:12]}={p.state}" for p in facts.packets[:4]
            )
        )
    if facts.candidate_shas:
        lines.append(
            "candidates: " + ", ".join(sha[:12] for sha in facts.candidate_shas[:4])
        )
    for pr in facts.pull_requests[:2]:
        lines.append(
            f"pr: #{pr.pr_number if pr.pr_number is not None else '?'} {pr.state} "
            f"head={pr.head_sha[:12]}"
        )
    for review in facts.reviews[:3]:
        lines.append(
            f"review: {review.review_id} {review.state} "
            f"sha={review.reviewed_sha[:12]} pr=#{review.pr_number}"
            + (f" merge={review.merge_sha[:12]}" if review.merge_sha else "")
        )
    for correction in facts.corrections[:3]:
        lines.append(
            f"correction: {correction.correction_id} {correction.state} "
            f"reviewed={correction.reviewed_sha[:12]} branch={correction.branch}"
        )
    for settlement in facts.settlements[:2]:
        lines.append(
            f"settlement: {settlement.settlement_id} {settlement.state}"
            + (f" ({_short(settlement.reason, 60)})" if settlement.reason else "")
        )
    for entry in facts.ci[:2]:
        lines.append(
            f"ci: {entry.merge_sha[:12]} {entry.state}"
            + (f" ({_short(entry.reason, 60)})" if entry.reason else "")
        )
    for fence in facts.fences:
        lines.append(f"fence: {fence.kind} {fence.identity[:12]} {fence.detail}")
    for binding in facts.stale_bindings:
        lines.append(f"{binding.text}")
    if facts.residuals is not None:
        residuals = facts.residuals
        lines.append(
            "residuals: "
            + (", ".join(residuals.blocking[:5]) or "none blocking")
            + f" disposition={residuals.disposition or 'none'} ({residuals.reason})"
        )
    if facts.projection_drift:
        lines.append("projection: drift (settled merge, admission not converged)")
    if explanation.ci_state is not None:
        ci_state = explanation.ci_state
        lines.append(f"ci state: {ci_state.state} -- {ci_state.detail}")
    action = explanation.next
    lines.append(f"stage: {action.stage} -- {action.reason}")
    lines.append(f"Next: {action.line}")
    return "\n".join(lines)


_SECTION_TITLES = {
    "queued_ready": "Queued (ready)",
    "queued_not_ready": "Queued (not ready)",
    "claimed": "Claimed",
    "in_review": "In review",
    "merged": "Merged (24h)",
    "blocked": "Blocked",
}


def render_board(board: ProjectBoard) -> str:
    lines = [f"== {board.project_key} =="]
    # INFRA-595: the same project-wide/system-wide blocks ``explain``
    # prints, ahead of decisions/fences/per-issue sections -- the exact
    # tuple every listed issue's ``dispatch_blocks`` also carries, so the
    # two surfaces can never disagree.
    for block in board.dispatch_blocks:
        lines.append(f"BLOCK {block.name}: {block.detail} -> {block.clear}")
    for decision in board.decisions:
        lines.append(
            f"DECISION {decision.issue_id} {decision.decision_id[:12]} "
            f"{decision.category or '-'} {_short(decision.question or '', 100)} "
            f"-> {decision.operator_text}"
        )
    for fence in board.fences:
        lines.append(
            f"FENCE {fence.kind} {fence.identity[:12]} {fence.detail}"
            + (f" -> {fence.clear}" if fence.clear else "")
        )
    shortfall = board.workers_below_target
    if shortfall is not None:
        lines.append(f"WORKERS BELOW TARGET {shortfall.detail} -> {shortfall.clear}")
    for stage in STAGES:
        entries = board.sections.get(stage, ())
        lines.append(f"{_SECTION_TITLES[stage]} ({len(entries)})")
        for entry in entries:
            priority = f"P{entry.priority}" if entry.priority is not None else "P?"
            line = f"  {entry.issue_id} {priority} {entry.next.reason}"
            if entry.ci_state is not None:
                line += f" [ci: {entry.ci_state.state}]"
            if stage == "blocked":
                line += f" -> {entry.next.line}"
            lines.append(line)
    if board.seats:
        lines.append(
            "Seats: "
            + "; ".join(
                f"{seat.role}/{_shown_account(seat) or '-'} "
                f"{'busy' if seat.busy else 'idle'}"
                + _grant_note(seat)
                + (f" ({seat.claims} claim(s))" if seat.claims else "")
                + "".join(
                    f" [decision {decision.decision_id[:12]} "
                    f"{decision.category} -> {decision.operator_text}]"
                    for decision in seat.decisions
                )
                for seat in board.seats
            )
        )
        lines.append(
            "Bindings: "
            + "; ".join(
                f"{seat.role} {_seat_account_text(seat)}" for seat in board.seats
            )
        )
    return "\n".join(lines)


def _yn(value: bool) -> str:
    return "yes" if value else "no"


# -- stuck (INFRA-544) ---------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StuckItem:
    """One stuck state and what clears it.

    ``subject`` is ``"issue"`` for a blocked board entry, or ``"fence"``
    for a project-wide fence (an open account switch on a cell no blocked
    issue already names, a project pause). ``clear`` is the exact command
    (``derive_next``'s own, else the registry's rendered with the ids);
    when no supported command exists it is ``None`` and ``clear_pending``
    says why (``refusals.PENDING_CLEAR``).
    """

    project_key: str
    subject: str
    issue_id: str | None
    identity: str
    code: str
    reason: str
    meaning: str
    clear: str | None
    clear_pending: str | None
    #: INFRA-544 correction 85b5532d packet 2: set for an operator
    #: decision (a paused project, a parked admission). ``clear`` is then
    #: ``None`` -- no agent runs it -- and ``operator_clear`` is the
    #: command an operator's own instruction would run.
    operator_only: bool = False
    operator_clear: str | None = None


def _stuck_item(
    project_key: str,
    subject: str,
    issue_id: str | None,
    identity: str,
    code: str,
    reason: str,
    command: str | None,
    **context: object,
) -> StuckItem:
    registered = REFUSALS.get(code)
    operator_only = registered is not None and registered.operator_only
    if operator_only:
        clear = None
    else:
        clear = command if command is not None else render_clear(code, **context)
    return StuckItem(
        project_key=project_key,
        subject=subject,
        issue_id=issue_id,
        identity=identity,
        code=code,
        reason=reason,
        meaning=registered.meaning if registered is not None else reason,
        clear=clear,
        clear_pending=(
            None
            if clear is not None or operator_only
            else PENDING_CLEAR.get(code)
        ),
        operator_only=operator_only,
        operator_clear=render_clear(code, **context) if operator_only else None,
    )


def stuck_items(board: ProjectBoard) -> tuple[StuckItem, ...]:
    """Every blocked issue on ``board`` plus every project fence no
    blocked issue already names, each with its code and clear.

    Pure over a :func:`build_board` result, so ``stuck`` reads exactly
    what ``board`` reads and derives through the same
    :func:`derive_next`.
    """

    items: list[StuckItem] = []
    named: list[str] = []
    for entry in board.sections.get("blocked", ()):
        action = entry.next
        code = action.code or "unknown_admission_state"
        items.append(
            _stuck_item(
                board.project_key,
                "issue",
                entry.issue_id,
                entry.issue_id,
                code,
                action.reason,
                action.command,
                issue=entry.issue_id,
                project=board.project_key,
                review=action.review_id,
                decision_id=action.decision_id,
                **(
                    {}
                    if action.binding is None
                    else {
                        key: value
                        for key, value in action.binding.clear_context().items()
                        if key != "issue"
                    }
                ),
            )
        )
        if action.command is not None:
            named.append(action.command)
    for fence in board.fences:
        if any(fence.identity in command for command in named):
            continue
        if fence.kind == "project_pause" and any(
            item.code == "project_paused" for item in items
        ):
            continue
        items.append(
            _stuck_item(
                board.project_key,
                "fence",
                None,
                fence.identity,
                fence.code or fence.kind,
                f"{fence.kind} {fence.detail}",
                fence.clear,
                switch_id=fence.identity,
                merge_sha=fence.identity,
                project=board.project_key,
            )
        )
    return tuple(items)


def render_stuck(items: Sequence[StuckItem]) -> str:
    if not items:
        return "nothing stuck"
    lines: list[str] = []
    for item in items:
        subject = item.issue_id or f"{item.subject} {item.identity[:12]}"
        lines.append(f"{item.project_key} {subject} [{item.code}] {item.reason}")
        if item.operator_only:
            decider = REFUSALS[item.code].decider
            lines.append(
                f"  clear: {decider} decision only; on {decider} instruction: "
                f"{item.operator_clear}"
            )
        elif item.clear is not None:
            lines.append(f"  clear: {item.clear}")
        else:
            lines.append(
                f"  clear: none supported ({item.clear_pending or 'unregistered'})"
            )
    return "\n".join(lines)


__all__ = [
    "NO_COMMAND",
    "STAGES",
    "BoardEntry",
    "IssueExplanation",
    "IssueFacts",
    "NextAction",
    "PendingDecision",
    "ProjectBoard",
    "StuckItem",
    "build_board",
    "completion_stamp",
    "completion_times",
    "derive_next",
    "explain_issue",
    "issue_project",
    "load_project_facts",
    "project_keys",
    "render_board",
    "render_issue",
    "render_stuck",
    "stuck_items",
]
