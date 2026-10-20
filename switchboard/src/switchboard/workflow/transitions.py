"""Every workflow write (M4 Task 2). `*_tx` functions need an open core.tx();
the plain names open one. Each state change writes its event in the same
transaction, and every state move is a compare-and-set: a lost race changes
nothing and writes no event."""

import json
import sqlite3
from collections.abc import Callable
from typing import Any

from switchboard.core.models import WORKFLOW_KINDS  # M4b Task 1
from switchboard.core.service import Core, NotFound
from switchboard.core.store import new_id
from switchboard.workflow import records  # M5 Task 2
from switchboard.workflow.records import (
    CLOSED_STATES,
    OPEN_STATES,
    STEP_KINDS,
    WORKFLOW_STATUSES,
)

RECIPE = "deliver"
RECIPE_VERSION = 1
# M4b Task 1: the kinds a workflow row may carry (a `manual` task has no
# workflow row) and the steps an admission may open with.
WORKFLOW_ROW_KINDS = tuple(k for k in WORKFLOW_KINDS if k != "manual")
FIRST_STEPS = ("plan", "stack_gate", "review_pr")
# end M4b Task 1
# Pair Task 1
FIRST_STEPS = (*FIRST_STEPS, "pair_plan")
# end Pair Task 1
OUTPUT_STATUSES = ("accepted", "rejected")
_STEP_COLS = {
    "run_id",
    "workspace_id",
    "candidate_id",
    "output_id",
    "output_retries",
    "error",
    "input",
}


class Conflict(Exception):
    """A compare-and-set matched no row, or the one-open-step index fired."""


def _in_tx(core: Core) -> None:
    assert core.conn.in_transaction, "needs core.tx()"


def _touch(core: Core, wf_id: str) -> None:
    core.conn.execute(
        "UPDATE workflows SET updated_at = ? WHERE id = ?", (core.now(), wf_id)
    )


def _require_wf(core: Core, wf_id: str) -> None:
    """NotFound for an unknown workflow (before anything is written)."""
    if core.conn.execute("SELECT 1 FROM workflows WHERE id = ?", (wf_id,)).fetchone():
        return
    raise NotFound(f"workflow {wf_id} not found")


def _require_step_of(core: Core, step_id: str, wf_id: str) -> None:
    """ValueError unless `step_id` is a step of workflow `wf_id`."""
    row = core.conn.execute(
        "SELECT workflow_id FROM workflow_steps WHERE id = ?", (step_id,)
    ).fetchone()
    if row is None or row[0] != wf_id:
        raise ValueError(f"step {step_id} is not a step of workflow {wf_id}")


def _wf_of_step(core: Core, step_id: str) -> str:
    return core.conn.execute(
        "SELECT workflow_id FROM workflow_steps WHERE id = ?", (step_id,)
    ).fetchone()[0]


def create_workflow_tx(
    core: Core,
    *,
    task_id: str,
    personas: dict[str, str],
    cycle_cap: int,
    branch: str,
    base_ref: str,
    repo_slug: str,
    kind: str = RECIPE,  # M4b Task 1
) -> str:
    """A `draft` workflow for a task. Personas are ids only."""
    _in_tx(core)
    # M4b Task 1
    if kind not in WORKFLOW_ROW_KINDS:
        raise ValueError(
            f"unknown workflow kind {kind!r}; one of {list(WORKFLOW_ROW_KINDS)}"
        )
    # end M4b Task 1
    if not isinstance(personas, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in personas.items()
    ):
        raise TypeError("personas must be dict[str, str] (persona ids)")
    if not isinstance(cycle_cap, int) or cycle_cap < 0:
        raise ValueError("cycle_cap must be a non-negative int")
    wf_id = new_id("wf")
    now = core.now()
    core.conn.execute(
        "INSERT INTO workflows (id, task_id, kind, version, status, personas_json,"
        " cycle_cap, branch, base_ref, repo_slug, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, 'draft', ?, ?, ?, ?, ?, ?, ?)",
        (
            wf_id,
            task_id,
            kind,  # M4b Task 1 (was RECIPE)
            RECIPE_VERSION,
            json.dumps(personas, sort_keys=True),
            cycle_cap,
            branch,
            base_ref,
            repo_slug,
            now,
            now,
        ),
    )
    core._event(
        "workflow",
        wf_id,
        "workflow.created",
        task_id=task_id,
        personas=personas,
        cycle_cap=cycle_cap,
        branch=branch,
        base_ref=base_ref,
        repo_slug=repo_slug,
    )
    return wf_id


def admit_tx(
    core: Core,
    wf_id: str,
    *,
    by: str,
    via: str,
    start_sha: str,
    message_id: str | None,
    first_step: str = "plan",  # M4b Task 1
    first_input: dict[str, Any] | None = None,  # M4b Task 1
    # M5 Task 2: the executor is pinned here, in the same compare-and-set.
    executor: str = "python",
    executor_version: str | None = None,
    executor_reason: str = "default",
    # end M5 Task 2
) -> str:
    """`draft -> active` and step 1 (`plan` for a delivery; a stack review
    opens with `stack_gate` or `review_pr` and its input); returns the first
    step's id."""
    _in_tx(core)
    # M4b Task 1: refused before anything is written.
    if first_step not in FIRST_STEPS:
        raise ValueError(
            f"unknown first step {first_step!r}; one of {list(FIRST_STEPS)}"
        )
    if first_input is not None and not isinstance(first_input, dict):
        raise TypeError("first_input must be a dict")
    # end M4b Task 1
    _check_executor(executor, executor_version)  # M5 Task 2: before any write
    now = core.now()
    cur = core.conn.execute(
        "UPDATE workflows SET status = 'active', admitted_at = ?, admitted_by = ?,"
        " admitted_via = ?, start_sha = ?, updated_at = ?,"
        " executor = ?, executor_version = ?"  # M5 Task 2
        " WHERE id = ? AND status = 'draft'",
        (now, by, via, start_sha, now, executor, executor_version, wf_id),
    )
    if cur.rowcount != 1:
        raise Conflict(f"workflow {wf_id} is not a draft")
    core._event(
        "workflow",
        wf_id,
        "workflow.admitted",
        by=by,
        via=via,
        message_id=message_id,
        start_sha=start_sha,
        executor=executor,  # M5 Task 2
        executor_version=executor_version,  # M5 Task 2
        executor_reason=executor_reason,  # M5 Task 2
    )
    return insert_step_tx(core, wf_id, first_step, input=first_input)  # M4b Task 1


def insert_step_tx(
    core: Core,
    wf_id: str,
    kind: str,
    *,
    purpose: str = "initial",
    input: dict[str, Any] | None = None,
    workspace_id: str | None = None,
    candidate_id: str | None = None,
) -> str:
    _in_tx(core)
    if kind not in STEP_KINDS:
        raise ValueError(f"unknown step kind {kind!r}")
    step_id = new_id("st")
    seq = core.conn.execute(
        "SELECT COALESCE(MAX(seq), 0) + 1 FROM workflow_steps WHERE workflow_id = ?",
        (wf_id,),
    ).fetchone()[0]
    try:
        core.conn.execute(
            "INSERT INTO workflow_steps (id, workflow_id, seq, kind, purpose, state,"
            " workspace_id, candidate_id, input_json, created_at)"
            " VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)",
            (
                step_id,
                wf_id,
                seq,
                kind,
                purpose,
                workspace_id,
                candidate_id,
                json.dumps(input or {}, sort_keys=True),
                core.now(),
            ),
        )
    except sqlite3.IntegrityError as exc:
        # SQLite names the columns, not the index: ask whether a step is open.
        marks = ",".join("?" * len(OPEN_STATES))
        if core.conn.execute(
            "SELECT 1 FROM workflow_steps WHERE workflow_id = ?"
            f" AND state IN ({marks})",
            (wf_id, *OPEN_STATES),
        ).fetchone():
            raise Conflict(f"workflow {wf_id} already has an open step") from exc
        raise
    _touch(core, wf_id)
    core._event(
        "workflow",
        wf_id,
        "step.created",
        step_id=step_id,
        kind=kind,
        seq=seq,
        purpose=purpose,
    )
    return step_id


def cas_step_tx(
    core: Core, step_id: str, expect: tuple[str, ...], to: str, **cols: Any
) -> bool:
    """Move a step from one of `expect` to `to`, setting allow-listed columns.
    False (and no event) when the step was not in `expect`.

    A step already in `to` (from == to) is not a move: the allow-listed
    columns are still set (compare-and-set on the state), but no timestamps
    change and no `step.state` event is written. A move that would open a
    second step in the workflow is `Conflict` (the one-open-step index)."""
    _in_tx(core)
    if not expect:
        raise ValueError("expect must name at least one state")
    unknown = set(cols) - _STEP_COLS
    if unknown:
        raise ValueError(f"cannot set {sorted(unknown)} on a step")
    if to not in OPEN_STATES + CLOSED_STATES:
        raise ValueError(f"unknown step state {to!r}")
    row = core.conn.execute(
        "SELECT workflow_id, state FROM workflow_steps WHERE id = ?", (step_id,)
    ).fetchone()
    if row is None:
        return False
    same = row["state"] == to
    sets, args = ["state = ?"], [to]
    for key, value in cols.items():
        column = "input_json" if key == "input" else key
        sets.append(f"{column} = ?")
        args.append(json.dumps(value, sort_keys=True) if key == "input" else value)
    if to == "running" and not same:
        sets.append("started_at = COALESCE(started_at, ?)")
        args.append(core.now())
    if to in CLOSED_STATES and not same:
        sets.append("finished_at = ?")
        args.append(core.now())
    marks = ",".join("?" * len(expect))
    try:
        cur = core.conn.execute(
            f"UPDATE workflow_steps SET {', '.join(sets)} WHERE id = ?"
            f" AND state IN ({marks})",
            (*args, step_id, *expect),
        )
    except sqlite3.IntegrityError as exc:
        raise Conflict(
            f"workflow {row['workflow_id']} already has an open step"
        ) from exc
    if cur.rowcount != 1:
        return False
    if same:
        if cols:
            _touch(core, row["workflow_id"])
        return True
    _touch(core, row["workflow_id"])
    core._event(
        "workflow",
        row["workflow_id"],
        "step.state",
        step_id=step_id,
        **{"from": row["state"]},
        to=to,
    )
    return True


def close_and_next_tx(
    core: Core,
    step_id: str,
    outcome: str,
    next_kind: str | None,
    *,
    purpose: str = "initial",
    input: dict[str, Any] | None = None,
    error: str | None = None,
    output_id: str | None = None,
) -> str | None:
    """Close the open step with `outcome`, then insert the next step (if any)
    and return its id."""
    if outcome not in CLOSED_STATES:
        raise ValueError(f"{outcome} is not a closed state")
    cols: dict[str, Any] = {}
    if error is not None:
        cols["error"] = error[:2000]
    if output_id is not None:
        cols["output_id"] = output_id
    if not cas_step_tx(core, step_id, OPEN_STATES, outcome, **cols):
        raise Conflict(f"step {step_id} is not open")
    if next_kind is None:
        return None
    return insert_step_tx(
        core, _wf_of_step(core, step_id), next_kind, purpose=purpose, input=input
    )


def set_status_tx(
    core: Core,
    wf_id: str,
    status: str,
    *,
    expect: tuple[str, ...] | None = None,
    **data: Any,
) -> bool:
    """Set the workflow status (compare-and-set when `expect` is given).
    `data` goes on the event; it may not use the keys `from` or `to`."""
    _in_tx(core)
    if status not in WORKFLOW_STATUSES:
        raise ValueError(f"unknown workflow status {status!r}")
    if clash := {"from", "to"} & set(data):
        raise ValueError(f"event data may not set {sorted(clash)}")
    row = core.conn.execute(
        "SELECT status FROM workflows WHERE id = ?", (wf_id,)
    ).fetchone()
    if row is None:
        return False
    sql = "UPDATE workflows SET status = ?, updated_at = ? WHERE id = ?"
    args: list[Any] = [status, core.now(), wf_id]
    if expect is not None:
        sql += f" AND status IN ({','.join('?' * len(expect))})"
        args.extend(expect)
    if core.conn.execute(sql, args).rowcount != 1:
        return False
    core._event(
        "workflow",
        wf_id,
        "workflow.status",
        **data,
        **{"from": row["status"]},
        to=status,
    )
    return True


def _counter(core: Core, wf_id: str, column: str) -> int:
    return core.conn.execute(
        f"SELECT {column} FROM workflows WHERE id = ?", (wf_id,)
    ).fetchone()[0]


def bump_cycle_tx(core: Core, wf_id: str, *, reason: str, source: str) -> int:
    _in_tx(core)
    _require_wf(core, wf_id)
    core.conn.execute(
        "UPDATE workflows SET cycles_used = cycles_used + 1, updated_at = ?"
        " WHERE id = ?",
        (core.now(), wf_id),
    )
    used = _counter(core, wf_id, "cycles_used")
    core._event(
        "workflow",
        wf_id,
        "workflow.cycle",
        reason=reason,
        source=source,
        cycles_used=used,
    )
    return used


def extend_cap_tx(core: Core, wf_id: str, *, by_whom: str) -> int:
    _in_tx(core)
    _require_wf(core, wf_id)
    core.conn.execute(
        "UPDATE workflows SET cycle_cap = cycle_cap + 1, updated_at = ? WHERE id = ?",
        (core.now(), wf_id),
    )
    cap = _counter(core, wf_id, "cycle_cap")
    core._event("workflow", wf_id, "workflow.cap_extended", by=by_whom, cycle_cap=cap)
    return cap


def bump_rebuilds_tx(core: Core, wf_id: str) -> int:
    """A counter, no event: the rebuild's own step.created records it."""
    _in_tx(core)
    _require_wf(core, wf_id)
    core.conn.execute(
        "UPDATE workflows SET rebuilds_used = rebuilds_used + 1, updated_at = ?"
        " WHERE id = ?",
        (core.now(), wf_id),
    )
    return _counter(core, wf_id, "rebuilds_used")


def set_approved_plan_tx(core: Core, wf_id: str, output_id: str) -> None:
    """NotFound for an unknown workflow; ValueError for an output that is not
    one of this workflow's steps'."""
    _in_tx(core)
    _require_wf(core, wf_id)
    owner = core.conn.execute(
        "SELECT s.workflow_id FROM step_outputs o"
        " JOIN workflow_steps s ON s.id = o.step_id WHERE o.id = ?",
        (output_id,),
    ).fetchone()
    if owner is None or owner[0] != wf_id:
        raise ValueError(f"output {output_id} is not an output of workflow {wf_id}")
    cur = core.conn.execute(
        "UPDATE workflows SET approved_plan_id = ?, updated_at = ? WHERE id = ?",
        (output_id, core.now(), wf_id),
    )
    if cur.rowcount != 1:
        raise NotFound(f"workflow {wf_id} not found")
    core._event("workflow", wf_id, "workflow.plan_approved", output_id=output_id)


def record_output_tx(
    core: Core,
    *,
    wf_id: str,
    step_id: str,
    run_id: str | None,
    kind: str,
    schema: str,
    author: str,
    status: str,
    body: dict[str, Any] | None,
    text: str | None,
    sha256: str,
    problems: list[str],
    version: int | None = None,
) -> str:
    """Store an output (accepted or rejected). Its event never carries the
    body or the text."""
    _in_tx(core)
    if status not in OUTPUT_STATUSES:
        raise ValueError(f"unknown output status {status!r}")
    _require_step_of(core, step_id, wf_id)
    out_id = new_id("so")
    core.conn.execute(
        "INSERT INTO step_outputs (id, step_id, run_id, kind, schema, author, status,"
        " version, body_json, text, sha256, problems_json, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            out_id,
            step_id,
            run_id,
            kind,
            schema,
            author,
            status,
            version,
            None if body is None else json.dumps(body, sort_keys=True),
            text,
            sha256,
            json.dumps(list(problems)),
            core.now(),
        ),
    )
    _touch(core, wf_id)
    core._event(
        "workflow",
        wf_id,
        "step.output",
        step_id=step_id,
        output_id=out_id,
        status=status,
        kind=kind,
        problems=list(problems)[:10],
    )
    return out_id


def bump_output_retries_tx(core: Core, step_id: str) -> int:
    """A counter, no event: the rejected output's step.output records it."""
    _in_tx(core)
    core.conn.execute(
        "UPDATE workflow_steps SET output_retries = output_retries + 1 WHERE id = ?",
        (step_id,),
    )
    return core.conn.execute(
        "SELECT output_retries FROM workflow_steps WHERE id = ?", (step_id,)
    ).fetchone()[0]


def add_workspace_tx(
    core: Core,
    *,
    task_id: str,
    kind: str,
    path: str,
    sha: str | None = None,
    candidate_id: str | None = None,
) -> str:
    """Register a live workspace. A live path registered twice raises the
    index's IntegrityError; the caller decides."""
    _in_tx(core)
    ws_id = new_id("ws")
    core.conn.execute(
        "INSERT INTO workspaces (id, task_id, kind, path, sha, candidate_id,"
        " created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (ws_id, task_id, kind, path, sha, candidate_id, core.now()),
    )
    core._event(
        "task",
        task_id,
        "workspace.created",
        workspace_id=ws_id,
        kind=kind,
        path=path,
        sha=sha,
        candidate_id=candidate_id,
    )
    return ws_id


def release_workspace_tx(core: Core, ws_id: str, reason: str) -> bool:
    """Mark a workspace released (the row stays). False if already released."""
    _in_tx(core)
    cur = core.conn.execute(
        "UPDATE workspaces SET released_at = ?, release_reason = ?"
        " WHERE id = ? AND released_at IS NULL",
        (core.now(), reason, ws_id),
    )
    if cur.rowcount != 1:
        return False
    task_id = core.conn.execute(
        "SELECT task_id FROM workspaces WHERE id = ?", (ws_id,)
    ).fetchone()[0]
    core._event(
        "task", task_id, "workspace.released", workspace_id=ws_id, reason=reason
    )
    return True


def link_run_tx(core: Core, step_id: str, run_id: str) -> None:
    """Record the run serving an open step (RunManager created it)."""
    _in_tx(core)
    marks = ",".join("?" * len(OPEN_STATES))
    cur = core.conn.execute(
        f"UPDATE workflow_steps SET run_id = ? WHERE id = ? AND state IN ({marks})",
        (run_id, step_id, *OPEN_STATES),
    )
    if cur.rowcount != 1:
        raise Conflict(f"step {step_id} is not open")
    wf_id = _wf_of_step(core, step_id)
    _touch(core, wf_id)
    core._event("workflow", wf_id, "step.run_linked", step_id=step_id, run_id=run_id)


def _wrap[**P, R](fn: Callable[P, R]) -> Callable[P, R]:
    """The same function in a transaction of its own."""

    def run(*args: P.args, **kwargs: P.kwargs) -> R:
        core = args[0]
        assert isinstance(core, Core)
        with core.tx():
            return fn(*args, **kwargs)

    run.__name__ = fn.__name__.removesuffix("_tx")
    run.__qualname__ = run.__name__
    run.__doc__ = fn.__doc__
    return run


create_workflow = _wrap(create_workflow_tx)
admit = _wrap(admit_tx)
insert_step = _wrap(insert_step_tx)
cas_step = _wrap(cas_step_tx)
close_and_next = _wrap(close_and_next_tx)
set_status = _wrap(set_status_tx)
bump_cycle = _wrap(bump_cycle_tx)
extend_cap = _wrap(extend_cap_tx)
bump_rebuilds = _wrap(bump_rebuilds_tx)
set_approved_plan = _wrap(set_approved_plan_tx)
record_output = _wrap(record_output_tx)
bump_output_retries = _wrap(bump_output_retries_tx)
add_workspace = _wrap(add_workspace_tx)
release_workspace = _wrap(release_workspace_tx)
link_run = _wrap(link_run_tx)


# M4 Task 14: candidates and verdicts. A candidate is a SHA Core measured
# (gitops.measure); freezing one supersedes every earlier live candidate of
# the workflow in the same transaction, and an approval of a superseded
# candidate goes stale (it binds a SHA that will not be published). A
# corrections_required verdict stays `accepted`: it is the record the next
# candidate's re-review answers.

CANDIDATE_STATUSES = (
    "frozen",
    "validating",
    "validated",
    "validation_failed",
    "reviewing",
    "approved",
    "corrections_required",
    "published",
    "superseded",
)
VERDICT_STATUSES = ("accepted", "stale")


def insert_candidate_tx(
    core: Core,
    *,
    wf_id: str,
    step_id: str,
    measured: Any,
    target_ref: str,
    branch: str,
    correction_of: str | None,
) -> str:
    """The `frozen` candidate row for `measured` (a gitops.Measured), its
    event, and the supersession of earlier candidates (and their approvals).
    `candidates.step_id` is unique: one candidate per freeze step."""
    _in_tx(core)
    _require_step_of(core, step_id, wf_id)
    seq = core.conn.execute(
        "SELECT COALESCE(MAX(seq), 0) + 1 FROM candidates WHERE workflow_id = ?",
        (wf_id,),
    ).fetchone()[0]
    older = core.conn.execute(
        "SELECT id, status FROM candidates WHERE workflow_id = ?"
        " AND status NOT IN ('superseded', 'published') ORDER BY seq",
        (wf_id,),
    ).fetchall()
    cand_id = new_id("cd")
    now = core.now()
    changed = [
        {"path": c.path, "added": c.added, "deleted": c.deleted} for c in measured.files
    ]
    core.conn.execute(
        "INSERT INTO candidates (id, workflow_id, step_id, seq, branch, head_sha,"
        " tree_sha, base_sha, target_ref, target_sha, changed_json, files_changed,"
        " insertions, deletions, agent_config_paths_json, correction_of, status,"
        " created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'frozen', ?, ?)",
        (
            cand_id,
            wf_id,
            step_id,
            seq,
            branch,
            measured.head_sha,
            measured.tree_sha,
            measured.base_sha,
            target_ref,
            measured.target_sha,
            json.dumps(changed),
            measured.total,
            measured.insertions,
            measured.deletions,
            json.dumps(list(measured.agent_config_paths)),
            correction_of,
            now,
            now,
        ),
    )
    _touch(core, wf_id)
    core._event(
        "workflow",
        wf_id,
        "candidate.frozen",
        candidate_id=cand_id,
        step_id=step_id,
        seq=seq,
        head_sha=measured.head_sha,
        base_sha=measured.base_sha,
        target_sha=measured.target_sha,
        files_changed=measured.total,
        agent_config_paths=list(measured.agent_config_paths),
        correction_of=correction_of,
    )
    for row in older:
        set_candidate_status_tx(
            core, row["id"], "superseded", expect=(row["status"],), by=cand_id
        )
        stale = core.conn.execute(
            "SELECT id FROM verdicts WHERE candidate_id = ? AND status = 'accepted'"
            " AND verdict = 'approved'",
            (row["id"],),
        ).fetchall()
        for v in stale:
            core.conn.execute(
                "UPDATE verdicts SET status = 'stale' WHERE id = ? AND status = ?",
                (v["id"], "accepted"),
            )
            core._event(
                "workflow",
                wf_id,
                "verdict.stale",
                verdict_id=v["id"],
                candidate_id=row["id"],
                reason=f"candidate superseded by {cand_id}",
            )
    return cand_id


def set_candidate_status_tx(
    core: Core,
    cand_id: str,
    status: str,
    *,
    expect: tuple[str, ...] | None = None,
    **data: Any,
) -> bool:
    """Compare-and-set a candidate's status (from one of `expect` when
    given), with a `candidate.status` event (`candidate.superseded` for a
    supersession). False (no event) when it lost or is already there;
    NotFound when the candidate does not exist."""
    _in_tx(core)
    if status not in CANDIDATE_STATUSES:
        raise ValueError(f"unknown candidate status {status!r}")
    if clash := {"from", "to"} & set(data):
        raise ValueError(f"event data may not set {sorted(clash)}")
    row = core.conn.execute(
        "SELECT workflow_id, status FROM candidates WHERE id = ?", (cand_id,)
    ).fetchone()
    if row is None:
        raise NotFound(f"candidate {cand_id} not found")
    if row["status"] == status:
        return False
    if expect is not None and row["status"] not in expect:
        return False
    cur = core.conn.execute(
        "UPDATE candidates SET status = ?, updated_at = ? WHERE id = ? AND status = ?",
        (status, core.now(), cand_id, row["status"]),
    )
    if cur.rowcount != 1:
        return False
    kind = "candidate.superseded" if status == "superseded" else "candidate.status"
    core._event(
        "workflow",
        row["workflow_id"],
        kind,
        candidate_id=cand_id,
        **data,
        **{"from": row["status"]},
        to=status,
    )
    return True


def insert_verdict_tx(
    core: Core,
    *,
    step: Any,
    run: Any,
    output_id: str,
    body: dict[str, Any],
    candidate_id: str,
    status: str,
    persona_id: str | None,
) -> str:
    """Store a checked verdict (`accepted`, or `stale` when its candidate
    moved on), bound to the step, run and output it came from."""
    _in_tx(core)
    if status not in VERDICT_STATUSES:
        raise ValueError(f"unknown verdict status {status!r}")
    vd_id = new_id("vd")
    core.conn.execute(
        "INSERT INTO verdicts (id, candidate_id, step_id, run_id, output_id, runtime,"
        " account, persona_id, verdict, reviewed_sha, base_sha, evidence_digest,"
        " status, packets_json, resolved_json, notes_json, summary_plain, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            vd_id,
            candidate_id,
            step.id,
            run.id if run is not None else None,
            output_id,
            run.runtime if run is not None else "unknown",
            run.account if run is not None else None,
            persona_id,
            body["verdict"],
            body["reviewed_sha"],
            body["base_sha"],
            body["evidence_digest"],
            status,
            json.dumps(body.get("packets") or []),
            json.dumps(body.get("resolved") or []),
            json.dumps(body.get("notes") or []),
            body["summary_plain"],
            core.now(),
        ),
    )
    wf_id = _wf_of_step(core, step.id)
    _touch(core, wf_id)
    core._event(
        "workflow",
        wf_id,
        "verdict.recorded",
        verdict_id=vd_id,
        candidate_id=candidate_id,
        step_id=step.id,
        verdict=body["verdict"],
        status=status,
        packets=len(body.get("packets") or []),
    )
    return vd_id


insert_candidate = _wrap(insert_candidate_tx)
set_candidate_status = _wrap(set_candidate_status_tx)

# end M4 Task 14


# M4 Task 15
# The publication journal (spec §8.3): every external effect is a
# `publication_ops` row, inserted `pending` with its full request, set
# `attempted` (attempts + 1) in its own committed transaction immediately
# before the call, and `succeeded` / `failed` / `uncertain` after it.
# `attempted` and `uncertain` are reconciled (ls-remote, gh pr list) before
# any retry. `op_key` is unique: inserting a key twice returns the first row.
# Event data says `op_kind` (an event's own `kind` is its event kind).
OP_KINDS = ("push", "pr")
OP_STATES = ("pending", "attempted", "succeeded", "failed", "uncertain")
_OP_EVENT_RECEIPT = ("number", "url", "sha", "adopted")


def insert_op_tx(
    core: Core,
    *,
    wf_id: str,
    candidate_id: str,
    kind: str,
    op_key: str,
    request: dict[str, Any],
) -> str:
    """The op row for `op_key`: inserted `pending`, or the existing row's id
    (never a second row; the key stays bound to the candidate that first
    used it)."""
    _in_tx(core)
    if kind not in OP_KINDS:
        raise ValueError(f"unknown publication op kind {kind!r}")
    row = core.conn.execute(
        "SELECT id FROM publication_ops WHERE op_key = ?", (op_key,)
    ).fetchone()
    if row is not None:
        return str(row["id"])
    _require_wf(core, wf_id)
    op_id = new_id("op")
    now = core.now()
    core.conn.execute(
        "INSERT INTO publication_ops (id, workflow_id, candidate_id, kind, op_key,"
        " state, attempts, request_json, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?)",
        (
            op_id,
            wf_id,
            candidate_id,
            kind,
            op_key,
            json.dumps(request, sort_keys=True),
            now,
            now,
        ),
    )
    _touch(core, wf_id)
    core._event(
        "workflow",
        wf_id,
        "publication.op",
        op_id=op_id,
        op_kind=kind,
        state="pending",
        attempts=0,
        candidate_id=candidate_id,
    )
    return op_id


def cas_op_tx(
    core: Core,
    op_id: str,
    expect: tuple[str, ...],
    to: str,
    *,
    receipt: dict[str, Any] | None = None,
    error: str | None = None,
    attempt: bool = False,
) -> bool:
    """Compare-and-set an op's state; False (and no event) when it was not in
    `expect`. `attempt` counts one more external call. The receipt is stored
    whole; the event carries only its number/url/sha/adopted."""
    _in_tx(core)
    if to not in OP_STATES or not expect or not set(expect) <= set(OP_STATES):
        raise ValueError(f"bad op transition {expect!r} -> {to!r}")
    row = core.conn.execute(
        "SELECT workflow_id, kind FROM publication_ops WHERE id = ?", (op_id,)
    ).fetchone()
    if row is None:
        return False
    sets, args = ["state = ?", "updated_at = ?"], [to, core.now()]
    if attempt:
        sets.append("attempts = attempts + 1")
    if receipt is not None:
        sets.append("receipt_json = ?")
        args.append(json.dumps(receipt, sort_keys=True))
    if error is not None:
        sets.append("error = ?")
        args.append(error[:2000])
    marks = ",".join("?" * len(expect))
    cur = core.conn.execute(
        f"UPDATE publication_ops SET {', '.join(sets)} WHERE id = ?"
        f" AND state IN ({marks})",
        (*args, op_id, *expect),
    )
    if cur.rowcount != 1:
        return False
    attempts = core.conn.execute(
        "SELECT attempts FROM publication_ops WHERE id = ?", (op_id,)
    ).fetchone()[0]
    _touch(core, row["workflow_id"])
    shown = {k: receipt[k] for k in _OP_EVENT_RECEIPT if receipt and k in receipt}
    core._event(
        "workflow",
        row["workflow_id"],
        "publication.op",
        op_id=op_id,
        op_kind=row["kind"],
        state=to,
        attempts=attempts,
        **shown,
        **({"error": error[:300]} if error else {}),
    )
    return True


def deliver_tx(
    core: Core,
    wf_id: str,
    *,
    candidate_id: str,
    step_id: str,
    receipt: dict[str, Any],
    notice_channel: str | None,
    notice: str,
) -> str | None:
    """The PR receipt is in: candidate `published`, the publish step
    `succeeded`, workflow `delivered`, event `workflow.delivered` (the PR
    url, `not_approved`, `notice_message_id`) and - plan review I10 - the
    "PR opened" notice row, all in the caller's transaction. Returns the
    notice's message id (None without a channel). NotFound for a candidate
    that is not this workflow's; Conflict when the step is no longer open or
    the workflow no longer active (a lost race)."""
    _in_tx(core)
    # M4 Wave 3 review A (M5): a superseded or already published candidate
    # is never (re)published: Conflict.
    cur = core.conn.execute(
        "UPDATE candidates SET status = 'published', updated_at = ?"
        " WHERE id = ? AND workflow_id = ?"
        " AND status NOT IN ('superseded', 'published')",
        (core.now(), candidate_id, wf_id),
    )
    if cur.rowcount != 1:
        row = core.conn.execute(
            "SELECT status FROM candidates WHERE id = ? AND workflow_id = ?",
            (candidate_id, wf_id),
        ).fetchone()
        if row is None:
            raise NotFound(f"candidate {candidate_id} of workflow {wf_id} not found")
        raise Conflict(f"candidate {candidate_id} is {row['status']}")
    if not cas_step_tx(core, step_id, OPEN_STATES, "succeeded"):
        raise Conflict(f"step {step_id} is not open")
    if not set_status_tx(
        core, wf_id, "delivered", expect=("active",), reason="pull request opened"
    ):
        raise Conflict(f"workflow {wf_id} is not active")
    message_id = None
    if notice_channel is not None:
        message_id = core._record_message_tx("core_to_user", notice_channel, notice)
        # Pair Task 4: "PR opened" is the task's PR-ready interrupt (held
        # while the operator has the task open, merged into its burst)
        from switchboard import attention_store
        from switchboard.attention import Event

        task_id = records.get_workflow(core, wf_id).task_id
        attention_store.record_tx(
            core,
            Event("pr.ready", f"pr_ready:{wf_id}", task_id, core.clock()),
            message_id=message_id,
        )
        # end Pair Task 4
    core._event(
        "workflow",
        wf_id,
        "workflow.delivered",
        candidate_id=candidate_id,
        step_id=step_id,
        url=receipt.get("url"),
        number=receipt.get("number"),
        head_sha=receipt.get("head_sha"),
        base_ref=receipt.get("base_ref"),
        draft=bool(receipt.get("draft")),
        author=receipt.get("author"),
        adopted=bool(receipt.get("adopted")),
        not_approved=bool(receipt.get("not_approved")),
        notice_message_id=message_id,
    )
    return message_id


# end M4 Task 15


# M5 Task 2
EXECUTORS = ("python", "langgraph")
END_NODE = "__end__"


def _check_executor(executor: str, version: str | None) -> None:
    if executor not in EXECUTORS:
        raise ValueError(f"unknown executor {executor!r}")
    if (executor == "langgraph") != (version is not None):
        raise ValueError("a langgraph workflow needs a graph version; python has none")


def set_executor_tx(core: Core, wf_id: str, *, to: str, by: str) -> None:
    """The operator's one-way repair (spec §7.4): langgraph -> python only."""
    _in_tx(core)
    if to != "python":
        raise ValueError("a workflow can only be moved to the python executor")
    cur = core.conn.execute(
        "UPDATE workflows SET executor = 'python', executor_version = NULL,"
        " updated_at = ? WHERE id = ? AND executor = 'langgraph'",
        (core.now(), wf_id),
    )
    if cur.rowcount != 1:
        raise Conflict(f"workflow {wf_id} is not on the langgraph executor")
    core._event(
        "workflow",
        wf_id,
        "workflow.executor_changed",
        to="python",
        frm="langgraph",
        by=by,
    )


def _primitive(value: Any) -> bool:
    if value is None or isinstance(value, (str, int, float, bool)):
        return True
    if isinstance(value, list):
        return all(_primitive(v) for v in value)
    if isinstance(value, dict):
        return all(isinstance(k, str) and _primitive(v) for k, v in value.items())
    return False


def ensure_graph_thread_tx(
    core: Core, wf_id: str, *, graph: str
) -> records.GraphThread:
    _in_tx(core)
    if (existing := records.graph_thread(core, wf_id)) is not None:
        return existing
    wf = records.get_workflow(core, wf_id)
    if wf.executor != "langgraph":
        raise ValueError(f"workflow {wf_id} runs on {wf.executor}, not langgraph")
    now = core.now()
    core.conn.execute(
        "INSERT INTO graph_threads (workflow_id, thread_id, graph, created_at,"
        " updated_at) VALUES (?, ?, ?, ?, ?)",
        (wf_id, wf_id, graph, now, now),
    )
    core._event("workflow", wf_id, "graph.thread_created", thread_id=wf_id, graph=graph)
    thread = records.graph_thread(core, wf_id)
    assert thread is not None
    return thread


def reset_graph_thread_tx(core: Core, wf_id: str, *, error: str) -> records.GraphThread:
    _in_tx(core)
    old = records.graph_thread(core, wf_id)
    if old is None:
        raise ValueError(f"workflow {wf_id} has no graph thread")
    gen = old.generation + 1
    new_id = f"{wf_id}:g{gen}"
    cur = core.conn.execute(
        "UPDATE graph_threads SET thread_id = ?, generation = ?, position_json = '{}',"
        " updated_at = ? WHERE workflow_id = ? AND generation = ?",
        (new_id, gen, core.now(), wf_id, old.generation),
    )
    if cur.rowcount != 1:
        raise Conflict(f"graph thread of {wf_id} changed meanwhile")
    core._event(
        "workflow",
        wf_id,
        "graph.thread_reset",
        old_thread_id=old.thread_id,
        thread_id=new_id,
        error=error[:500],
    )
    thread = records.graph_thread(core, wf_id)
    assert thread is not None
    return thread


def record_graph_position_tx(core: Core, wf_id: str, position: dict[str, Any]) -> None:
    _in_tx(core)
    if not _primitive(position):
        raise TypeError("a graph position holds JSON primitives only")
    core.conn.execute(
        "UPDATE graph_threads SET position_json = ?, invocations = invocations + 1,"
        " updated_at = ? WHERE workflow_id = ?",
        (json.dumps(position, sort_keys=True), core.now(), wf_id),
    )


def mark_diverged_tx(
    core: Core, wf_id: str, *, src: str, dst: str, step_id: str | None, action: str
) -> None:
    _in_tx(core)
    core.conn.execute(
        "UPDATE graph_threads SET diverged = diverged + 1, updated_at = ?"
        " WHERE workflow_id = ?",
        (core.now(), wf_id),
    )
    core._event(
        "workflow",
        wf_id,
        "graph.diverged",
        src=src,
        dst=dst,
        step_id=step_id,
        action=action,
    )


def end_graph_thread_tx(core: Core, wf_id: str, *, reason: str) -> bool:
    """X3: Core records a terminal workflow's thread as ended (no LangGraph
    call). False when there is no thread or it already ended."""
    _in_tx(core)
    thread = records.graph_thread(core, wf_id)
    if thread is None or thread.position.get("node") == END_NODE:
        return False
    now = core.now()
    ended = {"node": END_NODE, "reason": reason, "at": now}
    core.conn.execute(
        "UPDATE graph_threads SET position_json = ?, updated_at = ?"
        " WHERE workflow_id = ?",
        (json.dumps(ended, sort_keys=True), now, wf_id),
    )
    core._event("workflow", wf_id, "graph.thread_ended", by="core", reason=reason)
    return True


set_executor = _wrap(set_executor_tx)
ensure_graph_thread = _wrap(ensure_graph_thread_tx)
reset_graph_thread = _wrap(reset_graph_thread_tx)
record_graph_position = _wrap(record_graph_position_tx)
mark_diverged = _wrap(mark_diverged_tx)
end_graph_thread = _wrap(end_graph_thread_tx)
# end M5 Task 2
