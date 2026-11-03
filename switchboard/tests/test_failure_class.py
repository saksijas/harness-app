"""028 Task 1: the failure classifier (spec 2026-11-03-028 §3).

Ways it can fail, written before the code:
1. a failing id is missed or invented for one of the five formats, or text
   with no known format reads as "no failures" instead of None;
2. thousands of ids, a huge id or binary junk reach the agent uncapped;
3. the class order is wrong: a base that could not run is not `broken`, a
   base that passed skips the confirming re-run, a head with new ids reads
   `inherited`;
4. two timeouts, or equal exit codes without ids, are not "the same way";
5. the command digest changes between equal commands, or not when argv does.
"""

import pytest

from switchboard.helpers.failure_class import (
    Side,
    classify,
    cmd_digest,
    failing_ids,
    needs_confirm,
)
from switchboard.workflow.validation import CommandSpec


def ran(exit_code, output="", timed_out=False):
    return Side.ran(exit_code, timed_out, output)


def with_ids(exit_code, *ids):
    return ran(exit_code, "".join(f"FAILED {i}\n" for i in ids))


PASSED = ran(0)


def test_pytest_ids():
    assert failing_ids("x\nFAILED tests/a.py::t1 - boom\nFAILED tests/a.py::t2\n") == (
        "tests/a.py::t1",
        "tests/a.py::t2",
    )


def test_go_cargo_vitest_jest_ids():
    assert failing_ids("--- FAIL: TestQueue (0.01s)") == ("TestQueue",)
    assert failing_ids("    --- FAIL: TestQueue/sub (0.00s)") == ("TestQueue/sub",)
    assert failing_ids("test queue::locked ... FAILED") == ("queue::locked",)
    assert failing_ids(" FAIL  src/a.test.ts > queue > 409") == (
        "src/a.test.ts > queue > 409",
    )
    assert failing_ids("   \u00d7 queue returns 409 12ms") == ("queue returns 409",)
    assert failing_ids("  \u25cf Queue \u203a returns 409") == (
        "Queue \u203a returns 409",
    )


def test_no_format_is_none():
    assert failing_ids("make: *** [all] Error 2") is None
    assert failing_ids("") is None


def test_ids_deduplicated_in_order():
    assert failing_ids("FAILED b\nFAILED a\nFAILED b\n") == ("b", "a")


def test_ids_capped_and_cleaned():
    many = "".join(f"FAILED t{i}\n" for i in range(500))
    ids = failing_ids(many)
    assert ids is not None and len(ids) == 50 and ids[0] == "t0"
    assert failing_ids("FAILED " + "x" * 300) == ("x" * 200,)
    assert failing_ids("FAILED a\x00b") == ("ab",)


def test_side_ran_reads_env_and_ids():
    s = ran(127, "sh: pytest: command not found")
    assert s.env_cause == "missing_tool" and s.ids is None and not s.passed
    assert ran(1, "FAILED a\n").ids == ("a",)
    assert PASSED.passed
    assert not ran(0, timed_out=True).passed
    n = Side.not_run()
    assert n.could_not_run and not n.passed


def test_inherited_same_exit():
    assert classify(ran(1), ran(1), None).cls == "inherited"


def test_inherited_ids_subset():
    c = classify(with_ids(1, "a"), with_ids(1, "a", "b"), None)
    assert c.cls == "inherited"
    assert c.shared_ids == ("a",)
    assert c.new_ids == ()


def test_regression_new_ids():
    c = classify(with_ids(1, "a", "c"), with_ids(1, "a"), None)
    assert c.cls == "regression"
    assert c.new_ids == ("c",)
    assert c.shared_ids == ("a",)


def test_regression_other_exit():
    assert classify(ran(1), ran(2), None).cls == "regression"


def test_regression_confirmed():
    assert needs_confirm(PASSED)
    assert classify(ran(1), PASSED, ran(1)).cls == "regression"


def test_flaky():
    assert classify(ran(1), PASSED, PASSED).cls == "flaky"


def test_timeout_head_base_passes():
    head = ran(None, timed_out=True)
    assert needs_confirm(PASSED)
    assert classify(head, PASSED, ran(None, timed_out=True)).cls == "regression"


def test_both_timeouts_inherited():
    head = ran(None, timed_out=True)
    base = ran(None, timed_out=True)
    assert not needs_confirm(base)
    assert classify(head, base, None).cls == "inherited"


def test_broken():
    assert classify(ran(1), Side.not_run(), None).cls == "broken"
    assert classify(ran(127), ran(127), None).cls == "broken"
    # Only the head is an environment failure: the base fails differently.
    assert classify(ran(127), ran(1), None).cls == "regression"


def test_no_base_unclassified():
    assert classify(ran(1), None, None).cls == "unclassified"


def test_confirm_missing_raises():
    with pytest.raises(ValueError):
        classify(ran(1), PASSED, None)


def spec(argv=("uv", "run", "pytest"), cwd=".", timeout=600, name="test"):
    return CommandSpec(
        name=name, argv=argv, cwd=cwd, timeout=timeout, required=True, network=False
    )


def test_cmd_digest_stable():
    assert cmd_digest(spec()) == cmd_digest(spec(name="other"))
    assert cmd_digest(spec()).startswith("sha256:")
    assert cmd_digest(spec()) != cmd_digest(spec(argv=("pytest",)))
    assert cmd_digest(spec()) != cmd_digest(spec(timeout=60))
    assert cmd_digest(spec()) != cmd_digest(spec(cwd="sub"))
