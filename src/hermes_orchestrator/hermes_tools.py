"""Strict, identity-free command boundary exposed to Harness."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, Protocol

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    model_validator,
)

from hermes_orchestrator.domain import AdmissionRequest
from hermes_orchestrator.qa import QaOrigin, QaRouter
from hermes_orchestrator.queue import AdmissionDenied, IdempotencyConflict, QueueService
from hermes_orchestrator.refusals import code_of, refusal_payload


class LinearReadPort(Protocol):
    """Read-only access to one Linear issue's current workflow status.

    INFRA-227: kept minimal and local rather than importing
    ``reconcile.LinearReadPort`` -- this boundary needs only ``.status``
    off whatever ``get_issue`` returns, never the reconciler's own
    machinery.
    """

    def get_issue(self, issue_id: str) -> Any: ...

NonEmptyText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1),
]


class _Command(BaseModel):
    model_config = ConfigDict(extra="forbid")


#: INFRA-410: a bounded, printable requester token -- a role or an
#: operator handle, never a free-text sentence and never an identity
#: this boundary would have to resolve.
RequesterRef = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z0-9._:@-]+$",
    ),
]


class QueueIssueCommand(_Command):
    intent: Literal["queue_issue"]
    issue_id: NonEmptyText
    project_key: NonEmptyText
    priority: int = Field(ge=1, le=4)
    operator_instruction_id: NonEmptyText
    qa_origin: Literal["ordinary", "ryan_assigned", "operator_designated"] | None = (
        None
    )
    # INFRA-399: who asked for this, recorded as one optional field on
    # the EXISTING journal event payload -- the same ``RequesterRef``
    # shape INFRA-410 gave ``pause``. Absent when omitted, so a payload
    # written by a caller that does not pass it is byte-identical to
    # today's. Never an authority check: nothing reads it back to
    # permit or refuse, and a missing requester refuses nothing.
    requested_by: RequesterRef | None = None


class StatusCommand(_Command):
    intent: Literal["status"]


class PauseCommand(_Command):
    intent: Literal["pause"]
    project_key: NonEmptyText
    reason: NonEmptyText
    # INFRA-410: who asked for the wind-down, recorded in the EXISTING
    # ``project_pauses.actor`` column (migration 0064) and printed by
    # ``ProjectPause.describe`` on every read surface. Optional: omitted,
    # each handler keeps the requester it has always recorded ("operator"
    # for the CLI intent, "remote-operator" for the console), so a pause
    # can finally distinguish an operator wind-down from a
    # Coordinator-initiated one without a schema change.
    requested_by: RequesterRef | None = None


class ResumeCommand(_Command):
    intent: Literal["resume"]
    project_key: NonEmptyText
    # INFRA-410: the same optional requester as ``PauseCommand``,
    # recorded as the ``project.resumed`` event's actor, so the pair can
    # say who lifted a hold someone else raised. Omitted, each handler
    # keeps the requester it has always recorded.
    requested_by: RequesterRef | None = None


class RetryCommand(_Command):
    intent: Literal["retry"]
    issue_id: NonEmptyText


class ReprioritizeCommand(_Command):
    intent: Literal["reprioritize"]
    issue_id: NonEmptyText
    priority: int = Field(ge=1, le=4)
    # INFRA-399: who asked for this, recorded as one optional field on
    # the EXISTING journal event payload -- the same ``RequesterRef``
    # shape INFRA-410 gave ``pause``. Absent when omitted, so a payload
    # written by a caller that does not pass it is byte-identical to
    # today's. Never an authority check: nothing reads it back to
    # permit or refuse, and a missing requester refuses nothing.
    requested_by: RequesterRef | None = None


class ApproveStallCommand(_Command):
    intent: Literal["approve_stall"]
    project_key: NonEmptyText


class RequestCheckpointCommand(_Command):
    intent: Literal["request_checkpoint"]
    project_key: NonEmptyText


class RequestCleanupCommand(_Command):
    intent: Literal["request_cleanup"]
    project_key: NonEmptyText


class QaRejectCommand(_Command):
    intent: Literal["qa_reject"]
    issue_id: NonEmptyText
    reason: NonEmptyText
    evidence: NonEmptyText


class ReportStallCommand(_Command):
    intent: Literal["report_stall"]
    project_key: NonEmptyText
    no_material_change_seconds: int = Field(default=0, ge=0)
    process_alive: bool = True
    output_activity: bool = True
    resource_activity: bool = True
    repeated_failure: NonEmptyText | None = None
    blocked_request: NonEmptyText | None = None
    provider_error: NonEmptyText | None = None
    external_failure: NonEmptyText | None = None
    agent_report: NonEmptyText | None = None
    resource_pressure: bool = False


class ApprovePlaybookCommand(_Command):
    intent: Literal["approve_playbook"]
    consultation_id: NonEmptyText
    actions: list[NonEmptyText] = Field(min_length=1)
    verification: NonEmptyText
    timeout_seconds: int = Field(gt=0)
    rollback: NonEmptyText
    approved: bool = True


class PendingConsultationsCommand(_Command):
    intent: Literal["pending_consultations"]
    project_key: NonEmptyText | None = None


class RecordRemedyResultCommand(_Command):
    intent: Literal["record_remedy_result"]
    project_key: NonEmptyText
    predicate_key: NonEmptyText
    reason: NonEmptyText
    mode: Literal["automatic", "consulted"]
    success: bool
    playbook_hash: NonEmptyText | None = None
    detail: str = ""


class PendingCorrectionsCommand(_Command):
    intent: Literal["pending_corrections"]
    project_key: NonEmptyText | None = None


class FetchCorrectionCommand(_Command):
    """The one supported intake of a correction's complete record."""

    intent: Literal["fetch_correction"]
    correction_id: NonEmptyText


class AckCorrectionCommand(_Command):
    """Confirmation as an assertion of what was actually read.

    ``observed_count`` and ``payload_sha256`` are required and strict: a
    missing or blank field cannot parse into this command, so a
    confirmation informed by a truncated glance at the payload never
    reaches the outbox at all.
    """

    intent: Literal["ack_correction"]
    correction_id: NonEmptyText
    observed_count: int = Field(ge=0)
    payload_sha256: NonEmptyText


class PendingWakesCommand(_Command):
    intent: Literal["pending_wakes"]
    project_key: NonEmptyText | None = None


ConsumerRef = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=128),
]


class AckWakeCommand(_Command):
    intent: Literal["ack_wake"]
    wake_id: NonEmptyText
    # INFRA-181: identifies which live consumer surface durably resumed
    # and is acknowledging the wake -- operator visibility only, never
    # part of turn identity.
    consumer: ConsumerRef | None = None


class CreatePacketCommand(_Command):
    intent: Literal["create_packet"]
    issue_id: NonEmptyText
    model_tier: NonEmptyText
    effort: NonEmptyText
    allowed_files: list[NonEmptyText] = Field(min_length=1)
    worktree: NonEmptyText
    depends_on: list[NonEmptyText] = Field(default_factory=list)
    red_test: NonEmptyText
    verification: list[NonEmptyText] = Field(min_length=1)
    invariants: NonEmptyText
    resource_note: NonEmptyText


class AcceptPacketCommand(_Command):
    intent: Literal["accept_packet"]
    packet_id: NonEmptyText
    evidence: dict[str, str]


class RejectPacketCommand(_Command):
    intent: Literal["reject_packet"]
    packet_id: NonEmptyText
    reason: NonEmptyText


class RetirePacketCommand(_Command):
    """Retire a ``planned`` packet that will never be launched (INFRA-349).

    Distinct from :class:`RejectPacketCommand`: ``reject_packet`` still
    only reaches ``returned``/``reserved`` packets --
    ``SubagentPackets.reject`` is unchanged -- while this intent is the
    only truthful way to close out a packet whose invocation never
    reserved it at all.
    """

    intent: Literal["retire_packet"]
    packet_id: NonEmptyText
    reason: NonEmptyText


class AdoptPacketCommand(_Command):
    """Bind a ``planned`` packet to an invocation that is ALREADY
    running (INFRA-349) -- see ``SubagentPackets.adopt``.
    """

    intent: Literal["adopt_packet"]
    packet_id: NonEmptyText
    tool_use_id: NonEmptyText
    reason: NonEmptyText


class RecordDirectExceptionCommand(_Command):
    intent: Literal["record_direct_exception"]
    issue_id: NonEmptyText
    reason: NonEmptyText
    expected_files: list[NonEmptyText] = Field(min_length=1)
    expected_lines: int = Field(gt=0)
    verification: NonEmptyText
    worktree: str | None = None


class RequireAcceptanceCommand(_Command):
    intent: Literal["require_acceptance"]
    issue_id: NonEmptyText
    instruction_id: NonEmptyText
    predicates: list[NonEmptyText] = Field(min_length=1)


class SatisfyAcceptanceCommand(_Command):
    intent: Literal["satisfy_acceptance"]
    issue_id: NonEmptyText
    evidence: dict[NonEmptyText, NonEmptyText] = Field(min_length=1)


class ContinueWorkCommand(_Command):
    """Continue a bound seat's already-assigned issue, never assign one.

    ``request_id`` scopes idempotency to THIS request: retrying the same
    ``request_id`` for the same issue deduplicates through the wake
    store's existing turn-identity index, while a later, distinct
    ``request_id`` for the same issue is a new, legitimate continuation
    and may commit another wake.
    """

    intent: Literal["continue_work"]
    issue_id: NonEmptyText
    request_id: NonEmptyText


class ApplyOperatorDecisionCommand(_Command):
    """The only event shape that may resolve a pending decision.

    Every field is schema-enforced nonempty: a blank message, hook
    firing, or replayed transcript cannot parse into this command and
    therefore cannot mutate decision state. INFRA-224: an optional
    ``answer`` routes resolution through the global inbox (recording
    the operator's answer and waking the bound lane exactly once);
    when ``answer`` is absent this keeps the original
    ``OperatorDecisions.apply`` path unchanged.
    """

    intent: Literal["apply_operator_decision"]
    decision_id: NonEmptyText
    status: Literal["approved", "rejected"]
    source_message: NonEmptyText
    answer: NonEmptyText | None = None
    next_action: NonEmptyText | None = None


class DecisionOptionPayload(BaseModel):
    """One choice offered to the operator, with its tradeoffs."""

    model_config = ConfigDict(extra="forbid")

    label: NonEmptyText
    tradeoffs: NonEmptyText


class RaiseOperatorDecisionCommand(_Command):
    """Raise one authority-worthy request into the global operator inbox.

    INFRA-224: ``cell_id``, ``session_id``, and ``project_key`` are
    never caller-supplied -- they are resolved server-side from the
    issue's own active cell, so a request can never be bound to a
    foreign or stale lane.
    """

    intent: Literal["raise_operator_decision"]
    issue_id: NonEmptyText
    requesting_role: NonEmptyText
    question: NonEmptyText
    authority_reason: NonEmptyText
    facts: list[NonEmptyText] = Field(default_factory=list)
    options: list[DecisionOptionPayload] = Field(min_length=1)
    recommendation: NonEmptyText
    delay_impact: NonEmptyText
    paused_scope: NonEmptyText
    urgency: int = Field(default=2, ge=0, le=3)
    category: NonEmptyText = "authority"
    request_key: str | None = None


class PendingOperatorDecisionsCommand(_Command):
    intent: Literal["pending_operator_decisions"]
    project_key: NonEmptyText | None = None


class NextOperatorDecisionCommand(_Command):
    intent: Literal["next_operator_decision"]
    project_key: NonEmptyText | None = None


class FetchInstructionCommand(_Command):
    """The one supported intake of a durable operator instruction's text.

    INFRA-250: answered only for the exact target session an
    instruction was received for -- see
    ``OrchestratorInstructions.fetch``.
    """

    intent: Literal["fetch_instruction"]
    operation_id: NonEmptyText


class InstructionDispositionCommand(_Command):
    """The Orchestrator's own terminal outcome for one delivered instruction.

    Bound to the exact target session server-side (never
    caller-named): see ``OrchestratorInstructions.record_disposition``,
    which refuses and changes nothing for any other session.
    """

    intent: Literal["instruction_disposition"]
    operation_id: NonEmptyText
    disposition: Literal["accepted", "completed", "refused", "failed"]
    note: NonEmptyText | None = None


class PendingInstructionsCommand(_Command):
    intent: Literal["pending_instructions"]


class ReconcileInputCommand(_Command):
    """The lead's verified disposition of one unreconciled native prompt.

    INFRA-327 (Sol correction 86cf9b6c C05): while a ``lead_input.
    received`` control operation for this seat's session is
    ``published``, every automatic continuation of that seat is held
    (``intent_revision.unreconciled_inputs``). This is the only way to
    lift that fence -- the CLI handler re-verifies the durable evidence
    for ``disposition`` before acknowledging, so a lead can never talk
    its way past a human correction it has not actually acted on.
    """

    intent: Literal["reconcile_input"]
    operation_id: NonEmptyText
    session_id: NonEmptyText
    disposition: Literal["superseded", "paused", "cancelled", "no_change", "stale"]
    reference: NonEmptyText | None = None
    note: NonEmptyText | None = None


class RelinquishWorktreeWriterCommand(_Command):
    """The Fable lead's durable answer to a
    ``worktree.writer_quiesce_requested`` control operation (INFRA-375
    correction f7b36ebc): give up write authority over one worktree
    lease at the exact generation the lead currently holds it under.

    Every field is an exact identity check, never a hint:
    ``lease_id``/``writer_generation``/``session_id`` must all match
    the lease's OWN current row (``WorktreeLeases.relinquish_writer_in``)
    or this refuses typed with zero writes. A replay of the identical
    triple after it already committed is a no-op that returns the same
    result -- see that method's own idempotence.
    """

    intent: Literal["relinquish_worktree_writer"]
    lease_id: NonEmptyText
    writer_generation: int = Field(ge=1)
    session_id: NonEmptyText


class SystemStatusCommand(_Command):
    """INFRA-330: read-only durable system operating state.

    Deliberately the ONLY system_winddown surface exposed through
    hermes-command -- wind-down and resume are an operator action (the
    ``system-wind-down``/``system-resume`` CLI subcommands), never a
    lead-issued command, so this intent is strictly a read: it reports
    the durable intent/phase/remaining-work inventory and never moves
    the durable state.
    """

    intent: Literal["system_status"]


class RequestCoordinatorRestartCommand(_Command):
    """INFRA-571: the claude-code Coordinator asks the daemon for a
    boundary restart of its own pane (it may not drive the workspace
    lifecycle from inside it). Durable and idempotent: one pending
    request at a time; ``cancel`` discards the pending one. The daemon
    restarts only once the progress log is rewritten after the
    request."""

    intent: Literal["request_coordinator_restart"]
    cancel: bool = False
    requested_by: RequesterRef | None = None


def profile_request_shape_ok(
    scope: str, workers: str, expected_revision: str, expected_generation: str = ""
) -> bool:
    """INFRA-515: the one check of a ``profile_apply`` request's shape
    (the console's prepare step and this command both use it):
    ``selected_workers`` takes ``workers`` and no ``expected_revision``;
    the broadcast scopes take ``expected_revision`` and no ``workers``.
    The selection's own grammar is checked once, by
    ``instance_profiles.parse_worker_tokens``.

    INFRA-516: ``orchestrator_replacement`` takes ``expected_generation``
    (the active orchestrator generation the requester saw, digits) and
    neither ``workers`` nor ``expected_revision``; every other scope
    leaves ``expected_generation`` empty."""

    generation = expected_generation.strip()
    if scope == "orchestrator_replacement":
        return (
            generation.isdigit()
            and not workers.strip()
            and not expected_revision.strip()
        )
    if generation:
        return False
    worker_scope = scope == "selected_workers"
    return worker_scope == bool(workers.strip()) and worker_scope != bool(
        expected_revision.strip()
    )


class ProfileApplyCommand(_Command):
    """INFRA-513: apply an instance development profile revision (the
    implementer model) to one scope, through ``InstanceProfiles.apply``.
    ``expected_revision`` is the scope's revision the requester saw
    (``base`` for none); ``idempotency_key`` makes a repeat converge."""

    intent: Literal["profile_apply"]
    profile: Literal["instance"]
    scope: Literal[
        "future_workers",
        "new_duo_pairs",
        "selected_workers",
        "orchestrator_replacement",
    ]
    #: The model applied (the orchestrator's for INFRA-516's scope).
    implementer_model: NonEmptyText
    #: Broadcast scopes only (INFRA-513); empty for ``selected_workers``.
    expected_revision: str = ""
    #: INFRA-515: ``selected_workers`` only -- the comma-separated
    #: ``project|role|seat|generation`` selection; empty otherwise.
    workers: str = ""
    #: INFRA-516: ``orchestrator_replacement`` only -- the active
    #: orchestrator generation the requester saw; empty otherwise.
    expected_generation: str = ""
    idempotency_key: NonEmptyText
    requested_by: RequesterRef | None = None

    @model_validator(mode="after")
    def _one_request_shape(self) -> ProfileApplyCommand:
        if not profile_request_shape_ok(
            self.scope, self.workers, self.expected_revision, self.expected_generation
        ):
            raise ValueError(
                "selected_workers takes workers and no expected_revision; "
                "orchestrator_replacement takes expected_generation only; "
                "the other scopes take expected_revision and no workers"
            )
        return self


class ProfileRetryCommand(_Command):
    """INFRA-513: re-evaluate the current rollout of a scope."""

    intent: Literal["profile_retry"]
    profile: Literal["instance"]
    rollout_id: int = Field(ge=1)
    requested_by: RequesterRef | None = None


class ProfileRevertCommand(_Command):
    """INFRA-513: return a scope to the current rollout's previous
    revision."""

    intent: Literal["profile_revert"]
    profile: Literal["instance"]
    rollout_id: int = Field(ge=1)
    requested_by: RequesterRef | None = None


HermesCommand = Annotated[
    QueueIssueCommand
    | StatusCommand
    | PauseCommand
    | ResumeCommand
    | RetryCommand
    | ReprioritizeCommand
    | ApproveStallCommand
    | RequestCheckpointCommand
    | RequestCleanupCommand
    | QaRejectCommand
    | PendingCorrectionsCommand
    | FetchCorrectionCommand
    | AckCorrectionCommand
    | ReportStallCommand
    | ApprovePlaybookCommand
    | PendingConsultationsCommand
    | RecordRemedyResultCommand
    | PendingWakesCommand
    | AckWakeCommand
    | ApplyOperatorDecisionCommand
    | RaiseOperatorDecisionCommand
    | PendingOperatorDecisionsCommand
    | NextOperatorDecisionCommand
    | CreatePacketCommand
    | AcceptPacketCommand
    | RejectPacketCommand
    | RetirePacketCommand
    | AdoptPacketCommand
    | RecordDirectExceptionCommand
    | RequireAcceptanceCommand
    | SatisfyAcceptanceCommand
    | ContinueWorkCommand
    | FetchInstructionCommand
    | InstructionDispositionCommand
    | PendingInstructionsCommand
    | ReconcileInputCommand
    | RelinquishWorktreeWriterCommand
    | SystemStatusCommand
    | RequestCoordinatorRestartCommand
    | ProfileApplyCommand
    | ProfileRetryCommand
    | ProfileRevertCommand,
    Field(discriminator="intent"),
]

_COMMAND_ADAPTER = TypeAdapter(HermesCommand)
# Intents execute() serves without a registered handler.
_INLINE_INTENTS = frozenset({"queue_issue", "status", "reprioritize"})
_ALLOWED_INTENTS = frozenset(
    {
        "queue_issue",
        "status",
        "pause",
        "resume",
        "retry",
        "reprioritize",
        "approve_stall",
        "request_checkpoint",
        "request_cleanup",
        "qa_reject",
        "pending_corrections",
        "fetch_correction",
        "ack_correction",
        "report_stall",
        "approve_playbook",
        "pending_consultations",
        "record_remedy_result",
        "pending_wakes",
        "ack_wake",
        "apply_operator_decision",
        "raise_operator_decision",
        "pending_operator_decisions",
        "next_operator_decision",
        "create_packet",
        "accept_packet",
        "reject_packet",
        "retire_packet",
        "adopt_packet",
        "record_direct_exception",
        "require_acceptance",
        "satisfy_acceptance",
        "continue_work",
        "fetch_instruction",
        "instruction_disposition",
        "pending_instructions",
        "reconcile_input",
        "relinquish_worktree_writer",
        "system_status",
        "request_coordinator_restart",
        "profile_apply",
        "profile_retry",
        "profile_revert",
    }
)


@dataclass(frozen=True, slots=True)
class HermesCommandResult:
    """Sanitized result safe to return through chat or a phone console."""

    correlation_id: str
    code: str
    state: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {
            "correlation_id": self.correlation_id,
            "code": self.code,
            "state": self.state,
        }


CommandHandler = Callable[[BaseModel], dict[str, Any]]


class HermesCommandService:
    """Admit only explicit work and route a fixed set of local intents."""

    def __init__(
        self,
        queue: QueueService,
        *,
        handlers: Mapping[str, CommandHandler] | None = None,
        correlation_ids: Callable[[], str] | None = None,
        qa: QaRouter | None = None,
        linear_reads: LinearReadPort | None = None,
    ) -> None:
        self._queue = queue
        self._qa = qa
        self._handlers = dict(handlers or {})
        self._correlation_ids = correlation_ids or (lambda: str(uuid.uuid4()))
        self._linear_reads = linear_reads

    def supports(self, intent: str) -> bool:
        """True when the intent reaches real code instead of failing.

        A remote surface must not prepare a confirmation for an intent
        this service would only answer with ``intent_unavailable``.
        """

        if intent not in _ALLOWED_INTENTS:
            return False
        return intent in _INLINE_INTENTS or intent in self._handlers

    def execute(self, raw: object) -> HermesCommandResult:
        """Validate and execute one strict JSON command."""

        correlation_id = self._correlation_ids()
        if not isinstance(raw, dict):
            return HermesCommandResult(correlation_id, "invalid_command", {})
        intent = raw.get("intent")
        if intent not in _ALLOWED_INTENTS:
            return HermesCommandResult(correlation_id, "intent_not_allowed", {})
        if intent == "queue_issue" and not raw.get("operator_instruction_id"):
            return HermesCommandResult(
                correlation_id,
                "operator_instruction_required",
                {},
            )
        try:
            command = _COMMAND_ADAPTER.validate_python(raw)
        except ValidationError:
            return HermesCommandResult(correlation_id, "invalid_command", {})

        if isinstance(command, QueueIssueCommand):
            return self._queue_issue(correlation_id, command)
        if isinstance(command, StatusCommand):
            issues = self._queue.list_ranked(datetime.now(UTC))
            return HermesCommandResult(
                correlation_id,
                "ok",
                {"queued_issue_count": len(issues)},
            )
        if isinstance(command, ReprioritizeCommand):
            try:
                issue = self._queue.reprioritize(
                    command.issue_id,
                    command.priority,
                    requested_by=command.requested_by,
                )
            except (AdmissionDenied, KeyError):
                return HermesCommandResult(correlation_id, "issue_not_found", {})
            return HermesCommandResult(
                correlation_id,
                "reprioritized",
                {"issue_id": issue.issue_id, "priority": issue.linear_priority},
            )

        handler = self._handlers.get(command.intent)
        if handler is None:
            return HermesCommandResult(correlation_id, "intent_unavailable", {})
        try:
            state = handler(command)
        except (ValueError, KeyError) as error:
            state: dict[str, Any] = {"reason": str(error)}
            # INFRA-544: a handler refusal carrying a registered code
            # gains ``refusal: {code, meaning, clear}``; ``reason`` stays.
            code = code_of(error)
            if code is not None:
                state["refusal"] = refusal_payload(
                    code, project=getattr(command, "project_key", None)
                )
            return HermesCommandResult(correlation_id, "rejected", state)
        return HermesCommandResult(correlation_id, "accepted", state)

    def _queue_issue(
        self,
        correlation_id: str,
        command: QueueIssueCommand,
    ) -> HermesCommandResult:
        if command.qa_origin is not None and self._qa is None:
            return HermesCommandResult(correlation_id, "qa_routing_unavailable", {})
        request = AdmissionRequest(
            issue_id=command.issue_id,
            project_key=command.project_key,
            linear_priority=command.priority,
            admitted_by="operator",
            instruction_id=command.operator_instruction_id,
            # INFRA-399: the optional "who asked" handle; None keeps the
            # ``issue.admitted`` payload byte-identical to today's.
            requested_by=command.requested_by,
        )
        reactivated = False
        try:
            issue = self._queue.admit(request)
        except IdempotencyConflict:
            return HermesCommandResult(correlation_id, "admission_denied", {})
        except AdmissionDenied as error:
            if not str(error).endswith("is already admitted"):
                return HermesCommandResult(correlation_id, "admission_denied", {})
            # INFRA-227: the only admission_denied shape that might be a
            # reopened issue, not a genuine duplicate admission -- try
            # reactivation, which itself fails closed on every other
            # local or Linear-side condition.
            if self._linear_reads is None:
                return HermesCommandResult(
                    correlation_id,
                    "admission_denied",
                    {"reason": "reactivation requires a Linear read"},
                )
            try:
                linear_issue = self._linear_reads.get_issue(command.issue_id)
            except Exception:
                return HermesCommandResult(
                    correlation_id,
                    "admission_denied",
                    {"reason": "linear read failed"},
                )
            try:
                issue = self._queue.reactivate(
                    request, linear_status=linear_issue.status
                )
            except (AdmissionDenied, IdempotencyConflict) as reactivate_error:
                return HermesCommandResult(
                    correlation_id,
                    "admission_denied",
                    {"reason": str(reactivate_error)},
                )
            reactivated = True
        if command.qa_origin is not None and self._qa is not None:
            self._qa.record_origin(issue.issue_id, QaOrigin(command.qa_origin))
        state = {
            "issue_id": issue.issue_id,
            "project_key": issue.project_key,
            "priority": issue.linear_priority,
            "state": issue.state.value,
        }
        if self._qa is not None:
            state["qa_origin"] = self._qa.origin_of(issue.issue_id).kind
        if reactivated:
            state["reactivated"] = True
        return HermesCommandResult(correlation_id, "queued", state)
