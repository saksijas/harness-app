"""Pair Task 16: the shared task card (Look L1, L2; ruling S9).

One card per task, read from rows that already exist (no migration): the
board's column (`state`), a dot in the dashboard's tone names, a two-line
plain-text preview, the repo, branch and age, one primary action and a
menu, the Deliver step and cycle, the task's helper children folded under
it, and its unread dot. Every task page wears it as its header; Task 17's
board lists them.

"An open Interrupt" is the attention gate's live answer for the task: its
Inbox item (`inbox.inbox_items`, which keeps only what the gate decides is an
Interrupt, and drops what was answered, snoozed or cleared), or a stored
Interrupt row of a stop kind (`STOP_KINDS`) that no question backs. A stored
question row is not used on its own: nothing closes it when the question is
answered, so it would keep an answered task in Needs you.

Agent text reaches the card only through `preview_text` (tags, controls and
secrets removed, two lines); the dashboard renders it as a text node.
"""

import json  # Pair Task 17
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from switchboard import attention_store, inbox
from switchboard.config import Config
from switchboard.core import run_recovery, stalls  # Pair Task 11: run_recovery
from switchboard.core.models import Event, Question, Task
from switchboard.core.service import Core
from switchboard.steps import clean
from switchboard.web.home_api import NEEDS, READY, SETTLED, helper_children
from switchboard.web.models import HelperOfOut
from switchboard.web.stage_reads import PreloadedReads
from switchboard.web.task_stage import _run_question, task_out
from switchboard.workflow.records import OPEN_STATES

CardState = Literal["needs_you", "working", "done", "idle"]
Dot = Literal["attention", "working", "success", "danger", "neutral"]
PREVIEW_LINES = 2
DONE_KEEP = timedelta(hours=24)
STOP_KINDS = frozenset({"task.stopped", "crash.second", "stall.second"})
# The decisions the card approves in one press (the gate's kinds).
APPROVE_KINDS = frozenset({"deliver.plan_approval", "plan_mode.ready"})
LIVE_RUN = ("starting", "running")
# A manual task whose run ended its turn waits for the operator's next
# message: Idle, not Working.
_RESTING = frozenset({"idle"})
# Step kinds whose fallback label (`kind.capitalize()`) reads badly.
_STEP_NAMES = {"plan_gate": "Plan approval"}
_SCAN = 50  # run.message rows looked back for a preview

ActionKind = Literal[
    "approve", "answer", "open", "open_pr", "start",
    "open_task", "snooze", "clear", "stop",
    "dismiss",  # gate: a helper's proposal (P2c Task 7)
    "allow_push", "deny_push",  # Orchestrator push_branch: the agent/CI question
]  # fmt: skip


class CardActionOut(BaseModel):
    label: str
    action: ActionKind
    href: str | None = None
    question_id: str | None = None
    item_key: str | None = None


class CardStepOut(BaseModel):
    label: str
    cycle: int | None


class CardChildOut(BaseModel):
    task_id: str
    role: str
    dot: Dot
    preview: str
    age_seconds: int


# 068 Task 5: why a composed task waits (compose/why.py; spec 2026-11-10-068 D5)
class CardWhyOut(BaseModel):
    kind: Literal["waits", "needs_you", "loop"]
    who: str | None  # reviewer, CI or a person for `waits`
    label: str  # "⏳ Waits: reviewer", "⚠ Needs your call", "⚠ Loop"
    evidence: list[str]  # Core's words, never agent text


def why_of(core: Core, task_id: str) -> CardWhyOut | None:
    """A composed task's waiting reason, or None (working, idle, closed or
    not composed). The caller knows the task is composed (`_Reads.composed`:
    one query for the board)."""
    from switchboard.compose import why

    got = why.classify(core, task_id)
    if got is None:
        return None
    return CardWhyOut(
        kind=got.kind, who=got.who, label=got.label, evidence=list(got.evidence)
    )


# end 068 Task 5


# 091 Task 6: a native task's phase, from stored rows (native/status.py)
def native_why_of(core: Core, task_id: str) -> CardWhyOut | None:
    from switchboard.native import status

    p = status.phase(core, task_id)
    if p is None:
        return None
    return CardWhyOut(
        kind="needs_you" if p.needs_you else "waits",
        who=None,
        label=p.text,
        evidence=[ln.url for ln in p.prs],
    )


# end 091 Task 6


# 069 Task 4: the review loop guard's open declines (compose/review_guard.py)
class CardDeclineOut(BaseModel):
    decline_id: str
    agent_id: str
    severity: str
    where: str  # "path:line", "path" or ""
    text: str  # the reviewer's finding: agent text, rendered as text
    reason: str  # Core's words


def declines_of(core: Core, task_id: str) -> list[CardDeclineOut]:
    from switchboard.compose import review_guard

    return [
        CardDeclineOut(
            decline_id=d["decline_id"],
            agent_id=d["agent_id"],
            severity=str(d["finding"].get("severity") or ""),
            where=review_guard.where(d["finding"]),
            text=str(d["finding"].get("text") or ""),
            reason=str(d["reason"]),
        )
        for d in review_guard.declines(core, task_id)
    ]


# end 069 Task 4


class TaskCardOut(BaseModel):
    """`CardOut` (below). Its schema name is TaskCardOut: approvals_api has a
    CardOut of its own, and two models of one name rename both in the
    OpenAPI document."""

    task_id: str
    title: str
    state: CardState
    dot: Dot
    preview: str
    preview_kind: Literal["question", "message", "none"]
    repo: str
    branch: str | None
    age_seconds: int
    primary: CardActionOut
    menu: list[CardActionOut]
    step: CardStepOut | None
    children: list[CardChildOut]
    unread: bool
    settled_at: str | None  # when it became done (the board's Done window)
    # Pair Task 11 fix round 1: the reset a live run waits for quietly (a
    # usage limit, no other account; UTC ISO), else None
    waiting_until: str | None = None
    # end Pair Task 11
    why: CardWhyOut | None = None  # 068 Task 5
    declines: list[CardDeclineOut] = []  # 069 Task 4
    # 037 Task 1: the known dollars of the task and its children; filled by
    # the board only (the task page has its Health card), None: no price
    cost_usd: float | None = None
    # end 037 Task 1


CardOut = TaskCardOut


# --- the pure parts ----------------------------------------------------------------


def preview_text(text: str | None) -> str:
    """The first PREVIEW_LINES non-empty lines of `text`, each `steps.clean`
    (tags, controls and bidi marks removed, secrets redacted, bounded),
    joined by "\\n"; "" for None."""
    if not text:
        return ""
    out: list[str] = []
    for line in text.splitlines():
        got = clean(line)
        if got:
            out.append(got)
        if len(out) == PREVIEW_LINES:
            break
    return "\n".join(out)


def state_of(
    *, status: str, open_interrupt: bool, live_run: bool, stage_reason: str | None
) -> CardState:
    """The card's column; the first rule that matches wins."""
    if open_interrupt:
        return "needs_you"
    calm = NEEDS | SETTLED | READY | _RESTING
    if live_run or (status == "active" and stage_reason not in calm):
        return "working"
    if status == "done" or stage_reason in READY | {"merged"}:
        return "done"
    return "idle"


def _dot(state: CardState, interrupt_kind: str | None) -> Dot:
    if state == "needs_you":
        return "danger" if interrupt_kind in STOP_KINDS else "attention"
    return {"working": "working", "done": "success"}.get(state, "neutral")  # type: ignore[return-value]


def _when(text: str | None) -> datetime | None:
    return inbox._when(text) if text else None


def _age(now: datetime, *times: str | None) -> int:
    got = [t for t in (_when(x) for x in times) if t is not None]
    return max(0, int((now - max(got)).total_seconds())) if got else 0


# --- one read pass -----------------------------------------------------------------


class _Open:
    """A task's open Interrupt: its gate kind, key, question and time."""

    def __init__(
        self, kind: str, key: str, question_id: str | None, at: str, href: str | None
    ) -> None:
        self.kind, self.key, self.question_id, self.at, self.href = (
            kind, key, question_id, at, href,
        )  # fmt: skip

    @property
    def from_inbox(self) -> bool:
        """An Inbox item (snoozed and cleared there), not a stored stop row."""
        return self.href is not None


class _Reads:
    """Everything the cards of `task_ids` read, one query per source."""

    def __init__(
        self,
        core: Core,
        task_ids: list[str],
        now: datetime,
        items: list[inbox.InboxItem] | None = None,  # Pair Task 17
        unread: set[str] | None = None,  # Pair Task 17
        children: dict[str, HelperOfOut] | None = None,  # Pair Task 17
    ) -> None:
        self.core = core
        self.now = now
        self.children: dict[str, HelperOfOut] = (
            children if children is not None else helper_children(core)
        )  # Pair Task 17: or the board's
        kids = [c for c, of in self.children.items() if of.parent_id in task_ids]
        ids = list(dict.fromkeys([*task_ids, *kids]))
        marks = ",".join("?" for _ in ids)
        rows = core.conn.execute(
            f"SELECT * FROM tasks WHERE id IN ({marks})", ids
        ).fetchall()
        self.tasks: dict[str, Task] = {r["id"]: Task.from_row(r) for r in rows}
        self.reads = PreloadedReads(core, list(self.tasks))
        self.unread = (
            unread if unread is not None else attention_store.unread_tasks(core)
        )  # Pair Task 17: or the board's
        self.open: dict[str, _Open] = {}
        # Pair Task 17: the board builds the Inbox once and passes it in
        if items is None:
            items = inbox.inbox_items(core, now=now)
        for item in items:
            # end Pair Task 17
            if item.task_id not in self.tasks:
                continue
            try:
                kind = inbox.event_of(item, core).kind
            except Exception:  # an unreadable item still needs the operator
                kind = "agent.escalate"
            self.open.setdefault(
                item.task_id,
                _Open(kind, item.key, item.question_id, item.at, item.href),
            )
        stops = ",".join("?" for _ in STOP_KINDS)
        for r in core.conn.execute(
            "SELECT task_id, event_kind, key, created_at FROM attention_items"
            f" WHERE decision = 'interrupt' AND closed_at IS NULL"
            f" AND event_kind IN ({stops}) AND key NOT LIKE 'question:%'"
            f" AND task_id IN ({marks}) ORDER BY created_at",
            (*sorted(STOP_KINDS), *ids),
        ):
            # Pair Task 17: setdefault: the live Inbox item (a pending
            # question's Answer) wins over a stored stop row of its task
            self.open.setdefault(
                r["task_id"],
                _Open(r["event_kind"], r["key"], None, r["created_at"], None),
            )
            # end Pair Task 17
        # Pair Task 17: the previews and Done times of every card, one
        # query each (the board refreshes on every run event)
        newest = [
            runs[0].id for t in self.tasks if (runs := self.reads.runs_of_task(t))
        ]
        self._messages: dict[str, list[str]] = {}
        for i in range(0, len(newest), 500):
            chunk = newest[i : i + 500]
            marks_r = ",".join("?" for _ in chunk)
            for r in core.conn.execute(
                "SELECT subject_id, data_json FROM (SELECT subject_id, data_json,"
                " ROW_NUMBER() OVER (PARTITION BY subject_id ORDER BY id DESC) AS n"
                " FROM events WHERE subject_type = 'run' AND kind = 'run.message'"
                f" AND subject_id IN ({marks_r})) WHERE n <= ? ORDER BY subject_id, n",
                (*chunk, _SCAN),
            ):
                self._messages.setdefault(r["subject_id"], []).append(r["data_json"])
        self._done_at: dict[str, str] = {
            r["subject_id"]: r["at"]
            for r in core.conn.execute(
                "SELECT subject_id, MAX(at) AS at FROM events"
                " WHERE subject_type = 'task' AND kind = 'task.status'"
                " AND json_extract(data_json, '$.status') = 'done'"
                f" AND subject_id IN ({marks}) GROUP BY subject_id",
                ids,
            )
            if r["at"]
        }
        self.preloaded = set(newest)
        # end Pair Task 17
        # Pair Task 17 x 11 merge: every live run's wait, one query
        self.waits = run_recovery.waiting_untils(core, list(self.tasks))
        # 068 Task 5: the composed tasks among them, one query
        self.composed: set[str] = {
            r["task_id"]
            for r in core.conn.execute(
                f"SELECT task_id FROM composed_tasks WHERE task_id IN ({marks})", ids
            )
        }
        # end Pair Task 17 x 11 merge
        # 091 Task 6: the native tasks among them, one query
        self.native: set[str] = {
            r["task_id"]
            for r in core.conn.execute(
                f"SELECT task_id FROM native_tasks WHERE task_id IN ({marks})", ids
            )
        }
        # end 091 Task 6

    def message(self, run_id: str) -> str:
        """The run's newest agent message that previews to something."""
        # Pair Task 17: preloaded for every card's newest run
        if run_id in self.preloaded:
            for raw in self._messages.get(run_id, []):
                data = json.loads(raw) if raw else {}
                text = preview_text(str((data or {}).get("text") or ""))
                if text:
                    return text
            return ""
        # end Pair Task 17
        rows = self.core.conn.execute(
            "SELECT * FROM events WHERE subject_type = 'run' AND subject_id = ?"
            " AND kind = 'run.message' ORDER BY id DESC LIMIT ?",
            (run_id, _SCAN),
        )
        for row in rows:
            text = preview_text(str(Event.from_row(row).data.get("text") or ""))
            if text:
                return text
        return ""

    def settled_at(self, task: Task) -> str | None:
        watch = self.reads.watch_for_task(task.id)
        if (
            watch is not None
            and watch.state == "stopped"
            and watch.stop_reason
            in (
                "merged",
                "closed",
            )
        ):
            return watch.updated_at
        return self._done_at.get(task.id)  # Pair Task 17: preloaded


def _question_summary(q: Question) -> str:
    """A pending question in at most two plain lines: what it asks."""
    body = q.body if isinstance(q.body, dict) else {}
    for key in ("summary_plain", "question", "detail", "message"):
        got = preview_text(body.get(key) if isinstance(body.get(key), str) else None)
        if got:
            return got
    asks = body.get("questions")
    if isinstance(asks, list) and asks and isinstance(asks[0], dict):
        got = preview_text(asks[0].get("question"))
        if got:
            return got
    return {
        "approval": "Waiting for your approval",
        "permission": "Wants to use a tool",
        "failure": "Stopped after an error",
    }.get(q.kind, "Has a question for you")


def _pending(rd: PreloadedReads, task: Task) -> Question | None:
    wf = rd.workflow_for_task(task.id)
    q = rd.pending_question(wf.id) if wf is not None else None
    return q or _run_question(rd, task.id)


def _build(rd: _Reads, task: Task, now: datetime) -> CardOut:
    reads = rd.reads
    out = task_out(rd.core, task, reads)
    stage, next_action = out["stage"], out["next_action"]
    reason = stage.reason
    runs = reads.runs_of_task(task.id)  # newest first
    live = next((r for r in runs if r.status in LIVE_RUN), None)
    opened = rd.open.get(task.id)
    state = state_of(
        status=task.status,
        open_interrupt=opened is not None,
        live_run=live is not None,
        stage_reason=reason,
    )
    dot = _dot(state, opened.kind if opened else None)

    q = _pending(reads, task)
    if q is not None:
        preview, kind = _question_summary(q), "question"
    else:
        preview = rd.message(runs[0].id) if runs else ""
        kind = "message" if preview else "none"

    wf = reads.workflow_for_task(task.id)
    step: CardStepOut | None = None
    if wf is not None:
        open_steps = [s for s in reads.steps_of(wf.id) if s.state in OPEN_STATES]
        if open_steps:
            s = open_steps[-1]
            step = CardStepOut(
                label=_STEP_NAMES.get(s.kind) or stalls.step_label(s.kind),
                cycle=wf.cycles_used if s.kind in ("build", "review") else None,
            )
    branch = (wf.branch if wf is not None else None) or task.branch

    task_href = f"/tasks/{task.id}"
    if state == "needs_you" and opened is not None:
        # Orchestrator push_branch: the agent/CI push question is answered
        # on the card (Allow here, Deny in the menu), as on Telegram
        if opened.key.startswith("push_ci:"):
            primary = CardActionOut(
                label="Allow push", action="allow_push", item_key=opened.key
            )
        # end Orchestrator push_branch
        elif opened.kind in APPROVE_KINDS or opened.kind.startswith("gate."):
            href = (
                f"/tasks/{task.id}/plan"
                if opened.kind == "deliver.plan_approval"
                else opened.href or task_href
            )
            primary = CardActionOut(
                label="Approve", action="approve", href=href,
                question_id=opened.question_id, item_key=opened.key,
            )  # fmt: skip
        elif opened.question_id is not None:
            primary = CardActionOut(
                label="Answer", action="answer",
                href=f"/questions/{opened.question_id}",
                question_id=opened.question_id, item_key=opened.key,
            )  # fmt: skip
        elif opened.kind == "pr.ready" and next_action.kind == "open_pr":
            primary = CardActionOut(
                label="Open PR", action="open_pr", href=next_action.href,
                item_key=opened.key,
            )  # fmt: skip
        else:
            primary = CardActionOut(label="Open", action="open", href=task_href)
    elif state == "idle" and task.status == "draft":
        primary = CardActionOut(label="Start", action="start", href=task_href)
    else:
        primary = CardActionOut(label="Open", action="open", href=task_href)

    menu = [CardActionOut(label="Open task", action="open_task", href=task_href)]
    if state == "needs_you" and opened is not None and opened.from_inbox:
        menu.append(
            CardActionOut(label="Snooze 1 hour", action="snooze", item_key=opened.key)
        )
        if opened.key.split(":")[0] not in inbox.UNCLEARABLE:
            menu.append(
                CardActionOut(label="Clear", action="clear", item_key=opened.key)
            )
    # gate: an implement helper's proposal keeps its Dismiss on the board (P2c
    # Task 7's decision card had Start and Dismiss; the card's Approve opens
    # the draft, and Dismiss cancels it, as Telegram's button does)
    proposal = opened is not None and opened.key.startswith("proposal:")
    if state == "needs_you" and opened is not None and proposal:
        menu.append(
            CardActionOut(
                label="Dismiss proposal", action="dismiss", item_key=opened.key
            )
        )
    # end gate
    # Orchestrator push_branch
    ci = opened is not None and opened.key.startswith("push_ci:")
    if state == "needs_you" and opened is not None and ci:
        menu.append(
            CardActionOut(label="Deny push", action="deny_push", item_key=opened.key)
        )
    # end Orchestrator push_branch
    if state == "working" and live is not None:
        menu.append(CardActionOut(label="Stop", action="stop", href=f"/runs/{live.id}"))
    # Pair Task 17 (P2e R6): a task waiting for a free account says where to look
    if reason == "capacity":
        menu.append(
            CardActionOut(
                label="See accounts", action="open", href="/settings/accounts"
            )
        )
    # end Pair Task 17

    times = [r.last_activity_at for r in runs] + [task.created_at]
    if opened is not None:
        times.append(opened.at)
    return CardOut(
        task_id=task.id,
        title=task.title,
        state=state,
        dot=dot,
        preview=preview,
        preview_kind=kind,  # type: ignore[arg-type]
        repo=task.repo,
        branch=branch,
        age_seconds=_age(now, *times),
        primary=primary,
        menu=menu,
        step=step,
        children=[],
        unread=task.id in rd.unread,
        settled_at=rd.settled_at(task) if state == "done" else None,
        # Pair Task 11 fix round 1
        waiting_until=(  # Pair Task 17 x 11 merge: preloaded
            rd.waits.get(live.id)
            if live is not None and live.status == "running"
            else None
        ),
        # end Pair Task 11
        why=(  # 068; 091 Task 6: a native task's phase
            why_of(rd.core, task.id)
            if task.id in rd.composed
            else native_why_of(rd.core, task.id)
            if task.id in rd.native
            else None
        ),
        declines=declines_of(rd.core, task.id) if task.id in rd.composed else [],
    )


def cards_for(
    core: Core, config: Config, task_ids: Iterable[str], now: datetime
) -> list[CardOut]:
    """The cards of `task_ids` in their order, read in one pass. A helper
    child whose parent is in `task_ids` is folded into its parent's
    `children` and not returned; an unknown id is left out."""
    del config  # the card reads only the database (kept for the board's call)
    return cards_pass(core, task_ids, now).cards


# Pair Task 17
class CardsPass:
    """One read pass: the cards (as `cards_for`), every built card by id (a
    folded child's too) and when each task's open Interrupt began."""

    def __init__(
        self, cards: list[CardOut], built: dict[str, CardOut], waiting: dict[str, str]
    ) -> None:
        self.cards, self.built, self.waiting = cards, built, waiting


def cards_pass(
    core: Core,
    task_ids: Iterable[str],
    now: datetime,
    items: list[inbox.InboxItem] | None = None,
    *,
    unread: set[str] | None = None,
    children: dict[str, HelperOfOut] | None = None,
) -> CardsPass:
    """`cards_for`'s pass; `items`, `unread` and `children` are the Inbox,
    the unread tasks and the helper children when the caller read them."""
    wanted = list(dict.fromkeys(task_ids))
    if not wanted:
        return CardsPass([], {}, {})
    rd = _Reads(core, wanted, now, items, unread, children)
    built = {tid: _build(rd, t, now) for tid, t in rd.tasks.items()}
    # end Pair Task 17
    out: list[CardOut] = []
    for tid in wanted:
        card = built.get(tid)
        if card is None:
            continue
        of = rd.children.get(tid)
        if of is not None and of.parent_id in wanted:
            continue
        kids = [
            CardChildOut(
                task_id=k.task_id,
                role=rd.children[k.task_id].kind,
                dot=k.dot,
                preview=k.preview,
                age_seconds=k.age_seconds,
            )
            for kid, of_kid in rd.children.items()
            if of_kid.parent_id == tid and (k := built.get(kid)) is not None
        ]
        out.append(card.model_copy(update={"children": kids}))
    # Pair Task 17
    waiting = {tid: o.at for tid, o in rd.open.items()}
    return CardsPass(out, built, waiting)
    # end Pair Task 17


def card_for(core: Core, config: Config, task_id: str, now: datetime) -> CardOut:
    """One task's card (raises LookupError for an unknown task)."""
    got = cards_for(core, config, [task_id], now)
    if not got:
        raise LookupError(task_id)
    return got[0]


def cards_router(core: Core, config: Callable[[], Config]) -> APIRouter:
    """`config()` is the live config (a reload replaces it)."""
    router = APIRouter()

    # SQLite stays on the event-loop thread (home_api, Ruling R8).
    @router.get("/tasks/{task_id}/card", responses={404: {"description": "no task"}})
    async def task_card(task_id: str) -> CardOut:
        try:
            return card_for(core, config(), task_id, core.clock())
        except LookupError as exc:
            raise HTTPException(404, "That task is gone.") from exc

    return router
