"""Stage 0, deterministic: which files matter, how big the PR really is,
and which domain passes the review must run.

Ported from reviewer-agent ``src/agent/triage.ts`` (dcd38b2).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Final, Literal

from switchboard.pr_review.config import PassRule

Bucket = Literal["skip", "low-risk", "standard"]

OVERSIZED_LINES: Final = 3000
MAX_SEAMS: Final = 12
DOCS_LABEL_CODE_LINES: Final = 1000

_SKIP: Final = tuple(
    re.compile(pattern)
    for pattern in (
        r"(^|/)(pnpm-lock\.yaml|package-lock\.json|yarn\.lock)$",
        r"(^|/)dist/",
        r"\.snap$",
        r"\.min\.(js|css)$",
        r"^packages/database/scripts/fixtures/",
        r"/drizzle/meta/[^/]*snapshot\.json$",
        r"(^|/)\.planning/",
        r"(^|/)generated/",
        r"\.tsbuildinfo$",
        r"zip-code-market-tier",
        r"(^|/)fixtures?/",
        r"^docs/superpowers/",
        r"(^|/)\.superpowers/",
    )
)
_LOW_RISK: Final = tuple(
    re.compile(pattern)
    for pattern in (
        r"(^|/)(__tests__|tests?|e2e)/",
        r"\.(test|spec)(\.[a-z]+)?\.[cm]?[jt]sx?$",
        r"\.mdx?$",
    )
)
_DOCS: Final = re.compile(r"\.mdx?$")
_DOCS_TITLE: Final = re.compile(r"\b(docs?|specs?|plans?|design doc)\b", re.IGNORECASE)

# The domain passes are configuration (INFRA-890): each served
# repository's ``rules.<owner/repo>.passes`` in ``config/pr-review.yaml``.


@dataclass(frozen=True)
class DiffFile:
    path: str
    additions: int
    deletions: int
    bucket: Bucket = "standard"

    @property
    def lines(self) -> int:
        return self.additions + self.deletions


@dataclass(frozen=True)
class Seam:
    name: str
    files: tuple[str, ...]
    lines: int


@dataclass(frozen=True)
class Triage:
    files: tuple[DiffFile, ...]
    reviewed_lines: int
    oversized: bool
    seams: tuple[Seam, ...]
    passes: tuple[str, ...]
    docs_label_with_code: bool
    buckets: dict[str, int] = field(default_factory=dict)

    @property
    def reviewed_files(self) -> tuple[DiffFile, ...]:
        return tuple(f for f in self.files if f.bucket != "skip")


def _renamed_to(path: str) -> str:
    if "{" in path:
        return re.sub(r"\{[^}]* => ([^}]*)\}", r"\1", path).replace("//", "/")
    arrow = path.find(" => ")
    return path[arrow + 4 :] if arrow >= 0 else path


def parse_numstat(text: str) -> tuple[DiffFile, ...]:
    """``git diff --numstat --find-renames`` -> files (binary counts as 0)."""

    out: list[DiffFile] = []
    for line in text.split("\n"):
        match = re.match(r"^(\d+|-)\t(\d+|-)\t(.+)$", line)
        if not match:
            continue
        added, deleted, path = match.groups()
        out.append(
            DiffFile(
                path=_renamed_to(path),
                additions=0 if added == "-" else int(added),
                deletions=0 if deleted == "-" else int(deleted),
            )
        )
    return tuple(out)


def bucket_of(path: str) -> Bucket:
    if any(pattern.search(path) for pattern in _SKIP):
        return "skip"
    if any(pattern.search(path) for pattern in _LOW_RISK):
        return "low-risk"
    return "standard"


def _seams(files: tuple[DiffFile, ...]) -> tuple[Seam, ...]:
    by_name: dict[str, tuple[list[str], int]] = {}
    for file in files:
        parts = file.path.split("/")
        name = "/".join(parts[:2]) if len(parts) > 2 else parts[0]
        paths, lines = by_name.get(name, ([], 0))
        paths.append(file.path)
        by_name[name] = (paths, lines + file.lines)
    seams = sorted(
        (Seam(name, tuple(paths), lines) for name, (paths, lines) in by_name.items()),
        key=lambda seam: -seam.lines,
    )
    if len(seams) <= MAX_SEAMS:
        return tuple(seams)
    head, rest = seams[: MAX_SEAMS - 1], seams[MAX_SEAMS - 1 :]
    other = Seam(
        "other",
        tuple(path for seam in rest for path in seam.files),
        sum(seam.lines for seam in rest),
    )
    return (*head, other)


def triage(
    *, files: tuple[DiffFile, ...], title: str, passes: Sequence[PassRule] = ()
) -> Triage:
    """``passes``: the repository's configured domain passes, in order; a
    pass runs when any reviewed (not skipped) path matches it."""

    bucketed = tuple(
        DiffFile(f.path, f.additions, f.deletions, bucket_of(f.path)) for f in files
    )
    reviewed = tuple(f for f in bucketed if f.bucket != "skip")
    reviewed_lines = sum(f.lines for f in reviewed)
    code_lines = sum(f.lines for f in reviewed if not _DOCS.search(f.path))
    selected = tuple(
        rule.name
        for rule in passes
        if any(rule.compiled().search(f.path) for f in reviewed)
    )
    buckets = {"skip": 0, "low-risk": 0, "standard": 0}
    for file in bucketed:
        buckets[file.bucket] += 1
    return Triage(
        files=bucketed,
        reviewed_lines=reviewed_lines,
        oversized=reviewed_lines > OVERSIZED_LINES,
        seams=_seams(reviewed),
        passes=selected,
        docs_label_with_code=bool(_DOCS_TITLE.search(title))
        and code_lines > DOCS_LABEL_CODE_LINES,
        buckets=buckets,
    )
