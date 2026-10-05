# switchboard/tests/e2e/test_m4_corrections.py (stub; Task 21 replaces the body)
"""Corrections (spec §17 scenario 3; D7, §6.6, §7.2).

Failure modes: a correction build that loses the builder's session or account;
packets missing from the correction prompt; a superseded candidate still
used; a re-review that reviews the whole change instead of the correction set;
a new packet outside the delta (no `regression_of`) accepted; a cooling
build account blocking the correction instead of handing off."""

import pytest

ARTIFACT_KEYS = (
    "m4_corrections",
    (
        "packets",
        "followups",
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


@pytest.mark.xfail(strict=True, reason="M4 scenario stub: turned green by Task 21")
def test_m4_corrections(tmp_path, monkeypatch):
    # r1 corrections_required with p1 (core/queue.py:3-4), p2 (tests/test_queue.py:1-2)
    # correction build step: purpose correction, cycles_used == 1
    # its run RESUMES the first build session on the same account
    #   (FakeRuntime.resumed; event step.builder_session resumed)
    # its prompt lists [vd.../p1] and [vd.../p2] first
    # Agents.build(addressed=[p1 fixed, p2 disputed with a note])
    # c2 frozen, c1 superseded; validation of c2
    # r2 is a re-review: prompt names the delta range and the disputed note
    # a first r2 output opening a packet on README.md (outside the delta) is
    #   rejected with a follow-up naming the delta files
    # second r2 output resolves p1 and p2 -> approved -> PR
    # write_artifact('m4_corrections')
    pytest.fail("not built yet")


@pytest.mark.xfail(strict=True, reason="M4 scenario stub: turned green by Task 21")
def test_m4_corrections_handoff(tmp_path, monkeypatch):
    # the build account is cooling at the correction
    # the correction run lands on claude-b with the handoff prompt (event handoff)
    pytest.fail("not built yet")
