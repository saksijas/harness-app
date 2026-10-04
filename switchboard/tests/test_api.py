import inspect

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


def started_run_id(client):
    r = client.post(
        "/api/tasks", headers=H, json={"title": "T", "repo": "app", "start": True}
    )
    tid = r.json()["id"]
    return tid, client.get(f"/api/tasks/{tid}", headers=H).json()["runs"][0]["id"]


def test_login_required(env):
    client, *_ = env
    assert client.get("/api/inbox").status_code == 403
    wrong = {"Tailscale-User-Login": "x@y"}
    assert client.get("/api/inbox", headers=wrong).status_code == 403
    assert client.get("/api/inbox", headers=H).status_code == 200
    # mutating routes are guarded too
    assert client.post("/api/runs/r_x/stop").status_code == 403
    anon = client.post("/api/tasks", json={"title": "T", "repo": "app"})
    assert anon.status_code == 403


def test_create_and_start_task(env):
    client, *_ = env
    r = client.post(
        "/api/tasks", headers=H, json={"title": "Fix", "repo": "app", "start": True}
    )
    assert r.status_code == 201
    task = client.get(f"/api/tasks/{r.json()['id']}", headers=H).json()
    assert task["status"] == "active" and len(task["runs"]) == 1


def test_answer_then_conflict(env):
    client, core, *_ = env
    _, run_id = started_run_id(client)
    q = core.raise_question(run_id, "permission", {"tool": "Bash"})
    ok = client.post(
        f"/api/questions/{q.id}/answer", headers=H, json={"answer": {"allow": True}}
    )
    assert ok.status_code == 200 and ok.json()["status"] == "answered"
    again = client.post(
        f"/api/questions/{q.id}/answer", headers=H, json={"answer": {"allow": False}}
    )
    assert again.status_code == 409
    assert again.json()["detail"]["answered_via"] == "api"


def test_unknown_ids_and_closed_runs(env):
    client, *_ = env
    assert (
        client.post(
            "/api/questions/q_nope/answer", headers=H, json={"answer": {}}
        ).status_code
        == 404
    )
    assert client.get("/api/runs/r_nope", headers=H).status_code == 404
    _, run_id = started_run_id(client)
    assert client.post(f"/api/runs/{run_id}/stop", headers=H).status_code == 200
    late = client.post(f"/api/runs/{run_id}/send", headers=H, json={"text": "x"})
    assert late.status_code == 409


def test_unknown_repo_is_422(env):
    client, *_ = env
    r = client.post("/api/tasks", headers=H, json={"title": "T", "repo": "nope"})
    assert r.status_code == 422


def test_more_404s_and_bad_bodies(env):
    client, *_ = env
    for method, url, body in [
        ("get", "/api/tasks/t_nope", None),
        ("get", "/api/questions/q_nope", None),
        ("post", "/api/runs/r_nope/stop", None),
        ("post", "/api/runs/r_nope/send", {"text": "x"}),
        ("post", "/api/tasks/t_nope/close", {"status": "done"}),
    ]:
        r = getattr(client, method)(url, headers=H, **({"json": body} if body else {}))
        assert r.status_code == 404, url
    tid, _ = started_run_id(client)
    bad = client.post(f"/api/tasks/{tid}/close", headers=H, json={"status": "bogus"})
    assert bad.status_code == 422


def test_send_and_chat_text_is_bounded(env):
    # Same cap as a task body: a pasted log must not become an unbounded
    # prompt, event row and Telegram message.
    client, *_ = env
    _, run_id = started_run_id(client)
    send = f"/api/runs/{run_id}/send"
    huge = {"text": "x" * 32001}
    assert client.post(send, headers=H, json=huge).status_code == 422
    assert client.post("/api/chat", headers=H, json=huge).status_code == 422
    ok = client.post(send, headers=H, json={"text": "x" * 32000})
    assert ok.status_code == 200


def test_inbox_run_detail_send_and_close(env):
    client, core, *_ = env
    tid, run_id = started_run_id(client)
    q = core.raise_question(run_id, "permission", {"tool": "Bash"})
    inbox = client.get("/api/inbox", headers=H).json()
    assert [x["id"] for x in inbox["questions"]] == [q.id]
    assert any(r["id"] == run_id for r in inbox["runs"])
    assert client.get(f"/api/questions/{q.id}", headers=H).json()["id"] == q.id
    ok = client.post(
        f"/api/questions/{q.id}/answer", headers=H, json={"answer": {"allow": True}}
    )
    assert ok.status_code == 200
    sent = client.post(f"/api/runs/{run_id}/send", headers=H, json={"text": "hi"})
    assert sent.status_code == 200
    detail = client.get(f"/api/runs/{run_id}", headers=H).json()
    assert len(detail["events"]) <= 50 and detail["events"]
    assert [t["id"] for t in client.get("/api/tasks", headers=H).json()] == [tid]
    closed = client.post(f"/api/tasks/{tid}/close", headers=H, json={"status": "done"})
    assert closed.status_code == 200 and closed.json()["status"] == "done"


def test_every_route_is_async(env):
    # Sync routes run in threadpool workers and would touch the shared sqlite
    # connection concurrently with event-loop transactions.
    client, *_ = env
    routes = [r for r in client.app.routes if r.path.startswith("/api")]
    assert routes
    for route in routes:
        assert inspect.iscoroutinefunction(route.endpoint), route.path


def test_api_rejects_cross_site_posts(env):
    client, core, *_ = env
    body = {"title": "T", "repo": "app", "start": True}
    cross = {**H, "Sec-Fetch-Site": "cross-site"}
    assert client.post("/api/tasks", headers=cross, json=body).status_code == 403
    null = {**H, "Origin": "null"}
    assert client.post("/api/tasks", headers=null, json=body).status_code == 403
    assert core.list_tasks() == []
    assert client.post("/api/tasks", headers=H, json=body).status_code == 201


def test_invalid_failure_answer_is_422_and_keeps_run(env):
    client, core, manager, _ = env
    _, run_id = started_run_id(client)
    anyio.run(manager.failed, run_id, "crash", "boom")
    q = core.pending_question_for(run_id)
    for bad in ({}, {"action": "bogus"}):
        r = client.post(
            f"/api/questions/{q.id}/answer", headers=H, json={"answer": bad}
        )
        assert r.status_code == 422, bad
    assert core.get_question(q.id).status == "pending"
    assert core.get_run(run_id).status == "waiting"
    ok = client.post(
        f"/api/questions/{q.id}/answer", headers=H, json={"answer": {"action": "stop"}}
    )
    assert ok.status_code == 200
    assert core.get_run(run_id).status == "stopped"


def test_send_with_failing_runtime_is_accepted_and_raises_failure(env):
    client, core, _, fake = env
    _, run_id = started_run_id(client)

    async def refuse(*args):
        raise ConnectionError("connect refused")

    fake.send = refuse
    r = client.post(f"/api/runs/{run_id}/send", headers=H, json={"text": "hi"})
    assert r.status_code == 200
    q = core.pending_question_for(run_id)
    assert q.kind == "failure" and "connect refused" in q.body["detail"]


def test_task_for_unavailable_runtime_is_422(env):
    client, core, manager, _ = env
    r = client.post(
        "/api/tasks", headers=H, json={"title": "T", "repo": "app", "runtime": "codex"}
    )
    assert r.status_code == 422 and "codex" in r.text
    manager.config.accounts.clear()  # runtime present, but no claude account
    r = client.post("/api/tasks", headers=H, json={"title": "T", "repo": "app"})
    assert r.status_code == 422
    assert core.list_tasks() == []


# Final review I3/M7: a refused start through the API is a clear 409, never a
# 500. Unreachable through today's routes (only new tasks start there), so the
# start itself is forced to refuse.
@pytest.mark.parametrize("refusal", ["busy", "runtime", "persona"])
def test_refused_start_is_a_409(env, monkeypatch, refusal):
    from switchboard.core.persona_resolve import PersonaMismatch
    from switchboard.core.runs import RuntimeUnavailable, WorkspaceBusy

    client, _core, manager, _ = env

    async def refuse(task_id, **kw):
        if refusal == "busy":
            raise WorkspaceBusy(task_id, "r_other")
        if refusal == "persona":
            raise PersonaMismatch("persona Planner has role build; mode plan needs")
        raise RuntimeUnavailable("runtime 'claude' is not available")

    monkeypatch.setattr(manager, "start_task", refuse)
    r = client.post(
        "/api/tasks", headers=H, json={"title": "T", "repo": "app", "start": True}
    )
    assert r.status_code == 409
    text = {
        "busy": "already has a run in progress",
        "runtime": "not available",
        "persona": "mode plan needs",
    }[refusal]
    assert text in r.json()["detail"]


# Review of Task 3 (ruling 2): start_task raises PersonaMismatch for a task
# whose persona cannot serve its mode; the shared start helper (API and pages)
# turns that into a 409 with the reason, never a 500. Driven through the real
# start_task: no route can create a plan/review task yet, so the helper the
# routes use is called directly.
@pytest.mark.parametrize("case", ["wrong role", "all archived"])
async def test_persona_mismatch_on_start_is_a_409(env, case):
    from fastapi import HTTPException

    from switchboard.core import persona_store
    from switchboard.core.persona_seed import seed_personas
    from switchboard.web.api import start_or_409

    _client, core, manager, _ = env
    seed_personas(core)
    by_name = {p.name: p for p in persona_store.list_personas(core)}
    if case == "wrong role":
        planner = by_name["Planner"]
        persona_store.patch_persona(
            core, planner.id, {"role": "build", "capability": "build"}
        )
        task = core.create_task("T", "app", mode="plan", persona_id=planner.id)
        reason = "mode plan needs role plan"
    else:
        for p in by_name.values():
            if p.role == "review":
                persona_store.set_archived(core, p.id, True)
        task = core.create_task("T", "app", mode="review")
        reason = "no persona for mode review"
    with pytest.raises(HTTPException) as exc:
        await start_or_409(manager, task.id)
    assert exc.value.status_code == 409
    assert reason in exc.value.detail
    assert core.list_runs(task_id=task.id) == []
    assert core.held_reservation(task.id) is None
