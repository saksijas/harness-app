"""050: Retry, Resume and Start over (spec 2026-11-03-048-050 §6, D8-D12).

One place for the three actions and their rules: the card's buttons
(`web/situation_api.py`) and the orchestrator's tools (`retry_task`,
`resume_task`, `start_over_task`) call these functions; `actions_for` says
which apply now, with a reason when one does not.

Retry runs the failed part again on the same branch, the failure fed in:
- a run's pending failure question that offers `retry` (a manual run, a
  stall's Continue too): answered `{"action": "retry"}` (RunManager's
  existing resume of the same session, told why it failed);
- a stack review's failed step: its workflow failure question answered
  `{"action": "retry_step"}`;
- a composed task's failed agent: `compose/agents.respawn` (plan Q5).
At most `settings.tasks.retry_limit` per task, counted from `task.retried`
events (less `task.retry_failed`). The event is written before any await,
so a second press finds the agent already retried (one respawn).
"""

import logging
import re
from typing import Any

from switchboard.core.models import Question, Task
from switchboard.core.service import Core

log = logging.getLogger(__name__)

RETRIED = "task.retried"
RETRY_FAILED = "task.retry_failed"
CLOSED = ("done", "cancelled")
CLOSED_TEXT = "closed: use Start over"
RETRY_LIMIT_TEXT = "{n} retries used: start over or ask in Chat"
NOTHING_FAILED = "nothing failed that a retry can run again"
HOOK_TEXT = "a retry would only meet the worktree hook guard again"


class Refused(Exception):
    """The action cannot run now: `status` is the HTTP status to answer."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


# --- reads -------------------------------------------------------------------


def retries_used(core: Core, task_id: str) -> int:
    row = core.conn.execute(
        "SELECT SUM(kind = ?) - SUM(kind = ?) FROM events WHERE subject_type = 'task'"
        " AND subject_id = ? AND kind IN (?, ?)",
        (RETRIED, RETRY_FAILED, task_id, RETRIED, RETRY_FAILED),
    ).fetchone()
    return int(row[0] or 0)


def _run_failure(core: Core, task_id: str) -> Question | None:
    """The pending failure question of one of the task's runs."""
    for run in core.list_runs(task_id=task_id):
        q = core.pending_question_for(run.id)
        if q is not None and q.kind == "failure":
            return q
    return None


def _workflow_failure(core: Core, task_id: str) -> Question | None:
    """The task's workflow's pending failure question that offers
    `retry_step` (a stack review's failed step)."""
    from switchboard.workflow import records

    wf = records.workflow_for_task(core, task_id)
    if wf is None:
        return None
    row = core.conn.execute(
        "SELECT * FROM workflow_questions WHERE workflow_id = ? AND status = 'pending'"
        " AND kind = 'failure' ORDER BY created_at, rowid LIMIT 1",
        (wf.id,),
    ).fetchone()
    if row is None:
        return None
    q = Question.from_workflow_row(row)
    return q if "retry_step" in (q.body.get("actions") or []) else None


def _retried_agents(core: Core, task_id: str) -> set[str]:
    return {
        ev["agent_id"]
        for ev in core.events_for("task", task_id)
        if ev["kind"] == RETRIED and isinstance(ev.get("agent_id"), str)
    }


def failed_agent(core: Core, task: Task) -> Any:
    """The composed agent a Retry respawns, or None: for a composed parent,
    its newest ended agent whose run failed and that was not retried yet;
    for an agent's own child task, that agent (same conditions)."""
    from switchboard.compose import records

    row = core.conn.execute(
        "SELECT task_id FROM compose_agents WHERE agent_id = ?", (task.id,)
    ).fetchone()
    parent = row["task_id"] if row is not None else task.id
    if row is None and not records.is_composed(core, task.id):
        return None
    done = _retried_agents(core, parent)
    agents = records.agents(core, parent)
    if row is not None:
        agents = [a for a in agents if a.agent_id == task.id]
    for a in sorted(agents, key=lambda a: a.ordinal, reverse=True):
        if a.state not in records.ENDED_STATES or a.agent_id in done or not a.run_id:
            continue
        if core.get_run(a.run_id).status == "failed":
            return a
    return None


def _retry_target(core: Core, task: Task) -> tuple[str, Any] | None:
    if (q := _run_failure(core, task.id)) is not None and "retry" in (
        q.body.get("actions") or []
    ):
        return "answer", q
    if (q := _workflow_failure(core, task.id)) is not None:
        return "answer_step", q
    if (a := failed_agent(core, task)) is not None:
        return "respawn", a
    return None


def _retry_rule(core: Core, config: Any, task: Task) -> tuple[bool, str | None]:
    if task.status in CLOSED:
        return False, CLOSED_TEXT
    from switchboard.core import knobs  # 054 Task 2: crew may tune it

    limit = knobs.value(core, config.settings, "tasks.retry_limit")
    target = _retry_target(core, task)
    if target is None:
        q = _run_failure(core, task.id)
        if q is not None and q.body.get("error_kind") == "hook_config":
            return False, HOOK_TEXT
        return False, NOTHING_FAILED
    if retries_used(core, _counted_task(core, task)) >= limit:
        return False, RETRY_LIMIT_TEXT.format(n=limit)
    return True, None


def _counted_task(core: Core, task: Task) -> str:
    """Retries count on the composed parent for an agent's child task."""
    row = core.conn.execute(
        "SELECT task_id FROM compose_agents WHERE agent_id = ?", (task.id,)
    ).fetchone()
    return row["task_id"] if row is not None else task.id


def actions_for(core: Core, config: Any, task_id: str) -> list[dict[str, Any]]:
    """The card's actions now: each `{name, enabled, why_not}`."""
    task = core.get_task(task_id)
    out = []
    ok, why = _retry_rule(core, config, task)
    out.append({"name": "retry", "enabled": ok, "why_not": why})
    target, why = _resume_target(core, task)
    out.append({"name": "resume", "enabled": target is not None, "why_not": why})
    why = _start_over_refusal(core, task)  # 050 Task 8
    out.append({"name": "start_over", "enabled": why is None, "why_not": why})
    return out


# --- Retry -------------------------------------------------------------------


def _why_text(core: Core, task_id: str) -> str:
    from switchboard.core import situation

    why = situation.situation(core, task_id).get("why_stopped") or {}
    text = why.get("text") or "it failed"
    if why.get("command"):
        code = why.get("exit_code")
        text += f"; `{why['command']}` exited {code if code is not None else '?'}"
    return text


async def retry(manager: Any, task_id: str, *, by: str, via: str) -> dict[str, Any]:
    """Run the task's failed part again (see the module docstring). Refused
    409 when nothing can be retried or the limit is used, 404 for an
    unknown task (NotFound)."""
    core = manager.core
    task = core.get_task(task_id)  # NotFound
    ok, why = _retry_rule(core, manager.config, task)
    if not ok:
        raise Refused(409, why or NOTHING_FAILED)
    target = _retry_target(core, task)
    assert target is not None
    how, what = target
    counted = _counted_task(core, task)
    data: dict[str, Any] = {"how": how, "by": by, "via": via}
    if how == "respawn":
        data["agent_id"] = what.agent_id
    else:
        data["question_id"] = what.id
    note = _why_text(core, task_id) if how == "respawn" else ""
    core.record_task_event(counted, RETRIED, **data)  # before any await
    try:
        if how == "answer":
            await manager.answer(what.id, {"action": "retry"}, via=via)
            return {"how": "answered", "question_id": what.id}
        if how == "answer_step":
            await manager.answer(what.id, {"action": "retry_step"}, via=via)
            return {"how": "answered", "question_id": what.id}
        from switchboard.compose import agents as compose_agents

        new = await compose_agents.respawn(
            manager, core, manager.config, what.agent_id, why=note
        )
        return {"how": "respawned", "agent_id": new.agent_id, "of": what.agent_id}
    except Refused:
        raise
    except Exception as exc:
        core.record_task_event(counted, RETRY_FAILED, error=str(exc)[:300])
        log.warning("retry of %s failed: %s", task_id, exc)
        raise Refused(409, f"the retry did not start: {str(exc)[:300]}") from exc


# --- Resume (050 Task 5) ---------------------------------------------------

NOTHING_STOPPED = "nothing is stopped or paused"
RESUMED = "task.resumed"


def _stall_question(core: Core, task_id: str) -> tuple[Question, str] | None:
    """A pending failure question that carries a stall (a run's or a
    workflow step's) and its Continue action (plan Q8)."""
    from switchboard.workflow import records

    candidates: list[Question] = []
    if (q := _run_failure(core, task_id)) is not None:
        candidates.append(q)
    wf = records.workflow_for_task(core, task_id)
    if wf is not None:
        row = core.conn.execute(
            "SELECT * FROM workflow_questions WHERE workflow_id = ?"
            " AND status = 'pending' AND kind = 'failure'"
            " ORDER BY created_at, rowid LIMIT 1",
            (wf.id,),
        ).fetchone()
        if row is not None:
            candidates.append(Question.from_workflow_row(row))
    for q in candidates:
        if not isinstance(q.body.get("stall"), dict):
            continue
        offered = q.body.get("actions") or []
        first = q.body.get("recommended")
        for action in (first, "retry", "retry_step"):
            if action in offered and action in ("retry", "retry_step"):
                return q, action
    return None


def _stopped_run(core: Core, task: Task) -> Any:
    """The manual task's newest run when it is stopped with a session and
    no other run of the task is live."""
    runs = core.list_runs(task_id=task.id)  # newest first
    if not runs or task.workflow != "manual":
        return None
    if any(r.status not in ("done", "stopped", "failed") for r in runs):
        return None
    newest = runs[0]
    if newest.status != "stopped" or not newest.session_id:
        return None
    composed = core.conn.execute(
        "SELECT 1 FROM compose_agents WHERE agent_id = ?", (task.id,)
    ).fetchone()
    jam = core.conn.execute(
        "SELECT 1 FROM jams WHERE task_id = ?", (task.id,)
    ).fetchone()
    return None if composed or jam else newest


def _resume_target(core: Core, task: Task) -> tuple[tuple[str, Any] | None, str | None]:
    from switchboard.workflow import control, records

    if task.status in CLOSED:
        return None, CLOSED_TEXT
    wf = records.workflow_for_task(core, task.id)
    if wf is not None and wf.kind == "composed" and control.is_paused(core, wf.id):
        return ("unpause", wf), None
    if (got := _stall_question(core, task.id)) is not None:
        return ("continue", got), None
    if (run := _stopped_run(core, task)) is not None:
        return ("resume_run", run), None
    return None, NOTHING_STOPPED


async def resume(manager: Any, task_id: str, *, by: str, via: str) -> dict[str, Any]:
    """Continue a stopped or paused task where it was (spec §6 Resume):
    a paused composed task is unpaused (`control.resume`), a stall is
    continued (its question's Continue), a stopped manual run resumes its
    session in a new run (`RunManager.resume_stopped`). Refused 409 with
    why when none applies."""
    from switchboard.workflow import control

    core = manager.core
    task = core.get_task(task_id)  # NotFound
    target, why = _resume_target(core, task)
    if target is None:
        raise Refused(409, why or NOTHING_STOPPED)
    how, what = target
    try:
        if how == "unpause":
            engine = manager.workflow_guard
            if engine is None:
                raise Refused(409, "composed tasks are not running in this daemon")
            await control.resume(engine, task_id, by=by, via=via, message_id=None)
            out: dict[str, Any] = {"how": "unpaused"}
        elif how == "continue":
            q, action = what
            await manager.answer(q.id, {"action": action}, via=via)
            out = {"how": "continued", "question_id": q.id}
        else:
            run = await manager.resume_stopped(what.id)
            out = {"how": "resumed_run", "run_id": run.id if run else None,
                   "of": what.id}  # fmt: skip
    except (control.ControlRefused, ValueError) as exc:
        raise Refused(409, str(exc)) from exc
    core.record_task_event(task_id, RESUMED, by=by, via=via, **out)
    return out


# --- Start over (050 Task 8) -------------------------------------------------

STARTED_AS = "task.restarted_as"
STARTED_FROM = "task.restarted_from"
PR_CLOSE_FAILED = "task.pr_close_failed"
PUSH_IN_FLIGHT = "a push is in flight: try again in a minute"
SUPERSEDED = "Superseded by {link}"
_ATTEMPT = re.compile(r"^(?P<base>.*) \(attempt (?P<n>\d+)\)$")
_PR_NUMBER = re.compile(r"/pull/(\d+)(?:$|[/?#])")


def _restarted_as(core: Core, task_id: str) -> str | None:
    for ev in reversed(core.events_for("task", task_id)):
        if ev["kind"] == STARTED_AS and isinstance(ev.get("task_id"), str):
            return ev["task_id"]
    return None


# 091 Task 7 fix 1
NATIVE_START_OVER = (
    "start over does not apply to a native task: message its session, or "
    "open a new task."
)
# end 091 Task 7 fix 1


def _start_over_refusal(core: Core, task: Task) -> str | None:
    """Why the task cannot be started over, or None (plan Q9)."""
    from switchboard.workflow import records

    if (new := _restarted_as(core, task.id)) is not None:
        return f"started over already as {new}"
    if core.conn.execute(
        "SELECT 1 FROM compose_agents WHERE agent_id = ?", (task.id,)
    ).fetchone():
        return "an agent of a composed task: start the composed task over"
    if core.conn.execute("SELECT 1 FROM jams WHERE task_id = ?", (task.id,)).fetchone():
        return "a jam is not started over: open a new jam"
    # 091 Task 7 fix 1: a native task keeps its session
    if core.conn.execute(
        "SELECT 1 FROM native_tasks WHERE task_id = ?", (task.id,)
    ).fetchone():
        return NATIVE_START_OVER
    # end 091 Task 7 fix 1
    wf = records.workflow_for_task(core, task.id)
    if wf is not None and wf.kind == "review_stack":
        return "a stack review is rerun from its page"
    if wf is not None and wf.kind != "composed":
        return "this kind of task is not started over"
    return None


def attempt_title(title: str) -> str:
    """`title (attempt N+1)`; a first start over is attempt 2."""
    if m := _ATTEMPT.match(title):
        return f"{m.group('base')} (attempt {int(m.group('n')) + 1})"
    return f"{title} (attempt 2)"


def _old_prs(core: Core, task: Task) -> list[tuple[str, str | None, int]]:
    """(url, slug or None, number) of the task's PRs to close: a composed
    task's stack (or its one PR), and its PR watches still open."""
    from switchboard.compose import finish, records

    urls: list[str] = []
    if records.is_composed(core, task.id):
        urls.extend(finish.pr_urls_of(core, records.get(core, task.id)))
    out: list[tuple[str, str | None, int]] = []
    for url in urls:
        if m := _PR_NUMBER.search(url):
            out.append((url, None, int(m.group(1))))
    for row in core.conn.execute(
        "SELECT url, slug, number FROM pr_watches WHERE task_id = ?"
        " AND state != 'stopped'",
        (task.id,),
    ):
        if row["url"] not in [u for u, _, _ in out]:
            out.append((row["url"], row["slug"], int(row["number"])))
    return out


def _read_blob(repo: Any, blob: str) -> bytes:
    """The plan file's bytes by its blob id (blocking git)."""
    import subprocess

    done = subprocess.run(
        ["git", "-C", str(repo.path), "cat-file", "blob", blob],
        capture_output=True, timeout=30, check=True,
    )  # fmt: skip
    return done.stdout


async def _keep_plan(manager: Any, old: Task, new_id: str) -> str | None:
    """Copy the old composed task's plan into the new one, approved by the
    operator (plan Q10); None when done, else the warning."""
    import asyncio

    from switchboard.compose import approval, notebook, records

    core, config = manager.core, manager.config
    c = records.get(core, old.id)
    if not (c.plan_ref and c.plan_commit and c.plan_blob):
        return "the old task has no recorded plan to keep"
    try:
        repo = config.repo(old.repo)
        data = await asyncio.to_thread(_read_blob, repo, c.plan_blob)
    except Exception as exc:
        return f"the plan could not be read ({type(exc).__name__}); plan again"
    path = c.plan_ref.partition(":")[2]
    kept = None
    try:
        with core.tx():
            kept = approval.record_plan_tx(
                core, new_id, plan_ref=c.plan_ref, path=path, commit=c.plan_commit,
                blob=c.plan_blob, data=data,
                state_dir=config.settings.db_path.parent,
            )  # fmt: skip
            records.update_tx(
                core, new_id, plan_approved_at=core.now(), plan_approved_by="operator"
            )
            notebook.core_line_tx(
                core, new_id,
                f"Plan kept from {old.id} and approved by the operator: "
                f"{c.plan_ref} at {c.plan_commit}. Start build agents from "
                f"checkout_ref {c.plan_commit}, so the plan is in the branch.",
            )  # fmt: skip
    except Exception as exc:
        if kept is not None:
            kept.unlink(missing_ok=True)
        return f"the plan could not be copied ({type(exc).__name__}); plan again"
    return None


async def _close_prs(
    manager: Any, old: Task, link: str, runner: Any = None
) -> tuple[list[str], list[str]]:
    from switchboard.core.github import github_auth
    from switchboard.workflow import github_pr, intake

    core, config = manager.core, manager.config
    prs = _old_prs(core, old)
    closed: list[str] = []
    warnings: list[str] = []
    if not prs:
        return closed, warnings
    auth = github_auth(config)
    try:
        default_slug = intake.slug_for(config.repo(old.repo))
    except Exception:
        default_slug = None
    for url, slug, number in prs:
        slug = slug or default_slug
        if auth is None or slug is None:
            warnings.append(f"GitHub is not set up here: close {url} by hand")
            continue
        try:
            kw = {"runner": runner} if runner is not None else {}
            await github_pr.close_pr(
                auth, slug=slug, number=number,
                comment=SUPERSEDED.format(link=link), **kw,
            )  # fmt: skip
            closed.append(url)
        except Exception as exc:
            warnings.append(f"{url} was not closed: {str(exc)[:200]}")
            core.record_task_event(old.id, PR_CLOSE_FAILED, url=url,
                                   error=str(exc)[:300])  # fmt: skip
    return closed, warnings


async def start_over(
    manager: Any,
    task_id: str,
    *,
    keep_plan: bool | None,
    by: str,
    via: str,
    link: Any,
) -> dict[str, Any]:
    """A new attempt of the task's brief from fresh main (spec §6 Start
    over; plan Q9-Q11): a new task (" (attempt N)"), its plan copied and
    approved when kept (the default when one is approved), the old task
    closed `cancelled` and its open PRs closed with "Superseded by <link>",
    the two linked by `task.restarted_as` / `task.restarted_from`. `link`
    maps a task id to its dashboard URL. Refused 409 before anything is
    written: a push in flight, a task that is not started over. A failed PR
    close or a close that fails after the new task exists is a warning."""
    from switchboard.compose import admit, records
    from switchboard.core.runs import PublicationInProgress

    core, config = manager.core, manager.config
    old = core.get_task(task_id)  # NotFound
    if (why := _start_over_refusal(core, old)) is not None:
        raise Refused(409, why)
    is_open = old.status not in CLOSED
    guard = manager.workflow_guard
    if is_open and guard is not None and old.workflow != "manual":
        try:
            guard.before_close(old)
        except PublicationInProgress as exc:
            raise Refused(409, PUSH_IN_FLIGHT) from exc
    title = attempt_title(old.title)
    warnings: list[str] = []
    plan_kept = False
    if old.workflow == "composed":
        c = records.get(core, old.id)
        # direct mode: a waiver is no plan to keep
        keep = (
            keep_plan
            if keep_plan is not None
            else bool(c.plan_approved_at and c.plan_ref)
        )
        got = admit.admit_composed(
            core, config, title=title, repo=old.repo, goal=old.body or old.title,
            started_by="operator", origin=old.origin or "dashboard",
            linear_id=old.linear_id, github_issue=old.github_issue,
            as_native=False,  # 091 Task 7 fix 1: a task keeps its kind
        )  # fmt: skip
        if got.error is not None or got.task is None:
            raise Refused(409, got.error or "the new task was not admitted")
        new_id = got.task.id
        if keep:
            problem = await _keep_plan(manager, old, new_id)
            plan_kept = problem is None
            if problem:
                warnings.append(problem)
    else:
        new = core.create_task(
            title, old.repo, body=old.body, linear_id=old.linear_id,
            runtime=old.default_runtime, mode=old.mode, persona_id=old.persona_id,
            workflow="manual", origin=old.origin,
        )  # fmt: skip
        new_id = new.id
        if old.github_issue:
            with core.tx():
                core.conn.execute(
                    "UPDATE tasks SET github_issue = ? WHERE id = ?",
                    (old.github_issue, new_id),
                )
    with core.tx():  # `task_id` is the event's data here, not its subject
        core._event("task", old.id, STARTED_AS, task_id=new_id, by=by, via=via)
        core._event("task", new_id, STARTED_FROM, task_id=old.id, by=by, via=via)
    if is_open:
        try:
            if old.workflow == "composed":  # its agents end first (close does not)
                from switchboard.compose import agents as compose_agents

                for a in records.agents(core, old.id):
                    if a.state not in records.ENDED_STATES:
                        await compose_agents.stop(manager, core, a.agent_id, by=by)
            await manager.close_task(old.id, "cancelled", by=by)
        except PublicationInProgress:
            warnings.append(f"{old.id} was not closed: {PUSH_IN_FLIGHT}")
        except Exception as exc:
            warnings.append(f"{old.id} was not closed: {str(exc)[:200]}")
    closed, pr_warnings = await _close_prs(manager, old, link(new_id))
    warnings.extend(pr_warnings)
    # start the new attempt
    if old.workflow == "composed":
        line = f"Started over from {old.id}: compose it from the goal."
        if plan_kept:
            line += " The approved plan was kept (see the notebook)."
        admit._wake(guard, new_id, line)
    else:
        try:
            await manager.start_task(new_id)
        except Exception as exc:
            warnings.append(f"the new task did not start: {str(exc)[:200]}")
    return {
        "task_id": new_id, "title": title, "plan_kept": plan_kept,
        "closed_prs": closed, "warnings": warnings,
    }  # fmt: skip
