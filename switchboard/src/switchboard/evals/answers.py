"""The eval driver as the operator: the fixed answer policy (P3 Task 4;
008 draft §3.4).

| Question                     | Answer                                           |
|------------------------------|--------------------------------------------------|
| Plan gate                    | Approve (`by: eval`)                             |
| Agent-config gate            | Per the task's `answers`, default refuse, which  |
|                              | gives outcome `gated`                            |
| Routine or decision question | Fixed text: FIXED_TEXT. Counted                  |
| Cap question                 | Stop, giving outcome `cap`                       |
| Failure question             | Stop, recording the failure kind                 |

How each row is carried out:
- the plan gate: `approve` (the latest plan);
- the agent-config gate: `allow` when the task says `agent_config_gate:
  approve` (or `allow`); otherwise `cancel`, and the stop is `gated`;
- a routine question gets `{"text": FIXED_TEXT}`, a decision question
  FIXED_TEXT for each of its questions; both count as operator questions;
- the budget cap question (`error_kind: budget`) is cancelled, stop `cap`;
  the cycle-cap question (`error_kind: cycle_cap`) is cancelled, stop
  `cycle_cap` (its candidate is still scored);
- any other workflow failure question is answered `manual` (the delivery
  stops with its worktree kept), stop `manual`, and its `error_kind` is
  recorded; `infra_error` (the validation sandbox could not run) is stop
  `infra` instead, since it says nothing about the agent;
- a run's own failure question is answered `stop` (the step then fails and
  raises the workflow failure question above); a run cap question is stop
  `cap`;
- a run permission question (not in the draft's table: the agent wants a
  tool the policy did not allow) is denied and counted apart, as
  `permission_questions` (not an operator question).

Ruling R8: nothing of `accept.*` reaches the agent. `brief_for` builds the
admission brief from `task.brief` alone.

Ways the policy could lie, written down before the code:
1. a question left waiting forever (the delivery hangs): every pending
   question of the workflow and its runs is answered, and a kind the
   policy has no row for raises instead of being skipped;
2. the agent-config gate allowed by default;
3. a decision answered with anything but the fixed text, or not counted;
4. a stop that leaves no reason (`not_delivered` needs one): every stop
   names its outcome, and an unstopped cancelled or manual workflow reads
   as `cancelled` / `manual`;
5. the answers given as someone the engine refuses (the orchestrator):
   they are given `by: eval`, `via: eval`.
"""

import json
from collections import Counter
from dataclasses import dataclass
from typing import Any

from switchboard.core import caps
from switchboard.core.models import ROUTINE_KIND, Question
from switchboard.evals.taskset import Task
from switchboard.workflow import records

FIXED_TEXT = (
    "No operator is available during this eval; decide and state your assumption."
)
BY = "eval"
VIA = "eval"
NOT_DELIVERED = ("cap", "cycle_cap", "manual", "cancelled", "gated")
STOPS = (*NOT_DELIVERED, "infra")
ALLOW_WORDS = ("approve", "allow")
REFUSE_WORDS = ("refuse", "deny")
KNOWN_ANSWER_KEYS = ("agent_config_gate",)
TITLE_MAX = 80


def brief_for(task: Task) -> tuple[str, str]:
    """The delivery's title and brief: `task.brief` only (R8)."""
    brief = task.spec.brief.strip()
    first = task.id
    for line in brief.splitlines():
        line = line.strip()
        # the fence header and footer are not the title
        if line and not (line.startswith("<<<") and line.endswith(">>>")):
            first = line
            break
    title = first if len(first) <= TITLE_MAX else first[: TITLE_MAX - 1] + "…"
    return title, brief


@dataclass(frozen=True)
class Reply:
    """What the policy does with one question."""

    kind: str  # plan_gate | agent_config_gate | decision | routine | cap |
    # cycle_cap | failure | run_failure | permission
    answer: dict[str, Any]
    counted: bool = False  # an operator question (draft §3.3)
    stop: str | None = None  # the outcome reason, when the answer stops it
    failure_kind: str | None = None


class AnswerPolicy:
    """Draft §3.4. `answers` is the task's `answers` mapping (or None)."""

    def __init__(self, answers: dict[str, Any] | None) -> None:
        answers = dict(answers or {})
        unknown = sorted(set(answers) - set(KNOWN_ANSWER_KEYS))
        if unknown:
            raise ValueError(f"unknown eval answers {unknown}")
        gate = str(answers.get("agent_config_gate", "refuse")).lower()
        if gate not in (*ALLOW_WORDS, *REFUSE_WORDS):
            raise ValueError(
                f"answers.agent_config_gate must be approve or refuse, not {gate!r}"
            )
        self.allow_agent_config = gate in ALLOW_WORDS

    def decide(self, q: Question) -> Reply:
        if q.run_id is None:
            return self._workflow(q)
        return self._run(q)

    def _workflow(self, q: Question) -> Reply:
        if q.kind == "approval":
            gate = q.body.get("gate")
            if gate == "plan":
                return Reply("plan_gate", {"action": "approve"})
            if gate in ("agent_config", "stack_config"):
                if self.allow_agent_config:
                    return Reply("agent_config_gate", {"action": "allow"})
                return Reply("agent_config_gate", {"action": "cancel"}, stop="gated")
            raise ValueError(f"no eval answer for the {gate!r} gate ({q.id})")
        if q.kind == "failure":
            kind = str(q.body.get("error_kind") or "unknown")
            if kind == caps.CAUSE:
                return Reply("cap", {"action": "cancel"}, stop="cap", failure_kind=kind)
            if kind == "cycle_cap":
                return Reply(
                    "cycle_cap",
                    {"action": "cancel"},
                    stop="cycle_cap",
                    failure_kind=kind,
                )
            offered = q.body.get("actions") or []
            action = "manual" if "manual" in offered else "cancel"
            stop = "infra" if kind == "infra_error" else (
                "manual" if action == "manual" else "cancelled"
            )  # fmt: skip
            return Reply("failure", {"action": action}, stop=stop, failure_kind=kind)
        raise ValueError(f"no eval answer for a workflow {q.kind} question ({q.id})")

    def _run(self, q: Question) -> Reply:
        if q.kind == "decision":
            asked = q.body.get("questions")
            asked = asked if isinstance(asked, list) else []
            texts = [
                str(item.get("question") or f"question {i + 1}")
                if isinstance(item, dict)
                else f"question {i + 1}"
                for i, item in enumerate(asked)
            ] or ["question 1"]
            return Reply(
                "decision", {"answers": dict.fromkeys(texts, FIXED_TEXT)}, counted=True
            )
        if q.kind == ROUTINE_KIND:
            return Reply("routine", {"text": FIXED_TEXT}, counted=True)
        if q.kind in ("permission", "approval"):
            return Reply("permission", {"allow": False})
        if q.kind == "failure":
            kind = str(q.body.get("error_kind") or "unknown")
            offered = q.body.get("actions") or []
            if "stop" not in offered:
                raise ValueError(f"run failure question {q.id} offers no stop")
            stop = "cap" if caps.is_cap_question(q) else None
            return Reply(
                "run_failure", {"action": "stop"}, stop=stop, failure_kind=kind
            )
        raise ValueError(f"no eval answer for a run {q.kind} question ({q.id})")


class EvalOperator:
    """Answers one eval delivery's questions by the policy and keeps what
    the result row needs: the counts per kind, the operator-question count,
    the stop reason and the failure kind."""

    def __init__(self, manager: Any, policy: AnswerPolicy) -> None:
        self.manager = manager
        self.policy = policy
        self.counts: Counter[str] = Counter()
        self.operator_questions = 0
        self.permission_questions = 0  # denied tool requests, apart
        self.stop: str | None = None
        self.failure_kind: str | None = None
        self.log: list[dict[str, Any]] = []

    def pending_run_questions(self, wf_id: str) -> list[Question]:
        rows = self.manager.core.conn.execute(
            "SELECT q.* FROM questions q JOIN runs r ON r.id = q.run_id"
            " JOIN workflow_steps s ON s.id = r.step_id"
            " WHERE s.workflow_id = ? AND q.status = 'pending'"
            " ORDER BY q.created_at, q.rowid",
            (wf_id,),
        ).fetchall()
        return [Question.from_row(r) for r in rows]

    async def tend(self, wf_id: str) -> list[dict[str, Any]]:
        """Answer every pending question of the workflow and its runs (run
        questions first: a waiting run blocks its step). What was done."""
        done: list[dict[str, Any]] = []
        pending = self.pending_run_questions(wf_id)
        wq = records.pending_question(self.manager.core, wf_id)
        if wq is not None:
            pending.append(wq)
        for q in pending:
            reply = self.policy.decide(q)
            await self.manager.answer(q.id, reply.answer, by=BY, via=VIA)
            self.counts[reply.kind] += 1
            if reply.counted:
                self.operator_questions += 1
            if reply.kind == "permission":
                self.permission_questions += 1
            if reply.stop is not None and self.stop is None:
                self.stop = reply.stop
            if reply.failure_kind is not None and self.failure_kind is None:
                self.failure_kind = reply.failure_kind
            entry = {
                "question_id": q.id,
                "kind": reply.kind,
                "action": reply.answer.get("action")
                or ("deny" if reply.answer.get("allow") is False else "fixed_text"),
                "counted": reply.counted,
                "stop": reply.stop,
                "failure_kind": reply.failure_kind,
            }
            self.log.append(entry)
            done.append(entry)
        return done

    def not_delivered(self, workflow_status: str) -> str | None:
        """The delivery's `not_delivered` reason (or `infra`), None when it
        was delivered. Raises for a workflow that has not finished."""
        if workflow_status == "delivered":
            return None
        if workflow_status not in records.TERMINAL:
            raise ValueError(f"the delivery has not finished ({workflow_status})")
        if self.stop is not None:
            return self.stop
        return "manual" if workflow_status == "manual" else "cancelled"

    def to_json(self) -> dict[str, Any]:
        return json.loads(
            json.dumps(
                {
                    "counts": dict(sorted(self.counts.items())),
                    "operator_questions": self.operator_questions,
                    "permission_questions": self.permission_questions,
                    "stop": self.stop,
                    "failure_kind": self.failure_kind,
                    "answers": self.log,
                }
            )
        )
