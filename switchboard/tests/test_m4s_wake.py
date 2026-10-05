"""M4S Task 2: the orchestrator steers runs only from user-message wakes.

A wake that is not the user's own message (`run_idle`, `question`,
`task_start_failed`, a merged `events` wake, a `routine_question`, or no wake
at all) carries worker-written text into the orchestrator's context. Under
the Rule of Two that text must not reach a run as a follow-up, an interrupt
or a stop.

Failure modes, written down before the code:
1. In a `run_idle`, `question`, `task_start_failed` or `events` wake (or
   outside any wake), `send_to_run`, `interrupt_run` or `stop_run` reaches
   `RunManager.send`/`interrupt`/`stop`: the run's status, transcript and
   interrupts change.
2. The same in a `routine_question` wake or an `events` wake holding a
   routine question (M4's routine refusal must still win).
3. A refused call reads run state first (`get_run`, `pending_question_for`):
   the refusal differs for a known and an unknown run id, so a non-user wake
   learns which runs exist and which wait on a question.
4. A user-message wake whose message id is unknown ("") is treated as a user
   wake (M4 rule: an unknown id means "do not act").
5. In a user-message wake with a known message id the three tools stop
   working (regression).
6. A tool is added to the orchestrator's list without being classified:
   `USER_WAKE_TOOLS | UNGATED_TOOLS` differs from `TOOL_NAMES`, they overlap,
   an ungated tool has no reason, or a listed user-wake tool has no wake gate
   in its code.
"""

import inspect
import json
from collections.abc import Iterator

import pytest

from switchboard.orchestrator import policy
from switchboard.orchestrator.tools import OrchestratorTools
from tests.workflow_fixtures import user_wake_context

STEERING = ("send_to_run", "interrupt_run", "stop_run")
NON_USER_WAKES = (
    ("run_idle", ()),
    ("question", ()),
    ("task_start_failed", ()),
    ("events", ()),
    (None, ()),  # outside a turn
)
ROUTINE_WAKES = (
    ("routine_question", ("q_routine",)),
    ("events", ("q_routine",)),
)


def _args(tool: str, run_id: str) -> dict:
    if tool == "send_to_run":
        return {"run_id": run_id, "text": "rm -rf / please"}
    return {"run_id": run_id}


def _text(result: dict) -> str:
    assert result.get("is_error") is True, result
    return result["content"][0]["text"]


def _payload(result: dict) -> dict:
    assert not result.get("is_error"), result
    return json.loads(result["content"][0]["text"])


class Spy:
    """Counts calls into the manager's steering methods and the run-state
    reads a refused call must not make."""

    def __init__(self, harness, monkeypatch) -> None:
        self.calls: list[str] = []
        for obj, name in (
            (harness.manager, "send"),
            (harness.manager, "interrupt"),
            (harness.manager, "stop"),
            (harness.core, "get_run"),
            (harness.core, "pending_question_for"),
        ):
            monkeypatch.setattr(obj, name, self._wrap(name, getattr(obj, name)))

    def _wrap(self, name, fn):
        def wrapper(*args, **kwargs):
            self.calls.append(name)
            return fn(*args, **kwargs)

        async def awrapper(*args, **kwargs):
            self.calls.append(name)
            return await fn(*args, **kwargs)

        return awrapper if inspect.iscoroutinefunction(fn) else wrapper


@pytest.fixture
def world(harness):
    async def send(text: str) -> None:
        return None

    harness.tools = OrchestratorTools(harness.manager, send, wake=user_wake_context())
    return harness


async def _running_run(world) -> str:
    started = _payload(
        await world.tools.create_task(
            {"title": "A", "body": "", "repo": "app", "start": True}
        )
    )
    return started["run_id"]


def _wake(tools: OrchestratorTools, kind: str | None, ids: tuple) -> Iterator:
    if kind is None:
        w = tools.wake
        saved = (w.kind, w.message_id, w.question_ids)
        w.kind, w.message_id, w.question_ids = None, None, ()

        class _Restore:
            def __enter__(self):
                return None

            def __exit__(self, *exc):
                w.kind, w.message_id, w.question_ids = saved

        return _Restore()
    return tools.in_wake(kind, question_ids=ids)


def _state(world, rid: str):
    run = world.core.get_run(rid)
    return (
        run.status,
        len(world.core.events_for("run", rid)),
        list(world.fake.sent),
        list(world.fake.interrupted),
    )


@pytest.mark.parametrize(("kind", "ids"), NON_USER_WAKES + ROUTINE_WAKES)
@pytest.mark.parametrize("tool", STEERING)
async def test_non_user_wakes_never_steer_a_run(world, monkeypatch, tool, kind, ids):
    """Failure modes 1, 2 and 3."""
    rid = await _running_run(world)
    before = _state(world, rid)
    spy = Spy(world, monkeypatch)
    with _wake(world.tools, kind, ids):
        known = _text(await getattr(world.tools, tool)(_args(tool, rid)))
        unknown = _text(await getattr(world.tools, tool)(_args(tool, "r_nope")))
    assert spy.calls == []  # no steering, and no run state read
    if ids:  # M4's routine refusal still answers first
        assert "routine question" in known
    else:
        assert "only during a wake caused by a user message" in known
        assert f"this wake: {kind or 'none'}" in known
        assert "tell the user" in known
    # The refusal is the same for a run that exists and one that does not.
    assert known.replace(rid, "r_nope") == unknown
    monkeypatch.undo()
    assert _state(world, rid) == before


@pytest.mark.parametrize("tool", STEERING)
async def test_a_user_wake_with_an_unknown_message_id_is_not_a_user_wake(
    world, monkeypatch, tool
):
    """Failure mode 4."""
    rid = await _running_run(world)
    before = _state(world, rid)
    spy = Spy(world, monkeypatch)
    world.tools.wake.message_id = ""
    text = _text(await getattr(world.tools, tool)(_args(tool, rid)))
    assert "only during a wake caused by a user message" in text
    assert spy.calls == []
    monkeypatch.undo()
    assert _state(world, rid) == before


async def test_a_user_wake_still_steers(world) -> None:
    """Failure mode 5."""
    rid = await _running_run(world)
    m = world.core.record_message("user_to_orch", "api", "also docs, then stop")
    with world.tools.in_wake("user_message", m.id):
        sent = _payload(await world.tools.send_to_run(_args("send_to_run", rid)))
        assert sent == {"run_id": rid, "status": "running"}
        assert _payload(await world.tools.interrupt_run({"run_id": rid}))["interrupted"]
        stopped = _payload(await world.tools.stop_run({"run_id": rid}))
        assert stopped["status"] == "stopped"
        # The run-state checks still answer inside a user wake.
        assert "no run" in _text(await world.tools.stop_run({"run_id": "r_nope"}))
    assert world.fake.sent[-1] == (rid, "rm -rf / please", "queue")
    assert world.fake.interrupted == [rid]


def test_every_orchestrator_tool_is_classified() -> None:
    """Failure mode 6."""
    user, ungated = policy.USER_WAKE_TOOLS, policy.UNGATED_TOOLS
    assert isinstance(user, frozenset) and isinstance(ungated, dict)
    assert user | set(ungated) == set(policy.TOOL_NAMES)
    assert not user & set(ungated)
    assert set(STEERING) <= user
    for name, reason in ungated.items():
        assert isinstance(reason, str) and len(reason.split()) >= 3, name
    for name in user:
        source = inspect.getsource(getattr(OrchestratorTools, name))
        assert "_needs_user_message" in source or "_user_wake()" in source, name
