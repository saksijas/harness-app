# switchboard/tests/e2e/test_m4_admission.py (stub; Task 20 replaces the body)
"""Independence and admission (spec §17 scenario 13; §6.8, §11.4, D10).

Failure modes: a Claude reviewer override admitted with a single Claude
account (no independent review); a delivery admitted for a repo without
`validation`, without `github`, or whose `github:` and origin disagree; a
missing Codex account silently replaced by a Claude reviewer; any row written
by a refused admission; a pre-M4 `deliver` task no longer runnable by hand; a
workflow-owned task queued manually."""

import pytest

ARTIFACT_KEYS = (
    "m4_admission",
    (
        "refusals",
        "pre_m4",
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


@pytest.mark.xfail(strict=True, reason="M4 scenario stub: turned green by Task 20")
def test_m4_admission(tmp_path, monkeypatch):
    # deliver task with an explicit Claude reviewer persona, only claude-a -> 422
    #   'second claude account'; nothing written
    # a repo without validation -> 422
    # a repo whose github: and origin disagree -> 422
    # no Codex account -> 422 naming codex (no Claude reviewer substituted)
    # a pre-M4 task in mode deliver (workflow defaulted) -> POST /tasks/{id}/queue
    #   starts a manual Builder run with code behaviour; no workflow row
    # POST /tasks/{id}/queue on a workflow-owned task -> 409
    # write_artifact('m4_admission')
    pytest.fail("not built yet")
