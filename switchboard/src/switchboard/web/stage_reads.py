"""P2e Task 5 fix round 1: the reads a task's stage (`task_stage.stage_of`) and
its PR line (`prwatch_api.watch_line`) need, behind one interface.

`StageReads` asks the database per call: one task (the task page) reads what
it always read. `PreloadedReads` reads each table once, keyed by id, so a list
of tasks (Home, the Tasks list) costs the same number of queries for 2 tasks
or 200. Both answer exactly as the per-call record functions do (same rows,
same order, same "first" or "newest" pick); task_stage's resolver is
unchanged.
"""

import sqlite3
from collections import defaultdict
from typing import Any

from switchboard.core.models import Question, Run
from switchboard.core.service import Core
from switchboard.prwatch import actions as watch_actions
from switchboard.prwatch import store as watch_store
from switchboard.workflow import records
from switchboard.workflow.records import (
    PublicationOp,
    Step,
    Validation,
    Verdict,
    Workflow,
)


class StageReads:
    """Per-call reads (the record functions themselves)."""

    def __init__(self, core: Core) -> None:
        self.core = core

    def workflow_for_task(self, task_id: str) -> Workflow | None:
        return records.workflow_for_task(self.core, task_id)

    def steps_of(self, wf_id: str) -> list[Step]:
        return records.steps_of(self.core, wf_id)

    def latest_validation(self, candidate_id: str) -> Validation | None:
        return records.latest_validation(self.core, candidate_id)

    def accepted_verdict(self, candidate_id: str) -> Verdict | None:
        return records.accepted_verdict(self.core, candidate_id)

    def pending_question(self, wf_id: str) -> Question | None:
        return records.pending_question(self.core, wf_id)

    def run_questions(self, task_id: str) -> list[Question]:
        """Pending questions of the task's runs, oldest first."""
        rows = self.core.conn.execute(
            "SELECT q.* FROM questions q JOIN runs r ON r.id = q.run_id"
            " WHERE r.task_id = ? AND q.status = 'pending'"
            " ORDER BY q.created_at, q.rowid",
            (task_id,),
        ).fetchall()
        return [Question.from_row(row) for row in rows]

    def ops_of(self, wf_id: str) -> list[PublicationOp]:
        return records.ops_of(self.core, wf_id)

    def runs_of_task(self, task_id: str) -> list[Run]:
        """Newest first."""
        return self.core.list_runs(task_id=task_id)

    def watch_for_task(self, task_id: str) -> watch_store.WatchRow | None:
        return watch_store.watch_for_task(self.core.conn, task_id)

    def open_comments(self, watch_id: str) -> int:
        return watch_store.open_comment_count(self.core.conn, watch_id)

    def judge_note(self, watch_id: str) -> str | None:
        return watch_actions.judge_note(self.core.conn, watch_id)


def _rows(
    conn: sqlite3.Connection, sql: str, args: tuple[Any, ...] = ()
) -> list[sqlite3.Row]:
    return conn.execute(sql, args).fetchall()


class PreloadedReads(StageReads):
    """Every table read once. A stack review's snapshot still reads per call
    (`task_stage._stack`; stacks are few)."""

    def __init__(self, core: Core) -> None:
        super().__init__(core)
        conn = core.conn
        self._workflows: dict[str, Workflow] = {}
        for r in _rows(conn, "SELECT * FROM workflows ORDER BY rowid"):
            self._workflows.setdefault(r["task_id"], Workflow.from_row(r))
        self._steps: dict[str, list[Step]] = defaultdict(list)
        for r in _rows(conn, "SELECT * FROM workflow_steps ORDER BY workflow_id, seq"):
            self._steps[r["workflow_id"]].append(Step.from_row(r))
        self._validations: dict[str, Validation] = {}
        for r in _rows(
            conn, "SELECT * FROM validations ORDER BY candidate_id, attempt, rowid"
        ):
            self._validations[r["candidate_id"]] = Validation.from_row(
                r
            )  # the last wins
        self._verdicts: dict[str, Verdict] = {}
        for r in _rows(
            conn,
            "SELECT * FROM verdicts WHERE status = 'accepted'"
            " ORDER BY created_at, rowid",
        ):
            self._verdicts[r["candidate_id"]] = Verdict.from_row(r)  # the newest wins
        self._wf_questions: dict[str, Question] = {}
        for r in _rows(
            conn,
            "SELECT * FROM workflow_questions WHERE status = 'pending' ORDER BY rowid",
        ):
            self._wf_questions.setdefault(
                r["workflow_id"], Question.from_workflow_row(r)
            )
        self._ops: dict[str, list[PublicationOp]] = defaultdict(list)
        for r in _rows(
            conn, "SELECT * FROM publication_ops ORDER BY created_at, rowid"
        ):
            self._ops[r["workflow_id"]].append(PublicationOp.from_row(r))
        self._runs: dict[str, list[Run]] = defaultdict(list)
        task_of_run: dict[str, str] = {}
        for r in _rows(conn, "SELECT * FROM runs ORDER BY created_at DESC, rowid DESC"):
            run = Run.from_row(r)
            self._runs[run.task_id].append(run)
            task_of_run[run.id] = run.task_id
        self._run_questions: dict[str, list[Question]] = defaultdict(list)
        for r in _rows(
            conn,
            "SELECT * FROM questions WHERE status = 'pending' AND run_id IS NOT NULL"
            " ORDER BY created_at, rowid",
        ):
            task_id = task_of_run.get(r["run_id"])
            if task_id is not None:
                self._run_questions[task_id].append(Question.from_row(r))
        self._watches: dict[str, watch_store.WatchRow] = {}
        for r in _rows(
            conn,
            "SELECT * FROM pr_watches WHERE task_id IS NOT NULL"
            " ORDER BY state = 'stopped', created_at DESC, rowid DESC",
        ):
            self._watches.setdefault(r["task_id"], watch_store.WatchRow.from_row(r))
        self._comments = {
            r["watch_id"]: int(r["n"])
            for r in _rows(
                conn,
                "SELECT i.watch_id, COUNT(*) AS n FROM pr_watch_items i WHERE "
                + watch_store.OPEN_ITEM_SQL
                + " GROUP BY i.watch_id",
                (watch_store.own_login(conn),),
            )
        }
        self._judgements: dict[str, sqlite3.Row] = {}
        for r in _rows(
            conn, "SELECT watch_id, state, error FROM pr_watch_judgements ORDER BY id"
        ):
            self._judgements[r["watch_id"]] = r  # the newest wins

    def workflow_for_task(self, task_id: str) -> Workflow | None:
        return self._workflows.get(task_id)

    def steps_of(self, wf_id: str) -> list[Step]:
        return list(self._steps.get(wf_id, []))

    def latest_validation(self, candidate_id: str) -> Validation | None:
        return self._validations.get(candidate_id)

    def accepted_verdict(self, candidate_id: str) -> Verdict | None:
        return self._verdicts.get(candidate_id)

    def pending_question(self, wf_id: str) -> Question | None:
        return self._wf_questions.get(wf_id)

    def run_questions(self, task_id: str) -> list[Question]:
        return list(self._run_questions.get(task_id, []))

    def ops_of(self, wf_id: str) -> list[PublicationOp]:
        return list(self._ops.get(wf_id, []))

    def runs_of_task(self, task_id: str) -> list[Run]:
        return list(self._runs.get(task_id, []))

    def watch_for_task(self, task_id: str) -> watch_store.WatchRow | None:
        return self._watches.get(task_id)

    def open_comments(self, watch_id: str) -> int:
        return self._comments.get(watch_id, 0)

    def judge_note(self, watch_id: str) -> str | None:
        r = self._judgements.get(watch_id)
        return None if r is None else watch_actions.judge_phrase(r["state"], r["error"])
