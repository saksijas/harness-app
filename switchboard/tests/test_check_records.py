"""028 Task 2: the base cache and the class rows (spec 2026-11-03-028 §7).

Failure modes, written before the code (AGENTS.md):
1. a cached base does not read back as the Side it was (ids, cause, broken);
2. a second base run overwrites the first (a flaky base read twice);
3. the counts miss a class, or an unknown helper reads as all zeros;
4. a write outside a transaction goes through.
"""

import pytest

from switchboard.helpers import check_records as cr
from switchboard.helpers.failure_class import Classified, Side


@pytest.fixture
def helper(core):
    task = core.create_task("T", "app")
    with core.tx():
        core.conn.execute(
            "INSERT INTO helper_requests (id, parent_task_id, parent_run_id, kind,"
            " brief, state, created_at, updated_at)"
            " VALUES ('h1', ?, 'r1', 'test', 'b', 'running', 'n', 'n')",
            (task.id,),
        )
    return "h1"


def put(core, side, **kw):
    with core.tx():
        cr.put_base_tx(
            core,
            repo="app",
            base_sha="b" * 40,
            digest="sha256:d",
            name="unit",
            side=side,
            output_sha256="o",
            duration_ms=12,
            **kw,
        )


def test_base_round_trips(core):
    side = Side(1, False, False, None, ("a", "b"))
    put(core, side)
    assert cr.get_base(core.conn, "app", "b" * 40, "sha256:d") == side
    assert cr.get_base(core.conn, "app", "c" * 40, "sha256:d") is None


def test_broken_and_env_cause_round_trip(core):
    put(core, Side.not_run())
    got = cr.get_base(core.conn, "app", "b" * 40, "sha256:d")
    assert got == Side.not_run()
    row = core.conn.execute("SELECT status FROM base_checks").fetchone()
    assert row["status"] == "broken"


def test_env_cause_round_trips(core):
    side = Side.ran(127, False, "sh: tool: not found")
    put(core, side)
    assert cr.get_base(core.conn, "app", "b" * 40, "sha256:d") == side


def test_second_put_keeps_the_first(core):
    put(core, Side(1, False, False, None, None))
    put(core, Side(0, False, False, None, None))
    assert cr.get_base(core.conn, "app", "b" * 40, "sha256:d").exit_code == 1


def test_class_counts(core, helper):
    head = Side(1, False, False, None, ("a",))
    assert cr.class_counts(core.conn, helper) is None
    with core.tx():
        cr.record_class_tx(
            core,
            helper_id=helper,
            seq=1,
            name="unit",
            head_sha="h",
            base_sha="b",
            classified=Classified("inherited", shared_ids=("a",)),
            head=head,
            base=Side(1, False, False, None, ("a", "b")),
            confirm=None,
        )
        cr.record_class_tx(
            core,
            helper_id=helper,
            seq=2,
            name="lint",
            head_sha="h",
            base_sha="b",
            classified=Classified("regression"),
            head=head,
            base=Side(0, False, False, None, None),
            confirm=head,
        )
    assert cr.class_counts(core.conn, helper) == {"inherited": 1, "regression": 1}
    row = core.conn.execute("SELECT * FROM check_classes WHERE seq = 2").fetchone()
    assert (row["base_exit"], row["confirm_exit"]) == (0, 1)
    assert cr.class_counts(core.conn, "nope") is None


def test_writes_need_a_transaction(core):
    with pytest.raises(AssertionError):
        cr.put_base_tx(
            core,
            repo="app",
            base_sha="b",
            digest="d",
            name="unit",
            side=Side.not_run(),
            output_sha256=None,
            duration_ms=None,
        )
