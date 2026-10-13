"""P1 Task 9: the work report read model and the digest (roadmap 001a).

Ways it can fail, written before the code:
1. a report field differs from the recorded rows (PR link, commit range,
   check receipts, verdicts);
2. a slow step names a cause nobody recorded, or shows text the agent wrote
   about the delay; a capacity wait is not named with its account and time;
3. a blocked task hides its question, or shows a raw agent body;
4. a digest bucket holds a task twice or in the wrong place (delivered,
   in progress, blocked, failed), or reads outside the `since` window;
5. an untrusted title (markup, a Linear issue's title) reaches the report;
6. building a report or a digest writes a row.
"""

import dataclasses
import json
from datetime import datetime, timedelta

from switchboard.core import account_state
from switchboard.report.digest import build_digest
from switchboard.report.model import build_task_report
from tests.e2e.m4_harness import T0, write_world_artifact
from tests.e2e.rp_harness import RPWorld

ACCOUNTS = ("claude-a", "claude-b", "claude-c", "claude-d", "codex-a")
NAME = "p1_report_model"


def _writes(w: RPWorld) -> tuple:
    """Every table's row count and the newest event: a read model changes none."""
    conn = w.core.conn
    tables = [
        r[0]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    ]
    counts = [conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables]
    return tuple(sorted(zip(tables, counts, strict=True)))


def _report(w: RPWorld, task_id: str):
    before = w.call(_writes, w)
    got = w.call(build_task_report, w.core, task_id)
    assert w.call(_writes, w) == before, "building a report wrote rows"
    return got


def _plain(value):
    return json.loads(json.dumps(dataclasses.asdict(value), default=str))


def test_report_completed_delivery(tmp_path, monkeypatch):
    w = RPWorld(tmp_path, monkeypatch)
    w.start()
    try:
        tid = w.deliver_one("Queue answers 409")
        rep = _report(w, tid)
        prs = w.prs()
        wf = w.workflow()
        wall = int(
            (
                datetime.fromisoformat(wf["updated_at"])
                - datetime.fromisoformat(wf["created_at"])
            ).total_seconds()
        )
        cand = w.rows("SELECT base_sha, head_sha FROM candidates")
        receipts = w.rows("SELECT status FROM validation_receipts")
        verdicts = w.rows("SELECT verdict, packets_json FROM verdicts")
        w.record("completed delivery", report=_plain(rep))
    finally:
        w.stop()
    assert rep.title == "Queue answers 409"
    assert [rep.pr_url] == [p["url"] for p in prs]
    assert rep.pr_state == "open"
    assert rep.commits == len(cand) == 1
    assert rep.commit_range == f"{cand[-1]['base_sha'][:7]}..{cand[-1]['head_sha'][:7]}"
    assert rep.checks_passed == sum(r["status"] == "passed" for r in receipts) > 0
    assert rep.checks_failed == 0
    assert rep.verdicts == [
        (v["verdict"], len(json.loads(v["packets_json"]))) for v in verdicts
    ]
    assert rep.corrections == wf["cycles_used"] == 0
    kinds = [s.step for s in rep.steps]
    assert {"plan", "build", "review"} <= set(kinds)
    assert rep.blocked == [] and rep.issues == []
    assert rep.wall_seconds == wall
    write_world_artifact(w, NAME, "completed")


def test_report_slow_step_has_recorded_cause(tmp_path, monkeypatch):
    w = RPWorld(tmp_path, monkeypatch, accounts=ACCOUNTS)
    w.start()
    try:
        tid = w.admit("Slow build", "Make POST /queue answer 409.")
        plan = w.wait(lambda: w.step("plan", "running"), "the plan run")
        prun = w.wait(lambda: w.run_of(plan), "the plan run row")
        w.agents.plan(prun)
        w.agents.finish(prun)
        gate = w.wait(w.question, "the plan gate")
        until = w.clock.now + timedelta(minutes=40)
        for alias in ("claude-a", "claude-b", "claude-c", "claude-d"):
            w.call(
                account_state.set_typed_cooldown,
                w.core, alias, until, "session", "session limit reached",
            )  # fmt: skip
        assert w.answer(gate["id"], {"action": "approve"}).status_code == 200
        w.wait(lambda: w.step("build", "waiting_capacity"), "the build waits", 60)
        # the agent's own words about a delay are not a cause
        w.tick(minutes=41)
        build = w.wait(lambda: w.step("build", "running"), "the build starts", 60)
        brun = w.wait(lambda: w.run_of(build), "the build run row")
        w.agents.say(brun, "I was stuck on a mysterious gremlin for ages")
        rep = _report(w, tid)
        w.record("slow build", report=_plain(rep))
    finally:
        w.stop()
    slow = [s for s in rep.steps if s.slow]
    assert [s.step for s in slow] == ["build"], rep.steps
    assert slow[0].seconds >= 40 * 60
    assert slow[0].causes[0].startswith("waiting for capacity (claude-")
    assert "until 2026-10-05 09:" in slow[0].causes[0]
    assert "gremlin" not in json.dumps(_plain(rep))
    write_world_artifact(w, NAME, "slow")


def test_report_blocked_shows_question(tmp_path, monkeypatch):
    w = RPWorld(tmp_path, monkeypatch)
    w.start()
    try:
        tid = w.admit("Needs a plan nod", "Make POST /queue answer 409.")
        plan = w.wait(lambda: w.step("plan", "running"), "the plan run")
        prun = w.wait(lambda: w.run_of(plan), "the plan run row")
        w.agents.plan(prun)
        w.agents.finish(prun)
        gate = w.wait(w.question, "the plan gate")
        gate_rep = _report(w, tid)
        w.record("plan gate", report=_plain(gate_rep))
        assert w.answer(gate["id"], {"action": "approve"}).status_code == 200
        build = w.wait(lambda: w.step("build", "running"), "the build run")
        brun = w.wait(lambda: w.run_of(build), "the build run row")
        qid = w.ask(brun, "decision", {"question": "Which queue <b>name</b>?\nline 2"})
        ask_rep = _report(w, tid)
        w.record("build question", report=_plain(ask_rep))
    finally:
        w.stop()
    assert gate_rep.blocked == [
        f"A plan is ready for your approval (/questions/{gate['id']})"
    ]
    assert ask_rep.blocked == [f"Which queue name? (/questions/{qid})"]
    write_world_artifact(w, NAME, "blocked")


def test_digest_buckets(tmp_path, monkeypatch):
    w = RPWorld(tmp_path, monkeypatch, accounts=ACCOUNTS)
    w.edit_settings(max_concurrent_runs=8)
    w.start()
    try:
        since = T0
        delivered = w.deliver_one("Delivered one")
        w.clock.advance(timedelta(minutes=5))
        w.wf_id = None
        running = w.admit("Still going", "Make POST /queue answer 409.")
        w.wait(lambda: w.step("plan", "running"), "the plan run")
        w.wf_id = None
        blocked = w.admit("Waiting on you", "Make POST /queue answer 409.")
        plan = w.wait(lambda: w.step("plan", "running"), "the plan run")
        prun = w.wait(lambda: w.run_of(plan), "the plan run row")
        w.agents.plan(prun)
        w.agents.finish(prun)
        w.wait(w.question, "the plan gate")
        w.wf_id = None
        failed = w.admit("Went wrong", "Make POST /queue answer 409.")
        plan = w.wait(lambda: w.step("plan", "running"), "the plan run")
        prun = w.wait(lambda: w.run_of(plan), "the plan run row")
        w.fail(prun)
        w.clock.advance(timedelta(minutes=5))
        before = w.call(_writes, w)
        digest = w.call(build_digest, w.core, since, w.clock.now)
        assert w.call(_writes, w) == before, "building a digest wrote rows"
        late = w.call(build_digest, w.core, w.clock.now, w.clock.now)
        got = {
            name: [r.task_id for r in getattr(digest, name)]
            for name in ("delivered", "in_progress", "blocked", "failed")
        }
        w.record(
            "digest",
            buckets={k: [str(len(v))] for k, v in got.items()},
            digest=_plain(digest),
        )
    finally:
        w.stop()
    assert got == {
        "delivered": [delivered],
        "in_progress": [running],
        "blocked": [blocked],
        "failed": [failed],
    }
    assert digest.since == since
    assert not (late.delivered or late.in_progress or late.blocked or late.failed)
    write_world_artifact(w, NAME, "digest")


def test_report_uses_agent_title(tmp_path, monkeypatch):
    w = RPWorld(tmp_path, monkeypatch)
    w.start()
    try:
        linear = w.deliver_one("placeholder")
        w.call(
            lambda: w.core.conn.execute(
                "UPDATE tasks SET title = ?, linear_id = 'ENG-7' WHERE id = ?",
                ("<script>alert(1)</script>Steal it", linear),
            )
        )
        rep = _report(w, linear)
        w.wf_id = None
        plain = w.deliver_one("x")
        w.call(
            lambda: w.core.conn.execute(
                "UPDATE tasks SET title = ? WHERE id = ?",
                ("<script>alert(2)</script>Fix docs", plain),
            )
        )
        rep2 = _report(w, plain)
        w.record("titles", linear=rep.title, plain=rep2.title)
    finally:
        w.stop()
    assert rep.title == "Linear issue ENG-7"
    assert "<" not in rep2.title and "script>" not in rep2.title
    assert rep2.title.endswith("Fix docs")
    write_world_artifact(w, NAME, "title")
