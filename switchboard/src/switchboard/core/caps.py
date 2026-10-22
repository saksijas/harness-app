"""M4R Task 12: the caps (spec §7.3, §7.4; R14, R15, F13, F14).

Task 4 measures a task's agent time, tokens and cost (`usage.budget`) and
says which cap it reached (`usage.cap_reached`). This module holds what a
reached cap does to the database and what the operator reads, all from
Core's numbers (never agent text):

- **one question per task** (`task_budgets.cap_question_id`): `reached_tx`
  sets it with the `budget.cap_reached` event, in the transaction that
  raises the cap question (with the step's failure, for a delivery);
  `question_pending` says whether it still waits; an answer clears it.
- **Extend** (`extend_tx`): a `budget_extensions` row for the reached kind
  (the amount the question offered: `extend_percent` of the cap in force
  when it was asked, so a second extension adds half of the extended cap),
  the `budget.extended` event and the cleared question id, in the answer's
  transaction. An extension of a cap set to 0 is recorded and changes
  nothing: `usage.budget` keeps that cap off.
- **the body** (`body_facts`, `detail`): which cap, used and allowed, the
  top runs by tokens, the whole budget, and a cost note when some usage
  had no price (Codex unpriced): the cost cap is checked on the known part
  only (`usage.cap_reached`), and the question says so.
- **the restart's facts** (`restart_detail`): Core's cap line for the
  checkpoint prompt of the step restarted after Extend (cause `budget`).

The event data names the cap kind `cap_kind`: an event's own `kind` key is
its event kind wherever events are read (`Core.events_for`).

Every write is `*_tx` (the caller's `core.tx()`, on the event loop).
"""

import math
from typing import TYPE_CHECKING, Any

from switchboard.core import usage
from switchboard.core.store import new_id

if TYPE_CHECKING:
    from switchboard.config import BudgetSettings
    from switchboard.core.models import Question
    from switchboard.core.service import Core

CAUSE = "budget"  # error_kind, labels, the restart's cause
LABELS = "budget"  # action_labels.json `budget.<action>`
REACHED = ("run", "start")  # stopped mid-run / refused at a step start
# How long a run reaching a cap gets to end its turn after the interrupt
# (spec §7.4: 30 s); `RunManager.cap_interrupt_seconds` (tests shorten it).
CAP_INTERRUPT_SECONDS = 30.0
REACHED_EVENT = "budget.cap_reached"  # on the task
EXTENDED_EVENT = "budget.extended"  # on the task
CAP_WORDS = {
    "minutes": "agent-time cap",
    "tokens": "token cap",
    "cost_usd": "cost cap",
}
MAX_TOKENS = 2**53


def _in_tx(core: "Core", what: str) -> None:
    if not core.conn.in_transaction:  # explicit: `python -O` keeps it
        raise AssertionError(f"caps.{what} needs core.tx()")


# --- numbers -----------------------------------------------------------------


def number(kind: str, value: float) -> int | float:
    """A cap value as the body stores it: whole tokens, minutes to the
    hundredth, dollars to the ten-thousandth."""
    if kind == "tokens":
        return round(value)
    return round(float(value), 2 if kind == "minutes" else 4)


def amount_of(kind: str, cap: float, percent: int) -> int | float:
    """What Extend adds: `percent` of the cap in force (never nothing)."""
    raw = float(cap) * percent / 100
    if kind == "tokens":
        return max(round(raw), 1)
    return max(number(kind, raw), 0.01)


def fmt(kind: str, value: float) -> str:
    """Core's words for a cap value ("1,250 tokens", "180 agent-minutes",
    "$2.50")."""
    if kind == "tokens":
        return f"{round(value):,} tokens"
    if kind == "minutes":
        text = f"{float(value):,.1f}".removesuffix(".0")
        return f"{text} agent-minutes"
    return f"${float(value):,.2f}"


def extend_entry(kind: str, amount: int | float) -> dict[str, Any]:
    """The `extend` of an `extend_budget` plan entry (checked)."""
    check_extend({"kind": kind, "amount": amount})
    return {"kind": kind, "amount": amount}


def check_extend(value: Any) -> tuple[str, float]:
    """(kind, amount) of an `extend` object; ValueError unless it names a
    cap kind and a finite positive number. Run before an answer's
    compare-and-set (an answer is irrevocable)."""
    if not isinstance(value, dict):
        raise ValueError("the extension is not an object")
    kind, amount = value.get("kind"), value.get("amount")
    if kind not in usage.CAP_KINDS:
        raise ValueError(f"the extension names an unknown cap {kind!r}")
    if (
        isinstance(amount, bool)
        or not isinstance(amount, int | float)
        or not math.isfinite(amount)
        or not 0 < amount < MAX_TOKENS
    ):
        raise ValueError("the extension's amount is not a positive number")
    return str(kind), float(amount)


# --- what the operator reads ---------------------------------------------------


def cap_facts(hit: usage.CapHit) -> dict[str, Any]:
    """The body's `cap`: which cap, used and allowed."""
    return {
        "kind": hit.kind,
        "used": number(hit.kind, hit.used),
        "cap": number(hit.kind, hit.cap),
    }


def budget_facts(b: usage.Budget) -> dict[str, Any]:
    """The whole budget at the question (every cap; None: off)."""

    def part(kind: str, used: float, cap: float | None, ext: float) -> dict:
        return {
            "used": number(kind, used),
            "cap": None if cap is None else number(kind, cap),
            "extended": number(kind, ext),
        }

    return {
        "minutes": part("minutes", b.minutes, b.cap_minutes, b.extended_minutes),
        "tokens": part("tokens", b.tokens, b.cap_tokens, b.extended_tokens),
        "cost_usd": part("cost_usd", b.cost_usd, b.cap_cost_usd, b.extended_cost_usd),
        "cost_complete": b.cost_complete,
    }


def cost_note(core: "Core", b: usage.Budget) -> str | None:
    """None when every sample was priced; else what the cost misses (Task 4
    records an unpriced sample as `cost_source: none`)."""
    if b.cost_complete:
        return None
    row = core.conn.execute(
        "SELECT 1 FROM run_usage WHERE (task_id = ? OR task_id IN"  # P2c Task 6
        f" ({usage.HELPER_CHILDREN})"  # P2c Task 5 fix round 1 (R8)
        f" OR task_id IN ({usage.COMPOSED_CHILDREN}))"  # 031 Task 8: its agents
        " AND cost_source = 'none' AND runtime = 'codex' LIMIT 1",
        (b.task_id, b.task_id, b.task_id),
    ).fetchone()
    if row is not None:
        return "cost incomplete: Codex unpriced"
    return "cost incomplete: some usage had no price"


def raises(kind: str, amount: int | float, percent: int) -> str:
    """What Extend does, in words ("raises the budget by 500 tokens (50%)")."""
    return f"raises the budget by {fmt(kind, amount)} ({percent}%)"


def detail(*, hit: usage.CapHit, note: str | None, stopped: str, then: str) -> str:
    """The question's `detail` (Telegram's first lines): the cap, used and
    allowed (with the cost note on a cost cap), what Switchboard did
    (`stopped`), then the sentence `then` (what Extend does). Core values
    only."""
    word = CAP_WORDS[hit.kind]
    priced = f"; {note}" if note and hit.kind == "cost_usd" else ""
    return (
        f"The task reached its {word} ({fmt(hit.kind, hit.used)} of"
        f" {fmt(hit.kind, hit.cap)}{priced}), so {stopped}. {then}"
    )


def body_facts(
    core: "Core",
    b: usage.Budget,
    hit: usage.CapHit,
    *,
    amount: int | float,
    percent: int,
    reached: str,
) -> dict[str, Any]:
    """The cap question's own body keys (a delivery's and a manual run's)."""
    if reached not in REACHED:
        raise ValueError(f"bad reached {reached!r}")
    return {
        "labels": LABELS,
        "cap": cap_facts(hit),
        "reached": reached,
        "extend": {"kind": hit.kind, "amount": amount, "percent": percent},
        "top_runs": usage.top_runs(core, b.task_id),
        "budget": budget_facts(b),
        "cost_note": cost_note(core, b),
    }


def is_cap_question(q: "Question") -> bool:
    return q.body.get("error_kind") == CAUSE


def question_pending(core: "Core", b: usage.Budget) -> bool:
    """The task's cap question is still waiting for the operator."""
    if b.cap_question_id is None:
        return False
    for table in ("workflow_questions", "questions"):
        row = core.conn.execute(
            f"SELECT status FROM {table} WHERE id = ?", (b.cap_question_id,)
        ).fetchone()
        if row is not None:
            return row["status"] == "pending"
    return False


def restart_detail(facts: dict[str, Any]) -> str:
    """Core's cap line for the checkpoint prompt of a step restarted after
    Extend (its `restart` facts: `cap`, `extend`)."""
    cap = facts.get("cap") if isinstance(facts.get("cap"), dict) else {}
    kind, used, allowed = cap.get("kind"), cap.get("used"), cap.get("cap")
    amount = facts.get("extend")
    numbers = (used, allowed, amount)
    if kind not in CAP_WORDS or not all(
        isinstance(n, int | float) and not isinstance(n, bool) for n in numbers
    ):
        return "the task reached a budget cap; the operator extended it"
    return (
        f"its {CAP_WORDS[kind]}: {fmt(kind, used)} used of {fmt(kind, allowed)};"
        f" the operator extended the cap by {fmt(kind, amount)}"
    )


# --- writes ----------------------------------------------------------------------


def reached_tx(
    core: "Core",
    *,
    task_id: str,
    hit: usage.CapHit,
    question_id: str,
    reached: str,
    run_id: str | None,
    workflow_id: str | None = None,
    step_id: str | None = None,
) -> None:
    """The task's cap question id and `budget.cap_reached`, in the caller's
    transaction (the one that raises the question and fails the step)."""
    _in_tx(core, "reached_tx")
    core.conn.execute(
        "INSERT INTO task_budgets (task_id, cap_question_id, updated_at)"
        " VALUES (?, ?, ?) ON CONFLICT(task_id) DO UPDATE"
        " SET cap_question_id = excluded.cap_question_id,"
        " updated_at = excluded.updated_at",
        (task_id, question_id, core.now()),
    )
    core._event(
        "task",
        task_id,
        REACHED_EVENT,
        cap_kind=hit.kind,
        used=number(hit.kind, hit.used),
        cap=number(hit.kind, hit.cap),
        reached=reached,
        question_id=question_id,
        run_id=run_id,
        workflow_id=workflow_id,
        step_id=step_id,
    )


def clear_tx(core: "Core", *, task_id: str, question_id: str) -> None:
    """The cap question was answered (or is gone): no longer the task's."""
    _in_tx(core, "clear_tx")
    core.conn.execute(
        "UPDATE task_budgets SET cap_question_id = NULL, updated_at = ?"
        " WHERE task_id = ? AND cap_question_id = ?",
        (core.now(), task_id, question_id),
    )


def extend_tx(
    core: "Core",
    *,
    task_id: str,
    extend: Any,
    question_id: str,
    by: str,
    settings: "BudgetSettings",
) -> str:
    """Extend: a `budget_extensions` row (append-only), `budget.extended`
    (with the cap now in force; None: that cap is off) and the cleared
    question id, in the caller's transaction (the answer's). ValueError for
    a malformed `extend`, before anything is written. The extension id."""
    _in_tx(core, "extend_tx")
    kind, amount = check_extend(extend)
    ext_id = new_id("bx")
    core.conn.execute(
        "INSERT INTO budget_extensions (id, task_id, kind, amount, question_id,"
        " by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (ext_id, task_id, kind, amount, question_id, by, core.now()),
    )
    clear_tx(core, task_id=task_id, question_id=question_id)
    b = usage.budget(core, task_id, settings)
    now_cap = {"minutes": b.cap_minutes, "tokens": b.cap_tokens}.get(
        kind, b.cap_cost_usd
    )
    core._event(
        "task",
        task_id,
        EXTENDED_EVENT,
        cap_kind=kind,
        amount=number(kind, amount),
        cap=None if now_cap is None else number(kind, now_cap),
        question_id=question_id,
        extension_id=ext_id,
        by=by,
    )
    return ext_id


def answered_tx(
    core: "Core",
    *,
    task_id: str,
    question: "Question",
    extend: Any | None,
    by: str,
    settings: "BudgetSettings",
) -> None:
    """An answer to a cap question, in its transaction: Extend (`extend` is
    the offered extension) adds its row; any other answer only clears the
    task's cap question id."""
    if extend is not None:
        extend_tx(
            core,
            task_id=task_id,
            extend=extend,
            question_id=question.id,
            by=by,
            settings=settings,
        )
        return
    clear_tx(core, task_id=task_id, question_id=question.id)
