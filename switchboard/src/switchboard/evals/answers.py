"""The eval driver as the operator: the fixed answer policy (P3 Task 4;
008 draft §3.4; 031 Task 12).

031 Task 14: an eval task is a composed task (B replaced Deliver), tended by
`EvalOperator.tend_composed`:

| Question                       | Answer                                       |
|--------------------------------|----------------------------------------------|
| `compose.plan`                 | approve (counted as `plan_approval`)         |
| `compose.ask`                  | its first option, else FIXED_TEXT. Counted   |
| the CI question (`push_ci`)    | Allow by default; Deny when the task says    |
|                                | `ci_question: deny`, which stops it `gated`  |
| `compose.cap`                  | Extend once, then Stop (stop `cap`)          |
| `compose.idle`                 | Stop (stop `cancelled`)                      |
| `compose.budget`               | Stop (stop `cap`)                            |
| anything else (a run question) | raises: the attempt is `infra`               |

The eval operator never asks for a publish, so B always takes the plan
path. A set's `agent_config_gate` answer (Deliver's gate) is still accepted
and checked, and answers nothing now.

Ruling R8: nothing of `accept.*` reaches the agent. `brief_for` builds the
admission brief from `task.brief` alone.

Ways the policy could lie, written down before the code:
1. a question left waiting forever (the task hangs): every pending
   question of the task is answered, and a kind the policy has no row for
   raises instead of being skipped;
2. the CI question denied when the task did not say so, or allowed when it
   did;
3. an ask answered with anything but its first option or the fixed text, or
   not counted;
4. a stop that leaves no reason (`not_delivered` needs one): every stop
   names its outcome, and an unstopped cancelled workflow reads as
   `cancelled`;
5. the answers given as someone the engine refuses (the orchestrator):
   they are given `by: eval`, `via: eval`.
"""

import json
from collections import Counter
from dataclasses import dataclass
from typing import Any

from switchboard.core import caps
from switchboard.core.models import Question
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
KNOWN_ANSWER_KEYS = ("agent_config_gate", "ci_question")  # 031 Task 12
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

    kind: str  # plan_approval | ask | ci_question | cap | idle (031 Task 14)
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
        # 031 Task 12: B's CI question, allowed unless the task says deny
        ci = str(answers.get("ci_question", "allow")).lower()
        if ci not in (*ALLOW_WORDS, *REFUSE_WORDS):
            raise ValueError(f"answers.ci_question must be allow or deny, not {ci!r}")
        self.allow_ci_question = ci in ALLOW_WORDS
        self._cap_extended: set[str] = set()
        # end 031 Task 12

    # 031 Task 12
    def decide_composed(self, task_id: str, q: Question) -> Reply:
        """A composed task's workflow question (see the module docstring)."""
        compose = q.body.get("compose")
        if compose == "plan":
            return Reply("plan_approval", {"action": "approve"})  # 031 Task 14
        if compose == "ask":
            options = q.body.get("options") or []
            if options:
                return Reply("ask", {"action": "answer", "choice": options[0]},
                             counted=True)  # fmt: skip
            return Reply("ask", {"action": "answer", "text": FIXED_TEXT}, counted=True)
        if compose == "cap":
            if task_id not in self._cap_extended:
                self._cap_extended.add(task_id)
                return Reply("cap", {"action": "extend"})
            return Reply("cap", {"action": "stop"}, stop="cap")
        if compose == "idle":
            return Reply("idle", {"action": "stop"}, stop="cancelled")
        if compose == "budget":
            return Reply(
                "cap", {"action": "stop"}, stop="cap", failure_kind=caps.CAUSE
            )
        raise ValueError(f"no eval answer for a {compose!r} compose question ({q.id})")

    def decide_ci(self) -> Reply:
        if self.allow_ci_question:
            return Reply("ci_question", {"action": "allow"})
        return Reply("ci_question", {"action": "deny"}, stop="gated")

    # end 031 Task 12


class EvalOperator:
    """Answers one eval task's questions by the policy and keeps what the
    result row needs: the counts per kind, the operator-question count, the
    stop reason and the failure kind."""

    def __init__(
        self, manager: Any, policy: AnswerPolicy, *, runner: Any = None
    ) -> None:
        self.manager = manager
        self.policy = policy
        self.runner = runner  # 031 Task 12: the instance's gh, for a CI Allow
        self.counts: Counter[str] = Counter()
        self.operator_questions = 0
        self.permission_questions = 0  # denied tool requests, apart
        self.stop: str | None = None
        self.failure_kind: str | None = None
        self.log: list[dict[str, Any]] = []

    # 031 Task 12
    async def tend_composed(self, task_id: str) -> list[dict[str, Any]]:
        """Answer every pending question of the composed task: its CI
        questions, then its workflow question. A pending question on the
        task's or its agents' runs (agents never ask, F11) raises. What was
        done."""
        from switchboard.compose import records as compose_records
        from switchboard.orchestrator import push_ci

        core = self.manager.core
        asked = core.conn.execute(
            "SELECT q.id FROM questions q JOIN runs r ON r.id = q.run_id"
            " JOIN tasks t ON t.id = r.task_id WHERE (t.id = ? OR t.parent_id = ?)"
            " AND q.status = 'pending' ORDER BY q.created_at, q.rowid LIMIT 1",
            (task_id, task_id),
        ).fetchone()
        if asked is not None:
            raise ValueError(f"no eval answer for run question {asked['id']}")
        done: list[dict[str, Any]] = []
        for a in push_ci.pending(core):
            if a.task_id != task_id:
                continue
            reply = self.policy.decide_ci()
            got = await push_ci.answer(
                core, self.manager.config, a.id, reply.answer["action"],
                by=BY, via=VIA, runner=self.runner,
            )  # fmt: skip
            done.append(self._note(a.id, reply, refused=got.get("refused")))
        wf_id = compose_records.get(core, task_id).workflow_id
        q = records.pending_question(core, wf_id) if wf_id else None
        if q is not None:
            reply = self.policy.decide_composed(task_id, q)
            await self.manager.answer(q.id, reply.answer, by=BY, via=VIA)
            done.append(self._note(q.id, reply))
        return done

    def _note(
        self, question_id: str, reply: Reply, refused: str | None = None
    ) -> dict[str, Any]:
        """Count one answer of `tend_composed` and log it."""
        self.counts[reply.kind] += 1
        if reply.counted:
            self.operator_questions += 1
        if reply.stop is not None and self.stop is None:
            self.stop = reply.stop
        if reply.failure_kind is not None and self.failure_kind is None:
            self.failure_kind = reply.failure_kind
        entry = {
            "question_id": question_id,
            "kind": reply.kind,
            "action": reply.answer.get("action"),
            "counted": reply.counted,
            "stop": reply.stop,
            "failure_kind": reply.failure_kind,
        }
        if refused:
            entry["refused"] = refused[:300]
        self.log.append(entry)
        return entry

    # end 031 Task 12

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
