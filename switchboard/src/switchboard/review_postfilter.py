"""080: the review post-filter rules both review surfaces lacked.

Ported from control-center ``jobs/postfilter.ts`` (the nit rule,
``ensureFileAnchor`` and the dedupe). Pure: no db, no config. The 077 PR
reviewer (``pr_review/pipeline.py``) and CC4's task review
(``compose/review_pipeline.py``) each apply them through their own finding
shape; see the spec's gap table (2026-11-12-080) for what each already had.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Sequence

# A nit is said at the start, as a whole word: "Nit: ...", "nitpick -",
# "(nit) ...". Only the word nit: "Typo:", "Naming:", "Style -" can lead a
# real defect. "unit", "init", "a nit in ..." are not nits either.
_NIT = re.compile(r"^\W*(nit|nits|nitpick|nit-pick)\b", re.IGNORECASE)
# `path/to/file.py:123` at the start (control-center's EVIDENCE_ANCHOR).
_PATH = r"[A-Za-z0-9_@.()\[\]+~-]*[./][A-Za-z0-9_@.()\[\]/+~-]*"
_ANCHOR = re.compile(rf"^`?({_PATH}):([0-9]+)")
_WORD = re.compile(r"[a-z0-9]+")
# A path with no `/` must end in one of these, so `api.example.com:443` and
# `127.0.0.1:8080` are not files.
EXTENSIONS: frozenset[str] = frozenset(
    [
        "py",
        "pyi",
        "ts",
        "tsx",
        "js",
        "jsx",
        "mjs",
        "cjs",
        "go",
        "rs",
        "rb",
        "java",
        "kt",
        "kts",
        "swift",
        "c",
        "h",
        "cc",
        "cpp",
        "hpp",
        "cs",
        "php",
        "sql",
        "md",
        "mdx",
        "yaml",
        "yml",
        "toml",
        "json",
        "sh",
        "bash",
        "css",
        "scss",
        "html",
        "vue",
        "svelte",
        "txt",
        "cfg",
        "ini",
        "lock",
        "prisma",
        "graphql",
        "proto",
        "tf",
    ]
)


def is_nit(text: str, *, severe: bool = False) -> bool:
    """A nit, and only when not severe (077 blocking, CC4 Critical/Important):
    a severe finding titled "Nit:" is kept."""
    return not severe and bool(_NIT.search(text or ""))


def anchor_of(
    text: str, known: Collection[str] | None = None
) -> tuple[str, int] | None:
    """The ``(path, line)`` a text starts with; never outside the repository
    (absolute, ``..``), never line 0, never a host:port. ``known``: the only
    paths accepted (077: the PR's changed files)."""
    m = _ANCHOR.match((text or "").strip())
    if m is None:
        return None
    path, line = re.sub(r"^\./", "", m.group(1)), int(m.group(2))
    if line < 1 or not path or path.startswith("/") or ".." in path.split("/"):
        return None
    if known is not None:
        return (path, line) if path in known else None
    if re.fullmatch(r"[0-9.]+", path):
        return None
    if "/" not in path and path.rsplit(".", 1)[-1].lower() not in EXTENSIONS:
        return None
    return path, line


def _words(text: str) -> set[str]:
    return {w for w in _WORD.findall((text or "").lower()) if len(w) > 2}


def _file(where: str | None) -> str | None:
    return None if where is None else where.rsplit(":", 1)[0]


def same(a_title: str, a_where: str | None, b_title: str, b_where: str | None) -> bool:
    """The same finding: the same title in the same file (or one has no
    path), or the same ``path:line`` and title words overlapping by half or
    more (Jaccard). A shared file alone is not; nor a title in two files."""
    fa, fb = _file(a_where), _file(b_where)
    if " ".join(a_title.lower().split()) == " ".join(b_title.lower().split()):
        return fa is None or fb is None or fa == fb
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
    kept_one)``. An item is compared with each group's survivor only (never
    transitively); of a pair the higher ``rank`` survives, the earlier on a
    tie."""
    groups: list[list[T]] = []  # each group's survivor first
    for item in items:
        group = next(
            (
                g
                for g in groups
                if same(title(g[0]), where(g[0]), title(item), where(item))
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
