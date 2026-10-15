"""The JSON API the dashboard reads (M2b).

Failure modes pinned here:
1. The overview omits waiting or failed runs, lists finished ones, shows the
   wrong "latest activity" line, or reads last_event_id after the lists (an
   event in between is never streamed).
2. Activity or conversation paging repeats or drops entries, or offers a
   "load older" cursor at the end (an endless button).
3. Queue reorder: cross-site requests reorder the queue (CSRF); an unknown,
   duplicate or non-queued id half-applies.
4. Queueing a task that is not a draft re-queues a running task.
5. Files: a run without a branch, or a git failure, is a 500 instead of a
   readable error; the account overview leaks config_dir.
6. Interrupt on an idle run calls into a closed session (500).
7. Untyped responses: the generated client sees `{[key: string]: unknown}`.
8. /api/me reports anything but the Tailscale login, claims sign-in is
   enabled (there is none: Tailscale is the only lock), or answers without
   the Tailscale header.
"""

from pathlib import Path

import anyio
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from switchboard.core import capacity
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.runtimes.fake import FakeRuntime
from switchboard.web.api import api_router
from tests.test_worktrees import make_repo

H = {"Tailscale-User-Login": "me@example.com"}


@pytest.fixture
def env(tmp_path, config):
    make_repo(config.repos[0].path)
    core = Core(connect(tmp_path / "db.sqlite"))
    capacity.sync_accounts(core, config.accounts)
    fake = FakeRuntime()
    manager = RunManager(core, config, {"claude": fake})
    fake.callbacks = manager
    app = FastAPI()
    app.include_router(api_router(manager), prefix="/api")
    return TestClient(app), core, manager, fake


def start(client, title="T") -> tuple[str, str]:
    r = client.post(
        "/api/tasks", headers=H, json={"title": title, "repo": "app", "start": True}
    )
    tid = r.json()["id"]
    return tid, client.get(f"/api/tasks/{tid}", headers=H).json()["runs"][0]["id"]


def test_overview_lists_open_runs_with_latest_activity(env):
    client, core, manager, fake = env
    _, running = start(client, "Running")
    _, waiting = start(client, "Waiting")
    anyio.run(fake.say, running, "Reading the code")
    anyio.run(fake.use_tool, running, "Bash", {"command": "uv run pytest"})
    q = core.raise_question(waiting, "permission", {"tool": "Bash"})
    draft = core.create_task("Later", "app")
    queued = client.post(
        "/api/tasks", headers=H, json={"title": "Next", "repo": "app", "queue": True}
    ).json()
    before = core.last_event_id()
    body = client.get("/api/overview", headers=H).json()
    assert body["last_event_id"] == before
    assert body["pending_questions"] == 1
    by_title = {r["title"]: r for r in body["runs"]}
    assert set(by_title) == {"Running", "Waiting"}
    assert by_title["Running"]["latest"]["kind"] == "run.tool"
    assert by_title["Running"]["latest"]["data"] == {
        "tool": "Bash", "summary": "uv run pytest"
    }  # fmt: skip
    assert by_title["Waiting"]["pending_question_id"] == q.id
    assert [t["id"] for t in body["queue"]] == [queued["id"]]
    assert [t["id"] for t in body["drafts"]] == [draft.id]
    anyio.run(manager.stop, running)
    after = client.get("/api/overview", headers=H).json()
    assert {r["title"] for r in after["runs"]} == {"Waiting"}  # stopped: gone


def test_activity_pages_backwards_to_the_end(env):
    client, core, _, fake = env
    _, run_id = start(client)
    for i in range(5):
        anyio.run(fake.use_tool, run_id, "Read", {"file_path": f"f{i}.py"})
    total = len(core.run_events(run_id, limit=200))
    seen, before = [], None
    while True:
        params = {"limit": 2, **({"before": before} if before else {})}
        page = client.get(
            f"/api/runs/{run_id}/activity", headers=H, params=params
        ).json()
        seen = [e["id"] for e in page["events"]] + seen
        before = page["next_before"]
        if before is None:
            break
    assert seen == sorted(seen) and len(seen) == len(set(seen)) == total
    assert client.get("/api/runs/r_x/activity", headers=H).status_code == 404
    bad = client.get(f"/api/runs/{run_id}/activity", headers=H, params={"limit": 0})
    assert bad.status_code == 422


def test_conversation_pages_and_reports_the_orchestrator(env):
    client, core, *_ = env
    for i in range(3):
        core.record_message("user_to_orch", "api", f"u{i}")
        core.record_message("orch_to_user", "telegram", f"o{i}")
    page = client.get("/api/conversation", headers=H, params={"limit": 4}).json()
    assert [m["text"] for m in page["messages"]] == ["u1", "o1", "u2", "o2"]
    assert page["orchestrator_on"] is False
    assert "external_id" not in page["messages"][0]
    older = client.get(
        "/api/conversation", headers=H,
        params={"limit": 4, "before": page["next_before"]},
    ).json()  # fmt: skip
    assert [m["text"] for m in older["messages"]] == ["u0", "o0"]
    assert older["next_before"] is None
    missing = client.get("/api/conversation", headers=H, params={"before": "m_x"})
    assert missing.status_code == 404


def test_queue_reorder_is_all_or_nothing_and_csrf_protected(env):
    client, core, *_ = env
    ids = [core.create_task(f"T{i}", "app", queued=True).id for i in range(3)]
    cross = {**H, "Sec-Fetch-Site": "cross-site"}
    url = "/api/queue/reorder"
    refused = client.post(url, headers=cross, json={"task_ids": ids[::-1]})
    assert refused.status_code == 403
    ok = client.post(url, headers=H, json={"task_ids": [ids[2]]})
    assert [t["id"] for t in ok.json()["queue"]] == [ids[2], ids[0], ids[1]]
    for bad, status in (([ids[0], ids[0]], 422), (["t_missing"], 404)):
        assert client.post(url, headers=H, json={"task_ids": bad}).status_code == status
    draft = core.create_task("D", "app")
    assert client.post(url, headers=H, json={"task_ids": [draft.id]}).status_code == 422
    assert [t.id for t in core.list_tasks(("queued",))] == [ids[2], ids[0], ids[1]]


def test_queue_a_draft_pumps_and_refuses_other_states(env):
    client, core, *_ = env
    draft = core.create_task("D", "app")
    r = client.post(f"/api/tasks/{draft.id}/queue", headers=H)
    assert r.status_code == 200 and r.json()["status"] == "active"  # capacity free
    again = client.post(f"/api/tasks/{draft.id}/queue", headers=H)
    assert again.status_code == 409


def test_files_and_interrupt_errors_are_readable(env):
    client, core, _, fake = env
    tid, run_id = start(client)
    task = core.get_task(tid)
    (Path(task.worktree) / "new.txt").write_text("x\n")
    files = client.get(f"/api/runs/{run_id}/files", headers=H).json()
    assert files["error"] is None
    assert [(f["path"], f["untracked"]) for f in files["files"]] == [("new.txt", True)]
    core.conn.execute("UPDATE runs SET branch = NULL WHERE id = ?", (run_id,))
    nobranch = client.get(f"/api/runs/{run_id}/files", headers=H).json()
    assert nobranch["error"] == "no branch yet" and nobranch["files"] == []
    core.conn.execute("UPDATE runs SET branch = 'sb/nope' WHERE id = ?", (run_id,))
    broken = client.get(f"/api/runs/{run_id}/files", headers=H)
    assert broken.status_code == 200 and broken.json()["error"]
    assert client.post(f"/api/runs/{run_id}/interrupt", headers=H).status_code == 200
    assert fake.interrupted == [run_id]
    anyio.run(fake.callbacks.turn_finished, run_id, "done")
    idle = client.post(f"/api/runs/{run_id}/interrupt", headers=H)
    assert idle.status_code == 409


def test_accounts_and_repos_hide_paths(env):
    client, *_ = env
    start(client)
    body = client.get("/api/accounts", headers=H).json()
    assert body["max_concurrent_runs"] == 2 and body["active_runs"] == 1
    assert [a["alias"] for a in body["accounts"]] == ["claude-a", "claude-b"]
    assert "config_dir" not in body["accounts"][0]
    assert client.get("/api/repos", headers=H).json() == [
        {
            "alias": "app",
            "default_branch": "main",
            "roles": {},
            "allow_mcp": False,
            # M4 Task 17: the delivery settings (still no path).
            "github": None,
            "validation": None,
            "macos_network": False,
            "checklist": None,
            "publish_draft": False,
            # end M4 Task 17
            # M4L final fixes (8), deliberate: the Linear mapping.
            "linear_team": None,
            "linear_project": None,
        }
    ]


def test_responses_are_typed_in_the_openapi_schema(env):
    client, *_ = env
    paths = client.app.openapi()["paths"]
    for path, method in (
        ("/api/overview", "get"), ("/api/inbox", "get"),
        ("/api/runs/{run_id}/activity", "get"), ("/api/conversation", "get"),
        ("/api/queue/reorder", "post"), ("/api/tasks/{task_id}", "get"),
        ("/api/questions/{question_id}/answer", "post"), ("/api/accounts", "get"),
    ):  # fmt: skip
        ok = paths[path][method]["responses"]
        schema = (ok.get("200") or ok.get("201"))["content"]["application/json"]
        assert "$ref" in schema["schema"], path


def test_me_is_the_tailscale_login(env):
    client, *_ = env
    assert client.get("/api/me", headers=H).json() == {
        "email": "me@example.com", "auth_enabled": False
    }  # fmt: skip
    assert client.get("/api/me").status_code == 403
    other = {"Tailscale-User-Login": "eve@example.com"}
    assert client.get("/api/me", headers=other).status_code == 403


# P2e Task 8 fix round 1 (R9): the served activity marks a failed tool's row.
def test_activity_marks_the_row_of_a_failed_tool(env):
    client, _core, _, fake = env
    _, run_id = start(client)
    anyio.run(fake.open_tool, run_id, "t_ok", "Bash", {"command": "ls"})
    anyio.run(fake.open_tool, run_id, "t_bad", "Bash", {"command": "make"})
    anyio.run(fake.close_tool, run_id, "t_ok", False)
    anyio.run(fake.close_tool, run_id, "t_bad", True)
    events = client.get(f"/api/runs/{run_id}/activity", headers=H).json()["events"]
    rows = {e["data"]["tool_id"]: e for e in events if e["kind"] == "run.tool"}
    assert "is_error" not in rows["t_ok"]["data"]
    assert rows["t_bad"]["data"]["is_error"] is True
