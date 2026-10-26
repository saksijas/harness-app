"""repolish Task 24: tasks record their origin (spec §15.3, R11).

Ways it can fail, written before the test:
1. an old task (its task.created lacks origin) breaks the overview: origin
   must read back as null;
2. a draft the operator made on the dashboard is labelled orchestrator (it
   would get a card in the chat);
3. the orchestrator's draft is not labelled orchestrator;
4. a delivery is not labelled workflow (031 Task 14: a composed task from
   the dashboard is labelled dashboard);
5. the overview's drafts and queue do not carry origin like the task detail.
Skipped: the Linear intake row (RPWorld has no Linear fake; the mapping is
`origin = "linear"` when the brief's source is linear, covered by reading).
"""

import json
import os

from tests.e2e.m4_harness import ARTIFACTS
from tests.e2e.rp_harness import RPWorld


def _task(w: RPWorld, task_id: str) -> list:
    t = w.api("GET", f"/api/tasks/{task_id}").json()
    return [t["origin"], t["status"]]


def test_rp_origin(tmp_path, monkeypatch):
    w = RPWorld(tmp_path, monkeypatch)
    w.edit_settings(compose={"enabled": True})  # 031 Task 14: deliver composes
    w.start()
    try:
        r = w.api("POST", "/api/tasks", json={"title": "Dash draft", "repo": "app"})
        assert r.status_code == 201, r.text
        dash = r.json()["id"]
        queued = w.api(
            "POST",
            "/api/tasks",
            json={"title": "Dash queued", "repo": "app", "queue": True},
        ).json()["id"]

        got = w.call(
            w.brain.call, "create_task", {"title": "Orch draft", "repo": "app"}
        )
        assert not got.get("is_error"), got
        orch = json.loads(got["content"][0]["text"])["task_id"]

        deliv = w.api(
            "POST",
            "/api/tasks",
            json={"title": "Deliver it", "repo": "app", "mode": "deliver"},
        )
        assert deliv.status_code == 201, deliv.text
        delivery = deliv.json()["id"]

        # a task created before origins existed: create_task without the keyword
        old = w.call(w.core.create_task, "Old task", "app").id

        overview = w.api("GET", "/api/overview").json()
        listed = w.api("GET", "/api/tasks").json()
        out = {
            "detail": {
                "dashboard draft": _task(w, dash),
                "dashboard queued": _task(w, queued),
                "orchestrator draft": _task(w, orch),
                "delivery": _task(w, delivery),
                "before origins": _task(w, old),
            },
            "overview_drafts": sorted(
                [d["title"], d["origin"]] for d in overview["drafts"]
            ),
            "overview_queue": sorted(
                [d["title"], d["origin"]] for d in overview["queue"]
            ),
            "list": sorted([t["title"], t["origin"]] for t in listed),
            "linear_row": "skipped: RPWorld has no Linear fake",
        }
    finally:
        w.stop()
    d = out["detail"]
    assert d["dashboard draft"][0] == "dashboard"
    assert d["dashboard queued"][0] == "dashboard"
    assert d["orchestrator draft"][0] == "orchestrator"
    # 031 Task 14: mode deliver admits a composed task the operator made on
    # the dashboard (a Deliver workflow's task was "workflow")
    assert d["delivery"][0] == "dashboard"
    assert d["before origins"][0] is None
    assert ["Orch draft", "orchestrator"] in out["overview_drafts"]
    assert ["Dash draft", "dashboard"] in out["overview_drafts"]
    assert ["Old task", None] in out["overview_drafts"]
    rendered = json.dumps(out, indent=2, sort_keys=True) + "\n"
    path = ARTIFACTS / "rp_origin.e2e.json"
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
        path.write_text(rendered)
    assert path.read_text() == rendered
