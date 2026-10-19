"""The attention records on a real Core (Pair Task 2)."""

from datetime import UTC, datetime, timedelta

from switchboard.attention import Event
from switchboard.attention_store import (
    Presence,
    acknowledge,
    close_for_task_tx,
    gate,
    held,
    item_for_message,
    mark_sent,
    owner_task,
    unread_tasks,
)

T0 = datetime(2026, 10, 19, 12, 0, tzinfo=UTC)


def ev(kind, key, task_id, **kw):
    return Event(kind=kind, key=key, task_id=task_id, at=T0, **kw)


def row(core, item_id):
    return core.conn.execute(
        "SELECT * FROM attention_items WHERE id = ?", (item_id,)
    ).fetchone()


def open_interrupts(core, t):
    return [
        r["id"]
        for r in core.conn.execute(
            "SELECT id FROM attention_items WHERE task_id = ? AND decision ="
            " 'interrupt' AND closed_at IS NULL",
            (t,),
        )
    ]


def test_one_item_per_task_newer_interrupt_replaces(core):
    t = core.create_task("a", "app").id
    a = gate(core, ev("decision.asked", "q:1", t))
    b = gate(core, ev("pr.ready", "pr:1", t))
    assert row(core, a.id)["replaced_by"] == b.id
    assert open_interrupts(core, t) == [b.id]


def test_same_key_twice_is_one_item(core):
    t = core.create_task("a", "app").id
    e = ev("decision.asked", "q:1", t)
    assert gate(core, e).id == gate(core, e).id


def test_viewing_acknowledges(core):
    t = core.create_task("a", "app").id
    gate(core, ev("pair.round", "r:1", t))
    assert t in unread_tasks(core)
    acknowledge(core, t, core.clock() + timedelta(seconds=1))
    assert t not in unread_tasks(core)
    assert core.get_task(t).acknowledged_at is not None


def test_reviewer_child_maps_to_pair_task(core):
    pair = core.create_task("pair", "app").id
    child = core.create_task("reviewer", "app").id
    now = core.now()
    with core.tx():
        core.conn.execute(
            "INSERT INTO workflows(id, task_id, kind, version, status, personas_json,"
            " cycle_cap, branch, base_ref, repo_slug, created_at, updated_at)"
            " VALUES ('w1', ?, 'pair', 1, 'running', '{}', 3, 'b', 'main',"
            " 'o/r', ?, ?)",
            (pair, now, now),
        )
        core.conn.execute(
            "INSERT INTO pair_state(workflow_id, round_cap, reviewer_task_id,"
            " updated_at) VALUES ('w1', 5, ?, ?)",
            (child, now),
        )
    assert owner_task(core, child) == pair
    assert owner_task(core, pair) == pair
    assert owner_task(core, None) is None
    item = gate(core, ev("pair.round", "r:2", child))
    assert item.task_id == pair


def test_closed_task_item_is_dropped_and_not_held(core):
    t = core.create_task("a", "app").id
    core.conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (t,))
    item = gate(core, ev("decision.asked", "q:9", t))
    assert item.decision == "drop" and item.closed_at is not None
    assert held(core, t) == []


def test_focus_holds_then_sent_and_burst(core):
    t = core.create_task("a", "app").id
    p = Presence()
    p.focus("s1", t)
    a = gate(core, ev("decision.asked", "q:1", t), presence=p)
    assert a.sent_at is None and [i.id for i in held(core, t)] == [a.id]
    assert p.focus("s1", None) == [t]
    mark_sent(core, a.id, core.clock())
    assert held(core, t) == []
    # inside the burst window the next interrupt is not pushed (still held)
    b = gate(core, ev("pr.ready", "pr:1", t), presence=p)
    assert [i.id for i in held(core, t)] == [b.id]


def test_seeded_blocking_is_shown_not_held(core):
    t = core.create_task("a", "app").id
    s = gate(core, ev("decision.asked", "q:s", t, seeded=True, blocking=True))
    assert s.decision == "interrupt" and s.seeded and held(core, t) == []
    n = gate(core, ev("pair.round", "r:s", t, seeded=True))
    assert n.decision == "drop"


def test_message_lookup_and_close_for_task(core):
    t = core.create_task("a", "app").id
    a = gate(core, ev("decision.asked", "q:1", t), message_id="m1")
    gate(core, ev("pair.round", "r:1", t))
    assert item_for_message(core, "m1").id == a.id
    assert item_for_message(core, "nope") is None
    with core.tx():
        close_for_task_tx(core, t, "stopped")
    assert open_interrupts(core, t) == [] and unread_tasks(core) == set()


def test_presence_tracks_streams():
    p = Presence()
    assert p.focused("t") is None
    assert p.focus("s1", "t") == []
    assert p.focused("t") is True and p.focused("u") is False
    p.focus("s2", "t")
    assert p.drop("s1") == [] and p.focused("t") is True
    assert p.drop("s2") == ["t"]
    assert p.focused("t") is None


# Pair Task 4 fix round 1: one key per question, wherever it is built. Ways it
# can fail: a blocker question keyed `blocker:…` is recorded under that key
# but closed under `question:<id>` (its row never closes), or the reverse.
def test_answer_and_cancel_close_the_questions_own_key(core):
    from switchboard import attention_store

    t = core.create_task("a", "app")
    run = core.create_run(t.id, "claude", "builder", "claude-a", "/w", "p")
    plain = core.raise_question(run.id, "decision", {"question": "A?"})
    assert attention_store.question_key(plain) == f"question:{plain.id}"
    gate(core, attention_store.event_for_question(core, plain))
    core.answer_question(plain.id, {"answers": {"A?": "yes"}}, by="me", via="api")
    blocker = core.raise_question(
        run.id, "decision", {"question": "B?", "attention_key": "blocker:wf:k1"}
    )
    event = attention_store.event_for_question(core, blocker)
    assert event.key == "blocker:wf:k1" == attention_store.question_key(blocker)
    gate(core, event)
    core.cancel_question(blocker.id)
    rows = core.conn.execute(
        "SELECT key, closed_at IS NOT NULL AS closed FROM attention_items"
        " ORDER BY created_at, rowid"
    ).fetchall()
    assert [tuple(r) for r in rows] == [
        (f"question:{plain.id}", 1),
        ("blocker:wf:k1", 1),
    ]
