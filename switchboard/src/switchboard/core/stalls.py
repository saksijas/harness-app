"""M4R Task 9: what a stall does (spec §4, §5.1, §6; R5-R11).

The heartbeat (Task 5) says a run stopped making progress (`Verdict`). This
module holds the facts the stall policy works from, all Core-measured:

- **lineage** (R6): the id of the first step in a chain of restarts. A
  `restart` step carries `input.restart.lineage`; every other step is its
  own lineage (an operator `retry_step` from another failure starts a new
  one). The count is the number of `stalls` rows of the lineage, read from
  the database, so a daemon restart between two stalls still asks.
- **cause** (R1): the verdict's, or `usage_limit` when the run's account
  had its rate limit rejected (Task 2's `run.runtime.rate_limit` event,
  status `rejected`, reset time not passed) or, since the Task 15 fix, is
  cooling down or switched off as unusable (spec §3.4); the verdict's cause
  is then the `underlying` one. A usage limit is the account's, not the run's: it
  never restarts the step; the account cools down (M3c) and the operator is
  asked, Continue going through capacity like any start.
- **the one action that unblocks it** (§6.3, R11): a fixed table.
- **the restart step's input** (R7): the stalled step's input without the
  keys a launch or an answer added, plus `restart` {stall_id, lineage,
  cause, of, purpose, account[, exclude_accounts]}.
- **the `stalls` row** (append-only; only `outcome` moves, `restarted` ->
  `restart_refused`, when the restart's start is refused).

Telegram text built here holds Core values only: the task's `agent_title`,
step labels, causes, the verdict's Core-written detail (tool names, counts,
durations), account aliases and times. Never agent text.

Every write is `*_tx` (the caller's `core.tx()`, on the event loop).
"""

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from switchboard.core.store import new_id

if TYPE_CHECKING:
    from switchboard.core.heartbeat import Verdict
    from switchboard.core.models import Run
    from switchboard.core.service import Core
    from switchboard.workflow.records import Step

CAUSES = (
    "session_gone",
    "tool_overrun",
    "tool_hung",
    "silent",
    "tool_loop",
    "no_progress",
    "usage_limit",
)
OUTCOMES = ("restarted", "asked", "restart_refused")
# runtimes.claude_signals.RATE_LIMIT_EVENT (not imported: Core never
# imports a runtime); its status `rejected` is the usage_limit label.
RATE_LIMIT_EVENT = "run.runtime.rate_limit"
LIMITED_STATUS = "rejected"
STALL_EVENT = "run.stalled"  # on the run, in the stall row's transaction
REFUSED_EVENT = "stall.restart_refused"  # on the workflow
NOTICE_KIND = "stall_notice"
LABELS = "stall"  # action_labels.json `stall.<action>`
QUESTION_ACTIONS = ("manual", "retry_step", "cancel")
# Keys a step's input gains at launch or from an answer (engine.LAUNCH_KEYS),
# the retry bookkeeping, and an earlier restart's facts: a restart starts
# from the stalled step's own input and nothing else. Dropping
# `purpose_of_retry` matters: a retry of the restart step (after a refusal)
# must stay a restart, never resume the stalled session.
DROPPED = (
    "template",
    "template_sha256",
    "operator_note",
    "retry_of",
    "purpose_of_retry",
    "restart",
)
# The purposes a restart recomposes the stalled step's prompt for.
ORIGINAL_PURPOSES = ("initial", "revision", "correction", "fixup", "rebuild")
DETAIL_MAX = 300
_STEP_LABELS = {"plan": "Plan", "build": "Build", "review": "Review"}

# spec §6.3: cause -> (the action that unblocks it, the sentence)
_UNBLOCK: dict[str, tuple[str, str]] = {
    "silent": (
        "retry_step",
        "The session went quiet; a fresh session usually picks up.",
    ),
    "tool_hung": ("manual", "The command seems to wait for input or a lock."),
    "tool_overrun": (
        "manual",
        "If it is a long suite, raise heartbeat.tool_max_minutes.",
    ),
    "session_gone": (
        "retry_step",
        "If it repeats, run `switchboard doctor` (account login).",
    ),
    # M4R final fix P (P6): Telegram cannot take a note (a failure question
    # is answered with its buttons only), so the sentence sends the operator
    # to Details, where Continue takes one.
    "no_progress": ("retry_step", "Open Details to add a note for the restart."),
    "tool_loop": ("retry_step", "Open Details to add a note for the restart."),
    # end M4R final fix P
}


@dataclass(frozen=True)
class Unblock:
    """The one action that unblocks a stall (spec §6.3)."""

    action: str  # retry_step | manual | retry_other_account | wait
    sentence: str  # Core values only
    exclude_account: str | None = None  # Continue must avoid this account

    @property
    def answer(self) -> str:
        """The question action that carries it out (listed first): another
        account and waiting are both Continue (a `restart` step that goes
        through capacity)."""
        if self.action in ("retry_other_account", "wait"):
            return "retry_step"
        return self.action


@dataclass(frozen=True)
class RateLimit:
    """A rejected rate limit on the run's account (Task 2's event)."""

    resets_at: datetime | None
    # M4R final fix P (P7): the account is logged out (switched off as
    # unusable), not limited: there is no reset time to wait for.
    logged_out: bool = False
    # end M4R final fix P


@dataclass(frozen=True)
class Stall:
    id: str
    run_id: str
    task_id: str
    workflow_id: str | None
    step_id: str | None
    lineage: str
    seq: int
    cause: str
    underlying: str | None
    detail: str
    recommended: str
    evidence: dict[str, Any]
    session_id: str | None
    outcome: str
    restart_step_id: str | None
    question_id: str | None
    created_at: str


# --- steps -----------------------------------------------------------------------


def restart_of(step: "Step") -> dict[str, Any] | None:
    """The restart facts of a step that restarts a stalled one: purpose
    `restart`, or a retry of a restart step (a refused start's
    `restore_hooks`/`allow`, an invalid output's retry). None for any other
    step. A restart step with a malformed `restart` input gives {} (still a
    restart: it never resumes a session; its launch then fails closed)."""
    purpose = step.purpose
    if purpose == "retry":
        purpose = step.input.get("purpose_of_retry")
    if purpose != "restart":
        return None
    facts = step.input.get("restart")
    return facts if isinstance(facts, dict) else {}


def original_purpose(step: "Step") -> str:
    """The purpose whose prompt the step (re)composes: a restart's stalled
    step's (a correction keeps its packets, F11), a retry's retried one."""
    facts = restart_of(step)
    if facts is not None:
        got = facts.get("purpose")
        return got if isinstance(got, str) and got in ORIGINAL_PURPOSES else "initial"
    purpose = step.purpose
    if purpose == "retry":
        purpose = step.input.get("purpose_of_retry") or "initial"
    return str(purpose)


def lineage_of(step: "Step") -> str:
    """R6: a `restart` step's lineage (the first step of its chain), else
    the step's own id (a retry from another failure starts a new one)."""
    if step.purpose == "restart":
        facts = step.input.get("restart")
        lineage = facts.get("lineage") if isinstance(facts, dict) else None
        if isinstance(lineage, str) and lineage:
            return lineage
    return step.id


def restart_excluded(step: "Step") -> frozenset[str]:
    """Accounts a restart step may not run on (usage_limit's Continue)."""
    facts = restart_of(step) or {}
    names = facts.get("exclude_accounts") or ()
    return frozenset(a for a in names if isinstance(a, str) and a)


def restart_input(
    step: "Step",
    *,
    stall_id: str,
    lineage: str,
    cause: str,
    account: str | None,
    exclude_accounts: tuple[str, ...] | list[str] = (),
) -> dict[str, Any]:
    """The input of the step that restarts `step` (R7): its own input minus
    DROPPED, plus the restart facts. Nothing is stored twice: the prompt is
    recomposed from this input at launch."""
    kept = {k: v for k, v in step.input.items() if k not in DROPPED}
    facts: dict[str, Any] = {
        "stall_id": stall_id,
        "lineage": lineage,
        "cause": cause,
        "of": step.id,
        "purpose": original_purpose(step),
        "account": account,
    }
    if exclude_accounts:
        facts["exclude_accounts"] = sorted(set(exclude_accounts))
    return {**kept, "restart": facts}


def step_label(kind: str) -> str:
    """How the operator reads a step kind ("Build", "PR review")."""
    from switchboard.workflow.kinds import STEP_LABELS

    return _STEP_LABELS.get(kind) or STEP_LABELS.get(kind) or kind.capitalize()


# --- the database ------------------------------------------------------------------


def count(core: "Core", lineage: str) -> int:
    """The stalls recorded in `lineage` (R6: from the database)."""
    row = core.conn.execute(
        "SELECT COUNT(*) FROM stalls WHERE lineage = ?", (lineage,)
    ).fetchone()
    return int(row[0])


def previous(core: "Core", lineage: str) -> list[dict[str, Any]]:
    """The lineage's earlier stalls, oldest first ({seq, cause})."""
    rows = core.conn.execute(
        "SELECT seq, cause FROM stalls WHERE lineage = ? ORDER BY seq", (lineage,)
    ).fetchall()
    return [{"seq": int(r["seq"]), "cause": r["cause"]} for r in rows]


def get(core: "Core", stall_id: Any) -> Stall | None:
    if not isinstance(stall_id, str):
        return None
    row = core.conn.execute("SELECT * FROM stalls WHERE id = ?", (stall_id,)).fetchone()
    if row is None:
        return None
    data = dict(row)
    data["evidence"] = json.loads(data.pop("evidence_json") or "{}")
    return Stall(**data)


def last_tool(evidence: dict[str, Any]) -> str | None:
    """The tool the restart prompt says not to repeat: the open one, else
    the last one called (heartbeat.tool_label names, Core-checked)."""
    tool = evidence.get("open_tool")
    if isinstance(tool, dict) and isinstance(tool.get("name"), str):
        return str(tool["name"])
    recent = evidence.get("recent_tools")
    if isinstance(recent, list) and recent and isinstance(recent[-1], str):
        return str(recent[-1])
    return None


def rate_limit(core: "Core", run: "Run") -> RateLimit | None:
    """The run's latest rate-limit note when it says `rejected` and its reset
    time (if any) has not passed; else None."""
    row = core.conn.execute(
        "SELECT data_json FROM events WHERE subject_type = 'run' AND subject_id = ?"
        " AND kind = ? ORDER BY id DESC LIMIT 1",
        (run.id, RATE_LIMIT_EVENT),
    ).fetchone()
    if row is None:
        return None
    try:
        data = json.loads(row["data_json"])
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("status") != LIMITED_STATUS:
        return None
    raw = data.get("resets_at")
    resets: datetime | None = None
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        try:
            resets = datetime.fromtimestamp(raw, UTC)
        except (OverflowError, OSError, ValueError):
            resets = None
        if resets is not None and resets <= core.clock():
            return None  # the limit has reset
    return RateLimit(resets)


# M4R Task 15 fix: spec §3.4's account enrichment reads the account's state
# too, as Task 10's manual policy does: a step run on an account M3c cooled
# down (its usage poll, another run's limit) or switched off is at a limit
# even when the run itself reported none (a Codex run never does).
def account_limit(core: "Core", run: "Run") -> RateLimit | None:
    """The run's account is cooling down (M3c; its end is the reset time) or
    switched off as unusable (no reset time); else None."""
    from switchboard.core import account_state

    if not run.account:
        return None
    try:
        state = account_state.get_state(core, run.account)
    except KeyError:
        return None
    # M4R final fix P (P7): a logout first: waiting does not end it, and
    # the sentence names `switchboard account login`, not a reset time.
    if account_state.logged_out(state):
        return RateLimit(None, logged_out=True)
    # end M4R final fix P
    if state.cooldown_until and state.cooldown_until > core.now():
        try:
            return RateLimit(datetime.fromisoformat(state.cooldown_until))
        except ValueError:
            return RateLimit(None)
    return None


# end M4R Task 15 fix


def label(core: "Core", run: "Run", verdict: "Verdict") -> tuple[str, str | None]:
    """(cause, underlying): `usage_limit` over the verdict's cause while the
    run's account is rate-limited (R1) or, per spec §3.4, cooling down or
    unusable (`account_limit`), else the verdict's cause."""
    if run.account and (
        rate_limit(core, run) is not None
        or account_limit(core, run) is not None  # M4R Task 15 fix
    ):
        return "usage_limit", str(verdict.cause)
    return str(verdict.cause), None


def record_tx(
    core: "Core",
    *,
    run: "Run",
    step: "Step | None",
    lineage: str,
    seq: int,
    cause: str,
    underlying: str | None,
    detail: str,
    recommended: str,
    evidence: dict[str, Any],
    outcome: str,
    restart_step_id: str | None = None,
    question_id: str | None = None,
    stall_id: str | None = None,
    notice: dict[str, Any] | None = None,
    notice_message_id: str | None = None,
) -> str:
    """Insert the stall row and its `run.stalled` event in the caller's
    transaction (with the step's failure and its restart step or question).
    The row keeps the stopped session's id (R5). Returns the stall id."""
    if not core.conn.in_transaction:
        raise AssertionError("stalls.record_tx needs core.tx()")
    if cause not in CAUSES or outcome not in OUTCOMES:
        raise ValueError(f"bad stall {cause!r} / {outcome!r}")
    sid = stall_id or new_id("stl")
    workflow_id = step.workflow_id if step is not None else None
    step_id = step.id if step is not None else None
    core.conn.execute(
        "INSERT INTO stalls (id, run_id, task_id, workflow_id, step_id, lineage,"
        " seq, cause, underlying, detail, recommended, evidence_json, session_id,"
        " outcome, restart_step_id, question_id, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            sid,
            run.id,
            run.task_id,
            workflow_id,
            step_id,
            lineage,
            seq,
            cause,
            underlying,
            detail[:2000],
            recommended,
            json.dumps(evidence, sort_keys=True),
            run.session_id,
            outcome,
            restart_step_id,
            question_id,
            core.now(),
        ),
    )
    core._event(
        "run",
        run.id,
        STALL_EVENT,
        stall_id=sid,
        lineage=lineage,
        seq=seq,
        cause=cause,
        underlying=underlying,
        outcome=outcome,
        workflow_id=workflow_id,
        step_id=step_id,
        restart_step_id=restart_step_id,
        question_id=question_id,
        notice=notice,
        notice_message_id=notice_message_id,
    )
    return sid


def mark_refused_tx(core: "Core", step: "Step") -> bool:
    """`step`'s start was refused (the worktree hook guard, Task 11's
    `before_run`): when it is the automatic restart of a stall, that stall
    row's outcome becomes `restart_refused`, in the transaction of the
    refusal's question. False: not an automatic restart (nothing to mark)."""
    if not core.conn.in_transaction:
        raise AssertionError("stalls.mark_refused_tx needs core.tx()")
    if step.purpose != "restart":
        return False
    row = core.conn.execute(
        "SELECT id FROM stalls WHERE restart_step_id = ? AND outcome = 'restarted'",
        (step.id,),
    ).fetchone()
    if row is None:
        return False
    core.conn.execute(
        "UPDATE stalls SET outcome = 'restart_refused' WHERE id = ?", (row["id"],)
    )
    core._event(
        "workflow",
        step.workflow_id,
        REFUSED_EVENT,
        stall_id=row["id"],
        step_id=step.id,
    )
    return True


# --- what the operator reads ------------------------------------------------------


def _when(resets_at: datetime | None) -> str:
    if resets_at is None:
        return "its reset time"
    return resets_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


# M4R final fix P: a reset time that is not in the future.
def window_passed(resets_at: datetime | None, now: datetime | None) -> bool:
    return resets_at is not None and now is not None and resets_at <= now


# end M4R final fix P


def unblock(
    cause: str,
    *,
    account: str | None = None,
    free_account: str | None = None,
    resets_at: datetime | None = None,
    logged_out: bool = False,  # M4R final fix P (P7)
    now: datetime | None = None,  # M4R final fix P: with `resets_at`
) -> Unblock:
    """spec §6.3, filled from recorded facts only (aliases, a reset time)."""
    if cause == "usage_limit":
        who = account or "the account"
        # M4R final fix P (P7): a logged-out account has no reset to wait
        # for; the fix is the login. (P, expired window): a limit whose reset
        # time has passed is over, whoever else is free.
        if logged_out:
            login = f"{who} is logged out: run `switchboard account login {who}`"
            if free_account:
                return Unblock(
                    "retry_other_account",
                    f"{login}. {free_account} is free: Continue runs the step there.",
                    exclude_account=account,
                )
            return Unblock("wait", f"{login}, then Continue.")
        if window_passed(resets_at, now):
            return Unblock(
                "retry_step",
                f"{who}'s limit window has passed; Continue should work now.",
            )
        # end M4R final fix P
        if free_account:
            return Unblock(
                "retry_other_account",
                f"{who} is at its usage limit; {free_account} is free: Continue"
                f" runs the step there.",
                exclude_account=account,
            )
        return Unblock(
            "wait",
            f"{who} is at its usage limit until {_when(resets_at)} and no other"
            " account is free: Continue then (or now, and the step waits for an"
            " account).",
        )
    if cause not in _UNBLOCK:
        raise ValueError(f"bad stall cause {cause!r}")
    action, sentence = _UNBLOCK[cause]
    return Unblock(action, sentence)


def ordered_actions(first: str) -> list[str]:
    """The question's actions, the recommended one first (R9)."""
    return [first, *(a for a in QUESTION_ACTIONS if a != first)]


def _one_line(text: str, cap: int = DETAIL_MAX) -> str:
    return " ".join(str(text).split())[:cap]


def question_detail(
    *,
    kind: str,
    seq: int,
    cause: str,
    underlying: str | None,
    detail: str,
    account: str | None,
    resets_at: datetime | None,
    sentence: str,
    logged_out: bool = False,  # M4R final fix P (P7)
    now: datetime | None = None,  # M4R final fix P: with `resets_at`
) -> str:
    """The question's `detail` (Telegram's first lines until Task 13
    renders the stall body): Core values only."""
    what = f"{step_label(kind)} stalled{' again' if seq > 1 else ''}"
    # M4R final fix P: a logout and an expired window are not "at its usage
    # limit (until ...)".
    who = account or "its account"
    if cause == "usage_limit" and logged_out:
        head = f"{what} ({underlying}: {_one_line(detail)}) while {who} was logged out."
    elif cause == "usage_limit" and window_passed(resets_at, now):
        head = (
            f"{what} ({underlying}: {_one_line(detail)}); {who}'s limit window"
            " has passed."
        )
    # end M4R final fix P
    elif cause == "usage_limit":
        head = (
            f"{what} ({underlying}: {_one_line(detail)}) while"
            f" {account or 'its account'} was at its usage limit (until"
            f" {_when(resets_at)})."
        )
    else:
        head = f"{what} ({cause}): {_one_line(detail)}."
    return f"{head} {sentence}"


def notice_text(
    *, kind: str | None, title: str, cause: str, detail: str, link: str
) -> str:
    """The first-stall notice (spec §6.1; no buttons): the plain text until
    Task 13 renders the structured `stall_notice`. `kind` None: a manual run
    ("Run of ...")."""
    flat = _one_line(title, 120) or "(untitled)"
    what = step_label(kind) if kind else "Run"
    return (
        f'⏸ {what} of "{flat}" stalled: {_one_line(detail)} ({cause}).\n'
        f"Restarted once from the checkpoint. Details: {link}"
    )


def notice_facts(
    *, stall_id: str, kind: str | None, cause: str, detail: str, link: str
) -> dict[str, Any]:
    """The structured first-stall notice (`kind: stall_notice`) Task 13
    renders; stored on the `run.stalled` event (`step` None: a manual run)."""
    return {
        "kind": NOTICE_KIND,
        "stall_id": stall_id,
        "step": kind,
        "cause": cause,
        "detail": _one_line(detail),
        "restarted": True,
        "link": link,
    }


def notice_tx(
    core: "Core",
    task: Any,
    *,
    base_url: str,
    stall_id: str,
    kind: str | None,
    cause: str,
    detail: str,
) -> tuple[dict[str, Any], str]:
    """The first-stall notice for a step run (`kind` its step kind) or a
    manual run (`kind` None), in the caller's transaction (the stall's):
    one recorded `core_to_user` row, no buttons. Returns (the structured
    notice for `record_tx`'s `notice`, the message id). Call it only when
    `heartbeat.notify_first_stall` is on. Title: `agent_title` (never a
    Linear title).

    Pair Task 4 (noise fix 9): the row is the web's (channel `web`) and its
    attention item is `stall.first`, Unread: Core already restarted the
    run, so nothing reaches Telegram; the second stall's question does."""
    from switchboard.core.models import agent_title
    from switchboard.workflow import records

    if not core.conn.in_transaction:
        raise AssertionError("stalls.notice_tx needs core.tx()")
    source = records.task_source(core, task.id)
    link = f"{base_url.rstrip('/')}/app/tasks/{task.id}"
    text = notice_text(
        kind=kind,
        title=agent_title(task, source.source if source is not None else None),
        cause=cause,
        detail=detail,
        link=link,
    )
    facts = notice_facts(
        stall_id=stall_id, kind=kind, cause=cause, detail=detail, link=link
    )
    # Pair Task 4
    from switchboard import attention_store

    message_id = core._record_message_tx("core_to_user", "web", text)
    attention_store.record_tx(
        core, first_stall_event(core, task.id, stall_id), message_id=message_id
    )
    return facts, message_id
    # end Pair Task 4


# Pair Task 4 (noise fix 9)
def first_stall_event(core: "Core", task_id: str, stall_id: str) -> Any:
    """The first stall as an attention event: Unread on its task."""
    from switchboard.attention import Event

    return Event("stall.first", f"stall:{stall_id}", task_id, core.clock())


def first_stall_item_tx(core: "Core", task_id: str, stall_id: str) -> None:
    """Inside the stall's transaction, when no notice row is written: the
    first stall is a dot on the web all the same, never a push."""
    from switchboard import attention_store

    attention_store.record_tx(core, first_stall_event(core, task_id, stall_id))


# end Pair Task 4


def stall_facts(
    *,
    stall_id: str,
    seq: int,
    lineage: str,
    cause: str,
    underlying: str | None,
    detail: str,
    evidence: dict[str, Any],
    earlier: list[dict[str, Any]],
) -> dict[str, Any]:
    """The question body's `stall` object (spec §6.2)."""
    return {
        "id": stall_id,
        "seq": seq,
        "lineage": lineage,
        "cause": cause,
        "underlying": underlying,
        "detail": _one_line(detail),
        "evidence": evidence,
        "previous": earlier,
    }
