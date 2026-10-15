"""P2e Task 8 fix round 1 (Ruling R9): a failed tool shows on its `run.tool` row.

Ways it can fail, written first:
1. the row carries no id, so a result cannot find it;
2. a result with is_error copies onto a different row, or onto nothing;
3. a success (or a result that names no row) marks a row failed;
4. the served page lacks the flag the client reads.
"""

from dataclasses import asdict

from switchboard.core.models import Event
from switchboard.steps import mark_failed_tools, step_dict


def ev(id: int, kind: str, **data) -> Event:
    return Event(id, "2026-10-14T00:00:00Z", "run", "r_1", kind, data)


def tool(id: int, tool_id: str) -> Event:
    return ev(id, "run.tool", tool="Bash", summary="make", tool_id=tool_id)


def result(id: int, tool_id: str, is_error: bool) -> Event:
    return ev(id, "run.runtime.tool_result", tool_id=tool_id, is_error=is_error)


def test_a_failed_result_marks_only_its_own_row() -> None:
    events = [tool(1, "a"), tool(2, "b"), result(3, "b", True), result(4, "a", False)]
    out = mark_failed_tools(events)
    assert [e.data.get("is_error") for e in out if e.kind == "run.tool"] == [None, True]
    assert events[1].data.get("is_error") is None  # the input is not changed


def test_no_failure_returns_the_events_as_they_were() -> None:
    events = [tool(1, "a"), result(2, "a", False)]
    assert mark_failed_tools(events) is events


def test_a_result_for_a_row_on_another_page_marks_nothing() -> None:
    events = [tool(1, "a"), result(2, "zzz", True)]
    assert mark_failed_tools(events) == events


def test_a_row_without_an_id_is_never_marked() -> None:
    bare = ev(1, "run.tool", tool="Bash", summary="make")
    assert mark_failed_tools([bare, result(2, "", True)]) == [bare, result(2, "", True)]


def test_the_served_row_carries_the_flag_and_the_result_is_a_hidden_step() -> None:
    out = mark_failed_tools([tool(1, "a"), result(2, "a", True)])
    served = asdict(out[0])
    assert served["data"]["is_error"] is True
    assert step_dict(out[1])["kind"] == "hidden"  # type: ignore[index]
