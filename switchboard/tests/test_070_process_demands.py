"""070: a reviewer finding that only asks to split the PR, or to add spec or
documentation gating, is a process demand: it never blocks
(core/process_demands; spec 2026-11-10-070).

Failure modes, written before the code (AGENTS.md):
1. a real defect that happens to say "split" or "docs" is declined;
2. a documentation finding about wrong content (no gate) is declined;
3. a long finding that mixes a demand with a defect is declined;
4. a mention of a spec, with no demand, is declined;
5. a plain split, spec or docs-gate request is missed;
6. a verdict with a real finding, a follow-up or no demand passes;
7. an approve or an escalate is changed."""

import pytest

from switchboard.core import process_demands as pd

DEMANDS = [
    ("Please split this PR into smaller PRs.", "split"),
    (
        "This PR is too large to review; break it up into separate pull requests.",
        "split",
    ),
    ("Split the config change out into its own PR.", "split"),
    ("Add a spec for this before building it.", "spec"),
    ("There is no design doc for this change.", "spec"),
    ("Write a plan first and get it approved.", "spec"),
    ("Needs spec approval before merging.", "spec"),
    ("Document this in the README before merging.", "docs"),
    ("Needs documentation first.", "docs"),
]
NOT_DEMANDS = [
    # 1 a defect with the words in it
    "split() drops the last field: the parser is wrong",
    "Splitting the PR would not fix it: login() never checks the password.",
    "The docs build fails before merging",
    # 2 docs content, no gate
    "The lifecycle doc says the task stays queued, but the code moves it to failed.",
    "HOW-IT-WORKS is not updated for the new state",
    # 3 long and mixed
    "Split this PR. " + "Also the retry loop never stops and the lock is held. " * 12,
    "Split this PR, and there is a missing test for the refusal.",
    # 4 a spec named, nothing asked
    "Matches the spec, D3.",
    "The spec says 3 rounds; the code allows 4.",
    "",
]


@pytest.mark.parametrize(("text", "kind"), DEMANDS)
def test_a_process_demand_is_classified(text, kind) -> None:
    got = pd.of(text)
    assert got is not None and got.kind == kind, text


@pytest.mark.parametrize("text", NOT_DEMANDS)
def test_anything_else_is_not(text) -> None:
    assert pd.of(text) is None, text


def f(text: str, severity: str = "Important") -> dict:
    return {"severity": severity, "path": None, "line": None, "text": text}


def test_split_keeps_order_and_the_real_findings() -> None:
    real = f("login() never checks the password")
    demands, rest = pd.split([f("Please split this PR."), real, f("Add a spec.")])
    assert [d.kind for _, d in demands] == ["split", "spec"]
    assert rest == [real]


def test_passes_only_a_changes_verdict_of_demands_alone() -> None:
    split_only = {"kind": "changes", "text": "", "findings": [f("Split this PR.")]}
    assert pd.passes(split_only) == ["split"]
    text_only = {"kind": "changes", "text": "Please split this PR into two."}
    assert pd.passes(text_only) == ["split"]
    critical = {"kind": "changes", "findings": [f("Add a spec first.", "Critical")]}
    assert pd.passes(critical) == ["spec"]  # severity does not matter
    for body in (
        {"kind": "changes", "findings": [f("Split this PR."), f("login() is wrong")]},
        {
            "kind": "changes",
            "findings": [f("Split this PR.")],
            "followups": [{"n": 1, "text": "still open"}],
        },
        {"kind": "changes", "text": "login() never checks the password"},
        {"kind": "changes", "text": ""},
        {"kind": "approve", "findings": []},
        {"kind": "escalate", "text": "Please split this PR."},
    ):
        assert pd.passes(body) == [], body


def test_the_notebook_line_names_the_kinds() -> None:
    line = pd.review_line("t_r", ["split", "spec", "split"])
    assert (
        line == "t_r review: approve (070: 3 process demand(s) declined: split, spec)"
    )
