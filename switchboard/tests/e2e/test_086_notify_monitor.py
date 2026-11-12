"""086 §7: the notification monitor (T7).

The real daemon (ComposeWorld: the real Telegram channel against the fake
Bot API, the real job runner on the world's clock, `World.tick`), the real
`GET /api/notify/health` and `POST /api/notify/test`. The fakes stay at the
boundary: the Bot API answers, fails or stops answering; the test plays the
operator (a focused stream, "Send a test").

The ways this fails, written before the code (spec §7's list, and T7's):
1. a false alarm: an item held while the operator watches its task (or
   whose push was "none" because they did) reads as unsent;
2. a broken Telegram is reported through Telegram (a notice queued behind
   the outage, or posted while sends fail);
3. the monitor stops and nothing says so (a raising job, a job no longer run);
4. the unsent check scans the whole table every minute (EXPLAIN QUERY PLAN);
5. "Send a test" spams (no rate limit) or bypasses the gate and the outbox,
   so it proves nothing;
6. a rejected message is marked sent and nothing counts it;
7. the heartbeats write on every fast poll (a write per loop turn);
8. a question that never got an attention item goes unnoticed;
9. the notice repeats every minute while the failure lasts.

Each test owns one world and writes `notify_monitor_086.e2e.json`
(`worlds.<name>`).
"""

import asyncio
from datetime import datetime, timedelta
from typing import Any

import httpx

from switchboard import attention_store
from switchboard.channels.telegram import BEAT_SECONDS
from switchboard.channels.telegram_api import TelegramError
from switchboard.core import notify_watch
from switchboard.core.store import iso
from tests.e2e.compose_harness import PLAN, PLAN_PATH, ComposeWorld, acts_on_answers
from tests.e2e.m4_harness import write_world_artifact

ARTIFACT = "notify_monitor_086"
NOTICE = "Switchboard: notifications are not going out"


# --- helpers (this file's own; the harness is not edited) --------------------


def health(w: ComposeWorld) -> dict:
    r = w.api("GET", "/api/notify/health")
    assert r.status_code == 200, r.text
    return r.json()


def summary(h: dict) -> dict:
    """The health as the artifact keeps it: the status and each check's
    status and words (times are the world's, kept out)."""
    return {
        "status": h["status"],
        "checks": [[c["id"], c["status"], c["words"]] for c in h["checks"]],
    }


def check(h: dict, cid: str) -> dict:
    return next(c for c in h["checks"] if c["id"] == cid)


def banner(h: dict) -> bool:
    """The AppShell shows its banner on `fail` only (R48)."""
    return h["status"] == "fail"


def fast_retries(w: ComposeWorld) -> None:
    """The channel's backoff sleeps (up to 60 s of real time) become short
    real sleeps: the retry loops still yield, never spin."""

    async def short(_seconds: float) -> None:
        await asyncio.sleep(0.01)

    w.app.state.telegram._sleep = short


def poll_beat(w: ComposeWorld) -> str | None:
    return w.call(w.core.get_kv, notify_watch.POLL_OK_KEY)


def tick(w: ComposeWorld, *, minutes: int = 0, seconds: int = 0) -> None:
    """`World.tick` in 30 s steps, each followed by a poll at the new time
    (the fake's polls run on real time, the clock jumps: without this the
    last heartbeat would lag the clock by minutes and read as a dead poll)."""
    left = minutes * 60 + seconds
    while left > 0:
        step = min(30, left)
        w.tick(seconds=step)
        left -= step
        w.wait(lambda: polled_since(w, BEAT), "a poll at the new time")


BEAT = timedelta(seconds=BEAT_SECONDS)


def polled_since(w: ComposeWorld, within: timedelta) -> bool:
    """The poll heartbeat is at most `within` behind the clock."""
    beat = poll_beat(w)
    return beat is not None and w.clock.now - datetime.fromisoformat(beat) <= within


def started(w: ComposeWorld) -> None:
    w.start()
    w.wait(lambda: poll_beat(w), "the first poll's heartbeat")


def changes(w: ComposeWorld) -> list[dict]:
    rows = w.rows(
        "SELECT data_json FROM events WHERE kind = 'notify.health_changed'"
        " ORDER BY rowid"
    )
    import json

    return [json.loads(r["data_json"]) for r in rows]


def notices(w: ComposeWorld) -> list[str]:
    return [m["text"] for m in w.telegram.sent if m["text"].startswith(NOTICE)]


def send_test(w: ComposeWorld) -> Any:
    return w.api("POST", "/api/notify/test")


def item(w: ComposeWorld, item_id: str) -> dict:
    return w.rows(
        "SELECT event_kind, task_id, decision, sent_at IS NOT NULL AS sent,"
        " closed_at IS NOT NULL AS closed, outcome FROM attention_items WHERE id = ?",
        item_id,
    )[0]


# --- healthy, the test message, a rejection ----------------------------------


def test_healthy_test_message_and_a_rejection(tmp_path, monkeypatch):
    w = ComposeWorld(tmp_path, monkeypatch)
    started(w)
    try:
        tick(w, seconds=30)  # the first job run
        h = health(w)
        assert h["status"] == "ok" and not banner(h), h
        assert h["job_last_run"] is not None and h["last_test"] is None
        w.record("1 healthy", health=summary(h), banner=banner(h))

        # (7) the poll heartbeat: one write per BEAT_SECONDS of the clock,
        # not one per poll (the fake answers a poll every 10 ms)
        writes: list[str] = []
        real_set = w.core.set_kv

        def counted(key: str, value: str | None) -> None:
            if key == notify_watch.POLL_OK_KEY:
                writes.append(str(value))
            real_set(key, value)

        w.core.set_kv = counted  # type: ignore[method-assign]
        polls = len(w.telegram.offsets)
        w.wait(lambda: len(w.telegram.offsets) >= polls + 20, "twenty more polls")
        assert writes == [], writes  # the clock did not move: no write
        tick(w, seconds=30)
        assert writes == [iso(w.clock.now)], writes  # one for the new time
        w.core.set_kv = real_set  # type: ignore[method-assign]
        w.record("1b twenty polls, no beat write; 30 s on, one", writes=len(writes))

        # (5) "Send a test": the real gate and outbox (a notify.test item and
        # its core_to_user row), sent; a second inside a minute is 429
        r = send_test(w)
        assert r.status_code == 202, r.text
        test_id = r.json()["item_id"]
        sent = w.wait(
            lambda: next(
                (m for m in w.telegram.sent if m["text"] == notify_watch.TEST_TEXT),
                None,
            ),
            "the test message on Telegram",
        )
        w.wait(lambda: item(w, test_id)["sent"], "the test item marked sent")
        h = health(w)
        last = h["last_test"]
        assert last["item_id"] == test_id and last["seconds"] == 0.0, last
        assert last["outcome"] == "sent" and not last["late"], last
        again = send_test(w)
        assert again.status_code == 429, again.text
        w.record(
            "2 Send a test: through the gate, sent; a second within a minute: 429",
            item=item(w, test_id),
            telegram=sent["text"],
            buttons=sent["buttons"],
            last_test={k: last[k] for k in ("seconds", "outcome", "late")},
            second=again.status_code,
            inbox_item=w.rows(
                "SELECT COUNT(*) AS n FROM attention_items WHERE id = ?"
                " AND closed_at IS NULL",
                test_id,
            )[0]["n"],
        )

        # (6) Telegram rejects the next one (400): outcome `rejected`, warn;
        # the banner stays hidden (warn is not a failure)
        tick(w, seconds=61)
        w.telegram.failures.append(
            TelegramError("sendMessage", 400, "Bad Request: chat not found")
        )
        r = send_test(w)
        assert r.status_code == 202, r.text
        rejected_id = r.json()["item_id"]
        w.wait(lambda: item(w, rejected_id)["outcome"] == "rejected", "the rejection")
        h = health(w)
        assert h["status"] == "warn" and not banner(h), h
        assert check(h, "rejected")["words"] == "Telegram refused 1 message today"
        assert check(h, "sending")["status"] == "ok"  # Telegram answered
        w.record(
            "3 a 400 rejection: outcome rejected, warn, no banner",
            item=item(w, rejected_id),
            health=summary(h),
            banner=banner(h),
        )

        # a send that raises in send_loop: `dropped`, still unsent (a restart
        # re-sends it), counted with the rejections
        tick(w, seconds=61)
        w.telegram.failures.append(RuntimeError("a bug in the send path"))
        r = send_test(w)
        assert r.status_code == 202, r.text
        dropped_id = r.json()["item_id"]
        w.wait(lambda: item(w, dropped_id)["outcome"] == "dropped", "the drop")
        h = health(w)
        assert check(h, "rejected")["words"] == (
            "Telegram refused 2 messages today (1 dropped, re-sent at the next restart)"
        )
        assert h["last_test"]["sent_at"] is None, h["last_test"]
        unsent = w.call(
            lambda: [
                i.id
                for i in attention_store.unsent_interrupts(w.core)
                if i.id == dropped_id
            ]
        )
        assert unsent == [dropped_id]
        w.record(
            "3b send_loop raised: outcome dropped, unsent, counted",
            item=item(w, dropped_id),
            rejected=check(h, "rejected")["words"],
            resent_at_restart=bool(unsent),
        )

        # (4) the unsent check's plan uses the new index
        plan = w.rows(
            "EXPLAIN QUERY PLAN SELECT * FROM attention_items"
            " WHERE decision = 'interrupt' AND sent_at IS NULL"
            " AND closed_at IS NULL AND seeded = 0 AND created_at < ?"
            " ORDER BY created_at, rowid",
            iso(w.clock.now),
        )
        details = [p["detail"] for p in plan]
        assert any("attention_items_unsent" in d for d in details), details
        w.record("4 the unsent check's query plan", plan=details)
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "healthy")


# --- sends failing: fail, banner, and no Telegram notice ----------------------


def test_sends_failing_for_three_minutes(tmp_path, monkeypatch):
    w = ComposeWorld(tmp_path, monkeypatch)
    started(w)
    try:
        fast_retries(w)
        tick(w, seconds=30)
        assert health(w)["status"] == "ok"
        down = {"on": True}
        real = w.telegram.send_message

        async def flaky(*args: Any, **kwargs: Any) -> Any:
            if down["on"]:
                await asyncio.sleep(0.01)
                raise httpx.ConnectError("Telegram is unreachable")
            return await real(*args, **kwargs)

        w.telegram.send_message = flaky
        r = send_test(w)
        assert r.status_code == 202, r.text
        test_id = r.json()["item_id"]
        w.wait(
            lambda: w.call(w.core.get_kv, notify_watch.SEND_ERROR_AT_KEY),
            "the first failed send",
        )
        tick(w, minutes=1)
        h = health(w)
        assert check(h, "sending")["status"] == "ok", h  # under 2 min: a blip
        tick(w, minutes=2)
        h = health(w)
        assert h["status"] == "fail" and banner(h), h
        assert check(h, "sending")["words"] == "Telegram sends are failing (network)"
        assert check(h, "unsent")["status"] == "ok"  # 3 min < 10 min
        # (2) the job saw the change and posted nothing to Telegram
        assert [c["status"] for c in changes(w)] == ["fail"], changes(w)
        assert notices(w) == []
        w.record(
            "1 Telegram unreachable for 3 min: fail sending, the banner, no notice",
            health=summary(h),
            banner=banner(h),
            changes=changes(w),
            notices=notices(w),
        )

        # Telegram is back: the test goes out at last; ok again, still no notice
        down["on"] = False
        w.wait(lambda: item(w, test_id)["sent"], "the test sent after the outage")
        tick(w, minutes=1)
        h = health(w)
        assert h["status"] == "ok", h
        assert notices(w) == []
        w.record(
            "2 Telegram back: the test sent, ok, still no notice",
            health=summary(h),
            changes=changes(w),
            item=item(w, test_id),
            telegram=[m["text"] for m in w.telegram.sent],
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "sending")


# --- polling dead: fail reading and exactly one notice ------------------------


def test_dead_poll_for_four_minutes_gives_one_notice(tmp_path, monkeypatch):
    w = ComposeWorld(tmp_path, monkeypatch)
    started(w)
    try:
        fast_retries(w)
        w.tick(seconds=30)
        assert health(w)["status"] == "ok"
        dead = {"on": True, "calls": 0}
        real = w.telegram.get_updates

        async def broken(*args: Any, **kwargs: Any) -> Any:
            if dead["on"]:
                dead["calls"] += 1
                await asyncio.sleep(0.01)
                raise TelegramError("getUpdates", 502, "Bad Gateway")
            return await real(*args, **kwargs)

        w.telegram.get_updates = broken
        # the poll in flight when the patch landed has ended (it would write
        # its heartbeat at a later clock): two failed polls since
        w.wait(lambda: dead["calls"] >= 2, "two failed polls")
        w.tick(minutes=3)
        h = health(w)
        assert check(h, "reading")["status"] == "ok", h  # 3 min is the limit
        w.tick(minutes=1)
        h = health(w)
        assert h["status"] == "fail" and banner(h), h
        reading = check(h, "reading")["words"]
        assert reading == "Telegram replies are not being read (last read 4 min ago)"
        sent = w.wait(lambda: notices(w), "the monitor's notice on Telegram")
        w.record(
            "1 polls failing for 4 min: fail reading, the banner, one notice",
            health=summary(h),
            banner=banner(h),
            changes=changes(w),
            notices=sent,
        )

        # (9) still failing a minute later: no second notice
        w.tick(minutes=1)
        w.settle()
        assert len(notices(w)) == 1, notices(w)
        assert [c["status"] for c in changes(w)] == ["fail"]

        # polls back: ok, recorded
        dead["on"] = False
        w.wait(lambda: polled_since(w, timedelta(0)), "a poll after the outage")
        w.tick(minutes=1)
        h = health(w)
        assert h["status"] == "ok", h
        w.record(
            "2 a minute later: still one notice; polls back: ok",
            health=summary(h),
            changes=changes(w),
            notices=notices(w),
        )

        # (I2) the reader task ends: fail reading at once; (M1) the job sees
        # the change, but a second notice within the hour is not sent
        task = w.app.state.telegram_poll_task
        w.call(task.cancel)
        w.wait(task.done, "the reader task ended")
        h = health(w)
        assert h["status"] == "fail", h
        words = check(h, "reading")["words"]
        assert words == "Telegram replies are not being read (the reader stopped)"
        w.tick(minutes=1)
        w.settle()
        assert [c["status"] for c in changes(w)] == ["fail", "ok", "fail"]
        assert len(notices(w)) == 1, notices(w)
        w.record(
            "3 the reader stopped: fail; no second notice within the hour",
            health=summary(h),
            changes=changes(w),
            notices=notices(w),
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "reading")


# --- a focused item is not unsent; a question with no item is unrouted --------


def test_focused_item_and_unrouted_question(tmp_path, monkeypatch):
    w = ComposeWorld(tmp_path, monkeypatch)
    started(w)
    try:
        t, agent = w.composed_with_build_agent(w.agents)
        acts_on_answers(w, t, agent)
        presence = w.app.state.presence
        w.call(presence.focus, "stream-086", t)
        w.agents.commit_plan(agent, PLAN_PATH, PLAN)
        got = w.brain_call(
            "request_plan_approval", {"task": t, "plan_ref": f"{agent}:{PLAN_PATH}"}
        )
        assert not got["is_error"], got
        qid = got["result"].removeprefix("approval asked: ")
        w.settle()
        rows = w.rows(
            "SELECT id, event_kind, sent_at IS NOT NULL AS sent FROM attention_items"
            " WHERE key = ?",
            f"question:{qid}",
        )
        assert rows and not rows[0]["sent"], rows
        before = len(w.telegram.sent)
        # (1) eleven minutes on, the operator still on the task: not unsent
        tick(w, minutes=11)
        h = health(w)
        assert check(h, "unsent")["status"] == "ok", h
        assert check(h, "unrouted")["status"] == "ok", h
        w.record(
            "1 a plan question while the operator watches its task: not unsent",
            item=rows[0]["event_kind"],
            unsent=check(h, "unsent"),
            telegram_sent=len(w.telegram.sent) - before,
        )
        # the operator leaves (the stream ends): the held text goes out
        lost = w.call(presence.drop, "stream-086")
        assert lost == [t], lost
        w.call(w.app.state.telegram.flush_held, t)
        w.wait(
            lambda: w.rows(
                "SELECT sent_at FROM attention_items WHERE key = ?", f"question:{qid}"
            )[0]["sent_at"],
            "the held plan question sent after the blur",
        )
        h = health(w)
        assert check(h, "unsent")["status"] == "ok", h

        # (8) the question's item is gone: unrouted after 2 min
        w.call(
            lambda: w.core.conn.execute(
                "DELETE FROM attention_items WHERE key = ?", (f"question:{qid}",)
            )
        )
        h = health(w)
        assert h["status"] == "fail" and banner(h), h
        assert check(h, "unrouted")["words"] == "1 question never reached the notifier"
        w.record(
            "2 the operator left (the held item sent); the item deleted: unrouted",
            health=summary(h),
            banner=banner(h),
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "focus_unrouted")


# --- the monitor stopped; Telegram off ----------------------------------------


def test_stopped_monitor_and_telegram_off(tmp_path, monkeypatch):
    w = ComposeWorld(tmp_path, monkeypatch)
    started(w)
    try:
        tick(w, seconds=30)
        assert health(w)["status"] == "ok"
        # (C1) the Mac sleeps 10 min: the job's first pass after it sees its
        # own last run 10 min old, and is running by definition: no change
        w.clock.advance(timedelta(minutes=10))
        tick(w, seconds=30)
        assert health(w)["status"] == "ok"
        assert changes(w) == [] and notices(w) == [], (changes(w), notices(w))
        w.record("0 a 10 min sleep: ok, no change, no notice", changes=changes(w))
        # (3) the job is no longer run: after 5 min, fail
        w.call(lambda: w.app.state.jobs._jobs.pop(notify_watch.JOB))
        tick(w, minutes=6)
        h = health(w)
        assert h["status"] == "fail" and banner(h), h
        assert check(h, "monitor")["words"] == "The notification monitor is not running"
        w.record("1 the monitor job stopped for 6 min", health=summary(h))
        # the daemon sleeps (or stops) with failure runs in kv that its
        # in-memory state no longer knows: 10 min without the job in all
        tick(w, minutes=4)
        old = iso(w.clock.now - timedelta(minutes=9))

        def stale() -> None:
            with w.core.tx():
                for key in (
                    notify_watch.POLL_ERROR_AT_KEY,
                    notify_watch.SEND_ERROR_AT_KEY,
                ):
                    w.core.set_kv_tx(key, old)
                w.core.set_kv_tx(notify_watch.SEND_ERROR_KEY, "network")
                w.core.set_kv_tx(
                    notify_watch.POLL_OK_KEY, iso(w.clock.now - timedelta(minutes=10))
                )
                w.core.set_kv_tx(
                    notify_watch.SEND_OK_KEY, iso(w.clock.now - timedelta(minutes=10))
                )

        w.call(stale)
        before = len(w.telegram.sent)
    finally:
        w.stop()
    # (C1, I1) restart with Telegram on: the first pass is no "monitor not
    # running", the stale failure runs are cleared: no fail, no notice
    w.start()
    try:
        h = health(w)  # before the first pass: the window counts from the start
        assert check(h, "monitor")["status"] == "ok", h
        tick(w, seconds=30)
        h = health(w)
        assert h["status"] == "ok" and not banner(h), h
        assert notices(w) == [] and len(w.telegram.sent) == before
        assert changes(w) == [], changes(w)
        w.record(
            "1b restarted after 10 min without the job, stale failure runs in kv:"
            " ok, no notice, no change",
            health=summary(h),
            changes=changes(w),
            notices=notices(w),
        )
    finally:
        w.stop()
    # Telegram off (no chat id): info, never a failure; a test is 409
    w.edit_settings(telegram_chat_id=None)
    w.start()
    try:
        w.tick(seconds=30)  # no Telegram, no polls
        h = health(w)
        assert h["status"] == "ok" and not banner(h), h
        r = send_test(w)
        assert r.status_code == 409, r.text
        w.record(
            "2 Telegram off: info only, ok; Send a test is 409",
            health=summary(h),
            test=r.status_code,
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "monitor_off")
