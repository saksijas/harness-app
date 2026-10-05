"""M4L scenario 1 (plan Task 13; spec U1, U2, U7, U11, U12, U18): labelled
issues become deliveries, exactly once; unroutable, needs-confirmation and
slot waits; the manual pick; the orchestrator's wake rule.

Failure modes pinned:
(1) a second task for one issue: a replayed poll, the cursor overlap, a
    crash between M4's admission and `linear_issues.task_id`;
(2) a teammate's label starting work (Ana labels an issue assigned to the
    operator: it waits for the operator's Start);
(3) a slot bypass: the poll, Start, the manual pick and the orchestrator all
    respect `max_open` (drafts count), and a freed slot goes to the oldest
    waiting issue first;
(4) a routing fix in repos.yaml not re-considered without a Linear update;
(5) a draft started from a non-user wake (the orchestrator's `run_idle`);
(6) Telegram silence for an issue that cannot start (unroutable,
    needs confirmation), or a second notice for the same reason on replay;
(7) a pasted URL of another workspace admitted;
(8) the Linear key in the artifact.

As built vs the plan's text: the needs-confirmation notice links the
dashboard at `/app/` (the inbox is on the overview; there is no
`/app/inbox`); the API is driven with the Tailscale headers (`w.api`).
"""

import json
from datetime import timedelta

from switchboard.linear import records as lrecords
from switchboard.orchestrator.tools import DRAFT_NOTE
from tests.e2e.m4_harness import ARTIFACTS, BASE_URL, notices
from tests.e2e.m4l_harness import KEY, LinearWorld


class LinkCrash(RuntimeError):
    """The daemon dying between M4's admission and the Linear link."""


def tool_json(result: dict) -> dict:
    return json.loads(result["content"][0]["text"])


def test_m4l_intake(tmp_path, monkeypatch):
    w = LinearWorld(tmp_path, monkeypatch, linear={"max_open": 2})
    w.start()
    try:
        _scenario(w, monkeypatch)
    finally:
        w.stop()
    text = (ARTIFACTS / "m4l_intake.e2e.json").read_text()
    assert KEY not in text and KEY[8:20] not in text  # (8)


def _state(w: LinearWorld, **extra) -> dict:
    """What a checkpoint records in this multi-delivery scenario: the Linear
    snapshot, every task (title, status, workflow), the Telegram lines."""

    def read() -> list[list]:
        return [
            [r["title"], r["status"], r["wf"]]
            for r in w.core.conn.execute(
                "SELECT t.title, t.status, w.status AS wf FROM tasks t"
                " LEFT JOIN workflows w ON w.task_id = t.id ORDER BY t.rowid"
            )
        ]

    return {
        "linear": w.linear_snapshot(),
        "tasks": w.call(read),
        "telegram": w.telegram_settled(),
        **extra,
    }


def _scenario(w: LinearWorld, monkeypatch) -> None:
    # Distinct updatedAt per issue: discovery handles them oldest first.
    mine = w.issue("Refuse queueing a locked task", labelled_by="me")
    w.clock.advance(timedelta(minutes=1))
    ops = w.issue("Rotate logs", team="OPS", labelled_by="me")
    w.clock.advance(timedelta(minutes=1))
    anas = w.issue("Speed up the inbox", labelled_by="ana")
    w.poll()
    rows = {r[0]: r for r in w.linear_rows()}
    assert rows[mine.identifier][1] == "admitted"
    assert rows[ops.identifier][1] == "unroutable"
    assert rows[anas.identifier][1:3] == ["needs_confirmation", "labelled by Ana"]
    assert w.telegram_settled() == [  # (6)
        f"Linear {ops.identifier} was not started: team OPS is not mapped to a "
        "repo. Fix: set `linear_team: OPS` on a repo in repos.yaml.",
        f"Linear {anas.identifier} (labelled by Ana) is waiting for you: "
        f"{BASE_URL}/app/",
    ]
    w.record("first poll", **_state(w))

    w.poll()  # (1)(6) replay: nothing new, no second notice
    assert len(w.tasks()) == 1 and len(notices(w)) == 2
    assert w.telegram_settled() == w.telegram_texts()[:2]

    # (2) Ana's waits for the operator; a slot is free (max_open 2): Start.
    r = w.api("POST", f"/api/linear/issues/{anas.id}/start")
    assert r.status_code == 201, r.text
    w.settle()
    assert w.row(anas.id)["intake"] == "admitted" and len(w.tasks()) == 2
    assert w.call(lrecords.admitted_via, w.core, anas.id) == "api"
    again = w.api("POST", f"/api/linear/issues/{anas.id}/start")
    assert again.status_code == 409, again.text  # not waiting any more

    # (3) Both slots taken: the next labelled issue waits.
    w.clock.advance(timedelta(minutes=1))
    third = w.issue("Third", labelled_by="me")
    w.poll()
    assert w.row(third.id)["intake"] == "waiting_slot"
    assert w.row(third.id)["reason"] == "2 Linear deliveries are open"

    # (4) A second delivery-ready repo for OPS: re-considered without a
    # Linear update, routable now, but no slot.
    w.add_repo("ops", linear_team="OPS")
    w.poll()
    assert w.row(ops.id)["intake"] == "waiting_slot"
    assert w.row(ops.id)["repo"] == "ops"
    w.record("both slots taken", **_state(w))

    # (3) A freed slot goes to the oldest waiting row first (OPS before
    # third), the other keeps waiting.
    w.cancel(w.row(mine.id)["task_id"])
    w.poll()
    assert w.row(ops.id)["intake"] == "admitted"
    assert w.row(third.id)["intake"] == "waiting_slot"

    # (a) Cancelling Ana's delivery gives the next slot to third.
    w.cancel(w.row(anas.id)["task_id"])
    w.poll()
    assert w.row(third.id)["intake"] == "admitted"
    assert w.row(third.id)["reason"] is None
    w.record("slots handed on", **_state(w))

    # (b)(1) A crash between M4's admission and the link: the next poll
    # adopts the task M4 created; one task for the issue, never two.
    w.cancel(w.row(ops.id)["task_id"])
    w.clock.advance(timedelta(minutes=1))
    crash = w.issue("Crash between admission and link", labelled_by="me")
    real = lrecords.link_task_tx

    def boom(*args, **kwargs):
        monkeypatch.setattr(lrecords, "link_task_tx", real)
        raise LinkCrash("crashed before the link")

    monkeypatch.setattr(lrecords, "link_task_tx", boom)
    before = len(w.tasks())
    try:
        w.poll()
    except LinkCrash:
        pass
    else:  # pragma: no cover - the patch must fire
        raise AssertionError("the link did not run")
    w.settle()
    assert len(w.tasks()) == before + 1
    assert w.row(crash.id)["task_id"] is None  # the link never committed
    w.poll()
    w.poll()
    assert len(w.tasks()) == before + 1
    linked = w.row(crash.id)
    assert linked["intake"] == "admitted" and linked["task_id"] == w.tasks()[-1]
    sources = w.call(
        lambda: w.core.conn.execute(
            "SELECT COUNT(*) FROM task_sources WHERE source = 'linear'"
            " AND external_ref = ?",
            (crash.id,),
        ).fetchone()[0]
    )
    assert sources == 1
    adopted = w.call(
        lambda: w.core.conn.execute(
            "SELECT data_json FROM events WHERE subject_type = 'linear'"
            " AND subject_id = ? AND kind = 'linear.admitted'",
            (crash.id,),
        ).fetchall()
    )
    assert [json.loads(e[0]).get("evidence") for e in adopted] == [{"adopted": True}]
    w.record("crash before the link", **_state(w))

    # (c)(3)(7) The manual pick: an unlabelled, unassigned issue by URL.
    w.cancel(w.row(third.id)["task_id"])
    picked = w.issue("Picked by URL", labelled_by=None, assignee=None)
    later = w.issue("Picked with no slot", labelled_by=None, assignee=None)
    r = w.api(
        "POST",
        "/api/linear/deliver",
        json={"issue": f"https://linear.app/acme/issue/{picked.identifier}"},
    )
    assert r.status_code == 201, r.text
    assert r.json()["refused"] is None and r.json()["note"] is None
    w.settle()
    assert w.row(picked.id)["intake"] == "admitted"
    assert w.call(lrecords.admitted_via, w.core, picked.id) == "api"
    r = w.api(
        "POST",
        "/api/linear/deliver",
        json={"issue": f"https://linear.app/acme/issue/{later.identifier}"},
    )
    assert r.status_code == 409, r.text
    assert "2 Linear deliveries are open" in r.text
    # M4L final fixes (13), deliberate: a refused pick stores no row.
    assert w.call(lrecords.get_issue, w.core, later.id) is None
    r = w.api(
        "POST",
        "/api/linear/deliver",
        json={"issue": f"https://linear.app/other/issue/{later.identifier}"},
    )
    assert r.status_code == 422, r.text
    assert "workspace other, not acme" in r.text
    w.poll()  # an unlabelled pick never auto-admits from the poll
    assert w.call(lrecords.get_issue, w.core, later.id) is None
    # Task 13 fix: never labelled nor assigned, so nothing was "lost".
    assert w.row(picked.id)["detached"] is None

    # (d)(5) The orchestrator: a draft from a run_idle wake (with the note),
    # a started delivery from a user_message wake.
    w.cancel(w.row(picked.id)["task_id"])
    drafted = w.issue("Drafted by the orchestrator", labelled_by=None)
    started = w.issue("Started by the orchestrator", labelled_by=None)
    assert w.brain is not None
    got = w.call(
        w.brain.call_in_wake,
        "run_idle",
        "deliver_linear_issue",
        {"issue": drafted.identifier, "start": True},
    )
    assert got.get("is_error") is not True, got
    draft = tool_json(got)
    assert draft["status"] == "draft" and draft["note"] == DRAFT_NOTE
    assert draft["issue"] == drafted.identifier and draft["started"] is False
    assert w.row(drafted.id)["intake"] == "admitted"
    assert w.call(lrecords.admitted_via, w.core, drafted.id) == "orchestrator"
    w.poll()  # a draft made on purpose is never started by the poll
    draft_task = w.row(drafted.id)["task_id"]
    wf = w.call(
        lambda: w.core.conn.execute(
            "SELECT status FROM workflows WHERE task_id = ?", (draft_task,)
        ).fetchone()[0]
    )
    assert wf == "draft"

    w.cancel(w.row(crash.id)["task_id"])
    got = w.call(
        w.brain.call_in_wake,
        "user_message",
        "deliver_linear_issue",
        {"issue": started.identifier, "start": True},
    )
    assert got.get("is_error") is not True, got
    run = tool_json(got)
    assert run["started"] is True and run["issue"] == started.identifier
    assert w.call(lrecords.admitted_via, w.core, started.id) == "orchestrator"
    w.settle()
    assert w.row(started.id)["intake"] == "admitted"

    # Task 13 fix: a manual pick never had the label (or the assignee), so
    # the poll does not call it "removed"; losing what it had still counts.
    w.poll()
    assert w.row(drafted.id)["detached"] is None
    assert w.row(started.id)["detached"] is None
    w.fake.assign(started.id, "ana", by="ana")
    w.poll()
    assert w.row(started.id)["detached"] == "unassigned in Linear"
    assert w.row(drafted.id)["detached"] is None
    w.record("orchestrator", **_state(w), tool_calls=w.brain_calls)

    # (8) and (e)
    w.write_artifact("m4l_intake")
