"""M4 Task 17: the delivery API over the shared `world` fixture (real Core,
RunManager, DeliveryEngine and AgentSteps, a real git repo behind a bare
"GitHub" remote, the fake gh, FakeRuntime workers), served by the real
`api_router` (its Tailscale + same-origin guards and the trimmed 422s).

031 Task 14: Deliver went with B. A delivery's creation, its refusals and
its plan edit went with it ((3), (4) and the M4 Wave 3 minors M4 and M6); a
dashboard deliver task is a composed task (tests/e2e/
test_compose_replaces_deliver.py). What a past delivery shows (its outputs,
candidates, receipts, verdicts, PR, timeline and the inbox) stays, read
from history rows (`world.history_delivery`).

Failure modes, written down first (plan Task 17):
(1) a manual task's detail changes shape: anything but `delivery: null` is
    added, or a field named `workflow` appears (plan review I8);
(2) an output id of another workflow is served (leaked) instead of 404;
(3) `PUT /plan` while no gate is pending changes anything (must be 409); a
    300 KB plan is stored or answered with a 300 KB error; the stored version
    is not `author: operator` / not MAX(version)+1; approving the older
    version succeeds (must be 409 naming the latest); the edit answers the
    gate by itself; the orchestrator approves a plan;
(4) a deliver task whose admission is refused writes a task (must be 422
    with `reason` and `fix`, nothing created); a start refused after creation
    is an error the caller retries by creating the task again (must be 201
    with the task id and the refusal); `start-delivery` on a manual task or a
    started delivery starts anything (409);
(5) receipts expose the daemon's log path, the runner description or an
    unredacted secret in the tail;
(6) the candidates list issues queries per candidate/validation (N+1);
(7) the workflow routes skip the Tailscale or same-origin guard;
(8) the repo settings omit the slug, validation commands, checklist or the
    draft switch; the inbox omits a delivered workflow's PR.
"""

import json
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from switchboard.config import (
    PublishConfig,
    ReviewConfig,
    ValidationCommand,
    ValidationConfig,
)
from switchboard.core.store import new_id
from switchboard.web import workflow_api as wapi
from switchboard.web.api import api_router, install_error_handlers
from switchboard.workflow import records as rec
from switchboard.workflow import transitions
from tests import workflow_fixtures

world = workflow_fixtures.world  # the shared fixture (Task 11b)

H = {"Tailscale-User-Login": "me@example.com"}
SECRET = "ghp_" + "A" * 36
LOG = "/state/validation/x/1.log"
PR_URL = "https://github.com/octo/app/pull/7"
BODY_FILE = "/state/publication/b.md"


@pytest.fixture
async def api(world):
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(api_router(world.manager, engine=world.engine), prefix="/api")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://sb", headers=H
    ) as client:
        yield client


def counts(core):
    return {
        t: core.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        for t in ("tasks", "workflows", "task_sources", "workflow_steps")
    }


async def create(api, world, **over):
    """POST /api/tasks with mode deliver (031 Task 14: a composed task)."""
    body = {
        "title": "Add a health endpoint",
        "repo": "app",
        "body": "Please add GET /health.",
        "mode": "deliver",
        "start": True,
        **over,
    }
    r = await api.post("/api/tasks", json=body)
    await world.settle()
    return r


# --- (4) creation, refusal, start --------------------------------------------


# M4 final product: a delivery's timeline is capped (a long-lived workflow
# must not ship every event it ever wrote on each detail poll).
async def test_delivery_timeline_keeps_the_newest_events_and_says_so(api, world):
    world.admittable()
    r = await create(api, world)
    assert r.status_code == 201, r.text
    task_id = r.json()["id"]
    wf = rec.workflow_for_task(world.core, task_id)
    d = (await api.get(f"/api/tasks/{task_id}")).json()
    assert d["delivery"]["events_truncated"] is False
    for i in range(wapi.TASK_EVENTS_LIMIT + 20):
        world.core.record_event("workflow", wf.id, "test.filler", n=i)
    d = (await api.get(f"/api/tasks/{task_id}")).json()
    assert d["delivery"]["events_truncated"] is True
    assert len(d["events"]) == wapi.TASK_EVENTS_LIMIT == 500
    # the newest kept, oldest first
    assert d["events"][-1]["n"] == wapi.TASK_EVENTS_LIMIT + 19
    assert d["events"][0]["n"] == 20


async def test_start_delivery_on_a_manual_task_is_409(api, world):
    t = world.core.create_task("manual", "app", body="x")
    r = await api.post(f"/api/tasks/{t.id}/start-delivery")
    assert r.status_code == 409
    r = await api.post("/api/tasks/t_nope/start-delivery")
    assert r.status_code == 404


# --- (3) plan edit and the gate ----------------------------------------------


# --- (2) outputs ---------------------------------------------------------------


async def test_output_of_another_workflow_is_404(api, world):
    a = world.history_delivery()
    other = world.history_delivery(title="Another")
    wf_a = a.wf_id
    plan_a = transitions.record_output(
        world.core, wf_id=wf_a, step_id=a.first_step_id, run_id=None,
        kind="plan", schema="switchboard.plan/1", author="agent",
        status="accepted", body={"summary_plain": "Plan"}, text="# Plan",
        sha256="0" * 64, problems=[], version=1,
    )  # fmt: skip
    r = await api.get(f"/api/workflows/{wf_a}/outputs/{plan_a}")
    assert r.status_code == 200 and r.json()["kind"] == "plan"
    assert r.json()["schema_id"] == "switchboard.plan/1"
    r = await api.get(f"/api/workflows/{other.wf_id}/outputs/{plan_a}")
    assert r.status_code == 404 and plan_a in r.text and "Plan" not in r.text


# --- (1) manual tasks ----------------------------------------------------------


async def test_manual_task_detail_has_null_delivery(api, world):
    t = world.core.create_task("manual", "app", body="x")
    d = (await api.get(f"/api/tasks/{t.id}")).json()
    # 031 Task 10 (deliberate): `workflow` is the tasks.workflow column (the
    # name plan review I8 kept for it), never the delivery object
    assert d["delivery"] is None and d["workflow"] == "manual"
    assert set(d) == {
        "id", "title", "body", "repo", "linear_id", "parent_id", "status",
        "queue_pos", "phase", "default_runtime", "worktree", "branch",
        "created_at", "mode", "persona_id", "runs", "events", "delivery",
        "short_title",  # repolish Task 3
        "origin",  # repolish Task 24
        "stage", "next_action",  # P2e Task 3
        "workflow",  # 031 Task 10
    }  # fmt: skip
    assert d["events"] == world.core.events_for("task", t.id)


# --- (5) (6) candidates, receipts, verdicts, publication -----------------------


def seed_rows(world, wf_id, n=6, receipts=3):
    """Candidates, validations, receipts, verdicts and publication ops as
    Tasks 14 and 15 write them (raw SQL on the Task 1 tables)."""
    core = world.core
    wf = rec.get_workflow(core, wf_id)
    step = rec.steps_of(core, wf_id)[0]
    now = core.now()
    cands = []
    with core.tx():
        for seq in range(1, n + 1):
            cid = new_id("cd")
            cands.append(cid)
            step_id = new_id("st")  # one freeze step per candidate
            core.conn.execute(
                "INSERT INTO workflow_steps (id, workflow_id, seq, kind, state,"
                " created_at) VALUES (?, ?, ?, 'freeze', 'succeeded', ?)",
                (step_id, wf_id, 100 + seq, now),
            )
            core.conn.execute(
                "INSERT INTO candidates (id, workflow_id, step_id, seq, branch,"
                " head_sha, tree_sha, base_sha, target_ref, target_sha, changed_json,"
                " files_changed, insertions, deletions, status, created_at,"
                " updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 2, 0,"
                " 'frozen', ?, ?)",
                (
                    cid, wf_id, step_id, seq, wf.branch, f"{seq:x}" * 40,
                    "t" * 40, "b" * 40, "refs/switchboard/target/main", "b" * 40,
                    json.dumps([{"path": "a.py", "status": "M"}]), now, now,
                ),
            )  # fmt: skip
            vid = new_id("va")
            core.conn.execute(
                "INSERT INTO validations (id, candidate_id, attempt, status,"
                " config_digest, evidence_digest, started_at, finished_at)"
                " VALUES (?, ?, 1, 'passed', 'sha256:c', 'sha256:e', ?, ?)",
                (vid, cid, now, now),
            )
            for k in range(1, receipts + 1):
                core.conn.execute(
                    "INSERT INTO validation_receipts (id, validation_id, seq, name,"
                    " argv_json, cwd, required, network, status, exit_code,"
                    " timed_out, duration_ms, output_sha256, output_bytes,"
                    " output_tail, runner_json, receipt_sha256, started_at,"
                    " finished_at) VALUES (?, ?, ?, ?, ?, '.', 1, 0, 'passed', 0, 0,"
                    " 12, 'sha256:o', 40, ?, ?, 'sha256:r', ?, ?)",
                    (
                        new_id("vr"), vid, k, f"check{k}",
                        json.dumps(["pytest", "-q"]),
                        f"ok\r\n{SECRET}\r\n\x1b[0mdone  \n",
                        json.dumps({"log": LOG, "mode": "bwrap"}),
                        now, now,
                    ),
                )  # fmt: skip
            out = new_id("so")
            core.conn.execute(
                "INSERT INTO step_outputs (id, step_id, run_id, kind, schema, author,"
                " status, version, body_json, text, sha256, problems_json,"
                " created_at) VALUES (?, ?, NULL, 'verdict', 'switchboard.verdict/1',"
                " 'agent', 'accepted', NULL, '{}', NULL, 'h', '[]', ?)",
                (out, step.id, now),
            )
            core.conn.execute(
                "INSERT INTO verdicts (id, candidate_id, step_id, run_id, output_id,"
                " runtime, account, persona_id, verdict, reviewed_sha, base_sha,"
                " evidence_digest, status, packets_json, resolved_json, notes_json,"
                " summary_plain, created_at) VALUES (?, ?, ?, NULL, ?, 'codex',"
                " 'codex-a', NULL, 'changes_requested', ?, ?, 'sha256:e',"
                " 'accepted', ?, '[]', '[]', 'Needs a test.', ?)",
                (
                    new_id("vd"), cid, step.id, out, f"{seq:x}" * 40,
                    "b" * 40,
                    json.dumps([{"id": "p1", "summary_plain": "Add a test.",
                                 "technical": "tests/test_health.py missing"}]),
                    now,
                ),
            )  # fmt: skip
        core.conn.execute(
            "INSERT INTO publication_ops (id, workflow_id, candidate_id, kind, op_key,"
            " state, attempts, request_json, receipt_json, error, created_at,"
            " updated_at) VALUES (?, ?, ?, 'pr', ?, 'succeeded', 1, ?, ?, NULL, ?, ?)",
            (
                new_id("po"), wf_id, cands[-1], f"pr:{wf_id}",
                json.dumps({"body_file": "/state/publication/b.md"}),
                json.dumps({"kind": "pr", "number": 7, "url": PR_URL,
                            "head_sha": "f" * 40, "draft": False, "adopted": False,
                            "not_approved": False, "body_file": BODY_FILE}),
                now, now,
            ),
        )  # fmt: skip
    return cands


async def test_candidates_receipts_and_verdicts(api, world):
    d = world.history_delivery()
    cands = seed_rows(world, d.wf_id)
    queries: list[str] = []
    world.core.conn.set_trace_callback(queries.append)
    try:
        r = await api.get(f"/api/workflows/{d.wf_id}/candidates")
    finally:
        world.core.conn.set_trace_callback(None)
    assert r.status_code == 200, r.text
    got = r.json()
    assert [c["id"] for c in got] == list(reversed(cands))  # newest first
    selects = [q for q in queries if q.lstrip().upper().startswith("SELECT")]
    assert len(selects) <= 6, selects  # no N+1 (6 candidates x 3 receipts)
    c = got[0]
    assert (c["head_sha"], c["base_sha"], c["tree_sha"]) == (
        "6" * 40,
        "b" * 40,
        "t" * 40,
    )
    rc = c["validations"][0]["receipts"]
    assert [x["name"] for x in rc] == ["check1", "check2", "check3"]
    tail = rc[0]["output_tail"]
    assert SECRET not in tail and "\r" not in tail and "\x1b" not in tail
    assert tail.startswith("ok\n") and tail.endswith("done")
    assert "runner" not in rc[0] and "/state" not in r.text
    v = c["verdicts"][0]
    assert v["summary_plain"] == "Needs a test."
    assert v["packets"][0]["technical"] == "tests/test_health.py missing"
    pub = (await api.get(f"/api/workflows/{d.wf_id}/publication")).json()
    assert pub[0]["receipt"]["number"] == 7 and "body_file" not in pub[0]["receipt"]
    assert "request" not in pub[0]
    detail = (await api.get(f"/api/tasks/{d.task_id}")).json()["delivery"]
    assert detail["pr"] == {
        "number": 7,
        "url": "https://github.com/octo/app/pull/7",
        "draft": False,
        "not_approved": False,
        "adopted": False,
        "head_sha": "f" * 40,
    }


async def test_inbox_lists_delivered_with_pr(api, world):
    d = world.history_delivery(title="Shipped")
    seed_rows(world, d.wf_id, n=1, receipts=1)
    world.core.conn.execute(
        "UPDATE workflows SET status = 'delivered' WHERE id = ?", (d.wf_id,)
    )
    world.core.conn.commit()
    inbox = (await api.get("/api/inbox")).json()
    assert [
        (x["task_id"], x["title"], x["pr"]["number"]) for x in inbox["delivered"]
    ] == [(d.task_id, "Shipped", 7)]
    # repolish Task 19: the chat's delivery card reads the short title and
    # whether the task is closed.
    (item,) = inbox["delivered"]
    assert item["short_title"] == "Shipped"
    assert item["task_status"] == world.core.get_task(d.task_id).status
    # end repolish Task 19


# --- (7) guards -----------------------------------------------------------------


async def test_workflow_routes_keep_the_guards(api, world):
    d = world.history_delivery()
    r = await api.get(
        f"/api/workflows/{d.wf_id}", headers={"Tailscale-User-Login": "x"}
    )
    assert r.status_code == 403
    r = await api.get(
        f"/api/workflows/{d.wf_id}/candidates",
        headers={"Sec-Fetch-Site": "cross-site", "Tailscale-User-Login": "x"},
    )
    assert r.status_code == 403
    r = await api.post(
        f"/api/tasks/{d.task_id}/start-delivery",
        headers={"Origin": "https://evil.example"},
    )
    assert r.status_code == 403


# --- (8) repo settings -----------------------------------------------------------


async def test_repos_lists_validation_and_slug(api, world):
    world.set_repo(
        validation=ValidationConfig(
            commands=[
                ValidationCommand(name="tests", run=["pytest", "-q"]),
                ValidationCommand(
                    name="lint", run=["ruff", "check"], required=False, network=True
                ),
            ]
        ),
        review=ReviewConfig(checklist="docs/review.md"),
        publish=PublishConfig(draft=True),
    )
    (repo,) = (await api.get("/api/repos")).json()
    assert repo["github"] == "octo/app"
    assert repo["checklist"] == "docs/review.md" and repo["publish_draft"] is True
    assert repo["validation"] == [
        {"name": "tests", "run": ["pytest", "-q"], "cwd": ".", "required": True,
         "network": False, "timeout_seconds": 1200},
        {"name": "lint", "run": ["ruff", "check"], "cwd": ".", "required": False,
         "network": True, "timeout_seconds": 1200},
    ]  # fmt: skip
    world.set_repo(validation=None, publish=PublishConfig())
    (repo,) = (await api.get("/api/repos")).json()
    assert repo["validation"] is None and repo["publish_draft"] is False


# --- M4 Wave 3 review B (T17 minors) -------------------------------------------
# Failure modes, written before the fixes:
# (M4) (031 Task 14: the plan edit went with Deliver)
# (M5) a delivery's timeline shows a workspace's filesystem path; an op or a
#      step error shows a secret;
# (M6) (031 Task 14: the deliver branch of POST /api/tasks is a composed task)
# (M7) the inbox reads publication ops once per delivered workflow.


async def test_timeline_and_errors_hide_paths_and_secrets(api, world):
    d = world.history_delivery()
    seed_rows(world, d.wf_id, n=1, receipts=1)
    ws = Path("/private/state/worktrees/app/secret-place")
    with world.core.tx():
        transitions.add_workspace_tx(
            world.core, task_id=d.task_id, kind="build", path=str(ws), sha="a" * 40
        )
        world.core.conn.execute(
            "UPDATE publication_ops SET error = ? WHERE workflow_id = ?",
            (f"push failed: token {SECRET}", d.wf_id),
        )
        world.core.conn.execute(
            "UPDATE workflow_steps SET error = ? WHERE workflow_id = ?",
            (f"step failed: {SECRET}", d.wf_id),
        )
    detail = await api.get(f"/api/tasks/{d.task_id}")
    pub = await api.get(f"/api/workflows/{d.wf_id}/publication")
    for r in (detail, pub):
        assert r.status_code == 200
        assert SECRET not in r.text and "secret-place" not in r.text
    created = [e for e in detail.json()["events"] if e["kind"] == "workspace.created"]
    assert created and "path" not in created[0]
    assert pub.json()[0]["error"].startswith("push failed")


async def test_inbox_reads_ops_in_one_query(api, world):
    for n in range(3):
        d = world.history_delivery(title=f"Shipped {n}")
        seed_rows(world, d.wf_id, n=1, receipts=1)
        world.core.conn.execute(
            "UPDATE workflows SET status = 'delivered' WHERE id = ?", (d.wf_id,)
        )
    world.core.conn.commit()
    queries: list[str] = []
    world.core.conn.set_trace_callback(queries.append)
    try:
        got = wapi.delivered(world.core)
    finally:
        world.core.conn.set_trace_callback(None)
    assert len(got) == 3
    ops = [q for q in queries if "publication_ops" in q]
    assert len(ops) == 1, ops
