"""P1 Task 7 (CC2): the job runner and the spare-quota backlog.

Ways it can fail, written before the code:
1. an item starts while the weekly reset is far away, or once the account is
   past 85 % used, or on stale usage; or it does not start when the window
   opens (23 h before the reset at 60 %);
2. it starts on another account than the one whose quota is spare;
3. it starts while a task is queued (real work waits behind it), and it still
   will not start once that work is gone;
4. two backlog tasks run at once, or the next one waits after the first closed
   forever (`finished_at` never set);
5. a job that raises stops the tick: the jobs after it never run, or it runs
   again on every tick instead of waiting its interval, or `job.failed` is not
   recorded;
6. the CLI or `/backlog` shows a different list than the one that runs: add,
   list, move and rm disagree, a started item can be removed, an unknown repo
   or persona is accepted.
"""

import json
from datetime import timedelta

from switchboard.core import account_state
from switchboard.core.account_state import UsageWindow
from switchboard.core.service import Core
from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.m4r_harness import M4RWorld
from tests.e2e.m4s_security_harness import run_cli
from tests.telegram_fakes import CHAT

ARTIFACT = "p1_backlog"
H = timedelta(hours=1)


def cli(w: M4RWorld, *argv: str) -> tuple[int, str]:
    code, out, err = run_cli("backlog", *argv, "--config", str(w.cfg))
    return code, (out + err).strip()


def add(w: M4RWorld, prompt: str, persona: str | None = None) -> str:
    extra = ("--persona", persona) if persona else ()
    code, out = cli(w, "add", "--repo", "app", *extra, prompt)
    assert code == 0, out
    return out.split()[1]


def rows(w: M4RWorld) -> list[dict]:
    return w.rows(
        "SELECT id, position, repo, persona, task_id, finished_at FROM backlog "
        "ORDER BY position"
    )


def weekly(w: M4RWorld, alias: str, used: int, reset_in: timedelta) -> None:
    """The probe's fresh reading of `alias`'s weekly window, taken now."""
    reset = w.clock.now + reset_in
    w.call(
        account_state.record_usage, w.core, alias, [UsageWindow("weekly", used, reset)]
    )


def close(w: M4RWorld, task_id: str) -> None:
    """The operator stops the task's runs and closes it."""
    for run in w.call(w.core.list_runs, task_id=task_id):
        assert w.api("POST", f"/api/runs/{run.id}/stop").status_code == 200
    w.call(w.core.set_task_status, task_id, "done")


def started(w: M4RWorld) -> list[dict]:
    return w.rows(
        "SELECT subject_id, data_json FROM events WHERE kind = 'backlog.started' "
        "ORDER BY id"
    )


def run_account(w: M4RWorld, task_id: str) -> list[str]:
    return [
        r["account"]
        for r in w.rows("SELECT account FROM runs WHERE task_id = ?", task_id)
    ]


def test_backlog_runs_only_in_window(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        first = add(w, "Write the missing docstrings")
        add(w, "Tidy the imports")
        # 1. 30 h before the reset: not open, however long it is ticked
        weekly(w, "claude-a", 60, 30 * H)
        w.tick(minutes=30)
        far = [r["task_id"] for r in rows(w)]
        assert far == [None, None] and w.rows("SELECT id FROM tasks") == []
        # 2. 23 h before the reset at 60 %: the top item starts on that account
        w.clock.advance(7 * H)
        weekly(w, "claude-a", 60, 23 * H)
        weekly(w, "claude-b", 95, 23 * H)
        w.tick(minutes=10)
        after = rows(w)
        assert after[0]["id"] == first and after[0]["task_id"] is not None
        assert after[1]["task_id"] is None
        [event] = started(w)
        facts = json.loads(event["data_json"])
        assert (
            facts["account"] == "claude-a" and facts["task_id"] == after[0]["task_id"]
        )
        assert run_account(w, facts["task_id"]) == ["claude-a"]
        w.record(
            "1 closed at 30 h, open at 23 h and 60 %",
            before=far,
            started=[facts],
            runs=run_account(w, facts["task_id"]),
            position=[[r["position"], r["task_id"] is not None] for r in after],
            last_run=w.call(w.core.get_kv, "jobs.spare_quota.last_run"),
        )
        # 3. too used (86 %) and stale usage: neither starts the next item
        close(w, facts["task_id"])
        weekly(w, "claude-a", 86, 20 * H)
        w.tick(minutes=10)
        assert rows(w)[1]["task_id"] is None
        w.clock.advance(7 * H)  # the reading is now 7 h old
        w.tick(minutes=10)
        assert rows(w)[1]["task_id"] is None
        w.record(
            "2 at 86 % and on 7 h old usage nothing starts",
            started=len(started(w)),
            finished=[r["finished_at"] is not None for r in rows(w)],
        )
        write_world_artifact(w, ARTIFACT, "window")
    finally:
        w.stop()


def test_backlog_never_delays_delivery(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        add(w, "Spare-time work")
        # real work that cannot start: a codex task while codex-a is disabled
        w.call(account_state.set_disabled, w.core, "codex-a", True, "test")
        r = w.api(
            "POST",
            "/api/tasks",
            json={
                "title": "Real work",
                "repo": "app",
                "body": "x",
                "runtime": "codex",
                "queue": True,
            },
        )
        assert r.status_code == 201, r.text
        real = r.json()["id"]
        assert w.call(w.core.get_task, real).status == "queued"
        weekly(w, "claude-a", 10, 12 * H)
        w.tick(minutes=30)
        waiting = rows(w)[0]["task_id"]
        assert waiting is None, "a backlog task started with real work queued"
        # the queued work goes away: the spare quota is used
        w.call(w.core.set_task_status, real, "cancelled")
        weekly(w, "claude-a", 10, 12 * H)
        w.tick(minutes=10)
        item = rows(w)[0]
        assert item["task_id"] is not None
        w.record(
            "3 queued work blocks the backlog; gone, it starts",
            blocked=waiting is None,
            started_after=item["task_id"] is not None,
            account=run_account(w, item["task_id"]),
        )
        write_world_artifact(w, ARTIFACT, "delivery")
    finally:
        w.stop()


def test_backlog_one_at_a_time(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        add(w, "First")
        add(w, "Second")
        weekly(w, "claude-a", 20, 10 * H)
        w.tick(minutes=10)
        first = rows(w)
        assert [r["task_id"] is not None for r in first] == [True, False]
        for _ in range(3):  # window stays open, time passes
            weekly(w, "claude-a", 20, 10 * H)
            w.tick(minutes=10)
        assert [r["task_id"] is not None for r in rows(w)] == [True, False]
        # the first task closes: finished_at is stamped and the second starts
        close(w, first[0]["task_id"])
        weekly(w, "claude-a", 20, 10 * H)
        w.tick(minutes=11)  # the job is due every 10 min
        after = rows(w)
        assert after[0]["finished_at"] is not None
        assert after[1]["task_id"] is not None and after[1]["finished_at"] is None
        w.record(
            "4 one at a time; the next starts when the first closed",
            held=[r["task_id"] is not None for r in first],
            after=[
                [r["task_id"] is not None, r["finished_at"] is not None] for r in after
            ],
            starts=len(started(w)),
        )
        # the second task's run fails: it counts as ended, the third starts
        add(w, "Third")
        second = after[1]["task_id"]
        [run2] = w.call(w.core.list_runs, task_id=second)
        w.call(w.manager.runtimes["claude"].close, run2.id)
        w.call(w.core.set_run_status, run2.id, "failed", error_kind="crash")
        assert w.call(w.core.get_run, run2.id).status == "failed"
        weekly(w, "claude-a", 20, 10 * H)
        w.tick(minutes=11)
        last = rows(w)
        assert last[1]["finished_at"] is not None
        assert last[2]["task_id"] is not None
        w.record(
            "4b a failed run ends its item; the next one starts",
            run_status=w.call(w.core.get_run, run2.id).status,
            after=[
                [r["task_id"] is not None, r["finished_at"] is not None] for r in last
            ],
        )
        write_world_artifact(w, ARTIFACT, "one_at_a_time")
    finally:
        w.stop()


def test_job_failure_does_not_stop_tick(tmp_path, monkeypatch):
    from switchboard.jobs.runner import Job

    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        runner = w.client.app.state.jobs
        calls: list[str] = []

        async def boom(core: Core, now) -> None:
            calls.append("boom")
            raise RuntimeError("the job broke")

        async def fine(core: Core, now) -> None:
            calls.append("fine")

        runner.register(Job("boom", timedelta(minutes=10), boom))
        runner.register(Job("fine", timedelta(minutes=10), fine))
        add(w, "Backlog item")
        weekly(w, "claude-a", 10, 12 * H)
        w.tick(minutes=1)  # one pass: boom, fine and spare_quota all due
        assert calls == ["boom", "fine"]
        assert rows(w)[0]["task_id"] is not None, "spare_quota ran"
        w.tick(minutes=5)  # not due again: a failed job waits its interval
        assert calls == ["boom", "fine"]
        w.tick(minutes=5)
        assert calls == ["boom", "fine", "boom", "fine"]
        failed = w.rows(
            "SELECT subject_id, data_json FROM events WHERE kind = 'job.failed' "
            "ORDER BY id"
        )
        assert [f["subject_id"] for f in failed] == ["boom", "boom"]
        w.record(
            "5 a raising job is recorded and the others still run",
            calls=calls,
            failed=[json.loads(f["data_json"]) for f in failed],
            stamps={
                name: w.call(w.core.get_kv, f"jobs.{name}.last_run")
                for name in ("boom", "fine", "spare_quota")
            },
        )
        write_world_artifact(w, ARTIFACT, "failure")
    finally:
        w.stop()


def telegram(w: M4RWorld, text: str) -> str:
    before = len(w.telegram.sent)
    w.telegram.updates.append(
        [
            {
                "update_id": 9000 + before,
                "message": {
                    "message_id": 700 + before,
                    "chat": {"id": CHAT, "type": "private"},
                    "from": {"id": CHAT},
                    "text": text,
                },
            }
        ]
    )
    w.wait(lambda: len(w.telegram.sent) > before, f"the reply to {text}")
    return w.telegram.sent[before]["text"]


def test_backlog_cli_and_telegram(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        a = add(w, "Alpha prompt", persona="builder")
        b = add(w, "Beta prompt")
        c = add(w, "Gamma prompt")
        code, listed = cli(w, "list")
        assert code == 0 and listed.index(a) < listed.index(b) < listed.index(c)
        assert cli(w, "move", c, "1")[0] == 0
        moved = cli(w, "list")[1]
        assert moved.index(c) < moved.index(a) < moved.index(b)
        assert cli(w, "rm", b)[0] == 0
        removed = cli(w, "list")[1]
        assert b not in removed
        refusals = [
            cli(w, "add", "--repo", "nope", "x"),
            cli(w, "add", "--repo", "app", "--persona", "ghost", "x"),
            cli(w, "rm", b),
            cli(w, "move", "bl_000000000000", "1"),
        ]
        assert all(code == 2 for code, _ in refusals)
        hello = telegram(w, "/backlog")
        assert c in hello and a in hello and b not in hello
        added = telegram(w, "/backlog add app Delta from the phone")
        listed_tg = telegram(w, "/backlog")
        assert "Delta from the phone" in listed_tg
        assert len(rows(w)) == 3
        names = {a: "<alpha>", b: "<beta>", c: "<gamma>"}
        for real in {r["id"] for r in rows(w)} - set(names):
            names[real] = "<delta>"

        def plain(text: str) -> str:
            for real, name in names.items():
                text = text.replace(real, name)
            return text

        w.record(
            "6 add, list, move and rm agree with /backlog",
            cli_list=[plain(moved), plain(removed)],
            refusals=[plain(out) for _, out in refusals],
            telegram=[plain(x) for x in (hello, added, listed_tg)],
            positions=[[r["position"], r["persona"]] for r in rows(w)],
        )
        write_world_artifact(w, ARTIFACT, "cli_telegram")
    finally:
        w.stop()


# P1 Task 6
def test_fresh_session_reading_does_not_vouch_for_old_weekly(tmp_path, monkeypatch):
    """The gate judges the weekly window by its own age: a session reading
    taken now must not make a 7 h old weekly reading pass."""
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        add(w, "Spare-time work")
        weekly(w, "claude-a", 60, 23 * H)
        w.clock.advance(7 * H)
        w.call(
            account_state.record_usage,
            w.core,
            "claude-a",
            [UsageWindow("session", 10, w.clock.now + 4 * H)],
        )
        w.tick(minutes=10)
        assert rows(w)[0]["task_id"] is None, "an old weekly reading passed"
    finally:
        w.stop()


# end P1 Task 6
