# switchboard/tests/e2e/test_m4_restart_steps.py (stub; Task 22 replaces the body)
"""Restart mid-steps (spec §17 scenario 9; §12).

Failure modes: a build turn lost at a restart; an output read lost between
`turn_finished` and the read; a freeze run twice (two candidates) or the
start held up by a blocked freeze (plan review I11); an interrupted
validation reused; a pending gate not re-sent or sent twice; an un-escalated
routine question reaching Telegram; a delivered workflow's task left open or
its notice sent twice (plan review I10)."""

import pytest

ARTIFACT_KEYS = (
    "m4_restart_steps",
    (
        "worlds",
        "resent",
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
def test_m4_restart_during_build(tmp_path, monkeypatch):
    # restart during a build turn: run running -> resumed with the restart prompt
    # the step waits; the agent finishes; it proceeds
    pytest.fail("not built yet")


@pytest.mark.xfail(strict=True, reason="M4 scenario stub: turned green by Task 22")
def test_m4_restart_before_output_read(tmp_path, monkeypatch):
    # listener patched off for one turn; turn_finished; restart
    # recovery reads the output
    pytest.fail("not built yet")


@pytest.mark.xfail(strict=True, reason="M4 scenario stub: turned green by Task 22")
def test_m4_restart_during_freeze(tmp_path, monkeypatch):
    # gitops.measure blocks on an event; restart
    # the app starts while the old freeze would still block (recover only kicks)
    # the freeze reruns: one candidate
    pytest.fail("not built yet")


@pytest.mark.xfail(strict=True, reason="M4 scenario stub: turned green by Task 22")
def test_m4_restart_during_validation(tmp_path, monkeypatch):
    # a command that sleeps; restart
    # the attempt is interrupted; a fresh attempt runs in ...c1.check-2
    pytest.fail("not built yet")


@pytest.mark.xfail(strict=True, reason="M4 scenario stub: turned green by Task 22")
def test_m4_restart_with_questions_pending(tmp_path, monkeypatch):
    # plan gate pending + two routine questions (one escalated, one not)
    # after the restart Telegram gets the gate once and the escalated one once
    # never the un-escalated one; answering the gate after the restart works
    # a delivered workflow with its task open is closed done, notice sent once
    # write_artifact('m4_restart_steps')
    pytest.fail("not built yet")
