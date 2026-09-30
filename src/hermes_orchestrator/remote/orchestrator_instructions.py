"""Durable operator instructions delivered to the exact Orchestrator session.

INFRA-250: an explicit Photon command (``orchestrator PROJECT
<instruction>``) must deliver an authenticated operator instruction
durably to the CURRENT exact Orchestrator session through the same
supported control-ingress machinery every other durable fact already
uses — never a shell command, never a second conversational agent.

OPERATOR CORRECTION (INFRA-250 comments d985b401/f1f06cf6): a project's
development-lead session is never "the Orchestrator". This module names
TWO distinct identities and never conflates them:

* :class:`OrchestratorConsumer` — the CURRENT exact global Orchestrator
  session (its Hermes session name/resume binding/workspace marker),
  resolved by :func:`resolve_orchestrator_consumer` with the SAME
  identity rule
  :class:`hermes_orchestrator.wake_routes.OrchestratorSurfaceWakeTransport`
  itself enforces for delivery. This is the ONLY identity ``fetch`` and
  ``record_disposition`` authorize against.
* :class:`ProjectContext` — the project's bound development cell/session
  (the lead), resolved by :func:`resolve_project_context`. This is
  CONTEXT only: it says which project ledger row the instruction is
  filed against, and it is what the durable ``control_operations``/
  ``lead_terminal_wakes`` ``session_id`` columns still store (the ledger
  schema expects the project seat there) — but it can never authorize
  fetching the instruction text or recording its disposition.

The instruction text is recorded once, durably, as a
:class:`hermes_orchestrator.control_operations.ControlOperations`
``"operator.instruction"`` row (dedup keyed on the Photon message id,
so a redelivered message correlates to the same operation rather than
minting a second one), and a matching
:class:`hermes_orchestrator.lead_wakes.LeadTerminalWakes`
``"operator_instruction"`` wake carries it to the target session's pane
through the configured ``wake_target``. Three facts are acknowledged
SEPARATELY and must never be conflated: the instruction was durably
*received* (this module's ``receive``); it was *delivered* to the live
pane (the wake's own ``delivered`` state, set only by the
Orchestrator's own ``ack_wake``); and the Orchestrator later recorded a
*disposition* for it (``record_disposition``, itself bound to the exact
Orchestrator consumer and to :meth:`ControlOperations.acknowledge`).
None of these implies the next — durable acceptance is not delivery,
and delivery is not "done".

The instruction text itself lives ONLY in the control-operation row's
``result_json`` (never in any event payload, never in a ``reason``
string) and is handed back only to the exact Orchestrator consumer
session through :meth:`OrchestratorInstructions.fetch`.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.lead_wakes import LeadTerminalWakes, TerminalWakeInput
from hermes_orchestrator.wake_routes import _default_session_name

if TYPE_CHECKING:
    from hermes_orchestrator.orchestrator_workspace import (
        OrchestratorWorkspaceLifecycle,
    )

#: The closed vocabulary of terminal outcomes an Orchestrator may record
#: for one delivered instruction.
DISPOSITIONS = frozenset({"accepted", "completed", "refused", "failed"})

Disposition = Literal["accepted", "completed", "refused", "failed"]


class OrchestratorUnavailable(RuntimeError):
    """No live, unambiguous Orchestrator consumer to bind an instruction to.

    Raised by :func:`resolve_orchestrator_consumer` — never partially:
    no control row and no wake are ever written for a call that raises
    this, so a stale or ambiguous Orchestrator transport binding can
    never mint a durable instruction nothing will ever deliver.
    """


@dataclass(frozen=True, slots=True)
class OrchestratorConsumer:
    """The CURRENT exact global Orchestrator session identity.

    This is the transport consumer an instruction is durably bound to
    — never a project lead session. ``session_name`` mirrors the exact
    identity :class:`hermes_orchestrator.wake_routes.OrchestratorSurfaceWakeTransport`
    resolves for itself; ``resume_binding`` is the lifecycle's own
    Hermes pane command (the resume identity, for operator visibility
    and for correlating a fetched instruction to the exact live
    surface); ``workspace_marker`` is the lifecycle's marker token, for
    the same reason.
    """

    session_name: str
    resume_binding: str | None
    workspace_marker: str | None


@dataclass(frozen=True, slots=True)
class ProjectContext:
    """The project's bound development cell/session — CONTEXT only.

    Never the Orchestrator: this is the project's development lead
    seat, named here purely so a durable instruction can be filed
    against the right project ledger row. Authorization for ``fetch``
    and ``record_disposition`` is decided against
    :class:`OrchestratorConsumer` alone — a caller presenting this
    session is refused for both.
    """

    project_key: str
    cell_id: str
    session_id: str
    profile_alias: str


#: Deprecated alias: earlier code named this identity "the Orchestrator
#: target" before the INFRA-250 operator correction recognized it as
#: project CONTEXT, never the Orchestrator itself. Kept so a caller
#: spelled with the old name still resolves to the same type.
OrchestratorTarget = ProjectContext


@dataclass(frozen=True, slots=True)
class InstructionReceipt:
    """The durable-acceptance receipt for one ``receive`` call.

    ``duplicate`` is ``True`` only when the same ``photon_message_id``
    (for the same project) was already recorded — the caller then
    holds the SAME ``operation_id`` and ``wake_id`` as the original
    call, never a second row.
    """

    operation_id: str
    wake_id: str
    state: str
    duplicate: bool
    created_at: str


@dataclass(frozen=True, slots=True)
class InstructionStatus:
    """Everything provable about one instruction's lifecycle, so far."""

    operation_id: str
    received_at: str
    delivered: bool
    delivered_at: str | None
    wake_state: str
    disposition: str | None
    disposition_at: str | None
    disposition_note: str | None


def resolve_orchestrator_consumer(
    lifecycle: OrchestratorWorkspaceLifecycle | None,
    *,
    session_name: str | None = None,
) -> OrchestratorConsumer:
    """Resolve the CURRENT exact global Orchestrator session identity.

    Mirrors :class:`hermes_orchestrator.wake_routes.OrchestratorSurfaceWakeTransport`'s
    own identity rule EXACTLY: the consumer session name is
    ``session_name`` (an explicit override) or else the lifecycle's own
    default session name (``wake_routes._default_session_name``).

    Refuses (:class:`OrchestratorUnavailable`) when ``lifecycle`` is
    ``None`` — no live Orchestrator workspace is configured — or when
    an explicit ``session_name`` disagrees with the lifecycle's own
    default: exactly the same disagreement that makes the transport
    itself fail closed (see
    ``OrchestratorSurfaceWakeTransport.__call__``'s own session-name
    check). A durable instruction must never be minted for a consumer
    identity the transport would refuse to deliver to.
    """

    if lifecycle is None:
        raise OrchestratorUnavailable(
            "no Orchestrator workspace lifecycle is configured; refusing "
            "to bind a durable instruction to an unavailable Orchestrator"
        )
    default_name = _default_session_name(lifecycle)
    resolved_name = session_name if session_name is not None else default_name
    if resolved_name != default_name:
        raise OrchestratorUnavailable(
            f"orchestrator session_name {resolved_name!r} does not match "
            f"the live lifecycle's own default {default_name!r} -- stale "
            "or ambiguous Orchestrator transport binding"
        )
    return OrchestratorConsumer(
        session_name=resolved_name,
        resume_binding=lifecycle.hermes_command,
        workspace_marker=lifecycle.marker,
    )


def resolve_project_context(
    database: Database, project_key: str
) -> ProjectContext | None:
    """Resolve ``project_key``'s single ACTIVE development cell/session.

    Reads the project's single ACTIVE development ``project_cells``
    row — the same query ``continue_work`` (``cli.py``) uses to find
    the one unambiguous bound seat, never guessing among several. Zero
    or more-than-one matching row is reported as ``None``: the caller
    must refuse rather than file an instruction against an ambiguous
    or absent project context.

    This is CONTEXT only, never the Orchestrator: see the module
    docstring. Naming the Orchestrator consumer is a wholly separate
    resolution, :func:`resolve_orchestrator_consumer`.
    """

    rows = database.execute(
        "SELECT cell_id, session_id, profile_alias FROM project_cells "
        "WHERE project_key = ? AND lane_role = 'development' "
        "AND state = 'active'",
        (project_key,),
    ).fetchall()
    if len(rows) != 1:
        return None
    row = rows[0]
    return ProjectContext(
        project_key=project_key,
        cell_id=str(row["cell_id"]),
        session_id=str(row["session_id"]),
        profile_alias=str(row["profile_alias"]),
    )


def resolve_orchestrator_target(
    database: Database, project_key: str
) -> ProjectContext | None:
    """Deprecated alias for :func:`resolve_project_context`.

    OPERATOR CORRECTION (INFRA-250): the row this resolves is the
    project's development-lead CONTEXT, never "the Orchestrator" — kept
    only so a caller spelled with the old name still resolves.
    """

    return resolve_project_context(database, project_key)


def _latest_orchestrator_session_receipt(
    database: Database, *, generation: int
) -> str | None:
    """The newest ``provider_session.acknowledged`` receipt naming the
    Orchestrator's ``generation``, if any.

    The daemon does not yet always durably write the Orchestrator's
    Hermes session name onto its ``cmux_surface_bindings`` row's
    ``session_id`` column (a bind/replace can still leave it ``NULL``).
    When it does not, this is the ONLY other supported read-only proof
    of the live owner's session identity: the events table's own
    ``provider_session.acknowledged`` rows, keyed by the SAME
    ``generation`` the active binding carries, whose payload's
    ``session_ref`` is the resolved Hermes session id. Read-only, and
    ordered newest-first so a stale earlier receipt for a retired
    generation never wins over a current one.
    """

    rows = database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'provider_session.acknowledged' "
        "ORDER BY sequence DESC"
    ).fetchall()
    for row in rows:
        payload = json.loads(row["payload_json"])
        if payload.get("role") != "orchestrator":
            continue
        if payload.get("generation") != generation:
            continue
        session_ref = payload.get("session_ref")
        if session_ref:
            return str(session_ref)
    return None


def resolve_orchestrator_owner(
    database: Database, *, configured_session: str | None
) -> OrchestratorConsumer:
    """Prove the CURRENT exact, unambiguous global Orchestrator owner.

    Unlike :func:`resolve_orchestrator_consumer` (which needs a live
    ``OrchestratorWorkspaceLifecycle`` this process may not own), this
    is a supported READ-ONLY proof over the daemon's own durable
    ``cmux_surface_bindings`` table -- the Photon gateway shares the
    same state database, so no lifecycle object is required.

    Raises :class:`OrchestratorUnavailable` (and reads nothing further)
    when: there is no ``role='orchestrator' AND state='active'`` row;
    there is more than one (the schema's own partial unique index
    already forbids this in practice -- this is defense in depth, not
    the primary guard); ``configured_session`` is ``None`` or empty;
    the active binding's durable session identity cannot be proven at
    all (its ``session_id`` column is ``NULL`` and no matching
    ``provider_session.acknowledged`` receipt names its generation --
    "orchestrator owner identity unproven", never assume the configured
    name is live); or that proven identity does not equal
    ``configured_session`` (stale).

    On success, ``session_name`` is the (now proven) configured name;
    ``resume_binding`` is ``"<binding_id>:<generation>:<source>"`` where
    ``source`` is ``"binding"`` when the identity came from the
    binding's own ``session_id`` column or ``"receipt"`` when it came
    from a ``provider_session.acknowledged`` event -- so a caller can
    tell which durable fact proved this owner; ``workspace_marker`` is
    the binding's ``workspace_uuid``.

    This function never writes anything -- a caller must never mint a
    durable instruction from a call that raised, and a call that
    returns performs no side effect either.
    """

    rows = database.execute(
        "SELECT binding_id, session_id, workspace_uuid, generation "
        "FROM cmux_surface_bindings WHERE role = 'orchestrator' "
        "AND state = 'active'"
    ).fetchall()
    if len(rows) == 0:
        raise OrchestratorUnavailable(
            "no active Orchestrator surface binding; refusing to bind a "
            "durable instruction to an unavailable Orchestrator"
        )
    if len(rows) > 1:
        raise OrchestratorUnavailable(
            "more than one active Orchestrator surface binding; refusing "
            "an ambiguous Orchestrator owner"
        )
    if not configured_session:
        raise OrchestratorUnavailable(
            "no configured Orchestrator session; refusing an unproven "
            "Orchestrator owner"
        )
    row = rows[0]
    binding_id = str(row["binding_id"])
    generation = int(row["generation"])
    workspace_uuid = str(row["workspace_uuid"])
    raw_session_id = row["session_id"]
    if raw_session_id is not None and str(raw_session_id) != "":
        durable_session = str(raw_session_id)
        source = "binding"
    else:
        durable_session = _latest_orchestrator_session_receipt(
            database, generation=generation
        )
        source = "receipt"
        if durable_session is None:
            raise OrchestratorUnavailable(
                "orchestrator owner identity unproven; the active binding "
                "has no durable session identity and no matching "
                "provider_session.acknowledged receipt names its "
                "generation"
            )
    if durable_session != configured_session:
        raise OrchestratorUnavailable(
            f"configured Orchestrator session {configured_session!r} does "
            f"not match the live owner's durable session identity "
            f"{durable_session!r} ({source}) -- stale Orchestrator binding"
        )
    return OrchestratorConsumer(
        session_name=configured_session,
        resume_binding=f"{binding_id}:{generation}:{source}",
        workspace_marker=workspace_uuid,
    )


#: ``resume_binding`` of a consumer resolved from an unmanaged role's
#: configured session -- there is no binding or pane command to name.
UNMANAGED_RESUME_BINDING = "unmanaged"


def unmanaged_orchestrator_session(settings: Any) -> tuple[bool, str | None]:
    """``(unmanaged, session)`` for the topology's global orchestrator
    assignment (INFRA-395, critique I2).

    ``unmanaged`` is ``True`` only for an explicit ``managed: false``;
    ``session`` is that assignment's configured ``session`` (the
    operator-launched interim Coordinator's ``claude --name``), or
    ``None`` when it declares none. No topology, a legacy
    ``roles.yaml``, or a managed role is ``(False, None)``.
    """

    topology = getattr(settings, "topology", None)
    if topology is None:
        return False, None
    assignment = topology.orchestrator_assignment()
    if assignment is None or assignment.managed:
        return False, None
    return True, assignment.session


def resolve_unmanaged_orchestrator_consumer(
    unmanaged_session: str | None, *, configured_session: str | None
) -> OrchestratorConsumer:
    """The Orchestrator consumer for an UNMANAGED role (INFRA-395,
    critique I2).

    With ``managed: false`` there is no daemon-owned lifecycle
    (:func:`resolve_orchestrator_consumer` would refuse) and, once the
    daemon has retired it, no active binding either
    (:func:`resolve_orchestrator_owner` would refuse) -- yet the
    operator-launched interim Coordinator must still read the very
    inboxes its prompt tells it to. Its identity is therefore the
    topology's own ``session`` for that assignment: explicit, validated
    configuration, not a guess.

    Refuses (:class:`OrchestratorUnavailable`) when the unmanaged
    assignment declares no ``session``, and -- mirroring the managed
    rule exactly -- when a configured wake-target ``session_name``
    (``configured_session``) disagrees with it: an instruction must
    never be minted for, or handed to, an identity the other half of
    the system would not recognise. Pure; reads and writes nothing.
    """

    if not unmanaged_session:
        raise OrchestratorUnavailable(
            "the orchestrator role is unmanaged (managed: false) and its "
            "assignment declares no 'session'; refusing an unproven "
            "Orchestrator consumer"
        )
    if configured_session and configured_session != unmanaged_session:
        raise OrchestratorUnavailable(
            f"configured Orchestrator session {configured_session!r} does "
            f"not match the unmanaged orchestrator assignment's session "
            f"{unmanaged_session!r}"
        )
    return OrchestratorConsumer(
        session_name=unmanaged_session,
        resume_binding=UNMANAGED_RESUME_BINDING,
        workspace_marker=None,
    )


def _turn_key(operation_id: str) -> str:
    return f"operator-instruction:{operation_id}"


class OrchestratorInstructions:
    """Receive, status, disposition, and fetch durable operator instructions."""

    def __init__(
        self,
        database: Database,
        *,
        events: EventStore,
        control: ControlOperations,
        wakes: LeadTerminalWakes,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._database = database
        self._events = events
        self._control = control
        self._wakes = wakes
        self._now = now or (lambda: datetime.now(UTC))

    def receive(
        self,
        *,
        instruction: str,
        instruction_sha256: str,
        photon_message_id: str,
        consumer: OrchestratorConsumer,
        context: ProjectContext,
    ) -> InstructionReceipt:
        """Durably record one operator instruction for ``consumer``/``context``.

        ``consumer`` is the exact global Orchestrator session the
        instruction is bound to for ``fetch``/``record_disposition``
        authorization; ``context`` is the project's development-lead
        cell/session the durable ledger rows are filed against — see
        the module docstring for why these must never be conflated.

        Idempotent on ``(project_key, photon_message_id)``: a
        redelivered Photon message returns the SAME operation and wake
        (``duplicate=True``), never a second durable row and never a
        second wake. Raises :class:`ValueError` when
        ``instruction_sha256`` does not match ``instruction`` — a
        transport-level corruption must never be recorded as if it
        were the operator's real text.
        """

        computed = hashlib.sha256(instruction.encode("utf-8")).hexdigest()
        if computed != instruction_sha256:
            raise ValueError(
                "instruction_sha256 "
                f"{instruction_sha256!r} does not match the supplied "
                "instruction text"
            )
        instruction_length = len(instruction)
        project_key = context.project_key
        dedup_key = (
            f"operator.instruction:{project_key}:{photon_message_id}"
        )
        result = {
            "project_key": project_key,
            "instruction_sha256": instruction_sha256,
            "instruction_length": instruction_length,
            "photon_message_id": photon_message_id,
            "text": instruction,
            "orchestrator_session": consumer.session_name,
            "orchestrator_resume_binding": consumer.resume_binding,
            "context_cell_id": context.cell_id,
            "context_session_id": context.session_id,
        }
        reason = (
            f"operator instruction for {project_key} to orchestrator "
            f"{consumer.session_name} ({instruction_length} chars, "
            f"sha {instruction_sha256[:12]})"
        )
        operation = self._control.record(
            kind="operator.instruction",
            project_key=project_key,
            cell_id=context.cell_id,
            session_id=context.session_id,
            result=result,
            reason=reason,
            dedup_key=dedup_key,
        )
        duplicate = operation is None
        if duplicate:
            operation = self._control.find_by_dedup_key(dedup_key)
            if operation is None:
                raise RuntimeError(
                    f"operator instruction dedup key {dedup_key!r} "
                    "reported a live duplicate but no published row "
                    "was found"
                )
        operation_id = operation.operation_id
        wake = self._wakes.commit(
            TerminalWakeInput(
                project_key=project_key,
                # NOT NULL column: a project-level instruction has no
                # Linear issue, so it gets a self-describing sentinel
                # naming the operation instead — never a blank or a
                # bare project key, which would collide across
                # unrelated instructions/wakes.
                issue_id=f"instruction:{operation_id[:8]}",
                cell_id=context.cell_id,
                session_id=UUID(context.session_id),
                profile_alias=context.profile_alias,
                turn_key=_turn_key(operation_id),
                kind="operator_instruction",
                reason=(
                    f"operator instruction {operation_id[:8]} for "
                    f"{project_key} → orchestrator "
                    f"{consumer.session_name} ({instruction_length} chars, "
                    f"sha {instruction_sha256[:12]})"
                ),
            )
        )
        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type="operator_instruction.received",
                    aggregate_type="control_operation",
                    aggregate_id=operation_id,
                    payload={
                        "operation_id": operation_id,
                        "project_key": project_key,
                        "instruction_sha256": instruction_sha256,
                        "instruction_length": instruction_length,
                        "duplicate": duplicate,
                    },
                ),
            )
        return InstructionReceipt(
            operation_id=operation_id,
            wake_id=wake.wake_id,
            state="received",
            duplicate=duplicate,
            created_at=operation.created_at,
        )

    def status(self, operation_id: str) -> InstructionStatus:
        """Everything provable about one instruction, derived from durable rows.

        ``delivered`` reflects the wake's own ``delivered`` state ONLY
        — never commit success, which merely proves the row is
        durable, not that any live consumer ever saw it.
        """

        operation = self._control.get(operation_id)
        wake = self._wakes.find(
            project_key=operation.project_key,
            cell_id=operation.cell_id,
            session_id=operation.session_id,
            turn_key=_turn_key(operation_id),
            kind="operator_instruction",
        )
        if wake is None:
            raise KeyError(
                f"operator instruction {operation_id!r} has a control "
                "row but no matching wake"
            )
        result = operation.result
        return InstructionStatus(
            operation_id=operation_id,
            received_at=operation.created_at,
            delivered=wake.state == "delivered",
            delivered_at=wake.delivered_at,
            wake_state=wake.state,
            disposition=_optional_str(result.get("disposition")),
            disposition_at=_optional_str(result.get("disposition_at")),
            disposition_note=_optional_str(result.get("disposition_note")),
        )

    def record_disposition(
        self,
        operation_id: str,
        *,
        consumer_session: str,
        disposition: Disposition,
        note: str | None = None,
    ) -> InstructionStatus:
        """Bind a terminal disposition to the exact Orchestrator consumer.

        Refuses (``PermissionError``) — and changes nothing — when
        ``consumer_session`` is not the exact Orchestrator session the
        instruction was received for (``consumer.session_name`` at
        ``receive`` time): the project lead's own session is refused
        here just as any other foreign caller would be. A disposition
        is a consequential confirmation, and it must never be claimable
        by anything but the Orchestrator itself.

        Internally acknowledges against the durable CONTEXT session
        (the control row's own ``session_id`` column, which the ledger
        schema binds to the project seat) — a detail invisible to the
        caller, who authorizes purely as the Orchestrator.
        ``ControlOperations.acknowledge`` is the durable ack; the
        disposition and note are merged into the same durable row
        alongside it.
        """

        if disposition not in DISPOSITIONS:
            raise ValueError(f"unknown instruction disposition {disposition!r}")
        operation = self._control.get(operation_id)
        orchestrator_session = str(operation.result.get("orchestrator_session", ""))
        if consumer_session != orchestrator_session:
            raise PermissionError(
                f"session {consumer_session!r} is not the Orchestrator "
                f"({orchestrator_session!r}) operator instruction "
                f"{operation_id!r} was bound to"
            )
        context_session_id = str(operation.result.get("context_session_id", ""))
        stamp = self._now().isoformat()
        self._control.acknowledge(operation_id, session_id=context_session_id)
        self._control.merge_result(
            operation_id,
            {
                "disposition": disposition,
                "disposition_note": note,
                "disposition_at": stamp,
            },
        )
        note_length = len(note) if note else 0
        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type="operator_instruction.disposition",
                    aggregate_type="control_operation",
                    aggregate_id=operation_id,
                    payload={
                        "operation_id": operation_id,
                        "disposition": disposition,
                        "note_length": note_length,
                    },
                ),
            )
        return self.status(operation_id)

    def fetch(
        self, operation_id: str, *, consumer_session: str
    ) -> dict[str, object]:
        """Return the durable instruction text to the exact Orchestrator only.

        This is what the Orchestrator's own ``fetch_instruction``
        intent calls. Any other session — including the project's own
        development lead — gets ``PermissionError``, never the text.
        """

        operation = self._control.get(operation_id)
        orchestrator_session = str(operation.result.get("orchestrator_session", ""))
        if consumer_session != orchestrator_session:
            raise PermissionError(
                f"session {consumer_session!r} is not the Orchestrator "
                f"({orchestrator_session!r}) operator instruction "
                f"{operation_id!r} was bound to"
            )
        result = operation.result
        return {
            "operation_id": operation_id,
            "project_key": operation.project_key,
            "instruction": result.get("text"),
            "instruction_sha256": result.get("instruction_sha256"),
            "instruction_length": result.get("instruction_length"),
        }

    def pending_for_session(
        self, session_id: str
    ) -> tuple[InstructionStatus, ...]:
        """Undisposed instructions currently filed against ``session_id``.

        ``session_id`` here is the CONTEXT session (the control row's
        own ``session_id`` column) — unchanged column semantics from
        before this module distinguished consumer from context.
        """

        operations = self._control.pending_for_session(session_id)
        return tuple(
            self.status(operation.operation_id)
            for operation in operations
            if operation.kind == "operator.instruction"
        )


def _optional_str(value: object) -> str | None:
    return None if value is None else str(value)
