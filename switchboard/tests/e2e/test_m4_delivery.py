# switchboard/tests/e2e/test_m4_delivery.py (stub; Task 20 replaces the body)
"""Happy path (spec §17 scenario 2; the whole recipe, D5, D13, D15).

approve -> build -> freeze -> validate -> Codex review approved (bound) ->
push + PR (fake gh) -> delivered, task done; exactly the reviewed SHA pushed.

Failure modes: a SHA other than the reviewed one pushed; the reviewer on a
Claude account or with write access; a PR opened as draft on a non-draft repo
(or ready on a `publish.draft: true` repo); worktrees left behind or the
`sb/<task>` branch deleted; Telegram getting anything beyond the plan gate and
"PR opened"; a second PR."""

import pytest

ARTIFACT_KEYS = (
    "m4_delivery",
    (
        "body",
        "worktrees",
        "branches",
        "draft_repo",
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
def test_m4_delivery(tmp_path, monkeypatch):
    # admit + plan + approve the gate
    # Agents.build commits core/queue.py and a test; finish
    # freeze: candidate head_sha == the commit, base_sha == the remote main
    # validate: 'unit' passes; one receipt; evidence digest recorded
    # the Codex reviewer (FakeRuntime 'codex') runs in <task>.c1.review on codex-a
    # never on a Claude account; mode review (read_only); prompt carries the binding
    # Agents.review(approved) + finish
    # publish: the bare remote's sb/<task> == head_sha
    # one PR, isDraft false; body snapshot (SHAs aliased) in the artifact
    # workflow delivered; task done
    # worktrees <task>, .plan, .c1.check, .c1.review gone; sb/<task> still listed
    # telegram_texts() == [gate first line, 'PR opened: ... /pull/1']
    # write_artifact('m4_delivery')
    pytest.fail("not built yet")


@pytest.mark.xfail(strict=True, reason="M4 scenario stub: turned green by Task 20")
def test_m4_delivery_draft_repo(tmp_path, monkeypatch):
    # World(publish_draft=True): repo publish.draft true
    # the same recipe to publish
    # one PR, isDraft true; the 'PR opened' notice says draft
    # recorded under the m4_delivery artifact's draft_repo key
    pytest.fail("not built yet")
