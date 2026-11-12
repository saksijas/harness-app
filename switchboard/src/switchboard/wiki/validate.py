"""The commit gate's checks (079 D6; port of control-center `wiki/validate.ts`).

Pure: `store.py` gathers the inputs from git. The eight checks:

 1. scope        every changed path is `index.md`, `log.md` or a page path
 2. format       each changed page: frontmatter parses, `kind` matches its
                 folder, `## Brief` exists, Brief and page under their caps
 3. index        `index.md` exists, links every page, under its cap
 4. log          `log.md` only grew; every new heading is
                 `## [YYYY-MM-DD] <op> | <title>`; at least one was added
 5. links        every relative link in the index and the pages resolves
                 inside the wiki
 6. citations    every fact bullet a changed page gained (Related / Wanted
                 excepted) cites a source ref
 7. secrets/pii  no secret or PII shape in a changed file
 8. suppression  no rule phrasing in a changed page or the index (a page's
                 Brief is checked raw, code spans included)

`page_problems` (checks 2, 7 and 8 on one page) is re-run by `select.py` on
every committed page before it can be injected.
"""

from __future__ import annotations

import posixpath
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

from switchboard.wiki import refs
from switchboard.wiki.pages import INDEX, KIND_DIRS, LOG, is_page_path, parse_page

BRIEF_CAP: Final = 1200
PAGE_CAP: Final = 12_000
INDEX_CAP: Final = 8000
LOG_OPS: Final = ("ingest", "edit", "lint", "regen", "reject")
LOG_ENTRY: Final = re.compile(
    rf"^## \[\d{{4}}-\d{{2}}-\d{{2}}\] (?:{'|'.join(LOG_OPS)}) \| \S"
)
#: Sections whose bullets are links or wishes, not facts.
NO_CITE: Final = frozenset({"Related", "Wanted"})
_LINK = re.compile(r"\[[^\]\n]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_BULLET = re.compile(r"^\s*[-*]\s+\S")


@dataclass(frozen=True)
class Check:
    n: int
    name: str
    problems: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not self.problems


@dataclass(frozen=True)
class Verdict:
    checks: tuple[Check, ...]

    @property
    def ok(self) -> bool:
        return all(c.ok for c in self.checks)

    @property
    def reason(self) -> str:
        bad = [c for c in self.checks if not c.ok]
        return " · ".join(f"{c.n} {c.name}: {'; '.join(c.problems[:3])}" for c in bad)[
            :600
        ]


def without_code(text: str) -> str:
    """Fenced blocks and inline code hold examples, not links or claims."""
    return re.sub(r"`[^`\n]*`", "", re.sub(r"```.*?```", "", text, flags=re.DOTALL))


def relative_links(text: str) -> list[str]:
    out = []
    for m in _LINK.finditer(without_code(text)):
        target = m.group(1)
        if re.match(r"^[a-z][a-z0-9+.-]*:", target, re.IGNORECASE) or target[0] in "#/":
            continue
        if target := target.split("#", 1)[0]:
            out.append(target)
    return out


def added_lines(before: str, after: str) -> list[str]:
    """Lines of `after` not in `before` (a multiset difference: a moved line
    is not added)."""
    pool = Counter(line.strip() for line in before.split("\n"))
    out = []
    for line in after.split("\n"):
        if pool[line.strip()] > 0:
            pool[line.strip()] -= 1
        else:
            out.append(line)
    return out


def new_fact_bullets(before: str, after: str) -> list[tuple[str, str]]:
    """(section, line) of each fact bullet `after` gained."""
    added = Counter(line.strip() for line in added_lines(before, after))
    out = []
    section = ""
    lines = after.split("\n")
    front = bool(lines) and lines[0].strip() == "---"
    for i, line in enumerate(lines):
        if front:
            if i > 0 and line.strip() == "---":
                front = False
            continue
        m = re.match(r"^##\s+(.+?)\s*$", line)
        if m is not None and not line.startswith("###"):
            section = m.group(1)
            continue
        if not _BULLET.match(line) or section in NO_CITE:
            continue
        if added[line.strip()] > 0:
            added[line.strip()] -= 1
            out.append((section, line.strip()))
    return out


def validate(
    *,
    files: Mapping[str, str],
    changed: list[str],
    before: Mapping[str, str | None],
) -> Verdict:
    """`files`: every wiki file after the change (relative path -> text);
    `changed`: the paths added, modified or deleted; `before`: their text at
    HEAD (None: did not exist)."""
    now = [rel for rel in changed if rel in files]
    pages = [rel for rel in now if is_page_path(rel)]
    checks: list[Check] = []

    def add(n: int, name: str, problems: list[str]) -> None:
        checks.append(Check(n, name, tuple(problems)))

    # 1 scope
    add(1, "scope", [
        f"not a wiki path: {rel} (want index.md, log.md or "
        f"{{{','.join(KIND_DIRS)}}}/<slug>.md)"
        for rel in changed
        if rel not in (INDEX, LOG) and not is_page_path(rel)
    ])  # fmt: skip

    # 2 format
    add(2, "format", [x for rel in pages for x in format_problems(rel, files[rel])])

    # 3 index
    p: list[str] = []
    index = files.get(INDEX)
    if index is None:
        p.append("index.md is missing")
    else:
        if len(index) > INDEX_CAP:
            p.append(f"index.md is {len(index)} chars (cap {INDEX_CAP})")
        linked = {posixpath.normpath(t) for t in relative_links(index)}
        p += [
            f"index.md does not list {rel}"
            for rel in sorted(files)
            if is_page_path(rel) and rel not in linked
        ]
    add(3, "index", p)

    # 4 log
    p = []
    log = files.get(LOG)
    if log is None:
        p.append("log.md is missing")
    else:
        base = (before[LOG] or "").rstrip() if LOG in before else log.rstrip()
        if not log.startswith(base):
            p.append("log.md was rewritten (it is append-only)")
        else:
            tail = log[len(base) :].split("\n")
            heads = [line for line in tail if line.startswith("## ")]
            p += [
                f"log entry is not '## [YYYY-MM-DD] <op> | <title>': {h[:80]}"
                for h in heads
                if not LOG_ENTRY.match(h)
            ]
            p += [
                f"log has a heading that is not an entry: {line[:80]}"
                for i, line in enumerate(tail)
                if (re.match(r"^#(?!#)", line) and not (base == "" and i == 0))
                or line.startswith("###")
            ]
            if not heads:
                p.append("no log entry was appended")
    add(4, "log", p)

    # 5 links
    p = []
    for rel, text in sorted(files.items()):
        if rel != INDEX and not is_page_path(rel):
            continue
        for target in relative_links(text):
            resolved = posixpath.normpath(
                posixpath.join(posixpath.dirname(rel), target)
            )
            if resolved.startswith(".."):
                p.append(f"{rel}: link leaves the wiki: {target}")
            elif resolved not in files:
                p.append(f"{rel}: broken link {target}")
    add(5, "links", p)

    # 6 citations
    p = [
        f"{rel} ({section or 'top'}): a fact without a source: {refs.redact(line)[:80]}"
        for rel in pages
        for section, line in new_fact_bullets(before.get(rel) or "", files[rel])
        if not refs.CITATION.search(line)
    ]
    add(6, "citations", p)

    # 7 secrets and PII
    add(7, "secrets", [x for rel in now for x in secret_problems(rel, files[rel])])

    # 8 suppression
    add(8, "suppression", [
        x
        for rel in now
        if rel == INDEX or is_page_path(rel)
        for x in suppression_problems(rel, files[rel])
    ])  # fmt: skip
    return Verdict(tuple(checks))


# 079 fix round 1 (I1, M2): the per-page checks, shared by the gate and by
# selection (select.py re-runs them on every committed page it reads, so a
# raw `git commit` past the gate still never reaches a prompt).
def format_problems(rel: str, text: str) -> list[str]:
    """Check 2 on one page."""
    p: list[str] = []
    page = parse_page(rel, text)
    want = KIND_DIRS[rel.split("/", 1)[0]]
    if page.fm is None:
        p.append(f"{rel}: {page.fm_error}")
    elif page.fm.kind != want:
        p.append(f"{rel}: kind {page.fm.kind!r} in {rel.split('/')[0]}/ (want {want})")
    if "Brief" not in page.sections:
        p.append(f"{rel}: no '## Brief' section")
    elif len(page.brief) > BRIEF_CAP:
        p.append(f"{rel}: Brief is {len(page.brief)} chars (cap {BRIEF_CAP})")
    if len(text) > PAGE_CAP:
        p.append(f"{rel}: page is {len(text)} chars (cap {PAGE_CAP})")
    return p


def secret_problems(rel: str, text: str) -> list[str]:
    """Check 7 on one file (shape names only, never the match)."""
    return [
        *(
            f"{rel}: secret shape {s}"
            for s in refs.shape_hits(text, refs.SECRET_SHAPES)
        ),
        *(f"{rel}: PII shape {s}" for s in refs.shape_hits(text, refs.PII_SHAPES)),
    ]


def suppression_problems(rel: str, text: str) -> list[str]:
    """Check 8 on the index or one page. Code is skipped in the page body,
    but not in a page's Brief: the Brief is what a prompt gets, code spans
    included (M2)."""
    hit = refs.suppression_hit(without_code(text))
    if hit is None and is_page_path(rel):
        hit = refs.suppression_hit(parse_page(rel, text).brief)
    if hit is None:
        return []
    return [
        f"{rel}: rule phrasing {hit!r}: a rule belongs to the calibration "
        "or the operator's preferences, never the wiki"
    ]


def page_problems(rel: str, text: str) -> list[str]:
    """The cheap checks one committed page must pass to be injected: format
    (Brief cap included), secrets and PII, suppression."""
    return [
        *format_problems(rel, text),
        *secret_problems(rel, text),
        *suppression_problems(rel, text),
    ]
