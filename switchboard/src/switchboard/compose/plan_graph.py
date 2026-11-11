"""013 (spec 2026-11-04-013 D1, D2): a composed plan's tasks.

A plan may hold one fenced block with the info string `switchboard-tasks`:
a YAML list of tasks, each `key`, `title`, `brief` and `depends_on` (keys).
`parse` reads and checks it (ValueError with a plain reason); a plan with no
block has no tasks and runs as before. Each task stacks on one branch: a
task with several dependencies stacks on the one with every other one below
it (`base_key`), and a plan where none is refused.

The rows (`plan_tasks`, migration 43) hold each task's state and what Core
did for it. Readiness is derived from the edges every time (`ready`), never
stored (Harness 280).
"""

import io
import json
import re
import sqlite3
from dataclasses import dataclass
from typing import Any, Self

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from switchboard.compose import records
from switchboard.core.service import Core

INFO = "switchboard-tasks"
MAX_TASKS = 12
TITLE_MAX = 120
BRIEF_MAX = 6000
_KEY = re.compile(r"[A-Za-z0-9_-]{1,32}")
_FIELDS = frozenset({"key", "title", "brief", "depends_on"})
_FENCE = re.compile(r"^```[ \t]*switchboard-tasks[ \t]*\n(.*?)^```[ \t]*$", re.M | re.S)
# 076b: `reviewing`, pushed and waiting on Core's review before its PR
STATES = ("pending", "building", "reviewing", "built", "approved", "merged", "failed")
DONE = ("approved", "merged")  # a dependent may start on it
# 062 stack on built: with the repo's plan_stack_on_built, an open PR is enough
STACKABLE = ("built", *DONE)
# end 062
STARTED = ("building", "reviewing", "built", "approved", "merged", "failed")
STACKS = "a task stacks on one branch: its other dependencies must be below that one"


@dataclass(frozen=True)
class Spec:
    key: str
    title: str
    brief: str
    depends_on: tuple[str, ...]


def _fail(why: str) -> ValueError:
    return ValueError(f"the plan's {INFO} block: {why}")


def _spec(i: int, item: Any) -> Spec:
    if not isinstance(item, dict):
        raise _fail(f"item {i} is not a mapping")
    extra = set(item) - _FIELDS
    if extra:
        raise _fail(f"item {i} has extra fields: {', '.join(sorted(map(str, extra)))}")
    key = item.get("key")
    if not isinstance(key, str) or not _KEY.fullmatch(key):
        raise _fail(f"item {i}'s key must match [A-Za-z0-9_-]{{1,32}}")
    title, brief = item.get("title"), item.get("brief")
    if not isinstance(title, str) or not title.strip() or len(title) > TITLE_MAX:
        raise _fail(f"task {key} needs a title of 1 to {TITLE_MAX} characters")
    if not isinstance(brief, str) or not brief.strip() or len(brief) > BRIEF_MAX:
        raise _fail(f"task {key} needs a brief of 1 to {BRIEF_MAX} characters")
    deps = item.get("depends_on") or []
    if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
        raise _fail(f"task {key}'s depends_on must be a list of keys")
    return Spec(key, title.strip(), brief.strip(), tuple(dict.fromkeys(deps)))


def _below(key: str, specs: dict[str, Spec]) -> set[str]:
    """Every task `key` depends on, directly or not."""
    seen: set[str] = set()
    todo = list(specs[key].depends_on)
    while todo:
        k = todo.pop()
        if k not in seen:
            seen.add(k)
            todo.extend(specs[k].depends_on)
    return seen


def base_key(spec: Spec, specs: dict[str, Spec]) -> str | None:
    """The dependency `spec` stacks on: the one with every other one below
    it (None: no dependency). ValueError (STACKS) when none has."""
    if not spec.depends_on:
        return None
    for d in spec.depends_on:
        if set(spec.depends_on) - {d} <= _below(d, specs):
            return d
    raise _fail(f"task {spec.key}: {STACKS}")


def _check(specs: list[Spec]) -> None:
    by: dict[str, Spec] = {}
    for s in specs:
        if s.key in by:
            raise _fail(f"key {s.key} is used twice")
        by[s.key] = s
    for s in specs:
        for d in s.depends_on:
            if d == s.key:
                raise _fail(f"task {s.key} depends on itself")
            if d not in by:
                raise _fail(f"task {s.key} depends on unknown task {d}")
    state: dict[str, int] = {}  # 1: on the path, 2: done

    def visit(k: str) -> None:
        if state.get(k) == 2:
            return
        if state.get(k) == 1:
            raise _fail(f"a cycle of dependencies through task {k}")
        state[k] = 1
        for d in by[k].depends_on:
            visit(d)
        state[k] = 2

    for s in specs:
        visit(s.key)
    for s in specs:
        base_key(s, by)


def parse(text: str) -> list[Spec]:
    """The plan's tasks, in the block's order ([] when it has no block).
    ValueError with a plain reason for anything else."""
    blocks = _FENCE.findall(text)
    if not blocks:
        return []
    if len(blocks) > 1:
        raise _fail(f"a plan has at most one {INFO} block")
    try:
        data = YAML(typ="safe", pure=True).load(io.StringIO(blocks[0]))
    except YAMLError as exc:
        raise _fail(f"not valid YAML ({str(exc).splitlines()[0][:200]})") from None
    if not isinstance(data, list) or not data:
        raise _fail("it must be a YAML list of tasks")
    if len(data) > MAX_TASKS:
        raise _fail(f"at most {MAX_TASKS} tasks")
    specs = [_spec(i, item) for i, item in enumerate(data, 1)]
    _check(specs)
    return specs


# --- the rows ------------------------------------------------------------------------


@dataclass(frozen=True)
class Row:
    task_id: str
    key: str
    ordinal: int
    title: str
    brief: str
    depends_on: tuple[str, ...]
    base_key: str | None
    state: str
    agent_id: str | None
    base_sha: str | None  # what its branch was started on (or restacked onto)
    landed_sha: str | None  # the default tip it was restacked onto, if any
    branch: str | None  # sb/<task>-<key>, once pushed
    head_sha: str | None
    pr_number: int | None
    pr_url: str | None
    why: str | None  # a failure's reason
    started_at: str | None
    built_at: str | None
    approved_at: str | None
    merged_at: str | None
    plan_commit: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        d = dict(row)
        d["depends_on"] = tuple(json.loads(d["depends_on"]))
        return cls(**d)


_SET = frozenset(
    {"state", "agent_id", "base_sha", "landed_sha", "branch", "head_sha",
     "pr_number", "pr_url", "why", "started_at", "built_at", "approved_at",
     "merged_at"}
)  # fmt: skip


def rows(core: Core, task_id: str) -> list[Row]:
    got = core.conn.execute(
        "SELECT * FROM plan_tasks WHERE task_id = ? ORDER BY ordinal", (task_id,)
    )
    return [Row.from_row(r) for r in got]


def row(core: Core, task_id: str, key: str) -> Row:
    got = core.conn.execute(
        "SELECT * FROM plan_tasks WHERE task_id = ? AND key = ?", (task_id, key)
    ).fetchone()
    if got is None:
        raise KeyError(f"task {task_id} has no plan task {key}")
    return Row.from_row(got)


def of_agent(core: Core, agent_id: str) -> Row | None:
    """The plan task `agent_id` builds, or None."""
    got = core.conn.execute(
        "SELECT * FROM plan_tasks WHERE agent_id = ?", (agent_id,)
    ).fetchone()
    return None if got is None else Row.from_row(got)


def of_pr(core: Core, url: str) -> Row | None:
    got = core.conn.execute("SELECT * FROM plan_tasks WHERE pr_url = ?", (url,))
    one = got.fetchone()
    return None if one is None else Row.from_row(one)


def agent_ids(core: Core, task_id: str) -> set[str]:
    """The agents Core started for the task's plan (never counted by
    wait_for or the end of a turn: spec D7); 076b: its plan reviewers too."""
    got = core.conn.execute(
        "SELECT agent_id FROM plan_tasks WHERE task_id = ? AND agent_id IS NOT NULL",
        (task_id,),
    )
    return {r["agent_id"] for r in got} | set(reviewers(core, task_id))


# 076b: Core's review of a plan task's head. The reviewer's brief starts with
# REVIEW_MARK; a retry (review_quorum) or a fallback (review_fallback) keeps
# the brief's head, so its review counts for the same plan task.
REVIEW_MARK = "[Core] Review of plan task {key} of task {task} (076b)."
_REVIEW_MARK = re.compile(
    r"\A\[Core\] Review of plan task ([A-Za-z0-9_-]{1,32}) of task ([^\s()]+)"
    r" \(076b\)\."
)


def review_mark(task_id: str, key: str) -> str:
    return REVIEW_MARK.format(key=key, task=task_id)


def parse_review_mark(brief: str | None) -> tuple[str, str] | None:
    """(task_id, key) of a plan task reviewer's brief, else None."""
    m = _REVIEW_MARK.match(brief or "")
    return None if m is None else (m[2], m[1])


def reviewers(core: Core, task_id: str, key: str | None = None) -> dict[str, str]:
    """{agent_id: key}: the task's review agents that review a plan task
    (only `key`'s, when given), in spawn order."""
    got = core.conn.execute(
        "SELECT a.agent_id, t.body FROM compose_agents a JOIN tasks t"
        " ON t.id = a.agent_id WHERE a.task_id = ? AND a.capability = 'review'"
        " ORDER BY a.ordinal",
        (task_id,),
    )
    out: dict[str, str] = {}
    for r in got:
        mark = parse_review_mark(r["body"])
        if mark is not None and mark[0] == task_id and key in (None, mark[1]):
            out[r["agent_id"]] = mark[1]
    return out


def of_reviewer(core: Core, agent_id: str) -> Row | None:
    """The plan task `agent_id` reviews (076b), or None."""
    got = core.conn.execute(
        "SELECT a.task_id, a.capability, t.body FROM compose_agents a JOIN tasks t"
        " ON t.id = a.agent_id WHERE a.agent_id = ?",
        (agent_id,),
    ).fetchone()
    if got is None or got["capability"] != "review":
        return None
    mark = parse_review_mark(got["body"])
    if mark is None or mark[0] != got["task_id"]:
        return None
    try:
        return row(core, mark[0], mark[1])
    except KeyError:
        return None


# end 076b


def ready(rs: list[Row], *, stack_on_built: bool = False) -> list[Row]:
    """Pending tasks whose every dependency is approved or merged (062: or
    built, its PR open, with `stack_on_built`)."""
    state = {r.key: r.state for r in rs}
    ok = STACKABLE if stack_on_built else DONE
    return [
        r for r in rs
        if r.state == "pending" and all(state.get(d) in ok for d in r.depends_on)
    ]  # fmt: skip


def active(core: Core, task_id: str) -> bool:
    """The task's plan is running: it has tasks, its plan is approved, and
    Core still has something to do or wait for: a task building or built
    (its PR waits for review), or a ready one. A plan whose rest waits on a
    failed task is not running (the failure woke the orchestrator)."""
    rs = rows(core, task_id)
    if not rs:
        return False
    try:
        if not records.get(core, task_id).plan_approved_at:
            return False
    except Exception:
        return False
    moving = ("building", "reviewing", "built")  # 076b: reviewing
    return any(r.state in moving for r in rs) or bool(ready(rs))


def record_tx(core: Core, task_id: str, specs: list[Spec], plan_commit: str) -> None:
    """The task's tasks are `specs` (a new plan). ValueError when a task of
    the current plan has started: a running plan is not re-planned (v1)."""
    records._need_tx(core, "plan_graph.record_tx")
    if any(r.state in STARTED for r in rows(core, task_id)):
        raise ValueError(
            f"Core is running task {task_id}'s plan (its tasks have started): "
            "finish or cancel the task before a new plan"
        )
    core.conn.execute("DELETE FROM plan_tasks WHERE task_id = ?", (task_id,))
    by = {s.key: s for s in specs}
    for i, s in enumerate(specs, 1):
        core.conn.execute(
            "INSERT INTO plan_tasks (task_id, key, ordinal, title, brief,"
            " depends_on, base_key, state, plan_commit)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
            (task_id, s.key, i, s.title, s.brief, json.dumps(list(s.depends_on)),
             base_key(s, by), plan_commit),
        )  # fmt: skip


def set_tx(core: Core, task_id: str, key: str, **cols: Any) -> Row:
    records._need_tx(core, "plan_graph.set_tx")
    for name in cols:
        if name not in _SET:
            raise ValueError(f"unknown plan_tasks column {name!r}")
    if "state" in cols and cols["state"] not in STATES:
        raise ValueError(f"unknown plan task state {cols['state']!r}")
    sets = ", ".join(f"{n} = ?" for n in cols)
    core.conn.execute(
        f"UPDATE plan_tasks SET {sets} WHERE task_id = ? AND key = ?",
        (*cols.values(), task_id, key),
    )
    return row(core, task_id, key)
