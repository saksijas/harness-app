"""050 Task 2: the "what is going on" card of a task (spec 2026-11-03-048-050
§5, D7, D11).

Core writes every word of it from its own rows, never a model:
- `doing_now`: one line from the task's runs (or a composed task's agents),
  its pending question and its stage;
- `done_so_far`: up to DONE_MAX lines (stages done, agents done with their
  branch, an open PR);
- `why_stopped`: when the task or its latest run is failed, stopped, stalled
  or paused: `{kind, text, command, exit_code, by, at}`. Error kinds are
  turned into plain words by a fixed table (ERROR_WORDS). `command` and
  `exit_code` come from the run's newest failed tool call in its transcript
  (Codex results carry `exit_code`; a Claude Bash result says "Exit code N"),
  each cut to CUT characters;
- `subject_run_id`: the run the card is about (Explain asks about it);
- `restarted_as` / `restarted_from`: the start-over links (Task 8);
- `actions`: Retry, Resume and Start over with `enabled` and `why_not`
  (Task 4 on; empty until then).

Reads only, short indexed queries on the event loop.
"""

import json
import re
from datetime import datetime
from typing import Any

from switchboard.core.models import Run, Task
from switchboard.core.service import Core

DONE_MAX = 5
CUT = 200
CLOSED = ("done", "cancelled")
NOT_RECORDED = "stopped (who stopped it was not recorded)"
ERROR_WORDS = {
    "rate_limit": "the account hit its limit",
    "auth": "the account is logged out",
    "stalled": "no output for a while",
    "crash": "the agent process crashed",
    "policy": "a guard refused a command",
    "hook_config": "the worktree's hooks were refused",
    "egress": "a network rule refused a connection",
    "budget": "it used its budget",
    "internal": "Switchboard hit an internal error",
}
BY_WORDS = {
    "operator": "you",
    "orchestrator": "the orchestrator",
    "core": "Switchboard",
}
_EXIT = re.compile(r"(?:^|\n)\s*Exit code:?\s*(-?\d+)\b")


def error_words(kind: str | None, detail: str | None = None) -> str:
    """The plain words for an error kind; an unknown kind is named."""
    if not kind:
        return "it failed"
    return ERROR_WORDS.get(kind, f"it failed ({kind})")


def _cut(text: str) -> str:
    return text if len(text) <= CUT else text[:CUT]


def _json(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return None


def _command_of(args: Any, tool: str | None) -> str | None:
    if isinstance(args, dict):
        cmd = args.get("command") or args.get("cmd")
        if isinstance(cmd, list):
            return " ".join(str(c) for c in cmd)
        if isinstance(cmd, str):
            return cmd
    return tool


def failing_command(core: Core, run_id: str) -> tuple[str | None, int | None]:
    """(command, exit code) of the run's newest tool result marked as an
    error, from its own call (same run, same tool_id); either is None when
    the transcript does not show it."""
    row = core.conn.execute(
        "SELECT tool_id, tool, body FROM run_transcript WHERE run_id = ?"
        " AND kind = 'tool_result' AND is_error = 1 ORDER BY seq DESC LIMIT 1",
        (run_id,),
    ).fetchone()
    if row is None:
        return None, None
    call = None
    if row["tool_id"]:
        call = core.conn.execute(
            "SELECT tool, body FROM run_transcript WHERE run_id = ? AND tool_id = ?"
            " AND kind = 'tool_use' ORDER BY seq DESC LIMIT 1",
            (run_id, row["tool_id"]),
        ).fetchone()
    command = None
    if call is not None:
        command = _command_of(_json(call["body"]), call["tool"])
    code: int | None = None
    result = _json(row["body"])
    got = result.get("exit_code") if isinstance(result, dict) else None
    if isinstance(got, int) and not isinstance(got, bool):
        code = got
    else:
        text = result if isinstance(result, str) else row["body"]
        if m := _EXIT.search(text or ""):
            code = int(m.group(1))
    return (_cut(command) if command else None), code


# --- the parts ---------------------------------------------------------------


def _status_event(core: Core, run_id: str, status: str) -> dict[str, Any] | None:
    row = core.conn.execute(
        "SELECT at, data_json FROM events WHERE subject_type = 'run'"
        " AND subject_id = ? AND kind = 'run.status' ORDER BY id DESC LIMIT 20",
        (run_id,),
    ).fetchall()
    for r in row:
        data = _json(r["data_json"]) or {}
        if isinstance(data, dict) and data.get("status") == status:
            return {**data, "at": r["at"]}
    return None


def _composed_of(core: Core, task_id: str) -> tuple[str | None, Any]:
    """(the composed parent's id, the agent row) when `task_id` is a
    composed agent's child task; (None, None) otherwise."""
    from switchboard.compose import records

    row = core.conn.execute(
        "SELECT * FROM compose_agents WHERE agent_id = ?", (task_id,)
    ).fetchone()
    if row is None:
        return None, None
    return row["task_id"], records.Agent.from_row(row)


def _agent_failure_detail(core: Core, parent: str, agent_id: str) -> str | None:
    row = core.conn.execute(
        "SELECT text FROM notebook_entries WHERE task_id = ? AND author = 'core'"
        " AND text LIKE ? ORDER BY seq DESC LIMIT 1",
        (parent, f"Agent {agent_id} failed:%"),
    ).fetchone()
    return row["text"] if row is not None else None


def _subject(core: Core, task: Task, kind: str) -> tuple[Run | None, Any]:
    """The run the card is about, and its composed agent (or None): a
    composed parent's newest agent whose run failed, else its newest agent
    with a run; any other task's newest run."""
    from switchboard.compose import records

    if kind == "composed":
        agents = sorted(
            (a for a in records.agents(core, task.id) if a.run_id),
            key=lambda a: a.ordinal,
            reverse=True,
        )
        # 057 D3: an agent waiting for a limit's reset is what the card is about
        for a in agents:
            if a.state == "waiting" and a.run_id is not None:
                run = core.get_run(a.run_id)
                if _limit_wait(core, run) is not None:
                    return run, a
        for a in agents:
            assert a.run_id is not None
            if core.get_run(a.run_id).status == "failed":
                return core.get_run(a.run_id), a
        if agents:
            assert agents[0].run_id is not None
            return core.get_run(agents[0].run_id), agents[0]
        return None, None
    runs = core.list_runs(task_id=task.id)  # newest first
    _, agent = _composed_of(core, task.id)
    return (runs[0] if runs else None), agent


def _pending_workflow_question(core: Core, wf_id: str) -> dict[str, Any] | None:
    row = core.conn.execute(
        "SELECT id, kind, body_json FROM workflow_questions WHERE workflow_id = ?"
        " AND status = 'pending' ORDER BY created_at, rowid LIMIT 1",
        (wf_id,),
    ).fetchone()
    if row is None:
        return None
    return {"id": row["id"], "kind": row["kind"], "body": _json(row["body_json"]) or {}}


def _failed(
    core: Core, run: Run, agent: Any, body: dict[str, Any] | None
) -> dict[str, Any]:
    ev = _status_event(core, run.id, "failed") or {}
    kind = (body or {}).get("error_kind") or ev.get("error_kind")
    stalled = kind == "stalled"
    limited = kind == "rate_limit"  # 057 D3: a limit is never a crash
    words = error_words(kind)
    if stalled and isinstance((body or {}).get("stall"), dict):
        minutes = body["stall"].get("quiet_minutes") or body["stall"].get("minutes")
        if isinstance(minutes, int):
            words = f"no output for {minutes} minutes"
    detail = (body or {}).get("detail")
    if agent is not None and not detail:
        line = _agent_failure_detail(core, agent.task_id, agent.agent_id)
        if line and "(" in line:
            detail = line[line.index("(") + 1 :].rstrip(")")
    head = (
        f"Failed at agent {agent.agent_id} ({agent.capability})"
        if agent is not None
        else ("Stalled" if stalled else "Failed")
    )
    if limited:  # 057 D3
        head = head.replace("Failed", "Stopped", 1)
    text = f"{head}: {words}"
    if isinstance(detail, str) and detail.strip():
        text += f" ({_cut(' '.join(detail.split()))})"
    command, code = failing_command(core, run.id)
    return {
        "kind": "stalled" if stalled else "limit" if limited else "failed",
        "text": text,
        "command": command,
        "exit_code": code,
        "by": None,
        "at": ev.get("at") or run.last_activity_at,
    }


# 057 D3: a run waiting for its account's usage limit to reset
def _limit_wait(core: Core, run: Run) -> datetime | None:
    from switchboard.core import run_recovery

    if run.status not in ("starting", "running"):
        return None
    return run_recovery.open_wait(core, run.id)


def _hhmm(at: datetime) -> str:
    from datetime import UTC

    return at.astimezone(UTC).strftime("%H:%M UTC")


def _limited(run: Run, agent: Any, until: datetime) -> dict[str, Any]:
    who = f"agent {agent.agent_id}" if agent is not None else "the run"
    on = f" of {run.account}" if run.account else ""
    return {
        "kind": "limit",
        "text": f"Waiting for the usage limit{on} to reset at {_hhmm(until)}"
        f" ({who} resumes by itself)",
        "command": None,
        "exit_code": None,
        "by": None,
        "at": run.last_activity_at,
    }


# end 057 D3


def _stopped(core: Core, run: Run) -> dict[str, Any]:
    ev = _status_event(core, run.id, "stopped") or {}
    by = ev.get("by") if isinstance(ev.get("by"), str) else None
    if by is None:
        text = NOT_RECORDED
    else:
        text = f"Stopped by {BY_WORDS.get(by, by)}"
        reason = ev.get("reason")
        if isinstance(reason, str) and reason and reason != "close":
            text += f": {_cut(reason)}"
    return {
        "kind": "stopped",
        "text": text,
        "command": None,
        "exit_code": None,
        "by": by,
        "at": ev.get("at") or run.last_activity_at,
    }


def _paused(record: dict[str, Any]) -> dict[str, Any]:
    by = record.get("by") if isinstance(record.get("by"), str) else None
    text = f"Paused by {BY_WORDS.get(by or '', by or 'someone')}"
    if isinstance(record.get("reason"), str) and record["reason"]:
        text += f": {_cut(record['reason'])}"
    return {
        "kind": "paused",
        "text": text,
        "command": None,
        "exit_code": None,
        "by": by,
        "at": record.get("at"),
    }


def _minutes(seconds: int | None) -> str:
    if seconds is None:
        return ""
    return f"{max(seconds // 60, 0)} min"


def _doing_now(
    core: Core, task: Task, run: Run | None, agent: Any, waiting: str | None,
    paused: bool, now: datetime,
) -> str:  # fmt: skip
    from switchboard.core import progress

    if task.status == "done":
        return "This task is done."
    if task.status == "cancelled":
        return "This task was cancelled."
    if paused:
        return "Paused: nothing new starts until it is resumed."
    if waiting:
        return f"Waiting for your answer: {waiting}"
    if task.status == "queued":
        return "Queued: waiting for a free run slot or account."
    if run is None:
        return "Nothing has started yet."
    who = (
        f"Agent {agent.agent_id} ({agent.capability})"
        if agent is not None
        else "The agent"
    )
    if run.status in ("starting", "running"):
        facts = progress._run_facts(core, run, now)
        bits = [f"turn {facts['turns']}"] if facts["turns"] else []
        if m := _minutes(facts["elapsed_seconds"]):
            bits.append(m)
        tail = f" ({', '.join(bits)})" if bits else ""
        return f"{who} is working{tail}."
    if run.status == "idle":
        return f"{who} finished its turn and waits for a message."
    if run.status == "waiting":
        return f"{who} is waiting for an answer."
    if run.status == "failed":
        return f"{who} failed; nothing is running."
    return f"{who} has stopped; nothing is running."


def _limit_now(agent: Any, until: datetime) -> str:
    who = (
        f"Agent {agent.agent_id} ({agent.capability})"
        if agent is not None
        else "The agent"
    )
    return (
        f"{who} is waiting for its account's usage limit to reset"
        f" ({_hhmm(until)}); it resumes by itself."
    )


def _done_so_far(core: Core, task: Task, kind: str) -> list[str]:
    from switchboard.compose import records

    lines: list[str] = []
    if kind == "composed":
        c = records.get(core, task.id)
        # 038 D8: a review that fell back to Claude says so first
        from switchboard.compose import review_fallback

        for a in records.agents(core, task.id):
            if a.capability == "review" and (
                said := review_fallback.note(core, a.agent_id)
            ):
                lines.append(f"Agent {a.agent_id} (review): {said}")
        # end 038
        # 074: a review asked again, or skipped by the round's quorum
        from switchboard.compose import review_quorum

        for a in records.agents(core, task.id):
            if said := review_quorum.card_line(core, a):
                lines.append(said)
        # end 074
        # 029 D5: an approval (or a builder's pass) that admits a failure
        from switchboard.compose import admission_check

        for a in records.agents(core, task.id):
            if flagged := admission_check.flag_line(core, a):
                lines.append(flagged)
        # end 029
        if c.plan_approved_at and c.plan_approved_by == "operator_message":
            lines.append("Plan waived on the operator's message")  # direct mode
        elif c.plan_approved_at:
            lines.append(f"Plan approved by {c.plan_approved_by or 'the operator'}")
        for a in records.agents(core, task.id):
            if a.state == "done":
                on = f" on {a.branch}" if a.branch else ""
                lines.append(f"Agent {a.agent_id} ({a.capability}) done{on}")
        if c.pr_url:
            lines.append(f"PR opened: {c.pr_url}")
    else:
        from switchboard.web.task_stage import stage_of

        try:
            stage, _ = stage_of(core, task)
        except Exception:  # a stage that cannot be read leaves the line out
            stage = None
        if stage is not None:
            for name, state in stage.states.items():
                if state == "done":
                    lines.append(f"{name.capitalize()}: done")
        for r in core.list_runs(task_id=task.id):
            if r.status == "done":
                lines.append(f"Run {r.id} done on {r.branch}")
                break
    return lines[:DONE_MAX]


def _link(core: Core, task_id: str, kind: str) -> dict[str, str] | None:
    for ev in reversed(core.events_for("task", task_id)):
        if ev["kind"] == kind and isinstance(ev.get("task_id"), str):
            row = core.conn.execute(
                "SELECT title FROM tasks WHERE id = ?", (ev["task_id"],)
            ).fetchone()
            title = row["title"] if row is not None else ev["task_id"]
            return {"task_id": ev["task_id"], "title": title}
    return None


def situation(
    core: Core, task_id: str, now: datetime | None = None, config: Any = None
) -> dict[str, Any]:
    """The card of `task_id` (see the module docstring). NotFound for an
    unknown task. 050 Task 4: with `config`, the card's actions
    (core/recovery.actions_for)."""
    from switchboard.workflow import control
    from switchboard.workflow import records as wf_records

    task = core.get_task(task_id)  # NotFound
    now = now or core.clock()
    wf = wf_records.workflow_for_task(core, task_id)
    kind = (
        "manual"
        if wf is None
        else {"composed": "composed", "review_stack": "stack"}.get(wf.kind, "delivery")
    )
    run, agent = _subject(core, task, kind)
    open_ = task.status not in CLOSED
    # what waits on the operator: a run's question, else the workflow's
    pending = core.pending_question_for(run.id) if run is not None else None
    wq = _pending_workflow_question(core, wf.id) if wf is not None else None
    record = control.paused(core, wf.id) if wf is not None and open_ else None
    why: dict[str, Any] | None = None
    limit_until = _limit_wait(core, run) if run is not None and open_ else None
    if open_ and record is not None:
        why = _paused(record)
    elif limit_until is not None and run is not None:  # 057 D3
        why = _limited(run, agent, limit_until)
    elif open_ and pending is not None and pending.kind == "failure":
        why = _failed(core, pending_run(core, pending, run), agent, pending.body)
    elif open_ and wq is not None and wq["kind"] == "failure" and run is not None:
        why = _failed(core, run, None, wq["body"])
    elif run is not None and run.status == "failed" and (open_ or agent is not None):
        why = _failed(core, run, agent, None)
    elif open_ and run is not None and run.status == "stopped":
        why = _stopped(core, run)
    waiting = None
    if pending is not None:
        waiting = "a failure" if pending.kind == "failure" else pending.kind
    elif wq is not None:
        waiting = str(wq["kind"]).replace("_", " ")
    if why is not None and why["kind"] in ("failed", "stalled") and waiting:
        waiting = f"what to do about it ({why['kind']})"
    return {
        "task_id": task.id,
        "title": task.title,
        "status": task.status,
        "kind": kind,
        "doing_now": _doing_now(
            core, task, run, agent, waiting, record is not None, now
        )
        if limit_until is None or record is not None or waiting
        else _limit_now(agent, limit_until),  # 057 D3
        "done_so_far": _done_so_far(core, task, kind),
        "why_stopped": why,
        "subject_run_id": run.id if run is not None else None,
        "restarted_as": _link(core, task.id, "task.restarted_as"),
        "restarted_from": _link(core, task.id, "task.restarted_from"),
        "actions": _actions(core, config, task.id),
    }


def _actions(core: Core, config: Any, task_id: str) -> list[dict[str, Any]]:
    if config is None:
        return []
    from switchboard.core import recovery

    return recovery.actions_for(core, config, task_id)


def pending_run(core: Core, q: Any, fallback: Run | None) -> Run:
    if q.run_id:
        return core.get_run(q.run_id)
    assert fallback is not None
    return fallback
