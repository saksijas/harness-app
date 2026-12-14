"""``--guidance-ref`` (replay only): read the repository's guidance at a
named ref, so a docs rule change (Harness #1223) can be tried on PRs that
merged before it. Live reviews always read the merge base."""

from __future__ import annotations

import argparse
import subprocess
from pathlib import Path

import pytest

from switchboard.pr_review.cli import apply_replay
from switchboard.pr_review.workspace import WorkspaceError, guidance_commit


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "config", "user.email", "t@t")
    git(tmp_path, "config", "user.name", "t")
    (tmp_path / "rules.md").write_text("old\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-q", "-m", "old")
    (tmp_path / "rules.md").write_text("new\n")
    git(tmp_path, "commit", "-q", "-am", "new")
    return tmp_path


def test_without_a_ref_guidance_is_read_at_the_merge_base(repo: Path) -> None:
    base = git(repo, "rev-parse", "HEAD~1")
    assert guidance_commit(repo, base, None) == base


def test_a_ref_resolves_to_its_commit(repo: Path) -> None:
    base = git(repo, "rev-parse", "HEAD~1")
    assert guidance_commit(repo, base, "main") == git(repo, "rev-parse", "main")


def test_an_unknown_ref_fails_the_checkout(repo: Path) -> None:
    with pytest.raises(WorkspaceError):
        guidance_commit(repo, "HEAD", "no-such-ref")


def test_guidance_ref_needs_replay() -> None:
    args = argparse.Namespace(
        replay=False, guidance_ref="main", dry_run=False, force=False, full=False
    )
    with pytest.raises(SystemExit):
        apply_replay(args)
    ok = argparse.Namespace(
        replay=True, guidance_ref="main", dry_run=False, force=False, full=False
    )
    apply_replay(ok)
    assert ok.dry_run and ok.force and ok.full
