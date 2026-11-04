"""034 Task 3: GET /api/gate and POST /api/gate/{id}/results (spec
2026-11-03-034 API).

Failure modes, written before the code (AGENTS.md):
1. the view lacks k/n, a check's latest result or who recorded it, or the
   interrupts' 7 days and target;
2. an unknown check is not a 404, or a bad result or link is not a 422 (or
   writes a row);
3. a web record claims anyone but the operator via the web;
4. a cross-site POST records.
"""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from switchboard.core import capacity
from switchboard.core.runs import RunManager
from switchboard.web.api import api_router
from tests.test_stream import H

PR = "https://github.com/octo/app/pull/7"


@pytest.fixture
def world(config, core):
    capacity.sync_accounts(core, config.accounts)
    manager = RunManager(core, config, {})
    app = FastAPI()
    app.include_router(api_router(manager), prefix="/api")
    return TestClient(app), core


def test_view_shape(world):
    client, _ = world
    r = client.get("/api/gate", headers=H)
    assert r.status_code == 200, r.text
    got = r.json()
    assert (got["passed"], got["total"], got["passes"]) == (0, 8, False)
    assert got["checks"][0]["id"] == "G1" and got["checks"][0]["latest"] is None
    assert got["checks"][-1]["id"] == "L3-030"
    assert got["interrupts"]["target"] == 5
    assert len(got["interrupts"]["days"]) == 7
    assert got["interrupts"]["today"] == got["interrupts"]["days"][-1]["count"]


def test_record_and_read_back(world):
    client, _ = world
    r = client.post(
        "/api/gate/G4/results",
        json={"result": "pass", "note": "all three worked", "evidence_url": PR},
        headers=H,
    )
    assert r.status_code == 201, r.text
    assert r.json()["by"] == "operator" and r.json()["via"] == "web"
    got = client.get("/api/gate", headers=H).json()
    g4 = next(c for c in got["checks"] if c["id"] == "G4")
    assert g4["latest"]["result"] == "pass"
    assert g4["latest"]["evidence_url"] == PR
    assert g4["latest"]["recorded_at"]
    assert len(g4["history"]) == 1 and got["passed"] == 1


@pytest.mark.parametrize(
    "path, body, status",
    [
        ("/api/gate/G9/results", {"result": "pass", "evidence_url": PR}, 404),
        ("/api/gate/G1/results", {"result": "maybe", "evidence_url": PR}, 422),
        ("/api/gate/G1/results", {"result": "pass"}, 422),
        ("/api/gate/G1/results", {"result": "pass", "evidence_url": "ftp://x"}, 422),
    ],
)
def test_refusals(world, path, body, status):
    client, core = world
    r = client.post(path, json=body, headers=H)
    assert r.status_code == status, r.text
    assert core.conn.execute("SELECT COUNT(*) FROM gate_results").fetchone()[0] == 0


def test_cross_site_post_is_refused(world):
    client, core = world
    r = client.post(
        "/api/gate/G1/results",
        json={"result": "fail"},
        headers={**H, "Sec-Fetch-Site": "cross-site"},
    )
    assert r.status_code == 403
    assert core.conn.execute("SELECT COUNT(*) FROM gate_results").fetchone()[0] == 0
