"""075d: slow calls run as jobs (core/job_store.py, GET /api/jobs/{id}).

Ways it can fail, written down before the code:
1. a job never leaves queued/running, or finishes without its event;
2. a second identical request starts a second run of the call;
3. a restart leaves a job `running` for ever;
4. a failing call loses its HTTP status and detail;
5. the converted endpoints answer inline with the flag off, or do not answer
   202 with the flag on, or their job does not finish with the inline answer.
"""

import asyncio

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from switchboard.core import job_store
from switchboard.web.api import api_router
from tests.crew_fixtures import fake_crew
from tests.test_stream import H


async def settle(core, job_id: str, tries: int = 200):
    for _ in range(tries):
        job = job_store.get(core, job_id)
        if job.status in ("done", "failed"):
            return job
        await asyncio.sleep(0.01)
    raise AssertionError(f"job {job_id} did not finish")


def kinds(core, job_id: str) -> list[str]:
    return [e["kind"] for e in core.events_for("job", job_id)]


async def test_lifecycle_done_with_events(core):
    gate = asyncio.Event()

    async def work():
        await gate.wait()
        return {"answer": 42}

    job = core.start_job("t.kind", "subj", work)
    assert job.status == "queued" and job.result is None
    await asyncio.sleep(0.02)
    assert job_store.get(core, job.id).status == "running"
    assert kinds(core, job.id) == ["job.started"]
    gate.set()
    done = await settle(core, job.id)
    assert (done.status, done.result, done.error) == ("done", {"answer": 42}, None)
    assert kinds(core, job.id) == ["job.started", "job.finished"]
    last = core.events_for("job", job.id)[-1]
    assert last["status"] == "done" and last["kind"] == "job.finished"


async def test_failure_keeps_http_status_and_detail(core):
    async def refused():
        raise HTTPException(409, {"code": "refused", "message": "no engine"})

    job = core.start_job("t.kind", "a", refused)
    done = await settle(core, job.id)
    assert done.status == "failed" and done.error == "no engine"
    assert done.result == {
        "status": 409,
        "detail": {"code": "refused", "message": "no engine"},
    }

    async def boom():
        raise RuntimeError("it broke")

    other = await settle(core, core.start_job("t.kind", "b", boom).id)
    assert (other.status, other.error, other.result) == ("failed", "it broke", None)
    assert kinds(core, other.id)[-1] == "job.finished"


async def test_second_identical_request_joins_the_running_job(core):
    gate = asyncio.Event()
    calls: list[int] = []

    async def work():
        calls.append(1)
        await gate.wait()
        return "ok"

    first = core.start_job("t.kind", "same", work)
    second = core.start_job("t.kind", "same", work)
    other = core.start_job("t.kind", "different", work)
    assert second.id == first.id and other.id != first.id
    gate.set()
    await settle(core, first.id)
    await settle(core, other.id)
    assert len(calls) == 2  # one per subject, not three
    # once finished, the same request is a new job
    again = core.start_job("t.kind", "same", work)
    assert again.id != first.id
    await settle(core, again.id)


async def test_jobs_left_running_fail_on_startup(core):
    gate = asyncio.Event()

    async def work():
        await gate.wait()

    job = core.start_job("t.kind", "x", work)
    await asyncio.sleep(0.02)
    finished = core.start_job("t.kind", "y", lambda: asyncio.sleep(0, "r"))
    await settle(core, finished.id)
    # the daemon dies: its tasks are gone, the rows are not
    core._job_tasks.clear()
    assert job_store.fail_interrupted(core) == 1
    got = job_store.get(core, job.id)
    assert (got.status, got.error) == ("failed", "interrupted by restart")
    assert job_store.get(core, finished.id).status == "done"
    assert kinds(core, job.id)[-1] == "job.finished"
    gate.set()


async def test_stop_cancels_running_jobs(core):
    async def work():
        await asyncio.sleep(60)

    job = core.start_job("t.kind", "x", work)
    await asyncio.sleep(0.02)
    await job_store.stop(core)
    got = job_store.get(core, job.id)
    assert (got.status, got.error) == ("failed", "cancelled")


def client_for(manager) -> TestClient:
    app = FastAPI()
    app.include_router(api_router(manager), prefix="/api")
    return TestClient(app)


@pytest.fixture
def crew_world(request, config):
    fake = fake_crew(config.settings.db_path.parent / "crew")
    config.settings.crew = fake.settings
    h = request.getfixturevalue("harness")
    return client_for(h.manager), h, fake


def test_jobs_route_reads_a_job_and_404s(harness):
    client = client_for(harness.manager)
    assert client.get("/api/jobs/job_nope", headers=H).status_code == 404

    with client:  # one event loop for the job and the request

        async def work():
            return {"n": 1}

        async def go():
            job = harness.core.start_job("t.kind", "s", work)
            return await settle(harness.core, job.id)

        job = client.portal.call(go)
        got = client.get(f"/api/jobs/{job.id}", headers=H).json()
    assert got["status"] == "done" and got["result"] == {"n": 1}
    assert got["kind"] == "t.kind" and got["subject"] == "s" and got["error"] is None


def test_crew_control_inline_with_the_flag_off(crew_world):
    client, _, _ = crew_world
    r = client.post("/api/crew/drain", json={}, headers=H)
    assert r.status_code == 200 and "job_id" not in r.json()


def test_crew_control_is_a_job_with_the_flag_on(crew_world):
    client, h, fake = crew_world
    h.manager.config.settings.slow_calls_as_jobs = True
    with client:
        r = client.post("/api/crew/drain", json={"reason": "night"}, headers=H)
        assert r.status_code == 202, r.text
        job_id = r.json()["job_id"]

        job = client.portal.call(settle, h.core, job_id)
        assert job.status == "done" and job.kind == "crew.control"
        assert job.result["enabled"] and job.result["drain"]["reason"] == "night"
        got = client.get(f"/api/jobs/{job_id}", headers=H).json()
        assert got["status"] == "done"
        # the 404 is inline; crew down fails the job
        assert client.post("/api/crew/nope", json={}, headers=H).status_code == 404
        fake.set(broken=True)
        r = client.post("/api/crew/undrain", json={}, headers=H)
        assert r.status_code == 202
        failed = client.portal.call(settle, h.core, r.json()["job_id"])
        assert failed.status == "failed" and failed.result["status"] == 503
        assert "crew unavailable" in failed.error
