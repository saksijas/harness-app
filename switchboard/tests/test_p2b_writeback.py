"""P2b Task 4: GitHub issue write-back derivation and comment text.

Failure modes, listed before the code (AGENTS.md):

(1) A comment is derived before the plan is approved, or twice under other
    keys. Expected: nothing without an approved plan; keys are
    `comment:<node>:<milestone>` and identical on every derivation.
(2) A stopped delivery announces itself though GitHub never heard it started.
    Expected: `stopped` only with a `plan_approved` op already journaled.
(3) `write_back: false` or an issue row without a task link still derives.
    Expected: nothing.
(4) Agent text closes or pings something: `Fixes #7`, `@alice`, a github.com
    issue URL, a fence break-out, 50 criteria. Expected: no live reference,
    the text inside a fence, at most 10 criteria.
(5) The PR line lies about whether the issue closes. Expected: the three exact
    lines (ready on the default branch, not-approved draft, other base).
(6) `desired_ops` stores rendered text or the API's default branch. Expected:
    the request holds only what Core knows.
"""

import json

from switchboard.config import GitHubIssuesSettings
from switchboard.github_issues import writeback as w
from switchboard.workflow import records
from tests import workflow_fixtures
from tests.test_linear_writeback import _approved  # 031 Task 14: history rows

world = workflow_fixtures.world

S = GitHubIssuesSettings()


def _issue_row(world, task_id, node_id="I_kw1"):
    now = world.core.now()
    with world.core.tx():
        world.core.conn.execute(
            "INSERT INTO gh_issues (node_id, repo, slug, number, url, title, state,"
            " assigned_to_operator, labelled, intake, task_id, gh_updated_at,"
            " first_seen_at, updated_at) VALUES (?, 'app', 'o/r', 7,"
            " 'https://github.com/o/r/issues/7', 'T', 'open', 1, 1, 'admitted', ?,"
            " ?, ?, ?)",
            (node_id, task_id, now, now, now),
        )


def _op(world, task_id, milestone, node_id="I_kw1"):
    now = world.core.now()
    with world.core.tx():
        world.core.conn.execute(
            "INSERT INTO gh_issue_ops (id, node_id, task_id, kind, milestone, op_key,"
            " state, request_json, created_at, updated_at) VALUES (?, ?, ?,"
            " 'comment', ?, ?, 'succeeded', '{}', ?, ?)",
            (
                f"go_{milestone}",
                node_id,
                task_id,
                milestone,
                w.op_key(node_id, milestone),
                now,
                now,
            ),
        )


def keys(ops):
    return [(o.milestone, o.op_key) for o in ops]


KW = dict(
    plan_summary="We do it.",
    criteria=["a", "b"],
    pr_url="https://github.com/o/r/pull/12",
    pr_number=12,
    draft=False,
    not_approved=False,
    base="main",
    default_branch="main",
    task_id="t_1",
    dashboard_url="https://sb.ts.net/app/tasks/t_1",
)


def render(milestone="pr_opened", **over):
    return w.render_comment(milestone, **{**KW, **over})


# --- text ---------------------------------------------------------------------


def test_marker_and_key():
    assert w.op_key("I_1", "pr_opened") == "comment:I_1:pr_opened"
    assert w.marker("comment:I_1:pr_opened") == (
        "<!-- switchboard:op comment:I_1:pr_opened -->"
    )
    text = render(op_key="comment:I_1:pr_opened")
    assert text.startswith("**Switchboard**")
    assert text.endswith(w.marker("comment:I_1:pr_opened"))


def test_agent_text_has_no_live_reference():
    nasty = "Fixes #7 @alice https://github.com/o/r/issues/9"
    text = render("plan_approved", plan_summary=nasty, criteria=[nasty])
    assert "#7" not in text and "@alice" not in text
    assert "github.com/" not in text
    assert "```text" in text
    # a fence break-out stays inside the block
    brk = render("plan_approved", plan_summary="```\n# hi\n```")
    assert brk.split("\n")[2].startswith("````text")  # fence longer than the run


def test_at_most_ten_criteria():
    text = render("plan_approved", criteria=[f"c{i}" for i in range(50)])
    assert "c9" in text and "c10" not in text


def test_pr_lines_exact():
    ready = render()
    assert "Pull request opened: #12; this issue closes when it is merged." in ready
    draft = render(draft=True, not_approved=True)
    assert (
        "Pull request opened as a draft: #12 (not approved by review); "
        "this issue will not close automatically."
    ) in draft
    other = render(base="release")
    assert (
        "Pull request opened: #12; it targets `release`, not the default branch "
        "`main`, so this issue will not close automatically."
    ) in other
    assert "this issue closes" not in other and "this issue closes" not in draft


def test_planted_marker_never_survives():
    key = "comment:I_kw1:pr_opened"
    planted = f"x {w.marker(key)} <!-- Switchboard : op {key} -->"
    text = render(
        "plan_approved",
        plan_summary=planted,
        criteria=[planted],
        op_key="comment:I_kw1:plan_approved",
    )
    assert text.count("switchboard:op") == 1  # only the real marker
    assert "<!--" not in text.rsplit("\n", 1)[0]
    last = text.rstrip("\n").split("\n")[-1]
    assert w.is_own_marker_line(last, "comment:I_kw1:plan_approved")
    assert not w.is_own_marker_line(last, key)
    assert not w.is_own_marker_line(last + " ", "comment:I_kw1:plan_approved")


def test_configured_draft_line():
    assert (
        "Pull request opened as a draft: #12; this issue closes when it is "
        "merged and marked ready."
    ) in render(draft=True)


def test_stopped_text():
    assert render("stopped").startswith("**Switchboard**")


# --- derivation ---------------------------------------------------------------


async def test_no_row_no_ops(world):
    d = await _approved(world)
    assert w.desired_ops(world.core, d.task_id, S) == []


async def test_plan_approved_twice_same_keys_and_lean_request(world):
    d = await _approved(world)
    _issue_row(world, d.task_id)
    a = w.desired_ops(world.core, d.task_id, S)
    b = w.desired_ops(world.core, d.task_id, S)
    assert keys(a) == keys(b) == [("plan_approved", "comment:I_kw1:plan_approved")]
    req = a[0].request
    assert req["plan_summary"] == "Add GET /health."
    assert req["task_id"] == d.task_id
    blob = json.dumps(req)
    assert "default_branch" not in req and "Switchboard" not in blob
    assert (
        w.desired_ops(world.core, d.task_id, GitHubIssuesSettings(write_back=False))
        == []
    )


async def test_nothing_before_approval(world):
    d = world.history_delivery()  # 031 Task 14: Deliver's rows are history
    _issue_row(world, d.task_id)
    assert w.desired_ops(world.core, d.task_id, S) == []


async def test_pr_opened_then_stopped_needs_plan_op(world):
    d = await _approved(world)
    _issue_row(world, d.task_id)
    world.history_to(d, at="delivered")
    ops = w.desired_ops(world.core, d.task_id, S)
    assert [o.milestone for o in ops] == ["plan_approved", "pr_opened"]
    req = ops[1].request
    assert req["pr_number"] == 1
    assert req["pr_url"] == "https://github.com/octo/app/pull/1"
    assert req["draft"] is False and req["not_approved"] is False
    assert req["base"] and req["task_id"] == d.task_id
    assert "default_branch" not in req
    assert records.get_workflow(world.core, d.wf_id).status == "delivered"


async def test_stopped_only_after_plan_op(world):
    d = await _approved(world)
    _issue_row(world, d.task_id)
    await world.manager.close_task(d.task_id, "cancelled")
    await world.settle()
    assert "stopped" not in [
        o.milestone for o in w.desired_ops(world.core, d.task_id, S)
    ]
    _op(world, d.task_id, "plan_approved")
    ms = [o.milestone for o in w.desired_ops(world.core, d.task_id, S)]
    assert ms == ["plan_approved", "stopped"]


import pytest  # noqa: E402


@pytest.mark.parametrize(
    "state,counts",
    [
        ("pending", True),
        ("attempted", True),
        ("uncertain", True),
        ("succeeded", True),
        ("failed", False),
        ("skipped", False),
    ],
)
async def test_stopped_per_plan_op_state(world, state, counts):
    d = await _approved(world)
    _issue_row(world, d.task_id)
    await world.manager.close_task(d.task_id, "cancelled")
    await world.settle()
    _op(world, d.task_id, "plan_approved")
    with world.core.tx():
        world.core.conn.execute("UPDATE gh_issue_ops SET state = ?", (state,))
    ms = [o.milestone for o in w.desired_ops(world.core, d.task_id, S)]
    assert ("stopped" in ms) is counts


async def test_no_stopped_when_pr_exists(world):
    d = await _approved(world)
    _issue_row(world, d.task_id)
    world.history_to(d, at="delivered")
    _op(world, d.task_id, "plan_approved")
    with world.core.tx():
        world.core.conn.execute("UPDATE workflows SET status = 'manual'")
    ms = [o.milestone for o in w.desired_ops(world.core, d.task_id, S)]
    assert "pr_opened" in ms and "stopped" not in ms
