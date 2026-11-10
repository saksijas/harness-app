"""Composed-task rows (migration 25): the task's own row, its agents (each a
child task, B-R2), its notebook entries and its waits. Readers are plain
SELECTs; the `_tx` writers need `core.tx()`."""

import sqlite3
from dataclasses import dataclass, fields
from typing import Any, Self

from switchboard.core.service import Core, NotFound

# Orchestrator turns per task from wakes that are not the operator's message.
# There is no agent cap (B-R24).
MAX_TURNS = 40
LIVE_STATES = ("queued", "running", "idle", "waiting")
AGENT_STATES = (*LIVE_STATES, "stopped", "done")
ENDED_STATES = ("stopped", "done")


@dataclass(frozen=True)
class ComposedTask:
    task_id: str
    workflow_id: str | None
    goal: str
    branch: str | None
    target_json: str | None
    plan_ref: str | None
    plan_commit: str | None
    plan_blob: str | None
    plan_question_id: str | None
    plan_approved_at: str | None
    plan_approved_by: str | None
    turns: int
    turn_cap: int
    finished_outcome: str | None
    pr_url: str | None
    pr_number: int | None
    history: str
    updated_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(**dict(row))


@dataclass(frozen=True)
class Agent:
    agent_id: str  # the child task's id
    task_id: str  # the composed parent
    run_id: str | None  # None while queued; the current run once started
    ordinal: int
    capability: str
    runtime: str
    account: str | None
    branch: str | None
    checkout_ref: str | None
    state: str
    brief_digest: str
    created_at: str
    ended_at: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(**dict(row))


@dataclass(frozen=True)
class Entry:
    id: str
    task_id: str
    seq: int
    kind: str
    author: str
    agent_id: str | None
    text: str
    folded: int
    closed: int
    created_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(**dict(row))


@dataclass(frozen=True)
class Wait:
    id: str
    task_id: str
    until: str  # any_idle | all_idle | agent:<agent_id>
    deadline: str
    armed_by: str
    fired_at: str | None
    fired_why: str | None
    wake: int = 0  # 057 D2: wake whenever met
    cont: int = 0  # 057 D2: Core continues a healthy turn

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(**dict(row))


# update_tx sets these; the key and the stamp are Core's.
_TASK_COLS = frozenset(f.name for f in fields(ComposedTask)) - {"task_id", "updated_at"}
_AGENT_COLS = frozenset(f.name for f in fields(Agent))


def _need_tx(core: Core, who: str) -> None:
    if not core.conn.in_transaction:
        raise AssertionError(f"{who} needs core.tx()")


def get(core: Core, task_id: str) -> ComposedTask:
    row = core.conn.execute(
        "SELECT * FROM composed_tasks WHERE task_id = ?", (task_id,)
    ).fetchone()
    if row is None:
        raise NotFound(f"task {task_id} is not a composed task")
    return ComposedTask.from_row(row)


def is_composed(core: Core, task_id: str) -> bool:
    row = core.conn.execute(
        "SELECT 1 FROM composed_tasks WHERE task_id = ?", (task_id,)
    ).fetchone()
    return row is not None


def update_tx(core: Core, task_id: str, **cols: Any) -> ComposedTask:
    """Set columns by name; `updated_at` is now. ValueError for any other
    name (the key included)."""
    _need_tx(core, "update_tx")
    for name in cols:
        if name not in _TASK_COLS:
            raise ValueError(f"unknown composed_tasks column {name!r}")
    sets = [f"{name} = ?" for name in cols] + ["updated_at = ?"]
    args = [*cols.values(), core.now(), task_id]
    cur = core.conn.execute(
        f"UPDATE composed_tasks SET {', '.join(sets)} WHERE task_id = ?", args
    )
    if cur.rowcount != 1:
        raise NotFound(f"task {task_id} is not a composed task")
    return get(core, task_id)


def agents(core: Core, task_id: str, *, live_only: bool = False) -> list[Agent]:
    """The task's agents in ordinal order (`live_only`: LIVE_STATES only)."""
    sql = "SELECT * FROM compose_agents WHERE task_id = ?"
    args: list[Any] = [task_id]
    if live_only:
        sql += f" AND state IN ({', '.join('?' * len(LIVE_STATES))})"
        args += LIVE_STATES
    rows = core.conn.execute(sql + " ORDER BY ordinal", args)
    return [Agent.from_row(r) for r in rows]


def agent(core: Core, agent_id: str) -> Agent:
    """By the child task's id."""
    row = core.conn.execute(
        "SELECT * FROM compose_agents WHERE agent_id = ?", (agent_id,)
    ).fetchone()
    if row is None:
        raise NotFound(f"no agent {agent_id}")
    return Agent.from_row(row)


def agent_for_run(core: Core, run_id: str) -> Agent | None:
    """The agent whose current run is `run_id` (None: not a composed child's)."""
    row = core.conn.execute(
        "SELECT * FROM compose_agents WHERE run_id = ?", (run_id,)
    ).fetchone()
    return None if row is None else Agent.from_row(row)


def insert_agent_tx(core: Core, **cols: Any) -> Agent:
    """A new agent row. `agent_id` (an existing child task), `task_id`,
    `capability`, `runtime`, `state` and `brief_digest` are required;
    `ordinal` defaults to the task's next one, `created_at` to now."""
    _need_tx(core, "insert_agent_tx")
    for name in cols:
        if name not in _AGENT_COLS:
            raise ValueError(f"unknown compose_agents column {name!r}")
    if cols.get("state") not in AGENT_STATES:
        raise ValueError(f"unknown agent state {cols.get('state')!r}")
    row = dict(cols)
    if row.get("ordinal") is None:
        top = core.conn.execute(
            "SELECT MAX(ordinal) AS n FROM compose_agents WHERE task_id = ?",
            (row.get("task_id"),),
        ).fetchone()["n"]
        row["ordinal"] = (top or 0) + 1
    row.setdefault("created_at", core.now())
    core.conn.execute(
        f"INSERT INTO compose_agents ({', '.join(row)})"
        f" VALUES ({', '.join('?' * len(row))})",
        tuple(row.values()),
    )
    return agent(core, row["agent_id"])


def set_agent_run_tx(core: Core, agent_id: str, run_id: str) -> None:
    """The agent's current run, when it starts (or restarts)."""
    _need_tx(core, "set_agent_run_tx")
    cur = core.conn.execute(
        "UPDATE compose_agents SET run_id = ? WHERE agent_id = ?", (run_id, agent_id)
    )
    if cur.rowcount != 1:
        raise NotFound(f"no agent {agent_id}")


def set_agent_state_tx(core: Core, agent_id: str, state: str) -> None:
    """`stopped` and `done` also stamp `ended_at`."""
    _need_tx(core, "set_agent_state_tx")
    if state not in AGENT_STATES:
        raise ValueError(f"unknown agent state {state!r}")
    ended = core.now() if state in ENDED_STATES else None
    cur = core.conn.execute(
        "UPDATE compose_agents SET state = ?, ended_at = ? WHERE agent_id = ?",
        (state, ended, agent_id),
    )
    if cur.rowcount != 1:
        raise NotFound(f"no agent {agent_id}")


def armed_wait(core: Core, task_id: str) -> Wait | None:
    """The task's unfired wait (at most one: `one_armed_wait_per_task`)."""
    row = core.conn.execute(
        "SELECT * FROM compose_waits WHERE task_id = ? AND fired_at IS NULL",
        (task_id,),
    ).fetchone()
    return None if row is None else Wait.from_row(row)


def open_composed(core: Core) -> list[ComposedTask]:
    """Composed tasks still open: not done or cancelled, no finished outcome;
    by task id."""
    rows = core.conn.execute(
        "SELECT c.* FROM composed_tasks c JOIN tasks t ON t.id = c.task_id"
        " WHERE t.status NOT IN ('done', 'cancelled') AND c.finished_outcome IS NULL"
        " ORDER BY c.task_id"
    )
    return [ComposedTask.from_row(r) for r in rows]


# 031 Task 13 (R5): a composed task's PR as the intake write-back reads it
def pr_receipt(core: Core, workflow_id: str) -> dict[str, Any] | None:
    """The finished PR of the composed task of `workflow_id`, shaped as
    Deliver's `pr` op receipt (number, url, draft, not_approved, base_ref);
    None unless its workflow is composed and it finished with a PR. The
    write-back checks the number and URL as it checks a receipt's."""
    row = core.conn.execute(
        "SELECT c.pr_number, c.pr_url, w.base_ref FROM composed_tasks c"
        " JOIN workflows w ON w.id = c.workflow_id"
        " WHERE c.workflow_id = ? AND w.kind = 'composed'"
        " AND c.finished_outcome = 'pr'",
        (workflow_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "number": row["pr_number"],
        "url": row["pr_url"],
        "draft": False,
        "not_approved": False,
        "base_ref": row["base_ref"],
    }


# end 031 Task 13


# stacked PRs Task 1: the task's PRs in stack order (migration 29)
STACK_MAX = 10  # PRs per task


@dataclass(frozen=True)
class StackPr:
    task_id: str
    position: int  # 1: the bottom PR, into the base branch
    head: str
    base: str
    number: int | None  # None: an eval capture's PR
    url: str
    head_sha: str
    draft: int
    created_at: str
    retargeted_at: str | None
    recorded: bool = True  # False: read from composed_tasks (no row)

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(**dict(row))


def pr_rows(core: Core, task_id: str) -> list[StackPr]:
    """The task's `compose_prs` rows, bottom first."""
    rows = core.conn.execute(
        "SELECT * FROM compose_prs WHERE task_id = ? ORDER BY position", (task_id,)
    )
    return [StackPr.from_row(r) for r in rows]


def pr_stack(core: Core, task_id: str) -> list[StackPr]:
    """The task's PRs, bottom first. A task with no rows whose composed_tasks
    row has a PR (opened before migration 29, or adopted, B-R28: a number
    and no URL yet) reads as a one-PR stack: its branch into its workflow's
    base, `recorded=False`."""
    if rows := pr_rows(core, task_id):
        return rows
    c = get(core, task_id)
    if c.pr_url is None and c.pr_number is None:
        return []
    base = None
    if c.workflow_id is not None:
        got = core.conn.execute(
            "SELECT base_ref FROM workflows WHERE id = ?", (c.workflow_id,)
        ).fetchone()
        base = got["base_ref"] if got else None
    legacy = StackPr(
        task_id=task_id, position=1, head=str(c.branch), base=base or "",
        number=c.pr_number, url=c.pr_url or "", head_sha="", draft=0,
        created_at=c.updated_at, retargeted_at=None, recorded=False,
    )  # fmt: skip
    return [legacy]


def add_pr_tx(
    core: Core,
    task_id: str,
    *,
    head: str,
    base: str,
    number: int | None,
    url: str,
    head_sha: str,
    draft: bool,
) -> StackPr:
    """The next PR of the task's stack (position: one above its top). The
    first one is also the task's `pr_url`/`pr_number` (compatibility: the
    write-back and agents' own PR read those)."""
    _need_tx(core, "add_pr_tx")
    rows = pr_rows(core, task_id)
    position = rows[-1].position + 1 if rows else 1
    core.conn.execute(
        "INSERT INTO compose_prs (task_id, position, head, base, number, url,"
        " head_sha, draft, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (task_id, position, head, base, number, url, head_sha, int(draft), core.now()),
    )
    if position == 1:
        update_tx(core, task_id, pr_url=url, pr_number=number)
    return pr_rows(core, task_id)[-1]


def set_pr_base_tx(core: Core, task_id: str, position: int, base: str) -> None:
    """The PR moved to `base` on GitHub (Core's retarget, or GitHub's own)."""
    _need_tx(core, "set_pr_base_tx")
    core.conn.execute(
        "UPDATE compose_prs SET base = ?, retargeted_at = ?"
        " WHERE task_id = ? AND position = ?",
        (base, core.now(), task_id, position),
    )


def stack_pr_of(core: Core, url: str) -> StackPr | None:
    """The stack row whose PR is at `url`, or None."""
    sql = "SELECT * FROM compose_prs WHERE url = ?"
    row = core.conn.execute(sql, (url,)).fetchone()
    return StackPr.from_row(row) if row else None


# end stacked PRs Task 1
