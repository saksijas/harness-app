"""M4L Task 8: the write-back outbox (spec §6.2, §6.3, §11).

Failure modes, listed before the code (AGENTS.md):

(1) A milestone is written twice: a second pump, a re-derivation after a
    restart (a new LinearOutbox on the same DB), two pumps at once.
    Expected: `op_key` uniqueness (`ON CONFLICT DO NOTHING`), one comment in
    Linear, nothing new on later pumps.
(2) A lost `commentCreate` answer (Linear applied it, we read nothing).
    Expected: `uncertain`; the next pump reconciles by the deterministic
    `comment_id` (`comment_exists`) and adopts; never a blind re-create.
(3) A timeout before Linear applied the comment. Expected: `uncertain`;
    reconcile says absent; dispatched again with the SAME comment id; one
    comment.
(4) A crash with an op `attempted` (sent, result unknown). Expected:
    reconciled first; adopted when it is there (no mutation sent), sent
    again with the same id when it is not.
(5) An attachment created twice. Expected: a lost answer is reconciled by
    URL (adopted); a re-dispatch upserts (one attachment).
(6) States: a team without "In Review" -> `skipped` with the reason; an
    issue someone moved to Done -> `skipped` "already in Done", never moved
    back; an issue already "In Progress" -> `succeeded` adopted, no
    `issueUpdate`; the state name is matched casefolded.
(7) A Linear storm: six uncertain answers -> `failed` "gave up after 6
    attempts"; backoff 1, 2, 4, 8, 16 minutes is honoured (no request before
    `next_attempt_at`); the operator's `retry` resets the budget and it
    succeeds; `retry` of a non-failed op -> `LinearConflict`; of an unknown
    op -> `NotFound`.
(8) Auth errors, rate limits and outages in the middle of a pump. Expected:
    they propagate to the poller (it owns backoff) and leave every op in its
    committed state; the next pump reconciles the `attempted` one.
(9) A not-approved draft delivery moving the issue to In Review. Expected:
    attachment + comment, no `pr_opened` state op.
(10) A stopped delivery: cancelled after Linear heard of the approval -> one
    stopped comment; cancelled before approval -> no op at all.
(11) The comment text (agent-written) in events streamed to the browser.
    Expected: `linear.op` events carry op, kind, milestone, state, attempts
    and flags only.
(12) A definite refusal: Linear refuses a comment that is not there ->
    `failed` with the code; refuses it because the id exists -> adopted.
(13) `write_back: false` -> nothing derived, nothing sent.
(14) One bad op (an unusable recorded request) stops every other op.
    Expected: that op `failed`, the rest go.
(15) Wave-1 security ruling 1: a delivery stopped (cancelled or manual)
    while its `plan_approved` ops are still unsent posts "building now" or
    moves the issue to Started after the stop. Expected: those ops `skipped`
    with a reason, no Linear call for a pending one; only the stopped
    comment is sent. An op that may have been sent is still reconciled
    (adopted when there), never re-sent.
(16) Wave-1 security ruling 2: the comment id is taken by someone else's
    comment (`comment_exists` raises `LinearRejected("ID_TAKEN")` once the
    m4l-w1-fixes client lands). Expected: the op `failed` visibly with that
    code, never adopted. The tests read the id from the op's request, never
    recompute it (the id scheme changes in that branch).
"""

import asyncio
import json

import pytest

from switchboard.core.service import NotFound
from switchboard.linear import outbox as ob
from switchboard.linear.client import LinearAuthError, LinearUnavailable
from switchboard.linear.outbox import LinearConflict
from tests import workflow_fixtures

world = workflow_fixtures.world
outbox_world = workflow_fixtures.outbox_world


def kinds(ops):
    return [(o.kind, o.milestone, o.state) for o in ops]


# --- (1) once ----------------------------------------------------------------


async def test_plan_approved_is_written_once(outbox_world):
    w = outbox_world
    t = await w.delivery(at="approved")
    assert await w.pump() == 2
    heads = w.linear_fake.comment_heads(t.issue_id)
    assert heads == ["**Switchboard** · plan approved, building now"]
    assert w.linear_fake.state_of(t.issue_id) == "In Progress"
    op = w.op(t, "comment", "plan_approved")
    assert op.state == "succeeded" and op.attempts == 1
    assert op.receipt == {"comment_id": op.request["comment_id"]}
    assert await w.pump() == 0
    w.reopen()  # a new LinearOutbox on the same DB: derivation inserts nothing
    assert w.outbox.derive() == 0
    assert await w.pump() == 0 and len(w.linear_fake.comments_on(t.issue_id)) == 1
    assert w.linear_fake.mutations() == ["SbCommentCreate", "SbIssueUpdateState"]


async def test_concurrent_pumps_send_once(outbox_world):
    w = outbox_world
    t = await w.delivery(at="approved")
    done = await asyncio.gather(w.pump(), w.pump())
    assert sorted(done) == [0, 2]
    assert len(w.linear_fake.comments_on(t.issue_id)) == 1
    assert w.linear_fake.mutations().count("SbCommentCreate") == 1


# --- (2) (3) (4) reconcile before retry --------------------------------------


async def test_lost_comment_answer_is_adopted(outbox_world):
    w = outbox_world
    t = await w.delivery(at="approved")
    w.linear_fake.fail("SbCommentCreate", "lost")
    await w.pump()
    op = w.op(t, "comment", "plan_approved")
    assert op.state == "uncertain" and op.attempts == 1
    assert op.next_attempt_at is not None
    w.clock.tick(60)
    await w.pump()
    op = w.op(t, "comment", "plan_approved")
    assert op.state == "succeeded" and op.receipt["adopted"] is True
    assert op.attempts == 1  # reconciled, not sent again
    assert len(w.linear_fake.comments_on(t.issue_id)) == 1
    assert w.linear_fake.mutations().count("SbCommentCreate") == 1


async def test_timeout_before_apply_redispatches_same_id(outbox_world):
    w = outbox_world
    t = await w.delivery(at="approved", write_state=False)
    w.linear_fake.fail("SbCommentCreate", "timeout")
    await w.pump()
    assert w.op(t, "comment", "plan_approved").state == "uncertain"
    assert w.linear_fake.comments_on(t.issue_id) == []
    w.linear_fake.requests.clear()
    w.clock.tick(60)
    await w.pump()
    op = w.op(t, "comment", "plan_approved")
    assert w.linear_fake.requests == ["SbComment", "SbCommentCreate"]  # reconcile first
    assert op.state == "succeeded" and op.attempts == 2
    assert "adopted" not in op.receipt
    assert list(w.linear_fake.comments) == [op.request["comment_id"]]


@pytest.mark.parametrize("applied", [True, False])
async def test_crashed_attempt_reconciles_first(outbox_world, applied):
    w = outbox_world
    t = await w.delivery(at="approved", write_state=False)
    assert w.outbox.derive() == 1
    op = w.op(t, "comment", "plan_approved")
    w.set_op(op.id, state="attempted", attempts=1)  # the crash
    if applied:  # Linear got it before the daemon died
        w.linear_fake.comment(
            t.issue_id, op.request["body"], comment_id=op.request["comment_id"]
        )
    assert await w.pump() == 1
    op = w.op(t, "comment", "plan_approved")
    assert op.state == "succeeded"
    assert len(w.linear_fake.comments_on(t.issue_id)) == 1
    if applied:
        assert op.receipt["adopted"] is True and op.attempts == 1
        assert w.linear_fake.mutations() == []
    else:
        assert op.attempts == 2
        assert w.linear_fake.mutations() == ["SbCommentCreate"]


# --- (5) attachments ---------------------------------------------------------


async def test_attachment_is_idempotent(outbox_world):
    w = outbox_world
    t = await w.delivery(at="delivered", write_state=False)
    w.linear_fake.fail("SbAttachmentCreate", "lost")
    await w.pump()
    att = w.op(t, "attachment", "pr_opened")
    assert att.state == "uncertain"
    w.clock.tick(60)
    await w.pump()
    att = w.op(t, "attachment", "pr_opened")
    assert att.state == "succeeded" and att.receipt == {
        "url": att.request["url"],
        "adopted": True,
    }
    # Sent again anyway (a pending op is never reconciled): Linear upserts.
    w.set_op(att.id, state="pending")
    await w.pump()
    assert w.op(t, "attachment", "pr_opened").state == "succeeded"
    attachments = w.linear_fake.attachments_on(t.issue_id)
    assert len(attachments) == 1
    url, title, subtitle = attachments[0]
    # 031 Task 14: the history delivery's PR (workflow_fixtures.history_to)
    assert url == "https://github.com/octo/app/pull/1" and title.startswith("PR #1: ")
    assert subtitle == "Ready for review"


# --- (6) states --------------------------------------------------------------


async def test_states_move_forward_only(outbox_world):
    w = outbox_world
    t = await w.delivery(at="delivered")
    w.linear_fake.move(t.issue_id, "Done")
    await w.pump()
    for milestone in ("plan_approved", "pr_opened"):
        op = w.op(t, "state", milestone)
        assert (op.state, op.error) == ("skipped", "the issue is already in Done")
    assert w.linear_fake.state_of(t.issue_id) == "Done"
    assert "SbIssueUpdateState" not in w.linear_fake.mutations()
    assert w.op(t, "comment", "pr_opened").state == "succeeded"


async def test_missing_state_name_is_skipped(outbox_world):
    w = outbox_world
    t = await w.delivery(
        at="delivered",
        team="OPS",
        states=("Todo:unstarted", "Doing:started", "Done:completed"),
    )
    assert w.outbox.derive() == 5  # with the default state names
    w.set_linear(started_state="doing")  # later ops: matched casefolded
    await w.pump()
    op = w.op(t, "state", "plan_approved")
    assert (op.state, op.error) == (
        "skipped",
        "no state named 'In Progress' in the issue's team",
    )
    op = w.op(t, "state", "pr_opened")
    assert (op.state, op.error) == (
        "skipped",
        "no state named 'In Review' in the issue's team",
    )
    assert w.linear_fake.state_of(t.issue_id) == "Todo"
    t2 = await w.delivery(at="approved", team="OPS")
    await w.pump()
    op = w.op(t2, "state", "plan_approved")
    assert op.state == "succeeded" and op.receipt == {
        "state": "Doing",
        "type": "started",
    }
    assert w.linear_fake.state_of(t2.issue_id) == "Doing"


async def test_already_there_is_adopted_without_update(outbox_world):
    w = outbox_world
    t = await w.delivery(at="approved")
    w.linear_fake.move(t.issue_id, "In Progress")
    assert await w.pump() == 2
    op = w.op(t, "state", "plan_approved")
    assert op.state == "succeeded"
    assert op.receipt == {"state": "In Progress", "adopted": True}
    assert op.attempts == 0
    assert "SbIssueUpdateState" not in w.linear_fake.mutations()


async def test_state_op_reads_before_every_attempt(outbox_world):
    w = outbox_world
    t = await w.delivery(at="approved")
    w.linear_fake.fail("SbIssueUpdateState", "lost")
    await w.pump()
    assert w.op(t, "state", "plan_approved").state == "uncertain"
    w.clock.tick(60)
    await w.pump()  # the read shows the move landed: adopted, not sent again
    op = w.op(t, "state", "plan_approved")
    assert op.state == "succeeded" and op.receipt["adopted"] is True
    assert w.linear_fake.mutations().count("SbIssueUpdateState") == 1


# --- (7) bounded retries, backoff, operator retry ----------------------------


async def test_gives_up_after_six_and_retry_works(outbox_world):
    w = outbox_world
    t = await w.delivery(at="approved", write_state=False)
    w.linear_fake.fail("SbCommentCreate", "http500", times=6)
    for _ in range(7):
        await w.pump()
        w.clock.tick(1200)
    op = w.op(t, "comment", "plan_approved")
    assert op.state == "failed" and op.error.startswith("gave up after 6 attempts")
    assert op.attempts == 6
    assert w.linear_fake.mutations().count("SbCommentCreate") == 6
    assert w.linear_fake.comments_on(t.issue_id) == []
    again = w.outbox.retry(op.id, by="operator")
    assert (again.state, again.attempts, again.error) == ("pending", 0, None)
    assert await w.pump() == 1
    op = w.op(t, "comment", "plan_approved")
    assert op.state == "succeeded"
    assert len(w.linear_fake.comments_on(t.issue_id)) == 1
    retried = [e for e in w.op_events(t) if e.get("retried_by")]
    assert [e["retried_by"] for e in retried] == ["operator"]
    with pytest.raises(LinearConflict):
        w.outbox.retry(op.id, by="operator")
    with pytest.raises(NotFound):
        w.outbox.retry("lo_nope", by="operator")


async def test_backoff_is_honoured(outbox_world):
    w = outbox_world
    t = await w.delivery(at="approved", write_state=False)
    w.linear_fake.fail("SbCommentCreate", "http500", times=3)
    assert w.outbox.derive() == 1
    waits = []
    for _ in range(3):
        before = w.op(t, "comment", "plan_approved").attempts
        await w.pump()
        op = w.op(t, "comment", "plan_approved")
        assert op.state == "uncertain" and op.attempts == before + 1
        waits.append(w.minutes_until(op.next_attempt_at))
        w.linear_fake.requests.clear()
        w.clock.tick(30)  # not due yet: nothing is sent or read
        assert await w.pump() == 0 and w.linear_fake.requests == []
        w.clock.tick(waits[-1] * 60)
    assert waits == [1, 2, 4]
    assert ob.BACKOFF_MINUTES == (1, 2, 4, 8, 16) and ob.MAX_ATTEMPTS == 6


# --- (8) errors that belong to the poller ------------------------------------


async def test_auth_error_propagates_and_keeps_state(outbox_world):
    w = outbox_world
    t = await w.delivery(at="approved")
    w.linear_fake.fail("SbCommentCreate", "http401")
    with pytest.raises(LinearAuthError):
        await w.pump()
    op = w.op(t, "comment", "plan_approved")
    assert (op.state, op.attempts) == ("attempted", 1)  # committed before the call
    assert w.op(t, "state", "plan_approved").state == "pending"
    assert await w.pump() == 2  # reconciled (absent), sent again with the same id
    assert len(w.linear_fake.comments_on(t.issue_id)) == 1
    assert w.op(t, "comment", "plan_approved").attempts == 2


async def test_outage_on_a_read_propagates(outbox_world):
    w = outbox_world
    t = await w.delivery(at="approved")
    w.linear_fake.fail("SbCommentCreate", "lost")
    await w.pump()
    w.clock.tick(60)
    w.linear_fake.fail("SbComment", "http500")
    with pytest.raises(LinearUnavailable):
        await w.pump()
    op = w.op(t, "comment", "plan_approved")
    assert (op.state, op.attempts) == ("uncertain", 1)
    await w.pump()
    assert w.op(t, "comment", "plan_approved").state == "succeeded"
    assert len(w.linear_fake.comments_on(t.issue_id)) == 1


# --- (9) (10) which milestones -----------------------------------------------


async def test_not_approved_draft_has_no_state_op(outbox_world):
    w = outbox_world
    t = await w.delivery(at="delivered", not_approved=True)
    await w.pump()
    assert kinds(w.ops(t)) == [
        ("comment", "plan_approved", "succeeded"),
        ("state", "plan_approved", "succeeded"),
        ("attachment", "pr_opened", "succeeded"),
        ("comment", "pr_opened", "succeeded"),
    ]
    assert w.linear_fake.state_of(t.issue_id) == "In Progress"  # never In Review
    (att,) = w.linear_fake.attachments_on(t.issue_id)
    assert att[2].startswith("Draft — not approved")
    assert "not approved" in w.linear_fake.comments_on(t.issue_id)[-1]


async def test_stopped_only_after_approval(outbox_world):
    w = outbox_world
    early = await w.delivery(at="gate")
    await w.cancel(early)
    told = await w.delivery(at="approved", write_state=False)
    await w.pump()
    await w.cancel(told)
    await w.pump()
    assert w.ops(early) == []
    assert kinds(w.ops(told)) == [
        ("comment", "plan_approved", "succeeded"),
        ("comment", "stopped", "succeeded"),
    ]
    assert w.linear_fake.comment_heads(told.issue_id)[-1] == (
        "**Switchboard** · delivery stopped: cancelled by the operator."
    )
    assert w.linear_fake.comments_on(early.issue_id) == []
    assert w.outbox.derive() == 0


# --- (11) events -------------------------------------------------------------


async def test_events_never_carry_comment_text(outbox_world):
    w = outbox_world
    t = await w.delivery(at="delivered")
    w.linear_fake.fail("SbCommentCreate", "lost")
    await w.pump()
    w.clock.tick(60)
    await w.pump()
    events = w.op_events(t)
    assert {e["state"] for e in events} >= {"pending", "attempted", "uncertain"}
    allowed = {"op", "kind", "milestone", "state", "attempts", "adopted", "at"}
    allowed |= {"retried_by"}
    raw = [
        r[0]
        for r in w.core.conn.execute(
            "SELECT data_json FROM events WHERE kind = 'linear.op'"
        )
    ]
    for e in events:
        assert set(e) <= allowed | {"kind"}
    bodies = [o.request.get("body") for o in w.ops(t) if o.kind == "comment"]
    for text in raw:
        assert "Switchboard" not in text and "github.com" not in text
        for body in bodies:
            assert body not in text


# --- (12) definite refusals --------------------------------------------------


async def test_refused_comment_fails_with_the_code(outbox_world):
    w = outbox_world
    t = await w.delivery(at="approved", write_state=False)
    w.linear_fake.fail("SbCommentCreate", "rejected", code="INVALID_INPUT")
    assert await w.pump() == 1
    op = w.op(t, "comment", "plan_approved")
    assert (op.state, op.error) == ("failed", "Linear refused it (INVALID_INPUT)")


async def test_refused_because_the_id_exists_is_adopted(outbox_world):
    w = outbox_world
    t = await w.delivery(at="approved", write_state=False)
    w.outbox.derive()
    op = w.op(t, "comment", "plan_approved")
    w.linear_fake.comment(t.issue_id, "x", comment_id=op.request["comment_id"])
    await w.pump()  # pending: sent; Linear refuses the duplicate id
    op = w.op(t, "comment", "plan_approved")
    assert op.state == "succeeded" and op.receipt["adopted"] is True
    assert len(w.linear_fake.comments_on(t.issue_id)) == 1


# --- (13) (14) ---------------------------------------------------------------


async def test_write_back_off_sends_nothing(outbox_world):
    w = outbox_world
    t = await w.delivery(at="approved")
    w.set_linear(write_back=False)
    assert await w.pump() == 0
    assert w.ops(t) == [] and w.linear_fake.requests == []


async def test_a_bad_op_does_not_block_the_others(outbox_world):
    w = outbox_world
    t = await w.delivery(at="approved")
    w.outbox.derive()
    op = w.op(t, "comment", "plan_approved")
    w.set_op(op.id, request={**op.request, "comment_id": "not-a-uuid"})
    assert await w.pump() == 2
    op = w.op(t, "comment", "plan_approved")
    assert (op.state, op.error) == ("failed", "the recorded request is not usable")
    assert w.op(t, "state", "plan_approved").state == "succeeded"
    assert w.linear_fake.comments_on(t.issue_id) == []


async def test_reads_rows(outbox_world):
    w = outbox_world
    t = await w.delivery(at="approved")
    await w.pump()
    rows = ob.ops_for_task(w.core, t.task_id)
    assert [(r.kind, r.milestone) for r in rows] == [
        ("comment", "plan_approved"),
        ("state", "plan_approved"),
    ]
    assert ob.get_op(w.core, rows[0].id) == rows[0]
    assert rows[1].request == {
        "issue_id": t.issue_id,
        "target": "started",
        "state_name": "In Progress",
    }
    with pytest.raises(NotFound):
        ob.get_op(w.core, "lo_nope")
    assert json.loads(json.dumps(rows[0].receipt)) == rows[0].receipt


# --- (15) a stopped delivery sends nothing it had not sent -------------------


async def test_unsent_ops_are_skipped_once_the_delivery_stops(outbox_world):
    w = outbox_world
    t = await w.delivery(at="approved")
    w.linear_fake.fail("SbCommentCreate", "lost")  # the comment may be there
    assert w.outbox.derive() == 2
    comment = w.op(t, "comment", "plan_approved")
    await w.cancel(t)
    w.set_op(comment.id, state="uncertain", attempts=1)
    w.linear_fake.clear_faults()
    w.linear_fake.comment(t.issue_id, "x", comment_id=comment.request["comment_id"])
    w.linear_fake.requests.clear()
    await w.pump()
    # M4L final fixes (16), deliberate: "stopped" is derived once the plan
    # comment is known to be in Linear (adopted here), so on the next pump.
    await w.pump()
    state = w.op(t, "state", "plan_approved")
    assert (state.state, state.error, state.attempts) == (
        "skipped",
        "the delivery stopped before this was sent",
        0,
    )
    comment = w.op(t, "comment", "plan_approved")
    assert comment.state == "succeeded" and comment.receipt["adopted"] is True
    assert w.op(t, "comment", "stopped").state == "succeeded"
    assert "SbIssueState" not in w.linear_fake.requests  # pending: no call at all
    assert w.linear_fake.mutations() == ["SbCommentCreate"]  # the stopped comment only
    assert w.linear_fake.state_of(t.issue_id) == "Todo"


@pytest.mark.parametrize("status", ["cancelled", "manual"])
async def test_stopped_before_sending_skips_building_now(outbox_world, status):
    w = outbox_world
    t = await w.delivery(at="approved")
    assert w.outbox.derive() == 2  # journaled, not sent
    if status == "cancelled":
        await w.cancel(t)
    else:
        with w.core.tx():
            w.core.conn.execute(
                "UPDATE workflows SET status = 'manual' WHERE id = ?", (t.wf_id,)
            )
    await w.pump()
    await w.pump()
    # M4L final fixes (16), deliberate (spec U13): Linear never heard the
    # delivery started, so no "stopped" comment either.
    assert kinds(w.ops(t)) == [
        ("comment", "plan_approved", "skipped"),
        ("state", "plan_approved", "skipped"),
    ]
    assert w.linear_fake.comment_heads(t.issue_id) == []
    assert w.linear_fake.state_of(t.issue_id) == "Todo"


async def test_a_stopped_uncertain_op_not_in_linear_is_not_resent(outbox_world):
    w = outbox_world
    t = await w.delivery(at="approved", write_state=False)
    w.linear_fake.fail("SbCommentCreate", "timeout")  # not applied
    await w.pump()
    assert w.op(t, "comment", "plan_approved").state == "uncertain"
    await w.cancel(t)
    w.clock.tick(60)
    await w.pump()
    op = w.op(t, "comment", "plan_approved")
    assert (op.state, op.error) == (
        "skipped",
        "the delivery stopped before this was sent",
    )
    await w.pump()
    # M4L final fixes (16), deliberate: the plan comment never reached
    # Linear, so no "stopped" comment (spec U13).
    assert w.linear_fake.comment_heads(t.issue_id) == []


# --- (16) a comment id taken by someone else ------------------------------------


async def test_id_taken_on_reconcile_fails_visibly(outbox_world, monkeypatch):
    from switchboard.linear.client import LinearClient, LinearRejected

    async def taken(self, comment_id):
        raise LinearRejected("ID_TAKEN")

    w = outbox_world
    t = await w.delivery(at="approved", write_state=False)
    w.linear_fake.fail("SbCommentCreate", "lost")
    await w.pump()
    monkeypatch.setattr(LinearClient, "comment_exists", taken)
    w.clock.tick(60)
    await w.pump()
    op = w.op(t, "comment", "plan_approved")
    assert (op.state, op.error) == ("failed", "Linear refused it (ID_TAKEN)")
    assert op.receipt is None


async def test_id_taken_on_create_fails_visibly(outbox_world, monkeypatch):
    from switchboard.linear.client import LinearClient, LinearRejected

    async def taken(self, comment_id):
        raise LinearRejected("ID_TAKEN")

    w = outbox_world
    t = await w.delivery(at="approved", write_state=False)
    w.outbox.derive()
    op = w.op(t, "comment", "plan_approved")
    w.linear_fake.comment(t.issue_id, "not ours", comment_id=op.request["comment_id"])
    monkeypatch.setattr(LinearClient, "comment_exists", taken)
    await w.pump()  # Linear refuses the duplicate id; the lookup says not ours
    op = w.op(t, "comment", "plan_approved")
    assert (op.state, op.error) == ("failed", "Linear refused it (ID_TAKEN)")
    assert op.receipt is None


# M4L final fixes (3): the delivery is cancelled while the state op reads
# the issue (the await before the send). Failure mode: the move to Started
# is sent after the cancel. Expected: the op is skipped, no state change.
async def test_final_cancel_during_the_state_read_sends_nothing(
    outbox_world, monkeypatch
):
    from switchboard.linear.client import LinearClient

    w = outbox_world
    t = await w.delivery(at="approved")
    real = LinearClient.issue_state

    async def racing(self, issue_id):
        got = await real(self, issue_id)
        with w.core.tx():
            w.core.conn.execute(
                "UPDATE workflows SET status = 'cancelled' WHERE id = ?", (t.wf_id,)
            )
        return got

    monkeypatch.setattr(LinearClient, "issue_state", racing)
    before = w.linear_fake.state_of(t.issue_id)
    await w.pump()
    op = w.op(t, "state", "plan_approved")
    assert (op.state, op.error, op.attempts) == (
        "skipped",
        "the delivery stopped before this was sent",
        0,
    )
    assert w.linear_fake.state_of(t.issue_id) == before
    assert "SbIssueUpdateState" not in w.linear_fake.mutations()


# M4L final fixes (16), spec U13: "stopped" is written only after an earlier
# write-back reached Linear (a succeeded plan op). Failure mode: a "delivery
# stopped" comment on an issue Linear was never told had started.
async def test_final_stopped_needs_a_succeeded_plan_op(outbox_world):
    w = outbox_world
    t = await w.delivery(at="approved", write_state=False)
    w.linear_fake.fail("SbCommentCreate", "rejected", code="INVALID_INPUT")
    await w.pump()
    assert w.op(t, "comment", "plan_approved").state == "failed"
    await w.cancel(t)
    await w.pump()
    assert kinds(w.ops(t)) == [("comment", "plan_approved", "failed")]
    assert w.linear_fake.comments_on(t.issue_id) == []
    assert w.outbox.derive() == 0


# M4L final fixes (6): one op's unexpected error (a bug, an oversized
# answer) fails that op with a redacted reason; the pump goes on. Auth,
# rate-limit and outage errors still propagate (tests above).
async def test_final_an_unexpected_error_fails_only_that_op(outbox_world, monkeypatch):
    from switchboard.linear.client import LinearClient

    w = outbox_world
    t = await w.delivery(at="approved")

    async def boom(self, team_id):
        raise RuntimeError("secret detail lin_api_" + "X" * 30)

    monkeypatch.setattr(LinearClient, "team_states", boom)
    assert await w.pump() == 2
    op = w.op(t, "state", "plan_approved")
    assert (op.state, op.error) == (
        "failed",
        "Switchboard could not send it (an internal error: RuntimeError)",
    )
    assert w.op(t, "comment", "plan_approved").state == "succeeded"


async def test_final_an_oversized_answer_fails_only_that_op(outbox_world):
    w = outbox_world
    t = await w.delivery(at="approved")
    w.linear_fake.fail("SbTeamStates", "huge")
    assert await w.pump() == 2
    op = w.op(t, "state", "plan_approved")
    assert (op.state, op.error) == (
        "failed",
        "Linear's answer was larger than Switchboard reads",
    )
    assert w.op(t, "comment", "plan_approved").state == "succeeded"
