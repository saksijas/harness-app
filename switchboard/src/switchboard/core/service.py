import base64
import binascii
import json
import re
import sqlite3
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace  # repolish Task 24
from datetime import UTC, datetime
from typing import Any, Literal  # P2 Task 2
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.asymmetric import ec

from switchboard.config import PrWatchSettings  # P2 Task 2
from switchboard.core import job_store  # 075d
from switchboard.core.attachments import (  # attachments Task 1
    MAX_PER_MESSAGE,
    TOO_MANY,
)
from switchboard.core.models import (
    ACTIVE_RUN_STATUSES,
    DELIVER_REPLACED,  # 031 Task 14
    MESSAGE_DIRECTIONS,
    WORKFLOW_KINDS,  # M4 Task 1
    WORKFLOW_KINDS_STARTABLE,  # 031 Task 14
    Account,
    Attachment,  # attachments Task 1
    Event,
    Message,
    Mockup,  # mockups Task 3
    PushSubscription,
    Question,
    Reservation,
    Run,
    Session,
    Task,
)
from switchboard.core.personas import MODES
from switchboard.core.store import iso, new_id, utcnow
from switchboard.prwatch import store as prwatch_store  # P2 Task 2
from switchboard.prwatch.store import StopReason, WatchRow  # P2 Task 2

MAX_ROWID = 2**63 - 1  # SQLite's largest INTEGER: "no cursor yet"
MAX_PAGE = 500
MAX_ENDPOINT_LENGTH = 2048
_B64URL = re.compile(r"[A-Za-z0-9_-]+")


def _clamp(limit: int) -> int:
    return max(1, min(limit, MAX_PAGE))


def _b64url_length(value: str) -> int | None:
    """Decoded length of an unpadded base64url string, None if malformed."""
    if not _B64URL.fullmatch(value):
        return None
    try:
        return len(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)))
    except (binascii.Error, ValueError):
        return None


class NotFound(Exception):
    pass


class AlreadyAnswered(Exception):
    def __init__(self, question: Question) -> None:
        super().__init__(f"{question.id} is {question.status}")
        self.question = question


# M4 Task 11a fixes
class TaskClosedError(Exception):
    """A run or a queue slot for a task that is done or cancelled (a close
    that raced a step start): refused before anything is written."""


def _refuse_closed(task: Task) -> None:
    if task.status in ("done", "cancelled"):
        raise TaskClosedError(f"task {task.id} is {task.status}")


# end M4 Task 11a fixes


# attachments Task 1
class AttachmentSent(Exception):
    """A staged-only operation on an attachment a message already carries."""


# end attachments Task 1


class AccountUnavailable(Exception):
    """M3c Task 7 fixes: the account a run is being moved to cannot take it
    now (`switch_run_account`); the message is the refusal reason."""


class Core:
    def __init__(
        self, conn: sqlite3.Connection, clock: Callable[[], datetime] = utcnow
    ) -> None:
        self.conn = conn
        self.clock = clock
        self._job_tasks: dict[str, Any] = {}  # 075d: running jobs by id

    def start_job(
        self,
        kind: str,
        subject: str,
        coro_factory: Callable[[], Awaitable[Any]],
        track: Callable[[Any], None] | None = None,
    ) -> "job_store.Job":
        """075d: run a slow call as a job (core/job_store.py)."""
        return job_store.start(self, kind, subject, coro_factory, track)

    def now(self) -> str:
        return iso(self.clock())

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
            self.conn.execute("COMMIT")
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise

    def _event(
        self, subject_type: str, subject_id: str, event_kind: str, **data: Any
    ) -> None:
        self.conn.execute(
            "INSERT INTO events (at, subject_type, subject_id, kind, data_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                self.now(),
                subject_type,
                subject_id,
                event_kind,
                json.dumps(data, sort_keys=True),
            ),
        )

    def events_for(self, subject_type: str, subject_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT at, kind, data_json FROM events WHERE subject_type = ? "
            "AND subject_id = ? ORDER BY id",
            (subject_type, subject_id),
        )
        return [
            {**json.loads(row["data_json"]), "at": row["at"], "kind": row["kind"]}
            for row in rows
        ]

    def _next_queue_pos(self) -> int:
        row = self.conn.execute(
            "SELECT COALESCE(MAX(queue_pos), 0) + 1 AS pos FROM tasks "
            "WHERE status = 'queued'"
        ).fetchone()
        return int(row["pos"])

    def create_task(
        self,
        title: str,
        repo: str,
        *,
        body: str = "",
        linear_id: str | None = None,
        runtime: str = "claude",
        queued: bool = False,
        mode: str = "code",
        persona_id: str | None = None,
        workflow: str = "manual",  # M4 Task 1
        origin: str | None = None,  # repolish Task 24
    ) -> Task:
        if mode not in MODES:
            raise ValueError(f"unknown mode {mode!r}; one of {list(MODES)}")
        task_id = new_id("t")
        # M4 Task 1: the insert and its event live in _insert_task, so intake
        # can write a task, its workflow and its brief in one transaction.
        with self.tx():
            self._insert_task(
                task_id,
                title,
                repo,
                body=body,
                linear_id=linear_id,
                runtime=runtime,
                queued=queued,
                mode=mode,
                persona_id=persona_id,
                workflow=workflow,
                origin=origin,  # repolish Task 24
            )
        # end M4 Task 1
        return self.get_task(task_id)

    # M4 Task 1
    def _insert_task(
        self,
        task_id: str,
        title: str,
        repo: str,
        *,
        body: str,
        linear_id: str | None,
        runtime: str,
        queued: bool,
        mode: str,
        persona_id: str | None,
        workflow: str,
        origin: str | None = None,  # repolish Task 24
        github_issue: str | None = None,  # P2b Task 1
    ) -> None:
        """Inside a transaction (intake writes the task, its workflow and its
        brief in one). Same row and event as create_task always wrote."""
        # M4 Task 1 fixes: explicit, so `python -O` cannot strip the guard.
        if not self.conn.in_transaction:
            raise AssertionError("_insert_task needs core.tx()")
        # end M4 Task 1 fixes
        if mode not in MODES:
            raise ValueError(f"unknown mode {mode!r}; one of {list(MODES)}")
        if workflow not in WORKFLOW_KINDS:
            raise ValueError(
                f"unknown workflow {workflow!r}; one of {list(WORKFLOW_KINDS)}"
            )
        # 031 Task 14: old Deliver rows load, a new one is never written
        if workflow not in WORKFLOW_KINDS_STARTABLE:
            raise ValueError(DELIVER_REPLACED)
        # end 031 Task 14
        pos = self._next_queue_pos() if queued else None
        cols = (
            "id, title, body, repo, linear_id, status, queue_pos, "
            "phase, default_runtime, created_at, mode, persona_id, workflow"
        )
        vals: tuple[Any, ...] = (
            task_id,
            title,
            body,
            repo,
            linear_id,
            "queued" if queued else "draft",
            pos,
            "brainstorm",
            runtime,
            self.now(),
            mode,
            persona_id,
            workflow,
        )
        # P2b Task 1: the column exists from migration 17; written only when set
        if github_issue is not None:
            cols += ", github_issue"
            vals += (github_issue,)
        # end P2b Task 1
        self.conn.execute(
            f"INSERT INTO tasks ({cols}) VALUES ({', '.join('?' * len(vals))})",
            vals,
        )
        self._event(
            "task",
            task_id,
            "task.created",
            title=title,
            queued=queued,
            mode=mode,
            persona_id=persona_id,
            workflow=workflow,
            # repolish Task 24: who made the task; older events carry none.
            **({"origin": origin} if origin else {}),
            # end repolish Task 24
        )

    # repolish Task 24 (Ruling C25): origins are "orchestrator", "dashboard",
    # "linear", "workflow" and "telegram". "telegram" is valid but unused
    # today: Telegram messages go through the orchestrator, so the tasks it
    # makes read "orchestrator".
    def task_origins(self, ids: list[str]) -> dict[str, str | None]:
        """The `origin` each task's `task.created` event recorded (None for
        tasks created before origins existed), one query for all `ids`."""
        out: dict[str, str | None] = {}
        for i in range(0, len(ids), 500):  # old SQLite caps bound variables
            chunk = ids[i : i + 500]
            marks = ",".join("?" for _ in chunk)
            rows = self.conn.execute(
                "SELECT subject_id, data_json FROM events "
                f"WHERE subject_type = 'task' AND kind = 'task.created' "
                f"AND subject_id IN ({marks})",
                chunk,
            ).fetchall()
            for r in rows:
                out[r["subject_id"]] = json.loads(r["data_json"]).get("origin")
        return out

    # end repolish Task 24

    # end M4 Task 1

    def get_task(self, task_id: str) -> Task:
        row = self.conn.execute(
            "SELECT * FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if row is None:
            raise NotFound(task_id)
        # repolish Task 24
        return replace(
            Task.from_row(row), origin=self.task_origins([task_id]).get(task_id)
        )
        # end repolish Task 24

    # repolish final fix (A-I1): titles only, for the hot overview poll
    def task_titles(self) -> dict[str, str]:
        """Every task's title by id (no origins, no full rows)."""
        rows = self.conn.execute("SELECT id, title FROM tasks")
        return {row["id"]: row["title"] for row in rows}

    # end repolish final fix

    def list_tasks(self, statuses: tuple[str, ...] | None = None) -> list[Task]:
        if statuses:
            marks = ",".join("?" for _ in statuses)
            rows = self.conn.execute(
                f"SELECT * FROM tasks WHERE status IN ({marks}) "
                "ORDER BY queue_pos IS NULL, queue_pos, created_at",
                statuses,
            )
        else:
            rows = self.conn.execute("SELECT * FROM tasks ORDER BY created_at DESC")
        # repolish Task 24: one query for every task's origin.
        tasks = [Task.from_row(row) for row in rows]
        origins = self.task_origins([t.id for t in tasks])
        return [replace(t, origin=origins.get(t.id)) for t in tasks]
        # end repolish Task 24

    def queue_task(self, task_id: str) -> Task:
        _refuse_closed(self.get_task(task_id))  # M4 Task 11a fixes
        with self.tx():
            self.conn.execute(
                "UPDATE tasks SET status = 'queued', queue_pos = ? WHERE id = ?",
                (self._next_queue_pos(), task_id),
            )
            self._event("task", task_id, "task.queued")
        return self.get_task(task_id)

    def reorder_queue(self, task_ids: list[str]) -> None:
        with self.tx():
            if len(set(task_ids)) != len(task_ids):
                raise ValueError("duplicate task id in reorder list")
            queued = [
                r["id"]
                for r in self.conn.execute(
                    "SELECT id FROM tasks WHERE status = 'queued' "
                    "ORDER BY queue_pos, created_at"
                )
            ]
            for task_id in task_ids:
                if task_id not in queued:
                    self.get_task(task_id)  # raises NotFound if missing
                    raise ValueError(f"task {task_id} is not queued")
            listed = set(task_ids)
            order = task_ids + [t for t in queued if t not in listed]
            for pos, task_id in enumerate(order, start=1):
                self.conn.execute(
                    "UPDATE tasks SET queue_pos = ? WHERE id = ?", (pos, task_id)
                )
            self._event("queue", "queue", "queue.reordered", order=order)

    def set_task_status(self, task_id: str, status: str) -> Task:
        self.get_task(task_id)
        with self.tx():
            self._set_task_status_tx(task_id, status)  # M4 Task 1
        return self.get_task(task_id)

    # M4 Task 1
    def _set_task_status_tx(self, task_id: str, status: str) -> None:
        """Inside a transaction: the same writes set_task_status always made."""
        # M4 Task 1 fixes: explicit, so `python -O` cannot strip the guard.
        if not self.conn.in_transaction:
            raise AssertionError("_set_task_status_tx needs core.tx()")
        # end M4 Task 1 fixes
        if status == "queued":
            cur = self.conn.execute(
                "UPDATE tasks SET status = ?, queue_pos = ? WHERE id = ?",
                (status, self._next_queue_pos(), task_id),
            )
        else:
            cur = self.conn.execute(
                "UPDATE tasks SET status = ?, queue_pos = NULL WHERE id = ?",
                (status, task_id),
            )
        # M4 Task 1 fixes: no row, no event.
        if cur.rowcount == 0:
            raise NotFound(task_id)
        # end M4 Task 1 fixes
        if status in ("done", "cancelled"):
            # Pair Task 4: a closed task's attention items are over
            from switchboard import attention_store

            attention_store.close_for_task_tx(self, task_id, f"task {status}")
            # end Pair Task 4
            # RunManager.close_task stops every live run first, which
            # already released; this is the backstop. A claim whose run is
            # still starting/running/waiting stays held until that run
            # ends (set_run_status releases it), so a close can never let a
            # second writer into a worktree a live run is using.
            held = self.held_reservation(task_id)
            if held is not None and not self._run_is_active(held.run_id):
                self._release(task_id, held.run_id, "task closed")
        self._event("task", task_id, "task.status", status=status)

    # end M4 Task 1

    def record_task_event(self, task_id: str, event_kind: str, **data: Any) -> None:
        self.get_task(task_id)
        with self.tx():
            self._event("task", task_id, event_kind, **data)

    def set_task_worktree(self, task_id: str, worktree: str, branch: str) -> Task:
        self.get_task(task_id)
        with self.tx():
            self.conn.execute(
                "UPDATE tasks SET worktree = ?, branch = ? WHERE id = ?",
                (worktree, branch, task_id),
            )
            self._event(
                "task", task_id, "task.worktree", worktree=worktree, branch=branch
            )
        return self.get_task(task_id)

    # --- runs ------------------------------------------------------------

    def create_run(
        self,
        task_id: str,
        runtime: str,
        role: str,
        account: str,
        worktree: str,
        branch: str,
        bind_reservation: bool = False,
        persona_json: str | None = None,
        setup_json: str | None = None,
        step_id: str | None = None,  # M4 Task 1
        prompt_digest: str | None = None,  # P3 Task 8
        persona_digest: str | None = None,  # P3 Task 8
    ) -> Run:
        _refuse_closed(self.get_task(task_id))  # M4 Task 11a fixes
        run_id = new_id("r")
        now = self.now()
        with self.tx():
            self.conn.execute(
                "INSERT INTO runs (id, task_id, runtime, role, account, worktree,"
                " branch, status, last_activity_at, created_at, persona_json,"
                " setup_json, step_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    task_id,
                    runtime,
                    role,
                    account,
                    worktree,
                    branch,
                    "starting",
                    now,
                    now,
                    persona_json,
                    setup_json,
                    step_id,  # M4 Task 1
                ),
            )
            self.conn.execute(
                "UPDATE tasks SET status = 'active', queue_pos = NULL WHERE id = ?",
                (task_id,),
            )
            if bind_reservation:
                cur = self.conn.execute(
                    "UPDATE reservations SET run_id = ? WHERE task_id = ? "
                    "AND released_at IS NULL AND run_id IS NULL",
                    (run_id, task_id),
                )
                if cur.rowcount != 1:
                    raise NotFound(f"no unbound reservation for {task_id}")
                self._event("task", task_id, "reservation.bound", run_id=run_id)
            # M4 Task 1: step_id only when set, so manual runs' events (and
            # the artifacts that snapshot them) stay byte-stable.
            step = {} if step_id is None else {"step_id": step_id}
            # P3 Task 8: the prompt labels, only when given (events of runs
            # made without them stay byte-stable).
            if prompt_digest is not None:
                step["prompt_digest"] = prompt_digest
            if persona_digest is not None:
                step["persona_digest"] = persona_digest
            # end P3 Task 8
            self._event(
                "run",
                run_id,
                "run.created",
                task_id=task_id,
                runtime=runtime,
                role=role,
                account=account,
                **step,
            )
            self._event("task", task_id, "task.status", status="active")
        return self.get_run(run_id)

    def get_run(self, run_id: str) -> Run:
        row = self.conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            raise NotFound(run_id)
        return Run.from_row(row)

    def list_runs(
        self, *, task_id: str | None = None, statuses: tuple[str, ...] | None = None
    ) -> list[Run]:
        sql, args = "SELECT * FROM runs WHERE 1=1", []
        if task_id:
            sql += " AND task_id = ?"
            args.append(task_id)
        if statuses:
            sql += f" AND status IN ({','.join('?' * len(statuses))})"
            args.extend(statuses)
        rows = self.conn.execute(sql + " ORDER BY created_at DESC, rowid DESC", args)
        return [Run.from_row(r) for r in rows]

    def set_run_status(self, run_id: str, status: str, **data: Any) -> Run:
        self.get_run(run_id)
        with self.tx():
            self._set_run_status_tx(run_id, status, **data)  # M4 Task 1
        return self.get_run(run_id)

    # M4 Task 1
    def _set_run_status_tx(self, run_id: str, status: str, **data: Any) -> None:
        """Inside a transaction: the same writes set_run_status always made."""
        # M4 Task 1 fixes: explicit, so `python -O` cannot strip the guard.
        if not self.conn.in_transaction:
            raise AssertionError("_set_run_status_tx needs core.tx()")
        # end M4 Task 1 fixes
        cur = self.conn.execute(
            "UPDATE runs SET status = ?, last_activity_at = ? WHERE id = ?",
            (status, self.now(), run_id),
        )
        # M4 Task 1 fixes: no row, no event.
        if cur.rowcount == 0:
            raise NotFound(run_id)
        # end M4 Task 1 fixes
        if status in ("done", "stopped"):
            run = self.get_run(run_id)
            self._release(run.task_id, run_id, f"run {status}")
        self._event("run", run_id, "run.status", status=status, **data)

    # end M4 Task 1

    def set_session(self, run_id: str, session_id: str) -> None:
        with self.tx():
            self.conn.execute(
                "UPDATE runs SET session_id = ? WHERE id = ?", (session_id, run_id)
            )
            self._event("run", run_id, "run.session", session_id=session_id)

    # M3c Task 7: the operator-chosen "retry on another account".
    def switch_run_account(
        self,
        run_id: str,
        alias: str,
        *,
        session_id: str | None,
        mode: str,
        reason: str,
        expected: Run,
        skip_percent: int = 90,  # M3c final review: usage_skip_percent
    ) -> Run | None:
        """Move a run to account `alias`, with its event, in one transaction.

        A compare-and-set on what the caller saw (`expected`: account and
        session, and the run still `running` after the operator's answer):
        a run that was stopped, failed again or moved meanwhile is left
        alone and None is returned, so one answer moves a run at most once.

        M3c Task 7 fixes: the target is checked again in the same
        transaction (`capacity.select_account`, the start rules): one that
        became disabled, logged out, a flagged login, cooling down or full
        while the session was being copied raises AccountUnavailable with
        its reason, and nothing is written.
        """
        # Local imports: capacity and account_state import this module.
        from switchboard.core import account_state, capacity

        with self.tx():
            # M3c Task 7 fixes: the compare first (a run that changed is
            # left alone, whatever the target), then the target, before the
            # UPDATE (after it the moving run would count against the
            # target's max_runs).
            same = self.conn.execute(
                "SELECT 1 FROM runs WHERE id = ? AND account IS ?"
                " AND session_id IS ? AND status = 'running'",
                (run_id, expected.account, expected.session_id),
            ).fetchone()
            if same is None:
                return None
            states = account_state.list_states(self)
            target = next((s for s in states if s.alias == alias), None)
            if target is None:
                raise AccountUnavailable(f"{alias}: not a configured account")
            selection = capacity.select_account(
                self,
                target.provider,
                skip_percent=skip_percent,
                exclude={s.alias for s in states} - {alias},
            )
            if selection.alias != alias:
                why = "; ".join(f"{r.alias}: {r.reason}" for r in selection.refusals)
                raise AccountUnavailable(why or f"{alias} cannot take the run")
            # end M3c Task 7 fixes
            cur = self.conn.execute(
                "UPDATE runs SET account = ?, session_id = ? WHERE id = ?"
                " AND account IS ? AND session_id IS ? AND status = 'running'",
                (alias, session_id, run_id, expected.account, expected.session_id),
            )
            if cur.rowcount != 1:
                return None
            self._event(
                "run",
                run_id,
                "run.account_switched",
                **{"from": expected.account},
                to=alias,
                mode=mode,
                reason=reason,
                session_kept=session_id is not None,
            )
        return self.get_run(run_id)

    # end M3c Task 7

    def touch_run(self, run_id: str) -> None:
        self.conn.execute(
            "UPDATE runs SET last_activity_at = ? WHERE id = ?", (self.now(), run_id)
        )

    def record_run_message(self, run_id: str, text: str) -> None:
        with self.tx():
            self.conn.execute(
                "UPDATE runs SET last_activity_at = ? WHERE id = ?",
                (self.now(), run_id),
            )
            self._event("run", run_id, "run.message", text=text)

    def record_run_tool(
        self, run_id: str, tool: str, summary: str, tool_id: str | None = None
    ) -> None:
        """A tool call by the run's agent; `summary` is already bounded and
        redacted (switchboard.activity.summarize_tool)."""
        with self.tx():
            self.conn.execute(
                "UPDATE runs SET last_activity_at = ? WHERE id = ?",
                (self.now(), run_id),
            )
            # P2e Task 8 fix round 1: the runtime's id, when it has one
            extra = {"tool_id": tool_id[:200]} if tool_id else {}
            self._event("run", run_id, "run.tool", tool=tool, summary=summary, **extra)

    # repolish Task 9
    def record_run_plan(self, run_id: str, items: list[dict[str, str]]) -> None:
        """The run's latest plan (cleaned TodoWrite items, switchboard.steps)."""
        with self.tx():
            self._event("run", run_id, "run.plan", items=items)

    def latest_run_plan(self, run_id: str) -> list[dict[str, str]] | None:
        row = self.conn.execute(
            "SELECT data_json FROM events "
            "WHERE subject_type = 'run' AND subject_id = ? "
            "AND kind = 'run.plan' ORDER BY id DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        return json.loads(row["data_json"])["items"] if row else None

    # end repolish Task 9

    # --- execution reservations ------------------------------------------

    def held_reservation(self, task_id: str) -> Reservation | None:
        row = self.conn.execute(
            "SELECT * FROM reservations WHERE task_id = ? AND released_at IS NULL",
            (task_id,),
        ).fetchone()
        return Reservation.from_row(row) if row else None

    def claim_workspace(
        self, task_id: str, *, holder: str, run_id: str | None = None
    ) -> bool:
        self.get_task(task_id)
        with self.tx():
            held = self.conn.execute(
                "SELECT run_id FROM reservations "
                "WHERE task_id = ? AND released_at IS NULL",
                (task_id,),
            ).fetchone()
            if held is not None:
                return run_id is not None and held["run_id"] == run_id
            self.conn.execute(
                "INSERT INTO reservations (id, task_id, run_id, holder, claimed_at)"
                " VALUES (?,?,?,?,?)",
                (new_id("rsv"), task_id, run_id, holder, self.now()),
            )
            self._event(
                "task", task_id, "reservation.claimed", holder=holder, run_id=run_id
            )
            return True

    def _run_is_active(self, run_id: str | None) -> bool:
        if run_id is None:
            return False
        row = self.conn.execute(
            "SELECT status FROM runs WHERE id = ?", (run_id,)
        ).fetchone()
        return row is not None and row["status"] in ACTIVE_RUN_STATUSES

    def _release(self, task_id: str, run_id: str | None, reason: str) -> bool:
        """Inside a transaction. Releases the held row owned by `run_id`."""
        cur = self.conn.execute(
            "UPDATE reservations SET released_at = ?, release_reason = ? "
            "WHERE task_id = ? AND released_at IS NULL AND run_id IS ?",
            (self.now(), reason, task_id, run_id),
        )
        if cur.rowcount:
            self._event(
                "task", task_id, "reservation.released", reason=reason, run_id=run_id
            )
        return bool(cur.rowcount)

    def release_workspace(
        self, task_id: str, *, run_id: str | None, reason: str
    ) -> bool:
        with self.tx():
            return self._release(task_id, run_id, reason)

    def reconcile_reservations(self) -> list[str]:
        """Startup repair: free stale claims, give live runs their claim back."""
        touched: list[str] = []
        with self.tx():
            for r in self.conn.execute(
                "SELECT * FROM reservations WHERE released_at IS NULL"
            ).fetchall():
                run = (
                    self.conn.execute(
                        "SELECT status FROM runs WHERE id = ?", (r["run_id"],)
                    ).fetchone()
                    if r["run_id"]
                    else None
                )
                task = self.conn.execute(
                    "SELECT status FROM tasks WHERE id = ?", (r["task_id"],)
                ).fetchone()
                reason = None
                if r["run_id"] is None:
                    reason = "reconciled: claim never became a run"
                elif run is None or run["status"] in ("done", "stopped"):
                    reason = "reconciled: run ended"
                elif task["status"] in ("done", "cancelled"):
                    reason = "reconciled: task closed"
                if reason:
                    self._release(r["task_id"], r["run_id"], reason)
                    touched.append(r["task_id"])
            live = self.conn.execute(
                "SELECT r.id, r.task_id FROM runs r JOIN tasks t ON t.id = r.task_id "
                "WHERE r.status NOT IN ('done','stopped') "
                "AND t.status NOT IN ('done','cancelled') "
                "ORDER BY r.task_id, "
                "(r.status IN ('running','waiting')) DESC, r.rowid"
            ).fetchall()
            for run in live:
                task_id = run["task_id"]
                held = self.held_reservation(task_id)
                if held is None:
                    self.conn.execute(
                        "INSERT INTO reservations (id, task_id, run_id, holder,"
                        " claimed_at) VALUES (?,?,?,?,?)",
                        (new_id("rsv"), task_id, run["id"], "recovery", self.now()),
                    )
                    self._event(
                        "task",
                        task_id,
                        "reservation.claimed",
                        holder="recovery",
                        run_id=run["id"],
                    )
                    touched.append(task_id)
                elif held.run_id != run["id"]:
                    self._event(
                        "task",
                        task_id,
                        "reservation.conflict",
                        holder_run=held.run_id,
                        other_run=run["id"],
                    )
        return list(dict.fromkeys(touched))

    # --- questions -------------------------------------------------------

    def raise_question(
        self,
        run_id: str,
        kind: str,
        body: dict[str, Any],
        mockups: Sequence[Any] = (),  # mockups Task 3: core/mockups.Snap
    ) -> Question:
        self.get_run(run_id)
        question_id = new_id("q")
        with self.tx():
            self.conn.execute(
                "INSERT INTO questions (id, run_id, kind, body_json, status,"
                " created_at) VALUES (?,?,?,?, 'pending', ?)",
                (question_id, run_id, kind, json.dumps(body), self.now()),
            )
            # mockups Task 3: the question and its mockups commit together
            self._insert_mockups_tx("question", question_id, mockups)
            self.conn.execute(
                "UPDATE runs SET status = 'waiting', last_activity_at = ? WHERE id = ?",
                (self.now(), run_id),
            )
            self._event(
                "question",
                question_id,
                "question.raised",
                run_id=run_id,
                question_kind=kind,
            )
            self._event(
                "run",
                run_id,
                "run.status",
                status="waiting",
                question_id=question_id,
            )
        return self.get_question(question_id)

    def answer_question(
        self, question_id: str, answer: dict[str, Any], *, by: str, via: str
    ) -> Question:
        question = self.get_question(question_id)
        # M4 Task 9: this compare-and-set knows only the run table; a pending
        # workflow question would read as "already answered". Those answers go
        # through the delivery workflow (workflow/questions.py) instead.
        if question.run_id is None:
            raise ValueError(
                f"{question_id} is a workflow question: answer it through its"
                " delivery workflow"
            )
        # end M4 Task 9
        with self.tx():
            cur = self.conn.execute(
                "UPDATE questions SET status = 'answered', answer_json = ?,"
                " answered_by = ?, answered_via = ?, answered_at = ?"
                " WHERE id = ? AND status = 'pending'",
                (json.dumps(answer), by, via, self.now(), question_id),
            )
            if cur.rowcount == 1:
                resumed = self.conn.execute(
                    "UPDATE runs SET status = 'running', last_activity_at = ?"
                    " WHERE id = ? AND status = 'waiting'",
                    (self.now(), question.run_id),
                )
                if resumed.rowcount == 1:
                    self._event(
                        "run",
                        question.run_id,
                        "run.status",
                        status="running",
                        question_id=question_id,
                    )
                self._event(
                    "question", question_id, "question.answered", by=by, via=via
                )
                # Pair Task 4: the question's attention item is over
                from switchboard import attention_store

                key = attention_store.question_key(question)
                attention_store.close_key_tx(self, key, "answered")
                # end Pair Task 4
        if cur.rowcount != 1:
            raise AlreadyAnswered(self.get_question(question_id))
        return self.get_question(question_id)

    def cancel_question(self, question_id: str, *, resume_run: bool = False) -> None:
        """Cancel a pending question. `resume_run`: the agent carries on without
        an answer (its request was withdrawn), so a run still `waiting` on this
        question goes back to `running`."""
        with self.tx():
            cur = self.conn.execute(
                "UPDATE questions SET status = 'cancelled' WHERE id = ?"
                " AND status = 'pending'",
                (question_id,),
            )
            if cur.rowcount == 1:
                self._event("question", question_id, "question.cancelled")
                # Pair Task 4
                from switchboard import attention_store

                key = attention_store.question_key(self.get_question(question_id))
                attention_store.close_key_tx(self, key, "cancelled")
                # end Pair Task 4
                if resume_run:
                    run_id = self.get_question(question_id).run_id
                    resumed = self.conn.execute(
                        "UPDATE runs SET status = 'running', last_activity_at = ?"
                        " WHERE id = ? AND status = 'waiting'",
                        (self.now(), run_id),
                    )
                    if resumed.rowcount == 1:
                        self._event(
                            "run",
                            run_id,
                            "run.status",
                            status="running",
                            question_id=question_id,
                        )

    def get_question(self, question_id: str) -> Question:
        row = self.conn.execute(
            "SELECT * FROM questions WHERE id = ?", (question_id,)
        ).fetchone()
        if row is not None:
            return Question.from_row(row)
        # M4 Task 1: workflow questions share the q_ id space and the read model.
        row = self.conn.execute(
            "SELECT * FROM workflow_questions WHERE id = ?", (question_id,)
        ).fetchone()
        if row is None:
            raise NotFound(question_id)
        return Question.from_workflow_row(row)
        # end M4 Task 1

    def pending_questions(self) -> list[Question]:
        rows = self.conn.execute(
            "SELECT * FROM questions WHERE status = 'pending' "
            "ORDER BY created_at, rowid"
        )
        return [Question.from_row(r) for r in rows]

    # M4 Task 1: pending_questions() above stays run-only (its callers
    # dereference run_id); these cover workflow questions too.
    def pending_workflow_questions(self) -> list[Question]:
        rows = self.conn.execute(
            "SELECT * FROM workflow_questions WHERE status = 'pending'"
            " ORDER BY created_at, rowid"
        )
        return [Question.from_workflow_row(r) for r in rows]

    def all_pending_questions(self) -> list[Question]:
        """Run and workflow questions, oldest first (stable on ties)."""
        both = [*self.pending_questions(), *self.pending_workflow_questions()]
        return sorted(both, key=lambda q: q.created_at)

    # end M4 Task 1

    def pending_question_for(self, run_id: str) -> Question | None:
        row = self.conn.execute(
            "SELECT * FROM questions WHERE run_id = ? AND status = 'pending'",
            (run_id,),
        ).fetchone()
        return Question.from_row(row) if row else None

    # --- generic events --------------------------------------------------

    def events_after(self, after_id: int, limit: int = 200) -> list[Event]:
        """Events with id > after_id, oldest first (the live stream's source)."""
        rows = self.conn.execute(
            "SELECT * FROM events WHERE id > ? ORDER BY id LIMIT ?",
            (after_id, _clamp(limit)),
        )
        return [Event.from_row(r) for r in rows]

    def last_event_id(self) -> int:
        row = self.conn.execute("SELECT COALESCE(MAX(id), 0) AS id FROM events")
        return int(row.fetchone()["id"])

    def run_events(
        self, run_id: str, *, before: int | None = None, limit: int = 100
    ) -> list[Event]:
        """One page of a run's events, oldest first; `before` pages backwards."""
        rows = self.conn.execute(
            "SELECT * FROM events WHERE subject_type = 'run' AND subject_id = ?"
            " AND id < ? ORDER BY id DESC LIMIT ?",
            (run_id, MAX_ROWID if before is None else before, _clamp(limit)),
        ).fetchall()
        return [Event.from_row(r) for r in reversed(rows)]

    def latest_run_activity(self, run_id: str) -> Event | None:
        """The run's newest assistant text or tool call whose step shows (a
        TodoWrite or an empty line is hidden, so it never blanks the note)."""
        # repolish final fix (A-m4): the latest NON-hidden step (spec 13.1),
        # looking back a bounded number of rows
        from switchboard.steps import step_for

        rows = self.conn.execute(
            "SELECT * FROM events WHERE subject_type = 'run' AND subject_id = ?"
            " AND kind IN ('run.message', 'run.tool') ORDER BY id DESC LIMIT 50",
            (run_id,),
        )
        for row in rows:
            event = Event.from_row(row)
            if step_for(event).kind != "hidden":
                return event
        return None
        # end repolish final fix

    def record_event(
        self, subject_type: str, subject_id: str, event_kind: str, **data: Any
    ) -> None:
        with self.tx():
            self._event(subject_type, subject_id, event_kind, **data)

    # --- messages (append-only record, not a state transition) -----------

    def record_message(
        self,
        direction: str,
        channel: str,
        text: str,
        *,
        question_id: str | None = None,
        kind: str | None = None,  # repolish Task 18
        attachment_ids: Sequence[str] = (),  # attachments Task 1
    ) -> Message:
        with self.tx():
            message_id = self._record_message_tx(  # M4 Task 1
                direction,
                channel,
                text,
                question_id=question_id,
                kind=kind,
                attachment_ids=attachment_ids,  # attachments Task 1
            )
        return self.get_message(message_id)

    # M4 Task 1
    def _record_message_tx(
        self,
        direction: str,
        channel: str,
        text: str,
        *,
        question_id: str | None = None,
        kind: str | None = None,  # repolish Task 18
        attachment_ids: Sequence[str] = (),  # attachments Task 1
    ) -> str:
        """Inside a transaction: the same insert and event record_message
        always wrote. Returns the message id. attachments Task 1: claims the
        staged `attachment_ids` for it (ValueError: unknown, already sent,
        listed twice or too many; the caller's transaction rolls back)."""
        # M4 Task 1 fixes: explicit, so `python -O` cannot strip the guard.
        if not self.conn.in_transaction:
            raise AssertionError("_record_message_tx needs core.tx()")
        # end M4 Task 1 fixes
        if direction not in MESSAGE_DIRECTIONS:
            raise ValueError(f"unknown message direction {direction!r}")
        message_id = new_id("m")
        # 051 Task 1: a chat row is filed under the current session
        from switchboard.core import chat_sessions

        session_id = chat_sessions.file_tx(self, direction, text)
        # end 051 Task 1
        self.conn.execute(
            "INSERT INTO messages (id, direction, channel, text, question_id,"
            " created_at, kind, chat_session_id) VALUES (?,?,?,?,?,?,?,?)",
            (
                message_id,
                direction,
                channel,
                text,
                question_id,
                self.now(),
                kind,  # repolish Task 18
                session_id,  # 051 Task 1
            ),
        )
        self._claim_attachments(message_id, attachment_ids)  # attachments Task 1
        # Not a state transition: this row only tells the live stream that
        # the conversation changed (the text stays in messages).
        self._event(
            "message",
            message_id,
            "message.recorded",
            direction=direction,
            channel=channel,
            kind=kind,  # repolish Task 18
            # attachments Task 1: only when there are any (older events and
            # the artifacts that snapshot them stay byte-stable).
            **({"attachments": len(attachment_ids)} if attachment_ids else {}),
        )
        return message_id

    # end M4 Task 1

    def get_message(self, message_id: str) -> Message:
        row = self.conn.execute(
            "SELECT * FROM messages WHERE id = ?", (message_id,)
        ).fetchone()
        if row is None:
            raise NotFound(message_id)
        return Message.from_row(row)

    # attachments Task 1: the chat's files (core/attachments.py stores them).
    def _claim_attachments(self, message_id: str, ids: Sequence[str]) -> None:
        """Inside a transaction: staged `ids` become `message_id`'s."""
        if len(ids) > MAX_PER_MESSAGE:
            raise ValueError(TOO_MANY)
        if len(set(ids)) != len(ids):
            raise ValueError("an attachment is listed twice")
        for att_id in ids:
            cur = self.conn.execute(
                "UPDATE attachments SET message_id = ? WHERE id = ?"
                " AND message_id IS NULL",
                (message_id, att_id),
            )
            if cur.rowcount != 1:
                known = self.conn.execute(
                    "SELECT 1 FROM attachments WHERE id = ?", (att_id,)
                ).fetchone()
                why = "was already sent" if known else "is unknown"
                raise ValueError(f"attachment {att_id[:40]} {why}")

    def stage_attachment(self, stored: Any) -> Attachment:
        """Record an upload `attachments.write_stream` stored (staged)."""
        with self.tx():
            self.conn.execute(
                "INSERT INTO attachments (id, message_id, name, media_type, kind,"
                " size, sha256, created_at) VALUES (?, NULL, ?, ?, ?, ?, ?, ?)",
                (
                    stored.id,
                    stored.name,
                    stored.media_type,
                    stored.kind,
                    stored.size,
                    stored.sha256,
                    self.now(),
                ),
            )
        return self.get_attachment(stored.id)

    def get_attachment(self, att_id: str) -> Attachment:
        row = self.conn.execute(
            "SELECT * FROM attachments WHERE id = ?", (att_id,)
        ).fetchone()
        if row is None:
            raise NotFound(att_id)
        return Attachment.from_row(row)

    def attachments_for(
        self, message_ids: Sequence[str]
    ) -> dict[str, list[Attachment]]:
        """Each message's attachments in upload order, one query per 500 ids;
        a message with none is absent."""
        out: dict[str, list[Attachment]] = {}
        ids = list(message_ids)
        for i in range(0, len(ids), 500):
            chunk = ids[i : i + 500]
            marks = ",".join("?" for _ in chunk)
            rows = self.conn.execute(
                f"SELECT * FROM attachments WHERE message_id IN ({marks})"
                " ORDER BY rowid",
                chunk,
            )
            for row in rows:
                out.setdefault(row["message_id"], []).append(Attachment.from_row(row))
        return out

    # mockups Task 3: the design mockups of a question or a plan version
    # (core/mockups.py takes the snapshot and keeps the bytes).
    def _insert_mockups_tx(
        self, owner_kind: str, owner_id: str, snaps: Sequence[Any]
    ) -> None:
        """Inside a transaction: one row per Snap, in order."""
        for seq, s in enumerate(snaps):
            self.conn.execute(
                "INSERT INTO mockups (id, owner_kind, owner_id, seq, name, kind,"
                " size, sha256, slot_q, slot_o, problem, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    new_id("mk"),
                    owner_kind,
                    owner_id,
                    seq,
                    s.name,
                    s.kind,
                    s.size,
                    s.sha256,
                    s.slot_q,
                    s.slot_o,
                    s.problem,
                    self.now(),
                ),
            )

    def mockups_for(self, owner_kind: str, owner_id: str) -> list[Mockup]:
        rows = self.conn.execute(
            "SELECT * FROM mockups WHERE owner_kind = ? AND owner_id = ?"
            " ORDER BY seq",
            (owner_kind, owner_id),
        )
        return [Mockup.from_row(r) for r in rows]

    def get_mockup(self, mockup_id: str) -> Mockup:
        row = self.conn.execute(
            "SELECT * FROM mockups WHERE id = ?", (mockup_id,)
        ).fetchone()
        if row is None:
            raise NotFound(mockup_id)
        return Mockup.from_row(row)

    # end mockups Task 3

    def delete_staged(self, att_id: str) -> None:
        """Forget a staged upload (the caller removes its files). NotFound;
        AttachmentSent once a message carries it."""
        with self.tx():
            cur = self.conn.execute(
                "DELETE FROM attachments WHERE id = ? AND message_id IS NULL",
                (att_id,),
            )
            if cur.rowcount == 1:
                return
        self.get_attachment(att_id)  # NotFound when unknown
        raise AttachmentSent(att_id)

    def drop_staged_before(self, cutoff: str) -> list[str]:
        """Delete the staged rows created before `cutoff`; their ids."""
        with self.tx():
            rows = self.conn.execute(
                "DELETE FROM attachments WHERE message_id IS NULL"
                " AND created_at < ? RETURNING id",
                (cutoff,),
            ).fetchall()
        return sorted(r["id"] for r in rows)

    def attachment_ids(self) -> set[str]:
        return {r["id"] for r in self.conn.execute("SELECT id FROM attachments")}

    # end attachments Task 1

    def set_message_external_id(self, message_id: str, external_id: str) -> None:
        with self.tx():
            cur = self.conn.execute(
                "UPDATE messages SET external_id = ? WHERE id = ?",
                (external_id, message_id),
            )
            if cur.rowcount != 1:
                raise NotFound(message_id)

    def message_by_external_id(self, channel: str, external_id: str) -> Message | None:
        row = self.conn.execute(
            "SELECT * FROM messages WHERE channel = ? AND external_id = ?"
            " ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (channel, external_id),
        ).fetchone()
        return Message.from_row(row) if row else None

    def question_message(self, question_id: str, channel: str) -> Message | None:
        row = self.conn.execute(
            "SELECT * FROM messages WHERE question_id = ? AND channel = ?"
            " ORDER BY rowid DESC LIMIT 1",
            (question_id, channel),
        ).fetchone()
        return Message.from_row(row) if row else None

    def recent_messages(self, limit: int = 50) -> list[Message]:
        rows = self.conn.execute(
            "SELECT * FROM messages ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (limit,),
        )
        return [Message.from_row(r) for r in rows]

    def conversation(
        self,
        *,
        before: str | None = None,
        limit: int = 50,
        session: str | None = None,  # 051 Task 1
    ) -> list[Message]:
        """User <-> orchestrator messages, oldest first; `before` is a message id
        and pages backwards. 051 Task 1: `session` keeps one chat session's."""
        cursor = MAX_ROWID if before is None else self.message_rowid(before)
        where, args = "", [cursor, _clamp(limit)]
        if session is not None:  # 051 Task 1
            where, args = " AND chat_session_id = ?", [session, *args]
        rows = self.conn.execute(
            "SELECT * FROM messages WHERE direction IN ('user_to_orch', "
            f"'orch_to_user'){where} AND rowid < ? ORDER BY rowid DESC LIMIT ?",
            args,
        ).fetchall()
        return [Message.from_row(r) for r in reversed(rows)]

    def message_rowid(self, message_id: str) -> int:
        row = self.conn.execute(
            "SELECT rowid FROM messages WHERE id = ?", (message_id,)
        ).fetchone()
        if row is None:
            raise NotFound(message_id)
        return int(row["rowid"])

    def messages_after(self, direction: str, rowid: int) -> list[Message]:
        """Messages of one direction recorded after `rowid`, oldest first."""
        rows = self.conn.execute(
            "SELECT * FROM messages WHERE direction = ? AND rowid > ? ORDER BY rowid",
            (direction, rowid),
        )
        return [Message.from_row(r) for r in rows]

    def undelivered_messages(self, direction: str, channel: str) -> list[Message]:
        """Rows never stamped with an external id, recorded after the newest
        stamped row of the same direction and channel, oldest first.

        Older unstamped rows were rejected (or their stamp failed) while later
        ones went through: they are not resent on every restart.
        """
        rows = self.conn.execute(
            "SELECT * FROM messages WHERE direction = ? AND channel = ?"
            " AND external_id IS NULL AND rowid > COALESCE((SELECT MAX(rowid)"
            " FROM messages WHERE direction = ? AND channel = ?"
            " AND external_id IS NOT NULL), 0) ORDER BY rowid",
            (direction, channel, direction, channel),
        )
        return [Message.from_row(r) for r in rows]

    # --- process bookkeeping (not domain state: no events) ---------------

    def get_kv(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_kv(self, key: str, value: str | None) -> None:
        with self.tx():
            self.set_kv_tx(key, value)  # P2c Task 2

    # P2c Task 2: the same write inside a caller's transaction.
    def set_kv_tx(self, key: str, value: str | None) -> None:
        if not self.conn.in_transaction:
            raise AssertionError("set_kv_tx needs core.tx()")
        if value is None:
            self.conn.execute("DELETE FROM kv WHERE key = ?", (key,))
        else:
            self.conn.execute(
                "INSERT INTO kv (key, value, updated_at) VALUES (?,?,?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value,"
                " updated_at = excluded.updated_at",
                (key, value, self.now()),
            )

    # end P2c Task 2

    # --- dashboard reads ---------------------------------------------------

    def list_accounts(self) -> list[Account]:
        marks = ",".join("?" for _ in ACTIVE_RUN_STATUSES)
        rows = self.conn.execute(
            "SELECT a.alias, a.provider, a.max_runs, a.cooldown_until, a.usable,"
            " (SELECT COUNT(*) FROM runs r WHERE r.account = a.alias"
            f" AND r.status IN ({marks})) AS active_runs"
            " FROM accounts a ORDER BY a.alias",
            ACTIVE_RUN_STATUSES,
        )
        return [
            Account(
                alias=r["alias"],
                provider=r["provider"],
                max_runs=int(r["max_runs"]),
                cooldown_until=r["cooldown_until"],
                usable=bool(r["usable"]),
                active_runs=int(r["active_runs"]),
            )
            for r in rows
        ]

    # --- sign-in sessions (only the SHA-256 of the cookie is stored) -------

    def create_session(self, token_hash: str, email: str, expires_at: datetime) -> None:
        if expires_at.tzinfo is None:
            raise ValueError("expires_at must be timezone-aware")
        expires = iso(expires_at.astimezone(UTC))
        with self.tx():
            self.conn.execute(
                "DELETE FROM sessions WHERE expires_at <= ?", (self.now(),)
            )
            self.conn.execute(
                "INSERT INTO sessions (token_hash, email, created_at, expires_at)"
                " VALUES (?,?,?,?)",
                (token_hash, email, self.now(), expires),
            )
            self._event("auth", email, "auth.login")

    def get_session(self, token_hash: str) -> Session | None:
        """The session if it exists and has not expired."""
        row = self.conn.execute(
            "SELECT email, created_at, expires_at FROM sessions"
            " WHERE token_hash = ? AND expires_at > ?",
            (token_hash, self.now()),
        ).fetchone()
        return Session(**dict(row)) if row else None

    def delete_session(self, token_hash: str) -> None:
        with self.tx():
            row = self.conn.execute(
                "SELECT email FROM sessions WHERE token_hash = ?", (token_hash,)
            ).fetchone()
            if row is None:
                return
            self.conn.execute(
                "DELETE FROM sessions WHERE token_hash = ?", (token_hash,)
            )
            self._event("auth", row["email"], "auth.logout")

    # --- Web Push subscriptions (the endpoint is a capability: no events
    # carry it) ---------------------------------------------------------------

    def save_push_subscription(
        self, endpoint: str, p256dh: str, auth: str
    ) -> PushSubscription:
        """Insert, or refresh the keys of, the subscription for `endpoint`.

        The endpoint is later POSTed to by the push sender, so it must be an
        https URL with a host; keys must be base64url (65 and 16 bytes)."""
        parts = urlsplit(endpoint)
        if (
            len(endpoint) > MAX_ENDPOINT_LENGTH
            or parts.scheme != "https"
            or not parts.hostname
        ):
            raise ValueError("push endpoint must be an https URL with a host")
        if _b64url_length(p256dh) != 65 or _b64url_length(auth) != 16:
            raise ValueError("push keys must be base64url (p256dh 65, auth 16 bytes)")
        try:
            raw = base64.urlsafe_b64decode(p256dh + "=" * (-len(p256dh) % 4))
            ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), raw)
        except ValueError:
            raise ValueError("push p256dh is not a P-256 point") from None
        with self.tx():
            row = self.conn.execute(
                "SELECT id FROM push_subscriptions WHERE endpoint = ?", (endpoint,)
            ).fetchone()
            sub_id = row["id"] if row else new_id("p")
            self.conn.execute(
                "INSERT INTO push_subscriptions (id, endpoint, p256dh, auth,"
                " created_at) VALUES (?,?,?,?,?) ON CONFLICT(endpoint) DO UPDATE"
                " SET p256dh = excluded.p256dh, auth = excluded.auth",
                (sub_id, endpoint, p256dh, auth, self.now()),
            )
            self._event("push", sub_id, "push.subscribed")
        return self._push_subscription(sub_id)

    def _push_subscription(self, sub_id: str) -> PushSubscription:
        row = self.conn.execute(
            "SELECT * FROM push_subscriptions WHERE id = ?", (sub_id,)
        ).fetchone()
        if row is None:
            raise NotFound(sub_id)
        return PushSubscription.from_row(row)

    def push_subscriptions(self) -> list[PushSubscription]:
        rows = self.conn.execute(
            "SELECT * FROM push_subscriptions ORDER BY created_at, rowid"
        )
        return [PushSubscription.from_row(r) for r in rows]

    def delete_push_subscription(self, endpoint: str, *, reason: str) -> bool:
        with self.tx():
            row = self.conn.execute(
                "SELECT id FROM push_subscriptions WHERE endpoint = ?", (endpoint,)
            ).fetchone()
            if row is None:
                return False
            self.conn.execute(
                "DELETE FROM push_subscriptions WHERE id = ?", (row["id"],)
            )
            self._event("push", row["id"], "push.unsubscribed", reason=reason)
        return True

    # P2 Task 2: one entry for the CLI, the API and the orchestrator.
    def start_watch(
        self,
        *,
        slug: str,
        number: int,
        url: str,
        task_id: str | None,
        origin: Literal["delivery", "manual"],
        settings: PrWatchSettings,
    ) -> tuple[WatchRow, bool]:
        with self.tx():
            return prwatch_store.start_watch_tx(
                self.conn, slug=slug, number=number, url=url, task_id=task_id,
                origin=origin, now=self.clock(), settings=settings,
            )  # fmt: skip

    def stop_watch(self, watch_id: str, reason: StopReason = "operator") -> bool:
        with self.tx():
            # Pair Task 21: a watch stopped here (the operator) ends its
            # task's PR items, which only the watch's own end would close
            stopped = prwatch_store.stop_watch_tx(
                self.conn, watch_id, reason, self.clock()
            )
            watch = prwatch_store.get_watch(self.conn, watch_id)
            if stopped and watch is not None and watch.task_id is not None:
                from switchboard import attention_store

                attention_store.close_watch_items_tx(
                    self, watch.task_id, f"watch stopped ({reason})"
                )
            return stopped
            # end Pair Task 21

    # end P2 Task 2

    # P2 Task 5
    def watch_status(self, slug: str, number: int) -> dict[str, Any] | None:
        """The PR's newest watch as the orchestrator's status tool shows it;
        `None` when it was never watched."""
        watch = prwatch_store.watch_for_pr(self.conn, slug, number)
        if watch is None:
            return None
        return {
            "state": watch.state,
            "pr_state": watch.pr_state,
            "checks": watch.checks,
            "open_comments": prwatch_store.open_comment_count(self.conn, watch.id),
            "last_error": watch.last_error,
        }

    # end P2 Task 5
