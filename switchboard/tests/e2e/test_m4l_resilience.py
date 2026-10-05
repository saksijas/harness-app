"""M4L scenario 4: resilience (plan Task 14; spec U4, U14, U15, §6.3).

One world, two Linear deliveries, Linear misbehaving at every boundary:

(a) a rate limit (reset T+300 s) on discovery: no Linear request until the
    clock passes the reset, the cursor unchanged, then the issue admitted;
(b) three outages (HTTP 500) in a row back off 60, 120, 240 s; one good poll
    resets the count;
(c) HTTP 500 to every mutation while the delivery runs to `delivered`: M4
    never waits for Linear (delivered, task done), the ops are left
    uncertain; faults cleared, the clock advanced: every op reconciled
    first (nothing was applied) and sent once, no duplicate comment;
(e) the team has no "In Review" (renamed "Code Review"): the review op is
    skipped with the reason, and doctor's `linear mapping` names it;
second delivery:
(g) a teammate's comment already carries the plan comment's id (wave-1 I4):
    the op fails visibly with ID_TAKEN, is never adopted, and stays failed
    after a retry;
(f) the issue was moved to Done before the PR: the review op is skipped
    ("already in Done"), the row detached;
(d) the PR comment fails six times: `failed` after the sixth attempt, the
    operator's `POST /api/linear/ops/{id}/retry` sends it once.

Failure modes: polling through a rate limit or an outage; the cursor moving
past issues a failed poll never saw; M4's delivery waiting on Linear; a
blind resend after an uncertain answer (a duplicate comment); a state move
backwards or out of Done; adopting someone else's comment; an op retried
forever or never.
"""

import os
from datetime import datetime, timedelta

from switchboard.doctor import linear_checks
from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.m4l_harness import (
    KEY,
    LinearWorld,
    answer_gate,
    assert_no_key,
    build,
    op_rows,
    plan_to_gate,
    recorded_texts,
    review,
    wait_status,
)

ART = "m4l_resilience"
MUTATIONS = ("SbCommentCreate", "SbIssueUpdateState", "SbAttachmentCreate")


def _ms(w: LinearWorld, seconds: int) -> int:
    return int((w.clock.now + timedelta(seconds=seconds)).timestamp() * 1000)


def _status(w: LinearWorld) -> dict:
    r = w.api("GET", "/api/linear")
    assert r.status_code == 200, r.text
    return r.json()


def _backoff_s(w: LinearWorld) -> int | None:
    until = _status(w)["backoff_until"]
    if until is None:
        return None
    return int((datetime.fromisoformat(until) - w.clock.now).total_seconds())


def _ops(w: LinearWorld) -> list[list]:
    rows = op_rows(w)
    return [[o["kind"], o["milestone"], o["state"], o["attempts"], o["error"]]
            for o in rows]  # fmt: skip


def _cursor(w: LinearWorld) -> str | None:
    return w.call(w.core.get_kv, "linear.cursor")


def _deliver(w: LinearWorld, seen: set[str]) -> None:
    build(w, seen)
    review(w, seen)
    wait_status(w, "delivered")


def test_m4l_resilience(tmp_path, monkeypatch):
    w = LinearWorld(tmp_path, monkeypatch)
    w.linear_fake.rename_state("ENG", "In Review", "Code Review")  # (e)
    w.start()
    try:
        # (a) A rate limit on discovery, reset in 300 s.
        one = w.issue("Refuse queueing a locked task")
        w.linear_fake.fail("SbDiscover", "ratelimited", reset_ms=_ms(w, 300))
        w.poll()
        assert w.linear_rows() == [] and _cursor(w) is None
        assert _backoff_s(w) == 300
        seen_requests = len(w.linear_fake.requests)
        for _ in range(2):
            w.clock.advance(timedelta(seconds=100))
            w.poll(force=False)
        assert len(w.linear_fake.requests) == seen_requests  # nothing sent meanwhile
        assert _cursor(w) is None
        w.checkpoint("a1 rate limited: no request until the reset")
        w.clock.advance(timedelta(seconds=101))  # T+301 s
        w.poll(force=False)
        assert [r[1] for r in w.linear_rows()] == ["admitted"]
        assert _cursor(w) is not None and _backoff_s(w) is None
        w.checkpoint("a2 after the reset: admitted, the cursor moved")

        # (b) Three outages in a row: 60, 120, 240 s; one success resets.
        w.linear_fake.fail("SbViewer", "http500", times=3)
        cursor = _cursor(w)
        backoffs = []
        for _ in range(3):
            w.poll()
            backoffs.append(_backoff_s(w))
        assert backoffs == [60, 120, 240]
        assert _cursor(w) == cursor
        assert w.call(w.linear.status).failures == 3
        w.poll()
        assert _backoff_s(w) is None and w.call(w.linear.status).failures == 0
        w.checkpoint("b outages back off 60/120/240 s; a success resets")

        # (c) Every mutation fails (HTTP 500) while the delivery runs.
        for op in MUTATIONS:
            w.linear_fake.fail(op, "http500", times=100)
        seen: set[str] = set()
        answer_gate(w, plan_to_gate(w, seen))
        w.pump()
        _deliver(w, seen)
        w.pump()
        task1 = w.workflow()["task_id"]
        assert w.call(w.core.get_task, task1).status == "done"
        no_review = "no state named 'In Review' in the issue's team"
        assert [o[:3] for o in _ops(w)] == [
            ["comment", "plan_approved", "uncertain"],
            ["state", "plan_approved", "uncertain"],
            ["attachment", "pr_opened", "uncertain"],
            ["comment", "pr_opened", "uncertain"],
            ["state", "pr_opened", "skipped"],  # (e)
        ]
        assert _ops(w)[4][4] == no_review
        assert (
            w.linear_fake.comments_on(one.id) == []
            and w.linear_fake.state_of(one.id) == "Todo"
        )
        w.checkpoint("c1 delivered while Linear refused every write")

        w.linear_fake.clear_faults()
        w.clock.advance(timedelta(minutes=2))
        w.pump()
        pr1 = w.prs()[0]
        assert [o[2] for o in _ops(w)] == ["succeeded"] * 4 + ["skipped"]
        assert w.linear_fake.comment_heads(one.id) == [
            "**Switchboard** · plan approved, building now",
            f"**Switchboard** · pull request opened: {pr1['url']}",
        ]
        assert w.linear_fake.state_of(one.id) == "In Progress"
        assert len(w.linear_fake.attachments_on(one.id)) == 1
        w.pump()  # nothing more
        assert len(w.linear_fake.comments_on(one.id)) == 2
        w.checkpoint("c2 faults cleared: every op once, no duplicate")

        # (e) doctor names the missing state, through the same fake.
        checks = {
            c.name: c
            for c in linear_checks(
                w.config,
                {},
                daemon_uid=os.getuid(),
                transport=w.linear_fake.transport(),
            )
        }
        mapping = checks["linear mapping"]
        assert not mapping.ok
        assert mapping.detail == "app: team ENG has no state 'In Review'"
        w.linear_fake.rename_state("ENG", "Code Review", "In Review")
        # (the key line's fingerprint is left out of the artifact)
        w.checkpoint(
            "e doctor names the missing state",
            doctor=[[c.name, c.ok] for c in checks.values()],
            mapping=mapping.detail,
        )

        # Second delivery.
        two = w.issue("Speed up the inbox")
        w.poll()
        w.wf_id = None
        gate = plan_to_gate(w, seen)
        answer_gate(w, gate)
        task2 = w.workflow()["task_id"]
        # (g) Someone else's comment already has the plan comment's id.
        w.call(w.linear.outbox.derive)
        plan_op = op_rows(w)[5]
        assert [plan_op["kind"], plan_op["milestone"]] == ["comment", "plan_approved"]
        w.linear_fake.comment(
            two.id, "squatting", by="ana", comment_id=plan_op["request"]["comment_id"]
        )
        w.pump()
        taken = "Linear refused it (ID_TAKEN)"
        assert [o[2:] for o in _ops(w)[5:]] == [
            ["failed", 1, taken],
            ["succeeded", 1, None],
        ]
        r = w.api("POST", f"/api/linear/ops/{plan_op['id']}/retry")
        assert r.status_code == 200 and r.json()["state"] == "pending", r.text
        w.pump()
        assert _ops(w)[5][2:] == ["failed", 1, taken]
        detail = w.api("GET", f"/api/tasks/{task2}").json()["linear"]
        first = detail["ops"][0]
        assert [first["kind"], first["state"], first["error"], first["adopted"]] == [
            "comment",
            "failed",
            taken,
            False,
        ]
        assert w.linear_fake.comment_heads(two.id) == ["squatting"]
        assert w.linear_fake.state_of(two.id) == "In Progress"
        w.checkpoint("g a teammate's comment under our id: failed, ID_TAKEN")

        # (f) Done before the PR; (d) the PR comment fails six times.
        w.linear_fake.move(two.id, "Done", by="ana")
        w.poll()
        row = next(r for r in w.linear_rows() if r[0] == two.identifier)
        assert row[6] == "moved to Done in Linear"
        w.linear_fake.fail("SbCommentCreate", "http500", times=6)
        _deliver(w, seen)
        w.pump()
        for minutes in (1, 2, 4, 8, 16):
            w.clock.advance(timedelta(minutes=minutes))
            w.pump()
        ops2 = _ops(w)[7:]
        assert [o[:3] for o in ops2] == [
            ["attachment", "pr_opened", "succeeded"],
            ["comment", "pr_opened", "uncertain"],
            ["state", "pr_opened", "skipped"],
        ]
        assert ops2[1][3] == 6
        assert ops2[2][4] == "the issue is already in Done"
        w.clock.advance(timedelta(minutes=16))
        w.pump()
        failed = op_rows(w)[8]
        assert failed["state"] == "failed"
        assert failed["error"].startswith("gave up after 6 attempts")
        assert w.linear_fake.comment_heads(two.id) == ["squatting"]
        w.checkpoint("d1 six failures: the PR comment failed")
        r = w.api("POST", f"/api/linear/ops/{failed['id']}/retry")
        assert r.status_code == 200, r.text
        w.pump()
        pr2 = w.prs()[1]
        assert op_rows(w)[8]["state"] == "succeeded"
        assert w.linear_fake.comment_heads(two.id) == [
            "squatting",
            f"**Switchboard** · pull request opened: {pr2['url']}",
        ]
        assert w.linear_fake.state_of(two.id) == "Done"
        r = w.api("POST", f"/api/linear/ops/{failed['id']}/retry")
        assert r.status_code == 409, r.text  # only a failed op is retried
        w.checkpoint("d2 retried by the operator: sent once")
        assert_no_key(recorded_texts(w), KEY)
        write_world_artifact(w, ART, "resilience")
    finally:
        w.stop()
