"""Deliver a durable lead wake to the live Orchestrator Hermes surface.

INFRA-181: the stale ``codex queue`` wake target is replaced with direct
delivery to the one live Nous Hermes Agent session running in the lower
(Hermes) pane of the Harness-owned cmux "orchestrator" workspace (see
``orchestrator_workspace.py``: ``hermes_pane_command``,
``OrchestratorWorkspaceLifecycle.hermes_command``/``lower_expectation``/
``role_proof``). A subprocess exit code proves nothing about whether the
Hermes consumer actually resumed, so this transport proves delivery
structurally instead: it locates the exact live pane whose observed
process lineage matches the configured Hermes session, using the SAME
proof machinery the lifecycle already runs for its own adopt/recover
reconciliation -- ``role_proof``, ``lower_expectation``,
``observed_table`` -- never a second, independent process scanner. No
proven pane, more than one candidate workspace, or more than one pane
proving the Hermes role all fail closed identically: nothing is typed,
and the wake stays pending for the next attempt.

The typed envelope (``HERMES_LEAD_WAKE <wake_id>``) only proves the
packet reached that live surface -- never that the consumer resumed --
so this transport's acceptance is deliberately weaker than
``CommandWakeTransport``'s exit-zero contract. Paired with
``LeadWakeDelivery(require_ack=True)`` (see ``lead_wakes.py``), a
successful delivery here moves the wake to the durable ``signaled``
state, and only the consumer's own ``ack_wake`` hermes-command reaches
``delivered`` -- the durable proof of consumption this defect report
asked for.
"""

from __future__ import annotations

import shlex

from hermes_orchestrator.cmux import CmuxControlPort, CmuxError, CmuxSurfaceRef
from hermes_orchestrator.lead_wakes import TerminalWake
from hermes_orchestrator.orchestrator_workspace import (
    LOWER_ROLE,
    OrchestratorWorkspaceLifecycle,
)


def _default_session_name(lifecycle: OrchestratorWorkspaceLifecycle) -> str:
    """The session identity baked into the lifecycle's own composed
    pane command.

    INFRA-393/395 "Coordinator on the claude-code runtime": this used
    to assume a FIXED token position (index 3), valid only for the
    hermes-specific ``"hermes chat --continue <name>
    --create-if-missing"`` shape. A claude-code Coordinator pane's
    command instead carries the identity after a ``--name`` flag
    (``claude --name <name> --model <model> --append-system-prompt-file
    <path> ... '<kickoff>'`` -- see ``orchestrator_workspace.
    claude_coordinator_pane_command``). This locates the
    identity-bearing flag (``--continue`` for hermes, ``--name`` for
    claude-code) and returns the token immediately after it. The input
    is the command AS COMPOSED -- shell-quoted text this module's own
    lifecycle produced, never a ``ps`` line -- so ``shlex.split``
    recovers its argv exactly, through the quoted multi-word kickoff; a
    hermes command's tokens never need quoting, so this is a strict
    superset of the prior behavior for that shape.

    Kept tolerant of a lightweight stand-in exposing only
    ``hermes_command`` (``remote.orchestrator_instructions.
    resolve_orchestrator_consumer``'s own fake) rather than a full
    :class:`OrchestratorWorkspaceLifecycle` -- this never reads
    ``lifecycle.session_name``.
    """

    command = lifecycle.hermes_command
    try:
        tokens = shlex.split(command)
    except ValueError:
        return command
    for flag in ("--continue", "--name"):
        if flag in tokens:
            index = tokens.index(flag)
            if index + 1 < len(tokens):
                return tokens[index + 1]
    return command


class OrchestratorSurfaceWakeTransport:
    """Prove the live Hermes pane, then deliver one bounded wake envelope.

    Fails closed (returns ``None``, delivers nothing) when: cmux is
    unreachable; zero or more than one workspace carries this
    lifecycle's marker; the workspace reports no surfaces at all; or,
    among the surfaces that are NOT the console, zero prove the Hermes
    role (dead, wrong session, or nothing here can identify it) or
    more than one does (ambiguous -- never guess which is live).
    INFRA-341: the console browser surface (proven by
    :meth:`OrchestratorWorkspaceLifecycle.console_proof`) is excluded
    from candidacy before lineage proof runs -- never by process
    content -- and an arbitrary number of extra tolerated panes, or
    even a missing console pane, may be present: the historical
    "exactly two panes" gate is retired. On success, returns a
    consumer reference string identifying the exact surface the
    envelope was typed into.
    """

    def __init__(
        self,
        lifecycle: OrchestratorWorkspaceLifecycle,
        cmux: CmuxControlPort,
        *,
        session_name: str | None = None,
    ) -> None:
        self._lifecycle = lifecycle
        self._cmux = cmux
        self._session_name = session_name or _default_session_name(lifecycle)

    async def __call__(self, wake: TerminalWake) -> str | None:
        lifecycle = self._lifecycle
        if self._session_name != _default_session_name(lifecycle):
            return None
        try:
            candidates = await lifecycle.port.find_workspace_uuids(
                title_marker=lifecycle.marker
            )
        except CmuxError:
            return None
        if len(candidates) != 1:
            # Zero: no live Orchestrator workspace to deliver into.
            # More than one: which is live is genuinely ambiguous --
            # never guess, fail closed.
            return None
        workspace_uuid = next(iter(candidates))
        try:
            surfaces = await lifecycle.port.workspace_processes(workspace_uuid)
            kinds = await lifecycle.port.workspace_surfaces(workspace_uuid)
        except CmuxError:
            return None
        if not surfaces:
            return None
        # Exclude the console browser surface(s) -- proven by kind and
        # origin, never process lineage -- before ever looking for the
        # coordinator among the rest. An arbitrary number of other
        # tolerated (unrelated/operator) panes may remain.
        console_keys = {
            row.surface_uuid.lower()
            for row in kinds
            if lifecycle.console_proof(row)["role_proven"]
        }
        candidates_for_lower = [
            surface
            for surface in surfaces
            if surface.surface_uuid.lower() not in console_keys
        ]
        if not candidates_for_lower:
            return None
        table = lifecycle.observed_table()
        proven = [
            surface
            for surface in candidates_for_lower
            if lifecycle.role_proof(LOWER_ROLE, surface, table)["role_proven"]
        ]
        if len(proven) != 1:
            # Zero coordinator-proven surfaces (dead/wrong pane, or a
            # live one nothing here can identify), or more than one
            # proves it -- genuinely ambiguous or unproven, never
            # guess which is live. Unlike ``_adopt`` (which may
            # RESPAWN an unproven sole candidate), this transport only
            # ever delivers to an ALREADY-proven live coordinator.
            return None
        surface = proven[0]
        ref = CmuxSurfaceRef(
            workspace_uuid=workspace_uuid, surface_uuid=surface.surface_uuid
        )
        envelope = f"HERMES_LEAD_WAKE {wake.wake_id}\n"
        try:
            await self._cmux.deliver_intake_envelope(ref, envelope)
        except CmuxError:
            return None
        return f"cmux:{workspace_uuid}/{surface.surface_uuid}:{self._session_name}"
