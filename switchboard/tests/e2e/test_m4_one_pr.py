# switchboard/tests/e2e/test_m4_one_pr.py (stub; Task 22 replaces the body)
"""Exactly one PR (spec §17 scenario 7; §8.3).

Failure modes: a lost `gh pr create` response leading to a second PR; a
pre-existing PR by someone else adopted or duplicated; a push repeated (or
forced) when the remote already has the candidate SHA."""

import pytest

ARTIFACT_KEYS = (
    "m4_one_pr",
    (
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


@pytest.mark.xfail(strict=True, reason="M4 scenario stub: turned green by Task 22")
def test_m4_one_pr_timeout_after_create(tmp_path, monkeypatch):
    # fake gh fail.create = timeout_after_create (runner timeout patched short)
    # op uncertain -> the next pass lists and adopts: one PR, receipt adopted: true
    pytest.fail("not built yet")


@pytest.mark.xfail(strict=True, reason="M4 scenario stub: turned green by Task 22")
def test_m4_one_pr_foreign_pr(tmp_path, monkeypatch):
    # a pre-existing open PR for the branch by someone-else
    # -> failure question pr_refused; still one PR
    pytest.fail("not built yet")


@pytest.mark.xfail(strict=True, reason="M4 scenario stub: turned green by Task 22")
def test_m4_one_pr_push_adopted(tmp_path, monkeypatch):
    # the harness pushes the candidate SHA to sb/<task> first
    # the push op is adopted by ls-remote without a push
    # the bare repo's reflog has no second update
    # write_artifact('m4_one_pr')
    pytest.fail("not built yet")
