"""INFRA-546: ``work add`` -- one idempotent command for new work.

It composes five existing steps, and every step goes through the code
that already owns it:

1. the roadmap node and its ``--parent``/``--after`` edges
   (:class:`~hermes_orchestrator.task_edits.TaskEditService`);
2. the Linear issue, journaled as a ``task_issue_create`` external effect
   carrying a fixed UUID and drained by
   :class:`~hermes_orchestrator.task_linear_sync.TaskLinearSync`;
3. admission plus the node binding in one transaction
   (:func:`~hermes_orchestrator.graph_lifecycle.admit_bound_in`, the
   ``queue-add --roadmap-node`` path);
4. a durable ``coordinator.instruction`` for the project's live lead
   (:class:`~hermes_orchestrator.control_operations.ControlOperations`,
   the ``lead-instruct`` path).

Every id is a pure function of one idempotency key (``--key``, or a
digest of the input): the receipt event ``work-add:<key>``, the
task-edit request ids ``wa-<key>-*``, the admission instruction
``work-add:<key>``, and the notify dedup key and packet id
(``work-add:<key>:<lead cell>``). A replay of
the same input re-runs each step and each step replays its own receipt,
so nothing is written twice and no second Linear issue is created. The
key -> Linear issue mapping is the existing ``external_effects`` row (its
request holds the UUID sent to Linear, its response the Linear id), so a
crash after Linear created the issue is adopted by the next run, never
duplicated.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import subprocess
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from hermes_orchestrator.cells import DEVELOPMENT_LANE
from hermes_orchestrator.control_operations import ControlOperations, live_lane_cell
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.graph_lifecycle import admit_bound_in, bind_node_in
from hermes_orchestrator.keychain import KeychainItemMissing, KeychainReadError
from hermes_orchestrator.project_driver import TERMINAL_ISSUE_STATES
from hermes_orchestrator.queue import (
    AdmissionDenied,
    IdempotencyConflict,
    QueueService,
)
from hermes_orchestrator.task_edits import (
    LINEAR_TASK_CREATE,
    TaskEditRefused,
    TaskEditService,
    _priority,
    _text,
    created_node_id,
    read_plan_in,
)

#: A caller-chosen key: short enough that ``wa-<key>-linear`` stays within
#: the task-edit request-id limit (64), and colon-free like it.
_KEY = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
#: A reference already spelled as a graph node id.
_NODE_PREFIXES = ("roadmap:", "issue:", "packet:")
#: The lane whose live lead is told about new work.
LEAD_LANE = DEVELOPMENT_LANE
#: What the drain raises before any effect is touched: the Linear token
#: is unreadable (``Keychain.read`` runs ``security``) or empty
#: (``ValueError`` from the reader or the transport). Per-effect
#: transport failures never escape the drain; they leave it pending.
_CREDENTIAL_ERRORS = (
    subprocess.SubprocessError,
    OSError,
    ValueError,
    KeychainItemMissing,
    KeychainReadError,
)
MANUAL_COMPLETION: dict[str, Any] = {"kind": "manual"}


class WorkAddRefused(ValueError):
    """A typed ``work add`` refusal. ``code`` is registered in
    :mod:`hermes_orchestrator.refusals`; ``detail`` is JSON context."""

    def __init__(
        self, code: str, message: str, detail: Mapping[str, Any] | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = dict(detail or {})


class _Drain(Protocol):
    def routes(self, project_key: str) -> bool: ...

    def run(self, node_id: str | None = None) -> Awaitable[list[Any]]: ...


@dataclass(frozen=True, slots=True)
class WorkAddInput:
    project_key: str
    title: str
    priority: int
    after: str | None = None
    parent: str | None = None
    description: str | None = None
    key: str | None = None

    def canonical(self) -> dict[str, Any]:
        """The input the key is derived from and the receipt digests
        (the key itself excluded)."""

        return {
            "project_key": self.project_key,
            "title": self.title,
            "priority": self.priority,
            "after": self.after,
            "parent": self.parent,
            "description": self.description,
        }


def _digest(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def idempotency_key(request: WorkAddInput) -> str:
    """``--key`` when given, else a digest of the canonical input."""

    if request.key is not None:
        return request.key
    return "d" + _digest(request.canonical())[:24]


def _reference(
    reader: Database, project_key: str, value: str | None
) -> str | None:
    """A node id is kept. A bare issue id names the graph node of the
    project that carries it (``roadmap:<node>``), whether or not that
    issue is admitted yet, so a replay resolves the same way before and
    after admission (INFRA-546 critic finding: ``request_id_reused`` once
    admission changed the resolution mid-replay). An id no node of the
    project carries names that admitted issue instead (``issue:<id>``) and
    is refused by the resolver if it names nothing."""

    if value is None:
        return None
    value = value.strip()
    if value.startswith(_NODE_PREFIXES):
        return value
    nodes = sorted(
        str(row["node_id"])
        for row in reader.execute(
            "SELECT node_id FROM work_nodes WHERE issue_id = ? AND project_key = ?",
            (value, project_key),
        ).fetchall()
    )
    if len(nodes) == 1:
        return nodes[0]
    if nodes:
        # Never "the first row": several nodes carry the issue, so the
        # caller names the one it means by its node id.
        raise WorkAddRefused(
            "work_add_unknown_reference",
            f"{value!r} is linked from several graph nodes of "
            f"{project_key!r}; name one by its node id",
            {"project_key": project_key, "reference": value, "candidates": nodes},
        )
    return f"issue:{value}"


class WorkAdd:
    """The ``work add`` orchestration over one state database."""

    def __init__(
        self,
        database: Database,
        *,
        projects: Mapping[str, Any],
        drain: _Drain | None,
        events: EventStore | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._database = database
        self._events = events or EventStore(database)
        self._projects = projects
        self._drain = drain
        self._now = now or (lambda: datetime.now(UTC))
        self._tasks = TaskEditService(
            database,
            events=self._events,
            project_keys=lambda: projects.keys(),
            now=self._now,
            actor="work-add",
        )
        self._queue = QueueService(
            database, self._events, registered_projects=projects.keys()
        )

    # -- validation (read-only) ------------------------------------------------

    def _validate(self, request: WorkAddInput) -> dict[str, Any]:
        project = request.project_key
        if project not in self._projects:
            raise WorkAddRefused(
                "work_add_unknown_project",
                f"project {project!r} is not registered",
                {"project_key": project},
            )
        if self._drain is None or not self._drain.routes(project):
            raise WorkAddRefused(
                "work_add_no_linear_team",
                f"project {project!r} has no Linear team routed",
                {"project_key": project},
            )
        if request.key is not None and _KEY.fullmatch(request.key) is None:
            raise WorkAddRefused(
                "work_add_invalid_input",
                "--key must be 1-40 characters of A-Z a-z 0-9 _ -",
                {"project_key": project, "field": "key"},
            )
        if request.priority not in range(1, 5):
            raise WorkAddRefused(
                "work_add_invalid_input",
                "--priority must be from 1 through 4",
                {"project_key": project, "field": "priority"},
            )
        try:
            title = _text("title", request.title)
            description = _text("scope", request.description)
            _priority(request.priority)
        except TaskEditRefused as error:
            raise WorkAddRefused(
                "work_add_invalid_input",
                f"invalid input: {error.code}",
                {"project_key": project, "field": error.code},
            ) from error
        refs: dict[str, str | None] = {}
        for name, raw in (("after", request.after), ("parent", request.parent)):
            ref = _reference(self._database, project, raw)
            if ref is not None:
                try:
                    ref = self._tasks.resolve_reference(project, ref)
                except TaskEditRefused as error:
                    raise WorkAddRefused(
                        "work_add_unknown_reference",
                        f"--{name} {raw!r} is not an issue or task of the "
                        f"{project!r} graph",
                        {"project_key": project, "reference": ref, "flag": name},
                    ) from error
            refs[name] = ref
        return {"title": title, "description": description, **refs}

    # -- the receipt -------------------------------------------------------------

    def _receipt(
        self, request: WorkAddInput, key: str, node_id: str
    ) -> tuple[bool, str]:
        """Record (or replay) the ``work-add:<key>`` receipt. Returns
        ``(replayed, event_id)``; a key reused for other input refuses."""

        event_id = f"work-add:{key}"
        digest = _digest(request.canonical())
        with self._database.transaction() as connection:
            prior = connection.execute(
                "SELECT payload_json FROM events WHERE event_id = ?", (event_id,)
            ).fetchone()
            if prior is not None:
                if json.loads(prior["payload_json"]).get("request_digest") != digest:
                    raise WorkAddRefused(
                        "work_add_key_reused",
                        f"key {key!r} was already used for a different request",
                        {"project_key": request.project_key, "key": key},
                    )
                return True, event_id
            self._events.append(
                connection,
                EventInput(
                    event_type="work.add_requested",
                    aggregate_type="work_node",
                    aggregate_id=node_id,
                    event_id=event_id,
                    actor="work-add",
                    payload={
                        "key": key,
                        "request_digest": digest,
                        "request": request.canonical(),
                        "node_id": node_id,
                        "project_key": request.project_key,
                    },
                ),
            )
        return False, event_id

    # -- the command ---------------------------------------------------------

    async def run(self, request: WorkAddInput) -> dict[str, Any]:
        checked = self._validate(request)
        key = idempotency_key(request)
        project = request.project_key
        node_request = f"wa-{key}-node"
        node_id = created_node_id(node_request)
        # A key reused for different input refuses here, before any
        # graph write (the check and the receipt share one transaction).
        replayed, _ = self._receipt(request, key, node_id)
        if replayed and request.key is None:
            self._refuse_terminal_replay(request, key, node_id)
        try:
            created = self._tasks.create_task(
                request_id=node_request,
                project_key=project,
                title=checked["title"],
                scope=checked["description"],
                priority=request.priority,
                parent=checked["parent"],
            )
            revision = created.revision
            if checked["after"] is not None:
                revision = self._tasks.set_dependency(
                    request_id=f"wa-{key}-after",
                    node_id=node_id,
                    expected_revision=revision,
                    prerequisite=checked["after"],
                    present=True,
                ).revision
            self._tasks.create_linear_issue(
                request_id=f"wa-{key}-linear",
                node_id=node_id,
                expected_revision=revision,
            )
        except TaskEditRefused as error:
            raise WorkAddRefused(
                "work_add_graph_refused",
                f"the task graph refused the change: {error.code}",
                {
                    "project_key": project,
                    "node_id": node_id,
                    "task_edit_code": error.code,
                    **error.detail,
                },
            ) from error
        issue_id, linear_id = await self._linear(key, project, node_id)
        admission, binding = self._admit(key, request, node_id, issue_id)
        notify = self._notify(key, request, node_id, issue_id, checked)
        return {
            "status": "added",
            "key": key,
            "project_key": project,
            "node_id": node_id,
            "issue_id": issue_id,
            "issue_state": self._issue_state(issue_id),
            "linear_id": linear_id,
            "admission": admission,
            "binding": binding,
            "edges": {"after": checked["after"], "parent": checked["parent"]},
            "notify": notify,
            "replayed": replayed,
        }

    def _issue_state(self, issue_id: str) -> str | None:
        state = self._database.scalar(
            "SELECT state FROM admitted_issues WHERE issue_id = ?", (issue_id,)
        )
        return None if state is None else str(state)

    def _refuse_terminal_replay(
        self, request: WorkAddInput, key: str, node_id: str
    ) -> None:
        """A default (input-digest) key that matches work whose issue is
        already Done or cancelled is not what a caller re-running the same
        title means: refuse, naming the issue, instead of replaying it."""

        plan = read_plan_in(self._database, node_id) or {}
        issue_id = plan.get("linear", {}).get("issue_id")
        state = None if issue_id is None else self._issue_state(str(issue_id))
        if state in TERMINAL_ISSUE_STATES:
            raise WorkAddRefused(
                "work_add_replay_terminal",
                f"identical input already added {issue_id}, which is {state}; "
                "re-run with an explicit --key to add it again",
                {
                    "project_key": request.project_key,
                    "key": key,
                    "issue_id": issue_id,
                    "issue_state": state,
                },
            )

    def _latest_create(self, node_id: str) -> tuple[int, Any]:
        """``(attempts, newest create effect row or None)`` for the node."""

        rows = self._database.execute(
            "SELECT effect_id, state, response_json FROM external_effects "
            "WHERE operation = ? AND target = ? ORDER BY created_at, rowid",
            (LINEAR_TASK_CREATE, node_id),
        ).fetchall()
        return len(rows), (rows[-1] if rows else None)

    async def _linear(self, key: str, project: str, node_id: str) -> tuple[str, Any]:
        plan = read_plan_in(self._database, node_id) or {}
        if plan.get("linear", {}).get("issue_id") is None:
            attempts, effect = self._latest_create(node_id)
            if effect is not None and effect["state"] == "failed":
                # Linear rejected the last create: the same key journals a
                # fresh create (its own UUID) for the SAME node, so the
                # node is never orphaned behind a dead effect.
                try:
                    self._tasks.create_linear_issue(
                        request_id=f"wa-{key}-linear-{attempts + 1}",
                        node_id=node_id,
                        expected_revision=plan["revision"],
                    )
                except TaskEditRefused as error:
                    raise WorkAddRefused(
                        "work_add_graph_refused",
                        f"the task graph refused the change: {error.code}",
                        {
                            "project_key": project,
                            "node_id": node_id,
                            "task_edit_code": error.code,
                            **error.detail,
                        },
                    ) from error
            assert self._drain is not None  # _validate proved it
            # An unreadable token leaves the journaled effect pending and
            # the refusal below says so; any other error propagates.
            with contextlib.suppress(*_CREDENTIAL_ERRORS):
                await self._drain.run(node_id)
            plan = read_plan_in(self._database, node_id) or {}
        issue_id = plan.get("linear", {}).get("issue_id")
        _attempts, effect = self._latest_create(node_id)
        response = (
            json.loads(effect["response_json"])
            if effect is not None and effect["response_json"]
            else {}
        )
        if issue_id is not None:
            return str(issue_id), response.get("linear_id")
        detail = {
            "project_key": project,
            "node_id": node_id,
            "effect_id": None if effect is None else str(effect["effect_id"]),
        }
        if effect is not None and effect["state"] == "failed":
            raise WorkAddRefused(
                "work_add_linear_rejected",
                f"Linear refused the issue create: {response.get('error')}",
                {**detail, "error": response.get("error")},
            )
        raise WorkAddRefused(
            "work_add_linear_pending",
            "the Linear issue create has not completed yet; re-run the same "
            "command (it adopts the issue, never creates a second one)",
            detail,
        )

    def _admit(
        self, key: str, request: WorkAddInput, node_id: str, issue_id: str
    ) -> tuple[str, dict[str, Any]]:
        admission = AdmissionRequest(
            issue_id=issue_id,
            project_key=request.project_key,
            linear_priority=request.priority,
            admitted_by="operator",
            instruction_id=f"work-add:{key}",
            requested_by="work-add",
        )
        detail = {"project_key": request.project_key, "issue_id": issue_id}
        # The node is new and bound only here, so expected revision 0: an
        # identical binding replays untouched, anything else refuses.
        try:
            with self._database.transaction() as connection:
                existing = connection.execute(
                    "SELECT instruction_id, project_key FROM admitted_issues "
                    "WHERE issue_id = ?",
                    (issue_id,),
                ).fetchone()
                if (
                    existing is not None
                    and existing["instruction_id"] != admission.instruction_id
                    and existing["project_key"] == request.project_key
                ):
                    # Admitted meanwhile by another path (the graph's own
                    # auto-admission): keep it, and only bind the node.
                    binding = bind_node_in(
                        connection,
                        node_id=node_id,
                        execution_node=f"issue:{issue_id}",
                        completion=MANUAL_COMPLETION,
                        expected_revision=0,
                        now=self._now(),
                    )
                    return "existing", dict(binding)
                _issue, binding = admit_bound_in(
                    connection,
                    queue=self._queue,
                    request=admission,
                    node_id=node_id,
                    completion=MANUAL_COMPLETION,
                    expected_revision=0,
                    now=self._now(),
                )
                return (
                    "replayed" if existing is not None else "admitted",
                    dict(binding),
                )
        except (AdmissionDenied, IdempotencyConflict, ValueError) as error:
            raise WorkAddRefused(
                "work_add_admission_refused",
                f"admission or binding refused: {error}",
                detail,
            ) from error

    def _notify(
        self,
        key: str,
        request: WorkAddInput,
        node_id: str,
        issue_id: str,
        checked: Mapping[str, Any],
    ) -> dict[str, Any]:
        project = request.project_key
        cell = live_lane_cell(self._database, project, LEAD_LANE)
        if cell is None:
            # Not a refusal: the issue is admitted and the lead's next
            # assignment carries it; a later replay notifies a live lead.
            return {"status": "no_live_lead", "packet": None}
        # Correction db8ffa36 packet 6(g): the notice is per (key, lead
        # cell). A replay after the lead cell was replaced (the old one
        # failed) queues the notice to the NEW live cell instead of
        # replaying the stranded packet of the dead one.
        dedup_key = f"work-add:{key}:{cell['cell_id']}"
        packet = uuid.uuid5(uuid.NAMESPACE_URL, f"hermes-orchestrator:{dedup_key}")
        operations = ControlOperations(
            self._database, events=self._events, ids=lambda: packet.hex
        )
        lines = [
            f"New work admitted: {issue_id} (P{request.priority}) {request.title}",
            f"project {project}; roadmap node {node_id}.",
        ]
        if checked.get("after"):
            lines.append(f"Starts after {checked['after']}.")
        if checked.get("parent"):
            lines.append(f"Child of {checked['parent']}.")
        # The key's one notice, ever: permanent, so a replay after the
        # lead acknowledged it never re-sends it.
        outcome = operations.enqueue_instruction(
            project_key=project,
            cell_id=str(cell["cell_id"]),
            session_id=str(cell["session_id"]),
            text="\n".join(lines),
            via="work-add",
            dedup_key=dedup_key,
            reason="new work was added to this lead's project",
            permanent=True,
        )
        return {"status": outcome.status, "packet": outcome.packet}
