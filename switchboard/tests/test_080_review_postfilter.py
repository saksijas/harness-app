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
        # fix round 1: a prefix other than nit can lead a real defect
        ("Typo: aut_enabled key disables the auth check", False),
        ("Naming: two routes share a name, the second is dropped", False),
        ("Style - unescaped style attr allows XSS", False),
        ("unit test missing for the refund path", False),
        ("init() runs twice on reload", False),
        ("A nit in the docs hides a real bug", False),
        ("Naming collision drops the second handler", False),
        ("", False),
    ],
)
def test_is_nit(text, nit):
    assert pf.is_nit(text) is nit


def test_a_severe_nit_is_kept():
    assert pf.is_nit("Nit: the retry loop never ends", severe=True) is False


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
        ("127.0.0.1:8080 refuses", None),
        ("api.example.com:443 is hard-coded", None),
        ("setup.cfg:4 x", ("setup.cfg", 4)),
        ("", None),
    ],
)
def test_anchor_of(text, anchor):
    assert pf.anchor_of(text) == anchor


def test_anchor_of_known_paths_only():
    known = {"src/fee.ts"}
    assert pf.anchor_of("src/fee.ts:3 x", known) == ("src/fee.ts", 3)
    assert pf.anchor_of("src/other.ts:3 x", known) is None
    assert pf.anchor_of("api.example.com:443", {"api.example.com"}) == (
        "api.example.com",
        443,
    )  # only a changed file of that name could match


def test_same_title_in_two_files_is_two_findings():
    assert not pf.same("Missing null check", "a.ts:3", "Missing null check", "b.ts:90")
    assert pf.same("Missing null check", "a.ts:3", "missing null check", "a.ts:9")
    assert pf.same("Missing null check", None, "Missing null check", "b.ts:90")


def test_dedupe_is_not_transitive():
    # b is like a (same line), c is like b (same title) but not like a
    items = [
        ("a", "Floor applies to every lender", "fee.ts:3"),
        ("b", "Floor applies to every lender here", "fee.ts:3"),
        ("c", "Floor applies to every lender here", None),
    ]
    kept, removed = pf.dedupe(
        items, title=lambda i: i[1], where=lambda i: i[2], rank=lambda _: (0,)
    )
    assert [i[0] for i in kept] == ["a", "c"]
    assert [(d[0], k[0]) for d, k in removed] == [("b", "a")]


def test_dedupe_keeps_the_more_severe_and_only_true_twins():
    items = [
        ("a", "Fee floor applies to every lender", "fee.ts:3", 1),
        ("b", "fee floor applies to every  lender", None, 2),  # same title
        ("c", "Floor applies to every lender here", "fee.ts:3", 0),  # like a only
        ("d", "Totally different defect", "fee.ts:3", 2),  # same line only
        ("e", "Fee floor applies", "fee.ts:9", 2),  # same file only
    ]
    kept, removed = pf.dedupe(
        items, title=lambda i: i[1], where=lambda i: i[2], rank=lambda i: (i[3],)
    )
    # c is like a, but a lost to b (no path): compared with b only, c stays
    assert [i[0] for i in kept] == ["b", "c", "d", "e"]
    assert [(d[0], k[0]) for d, k in removed] == [("a", "b")]


def test_dedupe_tie_keeps_the_earlier():
    kept, removed = pf.dedupe(
        ["x one", "X one"], title=str, where=lambda _: None, rank=lambda _: (0,)
    )
    assert kept == ["x one"] and removed == [("X one", "x one")]
