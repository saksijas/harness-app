# switchboard/tests/e2e/test_m4_restart_publication.py (Task 22)
"""Restart mid-publication (spec §17 scenario 8; §12).

Failure modes: a restart with an op `attempted` (push done, PR unknown)
creating a second PR; push `succeeded` with no PR op never publishing; a crash
between the PR receipt and `deliver_tx` leaving the workflow undelivered; a
crash after `deliver_tx` leaving the task open or sending the notice twice
(plan review I10).

Each test is one world; its transcript is `worlds.<name>` of
`artifacts/m4_restart_publication.e2e.json` (`write_world_artifact`).
A crash is the daemon restarting (`World.restart()`) while the effect hangs,
or `Crash` (a BaseException, like a kill: no handler turns it into a
failure question) raised by a patched helper once."""

import asyncio

from switchboard.workflow import github_pr, records, transitions
from tests.e2e.m4_harness import (
    T22_SNAPSHOT_KEYS,
    Agents,
    Crash,
    World,
    admit_to_review,
    gh_calls,
    notices,
    write_world_artifact,
)

ARTIFACT_KEYS = (
    "m4_restart_publication",
    (
        "worlds",
        "messages",
        "steps",
        "candidates",
        "validations",
        "verdicts",
        "ops",
        "prs",
        "telegram",
        "cycles",
    ),
)


def _ops(w: World) -> list[list]:
    return [
        [o.kind, o.state, o.attempts, (o.receipt or {}).get("adopted")]
        for o in w.call(records.ops_of, w.core, w.wf_id)
    ]


def _snap(w: World) -> dict:
    snap = w.snapshot()
    return {k: snap[k] for k in T22_SNAPSHOT_KEYS}


def _delivered_once(w: World, f: dict) -> dict:
    """The end state every world must reach: delivered, task done, exactly
    one PR at the reviewed SHA, one `pr create` call at most, one "PR
    opened" row and one such Telegram message."""
    w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
    w.settle()
    w.wait(
        lambda: any(t.startswith("PR opened: ") for t in w.telegram_texts()),
        "the PR opened notice on Telegram",
    )
    w.settle()
    prs = w.prs()
    assert len(prs) == 1, prs
    assert prs[0]["headRefOid"] == f["head"]
    assert w.remote_sha(f"sb/{f['task']}") == f["head"]
    assert len(gh_calls(w, "pr", "create")) <= 1
    task = w.wait(
        lambda: (
            (t := w.api("GET", f"/api/tasks/{f['task']}").json())["status"] == "done"
            and t
        ),
        "the task closed done",
    )
    rows = notices(w)
    assert len(rows) == 1
    # P1 Task 10: the notice carries a one-line summary before the link
    assert rows[0]["text"].startswith(f"PR opened: {f['title']}. ")
    assert rows[0]["text"].endswith(" https://github.com/octo/app/pull/1")
    assert rows[0]["sent"] is True
    opened = [t for t in w.telegram_texts() if t.startswith("PR opened: ")]
    assert len(opened) == 1
    return {
        "task_status": task["status"],
        "notice_rows": rows,
        "create_calls": len(gh_calls(w, "pr", "create")),
        "ops_detail": _ops(w),
    }


def test_m4_restart_publication_pr_attempted(tmp_path, monkeypatch):
    """(a) the push op `succeeded`, the PR op `attempted` and the PR already
    created in the fake gh state (`gh pr create` hangs; the daemon restarts
    while it hangs) -> on start the op is `uncertain`, reconcile lists,
    adopts, delivers: one PR, one create call."""
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        a = Agents(w)
        title = "Restart while gh pr create hangs"
        f = {**admit_to_review(w, a, title), "title": title}
        w.set_gh(fail={"create": "timeout_after_create"})  # records, then hangs
        a.review(f["review_run"], verdict="approved")
        w.call(w.manager.turn_finished, f["review_run"]["id"], "done")
        w.wait(lambda: w.prs(), "the PR created in gh's state", 60)
        w.wait(lambda: ["pr", "attempted", 1, None] in _ops(w), "the PR op attempted")
        before = _ops(w)
        assert before == [["push", "succeeded", 1, False], ["pr", "attempted", 1, None]]
        w.record("the PR op attempted when the daemon stops", ops=before)
        w.restart()
        end = _delivered_once(w, f)
        assert end["create_calls"] == 1
        assert end["ops_detail"] == [
            ["push", "succeeded", 1, False],
            ["pr", "succeeded", 1, True],
        ]
        pr_op = [o for o in w.call(records.ops_of, w.core, w.wf_id) if o.kind == "pr"]
        assert "restarted" in (pr_op[0].error or "")
        w.record(
            "restart -> reconcile lists, adopts, delivers",
            task=f["task"],
            head=f["head"],
            pr_op_error=pr_op[0].error,
            **end,
            **_snap(w),
        )
        write_world_artifact(w, "m4_restart_publication", "pr_attempted")
    finally:
        w.stop()


def test_m4_restart_publication_no_pr_op(tmp_path, monkeypatch):
    """(b) the push `succeeded` and there is no PR op row yet (the daemon
    stops while publication reads the gh login, before the PR op is
    inserted) -> on start the PR op is created `pending`, reconciled,
    created: one PR."""
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        a = Agents(w)
        title = "Restart between push and PR op"
        f = {**admit_to_review(w, a, title), "title": title}
        real_login = github_pr.gh_login
        entered: list[bool] = []

        async def hang_once(*args, **kwargs):
            if not entered:
                entered.append(True)
                await asyncio.Event().wait()  # until the daemon stops
            return await real_login(*args, **kwargs)

        monkeypatch.setattr(github_pr, "gh_login", hang_once)
        a.review(f["review_run"], verdict="approved")
        w.call(w.manager.turn_finished, f["review_run"]["id"], "done")
        w.wait(lambda: entered, "publication reading the gh login", 60)
        before = _ops(w)
        assert before == [["push", "succeeded", 1, False]]
        w.record("push succeeded, no PR op when the daemon stops", ops=before)
        w.restart()
        end = _delivered_once(w, f)
        assert end["create_calls"] == 1
        assert end["ops_detail"] == [
            ["push", "succeeded", 1, False],
            ["pr", "succeeded", 1, False],
        ]
        w.record(
            "restart -> PR op pending, reconciled, created",
            task=f["task"],
            head=f["head"],
            **end,
            **_snap(w),
        )
        write_world_artifact(w, "m4_restart_publication", "no_pr_op")
    finally:
        w.stop()


def test_m4_restart_publication_before_deliver(tmp_path, monkeypatch):
    """(c) the PR op `succeeded` but the workflow is not `delivered` (the
    daemon dies inside `deliver_tx`, once: its transaction rolls back) ->
    on start: delivered, task closed, one notice; no second create."""
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        a = Agents(w)
        title = "Restart before delivered"
        f = {**admit_to_review(w, a, title), "title": title}
        real_deliver = transitions.deliver_tx
        crashed: list[bool] = []

        def crash_once(*args, **kwargs):
            if not crashed:
                crashed.append(True)
                raise Crash("killed between the PR receipt and deliver_tx")
            return real_deliver(*args, **kwargs)

        monkeypatch.setattr(transitions, "deliver_tx", crash_once)
        a.review(f["review_run"], verdict="approved")
        a.finish(f["review_run"])
        w.wait(lambda: crashed, "the crash in deliver_tx", 60)
        w.settle()
        before = _ops(w)
        assert before == [
            ["push", "succeeded", 1, False],
            ["pr", "succeeded", 1, False],
        ]
        assert w.workflow()["status"] == "active"
        assert w.step("publish")["state"] == "running"
        assert notices(w) == []  # the notice row rolled back with deliver_tx
        assert w.question() is None  # a crash, not a failure question
        w.record(
            "PR receipt stored, deliver_tx never committed",
            ops=before,
            workflow=w.workflow()["status"],
            publish_step=w.step("publish")["state"],
            notice_rows=[],
        )
        w.restart()
        end = _delivered_once(w, f)
        assert end["create_calls"] == 1
        w.record(
            "restart -> delivered, task closed, one notice",
            task=f["task"],
            head=f["head"],
            **end,
            **_snap(w),
        )
        write_world_artifact(w, "m4_restart_publication", "before_deliver")
    finally:
        w.stop()


def test_m4_restart_publication_before_close(tmp_path, monkeypatch):
    """(d) `deliver_tx` committed (its "PR opened" row with it) but
    `close_task` failed (raised once) -> on start `engine.recover()` closes
    the task `done`; the recorded notice is sent once; the messages table
    holds exactly one "PR opened" row (plan review I10)."""
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        a = Agents(w)
        title = "Restart before the task closed"
        f = {**admit_to_review(w, a, title), "title": title}
        real_close = w.manager.close_task
        failed: list[bool] = []

        async def fail_once(task_id, status, *args, **kwargs):
            if not failed:
                failed.append(True)
                raise RuntimeError("killed before close_task")
            return await real_close(task_id, status, *args, **kwargs)

        monkeypatch.setattr(w.manager, "close_task", fail_once)
        a.review(f["review_run"], verdict="approved")
        a.finish(f["review_run"])
        w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
        w.settle()
        assert failed
        task = w.api("GET", f"/api/tasks/{f['task']}").json()
        assert task["status"] not in ("done", "cancelled")
        rows = notices(w)
        assert len(rows) == 1 and rows[0]["text"].startswith("PR opened: ")
        sent_before = [t for t in w.telegram_texts() if t.startswith("PR opened: ")]
        w.record(
            "delivered, task still open when the daemon stops",
            workflow=w.workflow()["status"],
            task_status=task["status"],
            notice_rows=rows,
            opened_on_telegram=len(sent_before),
        )
        w.restart()
        end = _delivered_once(w, f)
        assert end["create_calls"] == 1
        all_rows = w.call(
            lambda: w.core.conn.execute(
                "SELECT COUNT(*) FROM messages WHERE text LIKE 'PR opened: %'"
            ).fetchone()[0]
        )
        assert all_rows == 1
        w.record(
            "restart -> recover closes the task, the notice sent once",
            task=f["task"],
            head=f["head"],
            pr_opened_rows=all_rows,
            **end,
            **_snap(w),
        )
        write_world_artifact(w, "m4_restart_publication", "before_close")
    finally:
        w.stop()
