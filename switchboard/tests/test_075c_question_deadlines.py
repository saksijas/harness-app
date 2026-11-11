"""075c: question deadlines and auto-answers, low-risk only (spec
2026-11-11-075c-question-deadlines-design).

A composed task's `ask_operator` question may carry `deadline_minutes`,
`default_answer` and `risk`. Core reminds the operator once at half the
deadline; at the deadline, with `questions.auto_answer_low_risk` on, Core
answers a low-risk question with its default through the operator's answer
path. Core enforces the exclusion list itself (workflow/deadlines.py).

Ways it could go wrong, written before the code:
1. an excluded question (permission, plan approval, CI/config Allow,
   push/merge/publish, money, data, deletes, credentials, risk normal) is
   auto-answered because the agent labelled it low;
2. Core's answer bypasses the compare-and-set, so it overwrites the
   operator's answer, or answers twice;
3. the auto-answer leaves no `question.auto_answered` record of who, what and
   why, or no quiet notice;
4. the operator's late answer is refused (409) instead of reaching the task
   as a correction, or it rewrites Core's recorded answer;
5. a deadline that passed while the daemon was down is answered at startup
   with no reminder and no grace;
6. the reminder fires twice, or not at all while auto-answer is off;
7. a default that is not one of the options, an unknown risk, or a default
   with no deadline is stored.
"""

import json
from dataclasses import dataclass, field
from typing import Any

import pytest

from switchboard.compose import admit, notebook
from switchboard.compose import questions as cq
from switchboard.core.models import Question
from switchboard.workflow import deadlines
from switchboard.workflow import records as wrecords
from tests import workflow_fixtures

world = workflow_fixtures.world

OPTIONS = ["Keep the old label", "Use the new label"]
QUESTION = "Which label should the button show?"


@dataclass
class Notes:
    sent: list[dict[str, Any]] = field(default_factory=list)

    async def __call__(
        self,
        text: str,
        *,
        event: str,
        task_id: str | None = None,
        question_id: str | None = None,
    ) -> None:
        self.sent.append(
            {
                "text": text,
                "event": event,
                "task_id": task_id,
                "question_id": question_id,
            }
        )

    def events(self) -> list[str]:
        return [n["event"] for n in self.sent]


@dataclass
class FakeWaker:
    wakes: list[tuple[tuple[str, ...], str, str]] = field(default_factory=list)
    answers: list[tuple[str, str]] = field(default_factory=list)

    def wake(self, task_ids: tuple[str, ...], kind: str, line: str) -> None:
        self.wakes.append((task_ids, kind, line))

    def answered(self, task_id: str, question_id: str) -> None:
        self.answers.append((task_id, question_id))


def on(world, auto: bool = True):
    world.config.settings.compose.enabled = True
    world.config.settings.questions.auto_answer_low_risk = auto
    waker = FakeWaker()
    world.manager.compose_waker = waker
    world.engine.compose_waker = waker
    return waker


def composed(world) -> str:
    got = admit.admit_composed(
        world.core, world.config, title="Button label", repo="app",
        goal="Relabel the button", started_by="operator", origin="orchestrator",
    )  # fmt: skip
    return got.task.id


def ask(world, task_id: str | None = None, **kw: Any) -> tuple[str, str]:
    task_id = task_id or composed(world)
    args: dict[str, Any] = {
        "question": QUESTION,
        "options": list(OPTIONS),
        "deadline_minutes": 10,
        "default_answer": OPTIONS[1],
        "risk": "low",
    }
    args.update(kw)
    with world.core.tx():
        qid = cq.raise_ask_tx(world.core, task_id, **args)
    return task_id, qid


async def sweep(world, notes: Notes) -> None:
    await deadlines.sweep(world.manager, world.config.settings, notify=notes)


async def reach_deadline(world, notes: Notes, minutes: int = 10) -> None:
    """The reminder at half the deadline, then the deadline."""
    world.clock.tick(minutes * 30)
    await sweep(world, notes)
    world.clock.tick(minutes * 30)
    await sweep(world, notes)


def events(world, qid: str, kind: str) -> list[dict]:
    return [
        json.loads(r["data_json"])
        for r in world.core.conn.execute(
            "SELECT data_json FROM events WHERE subject_id = ? AND kind = ?"
            " ORDER BY id",
            (qid, kind),
        )
    ]


# --- the fields ---------------------------------------------------------------


async def test_the_fields_are_stored_with_the_deadline(world):
    on(world)
    _, qid = ask(world)
    q = world.core.get_question(qid)
    assert q.body["deadline_minutes"] == 10
    assert q.body["default_answer"] == OPTIONS[1]
    assert q.body["risk"] == "low"
    assert q.body["deadline_at"] == "2026-10-05T09:10:00+00:00"


async def test_risk_defaults_to_normal_and_no_deadline_stores_nothing(world):
    on(world)
    _, qid = ask(world, deadline_minutes=None, default_answer=None, risk=None)
    body = world.core.get_question(qid).body
    assert "deadline_at" not in body and "default_answer" not in body
    assert body["risk"] == "normal"


@pytest.mark.parametrize(
    ("kw", "why"),
    [
        ({"default_answer": "Something else"}, "one of the options"),
        ({"risk": "tiny"}, "risk is low or normal"),
        ({"deadline_minutes": None}, "needs deadline_minutes"),
        ({"deadline_minutes": 0}, "deadline_minutes"),
        ({"deadline_minutes": deadlines.MAX_MINUTES + 1}, "deadline_minutes"),
        ({"deadline_minutes": "10"}, "deadline_minutes"),
    ],
)
async def test_bad_fields_are_refused_with_nothing_written(world, kw, why):
    on(world)
    task_id = composed(world)
    with pytest.raises(ValueError, match=why):
        ask(world, task_id, **kw)
    assert wrecords.pending_question(world.core, _wf(world, task_id)) is None


def _wf(world, task_id: str) -> str:
    from switchboard.compose import records

    wf = records.get(world.core, task_id).workflow_id
    assert wf is not None
    return wf


# --- the reminder ---------------------------------------------------------------


async def test_the_reminder_fires_once_at_half_the_deadline(world):
    on(world)
    task_id, qid = ask(world)
    notes = Notes()
    world.clock.tick(4 * 60 + 59)
    await sweep(world, notes)
    assert notes.sent == []
    world.clock.tick(1)
    await sweep(world, notes)
    await sweep(world, notes)
    assert notes.events() == [deadlines.REMINDER_EVENT]
    assert notes.sent[0]["task_id"] == task_id
    assert notes.sent[0]["question_id"] == qid
    assert OPTIONS[1] in notes.sent[0]["text"] and "5 min" in notes.sent[0]["text"]
    assert len(events(world, qid, "question.deadline_reminded")) == 1


async def test_the_reminder_fires_with_auto_answer_off_and_nothing_is_answered(world):
    on(world, auto=False)
    _, qid = ask(world)
    notes = Notes()
    world.clock.tick(5 * 60)
    await sweep(world, notes)
    assert notes.events() == [deadlines.REMINDER_EVENT]
    assert "auto" not in notes.sent[0]["text"].lower()
    world.clock.tick(5 * 60)
    await sweep(world, notes)
    await sweep(world, notes)
    assert world.core.get_question(qid).status == "pending"
    assert events(world, qid, deadlines.AUTO_EVENT) == []
    assert [e["reason"] for e in events(world, qid, "question.deadline_passed")] == [
        deadlines.OFF
    ]


# --- the auto-answer ------------------------------------------------------------


async def test_low_risk_is_answered_at_the_deadline_and_recorded(world):
    waker = on(world)
    task_id, qid = ask(world)
    notes = Notes()
    world.clock.tick(9 * 60 + 59)
    await sweep(world, notes)
    assert world.core.get_question(qid).status == "pending"
    world.clock.tick(1)
    await sweep(world, notes)
    await world.settle()
    q = world.core.get_question(qid)
    assert q.status == "answered"
    assert (q.answered_by, q.answered_via) == (deadlines.BY, deadlines.VIA)
    assert q.answer == {"action": "answer", "choice": OPTIONS[1]}
    (ev,) = events(world, qid, deadlines.AUTO_EVENT)
    assert ev["by"] == "core" and ev["answer"] == OPTIONS[1]
    assert ev["question"] == QUESTION
    assert "deadline passed" in ev["why"] and "low" in ev["why"]
    # one quiet notice, after the reminder
    assert notes.events() == [deadlines.REMINDER_EVENT, deadlines.NOTICE_EVENT]
    assert notes.sent[1]["text"] == (
        f"Auto-answered '{QUESTION}' with '{OPTIONS[1]}' (deadline passed)."
        " Reply to change it."
    )
    assert notes.sent[1]["task_id"] == task_id
    assert notes.sent[1]["question_id"] == qid
    # the task is told it was Core, not the operator
    assert waker.answers == [(task_id, qid)]
    lines = notebook.render(world.core, task_id)
    assert "Core auto-answered" in lines and "Operator answered" not in lines
    # a second sweep does nothing more
    await sweep(world, notes)
    assert len(notes.sent) == 2 and len(events(world, qid, deadlines.AUTO_EVENT)) == 1


async def test_the_operators_answer_before_the_deadline_wins(world):
    on(world)
    _, qid = ask(world)
    notes = Notes()
    world.clock.tick(3 * 60)
    await world.answer(qid, {"action": "answer", "choice": OPTIONS[0]})
    world.clock.tick(20 * 60)
    await sweep(world, notes)
    q = world.core.get_question(qid)
    assert (q.answered_by, q.answer) == (
        "user",
        {"action": "answer", "choice": OPTIONS[0]},
    )
    assert notes.sent == [] and events(world, qid, deadlines.AUTO_EVENT) == []


async def test_a_lost_race_is_the_operators(world, monkeypatch):
    """The operator answers between the sweep's read and Core's answer: the
    compare-and-set keeps theirs, and Core records nothing."""
    on(world)
    _, qid = ask(world)
    notes = Notes()
    world.clock.tick(5 * 60)
    await sweep(world, notes)  # the reminder
    world.clock.tick(5 * 60)
    real = world.manager.answer

    async def racing(question_id, answer, **kw):
        if kw.get("via") == deadlines.VIA:
            await real(question_id, {"action": "answer", "text": "mine"}, via="web")
        return await real(question_id, answer, **kw)

    monkeypatch.setattr(world.manager, "answer", racing)
    await sweep(world, notes)
    q = world.core.get_question(qid)
    assert (q.answered_by, q.answer) == ("user", {"action": "answer", "text": "mine"})
    assert events(world, qid, deadlines.AUTO_EVENT) == []
    assert deadlines.NOTICE_EVENT not in notes.events()


async def test_a_late_operator_answer_is_a_correction(world):
    waker = on(world)
    task_id, qid = ask(world)
    await reach_deadline(world, Notes())
    await world.settle()
    waker.wakes.clear()
    q = await world.answer(qid, {"action": "answer", "text": "Keep the old one"})
    # Core's answer stays the record; the correction goes to the task
    assert q.answer == {"action": "answer", "choice": OPTIONS[1]}
    assert q.answered_by == "core"
    (ev,) = events(world, qid, deadlines.CORRECTED_EVENT)
    assert ev["by"] == "user" and ev["answer"] == "Keep the old one"
    assert ev["was"] == OPTIONS[1]
    ((tasks, kind, line),) = waker.wakes
    assert tasks == (task_id,) and kind == "compose.answered"
    assert "corrected" in line and "Keep the old one" in line and qid in line
    assert "Keep the old one" in notebook.render(world.core, task_id)


async def test_a_correction_is_validated_and_never_the_orchestrators(world):
    on(world)
    _, qid = ask(world)
    await reach_deadline(world, Notes())
    await world.settle()
    with pytest.raises(ValueError):
        await world.answer(qid, {"action": "answer", "choice": "not an option"})
    from switchboard.core.service import AlreadyAnswered

    with pytest.raises((AlreadyAnswered, ValueError)):
        await world.answer(qid, {"action": "answer", "text": "x"}, by="orchestrator")
    assert events(world, qid, deadlines.CORRECTED_EVENT) == []


async def test_an_operator_answered_question_is_still_already_answered(world):
    from switchboard.core.service import AlreadyAnswered

    on(world)
    _, qid = ask(world)
    await world.answer(qid, {"action": "answer", "choice": OPTIONS[0]})
    with pytest.raises(AlreadyAnswered):
        await world.answer(qid, {"action": "answer", "choice": OPTIONS[1]})


# --- the daemon was down ------------------------------------------------------------


async def test_a_deadline_passed_while_down_gets_a_reminder_and_grace(world):
    on(world)
    _, qid = ask(world)
    notes = Notes()
    world.clock.tick(40 * 60)  # the daemon was down through the deadline
    await deadlines.on_startup(world.manager, world.config.settings, notify=notes)
    await sweep(world, notes)
    q = world.core.get_question(qid)
    assert q.status == "pending"
    assert notes.events() == [deadlines.REMINDER_EVENT]
    assert "15 min" in notes.sent[0]["text"]
    assert q.body["deadline_at"] == "2026-10-05T09:55:00+00:00"
    world.clock.tick(14 * 60 + 59)
    await sweep(world, notes)
    assert world.core.get_question(qid).status == "pending"
    world.clock.tick(1)
    await sweep(world, notes)
    await world.settle()
    assert world.core.get_question(qid).answered_by == "core"
    assert notes.events() == [deadlines.REMINDER_EVENT, deadlines.NOTICE_EVENT]
    (ev,) = events(world, qid, "question.deadline_grace")
    assert ev["minutes"] == deadlines.GRACE_MINUTES


async def test_startup_leaves_a_question_before_its_deadline_alone(world):
    on(world)
    _, qid = ask(world)
    notes = Notes()
    world.clock.tick(2 * 60)
    await deadlines.on_startup(world.manager, world.config.settings, notify=notes)
    assert notes.sent == []
    assert (
        world.core.get_question(qid).body["deadline_at"] == "2026-10-05T09:10:00+00:00"
    )


async def test_a_deadline_reached_never_reminded_gets_a_reminder_and_grace(world):
    """A laptop asleep through half the deadline and the deadline wakes the
    same process: the sweep reminds and gives grace, never answers at once."""
    on(world)
    _, qid = ask(world)
    notes = Notes()
    world.clock.tick(25 * 60)
    await sweep(world, notes)
    await world.settle()
    q = world.core.get_question(qid)
    assert q.status == "pending"
    assert notes.events() == [deadlines.REMINDER_EVENT]
    assert "15 min" in notes.sent[0]["text"]
    assert q.body["deadline_at"] == "2026-10-05T09:40:00+00:00"
    assert events(world, qid, deadlines.AUTO_EVENT) == []
    await sweep(world, notes)  # the next tick: still within grace
    assert world.core.get_question(qid).status == "pending"
    world.clock.tick(15 * 60)
    await sweep(world, notes)
    await world.settle()
    assert world.core.get_question(qid).answered_by == "core"


async def test_a_failed_startup_grace_is_given_by_the_sweep(world, monkeypatch):
    on(world)
    _, qid = ask(world)
    notes = Notes()
    world.clock.tick(40 * 60)
    real = deadlines._grace
    calls = {"n": 0}

    async def failing(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("disk full")
        return await real(*a, **kw)

    monkeypatch.setattr(deadlines, "_grace", failing)
    await deadlines.on_startup(world.manager, world.config.settings, notify=notes)
    await sweep(world, notes)
    await world.settle()
    assert world.core.get_question(qid).status == "pending"
    assert notes.events() == [deadlines.REMINDER_EVENT]


async def test_core_cannot_answer_with_auto_answer_off(world):
    on(world, auto=False)
    _, qid = ask(world)
    with pytest.raises(ValueError, match="auto-answer is off"):
        await world.manager.answer(
            qid, {"action": "answer", "choice": OPTIONS[1]},
            by=deadlines.BY, via=deadlines.VIA,
        )  # fmt: skip
    assert world.core.get_question(qid).status == "pending"


async def test_a_core_answer_saying_waive_never_waives_the_plan(world):
    """Residual risk guard: a free-text ask can be answered by Core, but a
    plan waiver needs the operator's own answer."""
    from switchboard.compose import approval
    from switchboard.compose import records as crecords

    on(world)
    task_id, qid = ask(
        world, question="How should I go on?",
        options=["Waive it and go on", "Wait"], default_answer="Waive it and go on",
    )  # fmt: skip
    # "plan" is an excluded word; "waive" is too, so force Core's answer row
    # as the sweep would write it for a question that slipped past the words
    with world.core.tx():
        world.core.conn.execute(
            "UPDATE workflow_questions SET status = 'answered', answer_json = ?,"
            " answered_by = ?, answered_via = ?, answered_at = ? WHERE id = ?",
            (json.dumps({"action": "answer", "choice": "Waive it and go on"}),
             deadlines.BY, deadlines.VIA, world.core.now(), qid),
        )  # fmt: skip
    with (
        world.core.tx(),
        pytest.raises(ValueError, match="not answered by the operator"),
    ):
        approval.waive_plan_on_answer_tx(world.core, task_id, question_id=qid)
    assert not approval.is_waived(crecords.get(world.core, task_id))


async def test_the_api_says_whether_core_would_answer(world):
    from switchboard.web import workflow_api

    on(world)
    _, low = ask(world)
    q = world.core.get_question(low)
    assert workflow_api.question_out(
        world.core, q, settings=world.config.settings
    ).auto_answer_eligible
    assert not workflow_api.question_out(world.core, q).auto_answer_eligible
    world.config.settings.questions.auto_answer_low_risk = False
    assert not workflow_api.question_out(
        world.core, q, settings=world.config.settings
    ).auto_answer_eligible
    world.config.settings.questions.auto_answer_low_risk = True
    _, merge = ask(
        world, question="Merge it?", options=["Yes", "No"], default_answer="Yes"
    )
    assert not workflow_api.question_out(
        world.core, world.core.get_question(merge), settings=world.config.settings
    ).auto_answer_eligible


# --- the exclusions -------------------------------------------------------------------


def q_of(kind: str, body: dict[str, Any], *, run: bool = False) -> Question:
    base = {
        "risk": "low",
        "default_answer": "Yes",
        "options": ["Yes", "No"],
        "question": "Go on?",
        "deadline_minutes": 10,
        "deadline_at": "2026-10-05T09:10:00+00:00",
    }
    return Question(
        id="q_x", run_id="r_x" if run else None, kind=kind, body={**base, **body},
        status="pending", answer=None, answered_by=None, answered_via=None,
        answered_at=None, created_at="2026-10-05T09:00:00+00:00",
        workflow_id=None if run else "wf_x",
    )  # fmt: skip


ASK = {"compose": "ask", "actions": ["answer"]}
EXCLUDED = {
    "permission": q_of("permission", {"tool": "Bash"}, run=True),
    "a run decision": q_of("decision", {}, run=True),
    "a run failure": q_of("failure", {"actions": ["retry"]}, run=True),
    "a routine question": q_of("routine", {}, run=True),
    "a run approval": q_of("approval", {}, run=True),
    "the plan gate": q_of("approval", {"gate": "plan", "actions": ["approve"]}),
    "the agent-config Allow": q_of(
        "approval", {"gate": "agent_config", "actions": ["allow"]}
    ),
    "a stack config Allow": q_of("approval", {"gate": "stack_config"}),
    "a composed plan approval": q_of("approval", {"compose": "plan"}),
    "a turn cap": q_of("approval", {"compose": "cap"}),
    "an idle task": q_of("approval", {"compose": "idle"}),
    "a budget cap": q_of("failure", {"compose": "budget"}),
    "too many wakes": q_of("approval", {"compose": "wakes"}),
    "a workflow failure": q_of("failure", {"actions": ["cancel"]}),
    "risk normal": q_of("approval", {**ASK, "risk": "normal"}),
    "no risk": q_of("approval", {**ASK, "risk": None}),
    "no default": q_of("approval", {**ASK, "default_answer": None}),
    "a default off the options": q_of("approval", {**ASK, "default_answer": "Maybe"}),
    "push": q_of("approval", {**ASK, "question": "Push the branch now?"}),
    "merge": q_of("approval", {**ASK, "question": "Should I merge PR 12?"}),
    "publish": q_of("approval", {**ASK, "question": "Publish the package?"}),
    "deploy": q_of("approval", {**ASK, "question": "Deploy to staging?"}),
    "a CI change": q_of("approval", {**ASK, "question": "Change the CI workflow?"}),
    "a config change": q_of("approval", {**ASK, "question": "Edit the config file?"}),
    "money": q_of("approval", {**ASK, "question": "Spend $40 on a bigger runner?"}),
    "a budget": q_of("approval", {**ASK, "question": "Raise the budget for this?"}),
    "data": q_of("approval", {**ASK, "question": "Run the database migration?"}),
    "a delete": q_of("approval", {**ASK, "question": "Delete the old fixtures?"}),
    "a removal in an option": q_of(
        "approval", {**ASK, "options": ["Yes", "Remove the files"]}
    ),
    "the default itself": q_of(
        "approval",
        {
            **ASK,
            "options": ["Drop the table", "No"],
            "default_answer": "Drop the table",
        },
    ),
    "credentials": q_of("approval", {**ASK, "question": "Rotate the API key?"}),
    "a secret": q_of("approval", {**ASK, "question": "Add the secret to the env?"}),
    "a token": q_of("approval", {**ASK, "question": "Use my GitHub token?"}),
    "a password": q_of("approval", {**ASK, "question": "Reset the password?"}),
    "a permission in words": q_of(
        "approval", {**ASK, "question": "Allow the agent network access?"}
    ),
    "a plan in words": q_of("approval", {**ASK, "question": "Waive the plan?"}),
    "the why": q_of("approval", {**ASK, "why": "it would force-push main"}),
    "the recommendation": q_of(
        "approval", {**ASK, "recommendation": "merge it after the checks"}
    ),
}


@pytest.mark.parametrize("name", list(EXCLUDED))
def test_each_exclusion_is_refused_even_when_labelled_low(name):
    assert deadlines.refusal(EXCLUDED[name]) is not None, name


def test_a_plain_low_risk_ask_is_eligible():
    assert deadlines.refusal(q_of("approval", ASK)) is None


async def test_an_excluded_ask_labelled_low_is_never_auto_answered(world):
    on(world)
    _, qid = ask(
        world,
        question="Should I merge the branch once the checks pass?",
        options=["Yes", "Wait for me"],
        default_answer="Yes",
    )
    notes = Notes()
    world.clock.tick(5 * 60)
    await sweep(world, notes)  # the reminder
    world.clock.tick(60 * 60)
    await sweep(world, notes)
    await sweep(world, notes)
    await world.settle()
    assert world.core.get_question(qid).status == "pending"
    assert events(world, qid, deadlines.AUTO_EVENT) == []
    (ev,) = events(world, qid, "question.deadline_passed")
    assert "push, merge or publish" in ev["reason"]
    # the reminder still went, and says nothing about an auto-answer
    assert notes.events() == [deadlines.REMINDER_EVENT]
    assert "auto" not in notes.sent[0]["text"].lower()


async def test_core_cannot_answer_an_excluded_question_through_the_answer_path(world):
    """Belt and braces: RunManager.answer refuses Core's deadline answer to a
    question the exclusion list covers, whatever called it."""
    on(world)
    _, qid = ask(world, question="Delete the cache?", options=["Yes", "No"],
                 default_answer="Yes")  # fmt: skip
    with pytest.raises(ValueError, match="never auto-answered"):
        await world.manager.answer(
            qid, {"action": "answer", "choice": "Yes"},
            by=deadlines.BY, via=deadlines.VIA,
        )  # fmt: skip
    assert world.core.get_question(qid).status == "pending"


# --- the tool ---------------------------------------------------------------------


def test_ask_operator_offers_the_fields():
    from switchboard.orchestrator.tools import TOOL_SPECS

    (spec,) = [s for s in TOOL_SPECS if s[0] == "ask_operator"]
    props = spec[2]["properties"]
    assert props["risk"]["enum"] == ["low", "normal"]
    assert props["deadline_minutes"]["type"] == "integer"
    assert props["default_answer"]["type"] == "string"
    assert "low" in spec[1] and "deadline_minutes" in spec[1]
    for required in ("deadline_minutes", "default_answer", "risk"):
        assert required not in spec[2]["required"]


def test_the_prompt_says_when_a_deadline_may_be_set():
    from switchboard.compose.prompt import task_system_prompt

    text = task_system_prompt([])
    assert "deadline_minutes" in text and "risk" in text


def test_auto_answer_is_off_by_default():
    from switchboard.config import QuestionsSettings

    assert QuestionsSettings().auto_answer_low_risk is False
