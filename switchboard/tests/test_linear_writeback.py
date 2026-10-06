"""M4L Task 5: write-back derivation and comment rendering (spec §6).

Failure modes, listed before the code (AGENTS.md):

(1) Linear hears about a delivery too early: at pickup, at the plan gate or
    during a plan revision. Expected: nothing before `approved_plan_id`; after
    approval exactly one comment and one state op; `write_state: false` drops
    the state ops; `write_back: false` drops everything.
(2) A not-approved draft moves the issue to In Review, or reads as approved.
    Expected: no state op; the attachment subtitle and the comment say "not
    approved" and name why (review, validation failures, agent configuration;
    M4 final product's `unresolved_source`). A ready PR moves to review; a
    `publish.draft` repo's draft says "Draft" and still moves to review.
(3) A PR is announced before the delivery is `delivered` (a crash between the
    PR receipt and `deliver_tx`), or from a malformed receipt (no number, a URL
    that is not https). Expected: no `pr_opened` op until `delivered`; a
    malformed receipt derives nothing for that milestone (fail closed).
(4) A stopped delivery is announced when Linear was never told it started, or
    a stopped delivery first posts "plan approved, building now". Expected:
    cancelled or manual with no `plan_approved` op derives nothing at all;
    after one exists, exactly one `stopped` comment and no state op.
(5) Duplicate ops. Expected: op keys `<kind>:<issue>:<milestone>` are stable
    and unique; `comment_uuid` is the same in every process, and is the
    comment op's `comment_id`. M4L wave-1 fixes (I4): it is a UUID v4 made
    from HMAC-SHA256(the install secret, op_key), so nobody who reads the op
    key scheme can predict (and squat) it; another install's secret gives
    other ids; Facts without a 32-byte secret derives nothing.
(6) Agent text (plan summary, criteria; written by a worker that read
    attacker-writable issue text) renders as Markdown in a comment posted as
    the operator: links, images, mentions, raw HTML, forged headings, a fence
    break-out with backticks, terminal escapes, a 5 000-character summary, 50
    criteria. Expected: agent text only inside a fenced code block that it
    cannot close, control characters dropped, each field capped, at most 10
    criteria plus "and N more".
(7) A comment leaks internals: a state-dir or worktree path, a branch, a
    token, a run id. Expected: Core-written lines only name the task id, the
    dashboard task URL (spec §6.4 intends it) and the PR URL.
(8) The issue title (attacker-writable) breaks the attachment title: a
    newline, control characters, 5 000 characters. Expected: one line, no
    controls, at most 200 characters.
(9) A state moves backwards or sideways (Done → In Review, In Review → In
    Progress) or "moves" to where it already is. Expected: `forward_target_ok`
    refuses; the current state itself is False (the caller adopts).
(10) `facts` reads the wrong rows: a manual task, a Linear row without a
    workflow, a task without a Linear row; the plan before the operator's
    approval; a PR op that did not succeed. Expected: None for the first
    three; the approved plan's summary and criteria; the succeeded `pr`
    receipt; the publish step's `unresolved_source`; and no write at all.
"""

import hashlib
import hmac
import json
import uuid
from dataclasses import replace

import pytest

from switchboard.config import LinearSettings
from switchboard.linear import writeback as w
from switchboard.workflow import records, transitions
from tests import workflow_fixtures

world = workflow_fixtures.world

F = w.Facts(
    task_id="t_1",
    title="Refuse queueing",
    issue_id="i-1",
    identifier="ENG-1",
    wf_status="waiting_operator",
    plan_summary=None,
    criteria=(),
    pr=None,
    plan_op_exists=False,
    base_url="https://sb.tail.ts.net",
    id_secret=b"s" * 32,  # M4L wave-1 fixes (I4)
)
PR = {
    "number": 7,
    "url": "https://github.com/octo/app/pull/7",
    "draft": False,
    "not_approved": False,
}
APPROVED = replace(
    F, plan_summary="We refuse it.", criteria=("409", "message"), wf_status="active"
)


def kinds(ops):
    return [(o.kind, o.milestone) for o in ops]


def fence_body(text: str) -> str:
    """The text between the first fence line and its closing fence."""
    lines = text.split("\n")
    start = next(i for i, ln in enumerate(lines) if ln.startswith("```"))
    end = next(i for i in range(start + 1, len(lines)) if lines[i] == "```")
    return "\n".join(lines[start + 1 : end])


# --- (1) nothing early, then plan_approved ------------------------------------


def test_nothing_before_the_plan_is_approved():
    assert w.desired_ops(F, LinearSettings()) == []
    assert w.desired_ops(replace(F, wf_status="active"), LinearSettings()) == []


def test_plan_approved():
    ops = w.desired_ops(APPROVED, LinearSettings())
    assert kinds(ops) == [("comment", "plan_approved"), ("state", "plan_approved")]
    assert ops[0].request["body"].startswith("**Switchboard** · plan approved")
    assert ops[0].request["issue_id"] == "i-1"
    assert uuid.UUID(ops[0].request["comment_id"]).version == 4  # I4
    assert ops[1].request == {
        "issue_id": "i-1",
        "target": "started",
        "state_name": "In Progress",
    }
    assert kinds(w.desired_ops(APPROVED, LinearSettings(write_state=False))) == [
        ("comment", "plan_approved")
    ]
    assert w.desired_ops(APPROVED, LinearSettings(write_back=False)) == []


def test_custom_state_names():
    s = LinearSettings(started_state="Doing", review_state="Check")
    f = replace(APPROVED, wf_status="delivered", pr=PR)
    states = {
        o.milestone: o.request["state_name"]
        for o in w.desired_ops(f, s)
        if o.kind == "state"
    }
    assert states == {"plan_approved": "Doing", "pr_opened": "Check"}


# --- (2) (3) pr_opened ---------------------------------------------------------


@pytest.mark.parametrize(
    "pr, state_op, subtitle",
    [
        (PR, True, "Ready for review"),
        ({**PR, "draft": True}, True, "Draft"),
        (
            {**PR, "draft": True, "not_approved": True},
            False,
            "Draft — not approved by review",
        ),
    ],
)
def test_pr_opened(pr, state_op, subtitle):
    f = replace(F, plan_summary="s", criteria=("c",), wf_status="delivered", pr=pr)
    ops = w.desired_ops(f, LinearSettings())
    got = kinds(ops)
    assert ("attachment", "pr_opened") in got and ("comment", "pr_opened") in got
    assert (("state", "pr_opened") in got) is state_op
    att = next(o for o in ops if o.kind == "attachment")
    assert att.request["subtitle"] == subtitle
    assert att.request["url"] == pr["url"]
    assert att.request["title"] == "PR #7: Refuse queueing"
    comment = next(o for o in ops if o.kind == "comment" and o.milestone == "pr_opened")
    assert pr["url"] in comment.request["body"]
    assert ("not approved" in comment.request["body"]) is pr["not_approved"]


@pytest.mark.parametrize(
    "source, why",
    [
        (None, "not approved by review"),
        ("review", "not approved by review"),
        ("validation", "not approved: validation failures unresolved"),
        # M4S Task 18 (deliberate change: agent or CI configuration wording)
        ("agent_config", "not approved: agent or CI configuration changes denied"),
        ("something new", "not approved"),
    ],
)
def test_not_approved_names_its_source(source, why):
    pr = {**PR, "draft": True, "not_approved": True}
    f = replace(
        F, plan_summary="s", wf_status="delivered", pr=pr, unresolved_source=source
    )
    ops = w.desired_ops(f, LinearSettings())
    att = next(o for o in ops if o.kind == "attachment")
    assert att.request["subtitle"] == f"Draft — {why}"
    body = next(o for o in ops if o.kind == "comment" and o.milestone == "pr_opened")
    assert why in body.request["body"]
    assert "Do not merge" in body.request["body"]
    assert ("state", "pr_opened") not in kinds(ops)


def test_no_pr_ops_before_delivered():
    f = replace(APPROVED, wf_status="active", pr=PR)  # receipt in, not delivered
    assert kinds(w.desired_ops(f, LinearSettings())) == [
        ("comment", "plan_approved"),
        ("state", "plan_approved"),
    ]


@pytest.mark.parametrize(
    "pr",
    [
        {**PR, "url": "http://github.com/octo/app/pull/7"},
        {**PR, "url": "javascript:alert(1)"},
        {**PR, "url": "https://github.com/octo/app/pull/7\nInjected"},
        {**PR, "url": "https://github.com/octo/app/pull/7) [x](https://evil"},
        {**PR, "number": "7"},
        {**PR, "number": True},
        {k: v for k, v in PR.items() if k != "url"},
    ],
)
def test_malformed_receipt_derives_no_pr_ops(pr):
    f = replace(APPROVED, wf_status="delivered", pr=pr)
    assert all(o.milestone != "pr_opened" for o in w.desired_ops(f, LinearSettings()))


# --- (4) stopped ---------------------------------------------------------------


@pytest.mark.parametrize("status", ["cancelled", "manual"])
def test_stopped_only_after_an_earlier_write_back(status):
    assert w.desired_ops(replace(F, wf_status=status), LinearSettings()) == []
    # Approved, then stopped before any write-back was journaled: Linear never
    # heard it started, so it hears nothing now (not "building now").
    quiet = replace(APPROVED, wf_status=status)
    assert w.desired_ops(quiet, LinearSettings()) == []
    told = replace(APPROVED, wf_status=status, plan_op_exists=True)
    ops = w.desired_ops(told, LinearSettings())
    assert kinds(ops).count(("comment", "stopped")) == 1
    assert ("state", "stopped") not in kinds(ops)
    stopped = next(o for o in ops if o.milestone == "stopped")
    how = "cancelled" if status == "cancelled" else "taken over manually"
    assert stopped.request["body"].startswith("**Switchboard** · delivery stopped")
    assert how in stopped.request["body"]


# --- (5) keys and ids ----------------------------------------------------------


def test_op_keys_and_comment_ids():
    f = replace(APPROVED, wf_status="delivered", pr=PR)
    ops = w.desired_ops(f, LinearSettings())
    keys = [o.op_key for o in ops]
    assert len(keys) == len(set(keys)) == 5
    for o in ops:
        assert o.op_key == f"{o.kind}:i-1:{o.milestone}"
        assert o.milestone in w.MILESTONES
    assert keys == [o.op_key for o in w.desired_ops(f, LinearSettings())]
    for o in ops:
        if o.kind == "comment":
            assert o.request["comment_id"] == w.comment_uuid(o.op_key, f.id_secret)
        else:
            assert "comment_id" not in o.request
    # M4L wave-1 fixes (I4): HMAC-SHA256(secret, op_key) with the v4 bits set
    # (pinned value): the same in every process of one install, unguessable
    # without the secret, another install's ids differ.
    key, secret = "comment:i-1:plan_approved", b"s" * 32
    digest = hmac.new(secret, key.encode(), hashlib.sha256).digest()
    assert w.comment_uuid(key, secret) == str(uuid.UUID(bytes=digest[:16], version=4))
    got = uuid.UUID(w.comment_uuid(key, secret))
    assert got.version == 4 and got.variant == uuid.RFC_4122
    assert w.comment_uuid(key, secret) != str(uuid.uuid5(w.SB_NAMESPACE, key))
    assert w.comment_uuid(key, b"t" * 32) != w.comment_uuid(key, secret)
    assert w.comment_uuid("a", secret) != w.comment_uuid("b", secret)
    with pytest.raises(ValueError):
        w.comment_uuid(key, b"short")
    with pytest.raises(ValueError):
        w.desired_ops(replace(f, id_secret=b""), LinearSettings())


async def test_facts_carry_the_install_secret(world):
    """M4L wave-1 fixes (I4): Core creates one 32-byte secret when it opens
    the database (never again), and facts() only reads it."""
    raw = world.core.get_kv(w.INSTALL_SECRET_KEY)
    assert raw is not None and len(bytes.fromhex(raw)) == 32
    d = world.deliver()
    _linear_row(world, d.task_id)
    f = _no_writes(world, lambda: w.facts(world.core, world.config, d.task_id))
    assert f.id_secret == bytes.fromhex(raw)
    from switchboard.core import store

    store.connect(world.config.settings.db_path).close()  # a second open
    assert world.core.get_kv(w.INSTALL_SECRET_KEY) == raw


# --- (6) (7) comment text ------------------------------------------------------

EVIL = (
    "Done.\n# Heading\n![img](https://intra.example/x.png) [a](javascript:x) "
    "[b](https://ok) @channel <script>alert(1)</script>\n```\nbreak out\n```\n"
    "\x1b[31mred\x07 ~~~"
)


def test_agent_text_is_fenced_and_inert():
    f = replace(APPROVED, plan_summary=EVIL, criteria=(EVIL, "`x`"))
    body = w.render_comment("plan_approved", f)
    assert "\x1b" not in body and "\x07" not in body
    # Outside the fences only Core's own lines remain.
    outside = []
    inside = False
    for line in body.split("\n"):
        if line.startswith("```"):
            inside = not inside
            continue
        if not inside:
            outside.append(line)
    assert not inside, "every fence is closed"
    text = "\n".join(outside)
    for bad in (
        "Heading",
        "javascript",
        "intra.example",
        "@channel",
        "<script",
        "break out",
    ):
        assert bad not in text
    # The agent cannot close the fence: no backtick survives inside it.
    assert body.count("```") == 4  # summary and criteria: two blocks
    assert "break out" in fence_body(body)  # still readable, as data


def test_caps():
    f = replace(
        APPROVED,
        plan_summary="x" * 5000,
        criteria=tuple(f"c{i} " + "y" * 500 for i in range(50)),
    )
    body = w.render_comment("plan_approved", f)
    summary = fence_body(body)
    assert len(summary) <= 1000 and summary.endswith("…")
    crit_block = fence_body(body[body.index("Acceptance criteria") :])
    lines = crit_block.split("\n")
    assert len(lines) == 11 and lines[-1] == "- … and 40 more"
    assert all(len(ln) <= 2 + 200 for ln in lines[:10])
    assert len(body) < 4000


def test_empty_summary_and_no_criteria():
    f = replace(APPROVED, plan_summary="", criteria=())
    body = w.render_comment("plan_approved", f)
    assert "(no summary recorded)" in body
    assert "Acceptance criteria" not in body


def test_comment_lines_core_writes():
    f = replace(APPROVED, wf_status="delivered", pr=PR)
    for milestone in w.MILESTONES:
        g = f if milestone != "stopped" else replace(f, wf_status="cancelled")
        body = w.render_comment(milestone, g)
        assert body.startswith("**Switchboard** · ")
        assert body.split("\n")[-1] == (
            "Task `t_1` · https://sb.tail.ts.net/app/tasks/t_1"
        )
    building = w.render_comment("plan_approved", APPROVED)
    late = w.render_comment("plan_approved", replace(APPROVED, wf_status="delivered"))
    assert building.startswith("**Switchboard** · plan approved, building now")
    assert late.split("\n")[0] == "**Switchboard** · plan approved"


def test_attachment_title_from_issue_text():
    f = replace(
        APPROVED,
        wf_status="delivered",
        pr=PR,
        title="Line one\nLine two\x1b[2J " + "z" * 5000,
    )
    att = next(o for o in w.desired_ops(f, LinearSettings()) if o.kind == "attachment")
    title = att.request["title"]
    assert title.startswith("PR #7: Line one Line two")
    assert "\n" not in title and "\x1b" not in title
    assert len(title) <= 200 and title.endswith("…")


# --- neutralise (the plan's helper) ---------------------------------------------


def test_neutralise():
    out = w.neutralise(
        "@channel <script>x</script> [a](javascript:x) [b](https://ok)"
        " [c](http://no) \x1b[31m",
        500,
    )
    assert "@‍channel" in out and "<script>" not in out
    assert "javascript" not in out and "http://no" not in out and "https://ok" in out
    assert "\x1b" not in out
    assert len(w.neutralise("x" * 5000, 1000)) <= 1000
    assert w.neutralise("a\n\n\n\n\nb", 100) == "a\n\n\nb"


# --- (9) forward only ----------------------------------------------------------


@pytest.mark.parametrize(
    "target, cur_type, ok",
    [
        ("started", "unstarted", True),
        ("started", "started", False),
        ("review", "started", True),
        ("review", "completed", False),
        ("review", "canceled", False),
        ("started", "triage", True),
        ("started", "backlog", True),
        ("review", "backlog", True),
        ("started", "completed", False),
        ("started", "canceled", False),
        ("review", "unknown", False),
    ],
)
def test_forward_only(target, cur_type, ok):
    assert (
        w.forward_target_ok(
            target, current_type=cur_type, current_id="a", target_id="b"
        )
        is ok
    )
    assert (
        w.forward_target_ok(
            target, current_type=cur_type, current_id="b", target_id="b"
        )
        is False
    )


# --- (10) facts over M4's real rows -----------------------------------------------


def _linear_row(world, task_id: str | None, issue_id: str = "iss-1") -> None:
    now = world.core.now()
    with world.core.tx():
        world.core.conn.execute(
            "INSERT INTO linear_issues (issue_id, identifier, url, title, team_key,"
            " state_type, state_name, assigned_to_me, labelled, intake, task_id,"
            " linear_updated_at, first_seen_at, updated_at) VALUES (?, 'ENG-1',"
            " 'https://linear.app/acme/issue/ENG-1', 'Add health', 'ENG',"
            " 'unstarted', 'Todo', 1, 1, 'admitted', ?, ?, ?, ?)",
            (issue_id, task_id, now, now, now),
        )


async def _approved(world, **kw):
    d = world.deliver(**kw)
    await world.advance(d.wf_id)
    world.agent.write_plan(
        d.first_step_id,
        summary="Add GET /health.",
        criteria=("GET /health answers 200", "it is documented"),
    )
    await world.agent.finish(d.first_step_id)
    q = world.question(d.wf_id)
    await world.answer(
        q.id, {"action": "approve", "plan_output_id": q.body["plan_output_id"]}
    )
    return d


async def _publish(world, d, **kw):
    """From an approved plan to `delivered` through M4's real PublishStep:
    the publishable candidate supersedes the running build step, whose run is
    then stopped so it no longer holds the task's workspace."""
    build = world.open_step(d.wf_id)
    p = world.publishable(delivery=d, **kw)
    run = world.run_of(build.id)
    await world.manager.stop(run.id)
    await world.settle()
    return p


def _no_writes(world, fn):
    before = world.core.conn.total_changes
    out = fn()
    assert world.core.conn.total_changes == before
    return out


async def test_facts_none_without_linear_row_or_workflow(world):
    manual = world.core.create_task("by hand", "app", body="", mode="code")
    _linear_row(world, manual.id, "iss-m")
    assert w.facts(world.core, world.config, manual.id) is None  # no workflow
    d = world.deliver()
    assert w.facts(world.core, world.config, d.task_id) is None  # no Linear row
    assert w.facts(world.core, world.config, "t_nope") is None


async def test_facts_reads_m4_rows(world):
    d = world.deliver(title="Add health")
    _linear_row(world, d.task_id)
    await world.advance(d.wf_id)
    world.agent.write_plan(d.first_step_id)
    await world.agent.finish(d.first_step_id)
    # At the plan gate: not approved yet.
    f = _no_writes(world, lambda: w.facts(world.core, world.config, d.task_id))
    assert f.plan_summary is None and f.criteria == () and f.pr is None
    assert f.issue_id == "iss-1" and f.identifier == "ENG-1"
    assert f.wf_status == "waiting_operator"
    assert w.desired_ops(f, LinearSettings()) == []

    q = world.question(d.wf_id)
    await world.answer(
        q.id, {"action": "approve", "plan_output_id": q.body["plan_output_id"]}
    )
    f = _no_writes(world, lambda: w.facts(world.core, world.config, d.task_id))
    assert f.plan_summary == "Add a health endpoint."
    assert f.criteria == ("GET /health answers 200",)
    assert f.title == "Add health" and f.plan_op_exists is False
    assert f.base_url == world.config.settings.base_url
    assert kinds(w.desired_ops(f, LinearSettings())) == [
        ("comment", "plan_approved"),
        ("state", "plan_approved"),
    ]

    p = await _publish(world, d)
    await world.advance(p.wf_id)
    assert records.get_workflow(world.core, d.wf_id).status == "delivered"
    f = _no_writes(world, lambda: w.facts(world.core, world.config, d.task_id))
    assert f.wf_status == "delivered"
    assert f.pr is not None and f.pr["number"] == 1
    assert f.pr["url"] == world.prs()[0]["url"]
    assert f.pr["not_approved"] is False and f.unresolved_source is None
    ops = w.desired_ops(f, LinearSettings())
    assert kinds(ops) == [
        ("comment", "plan_approved"),
        ("state", "plan_approved"),
        ("attachment", "pr_opened"),
        ("comment", "pr_opened"),
        ("state", "pr_opened"),
    ]
    # (7) no internal path, branch or run id in anything sent to Linear.
    sent = json.dumps([o.request for o in ops])
    for internal in (
        str(world.config.settings.db_path.parent),
        str(world.config.settings.worktree_root),
        str(world.tmp),
        p.branch,
        p.head_sha,
    ):
        assert internal not in sent


async def test_facts_not_approved_draft_reads_the_source(world):
    d = await _approved(world)
    _linear_row(world, d.task_id)
    p = await _publish(world, d, not_approved=True)
    step = records.get_step(world.core, p.step_id)
    with world.core.tx():  # as M4's cap question records it
        world.core.conn.execute(
            "UPDATE workflow_steps SET input_json = ? WHERE id = ?",
            (json.dumps({**step.input, "unresolved_source": "validation"}), step.id),
        )
    await world.advance(p.wf_id)
    assert records.get_workflow(world.core, d.wf_id).status == "delivered"
    f = w.facts(world.core, world.config, d.task_id)
    assert f.pr["not_approved"] is True and f.pr["draft"] is True
    assert f.unresolved_source == "validation"
    ops = w.desired_ops(f, LinearSettings())
    att = next(o for o in ops if o.kind == "attachment")
    assert (
        att.request["subtitle"]
        == "Draft — not approved: validation failures unresolved"
    )
    assert ("state", "pr_opened") not in kinds(ops)


async def test_facts_operator_edited_plan_and_stop(world):
    d = await _approved(world)
    _linear_row(world, d.task_id)
    wf = records.get_workflow(world.core, d.wf_id)
    # An operator edit is another accepted plan output; approval points at it.
    edited = records.get_output(world.core, wf.approved_plan_id)
    oid = "so_edit0000001"
    with world.core.tx():
        world.core.conn.execute(
            "INSERT INTO step_outputs (id, step_id, kind, schema, author, status,"
            " version, body_json, sha256, created_at) VALUES (?, ?, 'plan', ?,"
            " 'operator', 'accepted', 2, ?, ?, ?)",
            (
                oid,
                edited.step_id,
                edited.schema,
                json.dumps(
                    {
                        **edited.body,
                        "summary_plain": "Edited by the operator.",
                        "acceptance_criteria": ["one", 2, None, "three"],
                    }
                ),
                "e" * 64,
                world.core.now(),
            ),
        )
        transitions.set_approved_plan_tx(world.core, d.wf_id, oid)
    f = w.facts(world.core, world.config, d.task_id)
    assert f.plan_summary == "Edited by the operator."
    assert f.criteria == ("one", "three")  # non-strings are not criteria

    # A plan_approved op exists (Task 8 journals it), then the operator cancels.
    now = world.core.now()
    with world.core.tx():
        world.core.conn.execute(
            "INSERT INTO linear_ops (id, issue_id, task_id, kind, milestone, op_key,"
            " state, request_json, created_at, updated_at) VALUES ('lo_1', 'iss-1',"
            " ?, 'comment', 'plan_approved', 'comment:iss-1:plan_approved',"
            " 'succeeded', '{}', ?, ?)",
            (d.task_id, now, now),
        )
    await world.manager.close_task(d.task_id, "cancelled")
    await world.settle()
    f = w.facts(world.core, world.config, d.task_id)
    assert f.wf_status == "cancelled" and f.plan_op_exists is True
    assert ("comment", "stopped") in kinds(w.desired_ops(f, LinearSettings()))
