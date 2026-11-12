"""086 T3 (spec 2026-11-12-086 §3, R19, R20, R23): the paths a composed
task's approved plan names, and whether a changed file is outside them.

Pure and bounded. The plan text is agent-written, so hostile: it is read as
text, never compiled into a regular expression. `extract` takes backticked
tokens that look like repo-relative paths (a `/` or a file extension, no
spaces, no scheme), strips `./` and a `:line` / `:line-line` suffix, and keeps
plain paths, folders (ending in `/`) and globs (`*`, `**`). A changed file F
is in scope when some path P equals F or ends F on a component boundary, a
folder is a prefix of F or of a suffix of F, or a glob matches F or a suffix
of F. Matching is component by component with a two-pointer wildcard match
(no backtracking regex), so a pattern built to be slow is not.

The flag is advisory (R22): `outside` answers a reviewer's hint, never a gate.
"""

import re
import threading
from collections import OrderedDict
from dataclasses import dataclass

MAX_TEXT = 1024 * 1024  # the kept copy's cap (plan_keep.MAX_PLAN_BYTES)
MAX_PATTERNS = 500
MAX_PATTERN_LEN = 200
MAX_WILDCARDS = 4
MAX_PATTERN_PARTS = 32  # components in one pattern
MAX_PATH_PARTS = 256  # a deeper changed file is outside, unmatched
MAX_GLOB_CELLS = 20_000  # one file's glob table cells, all globs together
CACHE_SIZE = 32

# R23: generated churn, never flagged
ALWAYS = (
    "pnpm-lock.yaml",
    "uv.lock",
    "package-lock.json",
    "**/openapi.json",
    "**/schema.d.ts",
    "**/docs/tokens.md",
    "**/*.e2e.json",
    "**/__screenshots__/**",
)

_TOKEN = re.compile(r"`([^`\s]+)`")  # one inline code span, no whitespace
_CHARS = re.compile(r"[A-Za-z0-9_.\-/*@+~]+")
_LINE = re.compile(r":\d+(?:[-:]\d+){0,2}$")  # :12, :12-30, :12:5, :12:5-9
_ANCHOR = re.compile(r"#L\d+(?:-L?\d+)?$")  # GitHub's #L12, #L12-L30
_PUNCT = ".,;:!?)]}'\""  # prose around a token: `src/a.py`. or `a.py`,
# top-level files with no extension that plans name bare
NAMES = frozenset(
    {"Makefile", "Dockerfile", "Containerfile", "Justfile", "Procfile",
     "Gemfile", "Rakefile", "Vagrantfile", "README", "LICENSE", "NOTICE",
     "CHANGELOG", "CODEOWNERS", "AUTHORS"}
)  # fmt: skip
_EXT_ONLY = re.compile(r"\*+\.[A-Za-z0-9_.-]+")  # `*.py`, `**.d.ts`
_EXT = re.compile(r"\.[A-Za-z][A-Za-z0-9_-]{0,15}$")
_STARS = re.compile(r"\*+")


@dataclass(frozen=True)
class Scope:
    files: frozenset[str]  # plain paths: F == P or F ends with "/" + P
    folders: frozenset[str]  # without the trailing "/"
    globs: tuple[tuple[str, ...], ...]  # components; "**" spans any number
    patterns: int  # how many patterns were kept (at most MAX_PATTERNS)
    depth: int = 0  # the most components in any file or folder
    heads: frozenset[str] = frozenset()  # their first components


def _pattern(token: str) -> str | None:
    """The token as a pattern, or None when it does not look like a
    repo-relative path or is too broad to mean anything."""
    if len(token) > MAX_PATTERN_LEN:
        return None
    token = token.rstrip(_PUNCT)
    token = _LINE.sub("", _ANCHOR.sub("", token)).rstrip(_PUNCT)
    while token.startswith("./"):
        token = token[2:]
    if not token or not _CHARS.fullmatch(token):
        return None  # a scheme, a call, a colon, ...
    if token.startswith(("/", "~")):
        return None  # absolute or home: not repo-relative
    stars = _STARS.findall(token)
    if len(stars) > MAX_WILDCARDS or any(len(s) > 2 for s in stars):
        return None
    folder = token.endswith("/")
    body = token.rstrip("/")
    parts = body.split("/")
    if any(p in ("", ".", "..") for p in parts) or len(parts) > MAX_PATTERN_PARTS:
        return None
    if "/" not in token and not _EXT.search(parts[-1]) and token not in NAMES:
        return None  # a bare word: not a path
    if not body.replace("*", "").replace("/", ""):
        return None  # only `*`, `**`, `/`: matches everything
    if all(p == "**" or p == "*" or _EXT_ONLY.fullmatch(p) for p in parts):
        return None  # `*.py`, `**/*.py`: every file of a kind
    literal = [p for p in parts if "*" not in p]
    if len(parts[0]) == 1 and literal == parts[:1] and (folder or len(parts) > 1):
        return None  # a top-level folder of one character (`a/`, `a/**`)
    if any("**" in p and p != "**" for p in parts):
        return None  # `a**b`: not a glob this reads
    return body + ("/" if folder else "")


def _build(patterns: list[str]) -> Scope:
    files: set[str] = set()
    folders: set[str] = set()
    globs: list[tuple[str, ...]] = []
    for p in patterns:
        folder = p.endswith("/")
        body = p.rstrip("/")
        if "*" in body:
            parts = tuple(body.split("/")) + (("**",) if folder else ())
            globs.append(parts)
        elif folder:
            folders.add(body)
        else:
            files.add(body)
            if body not in NAMES and not _EXT.search(body.rsplit("/", 1)[-1]):
                folders.add(body)  # `src/components`: a folder too
    named = [x.split("/") for x in files | folders]
    return Scope(
        frozenset(files), frozenset(folders), tuple(globs), len(patterns),
        depth=max((len(x) for x in named), default=0),
        heads=frozenset(x[0] for x in named),
    )  # fmt: skip


def extract(text: str) -> Scope:
    """The paths `text` names in backticks (at most MAX_PATTERNS, from the
    first MAX_TEXT characters)."""
    seen: dict[str, None] = {}
    for m in _TOKEN.finditer(text[:MAX_TEXT]):
        p = _pattern(m.group(1))
        if p is not None and p not in seen:
            seen[p] = None
            if len(seen) >= MAX_PATTERNS:
                break
    return _build(list(seen))


def _star_match(pattern: str, name: str) -> bool:
    """`*` in one path component (any run of characters), the two-pointer
    match: O(len(pattern) * len(name)) at worst, no backtracking blow-up."""
    p = n = 0
    star = mark = -1
    while n < len(name):
        if p < len(pattern) and pattern[p] != "*" and pattern[p] == name[n]:
            p += 1
            n += 1
        elif p < len(pattern) and pattern[p] == "*":
            star, mark = p, n
            p += 1
        elif star != -1:
            p = star + 1
            mark += 1
            n = mark
        else:
            return False
    while p < len(pattern) and pattern[p] == "*":
        p += 1
    return p == len(pattern)


class _Spent(Exception):
    """One file's glob budget (MAX_GLOB_CELLS) ran out."""


def _glob_match(glob: tuple[str, ...], parts: list[str], budget: list[int]) -> bool:
    """Whether the components `glob` match `parts` whole ("**": zero or more
    components). A table over (glob index, path index), filled from the end:
    O(len(glob) * len(parts)) component matches, charged to `budget`."""
    if sum(1 for g in glob if g != "**") > len(parts):
        return False
    if glob[-1] != "**" and not _star_match(glob[-1], parts[-1]):
        return False  # the last component is anchored at the end
    n = len(parts)
    below = [False] * n + [True]  # row len(glob): only the end matches the end
    for g in reversed(glob):
        budget[0] -= n + 1
        if budget[0] < 0:
            raise _Spent
        row = [False] * (n + 1)
        for j in range(n, -1, -1):
            if g == "**":
                row[j] = below[j] or (j < n and row[j + 1])
            else:
                row[j] = j < n and below[j + 1] and _star_match(g, parts[j])
        below = row
    return below[0]


def _in(scope: Scope, parts: list[str], budget: list[int]) -> bool:
    """Whether `scope` covers the path `parts`. Every run of components
    checked is at most scope.depth long and starts at a known first
    component, so a deep path costs O(len(parts) * depth)."""
    n, depth = len(parts), scope.depth
    for i in range(max(0, n - depth), n):  # a plain path ending F
        if parts[i] in scope.heads and "/".join(parts[i:]) in scope.files:
            return True
    if scope.folders:  # a folder that is a prefix of F or of a suffix of F
        for i in range(n - 1):
            if parts[i] not in scope.heads:
                continue
            for k in range(i + 1, min(n, i + depth + 1)):
                if "/".join(parts[i:k]) in scope.folders:
                    return True
    # a glob matching F or a suffix of F: as if it began with "**"
    return any(
        _glob_match(g if g[:1] == ("**",) else ("**", *g), parts, budget)
        for g in scope.globs
    )


_ALWAYS = _build(list(ALWAYS))  # trusted: not through _pattern's drops


def outside(scope: Scope, path: str) -> bool:
    """True when the plan names nothing that covers `path` (and it is not
    generated churn, R23)."""
    parts = path.strip("/").split("/")
    if len(parts) > MAX_PATH_PARTS:
        return True  # deeper than any real tree: flagged, never matched
    budget = [MAX_GLOB_CELLS]
    try:
        return not (_in(_ALWAYS, parts, budget) or _in(scope, parts, budget))
    except _Spent:
        return True  # too costly to tell: flagged for a look (advisory)


# R20: a plan blob's scope, compiled once
_CACHE: OrderedDict[str, Scope] = OrderedDict()
_LOCK = threading.Lock()


def scope_for(blob: str, text: str) -> Scope:
    """extract(text), kept by the plan's blob sha (at most CACHE_SIZE)."""
    with _LOCK:
        hit = _CACHE.get(blob)
        if hit is not None:
            _CACHE.move_to_end(blob)
            return hit
    got = extract(text)
    with _LOCK:
        _CACHE[blob] = got
        _CACHE.move_to_end(blob)
        while len(_CACHE) > CACHE_SIZE:
            _CACHE.popitem(last=False)
    return got


def forget_cache() -> None:
    with _LOCK:
        _CACHE.clear()
