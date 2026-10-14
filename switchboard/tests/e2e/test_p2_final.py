"""P2 final: the whole-branch review's fixes.

The ways it failed, written before the fixes (each is pinned below):
1. a watch whose slug the URL parser accepts but the gh reader rejects
   (`../app#1`, `o/..#2`, a 101-character repo) raises out of the poll pass
   every minute, so no other watch is ever polled
   (`test_poisoned_watch_does_not_starve_others`);
2. the open-comment count never reaches 0 (replies under a fixed root, empty
   or approving reviews count), and Send to builder resends addressed
   threads (`test_open_items_one_definition`);
3. a delivery watch baselines the comments posted before its first poll, so
   the reviewer who was first is never heard (`test_open_items_one_definition`);
4. `/status` loses its "Nothing running" line with a live watch, and a long
   watch list is cut without saying so (`test_status_keeps_fallback`);
5. the parked notice's button has the old callback shape, "check now" ignores
   `pr_watch.enabled`, and a parked watch never times out
   (`test_final_minors`).

Each scenario is one world of `artifacts/p2_final.e2e.json`.
"""

import json

import pytest

from switchboard.core import snapshot
from switchboard.prwatch import actions, gh_reads, notices, poller, store
from tests.e2e.m4_harness import Agents, write_world_artifact
from tests.e2e.p2_harness import P2World
from tests.e2e.test_p2_fixup import deliver_original, refusal

ARTIFACT = "p2_final"
BAD_SLUGS = [
    "../app#1",
    "o/..#2",
    ".../x#4",
    f"o/{'r' * 101}#5",
    "https://github.com/../app/pull/6",
]


def comment(gh_id: int, author: str = "alice") -> dict:
    return {
        "gh_id": gh_id, "author": author, "association": "MEMBER",
        "body": f"comment {gh_id}", "created_at": "2026-10-05T09:30:00Z",
    }  # fmt: skip


def inline(gh_id: int, head: str, reply_to: int | None = None) -> dict:
    return {
        **comment(gh_id), "path": "core/queue.py", "line": 3, "commit_id": head,
        "in_reply_to": reply_to,
    }  # fmt: skip


def review(gh_id: int, state: str, body: str) -> dict:
    return {**comment(gh_id), "body": body, "commit_id": "c" * 40,
            "review_state": state}  # fmt: skip


def test_poisoned_watch_does_not_starve_others(tmp_path, monkeypatch):
    w = P2World(tmp_path, monkeypatch)
    w.start()
    try:
        # One validator on every surface.
        for text in BAD_SLUGS:
            with pytest.raises(ValueError):
                gh_reads.parse_pr_url(text)
            with pytest.raises(actions.ActionError) as err:
                w.call(actions.watch, w.core, w.config.settings.pr_watch, text)
            assert err.value.status == 422
        assert w.api("POST", "/api/pr-watches", json={"url": BAD_SLUGS[0]}
                     ).status_code == 422  # fmt: skip
        tool = w.call(w.brain.call, "watch_pr", {"url": BAD_SLUGS[1]})
        assert tool.get("is_error")
        assert w.watch_rows() == []
        w.record("1 every surface refuses", slugs=BAD_SLUGS)

        # A poisoned row that got in some other way (an older build).
        w.pr_read(8)
        good = w.watch_manual(8)
        bad = w.call(_insert_bad, w)
        w.poll()
        outcome = []
        for _ in range(6):
            w.advance(41)
            assert good in w.poll()  # the pass is never aborted
            outcome.append([
                w.watch(good)["last_poll_at"] is not None,
                w.watch(bad)["state"], w.watch(bad)["errors"],
            ])  # fmt: skip
        assert w.watch(good)["errors"] == 0
        assert w.watch(bad)["state"] == "parked"
        assert w.watch(bad)["last_error"] == "failed"
        assert len([n for n in w.notices() if n.startswith("Paused")]) == 1
        w.record("2 the good watch polls on; the bad one backs off and parks",
                 outcome=outcome, bad=w.watch(bad)["next_poll_at"],
                 good=w.watch(good)["last_poll_at"])  # fmt: skip
        write_world_artifact(w, ARTIFACT, "poisoned_watch")
    finally:
        w.stop()


def _insert_bad(w: P2World) -> str:
    core = w.core
    with core.tx():
        watch, _ = store.start_watch_tx(
            core.conn, slug="../app", number=1, url="https://github.com/x/pull/1",
            task_id=None, origin="manual", now=core.clock(),
            settings=w.config.settings.pr_watch,
        )  # fmt: skip
    return watch.id


def test_open_items_one_definition(tmp_path, monkeypatch):
    w = P2World(tmp_path, monkeypatch)
    w.start()
    try:
        a = Agents(w)
        f = deliver_original(w, a)
        head = f["head"]
        (watch,) = w.watch_rows()
        wid = watch["id"]
        # Posted before the delivery watch's first poll (R17: no baseline);
        # the bot's own comment is never new.
        w.pr_read(1, headRefOid=head, headRefName=f["branch"],
                  issue_comments=[comment(100, "sb-bot"), comment(101)])  # fmt: skip
        assert w.poll() == [wid]
        assert [n for n in w.notices() if "new review comment" in n] == [
            f"1 new review comment(s) on PR #1 ({_title(w, wid)})\n{watch['url']}"
        ]
        w.record("1 delivery watch: no baseline", notices=w.notices(),
                 count=_count(w, wid))  # fmt: skip

        w.add_items(1, "review_comments", inline(301, head), inline(302, head, 301))
        w.add_items(1, "reviews", review(303, "APPROVED", ""),
                    review(304, "COMMENTED", "  "))  # fmt: skip
        w.advance(6)
        w.poll()
        assert _count(w, wid) == 3  # the issue comment, the root, its reply
        w.judge.script(
            json.dumps(
                {
                    "head_sha": head,
                    "findings": [
                        {
                            "id": "C301",
                            "verdict": "fixed",
                            "evidence": "+new",
                            "note": "done",
                        }
                    ],
                }
            )
        )
        assert w.judge_next() == "done"
        # The root is fixed: its reply no longer counts; the issue comment
        # does until it is ignored.
        assert _count(w, wid) == 1
        w.call(actions.ignore, w.core, wid)
        assert _count(w, wid) == 0
        assert refusal(w, wid) == "nothing_to_fix"
        w.record("2 all judged fixed: count 0, nothing to fix",
                 count=_count(w, wid), refusal=refusal(w, wid),
                 verdicts=w.verdicts(wid))  # fmt: skip
        write_world_artifact(w, ARTIFACT, "open_items")
    finally:
        w.stop()


def _count(w: P2World, wid: str) -> int:
    return w.call(store.open_comment_count, w.core.conn, wid)


def _title(w: P2World, wid: str) -> str:
    return w.call(poller._title, w.core, store.get_watch(w.core.conn, wid))


def test_status_keeps_fallback(tmp_path, monkeypatch):
    w = P2World(tmp_path, monkeypatch)
    w.start()
    try:
        w.watch_manual(5)
        text = snapshot.format_status(w.call(snapshot.status_snapshot, w.core))
        assert text.splitlines()[0] == (
            "Nothing running, queue empty, no pending questions."
        )
        assert text.splitlines()[1].startswith("PR octo/app#5 ")
        w.record("1 one watch", status=text)
        for n in range(6, 6 + snapshot.LIST_CAP):
            w.watch_manual(n)
        long = snapshot.format_status(w.call(snapshot.status_snapshot, w.core))
        assert "+1 more PR watches" in long.splitlines()
        w.record("2 the list is capped and says so", lines=long.splitlines())
        write_world_artifact(w, ARTIFACT, "status_fallback")
    finally:
        w.stop()


def test_final_minors(tmp_path, monkeypatch):
    sent: list[tuple[str, list]] = []
    w = P2World(tmp_path, monkeypatch, pr_watch={"max_consecutive_errors": 2})
    w.start()
    try:
        w.call(
            notices.bind_poster,
            w.core,
            lambda mid, buttons: sent.append((mid, buttons)),
        )
        w.pr_read(9)
        wid = w.watch_manual(9)
        w.set_gh(fail={"endpoint": "pr_view", "mode": "error"})
        for _ in range(3):
            w.poll()
            w.advance(11)
        # The parked notice's button uses the shared callback shape.
        parked = [b for _, bs in sent for b in bs if b[0] == poller.REWATCH_LABEL]
        assert parked == [(poller.REWATCH_LABEL, f"pw:rewatch:{wid}")]
        assert actions.parse_callback(parked[0][1]) == ("rewatch", wid, None)
        assert actions.parse_callback(f"pw:{wid}:rewatch")[:2] == ("rewatch", wid)
        assert w.watch(wid)["state"] == "parked"
        w.record("1 parked: new-shape Re-watch", buttons=parked)

        # Parked past its deadline: stopped `timeout`, one notice.
        w.advance(60 * 24 * 15)
        w.poll()
        w.poll()
        assert w.watch(wid)["state"] == "stopped"
        assert w.watch(wid)["stop_reason"] == "timeout"
        assert len([n for n in w.notices() if n.startswith("Stopped watching")]) == 1
        w.record("2 parked past the deadline", row=w.watch(wid)["stop_reason"],
                 notices=w.notices())  # fmt: skip

        # "Check now" honors pr_watch.enabled.
        w.config.settings.pr_watch.enabled = False
        other = w.watch_manual(10)
        with pytest.raises(LookupError):
            w.call(poller.poll_one, w.core, other, now=w.clock(), force=True)
        w.record("3 check now refused while the watcher is off")
        write_world_artifact(w, ARTIFACT, "minors")
    finally:
        w.stop()
