"""Pair Task 21: the Feed (`GET /api/feed`, `GET /api/feed/unread`).

One stream threaded by task, read from the attention items (Tasks 2 to 5)
and the `task.worktree` events. The real daemon (P2World: the M4R world plus
the PR watcher's fakes), fakes only at the agent runtimes, GitHub and
Telegram.

Ways it could fail, written down before the code:
1. a waiting entry shown at once (the operator is pinged by the Feed for a
   question they are about to answer), or never;
2. an answered question still listed as waiting;
3. a running thread scrolled out of sight (paged away behind newer noise);
4. an opened thread still unread on Home or in the badge;
5. agent text rendered as markup (the preview is not plain text);
6. entries of two tasks mixed in one thread;
8. (fix round 1) a page that reads the whole history (it slows with every
   old row), or previews that lose an older entry's message;
9. (fix round 1) a held Linear write-back left "Waiting for you" after its
   delivery's watch ended, or after the operator allowed it.
7. (carried from Task 4's review) a done delivery's "PR opened" or watch
   notice row left open forever (a stale "needs you" row for every reader of
   the stored items), when the watch is stopped by the operator, times out,
   or never started. (The Inbox's own "PR ready" item is read from the
   delivery, not these rows: it stays until the PR merges or closes.)
"""

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

from switchboard import attention_store
from switchboard.attention import Event
from switchboard.core.store import iso
from switchboard.web import feed_api
from tests.e2e.m4_harness import Agents, admit_to_review, write_world_artifact
from tests.e2e.p2_harness import P2World

ARTIFACT = "look_feed"
HOSTILE = "<img src=x onerror=alert(1)> one\n\n**two**\nthree"


def world(tmp_path: Path, monkeypatch: Any, **kw: Any) -> P2World:
    w = P2World(tmp_path, monkeypatch, **kw)
    w.start()
    return w


def get(w: P2World, path: str) -> dict:
    r = w.api("GET", path)
    assert r.status_code == 200, (r.status_code, r.text)
    return r.json()


def all_threads(w: P2World) -> list[dict]:
    f = get(w, "/api/feed?limit=100")
    return f["pinned"] + f["threads"]


def thread(w: P2World, tid: str) -> dict:
    got = [t for t in all_threads(w) if t["task_id"] == tid]
    assert len(got) == 1, (tid, got)
    return got[0]


def kinds_of(w: P2World, tid: str) -> list[str]:
    got = [t for t in all_threads(w) if t["task_id"] == tid]
    return [e["kind"] for t in got for e in t["entries"]]


def entry_task(w: P2World, entry: dict) -> str | None:
    """The task an entry's row belongs to (an item id, or `ev_<event id>`)."""
    if entry["id"].startswith("ev_"):
        rows = w.rows(
            "SELECT subject_id FROM events WHERE id = ?", int(entry["id"][3:])
        )
        return rows[0]["subject_id"] if rows else None
    rows = w.rows("SELECT task_id FROM attention_items WHERE id = ?", entry["id"])
    return rows[0]["task_id"] if rows else None


def manual(w: P2World, title: str) -> tuple[str, dict]:
    """A started manual task and its (live) run."""
    r = w.api(
        "POST",
        "/api/tasks",
        json={"title": title, "repo": "app", "mode": "code", "start": True},
    )
    assert r.status_code == 201, r.text
    tid = r.json()["id"]
    run = w.wait(
        lambda: next(iter(w.api("GET", f"/api/tasks/{tid}").json()["runs"]), None),
        "the manual run",
    )
    return tid, run


def end_turn(w: P2World, run: dict) -> None:
    w.call(w.manager.turn_finished, run["id"], "done")
    w.settle()


def deliver(w: P2World, title: str = "Queue answers 409") -> dict:
    a = Agents(w)
    f = admit_to_review(w, a, title)
    a.review(f["review_run"], verdict="approved")
    a.finish(f["review_run"])
    w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
    w.settle()
    f["branch"] = f"sb/{f['task']}"
    return f


def sent(w: P2World, tid: str, kind: str) -> None:
    """Telegram has the task's `kind` item (it was posted and stamped)."""

    def stamped() -> bool:
        w.call(w.app.state.telegram.flush)
        rows = w.rows(
            "SELECT sent_at FROM attention_items WHERE task_id = ? AND event_kind = ?",
            tid,
            kind,
        )
        return bool(rows) and all(r["sent_at"] for r in rows)

    w.wait(stamped, f"{kind} sent")


def open_rows(w: P2World, tid: str) -> list[str]:
    rows = w.rows(
        "SELECT event_kind FROM attention_items WHERE task_id = ?"
        " AND closed_at IS NULL ORDER BY created_at, rowid",
        tid,
    )
    return [r["event_kind"] for r in rows]


def open_interrupts(w: P2World, tid: str) -> list[str]:
    """The task's stored rows an Inbox read of the items would show."""
    got = w.call(attention_store.open_interrupts, w.core)
    return [i.kind for i in got if i.task_id == tid]


def facts(t: dict) -> dict:
    """What the artifact keeps of a thread (no times: they follow the clock)."""
    return {
        "task_id": t["task_id"],
        "dot": t["dot"],
        "running": t["running"],
        "unread": t["unread"],
        "more": t["more"],
        "entries": [[e["kind"], e["text"], e["preview"]] for e in t["entries"]],
    }


# --- 6. one thread per task, every kind --------------------------------------------


def test_entries_by_kind_threaded_by_task(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, orchestrator=False)
    try:
        other, _ = manual(w, "Another task")
        f = deliver(w)
        t = f["task"]
        th = thread(w, t)
        kinds = [e["kind"] for e in th["entries"]]
        # a worktree, three turns (plan, build, review), the PR: every kind
        assert kinds == ["pr_opened", *["turn_finished"] * 3, "worktree_created"]
        assert th["more"] == 0
        texts = {e["kind"]: e["text"] for e in th["entries"]}
        assert texts["pr_opened"] == "PR #1 opened"
        assert texts["worktree_created"] == f"Worktree created on {f['branch']}"
        assert {e["text"] for e in th["entries"] if e["kind"] == "turn_finished"} == {
            "Planner finished its turn",
            "Builder finished its turn",
            "Reviewer finished its turn",
        }
        w.record("delivered", **facts(th))
        w.pr_read(1, headRefOid=f["head"], headRefName=f["branch"])
        w.poll()
        w.pr_read(1, state="MERGED", mergedAt="2026-10-05T10:00:00Z")
        w.advance(5)
        w.poll()
        w.settle()
        th = thread(w, t)
        kinds = [e["kind"] for e in th["entries"]]
        assert len(kinds) == 5 and th["more"] == 1  # the worktree is past five
        assert kinds[:2] == ["pr_merged", "pr_opened"]  # newest first
        assert th["entries"][0]["text"] == "PR #1 merged"
        ats = [e["at"] for e in th["entries"]]
        assert ats == sorted(ats, reverse=True)
        assert all(entry_task(w, e) == t for e in th["entries"])  # 6
        assert all(entry_task(w, e) == other for e in thread(w, other)["entries"])
        assert thread(w, other)["running"] is True
        assert th["dot"] == "success" and th["running"] is False
        assert th["title"] == "Queue answers 409" and th["repo"] == "app"
        w.record("merged", **facts(th))
        write_world_artifact(w, ARTIFACT, "threads")
    finally:
        w.stop()


# --- 1. waiting shows only after the delay -----------------------------------------


def reach_plan_approval(w: P2World) -> tuple[str, dict]:
    a = Agents(w)
    tid = w.admit("Add login", "Add a login page.")
    plan = w.wait(lambda: w.step("plan", "running"), "the plan run")
    prun = w.wait(lambda: w.run_of(plan), "the plan run row")
    a.plan(prun, criteria=["a login page"])
    a.finish(prun)
    gate = w.wait(w.question, "the plan gate")
    return tid, gate


def test_waiting_shows_only_after_the_delay(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, orchestrator=False)
    try:
        t, _ = reach_plan_approval(w)
        assert "waiting" not in kinds_of(w, t)  # 1: not at once
        w.tick(seconds=59)
        assert "waiting" not in kinds_of(w, t)
        w.tick(seconds=2)
        assert "waiting" in kinds_of(w, t)  # 1: and not never
        [entry] = [e for e in thread(w, t)["entries"] if e["kind"] == "waiting"]
        assert entry["text"] == "Waiting for you: Plan ready"
        assert thread(w, t)["dot"] == "attention"
        w.record("waiting after 61 s", **facts(thread(w, t)))
        write_world_artifact(w, ARTIFACT, "waiting")
    finally:
        w.stop()


# --- 2. answered in time is never waiting ------------------------------------------


def test_answered_in_time_is_never_waiting(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, orchestrator=False)
    try:
        t, gate = reach_plan_approval(w)
        w.tick(seconds=30)
        r = w.answer(gate["id"], {"action": "approve"})
        assert r.status_code == 200, r.text
        w.tick(seconds=60)
        assert "waiting" not in kinds_of(w, t)  # 2
        w.record("answered in 30 s", kinds=kinds_of(w, t))
        write_world_artifact(w, ARTIFACT, "answered")
    finally:
        w.stop()


# --- 3. running threads are pinned -------------------------------------------------


def test_running_threads_are_pinned(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, orchestrator=False)
    try:
        old, _ = manual(w, "Long run")
        w.clock.advance(timedelta(hours=3))

        def noise() -> None:
            for n in range(40):
                w.clock.advance(timedelta(seconds=1))
                task = w.core.create_task(f"Noise {n}", "app")
                w.core.set_task_worktree(task.id, f"/w/noise-{n}", f"sb/noise-{n}")

        w.call(noise)
        f = get(w, "/api/feed?limit=5")
        pinned = [p["task_id"] for p in f["pinned"]]
        assert old in pinned, pinned  # 3
        assert old not in [t["task_id"] for t in f["threads"]]
        assert len(f["threads"]) == 5 and f["next_before"] is not None
        [p] = [p for p in f["pinned"] if p["task_id"] == old]
        assert p["running"] is True and p["dot"] == "working"
        # the older pages reach every noise thread once, never the pinned one
        seen, before = [t["task_id"] for t in f["threads"]], f["next_before"]
        while before is not None:
            page = get(w, f"/api/feed?limit=5&before={quote(before)}")
            assert page["pinned"] == []
            seen += [t["task_id"] for t in page["threads"]]
            before = page["next_before"]
        assert len(seen) == len(set(seen)) == 40 and old not in seen
        assert w.api("GET", "/api/feed?limit=0").status_code == 422
        assert w.api("GET", "/api/feed?limit=101").status_code == 422
        assert w.api("GET", "/api/feed?before=yesterday").status_code == 422
        w.record("pinned", pinned=facts(p), threads=len(seen))
        write_world_artifact(w, ARTIFACT, "pinned")
    finally:
        w.stop()


# --- 4. opening a thread acknowledges it through the gate --------------------------


def test_opening_a_thread_acknowledges_through_the_gate(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, orchestrator=False)
    try:
        t, run = manual(w, "Turn task")
        assert get(w, "/api/feed/unread")["unread"] == 0
        end_turn(w, run)
        assert get(w, "/api/feed/unread")["unread"] == 1
        th = thread(w, t)
        assert th["unread"] is True
        [turn] = [e for e in th["entries"] if e["kind"] == "turn_finished"]
        assert turn["text"] == "Builder finished its turn"
        assert get(w, "/api/feed")["unread"] == 1
        assert w.api("POST", f"/api/tasks/{t}/ack").status_code == 200
        assert get(w, "/api/feed/unread")["unread"] == 0  # 4
        assert t not in w.call(attention_store.unread_tasks, w.core)
        assert thread(w, t)["unread"] is False
        assert get(w, f"/api/tasks/{t}/card")["unread"] is False  # Home's card
        w.record("acknowledged", **facts(thread(w, t)))
        write_world_artifact(w, ARTIFACT, "ack")
    finally:
        w.stop()


# --- 5. the preview is plain text --------------------------------------------------


def test_preview_is_plain_text(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, orchestrator=False)
    try:
        t, run = manual(w, "Hostile task")
        w.agents.say(run, HOSTILE)
        w.wait(lambda: get(w, f"/api/tasks/{t}/card")["preview"], "the message")
        end_turn(w, run)
        [entry] = [e for e in thread(w, t)["entries"] if e["kind"] == "turn_finished"]
        assert entry["preview"] == "one\n**two**", entry  # 5
        assert "<" not in entry["preview"] and "three" not in entry["preview"]
        w.record("preview", **facts(thread(w, t)))
        write_world_artifact(w, ARTIFACT, "preview")
    finally:
        w.stop()


# --- 7. a done delivery's PR rows close when its watch ends ------------------------


def test_operator_stop_closes_the_pr_rows(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, orchestrator=False)
    try:
        f = deliver(w)
        t = f["task"]
        sent(w, t, "pr.ready")
        assert open_rows(w, t) == ["pr.ready"]  # the control: a live watch keeps it
        [watch] = w.watch_rows()
        r = w.api("POST", f"/api/pr-watches/{watch['id']}/stop")
        assert r.status_code == 200, r.text
        assert open_rows(w, t) == []  # 7: stopped by the operator
        th = thread(w, t)
        assert "waiting" not in kinds_of(w, t) and not open_interrupts(w, t)
        w.record("operator stop", open=open_rows(w, t), **facts(th))
        write_world_artifact(w, ARTIFACT, "operator stop")
    finally:
        w.stop()


def test_a_timed_out_watch_closes_the_pr_rows_once_sent(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, orchestrator=False)
    try:
        f = deliver(w)
        t = f["task"]
        sent(w, t, "pr.ready")
        w.pr_read(1, headRefOid=f["head"], headRefName=f["branch"])
        w.poll()
        w.advance(15 * 24 * 60)  # past deadline_days (14)
        w.poll()
        w.settle()
        stops = [n for n in w.notices() if n.startswith("Stopped watching PR #1")]
        assert len(stops) == 1, stops  # one timeout notice
        sent(w, t, "prwatch.needs_operator")  # the timeout notice went out
        assert open_rows(w, t) == []  # 7: timed out
        assert "waiting" not in kinds_of(w, t) and not open_interrupts(w, t)
        w.record("timed out", open=open_rows(w, t), **facts(thread(w, t)))
        write_world_artifact(w, ARTIFACT, "timeout")
    finally:
        w.stop()


def test_an_unwatched_delivery_closes_pr_ready_once_sent(tmp_path, monkeypatch):
    w = world(
        tmp_path, monkeypatch, orchestrator=False,
        pr_watch={"auto_watch_deliveries": False},
    )  # fmt: skip
    try:
        f = deliver(w)
        t = f["task"]
        assert w.watch_rows() == []  # the control: never watched
        sent(w, t, "pr.ready")
        assert open_rows(w, t) == []  # 7: never watched
        assert not open_interrupts(w, t)
        th = thread(w, t)
        assert "pr_opened" in [e["kind"] for e in th["entries"]]  # still in the Feed
        assert "waiting" not in kinds_of(w, t)
        w.record("never watched", open=open_rows(w, t), **facts(th))
        write_world_artifact(w, ARTIFACT, "unwatched")
    finally:
        w.stop()


# --- 9. fix round 1: a held Linear write-back ends with the watch ------------------


def hold_write_back(w: P2World, tid: str, op: str) -> None:
    """A Linear write-back held by the exfil scan, recorded as the outbox
    does (a Telegram row and its `gate.linear_held` item), then posted."""

    def go() -> str:
        with w.core.tx():
            mid = w.core._record_message_tx("core_to_user", "telegram", "Held.")
            attention_store.record_tx(
                w.core,
                Event("gate.linear_held", f"linear_held:{op}", tid, w.core.clock()),
                message_id=mid,
            )
        return mid

    w.call(w.app.state.telegram.post_recorded, w.call(go))


def test_a_held_write_back_ends_with_the_watch(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, orchestrator=False)
    try:
        f = deliver(w)
        t = f["task"]
        sent(w, t, "pr.ready")
        hold_write_back(w, t, "op_held")
        sent(w, t, "gate.linear_held")
        w.tick(seconds=61)
        waits = [e for e in thread(w, t)["entries"] if e["kind"] == "waiting"]
        assert [e["text"] for e in waits] == ["Waiting for you: A Linear update held"]
        [watch] = w.watch_rows()
        r = w.api("POST", f"/api/pr-watches/{watch['id']}/stop")
        assert r.status_code == 200, r.text
        assert "waiting" not in kinds_of(w, t)  # 9: the watch ended
        assert open_rows(w, t) == []
        w.record("held, then stopped", kinds=kinds_of(w, t))
        write_world_artifact(w, ARTIFACT, "held stopped")
    finally:
        w.stop()


def test_a_held_write_back_of_an_unwatched_delivery_closes_once_sent(
    tmp_path, monkeypatch
):
    w = world(
        tmp_path, monkeypatch, orchestrator=False,
        pr_watch={"auto_watch_deliveries": False},
    )  # fmt: skip
    try:
        f = deliver(w)
        t = f["task"]
        hold_write_back(w, t, "op_held")
        sent(w, t, "gate.linear_held")
        w.tick(seconds=61)
        assert "waiting" not in kinds_of(w, t)  # 9: never watched
        assert open_rows(w, t) == []
        w.record("held, unwatched", kinds=kinds_of(w, t))
        write_world_artifact(w, ARTIFACT, "held unwatched")
    finally:
        w.stop()


# --- 8. fix round 1: a page's reads are bounded ------------------------------------


def steps_of(w: P2World, fn: Any) -> dict[str, int]:
    """SQLite VM steps (in hundreds) `fn` takes on the daemon's connection,
    by statement."""

    def go() -> dict[str, int]:
        stats: dict[str, int] = {}
        current = [""]

        def trace(sql: str) -> None:
            current[0] = sql

        def tick() -> int:
            stats[current[0]] = stats.get(current[0], 0) + 1
            return 0

        w.core.conn.set_trace_callback(trace)
        w.core.conn.set_progress_handler(tick, 100)
        try:
            fn()
        finally:
            w.core.conn.set_progress_handler(None, 0)
            w.core.conn.set_trace_callback(None)
        return stats

    return w.call(go)


def feed_reads(stats: dict[str, int]) -> int:
    """The steps of the statements that read the Feed's sources (the items
    and the worktree events); the card's own reads are Task 16's."""
    return sum(
        n
        for sql, n in stats.items()
        if "attention_items" in sql or "task.worktree" in sql
    )


def old_history(w: P2World, tasks: int, items: int) -> None:
    """`tasks` closed tasks, 30 days back (one minute apart), with `items`
    finished turns and a worktree each (raw rows, as the writers store
    them)."""
    base = w.clock.now - timedelta(days=30)
    at = iso(base)

    def at_of(n: int, k: int = 0) -> str:
        return iso(base + timedelta(minutes=n, seconds=k))

    def go() -> None:
        template = w.core.create_task("Template", "app").id
        cols = [
            r["name"]
            for r in w.core.conn.execute("PRAGMA table_info(tasks)")
            if r["name"] not in ("id", "title", "status", "created_at")
        ]
        rest = ", ".join(cols)
        with w.core.tx():
            for n in range(tasks):
                tid = f"t_old{n:06d}"
                w.core.conn.execute(
                    f"INSERT INTO tasks (id, title, status, created_at, {rest})"
                    f" SELECT ?, ?, 'done', ?, {rest} FROM tasks WHERE id = ?",
                    (tid, f"Old {n}", at, template),
                )
            w.core.conn.execute("DELETE FROM tasks WHERE id = ?", (template,))
            for n in range(tasks):
                tid = f"t_old{n:06d}"
                w.core.conn.execute(
                    "INSERT INTO events (at, subject_type, subject_id, kind,"
                    " data_json) VALUES (?, 'task', ?, 'task.worktree', '{}')",
                    (at_of(n), tid),
                )
                for k in range(items):
                    w.core.conn.execute(
                        "INSERT INTO attention_items(id, task_id, event_kind, key,"
                        " decision, created_at) VALUES (?, ?, 'run.turn_finished',"
                        " ?, 'unread', ?)",
                        (f"at_old{n}_{k}", tid, f"turn:r_old{n}:{k}", at_of(n, k)),
                    )
                    w.core.conn.execute(
                        "UPDATE attention_items SET closed_at = ? WHERE id = ?",
                        (at, f"at_old{n}_{k}"),
                    )

    w.call(go)


DEEP_CAP = 150  # hundreds of VM steps for a page into the old history


def test_a_page_reads_a_bounded_number_of_rows(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, orchestrator=False)
    try:
        for n in range(12):
            w.clock.advance(timedelta(seconds=1))
            task = w.call(w.core.create_task, f"Recent {n}", "app")
            w.call(w.core.set_task_worktree, task.id, f"/w/r{n}", f"sb/r{n}")
        page = lambda: feed_api.feed(  # noqa: E731
            w.core, w.config, w.clock.now, before=None, limit=5
        )
        small = feed_reads(steps_of(w, page))
        old_history(w, tasks=2000, items=10)  # 20,000 old items, 2,000 threads
        big = feed_reads(steps_of(w, page))
        assert big <= small + 10, (small, big)  # 8: not the whole history
        # a deep page reads as little: page 3, and a page 100 threads down
        deep = None
        for _ in range(2):
            deep = feed_api.feed(
                w.core, w.config, w.clock.now, before=deep, limit=5
            ).next_before
            deep = datetime.fromisoformat(deep)
        for before in (deep, w.clock.now - timedelta(days=30, minutes=-1900)):
            stats = steps_of(
                w,
                lambda b=before: feed_api.feed(
                    w.core, w.config, w.clock.now, before=b, limit=5
                ),
            )
            # its own threads' entries (about 60 rows here), never the
            # history above the cursor: a scan of the 20,000 items is
            # thousands of hundreds of steps
            assert feed_reads(stats) <= DEEP_CAP, (before, feed_reads(stats))
        badge = steps_of(w, lambda: feed_api.feed_unread(w.core, w.clock.now))
        assert feed_reads(badge) <= 2, badge
        f = get(w, "/api/feed?limit=5")
        assert [t["title"] for t in f["threads"]] == [
            f"Recent {n}" for n in (11, 10, 9, 8, 7)
        ]
        # the old threads are still reached by paging, after the recent ones
        seen, before = [], f["next_before"]
        while before is not None:
            got = get(w, f"/api/feed?limit=100&before={quote(before)}")
            seen += [t["title"] for t in got["threads"]]
            before = got["next_before"]
        assert seen[:7] == [f"Recent {n}" for n in range(6, -1, -1)]
        assert len(seen) == 7 + 2000 and len(set(seen)) == len(seen)
        w.record("bounded", grows_with_history=big > small + 10)
        write_world_artifact(w, ARTIFACT, "bounded")
    finally:
        w.stop()


def test_an_older_entry_keeps_its_own_preview(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, orchestrator=False)
    try:
        t, run = manual(w, "Chatty task")
        w.agents.say(run, "First answer.")
        w.wait(lambda: get(w, f"/api/tasks/{t}/card")["preview"], "the message")
        end_turn(w, run)
        w.clock.advance(timedelta(seconds=5))
        w.call(w.core.set_run_status, run["id"], "running")  # its next turn
        for n in range(60):  # more messages than one run's scan
            w.agents.say(run, f"Second answer {n}.")
        w.wait(
            lambda: get(w, f"/api/tasks/{t}/card")["preview"] == "Second answer 59.",
            "the last message",
        )
        end_turn(w, run)
        turns = [e for e in thread(w, t)["entries"] if e["kind"] == "turn_finished"]
        assert [e["preview"] for e in turns] == ["Second answer 59.", "First answer."]
        w.record("previews", previews=[e["preview"] for e in turns])
        write_world_artifact(w, ARTIFACT, "previews")
    finally:
        w.stop()
