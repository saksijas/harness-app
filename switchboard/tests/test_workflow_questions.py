"""M4 Task 9: workflow questions (storage, answers, the inbox and Telegram).

Failure modes pinned here (plan Task 9, plan review I10/I12, the operator's
Telegram rule):
(1) two answers race (Telegram button and dashboard): exactly one wins, the
    other gets "already answered by X via Y" (`AlreadyAnswered`), and the
    workflow status flips once;
(2) an approve naming an older plan version is `StaleAnswer` (API 409, "this
    plan was replaced") and changes nothing; a Telegram Approve with no id
    approves the version that is latest *at answer time*;
(3) `request_changes` with empty or 9 000-character feedback is refused before
    the compare-and-set;
(4) an action not in `body["actions"]` (e.g. `publish_draft` on a non-cap
    failure) is refused;
(5) the orchestrator can never answer a workflow question, whatever the kind
    (refused in Core, not in a prompt);
(6) a workflow question in `/api/inbox` carries its task id and title and no
    run id, and `Core.pending_questions()` (the overview's per-run map) still
    never contains one;
(7) Telegram renders a plan gate whose `summary_plain` holds 50 KB, HTML and
    Markdown as plain text within the message limit, with Approve, Request
    changes, Edit, "Open plan" and callback data under 64 bytes; Edit says the
    dashboard is the only editor and answers nothing; Request changes asks for
    text and answers nothing;
(8) a reply to the plan-gate message is "request changes" with that text; a
    reply to a failure question gets the "use the buttons" hint;
(9) `notice()` is recorded before it is queued, and `post_recorded()` queues a
    row written earlier in a Core transaction, so a restart re-sends either,
    exactly once;
(10) after a restart `resend_undelivered` re-sends a pending workflow question
    (the plan gate) once, and never a routine question nobody escalated
    (plan review I10);
(11) a `retry_step` answer with a 2 001-character note, or a note on
    `cancel`, is refused; an offered action without a `plan` entry is a
    programming error naming the action;
(12) a consumer of `Question.run_id` dereferences None for a workflow
    question: Core.answer_question claims "already answered" on a pending
    workflow question, the `/q/<id>` page or Telegram `/inbox` crash;
    `answer_tx` on an unknown id says "already answered" instead of NotFound.
"""

import asyncio
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from switchboard.channels import render
from switchboard.core.service import AlreadyAnswered, Core, NotFound
from switchboard.core.store import connect
from switchboard.web.api import api_router
from switchboard.web.pages import pages_router
from switchboard.workflow import questions as wq
from switchboard.workflow import records as rec
from switchboard.workflow import transitions as tr
from tests.telegram_fakes import BASE, CHAT, make_env

H = {"Tailscale-User-Login": "me@example.com"}


def make_gate(core: Core):
    """A deliver task whose workflow waits on the plan gate of plan v1, while a
    v2 already exists (an operator edit, say)."""
    task = core.create_task("Refuse queueing", "app", mode="deliver")
    wf = tr.create_workflow(
        core,
        task_id=task.id,
        personas={},
        cycle_cap=5,
        branch="sb/x",
        base_ref="main",
        repo_slug="o/r",
    )
    s = tr.admit(
        core, wf, by="operator", via="api", start_sha="a" * 40, message_id=None
    )
    outs = []
    with core.tx():
        for v in (1, 2):
            outs.append(
                tr.record_output_tx(
                    core,
                    wf_id=wf,
                    step_id=s,
                    run_id=None,
                    kind="plan",
                    schema="switchboard.plan/1",
                    author="agent",
                    status="accepted",
                    body={"summary_plain": f"v{v}"},
                    text=f"# v{v}",
                    sha256=str(v) * 64,
                    problems=[],
                    version=v,
                )
            )
        qid = wq.raise_tx(
            core,
            wf_id=wf,
            step_id=s,
            kind="approval",
            body={
                "gate": "plan",
                "plan_output_id": outs[0],
                "version": 1,
                "summary_plain": "<b>plan</b> **bold** " + "x" * 50_000,
                "acceptance_criteria": ["a"],
                "risks": [],
                "plan_url": "http://sb/app/tasks/x/plan",
                "actions": list(wq.GATE_ACTIONS),
            },
        )
    return task, wf, s, qid, outs


def make_failure(core: Core, *, actions, plan, title="Fail me", extra=None):
    task = core.create_task(title, "app", mode="deliver")
    wf = tr.create_workflow(
        core,
        task_id=task.id,
        personas={},
        cycle_cap=5,
        branch="sb/y",
        base_ref="main",
        repo_slug="o/r",
    )
    s = tr.admit(
        core, wf, by="operator", via="api", start_sha="b" * 40, message_id=None
    )
    with core.tx():
        qid = wq.raise_tx(
            core,
            wf_id=wf,
            step_id=s,
            kind="failure",
            body={
                "error_kind": "validation",
                "detail": "pytest failed",
                "actions": actions,
                "plan": plan,
                "packets": [
                    {"summary_plain": f"p{i}", "file": "a.py", "line_start": i}
                    for i in range(1, 8)
                ],
                # M4R final fix P: a test's own keys (`error_kind` too).
                **(extra or {}),
                # end M4R final fix P
            },
        )
    return task, wf, qid


RETRY_PLAN = {"retry_step": {"kind": "build", "purpose": "retry"}}


@pytest.fixture
def gate(tmp_path):
    core = Core(connect(tmp_path / "db.sqlite"))
    task, wf, _, qid, outs = make_gate(core)
    return core, task, wf, qid, outs


# --- Core semantics --------------------------------------------------------


def test_stale_approve_is_409_and_button_approves_latest(gate):
    core, _, wf, qid, outs = gate
    q = core.get_question(qid)
    with pytest.raises(wq.StaleAnswer):
        wq.validate(
            core, q, {"action": "approve", "plan_output_id": outs[0]}, by="user"
        )
    assert (
        wq.validate(core, q, {"action": "approve"}, by="user")["plan_output_id"]
        == outs[1]
    )
    assert core.get_question(qid).status == "pending"
    assert rec.get_workflow(core, wf).status == "waiting_operator"


@pytest.mark.parametrize(
    "answer",
    [
        {"action": "request_changes"},
        {"action": "request_changes", "feedback": ""},
        {"action": "request_changes", "feedback": "   "},
        {"action": "request_changes", "feedback": "x" * 9000},
        {"action": "publish_draft"},
        {"action": "approve", "extra": 1},
        {"action": "cancel", "note": "why"},
        {"action": "approve", "plan_output_id": 7},
        "approve",
        {},
    ],
)
def test_bad_gate_answers(gate, answer):
    core, _, _, qid, _ = gate
    with pytest.raises(ValueError):
        wq.validate(core, core.get_question(qid), answer, by="user")


def test_orchestrator_can_never_answer(gate, tmp_path):
    core, _, _, qid, _ = gate
    with pytest.raises(ValueError, match="only the operator"):
        wq.validate(
            core, core.get_question(qid), {"action": "cancel"}, by="orchestrator"
        )
    _, _, fq = make_failure(
        core, actions=["retry_step", "manual", "cancel"], plan=RETRY_PLAN
    )
    for qq in (qid, fq):
        with pytest.raises(ValueError, match="only the operator"):
            wq.answer(core, qq, {"action": "cancel"}, by="orchestrator", via="x")
        assert core.get_question(qq).status == "pending"


def test_one_answer_wins_and_status_flips_once(gate):
    core, _, wf, qid, _ = gate
    assert rec.get_workflow(core, wf).status == "waiting_operator"
    q = core.get_question(qid)
    with core.tx():
        wq.answer_tx(core, q, {"action": "cancel"}, by="user", via="telegram")
    with pytest.raises(AlreadyAnswered) as exc, core.tx():
        wq.answer_tx(core, q, {"action": "cancel"}, by="user", via="api")
    assert exc.value.question.answered_via == "telegram"
    assert rec.get_workflow(core, wf).status == "active"
    kinds = [e["kind"] for e in core.events_for("workflow", wf)]
    assert kinds.count("workflow.status") == 2  # waiting_operator, then active
    # The full path (validate + compare-and-set) reports the winner too.
    with pytest.raises(AlreadyAnswered):
        wq.answer(core, qid, {"action": "cancel"}, by="user", via="api")


def test_answer_stores_the_normalised_answer(gate):
    core, _, _, qid, outs = gate
    q = wq.answer(core, qid, {"action": "approve"}, by="user", via="telegram")
    assert q.status == "answered" and q.answer == {
        "action": "approve",
        "plan_output_id": outs[1],
    }
    assert (q.answered_by, q.answered_via) == ("user", "telegram")


def test_unknown_and_run_questions_are_not_found_for_the_workflow_path(gate):
    core, _, _, qid, _ = gate
    with pytest.raises(NotFound):
        wq.get(core, "q_nope")
    with pytest.raises(NotFound):
        wq.answer(core, "q_nope", {"action": "cancel"}, by="user", via="api")
    q = core.get_question(qid)
    ghost = type(q)(**{**q.__dict__, "id": "q_ghost"})
    with pytest.raises(NotFound), core.tx():
        wq.answer_tx(core, ghost, {"action": "cancel"}, by="user", via="api")


def test_core_answer_question_refuses_a_workflow_question(gate):
    core, _, wf, qid, _ = gate
    with pytest.raises(ValueError, match="workflow question"):
        core.answer_question(qid, {"action": "cancel"}, by="user", via="api")
    assert core.get_question(qid).status == "pending"
    assert rec.get_workflow(core, wf).status == "waiting_operator"


def test_raise_needs_an_active_workflow_and_a_known_kind(gate):
    core, _, wf, _, _ = gate
    with pytest.raises(tr.Conflict), core.tx():  # waiting_operator already
        wq.raise_tx(core, wf_id=wf, step_id=None, kind="failure", body={})
    with pytest.raises(ValueError), core.tx():
        wq.raise_tx(core, wf_id=wf, step_id=None, kind="routine", body={})
    assert len(core.pending_workflow_questions()) == 1


def test_cancel_pending_and_task_of(gate):
    core, task, wf, qid, _ = gate
    assert wq.task_of(core, core.get_question(qid)).id == task.id
    with core.tx():
        wq.cancel_pending_tx(core, wf)
        wq.cancel_pending_tx(core, wf)  # nothing left: a no-op
    assert core.get_question(qid).status == "cancelled"
    assert [e["kind"] for e in core.events_for("question", qid)] == [
        "question.raised",
        "question.cancelled",
    ]
    with pytest.raises(AlreadyAnswered):
        wq.answer(core, qid, {"action": "cancel"}, by="user", via="api")


def test_pending_lists(gate):
    core, *_ = gate
    assert core.pending_questions() == []
    assert [q.kind for q in core.all_pending_questions()] == ["approval"]


def test_retry_note_rules(gate):
    core, *_ = gate
    _, _, fq = make_failure(
        core, actions=["retry_step", "manual", "cancel"], plan=RETRY_PLAN
    )
    q = core.get_question(fq)
    ok = wq.validate(core, q, {"action": "retry_step", "note": "n" * 2000}, by="user")
    assert ok == {"action": "retry_step", "note": "n" * 2000}
    assert wq.validate(core, q, {"action": "manual"}, by="user") == {"action": "manual"}
    for bad in (
        {"action": "retry_step", "note": "n" * 2001},
        {"action": "retry_step", "note": ""},
        {"action": "retry_step", "note": 3},
        {"action": "cancel", "note": "n"},
        {"action": "publish_draft"},
    ):
        with pytest.raises(ValueError):
            wq.validate(core, q, bad, by="user")
    _, _, broken = make_failure(
        core, actions=["retry_step", "cancel"], plan={}, title="Broken"
    )
    with pytest.raises(ValueError, match="retry_step"):
        wq.validate(core, core.get_question(broken), {"action": "cancel"}, by="user")


def test_agent_config_gate_actions(gate):
    core, *_ = gate
    task = core.create_task("Agent config", "app", mode="deliver")
    wf = tr.create_workflow(
        core,
        task_id=task.id,
        personas={},
        cycle_cap=5,
        branch="sb/z",
        base_ref="main",
        repo_slug="o/r",
    )
    s = tr.admit(
        core, wf, by="operator", via="api", start_sha="c" * 40, message_id=None
    )
    with core.tx():
        qid = wq.raise_tx(
            core,
            wf_id=wf,
            step_id=s,
            kind="approval",
            body={
                "gate": "agent_config",
                "paths": [f".claude/f{i}" for i in range(12)],
                "actions": list(wq.AGENT_CONFIG_ACTIONS),
                "plan": {"allow": {}, "deny": {}},
            },
        )
    q = core.get_question(qid)
    assert wq.validate(core, q, {"action": "allow"}, by="user") == {"action": "allow"}
    with pytest.raises(ValueError):
        wq.validate(core, q, {"action": "approve"}, by="user")
    r = render.render_workflow_question(q, task, BASE)
    # M4S Task 16: the gate also covers CI config (spec §2), so the text
    # says "agent or CI configuration" (was "agent configuration").
    assert "agent or CI configuration" in r.text and ".claude/f9" in r.text
    # end M4S Task 16
    assert ".claude/f10" not in r.text  # the first 10 paths only
    labels = [b["text"] for row in r.buttons for b in row]
    # M4 final product: the shared action-label table (dashboard wording).
    assert labels == [
        "Allow these changes",
        "Deny: back to the builder",
        "Take over manually",
        "Cancel delivery",
    ]
    assert render.callback_to_answer(q, "1")[0] == {"action": "deny"}


# --- Telegram rendering ----------------------------------------------------


def test_telegram_render_is_plain_capped_and_has_buttons(gate):
    core, task, _, qid, _ = gate
    q = core.get_question(qid)
    r = render.render_workflow_question(q, task, "http://sb")
    assert render.utf16_len(r.text) <= 4096 and "Plan v1 ready for approval" in r.text
    assert "<b>plan</b> **bold**" in r.text  # shown as-is: Telegram gets plain text
    assert "x" * 1000 not in r.text  # summary capped at 800 characters
    assert "1 acceptance criteria" in r.text and "dashboard" in r.text
    labels = [b["text"] for row in r.buttons for b in row]
    assert labels == [
        "Approve",
        "Request changes",
        "Edit",
        "Open plan",
        "Cancel delivery",
    ]
    for row in r.buttons:
        for b in row:
            assert "url" in b or len(b["callback_data"].encode()) < 64
    assert {"text": "Open plan", "url": "http://sb/app/tasks/x/plan"} in r.buttons[1]
    assert render.callback_to_answer(q, "a")[0] == {"action": "approve"}
    assert render.callback_to_answer(q, "c")[0] == {"action": "cancel"}
    with pytest.raises(render.NeedsText):
        render.callback_to_answer(q, "r")
    with pytest.raises(render.DashboardOnly):
        render.callback_to_answer(q, "e")
    with pytest.raises(ValueError):
        render.callback_to_answer(q, "y")  # a run approval's token means nothing
    assert render.text_reply_to_answer(q, "use sqlite") == {
        "action": "request_changes",
        "feedback": "use sqlite",
    }
    assert render.text_reply_to_answer(q, "   ") is None


def test_telegram_render_failure(gate):
    core, *_ = gate
    task, _, fq = make_failure(
        core, actions=["retry_step", "manual", "cancel"], plan=RETRY_PLAN
    )
    q = core.get_question(fq)
    r = render.render_workflow_question(q, task, BASE)
    assert "Delivery stopped (validation): pytest failed" in r.text
    assert "a.py:5" in r.text and "a.py:6" not in r.text  # first 5 packets
    assert "plan" not in json.dumps([b["text"] for row in r.buttons for b in row])
    assert "retry_step" not in r.text and '"kind"' not in r.text  # plan never shown
    labels = [b["text"] for row in r.buttons for b in row]
    assert labels == ["Retry this step", "Take over manually", "Cancel delivery"]
    assert f"{BASE}/app/tasks/{task.id}" in r.text
    assert render.callback_to_answer(q, "0")[0] == {"action": "retry_step"}
    assert render.text_reply_to_answer(q, "do it") is None


# --- Telegram channel ------------------------------------------------------


class WqGuard:
    """The delivery engine's answer path, as far as Task 9 goes: validate and
    compare-and-set through workflow/questions.py (Task 11a applies plans)."""

    def __init__(self, core):
        self.core = core

    def owns(self, task):
        return False

    def queued_runtime(self, task):
        return None

    async def start_waiting_step(self, task):
        return None

    def validate_answer(self, q, answer):
        wq.validate(self.core, q, answer, by="user")

    async def answer(self, q, answer, *, by, via):
        return wq.answer(self.core, q.id, answer, by=by, via=via)

    def before_close(self, task):
        pass

    async def after_close(self, task, status):
        pass

    def excluded_accounts(self, run):
        return frozenset()


@pytest.fixture
def tg(tmp_path, config):
    env = make_env(tmp_path, config)
    env.manager.workflow_guard = WqGuard(env.core)
    return env


def press(env, qid, token, message_id, update_id=1):
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"cb{update_id}",
            "from": {"id": CHAT},
            "data": f"a:{qid}:{token}",
            "message": {
                "message_id": message_id,
                "chat": {"id": CHAT, "type": "private"},
            },
        },
    }


def reply(qmsg_id, text, update_id=2):
    return {
        "update_id": update_id,
        "message": {
            "message_id": 900 + update_id,
            "text": text,
            "chat": {"id": CHAT, "type": "private"},
            "from": {"id": CHAT},
            "reply_to_message": {"message_id": qmsg_id},
        },
    }


async def test_gate_buttons_and_reply_over_telegram(tg):
    _, wf, _, qid, _ = make_gate(tg.core)
    await tg.channel.listener("workflow_question", {"question_id": qid})
    await tg.channel.flush()
    [sent] = tg.api.sent
    assert "Plan v1 ready for approval" in sent["text"]
    mid = sent["message_id"]
    # Edit: dashboard only, nothing answered.
    await tg.channel.handle_update(press(tg, qid, "e", mid, 1))
    assert "dashboard" in tg.api.acks[-1][1].lower()
    # Request changes: asks for text, nothing answered.
    await tg.channel.handle_update(press(tg, qid, "r", mid, 2))
    assert "reply to this message" in tg.api.acks[-1][1].lower()
    assert tg.core.get_question(qid).status == "pending"
    # A reply is "request changes" with that text.
    await tg.channel.handle_update(reply(mid, "use sqlite please", 3))
    q = tg.core.get_question(qid)
    assert q.status == "answered" and q.answer == {
        "action": "request_changes",
        "feedback": "use sqlite please",
    }
    assert rec.get_workflow(tg.core, wf).status == "active"
    assert tg.api.edits and "✓" in tg.api.edits[-1][2]
    # A late Approve press is told who answered.
    await tg.channel.handle_update(press(tg, qid, "a", mid, 4))
    assert tg.api.acks[-1][1] == "Already answered by user via telegram."


async def test_approve_button_approves_the_latest_version(tg):
    _, _, _, qid, outs = make_gate(tg.core)
    tg.channel.post_question(qid)
    await tg.channel.flush()
    await tg.channel.handle_update(press(tg, qid, "a", tg.api.sent[0]["message_id"]))
    assert tg.api.acks[-1][1] == "✓ Approve"
    assert tg.core.get_question(qid).answer["plan_output_id"] == outs[1]


async def test_failure_question_buttons_and_reply_hint(tg):
    _, _, fq = make_failure(
        tg.core, actions=["retry_step", "manual", "cancel"], plan=RETRY_PLAN
    )
    tg.channel.post_question(fq)
    await tg.channel.flush()
    mid = tg.api.sent[0]["message_id"]
    await tg.channel.handle_update(reply(mid, "just retry", 1))
    await tg.channel.flush()
    assert "Use the buttons" in tg.api.sent[-1]["text"]
    assert tg.core.get_question(fq).status == "pending"
    await tg.channel.handle_update(press(tg, fq, "1", mid, 2))
    q = tg.core.get_question(fq)
    assert q.status == "answered" and q.answer == {"action": "manual"}


# M4R final fix P (security review 4): Allow of a hook_config question is the
# dashboard's. Failure modes: Telegram shows an Allow button for hooks it never
# lists; a stale or forged tap on the allow index answers it (and binds the
# set); the buttons that remain lose their index (a tap answers another
# action).
async def test_a_forged_allow_tap_on_a_hook_config_question_answers_nothing(tg):
    actions = ["restore_hooks", "allow", "manual", "cancel"]
    _, _, fq = make_failure(
        tg.core,
        actions=actions,
        plan={a: {"kind": "build", "purpose": "retry"} for a in actions[:2]},
        extra={
            "error_kind": "hook_config",
            "labels": "hook_config",
            "detail": "hook files differ",
        },
    )
    tg.channel.post_question(fq)
    await tg.channel.flush()
    [sent] = tg.api.sent
    texts = [b["text"] for row in sent["buttons"] for b in row]
    assert texts == ["Restore hook files", "Take over manually", "Cancel delivery"]
    assert "review them on the dashboard" in sent["text"]
    mid = sent["message_id"]
    # the forged tap: token 1 is `allow` in the body
    await tg.channel.handle_update(press(tg, fq, "1", mid, 1))
    ack = tg.api.acks[-1][1]
    assert ack.startswith("Review and allow these hooks on the dashboard.")
    assert "plan" not in ack.lower()  # not the plan gate's words
    assert tg.core.get_question(fq).status == "pending"
    # the buttons that remain keep their own index
    tokens = [b["callback_data"].rsplit(":", 1)[1]
              for row in sent["buttons"] for b in row]  # fmt: skip
    assert tokens == ["0", "2", "3"]
    await tg.channel.handle_update(press(tg, fq, "2", mid, 2))
    q = tg.core.get_question(fq)
    assert tg.api.acks[-1][1] == "✓ Take over manually"
    assert q.status == "answered" and q.answer == {"action": "manual"}


async def test_inbox_command_lists_workflow_questions(tg):
    make_gate(tg.core)
    assert "Refuse queueing" in tg.channel._inbox_text()
    assert "1 pending" in tg.channel._inbox_text()


async def test_notice_is_recorded_then_queued_and_post_recorded_once(tg):
    tg.channel.notice("PR opened: Refuse queueing https://github.com/o/r/pull/1")
    [row] = [m for m in tg.core.recent_messages() if m.direction == "core_to_user"]
    assert row.external_id is None  # recorded before it was sent
    await tg.channel.flush()
    assert tg.core.get_message(row.id).external_id == str(tg.api.sent[-1]["message_id"])
    # A row Core wrote in its own transaction (deliver_tx, say).
    with tg.core.tx():
        mid = tg.core._record_message_tx("core_to_user", "telegram", "PR opened: x")
    tg.channel.post_recorded(mid)
    tg.channel.post_recorded(mid)  # already queued: not twice
    await tg.channel.flush()
    tg.channel.post_recorded(mid)  # already stamped: not again
    await tg.channel.flush()
    assert [m["text"] for m in tg.api.sent].count("PR opened: x") == 1


async def test_resend_after_restart_covers_workflow_questions_and_notices(tg):
    _, _, _, qid, _ = make_gate(tg.core)
    notice = tg.core.record_message("core_to_user", "telegram", "PR opened: y")
    # Run questions: a routine one nobody escalated, and an escalated one.
    run = await tg.manager.start_task(tg.core.create_task("Build it", "app").id)
    hushed = tg.core.raise_question(run.id, "routine", {"question": "where?"})
    run2 = await tg.manager.start_task(tg.core.create_task("Other", "app").id)
    loud = tg.core.raise_question(
        run2.id, "routine", {"question": "why?", "escalated": True, "note": "n"}
    )
    await asyncio.sleep(0)
    # Pair Task 3 (R8): the daemon's channel gated each one live, then
    # stopped before Telegram took any (its outbox is lost)
    await tg.channel.listener("workflow_question", {"question_id": qid})
    await tg.channel.listener("question", {"question_id": hushed.id})
    await tg.channel.listener("question_escalated", {"question_id": loud.id})
    tg.channel.post_recorded(notice.id)
    restarted = tg.new_channel()  # a fresh, empty outbox
    restarted.resend_undelivered()
    restarted.resend_undelivered()  # a second call queues nothing new
    await restarted.flush()
    texts = [m["text"] for m in tg.api.sent]
    assert sum("Plan v1 ready for approval" in t for t in texts) == 1
    assert texts.count("PR opened: y") == 1
    assert not any("where?" in t for t in texts)  # routine, not escalated
    assert sum("why?" in t for t in texts) == 1
    assert tg.core.get_message(notice.id).external_id is not None
    assert tg.core.question_message(qid, "telegram").external_id is not None
    assert tg.core.question_message(hushed.id, "telegram") is None
    restarted.resend_undelivered()  # everything stamped now
    await restarted.flush()
    assert len(tg.api.sent) == len(texts)
    assert tg.core.question_message(loud.id, "telegram").external_id is not None


async def test_listener_never_posts_an_unescalated_routine_question(tg):
    run = await tg.manager.start_task(tg.core.create_task("Build it", "app").id)
    q = tg.core.raise_question(run.id, "routine", {"question": "which cmd?"})
    await tg.channel.listener("question", {"question_id": q.id})
    await tg.channel.flush()
    assert not any("which cmd?" in m["text"] for m in tg.api.sent)


# --- API and pages ---------------------------------------------------------


@pytest.fixture
def api(tmp_path, config):
    env = make_env(tmp_path, config)
    env.manager.workflow_guard = WqGuard(env.core)
    app = FastAPI()
    app.include_router(api_router(env.manager), prefix="/api")
    app.include_router(pages_router(env.manager))
    return TestClient(app), env


def test_api_inbox_and_stale_answer(api):
    client, env = api
    task, wf, _, qid, outs = make_gate(env.core)
    inbox = client.get("/api/inbox", headers=H).json()
    [q] = inbox["questions"]
    assert q["id"] == qid and q["run_id"] is None and q["workflow_id"] == wf
    assert q["task_id"] == task.id and q["task_title"] == "Refuse queueing"
    assert q["step_id"]
    single = client.get(f"/api/questions/{qid}", headers=H).json()
    assert single["run_id"] is None and single["workflow_id"] == wf
    stale = client.post(
        f"/api/questions/{qid}/answer",
        headers=H,
        json={"answer": {"action": "approve", "plan_output_id": outs[0]}},
    )
    assert stale.status_code == 409
    assert "replaced" in json.dumps(stale.json()["detail"])
    assert env.core.get_question(qid).status == "pending"
    bad = client.post(
        f"/api/questions/{qid}/answer",
        headers=H,
        json={"answer": {"action": "request_changes", "feedback": ""}},
    )
    assert bad.status_code == 422
    ok = client.post(
        f"/api/questions/{qid}/answer",
        headers=H,
        json={"answer": {"action": "approve", "plan_output_id": outs[1]}},
    )
    assert ok.status_code == 200 and ok.json()["status"] == "answered"
    again = client.post(
        f"/api/questions/{qid}/answer", headers=H, json={"answer": {"action": "cancel"}}
    )
    assert again.status_code == 409
    assert again.json()["detail"]["answered_via"] == "api"
    missing = client.post(
        "/api/questions/q_nope/answer", headers=H, json={"answer": {"action": "cancel"}}
    )
    assert missing.status_code == 404


def test_question_page_sends_workflow_questions_to_the_dashboard(api):
    client, env = api
    task, _, _, qid, _ = make_gate(env.core)
    r = client.get(f"/q/{qid}", headers=H, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/app/tasks/{task.id}"
    r = client.post(
        f"/q/{qid}",
        headers={**H, "Origin": "http://testserver"},
        data={"decision": "allow"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == f"/app/tasks/{task.id}"
    assert env.core.get_question(qid).status == "pending"


# M4 final product: one action-label table for Telegram and the dashboard.
def test_action_labels_are_one_shared_table():
    from pathlib import Path

    from switchboard.channels import action_labels

    table = json.loads(action_labels.TABLE_PATH.read_text())
    assert render._ACTION_LABELS == table == action_labels.ACTION_LABELS
    assert table["one_more_cycle"] == "One more correction cycle"
    assert table["publish_draft"] == "Publish draft (not approved)"
    # the dashboard imports this very file (no copy to drift)
    web = Path(__file__).parents[1] / "web-ui/src/components/QuestionCard.tsx"
    assert "switchboard/channels/action_labels.json" in web.read_text()
