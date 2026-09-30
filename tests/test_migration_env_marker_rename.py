"""INFRA-538: rename the migration-env marker files to ``.builder-*``.

The isolation marker and the provision record used to be named
``.fable-isolated-worktree`` / ``.fable-provision-record``. They are now
``.builder-isolated-worktree`` / ``.builder-provision-record``. Existing
worktrees and rehearsals already carry old-name marker files, so the two
real production read entry points — :func:`require_isolated_worktree`
and :func:`load_provision_record` — each run a one-shot in-place
migration before reading: an old-name file with no new-name file is
renamed in place; when both are present, the new-name file is kept and
the old one is removed. There is no long-lived dual read: once migrated,
only the new name is ever consulted again.
"""

from __future__ import annotations

from pathlib import Path

from hermes_orchestrator.migration_env import (
    ISOLATION_MARKER,
    PROVISION_RECORD,
    MigrationEnvConfig,
    load_provision_record,
    mark_isolated_worktree,
    require_isolated_worktree,
    write_provision_record,
)
from tests.test_migration_env import make_linked_worktree

_LEGACY_ISOLATION_MARKER = ".fable-isolated-worktree"
_LEGACY_PROVISION_RECORD = ".fable-provision-record"

_CONTAINER_ID = "a" * 64


class TestIsolationMarkerRename:
    def test_old_name_marker_is_honoured_and_rewritten(self, tmp_path: Path) -> None:
        _, worktree = make_linked_worktree(tmp_path)
        mark_isolated_worktree(worktree, slug="infra-538")
        new_path = worktree / ISOLATION_MARKER
        original_bytes = new_path.read_bytes()
        legacy_path = worktree / _LEGACY_ISOLATION_MARKER
        new_path.rename(legacy_path)

        # A pre-existing worktree only ever carries the old-name file.
        assert legacy_path.is_file()
        assert not new_path.exists()

        require_isolated_worktree(worktree, slug="infra-538")

        assert not legacy_path.exists()
        assert new_path.is_file()
        assert new_path.read_bytes() == original_bytes

    def test_replay_is_a_no_op(self, tmp_path: Path) -> None:
        _, worktree = make_linked_worktree(tmp_path)
        mark_isolated_worktree(worktree, slug="infra-538")
        new_path = worktree / ISOLATION_MARKER
        legacy_path = worktree / _LEGACY_ISOLATION_MARKER
        new_path.rename(legacy_path)

        require_isolated_worktree(worktree, slug="infra-538")
        migrated_bytes = new_path.read_bytes()

        # Running the read again is a no-op: nothing to migrate, the
        # new-name file is untouched, and no legacy file reappears.
        require_isolated_worktree(worktree, slug="infra-538")

        assert not legacy_path.exists()
        assert new_path.is_file()
        assert new_path.read_bytes() == migrated_bytes

    def test_both_present_keeps_new_and_removes_old(self, tmp_path: Path) -> None:
        _, worktree = make_linked_worktree(tmp_path)
        mark_isolated_worktree(worktree, slug="infra-538")
        new_path = worktree / ISOLATION_MARKER
        current_bytes = new_path.read_bytes()
        legacy_path = worktree / _LEGACY_ISOLATION_MARKER
        # A stale legacy file sitting alongside the current one; its
        # content must never win.
        legacy_path.write_text("stale legacy content\n")

        require_isolated_worktree(worktree, slug="infra-538")

        assert not legacy_path.exists()
        assert new_path.is_file()
        assert new_path.read_bytes() == current_bytes


class TestProvisionRecordRename:
    def test_old_name_record_is_honoured_and_rewritten(self, tmp_path: Path) -> None:
        _, worktree = make_linked_worktree(tmp_path)
        config = MigrationEnvConfig(repo_path=worktree, slug="infra-538")
        write_provision_record(config, _CONTAINER_ID)
        new_path = worktree / PROVISION_RECORD
        original_bytes = new_path.read_bytes()
        legacy_path = worktree / _LEGACY_PROVISION_RECORD
        new_path.rename(legacy_path)

        assert legacy_path.is_file()
        assert not new_path.exists()

        record = load_provision_record(config)

        assert record is not None
        assert record.container_id == _CONTAINER_ID
        assert not legacy_path.exists()
        assert new_path.is_file()
        assert new_path.read_bytes() == original_bytes

    def test_replay_is_a_no_op(self, tmp_path: Path) -> None:
        _, worktree = make_linked_worktree(tmp_path)
        config = MigrationEnvConfig(repo_path=worktree, slug="infra-538")
        write_provision_record(config, _CONTAINER_ID)
        new_path = worktree / PROVISION_RECORD
        legacy_path = worktree / _LEGACY_PROVISION_RECORD
        new_path.rename(legacy_path)

        load_provision_record(config)
        migrated_bytes = new_path.read_bytes()

        load_provision_record(config)

        assert not legacy_path.exists()
        assert new_path.is_file()
        assert new_path.read_bytes() == migrated_bytes

    def test_both_present_keeps_new_and_removes_old(self, tmp_path: Path) -> None:
        _, worktree = make_linked_worktree(tmp_path)
        config = MigrationEnvConfig(repo_path=worktree, slug="infra-538")
        write_provision_record(config, _CONTAINER_ID)
        new_path = worktree / PROVISION_RECORD
        current_bytes = new_path.read_bytes()
        legacy_path = worktree / _LEGACY_PROVISION_RECORD
        legacy_path.write_text("stale legacy content\n")

        record = load_provision_record(config)

        assert record is not None
        assert record.container_id == _CONTAINER_ID
        assert not legacy_path.exists()
        assert new_path.is_file()
        assert new_path.read_bytes() == current_bytes


def test_fable_prefix_only_appears_in_the_legacy_constants() -> None:
    """``.fable-`` survives in source only as the legacy marker names.

    Every other reference to the marker files must use the current
    ``.builder-*`` spelling, either directly or through the
    ``ISOLATION_MARKER`` / ``PROVISION_RECORD`` constants.
    """

    repo_root = Path(__file__).resolve().parents[1]
    src_root = repo_root / "src"
    hits: list[str] = []
    for path in sorted(src_root.rglob("*.py")):
        for lineno, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(), start=1
        ):
            if ".fable-" in line:
                hits.append(f"{path.relative_to(repo_root)}:{lineno}: {line}")

    assert hits, "expected the legacy marker constants to still exist"
    for hit in hits:
        assert "migration_env.py" in hit, hit
        assert "_LEGACY_" in hit, hit
