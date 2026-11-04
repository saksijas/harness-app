"""The one Inbox (repolish spec §12.2, R6, R7).

`inbox_items` is pure over Core reads plus `now`. Snooze, clear and restore
are events on subject type "inbox" whose subject id is the item key; no table.
Titles are plain sentences from fixed words, the role name and the task's
short title: never a question body, a command or a path."""

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from switchboard import attention_store  # Pair Task 5
from switchboard.attention import Event, Interrupt  # Pair Task 5
from switchboard.attention import decide as attention_decide  # Pair Task 5
from switchboard.core.models import (
    ACTIVE_RUN_STATUSES,
    Question,
    Run,
    held_by_orchestrator,  # orchestrator first
    orchestrator_first,  # orchestrator first
    short_title,
)
from switchboard.core.plan_ready import PLAN_READY_TITLE  # Plan docs PR
from switchboard.core.service import Core
from switchboard.status import role_name

log = logging.getLogger(__name__)

KEY_RE = re.compile(r"^[a-z_]+:[A-Za-z0-9_]+$")
SNOOZE_MAX = timedelta(days=7)
CLEARED_DAYS = timedelta(days=7)  # the Cleared filter's window
UNCLEARABLE = frozenset({"approval", "question", "stuck", "proposal", "push_ci"})
SECTIONS = ("needs_you", "ready", "heads_up")
KIND_ORDER = (
    "approval", "question", "stuck", "proposal", "push_ci", "delivery", "stack_review",
    "finished", "paused",
)  # fmt: skip
_EDIT_TOOLS = frozenset({"Edit", "MultiEdit", "Write", "NotebookEdit"})
RATE_LIMIT = "run.runtime.rate_limit"


class InboxKeyError(ValueError):
    """A malformed key or an unusable snooze time (422)."""


class InboxNotFound(LookupError):
    """No current item has this key (404)."""


class InboxNotClearable(ValueError):
    """Approvals, questions and stuck runs are answered, never cleared (409)."""


@dataclass(frozen=True)
class InboxItem:
    key: str
    kind: str
    section: str
    title: str
    detail: str
    at: str
    role: str | None
    href: str
    primary: str | None
    run_id: str | None
    question_id: str | None
    task_id: str | None


def _when(text: str) -> datetime:
    """An ISO time as Core writes it (a zoneless one is UTC); raises on
    anything else."""
    at = datetime.fromisoformat(text)
    return at if at.tzinfo is not None else at.replace(tzinfo=UTC)


def _latest(*times: str | None) -> str:
    """The newest of `times`, normalised (raises when there is none)."""
    got = [_when(t) for t in times if t]
    if not got:
        raise ValueError("no time")
    return max(got).isoformat()


def _approval_title(role: str | None, body: Any) -> str:
    tool = body.get("tool") if isinstance(body, dict) else None
    if tool == "Bash":
        what = "run a command"
    elif tool in _EDIT_TOOLS:
        what = "edit files"
    else:
        what = "use a tool"
    return f"{role_name(role)} wants to {what}"


# repolish Task 15 fix round 1 (Ruling C24): a workflow question (no run, so no
# role) says what waits; the kinds not named here keep the generic sentence.
_GATE_TITLES = {"plan": "A plan is ready for your approval"}
# compose questions fix: a composed task's questions carry `compose`, not `gate`
_COMPOSE_TITLES = {
    "plan": "A plan is ready for your approval",
    "ask": "The orchestrator has a question",
    # compose limit questions fix (the budget is a failure: "Over its budget")
    "cap": "A task reached its turn limit",
    "idle": "A task is idle",
}
_FAILURE_TITLES = {"stalled": "Delivery stalled", "budget": "Over its budget"}


def _workflow_title(q: Question) -> str | None:
    """The fixed title of a workflow gate or failure, or None (generic)."""
    if q.workflow_id is None:
        return None
    body = q.body if isinstance(q.body, dict) else {}
    if q.kind == "approval":
        compose = _COMPOSE_TITLES.get(str(body.get("compose")))  # compose questions fix
        return compose or _GATE_TITLES.get(str(body.get("gate")))
    if q.kind == "failure":
        return _FAILURE_TITLES.get(str(body.get("error_kind")))
    return None


def _pr_detail(pr: Any) -> str:
    """`PR #7 · draft, not approved` (fixed words and the number only)."""
    if pr.not_approved:
        state = "draft, not approved"
    elif pr.draft:
        state = "draft"
    else:
        state = "ready for review"
    return f"PR #{int(pr.number)} · {state}"


# end repolish Task 15 fix round 1


def _guarded(
    what: str, build: Callable[[], InboxItem | None], out: list[InboxItem]
) -> None:
    """One row: built and appended, or logged and skipped (never raised)."""
    try:
        item = build()
    except Exception:
        log.exception("inbox: %s skipped", what)
        return
    if item is not None:
        out.append(item)


_SECTION = {
    "approval": "needs_you",
    "question": "needs_you",
    "stuck": "needs_you",
    "proposal": "needs_you",  # P2c Task 7
    "push_ci": "needs_you",  # Orchestrator push_branch: Allow / Deny
    "delivery": "ready",
    "stack_review": "ready",
    "finished": "ready",
    "paused": "heads_up",
}


def _item(kind: str, subject_id: str, title: str, **rest: Any) -> InboxItem:
    """An item of `kind` keyed "<kind>:<subject id>", in its kind's section."""
    key = f"{kind}:{subject_id}"
    return InboxItem(key=key, kind=kind, section=_SECTION[kind], title=title, **rest)


# Pair Task 5
def event_of(item: InboxItem, core: Core) -> Event:
    """The attention gate's event for an Inbox item. A question's is
    `attention_store.event_for_question` (one mapping); only the other kinds
    are mapped here. An approval, a stuck run and a proposal wait for the
    operator, so they are blocking."""
    if item.question_id:
        return attention_store.event_for_question(
            core, core.get_question(item.question_id)
        )
    at = _when(item.at)
    base: dict[str, Any] = dict(key=item.key, task_id=item.task_id, at=at)
    if item.kind == "stuck":
        return Event("agent.escalate", blocking=True, **base)
    if item.kind == "proposal":
        return Event("gate.helper_proposal", blocking=True, **base)
    if item.kind == "push_ci":  # Orchestrator push_branch
        return Event("gate.push_ci", blocking=True, **base)
    if item.kind == "delivery":
        return Event("pr.ready", pr_state=_pr_state(core, item.task_id), **base)
    if item.kind == "stack_review":
        return Event("review.ready", **base)
    if item.kind == "paused":
        return Event("capacity.waiting", **base)
    if item.kind == "finished" and item.title == PLAN_READY_TITLE:
        # the plan's own notice time: a later chat turn does not make it new
        base["at"] = _plan_ready_at(core, item.task_id) or at
        return Event("plan_mode.ready", **base)
    return Event("run.turn_finished", **base)


def _plan_ready_at(core: Core, task_id: str | None) -> datetime | None:
    row = core.conn.execute(
        "SELECT MAX(at) AS at FROM events WHERE subject_type = 'task'"
        " AND subject_id = ? AND kind = 'task.plan_ready'",
        (task_id,),
    ).fetchone()
    return _when(row["at"]) if row and row["at"] else None


def _pr_state(core: Core, task_id: str | None) -> str | None:
    # stacked PRs: a task's PRs have ended only once none is still watched
    row = core.conn.execute(
        "SELECT stop_reason FROM pr_watches WHERE task_id = ? AND state = 'stopped'"
        " AND stop_reason IN ('merged', 'closed') AND NOT EXISTS (SELECT 1"
        " FROM pr_watches l WHERE l.task_id = ? AND l.state != 'stopped')"
        " ORDER BY updated_at DESC, rowid DESC LIMIT 1",
        (task_id, task_id),
    ).fetchone()
    return None if row is None else str(row["stop_reason"]).upper()


def _through_gate(core: Core, items: list[InboxItem], now: datetime) -> list[InboxItem]:
    """Only Interrupts stay: a Drop is gone and an Unread is a dot on its task
    row. A viewed plan stays viewed. One item per task: a blocking one, then
    the newest."""
    presence = attention_store.Presence()
    kept: dict[str, tuple[tuple[bool, datetime], InboxItem]] = {}
    facts_of: dict[str | None, Any] = {}
    out: list[InboxItem] = []
    for item in items:
        try:
            event = event_of(item, core)
            if item.task_id not in facts_of:
                facts_of[item.task_id] = attention_store.task_facts(
                    core, item.task_id, now, presence
                )
            facts = facts_of[item.task_id]
            if (
                event.kind == "plan_mode.ready"
                and facts is not None
                and facts.acknowledged_at is not None
                and facts.acknowledged_at >= event.at
            ):
                continue
            if not isinstance(attention_decide(event, facts, now), Interrupt):
                continue
        except Exception:
            log.exception("inbox: %s skipped by the gate", item.key)
            continue
        if item.task_id is None:
            out.append(item)
            continue
        rank = (event.blocking, _when(item.at))
        old = kept.get(item.task_id)
        if old is None or rank > old[0]:
            kept[item.task_id] = (rank, item)
    return out + [item for _, item in kept.values()]


# end Pair Task 5


def _all(core: Core, now: datetime, *, needs_only: bool = False) -> list[InboxItem]:
    """Every current item, before snoozes and clears, through the attention
    gate (Pair Task 5)."""
    return _through_gate(core, _built(core, now, needs_only=needs_only), now)


def _built(core: Core, now: datetime, *, needs_only: bool = False) -> list[InboxItem]:
    """Every item the Inbox's sources hold, before the gate. With `needs_only` (the
    badge, on every overview poll) only what can be a Needs you item is read:
    pending questions, their runs and failed runs."""
    # repolish final fix (A-I1): titles only; the narrow path for the badge
    titles = core.task_titles()
    items: list[InboxItem] = []
    # fix round 1 (review 1): a routine question is the orchestrator's until
    # it is escalated to the operator (workflow/routine.py).
    pending = [q for q in core.all_pending_questions() if not _orchestrators(q)]
    if needs_only:
        runs = {r.id: r for r in core.list_runs(statuses=("failed",))}
        for q in pending:
            if q.run_id and q.run_id not in runs:
                try:
                    runs[q.run_id] = core.get_run(q.run_id)
                except Exception:  # a dangling run id: the row reads roleless
                    log.exception("inbox: run %s of %s unreadable", q.run_id, q.id)
    else:
        runs = {r.id: r for r in core.list_runs()}
    # end repolish final fix
    # a failed run is explained by its failure question, pending or answered
    explained = {q.run_id for q in pending if q.kind == "failure" and q.run_id}
    explained |= {
        row["run_id"]
        for row in core.conn.execute(
            "SELECT DISTINCT run_id FROM questions"
            " WHERE kind = 'failure' AND status = 'answered'"
        )
    }
    asking = {q.run_id for q in pending if q.run_id}

    def detail_of(task_id: str | None) -> str:
        return short_title(titles.get(task_id or "", "")) if task_id else ""

    def question_item(q: Question) -> InboxItem:
        run = runs.get(q.run_id) if q.run_id else None
        role: str | None = run.role if run else None
        task_id: str | None = run.task_id if run else None
        if run is None and q.workflow_id is not None:
            from switchboard.workflow import questions as wq

            task_id = wq.task_of(core, q).id  # role stays None (spec §12.2)
        escalated = None
        if orchestrator_first(q):  # handed over: that is its newest activity
            got = core.events_for("question", q.id)
            escalated = max(
                (e["at"] for e in got if e["kind"] == "question.escalated"),
                default=None,
            )
        base: dict[str, Any] = dict(
            at=_latest(
                q.created_at, run.last_activity_at if run else None, escalated
            ),
            role=role, run_id=q.run_id, question_id=q.id, task_id=task_id,
            href=f"/questions/{q.id}", detail=detail_of(task_id), primary="Answer",
        )  # fmt: skip
        who = role_name(role)
        named = _workflow_title(q) if run is None else None  # repolish Task 15
        if q.kind == "failure":
            title = named or f"{who} stopped after an error"
            return _item("stuck", q.id, title, **base)
        if q.kind == "permission":
            return _item("approval", q.id, _approval_title(role, q.body), **base)
        return _item("question", q.id, named or f"{who} has a question", **base)

    # Plan docs PR: read once per call, and only when an idle run asks.
    ready_cache: list[set[str]] = []

    def plans_ready() -> set[str]:
        if not ready_cache:
            ready_cache.append(_source("plans", _plans_ready, core))
        return ready_cache[0]

    # end Plan docs PR

    def run_item(r: Run) -> InboxItem | None:
        common: dict[str, Any] = dict(
            at=_latest(r.last_activity_at, r.created_at), role=r.role, run_id=r.id,
            question_id=None, task_id=r.task_id, href=f"/runs/{r.id}",
            detail=detail_of(r.task_id),
        )  # fmt: skip
        who = role_name(r.role)
        if r.status == "failed" and r.id not in explained:
            title = f"{who} stopped after an error"
            return _item("stuck", r.id, title, primary=None, **common)
        if r.status == "idle" and r.id not in asking:
            # Plan docs PR: a plan-mode run whose plan.md is readable.
            if r.task_id in plans_ready():
                common["href"] = f"/tasks/{r.task_id}"
                return _item(
                    "finished", r.id, PLAN_READY_TITLE, primary="Open", **common
                )
            # end Plan docs PR
            title = f"{who} finished its turn"
            return _item("finished", r.id, title, primary="Review", **common)
        if r.status in ACTIVE_RUN_STATUSES and _paused(core, r.id, now):
            title = f"{who} is paused until its usage limit resets"
            return _item("paused", r.id, title, primary=None, **common)
        return None

    for q in pending:
        _guarded(f"question {q.id}", lambda q=q: question_item(q), items)
    for r in runs.values():
        if needs_only and r.status != "failed":  # repolish final fix (A-I1)
            continue
        _guarded(f"run {r.id}", lambda r=r: run_item(r), items)
    # P2c Task 7: an implement proposal waits for the operator's Start or Dismiss
    for h in _source("helper proposals", _proposals, core):
        _guarded(
            f"proposal {h['id']}",
            lambda h=h: _item(
                "proposal", h["id"], "A separate task is proposed",
                detail=short_title(titles.get(h["child_task_id"], "")),
                at=_latest(h["created_at"]), role=None,
                href=f"/tasks/{h['child_task_id']}",
                primary="Start", run_id=None, question_id=None,
                task_id=h["child_task_id"],
            ),
            items,
        )  # fmt: skip
    # end P2c Task 7
    # Orchestrator push_branch: a push that changes agent or CI configuration
    # waits for the operator's Allow or Deny (Core's words; paths quoted)
    from switchboard.orchestrator import push_ci

    for a in _source("push questions", push_ci.pending, core):
        _guarded(
            f"push_ci {a.id}",
            lambda a=a: _item(
                "push_ci", a.id, f"Push agent or CI configuration to {a.target}?",
                detail=f"commit {a.source_sha[:12]}: {push_ci.shown_paths(a.paths)}",
                at=_latest(_asked_at(core, a.id)), role=None,
                href=f"/tasks/{a.task_id}", primary="Allow push", run_id=None,
                question_id=None, task_id=a.task_id,
            ),
            items,
        )  # fmt: skip
    # end Orchestrator push_branch
    if needs_only:  # repolish final fix (A-I1): deliveries and reviews are Ready
        return items
    for d in _source("deliveries", _delivered, core):
        _guarded(
            f"delivery {d.task_id}",
            lambda d=d: _item(
                "delivery", d.task_id, f"PR ready: {short_title(d.title)}",
                detail=_pr_detail(d.pr),  # repolish Task 15 fix round 1
                at=_latest(d.delivered_at), role=None, href=f"/tasks/{d.task_id}",
                primary="Review", run_id=None, question_id=None, task_id=d.task_id,
            ),
            items,
        )  # fmt: skip
    for s in _source("stack reviews", _stack_reviews, core):
        _guarded(
            f"stack review {s.id}",
            lambda s=s: _item(
                "stack_review", s.id, "Stack review finished", detail=_stack_detail(s),
                at=_latest(s.latest.taken_at if s.latest else s.created_at),
                role="stack_review", href=f"/stack-reviews/{s.id}", primary="Review",
                run_id=None, question_id=None, task_id=None,
            ),
            items,
        )  # fmt: skip
    return items


def _orchestrators(q: Question) -> bool:
    """A pending routine question the orchestrator still owns (orchestrator
    first: or a decision or failure one it holds)."""
    return held_by_orchestrator(q)


def _source(what: str, read: Callable[[Core], list[Any]], core: Core) -> list[Any]:
    """One source of items; a failing one is logged and left out."""
    try:
        return read(core)
    except Exception:
        log.exception("inbox: %s skipped", what)
        return []


def _stack_detail(s: Any) -> str:
    """`octo/app #12, #13`: the repo and its PR numbers (no free text)."""
    numbers = ", ".join(f"#{n}" for n in s.numbers if isinstance(n, int))
    # repolish Task 15 fix round 1: the findings and a stale state, as the
    # old row had them (`octo/app #12, #13 · 2 findings (1 critical) · stale`)
    parts = [f"{s.repo_slug} {numbers}".strip()]
    latest = s.latest
    if latest is not None:
        n = int(latest.findings)
        found = f"{n} finding{'' if n == 1 else 's'}"
        if latest.critical:
            found += f" ({int(latest.critical)} critical)"
        parts.append(found)
        if latest.freshness == "stale":
            parts.append("stale")
    return " · ".join(parts)
    # end repolish Task 15 fix round 1


def _paused(core: Core, run_id: str, now: datetime) -> bool:
    """The run's latest rate-limit event is a rejection whose `resets_at`
    (epoch seconds) is still in the future, or not a usable number (paused,
    time unknown)."""
    # repolish final fix (A-I1): the latest rate-limit event only (indexed)
    row = core.conn.execute(
        "SELECT data_json FROM events WHERE subject_type = 'run'"
        " AND subject_id = ? AND kind = ? ORDER BY id DESC LIMIT 1",
        (run_id, RATE_LIMIT),
    ).fetchone()
    latest = json.loads(row["data_json"] or "{}") if row is not None else None
    # end repolish final fix
    if not isinstance(latest, dict) or latest.get("status") != "rejected":
        return False
    at = latest.get("resets_at")
    if not isinstance(at, int) or isinstance(at, bool):
        return True
    return at > now.timestamp()


# Orchestrator push_branch
def _asked_at(core: Core, ask_id: str) -> str | None:
    row = core.conn.execute(
        "SELECT at FROM events WHERE subject_type = 'push_ci'"
        " AND subject_id = ? ORDER BY id LIMIT 1",
        (ask_id,),
    ).fetchone()
    return row["at"] if row else None


# end Orchestrator push_branch


# P2c Task 7
def _proposals(core: Core) -> list[dict[str, Any]]:
    """Waiting `implement` proposals whose draft is still a draft (one started
    or closed elsewhere leaves the Inbox at once). Core's title only: the
    draft's own, never the worker's brief."""
    rows = core.conn.execute(
        "SELECT h.id, h.child_task_id, h.created_at FROM helper_requests h"
        " JOIN tasks t ON t.id = h.child_task_id"
        " WHERE h.kind = 'implement' AND h.state = 'proposed'"
        " AND t.status = 'draft' ORDER BY h.created_at, h.rowid"
    ).fetchall()
    return [dict(r) for r in rows]


# end P2c Task 7


# Plan docs PR
def _plans_ready(core: Core) -> Any:
    from switchboard.core.plan_ready import ready_tasks

    return ready_tasks(core)


# end Plan docs PR


def _delivered(core: Core) -> list[Any]:
    from switchboard.web.workflow_api import delivered

    return delivered(core, live_only=True)  # Pair Task 5


def _stack_reviews(core: Core) -> list[Any]:
    from switchboard.web.stack_api import inbox_items as stack_items

    return stack_items(core)


def _state(core: Core, keys: list[str] | None = None) -> dict[str, dict[str, Any]]:
    """Per key: its latest inbox.* event (kind, at, until); with `keys`, for
    those keys only (repolish final fix, A-I1)."""
    out: dict[str, dict[str, Any]] = {}
    if keys is None:
        rows = list(
            core.conn.execute(
                "SELECT subject_id, kind, at, data_json FROM events"
                " WHERE subject_type = 'inbox' ORDER BY id"
            )
        )
    else:
        rows = []
        for i in range(0, len(keys), 500):  # old SQLite caps bound variables
            chunk = keys[i : i + 500]
            marks = ",".join("?" for _ in chunk)
            rows += core.conn.execute(
                "SELECT id, subject_id, kind, at, data_json FROM events"
                f" WHERE subject_type = 'inbox' AND subject_id IN ({marks})",
                chunk,
            ).fetchall()
        rows.sort(key=lambda r: r["id"])
    for row in rows:
        data = json.loads(row["data_json"] or "{}")
        out[row["subject_id"]] = {
            "kind": row["kind"],
            "at": row["at"],
            "until": data.get("until"),
        }
    return out


def _visible(
    item: InboxItem, st: dict[str, Any] | None, now: datetime, cleared: bool
) -> bool:
    try:
        if st is None or st["kind"] == "inbox.restored":
            return not cleared
        # a clear or a snooze ends at the item's newer activity (fix round 1)
        fresh = _when(item.at) > _when(st["at"])
        if st["kind"] == "inbox.cleared":
            if fresh:
                return not cleared
            return cleared and _when(st["at"]) > now - CLEARED_DAYS
        # snoozed: in force until `until`, or until newer activity
        in_force = _when(st["until"]) > now and not fresh
        return not in_force and not cleared
    except (TypeError, ValueError, KeyError):
        log.exception("inbox: bad state for %s ignored", item.key)
        return not cleared


def _sorted(items: list[InboxItem]) -> list[InboxItem]:
    items = sorted(items, key=lambda i: _when(i.at), reverse=True)
    return sorted(
        items, key=lambda i: (SECTIONS.index(i.section), KIND_ORDER.index(i.kind))
    )


def inbox_items(core: Core, *, now: datetime, cleared: bool = False) -> list[InboxItem]:
    """The visible items (or, with `cleared`, the items cleared in the last
    7 days): section, then kind, then newest first."""
    st = _state(core)
    return _sorted(
        [i for i in _all(core, now) if _visible(i, st.get(i.key), now, cleared)]
    )


def needs_you_count(core: Core, *, now: datetime) -> int:
    """Needs-you items not snoozed: the tab badge."""
    # repolish final fix (A-I1): the same rule as inbox_items, over the narrow
    # read (no deliveries, reviews, idle or active runs; inbox state by key)
    items = [i for i in _all(core, now, needs_only=True) if i.section == "needs_you"]
    st = _state(core, [i.key for i in items])
    return sum(1 for i in items if _visible(i, st.get(i.key), now, cleared=False))
    # end repolish final fix


def _find(core: Core, key: str, now: datetime) -> InboxItem:
    if not KEY_RE.match(key):
        raise InboxKeyError("That is not an inbox item key.")
    for i in _all(core, now):
        if i.key == key:
            return i
    raise InboxNotFound(key)


def snooze(core: Core, key: str, until: datetime, *, now: datetime) -> datetime:
    """Hide the item until `until` (at most 7 days ahead) or its next
    activity; the effective `until`."""
    _find(core, key, now)
    if until.tzinfo is None:
        raise InboxKeyError("until needs a time zone")
    if until <= now:
        raise InboxKeyError("until is in the past")
    until = min(until, now + SNOOZE_MAX)
    core.record_event("inbox", key, "inbox.snoozed", until=until.isoformat())
    return until


def clear(core: Core, key: str, *, now: datetime) -> None:
    """Done with it: hidden until restored or until newer activity. A clear
    of an item still cleared is a no-op."""
    item = _find(core, key, now)
    if item.kind in UNCLEARABLE:
        raise InboxNotClearable(key)
    st = _state(core).get(key)
    if (
        st is not None
        and st["kind"] == "inbox.cleared"
        and not _visible(item, st, now, cleared=False)
    ):
        return  # still cleared
    core.record_event("inbox", key, "inbox.cleared")


def restore(core: Core, key: str, *, now: datetime) -> None:
    """Undo a snooze or a clear; a no-op when there is none."""
    _find(core, key, now)
    if (_state(core).get(key) or {}).get("kind") in (None, "inbox.restored"):
        return
    core.record_event("inbox", key, "inbox.restored")


# P2e Task 5
def open_task_ids(core: Core, *, now: datetime) -> set[str]:
    """Tasks with an open Needs-you item (a pending approval or question the
    operator owns, or a failed run no failure question explains), whether the
    Inbox item is snoozed or not. Such a task is never settled to Done; the
    Tasks list can still snooze it until a time."""
    return {
        i.task_id
        for i in _all(core, now, needs_only=True)
        if i.section == "needs_you" and i.task_id
    }


# end P2e Task 5
