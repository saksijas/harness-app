"""M4b Task 12: the stack-review API (create, list, read, start, rerun,
"Check now", the Markdown export), the inbox's `stack_reviews` and the task
detail's `stack_review_id`, served by the real `api_router` (its Tailscale +
same-origin guards and trimmed 422s) over Task 10's `stack_world` (real
Core, RunManager and DeliveryEngine with StackKind, a real three-PR stack
behind the bare "GitHub" remote with refs/pull heads, the fake gh in
read-only mode, FakeRuntime reviewers). One Core, one writer: the routes run
on the test's event loop, as in the daemon.

Failure modes, written down before the code (plan Task 12, the drift audit
and the controller rulings):
(1) a refused request is a 500, loses `kind`/`reason`/`fix`/
    `suggested_order`, or writes rows; `not_draft`/`running` are not 409;
    an unknown review on start/rerun is not 404; a malformed body (no PRs,
    an unknown key, 41 items) is not the trimmed 422;
(2) an unknown review is not 404; `?snapshot=` naming another review's
    snapshot is served (leaked) or reaches GitHub before the 404;
(3) freshness: a GET calls gh inside the 60 s cache, a running review's GET
    calls gh at all, two concurrent GETs make two rounds, "Check now" twice
    within 10 s makes two rounds, a moved head reads `current`;
(4) the export is not `text/markdown`, has no `Content-Disposition`, does
    not open with the stale block for a stale snapshot, differs from Task
    8's `render_markdown`, or answers 200 for a PR outside the snapshot;
(5) task detail: a manual task's detail changes shape (a
    `stack_review_id` key appears); a stack task's detail lacks the review
    id (draft or started) or carries a delivery read model (the dashboard
    would draw a delivery timeline for a review);
(6) inbox: a completed review of the last 7 days is missing (or an older
    one listed), its finding counts are wrong; the stack gate question has
    no task title;
(7) read model: findings land under the wrong PR, the combined block
    exists for a single-PR review, notes are mixed with findings, step
    states or verdicts are missing; untrusted text (PR titles, findings,
    notes) is altered or turned into markup instead of returned as data; a
    URL field holds a URL GitHub or an agent supplied instead of one of
    Task 8's builders (`https://github.com/<slug>/...` only);
(8) a rerun is not the new snapshot, the old one is not superseded or not
    readable by `?snapshot=`; the history lacks a snapshot or its counts;
(9) the list is not newest first or accepts `limit` outside 1..200;
(10) a stack route skips the Tailscale or same-origin guard, or is a sync
    def (SQLite off the loop); anything is written to GitHub.
The regenerated `openapi.json` matching the code is tests/test_openapi.py.
"""

import asyncio
import inspect
import json
from datetime import timedelta

import httpx
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute

from switchboard.core.store import iso
from switchboard.web import stack_api
from switchboard.web.api import api_router, install_error_handlers
from switchboard.workflow import records
from switchboard.workflow.stack import export
from switchboard.workflow.stack import records as srec
from tests import workflow_fixtures

world = workflow_fixtures.world
stack_world = workflow_fixtures.stack_world

H = {"Tailscale-User-Login": "me@example.com"}
SLUG = "octo/app"
URLS = [f"https://github.com/{SLUG}/pull/{n}" for n in (11, 12, 13)]
EVIL = "[click](https://evil.example/x) <img src=x onerror=alert(1)> @octocat #1"
TABLES = (
    "stack_reviews", "stack_snapshots", "stack_snapshot_prs", "tasks",
    "workflows", "workflow_steps", "task_sources",
)  # fmt: skip


@pytest.fixture
async def api(stack_world):
    app = FastAPI()
    install_error_handlers(app)
    w = stack_world.w
    app.include_router(api_router(w.manager, engine=w.engine), prefix="/api")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://sb", headers=H
    ) as client:
        yield client


def counts(core) -> dict[str, int]:
    return {
        t: core.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in TABLES
    }


def pr_views(sw) -> int:
    return len(sw.gh_calls("pr", "view"))


def urls_in(obj) -> list[str]:
    """Every string value under a key named `url` or ending in `_url`/
    `permalink`."""
    out: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, str) and (
                k == "url" or k.endswith("_url") or k == "permalink"
            ):
                out.append(v)
            else:
                out += urls_in(v)
    elif isinstance(obj, list):
        for v in obj:
            out += urls_in(v)
    return out


def assert_read_only(sw) -> None:
    state = sw.w.gh_state()
    assert state.get("forbidden", []) == []
    assert {tuple(c[:2]) for c in state["calls"]} <= {
        ("pr", "view"), ("api", "user"), ("auth", "git-credential"),
    }  # fmt: skip


def pr_packet(sw, number: int, **over) -> dict:
    return {
        "id": "p1",
        "scope": "pr",
        "pr_number": number,
        "prs": [],
        "commit": sw.head(number),
        "severity": "Critical",
        "file": "lock.py",
        "line_start": 1,
        "line_end": 2,
        "evidence": "LOCK is never released",
        "acceptance_criterion": "LOCK is released",
        "required_correction": "release it",
        "required_tests": ["unlock test"],
        "summary_plain": "The lock leaks.",
        **over,
    }


def stack_packet(**over) -> dict:
    return {
        "id": "p1",
        "scope": "stack",
        "pr_number": None,
        "prs": [11, 13],
        "commit": None,
        "severity": "Important",
        "file": "api.py",
        "line_start": 1,
        "line_end": 2,
        "evidence": "c.py never calls api()",
        "acceptance_criterion": "c uses api",
        "required_correction": "call api()",
        "required_tests": ["c calls api"],
        "summary_plain": "Layers do not meet.",
        **over,
    }


async def complete(sw, a, *, packets=None, notes=None) -> None:
    """Allow the gate when there is one, then review every step in turn
    (approved unless `packets["pr12"]` / `packets["stack"]` names packets)."""
    packets, notes = packets or {}, notes or {}
    w = sw.w
    await w.advance(a.wf_id)
    q = w.question(a.wf_id)
    if q is not None and q.body.get("gate") == "stack_config":
        await w.answer(q.id, {"action": "allow"})
    step = w.open_step(a.wf_id)
    while step is not None:
        key = f"pr{step.input['pr_number']}" if step.kind == "review_pr" else "stack"
        await sw.review(step.id, packets=packets.get(key), notes=notes.get(key))
        step = w.open_step(a.wf_id)
    assert records.get_workflow(w.core, a.wf_id).status == "completed"


# --- (1) create and its refusals ------------------------------------------------


async def test_create_started_serves_the_snapshot_and_the_gate(api, stack_world):
    sw = stack_world
    w = sw.w
    title = sw.w.gh_state()["prs"]
    for p in title:
        if p["number"] == 11:
            p["title"] = EVIL
    w.set_gh(prs=title)
    r = await api.post("/api/stack-reviews", json={"prs": URLS})
    assert r.status_code == 201, r.text
    await w.settle()
    rv = r.json()
    assert rv["id"].startswith("sr_") and rv["repo"] == "app"
    assert rv["repo_slug"] == SLUG and rv["draft_task_id"] is None
    assert [p["number"] for p in rv["prs"]] == [11, 12, 13]
    assert [p["url"] for p in rv["prs"]] == URLS
    assert set(rv["personas"]) == {"pr", "stack"}
    assert rv["personas"]["pr"]["name"] == "Stack Reviewer"
    snap = rv["snapshot"]
    assert snap["seq"] == 1 and snap["workflow_status"] == "active"
    assert snap["freshness"] == "current" and snap["superseded_by"] is None
    assert [p["number"] for p in snap["prs"]] == [11, 12, 13]
    assert [p["position"] for p in snap["prs"]] == [1, 2, 3]
    # The PR title GitHub sent is returned as data, untouched.
    assert snap["prs"][0]["title"] == EVIL
    assert snap["prs"][2]["agent_config_paths"] == [".claude/settings.json"]
    assert snap["agent_config_paths"] == [".claude/settings.json"]
    assert snap["combined"] is not None
    assert [h["seq"] for h in rv["history"]] == [1]
    # Every URL is one of Task 8's builders over the slug.
    for u in urls_in(rv):
        assert u.startswith(f"https://github.com/{SLUG}/"), u
    assert "evil" not in json.dumps(urls_in(rv))
    p1 = snap["prs"][0]
    assert p1["url"] == URLS[0]
    assert p1["compare_url"] == export.compare_link(
        SLUG, p1["diff_base_sha"], p1["head_sha"]
    )
    assert p1["commits"] and all(
        c["url"] == export.commit_link(SLUG, c["sha"]) for c in p1["commits"]
    )
    # The gate: waiting on the operator, the question in the inbox with its
    # task title; the task detail links the review and draws no delivery.
    got = (await api.get(f"/api/stack-reviews/{rv['id']}")).json()["snapshot"]
    q = w.question(snap["workflow_id"])
    assert q is not None and got["question_id"] == q.id
    inbox = (await api.get("/api/inbox")).json()
    gate = [x for x in inbox["questions"] if x["id"] == q.id]
    assert gate and gate[0]["task_title"].startswith("Stack review: octo/app")
    # M4b final fix 6: the question names its workflow kind (the dashboard
    # titles and labels a stack review's questions by it), on every route.
    assert gate[0]["workflow_kind"] == "review_stack"
    one = (await api.get(f"/api/questions/{q.id}")).json()
    assert one["workflow_kind"] == "review_stack"
    d = (await api.get(f"/api/tasks/{snap['task_id']}")).json()
    assert d["stack_review_id"] == rv["id"] and d["delivery"] is None
    assert_read_only(sw)


async def test_wrong_order_is_422_with_the_suggestion_and_writes_nothing(
    api, stack_world
):
    before = counts(stack_world.core)
    r = await api.post("/api/stack-reviews", json={"prs": list(reversed(URLS))})
    assert r.status_code == 422, r.text
    d = r.json()["detail"]
    assert set(d) == {"kind", "reason", "fix", "suggested_order"}
    assert d["kind"] == "wrong_order" and d["reason"] and d["fix"]
    assert d["suggested_order"] == [11, 12, 13]
    assert counts(stack_world.core) == before


@pytest.mark.parametrize(
    "body",
    [
        {"prs": ["https://gitlab.com/octo/app/pull/1"]},
        {"prs": [URLS[0], URLS[0]]},
    ],
)
async def test_input_refusals_are_422_with_kind(api, stack_world, body):
    before = counts(stack_world.core)
    r = await api.post("/api/stack-reviews", json=body)
    assert r.status_code == 422, r.text
    d = r.json()["detail"]
    assert d["kind"] in ("bad_url", "duplicate") and d["fix"]
    assert counts(stack_world.core) == before


@pytest.mark.parametrize(
    "body",
    [
        {"prs": []},
        {"prs": URLS, "extra": 1},
        {"prs": [URLS[0]] * 41},
        {"prs": URLS, "personas": {"build": "x"}},
        {"prs": ["x" * 2001]},
    ],
)
async def test_malformed_bodies_are_the_trimmed_422(api, stack_world, body):
    before = counts(stack_world.core)
    r = await api.post("/api/stack-reviews", json=body)
    assert r.status_code == 422, r.text
    # M4b final fix 9 (deliberate): the refusal shape, not FastAPI's list.
    assert r.json()["detail"]["kind"] == "bad_request"
    assert len(r.text) < 5000
    assert counts(stack_world.core) == before


async def test_draft_then_start_then_conflicts(api, stack_world):
    sw = stack_world
    w = sw.w
    r = await api.post("/api/stack-reviews", json={"prs": URLS, "start": False})
    assert r.status_code == 201, r.text
    rv = r.json()
    assert rv["snapshot"] is None and rv["draft_task_id"] and rv["history"] == []
    draft = rv["draft_task_id"]
    d = (await api.get(f"/api/tasks/{draft}")).json()
    assert d["stack_review_id"] == rv["id"] and d["delivery"] is None
    # A draft has nothing to rerun.
    r = await api.post(f"/api/stack-reviews/{rv['id']}/rerun")
    assert r.status_code == 409 and r.json()["detail"]["kind"] == "not_draft"
    r = await api.post(f"/api/stack-reviews/{rv['id']}/start")
    assert r.status_code == 200, r.text
    started = r.json()
    assert started["draft_task_id"] is None
    assert started["snapshot"]["task_id"] == draft
    d = (await api.get(f"/api/tasks/{draft}")).json()
    assert d["stack_review_id"] == rv["id"]
    before = counts(w.core)
    r = await api.post(f"/api/stack-reviews/{rv['id']}/start")
    assert r.status_code == 409 and r.json()["detail"]["kind"] == "not_draft"
    r = await api.post(f"/api/stack-reviews/{rv['id']}/rerun")
    assert r.status_code == 409 and r.json()["detail"]["kind"] == "running"
    assert counts(w.core) == before
    await w.settle()
    assert_read_only(sw)


@pytest.mark.parametrize("action", ["start", "rerun", "check"])
async def test_actions_on_an_unknown_review_are_404(api, action):
    r = await api.post(f"/api/stack-reviews/sr_000000000000/{action}")
    assert r.status_code == 404, r.text


# --- (2) reads and leaks --------------------------------------------------------


async def test_unknown_review_and_another_reviews_snapshot_are_404(api, stack_world):
    sw = stack_world
    a = sw.admit(prs=(11,))
    b = sw.admit(prs=(11, 12), first_step="review_pr")
    await complete(sw, a)
    assert (await api.get("/api/stack-reviews/sr_000000000000")).status_code == 404
    sw.w.clock.tick(120)  # outside the cache: a leak would reach GitHub
    n = pr_views(sw)
    r = await api.get(f"/api/stack-reviews/{b.review_id}?snapshot={a.snapshot_id}")
    assert r.status_code == 404
    r = await api.get(
        f"/api/stack-reviews/{b.review_id}/export.md?snapshot={a.snapshot_id}"
    )
    assert r.status_code == 404
    r = await api.get(f"/api/stack-reviews/{b.review_id}?snapshot=ss_000000000000")
    assert r.status_code == 404
    assert pr_views(sw) == n
    ok = await api.get(f"/api/stack-reviews/{a.review_id}?snapshot={a.snapshot_id}")
    assert ok.status_code == 200 and ok.json()["snapshot"]["id"] == a.snapshot_id


# --- (3) freshness on read and "Check now" --------------------------------------


async def test_freshness_is_cached_spaced_and_never_checks_a_running_review(
    api, stack_world
):
    sw = stack_world
    w = sw.w
    a = sw.admit(prs=(11, 12), first_step="review_pr")
    await w.advance(a.wf_id)
    n = pr_views(sw)
    r = await api.get(f"/api/stack-reviews/{a.review_id}")
    assert r.status_code == 200 and r.json()["snapshot"]["workflow_status"] == "active"
    w.clock.tick(120)
    await api.get(f"/api/stack-reviews/{a.review_id}")
    await api.post(f"/api/stack-reviews/{a.review_id}/check")
    assert pr_views(sw) == n  # running: never checked
    await complete(sw, a)
    n = pr_views(sw)  # the finish checked
    await api.get(f"/api/stack-reviews/{a.review_id}")
    assert pr_views(sw) == n  # within 60 s of the finish check
    w.clock.tick(61)
    await asyncio.gather(
        api.get(f"/api/stack-reviews/{a.review_id}"),
        api.get(f"/api/stack-reviews/{a.review_id}"),
    )
    assert pr_views(sw) == n + 2  # one round (one view per PR), not two
    await api.get(f"/api/stack-reviews/{a.review_id}")
    assert pr_views(sw) == n + 2
    w.clock.tick(5)
    r = await api.post(f"/api/stack-reviews/{a.review_id}/check")
    # M4b final fix 10 (deliberate): inside the spacing is a visible 429.
    assert r.status_code == 429 and pr_views(sw) == n + 2  # within 10 s
    w.clock.tick(6)
    was = sw.head(12)
    now = sw.move(12)
    r = await api.post(f"/api/stack-reviews/{a.review_id}/check")
    assert pr_views(sw) == n + 4
    snap = r.json()["snapshot"]
    assert snap["freshness"] == "stale" and snap["checked_at"]
    assert {"pr": 12, "field": "head", "was": was, "now": now} in snap["changes"]
    assert_read_only(sw)


# --- (4) the export ---------------------------------------------------------------


async def test_export_is_markdown_and_opens_with_the_stale_block(api, stack_world):
    sw = stack_world
    w = sw.w
    a = sw.admit()
    await complete(
        sw, a, packets={"pr12": [pr_packet(sw, 12)], "stack": [stack_packet()]}
    )
    r = await api.get(f"/api/stack-reviews/{a.review_id}/export.md")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "text/markdown; charset=utf-8"
    assert r.headers["content-disposition"] == (
        f'inline; filename="stack-review-{a.review_id}.md"'
    )
    view = srec.load_stack_view(w.core, a.review_id)
    assert r.text == export.render_markdown(view)
    one = await api.get(f"/api/stack-reviews/{a.review_id}/export.md?pr=12")
    assert one.status_code == 200
    assert one.text == export.render_markdown(view, pr=12)
    assert "### Cross-stack" not in one.text and "### PR [#12]" in one.text
    missing = await api.get(f"/api/stack-reviews/{a.review_id}/export.md?pr=99")
    assert missing.status_code == 404
    unknown = await api.get("/api/stack-reviews/sr_000000000000/export.md")
    assert unknown.status_code == 404
    # A head moves after the review: the next export (past the cache) is
    # stale and says so before any PR section.
    w.clock.tick(61)
    sw.move(11)
    r = await api.get(f"/api/stack-reviews/{a.review_id}/export.md")
    text = r.text
    assert "> **Stale:**" in text
    assert text.index("> **Stale:**") < text.index("### PR")
    assert_read_only(sw)


async def test_export_of_a_draft_says_not_started(api, stack_world):
    r = await api.post("/api/stack-reviews", json={"prs": URLS, "start": False})
    rv = r.json()
    e = await api.get(f"/api/stack-reviews/{rv['id']}/export.md")
    assert e.status_code == 200 and "Not started yet." in e.text
    assert (
        await api.get(f"/api/stack-reviews/{rv['id']}/export.md?pr=11")
    ).status_code == 404


# --- (5) task detail ----------------------------------------------------------------


async def test_a_manual_tasks_detail_keeps_its_shape(api, stack_world):
    core = stack_world.core
    task = core.create_task("t", "app", runtime="claude")
    d = (await api.get(f"/api/tasks/{task.id}")).json()
    assert "stack_review_id" not in d
    assert d["delivery"] is None and "linear" not in d


# --- (6) inbox ------------------------------------------------------------------------


async def test_inbox_lists_completed_reviews_of_the_last_week(api, stack_world):
    sw = stack_world
    w = sw.w
    old = sw.admit(prs=(11,))
    await complete(sw, old)
    w.clock.tick(8 * 86_400)
    a = sw.admit()
    running = sw.admit(prs=(11, 12), first_step="review_pr")
    await complete(
        sw, a, packets={"pr12": [pr_packet(sw, 12)], "stack": [stack_packet()]}
    )
    await w.advance(running.wf_id)
    inbox = (await api.get("/api/inbox")).json()
    got = inbox["stack_reviews"]
    assert [x["id"] for x in got] == [a.review_id]
    item = got[0]
    assert item["repo_slug"] == SLUG and item["numbers"] == [11, 12, 13]
    latest = item["latest"]
    assert latest["id"] == a.snapshot_id and latest["workflow_status"] == "completed"
    assert latest["findings"] == 2 and latest["critical"] == 1
    assert latest["freshness"] == "current"


# --- (7) the read model -----------------------------------------------------------


async def test_read_model_places_findings_notes_and_verdicts(api, stack_world):
    sw = stack_world
    a = sw.admit()
    await complete(
        sw,
        a,
        packets={
            "pr12": [pr_packet(sw, 12, summary_plain=EVIL, evidence=EVIL)],
            "stack": [stack_packet()],
        },
        notes={
            "pr12": [{"pr_number": 12, "file": "lock.py", "line": 1, "text": EVIL}],
            "stack": [{"pr_number": None, "file": None, "line": None, "text": "n"}],
        },
    )
    rv = (await api.get(f"/api/stack-reviews/{a.review_id}")).json()
    snap = rv["snapshot"]
    assert snap["workflow_status"] == "completed"
    assert snap["waiting_reason"] is None and snap["question_id"] is None
    by = {p["number"]: p for p in snap["prs"]}
    assert all(by[n]["step_state"] == "succeeded" for n in by)
    assert by[11]["verdict"] == "approved" and by[11]["findings"] == []
    assert by[12]["verdict"] == "corrections_required"
    assert by[12]["summary_plain"] == "Reviewed."
    [f] = by[12]["findings"]
    assert f["kind"] == "packet" and f["scope"] == "pr" and f["pr_number"] == 12
    assert f["summary_plain"] == EVIL  # data, untouched
    assert f["details"] == {
        "evidence": EVIL,
        "acceptance_criterion": "LOCK is released",
        "required_correction": "release it",
        "required_tests": ["unlock test"],
    }
    assert f["severity"] == "Critical" and f["file"] == "lock.py"
    assert f["reviewed_sha"] == by[12]["head_sha"]
    assert f["permalink"] == export.permalink(SLUG, by[12]["head_sha"], "lock.py", 1, 2)
    assert f["commit_url"] == export.commit_link(SLUG, sw.head(12))
    [n12] = by[12]["notes"]
    assert n12["kind"] == "note" and n12["summary_plain"] == EVIL
    assert by[13]["findings"] == [] and by[13]["notes"] == []
    comb = snap["combined"]
    assert comb["step_state"] == "succeeded"
    assert comb["verdict"] == "corrections_required"
    [cf] = comb["findings"]
    assert cf["scope"] == "stack" and cf["prs"] == [11, 13]
    assert cf["reviewed_sha"] == snap["top_head_sha"]
    assert cf["commit_url"] is None
    [cn] = comb["notes"]
    assert cn["summary_plain"] == "n" and cn["pr_number"] is None
    assert rv["history"] == [
        {
            "id": a.snapshot_id,
            "seq": 1,
            "taken_at": snap["taken_at"],
            "freshness": "current",
            "workflow_status": "completed",
            "findings": 2,
            "critical": 1,
        }
    ]
    for u in urls_in(rv):
        assert u.startswith(f"https://github.com/{SLUG}/"), u
    assert "evil" not in json.dumps(urls_in(rv))


async def test_a_single_pr_review_has_no_combined_block(api, stack_world):
    sw = stack_world
    a = sw.admit(prs=(11,))
    await complete(sw, a)
    snap = (await api.get(f"/api/stack-reviews/{a.review_id}")).json()["snapshot"]
    assert snap["combined"] is None and len(snap["prs"]) == 1


async def test_a_running_review_names_its_open_step(api, stack_world):
    sw = stack_world
    a = sw.admit(prs=(11, 12), first_step="review_pr")
    await sw.w.advance(a.wf_id)
    snap = (await api.get(f"/api/stack-reviews/{a.review_id}")).json()["snapshot"]
    by = {p["number"]: p for p in snap["prs"]}
    assert by[11]["step_state"] == "running" and by[12]["step_state"] is None
    assert by[11]["verdict"] is None and snap["combined"]["step_state"] is None
    # M4b final fix 8: the running step's run, for the live activity link.
    run = sw.w.run_of(a.first_step_id)
    assert snap["run_id"] == run.id
    await complete(sw, a)
    done = (await api.get(f"/api/stack-reviews/{a.review_id}")).json()["snapshot"]
    assert done["run_id"] is None


# --- M4b final fixes 9 and 10: error shapes and "Check now" ---------------------
# Failure modes, written first: a stack route answers an error whose detail
# is a string or a list (the page then shows "[object Object]" or nothing it
# can act on); "Check now" on a running review or inside the spacing does
# nothing visible; "Check now" checks the latest snapshot while the page
# shows an older one (or another review's).


def assert_shape(r, status: int, kind: str) -> dict:
    assert r.status_code == status, r.text
    d = r.json()["detail"]
    assert isinstance(d, dict) and d["kind"] == kind, d
    assert isinstance(d["reason"], str) and d["reason"]
    assert isinstance(d["fix"], str) and d["fix"]
    return d


async def test_every_stack_error_is_the_refusal_shape(api, stack_world):
    sw = stack_world
    a = sw.admit(prs=(11,))
    await complete(sw, a)
    rid = a.review_id
    for method, path in (
        ("GET", "/api/stack-reviews/sr_000000000000"),
        ("GET", "/api/stack-reviews/sr_000000000000/export.md"),
        ("POST", "/api/stack-reviews/sr_000000000000/start"),
        ("POST", "/api/stack-reviews/sr_000000000000/rerun"),
        ("POST", "/api/stack-reviews/sr_000000000000/check"),
        ("GET", f"/api/stack-reviews/{rid}?snapshot=ss_000000000000"),
        ("GET", f"/api/stack-reviews/{rid}/export.md?pr=99"),
    ):
        assert_shape(await api.request(method, path), 404, "not_found")
    for body in ({"prs": []}, {"prs": URLS, "extra": 1}, {"prs": ["x" * 2001]}):
        d = assert_shape(await api.post("/api/stack-reviews", json=body), 422,
                         "bad_request")  # fmt: skip
        assert len(d["reason"]) <= 1000
    r = await api.get("/api/stack-reviews?limit=0")
    assert_shape(r, 422, "bad_request")


async def test_no_engine_errors_are_the_refusal_shape(stack_world):
    w = stack_world.w
    guard = w.manager.workflow_guard
    w.manager.workflow_guard = None
    try:
        app = FastAPI()
        install_error_handlers(app)
        app.include_router(api_router(w.manager, engine=None), prefix="/api")
    finally:
        w.manager.workflow_guard = guard
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://sb", headers=H
    ) as client:
        r = await client.post("/api/stack-reviews", json={"prs": URLS})
        d = assert_shape(r, 409, "not_running")
        assert d["reason"] == "stack reviews are not running"


async def test_check_now_says_why_it_did_not_check(api, stack_world):
    sw = stack_world
    w = sw.w
    a = sw.admit(prs=(11,), first_step="review_pr")
    await w.advance(a.wf_id)
    n = pr_views(sw)
    d = assert_shape(
        await api.post(f"/api/stack-reviews/{a.review_id}/check"), 409, "running"
    )
    assert "running" in d["reason"]
    await complete(sw, a)  # the finish checked
    w.clock.tick(3)
    r = await api.post(f"/api/stack-reviews/{a.review_id}/check")
    d = assert_shape(r, 429, "too_soon")
    assert d["fix"] == "try again in 7 s" and r.headers["retry-after"] == "7"
    assert pr_views(sw) == n + 1  # only the finish's check
    w.clock.tick(8)
    r = await api.post(f"/api/stack-reviews/{a.review_id}/check")
    assert r.status_code == 200 and pr_views(sw) == n + 2


async def test_check_now_checks_the_snapshot_shown(api, stack_world):
    sw = stack_world
    w = sw.w
    a = sw.admit(prs=(11,))
    await complete(sw, a)
    w.clock.tick(61)
    r = await api.post(f"/api/stack-reviews/{a.review_id}/rerun")
    assert r.status_code == 200, r.text
    new = r.json()["snapshot"]["id"]
    w.clock.tick(61)
    before = srec.get_snapshot(w.core, a.snapshot_id).checked_at
    r = await api.post(
        f"/api/stack-reviews/{a.review_id}/check?snapshot={a.snapshot_id}"
    )
    assert r.status_code == 200, r.text
    assert r.json()["snapshot"]["id"] == a.snapshot_id  # the one shown
    assert srec.get_snapshot(w.core, a.snapshot_id).checked_at != before
    other = sw.admit(prs=(11,))
    r = await api.post(
        f"/api/stack-reviews/{a.review_id}/check?snapshot={other.snapshot_id}"
    )
    assert_shape(r, 404, "not_found")
    assert new != a.snapshot_id


# --- (8) rerun and history ---------------------------------------------------------


async def test_rerun_serves_the_new_snapshot_and_keeps_the_old(api, stack_world):
    sw = stack_world
    w = sw.w
    r = await api.post("/api/stack-reviews", json={"prs": URLS[:2]})
    assert r.status_code == 201, r.text
    rv = r.json()
    first = rv["snapshot"]
    wf_id = first["workflow_id"]

    class A:  # what `complete` reads
        pass

    a = A()
    a.wf_id = wf_id
    await complete(sw, a)
    r = await api.post(f"/api/stack-reviews/{rv['id']}/rerun")
    assert r.status_code == 200, r.text
    again = r.json()
    assert again["snapshot"]["seq"] == 2 and again["snapshot"]["id"] != first["id"]
    assert again["snapshot"]["task_id"] != first["task_id"]
    assert [h["seq"] for h in again["history"]] == [2, 1]
    old = (
        await api.get(f"/api/stack-reviews/{rv['id']}?snapshot={first['id']}")
    ).json()["snapshot"]
    assert old["id"] == first["id"]
    assert old["superseded_by"] == again["snapshot"]["id"]
    await w.settle()
    assert_read_only(sw)


# --- (9) the list ---------------------------------------------------------------------


async def test_list_is_newest_first_and_bounded(api, stack_world):
    sw = stack_world
    a = sw.admit(prs=(11,))
    sw.w.clock.tick(1)
    b = sw.admit(prs=(11, 12), first_step="review_pr")
    got = (await api.get("/api/stack-reviews")).json()
    assert [x["id"] for x in got] == [b.review_id, a.review_id]
    assert got[0]["numbers"] == [11, 12]
    assert got[0]["latest"]["id"] == b.snapshot_id
    assert got[0]["latest"]["workflow_status"] == "active"
    one = (await api.get("/api/stack-reviews?limit=1")).json()
    assert [x["id"] for x in one] == [b.review_id]
    for bad in (0, 201):
        assert (await api.get(f"/api/stack-reviews?limit={bad}")).status_code == 422


async def test_the_inbox_window_is_seven_days(stack_world):
    """`ready_reviews` is asked for `now - 7 days` in Core's ISO format."""
    core = stack_world.core
    assert stack_api.inbox_since(core) == iso(core.clock() - timedelta(days=7))


# --- (10) guards ----------------------------------------------------------------------


async def test_stack_routes_are_guarded_and_async(stack_world):
    w = stack_world.w
    app = FastAPI()
    app.include_router(api_router(w.manager, engine=w.engine), prefix="/api")
    paths = [
        ("GET", "/api/stack-reviews"),
        ("POST", "/api/stack-reviews"),
        ("GET", "/api/stack-reviews/sr_x"),
        ("POST", "/api/stack-reviews/sr_x/start"),
        ("POST", "/api/stack-reviews/sr_x/rerun"),
        ("POST", "/api/stack-reviews/sr_x/check"),
        ("GET", "/api/stack-reviews/sr_x/export.md"),
    ]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://sb"
    ) as client:
        for method, path in paths:
            r = await client.request(method, path, json={"prs": URLS})
            assert r.status_code == 403, (method, path)
            if method == "GET":  # same-origin guards state changes (M1)
                continue
            r = await client.request(
                method,
                path,
                json={"prs": URLS},
                headers={**H, "Origin": "https://evil.example"},
            )
            assert r.status_code == 403, (method, path)
    stack_routes = [
        r
        for r in app.routes
        if isinstance(r, APIRoute) and r.path.startswith("/api/stack-reviews")
    ]
    assert len(stack_routes) == 7
    assert all(inspect.iscoroutinefunction(r.endpoint) for r in stack_routes)


async def test_reads_that_reach_github_are_same_origin_only(api, stack_world):
    """M4b final fix M1/M2. Failure modes: a cross-site page makes the
    operator's browser (Tailscale adds the login header) read a review or
    its export, which refreshes freshness and so spends `gh pr view` calls;
    the export is sniffed as HTML by a browser."""
    sw = stack_world
    a = sw.admit(prs=(11,))
    await complete(sw, a)
    sw.w.clock.tick(120)  # outside the cache: a read would reach GitHub
    n = pr_views(sw)
    for path in (
        f"/api/stack-reviews/{a.review_id}",
        f"/api/stack-reviews/{a.review_id}/export.md",
    ):
        for bad in ({"Sec-Fetch-Site": "cross-site"}, {"Origin": "https://e.x"}):
            r = await api.get(path, headers=bad)
            assert r.status_code == 403, (path, bad, r.text)
    assert pr_views(sw) == n
    r = await api.get(
        f"/api/stack-reviews/{a.review_id}/export.md",
        headers={"Sec-Fetch-Site": "same-origin"},
    )
    assert r.status_code == 200
    assert r.headers["x-content-type-options"] == "nosniff"


async def test_no_engine_is_a_409(stack_world):
    w = stack_world.w
    guard = w.manager.workflow_guard
    w.manager.workflow_guard = None
    try:
        app = FastAPI()
        app.include_router(api_router(w.manager, engine=None), prefix="/api")
    finally:
        w.manager.workflow_guard = guard
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://sb", headers=H
    ) as client:
        r = await client.post("/api/stack-reviews", json={"prs": URLS})
        assert r.status_code == 409
        assert (await client.get("/api/stack-reviews")).status_code == 200
