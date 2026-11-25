"""Read-only status snapshot shared by /status and the orchestrator."""

import logging
from collections.abc import Container, Iterable  # M4S final fix C2
from datetime import datetime, timedelta  # M4b Task 13; P1 Task 5
from typing import Any

from switchboard.core import persona_store
from switchboard.core.capacity import USAGE_FRESH  # P1 Task 5
from switchboard.core.capacity_view import capacity_dicts  # P1 Task 5
from switchboard.core.models import agent_title  # M4L Task 6 (ruling D2)
from switchboard.core.personas import PersonaSnapshot
from switchboard.core.service import Core
from switchboard.core.store import iso  # M4b Task 13
from switchboard.text import truncate

log = logging.getLogger(__name__)
OPEN_RUN_STATUSES = ("starting", "running", "waiting", "idle", "failed")
LIST_CAP = 20


def _task_row(task: Any, non_user: Container[str] = ()) -> dict[str, str]:
    # M4L Task 6 (ruling D2): a Linear task shows `Linear issue ENG-1`.
    # M4S final fix C2: a title a non-user wake wrote, fenced (shown_title).
    return {"task_id": task.id, "title": shown_title(task, non_user), "repo": task.repo}


# M4S final fix C2
# A non-user wake may still write a draft (create_task: draft only, M4S
# Task 21; 031 Task 14: its mode deliver too, a composed draft), and its
# session wrote the title after reading worker text. Such a title is data
# wherever it reaches an orchestrator session: fenced in `status_snapshot`
# (the queue, drafts and runs lists: every wake's prompt, `status`,
# `reorder_queue`) and in
# the wake texts that name the task (orchestrator/agent.py). It stays fenced
# for the task's life, queued or started later. Titles from a user wake,
# the operator and Linear (`agent_title`) are unchanged.
TITLE_LABEL = "task_title"
# On the task, written in the task's own transaction by the orchestrator's
# create_task outside a user wake (orchestrator/drafts.py); data: `wake`.
NON_USER_DRAFT = "task.non_user_draft"
_ID_CHUNK = 400  # SQLite's parameter limit, with room


def non_user_titles(core: Core, task_ids: Iterable[str]) -> set[str]:
    """Of `task_ids`, the tasks whose title a non-user wake's session wrote:
    - create_task: the task's NON_USER_DRAFT event;
    - a delivery from before 031 Task 14: its `intake.brief` event says
      the orchestrator admitted it and names no user message (M4 Wave 3
      review B wrote `message_id` for that; a user wake whose message id is
      unknown counts too, which only fences more)."""
    ids = list(dict.fromkeys(task_ids))
    found: set[str] = set()
    for at in range(0, len(ids), _ID_CHUNK):
        chunk = ids[at : at + _ID_CHUNK]
        marks = ",".join("?" * len(chunk))
        rows = core.conn.execute(
            "SELECT subject_id AS task_id FROM events"
            f" WHERE subject_type = 'task' AND subject_id IN ({marks})"
            " AND kind = ?"
            " UNION SELECT w.task_id FROM workflows w JOIN events e"
            " ON e.subject_type = 'workflow' AND e.subject_id = w.id"
            f" WHERE w.task_id IN ({marks}) AND e.kind = 'intake.brief'"
            " AND json_extract(e.data_json, '$.admitted_by') = 'orchestrator'"
            " AND json_extract(e.data_json, '$.message_id') IS NULL",
            (*chunk, NON_USER_DRAFT, *chunk),
        ).fetchall()
        found.update(str(row["task_id"]) for row in rows)
    return found


def shown_title(task: Any, non_user: Container[str]) -> str:
    """The title an orchestrator session sees: `agent_title`, fenced as data
    (one line) when the task is in `non_user` and not a Linear task (whose
    title is Switchboard's own)."""
    from switchboard.workflow.prompting import fence

    title = agent_title(task)
    if task.id not in non_user or task.linear_id is not None:
        return title
    return fence(TITLE_LABEL, " ".join(title.split()))


def orchestrator_title(core: Core, task: Any) -> str:
    """`shown_title` for one task."""
    return shown_title(task, non_user_titles(core, (task.id,)))


def _operator_title(title: str) -> str:
    """Telegram's /status: a fenced title on one line, marked as an agent's
    text (the fence's markers are for the model)."""
    if not title.startswith(f"<<<DATA {TITLE_LABEL}: "):
        return title
    lines = title.split("\n")
    body = lines[1] if len(lines) > 2 else ""
    return f"[agent-written] {body}"


# end M4S final fix C2


def _run_persona(run: Any) -> str | None:
    """The persona name frozen on the run (None for a pre-M3b run)."""
    if not run.persona_json:
        return None
    try:
        return PersonaSnapshot.from_json(run.persona_json).name
    except (ValueError, TypeError, KeyError):
        return None


def status_snapshot(core: Core, *, max_runs: int = LIST_CAP) -> dict[str, Any]:
    """Capped lists plus exact totals (`*_total`) so callers never understate.
    Queue and run entries carry the task's mode and persona name (None: no
    persona named; the mode's default is resolved when the run starts)."""
    tasks = {t.id: t for t in core.list_tasks()}
    personas = persona_store.list_personas(core, include_archived=True)
    names = {p.id: p.name for p in personas}
    # P5a gate: Scout is started by Core on spare quota, never offered to the model
    hidden = persona_store.hidden_seed_keys()  # Pair Task 8: + the Pair seeds
    active = [p for p in personas if not p.archived and p.seed_key not in hidden]
    runs = core.list_runs(statuses=OPEN_RUN_STATUSES)
    # P5a final (ruling R17): Scout's runs are Core's own (Improve page only)
    scouts = persona_store.scout_persona_ids(core)
    runs = [
        r for r in runs if not ((t := tasks.get(r.task_id)) and t.persona_id in scouts)
    ]
    # end P5a final
    queue = core.list_tasks(("queued",))
    drafts = core.list_tasks(("draft",))
    pending = core.pending_questions()
    # M4S final fix C2: the shown tasks whose title a non-user wake wrote
    non_user = non_user_titles(
        core,
        [t.id for t in (*queue[:LIST_CAP], *drafts[:LIST_CAP])]
        + [r.task_id for r in runs[:max_runs]],
    )
    # end M4S final fix C2
    return {
        "queue": [
            {
                **_task_row(t, non_user),  # M4S final fix C2
                "mode": t.mode,
                "persona": names.get(t.persona_id) if t.persona_id else None,
            }
            for t in queue[:LIST_CAP]
        ],
        "queue_total": len(queue),
        "drafts": [_task_row(t, non_user) for t in drafts[:LIST_CAP]],  # C2
        "drafts_total": len(drafts),
        "runs": [
            {
                "run_id": r.id,
                "task_id": r.task_id,
                # M4S final fix C2: shown_title (was agent_title)
                "title": shown_title(t, non_user)
                if (t := tasks.get(r.task_id))
                else "",
                "status": r.status,
                "runtime": r.runtime,
                "mode": t.mode if t else None,
                "persona": _run_persona(r),
            }
            for r in runs[:max_runs]
        ],
        "runs_total": len(runs),
        "pending_questions": [
            {"question_id": q.id, "run_id": q.run_id, "kind": q.kind}
            for q in pending[:LIST_CAP]
        ],
        "pending_total": len(pending),
        # Non-archived personas, so the orchestrator never invents a name.
        "personas": [
            {
                "name": p.name,
                "role": p.role,
                "runtime": p.runtime,
                "capability": p.capability,
            }
            for p in active[:LIST_CAP]
        ],
        "personas_total": len(active),
        **_routine_questions(core, pending),  # M4 Task 16 (031 Task 14)
        "linear": _linear(core),  # M4L Task 10
        **_stack_reviews(core),  # M4b Task 13
        # P1 Task 5
        "accounts": capacity_dicts(core, core.clock()),
        # end P1 Task 5
        **_pr_watches(core),  # P2 Task 4
        **_pr_stacks(core),  # stacked PRs Task 5
        **_github_issues(core),  # P2b Task 8
        **_helpers(core),  # P2c Task 7
    }


# P2c Task 7
# 057 D5: a slim task wake's `status`
# 091 Task 6 fix 1
def _native_row(core: Core, task_id: str) -> dict[str, Any] | None:
    """A native task's row (title, status, phase, PRs); None when the task
    is not native. A phase read that fails still lists the task."""
    from switchboard.native import status as native_status
    from switchboard.native import store as native_store

    try:
        if native_store.for_task(core, task_id) is None:
            return None
        task = core.get_task(task_id)
    except Exception:
        return None
    row: dict[str, Any] = {
        "task_id": task_id,
        "title": orchestrator_title(core, task),
        "status": task.status,
    }
    try:
        phase = native_status.phase(core, task_id)
        if phase is None:
            return None
        row |= native_status.as_dict(phase)
    except Exception:
        log.exception("the phase of native task %s was not read", task_id)
        row |= {"phase": None, "error": "phase unavailable"}
    return row


def open_native_rows(core: Core) -> list[dict[str, Any]]:
    """The operator's `status`: one row per open native task (task_id,
    title, phase, fixing, needs_you, prs)."""
    ids = [
        r["task_id"]
        for r in core.conn.execute(
            "SELECT n.task_id FROM native_tasks n JOIN tasks t ON t.id = n.task_id"
            " WHERE t.status NOT IN ('done', 'cancelled') ORDER BY n.created_at"
        )
    ]
    rows = []
    for task_id in ids[:LIST_CAP]:
        got = _native_row(core, task_id)
        if got is not None:
            got.pop("status", None)
            got.pop("card", None)
            rows.append(got)
    return rows


# end 091 Task 6 fix 1


def task_snapshot(core: Core, task_ids: Iterable[str]) -> dict[str, Any]:
    """The woken composed tasks only (title as orchestrator_title shows it,
    status, agents with state, run status, account and limit wait, the
    armed wait, an open question, a pause, the PRs) and the board's counts
    a task wake needs. Nothing of any other task."""
    from switchboard.compose import records
    from switchboard.core import run_recovery
    from switchboard.workflow import control
    from switchboard.workflow import records as wrecords

    tasks = []
    for task_id in dict.fromkeys(task_ids):
        # 091 Task 6: a native task: its phase and PR list, from stored rows
        native_row = _native_row(core, task_id)
        if native_row is not None:
            tasks.append(native_row)
            continue
        # end 091 Task 6
        try:
            task = core.get_task(task_id)
            c = records.get(core, task_id)
        except Exception:
            continue
        agents = []
        for a in records.agents(core, task_id):
            row: dict[str, Any] = {
                "agent_id": a.agent_id, "capability": a.capability,
                "state": a.state, "runtime": a.runtime,
            }  # fmt: skip
            if a.run_id is not None:
                run = core.get_run(a.run_id)
                row |= {"run_status": run.status, "account": run.account}
                until = run_recovery.waiting_until(core, run.id, run.status)
                if until:
                    row["limit_resets_at"] = until
            agents.append(row)
        wait = records.armed_wait(core, task_id)
        q = wrecords.pending_question(core, c.workflow_id) if c.workflow_id else None
        tasks.append(
            {
                "task_id": task_id,
                "title": orchestrator_title(core, task),
                "status": task.status,
                "turns": c.turns,
                "turn_cap": c.turn_cap,
                "agents": agents,
                "armed_wait": (
                    {"until": wait.until, "deadline": wait.deadline} if wait else None
                ),
                "question_open": (
                    str(q.body.get("compose") or q.kind) if q is not None else None
                ),
                "paused": bool(
                    c.workflow_id and control.is_paused(core, c.workflow_id)
                ),
                "prs": [
                    {"number": p.number, "url": p.url}
                    for p in records.pr_rows(core, task_id)
                ],
            }
        )
    runs = core.list_runs(statuses=OPEN_RUN_STATUSES)
    return {
        "tasks": tasks,
        "runs_open_total": len(runs),
        "queue_total": len(core.list_tasks(("queued",))),
        "questions_pending_total": len(core.pending_questions()),
    }


# end 057 D5


def _helpers(core: Core) -> dict[str, Any]:
    """Helper counts per parent task (the key is left out when no task has a
    request): `open` is requested, waiting for capacity or running (a
    proposal waits for the operator and is not open); `total` is every
    request. Counts only: the brief and the result never reach a session."""
    from switchboard.helpers.store import OPEN_STATES

    marks = ",".join("?" * len(OPEN_STATES))
    rows = core.conn.execute(
        f"SELECT parent_task_id AS task_id,"
        f" SUM(state IN ({marks})) AS open, COUNT(*) AS total"
        " FROM helper_requests GROUP BY parent_task_id"
        " ORDER BY MAX(created_at) DESC, parent_task_id",
        OPEN_STATES,
    ).fetchall()
    if not rows:
        return {}
    return {
        "helpers": [
            {"task_id": r["task_id"], "open": int(r["open"]), "total": int(r["total"])}
            for r in rows[:LIST_CAP]
        ],
        "helpers_total": len(rows),
    }


# end P2c Task 7


# P2 Task 4
def _pr_watches(core: Core) -> dict[str, Any]:
    """One line per live PR watch (the key is left out when there is none, so
    a snapshot without watches keeps its exact shape): the task it belongs to
    (None: a manual watch), its state, checks and open comment count."""
    from switchboard.prwatch import actions, store

    live = store.live_watches(core.conn)
    if not live:
        return {}
    return {
        "pr_watches": [
            {
                "task_id": w.task_id,
                "pr_watch": {
                    "id": w.id,
                    "state": w.state,
                    "checks": w.checks,
                    "open_comments": store.open_comment_count(core.conn, w.id),
                    "judge_error": actions.judge_note(core.conn, w.id),
                },
                "pr": f"{w.slug}#{w.number}",
            }
            for w in live[:LIST_CAP]
        ],
        "pr_watches_total": len(live),
    }


# end P2 Task 4


# stacked PRs Task 5
def _pr_stacks(core: Core) -> dict[str, Any]:
    """Each composed stack of two or more PRs whose task is open or still
    watched, bottom first (`#12 sb/t → main`). The key is left out when
    there is none, so a snapshot without a stack keeps its exact shape."""
    rows = core.conn.execute(
        "SELECT p.task_id, p.number, p.head, p.base FROM compose_prs p"
        " JOIN tasks t ON t.id = p.task_id"
        " WHERE p.task_id IN (SELECT task_id FROM compose_prs GROUP BY task_id"
        "   HAVING COUNT(*) > 1)"
        " AND (t.status NOT IN ('done', 'cancelled') OR EXISTS (SELECT 1"
        "   FROM pr_watches w WHERE w.task_id = p.task_id AND w.state != 'stopped'))"
        " ORDER BY p.task_id, p.position"
    ).fetchall()
    stacks: dict[str, list[str]] = {}
    for r in rows:
        line = f"#{r['number']} {r['head']} → {r['base']}"
        stacks.setdefault(r["task_id"], []).append(line)
    if not stacks:
        return {}
    return {
        "pr_stacks": [
            {"task_id": t, "prs": prs} for t, prs in list(stacks.items())[:LIST_CAP]
        ]
    }


# end stacked PRs Task 5


# P2b Task 8
def _github_issues(core: Core) -> dict[str, Any]:
    """GitHub issues intake for the orchestrator, only while it is on (the
    key is left out otherwise, so a snapshot without it keeps its exact
    shape): the open count and slot limit, and the `owner/repo#N` labels of
    issues waiting for a slot or for the operator. Labels only: an issue's
    title and text never reach the orchestrator this way."""
    from switchboard.core.models import GITHUB_ISSUE_LABEL_RE
    from switchboard.github_issues import records as grecords
    from switchboard.github_issues.intake import POLL_KEY, PollStatus, open_count

    st = PollStatus.from_json(core.get_kv(POLL_KEY))
    if not st.on:
        return {}

    def labels(state: str) -> list[str]:
        rows = grecords.issues(core, intake=(state,))
        return [
            r.label
            for r in rows
            if r.task_id is None and GITHUB_ISSUE_LABEL_RE.fullmatch(r.label)
        ]

    waiting, needs_you = labels("waiting_slot"), labels("needs_confirmation")
    return {
        "github_issues": {
            "open": open_count(core),
            "max_open": st.max_open,
            "waiting": waiting[:LIST_CAP],
            "needs_you": needs_you[:LIST_CAP],
        }
    }


# end P2b Task 8


# M4L Task 10
def _linear(core: Core) -> dict[str, Any]:
    """Linear intake for the orchestrator (ruling D5): `on`/`max_open` from
    the poller's `kv['linear.poll']`, the open count, and the identifiers of
    issues waiting for a slot or for the operator. Identifiers only: issue
    titles and text never reach the orchestrator this way (spec §7.1)."""
    from switchboard.linear import records as lrecords
    from switchboard.linear.intake import POLL_KEY, PollStatus, open_count

    st = PollStatus.from_json(core.get_kv(POLL_KEY))

    def idents(state: str) -> list[str]:
        rows = lrecords.list_issues(core, intake=(state,))
        return [r.identifier for r in rows if r.task_id is None]

    waiting, needs_you = idents("waiting_slot"), idents("needs_confirmation")
    return {
        "on": st.on,
        "open": open_count(core),
        "max_open": st.max_open,
        "waiting": waiting[:LIST_CAP],
        "waiting_total": len(waiting),
        "needs_you": needs_you[:LIST_CAP],
        "needs_you_total": len(needs_you),
    }


# end M4L Task 10


# M4 Task 16
# UNUSED since the M4 final security review (M3): the snapshot carries no
# routine question text (the question's own wake carries it, fenced).
ROUTINE_TEXT_CAP = 300
OPEN_WORKFLOWS = ("draft", "active", "waiting_operator")


def _routine_questions(core: Core, pending: list[Any]) -> dict[str, Any]:
    """Pending routine questions that were not escalated (a merged wake must
    not lose one). 031 Task 14: the open deliveries it listed went with
    Deliver (composed tasks are in every wake's own index). orchestrator
    first: a held decision or failure question too."""
    from switchboard.core.models import held_by_orchestrator

    routine = [q for q in pending if held_by_orchestrator(q)]
    return {
        "routine_questions": [
            {
                "question_id": q.id,
                "run_id": q.run_id,
                # M4 final security review (M3): ids only. The worker's
                # text reaches the orchestrator once, fenced, in the
                # question's own routine_question wake; the snapshot rides
                # along in every wake and must not be a second channel.
            }
            for q in routine[:LIST_CAP]
        ],
        "routine_questions_total": len(routine),
    }


# end M4 Task 16


# M4b Task 13
STACK_RECENT = timedelta(hours=24)
STACK_LISTED = ("active", "waiting_operator")


def _stack_reviews(core: Core) -> dict[str, Any]:
    """Stack reviews for the orchestrator: each review's latest snapshot whose
    workflow is active or waiting, or completed in the last 24 hours. Ids,
    the slug, PR numbers, status, freshness and finding counts only: no PR
    title, branch or author, and no finding text."""
    from switchboard.workflow.stack import records as srec

    since = iso(core.clock() - STACK_RECENT)
    marks = ",".join("?" * len(STACK_LISTED))
    rows = core.conn.execute(
        "SELECT s.id, w.status FROM stack_snapshots s"
        " JOIN workflows w ON w.id = s.workflow_id"
        " WHERE s.seq = (SELECT MAX(x.seq) FROM stack_snapshots x"
        "                WHERE x.review_id = s.review_id)"
        f" AND (w.status IN ({marks})"
        "      OR (w.status = 'completed' AND w.updated_at >= ?))"
        " ORDER BY s.taken_at DESC, s.rowid DESC",
        (*STACK_LISTED, since),
    ).fetchall()
    out = []
    for row in rows[:LIST_CAP]:
        ss = srec.get_snapshot(core, row["id"])
        rv = srec.get_review(core, ss.review_id)
        packets = [f for f in srec.findings_of(core, ss.id) if f.kind == "packet"]
        out.append(
            {
                "id": rv.id,
                "repo": rv.repo,
                "slug": rv.repo_slug,
                "numbers": [int(p["number"]) for p in rv.prs],
                "status": row["status"],
                "freshness": ss.freshness,
                "findings": len(packets),
                "critical": sum(f.severity == "Critical" for f in packets),
            }
        )
    return {"stack_reviews": out, "stack_reviews_total": len(rows)}


# end M4b Task 13


# M4S final fix C
# What workers wrote, for the orchestrator's user-message wakes only (their
# prompt's snapshot and the `status` tool in them): every other wake runs in
# a fresh session (orchestrator/agent.py), so this is how the user's own
# session learns what runs did. Always fenced as data, never in
# `status_snapshot` (which rides in other wakes and in /status).
SUMMARY_CAP = 600  # characters of one run's latest idle summary
NOTE_MESSAGES = 5  # the newest messages the orchestrator sent the user
NOTE_MESSAGE_CAP = 500


def idle_summary(core: Core, run_id: str) -> str:
    """The summary of the run's latest turn ("" when it never went idle)."""
    for event in reversed(core.events_for("run", run_id)):
        if event["kind"] == "run.status" and event.get("status") == "idle":
            return str(event.get("summary", ""))
    return ""


def worker_notes(core: Core) -> dict[str, str | None]:
    """`run_summaries`: each idle manual run's latest summary (step runs are
    the delivery engine's; the deliveries block follows them).
    `messages_to_user`: the newest messages sent to the user, which other
    sessions wrote after reading worker text. Each fenced as data (one
    line per item, whitespace collapsed); None when there is nothing."""
    from switchboard.workflow.prompting import fence

    def line(text: str, cap: int) -> str:
        return " ".join(text.split())[:cap]

    runs = [r for r in core.list_runs(statuses=("idle",)) if r.step_id is None]
    # P5a final (ruling R17): never Scout's answer (web text)
    scouts = persona_store.scout_persona_ids(core)
    runs = [r for r in runs if core.get_task(r.task_id).persona_id not in scouts]
    # end P5a final
    summaries = [
        f"run {r.id}: {text}"
        for r in runs[:LIST_CAP]
        if (text := line(idle_summary(core, r.id), SUMMARY_CAP))
    ]
    rows = core.conn.execute(
        "SELECT text FROM messages WHERE direction = 'orch_to_user'"
        " ORDER BY rowid DESC LIMIT ?",
        (NOTE_MESSAGES,),
    ).fetchall()
    sent = [line(str(row["text"]), NOTE_MESSAGE_CAP) for row in reversed(rows)]
    return {
        "run_summaries": fence("run_summaries", "\n".join(summaries))
        if summaries
        else None,
        "messages_to_user": fence("messages_to_user", "\n".join(sent))
        if sent
        else None,
    }


# end M4S final fix C


def _more(total: int, shown: int) -> str:
    return f" +{total - shown} more" if total > shown else ""


# P1 Task 5
def _age(seconds: int) -> str:
    return f"{seconds // 60}m" if seconds < 3600 else f"{seconds // 3600}h"


def _window_text(w: dict[str, Any]) -> str:
    age = w.get("age_s")
    if age is not None and age > USAGE_FRESH.total_seconds():
        return f"{w['kind']} stale {_age(age)}"  # an old window shows no percent
    when = datetime.fromisoformat(w["resets_at"]) if w["resets_at"] else None
    pct = "?" if w["used_percent"] is None else f"{w['used_percent']}%"
    if when is None:
        return f"{w['kind']} {pct}"
    # a session resets today (a time), a longer window on a day (its weekday)
    at = f"resets {when:%H:%M}" if w["kind"] == "session" else f"{when:%a}"
    return f"{w['kind']} {pct} ({at})"


def account_line(a: dict[str, Any]) -> str:
    """`claude-a · session 42% (resets 14:00) · weekly 61% (Mon) · 3m old`.
    A window older than USAGE_FRESH shows `stale 7h` instead of its percent;
    the trailing age is the oldest fresh window's."""
    parts = [a["alias"]]
    if a["state"] not in ("ready", "not checked"):  # only what blocks it
        parts.append(a["state"])
    if a["usage_age_s"] is None or not a["windows"]:
        parts.append("no usage yet")
        return " · ".join(parts)
    parts += [_window_text(w) for w in a["windows"]]
    fresh = [
        w["age_s"]
        for w in a["windows"]
        if w.get("age_s") is not None and w["age_s"] <= USAGE_FRESH.total_seconds()
    ]
    if fresh:
        parts.append(f"{_age(max(fresh))} old")
    return " · ".join(parts)


# end P1 Task 5


def format_status(snapshot: dict[str, Any]) -> str:
    runs, queue = snapshot["runs"], snapshot["queue"]
    runs_total = snapshot.get("runs_total", len(runs))
    queue_total = snapshot.get("queue_total", len(queue))
    drafts_total = snapshot.get("drafts_total", len(snapshot["drafts"]))
    pending = snapshot.get("pending_total", len(snapshot["pending_questions"]))
    lines: list[str] = []
    if runs:
        lines.append("Runs:")
        # M4S final fix C2: _operator_title (an agent's title, one line)
        lines += [
            f"• {r['run_id']} {r['status']} — {_operator_title(r['title'])}"
            f" ({r['runtime']})"
            for r in runs
        ]
        if runs_total > len(runs):
            lines.append(f"+{runs_total - len(runs)} more runs")
    if queue:
        lines.append(
            "Queue: "
            + "; ".join(  # M4S final fix C2: _operator_title
                f"{t['task_id']} {_operator_title(t['title'])}" for t in queue
            )
            + _more(queue_total, len(queue))
        )
    if drafts_total:
        lines.append(f"Drafts: {drafts_total}")
    if pending:
        lines.append(f"Pending questions: {pending} (/inbox)")
    text = "\n".join(lines) or "Nothing running, queue empty, no pending questions."
    # P2 final: the watch lines follow like the accounts; they do not defeat
    # the fallback above.
    watches = snapshot.get("pr_watches", [])
    for w in watches:
        p = w["pr_watch"]
        n = p["open_comments"]
        text += (
            f"\nPR {w['pr']} {p['state']}, checks {p['checks']}, "
            f"{n} open comment{'' if n == 1 else 's'}"
            + (f" ({p['judge_error']})" if p.get("judge_error") else "")
        )
    if (extra := snapshot.get("pr_watches_total", len(watches)) - len(watches)) > 0:
        text += f"\n+{extra} more PR watches"
    # end P2 final
    # P1 Task 5: the accounts follow; they do not defeat the fallback above.
    if accounts := snapshot.get("accounts", []):
        text += "\n" + "\n".join(account_line(a) for a in accounts)
    # end P1 Task 5
    return truncate(text, "(see the web page)")
