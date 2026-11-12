"""080: the review post-filter rules both review surfaces lacked.

Ported from control-center ``jobs/postfilter.ts`` (the nit rule,
``ensureFileAnchor`` and the dedupe). Pure: no db, no config. The 077 PR
reviewer (``pr_review/pipeline.py``) and CC4's task review
(``compose/review_pipeline.py``) each apply them through their own finding
shape; see the spec's gap table (2026-11-12-080) for what each already had.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence

# A nit is said at the start, as a whole word: "Nit: ...", "nitpick -",
# "(nit) ...", "Style: ...". "unit", "init", "a nit in ..." are not.
_NIT = re.compile(
    r"^\W*(nit|nits|nitpick|nit-pick)\b|^\W*(style|naming|typo|formatting)\s*[:\-—]",
    re.IGNORECASE,
)
# `path/to/file.py:123` at the start (control-center's EVIDENCE_ANCHOR): the
# path has a `/` or a `.`, the line is 1 or more.
_PATH = r"[A-Za-z0-9_@.()\[\]+~-]*[./][A-Za-z0-9_@.()\[\]/+~-]*"
_ANCHOR = re.compile(rf"^`?({_PATH}):([0-9]+)")
_WORD = re.compile(r"[a-z0-9]+")


def is_nit(text: str) -> bool:
    return bool(_NIT.search(text or ""))


def anchor_of(text: str) -> tuple[str, int] | None:
    """The ``(path, line)`` a text starts with; never outside the repository
    (absolute, ``..``) and never line 0."""
    m = _ANCHOR.match((text or "").strip())
    if m is None:
        return None
    path, line = re.sub(r"^\./", "", m.group(1)), int(m.group(2))
    if line < 1 or path.startswith("/") or ".." in path.split("/") or not path:
        return None
    return path, line


def _words(text: str) -> set[str]:
    return {w for w in _WORD.findall((text or "").lower()) if len(w) > 2}


def same(a_title: str, a_where: str | None, b_title: str, b_where: str | None) -> bool:
    """The same finding: the same title, or the same ``path:line`` and title
    words overlapping by half or more (Jaccard). A shared file alone is not."""
    if " ".join(a_title.lower().split()) == " ".join(b_title.lower().split()):
        return True
    if a_where is None or a_where != b_where:
        return False
    x, y = _words(a_title), _words(b_title)
    if not x or not y:
        return False
    return len(x & y) / len(x | y) >= 0.5


def dedupe[T](
    items: Sequence[T],
    *,
    title: Callable[[T], str],
    where: Callable[[T], str | None],
    rank: Callable[[T], tuple[int, ...]],
) -> tuple[list[T], list[tuple[T, T]]]:
    """(kept, removed) in input order; ``removed`` pairs ``(duplicate,
    kept_one)`` (the group's survivor). Of a group the higher ``rank`` is
    kept, the earlier on a tie; an item joins a group when it is the same as
    any member, kept or removed."""
    groups: list[list[T]] = []  # each group's survivor first
    for item in items:
        group = next(
            (
                g
                for g in groups
                if any(same(title(m), where(m), title(item), where(item)) for m in g)
            ),
            None,
        )
        if group is None:
            groups.append([item])
        elif rank(item) > rank(group[0]):
            group.insert(0, item)
        else:
            group.append(item)
    kept = [g[0] for g in groups]
    removed = [(m, g[0]) for g in groups for m in g[1:]]
    return kept, removed
