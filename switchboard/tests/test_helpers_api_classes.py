"""028 Task 4: a `test` request's failure classes on the task's helper list.

Failure modes, written before the code (AGENTS.md):
1. a test request with classified failures shows no counts, or wrong ones;
2. a request of another kind, or a test with no failures, shows counts.
"""

from switchboard.helpers import check_records
from switchboard.helpers.failure_class import Classified, Side
from switchboard.web.helpers_api import helper_rows


def request(core, task_id: str, helper_id: str, kind: str) -> None:
    with core.tx():
        core.conn.execute(
            "INSERT INTO helper_requests (id, parent_task_id, parent_run_id, kind,"
            " brief, state, created_at, updated_at)"
            " VALUES (?, ?, 'r1', ?, 'b', 'done', 'n', 'n')",
            (helper_id, task_id, kind),
        )


def klass(core, helper_id: str, seq: int, cls: str) -> None:
    side = Side(1, False, False, None, None)
    with core.tx():
        check_records.record_class_tx(
            core,
            helper_id=helper_id,
            seq=seq,
            name=f"c{seq}",
            head_sha="h",
            base_sha="b",
            classified=Classified(cls),  # type: ignore[arg-type]
            head=side,
            base=side,
            confirm=None,
        )


def test_classes_on_the_test_helper_only(core):
    task = core.create_task("T", "app")
    request(core, task.id, "h1", "test")
    request(core, task.id, "h2", "review")
    request(core, task.id, "h3", "test")
    klass(core, "h1", 1, "regression")
    klass(core, "h1", 2, "inherited")
    rows = {r.id: r for r in helper_rows(core, task.id)}
    assert rows["h1"].classes == {"regression": 1, "inherited": 1}
    assert rows["h2"].classes is None
    assert rows["h3"].classes is None
