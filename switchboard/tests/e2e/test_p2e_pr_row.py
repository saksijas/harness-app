"""P2e Task 4: what the dashboard's PR row reads (UI review U11): the watch's
check counts ("2 of 3 passed", "1 failing"), its stop reason and the PR's
state, on the task card's watch (`TaskDetailOut.pr_watch`) and in the watch
list (`GET /api/pr-watches`).

Ways the row could lie, written before the code:
1. the counts come from the verdict word only, so "failed" cannot say how
   many failed, and "passed" cannot say "3 of 3";
2. a skipped check counts toward the total (3 of 4 passed when nothing
   failed);
3. the task card and the watch list count differently (two code paths);
4. a merged PR reads like an open one (no stop reason or PR state reaches
   the dashboard), so the row says "Open" for a merged PR.
"""

from tests.e2e.m4_harness import Agents, write_world_artifact
from tests.e2e.p2_harness import P2World
from tests.e2e.test_p2_fixup import deliver_original

ARTIFACT = "p2e_pr_row"


def _check(name: str, bucket: str) -> dict:
    return {"name": name, "bucket": bucket, "workflow": "ci"}


MIXED = [_check("unit", "pass"), _check("lint", "pass"), _check("e2e", "fail"),
         _check("docs", "skipping")]  # fmt: skip
GREEN = [_check("unit", "pass"), _check("lint", "pass"), _check("e2e", "pass")]
KEYS = ("state", "stop_reason", "pr_state", "checks", "checks_passed",
        "checks_failing", "checks_total")  # fmt: skip


def _both(w: P2World, task_id: str) -> dict:
    """The row's fields from the task card and from the watch list; they
    must agree (fail mode 3)."""
    card = w.api("GET", f"/api/tasks/{task_id}").json()["pr_watch"]
    listed = w.api("GET", "/api/pr-watches?all=true").json()
    row = next(x for x in listed if x["id"] == card["id"])
    got = {k: card[k] for k in KEYS}
    assert {k: row[k] for k in KEYS} == got, "the task card and the list differ"
    return got


def test_pr_row_counts_and_states(tmp_path, monkeypatch):
    w = P2World(tmp_path, monkeypatch)
    w.start()
    try:
        f = deliver_original(w, Agents(w))
        tid = f["task"]
        w.pr_read(1, headRefOid=f["head"], headRefName=f["branch"],
                  checks={"required": [], "all": MIXED})  # fmt: skip
        w.poll()
        failing = _both(w, tid)
        assert failing["checks"] == "failed"
        assert (failing["checks_passed"], failing["checks_failing"],
                failing["checks_total"]) == (2, 1, 3)  # fmt: skip
        w.record("1 two passed, one failed, one skipped", **failing)

        w.pr_read(1, checks={"required": [], "all": GREEN})
        w.advance(5)
        w.poll()
        green = _both(w, tid)
        assert green["checks"] == "passed"
        assert (green["checks_passed"], green["checks_failing"],
                green["checks_total"]) == (3, 0, 3)  # fmt: skip
        w.record("2 three of three passed", **green)

        w.pr_read(1, state="MERGED", mergedAt="2026-10-05T10:00:00Z")
        w.advance(5)
        w.poll()
        merged = _both(w, tid)
        assert merged["state"] == "stopped"
        assert merged["stop_reason"] == "merged"
        assert merged["pr_state"] == "MERGED"
        w.record("3 merged", **merged)
        write_world_artifact(w, ARTIFACT, "pr_row_counts_and_states")
    finally:
        w.stop()
