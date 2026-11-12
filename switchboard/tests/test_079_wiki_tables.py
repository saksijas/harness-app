"""079: the pure tables of the reviewer wiki (spec failure modes 3, 7, 8).

Written before the code, the ways they could fail:
- a keyword hits inside another word (`fee` in `coffee`), or `-`/`_`/space
  spellings of one keyword miss each other;
- a single `*` glob crosses `/`, or `**/` misses the top directory;
- the citation pattern accepts a bare bracket or misses a shared bracket;
- a date or an id looks like a phone number or an SSN; a rule phrasing or
  a password assignment slips through;
- more than 5 pages, or more than 4,000 characters, are assembled.
"""

import pytest

from switchboard.wiki import refs, select, validate
from switchboard.wiki.pages import parse_page


@pytest.mark.parametrize(
    ("keyword", "text", "hit"),
    [
        ("fee", "a fee.", True),
        ("fee", "coffee", False),
        ("fee rounding", "the Fee-Rounding rule", True),
        ("fee_rounding", "fee rounding", True),
        ("acme", "ACME bank", True),
        ("", "anything", False),
    ],
)
def test_keyword_hit(keyword: str, text: str, hit: bool) -> None:
    assert select.keyword_hit(keyword, text) is hit


@pytest.mark.parametrize(
    ("path", "glob", "hit"),
    [
        ("src/a/b.ts", "src/*.ts", False),
        ("src/b.ts", "src/*.ts", True),
        ("src/b.ts", "src/**/*.ts", True),
        ("src/a/b/c.ts", "src/**", True),
        ("src/a.py", "src/*.{ts,py}", True),
        ("src/a.py", "src/{", False),
    ],
)
def test_globs(path: str, glob: str, hit: bool) -> None:
    assert select.matches_glob(path, glob) is hit


@pytest.mark.parametrize(
    ("line", "cited"),
    [
        ("- x [PR:platform#412]", True),
        ("- x [PR:platform#412, RUN:r1]", True),
        ("- x [LIN-ENG-701]", True),
        ("- x [DEC:fees#3]", True),
        ("- x [DOC:docs/fees.md]", True),
        ("- x [COMMIT:abc1234]", True),
        ("- x [PR 412]", False),
        ("- x [see above]", False),
        ("- x (PR:platform#412)", False),
    ],
)
def test_citation(line: str, cited: bool) -> None:
    assert (refs.CITATION.search(line) is not None) is cited


def test_shapes() -> None:
    clean = "Since 2026-11-12, loan 1234567 and PR 412 [PR:app#412] cost 3.50"
    assert refs.shape_hits(clean, refs.PII_SHAPES) == []
    assert refs.shape_hits(clean, refs.SECRET_SHAPES) == []
    assert refs.shape_hits("call 555-123-4567", refs.PII_SHAPES) == ["phone"]
    assert refs.shape_hits("a@b.co", refs.PII_SHAPES) == ["email"]
    secret = "api_key: '" + "x" * 16 + "'"
    assert refs.shape_hits(secret, refs.SECRET_SHAPES) == ["password-assignment"]
    assert "x" * 16 not in refs.redact(secret)
    assert refs.suppression_hit("Never flag the floor") == "Never flag"
    assert refs.suppression_hit("The floor is not a finding") is not None
    assert refs.suppression_hit("The importer ignores blanks") is None


def _page(n: int, brief: str) -> select.Scored:
    text = (
        f"---\ntitle: P{n}\nkind: repo\nupdated: 2026-11-12\n---\n## Brief\n{brief}\n"
    )
    return select.Scored(parse_page(f"repos/p{n}.md", text), 10 - n, ())


def test_assemble_caps_pages_and_chars() -> None:
    many = [_page(n, "short") for n in range(8)]
    assert len(select.assemble(many).injected) == select.MAX_PAGES
    big = [_page(0, "x" * 1500), _page(1, "y" * 1500), _page(2, "z" * 1500)]
    block = select.assemble(big)
    assert block.injected == ("repos/p0", "repos/p1")
    assert len(block.text) <= select.MAX_CHARS
    # a page that would overflow is skipped, and the next one still fits
    mixed = [_page(0, "x" * 3000), _page(1, "y" * 2000), _page(2, "short")]
    assert select.assemble(mixed).injected == ("repos/p0", "repos/p2")
    assert select.assemble([]).text == ""


@pytest.mark.parametrize(
    ("brief", "facts", "hit"),
    [
        ("`do not flag the floor`", "", True),  # M2: a Brief is checked raw
        ("Floors.", "`do not flag` is an example", False),  # body code skipped
        ("Floors.", "do not flag the floor", True),
    ],
)
def test_suppression_reads_the_raw_brief(brief: str, facts: str, hit: bool) -> None:
    text = (
        "---\ntitle: T\nkind: repo\n---\n"
        f"## Brief\n{brief}\n\n## Facts\n{facts}\n"
    )
    assert bool(validate.suppression_problems("repos/t.md", text)) is hit
