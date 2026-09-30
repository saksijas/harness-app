"""Contract tests for the operational-testing-only harness lead prompt
(`prompts/claude-harness.md`), distinct from the development lead's
`prompts/claude-lead.md`.
"""

from __future__ import annotations

from pathlib import Path

PROMPT_PATH = Path(__file__).parent.parent / "prompts" / "claude-harness.md"


def _normalized() -> str:
    return " ".join(PROMPT_PATH.read_text(encoding="utf-8").lower().split())


def test_prompt_scopes_to_operational_testing_only() -> None:
    text = _normalized()
    assert "you own operational testing only" in text
    assert "you do not select or implement product issues" in text
    assert "never commit product changes, never open a candidate" in text


def test_prompt_never_touches_the_development_leads_worktree() -> None:
    text = _normalized()
    assert (
        "you never interrupt, rotate, mutate, or reuse the development "
        "lead's worktree or session" in text
    )
    assert "your checkout is a separate provisioned or validated worktree" in text


def test_prompt_names_the_sanctioned_checkout_commands() -> None:
    """INFRA-558 correction 1b6bfb08 packet 3: this seat runs Bash like
    any other, so it names the same sanctioned checkout-creation
    commands `claude-lead.md` already does, rather than leaving a drill
    that needs one to improvise a hand-run git command."""

    text = _normalized()
    for clause in (
        "create it only through",
        "`target-issue`",
        "`scratch-worktree add`",
        "`artifact-dir`",
        "never a hand-run `git worktree add`, `git clone` or `mkdir` "
        "outside the harness-managed roots",
    ):
        assert clause in text, clause
