"""M4L Task 7: the Linear poller (spec §1.3, §2, §4.1, §4.5, §5).

Failure modes, listed before the code (AGENTS.md):

(1) A second delivery for one issue: a replayed poll, the cursor's 5-minute
    overlap, a cursor reset. Expected: one task; the row `admitted` for good.
(2) A crash between M4's admission transaction and `link_task_tx`. Expected:
    the next poll adopts the task through `task_sources(linear, uuid)`; one
    task total.
(3) An issue of an unmapped team. Expected: `unroutable` with the reason, one
    notice (not one per poll); once repos.yaml maps the team, admitted on the
    next poll without a new `updatedAt`.
(4) A teammate labels an issue assigned to me. Expected: `needs_confirmation`
    "labelled by Ana", one notice linking the dashboard (`/app/`); Start
    admits it (`via='api'`); a second Start is a conflict.
(5) Linear cannot say who added the label (history incomplete). Expected:
    fail closed (`needs_confirmation`, "could not tell"); with
    `require_own_label: false` admitted; `auto_start: false` always waits.
(6) `max_open` bypassed. Expected: the next issue `waiting_slot`, no task and
    no detail request for it; a cancelled delivery frees the slot; an issue
    closed while it waited ends `closed`.
(7) M4 refuses admission (no `validation:`). Expected: `refused` with M4's
    reason and fix, no task/workflow/brief row, one notice; admitted once
    the block is added.
(8) M4's start fails after the task exists (the remote is gone). Expected:
    `admitted` with the reason, the task a draft; the next poll retries the
    start and clears the reason. A draft made on purpose (manual pick,
    start=false) is never started by the poller.
(9) Linear rate-limits. Expected: `backoff_until = max(reset, now + poll)`,
    no request while it lasts, the cursor unchanged.
(10) Linear is down (5xx / timeouts). Expected: backoff 60, 120, 240 s; one
    success resets `failures`.
(11) The key is rejected. Expected: paused with the key's fingerprint, one
    notice, no request on later unforced polls; a new key resumes (M4L final
    fixes (1): "Poll now" tries again, without a second notice).
(12) The issue changes after capture. Expected: `changes` names the part,
    one `linear.issue_changed` per new content, no M4 call; Switchboard's own
    comment is not a change; moved to Done -> `detached`, the workflow goes
    on.
(13) The manual pick: an unlabelled, unassigned issue by URL is admitted
    (`via='api'`); another workspace's URL, junk, an issue already delivered
    and a full slot are refused with reasons.
(14) A malformed discovery page. Expected: not an outage: `last_error`, the
    cursor kept, one interval, no failure count.
(15) One oversized issue (a detail answer over the client's cap). Expected:
    that issue `refused` with a reason the operator can read (and one
    notice), the poll otherwise succeeds (no backoff), other issues are
    admitted.
(16) More than 200 updated issues in one poll. Expected: `truncated`, the
    cursor not advanced.
(17) Linear calls off the event loop thread. Expected: none.
(18) A notice lost in a restart (D1). Expected: the notice is a recorded
    `core_to_user` message posted by id, so `resend_undelivered` finds it;
    without Telegram nothing is recorded for it but `notified_json`.
(19) The orchestrator snapshot's Linear block has nothing to read (D5).
    Expected: `kv['linear.poll']` holds on, max_open, the last poll and the
    backoff, written by every poll, never the key.
(20) The daemon loop dies on an error or ignores a kick. Expected: it polls
    again after an exception and a kick runs the outbox pump.
"""

import asyncio
import json
import threading

import pytest

from switchboard.linear import intake as li
from switchboard.linear import records as lrecords
from tests import workflow_fixtures

world = workflow_fixtures.world
outbox_world = workflow_fixtures.outbox_world  # Task 8's rule: both assigned
linear_world = workflow_fixtures.linear_world


def _task_ids(w) -> list[str]:
    return [r[0] for r in w.core.conn.execute("SELECT id FROM tasks ORDER BY rowid")]


# (1)
async def test_my_labelled_issue_is_admitted_once(linear_world):
    w = linear_world
    issue = w.issue("Refuse queueing", labelled_by="me")
    await w.poll()
    row = w.row(issue.id)
    assert row.intake == "admitted" and row.task_id is not None
    assert row.label_added_by_me is True and row.repo == "app"
    task = w.core.get_task(row.task_id)
    assert (task.linear_id, task.workflow) == (issue.identifier, "deliver")
    assert task.title == "Refuse queueing"
    brief = w.w.brief_of(task.id)
    assert (brief["source"], brief["external_ref"]) == ("linear", issue.id)
    assert w.step("plan") is not None
    assert w.workflow()["status"] == "active"
    (admitted,) = w.events("linear.admitted")
    assert admitted["via"] == "linear-label" and admitted["task"] == task.id
    assert admitted["evidence"]["label_added_by_me"] is True
    assert admitted["evidence"]["history_entry"]
    assert row.captured["sha256"] == row.content_sha256
    await w.poll(force=True)  # the replay: the 5-minute overlap sees it again
    w.core.set_kv("linear.cursor", None)  # test only: production never deletes
    await w.poll(force=True)
    assert w.count("tasks") == 1 and w.count("task_sources") == 1
    assert w.row(issue.id).intake == "admitted"
    assert w.notices == []


# (2)
async def test_crash_after_admission_is_adopted(linear_world):
    w = linear_world
    issue = w.issue("x", labelled_by="me")
    w.fail_once(lrecords, "link_task_tx")
    with pytest.raises(workflow_fixtures.SimulatedCrash):
        await w.poll()
    await w.w.settle()
    assert w.row(issue.id).task_id is None and w.count("tasks") == 1
    await w.poll(force=True)
    row = w.row(issue.id)
    assert row.task_id == _task_ids(w)[0] and w.count("tasks") == 1
    assert row.intake == "admitted"
    (adopted,) = w.events("linear.admitted")
    assert adopted["evidence"] == {"adopted": True}
    # The baseline for change detection is taken on the next refresh.
    await w.poll(force=True)
    assert w.row(issue.id).captured is not None
    assert w.row(issue.id).changes == []


# (3)
async def test_unroutable_until_mapped(linear_world):
    w = linear_world
    issue = w.issue("x", team="OPS", labelled_by="me")
    await w.poll()
    row = w.row(issue.id)
    assert row.intake == "unroutable" and "OPS" in row.reason
    assert row.fix == "set `linear_team: OPS` on a repo in repos.yaml"
    assert w.notices == [
        f"Linear {issue.identifier} was not started: team OPS is not mapped to a "
        "repo. Fix: set `linear_team: OPS` on a repo in repos.yaml."
    ]
    await w.poll(force=True)
    assert len(w.notices) == 1
    assert w.linear_fake.detail_requests == []  # unroutable: never fetched
    w.map_team("app", "OPS")
    await w.poll(force=True)
    assert w.row(issue.id).intake == "admitted" and w.count("tasks") == 1


# (4)
async def test_labelled_by_someone_else_needs_confirmation(linear_world):
    w = linear_world
    issue = w.issue("x", labelled_by="ana")
    await w.poll()
    row = w.row(issue.id)
    assert (row.intake, row.reason) == ("needs_confirmation", "labelled by Ana")
    assert row.label_added_by_me is False
    assert w.notices == [
        f"Linear {issue.identifier} (labelled by Ana) is waiting for you: "
        "https://sb.test/app/"
    ]
    await w.poll(force=True)
    assert len(w.notices) == 1 and w.count("tasks") == 0
    adm = await w.intake.start_issue(issue.id)
    await w.w.settle()
    assert adm.started and w.row(issue.id).intake == "admitted"
    assert w.events("linear.admitted")[-1]["via"] == "api"
    with pytest.raises(li.LinearConflict):
        await w.intake.start_issue(issue.id)
    assert w.count("tasks") == 1


# (5)
async def test_incomplete_history_fails_closed(linear_world):
    w = linear_world
    issue = w.issue("x", labelled_by="me", history_complete=False)
    await w.poll()
    row = w.row(issue.id)
    assert row.intake == "needs_confirmation"
    assert row.reason == "Switchboard could not tell who added the label"
    assert row.label_added_by_me is None
    w.with_settings(require_own_label=False)
    w.clock.tick(61)
    w.linear_fake.comment(issue.id, "bump", by="ana")  # a new updatedAt
    await w.poll()
    assert w.row(issue.id).intake == "admitted"


async def test_label_set_at_creation_by_me_is_mine(linear_world):
    w = linear_world
    mine = w.issue("mine", labelled_by="creation", creator="me")
    theirs = w.issue("theirs", labelled_by="creation", creator="ana")
    await w.poll()
    assert w.row(mine.id).intake == "admitted"
    assert w.row(theirs.id).intake == "needs_confirmation"
    assert w.row(theirs.id).reason == "labelled by someone else"


async def test_auto_start_off(linear_world):
    w = linear_world.with_settings(auto_start=False)
    issue = w.issue("x", labelled_by="me")
    await w.poll()
    row = w.row(issue.id)
    assert (row.intake, row.reason) == ("needs_confirmation", "auto_start is off")
    assert w.count("tasks") == 0
    await w.intake.start_issue(issue.id)
    assert w.row(issue.id).intake == "admitted"


# (6)
async def test_slot_limit(linear_world):
    w = linear_world.with_settings(max_open=1)
    a = w.issue("a", labelled_by="me")
    b = w.issue("b", labelled_by="me")
    await w.poll()
    assert w.row(a.id).intake == "admitted"
    row = w.row(b.id)
    assert row.intake == "waiting_slot" and w.count("tasks") == 1
    assert row.reason == "1 Linear deliveries are open"
    assert ("SbIssue", b.id) not in w.linear_fake.detail_requests
    assert li.open_count(w.core) == 1
    await w.poll(force=True)
    assert w.row(b.id).intake == "waiting_slot" and w.count("tasks") == 1
    await w.cancel(w.row(a.id).task_id)
    assert li.open_count(w.core) == 0
    await w.poll(force=True)
    assert w.row(b.id).intake == "admitted" and w.count("tasks") == 2
    assert w.row(a.id).intake == "admitted"  # one delivery per issue, for good


async def test_issue_closed_while_waiting_is_closed(linear_world):
    w = linear_world.with_settings(max_open=1)
    a = w.issue("a", labelled_by="me")
    b = w.issue("b", labelled_by="me")
    await w.poll()
    w.linear_fake.move(b.id, "Done")
    await w.cancel(w.row(a.id).task_id)
    w.clock.tick(61)
    await w.poll()
    row = w.row(b.id)
    assert row.intake == "closed" and row.task_id is None
    assert row.reason == f"{b.identifier} is Done in Linear"
    assert w.count("tasks") == 1


# (7)
async def test_refused_admission_writes_nothing_then_succeeds(linear_world):
    w = linear_world
    w.w.break_("no_validation")
    issue = w.issue("x", labelled_by="me")
    await w.poll()
    row = w.row(issue.id)
    assert row.intake == "refused"
    assert row.reason == "repo 'app' has no validation block"
    assert row.fix.startswith("add a `validation:` block to repos.yaml")
    assert [w.count(t) for t in ("tasks", "workflows", "task_sources")] == [0, 0, 0]
    assert w.notices == [
        f"Linear {issue.identifier} was not started: repo 'app' has no validation "
        f"block. Fix: {row.fix}."
    ]
    await w.poll(force=True)
    assert len(w.notices) == 1 and w.count("tasks") == 0
    w.w.fix("no_validation")
    await w.poll(force=True)
    assert w.row(issue.id).intake == "admitted" and w.count("tasks") == 1


# (8)
async def test_failed_start_is_retried(linear_world):
    w = linear_world
    w.w.break_("remote_gone")
    issue = w.issue("x", labelled_by="me")
    await w.poll()
    row = w.row(issue.id)
    assert row.intake == "admitted" and row.task_id is not None
    assert row.reason and "could not fetch origin/main" in row.reason
    assert w.workflow()["status"] == "draft"
    await w.poll(force=True)
    assert w.workflow()["status"] == "draft" and w.row(issue.id).reason
    w.w.fix("remote_gone")
    await w.poll(force=True)
    assert w.workflow()["status"] == "active"
    assert w.row(issue.id).reason is None and w.step("plan") is not None
    assert w.count("tasks") == 1


# (9)
async def test_rate_limit_backoff_and_cursor(linear_world):
    w = linear_world
    w.issue("x", labelled_by="me")
    await w.poll()
    cursor = w.core.get_kv("linear.cursor")
    assert cursor is not None
    w.clock.tick(61)  # now = T0 + 61 s
    w.linear_fake.fail("SbDiscover", "ratelimited", reset_ms=w.epoch_ms(61 + 300))
    st = await w.poll()
    # max(reset, now + poll_seconds) = max(T0 + 361 s, T0 + 121 s)
    assert st.backoff_until == w.iso(361)
    assert st.last_error == "rate limited by Linear" and st.failures == 0
    n = len(w.linear_fake.requests)
    w.clock.tick(120)
    await w.poll()
    assert len(w.linear_fake.requests) == n  # nothing sent during backoff
    assert w.core.get_kv("linear.cursor") == cursor
    assert 0 < w.intake.next_delay() <= 180
    w.clock.tick(181)
    st = await w.poll()
    assert st.backoff_until is None and st.last_error is None


async def test_low_budget_waits_for_the_reset(linear_world):
    w = linear_world
    w.linear_fake.remaining = 5
    st = await w.poll()
    assert st.rate_remaining == 5
    assert st.backoff_until == st.rate_reset_at is not None


# (10)
async def test_unavailable_backoff_doubles_and_resets(linear_world):
    w = linear_world
    delays = []
    for _ in range(3):
        w.linear_fake.fail("SbViewer", "http500")
        st = await w.poll(force=True)
        delays.append(st.backoff_until)
    assert delays == [w.iso(60), w.iso(120), w.iso(240)]
    assert st.failures == 3 and st.last_error == "SbViewer: Linear answered 500"
    assert w.linear_fake.CANARY not in json.dumps(w.core.get_kv("linear.poll"))
    w.linear_fake.fail("SbDiscover", "timeout")
    st = await w.poll(force=True)
    assert st.failures == 4 and st.backoff_until == w.iso(480)
    st = await w.poll(force=True)
    assert st.failures == 0 and st.backoff_until is None and st.signed_in


async def test_backoff_is_capped_at_thirty_minutes(linear_world):
    w = linear_world
    for _ in range(8):
        w.linear_fake.fail("SbViewer", "connect")
        st = await w.poll(force=True)
    assert st.failures == 8 and st.backoff_until == w.iso(1800)


# (11)
async def test_auth_failure_pauses_and_notifies_once(linear_world):
    w = linear_world
    w.linear_fake.fail("SbViewer", "http401", times=99)
    st = await w.poll()
    assert not st.signed_in and st.auth_failed_fingerprint
    assert st.problem == "Linear rejected the API key"
    assert st.fix == "switchboard linear login"
    await w.poll(force=True)
    assert w.notices == [
        "Linear rejected the API key; Switchboard stopped reading Linear. Fix: "
        "switchboard linear login"
    ]
    # M4L final fixes (1), deliberate: "Poll now" (force) tries the key
    # again (the viewer and its confirmation) without a second notice;
    # unforced polls send nothing while the key file is unchanged.
    n = len(w.linear_fake.requests)
    await w.poll(force=True)
    assert len(w.linear_fake.requests) == n + 2 and len(w.notices) == 1
    n = len(w.linear_fake.requests)
    w.clock.tick(3600)
    await w.poll()
    await w.poll()
    assert len(w.linear_fake.requests) == n
    w.linear_fake.clear_faults()
    w.write_key("lin_api_" + "Z" * 40)
    st = await w.poll(force=True)
    assert st.signed_in and st.auth_failed_fingerprint is None
    assert st.viewer_name == "Mustafa" and st.workspace == "Acme"
    kv = w.core.get_kv("linear.poll")
    assert "lin_api_" not in kv


async def test_missing_key_is_reported_not_polled(linear_world):
    w = linear_world
    (w.key_dir / "api_key").rename(w.key_dir / "api_key.moved")
    st = await w.poll()
    assert st.configured and not st.signed_in
    assert st.problem == f"no API key in {w.key_dir}"
    assert st.fix == "switchboard linear login"
    assert w.linear_fake.requests == []


# (12)
async def test_changes_after_capture_are_flagged_not_acted_on(linear_world):
    w = linear_world
    issue = w.issue("x", labelled_by="me", description="old text")
    await w.poll()
    task_id = w.row(issue.id).task_id
    steps = w.steps()
    w.own_comment(issue.id, task_id, "Switchboard: plan approved")
    w.clock.tick(61)
    await w.poll()
    assert w.row(issue.id).changes == [] and w.row(issue.id).changed_at is None
    w.linear_fake.edit(issue.id, description="new text")
    w.clock.tick(61)
    await w.poll()
    row = w.row(issue.id)
    assert row.changes == ["description"] and row.changed_at
    assert len(w.events("linear.issue_changed")) == 1
    await w.poll(force=True)
    assert len(w.events("linear.issue_changed")) == 1
    w.linear_fake.comment(issue.id, "also this", by="ana")
    w.clock.tick(61)
    await w.poll()
    assert w.row(issue.id).changes == ["description", "comments: +1"]
    assert len(w.events("linear.issue_changed")) == 2
    assert w.steps() == steps
    w.linear_fake.move(issue.id, "Done")
    w.clock.tick(61)
    await w.poll()
    assert w.row(issue.id).detached == "moved to Done in Linear"
    assert w.workflow()["status"] in ("active", "waiting_operator")
    assert w.row(issue.id).state_name == "Done"
    for ev in w.events("linear.issue_changed") + w.events("linear.detached"):
        assert "new text" not in json.dumps(ev) and "also this" not in json.dumps(ev)


async def test_detached_reasons(linear_world):
    w = linear_world
    a = w.issue("a", labelled_by="me")
    b = w.issue("b", labelled_by="me")
    await w.poll()
    w.linear_fake.assign(a.id, "ana")
    w.linear_fake.remove_label(b.id, "switchboard")
    w.clock.tick(61)
    await w.poll()
    assert w.row(a.id).detached == "unassigned in Linear"
    assert w.row(b.id).detached == "the `switchboard` label was removed"
    w.linear_fake.issues.pop(a.id)  # deleted, or no longer visible to the key
    w.linear_fake.assign(b.id, w.me)
    w.linear_fake.add_label(b.id, "switchboard")
    w.clock.tick(61)
    await w.poll()
    assert w.row(a.id).detached == "no longer visible to the API key"
    assert w.row(b.id).detached is None
    assert [e["detached"] for e in w.events("linear.detached")] == [
        "unassigned in Linear",
        "the `switchboard` label was removed",
        "no longer visible to the API key",
        None,
    ]


# (13)
async def test_manual_pick(linear_world):
    w = linear_world.with_settings(max_open=2)
    issue = w.issue("picked", labelled_by=None, assignee=None, creator="ana")
    adm = await w.intake.deliver(
        f"https://linear.app/acme/issue/{issue.identifier}/picked",
        start=True, by="operator", via="api",
    )  # fmt: skip
    await w.w.settle()
    assert adm.started and w.row(issue.id).intake == "admitted"
    assert w.row(issue.id).assigned_to_me is False
    assert w.events("linear.admitted")[-1]["via"] == "api"
    with pytest.raises(li.LinearPickRefused) as other:
        await w.intake.deliver(
            "https://linear.app/other/issue/ENG-9", start=True, by="operator", via="api"
        )
    assert str(other.value) == (
        "that issue is in workspace other, not acme; fix: paste an issue id like "
        "ENG-123 or its linear.app URL"
    )
    with pytest.raises(li.LinearPickRefused):
        await w.intake.deliver("not an issue", start=True, by="operator", via="api")
    with pytest.raises(li.LinearPickRefused) as missing:
        await w.intake.deliver("ENG-99", start=True, by="operator", via="api")
    assert "ENG-99" in missing.value.reason
    with pytest.raises(li.LinearConflict) as again:
        await w.intake.deliver(issue.identifier, start=True, by="operator", via="api")
    assert str(again.value) == (
        f"{issue.identifier} was already delivered as task {w.row(issue.id).task_id}"
    )
    # A draft on purpose: never started by the poller.
    draft = w.issue("draft", labelled_by=None)
    adm = await w.intake.deliver(draft.id, start=False, by="operator", via="api")
    assert not adm.started and w.row(draft.id).reason is None
    await w.poll(force=True)
    assert w.workflow(adm.task.id)["status"] == "draft"
    third = w.issue("third", labelled_by=None)
    with pytest.raises(li.LinearConflict) as full:
        await w.intake.deliver(third.identifier, start=True, by="operator", via="api")
    assert str(full.value) == "2 Linear deliveries are open"
    assert w.count("tasks") == 2
    await w.poll(force=True)  # an unlabelled pick never auto-admits
    # M4L final fixes (13), deliberate: a refused pick stores nothing (it
    # used to leave a `waiting_slot` row in Needs you for good).
    assert lrecords.get_issue(w.core, third.id) is None and w.count("tasks") == 2


async def test_manual_pick_of_an_unmapped_team_is_refused(linear_world):
    w = linear_world
    issue = w.issue("x", team="OPS", labelled_by=None)
    with pytest.raises(li.LinearPickRefused) as exc:
        await w.intake.deliver(issue.identifier, start=True, by="operator", via="api")
    assert exc.value.reason == "team OPS is not mapped to a repo"
    assert w.notices == []  # the operator sees the refusal directly
    assert lrecords.get_issue(w.core, issue.id) is None  # final fixes (13)


async def test_manual_pick_admission_refused_raises_m4s_refusal(linear_world):
    from switchboard.workflow.intake import AdmissionRefused

    w = linear_world
    w.w.break_("no_validation")
    issue = w.issue("x", labelled_by=None)
    with pytest.raises(AdmissionRefused):
        await w.intake.deliver(issue.identifier, start=True, by="operator", via="api")
    # M4L final fixes (13), deliberate: no `refused` row for a manual pick.
    assert lrecords.get_issue(w.core, issue.id) is None and w.count("tasks") == 0


async def test_manual_pick_with_the_key_rejected(linear_world):
    w = linear_world
    # M4L final fixes (19), deliberate: the rejection is confirmed (two
    # faults) and then recorded as the poll records it: paused, one notice.
    w.linear_fake.fail("SbViewer", "http401", times=2)
    with pytest.raises(li.LinearPickRefused) as exc:
        await w.intake.deliver("ENG-1", start=True, by="operator", via="api")
    assert (exc.value.reason, exc.value.fix) == (
        "Linear rejected the API key",
        "switchboard linear login",
    )
    st = w.intake.status()
    assert st.auth_failed_fingerprint and not st.signed_in
    assert st.problem == "Linear rejected the API key"
    assert len(w.notices) == 1
    n = len(w.linear_fake.requests)
    with pytest.raises(li.LinearPickRefused):
        await w.intake.deliver("ENG-1", start=True, by="operator", via="api")
    await w.poll()
    assert len(w.linear_fake.requests) == n and len(w.notices) == 1


async def test_final_manual_pick_with_one_stray_auth_error(linear_world):
    w = linear_world
    w.linear_fake.fail("SbViewer", "http401")  # once: the confirmation succeeds
    with pytest.raises(li.LinearPickRefused) as exc:
        await w.intake.deliver("ENG-1", start=True, by="operator", via="api")
    assert exc.value.fix == "try again"
    assert w.intake.status().auth_failed_fingerprint is None
    assert w.notices == []


async def test_final_start_with_the_key_rejected_pauses(linear_world):
    w = linear_world
    issue = w.issue("x", labelled_by="ana")
    await w.poll()
    assert w.row(issue.id).intake == "needs_confirmation"
    sent = len(w.notices)
    w.linear_fake.fail("SbViewer", "autherror", times=2)
    with pytest.raises(li.LinearPickRefused):
        await w.intake.start_issue(issue.id)
    assert w.intake.status().auth_failed_fingerprint
    assert len(w.notices) == sent + 1
    assert w.row(issue.id).intake == "needs_confirmation"


# (14)
async def test_malformed_page_keeps_cursor(linear_world):
    w = linear_world
    w.issue("x", labelled_by="me")
    await w.poll()
    cursor = w.core.get_kv("linear.cursor")
    bad = w.issue("bad", labelled_by="me")
    w.linear_fake.tamper(bad.id, identifier="not an identifier")
    w.clock.tick(61)
    st = await w.poll()
    assert st.last_error == "Linear refused a query (MALFORMED)"
    assert st.failures == 0 and st.backoff_until == w.iso(61 + 60)
    assert w.core.get_kv("linear.cursor") == cursor


# (15)
async def test_oversized_issue_is_refused_per_issue(linear_world):
    w = linear_world
    big = w.issue("big", labelled_by="me")
    ok = w.issue("ok", labelled_by="me")
    w.linear_fake.fail("SbIssue", "huge")  # the first detail fetch: big's
    st = await w.poll()
    assert st.failures == 0 and st.backoff_until is None and st.last_error is None
    row = w.row(big.id)
    assert row.intake == "refused" and row.task_id is None
    assert row.reason == (
        f"Linear's answer for {big.identifier} was larger than Switchboard reads"
    )
    assert row.fix
    assert w.row(ok.id).intake == "admitted"
    assert w.notices == [
        f"Linear {big.identifier} was not started: {row.reason}. Fix: {row.fix}."
    ]
    assert w.core.get_kv("linear.cursor") is not None
    await w.poll(force=True)  # re-considered: the answer fits now
    assert w.row(big.id).intake == "admitted"


async def test_oversized_tracked_answer_is_split(linear_world):
    w = linear_world
    a = w.issue("a", labelled_by="me")
    b = w.issue("b", labelled_by="me")
    await w.poll()
    w.linear_fake.edit(b.id, description="changed")
    w.linear_fake.fail("SbTracked", "huge", times=2)  # the batch, then a's half
    w.linear_fake.fail("SbIssue", "huge")  # a's own answer is too large as well
    w.clock.tick(61)
    st = await w.poll()
    assert st.failures == 0 and st.backoff_until is None
    assert st.skipped == [f"{a.identifier}: Linear's answer was too large to check"]
    assert w.row(b.id).changes == ["description"]


# (16)
async def test_more_than_200_updated_issues_keep_the_cursor(linear_world):
    w = linear_world.with_settings(max_open=1)
    for n in range(201):
        w.issue(f"i{n}", labelled_by="me")
    st = await w.poll()
    assert st.truncated and w.core.get_kv("linear.cursor") is None
    assert w.count("linear_issues") == 200 and w.count("tasks") == 1
    paging = w.core.get_kv("linear.discover_pass")
    # A failure while the pass resumes moves neither the pass nor the cursor.
    w.linear_fake.fail("SbDiscover", "http500")
    await w.poll(force=True)
    assert w.core.get_kv("linear.discover_pass") == paging
    assert w.core.get_kv("linear.cursor") is None
    st = await w.poll(force=True)  # the pass goes on where it stopped
    assert not st.truncated and w.count("linear_issues") == 201
    assert w.core.get_kv("linear.cursor") == "2026-10-05T09:00:00.000+00:00"
    assert w.core.get_kv("linear.discover_pass") == "{}"


async def test_the_cursor_never_passes_the_pass_start(linear_world):
    w = linear_world
    w.clock.tick(600)
    w.issue("future", labelled_by="me")  # Linear's clock ahead of ours
    w.clock.tick(-600)
    await w.poll()
    assert w.core.get_kv("linear.cursor") == "2026-10-05T09:00:00.000+00:00"


# (17)
async def test_linear_calls_stay_on_the_loop_thread(linear_world):
    w = linear_world
    w.issue("x", labelled_by="me")
    await w.poll()
    w.clock.tick(61)
    await w.poll()
    assert w.linear_fake.threads == {threading.get_ident()}


# (18)
async def test_notices_are_recorded_messages(linear_world):
    w = linear_world
    issue = w.issue("x", labelled_by="ana")
    await w.poll()
    (mid,) = w.w.notices
    msg = w.core.get_message(mid)
    assert (msg.direction, msg.channel) == ("core_to_user", "telegram")
    assert [m.id for m in w.core.undelivered_messages("core_to_user", "telegram")] == [
        mid
    ]
    assert w.row(issue.id).notified == ["needs_confirmation"]


async def test_without_telegram_notices_are_only_marked(linear_world):
    w = linear_world.without_telegram()
    issue = w.issue("x", labelled_by="ana")
    await w.poll()
    assert w.row(issue.id).notified == ["needs_confirmation"]
    assert w.core.undelivered_messages("core_to_user", "telegram") == []


# (19)
async def test_poll_record_for_the_snapshot(linear_world):
    w = linear_world.with_settings(max_open=2)
    await w.poll()
    rec = json.loads(w.core.get_kv("linear.poll"))
    assert rec["on"] is True and rec["max_open"] == 2
    assert rec["last_poll_at"] == w.iso(0) and rec["backoff_until"] is None
    assert rec["signed_in"] is True and rec["viewer_name"] == "Mustafa"
    w.clock.tick(5)
    w.linear_fake.fail("SbViewer", "http500")
    await w.poll(force=True)
    rec = json.loads(w.core.get_kv("linear.poll"))
    assert rec["backoff_until"] == w.iso(65) and rec["last_poll_at"] == w.iso(5)
    assert w.intake.status().backoff_until == w.iso(65)


# (20)
async def test_forever_survives_errors_and_pumps_on_a_kick(linear_world, monkeypatch):
    # M4L final fixes (20): driven by events with a generous deadline, not
    # by short wall-clock loops (robust under full-suite load).
    w = linear_world
    calls = []
    long_wait, pumped = asyncio.Event(), asyncio.Event()

    async def poll_once(*, force: bool = False):
        calls.append("poll")
        if len(calls) == 1:
            raise RuntimeError("boom")
        return w.intake.status()

    def next_delay() -> float:
        if calls.count("poll") < 2:
            return 0.05  # the failed poll is followed by another one soon
        long_wait.set()  # the loop now waits for the next poll or a kick
        return 3600.0

    monkeypatch.setattr(w.intake, "poll_once", poll_once)
    monkeypatch.setattr(w.intake, "next_delay", next_delay)
    pumps = w.count_pumps()
    counted = w.outbox.pump

    async def pump(client):
        try:
            return await counted(client)
        finally:
            pumped.set()

    monkeypatch.setattr(w.outbox, "pump", pump)
    task = asyncio.create_task(w.intake.forever())
    await asyncio.wait_for(long_wait.wait(), 30)
    assert calls.count("poll") == 2 and pumps == [0]
    source = li.LinearSource(w.intake.kick)
    await source.on_delivered(w.core.get_task(_seed_task(w)), {})
    await asyncio.wait_for(pumped.wait(), 30)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert pumps == [1] and calls.count("poll") == 2  # the kick only pumped
    assert source.name == "linear"


def _seed_task(w) -> str:
    return w.core.create_task("t", "app").id


async def test_pump_now_runs_only_the_outbox(linear_world):
    w = linear_world
    pumps = w.count_pumps()
    await w.intake.pump_now()
    assert pumps == [1] and "SbDiscover" not in w.linear_fake.requests
    w.linear_fake.fail("SbViewer", "http401")
    await w.poll()
    assert pumps == [1]  # the poll stopped at the viewer
    await w.intake.pump_now()  # paused: no request, no pump
    assert pumps == [1]


# The real outbox (Task 8) inside the poll: the plan-approved write-back
# goes out on the next poll, and Switchboard's own comment never counts as
# a change of the issue.
async def test_poll_pumps_the_outbox_and_ignores_its_own_comment(linear_world):
    w = linear_world
    issue = w.issue("x", labelled_by="me")
    await w.poll()
    task_id = w.row(issue.id).task_id
    await w.approve_plan(task_id)
    w.clock.tick(61)
    await w.poll()
    heads = w.linear_fake.comment_heads(issue.id)
    assert len(heads) == 1 and w.linear_fake.state_of(issue.id) == "In Progress"
    assert len(lrecords.own_comment_ids(w.core, issue.id)) == 1
    w.clock.tick(61)
    await w.poll()
    assert w.row(issue.id).changes == [] and w.row(issue.id).changed_at is None
    assert w.row(issue.id).detached is None
    assert len(w.linear_fake.comment_heads(issue.id)) == 1


# M4L final fixes (1): only a rejected key pauses Linear, and only once a
# viewer query confirms it. A FORBIDDEN (or HTTP 403) answer is one refusal:
# the op fails visibly (the operator can retry it), the issue is refused with
# the reason. Any change of the key file (a new key, or the same key written
# again by `linear login`) and "Poll now" (force) lift the pause.
# Failure modes: one per-issue permission refusal stops every poll and pump
# for good; a same-key re-login does nothing; "Poll now" does nothing; one
# stray 401 on a mutation pauses Linear although the key works.
async def _approved(w, title: str = "x"):
    issue = w.issue(title, labelled_by="me")
    await w.poll()
    task_id = w.row(issue.id).task_id
    assert task_id is not None
    await w.approve_plan(task_id)
    w.clock.tick(61)
    return issue, task_id


async def test_final_forbidden_write_fails_that_op_only(linear_world):
    from switchboard.linear import outbox as ob

    w = linear_world
    issue, task_id = await _approved(w)
    w.linear_fake.fail("SbCommentCreate", "forbidden")
    st = await w.poll()
    assert st.signed_in and st.auth_failed_fingerprint is None and st.problem is None
    ops = {(o.kind, o.milestone): o for o in ob.ops_for_task(w.core, task_id)}
    comment = ops[("comment", "plan_approved")]
    assert (comment.state, comment.error) == (
        "failed",
        "Linear refused it (FORBIDDEN)",
    )
    assert ops[("state", "plan_approved")].state == "succeeded"
    assert w.notices == []  # no "key rejected" notice
    other = w.issue("second", labelled_by="me")
    w.clock.tick(61)
    await w.poll()
    assert w.row(other.id).task_id is not None  # Linear is still read
    w.outbox.retry(comment.id, by="operator")
    await w.intake.pump_now()
    assert ob.get_op(w.core, comment.id).state == "succeeded"
    assert len(w.linear_fake.comment_heads(issue.id)) == 1


async def test_final_http403_write_fails_that_op_only(linear_world):
    from switchboard.linear import outbox as ob

    w = linear_world
    _, task_id = await _approved(w)
    w.linear_fake.fail("SbCommentCreate", "http403")
    st = await w.poll()
    assert st.signed_in and st.auth_failed_fingerprint is None
    op = next(o for o in ob.ops_for_task(w.core, task_id) if o.kind == "comment")
    assert (op.state, op.error) == ("failed", "Linear refused it (FORBIDDEN)")


async def test_final_forbidden_issue_is_refused_with_a_reason(linear_world):
    w = linear_world
    issue = w.issue("x", labelled_by="me")
    w.linear_fake.fail("SbIssue", "forbidden")
    st = await w.poll()
    assert st.signed_in and st.auth_failed_fingerprint is None
    row = w.row(issue.id)
    assert row.intake == "refused" and row.task_id is None
    assert row.reason == f"Linear refused to send {issue.identifier} (FORBIDDEN)"
    w.clock.tick(61)
    await w.poll()
    assert w.row(issue.id).task_id is not None  # tried again next poll


async def test_final_forbidden_query_backs_off_without_pausing(linear_world):
    w = linear_world
    w.linear_fake.fail("SbDiscover", "http403")
    st = await w.poll()
    assert st.auth_failed_fingerprint is None and st.problem is None
    assert st.last_error == "Linear refused a query (FORBIDDEN)"
    assert st.backoff_until == w.iso(60) and st.failures == 0


async def test_final_one_auth_error_is_confirmed_before_pausing(linear_world):
    from switchboard.linear import outbox as ob

    w = linear_world
    issue, task_id = await _approved(w)
    w.linear_fake.fail("SbCommentCreate", "autherror")  # once: the key still works
    st = await w.poll()
    assert st.auth_failed_fingerprint is None and st.problem is None
    assert w.notices == []
    w.clock.tick(120)
    st = await w.poll()
    assert st.signed_in and st.last_error is None
    op = next(o for o in ob.ops_for_task(w.core, task_id) if o.kind == "comment")
    assert op.state == "succeeded"
    assert len(w.linear_fake.comment_heads(issue.id)) == 1


async def test_final_same_key_rewritten_lifts_the_pause(linear_world):
    from tests.workflow_fixtures import LINEAR_KEY

    w = linear_world
    w.linear_fake.fail("SbViewer", "http401", times=2)  # the poll and its confirmation
    st = await w.poll()
    assert st.auth_failed_fingerprint and not st.signed_in
    n = len(w.linear_fake.requests)
    w.clock.tick(3600)
    await w.poll()
    assert len(w.linear_fake.requests) == n  # paused
    w.write_key(LINEAR_KEY)  # `linear login` with the same key
    st = await w.poll()
    assert st.signed_in and st.auth_failed_fingerprint is None


async def test_final_poll_now_lifts_the_pause(linear_world):
    w = linear_world
    w.linear_fake.fail("SbViewer", "http401", times=2)
    st = await w.poll()
    assert st.auth_failed_fingerprint
    await w.intake.pump_now()
    n = len(w.linear_fake.requests)
    await w.poll()
    assert len(w.linear_fake.requests) == n
    st = await w.poll(force=True)
    assert st.signed_in and st.auth_failed_fingerprint is None
    assert len(w.notices) == 1


# end M4L final fixes (1)


# M4L final fixes (2): waiting rows are re-considered before anything else
# and on their own budget; rows that can never auto-admit (a delivered one,
# an unlabelled or unassigned one) are filtered out in SQL.
# Failure mode: 21 older unroutable issues fill RECONSIDER_LIMIT and the
# waiting issue never gets the freed slot.
async def test_final_waiting_rows_are_not_starved(linear_world):
    w = linear_world.with_settings(max_open=1)
    for i in range(li.RECONSIDER_LIMIT + 1):
        w.issue(f"ops {i}", team="OPS", labelled_by="me")
    await w.poll()
    a = w.issue("eng A", labelled_by="me")
    w.clock.tick(61)
    await w.poll()
    b = w.issue("eng B", labelled_by="me")
    w.clock.tick(61)
    await w.poll()
    assert w.row(b.id).intake == "waiting_slot"
    # Older label-lost rows that cannot auto-admit do not crowd it out either.
    with w.core.tx():
        w.core.conn.execute(
            "UPDATE linear_issues SET labelled = 0 WHERE team_key = 'OPS'"
        )
    await w.cancel(w.row(a.id).task_id)
    w.clock.tick(61)
    await w.poll()
    assert w.row(b.id).intake == "admitted"


# M4L final fixes (14): Start with every slot taken keeps the row waiting
# for confirmation (one Start once a slot is free, not two).
async def test_final_start_with_full_slots_keeps_needs_confirmation(linear_world):
    w = linear_world.with_settings(max_open=1)
    b = w.issue("b", labelled_by="ana")
    await w.poll()
    assert w.row(b.id).intake == "needs_confirmation"
    a = w.issue("a", labelled_by="me")
    w.clock.tick(61)
    await w.poll()
    assert w.row(a.id).task_id is not None
    with pytest.raises(li.LinearConflict) as full:
        await w.intake.start_issue(b.id)
    assert str(full.value) == "1 Linear deliveries are open"
    row = w.row(b.id)
    assert (row.intake, row.reason) == ("needs_confirmation", "labelled by Ana")
    await w.cancel(w.row(a.id).task_id)
    adm = await w.intake.start_issue(b.id)
    assert adm.task is not None and w.row(b.id).intake == "admitted"


# M4L final fixes (15): rows waiting for the operator (needs_confirmation,
# unroutable) are re-read through the tracked query; one closed, unlabelled,
# unassigned or gone in Linear leaves Needs you (intake `closed`, reason).
# Failure mode: a stale row sits in Needs you after the issue was closed.
async def test_final_stale_waiting_rows_are_refreshed(linear_world):
    w = linear_world
    done = w.issue("done", labelled_by="ana")
    unlabelled = w.issue("unlabelled", labelled_by="ana")
    unassigned = w.issue("unassigned", team="OPS", labelled_by="me")
    kept = w.issue("kept", labelled_by="ana")
    await w.poll()
    assert w.row(done.id).intake == "needs_confirmation"
    assert w.row(unassigned.id).intake == "unroutable"
    w.linear_fake.move(done.id, "Done")
    w.linear_fake.remove_label(unlabelled.id, "switchboard")
    w.linear_fake.assign(unassigned.id, None)
    w.clock.tick(61)
    await w.poll()
    rows = {r.issue_id: r for r in lrecords.list_issues(w.core)}
    assert (rows[done.id].intake, rows[done.id].reason) == (
        "closed",
        f"{done.identifier} is Done in Linear",
    )
    assert (rows[unlabelled.id].intake, rows[unlabelled.id].reason) == (
        "closed",
        "the `switchboard` label was removed",
    )
    assert (rows[unassigned.id].intake, rows[unassigned.id].reason) == (
        "closed",
        "unassigned in Linear",
    )
    assert rows[kept.id].intake == "needs_confirmation"
    assert w.count("tasks") == 0


# M4L final fixes (6): an op's unexpected error no longer fails the whole
# poll. Failure mode: the cursor never advances and every poll repeats.
async def test_final_an_op_error_does_not_fail_the_poll(linear_world, monkeypatch):
    from switchboard.linear.client import LinearClient

    async def boom(self, team_id):
        raise RuntimeError("boom")

    w = linear_world
    issue, _ = await _approved(w)
    monkeypatch.setattr(LinearClient, "team_states", boom)
    cursor = w.core.get_kv("linear.cursor")
    later = w.issue("later", labelled_by="me")
    st = await w.poll()
    assert st.signed_in and st.last_error is None and st.backoff_until is None
    assert w.core.get_kv("linear.cursor") != cursor
    assert w.row(later.id).task_id is not None
    assert len(w.linear_fake.comment_heads(issue.id)) == 1
