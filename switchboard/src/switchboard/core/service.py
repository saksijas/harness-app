import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any

from switchboard.core.models import Task
from switchboard.core.store import iso, new_id, utcnow


class NotFound(Exception):
    pass


class Core:
    def __init__(
        self, conn: sqlite3.Connection, clock: Callable[[], datetime] = utcnow
    ) -> None:
        self.conn = conn
        self.clock = clock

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
        self, subject_type: str, subject_id: str, kind: str, **data: Any
    ) -> None:
        self.conn.execute(
            "INSERT INTO events (at, subject_type, subject_id, kind, data_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                self.now(), subject_type, subject_id, kind,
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
            {"at": row["at"], "kind": row["kind"], **json.loads(row["data_json"])}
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
    ) -> Task:
        task_id = new_id("t")
        with self.tx():
            pos = self._next_queue_pos() if queued else None
            self.conn.execute(
                "INSERT INTO tasks "
                "(id, title, body, repo, linear_id, status, queue_pos, "
                "phase, default_runtime, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    task_id, title, body, repo, linear_id,
                    "queued" if queued else "draft",
                    pos,
                    "brainstorm",
                    runtime,
                    self.now(),
                ),
            )
            self._event("task", task_id, "task.created", title=title, queued=queued)
        return self.get_task(task_id)

    def get_task(self, task_id: str) -> Task:
        row = self.conn.execute(
            "SELECT * FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if row is None:
            raise NotFound(task_id)
        return Task.from_row(row)

    def list_tasks(self, statuses: tuple[str, ...] | None = None) -> list[Task]:
        if statuses:
            marks = ",".join("?" for _ in statuses)
            rows = self.conn.execute(
                f"SELECT * FROM tasks WHERE status IN ({marks}) "
                "ORDER BY queue_pos IS NULL, queue_pos, created_at", statuses
            )
        else:
            rows = self.conn.execute("SELECT * FROM tasks ORDER BY created_at DESC")
        return [Task.from_row(row) for row in rows]

    def queue_task(self, task_id: str) -> Task:
        self.get_task(task_id)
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
            if status == "queued":
                self.conn.execute(
                    "UPDATE tasks SET status = ?, queue_pos = ? WHERE id = ?",
                    (status, self._next_queue_pos(), task_id),
                )
            else:
                self.conn.execute(
                    "UPDATE tasks SET status = ?, queue_pos = NULL WHERE id = ?",
                    (status, task_id),
                )
            self._event("task", task_id, "task.status", status=status)
        return self.get_task(task_id)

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
