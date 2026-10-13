"""repolish Task 2: the status words (spec §2). The artifact is the one list
the TypeScript table is checked against (web/lib/status.test.ts reads it)."""

import json
import os

from switchboard.status import STATUSES, status_label
from tests.e2e.m4_harness import ARTIFACTS


def test_rp_status():
    rows = [[s, status_label(s)] for s in STATUSES]
    rows += [["quiet", status_label("quiet", 12)], ["quiet", status_label("quiet", 0)]]
    rows += [["unknown-kind", status_label("unknown-kind")]]
    rendered = json.dumps({"labels": rows}, indent=2, sort_keys=True) + "\n"
    path = ARTIFACTS / "rp_status.e2e.json"
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
        path.write_text(rendered)
    assert path.read_text() == rendered
    assert all(label for _, label in rows)


# repolish Task 16
def test_rp_overview_quiet_minutes(tmp_path, monkeypatch):
    """A running run silent for QUIET_AFTER_MINUTES (10) is served on
    /api/overview with its minutes, read from the heartbeat the run detail
    API uses; a fresh run has none."""
    from tests.e2e.rp_harness import RPWorld

    w = RPWorld(tmp_path, monkeypatch)
    w.start()
    try:
        run = w.scripted_build()
        overview = w.api("GET", "/api/overview").json()
        row = next(r for r in overview["runs"] if r["id"] == run["id"])
        assert "minutes_since_output" in row
        assert (row["minutes_since_output"] or 0) < 10
        w.tick(minutes=12)
        overview = w.api("GET", "/api/overview").json()
        row = next(r for r in overview["runs"] if r["id"] == run["id"])
        detail = w.api("GET", f"/api/runs/{run['id']}").json()
        assert row["status"] == "running"
        assert row["minutes_since_output"] >= 10
        beat = detail["heartbeat"]["minutes_since_output"]
        assert row["minutes_since_output"] == beat
    finally:
        w.stop()


# end repolish Task 16
