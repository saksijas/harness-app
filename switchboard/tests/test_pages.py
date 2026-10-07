import inspect

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from switchboard.core import capacity
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.runtimes.fake import FakeRuntime
from switchboard.web.answers import form_to_answer
from switchboard.web.pages import pages_router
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
    app.include_router(pages_router(manager))
    return TestClient(app, follow_redirects=False), core, manager


def make_run(core):
    task = core.create_task("T", "app")
    return core.create_run(task.id, "claude", "build", "claude-a", "/wt", "b")


def test_form_to_answer_decision_prefers_other(env):
    _, core, _ = env
    run = make_run(core)
    q = core.raise_question(
        run.id,
        "decision",
        {
            "questions": [
                {
                    "question": "Colour?",
                    "options": [{"label": "red"}, {"label": "blue"}],
                },
                {"question": "Size?", "options": [{"label": "S"}]},
            ]
        },
    )
    form = {"q0": "blue", "q1": "S", "q1_other": "XL"}
    assert form_to_answer(q, form) == {"answers": {"Colour?": "blue", "Size?": "XL"}}


def test_form_to_answer_failure_and_permission(env):
    _, core, _ = env
    run = make_run(core)
    f = core.raise_question(
        run.id, "failure", {"error_kind": "x", "detail": "d", "actions": ["retry"]}
    )
    assert form_to_answer(f, {"action": "retry"}) == {"action": "retry"}
    assert form_to_answer(f, {}) == {"action": ""}  # no silent default to stop
    core.answer_question(f.id, {"action": "stop"}, by="u", via="t")
    p = core.raise_question(run.id, "permission", {"tool": "Bash", "input": {}})
    assert form_to_answer(p, {"decision": "allow", "message": "ok"}) == {
        "allow": True,
        "message": "ok",
    }
    assert form_to_answer(p, {})["allow"] is False  # fail closed


def test_new_task_flow_and_answer_page(env):
    client, core, _ = env
    r = client.post(
        "/new",
        headers=H,
        data={"title": "Fix", "repo": "app", "body": "", "start": "on"},
    )
    assert r.status_code == 303
    task = core.list_tasks()[0]
    run = core.list_runs(task_id=task.id)[0]
    q = core.raise_question(
        run.id,
        "permission",
        {"tool": "Bash", "input": {"command": "git push"}, "title": "Run git push"},
    )
    page = client.get("/", headers=H)
    assert "Run git push" in page.text
    assert client.get(f"/q/{q.id}", headers=H).status_code == 200
    r = client.post(f"/q/{q.id}", headers=H, data={"decision": "deny"})
    assert r.status_code == 303
    assert core.get_question(q.id).answer == {"allow": False, "message": ""}
    again = client.post(f"/q/{q.id}", headers=H, data={"decision": "allow"})
    assert again.status_code == 409 and "already answered" in again.text


def test_pages_require_login(env):
    client, core, _ = env
    run = make_run(core)
    assert client.get("/").status_code == 403
    assert client.get("/", headers={"Tailscale-User-Login": "x@y"}).status_code == 403
    assert client.get("/new").status_code == 403
    assert client.post("/new", data={"title": "a", "repo": "app"}).status_code == 403
    assert client.post(f"/run/{run.id}/stop").status_code == 403
    assert client.get(f"/run/{run.id}").status_code == 403


def test_every_route_is_async_and_expected_routes_exist(env):
    _, _, manager = env
    routes = [r for r in pages_router(manager).routes if isinstance(r, APIRoute)]
    seen = {(m, r.path) for r in routes for m in r.methods}
    assert seen == {
        ("GET", "/"),
        ("GET", "/inbox"),
        ("GET", "/q/{question_id}"),
        ("POST", "/q/{question_id}"),
        ("GET", "/run/{run_id}"),
        ("POST", "/run/{run_id}/send"),
        ("POST", "/run/{run_id}/stop"),
        ("GET", "/task/{task_id}"),
        ("GET", "/new"),
        ("POST", "/new"),
    }
    for r in routes:
        assert inspect.iscoroutinefunction(r.endpoint), r.path


def test_untrusted_text_is_escaped(env):
    client, core, _ = env
    run = make_run(core)
    core.record_run_message(run.id, "<img src=x onerror=alert(1)>")
    q = core.raise_question(
        run.id,
        "permission",
        {
            "tool": "Bash",
            "input": {
                "command": "</pre><b>x",
                "description": "<script>alert(1)</script>",
            },
            "title": "<script>alert(1)</script>",
        },
    )
    for url in ("/", f"/q/{q.id}", f"/run/{run.id}"):
        text = client.get(url, headers=H).text
        assert "<script>alert(1)</script>" not in text
        assert "<img src=x" not in text
        assert "</pre><b>x" not in text
    assert "&lt;script&gt;" in client.get("/", headers=H).text
    assert "&lt;script&gt;" in client.get(f"/q/{q.id}", headers=H).text


def test_decision_and_failure_forms_render_and_answer(env):
    client, core, _ = env
    run = make_run(core)
    q = core.raise_question(
        run.id,
        "decision",
        {"questions": [{"question": "Colour?", "options": [{"label": "red"}]}]},
    )
    page = client.get(f"/q/{q.id}", headers=H).text
    assert "Colour?" in page and 'name="q0_other"' in page
    r = client.post(f"/q/{q.id}", headers=H, data={"q0": "red"})
    assert r.status_code == 303
    assert core.get_question(q.id).answer == {"answers": {"Colour?": "red"}}


def test_missing_objects_404_and_bad_input(env):
    client, core, _ = env
    for url in ("/q/nope", "/run/nope", "/task/nope"):
        assert client.get(url, headers=H).status_code == 404
    assert client.post("/q/nope", headers=H, data={}).status_code == 404
    assert client.post("/run/nope/stop", headers=H).status_code == 404
    assert (
        client.post("/run/nope/send", headers=H, data={"text": "a"}).status_code == 404
    )
    bad = client.post("/new", headers=H, data={"title": "t", "repo": "nope"})
    assert bad.status_code == 422
    assert core.list_tasks() == []
    assert client.post("/new", headers=H, data={"repo": "app"}).status_code == 422


def test_run_send_stop_and_closed_run(env):
    client, core, _ = env
    client.post("/new", headers=H, data={"title": "Fix", "repo": "app", "start": "on"})
    task = core.list_tasks()[0]
    run = core.list_runs(task_id=task.id)[0]
    assert client.get(f"/run/{run.id}", headers=H).status_code == 200
    assert client.get(f"/task/{task.id}", headers=H).status_code == 200
    r = client.post(f"/run/{run.id}/send", headers=H, data={"text": "hi"})
    assert r.status_code == 303
    r = client.post(f"/run/{run.id}/stop", headers=H)
    assert r.status_code == 303 and core.get_run(run.id).status == "stopped"
    closed = client.post(f"/run/{run.id}/send", headers=H, data={"text": "hi"})
    assert closed.status_code == 409


def test_new_form_lists_repos(env):
    client, _, _ = env
    assert (
        'value="app"' in client.get("/new", headers=H).text
        or ">app<" in client.get("/new", headers=H).text
    )


def test_csrf_cross_site_posts_rejected(env):
    client, core, _ = env
    data = {"title": "x", "repo": "app", "start": "on"}
    r = client.post("/new", headers={**H, "Sec-Fetch-Site": "cross-site"}, data=data)
    assert r.status_code == 403
    r = client.post("/new", headers={**H, "Sec-Fetch-Site": "same-site"}, data=data)
    assert r.status_code == 403
    r = client.post("/new", headers={**H, "Origin": "https://evil.example"}, data=data)
    assert r.status_code == 403
    r = client.post("/new", headers={**H, "Origin": "null"}, data=data)
    assert r.status_code == 403
    assert core.list_tasks() == []


def test_csrf_same_origin_and_headerless_allowed(env):
    client, core, _ = env
    data = {"title": "x", "repo": "app"}
    same = {**H, "Origin": "http://TESTSERVER", "Sec-Fetch-Site": "same-origin"}
    assert client.post("/new", headers=same, data=data).status_code == 303
    assert client.post("/new", headers=H, data=data).status_code == 303
    none = {**H, "Sec-Fetch-Site": "none"}
    assert client.post("/new", headers=none, data=data).status_code == 303
    assert len(core.list_tasks()) == 3


def test_csrf_does_not_block_get(env):
    client, _, _ = env
    r = client.get("/", headers={**H, "Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 200


def test_csrf_sec_fetch_site_decides_alone(env):
    client, core, _ = env
    data = {"title": "x", "repo": "app"}
    proxied = {
        **H,
        "Sec-Fetch-Site": "same-origin",
        "Origin": "https://box.tailnet.ts.net",
    }
    assert client.post("/new", headers=proxied, data=data).status_code == 303
    assert len(core.list_tasks()) == 1


def test_invalid_failure_action_rerenders_with_422(env):
    client, core, _ = env
    run = make_run(core)
    q = core.raise_question(
        run.id,
        "failure",
        {"error_kind": "crash", "detail": "d", "actions": ["retry", "stop"]},
    )
    for data in ({"action": "bogus"}, {}):
        r = client.post(f"/q/{q.id}", headers=H, data=data)
        assert r.status_code == 422
        assert 'class="error"' in r.text and 'value="retry"' in r.text
    assert core.get_question(q.id).status == "pending"
    assert core.get_run(run.id).status == "waiting"


def test_retry_with_failing_runtime_redirects_and_raises_failure(env):
    client, core, manager = env
    client.post("/new", headers=H, data={"title": "Fix", "repo": "app", "start": "on"})
    run = core.list_runs()[0]
    fake = manager.runtimes["claude"]

    async def refuse(*args):
        raise ConnectionError("connect refused")

    fake.send = refuse
    fake.resume = refuse
    q = core.raise_question(
        run.id, "failure", {"error_kind": "crash", "detail": "d", "actions": ["retry"]}
    )
    r = client.post(f"/q/{q.id}", headers=H, data={"action": "retry"})
    assert r.status_code == 303
    failure = core.pending_question_for(run.id)
    assert failure.id != q.id and "connect refused" in failure.body["detail"]


def test_new_task_without_account_is_422(env):
    client, core, manager = env
    manager.config.accounts.clear()
    r = client.post("/new", headers=H, data={"title": "t", "repo": "app"})
    assert r.status_code == 422
    assert core.list_tasks() == []


def test_permission_without_input_or_title_renders(env):
    client, core, _ = env
    run = make_run(core)
    q = core.raise_question(run.id, "permission", {"tool": "WebFetch"})
    page = client.get(f"/q/{q.id}", headers=H)
    assert page.status_code == 200 and "WebFetch" in page.text
    inbox = client.get("/", headers=H).text
    assert f'href="/q/{q.id}"' in inbox and "WebFetch" in inbox


# Review of Task 3 (ruling 2): a persona refusal on start is the same readable
# 409 the page gives for a busy workspace or a missing runtime, not a 500.
def test_new_task_start_refused_by_persona_is_a_409(env, monkeypatch):
    from switchboard.core.persona_resolve import PersonaMismatch

    client, _core, manager = env

    async def refuse(task_id, **kw):
        raise PersonaMismatch("no persona for mode review on claude")

    monkeypatch.setattr(manager, "start_task", refuse)
    r = client.post(
        "/new", headers=H, data={"title": "T", "repo": "app", "start": "on"}
    )
    assert r.status_code == 409
    assert "no persona for mode review on claude" in r.text
