"""Deny-by-default remote authorization over a closed intent enum (INFRA-174).

The phone surface may only ever request intents that exist in
:class:`RemoteIntent`; any other string fails parsing, so intents that do not
exist yet are unrepresentable. Authorization then grants solely on membership
in :data:`ALLOWED_INTENTS` — there is no blocklist branch, so a member absent
from the allowlist (including the explicitly forbidden ones) is denied by
default.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class RemoteIntent(StrEnum):
    """Every intent the remote surface can even name.

    Unknown values raise ``ValueError`` at parse time. The forbidden members
    exist so operator requests for them parse and receive an explicit denial
    rather than an unparseable-input error, but they carry no privilege: the
    only grant path is the allowlist below.
    """

    STATUS = "status"
    STATUS_PROJECT = "status_project"
    HELP = "help"
    DETAIL = "detail"
    ORCHESTRATOR_INSTRUCTION = "orchestrator_instruction"
    QUEUE_ISSUE = "queue_issue"
    PAUSE = "pause"
    RESUME = "resume"
    RETRY = "retry"
    REPRIORITIZE = "reprioritize"
    APPROVE_STALL = "approve_stall"
    REQUEST_CHECKPOINT = "request_checkpoint"
    REQUEST_CLEANUP = "request_cleanup"
    #: INFRA-352: planning edits of dashboard tasks (create, text,
    #: priority, parent, dependency, Linear link). Revision-checked and
    #: idempotent through ``task_edits``; not a confirmation-gated command.
    EDIT_TASK = "edit_task"
    #: INFRA-513: instance development profile rollout (INFRA-282
    #: operations): apply to a scope, retry and revert the current rollout.
    PROFILE_APPLY = "profile_apply"
    PROFILE_RETRY = "profile_retry"
    PROFILE_REVERT = "profile_revert"
    SHELL = "shell"
    READ_ENV = "read_env"
    CREDENTIALS = "credentials"
    MCP_ADMIN = "mcp_admin"
    PROVIDER_AUTH = "provider_auth"
    SPEND = "spend"
    FORCE_DELETE = "force_delete"
    DISABLE_SAFETY = "disable_safety"


ALLOWED_INTENTS: frozenset[RemoteIntent] = frozenset(
    {
        RemoteIntent.STATUS,
        RemoteIntent.QUEUE_ISSUE,
        RemoteIntent.PAUSE,
        RemoteIntent.RESUME,
        RemoteIntent.RETRY,
        RemoteIntent.REPRIORITIZE,
        RemoteIntent.APPROVE_STALL,
        RemoteIntent.REQUEST_CHECKPOINT,
        RemoteIntent.REQUEST_CLEANUP,
        RemoteIntent.EDIT_TASK,
        RemoteIntent.PROFILE_APPLY,
        RemoteIntent.PROFILE_RETRY,
        RemoteIntent.PROFILE_REVERT,
    }
)

# STATUS_PROJECT, HELP, DETAIL, and ORCHESTRATOR_INSTRUCTION (INFRA-250) are
# intentionally *not* added here. This allowlist doubles as
# console.py's closed action table's source of truth (every member except
# STATUS must have a registered console.py action, asserted at import
# time) -- widening it without also touching console.py, which is outside
# this change's allowed-files boundary, would trip that import-time
# assertion for every remote surface, not just Photon. These four intents
# are dispatched by PhotonGateway directly (never through
# ConfirmationService/RemotePolicy, exactly like STATUS itself), so their
# real and only operator gate is PhotonPolicy's envelope-level allowlist --
# the same surface STATUS is authorized through in practice. Folding them
# into RemotePolicy's grant, so the console and API surfaces can offer them
# too, is follow-up work for whoever wires console.py accordingly.
FORBIDDEN_INTENTS: frozenset[RemoteIntent] = frozenset(RemoteIntent) - ALLOWED_INTENTS


@dataclass(frozen=True, slots=True)
class AuthorizationDecision:
    """The outcome of one authorization check."""

    allowed: bool
    intent: RemoteIntent
    reason: str


class RemotePolicy:
    """Grant on allowlist membership only; everything else is denied."""

    def authorize(self, intent: RemoteIntent) -> AuthorizationDecision:
        if intent in ALLOWED_INTENTS:
            return AuthorizationDecision(
                allowed=True,
                intent=intent,
                reason="intent is allowlisted for remote operation",
            )
        return AuthorizationDecision(
            allowed=False,
            intent=intent,
            reason="intent is not allowlisted for remote operation",
        )
