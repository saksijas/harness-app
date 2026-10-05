# switchboard/tests/e2e/test_m4_routine.py (stub; Task 23 replaces the body)
"""Routine questions (spec §17 scenario 10; D9, §10).

Failure modes: a routine question that never reaches the orchestrator, or
whose answer never reaches the run; the orchestrator answering a permission
or workflow question; an escalated question not reaching Telegram (or an
un-escalated one reaching it); an unanswered one never auto-escalated; a
Codex reviewer getting the dynamic tool while `delivery.codex_routine_tool` is
off, or the tool round trip failing when it is on; Codex without
`experimentalApi` not falling back (plan review I7)."""

import pytest

ARTIFACT_KEYS = (
    "m4_routine",
    (
        "questions",
        "codex",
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


@pytest.mark.xfail(strict=True, reason="M4 scenario stub: turned green by Task 23")
def test_m4_routine_claude(tmp_path, monkeypatch):
    # Claude builder: question(run, 'routine', 'which command runs the e2e tests?')
    # orchestrator wakes with routine_question; the brain calls answer_question
    # the run gets the text and continues
    # answer_question on a pending permission question -> tool error, stays pending
    # answer_question on the plan-gate question -> tool error, stays pending
    # a second routine question the brain escalates -> one Telegram message;
    #   the operator answers by reply
    # a third nobody answers -> auto-escalated after routine_answer_minutes
    #   (clock advance) with 'the orchestrator did not answer'
    pytest.fail("not built yet")


@pytest.mark.xfail(strict=True, reason="M4 scenario stub: turned green by Task 23")
def test_m4_routine_codex_tool_off(tmp_path, monkeypatch):
    # World(codex_runtime='app_server'): codex_routine_tool off (default)
    # initialize without experimentalApi; thread/start without the dynamic tool
    # the review prompt has no ask_orchestrator
    # the reviewer's requestUserInput reaches the operator as a decision question
    #   (Telegram gets it; the brain's answer_question on it is a tool error)
    pytest.fail("not built yet")


@pytest.mark.xfail(strict=True, reason="M4 scenario stub: turned green by Task 23")
def test_m4_routine_codex_tool_on(tmp_path, monkeypatch):
    # World(codex_runtime='app_server', delivery={'codex_routine_tool': True})
    # initialize carried experimentalApi; thread/start carried the dynamic tool
    # the item/tool/call reply has success: true
    # with reject_experimental: the review still completes, the run has the
    #   'routine questions are off' note, the prompt has no ask_orchestrator
    # write_artifact('m4_routine')
    pytest.fail("not built yet")
