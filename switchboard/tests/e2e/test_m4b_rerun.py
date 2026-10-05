"""M4b scenario 4 (plan Task 18; B4, spec §8.2): rerun a stale review.

Failure modes, written down first:
(1) a rerun reuses the old snapshot, task, workflow or checkouts, or reviews
    the old head of the PR that moved;
(2) the old snapshot is changed or lost: its findings, its `stale` freshness
    or its refs under refs/switchboard/stack/<ss1>/ disappear, or it is not
    marked superseded by the new one;
(3) a second rerun while the new review runs starts another snapshot (must
    be 409 `running`);
(4) the rerun's review does not complete `current`;
(5) a rerun of a stack that is no longer restacked writes a snapshot (must
    be 422 `not_restacked`, no seq 3);
(6) anything is written to GitHub (forbidden gh calls, moved remote refs).
"""

from datetime import timedelta

from tests.e2e.m4b_harness import (
    StackAgents,
    StackWorld,
    daemon_stack_refs,
    get_stack,
    post_stack,
    restack,
    review_through,
    stack_call,
)

LOCK_C = "import threading\n\n_LOCK = threading.RLock()\n"


def _history(body: dict) -> list[list]:
    return [[h["seq"], h["freshness"], h["workflow_status"], h["findings"]]
            for h in body["history"]]  # fmt: skip


def test_m4b_rerun(tmp_path, monkeypatch):
    w = StackWorld(tmp_path, monkeypatch)
    w.start()
    a = StackAgents(w)
    try:
        _scenario(w, a)
    finally:
        w.stop()


def _scenario(w: StackWorld, a: StackAgents) -> None:
    r = w.remote
    resp = post_stack(w)
    assert resp.status_code == 201, resp.text
    first = resp.json()["snapshot"]
    review_through(w, a)
    ss1, task1, wf1 = first["id"], first["task_id"], first["workflow_id"]
    checkouts1 = w.checkouts(task1)

    # Scenario 3's stale state: #12 moves (and #13 is restacked on it).
    r.push_to(12, {"core/lock.py": LOCK_C}, "b: re-entrant lock")
    restack(w, 13)
    w.clock.advance(timedelta(seconds=61))
    stale = get_stack(w)["snapshot"]
    assert stale["id"] == ss1 and stale["freshness"] == "stale"
    findings1 = [f["id"] for p in stale["prs"] for f in p["findings"]]
    assert len(findings1) == 1
    w.record("stale", snapshot=ss1, changes=stale["changes"])

    # (1) the rerun: a new snapshot, task, workflow, heads and checkouts.
    rerun = stack_call(w, "rerun")
    assert rerun.status_code == 200, rerun.text
    body = rerun.json()
    s2 = body["snapshot"]
    ss2 = s2["id"]
    assert s2["seq"] == 2 and ss2 != ss1
    assert s2["task_id"] != task1 and s2["workflow_id"] != wf1
    assert [p["head_sha"] for p in s2["prs"]] == [r.sha(11), r.sha(12), r.sha(13)]
    assert s2["prs"][1]["head_sha"] != stale["prs"][1]["head_sha"]
    assert s2["freshness"] == "current" and s2["prs"][1]["findings"] == []
    # Newest first (as built).
    assert _history(body) == [[2, "current", "active", 0],
                              [1, "stale", "completed", 1]]  # fmt: skip
    heads = [p["head_sha"] for p in s2["prs"]]
    w.record("rerun", snapshot=ss2, task=s2["task_id"], workflow=s2["workflow_id"],
             heads=heads, history=_history(body))  # fmt: skip

    # (2) seq 1 is kept, superseded by seq 2.
    old = get_stack(w, snapshot=ss1)["snapshot"]
    assert old["superseded_by"] == ss2 and old["freshness"] == "stale"
    assert [f["id"] for p in old["prs"] for f in p["findings"]] == findings1
    assert old["prs"][1]["findings"][0]["reviewed_sha"] == stale["prs"][1]["head_sha"]

    # (3) a second rerun while seq 2 runs.
    _, run11 = w.open_stack_run("review_pr", pr=11)
    busy = w.api("POST", f"/api/stack-reviews/{w.review_id()}/rerun")
    assert busy.status_code == 409, busy.text
    assert busy.json()["detail"]["kind"] == "running"
    assert len(get_stack(w)["history"]) == 2

    # (4) the rerun completes on fresh checkouts (agents approve).
    assert a.checkout(run11).name == f"{s2['task_id']}.pr11"
    review_through(w, a, packets={})
    done = get_stack(w)
    assert done["snapshot"]["id"] == ss2
    assert done["snapshot"]["freshness"] == "current"
    assert done["snapshot"]["workflow_status"] == "completed"
    checkouts2 = w.checkouts(s2["task_id"])
    assert [c["name"] for c in checkouts2] == [
        f"{s2['task_id']}.pr11", f"{s2['task_id']}.pr12",
        f"{s2['task_id']}.pr13", f"{s2['task_id']}.stack",
    ]  # fmt: skip
    assert w.checkouts(task1) == checkouts1  # seq 1's rows kept as they were
    texts = w.telegram_settled()
    assert len(texts) == 2 and all(t.startswith("Stack review ready: ") for t in texts)
    w.record("rerun completed", freshness=done["snapshot"]["freshness"],
             history=_history(done), telegram=texts,
             checkouts=[[c["name"], c["sha"], c["released"], c["exists"]]
                        for c in checkouts2])  # fmt: skip

    # (5) #11 amended without restacking: refused, no seq 3.
    r.amend(11, {"core/queue.py": "class Queue:\n    pass\n"})
    before = w.row_counts()
    bad = w.api("POST", f"/api/stack-reviews/{w.review_id()}/rerun")
    assert bad.status_code == 422, bad.text
    assert bad.json()["detail"]["kind"] == "not_restacked"
    assert bad.json()["detail"]["reason"].startswith("PR #12 ")
    assert w.row_counts() == before
    assert len(get_stack(w)["history"]) == 2

    # (2) both snapshots' refs are still in the daemon's repo.
    refs1, refs2 = daemon_stack_refs(w, ss1), daemon_stack_refs(w, ss2)
    expected = ["base/1", "base/2", "base/3", "pull/11", "pull/12", "pull/13"]
    expected.append("trusted")  # M4b final fix C1: the default branch
    assert sorted(refs1) == sorted(refs2) == expected, (refs1, refs2)
    assert w.forbidden_gh_calls() == []  # (6)
    assert w.remote_refs_unchanged()
    w.record("refused rerun", kind=bad.json()["detail"]["kind"],
             reason=bad.json()["detail"]["reason"], refs=[refs1, refs2],
             **w.stack_facts())  # fmt: skip
    w.write_artifact("m4b_rerun")
