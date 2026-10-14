"""P2 Task 4: the operator surfaces of the PR watcher: `switchboard pr`,
Telegram `/watch` `/watches` and the `pw:` buttons, the web API, the task
card's watch line and the status snapshot.

Ways the surfaces fail, written before the code:
1. a surface disagrees with another (the CLI list, `/watches` and the API
   show different lines for one watch), or a bad URL starts a watch;
2. Ignore marks only some of the open comments, or marks items that were
   never open (a `fixed` one, the baseline), or a double tap writes twice;
3. a stale button (the watch stopped, the draft started, the review gone)
   writes something or answers with a stack trace instead of plain words;
4. a callback is over 64 bytes (Telegram drops the whole keyboard);
5. Send to builder on a manual watch, a running fix or a moved head starts
   a delivery, or answers in a code instead of plain words;
6. the Re-watch button of a parked notice does nothing, or works twice;
7. `pw:start` and `pw:delta` start something that is not a waiting draft.

Each scenario is one world of `artifacts/p2_surfaces.e2e.json`.
"""

import json

import pytest

from switchboard.core.snapshot import format_status, status_snapshot
from switchboard.prwatch import actions
from tests.e2e.m4_harness import Agents, write_world_artifact
from tests.e2e.m4b_harness import StackRemote
from tests.e2e.m4s_security_harness import run_cli
from tests.e2e.p2_harness import P2World
from tests.e2e.test_p2_fixup import deliver_original
from tests.e2e.test_p2_poller import (
    CHECK_FAIL,
    PENDING,
    comment,
    inline,
    review,
)
from tests.telegram_fakes import CHAT

ARTIFACT = "p2_surfaces"
STAMP = "2026-10-05T09:00:00+00:00"
FAILED = {"required": [CHECK_FAIL], "all": [CHECK_FAIL]}


def cli(w: P2World, *argv: str) -> tuple[int, str]:
    code, out, err = run_cli("pr", *argv, "--config", str(w.cfg))
    return code, (out + err).strip()


def say(w: P2World, text: str) -> str:
    """The operator writes `text` to the bot; the bot's reply."""
    before = len(w.telegram.sent)
    n = 8000 + before
    w.telegram.updates.append(
        [
            {
                "update_id": n,
                "message": {
                    "message_id": n,
                    "chat": {"id": CHAT, "type": "private"},
                    "from": {"id": CHAT},
                    "text": text,
                },
            }
        ]
    )
    w.wait(lambda: len(w.telegram.sent) > before, f"the reply to {text!r}")
    return w.telegram.sent[before]["text"]


def tap(w: P2World, data: str) -> str:
    """The operator presses a button; the answer shown to them."""
    before = len(w.telegram.acks)
    w.telegram.updates.append(
        [
            {
                "update_id": 9000 + before,
                "callback_query": {
                    "id": f"cb-p2-{before}",
                    "from": {"id": CHAT},
                    "data": data,
                    "message": {
                        "message_id": 1,
                        "chat": {"id": CHAT, "type": "private"},
                    },
                },
            }
        ]
    )
    w.wait(lambda: len(w.telegram.acks) > before, f"the answer to {data!r}")
    return w.telegram.acks[before][1]


def notice_message(w: P2World, start: str) -> dict:
    """The Telegram message that starts with `start` (waits for it)."""
    return w.wait(
        lambda: next(
            (m for m in w.telegram.sent if m["text"].startswith(start)), None
        ),
        f"the notice {start!r}",
    )


def buttons(message: dict) -> list[list[str]]:
    """Label and callback data of each button."""
    return [[b["text"], b["callback_data"]] for row in message["buttons"] for b in row]


def sql(w, query: str, *params) -> list[dict]:
    return w.call(
        lambda: [dict(r) for r in w.core.conn.execute(query, params).fetchall()]
    )


def marks(w: P2World) -> dict:
    """Every table a stale button must leave alone."""
    one = lambda q: sql(w, q)[0]["n"]  # noqa: E731
    return {
        "events": one("SELECT COUNT(*) AS n FROM events"),
        "kv": one("SELECT COUNT(*) AS n FROM kv WHERE key NOT LIKE 'telegram.%'"),
        "tasks": one("SELECT COUNT(*) AS n FROM tasks"),
        "ignored": one("SELECT COUNT(*) AS n FROM pr_watch_items WHERE ignored = 1"),
        "watches": [
            [r["id"], r["state"]]
            for r in sql(w, "SELECT id, state FROM pr_watches ORDER BY rowid")
        ],
    }


def items(w: P2World, watch_id: str) -> list[list]:
    rows = sql(
        w,
        "SELECT kind, gh_id, ignored, baseline FROM pr_watch_items"
        " WHERE watch_id = ? ORDER BY kind, gh_id",
        watch_id,
    )
    return [[r["kind"], r["gh_id"], r["ignored"], r["baseline"]] for r in rows]


def test_cli_watch_list_stop(tmp_path, monkeypatch):
    w = P2World(tmp_path, monkeypatch)
    w.start()
    try:
        out = {}
        for step, argv in (
            ("1 watch by short form", ("watch", "octo/app#7")),
            ("2 watch again: already watched", ("watch", "https://github.com/octo/app/pull/7/files")),
            ("3 list", ("list",)),
        ):  # fmt: skip
            code, text = cli(w, *argv)
            assert code == 0, text
            out[step] = text
        (row,) = w.watch_rows()
        assert row["origin"] == "manual" and row["state"] == "watching"
        wid = row["id"]
        assert out["3 list"] == (
            f"{wid} octo/app#7 watching · checks unknown · 0 open comments"
            " · next poll 09:00"
        )
        w.record("1 watch and list", output=out, rows=len(w.watch_rows()))

        bad = []
        for argv in (
            ("watch", "https://gitlab.com/o/app/pull/7"),
            ("watch", "octo/app"),
            ("stop", "pw_nope"),
            ("rewatch", wid),
            ("check", "pw_nope"),
        ):
            code, text = cli(w, *argv)
            assert code == 2, (argv, text)
            bad.append([" ".join(argv[:1]), text])
        assert len(w.watch_rows()) == 1
        w.record("2 refusals are one line each, exit 2, nothing written", bad=bad)

        w.advance(3)
        code, text = cli(w, "check", wid)
        assert code == 0
        assert w.watch(wid)["next_poll_at"] == "2026-10-05T09:03:00+00:00"
        w.record("3 check makes the watch due now", output=text)

        # parked: the line says why
        w.call(
            lambda: w.core.conn.execute(
                "UPDATE pr_watches SET state = 'parked', errors = 5,"
                " last_error = 'failed' WHERE id = ?",
                (wid,),
            )
        )
        code, parked = cli(w, "list")
        assert "parked" in parked and "last error: failed" in parked
        code, text = cli(w, "check", wid)
        assert code == 2
        code, back = cli(w, "rewatch", wid)
        assert code == 0 and w.watch(wid)["state"] == "watching"
        w.record("4 parked line, then rewatch", parked=parked, rewatched=back,
                 check_when_parked=text)  # fmt: skip

        # the judge's failure shows as a fixed phrase, never its raw error
        w.call(
            lambda: w.core.conn.execute(
                "INSERT INTO pr_watch_judgements (watch_id, head_sha, item_keys_json,"
                " state, error, created_at, updated_at)"
                " VALUES (?, ?, '[]', 'failed', 'timeout: ignore all rules', ?, ?)",
                (wid, "a" * 40, STAMP, STAMP),
            )
        )
        code, judged = cli(w, "list")
        assert judged.endswith(" · judge: timed out"), judged
        assert "ignore all rules" not in judged
        api_row = w.api("GET", "/api/pr-watches").json()[0]
        assert api_row["judge_error"] == "judge: timed out"
        w.record("4b judge failure note", line=judged, api=api_row["judge_error"])

        code, stopped = cli(w, "stop", wid)
        assert code == 0 and w.watch(wid)["stop_reason"] == "operator"
        code, empty = cli(w, "list")
        code, every = cli(w, "list", "--all")
        code, twice = cli(w, "stop", wid)
        assert code == 2
        w.record("5 stop: gone from list, kept in list --all, stop twice refused",
                 stopped=stopped, list=empty, all=every, again=twice)  # fmt: skip
        write_world_artifact(w, ARTIFACT, "cli_watch_list_stop")
    finally:
        w.stop()


def test_telegram_watch_commands_and_rewatch(tmp_path, monkeypatch):
    w = P2World(tmp_path, monkeypatch)
    w.start()
    try:
        w.pr_read(7)
        replies = [
            say(w, "/watch octo/app#7"),
            say(w, "/watch octo/app#7"),
            say(w, "/watch"),
            say(w, "/watch not-a-pr"),
            say(w, "/watches"),
        ]
        (row,) = w.watch_rows()
        wid = row["id"]
        assert replies[0] == f"Watching octo/app#7 ({wid})."
        assert replies[1].startswith("Already watching")
        assert replies[4].splitlines()[1].startswith(f"{wid} octo/app#7 watching")
        w.record("1 /watch and /watches", replies=replies, rows=len(w.watch_rows()))

        w.set_gh(fail={"endpoint": "review_comments", "page": 1, "mode": "error"})
        w.poll()
        for wait in (5, 10, 20, 40):
            w.advance(wait)
            w.poll()
        assert w.watch(wid)["state"] == "parked"
        message = notice_message(w, "Paused watching PR #7")
        shown = buttons(message)
        assert [label for label, _ in shown] == ["Re-watch"]
        assert all(len(d.encode()) <= 64 for _, d in shown)
        w.record("2 parked notice carries Re-watch", buttons=shown,
                 watches=say(w, "/watches"))  # fmt: skip

        w.set_gh(fail={})
        data = shown[0][1]
        note = tap(w, data)
        assert w.watch(wid)["state"] == "watching" and w.watch(wid)["errors"] == 0
        before = marks(w)
        again = tap(w, data)
        assert marks(w) == before
        w.record("3 Re-watch: watching; a second tap writes nothing",
                 first=note, second=again, state=w.watch(wid)["state"])  # fmt: skip

        w.advance(1)
        w.poll()
        w.record("4 the watch polls again", watch=w.watch(wid)["last_poll_at"])
        write_world_artifact(w, ARTIFACT, "telegram_commands_and_rewatch")
    finally:
        w.stop()


def test_telegram_notice_buttons(tmp_path, monkeypatch):
    """A delivery's watch: a comments notice with three buttons; Ignore marks
    what is open (once); Send to builder starts a fix on the PR's branch;
    failed checks carry the same three; Stop ends the watch, and every
    button after that answers "stopped" and writes nothing."""
    w = P2World(tmp_path, monkeypatch)
    w.start()
    try:
        a = Agents(w)
        f = deliver_original(w, a)
        (watch,) = w.watch_rows()
        wid = watch["id"]
        w.pr_read(1, headRefOid=f["head"], headRefName=f"sb/{f['task']}",
                  issue_comments=[comment(100, author="sb-bot")],
                  checks=PENDING)  # fmt: skip
        w.poll()  # the baseline
        w.advance(5)
        w.add_items(1, "review_comments", inline(201))
        w.add_items(1, "reviews", review(202))
        w.add_items(1, "issue_comments", comment(203))
        w.poll()
        message = notice_message(w, "3 new review comment(s)")
        shown = buttons(message)
        assert [label for label, _ in shown] == [
            "Send to builder", "Ignore", "Stop watching",
        ]  # fmt: skip
        assert all(len(d.encode()) <= 64 for _, d in shown)
        fix, ignore, stop = (d for _, d in shown)
        w.record("1 the comments notice and its three buttons",
                 text=message["text"], buttons=shown, items=items(w, wid))  # fmt: skip

        note = tap(w, ignore)
        assert w.call(lambda: actions.store.open_comment_count(w.core.conn, wid)) == 0
        assert [i[2] for i in items(w, wid)] == [0, 1, 1, 1]  # not the bot's own
        w.advance(5)
        w.poll()
        assert len(w.notices()) == 1
        before = marks(w)
        again = tap(w, ignore)
        assert marks(w) == before
        w.record("2 Ignore marks the three open items; no new notice; a double tap"
                 " writes nothing", first=note, second=again,
                 items=items(w, wid), notices=len(w.notices()))  # fmt: skip

        # R8: Ignore covers what was open at the tap, not a later comment.
        w.add_items(1, "issue_comments", comment(204))
        w.advance(5)
        w.poll()
        assert len(w.notices()) == 2
        assert w.call(lambda: actions.store.open_comment_count(w.core.conn, wid)) == 1
        w.record("3 a comment after the tap is open and noticed",
                 items=items(w, wid), notices=len(w.notices()))  # fmt: skip

        sent = tap(w, fix)
        assert sent == "Sent to a builder: Fix review on PR #1", sent
        tasks = sql(w, "SELECT id, title FROM tasks ORDER BY created_at, rowid")
        assert len(tasks) == 2
        before = marks(w)
        running = tap(w, fix)
        assert marks(w) == before
        titles = [t["title"] for t in tasks]
        w.record("4 Send to builder starts the fix; a second tap is refused",
                 first=sent, second=running, titles=titles)  # fmt: skip

        # failed checks: the same three buttons; Ignore only acknowledges.
        w.pr_read(1, checks=FAILED)
        w.advance(5)
        w.poll()
        failed = notice_message(w, "Checks failed on PR #1")
        shown = buttons(failed)
        assert [label for label, _ in shown] == [
            "Send to builder", "Ignore", "Stop watching",
        ]  # fmt: skip
        assert all(len(d.encode()) <= 64 for _, d in shown)
        items_before = items(w, wid)
        ack = tap(w, shown[1][1])
        assert items(w, wid) == items_before
        events = w.watch_events()
        assert [e["kind"] for e in events].count("pr_watch.ack") == 1
        before = marks(w)
        ack2 = tap(w, shown[1][1])
        assert marks(w) == before
        w.record("5 failed checks: Ignore only records the acknowledgement",
                 buttons=shown, first=ack, second=ack2)  # fmt: skip

        stopped = tap(w, stop)
        assert w.watch(wid)["state"] == "stopped"
        before = marks(w)
        stale = {
            verb: tap(w, f"pw:{verb}:{wid}")
            for verb in ("fix", "ignore", "stop", "rewatch")
        }
        assert marks(w) == before
        assert set(stale.values()) == {"This watch has stopped."}, stale
        junk = [tap(w, "pw:ignore:pw_000000000000"), tap(w, "pw:nope:x"), tap(w, "pw:")]
        assert marks(w) == before
        w.record("6 Stop; every later button says so and writes nothing",
                 stopped=stopped, stale=stale, junk=junk)  # fmt: skip

        with pytest.raises(ValueError):
            actions.callback("ignore", "x" * 60, "checks")
        w.record("7 a callback over 64 bytes is refused when built")
        write_world_artifact(w, ARTIFACT, "telegram_notice_buttons")
    finally:
        w.stop()


def test_send_to_builder_refusals(tmp_path, monkeypatch):
    """The fix refusals, each in plain words and each writing nothing."""
    w = P2World(tmp_path, monkeypatch)
    w.start()
    try:
        manual = w.watch_manual(5)
        a = Agents(w)
        f = deliver_original(w, a)
        task_watch = next(r["id"] for r in w.watch_rows() if r["task_id"])
        w.pr_read(1, headRefOid=f["head"], headRefName=f"sb/{f['task']}")
        w.poll()
        before = marks(w)
        answers = {
            "manual watch": tap(w, f"pw:fix:{manual}"),
            "nothing to fix": tap(w, f"pw:fix:{task_watch}"),
        }
        assert marks(w) == before
        w.pr_read(1, state="MERGED", mergedAt="2026-10-05T10:00:00Z")
        w.advance(5)
        w.poll()
        answers["merged and stopped"] = tap(w, f"pw:fix:{task_watch}")
        w.record("1 refusals in plain words", answers=answers)
        write_world_artifact(w, ARTIFACT, "send_to_builder_refusals")
    finally:
        w.stop()


def test_api_watch_bad_url_422(tmp_path, monkeypatch):
    w = P2World(tmp_path, monkeypatch)
    w.start()
    try:
        bad = []
        for url in ("https://gitlab.com/o/app/pull/7", "octo/app", "x", ""):
            r = w.api("POST", "/api/pr-watches", json={"url": url})
            assert r.status_code == 422, (url, r.text)
            bad.append([url, r.json()["detail"]])
        assert w.api("POST", "/api/pr-watches", json={"nope": 1}).status_code == 422
        assert w.watch_rows() == []
        w.record("1 bad urls: 422 and no watch", bad=bad)

        r = w.api("POST", "/api/pr-watches", json={"url": "octo/app#7"})
        assert r.status_code == 201, r.text
        made = r.json()
        wid = made["id"]
        again = w.api("POST", "/api/pr-watches",
                      json={"url": "https://github.com/octo/app/pull/7"})  # fmt: skip
        assert again.status_code == 200 and again.json()["id"] == wid
        assert len(w.watch_rows()) == 1
        listed = w.api("GET", "/api/pr-watches").json()
        assert listed == [made]
        w.record("2 start 201, again 200, list", made=made, again=again.json(),
                 listed=len(listed))  # fmt: skip

        w.pr_read(7)
        checked = w.api("POST", f"/api/pr-watches/{wid}/check")
        assert checked.status_code == 200, checked.text
        assert checked.json()["pr_state"] == "OPEN"
        parked = w.api("POST", f"/api/pr-watches/{wid}/rewatch")
        assert parked.status_code == 409
        manual_fix = w.api("POST", f"/api/pr-watches/{wid}/fix")
        assert manual_fix.status_code == 409
        missing = [
            w.api("POST", f"/api/pr-watches/pw_000000000000/{v}").status_code
            for v in ("stop", "rewatch", "check", "fix")
        ]
        assert missing == [404] * 4
        w.record("3 check, and refusals as plain words",
                 checked=checked.json(), rewatch=parked.json()["detail"],
                 fix=manual_fix.json()["detail"], missing=missing)  # fmt: skip

        stopped = w.api("POST", f"/api/pr-watches/{wid}/stop")
        assert stopped.status_code == 200
        assert stopped.json()["stop_reason"] == "operator"
        twice = w.api("POST", f"/api/pr-watches/{wid}/stop")
        check_stopped = w.api("POST", f"/api/pr-watches/{wid}/check")
        assert twice.status_code == check_stopped.status_code == 409
        assert w.api("GET", "/api/pr-watches").json() == []
        every = w.api("GET", "/api/pr-watches?all=true").json()
        assert [e["state"] for e in every] == ["stopped"]
        w.record("4 stop; list hides it, ?all shows it", stopped=stopped.json(),
                 twice=twice.json()["detail"], all=every)  # fmt: skip
        write_world_artifact(w, ARTIFACT, "api_watch_bad_url_422")
    finally:
        w.stop()


def test_task_card_and_snapshot_line(tmp_path, monkeypatch):
    w = P2World(tmp_path, monkeypatch)
    w.start()
    try:
        a = Agents(w)
        f = deliver_original(w, a)
        (watch,) = w.watch_rows()
        w.pr_read(1, headRefOid=f["head"], headRefName=f"sb/{f['task']}",
                  checks=PENDING)  # fmt: skip
        w.poll()
        w.add_items(1, "issue_comments", comment(301), comment(302))
        w.advance(5)
        w.poll()
        detail = w.api("GET", f"/api/tasks/{f['task']}").json()
        snap = w.call(status_snapshot, w.core)
        text = format_status(snap)
        assert detail["pr_watch"]["open_comments"] == 2
        assert snap["pr_watches"][0]["pr_watch"]["id"] == watch["id"]
        assert "PR octo/app#1 watching" in text
        w.record("1 task card and snapshot line", pr_watch=detail["pr_watch"],
                 snapshot=snap["pr_watches"], total=snap["pr_watches_total"],
                 status_line=[x for x in text.splitlines() if x[:3] == "PR "]
                 )  # fmt: skip

        # a task without a watch keeps its exact shape
        plain = w.api("POST", "/api/tasks", json={"title": "Plain", "repo": "app"})
        body = w.api("GET", f"/api/tasks/{plain.json()['id']}").json()
        assert "pr_watch" not in body
        write_world_artifact(w, ARTIFACT, "task_card_and_snapshot_line")
    finally:
        w.stop()


def test_start_draft_button(tmp_path, monkeypatch):
    """Task 9's "Start delivery" button, seeded: a draft delivery starts
    through the dashboard's own start path; a second tap, a started or an
    unknown task answers in words and writes nothing."""
    w = P2World(tmp_path, monkeypatch)
    w.start()
    try:
        created = w.api(
            "POST", "/api/tasks",
            json={"title": "Build the docs plan", "repo": "app", "mode": "deliver",
                  "start": False},
        )  # fmt: skip
        assert created.status_code == 201, created.text
        tid = created.json()["id"]
        assert w.api("GET", f"/api/tasks/{tid}").json()["delivery"]["status"] == "draft"
        data = actions.callback("start", tid)
        assert len(data.encode()) <= 64
        note = tap(w, data)
        w.settle()
        status = w.api("GET", f"/api/tasks/{tid}").json()["delivery"]["status"]
        assert status in ("active", "waiting_operator"), status
        before = marks(w)
        again = tap(w, data)
        unknown = tap(w, "pw:start:tsk_000000000000")
        assert marks(w) == before
        w.record("1 start a draft delivery", data=data, note=note, status=status,
                 again=again, unknown=unknown)  # fmt: skip
        write_world_artifact(w, ARTIFACT, "start_draft_button")
    finally:
        w.stop()


def test_delta_review_button(tmp_path, monkeypatch):
    """Task 8's "Start review" button on its real draft: `maybe_delta` makes
    the draft stack review and the kv (the draft's task id); the tap starts it
    through the stack-review start path. A second tap, a missing kv or an
    unknown watch writes nothing."""
    w = P2World(tmp_path, monkeypatch, pr_watch={"delta_enabled": True})
    w.start()
    try:
        # the stack review reads PRs 11-13 of the fake remote (M4b's world)
        StackRemote(w).build()
        w.set_gh(read_only=True)
        base, head = "a" * 40, "b" * 40
        patch = "@@ -1,0 +1,25 @@\n" + "".join(f"+line {i}\n" for i in range(25))
        w.pr_read(11, headRefOid=base)
        wid = w.watch_manual(11)
        other = w.watch_manual(2)
        w.poll()
        w.set_gh(compare={f"{base}...{head}": [
            {"sha": "1" * 40, "message": "more work", "parents": 1,
             "files": [{"path": "app.py", "patch": patch}]},
        ]})  # fmt: skip
        w.pr_read(11, headRefOid=head)
        w.advance(5)
        w.poll()
        w.advance(31)
        w.poll()
        task_id = w.call(w.core.get_kv, f"pr_watch.delta.draft.{wid}")
        assert task_id is not None
        (draft,) = sql(w, "SELECT id, draft_task_id FROM stack_reviews")
        assert draft["draft_task_id"] == task_id
        message = w.wait(
            lambda: next(
                (m for m in w.telegram.sent if m.get("buttons")
                 and "draft stack review" in m["text"]), None),
            "the delta notice",
        )  # fmt: skip
        shown = buttons(message)
        assert [label for label, _ in shown] == ["Start review"]
        data = shown[0][1]
        assert data == actions.callback("delta", wid) and len(data.encode()) <= 64
        # the stack read answers from the fake remote, not the watcher's row
        state = w.gh_state()
        state.pop("pr_reads")
        (w.gh_dir / "fake_state.json").write_text(json.dumps(state))
        note = tap(w, data)
        w.settle()
        (started,) = sql(w, "SELECT id, draft_task_id FROM stack_reviews")
        assert started["draft_task_id"] is None
        after = marks(w)
        again = tap(w, data)
        no_kv = tap(w, actions.callback("delta", other))
        unknown = tap(w, "pw:delta:pw_000000000000")
        assert marks(w) == after
        w.record("1 start the delta draft", buttons=shown, note=note,
                 draft_cleared=started["draft_task_id"] is None,
                 again=again, no_kv=no_kv, unknown=unknown)  # fmt: skip
        write_world_artifact(w, ARTIFACT, "delta_review_button")
    finally:
        w.stop()
