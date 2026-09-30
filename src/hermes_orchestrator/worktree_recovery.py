"""Real-git recovery archive and retention evidence (INFRA-386 S1b).

Two independent, read-mostly ports:

* :class:`RecoveryArchiveWriter` preserves a worktree's uncommitted,
  unmerged, and otherwise-unretained work into a verified,
  self-contained archive before any cleanup removes it -- no silent
  loss. It never pushes, force-pushes, mutates review state, or
  deletes a branch; the only remote interaction is a read-only fetch
  of the project's *integration* branch, used solely to size the
  commit bundle down to what is not already retained there.

* :class:`IntegrationRetention` independently proves whether a
  worktree's HEAD is already durably retained -- on the fetched
  integration branch, or under a given merge commit -- without ever
  fetching, pushing, creating, or deleting the *feature* branch
  itself, so a deleted or diverged feature branch never blocks a
  truthful retention proof.

The sibling S1 slice (``worktrees.py``) declares a structural
``RecoveryArchivePort`` protocol -- ``archive(lease, path, head_sha) ->
ArchiveReceipt`` -- and imports/aliases :class:`ArchiveReceipt` from
here at integration time; this module does not import ``worktrees.py``.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import tarfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

_SHA_PATTERN = re.compile(r"^[0-9a-f]{40}$")

_BUNDLE_NAME = "commits.bundle"
_PATCH_NAME = "worktree.patch"
_UNTRACKED_NAME = "untracked.tar"
_MANIFEST_NAME = "manifest.json"


class RecoveryArchiveFailed(RuntimeError):
    """A recovery archive could not be produced and verified.

    Any partially written archive directory is removed before this is
    raised -- a directory that survived a failed write would be
    indistinguishable on disk from a genuine, verified archive.
    """


@dataclass(frozen=True, slots=True)
class ArchiveReceipt:
    """One verified recovery archive's identity, ready to be recorded.

    ``bundle_path``/``patch_path``/``untracked_path`` are ``None``
    exactly when that artifact was truthfully skipped -- HEAD already
    retained with nothing beyond the fetched integration branch; a
    clean tracked tree; no untracked files -- never an empty
    placeholder file standing in for "nothing to preserve".
    """

    archive_path: str
    digest: str
    head_sha: str
    bundle_path: str | None
    patch_path: str | None
    untracked_path: str | None
    created_at: str


class RecoveryLease(Protocol):
    """The lease facts :class:`RecoveryArchiveWriter` needs to name and
    scope one archive. Structural: any object with these attributes
    satisfies it. ``remote``/``integration_branch`` are expected to
    come from the project's own configuration (S1/S3 wiring), not from
    the worktree's own feature branch.
    """

    lease_id: str
    project_key: str
    issue_id: str
    branch: str | None
    remote: str
    integration_branch: str


class RecoveryGit(Protocol):
    """The subset of :class:`hermes_orchestrator.git.WorktreeGit` these
    ports drive. A real ``WorktreeGit`` instance satisfies this
    structurally.
    """

    def fetch(self, path: Path, remote: str, branch: str) -> None: ...

    def remote_contains(
        self, path: Path, sha: str, remote: str, branch: str
    ) -> bool: ...

    def merge_base(self, path: Path, ref_a: str, ref_b: str) -> str | None: ...

    def bundle_create(
        self, path: Path, bundle_path: Path, *refs: str
    ) -> None: ...

    def bundle_verify(self, path: Path, bundle_path: Path) -> None: ...

    def diff_binary(self, path: Path) -> str: ...

    def untracked_files(self, path: Path) -> tuple[str, ...]: ...


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def verify_archive(archive_path: Path, digest: str) -> bool:
    """Whether the archive directory at ``archive_path`` still verifies
    (INFRA-386 F3): its ``manifest.json`` exists and hashes to exactly
    ``digest``, and every file the manifest lists exists and hashes to
    the value recorded there. Pure filesystem, no git. ``False`` for
    anything missing, unreadable, malformed or altered -- never raises
    for an absent or corrupt archive.

    This is the custodian's last check before the receipt-gated forced
    removal of a dirty checkout: the receipt journaled minutes (or
    ticks) earlier is only permission to remove while the archive it
    names is still intact on disk.
    """

    manifest_path = Path(archive_path) / _MANIFEST_NAME
    try:
        manifest_bytes = manifest_path.read_bytes()
    except OSError:
        return False
    if _sha256_bytes(manifest_bytes) != digest:
        return False
    try:
        manifest = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False
    if not isinstance(manifest, dict):
        return False
    files = manifest.get("files")
    if not isinstance(files, dict):
        return False
    for name, expected in files.items():
        candidate = Path(archive_path) / str(name)
        try:
            if not candidate.is_file() or _sha256_file(candidate) != expected:
                return False
        except OSError:
            return False
    return True


class RecoveryArchiveWriter:
    """Writes one verified, idempotent recovery archive per lease head
    AND uncommitted state (INFRA-386 F6): the archive is keyed by
    ``(lease_id, head_sha, dirty_digest)``, not by ``(lease_id,
    head_sha)`` alone, so a tree edited further between two cleanup
    attempts at the same HEAD lands in its own directory rather than
    being mistaken for -- and silently replacing the receipt for --
    the earlier attempt's now-stale uncommitted state.

    ``archive_dir`` is the operator's own configured location (e.g.
    ``/Users/josystem/Work/harness/artifacts/<project>/worktree-
    recovery``) -- never a default under the worktree root or inside
    the repository, which cleanup is about to remove or which review
    evidence must stay separate from.
    """

    def __init__(self, archive_dir: Path, git: RecoveryGit) -> None:
        self._archive_dir = archive_dir
        self._git = git

    def archive(
        self, lease: RecoveryLease, path: Path, head_sha: str
    ) -> ArchiveReceipt:
        if _SHA_PATTERN.match(head_sha) is None:
            raise RecoveryArchiveFailed(
                "head_sha must be a full lowercase hexadecimal commit SHA"
            )
        head12 = head_sha[:12]
        try:
            dirty_digest = self._dirty_digest(path)
        except RecoveryArchiveFailed:
            raise
        except Exception as error:
            raise RecoveryArchiveFailed(
                "could not compute the uncommitted-state digest: "
                f"{type(error).__name__}: {error}"
            ) from error
        dirty12 = "clean" if dirty_digest == "clean" else dirty_digest[:12]
        target = (
            self._archive_dir
            / lease.project_key
            / f"{lease.lease_id}-{head12}-{dirty12}"
        )

        existing = self._read_verified_receipt(
            target, lease, head_sha, dirty_digest
        )
        if existing is not None:
            return existing

        if target.exists():
            # A directory that failed the verification above is, by
            # definition, partial or stale -- replaced wholesale rather
            # than patched in place.
            shutil.rmtree(target)

        try:
            target.mkdir(parents=True, exist_ok=False)
            files: dict[str, str] = {}

            bundle_path = self._write_bundle(lease, path, head_sha, target)
            if bundle_path is not None:
                files[_BUNDLE_NAME] = _sha256_file(bundle_path)

            patch_path = self._write_patch(path, target)
            if patch_path is not None:
                files[_PATCH_NAME] = _sha256_file(patch_path)

            untracked_path = self._write_untracked(path, target)
            if untracked_path is not None:
                files[_UNTRACKED_NAME] = _sha256_file(untracked_path)

            created_at = datetime.now(UTC).isoformat()
            manifest = {
                "lease_id": lease.lease_id,
                "project_key": lease.project_key,
                "issue_id": lease.issue_id,
                "path": str(path),
                "head_sha": head_sha,
                "branch": lease.branch,
                "created_at": created_at,
                "dirty_digest": dirty_digest,
                "files": files,
            }
            manifest_path = target / _MANIFEST_NAME
            manifest_bytes = (
                json.dumps(manifest, indent=2, sort_keys=True) + "\n"
            ).encode("utf-8")
            manifest_path.write_bytes(manifest_bytes)

            # Verification: every listed file is re-hashed after writing.
            for name, expected in files.items():
                actual = _sha256_file(target / name)
                if actual != expected:
                    raise RecoveryArchiveFailed(
                        f"archive file {name} did not verify after writing"
                    )
            digest = _sha256_bytes(manifest_path.read_bytes())
        except Exception as error:
            shutil.rmtree(target, ignore_errors=True)
            if isinstance(error, RecoveryArchiveFailed):
                raise
            raise RecoveryArchiveFailed(
                f"recovery archive failed: {type(error).__name__}: {error}"
            ) from error

        return ArchiveReceipt(
            archive_path=str(target),
            digest=digest,
            head_sha=head_sha,
            bundle_path=(
                str(target / _BUNDLE_NAME) if _BUNDLE_NAME in files else None
            ),
            patch_path=(
                str(target / _PATCH_NAME) if _PATCH_NAME in files else None
            ),
            untracked_path=(
                str(target / _UNTRACKED_NAME)
                if _UNTRACKED_NAME in files
                else None
            ),
            created_at=created_at,
        )

    def archive_committed(
        self, lease: RecoveryLease, repo_path: Path, head_sha: str
    ) -> ArchiveReceipt:
        """INFRA-610: bundle ONLY the committed work of ``lease``'s branch,
        from the MAIN repository at ``repo_path`` -- for a half-deleted
        checkout, whose ``.git`` link may be gone and whose working tree
        holds nothing HEAD cannot regenerate, so no command may (or
        need) run inside it.

        ``refs/heads/<lease.branch>`` must contain ``head_sha`` (the
        bundle carries that branch ref; ``git bundle`` cannot bundle a
        bare sha). The range is ``<merge-base with the fetched
        integration branch>..refs/heads/<branch>`` when one is found,
        else the whole branch. Identity ``<lease_id>-<head12>-committed``
        with ``dirty_digest = "committed"``: a replay returns the same
        verified receipt; a partial directory is replaced wholesale.
        Raises :class:`RecoveryArchiveFailed` for anything it cannot
        prove -- never a receipt it did not verify."""

        if _SHA_PATTERN.match(head_sha) is None:
            raise RecoveryArchiveFailed(
                "head_sha must be a full lowercase hexadecimal commit SHA"
            )
        if not lease.branch:
            raise RecoveryArchiveFailed("the lease names no branch to bundle")
        branch_ref = f"refs/heads/{lease.branch}"
        try:
            contained = self._git.merge_base(repo_path, head_sha, branch_ref)
        except Exception as error:
            raise RecoveryArchiveFailed(
                f"could not read {branch_ref}: {type(error).__name__}: {error}"
            ) from error
        if contained != head_sha:
            raise RecoveryArchiveFailed(
                f"{branch_ref} does not contain {head_sha[:12]}; nothing in the "
                "main repository can carry that commit into a bundle"
            )
        dirty_digest = "committed"
        target = (
            self._archive_dir
            / lease.project_key
            / f"{lease.lease_id}-{head_sha[:12]}-{dirty_digest}"
        )
        existing = self._read_verified_receipt(target, lease, head_sha, dirty_digest)
        if existing is not None:
            return existing
        if target.exists():
            shutil.rmtree(target)
        base: str | None = None
        try:
            self._git.fetch(repo_path, lease.remote, lease.integration_branch)
            base = self._git.merge_base(
                repo_path, head_sha, f"{lease.remote}/{lease.integration_branch}"
            )
        except Exception:
            base = None
        try:
            target.mkdir(parents=True, exist_ok=False)
            files: dict[str, str] = {}
            if base != head_sha:
                bundle_path = target / _BUNDLE_NAME
                refspec = f"{base}..{branch_ref}" if base is not None else branch_ref
                self._git.bundle_create(repo_path, bundle_path, refspec)
                self._git.bundle_verify(repo_path, bundle_path)
                files[_BUNDLE_NAME] = _sha256_file(bundle_path)
            created_at = datetime.now(UTC).isoformat()
            manifest = {
                "lease_id": lease.lease_id,
                "project_key": lease.project_key,
                "issue_id": lease.issue_id,
                "path": str(repo_path),
                "source": "main_repository_refs",
                "head_sha": head_sha,
                "branch": lease.branch,
                "created_at": created_at,
                "dirty_digest": dirty_digest,
                "files": files,
            }
            manifest_path = target / _MANIFEST_NAME
            manifest_path.write_bytes(
                (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
            )
            for name, expected in files.items():
                if _sha256_file(target / name) != expected:
                    raise RecoveryArchiveFailed(
                        f"archive file {name} did not verify after writing"
                    )
            digest = _sha256_bytes(manifest_path.read_bytes())
        except Exception as error:
            shutil.rmtree(target, ignore_errors=True)
            if isinstance(error, RecoveryArchiveFailed):
                raise
            raise RecoveryArchiveFailed(
                f"committed archive failed: {type(error).__name__}: {error}"
            ) from error
        return ArchiveReceipt(
            archive_path=str(target),
            digest=digest,
            head_sha=head_sha,
            bundle_path=str(target / _BUNDLE_NAME) if _BUNDLE_NAME in files else None,
            patch_path=None,
            untracked_path=None,
            created_at=created_at,
        )

    def verify(self, receipt: ArchiveReceipt) -> bool:
        """Re-verify a receipt this writer produced (INFRA-386 F3):
        :func:`verify_archive` on ``receipt.archive_path`` against
        ``receipt.digest``. Read-only."""

        return verify_archive(Path(receipt.archive_path), receipt.digest)

    def _dirty_digest(self, path: Path) -> str:
        """A deterministic digest of the worktree's CURRENT uncommitted
        state (INFRA-386 F6): the tracked diff against HEAD plus every
        untracked file's content, sorted by name.

        Two calls at the same HEAD produce the same digest only when
        the uncommitted state is byte-for-byte identical, so this can
        become part of an archive's identity: a tree edited further
        between two cleanup attempts (same HEAD, different dirty
        state) never collides with the earlier attempt's archive.
        ``"clean"`` is a fixed marker for "no tracked diff and no
        untracked files" -- never a hash of empty input standing in
        for the same thing.
        """

        diff = self._git.diff_binary(path)
        names = sorted(self._git.untracked_files(path))
        if not diff and not names:
            return "clean"
        hasher = hashlib.sha256()
        diff_bytes = diff.encode("utf-8")
        hasher.update(len(diff_bytes).to_bytes(8, "big"))
        hasher.update(diff_bytes)
        for name in names:
            name_bytes = name.encode("utf-8")
            hasher.update(len(name_bytes).to_bytes(8, "big"))
            hasher.update(name_bytes)
            try:
                content_digest = _sha256_file(path / name)
            except OSError as error:
                raise RecoveryArchiveFailed(
                    f"could not hash untracked file {name!r}: {error}"
                ) from error
            hasher.update(bytes.fromhex(content_digest))
        return hasher.hexdigest()

    def _write_bundle(
        self, lease: RecoveryLease, path: Path, head_sha: str, target: Path
    ) -> Path | None:
        """Bundle only what is not already retained, when that can be
        proven; otherwise bundle HEAD in full so the archive stays
        self-contained and truthful on its own.
        """

        base: str | None = None
        try:
            self._git.fetch(path, lease.remote, lease.integration_branch)
            base = self._git.merge_base(
                path, "HEAD", f"{lease.remote}/{lease.integration_branch}"
            )
        except Exception:
            # A fetch/merge-base failure here (e.g. the integration
            # branch is unreachable) never blocks the archive -- it
            # only forfeits the size optimization, falling back to a
            # full, still-truthful HEAD bundle below.
            base = None

        if base == head_sha:
            # HEAD is already fully retained: the range would be
            # empty, and git itself refuses to create an empty bundle.
            # There is truthfully nothing left to bundle.
            return None

        refspec = f"{base}..HEAD" if base is not None else "HEAD"
        bundle_path = target / _BUNDLE_NAME
        self._git.bundle_create(path, bundle_path, refspec)
        self._git.bundle_verify(path, bundle_path)
        return bundle_path

    def _write_patch(self, path: Path, target: Path) -> Path | None:
        patch = self._git.diff_binary(path)
        if not patch:
            return None
        patch_path = target / _PATCH_NAME
        patch_path.write_text(patch, encoding="utf-8")
        return patch_path

    def _write_untracked(self, path: Path, target: Path) -> Path | None:
        names = self._git.untracked_files(path)
        if not names:
            return None
        tar_path = target / _UNTRACKED_NAME
        with tarfile.open(tar_path, "w") as tar:
            for name in names:
                tar.add(path / name, arcname=name)
        return tar_path

    def _read_verified_receipt(
        self,
        target: Path,
        lease: RecoveryLease,
        head_sha: str,
        dirty_digest: str,
    ) -> ArchiveReceipt | None:
        """Return the existing receipt iff ``target`` is complete, was
        recorded for this exact uncommitted state, and every listed
        file's hash still matches -- never rewritten.

        The directory name already encodes a truncated prefix of
        ``dirty_digest``, so a different state ordinarily lands at a
        different ``target`` altogether; the full-digest comparison
        here is defense against a truncated-prefix collision, so a
        directory reused across genuinely different uncommitted states
        is never mistaken for a truthful replay.
        """

        manifest_path = target / _MANIFEST_NAME
        if not manifest_path.is_file():
            return None
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(manifest, dict):
            return None
        if (
            manifest.get("lease_id") != lease.lease_id
            or manifest.get("head_sha") != head_sha
            or manifest.get("dirty_digest") != dirty_digest
        ):
            return None
        files = manifest.get("files")
        if not isinstance(files, dict):
            return None
        for name, expected in files.items():
            candidate = target / name
            if not candidate.is_file() or _sha256_file(candidate) != expected:
                return None
        digest = _sha256_bytes(manifest_path.read_bytes())
        created_at = manifest.get("created_at", "")
        return ArchiveReceipt(
            archive_path=str(target),
            digest=digest,
            head_sha=head_sha,
            bundle_path=(
                str(target / _BUNDLE_NAME) if _BUNDLE_NAME in files else None
            ),
            patch_path=(
                str(target / _PATCH_NAME) if _PATCH_NAME in files else None
            ),
            untracked_path=(
                str(target / _UNTRACKED_NAME)
                if _UNTRACKED_NAME in files
                else None
            ),
            created_at=created_at,
        )


class IntegrationRetention:
    """Proves durable retention of one HEAD without ever touching the
    feature branch.

    Only a read-only fetch of the project's *integration* branch, plus
    local ancestry checks, are ever performed: never a push, a force
    push, a branch creation, or a branch deletion -- and the feature
    branch itself is never named in any git invocation this class
    makes.
    """

    def __init__(self, git: RecoveryGit) -> None:
        self._git = git

    def head_retained(
        self,
        path: Path,
        head_sha: str,
        *,
        remote: str,
        integration_branch: str,
        merge_sha: str | None = None,
    ) -> str | None:
        self._git.fetch(path, remote, integration_branch)
        if self._git.remote_contains(path, head_sha, remote, integration_branch):
            return "integration_contains"
        if merge_sha is not None:
            base = self._git.merge_base(path, head_sha, merge_sha)
            if base == head_sha:
                return "merge_sha_contains"
        return None
