"""Pair Task 3: every Telegram send passes the attention gate (spec §6.3).

The real daemon (P2World: the M4R world plus the PR watcher's helpers) with
the Telegram fake. Manual tasks run on the Claude fake and ask decision
questions through the real RunManager listener path; the dashboard's focus
is a real event stream (`EventStreams.stream`, the generator the HTTP route
serves) plus `POST /api/focus`.

Ways it can fail, written down before the code:
1. a second interrupt for a task inside 30 s of the last push is sent at
   once (two messages), or held forever, or the burst ends a second early
   or late;
2. a held burst is released as several messages, or with an older card's
   buttons, or with the text of a question answered meanwhile;
3. an interrupt for a task the dashboard has open is sent (Review Focus 1),
   or held and then dropped when the stream closes or the focus moves;
4. a restart replays what was already sent, sends restored (seeded) state,
   loses an interrupt that was held when the daemon stopped, or sends it on
   every restart;
5. the merged PR notice reaches the phone at all (075 Task 1: it is unread
   news on the web; it was a silent push);
6. Unread (a PR's checks, waiting for capacity, orchestrator relay text) or
   Drop (a closed task's notice) still reaches Telegram, or is not kept for
   the web either.
"""

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

from switchboard import attention_store
from switchboard.attention import Event
from tests.e2e.m4_harness import first_line_and_urls, write_world_artifact
from tests.e2e.p2_harness import P2World

ARTIFACT = "attention_telegram"


class AttentionWorld(P2World):
    attention_burst_seconds = 30  # the real window (off in other worlds)


def world(tmp_path: Path, monkeypatch: Any) -> P2World:
    w = AttentionWorld(tmp_path, monkeypatch, orchestrator=False)
    w.start()
    return w


def manual_task(w: P2World, title: str) -> tuple[str, str]:
    """A manual task started on the Claude fake: (task id, run id)."""
    r = w.api(
        "POST",
        "/api/tasks",
        json={"title": title, "repo": "app", "body": f"{title}.", "start": True},
    )
    assert r.status_code == 201, r.text
    task_id = r.json()["id"]

    def running() -> str | None:
        runs = w.call(w.core.list_runs)
        live = [x for x in runs if x.task_id == task_id and x.status == "running"]
        return live[0].id if live else None

    return task_id, w.wait(running, f"the run of {title}")


def ask(w: P2World, run_id: str, question: str) -> str:
    """The agent asks a decision question; its id once it is pending."""
    body = {
        "questions": [
            {
                "question": question,
                "options": [{"label": "yes"}, {"label": "no"}],
                "multiSelect": False,
            }
        ]
    }
    w.call(lambda: w.fake("claude").ask(run_id, "decision", body))

    def pending() -> str | None:
        q = w.call(w.core.pending_question_for, run_id)
        return q.id if q is not None else None

    return w.wait(pending, f"question {question!r}")


def answer(w: P2World, qid: str, question: str) -> None:
    r = w.api(
        "POST",
        f"/api/questions/{qid}/answer",
        json={"answer": {"answers": {question: "yes"}}},
    )
    assert r.status_code == 200, r.text


def pump(w: P2World) -> list[dict]:
    """Send whatever the channel has queued now; every message so far."""
    w.call(w.app.state.telegram.flush)
    return w.telegram.sent


def shown(w: P2World, start: int = 0) -> list[list[str]]:
    return [first_line_and_urls(m["text"], m.get("buttons")) for m in pump(w)[start:]]


def open_stream(w: P2World, focus: str | None) -> tuple[str, Any]:
    """A dashboard stream (the generator `/api/events/stream` serves) up to
    its `hello`, then its focus through `POST /api/focus`."""
    body = w.app.state.streams.stream(None)

    async def hello() -> str:
        for _ in range(2):  # `retry`, then `hello`
            frame = await anext(body)
            if frame.startswith("event: hello\n"):
                return frame
        raise AssertionError("the stream sent no hello frame")

    frame = w.call(hello)
    sid = json.loads(frame.split("data: ", 1)[1])["stream_id"]
    r = w.api("POST", "/api/focus", json={"stream_id": sid, "task_id": focus})
    assert r.status_code == 204, r.text
    return sid, body


def close_stream(w: P2World, body: Any) -> None:
    """The browser went away: the generator is closed, as the response does."""
    w.call(body.aclose)


def items(w: P2World) -> list[dict]:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT task_id, event_kind, decision, silent, seeded,"
            " sent_at IS NOT NULL AS sent, closed_at IS NOT NULL AS closed"
            " FROM attention_items ORDER BY created_at, rowid"
        ).fetchall()
    )
    return [dict(r) for r in rows]


# --- 1. the burst -------------------------------------------------------------


def test_burst_merges_within_30s(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    try:
        task, run = manual_task(w, "Burst task")
        q1 = ask(w, run, "First?")
        assert len(shown(w)) == 1  # the first interrupt pushes now
        answer(w, q1, "First?")
        w.clock.advance(timedelta(seconds=10))
        q2 = ask(w, run, "Second?")
        assert len(shown(w)) == 1  # inside the burst: held

        # a Core interrupt for the same task 5 s later joins the burst
        w.clock.advance(timedelta(seconds=5))

        def plan_note() -> None:
            tg = w.app.state.telegram
            item = attention_store.gate(
                w.core,
                Event("advice.change", f"advice:{task}", task, w.core.clock()),
            )
            tg.post("Advice changed for this task.", item=item)

        w.call(plan_note)
        assert len(shown(w)) == 1
        w.tick(seconds=14)  # 29 s after the first push
        assert len(shown(w)) == 1
        w.tick(seconds=1)  # 30 s: one merged message
        sent = pump(w)
        assert len(sent) == 2
        merged = sent[-1]
        assert merged["text"].count("\n\n") >= 1
        assert "Second?" in merged["text"]
        assert merged["text"].endswith("Advice changed for this task.")
        assert merged["buttons"] is None  # the newest's (the note has none)
        w.record(
            "burst",
            telegram=shown(w),
            merged_last_line=merged["text"].splitlines()[-1],
            merged_buttons=merged["buttons"],
            items=items(w),
        )

        # an answered question leaves a later burst
        w.clock.advance(timedelta(seconds=5))
        answer(w, q2, "Second?")
        q3 = ask(w, run, "Third?")
        assert len(shown(w)) == 2
        answer(w, q3, "Third?")
        w.tick(seconds=30)
        assert len(shown(w)) == 2  # its only text was answered: nothing sent
        w.record("answered_while_held", telegram=shown(w), items=items(w))
        write_world_artifact(w, ARTIFACT, "burst")
    finally:
        w.stop()


# --- 2. focus (Review Focus 1) --------------------------------------------------


def test_focus_holds_then_pushes_when_the_stream_closes(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    try:
        task, run = manual_task(w, "Focused task")
        sid, body = open_stream(w, focus=task)
        q1 = ask(w, run, "While you look?")
        assert shown(w) == []  # the operator has the task open: held
        w.tick(seconds=30)
        assert shown(w) == []  # still open: the burst timer does not release it
        close_stream(w, body)
        w.settle()
        assert len(shown(w)) == 1  # they left without acting: sent once
        assert "While you look?" in pump(w)[0]["text"]
        w.record("stream_closed", telegram=shown(w), items=items(w))

        # the focus moves to another task: the held one is sent
        answer(w, q1, "While you look?")
        other, _ = manual_task(w, "Other task")
        sid, body = open_stream(w, focus=task)
        w.clock.advance(timedelta(seconds=40))
        ask(w, run, "Again?")
        assert len(shown(w)) == 1
        r = w.api("POST", "/api/focus", json={"stream_id": sid, "task_id": other})
        assert r.status_code == 204
        assert len(shown(w)) == 2
        # an unknown stream cannot hold anything
        r = w.api("POST", "/api/focus", json={"stream_id": "nope", "task_id": task})
        assert r.status_code == 404
        close_stream(w, body)
        w.record("focus_moved", telegram=shown(w), items=items(w))
        write_world_artifact(w, ARTIFACT, "focus")
    finally:
        w.stop()


# --- 3. restart (R8) -------------------------------------------------------------


def test_restart_sends_no_seeded_and_resends_unsent_once(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    try:
        task, run = manual_task(w, "Restart task")
        q1 = ask(w, run, "Before the restart?")
        assert len(shown(w)) == 1
        # restored state: a pending question no gate ever saw (written
        # without the listener, as a pre-gate database has them)
        _, run2 = manual_task(w, "Restored task")
        w.call(
            w.core.raise_question,
            run2,
            "decision",
            {"questions": [{"question": "Restored?", "options": [{"label": "a"}],
                            "multiSelect": False}]},
        )  # fmt: skip
        w.restart()
        assert len(shown(w)) == 1  # nothing replayed, the restored one seeded
        w.record("first_restart", telegram=shown(w), items=items(w))

        # an interrupt held when the daemon stops is sent once after it
        answer(w, q1, "Before the restart?")
        open_stream(w, focus=task)
        run_now = w.call(w.core.list_runs)
        live = [x.id for x in run_now if x.task_id == task and x.status == "running"]
        assert live, "the run resumed"
        ask(w, live[0], "Held at the stop?")
        # a second interrupt for the task replaces the held question's item
        # (closed, replaced_by) while both are held
        w.clock.advance(timedelta(seconds=5))

        def advice() -> None:
            core = w.core
            with core.tx():
                mid = core._record_message_tx(
                    "core_to_user", "telegram", "Advice changed for this task."
                )
                item = attention_store.record_tx(
                    core,
                    Event("advice.change", f"advice:{task}", task, core.clock()),
                    message_id=mid,
                )
            w.app.state.telegram.post(
                "Advice changed for this task.", item=item, message_id=mid
            )

        w.call(advice)
        assert len(shown(w)) == 1
        w.clock.advance(timedelta(seconds=40))  # past the first push's burst
        w.restart()  # with the stream still open
        w.tick(seconds=30)  # the second one waits out the first one's burst
        texts = [m["text"] for m in pump(w)[1:]]
        assert len(texts) == 2, texts
        assert sum("Held at the stop?" in t for t in texts) == 1
        assert sum("Advice changed for this task." in t for t in texts) == 1
        w.restart()
        w.tick(seconds=30)
        assert len(pump(w)) == 3  # each once
        w.record("held_then_restarts", telegram=shown(w), items=items(w))
        write_world_artifact(w, ARTIFACT, "restart")
    finally:
        w.stop()


# --- 4. the merged PR ----------------------------------------------------------


def test_merged_notice_stays_off_the_phone(tmp_path, monkeypatch):
    # 075 Task 1: a merged PR is unread news on the web (was a silent push)
    w = world(tmp_path, monkeypatch)
    try:
        watch = w.watch_manual(7)
        before = len(pump(w))
        w.pr_read(7, state="MERGED", mergedAt="2026-10-05T09:00:00Z")
        w.poll()
        w.tick(minutes=1)
        sent = pump(w)[before:]
        assert [m for m in sent if "merged" in m["text"]] == []
        [merged] = [i for i in items(w) if i["event_kind"] == "pr.merged"]
        assert merged["decision"] == "unread" and not merged["sent"]
        w.record("merged", watch=watch, telegram=shown(w), items=items(w))
        write_world_artifact(w, ARTIFACT, "merged")
    finally:
        w.stop()


# --- 5. Unread and Drop ----------------------------------------------------------


def test_drop_and_unread_never_reach_telegram(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    try:
        # Unread: a PR's checks passing on a watched PR
        w.watch_manual(8)
        check = {"name": "unit", "bucket": "pass", "workflow": "ci"}
        w.pr_read(8, checks={"required": [check], "all": [check]})
        w.poll()
        # Drop: a cancelled task's PR passing its checks
        task = w.call(lambda: w.core.create_task("Closed task", "app").id)
        w.call(
            lambda: w.core.conn.execute(
                "UPDATE tasks SET status = 'cancelled' WHERE id = ?", (task,)
            )
        )
        watch, _ = w.call(
            lambda: w.core.start_watch(
                slug="octo/app", number=9,
                url="https://github.com/octo/app/pull/9", task_id=task,
                origin="manual", settings=w.config.settings.pr_watch,
            )
        )  # fmt: skip
        w.pr_read(9)
        w.poll()  # the baseline
        w.advance(5)
        w.pr_read(9, checks={"required": [check], "all": [check]})
        w.poll()
        # Unread: the orchestrator's text outside a reply to the operator
        w.call(w.app.state.send_to_user, "A relay the phone does not need.")
        assert shown(w) == []
        decisions = sorted({(i["event_kind"], i["decision"]) for i in items(w)})
        assert ("prwatch.update", "unread") in decisions
        assert ("prwatch.update", "drop") in decisions
        assert ("chat.relay", "unread") in decisions
        # each is still kept for the web
        texts = w.call(
            lambda: [
                r["text"]
                for r in w.core.conn.execute(
                    "SELECT text FROM messages WHERE direction != 'user_to_orch'"
                    " ORDER BY rowid"
                )
            ]
        )
        assert any("Checks passed on PR #8" in t for t in texts)
        assert any("Checks passed on PR #9" in t for t in texts)
        assert "A relay the phone does not need." in texts
        # a Core notice (account health) still pushes
        w.call(w.app.state.send_notice, "Account claude-a needs a login.")
        assert [s[0] for s in shown(w)] == ["Account claude-a needs a login."]
        w.record("quiet", telegram=shown(w), decisions=decisions, watch=watch.id)
        write_world_artifact(w, ARTIFACT, "quiet")
    finally:
        w.stop()
