import pytest

from switchboard.core.service import Core, NotFound
from switchboard.core.store import connect


@pytest.fixture
def core(tmp_path):
    return Core(connect(tmp_path / "db.sqlite"))


def test_create_draft_and_queued(core):
    draft = core.create_task("Draft", "app")
    queued = core.create_task("Queued", "app", queued=True)
    assert draft.status == "draft" and draft.queue_pos is None
    assert queued.status == "queued" and queued.queue_pos == 1
    assert core.events_for("task", draft.id)[0]["kind"] == "task.created"


def test_queue_appends_and_reorder(core):
    a = core.create_task("A", "app", queued=True)
    b = core.create_task("B", "app")
    b = core.queue_task(b.id)
    assert b.queue_pos == 2
    core.reorder_queue([b.id, a.id])
    assert core.get_task(b.id).queue_pos == 1
    assert core.get_task(a.id).queue_pos == 2


def test_get_missing_raises(core):
    with pytest.raises(NotFound):
        core.get_task("t_nope")


def test_status_and_worktree_updates_are_recorded(core):
    task = core.create_task("A", "app", queued=True)
    updated = core.set_task_status(task.id, "running")
    assert updated.status == "running" and updated.queue_pos is None
    updated = core.set_task_worktree(task.id, "/tmp/tree", "feature")
    assert (updated.worktree, updated.branch) == ("/tmp/tree", "feature")
    events = core.events_for("task", task.id)
    assert [event["kind"] for event in events] == [
        "task.created",
        "task.status",
        "task.worktree",
    ]
    assert events[1]["status"] == "running"
    assert events[2]["branch"] == "feature"


def test_list_tasks_filters_statuses(core):
    draft = core.create_task("Draft", "app")
    queued = core.create_task("Queued", "app", queued=True)
    assert [task.id for task in core.list_tasks(("queued",))] == [queued.id]
    assert {task.id for task in core.list_tasks()} == {draft.id, queued.id}
    assert core.list_tasks(())


def test_transaction_rolls_back_task_and_event(core):
    with pytest.raises(RuntimeError), core.tx():
            core.conn.execute(
                "INSERT INTO tasks (id, title, body, repo, status, phase, "
                "default_runtime, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("t_rollback", "A", "", "app", "draft", "brainstorm", "claude", "now"),
            )
            raise RuntimeError("abort")
    assert core.conn.execute(
        "SELECT 1 FROM tasks WHERE id = 't_rollback'"
    ).fetchone() is None


def _queue(core):
    return [(t.id, t.queue_pos) for t in core.list_tasks(("queued",))]


def test_reorder_partial_list_keeps_unlisted_after_listed(core):
    a, b, c, d = (core.create_task(n, "app", queued=True) for n in "ABCD")
    core.reorder_queue([c.id, a.id])
    assert _queue(core) == [(c.id, 1), (a.id, 2), (b.id, 3), (d.id, 4)]
    event = core.events_for("queue", "queue")[-1]
    assert event["kind"] == "queue.reordered"
    assert event["order"] == [c.id, a.id, b.id, d.id]


def test_reorder_unknown_id_raises_and_changes_nothing(core):
    a = core.create_task("A", "app", queued=True)
    b = core.create_task("B", "app", queued=True)
    with pytest.raises(NotFound):
        core.reorder_queue([b.id, "t_nope"])
    assert _queue(core) == [(a.id, 1), (b.id, 2)]
    assert core.events_for("queue", "queue") == []


def test_reorder_non_queued_id_raises_and_changes_nothing(core):
    a = core.create_task("A", "app", queued=True)
    b = core.create_task("B", "app", queued=True)
    draft = core.create_task("D", "app")
    with pytest.raises(ValueError):
        core.reorder_queue([b.id, draft.id])
    assert _queue(core) == [(a.id, 1), (b.id, 2)]
    assert core.events_for("queue", "queue") == []


def test_reorder_duplicate_id_raises_and_changes_nothing(core):
    a = core.create_task("A", "app", queued=True)
    b = core.create_task("B", "app", queued=True)
    with pytest.raises(ValueError):
        core.reorder_queue([b.id, b.id])
    assert _queue(core) == [(a.id, 1), (b.id, 2)]
    assert core.events_for("queue", "queue") == []
