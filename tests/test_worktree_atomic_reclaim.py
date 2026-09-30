"""INFRA-610: atomic worktree reclaim and recovery of half-deleted trees.

Every reclaim here runs through the real ``worktree-cleanup`` CLI entry
point (``cli.main``) against real git repositories in ``tmp_path``: a
main repository, a bare ``origin``, and one linked worktree per issue,
registered as that issue's lease. The only direct database writes are
the lease registration itself, marking an issue ``done`` and backdating
a crashed claim past its TTL.

The two live failure shapes are reproduced literally:

* shape (a): the checkout's ``.git`` link deleted (every git command in
  it fails, so the old path deferred ``git_unavailable`` forever);
* shape (b): git metadata intact but many tracked files deleted (the
  tree reads dirty, so the old path deferred ``archive_failed`` /
  ``remove_refused``).
"""

from __future__ import annotations

import json
import os
import stat
import time
from pathlib import Path
from typing import Any

import pytest

import hermes_orchestrator.git as git_module
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.git import RECLAIM_TOMBSTONE_PREFIX
from hermes_orchestrator.processes import ProcessLeaseInput, ProcessRegistry
from hermes_orchestrator.worktrees import WorktreeLeaseInput, WorktreeLeases
from tests.test_worktree_cleanup_retention import PROJECT, Layout, _layout


@pytest.fixture
def layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Layout:
    return _layout(tmp_path, monkeypatch, archive=False)


@pytest.fixture
def archived_layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Layout:
    return _layout(tmp_path, monkeypatch, archive=True)


def _lease(
    layout: Layout, issue: str, slug: str, *, files: int = 0
) -> tuple[str, Path]:
    """A linked worktree on ``feature/<slug>`` with one commit (plus
    ``files`` extra tracked files), registered as ``issue``'s lease."""

    path = layout.worktree_root / slug
    path.parent.mkdir(parents=True, exist_ok=True)
    layout.git(
        "worktree",
        "add",
        "-q",
        "-b",
        f"feature/{slug}",
        str(path),
        "main",
        cwd=layout.repo,
    )
    if files:
        bulk = path / "bulk"
        bulk.mkdir()
        for index in range(files):
            (bulk / f"f{index:04d}.txt").write_text(f"{index}\n", encoding="utf-8")
    layout.commit(path, f"{slug}.txt")
    with layout.database() as database:
        lease = WorktreeLeases(database, EventStore(database)).register(
            WorktreeLeaseInput(
                project_key=PROJECT,
                issue_id=issue,
                repo_path=str(layout.repo),
                path=str(path),
                branch=f"feature/{slug}",
                remote="origin",
            )
        )
    return lease.lease_id, path


def _merge(layout: Layout, slug: str) -> None:
    """Merge ``feature/<slug>`` into ``main`` and push it -- the issue
    merged, so ``origin/main`` contains the lease HEAD."""

    layout.git(
        "merge",
        "-q",
        "--no-ff",
        "-m",
        f"merge {slug}",
        f"feature/{slug}",
        cwd=layout.repo,
    )
    layout.git("push", "-q", "origin", "main", cwd=layout.repo)


def _row(layout: Layout, lease_id: str) -> dict[str, Any]:
    with layout.database() as database:
        return dict(
            database.execute(
                "SELECT * FROM worktree_leases WHERE lease_id = ?", (lease_id,)
            ).fetchone()
        )


def _tombstones(layout: Layout) -> list[str]:
    return sorted(
        name
        for name in os.listdir(layout.worktree_root)
        if name.startswith(RECLAIM_TOMBSTONE_PREFIX)
    )


def _age_tombstones(layout: Layout) -> None:
    """Make every tombstone read as renamed long ago: the rename time is
    carried in the name (``...<name>.<epoch>.<hex12>``)."""

    for name in _tombstones(layout):
        prefix, _epoch, suffix = name.rsplit(".", 2)
        os.rename(
            layout.worktree_root / name,
            layout.worktree_root / f"{prefix}.1.{suffix}",
        )


def _by_lease(items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {item["lease_id"]: item for item in items if "lease_id" in item}


def _cleanup(layout: Layout, *extra: str) -> dict[str, Any]:
    code, out, err = layout.invoke(
        "worktree-cleanup", "--project", PROJECT, *extra, "--json"
    )
    assert code == 0, err
    return json.loads(out)


def _unlink(path: Path) -> None:
    """Shape (a): what an interrupted removal left -- the ``.git`` link
    gone, the rest of the tree in place."""

    (path / ".git").unlink()
    assert path.is_dir()


# -- shape (a): the ``.git`` link is gone ----------------------------------


def test_a_merged_checkout_without_git_link_is_finished_from_main_refs(
    layout: Layout,
) -> None:
    lease_id, path = _lease(layout, "ENG-1", "eng-1")
    bystander_id, bystander = _lease(layout, "ENG-2", "eng-2")
    _merge(layout, "eng-1")
    layout.mark_done("ENG-1")
    _unlink(path)

    result = _cleanup(layout)

    assert result["deferred"] == [], [d["reason"] for d in result["deferred"]]
    reclaimed = _by_lease(result["reclaimed"])[lease_id]
    # git still registers it, so the link is repaired and the ordinary
    # chain finishes it (a clean tree: plain removal).
    assert reclaimed["recovered"] == "git_link_repaired"
    assert reclaimed["retained_kind"] == "integration_contains"
    assert not os.path.lexists(path)
    assert str(path) not in layout.registered()
    assert _row(layout, lease_id)["state"] == "reclaimed"
    assert _tombstones(layout) == []
    # The open issue's checkout is untouched.
    assert (bystander / ".git").exists()
    assert _row(layout, bystander_id)["state"] == "active"


def test_a_unpushed_commits_without_an_archive_are_a_typed_refusal(
    layout: Layout,
) -> None:
    lease_id, path = _lease(layout, "ENG-1", "eng-1")
    layout.mark_done("ENG-1")
    _unlink(path)

    result = _cleanup(layout)

    assert _by_lease(result["deferred"])[lease_id]["reason"] == "no_retention_evidence"
    assert (path / "eng-1.txt").exists()
    row = _row(layout, lease_id)
    assert row["state"] == "active"
    assert row["cleanup_last_reason"] == "no_retention_evidence"
    assert row["cleanup_attempts"] == 1


def test_a_unpushed_commits_are_bundled_from_the_main_repository_then_removed(
    archived_layout: Layout,
) -> None:
    layout = archived_layout
    lease_id, path = _lease(layout, "ENG-1", "eng-1")
    head = layout.git("rev-parse", "feature/eng-1", cwd=layout.repo).strip()
    layout.mark_done("ENG-1")
    _unlink(path)
    _forget_registration(layout, path)

    result = _cleanup(layout)

    [archived] = [item for item in result["archived"] if item["lease_id"] == lease_id]
    reclaimed = _by_lease(result["reclaimed"])[lease_id]
    assert reclaimed["archived"] is True
    assert reclaimed["recovered"] == "git_link_missing"
    assert not os.path.lexists(path)
    archive = Path(archived["archive_path"])
    manifest = json.loads((archive / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["source"] == "main_repository_refs"
    assert manifest["head_sha"] == head
    [bundle] = [archive / name for name in manifest["files"]]
    heads = layout.git("bundle", "list-heads", str(bundle), cwd=layout.repo)
    assert f"{head} refs/heads/feature/eng-1" in heads
    # The commit is recoverable: a fresh clone of origin (which holds
    # the bundle's prerequisite) fetches it from the bundle.
    restored = layout.tmp / "restored"
    layout.git("clone", "-q", str(layout.origin), str(restored), cwd=layout.tmp)
    layout.git("bundle", "verify", "-q", str(bundle), cwd=restored)
    layout.git(
        "fetch",
        "-q",
        str(bundle),
        "refs/heads/feature/eng-1:refs/heads/r",
        cwd=restored,
    )
    assert layout.git("rev-parse", "r", cwd=restored).strip() == head


def test_a_checkout_without_git_link_of_an_open_issue_is_never_removed(
    layout: Layout,
) -> None:
    lease_id, path = _lease(layout, "ENG-1", "eng-1")
    _merge(layout, "eng-1")
    with layout.database() as database:
        WorktreeLeases(database, EventStore(database)).request_cleanup(
            PROJECT, "ENG-1", reason="operator"
        )
    _unlink(path)

    result = _cleanup(layout)

    assert _by_lease(result["deferred"])[lease_id]["reason"] == "git_link_missing"
    assert (path / "eng-1.txt").exists()
    assert _row(layout, lease_id)["state"] == "active"


def _forget_registration(layout: Layout, path: Path) -> None:
    """Shape (a), worse: git's own record of the checkout is gone too (a
    ``git worktree prune`` ran after the ``.git`` link was deleted), so
    ``git worktree repair`` has nothing to repair from."""

    layout.git("worktree", "prune", cwd=layout.repo)
    assert str(path) not in layout.registered()


def _edit_and_note(path: Path) -> None:
    (path / "eng-1.txt").write_text("edited, never committed\n", encoding="utf-8")
    (path / "notes.md").write_text("my notes\n", encoding="utf-8")


def test_a_uncommitted_work_behind_a_missing_git_link_is_archived_before_removal(
    archived_layout: Layout,
) -> None:
    """Critique BLOCKING 1: a merged, done lease whose ``.git`` link is gone
    but whose tree holds an edit and an untracked file. The link is
    repaired from the main repository and the tree takes the ordinary
    status -> classify -> archive path: removed only with both in a
    verified archive."""

    import tarfile

    layout = archived_layout
    lease_id, path = _lease(layout, "ENG-1", "eng-1")
    _merge(layout, "eng-1")
    layout.mark_done("ENG-1")
    _edit_and_note(path)
    _unlink(path)

    result = _cleanup(layout)

    reclaimed = _by_lease(result["reclaimed"])[lease_id]
    assert reclaimed["recovered"] == "git_link_repaired"
    [archived] = [item for item in result["archived"] if item["lease_id"] == lease_id]
    archive = Path(archived["archive_path"])
    patch = (archive / "worktree.patch").read_text(encoding="utf-8")
    assert "edited, never committed" in patch
    with tarfile.open(archive / "untracked.tar") as bundle:
        member = bundle.extractfile("notes.md")
        assert member is not None and member.read() == b"my notes\n"
    assert not os.path.lexists(path)


def test_a_uncommitted_work_behind_a_missing_git_link_without_an_archive_is_kept(
    layout: Layout,
) -> None:
    lease_id, path = _lease(layout, "ENG-1", "eng-1")
    _merge(layout, "eng-1")
    layout.mark_done("ENG-1")
    _edit_and_note(path)
    _unlink(path)

    result = _cleanup(layout)

    assert _by_lease(result["deferred"])[lease_id]["reason"] == "archive_unavailable"
    assert (path / "notes.md").read_text(encoding="utf-8") == "my notes\n"
    assert "edited" in (path / "eng-1.txt").read_text(encoding="utf-8")
    # The link was repaired in place: the checkout is a working tree again.
    assert (path / ".git").is_file()
    assert _row(layout, lease_id)["state"] == "active"


def test_a_uncommitted_work_with_no_registration_left_is_never_removed(
    archived_layout: Layout,
) -> None:
    """No ``.git`` link AND no registration: the tree is checked against
    the branch head through a temporary index; anything HEAD cannot
    recreate defers ``unlinked_dirty`` and nothing is deleted."""

    layout = archived_layout
    lease_id, path = _lease(layout, "ENG-1", "eng-1")
    _merge(layout, "eng-1")
    layout.mark_done("ENG-1")
    _edit_and_note(path)
    _unlink(path)
    _forget_registration(layout, path)

    result = _cleanup(layout)

    assert _by_lease(result["deferred"])[lease_id]["reason"] == "unlinked_dirty"
    assert (path / "notes.md").read_text(encoding="utf-8") == "my notes\n"
    assert "edited" in (path / "eng-1.txt").read_text(encoding="utf-8")
    assert _row(layout, lease_id)["state"] == "active"
    assert _tombstones(layout) == []


def test_a_half_deleted_tree_with_no_registration_left_is_finished(
    layout: Layout,
) -> None:
    lease_id, path = _lease(layout, "ENG-1", "eng-1", files=40)
    _merge(layout, "eng-1")
    layout.mark_done("ENG-1")
    for index in range(0, 40, 2):
        (path / "bulk" / f"f{index:04d}.txt").unlink()
    _unlink(path)
    _forget_registration(layout, path)

    result = _cleanup(layout)

    reclaimed = _by_lease(result["reclaimed"])[lease_id]
    assert reclaimed["recovered"] == "git_link_missing"
    assert not os.path.lexists(path)
    assert _row(layout, lease_id)["state"] == "reclaimed"


# -- shape (b): many tracked files deleted ---------------------------------


def test_b_a_merged_checkout_with_thousands_of_deletions_is_force_removed(
    layout: Layout,
) -> None:
    lease_id, path = _lease(layout, "ENG-1", "eng-1", files=1500)
    _merge(layout, "eng-1")
    layout.mark_done("ENG-1")
    for index in range(0, 1500, 2):
        (path / "bulk" / f"f{index:04d}.txt").unlink()

    result = _cleanup(layout)

    reclaimed = _by_lease(result["reclaimed"])[lease_id]
    assert reclaimed["recovered"] == "regenerable_dirt"
    assert not os.path.lexists(path)
    assert str(path) not in layout.registered()
    assert _tombstones(layout) == []
    assert _row(layout, lease_id)["state"] == "reclaimed"


def test_b_deletions_plus_a_real_edit_are_never_force_removed(
    layout: Layout,
) -> None:
    lease_id, path = _lease(layout, "ENG-1", "eng-1", files=20)
    _merge(layout, "eng-1")
    layout.mark_done("ENG-1")
    for index in range(10):
        (path / "bulk" / f"f{index:04d}.txt").unlink()
    (path / "bulk" / "f0015.txt").write_text("real work\n", encoding="utf-8")

    result = _cleanup(layout)

    assert _by_lease(result["deferred"])[lease_id]["reason"] == "archive_unavailable"
    assert (path / "bulk" / "f0015.txt").read_text(encoding="utf-8") == "real work\n"
    assert _row(layout, lease_id)["state"] == "active"


# -- crash between move-aside and delete -----------------------------------


def test_a_crash_between_move_aside_and_delete_is_finished_on_the_next_pass(
    layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    lease_id, path = _lease(layout, "ENG-1", "eng-1", files=50)
    _merge(layout, "eng-1")
    layout.mark_done("ENG-1")
    real_delete = git_module.delete_tombstone

    class Crash(BaseException):
        pass

    def crash(tombstone: Path, **_: Any) -> bool:
        # Die mid-delete: part of the tombstone is gone, the rest stays.
        for child in list((tombstone / "bulk").iterdir())[:10]:
            child.unlink()
        raise Crash()

    monkeypatch.setattr(git_module, "delete_tombstone", crash)
    with pytest.raises(Crash):
        layout.invoke("worktree-cleanup", "--project", PROJECT, "--json")
    monkeypatch.setattr(git_module, "delete_tombstone", real_delete)

    # The identity path is already gone and git no longer registers it;
    # only the tombstone and the stranded ``reclaiming`` claim remain.
    assert not os.path.lexists(path)
    assert str(path) not in layout.registered()
    [tombstone] = _tombstones(layout)
    assert tombstone.startswith(f"{RECLAIM_TOMBSTONE_PREFIX}eng-1.")
    assert _row(layout, lease_id)["state"] == "reclaiming"

    # Inside the claim TTL a replay touches neither the claim nor the
    # (fresh) tombstone: its removal might still be running.
    _cleanup(layout)
    assert _row(layout, lease_id)["state"] == "reclaiming"
    assert _tombstones(layout) == [tombstone]
    _age_tombstones(layout)

    with layout.database() as database, database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET cleanup_claimed_at = "
            "'2000-01-01T00:00:00+00:00' WHERE lease_id = ?",
            (lease_id,),
        )
    result = _cleanup(layout)

    assert _by_lease(result["reclaimed"])[lease_id]["resumed"] is True
    assert _row(layout, lease_id)["state"] == "reclaimed"
    assert _tombstones(layout) == []
    # A further replay is a no-op.
    again = _cleanup(layout)
    assert lease_id not in _by_lease(again["reclaimed"])
    assert lease_id not in _by_lease(again["deferred"])


def test_an_incomplete_tombstone_delete_is_left_for_the_sweep(
    layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    lease_id, _path = _lease(layout, "ENG-1", "eng-1")
    _merge(layout, "eng-1")
    layout.mark_done("ENG-1")
    real_delete = git_module.delete_tombstone
    monkeypatch.setattr(
        git_module, "delete_tombstone", lambda tombstone, **_: False
    )

    result = _cleanup(layout)

    assert lease_id in _by_lease(result["reclaimed"])
    assert len(_tombstones(layout)) == 1
    monkeypatch.setattr(git_module, "delete_tombstone", real_delete)
    _cleanup(layout)
    assert len(_tombstones(layout)) == 1  # too young for any sweep
    _age_tombstones(layout)
    _cleanup(layout)
    assert _tombstones(layout) == []


# -- competing mutation ----------------------------------------------------


def test_a_second_sweep_during_a_removal_takes_nothing(
    layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    lease_id, path = _lease(layout, "ENG-1", "eng-1")
    _merge(layout, "eng-1")
    layout.mark_done("ENG-1")
    real_move_aside = git_module.move_aside
    inner: list[dict[str, Any]] = []

    def racing_move_aside(target: Path) -> Path:
        if not inner:
            # A second full sweep runs while the first holds the claim.
            inner.append(_cleanup(layout))
        return real_move_aside(target)

    monkeypatch.setattr(git_module, "move_aside", racing_move_aside)
    outer = _cleanup(layout)

    [concurrent] = inner
    assert lease_id not in _by_lease(concurrent["reclaimed"])
    assert lease_id not in _by_lease(concurrent["deferred"])
    assert lease_id in _by_lease(outer["reclaimed"])
    assert not os.path.lexists(path)
    with layout.database() as database:
        reclaimed_events = database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = 'worktree.reclaimed' "
            "AND aggregate_id = ?",
            (lease_id,),
        )
    assert reclaimed_events == 1


def test_move_aside_of_a_vanished_path_refuses_without_side_effects(
    layout: Layout,
) -> None:
    missing = layout.worktree_root / "nope"
    layout.worktree_root.mkdir(parents=True, exist_ok=True)
    with pytest.raises(OSError):
        git_module.move_aside(missing)
    assert _tombstones(layout) == []


# -- surfacing after N failed attempts -------------------------------------


def test_repeated_failures_surface_as_stuck_with_the_typed_reason(
    layout: Layout,
) -> None:
    lease_id, path = _lease(layout, "ENG-1", "eng-1")
    layout.mark_done("ENG-1")
    _unlink(path)

    for _ in range(4):
        _cleanup(layout, "--ignore-backoff")
    code, out, err = layout.invoke("stuck", "--project", PROJECT, "--json")
    assert code == 0, err
    assert "worktree_reclaim_stuck" not in out

    # Plain cleanup honours the backoff: no attempt, no count.
    _cleanup(layout)
    assert _row(layout, lease_id)["cleanup_attempts"] == 4
    _cleanup(layout, "--ignore-backoff")
    assert _row(layout, lease_id)["cleanup_attempts"] == 5

    code, out, err = layout.invoke("stuck", "--project", PROJECT, "--json")
    assert code == 0, err
    payload = json.loads(out)
    items = payload if isinstance(payload, list) else payload.get("items", payload)
    [item] = [entry for entry in items if entry["code"] == "worktree_reclaim_stuck"]
    assert item["identity"] == lease_id
    assert "no_retention_evidence" in item["reason"]
    assert "5 failed reclaim attempts" in item["reason"]
    assert item["clear"].endswith(
        f"worktree-cleanup --project {PROJECT} --ignore-backoff"
    )
    code, out, _ = layout.invoke("stuck", "--project", PROJECT)
    assert "[worktree_reclaim_stuck]" in out


# -- critique 3: a concurrent sweep never takes a fresh tombstone ----------


def _lock_registration(layout: Layout, path: Path) -> None:
    """Lock ``path``'s registration in the main repository's own admin
    directory (what ``git worktree lock`` writes), so ``git worktree
    prune`` keeps it even with the checkout moved away."""

    admin = layout.repo / ".git" / "worktrees" / path.name
    assert (admin / "gitdir").is_file()
    (admin / "locked").write_text("operator hold\n", encoding="utf-8")


def test_a_concurrent_sweep_leaves_a_fresh_tombstone_for_its_rename_back(
    layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A removal moves the checkout aside; before its prune, a lock lands
    on the registration and a SECOND full sweep runs. The second sweep
    sees the fresh tombstone and must leave it: the first removal's
    prune keeps the locked registration, so it renames the tombstone
    BACK and refuses -- the checkout is intact at its own path."""

    lease_id, path = _lease(layout, "ENG-41", "eng-41", files=30)
    _merge(layout, "eng-41")
    layout.mark_done("ENG-41")
    real_move_aside = git_module.move_aside
    inner: list[dict[str, Any]] = []
    seen: list[list[str]] = []

    def racing_move_aside(target: Path) -> Path:
        tombstone = real_move_aside(target)
        if not inner:
            _lock_registration(layout, target)
            inner.append(_cleanup(layout, "--ignore-backoff"))
            seen.append(_tombstones(layout))
        return tombstone

    monkeypatch.setattr(git_module, "move_aside", racing_move_aside)
    outer = _cleanup(layout)

    [concurrent] = inner
    assert lease_id not in _by_lease(concurrent["reclaimed"])
    # The concurrent sweep ran with the tombstone present and left it.
    [[tombstone]] = seen
    assert tombstone.startswith(f"{RECLAIM_TOMBSTONE_PREFIX}eng-41.")
    deferred = _by_lease(outer["deferred"])[lease_id]
    assert deferred["reason"].startswith("remove_refused")
    # Renamed back: every file at the identity path, nothing aside.
    assert (path / ".git").is_file()
    assert len(list((path / "bulk").iterdir())) == 30
    assert _tombstones(layout) == []
    assert _row(layout, lease_id)["state"] == "active"
    assert str(path) in layout.registered()


# -- critique 4: dirt is reclassified under the claim ----------------------


def _mutate_after_claim(
    monkeypatch: pytest.MonkeyPatch, lease_id: str, mutate: Any
) -> list[str]:
    """Run ``mutate()`` right after the automatic claim on ``lease_id``
    commits -- a change that lands while the claim is held, after every
    pre-claim inspection."""

    real_claim = WorktreeLeases.claim_requested_cleanup
    fired: list[str] = []

    def claim(self: WorktreeLeases, claimed_id: str, **kwargs: Any) -> Any:
        result = real_claim(self, claimed_id, **kwargs)
        if claimed_id == lease_id and not fired:
            fired.append(claimed_id)
            mutate()
        return result

    monkeypatch.setattr(WorktreeLeases, "claim_requested_cleanup", claim)
    return fired


def test_b_a_file_added_inside_an_untracked_directory_under_the_claim_halts(
    layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An interrupted checkout (no index) reads as regenerable dirt: every
    tracked path staged-deleted, its HEAD-identical file untracked, and
    ``bulk/`` one collapsed ``?`` entry in plain status. A file written
    into ``bulk/`` under the claim leaves that status byte-identical;
    only the full reclassification under the claim sees it."""

    lease_id, path = _lease(layout, "ENG-42", "eng-42", files=12)
    _merge(layout, "eng-42")
    layout.mark_done("ENG-42")
    layout.interrupt_checkout(path)
    before = layout.git("status", "--porcelain=v2", cwd=path)
    assert "? bulk/\n" in before

    def mutate() -> None:
        (path / "bulk" / "late-notes.md").write_text("late\n", encoding="utf-8")
        assert layout.git("status", "--porcelain=v2", cwd=path) == before

    fired = _mutate_after_claim(monkeypatch, lease_id, mutate)
    result = _cleanup(layout)

    assert fired == [lease_id]
    assert _by_lease(result["deferred"])[lease_id]["reason"] == "dirty"
    assert (path / "bulk" / "late-notes.md").read_text(encoding="utf-8") == "late\n"
    assert _row(layout, lease_id)["state"] == "active"
    assert _tombstones(layout) == []


def test_a_unlinked_dirt_that_appears_under_the_claim_halts_the_removal(
    layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    lease_id, path = _lease(layout, "ENG-43", "eng-43")
    _merge(layout, "eng-43")
    layout.mark_done("ENG-43")
    _unlink(path)
    _forget_registration(layout, path)

    def mutate() -> None:
        (path / "notes.md").write_text("written under the claim\n", encoding="utf-8")

    fired = _mutate_after_claim(monkeypatch, lease_id, mutate)
    result = _cleanup(layout)

    assert fired == [lease_id]
    assert _by_lease(result["deferred"])[lease_id]["reason"] == "dirty"
    assert (path / "notes.md").exists()
    assert (path / "eng-43.txt").exists()
    assert _row(layout, lease_id)["state"] == "active"
    assert _tombstones(layout) == []


# -- critique 5: a stale claim is settled only when the checkout is gone ---


class _Crash(BaseException):
    pass


def _strand_claim(
    layout: Layout, monkeypatch: pytest.MonkeyPatch, lease_id: str
) -> None:
    """Kill a removal after its claim commits and before anything moves
    (``move_aside`` raises), then age the stranded claim past its TTL."""

    real_move_aside = git_module.move_aside

    def crash(_target: Path) -> Path:
        raise _Crash()

    monkeypatch.setattr(git_module, "move_aside", crash)
    with pytest.raises(_Crash):
        layout.invoke("worktree-cleanup", "--project", PROJECT, "--json")
    monkeypatch.setattr(git_module, "move_aside", real_move_aside)
    assert _row(layout, lease_id)["state"] == "reclaiming"
    with layout.database() as database, database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET cleanup_claimed_at = "
            "'2000-01-01T00:00:00+00:00' WHERE lease_id = ?",
            (lease_id,),
        )


def _reclaimed_events(layout: Layout, lease_id: str) -> int:
    with layout.database() as database:
        return int(
            database.scalar(
                "SELECT COUNT(*) FROM events WHERE event_type = "
                "'worktree.reclaimed' AND aggregate_id = ?",
                (lease_id,),
            )
        )


def test_a_stale_claim_on_a_symlinked_lease_path_is_not_settled_in_place(
    layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lease names its checkout through a symlinked directory; git
    records the realpath. A string comparison read "not registered" and
    settled the stale claim ``reclaimed`` with the checkout still on
    disk. Compared by realpath, the claim is released to ``active`` and
    the same pass's selection removes the checkout for real."""

    layout.worktree_root.mkdir(parents=True, exist_ok=True)
    alias = layout.tmp / "alias"
    alias.symlink_to(layout.worktree_root, target_is_directory=True)
    path = alias / "eng-44"
    layout.git(
        "worktree", "add", "-q", "-b", "feature/eng-44", str(path), "main",
        cwd=layout.repo,
    )
    layout.commit(path, "eng-44.txt")
    with layout.database() as database:
        lease = WorktreeLeases(database, EventStore(database)).register(
            WorktreeLeaseInput(
                project_key=PROJECT,
                issue_id="ENG-44",
                repo_path=str(layout.repo),
                path=str(path),
                branch="feature/eng-44",
                remote="origin",
            )
        )
    lease_id = lease.lease_id
    assert _row(layout, lease_id)["path"] == str(path)
    assert str(path) not in layout.registered()
    assert os.path.realpath(path) in layout.registered()
    _merge(layout, "eng-44")
    layout.mark_done("ENG-44")
    _strand_claim(layout, monkeypatch, lease_id)
    assert (path / "eng-44.txt").exists()

    result = _cleanup(layout)

    assert _row(layout, lease_id)["state"] == "reclaimed"
    assert lease_id in _by_lease(result["reclaimed"])
    assert not os.path.lexists(path)
    assert os.path.realpath(path) not in layout.registered()
    assert _reclaimed_events(layout, lease_id) == 1
    assert [
        name
        for name in os.listdir(layout.worktree_root)
        if name.startswith(RECLAIM_TOMBSTONE_PREFIX)
    ] == []


def test_a_stale_claim_whose_directory_git_forgot_is_released_to_active(
    layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A removal of an unlinked, unregistered checkout dies after its
    claim; meanwhile work lands in the directory. Git registers nothing,
    but the directory exists: the stale claim is released to ``active``
    (never converged ``reclaimed``) and the selection re-runs the full
    chain, which keeps the work."""

    lease_id, path = _lease(layout, "ENG-45", "eng-45")
    _merge(layout, "eng-45")
    layout.mark_done("ENG-45")
    _unlink(path)
    _forget_registration(layout, path)
    _strand_claim(layout, monkeypatch, lease_id)
    (path / "notes.md").write_text("keep me\n", encoding="utf-8")

    result = _cleanup(layout)

    row = _row(layout, lease_id)
    assert row["state"] == "active"
    assert row["cleanup_requested_at"] is not None
    assert _by_lease(result["deferred"])[lease_id]["reason"] == "unlinked_dirty"
    assert lease_id not in _by_lease(result["reclaimed"])
    assert (path / "notes.md").read_text(encoding="utf-8") == "keep me\n"
    assert _reclaimed_events(layout, lease_id) == 0
    with layout.database() as database:
        released = [
            json.loads(str(item["payload_json"]))
            for item in database.execute(
                "SELECT payload_json FROM events WHERE event_type = "
                "'worktree.cleanup_released' AND aggregate_id = ?",
                (lease_id,),
            ).fetchall()
        ]
    assert released[-1]["reason"] == "requested_cleanup_resumed"
    assert released[-1]["restored_state"] == "active"


# -- critique 3 and 6: aged tombstones, one per pass, bounded delete -------


def _plant_tombstone(layout: Layout, name: str, epoch: int, *, files: int) -> Path:
    """A tombstone a crashed removal left ``epoch`` seconds into 1970
    (``.hermes-reclaim.<name>.<epoch>.<hex12>``)."""

    tombstone = (
        layout.worktree_root
        / f"{RECLAIM_TOMBSTONE_PREFIX}{name}.{epoch}.{epoch:012x}"
    )
    (tombstone / "bulk").mkdir(parents=True)
    for index in range(files):
        (tombstone / "bulk" / f"f{index:03d}.txt").write_text("x", encoding="utf-8")
    return tombstone


def test_a_pass_finishes_at_most_one_aged_tombstone_oldest_first(
    layout: Layout,
) -> None:
    import time

    _lease(layout, "ENG-46", "eng-46")
    oldest = _plant_tombstone(layout, "gone-a", 100, files=3)
    middle = _plant_tombstone(layout, "gone-b", 200, files=3)
    newest = _plant_tombstone(layout, "gone-c", 300, files=3)
    fresh = _plant_tombstone(layout, "running", int(time.time()), files=3)

    _cleanup(layout)
    assert not oldest.exists()
    assert middle.exists() and newest.exists() and fresh.exists()

    _cleanup(layout)
    assert not middle.exists()
    assert newest.exists() and fresh.exists()

    _cleanup(layout)
    _cleanup(layout)
    assert not newest.exists()
    # Younger than the claim TTL: its removal may still be running.
    assert fresh.exists() and len(list((fresh / "bulk").iterdir())) == 3


@pytest.mark.asyncio
async def test_a_daemon_tick_finishes_at_most_one_aged_tombstone(
    layout: Layout,
) -> None:
    """The maintenance tick runs every sweep that looks for tombstones
    (the lease pass, the untracked and unregistered scratch sweeps); the
    tick as a whole still finishes one aged tombstone, not one per
    sweep."""

    from tests.test_worktree_cleanup_retention import _daemon_tick

    _lease(layout, "ENG-51", "eng-51")
    planted = [
        _plant_tombstone(layout, f"gone-{index}", 100 + index, files=2)
        for index in range(3)
    ]

    await _daemon_tick(layout)
    assert [tombstone.exists() for tombstone in planted] == [False, True, True]

    await _daemon_tick(layout)
    assert [tombstone.exists() for tombstone in planted] == [False, False, True]


def test_a_huge_tombstone_is_deleted_within_the_budget_and_finished_later(
    layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    import itertools
    import time
    from types import SimpleNamespace

    _lease(layout, "ENG-47", "eng-47")
    tombstone = _plant_tombstone(layout, "huge", 100, files=150)
    # One simulated second per clock read inside the delete: the 60 s
    # budget runs out after ~60 files.
    ticks = itertools.count()
    monkeypatch.setattr(
        git_module,
        "time",
        SimpleNamespace(time=time.time, monotonic=lambda: float(next(ticks))),
    )

    _cleanup(layout)
    left = len(list((tombstone / "bulk").iterdir()))
    assert 0 < left < 150
    assert 150 - left <= git_module.RECLAIM_DELETE_BUDGET_SECONDS + 1

    _cleanup(layout)
    _cleanup(layout)
    assert not os.path.lexists(tombstone)


# -- minor 7: a done lease gone from disk, still registered ----------------


def test_a_done_lease_gone_from_disk_but_still_registered_is_settled(
    layout: Layout,
) -> None:
    import shutil

    lease_id, path = _lease(layout, "ENG-48", "eng-48")
    _merge(layout, "eng-48")
    layout.mark_done("ENG-48")
    shutil.rmtree(path)
    assert str(path) in layout.registered()

    result = _cleanup(layout)

    assert lease_id in _by_lease(result["reclaimed"])
    assert _row(layout, lease_id)["state"] == "reclaimed"
    assert str(path) not in layout.registered()
    assert _reclaimed_events(layout, lease_id) == 1


def test_an_open_lease_gone_from_disk_keeps_its_registration(
    layout: Layout,
) -> None:
    import shutil

    lease_id, path = _lease(layout, "ENG-50", "eng-50")
    _merge(layout, "eng-50")
    with layout.database() as database:
        WorktreeLeases(database, EventStore(database)).request_cleanup(
            PROJECT, "ENG-50", reason="operator"
        )
    shutil.rmtree(path)

    result = _cleanup(layout)

    assert lease_id in _by_lease(result["deferred"])
    assert lease_id not in _by_lease(result["reclaimed"])
    assert _row(layout, lease_id)["state"] == "active"
    # No prune ran for an open issue: git's record is still there.
    assert str(path) in layout.registered()


# -- the stuck fence clears once the cause is fixed ------------------------


def test_the_stuck_fence_clears_with_ignore_backoff_once_the_cause_is_fixed(
    layout: Layout,
) -> None:
    lease_id, path = _lease(layout, "ENG-49", "eng-49")
    layout.mark_done("ENG-49")
    _unlink(path)
    for _ in range(5):
        _cleanup(layout, "--ignore-backoff")

    def stuck() -> list[dict[str, Any]]:
        code, out, err = layout.invoke("stuck", "--project", PROJECT, "--json")
        assert code == 0, err
        payload = json.loads(out)
        items = payload if isinstance(payload, list) else payload.get("items", [])
        return [item for item in items if item["code"] == "worktree_reclaim_stuck"]

    [fence] = stuck()
    assert fence["identity"] == lease_id
    # Fix the cause: the branch reaches the integration branch on origin.
    _merge(layout, "eng-49")

    # Plain cleanup still honours the backoff; the fence stays.
    _cleanup(layout)
    assert [item["identity"] for item in stuck()] == [lease_id]

    result = _cleanup(layout, "--ignore-backoff")

    assert lease_id in _by_lease(result["reclaimed"])
    assert stuck() == []
    assert not os.path.lexists(path)
    assert _row(layout, lease_id)["state"] == "reclaimed"


def _stuck(layout: Layout) -> list[dict[str, Any]]:
    code, out, err = layout.invoke("stuck", "--project", PROJECT, "--json")
    assert code == 0, err
    payload = json.loads(out)
    items = payload if isinstance(payload, list) else payload.get("items", [])
    return [item for item in items if item["code"] == "worktree_reclaim_stuck"]


def test_obligation_waits_never_raise_the_stuck_fence(layout: Layout) -> None:
    """Correction 8364c2c5 A: ``defer_cleanup`` bumps ``cleanup_attempts``
    on every deferral, obligation waits included, and nothing resets it.
    A lease that only ever waited on a bound process is not stuck."""

    lease_id, path = _lease(layout, "ENG-60", "eng-60")
    _merge(layout, "eng-60")
    layout.mark_done("ENG-60")
    with layout.database() as database:
        process = ProcessRegistry(database, EventStore(database)).register(
            ProcessLeaseInput(
                pid=os.getpid(),
                pgid=os.getpgid(0),
                project_key=PROJECT,
                kind="worker",
                cwd=str(path),
            )
        )

    for _ in range(6):
        result = _cleanup(layout, "--ignore-backoff")
        assert _by_lease(result["deferred"])[lease_id]["reason"] == (
            f"process_active:{process.lease_id}"
        )

    row = _row(layout, lease_id)
    assert row["cleanup_attempts"] == 6
    assert row["cleanup_last_reason"] == f"process_active:{process.lease_id}"
    assert _stuck(layout) == []
    assert (path / ".git").is_file()


def test_only_failures_since_the_last_wait_raise_the_stuck_fence(
    layout: Layout,
) -> None:
    """Critique of A (6): five old removal failures, then an obligation
    wait, then one new failure is ONE failure since the wait -- no
    fence."""

    lease_id, path = _lease(layout, "ENG-64", "eng-64")
    _merge(layout, "eng-64")
    layout.mark_done("ENG-64")
    _lock_registration(layout, path)
    for _ in range(5):
        result = _cleanup(layout, "--ignore-backoff")
        assert _by_lease(result["deferred"])[lease_id]["reason"].startswith(
            "remove_refused"
        )
    assert len(_stuck(layout)) == 1

    with layout.database() as database:
        registry = ProcessRegistry(database, EventStore(database))
        process = registry.register(
            ProcessLeaseInput(
                pid=os.getpid(),
                pgid=os.getpgid(0),
                project_key=PROJECT,
                kind="worker",
                cwd=str(path),
            )
        )
    result = _cleanup(layout, "--ignore-backoff")
    assert _by_lease(result["deferred"])[lease_id]["reason"] == (
        f"process_active:{process.lease_id}"
    )
    assert _stuck(layout) == []

    with layout.database() as database:
        ProcessRegistry(database, EventStore(database)).mark_exited(process.lease_id)
    result = _cleanup(layout, "--ignore-backoff")
    assert _by_lease(result["deferred"])[lease_id]["reason"].startswith(
        "remove_refused"
    )
    assert _stuck(layout) == []


def test_repeated_removal_failures_raise_the_fence_until_fixed(
    layout: Layout,
) -> None:
    """Five deferrals on a REMOVAL failure (git refuses to remove a locked
    worktree) raise the fence; unlocking it and ``--ignore-backoff``
    reclaims the lease and the fence is gone."""

    lease_id, path = _lease(layout, "ENG-61", "eng-61")
    _merge(layout, "eng-61")
    layout.mark_done("ENG-61")
    _lock_registration(layout, path)

    for attempt in range(5):
        result = _cleanup(layout, "--ignore-backoff")
        reason = _by_lease(result["deferred"])[lease_id]["reason"]
        assert reason.startswith("remove_refused"), reason
        if attempt < 4:
            assert _stuck(layout) == []

    [fence] = _stuck(layout)
    assert fence["identity"] == lease_id
    assert "5 failed reclaim attempts" in fence["reason"]
    assert "remove_refused" in fence["reason"]
    assert (path / ".git").is_file()

    # Fix the cause: the operator hold is lifted.
    (layout.repo / ".git" / "worktrees" / path.name / "locked").unlink()
    result = _cleanup(layout, "--ignore-backoff")

    assert lease_id in _by_lease(result["reclaimed"])
    assert _stuck(layout) == []
    assert not os.path.lexists(path)
    assert _row(layout, lease_id)["state"] == "reclaimed"


# -- slice B: the early disk trigger (heavy-job floor plus margin) ---------


def _trigger_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, thresholds: dict[str, str]
) -> Layout:
    lines = "".join(f"  {key}: {value}\n" for key, value in thresholds.items())
    return _layout(
        tmp_path,
        monkeypatch,
        archive=False,
        policy_yaml_extra=("resource_thresholds:\n" + lines) if lines else "",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("thresholds", "free_gib", "runs"),
    [
        # Defaults: heavy-job floor 25 + margin 10 = 35 GiB. Free disk
        # far above the yellow floor (12) and green still triggers.
        ({"yellow_available_disk_gib": "12.0"}, 30.0, True),
        ({"yellow_available_disk_gib": "12.0"}, 35.0, True),
        ({"yellow_available_disk_gib": "12.0"}, 36.0, False),
        # No yellow floor configured at all: independent of admission.
        ({}, 30.0, True),
        ({}, 500.0, False),
        # Margin 0 triggers at the heavy-job floor itself.
        ({"reclaim_disk_margin_gib": "0"}, 26.0, False),
        ({"reclaim_disk_margin_gib": "0"}, 24.0, True),
        # A larger heavy-job floor moves the trigger with it.
        (
            {"heavy_job_disk_floor_gib": "40", "reclaim_disk_margin_gib": "0"},
            38.0,
            True,
        ),
        ({"heavy_job_disk_floor_gib": "40"}, 51.0, False),
        # The policy switch still disables the automatic pass.
        ({"reclaim_on_yellow": "false"}, 20.0, False),
    ],
)
async def test_the_daemon_tick_reclaims_below_the_heavy_job_floor_plus_margin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    thresholds: dict[str, str],
    free_gib: float,
    runs: bool,
) -> None:
    from tests.test_worktree_cleanup_retention import _daemon_tick

    layout = _trigger_layout(tmp_path, monkeypatch, thresholds)
    layout.seed_resource_sample(disk_free_gib=free_gib, pressure="green")

    await _daemon_tick(layout)

    passes = layout.events_of_type("disk.reclaim_pass")
    assert (len(passes) == 1) is runs, passes
    if runs:
        assert passes[0]["forced"] is False


@pytest.mark.asyncio
async def test_the_shipped_policy_triggers_reclaim_above_the_rehearsal_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The committed ``config/policies.yaml`` as shipped: yellow at 12 GiB,
    the heavy-job floor 25 GiB and a 10 GiB margin, so reclaim runs at
    30 GiB free (the 29 Sep host had 17 GiB against a 25 GiB rebuild
    floor) and not at 40."""

    import yaml

    from hermes_orchestrator.config import load_settings
    from tests.test_worktree_cleanup_retention import _daemon_tick

    shipped = Path(__file__).resolve().parents[1] / "config" / "policies.yaml"
    document = yaml.safe_load(shipped.read_text(encoding="utf-8"))
    layout = _layout(tmp_path, monkeypatch, archive=False)
    # Only the shipped thresholds block: the rest of the shipped policy
    # (experiments, throughput) names projects this layout does not have.
    (layout.tmp / "config" / "policies.yaml").write_text(
        yaml.safe_dump(
            {
                "mode": "observe",
                "resource_thresholds": document["resource_thresholds"],
            }
        ),
        encoding="utf-8",
    )
    thresholds = load_settings(layout.tmp, layout.state_dir).policy.resource_thresholds
    assert thresholds.yellow_available_disk_gib == 12.0
    assert thresholds.heavy_job_disk_floor_gib == 25.0
    assert thresholds.reclaim_disk_margin_gib == 10.0
    assert thresholds.reclaim_on_yellow is True

    layout.seed_resource_sample(disk_free_gib=40.0, pressure="green")
    await _daemon_tick(layout)
    assert layout.events_of_type("disk.reclaim_pass") == []

    layout.seed_resource_sample(disk_free_gib=30.0, pressure="green")
    await _daemon_tick(layout)
    [event] = layout.events_of_type("disk.reclaim_pass")
    assert event["forced"] is False


# -- re-critique Important 1: an undeletable tombstone starves nothing -----


def _stuck_events(layout: Layout) -> list[dict[str, Any]]:
    with layout.database() as database:
        return [
            {"aggregate_id": str(row["aggregate_id"]), **json.loads(
                str(row["payload_json"])
            )}
            for row in database.execute(
                "SELECT aggregate_id, payload_json FROM events WHERE "
                "event_type = 'worktree.tombstone_stuck' ORDER BY sequence"
            ).fetchall()
        ]


def test_a_tombstone_with_a_read_only_directory_is_deleted_by_the_retry(
    layout: Layout,
) -> None:
    """A checkout with a mode-0555 directory: unlinking inside it fails
    with EACCES until the directory is made writable again."""

    _lease(layout, "ENG-60", "eng-60")
    old = _plant_tombstone(layout, "read-only", 100, files=3)
    newer = _plant_tombstone(layout, "plain", 200, files=3)
    os.chmod(old / "bulk", 0o555)
    os.chmod(old, 0o555)

    _cleanup(layout)
    assert not os.path.lexists(old)
    _cleanup(layout)
    assert not os.path.lexists(newer)
    assert _stuck_events(layout) == []


def test_an_undeletable_tombstone_is_journaled_and_the_next_one_deleted(
    layout: Layout,
) -> None:
    """The oldest tombstone holds an immutable file (``chflags uchg``:
    no chmod makes it deletable). The same pass skips it, deletes the
    newer one, and journals the stuck one once -- a later pass retries
    it without a second event."""

    if not hasattr(os, "chflags") or not hasattr(stat, "UF_IMMUTABLE"):
        pytest.skip("needs BSD file flags")
    _lease(layout, "ENG-61", "eng-61")
    old = _plant_tombstone(layout, "immutable", 100, files=3)
    newer = _plant_tombstone(layout, "plain", 200, files=3)
    pinned = old / "bulk" / "f000.txt"
    try:
        os.chflags(pinned, stat.UF_IMMUTABLE)
    except OSError:
        pytest.skip("file flags unsupported on this filesystem")
    try:
        _cleanup(layout)
        assert not os.path.lexists(newer)
        assert pinned.exists()
        events = _stuck_events(layout)
        assert [(item["aggregate_id"], item["path"]) for item in events] == [
            (str(old), str(old))
        ]
        assert events[0]["project_key"] == PROJECT
        assert events[0]["reason"].startswith("PermissionError:")

        _cleanup(layout)
        assert pinned.exists()
        assert len(_stuck_events(layout)) == 1
    finally:
        os.chflags(pinned, 0)

    # The cause fixed, the next pass finishes it.
    _cleanup(layout)
    assert not os.path.lexists(old)


def test_the_sweep_skips_a_failed_tombstone_within_one_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "worktrees"
    root.mkdir()
    old = root / f"{RECLAIM_TOMBSTONE_PREFIX}a.100.{100:012x}"
    newer = root / f"{RECLAIM_TOMBSTONE_PREFIX}b.200.{200:012x}"
    for tombstone in (old, newer):
        (tombstone / "sub").mkdir(parents=True)
        (tombstone / "sub" / "file").write_text("x", encoding="utf-8")
    real_delete_tree = git_module._delete_tree

    def failing(tombstone: Path, budget: float | None) -> str | None:
        return "PermissionError:1" if tombstone == old else real_delete_tree(
            tombstone, budget
        )

    monkeypatch.setattr(git_module, "_delete_tree", failing)
    sweep = git_module.sweep_reclaim_tombstones([root], min_age_seconds=0)
    assert sweep.removed == (str(newer),)
    assert sweep.failed == ((str(old), "PermissionError:1"),)
    assert old.exists() and not newer.exists()


# -- re-critique Important 2: crash between move-aside and prune -----------


def _crash_before_prune(
    layout: Layout, monkeypatch: pytest.MonkeyPatch, lease_id: str
) -> Path:
    """Run a removal that dies right after its move-aside, before its
    ``git worktree prune``; age the stranded claim past its TTL."""

    real_move_aside = git_module.move_aside
    real_prune = git_module.WorktreeGit.worktree_prune
    moved: list[Path] = []

    def move_aside(target: Path) -> Path:
        moved.append(real_move_aside(target))
        return moved[-1]

    def prune(self: Any, repo_path: Path) -> None:
        if moved:
            raise _Crash()
        real_prune(self, repo_path)

    monkeypatch.setattr(git_module, "move_aside", move_aside)
    monkeypatch.setattr(git_module.WorktreeGit, "worktree_prune", prune)
    with pytest.raises(_Crash):
        layout.invoke("worktree-cleanup", "--project", PROJECT, "--json")
    monkeypatch.setattr(git_module, "move_aside", real_move_aside)
    monkeypatch.setattr(git_module.WorktreeGit, "worktree_prune", real_prune)
    with layout.database() as database, database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET cleanup_claimed_at = "
            "'2000-01-01T00:00:00+00:00' WHERE lease_id = ?",
            (lease_id,),
        )
    [tombstone] = moved
    return tombstone


def _checkpoint_row(layout: Layout, lease_id: str, path: Path) -> None:
    """Record the lease as checkpointed at its HEAD (a direct row write:
    the checkpoint's own push and proof are not what is under test)."""

    head = layout.git("rev-parse", "HEAD", cwd=path).strip()
    with layout.database() as database, database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET state = 'checkpointed', "
            "checkpoint_id = 'cp-eng', checkpoint_sha = ? WHERE lease_id = ?",
            (head, lease_id),
        )


@pytest.mark.parametrize("checkpointed", [False, True])
def test_a_crash_between_move_aside_and_prune_converges_on_replay(
    layout: Layout, monkeypatch: pytest.MonkeyPatch, checkpointed: bool
) -> None:
    slug = f"eng-6{int(checkpointed) + 2}"
    issue = slug.upper()
    lease_id, path = _lease(layout, issue, slug)
    _merge(layout, slug)
    layout.mark_done(issue)
    if checkpointed:
        _checkpoint_row(layout, lease_id, path)
    tombstone = _crash_before_prune(layout, monkeypatch, lease_id)

    # What the crash left: the path gone, git still registering it, the
    # claim stranded.
    assert not os.path.lexists(path)
    assert str(path) in layout.registered()
    assert tombstone.is_dir()
    assert _row(layout, lease_id)["state"] == "reclaiming"

    result = _cleanup(layout)

    assert _by_lease(result["reclaimed"])[lease_id]["resumed"] is True
    assert _row(layout, lease_id)["state"] == "reclaimed"
    assert str(path) not in layout.registered()
    assert _reclaimed_events(layout, lease_id) == 1
    # The fresh tombstone is finished once it is past its minimum age.
    _age_tombstones(layout)
    again = _cleanup(layout)
    assert _tombstones(layout) == []
    assert lease_id not in _by_lease(again["reclaimed"])
    assert lease_id not in _by_lease(again["deferred"])
    assert _reclaimed_events(layout, lease_id) == 1


# -- correction 8364c2c5 B: move-aside proves the checkout first -----------


def _nested_unlinked_checkout(layout: Layout) -> tuple[Path, Path]:
    """A registered linked worktree of ``layout.repo`` placed INSIDE an
    enclosing, clean repository that ignores it, then its ``.git`` file
    removed and one uncommitted file written. Git run in the checkout
    now walks up to the enclosing repository and reads it clean."""

    enclosing = layout.tmp / "enclosing"
    enclosing.mkdir()
    layout.git("init", "-q", "-b", "main", cwd=enclosing)
    (enclosing / ".gitignore").write_text("nested/\n", encoding="utf-8")
    layout.git("add", "-A", cwd=enclosing)
    layout.git("commit", "-q", "-m", "ignore nested", cwd=enclosing)
    path = enclosing / "nested"
    layout.git(
        "worktree", "add", "-q", "-b", "feature/nested", str(path), "main",
        cwd=layout.repo,
    )
    (path / ".git").unlink()
    (path / "uncommitted.txt").write_text("work in progress\n", encoding="utf-8")
    assert str(path) in layout.registered()
    assert layout.git("status", "--porcelain", cwd=path).strip() == ""
    return enclosing, path


@pytest.mark.parametrize("method", ["worktree_remove", "worktree_remove_force"])
def test_a_registered_checkout_without_its_git_file_is_never_moved_aside(
    layout: Layout, method: str
) -> None:
    from hermes_orchestrator.git import GitError, SubprocessGitRunner, WorktreeGit

    enclosing, path = _nested_unlinked_checkout(layout)
    git = WorktreeGit(runner=SubprocessGitRunner())

    with pytest.raises(GitError, match=r"no \.git file of its own"):
        getattr(git, method)(layout.repo, path)

    assert path.is_dir()
    assert (path / "uncommitted.txt").read_text(encoding="utf-8") == (
        "work in progress\n"
    )
    assert (path / "README.md").is_file()
    assert [
        name for name in os.listdir(enclosing) if name.startswith(".hermes-")
    ] == []
    assert str(path) in layout.registered()


def test_a_restore_failed_tombstone_is_kept_out_of_every_sweep(
    layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prune fails, so the removal must be undone; the rename back fails
    too (something now sits at the identity path). The checkout is
    renamed to a ``.hermes-restore.`` name the error names, and no sweep
    deletes it at any age."""

    from hermes_orchestrator.git import (
        RESTORE_TOMBSTONE_PREFIX,
        GitError,
        SubprocessGitRunner,
        WorktreeGit,
        sweep_reclaim_tombstones,
    )

    _lease_id, path = _lease(layout, "ENG-62", "eng-62")
    real_move_aside = git_module.move_aside

    def move_then_occupy(target: Path) -> Path:
        tombstone = real_move_aside(target)
        target.write_text("squatter\n", encoding="utf-8")
        return tombstone

    def failing_prune(self: Any, repo_path: Path) -> None:
        raise GitError("prune failed")

    monkeypatch.setattr(git_module, "move_aside", move_then_occupy)
    monkeypatch.setattr(WorktreeGit, "worktree_prune", failing_prune)
    git = WorktreeGit(runner=SubprocessGitRunner())

    with pytest.raises(GitError) as refused:
        git.worktree_remove(layout.repo, path)

    [kept] = [
        name
        for name in os.listdir(layout.worktree_root)
        if name.startswith(RESTORE_TOMBSTONE_PREFIX)
    ]
    assert str(layout.worktree_root / kept) in str(refused.value)
    assert _tombstones(layout) == []
    assert (layout.worktree_root / kept / "eng-62.txt").is_file()

    sweep = sweep_reclaim_tombstones(
        [layout.worktree_root], min_age_seconds=0, limit=10, now=4_000_000_000.0
    )
    assert sweep.removed == () and sweep.failed == ()
    assert (layout.worktree_root / kept / "eng-62.txt").is_file()
    # Nor does the reclaim pass's own sweep.
    _cleanup(layout, "--ignore-backoff")
    assert (layout.worktree_root / kept / "eng-62.txt").is_file()


def test_a_restore_that_cannot_leave_the_sweep_name_says_to_move_it_by_hand(
    layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Critique of B (5): when the rename back AND the rename to a
    ``.hermes-restore.`` name both fail, the checkout still has its
    sweepable ``.hermes-reclaim.`` name; the error says a sweep deletes
    it after 900 s and that it must be moved by hand."""

    from hermes_orchestrator.git import (
        RESTORE_TOMBSTONE_PREFIX,
        GitError,
        SubprocessGitRunner,
        WorktreeGit,
    )

    _lease_id, path = _lease(layout, "ENG-63", "eng-63")
    real_rename = os.rename

    def refusing_rename(source: Any, target: Any) -> None:
        name = os.path.basename(str(target))
        if str(target) == str(path) or name.startswith(RESTORE_TOMBSTONE_PREFIX):
            raise PermissionError(13, "refused", str(target))
        real_rename(source, target)

    def failing_prune(self: Any, repo_path: Path) -> None:
        raise GitError("prune failed")

    monkeypatch.setattr(WorktreeGit, "worktree_prune", failing_prune)
    monkeypatch.setattr(os, "rename", refusing_rename)
    git = WorktreeGit(runner=SubprocessGitRunner())

    with pytest.raises(GitError) as refused:
        git.worktree_remove(layout.repo, path)
    monkeypatch.setattr(os, "rename", real_rename)

    [kept] = _tombstones(layout)
    message = str(refused.value)
    assert str(layout.worktree_root / kept) in message
    assert "still sweepable" in message
    assert "900 s" in message
    assert "by hand" in message
    assert (layout.worktree_root / kept / "eng-63.txt").is_file()


# -- correction 8364c2c5 C: a post-claim release stays in the lock budget --


def test_a_locked_release_after_an_unlinked_claim_defers_only_that_lease(
    layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shape (a) with no registration: the claim is taken, dirt appears
    under it, and the release that must undo the claim hits a SQLite lock
    past the retry budget. That lease is reported ``database_locked``;
    the sweep goes on and reclaims the second requested lease."""

    import sqlite3

    locked_id, locked_path = _lease(layout, "ENG-70", "eng-70")
    other_id, other_path = _lease(layout, "ENG-71", "eng-71")
    _merge(layout, "eng-70")
    _merge(layout, "eng-71")
    layout.mark_done("ENG-70")
    layout.mark_done("ENG-71")
    _unlink(locked_path)
    _forget_registration(layout, locked_path)

    def mutate() -> None:
        (locked_path / "notes.md").write_text("under the claim\n", encoding="utf-8")

    fired = _mutate_after_claim(monkeypatch, locked_id, mutate)
    real_release = WorktreeLeases.release_requested_cleanup
    releases: list[str] = []

    def locked_release(self: WorktreeLeases, lease_id: str, **kwargs: Any) -> Any:
        if lease_id == locked_id:
            releases.append(lease_id)
            raise sqlite3.OperationalError("database is locked")
        return real_release(self, lease_id, **kwargs)

    monkeypatch.setattr(
        WorktreeLeases, "release_requested_cleanup", locked_release
    )
    result = _cleanup(layout)

    assert fired == [locked_id]
    assert len(releases) == 4  # the first try plus the three retries
    assert _by_lease(result["deferred"])[locked_id] == {
        "lease_id": locked_id,
        "issue_id": "ENG-70",
        "path": str(locked_path),
        "reason": "database_locked",
        "next_after": None,
    }
    assert (locked_path / "notes.md").exists()
    assert (locked_path / "eng-70.txt").exists()
    assert other_id in _by_lease(result["reclaimed"])
    assert not os.path.lexists(other_path)
    assert _row(layout, other_id)["state"] == "reclaimed"


def _traces(checkout: Path, relative: str, *, age_hours: float | None) -> Path:
    """A test-output folder holding one trace, every entry backdated by
    ``age_hours`` (``None``: written now)."""

    folder = checkout / relative
    (folder / "run").mkdir(parents=True)
    (folder / "run" / "trace.zip").write_bytes(b"trace")
    if age_hours is not None:
        stamp = time.time() - age_hours * 3600
        for item in (folder / "run" / "trace.zip", folder / "run", folder):
            os.utime(item, (stamp, stamp))
    return folder


def test_the_reclaim_pass_prunes_only_aged_ignored_test_traces(
    layout: Layout,
) -> None:
    """Correction 8364c2c5 F: a live (never requested) checkout's aged,
    git-ignored ``__traces__`` is deleted by the reclaim pass; a fresh
    one, a tracked one and a non-ignored one stay, and the lease itself
    is untouched."""

    lease_id, path = _lease(layout, "ENG-701", "eng-701")
    (path / ".gitignore").write_text(
        "__traces__/\n!loose/__traces__/\n", encoding="utf-8"
    )
    tracked = path / "kept" / "__traces__" / "golden.txt"
    tracked.parent.mkdir(parents=True)
    tracked.write_text("golden\n", encoding="utf-8")
    layout.git("add", "-f", ".gitignore", str(tracked), cwd=path)
    layout.git("commit", "-q", "-m", "ignore traces", cwd=path)
    for item in (tracked, tracked.parent):
        stamp = time.time() - 72 * 3600
        os.utime(item, (stamp, stamp))
    aged = _traces(path, "web/__traces__", age_hours=72)
    fresh = _traces(path, "app/__traces__", age_hours=None)
    loose = _traces(path, "loose/__traces__", age_hours=72)

    payload = _cleanup(layout)

    assert not aged.exists()
    assert (path / "web").is_dir()
    assert fresh.is_dir()
    assert tracked.is_file()
    assert loose.is_dir()
    assert payload["reclaimed"] == []
    assert _row(layout, lease_id)["state"] == "active"
    with layout.database() as database:
        events = [
            json.loads(row["payload_json"])
            for row in database.execute(
                "SELECT payload_json FROM events WHERE event_type = "
                "'worktree.test_artifacts_pruned' AND aggregate_id = ?",
                (lease_id,),
            )
        ]
    assert events == [
        {"project_key": PROJECT, "path": str(path), "pruned": ["web/__traces__"]}
    ]

    # Replay: nothing left to prune, nothing journaled again.
    _cleanup(layout)
    assert fresh.is_dir() and tracked.is_file() and loose.is_dir()
    with layout.database() as database:
        assert (
            database.execute(
                "SELECT COUNT(*) FROM events WHERE event_type = "
                "'worktree.test_artifacts_pruned'"
            ).fetchone()[0]
            == 1
        )


def test_an_aged_ignored_folder_holding_a_nested_repository_is_kept(
    layout: Layout,
) -> None:
    """Critique of F (1): an aged, git-ignored ``e2e/test-results`` that
    is itself a git repository with an uncommitted file is never
    deleted; neither is one that holds a repository deeper inside."""

    lease_id, path = _lease(layout, "ENG-702", "eng-702")
    (path / ".gitignore").write_text("test-results/\n", encoding="utf-8")
    layout.git("add", ".gitignore", cwd=path)
    layout.git("commit", "-q", "-m", "ignore results", cwd=path)
    nested = path / "e2e" / "test-results"
    nested.mkdir(parents=True)
    layout.git("init", "-q", cwd=nested)
    (nested / "uncommitted.txt").write_text("real work\n", encoding="utf-8")
    deeper = _traces(path, "web/test-results", age_hours=None)
    layout.git("init", "-q", cwd=deeper / "run")
    stamp = time.time() - 72 * 3600
    for folder in (nested, deeper):
        for directory, dirnames, filenames in os.walk(folder):
            for name in (*dirnames, *filenames):
                os.utime(os.path.join(directory, name), (stamp, stamp))
        os.utime(folder, (stamp, stamp))

    _cleanup(layout)

    assert (nested / "uncommitted.txt").read_text() == "real work\n"
    assert (nested / ".git").is_dir()
    assert (deeper / "run" / "trace.zip").is_file()
    with layout.database() as database:
        assert (
            database.execute(
                "SELECT COUNT(*) FROM events WHERE event_type = "
                "'worktree.test_artifacts_pruned' AND aggregate_id = ?",
                (lease_id,),
            ).fetchone()[0]
            == 0
        )


def test_a_failed_prune_still_journals_the_folders_already_deleted(
    layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Critique of F (3): when a later folder in one checkout cannot be
    deleted, the ones already deleted are still journaled, and the pass
    goes on to the next lease."""

    first_id, first = _lease(layout, "ENG-703", "eng-703")
    second_id, second = _lease(layout, "ENG-704", "eng-704")
    for checkout in (first, second):
        (checkout / ".gitignore").write_text("__traces__/\n", encoding="utf-8")
        layout.git("add", ".gitignore", cwd=checkout)
        layout.git("commit", "-q", "-m", "ignore traces", cwd=checkout)
    a = _traces(first, "a/__traces__", age_hours=72)
    b = _traces(first, "b/__traces__", age_hours=72)
    other = _traces(second, "c/__traces__", age_hours=72)
    real_delete = git_module._delete_tree
    calls: list[Path] = []

    def fail_second(tombstone: Path, budget_seconds: float | None) -> str | None:
        calls.append(tombstone)
        if tombstone.parent.parent == first and len(
            [c for c in calls if c.parent.parent == first]
        ) == 2:
            return "PermissionError:13"
        return real_delete(tombstone, budget_seconds)

    monkeypatch.setattr(git_module, "_delete_tree", fail_second)

    _cleanup(layout)

    [gone] = [folder for folder in (a, b) if not folder.exists()]
    [kept] = [folder for folder in (a, b) if folder.exists()]
    assert not other.exists()

    def pruned(lease_id: str) -> list[list[str]]:
        with layout.database() as database:
            return [
                json.loads(row["payload_json"])["pruned"]
                for row in database.execute(
                    "SELECT payload_json FROM events WHERE event_type = "
                    "'worktree.test_artifacts_pruned' AND aggregate_id = ?",
                    (lease_id,),
                )
            ]

    assert pruned(first_id) == [[os.path.relpath(gone, first)]]
    assert pruned(second_id) == [["c/__traces__"]]
    assert kept.is_dir()


def test_newest_mtime_stops_at_the_first_fresh_entry(tmp_path: Path) -> None:
    """Critique of F (3): the age walk returns at the first entry at or
    after the threshold instead of walking the whole folder."""

    root = tmp_path / "__traces__"
    (root / "a").mkdir(parents=True)
    (root / "a" / "old").write_text("o")
    stamp = time.time() - 72 * 3600
    os.utime(root / "a" / "old", (stamp, stamp))
    os.utime(root / "a", (stamp, stamp))
    os.utime(root, (stamp, stamp))
    threshold = time.time() - 3600
    assert git_module._newest_mtime(root, stop_at=threshold) < threshold
    (root / "a" / "fresh").write_text("f")
    assert git_module._newest_mtime(root, stop_at=threshold) >= threshold
