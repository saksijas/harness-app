"""080: the shared post-filter rules (a pure table). Ways they fail, first:
a real finding read as a nit because it contains "nit"; an anchor outside the
repository or at line 0; dedupe keeping the weaker of a pair, or merging two
findings that only share a file."""

import pytest

from switchboard import review_postfilter as pf


@pytest.mark.parametrize(
    ("text", "nit"),
    [
        ("Nit: rename x to y", True),
        ("nitpick - trailing space", True),
        ("(nit) prefer f-strings", True),
        ("Style: two blank lines", True),
        ("typo — recieve", True),
        ("unit test missing for the refund path", False),
        ("init() runs twice on reload", False),
        ("A nit in the docs hides a real bug", False),
        ("Naming collision drops the second handler", False),
        ("", False),
    ],
)
def test_is_nit(text, nit):
    assert pf.is_nit(text) is nit


@pytest.mark.parametrize(
    ("text", "anchor"),
    [
        ("src/pricing/fee.ts:3 returns max(...)", ("src/pricing/fee.ts", 3)),
        ("`app/login.py:12` never checks", ("app/login.py", 12)),
        ("./app/x.py:4 x", ("app/x.py", 4)),
        ("app/x.py:0 x", None),
        ("../etc/passwd:1 x", None),
        ("/abs/x.py:3 x", None),
        ("the fee at src/pricing/fee.ts:3", None),
        ("Makefile:3", None),
        ("", None),
    ],
)
def test_anchor_of(text, anchor):
    assert pf.anchor_of(text) == anchor


def test_dedupe_keeps_the_more_severe_and_only_true_twins():
    items = [
        ("a", "Fee floor applies to every lender", "fee.ts:3", 1),
        ("b", "fee floor applies to every  lender", None, 2),  # same title
        ("c", "Floor applies to every lender here", "fee.ts:3", 0),  # same line
        ("d", "Totally different defect", "fee.ts:3", 2),  # same line only
        ("e", "Fee floor applies", "fee.ts:9", 2),  # same file only
    ]
    kept, removed = pf.dedupe(
        items, title=lambda i: i[1], where=lambda i: i[2], rank=lambda i: (i[3],)
    )
    assert [i[0] for i in kept] == ["b", "d", "e"]
    assert [(d[0], k[0]) for d, k in removed] == [("a", "b"), ("c", "b")]


def test_dedupe_tie_keeps_the_earlier():
    kept, removed = pf.dedupe(
        ["x one", "X one"], title=str, where=lambda _: None, rank=lambda _: (0,)
    )
    assert kept == ["x one"] and removed == [("X one", "x one")]
