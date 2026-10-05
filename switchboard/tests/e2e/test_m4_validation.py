# switchboard/tests/e2e/test_m4_validation.py (stub; Task 21 replaces the body)
"""Failed validation (spec §17 scenario 4; §5.5).

Failure modes: a failing required command not blocking; its tail missing from
the correction packet; an advisory failure blocking; a wrapper refusal read as
a command failure (consuming a correction cycle); a retried validation reusing
the old checkout."""

import pytest

ARTIFACT_KEYS = (
    "m4_validation",
    (
        "receipts",
        "advisory",
        "infra",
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
def test_m4_validation(tmp_path, monkeypatch):
    # the first build commits a failing test
    # validation failed; candidate validation_failed; cycles_used == 1
    # the correction build's packet va.../c1 carries the pytest tail (normalised)
    # the fix passes -> review
    # advisory command (required: false, run: [false]) fails every time, never
    #   blocks; shows as advisory in the PR body's Verification table
    pytest.fail("not built yet")


@pytest.mark.xfail(strict=True, reason="M4 scenario stub: turned green by Task 21")
def test_m4_validation_infra_error(tmp_path, monkeypatch):
    # DirectCheckRunner(refuse_preflight='bwrap missing')
    # -> infra_error failure question (retry_validation); cycles_used unchanged
    # swap the engine's check_runner for a working one; answer retry_validation
    # the second attempt runs in ...c1.check-2
    pytest.fail("not built yet")
