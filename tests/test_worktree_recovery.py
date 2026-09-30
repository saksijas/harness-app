"""Real-git tests for the INFRA-386 S1b recovery archive/retention ports.

Real bare origin + clone + linked worktree, the real ``WorktreeGit``
adapter (model: ``tests/integration/test_worktree_cleanup.py``'s
``Harness`` and ``tests/test_worktrees.py``'s ``_run_git``) -- no fakes
anywhere in this file.
"""

from __future__ import annotations

import os
import stat
import subprocess
import tarfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from hermes_orchestrator.git import SubprocessGitRunner, WorktreeGit
from hermes_orchestrator.worktree_recovery import (
    IntegrationRetention,
    RecoveryArchiveFailed,
    RecoveryArchiveWriter,
)


@dataclass(frozen=True)
class Lease:
    lease_id: str
    project_key: str
    issue_id: str
    branch: str | None
    remote: str
    integration_branch: str


def _env(tmp_path: Path) -> dict[str, str]:
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }


def _run_git(args: tuple[str, ...], cwd: Path, env: dict[str, str]) -> str:
    result = subprocess.run(
        ("git", *args), cwd=cwd, env=env, capture_output=True, text=True, check=True
    )
    return result.stdout


def _ls_remote(origin: Path, env: dict[str, str]) -> str:
    return _run_git(("ls-remote", str(origin)), origin, env)


@dataclass
class Harness:
    tmp_path: Path
    env: dict[str, str]
    origin: Path
    repo: Path
    worktree: Path
    git: WorktreeGit
    archive_dir: Path
    writer: RecoveryArchiveWriter
    retention: IntegrationRetention

    def run(self, *args: str, cwd: Path | None = None) -> str:
        return _run_git(args, cwd if cwd is not None else self.repo, self.env)

    def head(self, path: Path | None = None) -> str:
        return self.git.head_sha(path if path is not None else self.worktree)

    def lease(self, **overrides: object) -> Lease:
        base: dict[str, object] = {
            "lease_id": "lease-1",
            "project_key": "demo",
            "issue_id": "ENG-1",
            "branch": "feature/eng-1",
            "remote": "origin",
            "integration_branch": "main",
        }
        base.update(overrides)
        return Lease(**base)  # type: ignore[arg-type]


@pytest.fixture
def harness(tmp_path: Path) -> Iterator[Harness]:
    env = _env(tmp_path)
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _run_git(("init", "--bare"), origin, env)

    repo = tmp_path / "repo"
    repo.mkdir()
    _run_git(("init", "-b", "main"), repo, env)
    _run_git(("remote", "add", "origin", str(origin)), repo, env)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _run_git(("add", "-A"), repo, env)
    _run_git(("commit", "-m", "initial"), repo, env)
    _run_git(("push", "origin", "main"), repo, env)

    worktree = tmp_path / "worktrees" / "eng-1"
    _run_git(
        ("worktree", "add", "-b", "feature/eng-1", str(worktree), "main"), repo, env
    )

    archive_dir = tmp_path / "archives"
    git_port = WorktreeGit(runner=SubprocessGitRunner(env=env))
    writer = RecoveryArchiveWriter(archive_dir, git_port)
    retention = IntegrationRetention(git_port)
    yield Harness(
        tmp_path=tmp_path,
        env=env,
        origin=origin,
        repo=repo,
        worktree=worktree,
        git=git_port,
        archive_dir=archive_dir,
        writer=writer,
        retention=retention,
    )


# --------------------------------------------------------------------
# RecoveryArchiveWriter
# --------------------------------------------------------------------


def test_archive_dirty_tree_bundles_patch_and_untracked(harness: Harness) -> None:
    (harness.worktree / "extra.txt").write_text("new commit\n", encoding="utf-8")
    _run_git(("add", "-A"), harness.worktree, harness.env)
    _run_git(("commit", "-m", "one unpushed commit"), harness.worktree, harness.env)
    head_sha = harness.head()

    (harness.worktree / "README.md").write_text("work in progress\n", "utf-8")
    (harness.worktree / "notes.txt").write_text("untracked\n", "utf-8")

    receipt = harness.writer.archive(harness.lease(), harness.worktree, head_sha)

    assert receipt.head_sha == head_sha
    assert receipt.bundle_path is not None
    assert receipt.patch_path is not None
    assert receipt.untracked_path is not None
    # INFRA-386 F6: the archive directory is keyed by lease, head, AND
    # the uncommitted state -- never just "lease-head" -- so it never
    # collides with a clean-tree or differently-dirty archive at the
    # same head.
    archive_path = Path(receipt.archive_path)
    assert archive_path.parent == harness.archive_dir / "demo"
    prefix = f"lease-1-{head_sha[:12]}-"
    assert archive_path.name.startswith(prefix)
    dirty_suffix = archive_path.name.removeprefix(prefix)
    assert dirty_suffix != "clean"
    assert len(dirty_suffix) == 12
    int(dirty_suffix, 16)  # a hex digest prefix, not an arbitrary marker

    # Manifest hashes match the actual files on disk.
    import hashlib
    import json

    manifest = json.loads(
        (Path(receipt.archive_path) / "manifest.json").read_text("utf-8")
    )
    assert manifest["lease_id"] == "lease-1"
    assert manifest["head_sha"] == head_sha
    assert manifest["branch"] == "feature/eng-1"
    for name, expected in manifest["files"].items():
        actual = hashlib.sha256(
            (Path(receipt.archive_path) / name).read_bytes()
        ).hexdigest()
        assert actual == expected
    digest = hashlib.sha256(
        (Path(receipt.archive_path) / "manifest.json").read_bytes()
    ).hexdigest()
    assert digest == receipt.digest

    # The bundle can be fetched into a fresh clone of origin to recover
    # the unpushed commit.
    recovered = harness.tmp_path / "recovered"
    _run_git(
        ("clone", str(harness.origin), str(recovered)), harness.tmp_path, harness.env
    )
    _run_git(
        ("fetch", receipt.bundle_path, f"{head_sha}:refs/heads/recovered"),
        recovered,
        harness.env,
    )
    _run_git(("checkout", "recovered"), recovered, harness.env)
    assert (recovered / "extra.txt").read_text("utf-8") == "new commit\n"
    assert _run_git(("rev-parse", "HEAD"), recovered, harness.env).strip() == head_sha

    # The patch applies cleanly on top of HEAD.
    apply_target = harness.tmp_path / "apply-target"
    _run_git(
        ("worktree", "add", "--detach", str(apply_target), head_sha),
        harness.repo,
        harness.env,
    )
    _run_git(
        ("apply", "--check", receipt.patch_path), apply_target, harness.env
    )
    _run_git(("apply", receipt.patch_path), apply_target, harness.env)
    assert (apply_target / "README.md").read_text("utf-8") == "work in progress\n"

    # The tar contains the untracked file.
    with tarfile.open(receipt.untracked_path) as tar:
        assert tar.getnames() == ["notes.txt"]
        extracted = tar.extractfile("notes.txt")
        assert extracted is not None
        assert extracted.read() == b"untracked\n"


def test_archive_clean_retained_tree_bundles_head_range_only(
    harness: Harness,
) -> None:
    (harness.worktree / "extra.txt").write_text("new commit\n", encoding="utf-8")
    _run_git(("add", "-A"), harness.worktree, harness.env)
    _run_git(("commit", "-m", "one unpushed commit"), harness.worktree, harness.env)
    head_sha = harness.head()

    receipt = harness.writer.archive(harness.lease(), harness.worktree, head_sha)

    assert receipt.bundle_path is not None
    assert receipt.patch_path is None
    assert receipt.untracked_path is None
    assert Path(receipt.archive_path).name.endswith("-clean")


def test_archive_clean_tree_twice_is_one_directory(harness: Harness) -> None:
    """INFRA-386 F6: a clean tree gets the fixed ``-clean`` marker, not
    a hash of empty input, and replaying it produces exactly one
    archive directory."""

    head_sha = harness.head()

    first = harness.writer.archive(harness.lease(), harness.worktree, head_sha)
    second = harness.writer.archive(harness.lease(), harness.worktree, head_sha)

    assert first == second
    assert Path(first.archive_path).name == f"lease-1-{head_sha[:12]}-clean"
    project_dir = harness.archive_dir / "demo"
    assert [p.name for p in project_dir.iterdir()] == [
        f"lease-1-{head_sha[:12]}-clean"
    ]


def test_archive_distinguishes_two_dirty_states_at_the_same_head(
    harness: Harness,
) -> None:
    """INFRA-386 F6 (the defect this fix closes): archiving a tree at
    head H with dirty state D1, then archiving it again at the SAME
    head H but with dirty state D2 (the operator kept editing), must
    NOT return D1's receipt and must NOT collide with D1's directory --
    that collision is exactly how a cleanup that reuses a stale
    ``(lease_id, head)`` receipt would silently discard D2 when the
    tree is removed.
    """

    head_sha = harness.head()

    (harness.worktree / "notes.txt").write_text("first draft\n", encoding="utf-8")
    first = harness.writer.archive(harness.lease(), harness.worktree, head_sha)
    assert first.untracked_path is not None
    with tarfile.open(first.untracked_path) as tar:
        assert tar.extractfile("notes.txt").read() == b"first draft\n"

    (harness.worktree / "notes.txt").write_text(
        "second draft, materially different\n", encoding="utf-8"
    )
    second = harness.writer.archive(harness.lease(), harness.worktree, head_sha)
    assert second.untracked_path is not None

    assert second.archive_path != first.archive_path
    assert second.head_sha == first.head_sha == head_sha
    assert Path(first.archive_path).exists()
    assert Path(second.archive_path).exists()
    assert harness.writer.verify(first) is True
    assert harness.writer.verify(second) is True

    # D2's receipt truthfully reflects D2, not D1.
    with tarfile.open(second.untracked_path) as tar:
        assert (
            tar.extractfile("notes.txt").read()
            == b"second draft, materially different\n"
        )
    # D1 was never overwritten or lost: its own archive still holds it.
    with tarfile.open(first.untracked_path) as tar:
        assert tar.extractfile("notes.txt").read() == b"first draft\n"

    project_dir = harness.archive_dir / "demo"
    assert len(list(project_dir.iterdir())) == 2


def test_archive_is_idempotent_and_rewrites_nothing(harness: Harness) -> None:
    """INFRA-386 F6 replay: calling ``archive`` again for the exact same
    head AND the exact same uncommitted state returns the identical
    receipt, creates no new directory, and rewrites nothing -- byte for
    byte, not just "the same files exist"."""

    (harness.worktree / "README.md").write_text("work in progress\n", "utf-8")
    (harness.worktree / "notes.txt").write_text("untracked\n", "utf-8")
    head_sha = harness.head()

    first = harness.writer.archive(harness.lease(), harness.worktree, head_sha)
    manifest_before = (Path(first.archive_path) / "manifest.json").read_bytes()
    stats_before = {
        path.name: path.stat().st_mtime_ns
        for path in Path(first.archive_path).iterdir()
    }
    project_dir = Path(first.archive_path).parent
    dirs_before = sorted(p.name for p in project_dir.iterdir())

    second = harness.writer.archive(harness.lease(), harness.worktree, head_sha)
    manifest_after = (Path(second.archive_path) / "manifest.json").read_bytes()
    stats_after = {
        path.name: path.stat().st_mtime_ns
        for path in Path(second.archive_path).iterdir()
    }
    dirs_after = sorted(p.name for p in project_dir.iterdir())

    assert second == first
    assert stats_after == stats_before
    assert manifest_after == manifest_before
    assert dirs_after == dirs_before


def test_archive_replaces_partial_directory(harness: Harness) -> None:
    (harness.worktree / "notes.txt").write_text("untracked\n", "utf-8")
    head_sha = harness.head()

    # The stray/crashed directory must be pre-created at exactly the
    # path this call will use, which -- since INFRA-386 F6 -- depends
    # on the current uncommitted state, not just the lease and head.
    dirty_digest = harness.writer._dirty_digest(harness.worktree)
    target = (
        harness.archive_dir / "demo" / f"lease-1-{head_sha[:12]}-{dirty_digest[:12]}"
    )
    target.mkdir(parents=True)
    (target / "manifest.json").write_text("not json at all", encoding="utf-8")
    (target / "stray.bin").write_bytes(b"leftover from a crashed writer")

    receipt = harness.writer.archive(harness.lease(), harness.worktree, head_sha)

    assert receipt.untracked_path is not None
    assert not (target / "stray.bin").exists()
    import json

    manifest = json.loads((target / "manifest.json").read_text("utf-8"))
    assert manifest["head_sha"] == head_sha


def test_archive_failure_raises_typed_and_leaves_nothing(harness: Harness) -> None:
    (harness.worktree / "notes.txt").write_text("untracked\n", "utf-8")
    head_sha = harness.head()

    harness.archive_dir.mkdir(parents=True)
    original_mode = harness.archive_dir.stat().st_mode
    harness.archive_dir.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        with pytest.raises(RecoveryArchiveFailed):
            harness.writer.archive(harness.lease(), harness.worktree, head_sha)
    finally:
        harness.archive_dir.chmod(original_mode)

    assert list(harness.archive_dir.iterdir()) == []


# --------------------------------------------------------------------
# IntegrationRetention
# --------------------------------------------------------------------


def test_retention_squash_merged_deleted_branch_merge_sha_contains(
    harness: Harness,
) -> None:
    (harness.worktree / "feature.txt").write_text("feature work\n", "utf-8")
    _run_git(("add", "-A"), harness.worktree, harness.env)
    _run_git(("commit", "-m", "feature commit"), harness.worktree, harness.env)
    head_sha = harness.head()

    # Squash-merge onto main: a real squash has only main's own prior
    # tip as its parent, never the feature head.
    _run_git(("checkout", "main"), harness.repo, harness.env)
    _run_git(
        ("merge", "--squash", "feature/eng-1"), harness.repo, harness.env
    )
    _run_git(("commit", "-m", "squash merge feature/eng-1"), harness.repo, harness.env)
    squash_sha = harness.head(harness.repo)
    _run_git(("push", "origin", "main"), harness.repo, harness.env)
    # The feature branch is never pushed/retained on origin at all,
    # which is the observable equivalent of "deleted on origin".

    # A verified merge commit is produced separately (e.g. by the
    # review/merge machinery elsewhere), with the feature HEAD as a
    # real parent -- this is the "merge sha" retention evidence, kept
    # only as a local object, never pushed anywhere.
    tree = harness.run("rev-parse", f"{squash_sha}^{{tree}}").strip()
    merge_sha = harness.run(
        "commit-tree", tree, "-p", squash_sha, "-p", head_sha,
        "-m", "verified merge evidence",
    ).strip()

    before = _ls_remote(harness.origin, harness.env)

    without_merge_sha = harness.retention.head_retained(
        harness.repo,
        head_sha,
        remote="origin",
        integration_branch="main",
    )
    assert without_merge_sha is None

    with_merge_sha = harness.retention.head_retained(
        harness.repo,
        head_sha,
        remote="origin",
        integration_branch="main",
        merge_sha=merge_sha,
    )
    assert with_merge_sha == "merge_sha_contains"

    after = _ls_remote(harness.origin, harness.env)
    assert after == before


def test_retention_fast_forward_merged_deleted_branch_integration_contains(
    harness: Harness,
) -> None:
    (harness.worktree / "feature.txt").write_text("feature work\n", "utf-8")
    _run_git(("add", "-A"), harness.worktree, harness.env)
    _run_git(("commit", "-m", "feature commit"), harness.worktree, harness.env)
    head_sha = harness.head()
    _run_git(("push", "origin", "feature/eng-1"), harness.worktree, harness.env)

    _run_git(("checkout", "main"), harness.repo, harness.env)
    _run_git(("merge", "--ff-only", "feature/eng-1"), harness.repo, harness.env)
    _run_git(("push", "origin", "main"), harness.repo, harness.env)
    _run_git(
        ("push", "origin", "--delete", "feature/eng-1"), harness.repo, harness.env
    )

    before = _ls_remote(harness.origin, harness.env)

    retained = harness.retention.head_retained(
        harness.repo,
        head_sha,
        remote="origin",
        integration_branch="main",
    )
    assert retained == "integration_contains"

    after = _ls_remote(harness.origin, harness.env)
    assert after == before


def test_retention_diverged_returns_none(harness: Harness) -> None:
    (harness.worktree / "feature.txt").write_text("feature work\n", "utf-8")
    _run_git(("add", "-A"), harness.worktree, harness.env)
    _run_git(("commit", "-m", "feature commit"), harness.worktree, harness.env)
    head_sha = harness.head()

    (harness.repo / "unrelated.txt").write_text("main moved on\n", "utf-8")
    _run_git(("add", "-A"), harness.repo, harness.env)
    _run_git(("commit", "-m", "main diverges"), harness.repo, harness.env)
    _run_git(("push", "origin", "main"), harness.repo, harness.env)

    before = _ls_remote(harness.origin, harness.env)

    retained = harness.retention.head_retained(
        harness.worktree,
        head_sha,
        remote="origin",
        integration_branch="main",
    )
    assert retained is None

    after = _ls_remote(harness.origin, harness.env)
    assert after == before


def test_retention_never_pushes_creates_or_deletes_refs(harness: Harness) -> None:
    """Belt-and-suspenders: the port's own git port never exposes a
    push/delete call in the first place, but this asserts the observed
    behavior too, across a mixed sequence of calls."""

    (harness.worktree / "feature.txt").write_text("feature work\n", "utf-8")
    _run_git(("add", "-A"), harness.worktree, harness.env)
    _run_git(("commit", "-m", "feature commit"), harness.worktree, harness.env)
    head_sha = harness.head()

    before = _ls_remote(harness.origin, harness.env)
    for _ in range(3):
        harness.retention.head_retained(
            harness.worktree,
            head_sha,
            remote="origin",
            integration_branch="main",
            merge_sha=head_sha,
        )
    after = _ls_remote(harness.origin, harness.env)
    assert after == before


# --------------------------------------------------------------------
# INFRA-386 F3: pre-removal re-verification
# --------------------------------------------------------------------


def test_verify_accepts_an_intact_archive_and_refuses_a_tampered_one(
    harness: Harness,
) -> None:
    """``RecoveryArchiveWriter.verify`` / :func:`verify_archive` is the
    custodian's last check before the forced removal of a dirty tree:
    true only while the manifest hashes to the journaled digest AND
    every listed file still hashes as the manifest recorded."""

    from hermes_orchestrator.worktree_recovery import verify_archive

    (harness.worktree / "README.md").write_text("work in progress\n", "utf-8")
    (harness.worktree / "notes.txt").write_text("untracked\n", "utf-8")
    receipt = harness.writer.archive(harness.lease(), harness.worktree, harness.head())

    assert harness.writer.verify(receipt) is True
    assert verify_archive(Path(receipt.archive_path), receipt.digest) is True
    # A digest that is not the manifest's is refused even though the
    # directory is intact.
    assert verify_archive(Path(receipt.archive_path), "0" * 64) is False
    # An archive that never existed is refused, never raised.
    absent = harness.archive_dir / "demo" / "absent"
    assert verify_archive(absent, receipt.digest) is False

    assert receipt.patch_path is not None
    Path(receipt.patch_path).write_text("tampered\n", encoding="utf-8")
    assert harness.writer.verify(receipt) is False
    assert verify_archive(Path(receipt.archive_path), receipt.digest) is False

    # A missing listed file is refused too.
    Path(receipt.patch_path).unlink()
    assert harness.writer.verify(receipt) is False
