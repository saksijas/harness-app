"""M4L scenario 3: write-back (plan Task 14; spec U13-U16, U21, L4, L5).

A Linear issue through M4's scripted agents to a PR, and what Linear hears.
Four worlds, one test each, one artifact (`m4l_writeback`, `worlds.A..D`):

- A: the whole pipeline. Nothing is written at the plan gate; approval ->
  "plan approved, building now" + In Progress; a commit message naming
  another issue is a `linear_refs` fix-up; the PR comment's answer is lost
  and the daemon restarts -> the op is reconciled (adopted), never posted
  twice; attachment, PR comment, In Review. The issue title and the plan say
  "fixes ENG-99": neither the PR title nor its body keeps a closing
  reference to ENG-99, not even inside the plan summary's fence (M4L fence
  refs), while the identity line names ENG-1.
- B: the cap -> `publish_draft` -> a draft attachment and comment that say
  "not approved by review"; the issue stays In Progress (no review op).
- C: approved, then cancelled during the build while the plan ops were
  journaled but not sent (a rate limit) -> "building now" and the Started
  move are skipped, state unchanged, and (M4L final fixes (16), spec U13)
  no "delivery stopped" comment: Linear never heard the delivery started.
- D: cancelled at the plan gate -> no Linear mutation at all.

Failure modes: a write before the plan is approved; a duplicate comment
after a lost answer or a restart; a closing reference to another issue in
the PR (title, body or a commit message); a draft that reads as approved or
moves the issue to In Review; a stopped delivery that still says "building
now" or moves the issue; any write for a delivery cancelled at the gate.
"""

import re
from datetime import timedelta

from tests.e2e import m4_harness
from tests.e2e.m4_harness import git, pr_body_lines, write_world_artifact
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
from tests.e2e.test_m4_cap import Cycles

ART = "m4l_writeback"
TITLE = "Refuse queueing a locked task (fixes ENG-99)"
PLAN_HEAD = "**Switchboard** · plan approved, building now"
# A closing reference to ENG-99 as Linear's GitHub integration reads it.
CLOSES_ENG99 = re.compile(r"(?i)\bENG-99\b")


def _ops(w: LinearWorld) -> list[list]:
    return [[o["kind"], o["milestone"], o["state"], o["error"]] for o in op_rows(w)]


def test_m4l_writeback_a(tmp_path, monkeypatch):
    w = LinearWorld(tmp_path, monkeypatch)
    w.start()
    try:
        issue = w.issue(TITLE)
        w.poll()
        seen: set[str] = set()
        gate = plan_to_gate(
            w,
            seen,
            criteria=["POST /queue answers 409"],
            summary="Make POST /queue answer 409. Fixes ENG-99 as well.",
        )
        w.pump()
        assert (
            w.linear_fake.comments_on(issue.id) == []
            and w.linear_fake.mutations() == []
        )
        assert w.linear_fake.state_of(issue.id) == "Todo"
        w.checkpoint("1 the plan gate: nothing written to Linear")

        answer_gate(w, gate)
        w.pump()
        assert w.linear_fake.comment_heads(issue.id) == [PLAN_HEAD]
        assert w.linear_fake.state_of(issue.id) == "In Progress"
        w.checkpoint("2 approved: the plan comment and In Progress")

        # The builder's commit message names another Linear issue: freeze
        # refuses it (wave-1 7a) and asks for a fix-up build, no cycle.
        build(w, seen, message="queue: 409 for a locked task\n\nFixes ENG-99")
        fstep, frun = m4_harness.open_run(w, "build", seen)
        assert fstep["purpose"] == "fixup"
        assert fstep["input"]["fixup"]["kind"] == "linear_refs"
        assert "ENG-99" in fstep["input"]["fixup"]["reason"]
        ws = w.agents.workspace(frun)
        git("commit", "-q", "--amend", "-m", "queue: 409 for a locked task",
            cwd=ws, clock=w.clock)  # fmt: skip
        head = git("rev-parse", "HEAD", cwd=ws)
        w.agents.write(
            frun,
            "build.json",
            {
                "schema": "switchboard.build/1",
                "step_id": fstep["id"],
                "summary_plain": "Reworded the commit message.",
                "claimed_head_sha": head,
                "tests_run": [],
                "addressed": [],
                "blockers": [],
            },
        )
        w.agents.finish(frun)
        assert w.workflow()["cycles_used"] == 0
        w.checkpoint("3 a commit naming ENG-99 -> a linear_refs fix-up")

        # The PR comment's answer is lost (applied, no answer).
        w.linear_fake.fail("SbCommentCreate", "lost")
        review(w, seen)
        wait_status(w, "delivered")
        w.pump()
        assert [o[2] for o in _ops(w)] == [
            "succeeded", "succeeded", "succeeded", "uncertain", "succeeded",
        ]  # fmt: skip
        w.checkpoint("4 delivered; the PR comment's answer was lost")

        w.clock.advance(timedelta(minutes=1))
        w.restart()  # the op stays uncertain across a restart
        w.pump()
        pr = w.prs()[0]
        assert w.linear_fake.attachments_on(issue.id) == [
            (pr["url"], f"PR #{pr['number']}: {TITLE}", "Ready for review")
        ]
        assert w.linear_fake.comment_heads(issue.id) == [
            PLAN_HEAD,
            f"**Switchboard** · pull request opened: {pr['url']}",
        ]
        assert w.linear_fake.state_of(issue.id) == "In Review"
        assert [o[2] for o in _ops(w)] == ["succeeded"] * 5
        adopted = [r[5] for r in w.linear_ops()]
        assert adopted == [False, False, False, True, False]  # reconciled
        first, notice = w.telegram_texts()
        assert first == f"🧭 Linear issue {issue.identifier} · delivery"
        # M4L final fixes (22), deliberate: the notice names the issue.
        # P1 Task 10: and the agent title (never the raw one), a summary, the link.
        assert notice.startswith(
            f"PR opened for {issue.identifier}: Linear issue {issue.identifier}. "
        )
        assert notice.endswith(f" {pr['url']}")
        assert TITLE not in notice
        # The identity line names (and links) the delivery's own issue; the
        # title and every single-line agent field break ENG-99 (wave-1 7a).
        # M4L fence refs, deliberate: Linear may scan code blocks, so the
        # plan summary's fence breaks ENG-99 too; the whole body is checked.
        assert (
            f"brief source linear {issue.identifier} "
            f"(https://linear.app/acme/issue/{issue.identifier})" in pr["body"]
        )
        assert not CLOSES_ENG99.search(pr["title"])
        assert not CLOSES_ENG99.search(pr["body"])
        assert "Fixes ENG\u200d-99 as well." in pr["body"]  # inside the fence
        assert "ENG\u200d-99" in pr["title"]
        w.checkpoint(
            "5 restarted: reconciled, attachment, PR comment, In Review",
            pr_title=pr["title"],
            pr_body=pr_body_lines(pr["body"]),
        )
        assert_no_key(recorded_texts(w), KEY)
        write_world_artifact(w, ART, "A")
    finally:
        w.stop()


class LinearCycles(Cycles):
    """M4's cap driver, starting from a Linear issue instead of the form."""

    def __init__(self, w: LinearWorld, issue_title: str) -> None:
        super().__init__(w)
        self.issue_title = issue_title

    def first_build(self) -> None:
        w = self.w
        assert isinstance(w, LinearWorld)
        self.issue = w.issue(self.issue_title)
        w.poll()
        answer_gate(w, plan_to_gate(w, self.seen))
        w.pump()
        _, brun = m4_harness.open_run(w, "build", self.seen)
        self.a.build(brun, files=m4_harness.CHANGE, message="queue: 409")
        self.a.finish(brun)


def test_m4l_writeback_b_draft(tmp_path, monkeypatch):
    w = LinearWorld(tmp_path, monkeypatch)
    w.start()
    try:
        c = LinearCycles(w, "Refuse queueing a locked task")
        q = c.to_cap()
        assert q["body"]["error_kind"] == "cycle_cap"
        w.pump()
        w.checkpoint("1 the cap question")
        r = w.answer(q["id"], {"action": "publish_draft"})
        assert r.status_code == 200, r.text
        wait_status(w, "delivered")
        w.pump()
        issue = c.issue
        pr = w.prs()[0]
        assert pr["isDraft"] is True
        assert w.linear_fake.attachments_on(issue.id) == [
            (
                pr["url"],
                f"PR #{pr['number']}: Refuse queueing a locked task",
                "Draft — not approved by review",
            )
        ]
        bodies = w.linear_fake.comments_on(issue.id)
        assert len(bodies) == 2
        assert bodies[1].split("\n\n")[1] == (
            "Draft — **not approved by review**. Do not merge without reviewing it."
        )
        assert w.linear_fake.state_of(issue.id) == "In Progress"
        assert [[o[0], o[1], o[2]] for o in _ops(w)] == [
            ["comment", "plan_approved", "succeeded"],
            ["state", "plan_approved", "succeeded"],
            ["attachment", "pr_opened", "succeeded"],
            ["comment", "pr_opened", "succeeded"],
        ]
        assert w.telegram_texts()[-1].startswith(  # M4L final fixes (22)
            "PR opened for ENG-1 (draft, not approved): "
        )
        w.checkpoint("2 publish_draft: a draft that says not approved")
        assert_no_key(recorded_texts(w), KEY)
        write_world_artifact(w, ART, "B")
    finally:
        w.stop()


def test_m4l_writeback_c_cancelled_during_build(tmp_path, monkeypatch):
    w = LinearWorld(tmp_path, monkeypatch)
    w.start()
    try:
        issue = w.issue("Refuse queueing a locked task")
        w.poll()
        seen: set[str] = set()
        answer_gate(w, plan_to_gate(w, seen))
        # The pump journals both plan ops; the first send hits a rate limit,
        # so "building now" may have been sent (attempted) and the Started
        # move is still pending.
        w.linear_fake.fail("SbCommentCreate", "ratelimited")
        w.pump()
        assert [[o[0], o[2]] for o in _ops(w)] == [
            ["comment", "attempted"],
            ["state", "pending"],
        ]
        assert w.linear_fake.comments_on(issue.id) == []
        m4_harness.open_run(w, "build", seen)
        w.checkpoint("1 building; the plan ops journaled, not sent")

        task_id = w.workflow()["task_id"]
        r = w.api("POST", f"/api/tasks/{task_id}/close", json={"status": "cancelled"})
        assert r.status_code == 200, r.text
        wait_status(w, "cancelled")
        w.clock.advance(timedelta(minutes=2))  # past the rate limit
        w.pump()
        w.pump()
        # M4L final fixes (16), deliberate: no plan op reached Linear, so
        # no "stopped" comment either (spec U13).
        assert w.linear_fake.comment_heads(issue.id) == []
        assert w.linear_fake.state_of(issue.id) == "Todo"
        assert "SbIssueUpdateState" not in w.linear_fake.requests
        stopped = "the delivery stopped before this was sent"
        assert _ops(w) == [
            ["comment", "plan_approved", "skipped", stopped],
            ["state", "plan_approved", "skipped", stopped],
        ]
        w.pump()  # nothing more, ever
        assert w.linear_fake.comments_on(issue.id) == []
        w.checkpoint("2 cancelled: nothing reached Linear, nothing written")
        assert_no_key(recorded_texts(w), KEY)
        write_world_artifact(w, ART, "C")
    finally:
        w.stop()


def test_m4l_writeback_d_cancelled_at_gate(tmp_path, monkeypatch):
    w = LinearWorld(tmp_path, monkeypatch)
    w.start()
    try:
        issue = w.issue("Refuse queueing a locked task")
        w.poll()
        seen: set[str] = set()
        answer_gate(w, plan_to_gate(w, seen), action="cancel")
        wait_status(w, "cancelled")
        w.pump()
        w.poll()
        assert w.linear_fake.mutations() == []
        assert w.linear_fake.comments_on(issue.id) == [] and op_rows(w) == []
        assert w.linear_fake.state_of(issue.id) == "Todo"
        w.checkpoint("1 cancelled at the gate: Linear never written")
        assert_no_key(recorded_texts(w), KEY)
        write_world_artifact(w, ART, "D")
    finally:
        w.stop()
