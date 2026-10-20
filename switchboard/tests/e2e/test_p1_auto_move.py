"""P1 Task 6 (roadmap 007b): auto-move on a usage limit, and the "provider
out" notice.

Ways it can fail, written before the code:
1. the run that hit a limit still asks "retry on another account" (or stops,
   or resumes on the limited account) though another account is free, or the
   move leaves no `run.auto_moved` event with the accounts and the reason;
2. a review run is moved onto its task's builder account (independence), or
   moves at all when the only other account built the task: it must ask the
   old question and leave the run where it is;
3. `auto_move_on_limit: false` still moves, or the question loses its
   `retry_other_account` action;
4. a Core-made move is stored as an operator answer: no question row is
   written for it, so no reader of `answered_by` can count it as the
   operator's;
5. the "provider out" notice is sent more than once per episode (once per
   tick, once per task), names a task by anything but its `agent_title`, has
   no resume time, or is not sent again after an account frees and the
   runtime is exhausted again; `capacity.out.<runtime>` is not set while out
   or not cleared when an account can start work again.
"""

import json
from datetime import timedelta

from switchboard.core import account_state
from tests.e2e.m4_harness import QUEUE_FILES, write_world_artifact
from tests.e2e.m4r_harness import M4RWorld

ARTIFACT = "p1_auto_move"
LIMIT = "You've hit your usage limit."
H = timedelta(hours=1)


def _out_notices(w: M4RWorld) -> list[str]:
    """The provider-out notices, oldest first. Since Pair Task 3 waiting for
    capacity is Unread: a row on the web with its own attention item, never
    a Telegram message."""
    rows = w.rows(
        "SELECT m.text FROM attention_items a JOIN messages m ON m.id = a.message_id"
        " WHERE a.event_kind = 'capacity.waiting' AND a.decision = 'unread'"
        " ORDER BY a.rowid"
    )
    return [r["text"] for r in rows]


def _start(w: M4RWorld, title: str) -> dict:
    r = w.api(
        "POST", "/api/tasks", json={"title": title, "repo": "app", "start": True}
    )
    assert r.status_code == 201, r.text
    tid = r.json()["id"]
    run = w.wait(
        lambda: (got := w.api("GET", f"/api/tasks/{tid}").json()["runs"]) and got[0],
        "the manual run",
    )
    return {"task": tid, "run": run}


SESSION = "11111111-2222-4333-8444-555555555555"


def _real_session(w: M4RWorld, run: dict) -> None:
    """The run has a Claude session with a transcript on its account, as a
    real one does mid-build (so the move copies it)."""
    config_dir = next(
        a.config_dir for a in w.config.accounts if a.alias == run["account"]
    )
    project = config_dir / "projects" / "-wt-app"
    project.mkdir(parents=True, exist_ok=True)
    (project / f"{SESSION}.jsonl").write_text('{"type":"user","message":"hi"}\n')
    w.call(w.manager.session_started, run["id"], SESSION)


def _run(w: M4RWorld, run_id: str) -> dict:
    row = w.call(w.core.get_run, run_id)
    return {"account": row.account, "status": row.status}


def _events(w: M4RWorld, run_id: str, kind: str) -> list[dict]:
    return [
        json.loads(r["data_json"])
        for r in w.rows(
            "SELECT data_json FROM events WHERE subject_type = 'run'"
            " AND subject_id = ? AND kind = ? ORDER BY id",
            run_id,
            kind,
        )
    ]


def _failure_questions(w: M4RWorld) -> list[dict]:
    return w.rows("SELECT kind, status, answered_by FROM questions ORDER BY rowid")


def test_limit_moves_build_to_other_account(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        got = _start(w, "Keep the password")
        run = got["run"]
        first = run["account"]
        _real_session(w, run)
        w.call(w.manager.failed, run["id"], "rate_limit", LIMIT)
        w.settle()
        moved = _run(w, run["id"])
        assert moved["status"] == "running" and moved["account"] != first
        events = _events(w, run["id"], "run.auto_moved")
        assert events == [
            {
                "task_id": got["task"],
                "from_account": first,
                "to_account": moved["account"],
                "reason": "rate_limit",
            }
        ]
        # no question for the operator, and none stored for the Core move
        assert _failure_questions(w) == []
        switched = _events(w, run["id"], "run.account_switched")
        assert [e["to"] for e in switched] == [moved["account"]]
        w.record(
            "1 a usage limit moves the build on, no question",
            first_account=first,
            after=moved,
            auto_moved=events,
            switched=[{k: e[k] for k in ("from", "to", "mode")} for e in switched],
            questions=_failure_questions(w),
        )
        write_world_artifact(w, ARTIFACT, "limit_moves")
    finally:
        w.stop()


def test_auto_move_off_asks(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.edit_settings(auto_move_on_limit=False)
    w.start()
    try:
        got = _start(w, "Keep the password")
        run = got["run"]
        _real_session(w, run)
        w.call(w.manager.failed, run["id"], "rate_limit", LIMIT)
        w.settle()
        q = w.call(w.core.pending_question_for, run["id"])
        assert q is not None and "retry_other_account" in q.body["actions"]
        assert _run(w, run["id"])["account"] == run["account"]
        assert _events(w, run["id"], "run.auto_moved") == []
        w.record(
            "3 with auto_move_on_limit off today's question appears",
            account=_run(w, run["id"]),
            actions=q.body["actions"],
            other_accounts=q.body["other_accounts"],
        )
        write_world_artifact(w, ARTIFACT, "off_asks")
    finally:
        w.stop()


def test_review_never_moves_to_builder_account(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch, accounts=("claude-a", "claude-b"))
    w.start()
    try:
        a = w.agents
        p = w.api(
            "POST",
            "/api/personas",
            json={
                "name": "Claude Reviewer",
                "role": "review",
                "runtime": "claude",
                "capability": "read_only",
            },
        )
        assert p.status_code == 201, p.text
        tid = w.admit(
            "Queue 409",
            "Make POST /queue answer 409 for a runtime-locked task.",
            review=p.json()["id"],
        )
        plan = w.wait(lambda: w.step("plan", "running"), "the plan run")
        prun = w.wait(lambda: w.run_of(plan), "the plan run row")
        a.plan(prun, criteria=["POST /queue answers 409 for a locked task"])
        a.finish(prun)
        gate = w.wait(w.question, "the plan gate")
        assert w.answer(gate["id"], {"action": "approve"}).status_code == 200
        build = w.wait(lambda: w.step("build", "running"), "the build run")
        brun = w.wait(lambda: w.run_of(build), "the build run row")
        a.build(brun, files=QUEUE_FILES, message="queue: 409 for a locked task")
        a.finish(brun)
        review = w.wait(lambda: w.step("review", "running"), "the review run", 60)
        rrun = w.wait(lambda: w.run_of(review), "the review run row")
        builder = w.call(w.core.get_run, brun["id"]).account
        reviewer = w.call(w.core.get_run, rrun["id"]).account
        assert builder != reviewer
        w.call(w.manager.failed, rrun["id"], "rate_limit", LIMIT)
        w.settle()
        q = w.call(w.core.pending_question_for, rrun["id"])
        assert q is not None, "the review must ask, not move"
        assert "retry_other_account" not in q.body["actions"]
        after = w.call(w.core.get_run, rrun["id"])
        assert after.account == reviewer and after.status == "waiting"
        assert _events(w, rrun["id"], "run.auto_moved") == []
        w.record(
            "2 a review never moves onto its builder's account",
            builder=builder,
            reviewer=reviewer,
            task=tid,
            run={"account": after.account, "status": after.status},
            actions=q.body["actions"],
        )
        write_world_artifact(w, ARTIFACT, "review_stays")
    finally:
        w.stop()


def test_provider_out_notice_once(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        base = len(w.telegram.sent)

        def exhaust(first: int, second: int) -> None:
            now = w.clock.now
            for alias, hours in (("claude-a", first), ("claude-b", second)):
                w.call(
                    account_state.set_typed_cooldown,
                    w.core,
                    alias,
                    now + hours * H,
                    "weekly",
                    "weekly limit reached",
                )

        def queue(*titles: str) -> list[str]:
            """Tasks that wait, all queued before the next queue pass (the
            API's own pass would send the notice after the first)."""
            ids = []
            for title in titles:
                r = w.api("POST", "/api/tasks", json={"title": title, "repo": "app"})
                assert r.status_code == 201, r.text
                ids.append(r.json()["id"])
            for tid in ids:
                w.call(w.core.queue_task, tid)
            return ids

        def notices() -> list[str]:
            return _out_notices(w)

        def telegram() -> list[str]:
            return [m["text"] for m in w.telegram.sent[base:]]

        def out_key() -> str | None:
            return w.call(w.core.get_kv, "capacity.out.claude")

        exhaust(2, 3)
        queue("Fix the login form", "Tidy the imports")
        w.tick(minutes=1)
        w.wait(lambda: len(notices()) >= 1, "the provider-out notice")
        first = notices()
        assert len(first) == 1
        assert "Claude accounts are all at their limit." in first[0]
        for title in ("Fix the login form", "Tidy the imports"):
            assert f"{title} (resumes ~" in first[0]
        assert out_key() is not None
        w.tick(minutes=10)
        assert notices() == first, "a later tick sent another notice"
        # an account frees: both tasks start, the episode ends
        w.clock.advance(3 * H + timedelta(minutes=1))
        w.tick(minutes=2)
        w.wait(lambda: out_key() is None, "the episode to end")
        running = w.rows("SELECT account FROM runs ORDER BY account")
        assert [r["account"] for r in running] == ["claude-a", "claude-b"]
        assert notices() == first
        # exhausted again with work waiting: a second notice
        exhaust(5, 6)
        queue("Write the docs")
        w.tick(minutes=1)
        w.wait(lambda: len(notices()) >= 2, "the second notice")
        second = notices()
        assert len(second) == 2 and "Write the docs (resumes ~" in second[1]
        w.tick(minutes=10)
        assert notices() == second
        pushed = [t for t in telegram() if "all at their limit" in t]
        assert pushed == [], "an Unread notice reached Telegram"
        w.record(
            "4 one provider-out notice per episode",
            first=first,
            after_ticks=len(first),
            key_while_out=True,
            second=second[1:],
            total=len(second),
        )
        write_world_artifact(w, ARTIFACT, "provider_out")
    finally:
        w.stop()


def test_busy_account_is_not_a_provider_out(tmp_path, monkeypatch):
    """claude-a cools, claude-b is at max_runs: the queued task waits, but the
    accounts are not "all at their limit", so no notice and no kv key."""
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        base = len(w.telegram.sent)
        w.call(
            account_state.set_typed_cooldown,
            w.core,
            "claude-a",
            w.clock.now + 2 * H,
            "weekly",
            "weekly limit reached",
        )
        busy = _start(w, "Busy work")
        assert busy["run"]["account"] == "claude-b"
        max_runs = w.call(account_state.get_state, w.core, "claude-b").max_runs
        extra = [_start(w, f"More {i}") for i in range(max_runs - 1)]
        r = w.api("POST", "/api/tasks", json={"title": "Waits", "repo": "app"})
        assert r.status_code == 201, r.text
        w.call(w.core.queue_task, r.json()["id"])
        w.tick(minutes=5)
        assert w.call(w.core.get_task, r.json()["id"]).status == "queued"
        assert [m["text"] for m in w.telegram.sent[base:]] == []
        assert _out_notices(w) == []
        assert w.call(w.core.get_kv, "capacity.out.claude") is None
        w.record(
            "5 a busy account is not a provider-out",
            runs_on_b=1 + len(extra),
            notices=0,
        )
        write_world_artifact(w, ARTIFACT, "busy_not_out")
    finally:
        w.stop()
