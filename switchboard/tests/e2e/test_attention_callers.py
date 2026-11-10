"""Pair Task 4: the other notify paths through the attention gate, and noise
fixes 7 to 11 (spec §6.4).

The real daemon (P2World: the M4R world plus the PR watcher's helpers, and
the orchestrator's ScriptedBrain where a scenario needs it; ImproveWorld for
the digest) with the Telegram fake. Fakes only at the agent runtimes, GitHub
and Telegram.

Ways it can fail, written down before the code:
1. (fix 8) the operator messages a manual run and the orchestrator is woken
   to retell the run's reply (an echo in Chat); or the skip is too wide and
   a turn nobody messaged no longer wakes it;
2. orchestrator text from a non-user wake reaches Telegram, or is lost from
   the web; a reply to the operator's own message stops reaching Telegram;
3. (fix 7) an escalated routine question still leads with "Routine
   question:" and the worker's raw text instead of the orchestrator's note,
   or loses the question and its buttons;
4. (fix 9) the first stall reaches Telegram (it is Unread: Core already
   restarted the run), or leaves no trace on the web; the second stall's
   question stops reaching Telegram;
5. (fix 11) the cache-TTL job sends "keep 5m" (a note with nothing to do), or
   stops sending the advice to change the TTL, or sends it as a plain
   `core.notice` rather than `advice.change`;
6. (fix 10) the digest counts every `new` finding again each week, sends a
   digest for zero, or says "0 minutes";
7. a finished manual turn shows nothing (no Unread dot), or the dot stays
   after the operator looked at the task;
8. "PR opened" is pushed while the operator has the task open (a taskless
   `core.notice` escapes the focus hold), or is lost when the focus ends;
9. a reply to the operator (`chat.reply`) stays an open interrupt forever.
"""

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import yaml

from switchboard import attention_store
from switchboard.config import HeartbeatSettings
from switchboard.core.heartbeat import Verdict
from switchboard.improve import proposals, store
from switchboard.jobs import cache_ttl_job
from switchboard.tools import cache_ttl
from tests.e2e.m4_harness import (
    SCRIPTED_RECOMMENDATION,  # orchestrator first
    SCRIPTED_WHY,  # orchestrator first
    Agents,
    asked,
    write_world_artifact,
)
from tests.e2e.p2_harness import P2World
from tests.e2e.p5a_harness import ImproveWorld
from tests.e2e.test_attention_telegram import close_stream, open_stream
from tests.telegram_fakes import CHAT

ARTIFACT = "attention_callers"
NOTE = "Core cannot run pnpm here; waive it or add it."
RAW = "vd_2883ac7f9002/p5: may I skip the pnpm check in sb/t_eb212d4d62bf?"


def world(tmp_path: Path, monkeypatch: Any, **kw: Any) -> P2World:
    w = P2World(tmp_path, monkeypatch, **kw)
    w.start()
    return w


def manual_run(w: P2World, title: str) -> tuple[str, str]:
    """A manual task started on the Claude fake: (task id, run id)."""
    r = w.api(
        "POST",
        "/api/tasks",
        json={"title": title, "repo": "app", "body": f"{title}.", "start": True},
    )
    assert r.status_code == 201, r.text
    tid = r.json()["id"]

    def running() -> str | None:
        runs = w.call(w.core.list_runs)
        live = [x for x in runs if x.task_id == tid and x.status == "running"]
        return live[0].id if live else None

    return tid, w.wait(running, f"the run of {title}")


def finish(w: P2World, run_id: str, summary: str = "done") -> None:
    w.call(w.manager.turn_finished, run_id, summary)
    w.settle()


def items(w: P2World, kind: str | None = None) -> list[dict]:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT task_id, event_kind, decision, message_id IS NOT NULL AS row,"
            " sent_at IS NOT NULL AS sent, closed_at IS NOT NULL AS closed"
            " FROM attention_items ORDER BY created_at, rowid"
        ).fetchall()
    )
    out = [dict(r) for r in rows]
    return [r for r in out if kind is None or r["event_kind"] == kind]


def texts(w: P2World) -> list[str]:
    w.call(w.app.state.telegram.flush)
    return [m["text"] for m in w.telegram.sent]


def task_row(w: P2World, tid: str) -> dict:
    rows = w.api("GET", "/api/task-list").json()["rows"]
    [row] = [r for r in rows if r["task"]["id"] == tid]
    return row


# --- 1. fix 8: no echo wake -------------------------------------------------------


def test_operator_message_to_a_run_wakes_no_echo(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    try:
        _, run = manual_run(w, "Echo task")
        finish(w, run)  # its first turn (the start) wakes the orchestrator
        w.wait(lambda: len(w.brain_prompts) == 1, "the start turn's wake")
        r = w.api("POST", f"/api/runs/{run}/send", json={"text": "ok whats next?"})
        assert r.status_code < 300, r.text
        finish(w, run, "next is the export")  # the operator's turn: no wake
        _, other = manual_run(w, "Other task")
        finish(w, other)  # positive control: a turn nobody messaged wakes
        w.wait(lambda: len(w.brain_prompts) == 2, "the other run's wake")
        w.settle()
        heads = [p.split("\n\nStatus snapshot:\n", 1)[0] for p in w.brain_prompts]
        assert len(heads) == 2, heads
        assert run in heads[0] and other in heads[1] and run not in heads[1]
        w.record(
            "operator turn: no wake; other turn: one",
            wakes=[h.splitlines()[0][:60] for h in heads],
        )
        write_world_artifact(w, ARTIFACT, "no echo")
    finally:
        w.stop()


# --- 2. relay: a non-user wake's text is web only -----------------------------------


def test_relay_from_a_non_user_wake_is_web_only(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    try:
        before = len(texts(w))
        relay = "The export run finished its turn and is idle."
        w.call(w.brain.call_in_wake, "run_idle", "reply_to_user", {"text": relay})
        assert texts(w)[before:] == []
        web = w.rows("SELECT text FROM messages WHERE direction = 'orch_to_user'")
        assert [m["text"] for m in web] == [relay]
        assert [(i["event_kind"], i["decision"]) for i in items(w)] == [
            ("chat.relay", "unread")
        ]
        # positive control: the reply to the operator's own message sends
        reply = "On it."
        w.call(w.brain.call_in_wake, "user_message", "reply_to_user", {"text": reply})
        assert texts(w)[before:] == [reply]
        w.record("relay web only, reply sent", telegram=texts(w)[before:],
                 items=items(w))  # fmt: skip
        write_world_artifact(w, ARTIFACT, "relay")
    finally:
        w.stop()


# --- 3. fix 7: the escalated routine question leads with the note ------------------


def test_escalated_routine_headline_is_the_note(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    try:
        w.brain_script["routine"] = {"pnpm": ("escalate", NOTE)}
        _, run = manual_run(w, "Lint task")
        before = len(texts(w))
        asked(w, run, "routine", {"question": RAW, "options": ["Waive", "Add"]})
        w.wait(lambda: len(texts(w)) > before, "the escalated question")
        [msg] = w.telegram.sent[before:]
        paras = msg["text"].split("\n\n")
        assert paras[0].startswith("❓")  # the role and the task, as every card
        # the headline: the orchestrator's plain note (orchestrator first, a
        # deliberate change: then its why and recommendation)
        assert paras[1] == "\n".join(
            [NOTE, f"Why it reached you: {SCRIPTED_WHY}",
             f"Recommended: {SCRIPTED_RECOMMENDATION}"]
        )  # fmt: skip
        assert "Routine" not in msg["text"]
        details = next(i for i, p in enumerate(paras) if p.startswith("Details: "))
        assert paras[details + 1] == f"Question: {RAW}"  # behind the link
        assert [b["text"] for row in msg["buttons"] for b in row] == ["Waive", "Add"]
        w.record("escalated", paragraphs=[p.splitlines()[0][:70] for p in paras])
        write_world_artifact(w, ARTIFACT, "routine")
    finally:
        w.stop()


# --- 4. fix 9: the first stall is Unread on the web ---------------------------------


def stall(w: P2World, run_id: str) -> None:
    verdict = Verdict(run_id, "silent", "no output for 21 min", {})  # type: ignore[arg-type]
    w.call(w.manager.stall_handler, verdict)
    w.settle()


def test_first_stall_is_web_only_second_interrupts(tmp_path, monkeypatch):
    assert HeartbeatSettings().notify_first_stall is False  # the new default
    w = P2World(tmp_path, monkeypatch, heartbeat={"notify_first_stall": True})
    w.start()
    try:
        tid, run = manual_run(w, "Stalling task")
        before = len(texts(w))
        stall(w, run)
        w.wait(lambda: w.stall_rows(), "the first stall")
        assert [t for t in texts(w)[before:] if "stalled" in t] == []
        notice = w.rows(
            "SELECT channel, text FROM messages WHERE text LIKE '⏸%'"
        )  # the notice is the web's
        assert [m["channel"] for m in notice] == ["web"]
        assert [(i["event_kind"], i["decision"]) for i in items(w, "stall.first")] == [
            ("stall.first", "unread")
        ]
        assert task_row(w, tid)["unread"] is True
        w.wait(lambda: w.call(w.core.get_run, run).status == "running", "the restart")
        # orchestrator first, a deliberate change: the second stall's question
        # goes to the orchestrator first; it escalates it to Telegram
        w.brain_script["routine"] = {
            "error_kind: stalled": ("escalate", "The task stalled twice.")
        }
        stall(w, run)  # positive control: the second stall asks, on Telegram
        w.wait(lambda: w.call(w.core.pending_question_for, run), "the question")
        stalled = w.wait(
            lambda: [t for t in texts(w)[before:] if "stalled" in t],
            "the second stall's question",
        )
        assert len(stalled) == 1 and w.telegram.sent[-1]["buttons"]
        assert [i["event_kind"] for i in items(w) if i["decision"] == "interrupt"] == [
            "stall.second"
        ]
        w.record(
            "first stall web only, second asks",
            notices=[m["channel"] for m in notice],
            telegram=[t.splitlines()[0] for t in texts(w)[before:]],
            items=items(w),
        )
        write_world_artifact(w, ARTIFACT, "stall")
    finally:
        w.stop()


# --- 5. fix 11: the cache-TTL note only on a change ----------------------------------


def run_cache_ttl(w: P2World, monkeypatch: Any, recommend: tuple[bool, str]) -> None:
    report = cache_ttl.TtlReport(
        calls=4, groups={cache_ttl.TOTAL: cache_ttl.GroupCost(calls=4)}
    )
    monkeypatch.setattr(cache_ttl, "analyze", lambda roots, now: report)
    monkeypatch.setattr(cache_ttl, "recommend", lambda r: recommend)
    job = w.app.state.jobs._jobs["cache_ttl"]
    w.call(job.run, w.core, w.clock())
    w.settle()


def test_cache_ttl_keep_sends_nothing_change_sends_one(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, orchestrator=False)
    try:
        before = len(texts(w))
        run_cache_ttl(w, monkeypatch, (False, "keep 5m: under the 5% saving"))
        assert texts(w)[before:] == [] and items(w) == []
        assert w.rows("SELECT id FROM messages WHERE text LIKE 'Prompt-cache%'") == []
        # positive control: advice to change is one note, as advice.change
        run_cache_ttl(w, monkeypatch, (True, "1h subagent TTL saves 9%: set it"))
        sent = texts(w)[before:]
        assert len(sent) == 1 and sent[0].startswith("Prompt-cache TTL check")
        assert [i["event_kind"] for i in items(w)] == [cache_ttl_job.EVENT]
        w.record("keep: nothing; change: one", telegram=[s.splitlines()[-1]
                 for s in sent], items=items(w))  # fmt: skip
        write_world_artifact(w, ARTIFACT, "cache ttl")
    finally:
        w.stop()


# --- 6. fix 10: the digest counts what is new since the last ---------------------


def seed_findings(w: ImproveWorld, n: int, prefix: str) -> None:
    def go() -> None:
        with w.core.tx():
            for i in range(n):
                store.upsert_finding_tx(
                    w.core.conn, source="miner", kind="idea",
                    fingerprint=f"{prefix}{i}", title=f"idea {i}", summary="s",
                    detail_md="d", evidence={}, est_usd_saved=0.5, now=w.clock(),
                )  # fmt: skip

    w.call(go)


def digest_texts(w: ImproveWorld) -> list[str]:
    rows = w.rows(
        "SELECT text FROM messages WHERE kind = 'notice' AND text LIKE 'This week:%'"
        " ORDER BY rowid"
    )
    return [r["text"] for r in rows]


def test_digest_counts_only_new_since_last(tmp_path, monkeypatch):
    w = ImproveWorld(tmp_path, monkeypatch)
    w.start()
    try:
        seed_findings(w, 9, "w1-")
        assert w.call(proposals.weekly_digest, w.core) is not None
        w.clock.advance(timedelta(days=7))
        assert w.call(proposals.weekly_digest, w.core) is None  # nothing new
        assert digest_texts(w) == [
            "This week: 9 new improvement ideas (est. $4.50 saved a week)."
            " Open Improve to choose."
        ]
        assert "0 minutes" not in digest_texts(w)[0]
        # positive control: two new ideas the next week are counted alone
        w.clock.advance(timedelta(days=7))
        seed_findings(w, 2, "w3-")
        assert w.call(proposals.weekly_digest, w.core) == (
            "This week: 2 new improvement ideas (est. $1.00 saved a week)."
            " Open Improve to choose."
        )
        kinds = w.rows("SELECT event_kind, decision FROM attention_items")
        assert [(k["event_kind"], k["decision"]) for k in kinds] == [
            ("improve.digest", "unread"),
            ("improve.digest", "unread"),
        ]
        assert not [m for m in w.telegram.sent if "This week" in m["text"]]
        w.record("digests", texts=digest_texts(w))
        write_world_artifact(w, ARTIFACT, "digest")
    finally:
        w.stop()


# --- 7. a finished manual turn is an Unread dot -------------------------------------


def test_manual_turn_finished_is_unread_until_acknowledged(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, orchestrator=False)
    try:
        tid, run = manual_run(w, "Turn task")
        assert task_row(w, tid)["unread"] is False  # the control
        finish(w, run)
        assert task_row(w, tid)["unread"] is True
        assert [(i["event_kind"], i["decision"]) for i in items(w)] == [
            ("run.turn_finished", "unread")
        ]
        assert w.api("POST", f"/api/tasks/{tid}/ack").status_code == 200
        assert task_row(w, tid)["unread"] is False
        # the next turn is news again
        r = w.api("POST", f"/api/runs/{run}/send", json={"text": "and the tests?"})
        assert r.status_code < 300, r.text
        w.clock.advance(timedelta(seconds=5))
        finish(w, run)
        assert task_row(w, tid)["unread"] is True
        assert texts(w) == []  # never a push
        w.record("dot, cleared, dot again", items=items(w))
        write_world_artifact(w, ARTIFACT, "turn finished")
    finally:
        w.stop()


# --- 8. "PR opened" is the task's, held while the task is open ---------------------


def test_pr_opened_for_an_open_task_is_held(tmp_path, monkeypatch):
    """031 Task 14: a composed task's finish(pr) (a delivery's publish
    before): its "PR ready for review" interrupt."""
    w = world(tmp_path, monkeypatch, orchestrator=False)
    try:
        tid = w.composed("Queue answers 409")
        _, body = open_stream(w, tid)  # the operator has the task open
        before = len(texts(w))
        w.finish_pr(tid)
        assert [t for t in texts(w)[before:] if "PR" in t] == []  # held
        [ready] = items(w, "pr.ready")
        assert ready["task_id"] == tid and ready["row"] and not ready["sent"]
        close_stream(w, body)  # the operator left: it is sent, once
        w.settle()
        opened = w.wait(
            lambda: [t for t in texts(w)[before:] if "PR" in t], "the PR notice"
        )
        assert len(opened) == 1
        w.tick(minutes=1)
        assert len([t for t in texts(w)[before:] if "PR" in t]) == 1
        w.record("held then sent once", telegram=[t.splitlines()[0] for t in opened],
                 items=items(w, "pr.ready"))  # fmt: skip
        write_world_artifact(w, ARTIFACT, "pr opened")
    finally:
        w.stop()


# --- 9. a reply to the operator closes when sent ----------------------------------


def test_chat_reply_closes_when_sent(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, orchestrator=False)
    try:
        w.telegram.updates.append(
            [
                {
                    "update_id": 9001,
                    "message": {
                        "message_id": 701,
                        "chat": {"id": CHAT, "type": "private"},
                        "from": {"id": CHAT},
                        "text": "/status",
                    },
                }
            ]
        )
        w.wait(lambda: texts(w), "the status reply")
        replies = items(w, "chat.reply")
        assert replies and all(r["sent"] and r["closed"] for r in replies), replies
        assert w.call(attention_store.open_interrupts, w.core) == []
        w.record("reply sent and closed", items=replies)
        write_world_artifact(w, ARTIFACT, "chat reply")
    finally:
        w.stop()


def test_artifact_is_json():
    """The committed artifact parses (a hand edit that breaks it fails here)."""
    path = Path(__file__).parent / "artifacts" / f"{ARTIFACT}.e2e.json"
    assert json.loads(path.read_text())["worlds"]


# --- 10. stored items close: answered, cancelled, merged -------------------------
# Ways it can fail (controller, from Task 16's review): an answered or
# cancelled question leaves its interrupt row open; a merged PR leaves its
# task's rows open; closing the rows swallows the merged notice that is
# still held for Telegram (`_wanted` drops a closed, unreplaced item), or
# sends it twice.


def open_rows(w: P2World, tid: str) -> list[str]:
    rows = w.rows(
        "SELECT event_kind FROM attention_items WHERE task_id = ?"
        " AND closed_at IS NULL ORDER BY created_at, rowid",
        tid,
    )
    return [r["event_kind"] for r in rows]


def test_answer_and_cancel_close_their_rows(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, orchestrator=False)
    try:
        tid, run = manual_run(w, "Asking task")
        q = "Ship it?"
        body = {"questions": [{"question": q, "options": [{"label": "yes"},
                {"label": "no"}], "multiSelect": False}]}  # fmt: skip
        w.call(lambda: w.fake("claude").ask(run, "decision", body))
        qid = w.wait(
            lambda: (x := w.call(w.core.pending_question_for, run)) and x.id,
            "the question",
        )
        assert open_rows(w, tid) == ["decision.asked"]  # the control
        r = w.api(
            "POST",
            f"/api/questions/{qid}/answer",
            json={"answer": {"answers": {q: "yes"}}},
        )
        assert r.status_code == 200, r.text
        assert open_rows(w, tid) == []  # answering closes its row
        w.record("answered", open=open_rows(w, tid))
        # a finished turn is a dot; cancelling the task closes it too
        finish(w, run)
        assert open_rows(w, tid) == ["run.turn_finished"]
        r = w.api("POST", f"/api/tasks/{tid}/close", json={"status": "cancelled"})
        assert r.status_code < 300, r.text
        w.settle()
        assert open_rows(w, tid) == []
        assert task_row(w, tid)["unread"] is False
        w.record("cancelled", open=open_rows(w, tid))
        write_world_artifact(w, ARTIFACT, "answer and cancel")
    finally:
        w.stop()


# 075 Task 1: a merged PR is news, not a call to act. Ways it can fail: the
# merge still reaches the phone (held, then sent when the operator leaves);
# the news is lost from the app (no Feed line, no dot); it never closes.
def test_merge_closes_the_tasks_rows_and_leaves_the_news_unread(tmp_path, monkeypatch):
    from tests.e2e.p2_harness import deliver_original  # 031 Task 14

    w = world(tmp_path, monkeypatch, orchestrator=False)
    try:
        a = Agents(w)
        f = deliver_original(w, a)
        tid = f["task"]
        w.pr_read(1, headRefOid=f["head"], headRefName=f["branch"])
        w.poll()
        _, body = open_stream(w, tid)  # the operator has the task open
        before = len(texts(w))
        w.pr_read(1, state="MERGED", mergedAt="2026-10-05T10:00:00Z")
        w.advance(5)
        w.poll()
        w.settle()
        assert open_rows(w, tid) == ["pr.merged"]  # only the news, unread
        close_stream(w, body)
        w.settle()
        w.tick(minutes=1)
        assert [t for t in texts(w)[before:] if "merged" in t] == []  # never pushed
        assert task_row(w, tid)["unread"] is True
        feed = w.api("GET", "/api/feed?limit=100").json()
        [thread] = [t for t in feed["pinned"] + feed["threads"] if t["task_id"] == tid]
        assert "pr_merged" in [e["kind"] for e in thread["entries"]]
        assert w.api("POST", f"/api/tasks/{tid}/ack").status_code == 200
        assert open_rows(w, tid) == []  # seen, then closed
        w.record("merged: rows closed, the news unread, never sent",
                 telegram=[t.splitlines()[0] for t in texts(w)[before:]],
                 open=open_rows(w, tid))  # fmt: skip
        write_world_artifact(w, ARTIFACT, "merge closes")
    finally:
        w.stop()


# end 075 Task 1


# --- 11. fix round 1: a done delivery's PR items; a daemon with no Telegram ------
# Ways it can fail: "PR opened" (or a watch that needs the operator) closes as
# soon as it is sent because a delivery is `done` once its PR is open, though
# the PR still needs the operator; on a daemon with no Telegram a final notice
# (a web row, never sent) is kept open forever by the "until sent" rule.


class NoTelegramWorld(P2World):
    """The P2 world with no Telegram channel (no chat id: web rows only)."""

    def __init__(self, tmp_path: Path, monkeypatch: Any, **kw: Any) -> None:
        super().__init__(tmp_path, monkeypatch, **kw)
        path = self.cfg / "switchboard.yaml"
        data = yaml.safe_load(path.read_text())
        data.pop("telegram_chat_id", None)
        path.write_text(yaml.safe_dump(data))


def merge_pr(w: P2World, f: dict) -> None:
    w.pr_read(1, state="MERGED", mergedAt="2026-10-05T10:00:00Z")
    w.advance(5)
    w.poll()
    w.settle()


def test_pr_ready_of_a_done_delivery_stays_open_until_the_merge(tmp_path, monkeypatch):
    from tests.e2e.p2_harness import deliver_original  # 031 Task 14

    w = world(tmp_path, monkeypatch, orchestrator=False)
    try:
        f = deliver_original(w, Agents(w))
        tid = f["task"]
        w.pr_read(1, headRefOid=f["head"], headRefName=f["branch"])
        w.poll()
        # 031 Task 14: a composed task's finish notice (was "PR opened")
        assert [t for t in texts(w) if t.startswith("PR ready for review")]
        assert task_row(w, tid)["task"]["status"] == "done"
        assert open_rows(w, tid) == ["pr.ready"]  # sent, still open
        merge_pr(w, f)
        # 075 Task 1: the merge is unread news (never pushed); pr.ready closes
        assert [t for t in texts(w) if "merged" in t] == []
        assert open_rows(w, tid) == ["pr.merged"]  # the PR ended: pr.ready closed
        w.record("pr.ready open until the merge", open=open_rows(w, tid))
        write_world_artifact(w, ARTIFACT, "pr ready until merge")
    finally:
        w.stop()


def test_without_telegram_a_merge_closes_the_tasks_rows(tmp_path, monkeypatch):
    from tests.e2e.p2_harness import deliver_original  # 031 Task 14

    w = NoTelegramWorld(tmp_path, monkeypatch, orchestrator=False)
    w.start()
    try:
        assert w.app.state.telegram is None
        f = deliver_original(w, Agents(w))
        tid = f["task"]
        w.pr_read(1, headRefOid=f["head"], headRefName=f["branch"])
        w.poll()
        merge_pr(w, f)
        merged = w.rows(
            "SELECT channel FROM messages WHERE text LIKE '%merged%'"
            " AND direction = 'core_to_user'"
        )
        assert [m["channel"] for m in merged] == ["web"]  # the control
        assert open_rows(w, tid) == ["pr.merged"]  # 075 Task 1: the news, unread
        w.record("no telegram: closed", open=open_rows(w, tid), notices=merged)
        write_world_artifact(w, ARTIFACT, "no telegram merge")
    finally:
        w.stop()
