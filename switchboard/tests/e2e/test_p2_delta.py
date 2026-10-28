"""P2 Task 8: delta re-review drafts after non-fix commits (CC9).

The ways this feature fails, written before the code:
1. it runs when switched off (a gh `compare` call with `delta_enabled` false);
2. it fires on the first push, before the author is done (the quiet window);
3. it reviews Switchboard's own fix push, or its own delivery, as a delta;
4. it queues a second draft the same day past the cap, or while one is live;
5. it starts the review itself instead of leaving a draft;
6. it repeats the notice on every poll after the draft;
7. a comment-fix commit counts as new work (`test_prwatch_delta.py`).

Each scenario is one world of `artifacts/p2_delta.e2e.json`.
"""

from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.p2_harness import P2World

ARTIFACT = "p2_delta"
BASE = "a" * 40
H1 = "b" * 40
H2 = "c" * 40
ON = {"delta_enabled": True, "delta_max_per_day": 1}


def patch(n: int) -> str:
    return f"@@ -1,0 +1,{n} @@\n" + "".join(f"+line {i}\n" for i in range(n))


def human(sha: str, n: int) -> dict:
    return {
        "sha": sha, "message": "more work", "parents": 1,
        "files": [{"path": "app.py", "patch": patch(n)}],
    }  # fmt: skip


def compares(w: P2World) -> list[str]:
    return [a for c in w.gh_state()["calls"] for a in c if "/compare/" in a]


def reviews(w: P2World) -> list[dict]:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT id, prs_json, draft_task_id IS NOT NULL AS draft,"
            " created_by, created_via FROM stack_reviews ORDER BY rowid"
        ).fetchall()
    )
    return [dict(r, id="sr") for r in rows]


def delta_notices(w: P2World) -> list[str]:
    return [n for n in w.notices() if "draft stack review" in n]


def test_delta_queues_one_draft_review(tmp_path, monkeypatch):
    w = P2World(tmp_path, monkeypatch, pr_watch=ON)
    w.start()
    try:
        w.pr_read(1, headRefOid=BASE)
        wid = w.watch_manual(1)
        w.poll()
        assert compares(w) == []
        w.record("1 first poll: the head is the baseline", compares=compares(w))

        w.set_gh(compare={f"{BASE}...{H1}": [human("1" * 40, 25)]})
        w.pr_read(1, headRefOid=H1)
        w.advance(5)
        w.poll()
        w.advance(20)
        w.poll()
        assert reviews(w) == [] and delta_notices(w) == []
        w.record("2 a push seen, 20 minutes on: nothing yet", reviews=reviews(w))

        w.advance(11)
        w.poll()
        (draft,) = reviews(w)
        assert draft["draft"] == 1 and draft["created_via"] == "delta"
        assert len(delta_notices(w)) == 1
        kv = w.call(lambda: w.core.get_kv(f"pr_watch.delta.draft.{wid}"))
        assert kv is not None
        w.record("3 31 minutes on: one draft and one notice", reviews=reviews(w),
                 notices=delta_notices(w), compares=len(compares(w)),
                 events=w.watch_events())  # fmt: skip

        w.advance(5)
        w.poll()
        assert len(reviews(w)) == 1 and len(delta_notices(w)) == 1
        w.record("4 polls again: still one draft, one notice", reviews=reviews(w))

        w.set_gh(compare={f"{H1}...{H2}": [human("2" * 40, 40)]})
        w.pr_read(1, headRefOid=H2)
        w.advance(5)
        w.poll()
        w.advance(35)
        w.poll()
        assert len(reviews(w)) == 1 and len(delta_notices(w)) == 1
        w.record("5 another push the same day: over the cap, skipped",
                 reviews=reviews(w), compares=len(compares(w)))  # fmt: skip
        write_world_artifact(w, ARTIFACT, "queues_one_draft")
    finally:
        w.stop()


def test_a_switchboard_push_is_not_a_delta(tmp_path, monkeypatch):
    w = P2World(tmp_path, monkeypatch, pr_watch={"delta_enabled": True})
    w.start()
    try:
        f = w.deliver_history("Own delivery")  # 031 Task 14: Deliver's own head
        w.pr_read(1, headRefOid=f["head"], headRefName=f"sb/{f['task']}")
        w.poll()
        w.advance(60)
        w.poll()
        assert reviews(w) == [] and compares(w) == []
        w.record("1 the delivered head is Switchboard's: no compare, no draft",
                 reviews=reviews(w), compares=compares(w))  # fmt: skip

        # A human then pushes on top: only that range is read.
        w.set_gh(compare={f"{f['head']}...{H1}": [human("3" * 40, 30)]})
        w.pr_read(1, headRefOid=H1)
        w.advance(5)
        w.poll()
        w.advance(35)
        w.poll()
        assert len(reviews(w)) == 1
        assert compares(w) == [f"repos/octo/app/compare/{f['head']}...{H1}"]
        w.record("2 a human push on top: one draft, compared from our head",
                 reviews=reviews(w), compares=compares(w))  # fmt: skip
        write_world_artifact(w, ARTIFACT, "switchboard_push")
    finally:
        w.stop()


def test_delta_is_off_by_default(tmp_path, monkeypatch):
    w = P2World(tmp_path, monkeypatch)
    w.start()
    try:
        w.pr_read(1, headRefOid=BASE)
        w.watch_manual(1)
        w.poll()
        w.set_gh(compare={f"{BASE}...{H1}": [human("1" * 40, 25)]})
        w.pr_read(1, headRefOid=H1)
        w.advance(5)
        w.poll()
        w.advance(60)
        w.poll()
        assert reviews(w) == [] and compares(w) == [] and delta_notices(w) == []
        w.record("1 disabled: no compare call, no draft", compares=compares(w),
                 reviews=reviews(w))  # fmt: skip
        write_world_artifact(w, ARTIFACT, "off_by_default")
    finally:
        w.stop()


def test_a_failure_after_the_draft_leaves_nothing(tmp_path, monkeypatch):
    """The draft, its kv, the cap charge and the notice are one transaction:
    a failure writing the notice leaves no draft, no draft id, no charge, and
    the next poll queues normally."""
    from switchboard.prwatch import notices

    w = P2World(tmp_path, monkeypatch, pr_watch=ON)
    w.start()
    try:
        w.pr_read(1, headRefOid=BASE)
        wid = w.watch_manual(1)
        w.poll()
        w.set_gh(compare={f"{BASE}...{H1}": [human("1" * 40, 25)]})
        w.pr_read(1, headRefOid=H1)
        w.advance(5)
        w.poll()

        real = notices.notify_once_tx

        def boom(core, watch_id, key, *a, **k):
            if key.startswith("delta:"):
                raise RuntimeError("injected")
            return real(core, watch_id, key, *a, **k)

        monkeypatch.setattr(notices, "notify_once_tx", boom)
        w.advance(31)
        w.poll()

        def kvs():
            return w.call(
                lambda: [
                    w.core.get_kv(f"pr_watch.delta.draft.{wid}"),
                    w.core.get_kv("pr_watch.delta.count.2026-10-05"),
                ]
            )

        assert reviews(w) == [] and kvs() == [None, None]
        assert delta_notices(w) == []
        w.record("1 the notice write fails: no draft, no draft id, no charge",
                 reviews=reviews(w), kv=kvs())  # fmt: skip

        monkeypatch.setattr(notices, "notify_once_tx", real)
        w.advance(5)
        w.poll()
        assert len(reviews(w)) == 1 and len(delta_notices(w)) == 1
        assert kvs()[0] is not None and kvs()[1] == "1"
        w.record("2 the next poll queues normally", reviews=reviews(w),
                 kv=kvs())  # fmt: skip
        write_world_artifact(w, ARTIFACT, "failure_leaves_nothing")
    finally:
        w.stop()
