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


def _rows_in(
    conn: sqlite3.Connection,
    sql: str,
    ids: list[str],
    before: tuple[Any, ...] = (),
) -> list[sqlite3.Row]:
    """`sql` with `{ids}` replaced by the placeholders of one chunk of `ids`,
    run per chunk (old SQLite caps bound variables). Each chunk holds whole
    groups (the ids are the group key), so an ORDER BY within a group holds."""
    out: list[sqlite3.Row] = []
    unique = sorted(set(ids))
    for i in range(0, len(unique), 500):
        chunk = unique[i : i + 500]
        marks = ",".join("?" for _ in chunk)
        out += conn.execute(sql.replace("{ids}", marks), (*before, *chunk)).fetchall()
    return out


class PreloadedReads(StageReads):
    """The reads of `task_ids` (and their workflows, steps' candidates, runs and
    watches), one query per table and chunk, so a list costs the same for 2
    tasks or 200 and never reads the rest of the history. A stack review's
    snapshot still reads per call (`task_stage._stack`; stacks are few)."""

    def __init__(self, core: Core, task_ids: list[str]) -> None:
        super().__init__(core)
        conn = core.conn
        self._workflows: dict[str, Workflow] = {}
        for r in _rows_in(
            conn,
            "SELECT * FROM workflows WHERE task_id IN ({ids}) ORDER BY rowid",
            task_ids,
        ):
            self._workflows.setdefault(r["task_id"], Workflow.from_row(r))
        wf_ids = [w.id for w in self._workflows.values()]
        self._steps: dict[str, list[Step]] = defaultdict(list)
        for r in _rows_in(
            conn,
            "SELECT * FROM workflow_steps WHERE workflow_id IN ({ids})"
            " ORDER BY workflow_id, seq",
            wf_ids,
        ):
            self._steps[r["workflow_id"]].append(Step.from_row(r))
        candidates = [
            st.candidate_id
            for steps in self._steps.values()
            for st in steps
            if st.candidate_id is not None
        ]
        self._validations: dict[str, Validation] = {}
        for r in _rows_in(
            conn,
            "SELECT * FROM validations WHERE candidate_id IN ({ids})"
            " ORDER BY candidate_id, attempt, rowid",
            candidates,
        ):
            self._validations[r["candidate_id"]] = Validation.from_row(r)  # last wins
        self._verdicts: dict[str, Verdict] = {}
        for r in _rows_in(
            conn,
            "SELECT * FROM verdicts WHERE status = 'accepted'"
            " AND candidate_id IN ({ids}) ORDER BY created_at, rowid",
            candidates,
        ):
            self._verdicts[r["candidate_id"]] = Verdict.from_row(r)  # newest wins
        self._wf_questions: dict[str, Question] = {}
        for r in _rows_in(
            conn,
            "SELECT * FROM workflow_questions WHERE status = 'pending'"
            " AND workflow_id IN ({ids}) ORDER BY rowid",
            wf_ids,
        ):
            self._wf_questions.setdefault(
                r["workflow_id"], Question.from_workflow_row(r)
            )
        self._ops: dict[str, list[PublicationOp]] = defaultdict(list)
        for r in _rows_in(
            conn,
            "SELECT * FROM publication_ops WHERE workflow_id IN ({ids})"
            " ORDER BY created_at, rowid",
            wf_ids,
        ):
            self._ops[r["workflow_id"]].append(PublicationOp.from_row(r))
        self._runs: dict[str, list[Run]] = defaultdict(list)
        task_of_run: dict[str, str] = {}
        for r in _rows_in(
            conn,
            "SELECT * FROM runs WHERE task_id IN ({ids})"
            " ORDER BY created_at DESC, rowid DESC",
            task_ids,
        ):
            run = Run.from_row(r)
            self._runs[run.task_id].append(run)
            task_of_run[run.id] = run.task_id
        self._run_questions: dict[str, list[Question]] = defaultdict(list)
        pending = _rows_in(
            conn,
            "SELECT rowid AS rowid_, * FROM questions"
            " WHERE status = 'pending' AND run_id IN ({ids})",
            list(task_of_run),
        )
        # ordered as the per-call read: oldest first, by rowid within a time
        pending.sort(key=lambda r: (r["created_at"], r["rowid_"]))
        for r in pending:
            data = dict(r)
            data.pop("rowid_")
            q = Question.from_row(data)  # type: ignore[arg-type]
            self._run_questions[task_of_run[r["run_id"]]].append(q)
        self._watches: dict[str, watch_store.WatchRow] = {}
        for r in _rows_in(
            conn,
            "SELECT * FROM pr_watches WHERE task_id IN ({ids})"
            " ORDER BY state = 'stopped', created_at DESC, rowid DESC",
            task_ids,
        ):
            self._watches.setdefault(r["task_id"], watch_store.WatchRow.from_row(r))
        watch_ids = [w.id for w in self._watches.values()]
        self._comments = {
            r["watch_id"]: int(r["n"])
            for r in _rows_in(
                conn,
                "SELECT i.watch_id, COUNT(*) AS n FROM pr_watch_items i WHERE "
                + watch_store.OPEN_ITEM_SQL
                + " AND i.watch_id IN ({ids}) GROUP BY i.watch_id",
                watch_ids,
                (watch_store.own_login(conn),),
            )
        }
        self._judgements: dict[str, sqlite3.Row] = {}
        for r in _rows_in(
            conn,
            "SELECT watch_id, state, error FROM pr_watch_judgements"
            " WHERE watch_id IN ({ids}) ORDER BY id",
            watch_ids,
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
