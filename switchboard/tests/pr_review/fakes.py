"""Stand-ins for the GitHub and workspace records the pure modules read.

``github.py`` and ``workspace.py`` are ported by other 077 tasks; these carry
only the fields the pure engine touches, so these tests need neither.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class PrRef:
    owner: str
    repo: str
    number: int


@dataclass(frozen=True)
class PullRequest:
    ref: PrRef
    title: str
    body: str
    author: str
    head_sha: str
    base_sha: str
    head_ref: str
    base_ref: str
    state: str


@dataclass(frozen=True)
class ChangedFile:
    path: str
    status: str
    patch: str | None = None


@dataclass(frozen=True)
class Checkout:
    dir: Path
    scratch_dir: Path
    inputs_dir: Path
    git_dir: Path
    diff_path: Path
    diff_stat: str
    numstat: str
    commit_log: str
    merge_base: str
    head_sha: str
    guidance_files: tuple[str, ...]
    removed_instruction_files: tuple[str, ...]


@dataclass(frozen=True)
class PriorDelta:
    prior_head: str
    prior_merge_base: str
    changed_files: tuple[str, ...]
    changed_skipped: tuple[str, ...]
    unchanged_files: tuple[str, ...]
    diff_path: Path | None
    linear: bool
    base_moved: bool
