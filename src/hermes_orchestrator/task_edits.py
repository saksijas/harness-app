"""Browser/API task edits over the INFRA-349 task owner (INFRA-352).

The task a person edits is the one durable planning record INFRA-349
chose: a ``work_nodes`` roadmap row (``roadmap:<slug>``), with parentage
and prerequisites as ``work_edges`` rows of ``kind='parent'`` and
``kind='prerequisite'``. Issue and packet nodes stay derived live from
their own tables; they may be named as a parent or a prerequisite, but
their text is never edited here. This module adds no task store: every
write goes through :class:`~hermes_orchestrator.project_work_graph.WorkGraphStore`
(``upsert_node_in``/``update_plan_in``/``upsert_edge_in``/``remove_edge_in``)
and every Linear obligation through the existing ``external_effects``
journal (:class:`~hermes_orchestrator.linear.ExternalEffectStore`'s table,
adapter ``linear``).

Review contract (docs/review-contract.md section 1), shared by every
operation below:

* **Entry point.** The dashboard's JSON routes in
  ``remote/console.py`` (``/dashboard/api/tasks...``) call
  :class:`TaskEditService`; nothing else writes planning fields.
* **State change.** One ``BEGIN IMMEDIATE`` transaction per request holds
  the node/edge write, its ``work_graph.*`` events, any pending Linear
  ``external_effects`` row, and the ``task.edited`` receipt event. They
  commit together or not at all.
* **Identity and revision.** A node's ``plan_revision`` is compared by
  the ``UPDATE`` itself (:meth:`WorkGraphStore.update_plan_in`); edits
  name the exact ``roadmap:`` node id, never a title or a first row.
* **Replay.** ``request_id`` is the client's idempotency key. The
  receipt event's ``event_id`` is ``task-edit:<request_id>`` (``events``
  enforces uniqueness); a replay with the identical request returns the
  stored result and writes nothing, and the same id with a different
  request refuses ``request_id_reused``. A create derives its node id
  from the request id, so even a lost response cannot mint two tasks.
* **Refusal.** :class:`TaskEditRefused` carries a static ``code``; it is
  raised inside the transaction before commit, so a refusal writes
  nothing (stale revision, cycle, unknown reference, invalid field).
* **Crash between local commit and Linear.** The pending effect is
  already durable with the local write; :mod:`task_linear_sync` drains it
  later and a retry reuses the same effect id.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.project_work_graph import (
    PlanRevisionConflict,
    WorkGraphStore,
)

#: The ``external_effects.operation`` values this module journals under
#: adapter ``linear``. Distinct from the workflow projection's
#: ``'project'`` so its per-issue claim, reconcile audit and review
#: readers never see a planning row.
LINEAR_TASK_LINK = "task_link"
LINEAR_TASK_SYNC = "task_sync"
LINEAR_TASK_CREATE = "task_issue_create"
#: INFRA-604: the Linear comment a seat's ``decision request`` owes, keyed
#: ``decision:<decision_id>`` (never a task node), drained by the same
#: ``TaskLinearSync`` so the daemon tick retries it like every other row.
LINEAR_DECISION_COMMENT = "decision_comment"
LINEAR_TASK_OPERATIONS: tuple[str, ...] = (
    LINEAR_TASK_LINK,
    LINEAR_TASK_SYNC,
    LINEAR_TASK_CREATE,
    LINEAR_DECISION_COMMENT,
)

_REQUEST_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_LINEAR_ISSUE_ID = re.compile(r"^[A-Z][A-Z0-9]{0,9}-[0-9]{1,7}$")
_NODE_REF = re.compile(r"^(roadmap|issue|packet):[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$")
_MAX_TITLE = 300
_MAX_TEXT = 20_000
_MAX_MILESTONE = 120
_TERMINAL_STATES = ("done", "cancelled")

#: Text fields a person edits, mapped to their ``work_nodes`` column.
TEXT_FIELDS: Mapping[str, str] = {
    "title": "title",
    "scope": "deliverable",
    "acceptance": "acceptance",
    "milestone": "milestone",
}
#: INFRA-352 (critique F2): the ONLY planning field projected to an
#: already-linked Linear issue. Per INFRA-349 field ownership, a linked
#: issue's description (scope/acceptance) is Linear-owned: Harness never
#: overwrites it after the link, and linking never imports it. The
#: description is written exactly once, when Harness itself creates the
#: issue from a local-only task (``task_issue_create``).
_SYNCED_FIELDS = frozenset({"title"})


class TaskEditRefused(ValueError):
    """A typed refusal. ``code`` is a short static string; ``status`` its
    HTTP status; ``detail`` optional structured context (for a stale
    revision, the current plan the caller resolves against)."""

    def __init__(
        self, code: str, status: int = 409, detail: dict[str, Any] | None = None
    ) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.detail = detail or {}


@dataclass(frozen=True, slots=True)
class TaskEditResult:
    operation: str
    node_id: str
    project_key: str
    revision: int
    replayed: bool
    plan: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {
            "operation": self.operation,
            "node_id": self.node_id,
            "project_key": self.project_key,
            "revision": self.revision,
            "replayed": self.replayed,
            "plan": self.plan,
        }


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


def created_node_id(request_id: str) -> str:
    """The node id a create request mints: a pure function of its
    request id, so a retried create can only ever name the same row."""

    return "roadmap:task-" + hashlib.sha256(request_id.encode()).hexdigest()[:16]


def linear_description(scope: str | None, acceptance: str | None) -> str:
    """The description a Harness-CREATED Linear issue starts with (scope
    plus acceptance). Never sent to an issue that already existed."""

    parts = [scope.strip()] if scope and scope.strip() else []
    if acceptance and acceptance.strip():
        parts.append("## Acceptance\n\n" + acceptance.strip())
    return "\n\n".join(parts)


def link_validation_in(
    connection: sqlite3.Connection | Database, node_id: str, issue_id: str
) -> str:
    """The latest dashboard link validation of ``node_id`` -> ``issue_id``:
    ``"none"`` (linked outside the dashboard: importer, an issue Harness
    created), ``"pending"``, ``"valid"`` or ``"invalid"``."""

    rows = connection.execute(
        "SELECT state, request_json, response_json FROM external_effects "
        "WHERE adapter = 'linear' AND operation = ? AND target = ? "
        "ORDER BY rowid DESC",
        (LINEAR_TASK_LINK, node_id),
    ).fetchall()
    for row in rows:
        request = json.loads(row["request_json"])
        if request.get("issue_id") != issue_id:
            continue
        response = json.loads(row["response_json"] or "{}")
        state = str(row["state"])
        if state == "pending":
            return "pending"
        if state == "failed":
            return "invalid"
        if response.get("retired"):
            continue
        return "valid"
    return "none"


def enqueue_title_sync_in(
    connection: sqlite3.Connection,
    *,
    node_id: str,
    issue_id: str,
    revision: int,
    stamp: str,
) -> bool:
    """Journal the title projection of a LINKED task on the caller's
    transaction. Older pending syncs of the node are retired as
    superseded, so exactly one pending sync (the newest revision) can
    reach Linear. Nothing is journaled when the link failed validation
    (critique F1): that issue is not this task's and must not be written.
    A still-pending validation journals the sync, and the drain holds it
    until validation succeeds. Returns whether a sync was journaled."""

    if link_validation_in(connection, node_id, issue_id) == "invalid":
        return False
    for row in connection.execute(
        "SELECT effect_id FROM external_effects "
        "WHERE adapter = 'linear' AND operation = ? AND target = ? "
        "AND state = 'pending'",
        (LINEAR_TASK_SYNC, node_id),
    ).fetchall():
        # A live drain claim is kept: the superseded text may be in
        # flight, and the claim is what stops a newer sync starting
        # before it lands (``TaskLinearSync._claim``).
        connection.execute(
            "UPDATE external_effects SET state = 'completed', "
            "response_json = ?, updated_at = ? WHERE effect_id = ?",
            (
                _canonical({"retired": True, "reason": f"superseded by r{revision}"}),
                stamp,
                row["effect_id"],
            ),
        )
    title = connection.execute(
        "SELECT title FROM work_nodes WHERE node_id = ?", (node_id,)
    ).fetchone()["title"]
    request = {
        "node_id": node_id,
        "issue_id": issue_id,
        "revision": revision,
        "fields": ["title"],
        "input": {"title": str(title)},
    }
    connection.execute(
        "INSERT INTO external_effects(effect_id, adapter, operation, target, "
        "state, request_json, response_json, created_at, updated_at) "
        "VALUES (?, 'linear', ?, ?, 'pending', ?, NULL, ?, ?)",
        (
            f"linear-task:{node_id}:sync:r{revision}",
            LINEAR_TASK_SYNC,
            node_id,
            _canonical(request),
            stamp,
            stamp,
        ),
    )
    return True


# -- read side ---------------------------------------------------------------


def _effect_summary(row: sqlite3.Row) -> dict[str, Any]:
    try:
        request = json.loads(row["request_json"])
    except (TypeError, ValueError):
        request = {}
    response: dict[str, Any] = {}
    if row["response_json"] is not None:
        try:
            loaded = json.loads(row["response_json"])
        except (TypeError, ValueError):
            loaded = {}
        if isinstance(loaded, dict):
            response = loaded
    state = str(row["state"])
    attempts = int(response.get("attempts", 0) or 0)
    if state == "pending":
        status = "retrying" if attempts else "pending"
    elif state == "completed":
        status = "superseded" if response.get("retired") else "applied"
    elif state == "failed":
        status = "failed"
    else:
        status = "unknown"
    return {
        "effect_id": str(row["effect_id"]),
        "operation": str(row["operation"]),
        "status": status,
        "attempts": attempts,
        "error": response.get("error") or response.get("last_error"),
        "revision": request.get("revision"),
        "issue_id": request.get("issue_id") or response.get("identifier"),
        "updated_at": str(row["updated_at"]),
    }


def linear_state_in(
    connection: sqlite3.Connection | Database, node_id: str, issue_id: str | None
) -> dict[str, Any]:
    """The task's Linear synchronization facts, kept SEPARATE from its
    locally committed plan: whether it is local-only, the latest link
    validation, the latest planning-field sync, and any issue creation --
    each ``pending``/``retrying``/``applied``/``failed`` straight from its
    ``external_effects`` row, never inferred."""

    placeholders = ",".join("?" for _ in LINEAR_TASK_OPERATIONS)
    rows = connection.execute(
        "SELECT effect_id, operation, state, request_json, response_json, "
        "updated_at FROM external_effects WHERE adapter = 'linear' "
        f"AND operation IN ({placeholders}) AND target = ? ORDER BY rowid",
        (*LINEAR_TASK_OPERATIONS, node_id),
    ).fetchall()
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        summary = _effect_summary(row)
        if summary["status"] == "superseded":
            continue
        latest[summary["operation"]] = summary
    link = latest.get(LINEAR_TASK_LINK)
    if link is not None and link["issue_id"] != issue_id:
        link = None  # validation of a link that no longer stands
    sync = latest.get(LINEAR_TASK_SYNC)
    if sync is not None and sync["issue_id"] != issue_id:
        sync = None
    create = latest.get(LINEAR_TASK_CREATE)
    if create is not None and create["status"] == "applied" and issue_id is None:
        create = None  # created, then unlinked: the link is what matters
    if issue_id is None:
        link_state = (
            "creating"
            if create and create["status"] in ("pending", "retrying")
            else "unlinked"
        )
    elif link is None:
        link_state = "linked"
    elif link["status"] == "failed":
        link_state = "invalid"
    elif link["status"] == "applied":
        link_state = "valid"
    else:
        link_state = "validating"
    return {
        "issue_id": issue_id,
        "local_only": issue_id is None and link_state != "creating",
        "link_state": link_state,
        "link": link,
        "sync": sync,
        "create": create,
    }


def read_plan_in(
    connection: sqlite3.Connection | Database, node_id: str
) -> dict[str, Any] | None:
    """One roadmap task's committed plan: its planning fields, revision,
    parent, prerequisites and Linear synchronization facts."""

    row = connection.execute(
        "SELECT node_id, project_key, issue_id, title, deliverable, "
        "acceptance, plan_priority, milestone, state, plan_revision "
        "FROM work_nodes WHERE node_id = ?",
        (node_id,),
    ).fetchone()
    if row is None:
        return None
    parent = connection.execute(
        "SELECT to_node FROM work_edges WHERE from_node = ? AND kind = 'parent'",
        (node_id,),
    ).fetchone()
    prerequisites = [
        str(edge["from_node"])
        for edge in connection.execute(
            "SELECT from_node FROM work_edges WHERE to_node = ? "
            "AND kind = 'prerequisite' ORDER BY from_node",
            (node_id,),
        ).fetchall()
    ]
    binding = connection.execute(
        "SELECT execution_node FROM work_node_bindings WHERE node_id = ?",
        (node_id,),
    ).fetchone()
    issue_id = row["issue_id"]
    return {
        "node_id": node_id,
        "project_key": str(row["project_key"]),
        "revision": int(row["plan_revision"]),
        "title": str(row["title"]),
        "scope": row["deliverable"],
        "acceptance": row["acceptance"],
        "priority": row["plan_priority"],
        "milestone": row["milestone"],
        "state": str(row["state"]),
        "parent": None if parent is None else str(parent["to_node"]),
        "prerequisites": prerequisites,
        "bound_execution": None if binding is None else str(binding["execution_node"]),
        "linear": linear_state_in(connection, node_id, issue_id),
    }


def read_project_plans(
    database: Database, project_key: str
) -> dict[str, dict[str, Any]]:
    """Every roadmap task plan of ``project_key``, keyed by node id -- the
    read the live projection joins onto its task views."""

    rows = database.execute(
        "SELECT node_id FROM work_nodes WHERE project_key = ? ORDER BY node_id",
        (project_key,),
    ).fetchall()
    plans: dict[str, dict[str, Any]] = {}
    for row in rows:
        plan = read_plan_in(database, str(row["node_id"]))
        if plan is not None:
            plans[plan["node_id"]] = plan
    return plans


# -- validation helpers --------------------------------------------------------


def _request_id(value: str) -> str:
    if not isinstance(value, str) or _REQUEST_ID.fullmatch(value) is None:
        raise TaskEditRefused("invalid_request_id", 400)
    return value


def _text(field: str, value: Any) -> str | None:
    if value is None:
        if field == "title":
            raise TaskEditRefused("invalid_title", 400)
        return None
    if not isinstance(value, str):
        raise TaskEditRefused(f"invalid_{field}", 400)
    if field == "title":
        text = value.strip()
        if not text or len(text) > _MAX_TITLE or "\n" in text:
            raise TaskEditRefused("invalid_title", 400)
        return text
    limit = _MAX_MILESTONE if field == "milestone" else _MAX_TEXT
    if len(value) > limit or (field == "milestone" and "\n" in value):
        raise TaskEditRefused(f"invalid_{field}", 400)
    return value if value.strip() else None


def _priority(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 4:
        raise TaskEditRefused("invalid_priority", 400)
    return value


def _node_ref(value: Any, code: str = "unknown_reference") -> str:
    if not isinstance(value, str) or _NODE_REF.fullmatch(value) is None:
        raise TaskEditRefused(code, 400)
    return value


class TaskEditService:
    """Supported task create/edit/dependency/Linear-link operations for the
    dashboard. Stateless beyond its collaborators; safe to share."""

    def __init__(
        self,
        database: Database,
        *,
        events: EventStore | None = None,
        project_keys: Callable[[], Iterable[str]],
        now: Callable[[], datetime] | None = None,
        actor: str = "dashboard",
    ) -> None:
        self._database = database
        self._events = events or EventStore(database)
        self._project_keys = project_keys
        # INFRA-546: the receipt's actor; the dashboard is the default
        # caller, ``work add`` names itself.
        self._actor = actor
        self._now = now or (lambda: datetime.now(UTC))
        self._store = WorkGraphStore(database, events=self._events, now=self._now)

    # -- the idempotent envelope --------------------------------------------

    def _run(
        self,
        *,
        request_id: str,
        operation: str,
        request: dict[str, Any],
        apply: Callable[[sqlite3.Connection], tuple[str, str]],
    ) -> TaskEditResult:
        request_id = _request_id(request_id)
        digest = _digest({"operation": operation, "request": request})
        event_id = f"task-edit:{request_id}"
        with self._database.transaction() as connection:
            prior = connection.execute(
                "SELECT payload_json FROM events WHERE event_id = ?", (event_id,)
            ).fetchone()
            if prior is not None:
                payload = json.loads(prior["payload_json"])
                if payload.get("request_digest") != digest:
                    raise TaskEditRefused("request_id_reused", 409)
                plan = read_plan_in(connection, payload["node_id"]) or {}
                return TaskEditResult(
                    operation=operation,
                    node_id=payload["node_id"],
                    project_key=payload["project_key"],
                    revision=int(payload["revision"]),
                    replayed=True,
                    plan=plan,
                )
            node_id, project_key = apply(connection)
            plan = read_plan_in(connection, node_id)
            assert plan is not None
            self._events.append(
                connection,
                EventInput(
                    event_type="task.edited",
                    aggregate_type="work_node",
                    aggregate_id=node_id,
                    event_id=event_id,
                    actor=self._actor,
                    payload={
                        "operation": operation,
                        "request_id": request_id,
                        "request_digest": digest,
                        "node_id": node_id,
                        "project_key": project_key,
                        "revision": plan["revision"],
                    },
                ),
            )
        return TaskEditResult(
            operation=operation,
            node_id=node_id,
            project_key=project_key,
            revision=plan["revision"],
            replayed=False,
            plan=plan,
        )

    # -- shared checks ---------------------------------------------------------

    def _project(self, project_key: Any) -> str:
        if not isinstance(project_key, str) or project_key not in set(
            self._project_keys()
        ):
            raise TaskEditRefused("unknown_project", 404)
        return project_key

    def _editable(
        self, connection: sqlite3.Connection, node_id: Any, expected_revision: Any
    ) -> dict[str, Any]:
        node_id = _node_ref(node_id, "unknown_task")
        if not node_id.startswith("roadmap:"):
            # Issue and packet text is owned by Linear / the packet
            # ledger; only roadmap tasks carry an editable plan.
            raise TaskEditRefused("task_not_editable", 409)
        plan = read_plan_in(connection, node_id)
        if plan is None or plan["project_key"] not in set(self._project_keys()):
            raise TaskEditRefused("unknown_task", 404)
        if (
            isinstance(expected_revision, bool)
            or not isinstance(expected_revision, int)
            or expected_revision < 1
        ):
            raise TaskEditRefused("invalid_expected_revision", 400)
        if plan["revision"] != expected_revision:
            raise TaskEditRefused("stale_revision", 409, {"current": plan})
        return plan

    def _update(
        self,
        connection: sqlite3.Connection,
        plan: dict[str, Any],
        fields: Mapping[str, Any],
        reason: str,
    ) -> int:
        try:
            return self._store.update_plan_in(
                connection,
                node_id=plan["node_id"],
                expected_revision=plan["revision"],
                fields=fields,
                reason=reason,
            )
        except PlanRevisionConflict:  # pragma: no cover - checked in _editable
            raise TaskEditRefused("stale_revision", 409) from None

    def resolve_reference(self, project_key: str, ref: Any) -> str:
        """INFRA-546: :meth:`_resolve_task` as a read-only pre-check, so a
        compound caller can refuse an unknown reference before its first
        write. Raises the same typed ``unknown_reference`` refusal."""

        return self._resolve_task(self._database, project_key, ref)

    def _resolve_task(
        self, connection: sqlite3.Connection | Database, project_key: str, ref: Any
    ) -> str:
        """An existing task of THIS project named by its node id, or a
        typed ``unknown_reference`` refusal (never a dangling edge)."""

        node_id = _node_ref(ref)
        kind, _, ident = node_id.partition(":")
        if kind == "roadmap":
            sql = "SELECT 1 FROM work_nodes WHERE node_id = ? AND project_key = ?"
            key = node_id
        elif kind == "issue":
            sql = "SELECT 1 FROM admitted_issues WHERE issue_id = ? AND project_key = ?"
            key = ident
        else:
            sql = (
                "SELECT 1 FROM subagent_packets WHERE packet_id = ? AND project_key = ?"
            )
            key = ident
        if connection.execute(sql, (key, project_key)).fetchone() is None:
            raise TaskEditRefused("unknown_reference", 409, {"reference": node_id})
        return node_id

    @staticmethod
    def _canonical_map(connection: sqlite3.Connection) -> dict[str, str]:
        """roadmap alias -> its execution node, so a cycle through an alias
        and its bound issue is seen as the cycle the graph will show."""

        return {
            str(row["node_id"]): str(row["execution_node"])
            for row in connection.execute(
                "SELECT node_id, execution_node FROM work_node_bindings"
            ).fetchall()
        }

    def _reaches(
        self,
        connection: sqlite3.Connection,
        *,
        kind: str,
        start: str,
        goal: str,
        project_key: str,
    ) -> bool:
        canonical = self._canonical_map(connection)
        adjacency: dict[str, set[str]] = {}
        for edge in connection.execute(
            "SELECT from_node, to_node FROM work_edges WHERE kind = ? "
            "AND project_key = ?",
            (kind, project_key),
        ).fetchall():
            source = canonical.get(str(edge["from_node"]), str(edge["from_node"]))
            target = canonical.get(str(edge["to_node"]), str(edge["to_node"]))
            adjacency.setdefault(source, set()).add(target)
        start = canonical.get(start, start)
        goal = canonical.get(goal, goal)
        seen: set[str] = set()
        frontier = [start]
        while frontier:
            current = frontier.pop()
            if current == goal:
                return True
            if current in seen:
                continue
            seen.add(current)
            frontier.extend(adjacency.get(current, ()))
        return False

    def _set_parent_in(
        self,
        connection: sqlite3.Connection,
        *,
        node_id: str,
        project_key: str,
        parent: str | None,
    ) -> None:
        existing = connection.execute(
            "SELECT to_node FROM work_edges WHERE from_node = ? AND kind = 'parent'",
            (node_id,),
        ).fetchone()
        if existing is not None:
            self._store.remove_edge_in(
                connection,
                from_node=node_id,
                to_node=str(existing["to_node"]),
                kind="parent",
            )
        if parent is None:
            return
        # Parent edges point child -> parent; a parent chain that already
        # climbs back to this node would make the task its own ancestor.
        if parent == node_id or self._reaches(
            connection,
            kind="parent",
            start=parent,
            goal=node_id,
            project_key=project_key,
        ):
            raise TaskEditRefused("parent_cycle", 409, {"reference": parent})
        self._store.upsert_edge_in(
            connection,
            from_node=node_id,
            to_node=parent,
            project_key=project_key,
            kind="parent",
        )

    def _enqueue_sync_in(
        self,
        connection: sqlite3.Connection,
        plan_before: dict[str, Any],
        changed: set[str],
        revision: int,
    ) -> None:
        """A linked task's title edit journals its Linear projection in
        the same transaction (see :func:`enqueue_title_sync_in`)."""

        issue_id = plan_before["linear"]["issue_id"]
        if issue_id is None or not changed & _SYNCED_FIELDS:
            return
        enqueue_title_sync_in(
            connection,
            node_id=plan_before["node_id"],
            issue_id=issue_id,
            revision=revision,
            stamp=self._now().isoformat(),
        )

    def _insert_effect(
        self,
        connection: sqlite3.Connection,
        effect_id: str,
        operation: str,
        target: str,
        request: dict[str, Any],
    ) -> None:
        stamp = self._now().isoformat()
        connection.execute(
            "INSERT INTO external_effects(effect_id, adapter, operation, target, "
            "state, request_json, response_json, created_at, updated_at) "
            "VALUES (?, 'linear', ?, ?, 'pending', ?, NULL, ?, ?)",
            (effect_id, operation, target, _canonical(request), stamp, stamp),
        )

    def _retire_pending_in(
        self, connection: sqlite3.Connection, node_id: str, reason: str
    ) -> None:
        placeholders = ",".join("?" for _ in LINEAR_TASK_OPERATIONS)
        connection.execute(
            "UPDATE external_effects SET state = 'completed', response_json = ?, "
            "updated_at = ? "
            f"WHERE adapter = 'linear' AND operation IN ({placeholders}) "
            "AND target = ? AND state IN ('pending', 'failed')",
            (
                _canonical({"retired": True, "reason": reason}),
                self._now().isoformat(),
                *LINEAR_TASK_OPERATIONS,
                node_id,
            ),
        )

    # -- operations ------------------------------------------------------------

    def create_task(
        self,
        *,
        request_id: str,
        project_key: str,
        title: Any,
        scope: Any = None,
        acceptance: Any = None,
        priority: Any = None,
        milestone: Any = None,
        parent: Any = None,
    ) -> TaskEditResult:
        """Create a local-only task, or a subtask when ``parent`` names an
        existing task of the project (the SAME task type; parentage is a
        ``kind='parent'`` edge, never a prerequisite)."""

        project_key = self._project(project_key)
        values = {
            "title": _text("title", title),
            "scope": _text("scope", scope),
            "acceptance": _text("acceptance", acceptance),
            "milestone": _text("milestone", milestone),
            "priority": _priority(priority),
        }
        request = {"project_key": project_key, "parent": parent, **values}
        node_id = created_node_id(_request_id(request_id))

        def apply(connection: sqlite3.Connection) -> tuple[str, str]:
            if (
                connection.execute(
                    "SELECT 1 FROM work_nodes WHERE node_id = ?", (node_id,)
                ).fetchone()
                is not None
            ):  # pragma: no cover - receipt replays first
                raise TaskEditRefused("request_id_reused", 409)
            parent_id = (
                None
                if parent is None
                else self._resolve_task(connection, project_key, parent)
            )
            self._store.upsert_node_in(
                connection,
                node_id=node_id,
                project_key=project_key,
                title=values["title"],
                deliverable=values["scope"],
            )
            extras = {
                column: values[field]
                for field, column in (
                    ("acceptance", "acceptance"),
                    ("priority", "plan_priority"),
                    ("milestone", "milestone"),
                )
                if values[field] is not None
            }
            if extras:
                self._store.update_plan_in(
                    connection,
                    node_id=node_id,
                    expected_revision=1,
                    fields=extras,
                    reason="create",
                )
            if parent_id is not None:
                self._set_parent_in(
                    connection,
                    node_id=node_id,
                    project_key=project_key,
                    parent=parent_id,
                )
            return node_id, project_key

        return self._run(
            request_id=request_id, operation="create", request=request, apply=apply
        )

    def edit_task(
        self,
        *,
        request_id: str,
        node_id: Any,
        expected_revision: Any,
        changes: Mapping[str, Any],
    ) -> TaskEditResult:
        """Change title/scope/acceptance/milestone/priority/parent of one
        roadmap task under ``expected_revision``."""

        allowed = set(TEXT_FIELDS) | {"priority", "parent"}
        if not isinstance(changes, Mapping) or not changes or set(changes) - allowed:
            raise TaskEditRefused("invalid_changes", 400)
        normalized: dict[str, Any] = {}
        for field, value in changes.items():
            if field == "priority":
                normalized[field] = _priority(value)
            elif field == "parent":
                normalized[field] = None if value is None else _node_ref(value)
            else:
                normalized[field] = _text(field, value)
        request = {
            "node_id": node_id,
            "expected_revision": expected_revision,
            "changes": normalized,
        }

        def apply(connection: sqlite3.Connection) -> tuple[str, str]:
            plan = self._editable(connection, node_id, expected_revision)
            project_key = plan["project_key"]
            columns: dict[str, Any] = {}
            changed: set[str] = set()
            for field, value in normalized.items():
                if field == "parent":
                    continue
                column = "plan_priority" if field == "priority" else TEXT_FIELDS[field]
                current = plan["priority"] if field == "priority" else plan[field]
                if value != current:
                    columns[column] = value
                    changed.add(field)
            if "parent" in normalized and normalized["parent"] != plan["parent"]:
                parent = normalized["parent"]
                if parent is not None:
                    parent = self._resolve_task(connection, project_key, parent)
                self._set_parent_in(
                    connection,
                    node_id=plan["node_id"],
                    project_key=project_key,
                    parent=parent,
                )
                changed.add("parent")
            if not changed:
                # Nothing differs from the committed plan: acknowledge
                # without bumping, so an idle blur never manufactures a
                # conflict for a concurrent editor.
                return plan["node_id"], project_key
            revision = self._update(connection, plan, columns, "edit")
            self._enqueue_sync_in(connection, plan, changed, revision)
            return plan["node_id"], project_key

        return self._run(
            request_id=request_id, operation="edit", request=request, apply=apply
        )

    def set_dependency(
        self,
        *,
        request_id: str,
        node_id: Any,
        expected_revision: Any,
        prerequisite: Any,
        present: bool,
    ) -> TaskEditResult:
        """Add (``present=True``) or remove a ``kind='prerequisite'`` edge
        ``prerequisite -> node_id``. Adding refuses an unknown reference or
        any edge that would close a cycle, with zero writes."""

        if not isinstance(present, bool):
            raise TaskEditRefused("invalid_changes", 400)
        request = {
            "node_id": node_id,
            "expected_revision": expected_revision,
            "prerequisite": prerequisite,
            "present": present,
        }

        def apply(connection: sqlite3.Connection) -> tuple[str, str]:
            plan = self._editable(connection, node_id, expected_revision)
            project_key = plan["project_key"]
            prereq = _node_ref(prerequisite)
            if present:
                prereq = self._resolve_task(connection, project_key, prereq)
                if prereq in plan["prerequisites"]:
                    return plan["node_id"], project_key
                if prereq == plan["node_id"] or self._reaches(
                    connection,
                    kind="prerequisite",
                    start=plan["node_id"],
                    goal=prereq,
                    project_key=project_key,
                ):
                    raise TaskEditRefused(
                        "dependency_cycle", 409, {"reference": prereq}
                    )
                self._store.upsert_edge_in(
                    connection,
                    from_node=prereq,
                    to_node=plan["node_id"],
                    project_key=project_key,
                    kind="prerequisite",
                )
            else:
                if prereq not in plan["prerequisites"]:
                    return plan["node_id"], project_key
                self._store.remove_edge_in(
                    connection,
                    from_node=prereq,
                    to_node=plan["node_id"],
                    kind="prerequisite",
                )
            self._update(connection, plan, {}, "dependency")
            return plan["node_id"], project_key

        return self._run(
            request_id=request_id,
            operation="dependency",
            request=request,
            apply=apply,
        )

    def link_linear(
        self,
        *,
        request_id: str,
        node_id: Any,
        expected_revision: Any,
        issue_id: Any,
    ) -> TaskEditResult:
        """Link a local task to an existing Linear issue. The link commits
        locally with a pending ``task_link`` validation effect; the drain
        records the validation result (``valid`` or ``invalid``)."""

        if (
            not isinstance(issue_id, str)
            or _LINEAR_ISSUE_ID.fullmatch(issue_id) is None
        ):
            raise TaskEditRefused("invalid_linear_issue_id", 400)
        request = {
            "node_id": node_id,
            "expected_revision": expected_revision,
            "issue_id": issue_id,
        }

        def apply(connection: sqlite3.Connection) -> tuple[str, str]:
            plan = self._link_checks(connection, node_id, expected_revision)
            project_key = plan["project_key"]
            if plan["linear"]["issue_id"] is not None:
                raise TaskEditRefused("already_linked", 409)
            if self._create_pending(connection, plan["node_id"]):
                raise TaskEditRefused("linear_create_pending", 409)
            if (
                connection.execute(
                    "SELECT 1 FROM work_nodes WHERE project_key = ? AND issue_id = ?",
                    (project_key, issue_id),
                ).fetchone()
                is not None
            ):
                raise TaskEditRefused("issue_already_linked", 409)
            revision = self._update(connection, plan, {"issue_id": issue_id}, "link")
            self._insert_effect(
                connection,
                f"linear-task:{plan['node_id']}:link:{issue_id}:r{revision}",
                LINEAR_TASK_LINK,
                plan["node_id"],
                {
                    "node_id": plan["node_id"],
                    "issue_id": issue_id,
                    "revision": revision,
                },
            )
            return plan["node_id"], project_key

        return self._run(
            request_id=request_id, operation="link", request=request, apply=apply
        )

    def unlink_linear(
        self, *, request_id: str, node_id: Any, expected_revision: Any
    ) -> TaskEditResult:
        """Drop the task's Linear link locally. Nothing is deleted in
        Linear; pending link/sync effects for the node are retired."""

        request = {"node_id": node_id, "expected_revision": expected_revision}

        def apply(connection: sqlite3.Connection) -> tuple[str, str]:
            plan = self._link_checks(connection, node_id, expected_revision)
            if plan["linear"]["issue_id"] is None:
                raise TaskEditRefused("not_linked", 409)
            self._update(connection, plan, {"issue_id": None}, "unlink")
            self._retire_pending_in(connection, plan["node_id"], "unlinked")
            return plan["node_id"], plan["project_key"]

        return self._run(
            request_id=request_id, operation="unlink", request=request, apply=apply
        )

    def create_linear_issue(
        self, *, request_id: str, node_id: Any, expected_revision: Any
    ) -> TaskEditResult:
        """Request a Linear issue for a local-only task. Commits a pending
        ``task_issue_create`` effect carrying a fresh UUID v4 the drain
        sends as the Linear issue id (so a lost response is adopted, never
        duplicated); the drain creates or adopts the issue and links it.
        At most one create is pending per task."""

        request = {"node_id": node_id, "expected_revision": expected_revision}

        def apply(connection: sqlite3.Connection) -> tuple[str, str]:
            plan = self._link_checks(connection, node_id, expected_revision)
            if plan["linear"]["issue_id"] is not None:
                raise TaskEditRefused("already_linked", 409)
            if self._create_pending(connection, plan["node_id"]):
                raise TaskEditRefused("linear_create_pending", 409)
            revision = self._update(connection, plan, {}, "create_issue")
            # Critique F3/F5: every create request mints its OWN effect and
            # its own UUID v4 (Linear's documented ``IssueCreateInput.id``
            # format), fixed in the journaled request so every retry of
            # THIS effect sends the same id -- and a later create after an
            # unlink can never re-arm an old effect or re-link its issue.
            self._insert_effect(
                connection,
                f"linear-task:{plan['node_id']}:create:{_request_id(request_id)}",
                LINEAR_TASK_CREATE,
                plan["node_id"],
                {
                    "node_id": plan["node_id"],
                    "project_key": plan["project_key"],
                    "revision": revision,
                    "issue_uuid": str(uuid.uuid4()),
                },
            )
            return plan["node_id"], plan["project_key"]

        return self._run(
            request_id=request_id,
            operation="create_issue",
            request=request,
            apply=apply,
        )

    @staticmethod
    def _create_pending(connection: sqlite3.Connection, node_id: str) -> bool:
        return (
            connection.execute(
                "SELECT 1 FROM external_effects WHERE adapter = 'linear' "
                "AND operation = ? AND target = ? AND state = 'pending'",
                (LINEAR_TASK_CREATE, node_id),
            ).fetchone()
            is not None
        )

    def _link_checks(
        self, connection: sqlite3.Connection, node_id: Any, expected_revision: Any
    ) -> dict[str, Any]:
        plan = self._editable(connection, node_id, expected_revision)
        if plan["bound_execution"] is not None:
            # The link is part of a bound node's scope hash: moving it
            # would silently strand the running execution's binding.
            raise TaskEditRefused("task_bound_to_execution", 409)
        if plan["state"] in _TERMINAL_STATES:
            raise TaskEditRefused("task_terminal", 409)
        return plan
