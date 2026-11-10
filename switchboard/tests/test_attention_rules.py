"""The attention gate's rules (Pair Task 2). How it could fail, written first:
a blocking item that never pushes; a closed task's item that still pushes; a
merged PR still shown as Ready; a seeded item pushed; the burst window off by
one; focus treated as permanent; a new event kind nobody classified."""

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from switchboard.attention import (
    INTERRUPT_KINDS,
    UNREAD_KINDS,
    Drop,
    Event,
    Interrupt,
    TaskFacts,
    Unread,
    decide,
    push_now,
)

T0 = datetime(2026, 10, 19, 12, 0, tzinfo=UTC)


def ev(kind, key="k", task_id="t1", **kw):
    return Event(kind=kind, key=key, task_id=task_id, at=T0, **kw)


def task(status="running", **kw):
    base = dict(
        status=status,
        acknowledged_at=None,
        focused=False,
        last_push_at=None,
        open_interrupt_key=None,
    )
    return TaskFacts(**{**base, **kw})


def open_task(**kw):
    return task("running", **kw)


@pytest.mark.parametrize(
    "kind,want",
    [
        *((k, Interrupt) for k in sorted(INTERRUPT_KINDS)),
        *((k, Unread) for k in sorted(UNREAD_KINDS)),
    ],
)
def test_every_rule_in_the_table(kind, want):
    assert isinstance(decide(ev(kind), open_task(), T0), want)


def test_blocking_events_are_never_unread_or_dropped():
    for kind in UNREAD_KINDS | {"made.up"}:
        d = decide(ev(kind, blocking=True), open_task(focused=True), T0)
        assert isinstance(d, Interrupt) and d.push == "hold"
        d = decide(ev(kind, blocking=True, seeded=True), open_task(), T0)
        assert isinstance(d, Interrupt) and d.push == "none"


def test_closed_task_drops_except_final_outcomes():
    assert decide(ev("pair.peer_message"), task(status="done"), T0) == Drop("closed")
    assert decide(ev("decision.asked"), task(status="cancelled"), T0) == Drop("closed")
    # 075 Task 1: a final outcome a closed task keeps is news, unread
    assert isinstance(decide(ev("pr.merged"), task(status="done"), T0), Unread)


def test_ready_item_for_merged_pr_drops():
    for state in ("MERGED", "CLOSED"):
        d = decide(ev("pr.ready", pr_state=state), open_task(), T0)
        assert d == Drop("pr_ended")
    assert isinstance(
        decide(ev("pr.ready", pr_state="OPEN"), open_task(), T0), Interrupt
    )


def test_burst_window_30s():
    t = open_task(last_push_at=T0)
    assert push_now(t, T0 + timedelta(seconds=29)) == "hold"
    assert push_now(t, T0 + timedelta(seconds=30)) == "now"


def test_focus_holds_and_unknown_presence_sends():
    assert push_now(open_task(focused=True), T0) == "hold"
    assert push_now(open_task(focused=None), T0) == "now"
    assert push_now(open_task(focused=False), T0) == "now"


# 075 Task 1: Telegram only when the operator must act. A merged or closed
# PR is news (the task's Feed and dot); a PR to merge still pushes, aloud.
def test_ended_pr_is_unread_and_a_ready_pr_still_pushes():
    for kind in ("pr.merged", "prwatch.closed"):
        assert kind not in INTERRUPT_KINDS and kind in UNREAD_KINDS
        assert isinstance(decide(ev(kind), open_task(), T0), Unread)
        assert isinstance(decide(ev(kind), task(status="done"), T0), Unread)
    d = decide(ev("pr.ready"), open_task(), T0)
    assert isinstance(d, Interrupt) and d.silent is False


# end 075 Task 1


def test_seeded_non_blocking_is_dropped_for_every_kind():
    for kind in INTERRUPT_KINDS | UNREAD_KINDS:
        assert decide(ev(kind, seeded=True), open_task(), T0) == Drop("seeded")


def test_replaces_names_the_open_interrupt():
    d = decide(ev("pr.ready"), open_task(open_interrupt_key="q:1"), T0)
    assert isinstance(d, Interrupt) and d.replaces == "q:1"


def test_task_less_interrupt_has_no_replaces():
    d = decide(ev("chat.reply", task_id=None), None, T0)
    assert isinstance(d, Interrupt) and d.replaces is None


SRC = Path(__file__).resolve().parents[1] / "src" / "switchboard"


def ast_literal_kinds(root: Path, calls: set[str]) -> set[str]:
    found: set[str] = set()
    for path in root.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.Call):
                continue
            f = node.func
            name = f.id if isinstance(f, ast.Name) else getattr(f, "attr", None)
            if name not in calls:
                continue
            args = [
                *node.args[:1],
                *(k.value for k in node.keywords if k.arg == "kind"),
            ]
            for a in args:
                if isinstance(a, ast.Constant) and isinstance(a.value, str):
                    found.add(a.value)
    return found


def test_every_emitted_kind_is_classified():  # R9 guard
    kinds = ast_literal_kinds(SRC, {"Event"})
    assert kinds <= INTERRUPT_KINDS | UNREAD_KINDS, kinds - (
        INTERRUPT_KINDS | UNREAD_KINDS
    )


# Pair Task 3
def test_watch_notices_reach_a_done_task_but_not_a_cancelled_one():
    # 075 Task 1: a closed PR is unread news; a watch that needs you pushes
    for kind, want in (
        ("prwatch.closed", Unread),
        ("prwatch.needs_operator", Interrupt),
    ):
        assert isinstance(decide(ev(kind), task(status="done"), T0), want)
        assert decide(ev(kind), task(status="cancelled"), T0) == Drop("closed")


# end Pair Task 3
