# switchboard/tests/e2e/test_m4_stale_verdict.py (stub; Task 21 replaces the body)
"""Stale verdict (spec §17 scenario 5; §6.5).

Failure modes: a verdict with the wrong reviewed_sha, evidence_digest or an
earlier step_id accepted or "corrected"; a follow-up that does not name the
expected value; output retries not bounded by delivery.output_retries; a
verdict for a superseded candidate used to publish; an old review run's late
idle changing anything."""

import pytest

ARTIFACT_KEYS = (
    "m4_stale_verdict",
    (
        "followups",
        "worlds",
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
def test_m4_stale_verdict(tmp_path, monkeypatch):
    # World(delivery={'output_retries': 3})
    # r1 outputs: (a) wrong reviewed_sha, (b) wrong evidence_digest,
    #   (c) step_id of an earlier step (copied from a previous review dir)
    # each rejected with a follow-up naming the expected value (texts in artifact)
    # the fourth (good) output is accepted
    pytest.fail("not built yet")


@pytest.mark.xfail(strict=True, reason="M4 scenario stub: turned green by Task 21")
def test_m4_stale_verdict_default_retries(tmp_path, monkeypatch):
    # default output_retries 2: the third bad output fails the step
    #   -> retry_step question
    pytest.fail("not built yet")


@pytest.mark.xfail(strict=True, reason="M4 scenario stub: turned green by Task 21")
def test_m4_stale_verdict_superseded(tmp_path, monkeypatch):
    # c1 approved; the harness pushes a conflicting commit to the remote main
    # publication -> base_moved question -> rebuild -> fixup build -> c2 frozen
    # c1's verdict stale, never used; publish after c2 needs a new review r2
    # the PR's head is c2's SHA
    # an old review run's turn_finished after its step closed changes nothing
    pytest.fail("not built yet")
