"""M4L Task 11: the Linear API (status, issues, Start, manual pick, poll,
op retry, the task detail's Linear block), served by the real `api_router`
(its Tailscale + same-origin guards and trimmed 422s) over M4L Task 7's
`linear_world` (real Core, engine, LinearIntake and LinearOutbox; FakeLinear
behind httpx.MockTransport). One Core, one writer: the routes run on the
test's event loop, as in the daemon.

Failure modes, written down first (AGENTS.md; plan Task 11):
(1) the key leaks: any response body or header holds `lin_api_` (every
    route, success and error, with a key file present; the status never
    shows the key or its fingerprint);
(2) Linear off: `GET /api/linear` must still answer (200, configured false,
    the fix); every other Linear route must be 409 "Linear is off", never a
    500 or a silent empty list;
(3) Start: on a row not waiting for confirmation (admitted) must be 409; an
    unknown id 404 (not the 409 `start_issue` raises for it); a repo that
    lost `validation:` must be 422 with M4's refusal object
    `{reason, fix, message}` and nothing written; a second Start 409;
(4) the manual pick: another workspace's URL, junk or an unmapped team must
    be 422 with the refusal object; an issue already delivered 409; full
    slots 409; a start refused after the task was created must be 201 with
    `refused` (never an error the caller retries by creating it again); an
    oversized or empty `issue`, or an unknown field, is the trimmed 422;
(5) `POST /poll` while a poll holds `poll_lock` must be 409 without a second
    poll (no request to Linear); a forced poll runs through the backoff;
(6) retry of an op that is not `failed` must be 409, of an unknown op 404;
    a failed op goes back to `pending` with a fresh budget and the loop is
    kicked;
(7) a manual task's detail changes shape (an existing M4 test pins its
    exact keys): no `linear` key may appear; a Linear delivery's detail has
    the block with its ops;
(8) Linear-supplied URLs are served: the issue URL must be rebuilt from the
    workspace and identifier (Linear's title slug dropped), and left out
    (null) when the stored URL is not linear.app's or names another issue;
(9) the issue list: not newest first, an unknown intake filter accepted,
    N+1 reads, the PR of a delivered issue missing;
(10) a Linear route without the Tailscale header or with a cross-site
    Origin answers anything but 403; a route is a sync def (SQLite off the
    loop).
The regenerated `openapi.json` matching the code is tests/test_openapi.py.
"""

import asyncio
import inspect
import json

import httpx
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute

from switchboard.linear import outbox as lout
from switchboard.linear.intake import LinearIntake
from switchboard.web.api import api_router, install_error_handlers
from tests import workflow_fixtures

world = workflow_fixtures.world
outbox_world = workflow_fixtures.outbox_world  # Task 8's rule: both assigned
linear_world = workflow_fixtures.linear_world

H = {"Tailscale-User-Login": "me@example.com"}
OFF_FIX = "switchboard linear login, then restart the daemon"


class Recorder:
    """Every response the client saw (body and headers), for the key scan."""

    def __init__(self) -> None:
        self.seen: list[str] = []

    async def hook(self, response: httpx.Response) -> None:
        await response.aread()
        self.seen.append(json.dumps(dict(response.headers)) + response.text)


def make_app(w, provider) -> FastAPI:
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(
        api_router(w.manager, engine=w.engine, linear=provider), prefix="/api"
    )
    return app


@pytest.fixture
async def rec():
    return Recorder()


@pytest.fixture
async def api(linear_world, rec):
    app = make_app(linear_world.w, lambda: linear_world.intake)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://sb",
        headers=H,
        event_hooks={"response": [rec.hook]},
    ) as client:
        yield client


def counts(core):
    return {
        t: core.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        for t in ("tasks", "workflows", "task_sources")
    }


def refusal_of(r) -> dict:
    d = r.json()["detail"]
    assert set(d) == {"reason", "fix", "message"}, d
    assert d["message"] == f"{d['reason']}; fix: {d['fix']}"
    return d


async def waiting(w, title="x"):
    """An issue labelled by a teammate: `needs_confirmation` after a poll."""
    issue = w.issue(title, labelled_by="ana")
    await w.poll()
    assert w.row(issue.id).intake == "needs_confirmation"
    return issue


# --- (2) Linear off ------------------------------------------------------------


@pytest.mark.parametrize("provider", [None, "returns-none"])
async def test_linear_off(world, provider):
    app = make_app(world, None if provider is None else (lambda: None))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://sb", headers=H
    ) as api:
        r = await api.get("/api/linear")
        assert r.status_code == 200, r.text
        st = r.json()
        assert st["configured"] is False and st["signed_in"] is False
        assert st["fix"] == OFF_FIX and st["problem"]
        assert st["open"] == 0
        calls = [
            ("GET", "/api/linear/issues", None),
            ("POST", "/api/linear/issues/x/start", None),
            ("POST", "/api/linear/deliver", {"issue": "ENG-1"}),
            ("POST", "/api/linear/poll", None),
            ("POST", "/api/linear/ops/lo_x/retry", None),
        ]
        for method, path, body in calls:
            r = await api.request(method, path, json=body)
            assert r.status_code == 409, (path, r.text)
            assert r.json()["detail"] == "Linear is off", path
        t = world.core.create_task("manual", "app", body="x")
        assert (await api.get(f"/api/tasks/{t.id}")).status_code == 200


# --- status and poll -------------------------------------------------------------


async def test_status_before_and_after_a_poll(api, linear_world):
    w = linear_world
    st = (await api.get("/api/linear")).json()
    assert st["configured"] is False and st["last_poll_at"] is None  # no poll yet
    w.issue("mine", labelled_by="me")
    r = await api.post("/api/linear/poll")
    assert r.status_code == 200, r.text
    st = r.json()
    assert st == (await api.get("/api/linear")).json()
    assert st["configured"] and st["signed_in"]
    assert (st["viewer"], st["workspace"]) == ("Mustafa", "Acme")
    assert st["open"] == 1 and st["max_open"] == w.w.config.settings.linear.max_open
    assert st["last_error"] is None and st["backoff_until"] is None
    assert st["truncated"] is False and st["skipped"] == []
    assert st["last_poll_at"] == w.core.now()


async def test_poll_while_a_poll_runs_is_409(api, linear_world):
    w = linear_world
    before = list(w.linear_fake.requests)
    async with w.intake.poll_lock:
        r = await api.post("/api/linear/poll")
    assert r.status_code == 409 and "poll" in r.json()["detail"]
    assert w.linear_fake.requests == before  # no second poll reached Linear


async def test_two_concurrent_poll_requests_never_poll_twice(api, linear_world):
    w = linear_world
    a, b = await asyncio.gather(
        api.post("/api/linear/poll"), api.post("/api/linear/poll")
    )
    assert sorted([a.status_code, b.status_code]) in ([200, 200], [200, 409])
    assert w.linear_fake.requests.count("SbViewer") == 2 - (
        409 in (a.status_code, b.status_code)
    )


async def test_forced_poll_runs_through_the_backoff(api, linear_world):
    w = linear_world
    w.linear_fake.fail("SbViewer", "http500")
    st = (await api.post("/api/linear/poll")).json()
    assert st["backoff_until"] and st["last_error"]
    st = (await api.post("/api/linear/poll")).json()
    assert st["backoff_until"] is None and st["signed_in"] and st["last_error"] is None


async def test_rejected_key_status_says_so_without_the_key(api, linear_world, rec):
    w = linear_world
    w.linear_fake.fail("SbViewer", "http401", times=2)  # final fixes (1): confirmed
    st = (await api.post("/api/linear/poll")).json()
    assert st["signed_in"] is False
    assert (st["problem"], st["fix"]) == (
        "Linear rejected the API key",
        "switchboard linear login",
    )
    # M4L final fixes (9, 17, 18), deliberate: + on, waiting, next_poll_at.
    # 082 fix round 1, deliberate: + ticket_judge (a setting, no secret).
    assert set(st) == {
        "on",
        "waiting",
        "next_poll_at",
        "ticket_judge",
        "configured",
        "signed_in",
        "viewer",
        "workspace",
        "last_poll_at",
        "last_error",
        "backoff_until",
        "open",
        "max_open",
        "truncated",
        "skipped",
        "problem",
        "fix",
    }  # fmt: skip  (no fingerprint, no rate budget)
    fp = w.intake.status().auth_failed_fingerprint
    assert fp and all(fp not in seen for seen in rec.seen)


# --- (3) Start --------------------------------------------------------------------


async def test_start_admits_a_waiting_issue_once(api, linear_world):
    w = linear_world
    issue = await waiting(w)
    r = await api.post(f"/api/linear/issues/{issue.id}/start")
    await w.w.settle()
    assert r.status_code == 201, r.text
    created = r.json()
    assert created["mode"] == "deliver" and created["refused"] is None
    assert created["linear_id"] == issue.identifier
    row = w.row(issue.id)
    assert row.intake == "admitted" and row.task_id == created["id"]
    assert w.events("linear.admitted")[-1]["via"] == "api"
    again = await api.post(f"/api/linear/issues/{issue.id}/start")
    assert again.status_code == 409 and "admitted" in again.json()["detail"]
    assert counts(w.core)["tasks"] == 1


async def test_start_on_an_unknown_issue_is_404(api, linear_world):
    r = await api.post("/api/linear/issues/no-such-issue/start")
    assert r.status_code == 404 and "no-such-issue" in r.json()["detail"]


async def test_start_refused_by_m4_writes_nothing(api, linear_world):
    from switchboard.compose import admit

    w = linear_world
    issue = await waiting(w)
    # 031 Task 14 (was: no validation block, Deliver's admission refusal)
    w.w.config.settings.compose.intake = False
    before = counts(w.core)
    r = await api.post(f"/api/linear/issues/{issue.id}/start")
    assert r.status_code == 422, r.text
    d = refusal_of(r)
    assert d["reason"] == admit.INTAKE_OFF and d["fix"] == admit.INTAKE_ON
    assert counts(w.core) == before == {"tasks": 0, "workflows": 0, "task_sources": 0}


# --- (4) the manual pick ---------------------------------------------------------


async def test_manual_pick(api, linear_world):
    w = linear_world.with_settings(max_open=2)
    issue = w.issue("picked", labelled_by=None, assignee=None, creator="ana")
    url = f"https://linear.app/acme/issue/{issue.identifier}/picked"
    r = await api.post("/api/linear/deliver", json={"issue": url})
    await w.w.settle()
    assert r.status_code == 201, r.text
    assert r.json()["refused"] is None and r.json()["linear_id"] == issue.identifier
    assert w.row(issue.id).intake == "admitted"

    other = await api.post(
        "/api/linear/deliver", json={"issue": "https://linear.app/other/issue/ENG-9"}
    )
    assert other.status_code == 422
    assert refusal_of(other)["reason"] == "that issue is in workspace other, not acme"
    junk = await api.post("/api/linear/deliver", json={"issue": "not an issue"})
    assert junk.status_code == 422 and refusal_of(junk)
    again = await api.post("/api/linear/deliver", json={"issue": issue.identifier})
    assert again.status_code == 409
    assert again.json()["detail"] == (
        f"{issue.identifier} was already delivered as task {w.row(issue.id).task_id}"
    )

    draft = w.issue("draft", labelled_by=None)
    r = await api.post("/api/linear/deliver", json={"issue": draft.id, "start": False})
    assert r.status_code == 201 and r.json()["status"] == "draft"
    third = w.issue("third", labelled_by=None)
    full = await api.post("/api/linear/deliver", json={"issue": third.identifier})
    assert full.status_code == 409
    assert full.json()["detail"] == "2 Linear deliveries are open"
    assert counts(w.core)["tasks"] == 2


async def test_manual_pick_of_an_unmapped_team_is_422(api, linear_world):
    w = linear_world
    issue = w.issue("x", team="OPS", labelled_by=None)
    r = await api.post("/api/linear/deliver", json={"issue": issue.identifier})
    assert r.status_code == 422
    assert refusal_of(r)["reason"] == "team OPS is not mapped to a repo"


async def test_manual_pick_refused_by_m4_is_its_refusal(api, linear_world):
    from switchboard.compose import admit

    w = linear_world
    w.w.config.settings.compose.intake = False  # 031 Task 14 (was: no validation)
    issue = w.issue("x", labelled_by=None)
    r = await api.post("/api/linear/deliver", json={"issue": issue.identifier})
    assert r.status_code == 422
    assert refusal_of(r)["reason"] == admit.INTAKE_OFF
    assert counts(w.core)["tasks"] == 0


@pytest.mark.parametrize(
    "body",
    [{"issue": ""}, {"issue": "x" * 301}, {"issue": "ENG-1", "repo": "app"}, {}],
)
async def test_manual_pick_bad_body_is_a_trimmed_422(api, linear_world, body):
    r = await api.post("/api/linear/deliver", json=body)
    assert r.status_code == 422 and len(r.text) < 2000
    assert counts(linear_world.core)["tasks"] == 0


# --- (6) op retry ------------------------------------------------------------------


async def delivered_with_ops(w):
    issue = w.issue("x", labelled_by="me")
    await w.poll()
    task_id = w.row(issue.id).task_id
    await w.pr_opened(task_id)  # 031 Task 14: a composed task's milestone
    w.clock.tick(61)
    await w.poll()
    ops = lout.ops_for_task(w.core, task_id)
    assert ops and all(o.state == "succeeded" for o in ops)
    return issue, task_id, ops


def fail_op(w, op_id):
    with w.core.tx():
        w.core.conn.execute(
            "UPDATE linear_ops SET state = 'failed', attempts = 6,"
            " error = 'Linear refused it (FORBIDDEN)' WHERE id = ?",
            (op_id,),
        )


async def test_op_retry(api, linear_world):
    w = linear_world
    _, _, ops = await delivered_with_ops(w)
    op = ops[0]
    r = await api.post(f"/api/linear/ops/{op.id}/retry")
    assert r.status_code == 409 and "succeeded" in r.json()["detail"]
    r = await api.post("/api/linear/ops/lo_nope/retry")
    assert r.status_code == 404 and "lo_nope" in r.json()["detail"]
    fail_op(w, op.id)
    w.intake._kicked.clear()
    r = await api.post(f"/api/linear/ops/{op.id}/retry")
    assert r.status_code == 200, r.text
    out = r.json()
    assert (out["id"], out["state"], out["attempts"]) == (op.id, "pending", 0)
    assert out["error"] is None and out["next_attempt_at"] is None
    assert set(out) == {
        "id",
        "kind",
        "milestone",
        "state",
        "attempts",
        "next_attempt_at",
        "error",
        "adopted",
        "updated_at",
    }  # fmt: skip  (never the request or the receipt)
    assert w.intake._kicked.is_set()  # the loop pumps it soon
    ev = [e for e in w.events("linear.op") if e.get("retried_by")]
    assert ev and ev[-1]["retried_by"] == "operator"


# --- (7) task detail ---------------------------------------------------------------


async def test_manual_task_detail_has_no_linear_key(api, linear_world):
    t = linear_world.core.create_task("manual", "app", body="x")
    d = (await api.get(f"/api/tasks/{t.id}")).json()
    assert "linear" not in d and d["delivery"] is None


async def test_form_delivery_detail_has_no_linear_key(api, linear_world):
    w = linear_world
    d = w.w.history_delivery(title="From the form")  # 031 Task 14: history
    detail = (await api.get(f"/api/tasks/{d.task_id}")).json()
    assert detail["delivery"] is not None and "linear" not in detail


async def test_task_detail_shows_link_and_ops(api, linear_world, rec):
    w = linear_world
    # 031 Task 14: a composed task's write-back is its PR's, and the task is
    # closed by then, so the changes are read on an open one and the ops on
    # one whose PR opened
    issue = w.issue("x", labelled_by="me")
    await w.poll()
    task_id = w.row(issue.id).task_id
    detail = (await api.get(f"/api/tasks/{task_id}")).json()
    link = detail["linear"]
    assert link["identifier"] == issue.identifier
    assert link["url"] == f"https://linear.app/acme/issue/{issue.identifier}"
    assert link["changes"] == [] and link["changed_at"] is None
    assert link["detached"] is None and link["ops"] == []
    assert detail["delivery"]["source"] == "linear"
    w.linear_fake.edit(issue.id, description="new words")
    w.linear_fake.move(issue.id, "Done")
    w.clock.tick(61)
    await api.post("/api/linear/poll")
    link = (await api.get(f"/api/tasks/{task_id}")).json()["linear"]
    assert link["changes"] == ["description"] and link["changed_at"]
    assert link["detached"] == "moved to Done in Linear"
    _, done_id, ops = await delivered_with_ops(w)
    link = (await api.get(f"/api/tasks/{done_id}")).json()["linear"]
    assert [(o["id"], o["kind"], o["milestone"], o["state"]) for o in link["ops"]] == [
        (o.id, o.kind, o.milestone, o.state) for o in ops
    ]
    assert all("new words" not in seen for seen in rec.seen)  # parts, not text


# --- (8) URLs, (9) the issue list ----------------------------------------------------


def set_url(w, issue_id, url):
    with w.core.tx():
        w.core.conn.execute(
            "UPDATE linear_issues SET url = ? WHERE issue_id = ?", (url, issue_id)
        )


async def test_issue_urls_are_rebuilt_never_passed_through(api, linear_world):
    w = linear_world
    issue = await waiting(w, "fixes ENG-2 now")
    ident = issue.identifier

    async def url():
        rows = (await api.get("/api/linear/issues")).json()
        return next(r["url"] for r in rows if r["issue_id"] == issue.id)

    assert w.row(issue.id).url.endswith("/fixes-eng-2-now")
    assert await url() == f"https://linear.app/acme/issue/{ident}"
    set_url(w, issue.id, f"https://evil.example/acme/issue/{ident}")
    assert await url() is None
    set_url(w, issue.id, "https://linear.app/acme/issue/ENG-999")
    assert await url() is None
    set_url(w, issue.id, f"https://linear.app/ac me/issue/{ident}")
    assert await url() is None


async def test_issue_list(api, linear_world):
    w = linear_world
    mine = w.issue("mine", labelled_by="me")
    theirs = w.issue("theirs", labelled_by="ana")
    unmapped = w.issue("ops", team="OPS", labelled_by="me")
    await w.poll()
    rows = (await api.get("/api/linear/issues")).json()
    assert [r["issue_id"] for r in rows] == [unmapped.id, theirs.id, mine.id]
    by_id = {r["issue_id"]: r for r in rows}
    m = by_id[mine.id]
    assert (m["intake"], m["repo"], m["team_key"]) == ("admitted", "app", "ENG")
    assert m["task_id"] and m["workflow_status"] == "active" and m["pr_url"] is None
    assert m["title"] == "mine" and m["state_name"]
    t = by_id[theirs.id]
    assert (t["intake"], t["reason"]) == ("needs_confirmation", "labelled by Ana")
    assert t["task_id"] is None and t["workflow_status"] is None
    u = by_id[unmapped.id]
    assert (u["intake"], u["reason"]) == (
        "unroutable",
        "team OPS is not mapped to a repo",
    )
    assert u["fix"]
    r = await api.get(
        "/api/linear/issues",
        params=[("intake", "needs_confirmation"), ("intake", "unroutable")],
    )
    assert [x["issue_id"] for x in r.json()] == [unmapped.id, theirs.id]
    bad = await api.get("/api/linear/issues", params={"intake": "bogus"})
    assert bad.status_code == 422 and "bogus" in bad.text


async def test_issue_list_names_a_delivered_issues_pr(world, outbox_world):
    ow = outbox_world
    d = await ow.delivery(at="delivered")
    intake = LinearIntake(world.engine, transport=ow.transport, outbox=ow.outbox)
    app = make_app(world, lambda: intake)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://sb", headers=H
    ) as api:
        rows = (await api.get("/api/linear/issues")).json()
    (row,) = rows
    assert row["issue_id"] == d.issue_id and row["workflow_status"] == "delivered"
    assert row["pr_url"] and row["pr_url"].startswith("https://github.com/")


# --- (1) the key, (10) guards ---------------------------------------------------


async def test_no_response_holds_the_key(api, linear_world, rec):
    w = linear_world
    issue = await waiting(w)
    _, task_id, ops = await delivered_with_ops(w)
    await api.get("/api/linear")
    await api.get("/api/linear/issues")
    await api.post("/api/linear/poll")
    await api.post(f"/api/linear/issues/{issue.id}/start")
    await api.post(f"/api/linear/issues/{issue.id}/start")  # 409
    await api.post("/api/linear/issues/nope/start")  # 404
    await api.post("/api/linear/deliver", json={"issue": "ENG-999"})  # 422
    await api.post("/api/linear/deliver", json={"issue": "lin_api_" + "B" * 40})
    await api.post(f"/api/linear/ops/{ops[0].id}/retry")  # 409
    await api.get(f"/api/tasks/{task_id}")
    w.linear_fake.fail("SbViewer", "http401", times=2)  # final fixes (1): confirmed
    await api.post("/api/linear/poll")
    await api.get("/api/linear")
    await api.post("/api/linear/deliver", json={"issue": "ENG-1"})
    assert len(rec.seen) == 13
    leaks = [s for s in rec.seen if workflow_fixtures.LINEAR_KEY in s]
    assert leaks == []
    # The pasted key-shaped text is echoed nowhere either (422, not echoed).
    assert all("lin_api_" not in s for s in rec.seen)


async def test_linear_routes_keep_the_tailscale_and_origin_guards(api, linear_world):
    for method, path in [
        ("GET", "/api/linear"),
        ("GET", "/api/linear/issues"),
        ("POST", "/api/linear/poll"),
        ("POST", "/api/linear/deliver"),
        ("POST", "/api/linear/issues/x/start"),
        ("POST", "/api/linear/ops/x/retry"),
    ]:
        r = await api.request(method, path, headers={"Tailscale-User-Login": "x@y"})
        assert r.status_code == 403, (method, path)
        if method == "POST":
            r = await api.request(
                method, path, headers={"Origin": "https://evil.example"}
            )
            assert r.status_code == 403, (method, path)
    assert linear_world.linear_fake.requests == []


def test_every_linear_route_is_async(world):
    router = api_router(world.manager, engine=world.engine)
    routes = [r for r in router.routes if isinstance(r, APIRoute)]
    linear = [r for r in routes if r.path.startswith("/linear")]
    assert {r.path for r in linear} == {
        "/linear",
        "/linear/issues",
        "/linear/issues/{issue_id}/start",
        "/linear/deliver",
        "/linear/poll",
        "/linear/ops/{op_id}/retry",
    }
    assert all(inspect.iscoroutinefunction(r.endpoint) for r in linear)


# M4L final fixes (22): the Needs-you gate card of a Linear delivery names
# the issue ("Linear issue ENG-1", as the Telegram head does: ruling D3),
# never the Linear title; other deliveries keep the task title.
async def test_final_gate_card_names_the_linear_issue(api, linear_world):
    from switchboard.compose import questions as cq

    w = linear_world
    issue = w.issue("A title from Linear", labelled_by="me")
    await w.poll()
    task_id = w.row(issue.id).task_id
    wf_id = w.workflow(task_id)["id"]
    # 031 Task 14: the composed task's question (was Deliver's plan gate)
    with w.core.tx():
        cq.raise_ask_tx(w.core, task_id, question="Which?", options=["A", "B"])
    assert w.w.question(wf_id) is not None
    inbox = (await api.get("/api/inbox")).json()
    (q,) = [q for q in inbox["questions"] if q.get("task_id") == task_id]
    assert q["task_title"] == f"Linear issue {issue.identifier}"
    assert "A title from Linear" not in json.dumps(q)


# M4L final fixes (8): the Settings card's repo -> team mapping table reads
# the repos' linear_team and linear_project.
async def test_final_repos_carry_the_linear_mapping(api, linear_world):
    linear_world.w.set_repo(linear_team="ENG", linear_project="Web")
    (repo,) = (await api.get("/api/repos")).json()
    assert (repo["linear_team"], repo["linear_project"]) == ("ENG", "Web")


# M4L final fixes (9, 17, 18): `on` says whether Linear is configured
# (the dashboard no longer guesses from max_open); `waiting` counts issues
# waiting for a slot (shown passively, not in Needs you); `next_poll_at`
# says when the daemon polls next (None while paused or never polled).
async def test_final_status_on_waiting_and_next_poll(api, linear_world, world):
    w = linear_world.with_settings(max_open=1)
    st = (await api.get("/api/linear")).json()
    assert st["on"] is True and st["next_poll_at"] is None and st["waiting"] == 0
    w.issue("a", labelled_by="me")
    w.issue("b", labelled_by="me")
    st = (await api.post("/api/linear/poll")).json()
    assert st["waiting"] == 1 and st["open"] == 1
    assert st["next_poll_at"] == w.iso(w.w.config.settings.linear.poll_seconds)
    w.linear_fake.fail("SbViewer", "http500")
    w.clock.tick(5)
    st = (await api.post("/api/linear/poll")).json()
    assert st["next_poll_at"] == st["backoff_until"]
    w.linear_fake.fail("SbViewer", "http401", times=2)
    st = (await api.post("/api/linear/poll")).json()
    assert st["problem"] and st["next_poll_at"] is None  # paused
    app = make_app(world, None)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://sb", headers=H
    ) as off:
        st = (await off.get("/api/linear")).json()
    assert st["on"] is False and st["next_poll_at"] is None


# M4L final fixes (18): the task's Linear block carries the row's intake.
async def test_final_link_carries_the_intake(api, linear_world):
    w = linear_world
    issue = w.issue("x", labelled_by="me")
    await w.poll()
    task_id = w.row(issue.id).task_id
    link = (await api.get(f"/api/tasks/{task_id}")).json()["linear"]
    assert link["intake"] == "admitted"
