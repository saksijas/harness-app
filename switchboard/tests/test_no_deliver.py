"""031 Task 14 (W8): B replaces Deliver. No code path starts a Deliver
workflow, the orchestrator's Deliver-only tools are gone, and the old rows
still load as history.

Ways this could fail, written down before the code:
1. a Deliver recipe or entry point survives under its old name (an import,
   a call, a tool name in a schema, a policy set, the prompt or the
   dashboard's tool lines), so something can still start one;
2. a tool the operator still needs (push_branch, open_pr, add_repo, the
   GitHub reads, stack reviews, pause and resume...) is removed with them;
3. Core still writes a new `deliver` task (a caller nobody ported);
4. a database from before the upgrade no longer opens, its Deliver tasks
   are missing from the task and workflow APIs, or the engine picks one
   up and starts a step on it.
"""

import ast
import re
from pathlib import Path

import pytest

from switchboard.core.models import WORKFLOW_KINDS, WORKFLOW_KINDS_STARTABLE
from switchboard.orchestrator import policy
from switchboard.orchestrator import tools as orch_tools
from switchboard.workflow import kinds as wkinds
from switchboard.workflow import records as wrecords
from tests.e2e.compose_harness import ComposeWorld
from tests.e2e.deliver_history import history_db, seed_delivery

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "switchboard"
TOOLS_TS = ROOT / "web-ui" / "src" / "components" / "orchestratorTools.ts"
PROMPT = SRC / "orchestrator" / "prompt.py"

REMOVED_TOOLS = (
    "create_delivery",
    "deliver_linear_issue",
    "deliver_github_issue",
    "amend_delivery",
)
# Every Deliver-only name: none may be referenced in src/ at all.
GONE = (*REMOVED_TOOLS, "plan_gate", "admit_delivery", "start_delivery",
        "steer_interrupt", "deliver_steer")  # fmt: skip
# `plan_gate` is also the step kind of Deliver's old rows: the modules that
# read history (the records' step kinds, the shipped deliver/1 graph, the
# task stage and its labels, the report's gate kinds) may still hold the
# string, never call or define anything by that name.
HISTORY_READERS = {
    "workflow/records.py",
    "workflow/graph/spec.py",
    "web/task_stage.py",
    "web/models.py",
    "web/cards.py",
    "web/home_api.py",
    "report/model.py",
    "core/progress.py",
}
DEFS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
KEPT_TOOLS = (
    "push_branch", "open_pr", "add_repo", "host_command", "restart_daemon",
    "trust_git_config", "integrations_status", "github_read", "github_prs",
    "watch_pr", "pr_watch_status", "create_stack_review", "rerun_stack_review",
    "pause_delivery", "resume_delivery",
    "retry_task", "resume_task", "start_over_task",  # 050 Task 9
    "read_task_notes", "progress",
    "change_config", "propose_grant", "open_task",
)  # fmt: skip


def references(root: Path, names: set[str]) -> list[str]:
    """Every identifier (a name, an attribute, a def or class, an import, a
    keyword) and every string literal in `root`'s modules that is one of
    `names`, as `path:line name`; `plan_gate` literals of HISTORY_READERS
    are left out."""
    found = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        for node in ast.walk(ast.parse(path.read_text())):
            name = None
            literal = False
            if isinstance(node, ast.Name):
                name = node.id
            elif isinstance(node, ast.Attribute):
                name = node.attr
            elif isinstance(node, DEFS):
                name = node.name
            elif isinstance(node, ast.alias):
                name = node.name.rsplit(".", 1)[-1]
            elif isinstance(node, ast.keyword):
                name = node.arg
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                name, literal = node.value, True
            if name not in names:
                continue
            if literal and name == "plan_gate" and rel in HISTORY_READERS:
                continue
            found.append(f"{rel}:{getattr(node, 'lineno', 0)} {name}")
    return found


def test_no_deliver_recipe_remains():
    assert "deliver" not in WORKFLOW_KINDS_STARTABLE
    assert set(WORKFLOW_KINDS_STARTABLE) == {"manual", "review_stack", "composed"}
    assert "deliver" in WORKFLOW_KINDS  # old rows still load
    assert "pair" not in WORKFLOW_KINDS
    assert references(SRC, set(GONE)) == []
    with pytest.raises(wkinds.KindNotBuilt, match="replaced by composed tasks"):
        wkinds.kind_for(type("E", (), {"_kinds": {}})(), "deliver")


def test_removed_tools_are_not_served():
    sets = {
        "TOOL_NAMES": set(policy.TOOL_NAMES),
        "USER_WAKE_TOOLS": set(policy.USER_WAKE_TOOLS),
        "NON_USER_SESSION_TOOLS": set(policy.NON_USER_SESSION_TOOLS),
        "TASK_SESSION_TOOLS": set(policy.TASK_SESSION_TOOLS),
        "TASK_WAKE_TOOLS": set(policy.TASK_WAKE_TOOLS),
        "TOOL_SPECS": {name for name, _, _ in orch_tools.TOOL_SPECS},
    }
    prompt = PROMPT.read_text()
    tools_ts = TOOLS_TS.read_text()
    for name in REMOVED_TOOLS:
        for label, names in sets.items():
            assert name not in names, f"{name} in {label}"
        assert not hasattr(orch_tools.OrchestratorTools, name), name
        assert not re.search(rf"\b{name}\b", prompt), f"{name} in the prompt"
        assert not re.search(rf"\b{name}\b", tools_ts), f"{name} in the web UI"
    for name in KEPT_TOOLS:
        assert name in sets["TOOL_NAMES"] and name in sets["TOOL_SPECS"], name
        assert callable(getattr(orch_tools.OrchestratorTools, name, None)), name


def test_core_refuses_a_new_deliver_task(tmp_path):
    from switchboard.core.service import Core
    from switchboard.core.store import connect

    core = Core(connect(tmp_path / "s.db"))
    with pytest.raises(ValueError, match="Deliver was replaced by composed tasks"):
        core.create_task("x", "app", workflow="deliver", mode="deliver")
    with pytest.raises(ValueError, match="unknown workflow 'pair'"):
        core.create_task("x", "app", workflow="pair")
    assert core.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


def test_existing_deliver_rows_still_load(tmp_path, monkeypatch):
    w = ComposeWorld(tmp_path, monkeypatch)
    conn = history_db(w.state / "sb.db")
    done = seed_delivery(conn, 1, "delivered")
    conn.close()
    w.start()
    try:
        task_id, wf_id = done["task_id"], done["wf_id"]
        r = w.api("GET", f"/api/tasks/{task_id}")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["workflow"] == "deliver" and body["status"] == "done"
        assert body["delivery"]["status"] == "delivered"
        assert [s["kind"] for s in body["delivery"]["steps"]] == ["plan", "publish"]
        r = w.api("GET", f"/api/workflows/{wf_id}")
        assert r.status_code == 200, r.text
        got = r.json()
        assert got["status"] == "delivered" and got["latest_plan_id"]
        out = w.api("GET", f"/api/workflows/{wf_id}/outputs/{got['latest_plan_id']}")
        assert out.status_code == 200 and out.json()["text"].startswith("# Plan")
        assert any(t["id"] == task_id for t in w.api("GET", "/api/tasks").json())

        # an open one would wait, never start a step: advance does nothing
        def reopen() -> None:
            with w.core.tx():
                w.core.conn.execute(
                    "UPDATE workflows SET status = 'active' WHERE id = ?", (wf_id,)
                )
                w.core.conn.execute(
                    "UPDATE tasks SET status = 'active' WHERE id = ?", (task_id,)
                )

        before = w.rows("SELECT id FROM workflow_steps ORDER BY rowid")
        w.call(reopen)
        w.call(w.engine.advance, wf_id)
        w.settle()
        assert w.rows("SELECT id FROM workflow_steps ORDER BY rowid") == before
        assert w.rows("SELECT id FROM runs") == []
        why = w.call(w.engine.waiting_reason, wf_id)
        assert why is not None and "replaced by composed tasks" in why
        view = w.call(wrecords.load_view, w.core, wf_id)
        assert view.workflow.kind == "deliver"
    finally:
        w.stop()
