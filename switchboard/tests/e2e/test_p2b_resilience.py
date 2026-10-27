"""P2b Task 11: GitHub trouble and secrecy, end to end, through the daemon's
own `github_issues` job (`poll_and_pump`), not the harness shortcuts.

Ways it can fail, written down before the code:
1. a rejected login (401) keeps polling or posting, or notifies on every tick,
   or never resumes when `hosts.yml` changes (`test_auth_pause_and_resume`);
2. GitHub down while a delivery finishes: the delivery fails or stalls, a
   comment is lost, or one is sent twice when GitHub is back
   (`test_github_down_at_write_back`);
3. a secondary rate limit (no reset time on stderr) is taken for a failure:
   it spends op attempts or fails an op instead of waiting
   (`test_secondary_rate_limit`);
4. a 5xx storm fails a delivery or an op, hammers GitHub every tick, or backs
   off beyond 30 min (`test_5xx_storm_backs_off_never_fails_a_delivery`);
5. (031 Task 14: retired. It drove a Deliver task from an issue in server
   mode; server mode admits no issue task until roadmap 036, and the
   server's worker roles are tests/e2e/test_m4s_secrets.py's manual runs.)

Each scenario is one world of `artifacts/p2b_resilience.e2e.json`.
"""

import json
from datetime import datetime, timedelta

from switchboard.github_issues import intake as gi
from switchboard.github_issues.outbox import GhIssueOutbox, ops_for_task
from tests.e2e.m4_harness import Agents, write_world_artifact
from tests.e2e.p2b_harness import IssuesWorld
from tests.e2e.test_p2b_writeback import (
    approve_plan,
    check_clean,
    comments,
    deliver,
    heads,
    ops,
    seed,
)

ARTIFACT = "p2b_resilience"
LOGIN_NOTICE = (
    "GitHub rejected the gh login; Switchboard stopped reading GitHub "
    "issues and posting their comments. Fix: run `switchboard github login`."
)


def posts(w: IssuesWorld) -> int:
    return sum(1 for c in w.gh_state()["calls"] if "--method" in c and "POST" in c)


def status(w: IssuesWorld) -> gi.PollStatus:
    return w.call(w.app.state.github_issues.status)


def pump_state(w: IssuesWorld) -> dict:
    return json.loads(w.call(w.core.get_kv, "github_issues.pump") or "{}")


def pump_quiet(w: IssuesWorld) -> bool:
    """No pump backoff is pending (the job saves an all-clear row)."""
    ps = pump_state(w)
    return not ps.get("until") and not ps.get("failures") and not ps.get("error")


def task_status(w: IssuesWorld, tid: str) -> str:
    return w.call(w.core.get_task, tid).status


def op_states(w: IssuesWorld, tid: str) -> list[str]:
    return [o["state"] for o in w.call(ops_for_task, w.core, tid)]


def test_auth_pause_and_resume(tmp_path, monkeypatch):
    w = IssuesWorld(tmp_path, monkeypatch, autopoll=True)
    w.start()
    try:
        a, seen = Agents(w), set()
        tid, _ = seed(w)
        approve_plan(w, a, seen)
        w.set_gh(fail={"endpoint": "user", "mode": "auth"})
        w.tick(seconds=30)
        w.tick(minutes=5)
        st = status(w)
        assert st.problem == "GitHub rejected the gh login"
        assert st.auth_failed_fingerprint is not None
        assert comments(w) == [] and posts(w) == 0
        assert w.notices() == [LOGIN_NOTICE]
        calls = len(w.gh_state()["calls"])
        w.tick(minutes=10)  # paused: not one call, not one more notice
        assert len(w.gh_state()["calls"]) == calls
        assert w.notices() == [LOGIN_NOTICE]
        assert task_status(w, tid) not in ("failed", "cancelled")
        w.record(
            "1 a 401 pauses polling and write-back, one notice",
            problem=st.problem,
            notices=w.notices(),
            posts=posts(w),
            ops=ops(w, tid),
        )

        # The operator logs in again: hosts.yml changes, the fault is gone.
        w.set_gh(fail=None)
        (w.gh_dir / "hosts.yml").write_text("github.com:\n  user: sb-bot\n")
        w.tick(minutes=3)
        st = status(w)
        assert st.problem is None and st.auth_failed_fingerprint is None
        assert len(comments(w)) == 1  # the pending plan comment went out
        assert w.notices() == [LOGIN_NOTICE]
        assert [o[1] for o in ops(w, tid)] == ["succeeded"]
        check_clean(w)
        w.record(
            "2 hosts.yml changed: polling resumes and the pending comment is sent",
            comments=heads(w),
            ops=ops(w, tid),
            notices=len(w.notices()),
        )
        write_world_artifact(w, ARTIFACT, "auth_pause_and_resume")
    finally:
        w.stop()


def test_github_down_at_write_back(tmp_path, monkeypatch):
    w = IssuesWorld(tmp_path, monkeypatch, autopoll=True)
    w.start()
    try:
        a, seen = Agents(w), set()
        tid, _ = seed(w)
        w.set_gh(fail={"endpoint": "post", "mode": "http_503"})
        approve_plan(w, a, seen)
        deliver(w, a, seen)  # the delivery is not held up by GitHub
        assert w.workflow()["status"] == "delivered"
        w.tick(minutes=2)
        assert comments(w) == []
        down = ops(w, tid)
        # The POST's outcome is unknown, so the op is `uncertain`: it is
        # reconciled against the issue's comments before any resend.
        assert [o[1] for o in down] == ["uncertain", "uncertain"], down
        w.record(
            "1 GitHub down: delivered anyway, no comment lost, none failed",
            workflow=w.workflow()["status"],
            ops=down,
        )

        w.set_gh(fail=None)
        w.tick(minutes=5)  # past the pump's backoff
        assert len(comments(w)) == 2
        assert [o[1] for o in ops(w, tid)] == ["succeeded", "succeeded"]
        assert pump_quiet(w)
        assert w.workflow()["status"] == "delivered"
        check_clean(w)
        w.record(
            "2 GitHub back: both sent once, in order",
            comments=heads(w),
            ops=ops(w, tid),
        )
        write_world_artifact(w, ARTIFACT, "github_down_at_write_back")
    finally:
        w.stop()


def test_secondary_rate_limit(tmp_path, monkeypatch):
    w = IssuesWorld(tmp_path, monkeypatch, autopoll=True)
    w.start()
    try:
        a, seen = Agents(w), set()
        tid, _ = seed(w)
        approve_plan(w, a, seen)
        # Real gh prints no reset time for a secondary limit: wait 15 min.
        w.set_gh(fail={"endpoint": "post", "mode": "secondary_rate_limit"})
        w.tick(seconds=30)
        first = posts(w)
        assert first >= 1 and comments(w) == []
        before = pump_state(w)
        wait = datetime.fromisoformat(before["until"]) - w.clock()
        assert timedelta(minutes=14) < wait <= timedelta(minutes=15)
        w.tick(minutes=10)  # inside the window: nothing more is sent
        assert posts(w) == first
        o = ops(w, tid)
        assert o[0][1] == "pending" and o[0][2] == 0 and o[0][3] is None, o
        w.record(
            "1 secondary limit: one POST, then quiet for the window, no attempt spent",
            posts=first,
            wait_minutes=round(wait.total_seconds() / 60),
            ops=o,
        )

        w.set_gh(fail=None)
        w.tick(minutes=6)  # past the window
        assert len(comments(w)) == 1 and pump_quiet(w)
        assert [o[1] for o in ops(w, tid)] == ["succeeded"]
        check_clean(w)
        w.record("2 after the window: sent once", comments=heads(w), ops=ops(w, tid))
        write_world_artifact(w, ARTIFACT, "secondary_rate_limit")
    finally:
        w.stop()


def test_5xx_storm_backs_off_never_fails_a_delivery(tmp_path, monkeypatch):
    w = IssuesWorld(tmp_path, monkeypatch, autopoll=True)
    w.start()
    try:
        a, seen = Agents(w), set()
        tid, _ = seed(w)
        w.set_gh(fail={"endpoint": "issues_list", "mode": "http_502"})
        approve_plan(w, a, seen)
        deliver(w, a, seen)  # the whole delivery runs inside the storm
        assert w.workflow()["status"] == "delivered"
        gaps: list[int] = []
        for n in range(1, 9):  # 60, 120, 240, 480, 960, then 1800 s
            for _ in range(80):
                if status(w).failures >= n:
                    break
                w.tick(seconds=30)
            st = status(w)
            assert st.failures == n, st
            gaps.append(
                int(
                    (
                        datetime.fromisoformat(st.backoff_until) - w.clock()
                    ).total_seconds()
                )
            )
            w.tick(seconds=max(gaps[-1] - 30, 30))
        # `gap` is measured at the tick after the failure: within one step.
        assert [round(g, -2) for g in gaps[:3]] == [100, 100, 200]  # 60..240 s
        assert max(gaps) <= 1800
        assert all(g <= 1800 for g in gaps) and gaps[-1] > 1500, gaps
        assert comments(w) == []  # the pump stays quiet while the poll backs off

        w.record(
            "1 an issues_list storm: backoff doubles to 30 min, delivery unharmed",
            failures=status(w).failures,
            backoff_seconds_rounded=[round(g, -1) for g in gaps],
            workflow=w.workflow()["status"],
            ops=ops(w, tid),
        )

        # The storm moves to the comment POST (the list works again).
        w.set_gh(fail={"endpoint": "post", "mode": "http_500"})
        w.tick(minutes=35)
        st = status(w)
        assert st.failures == 0 and st.backoff_until is None
        w.tick(minutes=40)  # past the op's six attempts (1+2+4+8+16 min)
        gave_up = ops(w, tid)
        # The delivery is untouched. Each op was retried with its own doubling
        # wait and then gave up (`failed`); that is the op's state, never the
        # delivery's, and an operator retry re-sends it (Task 7).
        assert w.workflow()["status"] == "delivered" and comments(w) == []
        assert [o[1] for o in gave_up] == ["failed", "failed"], gave_up
        assert all(o[2] == 6 for o in gave_up)
        w.record(
            "2 a POST storm past six attempts: ops failed, delivery delivered",
            workflow=w.workflow()["status"],
            ops=gave_up,
        )

        w.set_gh(fail=None)
        w.tick(minutes=35)
        assert comments(w) == []  # a failed op is not retried by itself
        for op in w.call(ops_for_task, w.core, tid):
            w.call(GhIssueOutbox(w.core, w.config).retry, op["id"], by="mustafa")
        w.tick(minutes=5)
        assert len(comments(w)) == 2 and pump_quiet(w)
        assert [o[1] for o in ops(w, tid)] == ["succeeded", "succeeded"]
        check_clean(w)
        w.record(
            "3 GitHub back, ops retried by the operator: both sent once",
            comments=heads(w),
        )
        write_world_artifact(w, ARTIFACT, "5xx_storm")
    finally:
        w.stop()


def test_lost_answer_then_daemon_restart_posts_once(tmp_path, monkeypatch):
    """A comment POST lands at GitHub but the client times out; the daemon
    stops and starts while the op is `uncertain`. The op is reconciled
    against the issue's comments (adopted), never resent: one comment."""
    from switchboard.github_issues import api as issues_api

    monkeypatch.setattr(issues_api, "TIMEOUT_SECONDS", 1.0)
    w = IssuesWorld(tmp_path, monkeypatch, autopoll=True)
    w.start()
    try:
        a, seen = Agents(w), set()
        tid, _ = seed(w)
        w.set_gh(fail={"endpoint": "post", "mode": "timeout_after_post"})
        approve_plan(w, a, seen)
        w.tick(seconds=30)
        assert len(comments(w)) == 1  # it landed
        assert [o[1] for o in ops(w, tid)] == ["uncertain"], ops(w, tid)
        w.record("1 landed, answer lost: uncertain", ops=ops(w, tid))

        w.set_gh(fail=None)
        w.restart()
        assert [o[1] for o in ops(w, tid)][:1] == ["uncertain"]
        w.tick(minutes=5)
        # 031 Task 14: the restart retires the open Deliver workflow, and its
        # issue hears nothing of that (review finding: no "cancelled by the
        # operator" comment); the plan's comment is still posted once.
        posted = comments(w)
        assert len(posted) == 1 and "plan approved" in posted[0], posted
        final = ops(w, tid)
        assert [(o[0], o[1]) for o in final] == [
            ("plan_approved", "succeeded"),
        ] and final[0][4] is True  # fmt: skip
        check_clean(w)
        w.record("2 restart, reconciled: adopted, one comment", ops=final)
        write_world_artifact(w, ARTIFACT, "lost_answer_then_restart")
    finally:
        w.stop()
