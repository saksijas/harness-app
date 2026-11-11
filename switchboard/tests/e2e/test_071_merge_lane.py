"""071: the operator presses Merge once; Core carries the PR in.

The ways this fails, written before the code (each world pins some):
1. a merge of a head the operator did not press (the branch moved after
   the press, and new code went in on the old press);
2. a merge GitHub finished behind a client timeout reads as failed, and a
   second merge call goes out blind;
3. a BEHIND PR never moves (main is not merged in), or the merge of main
   loses the press so the operator must press again;
4. a permanent refusal is retried forever (one live merge call per lease),
   or a refusal shows raw GitHub text;
5. a press that waits (checks running) is silent: no "Merge blocked";
6. a refused press writes a row, or the same press twice makes two rows;
7. a manual watch (not a Switchboard task's reviewed PR) can be merged.
8. the read after a refusal fails (or Core restarts), the refusal is lost,
   and the next pass calls merge again past its bound;
9. a stale pass (its read older than another pass's attempt) clears the
   fresh lease and sends a second merge call.
"""

import asyncio
from typing import Any

import pytest

from switchboard.core.github import github_auth, run_cmd
from switchboard.prwatch import merge_lane
from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.p2_harness import P2World

ARTIFACT = "merge_lane"
PASS = {"name": "ci", "bucket": "pass", "workflow": "ci"}
RUNNING = {"name": "ci", "bucket": "pending", "workflow": "ci"}


def world(tmp_path, monkeypatch, **gh: Any) -> tuple[P2World, dict]:
    """A started world whose composed task finished with PR #1, polled once
    (the watch knows its head); the fake takes the lane's writes."""
    monkeypatch.setattr(merge_lane, "MERGE_TIMEOUT_SECONDS", 3.0)
    w = P2World(tmp_path, monkeypatch)
    w.start()
    d = w.deliver("Queue 409")
    w.pr_read(
        1, headRefOid=d["head"], headRefName=f"sb/{d['task']}",
        mergeStateStatus="CLEAN", reviewDecision="APPROVED",
        checks={"required": [PASS], "all": [PASS]},
    )  # fmt: skip
    w.set_gh(merge_writes=True, **gh)
    w.poll()
    d["watch"] = w.call(
        lambda: w.core.conn.execute("SELECT id FROM pr_watches").fetchone()["id"]
    )
    return w, d


def press(w: P2World, watch: str, head: str) -> Any:
    return w.api("POST", f"/api/pr-watches/{watch}/merge", json={"head_sha": head})


def requests(w: P2World) -> list[dict]:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT state, reason, detail, method, attempts, refusals, decided_head,"
            " head, merge_sha FROM merge_requests ORDER BY rowid"
        ).fetchall()
    )
    return [dict(r) for r in rows]


def calls(w: P2World) -> list[str]:
    """The lane's writes, by kind and head (no other argv)."""
    out = []
    for argv in w.gh_state().get("merge_calls", []):
        path = next((a for a in argv if a.startswith("repos/")), "")
        kind = path.rsplit("/", 1)[-1] if path else "enqueue"
        sha = next((a.split("=", 1)[1] for a in argv if "sha=" in a), "")
        out.append(f"{kind}:{sha[:7]}")
    return out


def merge_of(w: P2World, watch: str) -> dict:
    return w.api("GET", "/api/pr-watches?all=true").json()[0]["merge"]


def test_press_merges_and_refusals_write_nothing(tmp_path, monkeypatch):
    w, d = world(tmp_path, monkeypatch)
    try:
        row = w.api("GET", "/api/pr-watches").json()[0]
        assert row["merge_allowed"] is True and row["head_sha"] == d["head"]
        stale = press(w, d["watch"], "f" * 40)
        assert stale.status_code == 409 and "moved" in stale.json()["detail"]
        w.pr_read(7)
        manual = w.watch_manual(7)
        w.poll()
        refused = press(w, manual, "a" * 40)
        assert refused.status_code == 409
        assert "reviewed PR" in refused.json()["detail"]
        assert requests(w) == [] and calls(w) == []
        w.record("1 refusals write nothing", stale=stale.json(),
                 manual=refused.json(), requests=requests(w))  # fmt: skip

        first = press(w, d["watch"], d["head"])
        again = press(w, d["watch"], d["head"])
        assert first.status_code == 201 and again.status_code == 200
        assert len(requests(w)) == 1 and requests(w)[0]["state"] == "waiting"
        w.record("2 one press, one request", merge=first.json()["merge"])

        w.poll()
        (req,) = requests(w)
        assert req["state"] == "merged" and req["method"] == "squash"
        assert calls(w) == [f"merge:{d['head'][:7]}"]
        assert merge_of(w, d["watch"])["state"] == "merged"
        w.record("3 merged with the first allowed method", requests=requests(w),
                 calls=calls(w))  # fmt: skip
        write_world_artifact(w, ARTIFACT, "press")
    finally:
        w.stop()


def test_timeout_after_merge_reconciles_with_one_call(tmp_path, monkeypatch):
    w, d = world(tmp_path, monkeypatch, merge_faults=["timeout_after"])
    try:
        assert press(w, d["watch"], d["head"]).status_code == 201
        w.poll()
        (req,) = requests(w)
        assert req["state"] == "attempted" and req["reason"] == "github"
        w.record("1 the call timed out: a wait, not a failure", requests=requests(w))
        w.advance(1)
        w.poll()
        (req,) = requests(w)
        assert req["state"] == "merged" and calls(w) == [f"merge:{d['head'][:7]}"]
        w.record("2 GitHub merged it: recorded, one call", requests=requests(w),
                 calls=calls(w))  # fmt: skip
        write_world_artifact(w, ARTIFACT, "unknown_outcome")
    finally:
        w.stop()


def test_behind_merges_main_in_and_the_press_carries_over(tmp_path, monkeypatch):
    w, d = world(tmp_path, monkeypatch)
    try:
        w.pr_read(1, mergeStateStatus="BEHIND")
        assert press(w, d["watch"], d["head"]).status_code == 201
        w.poll()
        (req,) = requests(w)
        assert req["state"] == "updating" and req["reason"] == "behind"
        w.record("1 behind: main merged into the PR", requests=requests(w))
        w.poll()
        (req,) = requests(w)
        new = w.gh_state()["pr_reads"]["octo/app#1"]["merged_head"]
        assert req["state"] == "merged" and req["head"] == new != d["head"]
        assert req["decided_head"] == d["head"]
        assert calls(w) == [f"update-branch:{d['head'][:7]}", f"merge:{new[:7]}"]
        w.record("2 the new head carried the press and merged",
                 requests=requests(w), calls=calls(w))  # fmt: skip
        write_world_artifact(w, ARTIFACT, "behind")
    finally:
        w.stop()


def test_head_moved_after_the_press_never_merges(tmp_path, monkeypatch):
    w, d = world(tmp_path, monkeypatch)
    try:
        w.pr_read(1, checks={"required": [RUNNING], "all": [RUNNING]})
        assert press(w, d["watch"], d["head"]).status_code == 201
        w.poll()
        assert requests(w)[0]["reason"] == "checks"
        w.pr_read(1, headRefOid="e" * 40, checks={"required": [PASS], "all": [PASS]})
        w.advance(1)
        w.poll()
        (req,) = requests(w)
        assert req["state"] == "stopped" and req["reason"] == "head_moved"
        assert calls(w) == []
        merge = merge_of(w, d["watch"])
        assert merge["detail"].startswith("The PR's branch moved after your Merge")
        assert any("Merge stopped" in n for n in w.notices())
        w.record("1 a new head stops the press; nothing merged",
                 requests=requests(w), merge=merge)  # fmt: skip
        write_world_artifact(w, ARTIFACT, "head_moved")
    finally:
        w.stop()


def test_refusals_are_bounded(tmp_path, monkeypatch):
    w, d = world(tmp_path, monkeypatch, merge_faults=["http_403", "http_403"])
    try:
        assert press(w, d["watch"], d["head"]).status_code == 201
        w.poll()
        (req,) = requests(w)
        assert req["state"] == "attempted" and req["refusals"] == 1
        w.advance(2)
        w.poll()
        assert requests(w)[0]["state"] == "attempted" and len(calls(w)) == 1
        w.advance(5)
        w.poll()
        (req,) = requests(w)
        assert req["state"] == "stopped" and req["reason"] == "refused"
        assert req["detail"] == "GitHub refused the merge (HTTP 403)."
        assert len(calls(w)) == 2
        w.record("1 a 403 twice at one head: stopped, two calls",
                 requests=requests(w), calls=calls(w))  # fmt: skip

        # A 405 stops at once; the press again is a new request.
        w.set_gh(merge_faults=["http_405:Pull Request is not mergeable"])
        assert press(w, d["watch"], d["head"]).status_code == 201
        w.poll()
        assert requests(w)[-1]["state"] == "stopped" and len(calls(w)) == 3
        assert "not mergeable" not in str(requests(w))
        w.record("2 a 405: stopped after one call", requests=requests(w))
        write_world_artifact(w, ARTIFACT, "refused")
    finally:
        w.stop()


@pytest.mark.parametrize(
    ("fault", "bound"),
    [("http_405:Pull Request is not mergeable", 1), ("http_403", 2),
     ("http_422", 2)],
)  # fmt: skip
def test_a_refusal_whose_reread_fails_keeps_its_bound(
    tmp_path, monkeypatch, fault, bound
):
    w, d = world(tmp_path, monkeypatch, merge_faults=[fault] * 3)
    status = fault[5:8]
    try:
        assert press(w, d["watch"], d["head"]).status_code == 201
        for n in range(1, bound + 1):
            w.set_gh(after_merge_view_faults=1)  # the read after the answer fails
            w.poll()
            (req,) = requests(w)
            assert req["state"] == "attempted" and req["refusals"] == n
            assert len(calls(w)) == n
            w.advance(7)  # past the lease
        w.poll()
        (req,) = requests(w)
        assert req["state"] == "stopped" and req["reason"] == "refused"
        assert req["detail"] == f"GitHub refused the merge (HTTP {status})."
        assert len(calls(w)) == bound
        w.advance(7)
        w.poll()
        assert len(calls(w)) == bound
        w.record("1 the read failed after each refusal: stopped within the bound",
                 requests=requests(w), calls=calls(w))  # fmt: skip
        write_world_artifact(w, ARTIFACT, f"refused_unread_{status}")
    finally:
        w.stop()


def test_a_stale_pass_never_clears_a_fresh_lease(tmp_path, monkeypatch):
    w, d = world(tmp_path, monkeypatch, merge_faults=["http_502", "http_502"])
    try:
        assert press(w, d["watch"], d["head"]).status_code == 201
        w.poll()
        assert requests(w)[0]["state"] == "attempted" and len(calls(w)) == 1
        w.advance(7)  # the lease ended with the PR open: one more call is due
        rid = w.call(lambda: merge_lane.latest_for(w.core.conn, d["watch"]).id)
        s, auth, now = w.config.settings.pr_watch, github_auth(w.config), w.clock()

        async def race() -> None:
            # Pass A reads the row, then stalls on its PR read while pass B
            # runs whole: B ends the old lease, calls merge, takes a new one.
            paused, go = asyncio.Event(), asyncio.Event()

            async def stalled(argv, env, timeout):
                if not paused.is_set() and argv[1:3] == ["pr", "view"]:
                    paused.set()
                    await go.wait()
                return await run_cmd(argv, env, timeout)

            a = asyncio.create_task(
                merge_lane.drive_one(w.core, rid, s, auth, now=now, runner=stalled)
            )
            await paused.wait()
            await merge_lane.drive_one(w.core, rid, s, auth, now=now, runner=run_cmd)
            go.set()
            await a

        w.call(race)
        (req,) = requests(w)
        assert req["state"] == "attempted" and req["attempts"] == 2
        assert len(calls(w)) == 2
        lease = w.call(lambda: merge_lane.get(w.core.conn, rid).lease_until)
        assert lease is not None and lease > merge_lane.iso(now)
        w.record("1 the stale pass lost its compare-and-set: one call",
                 requests=requests(w), calls=calls(w))  # fmt: skip
        write_world_artifact(w, ARTIFACT, "stale_pass")
    finally:
        w.stop()


def test_waiting_shows_merge_blocked_and_can_be_cancelled(tmp_path, monkeypatch):
    w, d = world(tmp_path, monkeypatch)
    try:
        w.pr_read(1, checks={"required": [RUNNING], "all": [RUNNING]})
        assert press(w, d["watch"], d["head"]).status_code == 201
        w.poll()
        assert merge_of(w, d["watch"])["blocked"] is False
        w.advance(11)
        w.poll()
        w.poll()
        merge = merge_of(w, d["watch"])
        assert merge["blocked"] is True and merge["reason"] == "checks"
        blocked = [n for n in w.notices() if "Merge blocked" in n]
        assert len(blocked) == 1 and "checks" in blocked[0]
        w.record("1 ten minutes waiting: Merge blocked, one notice", merge=merge,
                 notice=blocked[0].splitlines()[0])  # fmt: skip
        cancelled = w.api("POST", f"/api/pr-watches/{d['watch']}/merge/cancel")
        assert cancelled.status_code == 200
        assert requests(w)[0]["state"] == "stopped" and calls(w) == []
        assert w.api("GET", "/api/pr-watches").json()[0]["merge_allowed"] is True
        w.record("2 cancelled", requests=requests(w))
        write_world_artifact(w, ARTIFACT, "blocked")
    finally:
        w.stop()
