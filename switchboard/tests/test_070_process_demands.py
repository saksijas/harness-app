"""070: a reviewer finding that only asks to split the PR, or to add spec or
documentation gating, is a process demand: it never blocks
(core/process_demands; spec 2026-11-10-070).

Failure modes, written before the code (AGENTS.md):
1. a real defect that happens to say "split" or "docs" is declined;
2. a documentation finding about wrong content (no gate) is declined;
3. a long finding that mixes a demand with a defect is declined;
   (review fix, tip fe6fa278: any sentence that is not itself the demand,
   a code reference, a path or a line makes it not a demand);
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
    # 8 review fix (tip fe6fa278): realistic defects that name split, spec,
    # docs, plan, "separate" or "first" in passing
    "split_ids() changes the order of the shared ids",
    "The split of the plan graph changes which task runs first.",
    "No plan for what happens when the push is refused mid-way.",
    "There is no spec check on the refusal path, so a bad ref is written.",
    "Write the spec'd refusal text: today it says nothing about the command.",
    "The docs path is checked first, so a code file under docs/ is skipped.",
    "Document ids are compared before merging the rows, not inside the tx.",
    "Add a spec test for the new state, the lifecycle has none.",
    "The separate PRs path in stack/export.py drops the base.",
    "Split the retry into its own function and hold the lock across it.",
    "This PR is too large and the rollback does not reuse the forward path.",
    "The design doc says D3 is idempotent; insert-or-ignore reports success.",
    "publish_gate is called before the transaction, outside the compare-and-set.",
    "Needs a spec for the timeout; it never fires when the run is paused.",
    "Split this PR: `flow._post` stores the finding twice.",
    "Split this PR. The cap counts approves as changes rounds.",
    "Please split this PR; also the notebook line is written twice per verdict.",
    "Add docs before merging, and handle the None answer_kind in learn.classify.",
    "Get the spec approved first, then fix the off-by-one in next_n.",
    "Break this PR up; process_pass ignores accept on the second round.",
]
# A finding pinned to a code line is a concrete code problem, never a demand.
PINNED = {"severity": "Important", "path": "app/login.py", "line": 2,
          "text": "Please split this PR into smaller PRs."}  # fmt: skip


@pytest.mark.parametrize(("text", "kind"), DEMANDS)
def test_a_process_demand_is_classified(text, kind) -> None:
    got = pd.of(text)
    assert got is not None and got.kind == kind, text


@pytest.mark.parametrize("text", NOT_DEMANDS)
def test_anything_else_is_not(text) -> None:
    assert pd.of(text) is None, text


def f(text: str, severity: str = "Important") -> dict:
    return {"severity": severity, "path": None, "line": None, "text": text}


def test_a_finding_with_a_path_is_never_a_demand() -> None:
    demands, rest = pd.split([PINNED, {**PINNED, "line": None}])
    assert demands == [] and len(rest) == 2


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
