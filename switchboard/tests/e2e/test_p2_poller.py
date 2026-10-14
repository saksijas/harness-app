"""P2 Task 3: the PR watcher's poll pass, its conditions, one notice per
condition, and auto-watch on delivery.

The ways a watcher fails, the flaw rows of 017's table, written before the
code (each is pinned by a scenario below):
1. it never starts: a delivered PR is not watched until someone asks
   (`test_delivery_is_watched_until_merge`);
2. a failed page reads as "nothing new": gh fails on page 2 of the comments
   and page 1 is recorded, or the error is swallowed
   (`test_page_two_failure_is_an_error_not_silence`);
3. it hammers a failing API, or a rate limit counts as a failure and parks
   the watch (`test_page_two_failure_is_an_error_not_silence`,
   `test_rate_limit_waits_without_parking`);
4. no CI or late CI reads as "passed", or a check that starts after the
   grace never flips the state (`test_late_ci_after_grace`);
5. the same condition is announced on every poll (every scenario counts
   notices across repeated polls);
6. a daemon restart re-sends notices or treats old comments as new
   (`test_restart_does_not_renotify`);
7. a comment that lands in a polling gap (dated before the last poll) is
   lost to a time window (`test_comment_in_polling_gap_is_seen`);
8. it never stops: a merged PR is still polled (`gh` calls after the merge)
   (`test_delivery_is_watched_until_merge`).

Each scenario is one world of `artifacts/p2_poller.e2e.json`.
"""

from datetime import timedelta

from switchboard.core.store import iso
from switchboard.prwatch import store
from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.p2_harness import P2World

ARTIFACT = "p2_poller"
ROW_KEYS = (
    "id", "origin", "state", "stop_reason", "pr_state", "head_sha", "checks",
    "checks_json", "errors", "last_error", "next_poll_at", "last_poll_at",
)  # fmt: skip


def row(w: P2World, watch_id: str) -> dict:
    r = w.watch(watch_id)
    return {k: r[k] for k in ROW_KEYS}


def items(w: P2World, watch_id: str) -> list[list]:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT kind, gh_id, author, baseline FROM pr_watch_items"
            " WHERE watch_id = ? ORDER BY kind, gh_id",
            (watch_id,),
        ).fetchall()
    )
    return [[r["kind"], r["gh_id"], r["author"], r["baseline"]] for r in rows]


def notice_keys(w: P2World, watch_id: str) -> list[str]:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT key FROM pr_watch_notices WHERE watch_id = ? ORDER BY rowid",
            (watch_id,),
        ).fetchall()
    )
    return [r["key"] for r in rows]


def comment(gh_id: int, author: str = "alice", at: str = "2026-10-05T09:30:00Z"):
    return {
        "gh_id": gh_id, "author": author, "association": "MEMBER",
        "body": f"comment {gh_id}", "created_at": at,
    }  # fmt: skip


def inline(gh_id: int, author: str = "alice", at: str = "2026-10-05T09:30:00Z"):
    return {
        **comment(gh_id, author, at), "path": "core/queue.py", "line": 3,
        "commit_id": "c" * 40, "in_reply_to": None,
    }  # fmt: skip


def review(gh_id: int, author: str = "alice", at: str = "2026-10-05T09:30:00Z"):
    return {
        **comment(gh_id, author, at), "commit_id": "c" * 40,
        "review_state": "CHANGES_REQUESTED",
    }  # fmt: skip


CHECK_FAIL = {"name": "unit", "bucket": "fail", "workflow": "ci"}
CHECK_PASS = {"name": "unit", "bucket": "pass", "workflow": "ci"}
CHECK_PENDING = {"name": "unit", "bucket": "pending", "workflow": "ci"}
PENDING = {"required": [CHECK_PENDING], "all": [CHECK_PENDING], "pending": True}


def test_delivery_is_watched_until_merge(tmp_path, monkeypatch):
    w = P2World(tmp_path, monkeypatch)
    w.start()
    try:
        f = w.deliver("Watched until merge")
        (watch,) = w.watch_rows()
        assert watch["origin"] == "delivery" and watch["task_id"] == f["task"]
        assert watch["url"] == "https://github.com/octo/app/pull/1"
        w.record("1 delivered: one delivery watch", watch=row(w, watch["id"]),
                 task=f["task"], events=w.watch_events())  # fmt: skip

        wid = watch["id"]
        # The bot's own earlier comment is there at publish: the baseline.
        w.pr_read(1, headRefOid=f["head"], headRefName=f"sb/{f['task']}",
                  issue_comments=[comment(100, author="sb-bot")],
                  checks=PENDING)  # fmt: skip
        assert w.poll() == [wid]
        assert w.notices() == []
        w.record("2 first poll: baseline, no notice", watch=row(w, wid),
                 items=items(w, wid))  # fmt: skip

        # A reviewer: an inline comment, a review, an issue comment; one page
        # per item, so the issue comments span two pages.
        w.set_gh(page_size=1)
        w.add_items(1, "review_comments", inline(201))
        w.add_items(1, "reviews", review(202))
        w.add_items(1, "issue_comments", comment(203), comment(204, "sb-bot"))
        w.advance(5)
        w.poll()
        assert w.notices() == [
            "3 new review comment(s) on PR #1 (Watched until merge)\n"
            "https://github.com/octo/app/pull/1"
        ]
        w.advance(5)
        w.poll()
        assert len(w.notices()) == 1
        w.record("3 three reviewer items: one notice; again: none",
                 notices=w.notices(), keys=notice_keys(w, wid),
                 items=items(w, wid), watch=row(w, wid))  # fmt: skip

        w.pr_read(1, state="MERGED", mergedAt="2026-10-05T10:00:00Z")
        w.advance(5)
        w.poll()
        r = w.watch(wid)
        assert (r["state"], r["stop_reason"]) == ("stopped", "merged")
        assert len(w.notices()) == 2 and w.notices()[1].startswith(
            "PR #1 merged (Watched until merge)"
        )
        calls = len(w.gh_reads_calls())
        w.advance(30)
        assert w.poll() == []
        assert len(w.gh_reads_calls()) == calls
        w.record("4 merged: stopped, one notice, no gh after",
                 watch=row(w, wid), notices=w.notices(),
                 keys=notice_keys(w, wid), gh_calls_after=0,
                 events=w.watch_events())  # fmt: skip

        w.restart()  # recover's finish_delivered never re-watches the task
        assert len(w.watch_rows()) == 1
        w.record("5 restart: still one (stopped) watch", rows=len(w.watch_rows()))
        write_world_artifact(w, ARTIFACT, "delivery_until_merge")
    finally:
        w.stop()


def test_page_two_failure_is_an_error_not_silence(tmp_path, monkeypatch):
    w = P2World(tmp_path, monkeypatch)
    w.start()
    try:
        w.pr_read(7, review_comments=[inline(1), inline(2), inline(3)])
        wid = w.watch_manual(7)
        w.set_gh(fail={"endpoint": "review_comments", "page": 2, "mode": "error"})
        t = w.clock()
        w.poll()
        r = w.watch(wid)
        assert (r["errors"], r["last_error"]) == (1, "failed")
        assert r["next_poll_at"] == iso(t + timedelta(minutes=5))
        assert r["last_poll_at"] is None and r["head_sha"] is None
        assert items(w, wid) == []
        w.record("1 page 2 fails: an error, page 1 not stored",
                 watch=row(w, wid), items=items(w, wid))  # fmt: skip

        w.poll()  # not due yet: nothing happens
        assert w.watch(wid)["errors"] == 1
        for wait in (5, 10, 20, 40):
            w.advance(wait)
            w.poll()
        r = w.watch(wid)
        assert (r["state"], r["errors"]) == ("parked", 5)
        assert len(w.notices()) == 1
        assert w.notices()[0].startswith(
            "Paused watching PR #7 (octo/app) after 5 failed reads in a row"
        )
        w.advance(60)
        assert w.poll() == []
        assert len(w.notices()) == 1
        buttons = w.wait(
            lambda: [m["buttons"] for m in w.telegram.sent if m.get("buttons")],
            "the parked notice on Telegram",
        )
        w.record("2 five in a row: parked, one notice with Re-watch",
                 watch=row(w, wid), notices=w.notices(),
                 keys=notice_keys(w, wid), buttons=buttons,
                 events=w.watch_events())  # fmt: skip

        # Re-watch, still failing: a second park is a second notice (R9).
        def rewatch() -> bool:
            with w.core.tx():
                return store.rewatch_tx(w.core.conn, wid, w.clock())

        assert w.call(rewatch) is True
        for wait in (0, 5, 10, 20, 40):
            w.advance(wait)
            w.poll()
        r = w.watch(wid)
        assert (r["state"], r["errors"]) == ("parked", 5)
        assert len(w.notices()) == 2
        keys = notice_keys(w, wid)
        assert len(keys) == 2 and keys[0] != keys[1]
        w.record("3 re-watched and parked again: a second notice",
                 watch=row(w, wid), notices=w.notices(), keys=keys)  # fmt: skip
        write_world_artifact(w, ARTIFACT, "page_two_failure")
    finally:
        w.stop()


def test_checks_failure_drops_the_whole_pass(tmp_path, monkeypatch):
    w = P2World(tmp_path, monkeypatch)
    w.start()
    try:
        w.pr_read(12, checks=PENDING)
        wid = w.watch_manual(12)
        w.poll()  # baseline
        before = row(w, wid)
        w.add_items(12, "issue_comments", comment(501), comment(502))
        w.pr_read(12, headRefOid="d" * 40)
        w.set_gh(fail={"endpoint": "checks", "page": 1, "mode": "error"})
        w.advance(5)
        w.poll()
        r = w.watch(wid)
        assert (r["errors"], r["last_error"]) == (1, "failed")
        assert r["head_sha"] == before["head_sha"] == "a" * 40
        assert r["last_poll_at"] == before["last_poll_at"]
        assert items(w, wid) == [] and w.notices() == []
        w.record("1 checks fail after new comments: nothing of the pass kept",
                 before=before, watch=row(w, wid), items=items(w, wid),
                 notices=w.notices())  # fmt: skip

        w.set_gh(fail={})
        w.advance(5)
        w.poll()
        assert len(w.notices()) == 1 and w.notices()[0].startswith(
            "2 new review comment(s) on PR #12 (octo/app)"
        )
        assert w.watch(wid)["head_sha"] == "d" * 40
        w.record("2 next good poll: the comments and the head", watch=row(w, wid),
                 notices=w.notices(), keys=notice_keys(w, wid))  # fmt: skip
        write_world_artifact(w, ARTIFACT, "checks_failure")
    finally:
        w.stop()


def test_rate_limit_waits_without_parking(tmp_path, monkeypatch):
    w = P2World(tmp_path, monkeypatch)
    w.start()
    try:
        w.pr_read(8)
        wid = w.watch_manual(8)
        reset = w.clock() + timedelta(minutes=7)
        w.set_gh(
            fail={"endpoint": "issue_comments", "page": 1, "mode": "rate_limit"},
            rate_limit_reset=int(reset.timestamp()),
        )
        w.poll()
        r = w.watch(wid)
        assert r["next_poll_at"] == iso(reset)
        assert (r["errors"], r["last_error"], r["state"]) == (0, "rate_limited",
                                                              "watching")  # fmt: skip
        for _ in range(6):  # never parks, however often it is limited
            w.advance(7)
            w.poll()
        assert w.watch(wid)["state"] == "watching" and w.notices() == []
        w.record("1 rate limited: waits for the reset, errors stay 0",
                 watch=row(w, wid), events=w.watch_events())  # fmt: skip

        w.set_gh(fail={})
        w.advance(7)
        w.poll()
        r = w.watch(wid)
        assert (r["errors"], r["last_error"]) == (0, None)
        w.record("2 limit lifted: an ordinary poll", watch=row(w, wid))
        write_world_artifact(w, ARTIFACT, "rate_limit")
    finally:
        w.stop()


def test_late_ci_after_grace(tmp_path, monkeypatch):
    w = P2World(tmp_path, monkeypatch)
    w.start()
    try:
        w.pr_read(9)  # no checks at publish
        wid = w.watch_manual(9)
        w.poll()
        assert w.watch(wid)["checks"] == "waiting"
        w.advance(5)
        w.poll()
        assert w.watch(wid)["checks"] == "waiting" and w.notices() == []
        w.record("1 no checks within the grace: waiting", watch=row(w, wid))

        w.advance(6)
        w.poll()
        assert w.watch(wid)["checks"] == "none"
        assert w.notices() == [
            "No CI reported on PR #9 (octo/app) at aaaaaaa after 10 minutes.\n"
            "https://github.com/octo/app/pull/9"
        ]
        w.advance(5)
        w.poll()
        assert len(w.notices()) == 1
        w.record("2 after the grace: none, one no_ci notice", watch=row(w, wid),
                 notices=w.notices())  # fmt: skip

        w.pr_read(9, checks={"required": [CHECK_FAIL], "all": [CHECK_FAIL]})
        w.advance(5)
        w.poll()
        assert w.watch(wid)["checks"] == "failed"
        assert w.notices()[1].startswith(
            "Checks failed on PR #9 (octo/app) at aaaaaaa: unit"
        )
        w.advance(5)
        w.poll()
        assert len(w.notices()) == 2
        w.record("3 a check starts late and fails: one notice", watch=row(w, wid),
                 notices=w.notices())  # fmt: skip

        w.pr_read(9, headRefOid="b" * 40,
                  checks={"required": [CHECK_PASS], "all": [CHECK_PASS]})  # fmt: skip
        w.advance(5)
        w.poll()
        assert w.watch(wid)["checks"] == "passed"
        assert w.notices()[2].startswith("Checks passed on PR #9 (octo/app) at bbbbbbb")
        assert notice_keys(w, wid) == [
            "no_ci:aaaaaaa", "checks_failed:aaaaaaa", "checks_passed:bbbbbbb",
        ]  # fmt: skip
        w.record("4 new head, passing: checks_passed keyed by the new head",
                 watch=row(w, wid), notices=w.notices(),
                 keys=notice_keys(w, wid), events=w.watch_events())  # fmt: skip
        write_world_artifact(w, ARTIFACT, "late_ci")
    finally:
        w.stop()


def test_restart_does_not_renotify(tmp_path, monkeypatch):
    w = P2World(tmp_path, monkeypatch)
    w.start()
    try:
        f = w.deliver("Restart mid-watch")
        (watch,) = w.watch_rows()
        wid = watch["id"]
        w.pr_read(1, headRefOid=f["head"], headRefName=f"sb/{f['task']}",
                  checks=PENDING)  # fmt: skip
        w.poll()  # baseline (nothing yet)
        w.add_items(1, "review_comments", inline(301), inline(302))
        w.add_items(1, "issue_comments", comment(303))
        w.advance(5)
        w.poll()
        assert len(w.notices()) == 1 and w.notices()[0].startswith(
            "3 new review comment(s) on PR #1 (Restart mid-watch)"
        )
        w.record("1 three comments: one notice", notices=w.notices())

        w.restart()
        w.advance(5)
        assert w.poll() == [wid]
        assert len(w.notices()) == 1
        assert len(w.watch_rows()) == 1
        w.record("2 restart and poll: no notice, same watch",
                 notices=w.notices(), watch=row(w, wid))  # fmt: skip

        w.add_items(1, "issue_comments", comment(304, author="bob"))
        w.advance(5)
        w.poll()
        assert w.notices()[1:] == [
            "1 new review comment(s) on PR #1 (Restart mid-watch)\n"
            "https://github.com/octo/app/pull/1"
        ]
        w.advance(5)
        w.poll()
        assert len(w.notices()) == 2
        w.record("3 one more comment: exactly one notice", notices=w.notices(),
                 keys=notice_keys(w, wid), items=items(w, wid))  # fmt: skip
        write_world_artifact(w, ARTIFACT, "restart")
    finally:
        w.stop()


def test_comment_in_polling_gap_is_seen(tmp_path, monkeypatch):
    w = P2World(tmp_path, monkeypatch)
    w.start()
    try:
        w.pr_read(11, checks=PENDING)
        wid = w.watch_manual(11)
        w.poll()
        w.advance(5)
        w.poll()
        last = w.watch(wid)["last_poll_at"]
        # Created (GitHub's clock) an hour before the last poll: it was
        # still in review when the poll ran.
        w.add_items(11, "reviews",
                    review(401, at="2026-10-05T08:05:00Z"))  # fmt: skip
        w.advance(5)
        w.poll()
        assert w.notices() == [
            "1 new review comment(s) on PR #11 (octo/app)\n"
            "https://github.com/octo/app/pull/11"
        ]
        w.record("1 a backdated review is new: tracked by id, not by time",
                 last_poll_before=last, notices=w.notices(),
                 keys=notice_keys(w, wid), items=items(w, wid))  # fmt: skip
        write_world_artifact(w, ARTIFACT, "polling_gap")
    finally:
        w.stop()
