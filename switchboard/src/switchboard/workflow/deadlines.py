"""Question deadlines and auto-answers, low-risk only (075c; spec
2026-11-11-075c-question-deadlines-design).

A composed task's `ask_operator` question may carry `deadline_minutes`,
`default_answer` (one of its options) and `risk` (`low` or `normal`, normal
by default). Core stores them in the question's body with `deadline_at`.

`sweep` runs on the app tick:

- at half the deadline, one reminder through the notice path (it goes
  whether or not auto-answer is on);
- at the deadline, with `questions.auto_answer_low_risk` on and `refusal`
  None, Core answers with the default through `RunManager.answer`, the
  operator's own path (compare-and-set: the first answer wins), records
  `question.auto_answered` (who, what, why) and posts one quiet notice.
  Otherwise it records `question.deadline_passed` with the reason, once.

`on_startup` gives a question whose deadline passed while the daemon was
down a reminder and a fresh GRACE_MINUTES instead of an answer; `sweep`
does the same for a question that reaches its deadline never reminded (a
laptop asleep through both points keeps running the same process).

The operator's later answer to a question Core auto-answered is a
correction (`correct`): Core's answer stays the record; the correction is
an event, a notebook line and the task's wake, which carries it to the
agent that asked (the orchestrator relays it).

Safety is the point. Core never trusts the agent's `risk` label alone:
`refusal` encodes the exclusion list as question kinds, sources and topics,
and `RunManager.answer` checks it again for any answer `via` VIA.
"""

import json
import logging
import re
from collections.abc import Awaitable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol

from switchboard.core.models import Question
from switchboard.core.service import AlreadyAnswered, Core
from switchboard.core.store import iso

if TYPE_CHECKING:
    from switchboard.config import Settings
    from switchboard.core.runs import RunManager

log = logging.getLogger(__name__)

RISKS = ("low", "normal")
DEFAULT_RISK = "normal"
MIN_MINUTES, MAX_MINUTES = 1, 24 * 60
GRACE_MINUTES = 15
BY, VIA = "core", "deadline"  # answered_by, answered_via of Core's answer
AUTO_EVENT = "question.auto_answered"
CORRECTED_EVENT = "question.corrected"
# attention kinds (attention.py): the reminder interrupts; the notice is quiet
REMINDER_EVENT = "question.deadline_reminder"
NOTICE_EVENT = "question.auto_answered"
OFF = "auto-answer is off (questions.auto_answer_low_risk)"
NEVER = "never auto-answered"
LINE_MAX = 200

# --- the exclusion list -----------------------------------------------------------

# Kinds that are never auto-answered: the permission Allow, the agent's
# decisions, failures (a budget or turn cap is money), routine questions.
EXCLUDED_KINDS = frozenset({"permission", "decision", "failure", "routine"})
# The only source that may carry a deadline: a composed task's ask_operator
# (a workflow `approval` whose body.compose is "ask"). Every gate (body.gate:
# plan, agent_config, stack_config, hook_config) and every other compose
# question (plan approval, turn cap, idle, budget, wakes) is excluded.
SOURCE_KIND, SOURCE_COMPOSE = "approval", "ask"
# What the question, its options, default, why and recommendation must never
# be about, whatever the risk label says. Words, matched case-insensitively
# on word boundaries; a false match only means the operator answers.
TOPICS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (name, re.compile(pattern, re.IGNORECASE))
    for name, pattern in (
        (
            "push, merge or publish",
            r"\b(push\w*|merg\w*|publish\w*|releas\w*|deploy\w*|ship\w*|pr|prs"
            r"|pull request\w*|tag\w*|upload\w*)\b",
        ),
        (
            "money",
            r"[$€£]|\b(money|cost\w*|budget\w*|spend\w*|spent|pay\w*|paid|pric\w*"
            r"|bill\w*|invoice\w*|charg\w*|fund\w*|dollars?|euros?|subscri\w*"
            r"|purchas\w*|buy\w*|quota\w*|cap|caps)\b",
        ),
        (
            "data",
            r"\b(data|dataset\w*|database\w*|db|dbs|migrat\w*|schema\w*|backup\w*"
            r"|restor\w*|production|prod|records?|rows?|tables?|users?)\b",
        ),
        (
            "deletes",
            r"\b(delet\w*|remov\w*|drop\w*|destroy\w*|wip\w*|purg\w*|truncat\w*"
            r"|eras\w*|rm|reset\w*|force\w*|overwrit\w*|discard\w*|revert\w*"
            r"|clean\w*)\b",
        ),
        (
            "credentials",
            r"\b(credential\w*|secret\w*|token\w*|password\w*|passwd|passphrase\w*"
            r"|api[ _-]?keys?|keys?|auth\w*|login\w*|ssh|certificat\w*|oauth"
            r"|\.env|env)\b",
        ),
        (
            "permissions",
            r"\b(permission\w*|allow\w*|grant\w*|access\w*|sudo|root|admin\w*"
            r"|approv\w*|yolo)\b",
        ),
        ("plan approval", r"\b(plan|plans|waiv\w*)\b"),
        (
            "CI or config",
            r"\b(ci|config\w*|workflows?|settings?|hooks?|\.github|pipeline\w*"
            r"|actions?)\b",
        ),
    )
)


def _text_fields(body: dict[str, Any]) -> list[str]:
    out = [body.get(k) for k in ("question", "default_answer", "why", "recommendation")]
    options = body.get("options")
    if isinstance(options, list):
        out.extend(options)
    return [str(v) for v in out if isinstance(v, str)]


def topic(body: dict[str, Any]) -> str | None:
    """The first excluded topic the question's words touch, or None."""
    words = "\n".join(_text_fields(body))
    for name, pattern in TOPICS:
        if pattern.search(words):
            return name
    return None


def refusal(q: Question) -> str | None:
    """Why Core must never answer `q` in the operator's name, or None when it
    may (at its deadline, with auto-answer on). Kinds and sources first, then
    the label and the default, then the topics: the label alone never
    decides."""
    body = q.body if isinstance(q.body, dict) else {}
    if q.kind in EXCLUDED_KINDS:
        return f"a {q.kind} question is {NEVER}"
    if q.run_id is not None or q.workflow_id is None:
        return f"a run's {q.kind} question is {NEVER}"
    if q.kind != SOURCE_KIND:
        return f"a workflow {q.kind} question is {NEVER}"
    gate = body.get("gate")
    if gate:
        return f"the {gate} gate is {NEVER}"
    compose = body.get("compose")
    if compose != SOURCE_COMPOSE:
        return f"a {compose or 'workflow'} question is {NEVER}"
    if body.get("actions") != ["answer"]:
        return f"a question with actions {body.get('actions')} is {NEVER}"
    if body.get("risk") != "low":
        return f"risk {body.get('risk') or 'unset'} is {NEVER}"
    default = body.get("default_answer")
    options = body.get("options")
    if not isinstance(default, str) or not isinstance(options, list):
        return f"a question without a default is {NEVER}"
    if default not in options:
        return f"a default that is not one of the options is {NEVER}"
    hit = topic(body)
    if hit is not None:
        return f"a question about {hit} is {NEVER}"
    return None


def eligible(q: Question, settings: Any) -> bool:
    """Core would answer `q` at its deadline: auto-answer is on and the
    exclusion list allows it (the card's `auto_answer_eligible`)."""
    on = settings is not None and settings.questions.auto_answer_low_risk
    return bool(on) and refusal(q) is None


def require_eligible(q: Question, settings: Any = None) -> None:
    """ValueError unless Core may auto-answer `q` (RunManager.answer's check
    for an answer via VIA): auto-answer on (when `settings` is given) and
    the exclusion list."""
    if settings is not None and not settings.questions.auto_answer_low_risk:
        raise ValueError(f"{q.id}: {OFF}")
    why = refusal(q)
    if why is not None:
        raise ValueError(f"{q.id}: {why}")


# --- the fields -----------------------------------------------------------------


def fields(
    core: Core,
    options: list[str],
    *,
    deadline_minutes: Any = None,
    default_answer: Any = None,
    risk: Any = None,
    clean: Any = None,
) -> dict[str, Any]:
    """The body keys `ask_operator`'s optional fields add, or ValueError
    (nothing is written then). `clean` normalises the default as the options
    were (compose.questions._one_line)."""
    risk = DEFAULT_RISK if risk is None else risk
    if risk not in RISKS:
        raise ValueError("risk is low or normal")
    out: dict[str, Any] = {"risk": risk}
    if default_answer is not None and deadline_minutes is None:
        raise ValueError("default_answer needs deadline_minutes")
    if deadline_minutes is None:
        return out
    if (
        isinstance(deadline_minutes, bool)
        or not isinstance(deadline_minutes, int)
        or not MIN_MINUTES <= deadline_minutes <= MAX_MINUTES
    ):
        raise ValueError(
            f"deadline_minutes is a whole number from {MIN_MINUTES} to {MAX_MINUTES}"
        )
    out["deadline_minutes"] = deadline_minutes
    out["deadline_at"] = iso(core.clock() + timedelta(minutes=deadline_minutes))
    if default_answer is not None:
        if not isinstance(default_answer, str):
            raise ValueError("default_answer must be one of the options")
        default = clean(default_answer) if clean is not None else default_answer
        if default not in options:
            raise ValueError("default_answer must be one of the options")
        out["default_answer"] = default
    return out


# --- the sweep ------------------------------------------------------------------------


class Notify(Protocol):
    def __call__(
        self,
        text: str,
        *,
        event: str,
        task_id: str | None = None,
        question_id: str | None = None,
    ) -> Awaitable[None]: ...


def _at(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def _short(value: Any) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= LINE_MAX else text[: LINE_MAX - 1] + "…"


def _minutes(delta: timedelta) -> int:
    return max(1, round(delta.total_seconds() / 60))


def _task_id(core: Core, q: Question) -> str | None:
    body_task = q.body.get("task_id")
    if isinstance(body_task, str) and body_task:
        return body_task
    if q.workflow_id is None:
        return None
    row = core.conn.execute(
        "SELECT task_id FROM workflows WHERE id = ?", (q.workflow_id,)
    ).fetchone()
    return row["task_id"] if row is not None else None


def _will_answer(q: Question, settings: "Settings") -> bool:
    return settings.questions.auto_answer_low_risk and refusal(q) is None


def _raw_body(core: Core, q: Question) -> str | None:
    table = "questions" if q.run_id is not None else "workflow_questions"
    row = core.conn.execute(
        f"SELECT body_json FROM {table} WHERE id = ?", (q.id,)
    ).fetchone()
    return row[0] if row is not None else None


def _update_body(
    core: Core, q: Question, changes: dict[str, Any], event: str, **data: Any
) -> bool:
    """Compare-and-set the question's body (still pending, the body read):
    True when this call wrote it (and its event)."""
    table = "questions" if q.run_id is not None else "workflow_questions"
    raw = _raw_body(core, q)
    if raw is None:
        return False
    body = {**json.loads(raw), **changes}
    with core.tx():
        cur = core.conn.execute(
            f"UPDATE {table} SET body_json = ? WHERE id = ? AND status = 'pending'"
            " AND body_json = ?",
            (json.dumps(body, sort_keys=True), q.id, raw),
        )
        if cur.rowcount == 1:
            core._event("question", q.id, event, **data)
    return cur.rowcount == 1


def reminder_text(q: Question, settings: "Settings", left: timedelta) -> str:
    what = _short(q.body.get("question") or q.body.get("summary_plain") or q.id)
    mins = _minutes(left)
    if _will_answer(q, settings):
        return (
            f"Reminder: '{what}' auto-answers with "
            f"'{_short(q.body.get('default_answer'))}' in {mins} min unless you"
            " answer it."
        )
    return f"Reminder: '{what}' is waiting for you (deadline in {mins} min)."


def notice_text(q: Question) -> str:
    return (
        f"Auto-answered '{_short(q.body.get('question'))}' with "
        f"'{_short(q.body.get('default_answer'))}' (deadline passed). Reply to"
        " change it."
    )


async def _remind(
    core: Core, q: Question, settings: "Settings", notify: Notify, left: timedelta
) -> None:
    await notify(
        reminder_text(q, settings, left),
        event=REMINDER_EVENT,
        task_id=_task_id(core, q),
        question_id=q.id,
    )


async def _auto_answer(
    manager: "RunManager", q: Question, settings: "Settings", notify: Notify
) -> bool:
    core = manager.core
    default = str(q.body["default_answer"])
    try:
        await manager.answer(
            q.id, {"action": "answer", "choice": default}, by=BY, via=VIA
        )
    except AlreadyAnswered:
        return False  # the operator answered first: theirs stands
    except ValueError:
        log.exception("Core could not auto-answer %s", q.id)
        return False
    now = core.get_question(q.id)
    if now.answered_by != BY or now.answered_via != VIA:
        return False
    with core.tx():
        core._event(
            "question", q.id, AUTO_EVENT,
            by=BY, answer=default, question=str(q.body.get("question", "")),
            why=(
                f"deadline passed ({q.body.get('deadline_minutes')} min), risk"
                " low, outside the exclusion list"
            ),
            task_id=_task_id(core, q),
        )  # fmt: skip
    try:
        await notify(
            notice_text(q), event=NOTICE_EVENT, task_id=_task_id(core, q),
            question_id=q.id,
        )  # fmt: skip
    except Exception:
        log.exception("the auto-answer notice of %s was not sent", q.id)
    return True


def _with_deadline(core: Core) -> list[Question]:
    return [
        q
        for q in core.all_pending_questions()
        if isinstance(q.body, dict) and q.body.get("deadline_at")
    ]


async def sweep(
    manager: "RunManager", settings: "Settings", *, notify: Notify
) -> list[str]:
    """One pass over the pending questions with a deadline (the app tick).
    The ids Core auto-answered."""
    core = manager.core
    now = core.clock()
    answered: list[str] = []
    for q in _with_deadline(core):
        deadline = _at(q.body.get("deadline_at"))
        if deadline is None:
            continue
        try:
            if now >= deadline:
                if q.body.get("deadline_done"):
                    continue
                # 075c fix: never reminded (the laptop slept through half the
                # deadline and the deadline, or a startup grace failed): the
                # reminder and a fresh grace first, an answer only later
                if not q.body.get("deadline_reminded"):
                    await _grace(core, q, settings, notify, now)
                    continue
                if _will_answer(q, settings):
                    if await _auto_answer(manager, q, settings, notify):
                        answered.append(q.id)
                    continue
                reason = (
                    refusal(q) or OFF
                    if settings.questions.auto_answer_low_risk
                    else OFF
                )
                _update_body(
                    core, q, {"deadline_done": True}, "question.deadline_passed",
                    reason=reason,
                )  # fmt: skip
                continue
            if q.body.get("deadline_reminded"):
                continue
            minutes = q.body.get("deadline_minutes")
            half = deadline - timedelta(minutes=float(minutes or 0) / 2)
            if now >= half and _update_body(
                core, q, {"deadline_reminded": True}, "question.deadline_reminded"
            ):
                await _remind(core, q, settings, notify, deadline - now)
        except Exception:
            log.exception("the deadline of question %s failed; will retry", q.id)
    return answered


async def on_startup(
    manager: "RunManager", settings: "Settings", *, notify: Notify
) -> list[str]:
    """A question whose deadline passed while the daemon was down is never
    answered at startup: a reminder and a fresh GRACE_MINUTES first. The
    ids given grace."""
    core = manager.core
    now = core.clock()
    graced: list[str] = []
    for q in _with_deadline(core):
        deadline = _at(q.body.get("deadline_at"))
        if deadline is None or now < deadline or q.body.get("deadline_done"):
            continue
        try:
            if await _grace(core, q, settings, notify, now):
                graced.append(q.id)
        except Exception:
            log.exception("the startup grace of question %s failed", q.id)
    return graced


async def _grace(
    core: Core, q: Question, settings: "Settings", notify: Notify, now: datetime
) -> bool:
    """A reminder and a fresh GRACE_MINUTES deadline (compare-and-set on the
    body): True when this call gave it."""
    fresh = now + timedelta(minutes=GRACE_MINUTES)
    if not _update_body(
        core, q,
        {"deadline_at": iso(fresh), "deadline_reminded": True,
         "deadline_grace": True},
        "question.deadline_grace",
        minutes=GRACE_MINUTES, was=q.body.get("deadline_at"),
    ):  # fmt: skip
        return False
    await _remind(core, q, settings, notify, fresh - now)
    return True


# --- the operator's correction ----------------------------------------------------


def auto_answered(q: Question) -> bool:
    """`q` was answered by Core at its deadline (a later answer corrects it)."""
    return q.status == "answered" and q.answered_by == BY and q.answered_via == VIA


def _said(answer: dict[str, Any] | None) -> str:
    answer = answer or {}
    return str(answer.get("choice") or answer.get("text") or "")


async def correct(
    manager: "RunManager",
    q: Question,
    answer: dict[str, Any],
    *,
    by: str,
    via: str,
) -> Question:
    """The operator's answer to a question Core auto-answered: validated as
    an answer to it, then recorded (`question.corrected`, a notebook line)
    and sent to the task as a correction wake. Core's answer stays the
    question's record."""
    from dataclasses import replace

    from switchboard.compose import notebook
    from switchboard.compose import questions as compose_questions

    core = manager.core
    if by == "orchestrator":
        raise AlreadyAnswered(q)  # only the operator corrects
    if not isinstance(answer, dict) or not isinstance(answer.get("action"), str):
        raise ValueError('answer needs an "action"')
    normalised = compose_questions.validate(replace(q, status="pending"), answer)
    said, was = _said(normalised), _said(q.answer)
    task_id = _task_id(core, q)
    with core.tx():
        core._event(
            "question", q.id, CORRECTED_EVENT,
            by=by, via=via, answer=said, was=was, task_id=task_id,
        )  # fmt: skip
        if task_id is not None:
            notebook.core_line_tx(
                core, task_id,
                f"Operator corrected Core's auto-answer to {q.id}: {said}"
                f" (Core had answered: {was})",
            )  # fmt: skip
    waker = getattr(manager, "compose_waker", None)
    if waker is not None and task_id is not None:
        try:
            waker.wake(
                (task_id,), "compose.answered",
                f"task {task_id}: the operator corrected Core's auto-answer to"
                f" question {q.id}: now {said!r} (Core had answered {was!r})."
                " Pass the correction to the agent that asked.",
            )  # fmt: skip
        except Exception:
            log.exception("the correction of %s did not wake its task", q.id)
    return core.get_question(q.id)
