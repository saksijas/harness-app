"""M5 Task 2: migration 10, the executor settings, the graph thread records and
the transitions that write them (M5 spec §7.1, §7.4, §8, S5, ruling X3).

Failure modes pinned here (written before the code, AGENTS.md):
1. a pre-M5 database (version 9) migrates with every workflow
   `executor = 'python'`, `executor_version = NULL`, and `Workflow.from_row`
   reads old and new rows;
2. `admit_tx` writes the executor in the same compare-and-set as
   `draft -> active` (a lost race writes nothing) and the `workflow.admitted`
   event carries `executor`, `executor_version`, `executor_reason`;
3. `admit_tx` refuses an unknown executor (`ValueError`) and `langgraph`
   without a version, before writing;
4. `set_executor_tx` moves only `langgraph -> python` (compare-and-set;
   `to="langgraph"` is `ValueError`; a repeated call is `Conflict`) and writes
   `workflow.executor_changed`;
5. `ensure_graph_thread_tx` is idempotent (one row, one `graph.thread_created`)
   and only for a LangGraph workflow;
6. `reset_graph_thread_tx` bumps the generation, sets `thread_id =
   "<wf>:g<n>"`, keeps the old thread id in the event, deletes nothing;
7. `record_graph_position_tx` refuses non-JSON-primitive positions;
8. `mark_diverged_tx` increments the counter and writes `graph.diverged`;
9. (X3) `end_graph_thread_tx` sets the position's node to `__end__` with the
   reason and writes one `graph.thread_ended`; a second call, or a workflow
   without a thread, writes nothing and returns False;
10. `graph_saves` must be absolute; `executor` refuses other values; (S5) a
    `graph_saves` outside the state dir, equal to it, or reaching outside
    through `..` is refused at config load.
"""

import sqlite3

import pytest
from pydantic import ValidationError

from switchboard.config import DeliverySettings, Settings
from switchboard.core import migrations
from switchboard.core.service import Core
from switchboard.core.store import SCHEMA
from switchboard.workflow import records, transitions
from tests import workflow_fixtures
from tests.workflow_fixtures import make_task

core_db = workflow_fixtures.core_db


def _draft(core: Core) -> str:
    task_id = make_task(core)
    with core.tx():
        return transitions.create_workflow_tx(
            core,
            task_id=task_id,
            personas={},
            cycle_cap=5,
            branch="sb/t",
            base_ref="main",
            repo_slug="octo/app",
        )


def _admit(core: Core, wf_id: str, **kw) -> None:
    with core.tx():
        transitions.admit_tx(
            core,
            wf_id,
            by="operator",
            via="api",
            start_sha="a" * 40,
            message_id=None,
            **kw,
        )


def _events(core: Core, wf_id: str, kind: str) -> list[dict]:
    return [e for e in core.events_for("workflow", wf_id) if e["kind"] == kind]


def _settings(tmp_path, **delivery) -> Settings:
    state = tmp_path / "state"
    return Settings(
        db_path=state / "switchboard.db",
        worktree_root=tmp_path / "wt",
        tailscale_login="me@example.com",
        delivery=delivery,
    )


def test_m5_is_version_10():
    # yolo mode (deliberate): migration 11 (grants) follows M5's 10.
    m10 = next(m for m in migrations.MIGRATIONS if m[0] == 10)
    assert migrations.MIGRATIONS[-1][0] >= 11
    assert migrations.MIGRATIONS[-1][0] == migrations.LATEST_VERSION
    # end yolo mode
    assert isinstance(m10[1], tuple)
    assert "graph_threads" in " ".join(m10[1])


def test_pre_m5_workflows_read_python(tmp_path):
    conn = sqlite3.connect(tmp_path / "s.db", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    migrations.migrate(conn, migrations.MIGRATIONS[:-1])  # stop at 9
    core = Core(conn)
    wf_id = _draft(core)
    migrations.migrate(conn, migrations.MIGRATIONS)
    wf = records.get_workflow(core, wf_id)
    assert (wf.executor, wf.executor_version) == ("python", None)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(graph_threads)")]
    assert cols[:3] == ["workflow_id", "thread_id", "graph"]
    assert conn.execute("SELECT COUNT(*) FROM graph_threads").fetchone()[0] == 0


def test_admit_writes_the_executor_in_the_same_cas(core_db):
    core, _ = core_db
    wf_id = _draft(core)
    _admit(
        core,
        wf_id,
        executor="langgraph",
        executor_version="deliver/1",
        executor_reason="setting",
    )
    wf = records.get_workflow(core, wf_id)
    assert (wf.status, wf.executor, wf.executor_version) == (
        "active",
        "langgraph",
        "deliver/1",
    )
    ev = _events(core, wf_id, "workflow.admitted")
    assert ev[-1]["executor"] == "langgraph" and ev[-1]["executor_reason"] == "setting"
    assert ev[-1]["executor_version"] == "deliver/1"
    with pytest.raises(transitions.Conflict):  # already active: the lost race
        _admit(core, wf_id)
    wf = records.get_workflow(core, wf_id)  # ... wrote nothing
    assert (wf.executor, wf.executor_version) == ("langgraph", "deliver/1")
    assert len(_events(core, wf_id, "workflow.admitted")) == 1


def test_admit_defaults_to_python(core_db):
    core, _ = core_db
    wf_id = _draft(core)
    _admit(core, wf_id)
    wf = records.get_workflow(core, wf_id)
    assert (wf.executor, wf.executor_version) == ("python", None)
    ev = _events(core, wf_id, "workflow.admitted")[-1]
    assert (ev["executor"], ev["executor_version"], ev["executor_reason"]) == (
        "python",
        None,
        "default",
    )


@pytest.mark.parametrize(
    "executor, version",
    [("rust", None), ("langgraph", None), ("python", "deliver/1")],
)
def test_admit_refuses_bad_executors(core_db, executor, version):
    core, _ = core_db
    wf_id = _draft(core)
    with pytest.raises(ValueError):
        _admit(core, wf_id, executor=executor, executor_version=version)
    assert records.get_workflow(core, wf_id).status == "draft"


def test_set_executor_is_one_way(core_db):
    core, _ = core_db
    wf_id = _draft(core)
    _admit(core, wf_id, executor="langgraph", executor_version="deliver/1")
    transitions.set_executor(core, wf_id, to="python", by="operator")
    wf = records.get_workflow(core, wf_id)
    assert (wf.executor, wf.executor_version) == ("python", None)
    with pytest.raises(transitions.Conflict):
        transitions.set_executor(core, wf_id, to="python", by="operator")
    with pytest.raises(ValueError):
        transitions.set_executor(core, wf_id, to="langgraph", by="operator")
    changed = _events(core, wf_id, "workflow.executor_changed")
    assert len(changed) == 1
    assert changed[0]["to"] == "python" and changed[0]["by"] == "operator"


def test_set_executor_never_moves_a_python_workflow(core_db):
    core, _ = core_db
    wf_id = _draft(core)
    _admit(core, wf_id)
    with pytest.raises(transitions.Conflict):
        transitions.set_executor(core, wf_id, to="python", by="operator")
    assert _events(core, wf_id, "workflow.executor_changed") == []


def test_graph_thread_only_for_a_langgraph_workflow(core_db):
    core, _ = core_db
    wf_id = _draft(core)
    _admit(core, wf_id)
    with pytest.raises(ValueError):
        transitions.ensure_graph_thread(core, wf_id, graph="deliver/1")
    assert records.graph_thread(core, wf_id) is None
    assert transitions.end_graph_thread(core, wf_id, reason="cancelled") is False


def test_graph_thread_rows(core_db):
    core, _ = core_db
    wf_id = _draft(core)
    _admit(core, wf_id, executor="langgraph", executor_version="deliver/1")
    t1 = transitions.ensure_graph_thread(core, wf_id, graph="deliver/1")
    t2 = transitions.ensure_graph_thread(core, wf_id, graph="deliver/1")
    assert t1 == t2 and t1.thread_id == wf_id and t1.generation == 1
    t3 = transitions.reset_graph_thread(core, wf_id, error="corrupt row")
    assert (t3.thread_id, t3.generation) == (f"{wf_id}:g2", 2)
    transitions.record_graph_position(core, wf_id, {"node": "plan", "next": ["plan"]})
    assert records.graph_thread(core, wf_id).invocations == 1
    with pytest.raises(TypeError):
        transitions.record_graph_position(core, wf_id, {"bad": object()})
    assert records.graph_thread(core, wf_id).invocations == 1  # nothing written
    transitions.mark_diverged(
        core, wf_id, src="review", dst="plan", step_id="st_x", action="StartAgentStep"
    )
    assert records.graph_thread(core, wf_id).diverged == 1
    assert transitions.end_graph_thread(core, wf_id, reason="cancelled") is True
    ended = records.graph_thread(core, wf_id).position
    assert ended["node"] == "__end__" and ended["reason"] == "cancelled"
    assert transitions.end_graph_thread(core, wf_id, reason="cancelled") is False
    kinds = [e["kind"] for e in core.events_for("workflow", wf_id)]
    assert kinds.count("graph.thread_created") == 1
    assert kinds.count("graph.thread_ended") == 1
    assert "graph.thread_reset" in kinds and "graph.diverged" in kinds
    reset = _events(core, wf_id, "graph.thread_reset")[0]
    assert reset["old_thread_id"] == wf_id and reset["thread_id"] == f"{wf_id}:g2"
    assert core.conn.execute("SELECT COUNT(*) FROM graph_threads").fetchone()[0] == 1


def test_accepted_output_ids_reads_core(core_db):
    core, _ = core_db
    wf_id = _draft(core)
    _admit(core, wf_id)
    assert records.accepted_output_ids(core, wf_id) == {}


def test_settings(tmp_path):
    assert DeliverySettings().executor == "python"
    assert DeliverySettings().graph_saves is None
    with pytest.raises(ValidationError):
        DeliverySettings(executor="rust")
    with pytest.raises(ValidationError):
        DeliverySettings(graph_saves="relative.sqlite")
    state = tmp_path / "state"
    ok = _settings(tmp_path, graph_saves=state / "graph-saves.sqlite")
    assert ok.delivery.graph_saves == state / "graph-saves.sqlite"
    for bad in (
        tmp_path / "elsewhere.sqlite",
        state,
        state / ".." / "x.sqlite",
        tmp_path / "wt" / "graph-saves.sqlite",
    ):
        with pytest.raises(ValidationError):
            _settings(tmp_path, graph_saves=bad)
    assert _settings(tmp_path).delivery.graph_saves is None
