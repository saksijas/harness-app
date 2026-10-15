"""P2b Task 7: the outbox posts each GitHub issue comment exactly once.

Ways it can fail, written down before the code (each is pinned below):
1. a duplicate comment: a lost POST answer, a restart while `attempted`, a
   re-derivation (`test_lost_answer_and_restart_post_once`);
2. a comment before the plan is approved, or one for a milestone twice
   (`test_plan_and_pr_comments_once_each`);
3. a "stopped" comment for a delivery GitHub never heard of, or a plan comment
   sent after the stop (`test_cancel_after_approval_says_stopped`);
4. someone else's comment carrying our marker is adopted as ours
   (`test_foreign_marker_fails_the_op`);
5. a failing POST is retried forever, or the operator's retry resends blind
   (`test_six_failures_then_retry`);
6. `write_back: false` still writes (`test_write_back_off_writes_nothing`);
7. a PR comment promises "closes when merged" about a branch that is not the
   default (`test_base_other_than_default_says_no_auto_close`);
8. any other GitHub write: the fake's `forbidden` list stays empty everywhere.

Each scenario is one world of `artifacts/p2b_writeback.e2e.json`.
"""

import asyncio

import pytest

from switchboard.core.github import github_auth, run_cmd
from switchboard.github_issues import api as issues_api
from switchboard.github_issues import writeback
from switchboard.github_issues.api import IssuesApi
from switchboard.github_issues.outbox import (
    GhIssueConflict,
    GhIssueOutbox,
    ops_for_task,
)
from switchboard.prwatch.gh_reads import RateLimited, ReadError
from switchboard.workflow import intake
from tests.e2e import m4_harness
from tests.e2e.m4_harness import Agents, write_world_artifact
from tests.e2e.p2b_harness import SLUG, IssuesWorld

ARTIFACT = "p2b_writeback"
NUMBER = 7
KEY = f"{SLUG}#{NUMBER}"


def seed(w: IssuesWorld, number: int = NUMBER) -> tuple[str, str]:
    """The fake's issue, an admitted `github_issue` delivery (started) and the
    `gh_issues` row Task 6's poller would have written; (task id, node id)."""
    node = w.set_issue(SLUG, number, title="Queue answers 409")["node_id"]

    async def go():
        brief = intake.Brief(
            source="github_issue",
            external_ref=node,
            title="Queue answers 409",
            request="Make POST /queue answer 409 for a locked task.",
            transcript=(),
            repo="app",
            captured_at=w.clock().isoformat(timespec="seconds"),
            external_label=f"{SLUG}#{number}",
        )
        return await intake.admit_delivery(
            w.engine, brief, personas=intake.DeliveryPersonas(),
            admitted_by="operator", via="api", start=True,
        )  # fmt: skip

    tid = w._admitted(w.call(go))

    def insert() -> None:
        with w.core.tx():
            w.core.conn.execute(
                "INSERT INTO gh_issues (node_id, repo, slug, number, url, title,"
                " state, assigned_to_operator, labelled, intake, task_id,"
                " gh_updated_at, first_seen_at, updated_at) VALUES (?, 'app', ?, ?,"
                " ?, 'Queue answers 409', 'open', 1, 1, 'started', ?, ?, ?, ?)",
                (node, SLUG, number, f"https://github.com/{SLUG}/issues/{number}",
                 tid, w.core.now(), w.core.now(), w.core.now()),
            )  # fmt: skip

    w.call(insert)
    w.set_gh(issues_write=True)
    return tid, node


def approve_plan(w: IssuesWorld, a: Agents, seen: set[str]) -> dict:
    _, prun = m4_harness.open_run(w, "plan", seen)
    a.plan(prun, criteria=["POST /queue answers 409"],
           summary="Make POST /queue answer 409 for a locked task.")  # fmt: skip
    a.finish(prun)
    gate = w.wait(w.question, "the plan gate")
    r = w.answer(gate["id"], {"action": "approve"})
    assert r.status_code == 200, r.text
    return gate


def deliver(w: IssuesWorld, a: Agents, seen: set[str]) -> None:
    _, brun = m4_harness.open_run(w, "build", seen)
    m4_harness.commit_build(a, brun)
    a.finish(brun)
    _, rrun = m4_harness.open_run(w, "review", seen)
    a.review(rrun, verdict="approved")
    a.finish(rrun)
    w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
    w.settle()


def comments(w: IssuesWorld) -> list[str]:
    return [c["body"] for c in w.gh_state()["issues"][KEY]["comments"]]


def heads(w: IssuesWorld) -> list[str]:
    return [b.split("\n")[0] for b in comments(w)]


def ops(w: IssuesWorld, tid: str) -> list[list]:
    rows = w.call(ops_for_task, w.core, tid)
    return [[o["milestone"], o["state"], o["attempts"], o["error"],
             bool((o["receipt"] or {}).get("adopted"))] for o in rows]  # fmt: skip


def marker_of(node: str, milestone: str) -> str:
    return writeback.marker(writeback.op_key(node, milestone))


def check_clean(w: IssuesWorld) -> None:
    """Every comment ends in its own marker; no other GitHub write happened."""
    assert w.gh_state().get("forbidden", []) == []
    for body in comments(w):
        assert body.split("\n")[-1].startswith("<!-- switchboard:op comment:")


def test_plan_and_pr_comments_once_each(tmp_path, monkeypatch):
    w = IssuesWorld(tmp_path, monkeypatch)
    w.start()
    try:
        a, seen = Agents(w), set()
        tid, node = seed(w)
        assert w.issues_pump() == 0
        assert comments(w) == []
        w.record("1 admitted, plan not approved: nothing written", ops=ops(w, tid))

        approve_plan(w, a, seen)
        assert w.issues_pump() == 1
        assert w.issues_pump() == 0  # re-derivation and a second pass add nothing
        (plan,) = comments(w)
        assert "/app/tasks/" not in plan  # P2b Final (R28): link is opt-in
        assert plan.split("\n")[0] == "**Switchboard** · plan approved, building now"
        assert plan.split("\n")[-1] == marker_of(node, "plan_approved")
        w.record("2 plan approved: one comment with its marker", ops=ops(w, tid),
                 comments=comments(w))  # fmt: skip

        deliver(w, a, seen)
        assert w.issues_pump() == 1
        assert w.issues_pump() == 0
        assert len(comments(w)) == 2
        pr = comments(w)[1]
        assert "this issue closes when it is merged" in pr
        assert pr.split("\n")[-1] == marker_of(node, "pr_opened")
        w.record("3 PR opened: one more comment", ops=ops(w, tid),
                 comments=comments(w))  # fmt: skip
        assert [o[1] for o in ops(w, tid)] == ["succeeded", "succeeded"]
        check_clean(w)
        write_world_artifact(w, ARTIFACT, "plan_and_pr")
    finally:
        w.stop()


def test_cancel_after_approval_says_stopped(tmp_path, monkeypatch):
    w = IssuesWorld(tmp_path, monkeypatch)
    w.start()
    try:
        a, seen = Agents(w), set()
        tid, node = seed(w)
        approve_plan(w, a, seen)
        w.issues_pump()
        assert len(comments(w)) == 1
        r = w.api("POST", f"/api/tasks/{tid}/close", json={"status": "cancelled"})
        assert r.status_code == 200, r.text
        w.settle()
        assert w.issues_pump() == 1
        assert w.issues_pump() == 0
        assert heads(w) == [
            "**Switchboard** · plan approved, building now",
            "**Switchboard** · delivery stopped; no pull request will follow.",
        ]
        assert comments(w)[1].split("\n")[-1] == marker_of(node, "stopped")
        w.record("1 cancelled after approval: one stopped comment", ops=ops(w, tid),
                 comments=comments(w))  # fmt: skip
        check_clean(w)
        write_world_artifact(w, ARTIFACT, "cancel_after_approval")
    finally:
        w.stop()


def test_cancelled_before_plan_comment_sends_nothing(tmp_path, monkeypatch):
    w = IssuesWorld(tmp_path, monkeypatch)
    w.start()
    try:
        a, seen = Agents(w), set()
        tid, _ = seed(w)
        approve_plan(w, a, seen)
        w.set_gh(fail={"endpoint": "post", "mode": "error"})
        w.issues_pump()  # the plan comment's POST failed: uncertain
        r = w.api("POST", f"/api/tasks/{tid}/close", json={"status": "cancelled"})
        assert r.status_code == 200, r.text
        w.settle()
        w.set_gh(fail=None)
        w.advance(1)
        w.issues_pump()
        w.issues_pump()
        assert comments(w) == []
        assert [o[:2] for o in ops(w, tid)] == [
            ["plan_approved", "skipped"],
            ["stopped", "skipped"],
        ]
        w.record("1 stopped while the plan comment was unsent: both skipped",
                 ops=ops(w, tid))  # fmt: skip
        check_clean(w)
        write_world_artifact(w, ARTIFACT, "stopped_before_sent")
    finally:
        w.stop()


def test_lost_answer_and_restart_post_once(tmp_path, monkeypatch):
    monkeypatch.setattr(issues_api, "TIMEOUT_SECONDS", 1.0)
    w = IssuesWorld(tmp_path, monkeypatch)
    w.start()
    try:
        a, seen = Agents(w), set()
        tid, _ = seed(w)
        approve_plan(w, a, seen)

        # The POST lands but its answer is lost: uncertain, then adopted.
        w.set_gh(fail={"endpoint": "post", "mode": "timeout_after_post"})
        assert w.issues_pump() == 0
        assert ops(w, tid) == [["plan_approved", "uncertain", 1,
                                "outcome unknown (timeout)", False]]  # fmt: skip
        assert len(comments(w)) == 1
        w.set_gh(fail=None)
        assert w.issues_pump() == 0  # backoff: not due yet
        w.advance(1)
        assert w.issues_pump() == 1
        assert w.issues_pump() == 0
        assert len(comments(w)) == 1
        assert ops(w, tid)[0][1:] == ["succeeded", 1, None, True]
        w.record("1 lost answer: adopted, one comment", ops=ops(w, tid),
                 comments=comments(w))  # fmt: skip

        # The PR comment lands, then the daemon dies before it journals the
        # answer: the op is `attempted` after the restart; it is adopted too.
        deliver(w, a, seen)
        w.set_gh(fail={"endpoint": "post", "mode": "timeout_after_post"})
        w.issues_pump()
        w.set_gh(fail=None)
        w.call(lambda: w.core.conn.execute(
            "UPDATE gh_issue_ops SET state = 'attempted', next_attempt_at = NULL"
            " WHERE milestone = 'pr_opened'"))  # fmt: skip
        w.restart()
        assert len(comments(w)) == 2
        assert w.issues_pump() == 1
        assert w.issues_pump() == 0
        assert len(comments(w)) == 2
        assert [o[1] for o in ops(w, tid)] == ["succeeded", "succeeded"]
        assert ops(w, tid)[1][4] is True
        w.record("2 restart while attempted: adopted, still one each",
                 ops=ops(w, tid), comments=comments(w))  # fmt: skip
        check_clean(w)
        write_world_artifact(w, ARTIFACT, "lost_answer_and_restart")
    finally:
        w.stop()


def test_foreign_marker_fails_the_op(tmp_path, monkeypatch):
    w = IssuesWorld(tmp_path, monkeypatch)
    w.start()
    try:
        a, seen = Agents(w), set()
        tid, node = seed(w)
        approve_plan(w, a, seen)
        w.set_gh(fail={"endpoint": "post", "mode": "error"})
        w.issues_pump()
        assert ops(w, tid)[0][1] == "uncertain"
        w.set_gh(fail=None)
        # A stranger copies our marker; a marker that is not the last line does
        # not count for the author's own comment either.
        w.add_comment(SLUG, NUMBER, login="mallory",
                      body="hi\n\n" + marker_of(node, "plan_approved"))  # fmt: skip
        w.advance(1)
        w.issues_pump()
        assert ops(w, tid) == [["plan_approved", "failed", 1,
                                "marker on a foreign comment", False]]  # fmt: skip
        assert len(comments(w)) == 1  # nothing of ours was posted
        w.record("1 foreign marker: failed, nothing posted", ops=ops(w, tid))

        # The operator saw it and retries: reconciled first, the foreign
        # comment is not ours, a fresh comment is posted; a second retry of the
        # same kind of failure keeps the allowance.
        op = w.call(ops_for_task, w.core, tid)[0]
        retried = w.call(GhIssueOutbox(w.core, w.config).retry, op["id"], by="me")
        assert retried["state"] == "uncertain"
        assert (
            retried["receipt"]["allow_foreign"] and retried["receipt"]["foreign_marker"]
        )
        assert w.issues_pump() == 1
        assert len(comments(w)) == 2
        assert comments(w)[1].split("\n")[-1] == marker_of(node, "plan_approved")
        assert ops(w, tid) == [["plan_approved", "succeeded", 1, None, False]]
        w.record("2 retry with the allowance: reconciled, a fresh comment",
                 ops=ops(w, tid), comments=heads(w))  # fmt: skip
        assert w.gh_state().get("forbidden", []) == []
        write_world_artifact(w, ARTIFACT, "foreign_marker")
    finally:
        w.stop()


def test_six_failures_then_retry(tmp_path, monkeypatch):
    w = IssuesWorld(tmp_path, monkeypatch)
    w.start()
    try:
        a, seen = Agents(w), set()
        tid, _ = seed(w)
        approve_plan(w, a, seen)
        w.set_gh(fail={"endpoint": "post", "mode": "error"})
        waits = [1, 2, 4, 8, 16]
        for n in range(6):
            w.issues_pump()
            assert ops(w, tid)[0][1:3] == ["uncertain", n + 1]
            if n < 5:
                w.advance(waits[n] - 0.5)
                w.issues_pump()
                assert ops(w, tid)[0][2] == n + 1  # still backing off
                w.advance(0.5)
        w.advance(16)
        w.issues_pump()
        assert ops(w, tid)[0][1] == "failed"
        assert ops(w, tid)[0][3].startswith("gave up after 6 attempts")
        assert comments(w) == []
        w.record("1 six failed POSTs: failed", ops=ops(w, tid))

        w.set_gh(fail=None)
        op = w.call(ops_for_task, w.core, tid)[0]
        retried = w.call(GhIssueOutbox(w.core, w.config).retry, op["id"], by="mustafa")
        assert retried["state"] == "uncertain" and retried["attempts"] == 0
        with pytest.raises(GhIssueConflict):
            w.call(GhIssueOutbox(w.core, w.config).retry, op["id"], by="mustafa")
        assert w.issues_pump() == 1
        assert len(comments(w)) == 1
        assert ops(w, tid)[0][1:3] == ["succeeded", 1]
        w.record("2 retry: reconciled, sent once", ops=ops(w, tid),
                 comments=heads(w))  # fmt: skip
        check_clean(w)
        write_world_artifact(w, ARTIFACT, "six_failures_then_retry")
    finally:
        w.stop()


def test_write_back_off_writes_nothing(tmp_path, monkeypatch):
    w = IssuesWorld(tmp_path, monkeypatch, github_issues={"write_back": False})
    w.start()
    try:
        a, seen = Agents(w), set()
        tid, _ = seed(w)
        approve_plan(w, a, seen)
        deliver(w, a, seen)
        assert w.issues_pump() == 0
        assert ops(w, tid) == [] and comments(w) == []
        assert not any(c[:2] == ["api", "--method"] for c in w.gh_state()["calls"])
        w.record("1 delivered with write_back off: no ops, no comments",
                 ops=ops(w, tid))  # fmt: skip
        check_clean_off = w.gh_state().get("forbidden", [])
        assert check_clean_off == []
        write_world_artifact(w, ARTIFACT, "write_back_off")
    finally:
        w.stop()


def test_base_other_than_default_says_no_auto_close(tmp_path, monkeypatch):
    w = IssuesWorld(tmp_path, monkeypatch)
    w.start()
    try:
        a, seen = Agents(w), set()
        _, _ = seed(w)
        w.set_gh(repo_meta={SLUG: {"default_branch": "develop"}})
        approve_plan(w, a, seen)
        deliver(w, a, seen)
        w.issues_pump()
        pr = comments(w)[1]
        assert "not the default branch `develop`" in pr
        assert "this issue will not close automatically" in pr
        assert "closes when it is merged" not in pr
        w.record("1 PR base is not the default branch", comment=pr)
        check_clean(w)
        write_world_artifact(w, ARTIFACT, "base_not_default")
    finally:
        w.stop()


def test_rate_limit_stops_the_pump_and_costs_no_attempt(tmp_path, monkeypatch):
    w = IssuesWorld(tmp_path, monkeypatch)
    w.start()
    try:
        a, seen = Agents(w), set()
        tid, _ = seed(w)
        approve_plan(w, a, seen)
        w.set_gh(fail={"endpoint": "post", "mode": "rate_limit"})
        with pytest.raises(RateLimited):
            w.issues_pump()
        assert ops(w, tid) == [["plan_approved", "pending", 0, None, False]]
        w.set_gh(fail=None)
        assert w.issues_pump() == 1
        assert len(comments(w)) == 1
        w.record("1 rate limited, then sent once", ops=ops(w, tid), comments=heads(w))
        check_clean(w)
        write_world_artifact(w, ARTIFACT, "rate_limited")
    finally:
        w.stop()


def _plan_uncertain_then_delivered(w, a, seen):
    """The plan comment's POST failed (uncertain, attempt 1); the PR op is
    derived and pending. Returns the task id."""
    tid, _ = seed(w)
    approve_plan(w, a, seen)
    w.set_gh(fail={"endpoint": "post", "mode": "error"})
    w.issues_pump()
    w.set_gh(fail=None)
    deliver(w, a, seen)
    w.advance(1)
    return tid


def test_one_bad_read_does_not_block_the_next_op(tmp_path, monkeypatch):
    w = IssuesWorld(tmp_path, monkeypatch)
    w.start()
    try:
        a, seen = Agents(w), set()
        tid = _plan_uncertain_then_delivered(w, a, seen)
        # A 403 listing the issue's comments is that op's problem (an attempt
        # is counted, it backs off); the PR op needs no listing and posts.
        w.set_gh(fail={"endpoint": "comments", "mode": "http_403"})
        assert w.issues_pump() == 1
        assert [o[:3] for o in ops(w, tid)] == [
            ["plan_approved", "uncertain", 2],
            ["pr_opened", "succeeded", 1],
        ]
        assert len(comments(w)) == 1
        w.record(
            "1 a 403 reading the plan op's comments: attempt counted, PR op sent",
            ops=ops(w, tid),
            comments=heads(w),
        )
        check_clean(w)
        write_world_artifact(w, ARTIFACT, "bad_read_does_not_block")
    finally:
        w.stop()


def test_outage_leaves_ops_unchanged_and_stops_the_pump(tmp_path, monkeypatch):
    w = IssuesWorld(tmp_path, monkeypatch)
    w.start()
    try:
        a, seen = Agents(w), set()
        tid = _plan_uncertain_then_delivered(w, a, seen)
        w.call(GhIssueOutbox(w.core, w.config).derive)
        before = ops(w, tid)
        # An HTTP 500 is GitHub's trouble, not an op's: nothing is counted.
        w.set_gh(fail={"endpoint": "comments", "mode": "http_500"})
        with pytest.raises(ReadError):
            w.issues_pump()
        assert ops(w, tid) == before
        assert [o[:3] for o in before] == [
            ["plan_approved", "uncertain", 1],
            ["pr_opened", "pending", 0],
        ]
        assert comments(w) == []
        # A failing /user is global too.
        w.set_gh(fail={"user": "error"})
        with pytest.raises(ReadError):
            w.issues_pump()
        assert ops(w, tid) == before
        w.record("1 HTTP 500 and a failing /user: both ops unchanged", ops=before)
        w.set_gh(fail=None)
        assert w.issues_pump() == 2
        assert len(comments(w)) == 2
        check_clean(w)
        write_world_artifact(w, ARTIFACT, "outage_stops_the_pump")
    finally:
        w.stop()


def test_missing_repository_fails_the_pr_op(tmp_path, monkeypatch):
    w = IssuesWorld(tmp_path, monkeypatch)
    w.start()
    try:
        a, seen = Agents(w), set()
        tid, _ = seed(w)
        approve_plan(w, a, seen)
        w.issues_pump()
        deliver(w, a, seen)
        w.set_gh(fail={"endpoint": "repo", "mode": "http_404"})
        assert w.issues_pump() == 1
        assert ops(w, tid)[1] == [
            "pr_opened", "failed", 0, "GitHub no longer has the repository", False
        ]  # fmt: skip
        w.record("1 repository 404: failed, reason names the repository",
                 ops=ops(w, tid))  # fmt: skip
        check_clean(w)
        write_world_artifact(w, ARTIFACT, "repository_missing")
    finally:
        w.stop()


def test_two_outboxes_post_once(tmp_path, monkeypatch):
    w = IssuesWorld(tmp_path, monkeypatch)
    w.start()
    try:
        a, seen = Agents(w), set()
        tid, _ = seed(w)
        approve_plan(w, a, seen)
        deliver(w, a, seen)
        w.set_gh(now=w._now())
        api = IssuesApi(github_auth(w.config), run_cmd)
        first = GhIssueOutbox(w.core, w.config)
        second = GhIssueOutbox(w.core, w.config)

        async def both():
            return await asyncio.gather(first.pump(api), second.pump(api))

        w.call(both)
        posts = [c for c in w.gh_state()["calls"] if "POST" in c]
        assert len(posts) == 2 and len(comments(w)) == 2
        assert [o[1:3] for o in ops(w, tid)] == [["succeeded", 1], ["succeeded", 1]]
        w.record("1 two outboxes pumped together: one POST per milestone",
                 ops=ops(w, tid), comments=heads(w))  # fmt: skip
        check_clean(w)
        write_world_artifact(w, ARTIFACT, "two_outboxes")
    finally:
        w.stop()


def test_dashboard_link_is_opt_in(tmp_path, monkeypatch):
    """R28: off by default (the earlier scenario asserts that); on, the plan
    comment carries the task's dashboard link."""
    w = IssuesWorld(
        tmp_path, monkeypatch, github_issues={"comment_dashboard_link": True}
    )
    w.start()
    try:
        a, seen = Agents(w), set()
        tid, _node = seed(w)
        approve_plan(w, a, seen)
        assert w.issues_pump() == 1
        (plan,) = comments(w)
        assert f"/app/tasks/{tid}" in plan
        w.record("link on", has_link=True)
        write_world_artifact(w, ARTIFACT, "dashboard_link_is_opt_in")
    finally:
        w.stop()
