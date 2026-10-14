"""P2b Task 5: the closing-words table (pure; written before the code).

Failure modes: a closing word aimed at another issue slips through (any of
the four spellings, with or without a colon); a bare `#7` or a word that only
ends in "fix" is refused (a false alarm stalls a delivery); the delivery's
own issue is refused (the PR's `Closes #N` is Switchboard's own line); a
repo without a slug lets a bare `#7` pass as "own"; the body without
`closes` changes by a byte.
"""

import pytest

from switchboard.workflow import body as b
from switchboard.workflow.gitops import other_github_closes
from tests.test_pr_body import inputs

SLUG = "o/r"
OWN = ("o/r", 12)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("fixes #7", ["o/r#7"]),
        ("Fixes: o/r#7", ["o/r#7"]),
        ("resolved GH-7", ["o/r#7"]),
        ("closes https://github.com/o/r/issues/7", ["o/r#7"]),
        ("Closed x/y#3 and resolves #4", ["o/r#4", "x/y#3"]),
        ("FIX #7\nfix #7", ["o/r#7"]),
        ("closes https://github.com/x/y/issues/9", ["x/y#9"]),
    ],
)
def test_caught(text, expected):
    assert other_github_closes(text, own=OWN, slug=SLUG) == expected


@pytest.mark.parametrize(
    "text",
    [
        "see #7",
        "#7",
        "prefix #7",
        "refs #7",
        "fixes the bug in #7",
        "fixes #12",
        "Closes o/r#12",
        "resolves GH-12",
        "closes https://github.com/o/r/issues/12",
        "closes https://github.com/o/r/pull/7",
    ],
)
def test_not_caught(text):
    assert other_github_closes(text, own=OWN, slug=SLUG) == []


def test_no_slug_everything_is_other():
    assert other_github_closes("fixes #12", own=OWN, slug=None) == ["#12"]
    assert other_github_closes("fixes o/r#12", own=OWN, slug=None) == []
    assert other_github_closes("fixes #7", own=None, slug=SLUG) == ["o/r#7"]


def test_slug_case_is_not_a_difference():
    assert other_github_closes("fixes O/R#12", own=OWN, slug=SLUG) == []


def test_closes_line_is_first_and_nothing_else_moves():
    plain = b.render(inputs())
    assert b.render(inputs(closes=None)) == plain
    text = b.render(inputs(closes=("Closes", 12)))
    assert text.startswith("Closes #12\n\n")
    assert text[len("Closes #12\n\n") :] == plain
    assert b.render(inputs(closes=("Refs", 12))).startswith("Refs #12\n\n")
    assert text.index("Closes #12") < text.index("<details>")
