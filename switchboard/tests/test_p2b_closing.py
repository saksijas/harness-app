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
from switchboard.workflow.gitops import github_closes
from tests.test_pr_body import inputs

SLUG = "o/r"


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
        # R9: the delivery's own issue is refused too
        ("fixes #12", ["o/r#12"]),
        ("Closes o/r#12", ["o/r#12"]),
        ("resolves GH-12", ["o/r#12"]),
        ("closes https://github.com/o/r/issues/12", ["o/r#12"]),
        ("closes #7.", ["o/r#7"]),
        ("(fixes #7)", ["o/r#7"]),
        # P2b Final: a colon with no space still closes on GitHub
        ("Fixes:#7", ["o/r#7"]),
        ("Fixes#7", ["o/r#7"]),  # P2b final: no space or colon, fail closed
        ("closes:o/r#7", ["o/r#7"]),
        ("RESOLVED:GH-7", ["o/r#7"]),
        ("Fixes:  #7", ["o/r#7"]),
        ("fix:https://github.com/x/y/issues/9", ["x/y#9"]),
    ],
)
def test_caught(text, expected):
    assert github_closes(text, slug=SLUG) == expected


@pytest.mark.parametrize(
    "text",
    [
        "see #7",
        "#7",
        "prefix #7",
        "refs #7",
        "fixes the bug in #7",
        "closes https://github.com/o/r/pull/7",
        "closes #12345678",
        "fixes #12abc",
    ],
)
def test_not_caught(text):
    assert github_closes(text, slug=SLUG) == []


def test_no_slug_a_bare_number_stays_bare():
    assert github_closes("fixes #12", slug=None) == ["#12"]
    assert github_closes("fixes o/r#12", slug=None) == ["o/r#12"]


def test_slug_case_is_kept_as_written():
    assert github_closes("fixes O/R#12", slug=SLUG) == ["O/R#12"]


def test_closes_line_is_first_and_nothing_else_moves():
    plain = b.render(inputs())
    assert b.render(inputs(closes=None)) == plain
    text = b.render(inputs(closes=("Closes", 12)))
    assert text.startswith("Closes #12\n\n")
    assert text[len("Closes #12\n\n") :] == plain
    assert b.render(inputs(closes=("Refs", 12))).startswith("Refs #12\n\n")
    assert text.index("Closes #12") < text.index("<details>")
