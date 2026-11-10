"""034 Task 2: interrupts per day (core/interrupts.py; spec 2026-11-03-034).

Failure modes, written before the code (AGENTS.md):
1. a question and its attention item (the same gate key) count twice, or a
   question no channel posted counts zero;
2. a quiet notice (unread, drop), a reply to the operator's own message
   (`chat.reply`) or a merged PR (`pr.merged`: unread since 075) counts;
3. a question the orchestrator holds (orchestrator first, not escalated)
   counts, or an escalated one does not;
4. the 7 days are not oldest first ending today, a day with nothing is
   missing, or a key is counted on a later day than its first record;
5. `today` is not the last day's count, or the target is not 5.
"""

from datetime import UTC, datetime, timedelta

import pytest

from switchboard.attention import Event
from switchboard.attention_store import event_for_question, gate
from switchboard.core import interrupts

T0 = datetime(2026, 11, 3, 9, 0, tzinfo=UTC)


class Clock:
    def __init__(self):
        self.t = T0

    def __call__(self):
        return self.t


@pytest.fixture
def w(core):
    core.clock = Clock()
    return core


def ask(core, kind, body):
    """A question on a run of its own (one pending question per run)."""
    task = core.create_task("Fix login", "app")
    run = core.create_run(task.id, "claude", "build", "claude-a", "/w", "b")
    return core.raise_question(run.id, kind, body)


def notice(core, kind, key, **kw):
    """An item of a task of its own (one open interrupt per task)."""
    task = core.create_task("Notice", "app")
    return gate(core, Event(kind, key, task.id, core.clock(), **kw))


def today(core):
    return interrupts.per_day(core).today


def test_a_question_and_its_item_count_once(w):
    q = ask(w, "decision", {"question": "Which?"})
    assert today(w) == 1  # no channel posted it yet
    gate(w, event_for_question(w, q))
    assert today(w) == 1
    ask(w, "permission", {"tool": "Bash"})
    assert today(w) == 2


def test_quiet_reply_and_silent_items_do_not_count(w):
    notice(w, "pr.ready", "pr:1")
    notice(w, "run.turn_finished", "turn:1")  # unread
    notice(w, "chat.reply", "reply:1")
    notice(w, "pr.merged", "merged:1")
    notice(w, "core.notice", "notice:1")
    assert today(w) == 2  # pr.ready and core.notice


def test_held_questions_count_once_escalated(w):
    held = ask(w, "decision", {"question": "x", "orchestrator_first": True})
    ask(w, "routine", {"question": "y"})
    assert today(w) == 0
    w.conn.execute(
        "UPDATE questions SET body_json = ? WHERE id = ?",
        ('{"question": "x", "orchestrator_first": true, "escalated": true}', held.id),
    )
    assert today(w) == 1


def test_seven_days_oldest_first_with_gaps(w):
    w.clock.t = T0 - timedelta(days=2)
    notice(w, "core.notice", "n:old")
    w.clock.t = T0 - timedelta(days=9)
    notice(w, "core.notice", "n:too_old")
    w.clock.t = T0
    notice(w, "pr.ready", "pr:today")
    q = ask(w, "decision", {"question": "z"})
    w.conn.execute(
        "UPDATE questions SET created_at = ? WHERE id = ?",
        ((T0 - timedelta(days=1)).isoformat(timespec="seconds"), q.id),
    )
    gate(w, event_for_question(w, q))  # its item is today; the question was not
    got = interrupts.per_day(w)
    assert [d.day for d in got.days] == [
        (T0.date() - timedelta(days=n)).isoformat() for n in range(6, -1, -1)
    ]
    assert [d.count for d in got.days] == [0, 0, 0, 0, 1, 1, 1]
    assert (got.today, got.target) == (1, 5)


def test_workflow_questions_count(w):
    from switchboard.workflow.transitions import create_workflow_tx

    task = w.create_task("Composed", "app")
    with w.tx():
        wf = create_workflow_tx(
            w, task_id=task.id, personas={}, cycle_cap=1, branch="sb/x",
            base_ref="main", repo_slug="octo/app",
        )  # fmt: skip
    w.conn.execute(
        "INSERT INTO workflow_questions(id, workflow_id, kind, body_json, status,"
        " created_at) VALUES ('wq_1', ?, 'approval', '{}', 'pending', ?)",
        (wf, w.now()),
    )
    assert today(w) == 1
