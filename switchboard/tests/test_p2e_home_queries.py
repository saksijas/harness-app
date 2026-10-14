"""P2e Task 5 fix round 1: Home and the Tasks list read in one batch.

Ways this could fail, written down first:
1. each task's stage or PR line asks the database again (N+1): the query
   count grows with the number of tasks;
2. the preloaded reads answer differently from the per-call ones the task
   page uses (a different pick of "newest" or "first").
"""

from datetime import UTC, datetime

from switchboard.web.home_api import _Board
from switchboard.web.task_stage import task_out
from tests.e2e.p2e_tasks import _Seed

NOW = datetime(2026, 10, 14, 12, 0, tzinfo=UTC)


def _seed(core, n: int, start: int) -> None:
    """`n` deliveries with a watched PR, a building delivery and a draft, a
    third each, plus a manual task per delivery."""
    for i in range(start, start + n):
        tid = core.create_task(f"Task {i}", "app", workflow="deliver").id
        core.create_task(f"Manual {i}", "app")
        with core.tx():
            s = _Seed(core, f"q{i}")
            if i % 3 == 0:
                core.conn.execute(
                    "UPDATE tasks SET status = 'done' WHERE id = ?", (tid,)
                )
                wf = s.workflow(tid, "delivered", cycles=0)
                url = s.delivered(tid, wf, 1000 + i)
                s.watch(tid, url, 1000 + i)
            elif i % 3 == 1:
                core.conn.execute(
                    "UPDATE tasks SET status = 'active' WHERE id = ?", (tid,)
                )
                wf = s.workflow(tid, "active", cycles=0)
                s.approved_plan(wf)
                s.step(wf, "build", "running")
            else:
                s.workflow(tid, "draft", cycles=0)


def _queries(core) -> tuple[int, _Board]:
    seen: list[str] = []
    core.conn.set_trace_callback(seen.append)
    try:
        board = _Board(core, NOW)
    finally:
        core.conn.set_trace_callback(None)
    return len(seen), board


def test_the_board_reads_in_one_batch(core):
    _seed(core, 6, 0)
    few, _ = _queries(core)
    _seed(core, 200, 6)
    many, board = _queries(core)
    assert len(board.rows) > 200
    assert many == few, f"{few} queries for 12 tasks, {many} for 412"


def test_preloaded_reads_answer_as_the_task_page_does(core):
    _seed(core, 12, 0)
    _, board = _queries(core)
    for row in board.rows:
        task = core.get_task(row.task.id)
        alone = task_out(core, task)
        assert row.task.stage.model_dump() == alone["stage"].model_dump(), task.title
        assert row.task.next_action == alone["next_action"], task.title
