"""P5a Task 9: the improvement jobs on spare quota.

Ways it can fail, written before the code:
1. a model step runs outside the spare window, while a delivery waits, over the
   weekly cap, or over it only because a running Scout's live cost was left
   out of the sum;
2. a code step (mining, screenshots, axe) waits for the window it does not need;
3. a step the gate skipped is marked done and never retried in the next window,
   or is retried (and billed) every hour once it ran;
4. a helper runs on every hourly check instead of when its `*_every_days` is due;
5. a finished Scout waits for its own weekly turn to be collected (its budget
   and timeout live in `collect`, which must run on every tick);
6. a crash leaves a finding `starting` for good, or the reset touches a finding
   that is in another state;
7. the bucket list is read on every tick, or an edit waits for the interval.
"""

from datetime import timedelta

from switchboard.improve import bucket, label, schedule, scout, store
from switchboard.improve.ux import Capture, Violation
from switchboard.jobs import backlog
from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.p5a_harness import ImproveWorld
from tests.e2e.test_p1_backlog import weekly
from tests.e2e.test_p5a_label import answer
from tests.e2e.test_p5a_miner import seed_patterns
from tests.e2e.test_p5a_scout import finish, start_scout
from tests.e2e.test_p5a_ux import shots

ARTIFACT = "p5a_schedule"
H = timedelta(hours=1)


def unlabelled(w):
    rows = w.call(store.unlabelled, w.core.conn, ("miner",), 50)  # asks Task 1
    return [r["fingerprint"] for r in rows]


def last(w):
    return w.call(w.core.get_kv, label.LAST_KEY)


def test_spare_quota_and_weekly_cap(tmp_path, monkeypatch):
    w = ImproveWorld(tmp_path, monkeypatch)
    w.start()
    try:
        seed_patterns(w)
        # window closed: mining (code) ran, the model step did not
        w.run_job("improve_miner")
        assert w.findings(), "mining is code and runs with the window closed"
        assert w.model_calls == [] and last(w) == "skipped: no spare quota"
        w.record("1 closed window: mined, no model call", model_calls=0,
                 last=last(w), findings=len(w.findings()))  # fmt: skip

        # window open but a delivery waits
        weekly(w, "claude-a", 40, 10 * H)
        queued = w.call(w.core.create_task, "waiting", "app", queued=True)
        w.run_job("improve_miner")
        assert w.model_calls == [] and last(w) == "skipped: delivery waiting"
        w.call(w.core.set_task_status, queued.id, "cancelled")
        w.record("2 a delivery waits: no model call", last="skipped: delivery waiting")

        # the cap: recorded spend, then only a running Scout's live cost
        w.add_spend("ux", 19.99)  # 032: the cap is 20.00 (was 5.00)
        w.run_job("improve_miner")
        assert w.model_calls == [] and last(w) == "skipped: weekly cap"
        w.clear_spend()
        task_id = start_scout(w)
        [run] = w.call(w.core.list_runs, task_id=task_id)
        from switchboard.runtimes.base import UsageSample

        sample = UsageSample(
            "s1", 1, "delta", input_tokens=1, output_tokens=1, cost_usd=19.99
        )
        w.agents.report_usage(run, sample)
        assert w.call(scout.pending_scout_usage, w.core) == 19.99
        ok, why = schedule.may_spend(w.core, w.config.settings.improve, "claude-a",
                                     0.05, now=w.clock())  # fmt: skip
        assert (ok, why) == (False, "weekly cap")  # unrecorded Scout spend counts
        w.record("3 recorded and live Scout spend reach the cap", ok=ok, why=why)
        w.call(w.core.set_kv, scout.PENDING_KEY, None)

        # the next window: the skipped labelling is retried, once
        w.script_model("miner", answer(unlabelled(w)))
        w.run_job("improve_miner")
        assert len(w.model_calls) == 1 and unlabelled(w) == []
        w.run_job("improve_miner")
        assert len(w.model_calls) == 1  # nothing left to label: no second call
        ok, why = schedule.may_spend(w.core, w.config.settings.improve, "claude-a",
                                     0.05, now=w.clock())  # fmt: skip
        assert ok and why == "ok"
        assert schedule.may_spend(w.core, w.config.settings.improve, None, 0.05,
                                  now=w.clock()) == (False, "no account")  # fmt: skip
        w.record("4 the skipped step ran in the next window, once",
                 model_calls=len(w.model_calls), spend=len(w.spend_rows()))  # fmt: skip
        write_world_artifact(w, ARTIFACT, "spare_and_cap")
    finally:
        w.stop()


def test_jobs_run_due_only(tmp_path, monkeypatch):
    w = ImproveWorld(tmp_path, monkeypatch)
    w.start()
    try:
        seed_patterns(w)

        def mined():
            return len(w.rows("SELECT id FROM events WHERE kind = 'improve.mined'"))

        w.run_job("improve_miner")
        w.run_job("improve_miner")
        assert mined() == 1  # the second check found it not due
        w.clock.advance(timedelta(days=6, hours=23))
        w.run_job("improve_miner")
        assert mined() == 1
        w.clock.advance(timedelta(hours=2))
        w.run_job("improve_miner")
        assert mined() == 2
        w.record("1 the miner runs when its 7 days are due", mined=mined())

        # UX: code steps with the window closed; the model step waits and
        # runs in the next window without a new review of the same pages
        routes = list(w.config.settings.improve.ux_routes)
        w.ux_capturer.result = Capture(
            shots=shots(routes),
            violations=[Violation("/inbox", "phone", "color-contrast", "serious",
                                  "Text needs more contrast", 3)],
        )  # fmt: skip
        w.run_job("improve_ux")
        assert len(w.ux_capturer.calls) == 1 and w.model_calls == []
        axe = [f for f in w.findings() if f["source"] == "ux"]
        assert len(axe) == 1 and axe[0]["kind"] == "ui"
        w.run_job("improve_ux")  # still no window: no new screenshots
        assert len(w.ux_capturer.calls) == 1
        weekly(w, "claude-a", 40, 10 * H)
        w.script_model("ux", '{"findings": []}')
        w.run_job("improve_ux")
        assert len(w.ux_capturer.calls) == 2 and len(w.model_calls) == 1
        w.run_job("improve_ux")  # judged: due again only in 30 days
        assert len(w.ux_capturer.calls) == 2
        w.clock.advance(timedelta(days=31))
        weekly(w, "claude-a", 40, 10 * H)
        w.script_model("ux", '{"findings": []}')
        w.run_job("improve_ux")
        assert len(w.ux_capturer.calls) == 3
        w.record("2 ux: code first, model in the next window, then monthly",
                 captures=len(w.ux_capturer.calls), judged=len(w.model_calls),
                 axe=[f["title"] for f in axe])  # fmt: skip
        write_world_artifact(w, ARTIFACT, "due_only")
    finally:
        w.stop()


def test_scout_job_collects_every_tick(tmp_path, monkeypatch):
    w = ImproveWorld(tmp_path, monkeypatch)
    w.start()
    try:
        weekly(w, "claude-a", 10, 12 * H)
        w.run_job("improve_scout")  # due: starts Scout
        task_id = w.call(w.core.get_kv, scout.PENDING_KEY)
        assert task_id and len(w.runtimes["claude"].started) == 1
        w.run_job("improve_scout")  # not due, still running: nothing new
        assert len(w.runtimes["claude"].started) == 1
        finish(
            w,
            task_id,
            '```json\n[{"title": "Try a thing", "kind": "doc",'
            ' "why": "It helps."}]\n```\n',
        )
        w.run_job("improve_scout")  # not due, but the tick collects
        assert w.call(w.core.get_kv, scout.PENDING_KEY) is None
        assert [f["source"] for f in w.findings()] == ["scout"]
        assert len(w.runtimes["claude"].started) == 1
        # an overdue Scout is stopped by the tick too
        w.clock.advance(timedelta(days=8))
        weekly(w, "claude-a", 10, 12 * H)
        w.run_job("improve_scout")
        assert w.call(w.core.get_kv, scout.PENDING_KEY)
        w.clock.advance(timedelta(minutes=31))
        w.run_job("improve_scout")
        assert w.call(w.core.get_kv, scout.PENDING_KEY) is None
        runs = len(w.runtimes["claude"].started)
        w.record(
            "3 the scout job collects on every tick, past its time too",
            findings=len(w.findings()),
            runs=runs,
        )
        write_world_artifact(w, ARTIFACT, "scout_tick")
    finally:
        w.stop()


def test_startup_resets_starting_findings(tmp_path, monkeypatch):
    w = ImproveWorld(tmp_path, monkeypatch)
    w.start()
    try:
        ids = {}

        def seed_states(conn):
            for state in ("starting", "dismissed", "started", "new"):
                ids[state], _ = store.upsert_finding_tx(
                    conn, source="miner", kind="script",
                    fingerprint=f"f:{state}", title=state, summary="",
                    detail_md="", evidence={}, now=w.clock(),
                )  # fmt: skip
                if state != "new":
                    store.set_state_tx(conn, ids[state], state, now=w.clock())

        w.in_tx(seed_states)
        w.restart()  # the crash and the next boot
        now = {r["title"]: r["state"] for r in w.findings()}
        assert now == {"starting": "new", "dismissed": "dismissed",
                       "started": "started", "new": "new"}  # fmt: skip
        w.record("4 only starting findings are reset at boot", states=now)
        write_world_artifact(w, ARTIFACT, "recovery")
    finally:
        w.stop()


# P5a final: a crash mid-start after the delivery was made must not make a
# second one: `starting` follows the linked delivery.
def test_startup_maps_starting_by_its_delivery(tmp_path, monkeypatch):
    from switchboard.improve import proposals
    from switchboard.workflow import records

    w = ImproveWorld(tmp_path, monkeypatch)  # improve.repo unset: first repo
    w.start()
    try:
        ids = {}
        for name in ("live", "delivered", "dead", "none"):
            with w.core.tx():
                ids[name], _ = store.upsert_finding_tx(
                    w.core.conn, source="miner", kind="script",
                    fingerprint=f"d:{name}", title=name, summary="",
                    detail_md="", evidence={}, now=w.clock(),
                )  # fmt: skip
            if name != "none":
                tid = w.call(proposals.start_finding, w.core, w.engine, ids[name])
                # 091 gate fix: the delivery is live. Its orchestrator wake
                # runs on the loop and may already have ended its turn with
                # the idle question (waiting_operator) when this reads it.
                # Read on the loop, as the P5a gate asks (p5a_harness)
                wf = w.call(records.workflow_for_task, w.core, tid)
                assert wf.status in ("active", "waiting_operator"), wf.status
                # end 091 gate fix
                w.settle()
        w.stop()  # the crash: the daemon is gone, the rows are as it left them

        def crash_rows(conn):
            for name in ("delivered", "dead"):
                status = "delivered" if name == "delivered" else "cancelled"
                conn.execute(
                    "UPDATE workflows SET status = ? WHERE task_id = ("
                    "SELECT task_id FROM improve_findings WHERE id = ?)",
                    (status, ids[name]),
                )
            for fid in ids.values():
                store.set_state_tx(conn, fid, "starting", now=w.clock())

        w.start()
        w.in_tx(crash_rows)
        assert w.call(schedule.recover_starting, w.core) == 4
        now = {r["title"]: r["state"] for r in w.findings()}
        assert now == {"live": "started", "delivered": "done",
                       "dead": "new", "none": "new"}  # fmt: skip
        assert len(w.rows("SELECT id FROM workflows")) == 3  # no second delivery
        w.record("4b starting follows its delivery at boot", states=now)
        write_world_artifact(w, ARTIFACT, "recovery_by_delivery")
    finally:
        w.stop()


def test_bucket_sync_on_change_and_interval(tmp_path, monkeypatch):
    w = ImproveWorld(tmp_path, monkeypatch)
    w.start()
    try:
        path = bucket.bucket_path(w.config)
        path.write_text("- [ ] tidy the readme\n")
        w.run_job("improve_bucket")
        assert len(backlog.items(w.core)) == 1
        synced = w.call(w.core.get_kv, schedule.BUCKET_SYNCED)
        w.clock.advance(timedelta(minutes=1))
        w.run_job("improve_bucket")  # unchanged and recent: no sync
        assert w.call(w.core.get_kv, schedule.BUCKET_SYNCED) == synced
        path.write_text("- [ ] tidy the readme\n- [ ] add a faq\n")
        w.run_job("improve_bucket")  # changed: synced at once
        assert len(backlog.items(w.core)) == 2
        synced = w.call(w.core.get_kv, schedule.BUCKET_SYNCED)
        w.clock.advance(timedelta(minutes=11))
        w.run_job("improve_bucket")  # unchanged but ten minutes old
        assert w.call(w.core.get_kv, schedule.BUCKET_SYNCED) != synced
        w.record("5 bucket list: on change, and every ten minutes",
                 items=len(backlog.items(w.core)))  # fmt: skip
        write_world_artifact(w, ARTIFACT, "bucket")
    finally:
        w.stop()


def test_label_without_account_writes_nothing(tmp_path, monkeypatch):
    from switchboard.core.model_call import NoAccount

    w = ImproveWorld(tmp_path, monkeypatch)
    w.start()
    try:
        seed_patterns(w)
        w.run_job("improve_miner")
        weekly(w, "claude-a", 40, 10 * H)
        w.script_model("miner", NoAccount("lost"))
        before = (w.spend_rows(), last(w))
        w.run_job("improve_miner")  # the account vanished after the gate
        assert (w.spend_rows(), last(w)) == before
        assert len(w.model_calls) == 1 and unlabelled(w)
        w.record("6 a lost account writes nothing", spend=len(w.spend_rows()))
        write_world_artifact(w, ARTIFACT, "no_account")
    finally:
        w.stop()


def test_scout_start_goes_through_the_shared_gate(tmp_path, monkeypatch):
    w = ImproveWorld(tmp_path, monkeypatch)
    w.start()
    try:
        weekly(w, "claude-a", 10, 12 * H)
        w.add_spend("ux", 19.5)  # 032: the cap is 20.00 (was 5.00)
        w.run_job("improve_scout")
        assert w.call(w.core.get_kv, scout.PENDING_KEY) is None
        assert w.runtimes["claude"].started == []
        w.clear_spend()
        w.run_job("improve_scout")  # retried on the next tick, and now fits
        assert w.call(w.core.get_kv, scout.PENDING_KEY)
        w.record("7 a Scout start that crosses the cap with its estimate waits")
        write_world_artifact(w, ARTIFACT, "scout_gate")
    finally:
        w.stop()


def test_default_config_registers_the_improve_jobs():
    """The real default (`ImproveSettings()`), not a world's override: if the
    default flips to disabled, no improvement job is registered."""
    from types import SimpleNamespace

    from switchboard.config import ImproveSettings
    from switchboard.jobs.runner import JobRunner

    settings = ImproveSettings()
    assert settings.enabled is True
    config = SimpleNamespace(settings=SimpleNamespace(improve=settings))
    runner = JobRunner(None)
    schedule.ImproveJobs(None, None, config).register(runner)
    assert set(runner._jobs) == {
        "improve_miner", "improve_scout", "improve_ux", "improve_bucket",
        "improve_asks",  # asks Task 2
        "improve_study",  # 032 Task 3
        "improve_prefs",  # 033 Task 3
    }  # fmt: skip


def test_a_job_already_running_is_not_started_again(tmp_path, monkeypatch):
    import asyncio

    from tests.e2e.p5a_harness import FakeCapturer

    class Blocking(FakeCapturer):
        def __init__(self):
            super().__init__()
            self.release = asyncio.Event()

        async def capture(self, routes, sizes, out_dir):
            await self.release.wait()
            return await super().capture(routes, sizes, out_dir)

    w = ImproveWorld(tmp_path, monkeypatch)
    w.start()
    try:
        job = w.improve_jobs["improve_ux"]
        w.app.state.improve_jobs.capturer = blocker = w.call(Blocking)

        async def both():
            first = asyncio.create_task(job.run(w.core, w.clock()))
            for _ in range(5):
                await asyncio.sleep(0)  # the first is inside capture()
            await job.run(w.core, w.clock())  # returns at once
            assert not first.done()
            blocker.release.set()
            await first

        w.call(both)
        assert len(blocker.calls) == 1
        w.call(job.run, w.core, w.clock())  # finished: free to run again
        w.record("8 a job in flight is not started a second time",
                 captures=len(blocker.calls))  # fmt: skip
        write_world_artifact(w, ARTIFACT, "overlap")
    finally:
        w.stop()
