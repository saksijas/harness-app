# switchboard/tests/e2e/test_m4_restart_publication.py (stub; Task 22 replaces the body)
"""Restart mid-publication (spec §17 scenario 8; §12).

Failure modes: a restart with an op `attempted` (push done, PR unknown)
creating a second PR; push `succeeded` with no PR op never publishing; a crash
between the PR receipt and `deliver_tx` leaving the workflow undelivered; a
crash after `deliver_tx` leaving the task open or sending the notice twice
(plan review I10)."""

import pytest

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


@pytest.mark.xfail(strict=True, reason="M4 scenario stub: turned green by Task 22")
def test_m4_restart_publication_pr_attempted(tmp_path, monkeypatch):
    # push succeeded, PR op attempted with the PR created in the fake gh state
    #   (create hangs; World.restart() while it hangs)
    # on start: reconcile lists, adopts, delivers: one PR
    pytest.fail("not built yet")


@pytest.mark.xfail(strict=True, reason="M4 scenario stub: turned green by Task 22")
def test_m4_restart_publication_no_pr_op(tmp_path, monkeypatch):
    # push succeeded and no PR op row -> on start the PR op is created pending,
    #   reconciled, created: one PR
    pytest.fail("not built yet")


@pytest.mark.xfail(strict=True, reason="M4 scenario stub: turned green by Task 22")
def test_m4_restart_publication_before_deliver(tmp_path, monkeypatch):
    # PR op succeeded, workflow not delivered (patched deliver_tx raises once)
    # on start: delivered, task closed, one notice
    pytest.fail("not built yet")


@pytest.mark.xfail(strict=True, reason="M4 scenario stub: turned green by Task 22")
def test_m4_restart_publication_before_close(tmp_path, monkeypatch):
    # deliver_tx committed (its notice row with it), close_task raised once
    # on start engine.recover() closes the task; the notice is sent once
    # messages table holds exactly one 'PR opened' row
    # write_artifact('m4_restart_publication')
    pytest.fail("not built yet")
