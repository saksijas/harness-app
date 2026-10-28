"""The graph specs and the ids-only graph state (M5 spec §2.4-§2.6, Task 7).

Failure modes (written before the code; each is pinned by a test below):
1. ``DELIVER_V1``'s declared edges drift from M4's ``RECIPE``: an edit of
   ``engine.RECIPE`` without a new graph version must fail here;
2. ``STACK_V1`` misses a transition ``StackKind``'s recipe makes
   (``verdicts.next_step``) for a stack of 1-8 PRs, or declares one it never
   makes;
3. importing ``spec`` or ``state`` imports LangGraph (``executors.current_graph``
   reads ``spec.CURRENT`` in a daemon where LangGraph may be absent);
4. ``check_primitive`` lets a non-primitive value (an object, a tuple, a set,
   bytes, a non-string key) into a graph save;
5. ``node_for`` maps an action class of ``decide`` or of M4b's kinds to the
   wrong node: ``TaskClosed`` must be ``close`` (X4), a terminal workflow's
   ``Wait`` must be ``END`` (X3), an unknown or foreign step kind is a bug
   (``ValueError``), never a silent route;
6. the wait key misses a field Core can change while a workflow waits (so a
   changed wait would look the same), or the hold key is not stable for one
   fingerprint;
7. ``initial_state``, ``refs`` or ``position_from`` produce anything but JSON
   primitives, or read a decision out of graph state.
"""

import itertools
import subprocess
import sys
from types import SimpleNamespace

import pytest

from switchboard.core.service import Core
from switchboard.workflow import records, transitions
from switchboard.workflow.engine import (
    Finish,
    RaiseFailure,
    RaiseGate,
    ReadOutput,
    RunCoreStep,
    StartAgentStep,
    StepRunEnded,
    TaskClosed,
    Wait,
)
from switchboard.workflow.graph import state as st
from switchboard.workflow.graph.spec import (
    CURRENT,
    DELIVER_V1,
    END,
    GRAPHS,
    RETIRED,  # 031 Task 14
    SPECIAL,
    STACK_V1,
    START,
)
from switchboard.workflow.stack import verdicts
from tests import workflow_fixtures
from tests.workflow_fixtures import make_task

core_db = workflow_fixtures.core_db


# --- helpers ---


def _workflow(core: Core, kind: str = "deliver") -> str:
    task_id = make_task(core, workflow=kind)
    with core.tx():
        return transitions.create_workflow_tx(
            core,
            task_id=task_id,
            personas={},
            cycle_cap=5,
            branch="sb/t",
            base_ref="main",
            repo_slug="octo/app",
            kind=kind,
        )


def _admit(core: Core, wf_id: str, *, graph: str, **kw) -> str:
    with core.tx():
        first = transitions.admit_tx(
            core,
            wf_id,
            by="operator",
            via="api",
            start_sha="a" * 40,
            message_id=None,
            executor="langgraph",
            executor_version=graph,
            executor_reason="setting",
            **kw,
        )
        transitions.ensure_graph_thread_tx(core, wf_id, graph=graph)
    return first


def _every_deliver_kind(core: Core) -> tuple[str, dict[str, str]]:
    """A delivery whose steps cover every deliver kind (publish left open)."""
    wf = _workflow(core)
    sid = _admit(core, wf, graph="deliver/1")
    ids = {"plan": sid}
    kinds = DELIVER_V1.phase_nodes
    for prev, nxt in itertools.pairwise(kinds):
        ids[nxt] = transitions.close_and_next(core, ids[prev], "succeeded", nxt)
    return wf, ids


def _every_stack_kind(core: Core) -> tuple[str, dict[str, str]]:
    wf = _workflow(core, "review_stack")
    gate = _admit(
        core,
        wf,
        graph="review_stack/1",
        first_step="stack_gate",
        first_input={"snapshot_id": "ss_1", "count": 2},
    )
    pr = transitions.close_and_next(core, gate, "succeeded", "review_pr")
    combined = transitions.close_and_next(core, pr, "succeeded", "review_combined")
    return wf, {"stack_gate": gate, "review_pr": pr, "review_combined": combined}


# --- 1, 2: the specs are the recipes ---


# 031 Task 14: M4's RECIPE went with Deliver; deliver/1 is a shipped spec,
# kept unchanged for pinned history, and no admission gets it.
def test_deliver_v1_is_kept_for_history_and_never_current():
    assert set(DELIVER_V1.phase_nodes) == set(records.STEP_KINDS[:7])
    assert DELIVER_V1.name == "deliver/1"
    assert RETIRED == {"deliver": "deliver/1"} and "deliver" not in CURRENT


def test_stack_v1_covers_every_transition_of_the_stack_recipe():
    made: dict[str, set[str]] = {}
    for count in range(1, 9):
        made.setdefault("stack_gate", set()).add(
            verdicts.next_step("stack_gate", {"count": count})[0]
        )
        for position in range(1, count + 1):
            nxt = verdicts.next_step(
                "review_pr", {"count": count, "position": position}
            )
            made.setdefault("review_pr", set())
            if nxt is None:
                assert STACK_V1.allowed("review_pr", "finish")
            else:
                made["review_pr"].add(nxt[0])
        assert verdicts.next_step("review_combined", {"count": count}) is None
        made.setdefault("review_combined", set())
    assert {k: frozenset(v) for k, v in made.items()} == dict(STACK_V1.edges)
    assert STACK_V1.allowed("review_combined", "finish")


def test_the_tables_name_the_shipped_graphs_and_specials_are_nodes():
    assert GRAPHS == {"deliver/1": DELIVER_V1, "review_stack/1": STACK_V1}
    assert CURRENT == {"review_stack": "review_stack/1"}  # 031 Task 14
    assert SPECIAL == ("await_outcome", "failure", "finish", "close")
    for spec in GRAPHS.values():
        assert spec.nodes == (*spec.phase_nodes, *SPECIAL)
        assert set(spec.phase_nodes) <= set(records.STEP_KINDS)
        # START and await_outcome may reach any node; every node may reach
        # itself, the specials and END; a phase node only its declared edges.
        for node in spec.nodes:
            assert spec.allowed(START, node) and spec.allowed("await_outcome", node)
            assert spec.allowed(node, node) and spec.allowed(node, END)
    assert not DELIVER_V1.allowed("plan", "build")
    assert not STACK_V1.allowed("stack_gate", "review_combined")


# --- 3: no LangGraph import ---


def test_spec_and_state_import_no_langgraph():
    code = (
        "import sys\n"
        "import switchboard.workflow.graph.spec, switchboard.workflow.graph.state\n"
        "from switchboard.workflow import executors\n"
        "assert executors.current_graph('review_stack') == 'review_stack/1'\n"
        "bad = sorted(m for m in sys.modules\n"
        "             if m.startswith(('langgraph', 'langchain')))\n"
        "assert not bad, bad\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True, timeout=60)


# --- 4: primitives only ---


@pytest.mark.parametrize(
    "bad",
    [
        {"x": (1, 2)},
        {"x": {1, 2}},
        {"x": b"raw"},
        {"x": object()},
        {"x": {1: "int key"}},
        {"x": [{"deep": SimpleNamespace(a=1)}]},
        {"x": StartAgentStep("st_1")},
    ],
)
def test_check_primitive_refuses_non_primitives(bad):
    with pytest.raises(TypeError):
        st.check_primitive(bad)


def test_check_primitive_returns_a_primitive_update_unchanged():
    ok = {"a": None, "b": "s", "c": 1, "d": 1.5, "e": True, "f": [1, {"g": ["h"]}]}
    assert st.check_primitive(ok) is ok


# --- 5: node_for ---


def test_node_for_maps_every_deliver_action(core_db):
    core, _ = core_db
    wf, ids = _every_deliver_kind(core)
    view = records.load_view(core, wf)
    cases = {
        StartAgentStep(ids["plan"]): "plan",
        RaiseGate(ids["plan_gate"]): "plan_gate",
        ReadOutput(ids["build"]): "build",
        RunCoreStep(ids["freeze"], "freeze"): "freeze",
        RunCoreStep(ids["validate"], "validate"): "validate",
        StepRunEnded(ids["review"], "stopped"): "review",
        RunCoreStep(ids["publish"], "publish"): "publish",
        RaiseFailure(ids["build"]): "failure",
        Finish("delivered"): "finish",
        TaskClosed("done"): "close",  # X4
        Wait("agent working"): "await_outcome",
        Wait("no open step"): "await_outcome",
    }
    for action, node in cases.items():
        assert st.node_for(DELIVER_V1, view, action) == node, action


def test_node_for_maps_the_stack_kinds(core_db):
    core, _ = core_db
    wf, ids = _every_stack_kind(core)
    view = records.load_view(core, wf)
    assert st.node_for(STACK_V1, view, RaiseGate(ids["stack_gate"])) == "stack_gate"
    assert st.node_for(STACK_V1, view, StartAgentStep(ids["review_pr"])) == "review_pr"
    assert st.node_for(STACK_V1, view, ReadOutput(ids["review_combined"])) == (
        "review_combined"
    )
    assert st.node_for(STACK_V1, view, Finish("completed")) == "finish"
    # a stack step in a delivery graph (or the reverse) is a bug, never a route
    with pytest.raises(ValueError):
        st.node_for(DELIVER_V1, view, StartAgentStep(ids["review_pr"]))


@pytest.mark.parametrize("status", records.TERMINAL)
def test_a_terminal_workflows_wait_is_end(core_db, status):
    core, _ = core_db
    wf, _ids = _every_deliver_kind(core)
    transitions.set_status(core, wf, status)
    view = records.load_view(core, wf)
    assert st.node_for(DELIVER_V1, view, Wait(status)) == END  # X3


def test_node_for_refuses_a_step_not_in_the_view(core_db):
    core, _ = core_db
    wf, _ids = _every_deliver_kind(core)
    view = records.load_view(core, wf)
    with pytest.raises(ValueError):
        st.node_for(DELIVER_V1, view, StartAgentStep("st_missing"))


# --- 6: keys ---


def test_wait_key_names_every_row_a_wait_can_change(core_db):
    core, _ = core_db
    wf = _workflow(core)
    sid = _admit(core, wf, graph="deliver/1")
    view = records.load_view(core, wf)
    key = st.wait_key(view, Wait("agent working"))
    assert key == ["agent working", "active", sid, "pending", None, None, None]
    transitions.cas_step(core, sid, ("pending",), "running")
    moved = st.wait_key(records.load_view(core, wf), Wait("agent working"))
    assert moved != key
    payload = st.wait_payload(view, Wait("agent working"))
    assert payload == {
        "key": key,
        "reason": "agent working",
        "step_id": sid,
        "run_id": None,
        "question_id": None,
    }


def test_the_hold_key_is_the_fingerprints_stable_hash(core_db):
    core, _ = core_db
    wf = _workflow(core)
    sid = _admit(core, wf, graph="deliver/1")
    view = records.load_view(core, wf)
    mark = ("active", 0, (("st_1", "pending"),), None)
    h = st.mark_hash(mark)
    assert h == st.mark_hash(tuple(mark)) and len(h) == 16
    assert int(h, 16) >= 0 and h != st.mark_hash(("active", 1))
    hold = st.hold_payload(view, "in progress", h)
    assert hold["key"] == ["hold", h] and hold["reason"] == "in progress"
    assert hold["step_id"] == sid

    class Fp:
        def fingerprint(self, v):
            return mark

    assert st.current_key(Fp(), view, StartAgentStep(sid)) == ["hold", h]
    assert st.current_key(Fp(), view, Wait("capacity")) == st.wait_key(
        view, Wait("capacity")
    )


# --- 7: ids only ---


def test_initial_state_and_refs_are_ids_only(core_db):
    core, _ = core_db
    wf = _workflow(core)
    sid = _admit(core, wf, graph="deliver/1")
    view = records.load_view(core, wf)
    init = st.initial_state(view, DELIVER_V1)
    assert st.check_primitive(dict(init)) == {
        "workflow_id": wf,
        "task_id": view.task.id,
        "kind": "deliver",
        "recipe_version": view.workflow.version,
        "graph": "deliver/1",
        "step_id": sid,
        "step_kind": "plan",
        "run_id": None,
        "candidate_id": None,
        "outputs": {},
        "question_id": None,
        "last_node": START,
        "last_action": None,
    }
    refs = st.refs(core, view, last_node="plan", action=StartAgentStep(sid))
    assert st.check_primitive(refs)["last_action"] == f"StartAgentStep:{sid}"
    assert refs["step_id"] == sid and refs["step_kind"] == "plan"
    assert refs["last_node"] == "plan"
    assert set(refs) <= set(st.GraphState.__annotations__)
    done = st.refs(core, view, last_node="finish", action=Finish("delivered"))
    assert done["last_action"] == "Finish:delivered"


def test_position_from_a_snapshot():
    snap = SimpleNamespace(
        next=("await_outcome",),
        interrupts=(SimpleNamespace(value={"key": ["capacity"], "step_id": "st_1"}),),
        config={"configurable": {"thread_id": "wf_1", "checkpoint_id": "save-9"}},
        values={"step_id": "st_1", "workflow_id": "wf_1"},
        created_at="2026-10-06T10:00:00+00:00",
    )
    assert st.position_from(snap) == {
        "node": "await_outcome",
        "next": ["await_outcome"],
        "interrupt": {"key": ["capacity"], "step_id": "st_1"},
        "save_id": "save-9",
        "step_id": "st_1",
        "at": "2026-10-06T10:00:00+00:00",
    }
    ended = SimpleNamespace(
        next=(), interrupts=(), config=None, values={}, created_at=None
    )
    assert st.position_from(ended) == {
        "node": END,
        "next": [],
        "interrupt": None,
        "save_id": None,
        "step_id": None,
        "at": None,
    }
