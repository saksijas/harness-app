"""Drain pending Linear planning effects for dashboard-edited tasks (INFRA-352).

:mod:`task_edits` journals one pending ``external_effects`` row (adapter
``linear``) with the local edit that owes it: ``task_link`` (validate a
link), ``task_sync`` (project title/description) or ``task_issue_create``
(create and link an issue). INFRA-604 adds ``decision_comment`` (target
``decision:<id>``): the Linear comment a seat decision request owes,
posted under a stable comment id so a replay never posts it twice.
This drain is the only thing that crosses
the network for them, through the SAME transport the workflow projection
uses and an execution claim of the same compare-and-set shape as
:meth:`ExternalEffectStore.claim`, exclusive per task node.

Review contract (docs/review-contract.md section 1):

* **Entry point.** ``POST /dashboard/api/tasks/linear-sync`` (the
  dashboard's automatic follow-up after a save, and its Retry control)
  calls :meth:`TaskLinearSync.run`.
* **State change.** Per effect: claim (own short transaction) -> one
  Linear call -> one transaction that completes the effect and, for an
  issue create, links the node (``plan_revision`` + 1) with a
  ``task.linear_issue_linked`` event. A transport failure leaves the row
  ``pending`` with ``attempts``/``last_error`` recorded (shown as
  ``retrying``); a validation failure (unknown issue, other team) is
  terminal ``failed``.
* **Identity.** The effect id and its request are fixed when journaled;
  an issue create sends the effect's stable UUID as the Linear issue id.
* **Retry and recovery.** Replaying a completed effect is a no-op (it is
  no longer ``pending``). A crash after the Linear write but before the
  local completion re-runs the same idempotent write (``task_sync`` sets
  values; a create is refused by Linear for the reused id and adopted by
  that id). A competing drain loses the claim and leaves the row as found.
* **Refusal.** A sync whose node was unlinked or relinked since it was
  journaled is retired (``completed`` with ``retired``), never applied to
  the wrong issue.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.linear import (
    CLAIM_TTL_SECONDS,
    LinearGraphQLTransport,
    LinearIssueMissing,
    LinearRequestRejected,
    LinearTransport,
    create_linear_comment,
    create_linear_issue,
    read_linear_issue,
    update_linear_issue_text,
)
from hermes_orchestrator.task_edits import (
    LINEAR_DECISION_COMMENT,
    LINEAR_TASK_CREATE,
    LINEAR_TASK_LINK,
    LINEAR_TASK_OPERATIONS,
    LINEAR_TASK_SYNC,
    enqueue_title_sync_in,
    linear_description,
    link_validation_in,
)


@dataclass(frozen=True, slots=True)
class SyncOutcome:
    effect_id: str
    operation: str
    node_id: str
    status: str  # applied | failed | retrying | retired | busy | waiting
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "effect_id": self.effect_id,
            "operation": self.operation,
            "node_id": self.node_id,
            "status": self.status,
            "error": self.error,
        }


#: Unattended retry backoff after a transport failure: 30 s doubling per
#: attempt, capped at 30 minutes (the daemon drain honors it; an explicit
#: dashboard/CLI retry does not).
BACKOFF_BASE_SECONDS = 30.0
BACKOFF_MAX_SECONDS = 1800.0


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


class TaskLinearSync:
    def __init__(
        self,
        database: Database,
        *,
        transport: LinearTransport,
        team_id_for_project: Callable[[str], str | None],
        events: EventStore | None = None,
        owner: str | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._database = database
        self._transport = transport
        self._team_id_for_project = team_id_for_project
        self._events = events or EventStore(database)
        self._owner = owner or f"task-linear-sync:{uuid.uuid4().hex}"
        self._now = now or (lambda: datetime.now(UTC))

    def pending(
        self, node_id: str | None = None, *, honor_backoff: bool = False
    ) -> list[sqlite3.Row]:
        """Owed effects, least recently attempted first (``updated_at``
        moves on every claim, attempt and wait), so an effect that keeps
        failing or waiting goes to the back and can never hold the head of
        the queue. ``honor_backoff`` (the unattended daemon drain) also
        skips an effect whose last transport failure is too recent; an
        explicit per-task retry always tries."""

        placeholders = ",".join("?" for _ in LINEAR_TASK_OPERATIONS)
        sql = (
            "SELECT effect_id, operation, target, request_json, response_json, "
            "updated_at FROM external_effects WHERE adapter = 'linear' "
            f"AND operation IN ({placeholders}) AND state = 'pending'"
        )
        args: list[Any] = list(LINEAR_TASK_OPERATIONS)
        if node_id is not None:
            sql += " AND target = ?"
            args.append(node_id)
        rows = self._database.execute(
            sql + " ORDER BY updated_at, rowid", args
        ).fetchall()
        if not honor_backoff:
            return rows
        now = self._now()
        return [row for row in rows if not self._backing_off(row, now)]

    @staticmethod
    def _backing_off(row: sqlite3.Row, now: datetime) -> bool:
        try:
            attempts = int(json.loads(row["response_json"] or "{}").get("attempts", 0))
            last = datetime.fromisoformat(str(row["updated_at"]))
        except (TypeError, ValueError):
            return False
        if attempts <= 0:
            return False
        delay = min(BACKOFF_BASE_SECONDS * 2 ** (attempts - 1), BACKOFF_MAX_SECONDS)
        return now < last + timedelta(seconds=delay)

    async def run(
        self,
        node_id: str | None = None,
        *,
        limit: int = 20,
        deadline_seconds: float | None = None,
        honor_backoff: bool = False,
    ) -> list[SyncOutcome]:
        """Drain up to ``limit`` owed effects. ``deadline_seconds`` bounds
        the whole call: an effect still in flight at the deadline is
        cancelled (its claim released, the row left pending for the next
        drain -- every effect is idempotent to repeat) and the rest wait."""

        outcomes: list[SyncOutcome] = []
        loop = asyncio.get_running_loop()
        stop_at = None if deadline_seconds is None else loop.time() + deadline_seconds
        for row in self.pending(node_id, honor_backoff=honor_backoff)[:limit]:
            if stop_at is None:
                outcomes.append(await self._run_one(row))
                continue
            remaining = stop_at - loop.time()
            if remaining <= 0:
                break
            try:
                outcomes.append(
                    await asyncio.wait_for(self._run_one(row), timeout=remaining)
                )
            except TimeoutError:
                break
        return outcomes

    async def _run_one(self, row: sqlite3.Row) -> SyncOutcome:
        effect_id = str(row["effect_id"])
        operation = str(row["operation"])
        node_id = str(row["target"])
        request = json.loads(row["request_json"])
        if not self._claim(effect_id, node_id):
            return SyncOutcome(effect_id, operation, node_id, "busy")
        try:
            if operation == LINEAR_TASK_LINK:
                return await self._link(effect_id, node_id, request)
            if operation == LINEAR_TASK_SYNC:
                return await self._sync(effect_id, node_id, request)
            if operation == LINEAR_DECISION_COMMENT:
                return await self._comment(effect_id, node_id, request)
            return await self._create(effect_id, node_id, request)
        except LinearIssueMissing:
            self._finish(effect_id, "failed", {"error": "issue_not_found"}, node_id)
            return SyncOutcome(
                effect_id, operation, node_id, "failed", "issue_not_found"
            )
        except LinearRequestRejected:
            self._finish(effect_id, "failed", {"error": "linear_rejected"}, node_id)
            return SyncOutcome(
                effect_id, operation, node_id, "failed", "linear_rejected"
            )
        except Exception as error:  # transport/Linear failure: retry later
            code = f"transport_error:{type(error).__name__}"
            self._record_attempt(effect_id, row, code)
            return SyncOutcome(effect_id, operation, node_id, "retrying", code)
        finally:
            self._release(effect_id)

    # -- the per-TASK execution claim ------------------------------------------

    def _claim(self, effect_id: str, node_id: str) -> bool:
        """Take the execution claim for one effect, exclusive per TASK.

        The same compare-and-set shape as
        :meth:`ExternalEffectStore.claim` (own short transaction, never
        held across the network call, a lapsed claim is re-claimable),
        keyed on the task node instead of the Linear issue: while any
        planning effect of this node is in flight -- including one a
        newer edit has since superseded (retiring keeps its claim) -- no
        other drain may start one, so an older text can never reach
        Linear after a newer one.
        """

        moment = self._now()
        stamp = moment.isoformat()
        expires_at = (moment + timedelta(seconds=CLAIM_TTL_SECONDS)).isoformat()
        placeholders = ",".join("?" for _ in LINEAR_TASK_OPERATIONS)
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE external_effects SET claim_owner = ?, "
                "claim_expires_at = ?, updated_at = ? "
                "WHERE effect_id = ? AND state = 'pending' "
                "AND (claim_owner IS NULL OR claim_expires_at IS NULL "
                "     OR claim_expires_at <= ?) "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM external_effects other "
                "  WHERE other.adapter = 'linear' "
                f"    AND other.operation IN ({placeholders}) "
                "    AND other.target = ? AND other.effect_id <> ? "
                "    AND other.claim_owner IS NOT NULL "
                "    AND other.claim_expires_at > ?)",
                (
                    self._owner,
                    expires_at,
                    stamp,
                    effect_id,
                    stamp,
                    *LINEAR_TASK_OPERATIONS,
                    node_id,
                    effect_id,
                    stamp,
                ),
            )
            return cursor.rowcount == 1

    def _release(self, effect_id: str) -> None:
        """Drop this drain's claim whatever state the row reached (a
        superseded row keeps its claim until its in-flight call ends)."""

        with self._database.transaction() as connection:
            connection.execute(
                "UPDATE external_effects SET claim_owner = NULL, "
                "claim_expires_at = NULL WHERE effect_id = ? AND claim_owner = ?",
                (effect_id, self._owner),
            )

    # -- per operation ----------------------------------------------------------

    def _node(self, node_id: str) -> sqlite3.Row | None:
        return self._database.execute(
            "SELECT project_key, issue_id, title, deliverable, acceptance, "
            "plan_revision, plan_priority FROM work_nodes WHERE node_id = ?",
            (node_id,),
        ).fetchone()

    async def _link(
        self, effect_id: str, node_id: str, request: Mapping[str, Any]
    ) -> SyncOutcome:
        node = self._node(node_id)
        if node is None or node["issue_id"] != request["issue_id"]:
            self._finish(
                effect_id,
                "completed",
                {"retired": True, "reason": "relinked"},
                node_id,
            )
            return SyncOutcome(effect_id, LINEAR_TASK_LINK, node_id, "retired")
        issue = await read_linear_issue(self._transport, str(request["issue_id"]))
        team_id = self._team_id_for_project(str(node["project_key"]))
        if team_id is not None and issue.team_id != team_id:
            self._finish(effect_id, "failed", {"error": "issue_in_other_team"}, node_id)
            return SyncOutcome(
                effect_id, LINEAR_TASK_LINK, node_id, "failed", "issue_in_other_team"
            )
        self._finish(
            effect_id,
            "completed",
            {
                "validated": True,
                "linear_id": issue.linear_id,
                "identifier": issue.issue_id,
            },
            node_id,
        )
        return SyncOutcome(effect_id, LINEAR_TASK_LINK, node_id, "applied")

    async def _sync(
        self, effect_id: str, node_id: str, request: Mapping[str, Any]
    ) -> SyncOutcome:
        node = self._node(node_id)
        if node is None or node["issue_id"] != request["issue_id"]:
            self._finish(
                effect_id,
                "completed",
                {"retired": True, "reason": "unlinked"},
                node_id,
            )
            return SyncOutcome(effect_id, LINEAR_TASK_SYNC, node_id, "retired")
        # Critique F1: only an issue whose dashboard link validated (or
        # that was linked outside the dashboard) is ever written. A failed
        # validation retires the sync; a pending one holds it untouched.
        validation = link_validation_in(
            self._database, node_id, str(request["issue_id"])
        )
        if validation == "invalid":
            self._finish(
                effect_id,
                "completed",
                {"retired": True, "reason": "link_invalid"},
                node_id,
            )
            return SyncOutcome(effect_id, LINEAR_TASK_SYNC, node_id, "retired")
        if validation == "pending":
            # Moves to the back of the queue (the claim stamped
            # ``updated_at``), untouched otherwise and journaling nothing.
            return SyncOutcome(effect_id, LINEAR_TASK_SYNC, node_id, "waiting")
        issue = await read_linear_issue(self._transport, str(request["issue_id"]))
        await update_linear_issue_text(
            self._transport, issue.linear_id, dict(request["input"])
        )
        self._finish(
            effect_id,
            "completed",
            {"applied": sorted(request["input"]), "linear_id": issue.linear_id},
            node_id,
        )
        return SyncOutcome(effect_id, LINEAR_TASK_SYNC, node_id, "applied")

    async def _create(
        self, effect_id: str, node_id: str, request: Mapping[str, Any]
    ) -> SyncOutcome:
        node = self._node(node_id)
        if node is None or node["issue_id"] is not None:
            self._finish(
                effect_id, "completed", {"retired": True, "reason": "linked"}, node_id
            )
            return SyncOutcome(effect_id, LINEAR_TASK_CREATE, node_id, "retired")
        team_id = self._team_id_for_project(str(node["project_key"]))
        if team_id is None:
            self._finish(effect_id, "failed", {"error": "no_linear_team"}, node_id)
            return SyncOutcome(
                effect_id, LINEAR_TASK_CREATE, node_id, "failed", "no_linear_team"
            )
        sent_title = str(node["title"])
        read_revision = int(node["plan_revision"])
        linear_id, identifier = await create_linear_issue(
            self._transport,
            issue_uuid=str(request["issue_uuid"]),
            team_id=team_id,
            title=sent_title,
            description=linear_description(node["deliverable"], node["acceptance"]),
            # INFRA-546 correction db8ffa36 packet 3: the task's own
            # priority reaches Linear (work add --priority, dashboard).
            priority=(
                None
                if node["plan_priority"] is None
                else int(node["plan_priority"])
            ),
        )
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            current = connection.execute(
                "SELECT title, plan_revision FROM work_nodes WHERE node_id = ?",
                (node_id,),
            ).fetchone()
            linked = connection.execute(
                "UPDATE work_nodes SET issue_id = ?, "
                "plan_revision = plan_revision + 1, updated_at = ? "
                "WHERE node_id = ? AND issue_id IS NULL",
                (identifier, stamp, node_id),
            ).rowcount
            if (
                linked
                and current is not None
                and int(current["plan_revision"]) > read_revision
                and str(current["title"]) != sent_title
            ):
                # Critique F4: the task was edited while the create was in
                # flight (it was unlinked then, so no sync was journaled).
                # The newer title follows in the same transaction as the
                # link, so Linear converges on it.
                enqueue_title_sync_in(
                    connection,
                    node_id=node_id,
                    issue_id=identifier,
                    revision=int(current["plan_revision"]) + 1,
                    stamp=stamp,
                )
            if self._complete_in(
                connection,
                effect_id,
                "completed",
                {
                    "linear_id": linear_id,
                    "identifier": identifier,
                    "linked": bool(linked),
                },
            ):
                self._journal_in(connection, node_id, effect_id, "completed")
            if linked:
                self._events.append(
                    connection,
                    EventInput(
                        event_type="task.linear_issue_linked",
                        aggregate_type="work_node",
                        aggregate_id=node_id,
                        payload={
                            "node_id": node_id,
                            "project_key": str(node["project_key"]),
                            "issue_id": identifier,
                            "effect_id": effect_id,
                        },
                    ),
                )
        return SyncOutcome(effect_id, LINEAR_TASK_CREATE, node_id, "applied")

    async def _comment(
        self, effect_id: str, target: str, request: Mapping[str, Any]
    ) -> SyncOutcome:
        """INFRA-604: post a seat decision request's Linear comment.

        ``target`` is ``decision:<decision_id>`` (claims serialize per
        decision). The comment body was rendered from the decision record
        when the effect was journaled, and the comment carries the
        effect's stable ``comment_uuid``, so a crash after Linear accepted
        it re-runs into a refusal that adopts the same comment -- the
        comment is posted exactly once however often the drain replays.
        """

        issue = await read_linear_issue(self._transport, str(request["issue_id"]))
        comment_id = await create_linear_comment(
            self._transport,
            comment_uuid=str(request["comment_uuid"]),
            issue_linear_id=issue.linear_id,
            body=str(request["body"]),
        )
        with self._database.transaction() as connection:
            if self._complete_in(
                connection,
                effect_id,
                "completed",
                {"comment_id": comment_id, "linear_id": issue.linear_id},
            ):
                self._events.append(
                    connection,
                    EventInput(
                        event_type="decision_request.comment_posted",
                        aggregate_type="operator_decision",
                        aggregate_id=str(request["decision_id"]),
                        payload={
                            "decision_id": str(request["decision_id"]),
                            "issue_id": str(request["issue_id"]),
                            "effect_id": effect_id,
                            "comment_id": comment_id,
                        },
                    ),
                )
        return SyncOutcome(effect_id, LINEAR_DECISION_COMMENT, target, "applied")

    # -- journal writes ---------------------------------------------------------

    def _complete_in(
        self,
        connection: sqlite3.Connection,
        effect_id: str,
        state: str,
        response: Mapping[str, Any],
    ) -> bool:
        cursor = connection.execute(
            "UPDATE external_effects SET state = ?, response_json = ?, "
            "updated_at = ?, claim_owner = NULL, claim_expires_at = NULL "
            "WHERE effect_id = ? AND state = 'pending'",
            (state, _canonical(dict(response)), self._now().isoformat(), effect_id),
        )
        return cursor.rowcount == 1

    def _finish(
        self,
        effect_id: str,
        state: str,
        response: Mapping[str, Any],
        node_id: str,
    ) -> None:
        with self._database.transaction() as connection:
            if self._complete_in(connection, effect_id, state, response):
                self._journal_in(connection, node_id, effect_id, state)

    def _journal_in(
        self,
        connection: sqlite3.Connection,
        node_id: str,
        effect_id: str,
        status: str,
    ) -> None:
        """One ``task.linear_sync_recorded`` event per recorded outcome, so
        the projection's change cursor names the task whose Linear state
        changed (``work_node`` aggregate, like every other task write)."""

        row = connection.execute(
            "SELECT project_key FROM work_nodes WHERE node_id = ?", (node_id,)
        ).fetchone()
        if row is None:
            return
        self._events.append(
            connection,
            EventInput(
                event_type="task.linear_sync_recorded",
                aggregate_type="work_node",
                aggregate_id=node_id,
                payload={
                    "node_id": node_id,
                    "project_key": str(row["project_key"]),
                    "effect_id": effect_id,
                    "status": status,
                },
            ),
        )

    def _record_attempt(self, effect_id: str, row: sqlite3.Row, error: str) -> None:
        try:
            previous = json.loads(row["response_json"] or "{}")
        except (TypeError, ValueError):
            previous = {}
        attempts = int(previous.get("attempts", 0) or 0) + 1
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE external_effects SET response_json = ?, updated_at = ? "
                "WHERE effect_id = ? AND state = 'pending'",
                (
                    _canonical({"attempts": attempts, "last_error": error}),
                    self._now().isoformat(),
                    effect_id,
                ),
            )
            # One event on the transition into ``retrying``; later retries
            # update the row (attempts, last error) without journaling, so
            # a long outage never floods the event journal.
            if cursor.rowcount == 1 and attempts == 1:
                self._journal_in(connection, str(row["target"]), effect_id, "retrying")


def pending_count(
    database: Database | sqlite3.Connection, node_id: str | None = None
) -> int:
    """How many dashboard Linear planning effects are still owed."""

    placeholders = ",".join("?" for _ in LINEAR_TASK_OPERATIONS)
    sql = (
        "SELECT count(*) FROM external_effects WHERE adapter = 'linear' "
        f"AND operation IN ({placeholders}) AND state = 'pending'"
    )
    args: list[Any] = list(LINEAR_TASK_OPERATIONS)
    if node_id is not None:
        sql += " AND target = ?"
        args.append(node_id)
    return int(database.execute(sql, args).fetchone()[0])


#: The daemon's per-tick bounds on the task Linear drain: at most this
#: many effects, and at most this long in total (Linear calls carry 30 s
#: read timeouts; the tick must never stall behind them).
DAEMON_TICK_LIMIT = 10
DAEMON_TICK_DEADLINE_SECONDS = 20.0


class _SecretReader(Protocol):
    def read(self, service: str, account: str) -> str: ...


class KeychainTaskLinearSync:
    """A :class:`TaskLinearSync` whose Linear token is read from the
    keychain on each drain (the same ``hermes-orchestrator-linear`` item
    the daemon's router uses), so a process started before the token
    existed or after it rotated needs no restart. A missing token raises
    inside :meth:`run` and every effect stays exactly as found."""

    def __init__(
        self,
        *,
        database: Database,
        events: EventStore,
        store: _SecretReader,
        team_ids: Mapping[str, str],
    ) -> None:
        self._database = database
        self._events = events
        self._store = store
        self._team_ids = dict(team_ids)

    def routes(self, project_key: str) -> bool:
        """INFRA-546: whether ``project_key`` has a Linear team this drain
        can create issues in (checked before a compound command writes)."""

        return project_key in self._team_ids

    async def run(
        self,
        node_id: str | None = None,
        *,
        limit: int = 20,
        deadline_seconds: float | None = None,
        honor_backoff: bool = False,
    ) -> list[SyncOutcome]:
        if pending_count(self._database, node_id) == 0:
            return []  # nothing owed: no keychain read, no network
        token = self._store.read("hermes-orchestrator-linear", "default")
        drain = TaskLinearSync(
            self._database,
            transport=LinearGraphQLTransport(token),
            team_id_for_project=self._team_ids.get,
            events=self._events,
        )
        return await drain.run(
            node_id,
            limit=limit,
            deadline_seconds=deadline_seconds,
            honor_backoff=honor_backoff,
        )


def task_linear_sync_from_settings(
    *,
    database: Database,
    events: EventStore,
    store: _SecretReader,
    settings: Any,
) -> KeychainTaskLinearSync | None:
    """The production drain for a runtime with Linear routing configured
    (``config/linear.yaml``), or ``None`` when there is none -- the
    console then reports Linear sync as unavailable instead of guessing."""

    linear = getattr(settings, "linear", None)
    projects = getattr(settings, "projects", None)
    if linear is None or not isinstance(projects, Mapping):
        return None
    team_ids = {
        key: linear.teams[project.linear_team].team_id
        for key, project in projects.items()
        if project.linear_team in linear.teams
    }
    return KeychainTaskLinearSync(
        database=database, events=events, store=store, team_ids=team_ids
    )
