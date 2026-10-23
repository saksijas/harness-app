"""M4 Task 17: the delivery API over the shared `world` fixture (real Core,
RunManager, DeliveryEngine and AgentSteps, a real git repo behind a bare
"GitHub" remote, the fake gh, FakeRuntime workers), served by the real
`api_router` (its Tailscale + same-origin guards and the trimmed 422s).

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


async def at_gate(api, world):
    """A delivery created through the API, its plan written by the scripted
    agent: the gate question is pending."""
    world.admittable()
    r = await create(api, world)
    assert r.status_code == 201, r.text
    task_id = r.json()["id"]
    wf = rec.workflow_for_task(world.core, task_id)
    step = world.open_step(wf.id)
    assert step.kind == "plan" and step.state == "running"
    world.agent.write_plan(step.id)
    await world.agent.finish(step.id)
    q = world.question(wf.id)
    assert q is not None and q.body["gate"] == "plan"
    return task_id, wf.id, q


# --- (4) creation, refusal, start --------------------------------------------


async def test_deliver_task_creation_and_detail(api, world):
    world.admittable()
    r = await create(api, world)
    assert r.status_code == 201, r.text
    created = r.json()
    assert created["mode"] == "deliver" and created["refused"] is None
    assert created["note"] is None
    d = (await api.get(f"/api/tasks/{created['id']}")).json()
    delivery = d["delivery"]
    assert delivery["status"] == "active"
    assert delivery["open_step"]["kind"] == "plan"
    assert delivery["open_step"]["state"] == "running"
    assert {k: (v["name"], v["runtime"]) for k, v in delivery["personas"].items()} == {
        "plan": ("Planner", "claude"),
        "build": ("Builder", "claude"),
        "review": ("Reviewer", "codex"),
    }
    assert delivery["repo_slug"] == "octo/app"
    assert delivery["branch"] == f"sb/{created['id']}"
    assert delivery["start_sha"] == world.remote_head()
    assert (delivery["admitted_by"], delivery["admitted_via"]) == ("operator", "api")
    assert delivery["source"] == "form"
    assert delivery["pr"] is None and delivery["plans"] == []
    assert [s["kind"] for s in delivery["steps"]] == ["plan"]
    # The workflow's events are merged into the task's timeline.
    kinds = [e["kind"] for e in d["events"]]
    assert "intake.brief" in kinds and "task.created" in kinds
    # plan review I8 kept `workflow` for the tasks.workflow column; 031 Task
    # 10 (deliberate) exposes exactly that column (the composed task's page)
    assert d["workflow"] == "deliver"
    same = (await api.get(f"/api/workflows/{delivery['id']}")).json()
    assert same["id"] == delivery["id"] and same["status"] == "active"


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


async def test_deliver_refusal_is_422_and_writes_nothing(api, world):
    world.admittable()
    world.break_("no_codex_account")
    before = counts(world.core)
    listed = (await api.get("/api/tasks")).json()
    r = await create(api, world)
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert "codex" in detail["reason"] and detail["fix"]
    assert "fix:" in detail["message"]
    assert counts(world.core) == before
    assert (await api.get("/api/tasks")).json() == listed


async def test_start_refused_after_creation_names_the_task(api, world):
    world.admittable()
    world.break_("remote_gone")
    r = await create(api, world)
    assert r.status_code == 201, r.text
    created = r.json()
    refused = created["refused"]
    assert refused["task_id"] == created["id"] and "do not create" in refused["note"]
    assert "fetch" in refused["error"] and created["note"] == refused["error"]
    wf = rec.workflow_for_task(world.core, created["id"])
    assert wf.status == "draft" and counts(world.core)["tasks"] == 1
    # Starting the same task again is still refused (422, both parts) ...
    r = await api.post(f"/api/tasks/{created['id']}/start-delivery")
    assert r.status_code == 422 and r.json()["detail"]["task_id"] == created["id"]
    assert r.json()["detail"]["fix"]
    # ... and works once the remote is back; never a second task.
    world.fix("remote_gone")
    r = await api.post(f"/api/tasks/{created['id']}/start-delivery")
    await world.settle()
    assert r.status_code == 200, r.text
    assert rec.get_workflow(world.core, wf.id).status == "active"
    assert counts(world.core)["tasks"] == 1
    r = await api.post(f"/api/tasks/{created['id']}/start-delivery")
    assert r.status_code == 409


async def test_start_delivery_on_a_manual_task_is_409(api, world):
    t = world.core.create_task("manual", "app", body="x")
    r = await api.post(f"/api/tasks/{t.id}/start-delivery")
    assert r.status_code == 409
    r = await api.post("/api/tasks/t_nope/start-delivery")
    assert r.status_code == 404


async def test_deliver_with_explicit_runtime_is_422(api, world):
    world.admittable()
    before = counts(world.core)
    r = await create(api, world, runtime="claude")
    assert r.status_code == 422 and counts(world.core) == before


# --- (3) plan edit and the gate ----------------------------------------------


async def test_plan_edit_and_stale_approve(api, world):
    task_id, wf_id, q = await at_gate(api, world)
    v1 = q.body["plan_output_id"]
    r = await api.put(
        f"/api/workflows/{wf_id}/plan",
        json={"markdown": "# Plan\n\n1. Do it my way.\n", "summary_plain": "Mine."},
    )
    assert r.status_code == 200, r.text
    v2 = r.json()
    assert (v2["version"], v2["author"], v2["status"]) == (2, "operator", "accepted")
    assert v2["text"].startswith("# Plan") and v2["body"]["summary_plain"] == "Mine."
    assert v2["step_id"] == q.step_id  # attached to the pending gate step
    # The edit does not answer the gate.
    assert world.question(wf_id).id == q.id
    d = (await api.get(f"/api/tasks/{task_id}")).json()["delivery"]
    assert d["latest_plan_id"] == v2["id"] and d["question_id"] == q.id
    assert [(p["version"], p["author"]) for p in d["plans"]] == [
        (1, "agent"),
        (2, "operator"),
    ]
    assert d["status"] == "waiting_operator"
    edited = [
        e
        for e in world.core.events_for("workflow", wf_id)
        if e["kind"] == "plan.edited"
    ]
    assert edited and edited[0]["author"] == "operator"
    # The orchestrator never approves (Core refusal, whatever path).
    with pytest.raises(ValueError):
        await world.manager.answer(
            q.id, {"action": "approve"}, by="orchestrator", via="telegram"
        )
    # Approving version 1 is stale: 409 naming the latest.
    r = await api.post(
        f"/api/questions/{q.id}/answer",
        json={"answer": {"action": "approve", "plan_output_id": v1}},
    )
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["latest_plan_output_id"] == v2["id"]
    r = await api.post(
        f"/api/questions/{q.id}/answer",
        json={"answer": {"action": "approve", "plan_output_id": v2["id"]}},
    )
    await world.settle()
    assert r.status_code == 200, r.text
    d = (await api.get(f"/api/tasks/{task_id}")).json()["delivery"]
    assert d["approved_plan_id"] == v2["id"]
    assert d["open_step"]["kind"] == "build"
    # The approved operator plan reaches the builder.
    assert "Do it my way." in world.agent.prompt(d["open_step"]["id"])


async def test_second_edit_is_max_version_plus_one(api, world):
    _, wf_id, _ = await at_gate(api, world)
    for n in (2, 3):
        r = await api.put(f"/api/workflows/{wf_id}/plan", json={"markdown": f"v{n}"})
        assert r.json()["version"] == n
    assert rec.latest_plan(world.core, wf_id).version == 3


async def test_plan_edit_without_gate_is_409(api, world):
    world.admittable()
    r = await create(api, world)
    wf = rec.workflow_for_task(world.core, r.json()["id"])
    before = counts(world.core)
    r = await api.put(f"/api/workflows/{wf.id}/plan", json={"markdown": "# x"})
    assert r.status_code == 409
    assert rec.accepted_plans(world.core, wf.id) == [] and counts(world.core) == before
    r = await api.put("/api/workflows/wf_nope/plan", json={"markdown": "# x"})
    assert r.status_code == 404


async def test_huge_plan_is_a_trimmed_422(api, world):
    _, wf_id, _ = await at_gate(api, world)
    r = await api.put(f"/api/workflows/{wf_id}/plan", json={"markdown": "x" * 300_000})
    assert r.status_code == 422 and len(r.content) < 2000
    r = await api.put(
        f"/api/workflows/{wf_id}/plan", json={"markdown": "x", "author": "agent"}
    )
    assert r.status_code == 422  # extra keys are refused
    assert rec.latest_plan(world.core, wf_id).version == 1


# --- (2) outputs ---------------------------------------------------------------


async def test_output_of_another_workflow_is_404(api, world):
    _, wf_a, q = await at_gate(api, world)
    other = world.deliver(title="Another")
    plan_a = q.body["plan_output_id"]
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
    d = world.deliver()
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
    d = world.deliver(title="Shipped")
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
    d = world.deliver()
    r = await api.get(
        f"/api/workflows/{d.wf_id}", headers={"Tailscale-User-Login": "x"}
    )
    assert r.status_code == 403
    r = await api.put(
        f"/api/workflows/{d.wf_id}/plan",
        json={"markdown": "x"},
        headers={"Sec-Fetch-Site": "cross-site"},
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
# (M4) a plan edit stores more than MD_CAP UTF-8 bytes (characters counted),
#      a blank plan, an empty summary or a NUL;
# (M5) a delivery's timeline shows a workspace's filesystem path; an op or a
#      step error shows a secret;
# (M6) the deliver branch of POST /api/tasks answers its own 422s with a bare
#      string instead of {reason, fix, message};
# (M7) the inbox reads publication ops once per delivered workflow.


async def test_plan_edit_bounds(api, world):
    from switchboard.workflow.outputs import MD_CAP

    _task_id, wf_id, _q = await at_gate(api, world)
    url = f"/api/workflows/{wf_id}/plan"
    before = len(rec.accepted_plans(world.core, wf_id))
    for body in (
        {"markdown": "é" * (MD_CAP // 2 + 1)},  # under 200k chars, over MD_CAP bytes
        {"markdown": "  \n\t "},
        {"markdown": "# ok", "summary_plain": ""},
        {"markdown": "# ok\x00"},
        {"markdown": "# ok", "summary_plain": "x\x00y"},
    ):
        r = await api.put(url, json=body)
        assert r.status_code == 422, (body.get("summary_plain"), r.text[:200])
        assert len(r.content) < 2000
    assert len(rec.accepted_plans(world.core, wf_id)) == before
    ok = await api.put(url, json={"markdown": "é" * (MD_CAP // 2)})
    assert ok.status_code == 200, ok.text[:300]


async def test_timeline_and_errors_hide_paths_and_secrets(api, world):
    d = world.deliver()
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


async def test_deliver_422s_are_refusal_objects(api, world):
    world.admittable()
    before = counts(world.core)
    for over in (
        {"runtime": "claude"},
        {"persona_id": world.personas["build"], "personas": {"build": "p_other"}},
    ):
        r = await create(api, world, **over)
        assert r.status_code == 422, r.text
        detail = r.json()["detail"]
        assert set(detail) >= {"reason", "fix", "message"}, detail
        assert detail["message"].startswith(detail["reason"])
    assert counts(world.core) == before


async def test_inbox_reads_ops_in_one_query(api, world):
    for n in range(3):
        d = world.deliver(title=f"Shipped {n}")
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
