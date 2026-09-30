"""INFRA-585 S1: retention evidence and regenerable dirt in the untracked
and unregistered cleanup sweeps.

Every sweep here runs through the real ``worktree-cleanup`` CLI entry
point (``cli.main``) or the daemon's maintenance tick (``_run_daemon``),
against real git repositories with a bare ``origin`` in ``tmp_path``.
Nominations come from the real ``scratch-worktree add`` command; the
only direct database writes are backdating a nomination's
``occurred_at`` (the start-head window), marking an issue ``done``, and
journaling a CI-failure-group nomination whose packet never came to
exist.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from typing import Any

import pytest

import hermes_orchestrator.cli as cli_module
from hermes_orchestrator.cli import main
from hermes_orchestrator.db import Database
from hermes_orchestrator.git import GitError, SubprocessGitRunner, WorktreeGit

PROJECT = "demo"


@dataclass
class Layout:
    tmp: Path
    repo: Path
    origin: Path
    state_dir: Path
    scratch_root: Path
    worktree_root: Path
    archive_dir: Path | None
    env: dict[str, str]

    @property
    def base(self) -> list[str]:
        return ["--repo-root", str(self.tmp), "--state-dir", str(self.state_dir)]

    def git(self, *args: str, cwd: Path) -> str:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            env=self.env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    def invoke(self, *arguments: str) -> tuple[int, str, str]:
        stdout, stderr = StringIO(), StringIO()
        try:
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = main([*self.base, *arguments])
        except SystemExit as error:
            code = int(error.code)
        return code, stdout.getvalue(), stderr.getvalue()

    def cleanup(self) -> dict[str, list[dict[str, Any]]]:
        code, out, err = self.invoke("worktree-cleanup", "--project", PROJECT, "--json")
        assert code == 0, err
        return json.loads(out)

    def add(self, name: str, branch: str, *, issue: str | None = None) -> Path:
        extra = ["--issue", issue] if issue is not None else []
        code, out, err = self.invoke(
            "scratch-worktree",
            "add",
            "--project",
            PROJECT,
            "--name",
            name,
            "--branch",
            branch,
            *extra,
            "--json",
        )
        assert code == 0, err
        return Path(json.loads(out)["path"]).resolve()

    @contextmanager
    def database(self) -> Iterator[Database]:
        database = Database.open(self.state_dir / "state.db")
        try:
            yield database
        finally:
            database.close()

    def events(self, event_type: str, path: Path) -> list[dict[str, Any]]:
        with self.database() as database:
            return [
                json.loads(str(row["payload_json"]))
                for row in database.execute(
                    "SELECT payload_json FROM events WHERE event_type = ? "
                    "AND aggregate_id = ? ORDER BY sequence",
                    (event_type, str(path)),
                ).fetchall()
            ]

    def event_count(self) -> int:
        with self.database() as database:
            return int(database.scalar("SELECT COUNT(*) FROM events"))

    def events_of_type(self, event_type: str) -> list[dict[str, Any]]:
        with self.database() as database:
            return [
                json.loads(str(row["payload_json"]))
                for row in database.execute(
                    "SELECT payload_json FROM events WHERE event_type = ? "
                    "ORDER BY sequence",
                    (event_type,),
                ).fetchall()
            ]

    def seed_resource_sample(
        self, *, disk_free_gib: float, pressure: str = "yellow"
    ) -> None:
        """INFRA-585 S5: a FRESH ``resource_samples`` row naming exactly
        one mount at ``disk_free_gib`` free, the same
        ``disk_json``-keyed-by-mount shape ``resources.read_host_pressure``
        reads. ``pressure`` is cosmetic here -- ``disk_low`` is recomputed
        directly from ``disk_json`` against the configured yellow floor,
        independent of this column."""

        import uuid

        disk_json = json.dumps({"/": int(disk_free_gib * 1024**3)})
        with self.database() as database, database.transaction() as connection:
            connection.execute(
                "INSERT INTO resource_samples("
                "sample_id, sampled_at, pressure, available_memory_bytes, "
                "total_memory_bytes, swap_used_bytes, load_one, "
                "logical_cpus, disk_json, managed_rss_bytes"
                ") VALUES (?, ?, ?, ?, ?, 0, 0.1, 1, ?, 1)",
                (
                    str(uuid.uuid4()),
                    datetime.now(UTC).isoformat(),
                    pressure,
                    8 * 1024**3,
                    16 * 1024**3,
                    disk_json,
                ),
            )

    def cleanup_now(self) -> dict[str, Any]:
        code, out, err = self.invoke(
            "worktree-cleanup", "--project", PROJECT, "--now", "--json"
        )
        assert code == 0, err
        return json.loads(out)

    def backdate_nomination(self, path: Path, *, minutes: int) -> None:
        stamp = (datetime.now(UTC) - timedelta(minutes=minutes)).isoformat()
        with self.database() as database, database.transaction() as connection:
            connection.execute(
                "UPDATE events SET occurred_at = ? WHERE event_type = "
                "'worktree.cleanup_candidate' AND aggregate_id = ?",
                (stamp, str(path)),
            )

    def add_review(
        self,
        review_id: str,
        issue_id: str,
        *,
        state: str,
        reviewed_sha: str,
        minutes_ago: int = 0,
    ) -> None:
        stamp = (datetime.now(UTC) - timedelta(minutes=minutes_ago)).isoformat()
        with self.database() as database, database.transaction() as connection:
            connection.execute(
                "INSERT INTO reviews(review_id, project_key, issue_id, "
                "event_id, repository, branch, pr_number, reviewed_sha, "
                "state, created_at, updated_at) VALUES "
                "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    review_id,
                    PROJECT,
                    issue_id,
                    f"event-{review_id}",
                    "owner/demo",
                    "feature/review",
                    1,
                    reviewed_sha,
                    state,
                    stamp,
                    stamp,
                ),
            )

    def mark_done(self, issue_id: str) -> None:
        with self.database() as database, database.transaction() as connection:
            connection.execute(
                "INSERT INTO admitted_issues(issue_id, project_key, priority, "
                "state) VALUES (?, ?, 1, 'done')",
                (issue_id, PROJECT),
            )

    def commit(self, checkout: Path, name: str = "work.txt") -> str:
        (checkout / name).write_text(f"{name}\n", encoding="utf-8")
        self.git("add", "-A", cwd=checkout)
        self.git("commit", "-q", "-m", f"add {name}", cwd=checkout)
        return self.git("rev-parse", "HEAD", cwd=checkout).strip()

    def registered(self) -> str:
        return self.git("worktree", "list", "--porcelain", cwd=self.repo)

    def interrupt_checkout(self, checkout: Path) -> None:
        """What an interrupted ``git worktree add`` leaves: files written,
        index never written -- every tracked path reads staged-deleted
        and its (byte-identical) file reads untracked."""

        git_dir = Path(
            self.git("rev-parse", "--absolute-git-dir", cwd=checkout).strip()
        )
        (git_dir / "index").unlink()


def _layout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    archive: bool,
    window_minutes: int | None = None,
    policy_yaml_extra: str = "",
    self_host: bool = False,
) -> Layout:
    env_overrides = {
        "GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }
    for key, value in env_overrides.items():
        monkeypatch.setenv(key, value)
    (tmp_path / "gitconfig").write_text("", encoding="utf-8")
    env = {**os.environ, **env_overrides}
    repo = tmp_path / "hermes-orchestrator"
    origin = tmp_path / "origin.git"
    worktree_root = tmp_path / "Work/harness/worktrees"
    archive_dir = tmp_path / "archive" if archive else None
    layout = Layout(
        tmp=tmp_path,
        repo=repo,
        origin=origin,
        state_dir=tmp_path / "state",
        scratch_root=tmp_path / "Work/harness/scratch" / PROJECT,
        worktree_root=worktree_root,
        archive_dir=archive_dir,
        env=env,
    )
    origin.mkdir()
    layout.git("init", "-q", "--bare", cwd=origin)
    repo.mkdir()
    layout.git("init", "-q", "-b", "main", cwd=repo)
    layout.git("remote", "add", "origin", str(origin), cwd=repo)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    (repo / "docs").mkdir()
    (repo / "docs" / "guide.md").write_text("guide\n", encoding="utf-8")
    layout.git("add", "-A", cwd=repo)
    layout.git("commit", "-q", "-m", "initial", cwd=repo)
    layout.git("push", "-q", "origin", "main", cwd=repo)
    layout.git("fetch", "-q", "origin", cwd=repo)

    config = tmp_path / "config"
    config.mkdir()
    (config / "projects.yaml").write_text(
        "projects:\n"
        f"  {PROJECT}:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {repo}\n"
        f"    worktree_root: {worktree_root}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n"
        + ("    self_host: true\n" if self_host else "")
        + (
            f"    worktree_recovery_archive_dir: {archive_dir}\n"
            if archive_dir is not None
            else ""
        ),
        encoding="utf-8",
    )
    (config / "policies.yaml").write_text(
        "mode: observe\n"
        + (
            f"scratch_start_head_window_minutes: {window_minutes}\n"
            if window_minutes is not None
            else ""
        )
        + policy_yaml_extra,
        encoding="utf-8",
    )
    code, _, err = layout.invoke("init", "--json")
    assert code == 0, err
    return layout


@pytest.fixture
def layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Layout:
    return _layout(tmp_path, monkeypatch, archive=False)


@pytest.fixture
def archived_layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Layout:
    return _layout(tmp_path, monkeypatch, archive=True)


def _by_path(items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {item["path"]: item for item in items}


# -- git.py evidence helpers ---------------------------------------------


def test_classify_dirt_splits_regenerable_from_real_work(layout: Layout) -> None:
    checkout = layout.add("dirt", "feature/dirt")
    git = WorktreeGit()

    assert git.classify_dirt(checkout).clean

    (checkout / "README.md").unlink()
    dirt = git.classify_dirt(checkout)
    assert dirt.deleted == ("README.md",)
    assert dirt.regenerable

    # Interrupted checkout: no index, every file still byte-identical.
    layout.git("checkout", "--", "README.md", cwd=checkout)
    layout.interrupt_checkout(checkout)
    dirt = git.classify_dirt(checkout)
    assert set(dirt.deleted) == {"README.md", "docs/guide.md"}
    assert set(dirt.regenerable_untracked) == {"README.md", "docs/guide.md"}
    assert dirt.unregenerable == ()

    # One edited file, one new file, one symlink: none of it regenerable.
    (checkout / "docs" / "guide.md").write_text("edited\n", encoding="utf-8")
    (checkout / "new.txt").write_text("new\n", encoding="utf-8")
    (checkout / "link").symlink_to("README.md")
    dirt = git.classify_dirt(checkout)
    assert set(dirt.unregenerable) == {"docs/guide.md", "new.txt", "link"}
    assert dirt.regenerable_untracked == ("README.md",)
    assert not dirt.regenerable


def test_classify_dirt_treats_a_modification_as_unregenerable(layout: Layout) -> None:
    checkout = layout.add("modified", "feature/modified")
    (checkout / "README.md").write_text("changed\n", encoding="utf-8")
    dirt = WorktreeGit().classify_dirt(checkout)
    assert dirt.unregenerable == ("README.md",)
    assert dirt.deleted == ()


def test_remote_refs_containing_lists_every_remote_ref_but_head(
    layout: Layout,
) -> None:
    checkout = layout.add("refs", "feature/refs")
    head = layout.commit(checkout)
    git = WorktreeGit()
    assert git.remote_refs_containing(checkout, head, "origin") == ()
    layout.git("push", "-q", "origin", "HEAD:feature/refs", cwd=checkout)
    layout.git("remote", "set-head", "origin", "main", cwd=layout.repo)
    start = layout.git("rev-parse", "origin/main", cwd=layout.repo).strip()
    assert git.remote_refs_containing(checkout, head, "origin") == (
        "refs/remotes/origin/feature/refs",
    )
    assert set(git.remote_refs_containing(checkout, start, "origin")) == {
        "refs/remotes/origin/feature/refs",
        "refs/remotes/origin/main",
    }
    with pytest.raises(GitError):
        git.remote_refs_containing(checkout, "not-a-sha", "origin")


# -- Class A: clean checkouts ------------------------------------------------


def test_a_head_pushed_to_any_remote_branch_is_reclaimed_after_fetching_it(
    layout: Layout,
) -> None:
    """HEAD is on ``origin/feature/a`` only (never the integration
    branch). The local tracking ref is dropped first, so only the sweep's
    own bounded fetch of the checkout's branch can supply the evidence."""

    checkout = layout.add("a-remote", "feature/a")
    head = layout.commit(checkout)
    layout.git("push", "-q", "origin", "HEAD:feature/a", cwd=checkout)
    layout.git("update-ref", "-d", "refs/remotes/origin/feature/a", cwd=layout.repo)

    result = layout.cleanup()

    reclaimed = _by_path(result["reclaimed"])[str(checkout)]
    assert reclaimed["retained_kind"] == "remote_contains"
    assert reclaimed["retained_ref"] == "refs/remotes/origin/feature/a"
    assert reclaimed["head_sha"] == head
    assert not checkout.exists()
    assert str(checkout) not in layout.registered()
    assert layout.git("rev-parse", "feature/a", cwd=layout.repo).strip() == head
    [event] = layout.events("worktree.untracked_reclaimed", checkout)
    assert event["retained_kind"] == "remote_contains"

    # Replay: nothing left to do, nothing journaled.
    before = layout.event_count()
    assert layout.cleanup() == {
        "reclaimed": [],
        "deferred": [],
        "archived": [],
        "checkouts_pruned": [],
    }
    assert layout.event_count() == before


def test_a_force_pushed_own_branch_does_not_stand_on_a_stale_tracking_ref(
    layout: Layout,
) -> None:
    """INFRA-585 correction: a checkout's own branch is force-pushed away
    from HEAD (so HEAD is no longer reachable from it) between an earlier
    fetch and this sweep. An earlier version only re-fetched a checkout's
    own branch when NO ref matched yet -- but the shared, now-stale
    ``refs/remotes/origin/feature/stale`` ref (still pointing at HEAD from
    before the force-push) already "matched", so the corrective fetch was
    skipped and the stale ref stood as retention evidence forever. The
    branch is fetched up front now, before any ref is evaluated, so the
    stale ref is corrected first and HEAD is correctly seen as retained
    nowhere."""

    checkout = layout.add("stale", "feature/stale")
    head = layout.commit(checkout)
    layout.git("push", "-q", "origin", "HEAD:feature/stale", cwd=checkout)
    # A previous sweep tick's fetch, populating the shared tracking ref --
    # shared with the linked worktree at ``checkout`` -- with HEAD.
    layout.git("fetch", "-q", "origin", cwd=layout.repo)
    assert (
        layout.git(
            "rev-parse", "refs/remotes/origin/feature/stale", cwd=layout.repo
        ).strip()
        == head
    )

    # Force-push feature/stale to a divergent history that does not
    # contain ``head``, from an INDEPENDENT clone -- not ``layout.repo`` or
    # any of its linked worktrees, both because ``feature/stale`` is
    # already checked out at ``checkout`` (git refuses a second checkout
    # of the same branch) and because a push from ``layout.repo`` itself
    # would update its own shared tracking ref as a side effect, defeating
    # the staleness this test needs. Nothing here ever fetches (or
    # pushes) through ``layout.repo`` again before the sweep runs, so its
    # shared tracking ref is left stale on purpose -- exactly like a
    # teammate's force-push nobody has re-fetched yet.
    other_clone = layout.tmp / "other-clone"
    layout.git("clone", "-q", str(layout.origin), str(other_clone), cwd=layout.tmp)
    layout.git("checkout", "-q", "-B", "feature/stale", "origin/main", cwd=other_clone)
    (other_clone / "diverged.txt").write_text("diverged\n", encoding="utf-8")
    layout.git("add", "-A", cwd=other_clone)
    layout.git("commit", "-q", "-m", "diverge", cwd=other_clone)
    layout.git("push", "-q", "--force", "origin", "feature/stale", cwd=other_clone)
    assert (
        layout.git(
            "rev-parse", "refs/remotes/origin/feature/stale", cwd=layout.repo
        ).strip()
        == head
    ), "the shared tracking ref must still be stale going into the sweep"

    result = layout.cleanup()

    assert _by_path(result["deferred"])[str(checkout)]["reason"] == (
        "no_retention_evidence"
    )
    assert checkout.exists()
    # The sweep's own fetch corrected the shared ref as a side effect.
    assert (
        layout.git(
            "rev-parse", "refs/remotes/origin/feature/stale", cwd=layout.repo
        ).strip()
        != head
    )


def test_a_start_head_is_protected_inside_the_window_and_evidence_after_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The configured window (30 minutes here) is what the CLI sweep
    applies: a 20-minute-old untouched checkout stays ``no_new_work``,
    a 45-minute-old one is reclaimed ``start_head_window``."""

    layout = _layout(tmp_path, monkeypatch, archive=False, window_minutes=30)
    young = layout.add("young", "feature/young")
    old = layout.add("old", "feature/old")
    layout.backdate_nomination(young, minutes=20)
    layout.backdate_nomination(old, minutes=45)

    result = layout.cleanup()

    assert _by_path(result["deferred"])[str(young)]["reason"] == "no_new_work"
    assert young.exists()
    reclaimed = _by_path(result["reclaimed"])[str(old)]
    assert reclaimed["retained_kind"] == "start_head_window"
    assert not old.exists()


def test_a_done_issue_with_unpushed_commits_is_only_removed_under_an_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``done`` is evidence, but an unpushed HEAD is never removed without
    an archive: no port defers ``no_retention_evidence`` (HEAD is on no
    remote ref); with a port the bundle is journaled, then removal."""

    (tmp_path / "bare").mkdir()
    bare = _layout(tmp_path / "bare", monkeypatch, archive=False)
    checkout = bare.add("done", "feature/done", issue="ENG-9")
    bare.commit(checkout)
    bare.mark_done("ENG-9")
    result = bare.cleanup()
    assert _by_path(result["deferred"])[str(checkout)]["reason"] == (
        "no_retention_evidence"
    )
    assert checkout.exists()

    (tmp_path / "armed").mkdir()
    armed = _layout(tmp_path / "armed", monkeypatch, archive=True)
    checkout = armed.add("done", "feature/done", issue="ENG-9")
    head = armed.commit(checkout)
    armed.mark_done("ENG-9")
    result = armed.cleanup()
    reclaimed = _by_path(result["reclaimed"])[str(checkout)]
    assert reclaimed["retained_kind"] == "issue_done"
    [archived] = armed.events("worktree.recovery_archived", checkout)
    assert archived["head_sha"] == head
    assert Path(archived["archive_path"]).is_dir()
    assert (Path(archived["archive_path"]) / "commits.bundle").exists()
    assert not checkout.exists()


def test_unpushed_commits_on_an_open_issue_are_never_removed(
    archived_layout: Layout,
) -> None:
    """Even with an archive port, an unpushed HEAD with an unregenerable
    edit on an issue that is not done is never reclaimable: ``dirty``
    (correction 9c01 packet 2 -- decided before retention evidence is
    even looked for), nothing archived."""

    checkout = archived_layout.add("open", "feature/open", issue="ENG-10")
    archived_layout.commit(checkout)
    (checkout / "README.md").write_text("edit\n", encoding="utf-8")

    result = archived_layout.cleanup()

    assert _by_path(result["deferred"])[str(checkout)]["reason"] == "dirty"
    assert result["archived"] == []
    assert archived_layout.events("worktree.recovery_archived", checkout) == []
    assert (checkout / "README.md").read_text(encoding="utf-8") == "edit\n"


# -- Class B: dirty checkouts ------------------------------------------------


def test_b_deletions_only_on_a_retained_head_are_removed_without_an_archive(
    layout: Layout,
) -> None:
    """An interrupted checkout (no index) plus a deleted file, at an aged
    start head: every pending change is one git would regenerate."""

    checkout = layout.add("interrupted", "feature/interrupted")
    layout.interrupt_checkout(checkout)
    (checkout / "docs" / "guide.md").unlink()
    layout.backdate_nomination(checkout, minutes=120)

    result = layout.cleanup()

    reclaimed = _by_path(result["reclaimed"])[str(checkout)]
    assert reclaimed["retained_kind"] == "start_head_window"
    assert reclaimed["dirt"] == "regenerable"
    assert result["archived"] == []
    assert not checkout.exists()
    assert str(checkout) not in layout.registered()


def test_b_real_edits_defer_archive_unavailable_without_a_port(
    layout: Layout,
) -> None:
    """A DONE issue's real edits may be archived-and-removed, but only
    through a port; none is configured here."""

    checkout = layout.add("edits", "feature/edits", issue="ENG-21")
    layout.mark_done("ENG-21")
    layout.commit(checkout)
    layout.git("push", "-q", "origin", "HEAD:feature/edits", cwd=checkout)
    (checkout / "README.md").write_text("edited\n", encoding="utf-8")
    (checkout / "scratch.txt").write_text("notes\n", encoding="utf-8")

    result = layout.cleanup()

    assert _by_path(result["deferred"])[str(checkout)]["reason"] == (
        "archive_unavailable"
    )
    assert (checkout / "scratch.txt").exists()


def test_b_real_edits_on_an_open_issue_defer_dirty_and_archive_nothing(
    archived_layout: Layout,
) -> None:
    """Correction 9c01 packet 2 (decision 15): HEAD is on a remote ref,
    one tracked file is modified, the issue is NOT done -- even with an
    archive port configured the sweep defers ``dirty``: nothing is
    archived, nothing removed."""

    layout = archived_layout
    checkout = layout.add("open-edits", "feature/open-edits", issue="ENG-22")
    layout.commit(checkout)
    layout.git("push", "-q", "origin", "HEAD:feature/open-edits", cwd=checkout)
    (checkout / "README.md").write_text("edited\n", encoding="utf-8")

    result = layout.cleanup()

    assert _by_path(result["deferred"])[str(checkout)]["reason"] == "dirty"
    assert result["archived"] == []
    assert layout.events("worktree.recovery_archived", checkout) == []
    assert layout.events("worktree.untracked_reclaimed", checkout) == []
    assert (checkout / "README.md").read_text(encoding="utf-8") == "edited\n"
    assert layout.archive_dir is not None
    assert not layout.archive_dir.exists() or not any(layout.archive_dir.iterdir())


def test_b_real_edits_are_archived_journaled_verified_then_removed(
    archived_layout: Layout,
) -> None:
    """The same tree as above, but the issue is done: archived, then
    removed (correction 9c01 packet 2's second case)."""

    layout = archived_layout
    checkout = layout.add("archived", "feature/archived", issue="ENG-23")
    layout.mark_done("ENG-23")
    head = layout.commit(checkout)
    layout.git("push", "-q", "origin", "HEAD:feature/archived", cwd=checkout)
    (checkout / "README.md").write_text("edited\n", encoding="utf-8")
    (checkout / "scratch.txt").write_text("notes\n", encoding="utf-8")

    result = layout.cleanup()

    reclaimed = _by_path(result["reclaimed"])[str(checkout)]
    assert reclaimed["retained_kind"] == "remote_contains"
    assert reclaimed["dirt"] == "archived"
    [archived] = result["archived"]
    assert archived["path"] == str(checkout)
    assert not checkout.exists()
    archive_path = Path(archived["archive_path"])
    assert archive_path.is_dir()
    assert (archive_path / "worktree.patch").read_bytes()
    assert (archive_path / "untracked.tar").exists()
    with layout.database() as database:
        order = [
            str(row["event_type"])
            for row in database.execute(
                "SELECT event_type FROM events WHERE aggregate_id = ? AND "
                "event_type IN ('worktree.recovery_archived', "
                "'worktree.untracked_reclaimed') ORDER BY sequence",
                (str(checkout),),
            ).fetchall()
        ]
    assert order == ["worktree.recovery_archived", "worktree.untracked_reclaimed"]
    [event] = layout.events("worktree.recovery_archived", checkout)
    assert event["head_sha"] == head
    assert event["archive_digest"] == reclaimed["archive_digest"]


# -- Class C: Reviewer review-* checkouts ------------------------------------


def _review_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Layout, Path, str]:
    """A ``review-*`` checkout untouched past the start-head window, so
    class A evidence (``start_head_window``) already holds and only the
    review obligation is left to prove."""

    layout = _layout(tmp_path, monkeypatch, archive=False, window_minutes=30)
    checkout = layout.add("review-eng-9", "feature/review-eng-9", issue="ENG-9")
    layout.backdate_nomination(checkout, minutes=45)
    head = layout.git("rev-parse", "HEAD", cwd=checkout).strip()
    return layout, checkout, head


def test_c_a_review_checkout_defers_while_its_review_is_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout, checkout, head = _review_layout(tmp_path, monkeypatch)
    layout.add_review("rev-1", "ENG-9", state="approved", reviewed_sha=head)

    result = layout.cleanup()

    assert _by_path(result["deferred"])[str(checkout)]["reason"] == "review_open"
    assert checkout.exists()


def test_c_a_superseded_review_is_reclaimed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The older row's own state is never updated (the external
    reconciliation gap INFRA-585 S2 closes in ``review_open``); it is
    superseded only because a materially newer row exists for the same
    issue, and the checkout is reclaimed once that newer row is
    terminal."""

    layout, checkout, head = _review_layout(tmp_path, monkeypatch)
    layout.add_review(
        "rev-1", "ENG-9", state="approved", reviewed_sha=head, minutes_ago=10
    )
    layout.add_review(
        "rev-2", "ENG-9", state="merged", reviewed_sha=head, minutes_ago=5
    )

    result = layout.cleanup()

    reclaimed = _by_path(result["reclaimed"])[str(checkout)]
    assert reclaimed["retained_kind"] == "start_head_window"
    assert not checkout.exists()

    # Replay: nothing left to do, nothing journaled.
    before = layout.event_count()
    assert layout.cleanup() == {
        "reclaimed": [],
        "deferred": [],
        "archived": [],
        "checkouts_pruned": [],
    }
    assert layout.event_count() == before


def test_c_a_terminal_review_is_reclaimed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout, checkout, head = _review_layout(tmp_path, monkeypatch)
    layout.add_review("rev-1", "ENG-9", state="merged", reviewed_sha=head)

    result = layout.cleanup()

    reclaimed = _by_path(result["reclaimed"])[str(checkout)]
    assert reclaimed["retained_kind"] == "start_head_window"
    assert not checkout.exists()


def test_c_a_reviewed_sha_mismatch_with_no_remote_defers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout, checkout, _head = _review_layout(tmp_path, monkeypatch)
    layout.add_review("rev-1", "ENG-9", state="merged", reviewed_sha="f" * 40)

    result = layout.cleanup()

    assert _by_path(result["deferred"])[str(checkout)]["reason"] == (
        "review_reviewed_sha_mismatch"
    )
    assert checkout.exists()


# -- Class D: CI failure group checkouts ------------------------------------


def _nominate_group(layout: Layout, checkout: Path, branch: str) -> None:
    from hermes_orchestrator.scratch_worktrees import (
        GROUP_CHECKOUT_SOURCE,
        nominate_scratch_checkout,
    )

    head = layout.git("rev-parse", "HEAD", cwd=checkout).strip()
    with layout.database() as database:
        nominate_scratch_checkout(
            database,
            project_key=PROJECT,
            issue_id="ENG-431",
            path=checkout,
            branch=branch,
            head_sha=head,
            source=GROUP_CHECKOUT_SOURCE,
            details={
                "correction_id": "e" * 32,
                "group_key": "beef",
                "packet_id": f"rework:{'e' * 32}:beef",
            },
        )


def test_d_a_group_checkout_whose_packet_never_existed_is_reclaimed_once_broken(
    layout: Layout,
) -> None:
    """The materialiser died between ``git worktree add`` and packet
    creation. A clean such checkout is still indistinguishable from one
    about to get its packet (``no_new_work``); an interrupted one is the
    broken shape and is reclaimed, its branch kept."""

    layout.scratch_root.mkdir(parents=True, exist_ok=True)
    healthy = layout.scratch_root / "group-healthy"
    broken = layout.scratch_root / "group-broken"
    for path, branch in ((healthy, "rework/healthy"), (broken, "rework/broken")):
        layout.git(
            "worktree", "add", "-q", "-b", branch, str(path), "main", cwd=layout.repo
        )
        _nominate_group(layout, path.resolve(), branch)
    layout.interrupt_checkout(broken)

    result = layout.cleanup()

    assert _by_path(result["deferred"])[str(healthy.resolve())]["reason"] == (
        "no_new_work"
    )
    reclaimed = _by_path(result["reclaimed"])[str(broken.resolve())]
    assert reclaimed["retained_kind"] == "ci_failure_group:packet_missing"
    assert reclaimed["dirt"] == "regenerable"
    assert not broken.exists()
    assert healthy.exists()
    assert layout.git("branch", "--list", "rework/broken", cwd=layout.repo).strip()


# -- Stale, interrupted, competing, follow-on --------------------------------


def test_a_head_that_moves_during_evaluation_defers_head_moved(
    layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout = layout.add("moving", "feature/moving")
    layout.commit(checkout)
    layout.git("push", "-q", "origin", "HEAD:feature/moving", cwd=checkout)

    class CommitsDuringEvidence(WorktreeGit):
        def remote_refs_containing(self, path, sha, remote):  # type: ignore[no-untyped-def]
            refs = super().remote_refs_containing(path, sha, remote)
            if Path(path) == checkout and not (checkout / "late.txt").exists():
                layout.commit(checkout, "late.txt")
            return refs

    monkeypatch.setattr(cli_module, "WorktreeGit", CommitsDuringEvidence)

    result = layout.cleanup()

    assert _by_path(result["deferred"])[str(checkout)]["reason"] == "head_moved"
    assert (checkout / "late.txt").exists()
    assert layout.events("worktree.untracked_reclaimed", checkout) == []


def test_an_edit_to_a_modified_file_after_the_archive_defers_status_changed(
    archived_layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Correction 9c01 packet 1: ``README.md`` is already modified when
    the archive is written; a second edit to that SAME file lands between
    the archive and the removal. ``git status`` lists the same paths, so
    only the content re-proof (archive again, compare digests) sees it:
    deferred ``status_changed``, checkout and the new bytes kept."""

    layout = archived_layout
    assert layout.archive_dir is not None
    archive_dir = layout.archive_dir
    checkout = layout.add("late-edit", "feature/late-edit", issue="ENG-40")
    layout.mark_done("ENG-40")
    layout.commit(checkout)
    layout.git("push", "-q", "origin", "HEAD:feature/late-edit", cwd=checkout)
    (checkout / "README.md").write_text("edited\n", encoding="utf-8")

    class EditsAfterTheArchive(WorktreeGit):
        def head_sha(self, path):  # type: ignore[no-untyped-def]
            archived = archive_dir.exists() and any(archive_dir.rglob("*.patch"))
            if Path(path) == checkout and archived:
                target = checkout / "README.md"
                if target.read_text(encoding="utf-8") == "edited\n":
                    target.write_text("edited twice\n", encoding="utf-8")
            return super().head_sha(path)

    monkeypatch.setattr(cli_module, "WorktreeGit", EditsAfterTheArchive)

    result = layout.cleanup()

    assert _by_path(result["deferred"])[str(checkout)]["reason"] == "status_changed"
    assert len(layout.events("worktree.recovery_archived", checkout)) == 1
    assert layout.events("worktree.untracked_reclaimed", checkout) == []
    assert (checkout / "README.md").read_text(encoding="utf-8") == "edited twice\n"


def test_a_regenerable_file_edited_after_classification_defers_status_changed(
    layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Correction 9c01 packet 1: an interrupted checkout (no index) is
    all regenerable dirt, so no archive is written. A byte-identical
    untracked file is edited between ``classify_dirt`` and the removal:
    its path set is unchanged, so only the recheck's re-classification
    sees it is no longer regenerable -- deferred, checkout kept."""

    checkout = layout.add("regen-edit", "feature/regen-edit")
    layout.interrupt_checkout(checkout)
    layout.backdate_nomination(checkout, minutes=120)

    class EditsAfterClassification(WorktreeGit):
        edited = False

        def classify_dirt(self, path):  # type: ignore[no-untyped-def]
            dirt = super().classify_dirt(path)
            if Path(path) == checkout and not type(self).edited:
                type(self).edited = True
                (checkout / "README.md").write_text("real work\n", encoding="utf-8")
            return dirt

    monkeypatch.setattr(cli_module, "WorktreeGit", EditsAfterClassification)

    result = layout.cleanup()

    assert _by_path(result["deferred"])[str(checkout)]["reason"] == "status_changed"
    assert layout.events("worktree.untracked_reclaimed", checkout) == []
    assert (checkout / "README.md").read_text(encoding="utf-8") == "real work\n"


def test_a_path_leased_between_the_sweep_read_and_the_recheck_defers(
    layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Correction 9c01 packet 6(b): a lease registered on the path after
    the sweep's own custodian read, before its last recheck, with no
    obligation of its own yet -- deferred ``state_changed:<state>``."""

    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.worktrees import WorktreeLeaseInput, WorktreeLeases

    checkout = layout.add("leased", "feature/leased", issue="ENG-41")
    layout.commit(checkout)
    layout.git("push", "-q", "origin", "HEAD:feature/leased", cwd=checkout)

    class LeasesDuringEvidence(WorktreeGit):
        leased = False

        def remote_refs_containing(self, path, sha, remote):  # type: ignore[no-untyped-def]
            refs = super().remote_refs_containing(path, sha, remote)
            if Path(path) == checkout and not type(self).leased:
                type(self).leased = True
                with layout.database() as database:
                    WorktreeLeases(database, EventStore(database)).register(
                        WorktreeLeaseInput(
                            project_key=PROJECT,
                            issue_id="ENG-41",
                            repo_path=str(layout.repo),
                            path=str(checkout),
                            branch="feature/leased",
                            remote="origin",
                        )
                    )
            return refs

    monkeypatch.setattr(cli_module, "WorktreeGit", LeasesDuringEvidence)

    result = layout.cleanup()

    reason = _by_path(result["deferred"])[str(checkout)]["reason"]
    assert reason.startswith("state_changed:"), reason
    assert checkout.exists()
    assert layout.events("worktree.untracked_reclaimed", checkout) == []


def test_an_interrupted_forced_removal_converges_on_the_journaled_archive(
    archived_layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Archive journaled, then the forced removal crashes. The next run
    re-archives to the SAME receipt (no second event), re-verifies it on
    disk and removes; nothing was removed before the receipt existed."""

    layout = archived_layout
    checkout = layout.add("crash", "feature/crash", issue="ENG-crash")
    layout.mark_done("ENG-crash")
    layout.commit(checkout)
    layout.git("push", "-q", "origin", "HEAD:feature/crash", cwd=checkout)
    (checkout / "README.md").write_text("edited\n", encoding="utf-8")

    class CrashesOnForcedRemoval(WorktreeGit):
        def worktree_remove_force(self, repo_path, path):  # type: ignore[no-untyped-def]
            raise RuntimeError("process died mid-removal")

    monkeypatch.setattr(cli_module, "WorktreeGit", CrashesOnForcedRemoval)
    with pytest.raises(RuntimeError, match="process died"):
        layout.cleanup()
    [archived] = layout.events("worktree.recovery_archived", checkout)
    assert layout.events("worktree.untracked_reclaimed", checkout) == []
    assert checkout.exists()

    monkeypatch.setattr(cli_module, "WorktreeGit", WorktreeGit)
    result = layout.cleanup()

    reclaimed = _by_path(result["reclaimed"])[str(checkout)]
    assert reclaimed["archive_digest"] == archived["archive_digest"]
    assert result["archived"] == []
    assert len(layout.events("worktree.recovery_archived", checkout)) == 1
    assert not checkout.exists()


def test_a_removal_that_finished_before_the_crash_is_journaled_on_the_next_run(
    archived_layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The forced removal succeeded but the process died before
    ``worktree.untracked_reclaimed``: the next run prunes and journals
    the reclaim on the archive it was removed under, exactly once."""

    layout = archived_layout
    checkout = layout.add("gone", "feature/gone", issue="ENG-gone")
    layout.mark_done("ENG-gone")
    layout.commit(checkout)
    layout.git("push", "-q", "origin", "HEAD:feature/gone", cwd=checkout)
    (checkout / "README.md").write_text("edited\n", encoding="utf-8")

    class DiesAfterForcedRemoval(WorktreeGit):
        def worktree_remove_force(self, repo_path, path):  # type: ignore[no-untyped-def]
            super().worktree_remove_force(repo_path, path)
            raise RuntimeError("process died after removal")

    monkeypatch.setattr(cli_module, "WorktreeGit", DiesAfterForcedRemoval)
    with pytest.raises(RuntimeError, match="after removal"):
        layout.cleanup()
    assert not checkout.exists()
    assert layout.events("worktree.untracked_reclaimed", checkout) == []

    monkeypatch.setattr(cli_module, "WorktreeGit", WorktreeGit)
    result = layout.cleanup()
    [converged] = result["reclaimed"]
    assert converged["path"] == str(checkout)
    assert converged["converged"] is True
    before = layout.event_count()
    assert layout.cleanup()["reclaimed"] == []
    assert layout.event_count() == before


def test_a_deferred_head_moved_after_an_archive_does_not_converge_when_removed_by_hand(
    archived_layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-585 correction: the archive is journaled, but the recheck
    right before removal finds HEAD has moved and defers -- the forced
    removal this archive was written for never ran. A human later
    deletes the directory by hand (bypassing every safety check this
    sweep makes). The convergence query used to look only at the latest
    ``worktree.recovery_archived``/``worktree.untracked_reclaimed`` event
    and ignore any deferral journaled in between, so it wrongly
    attributed this manual deletion to an interrupted removal of our own
    and journaled it ``converged``. It must journal nothing instead."""

    layout = archived_layout
    checkout = layout.add("interrupted", "feature/interrupted", issue="ENG-interrupted")
    layout.mark_done("ENG-interrupted")
    layout.commit(checkout)
    layout.git("push", "-q", "origin", "HEAD:feature/interrupted", cwd=checkout)
    (checkout / "README.md").write_text("edited\n", encoding="utf-8")

    class MovesHeadOnRecheck(WorktreeGit):
        reads = 0

        def head_sha(self, path):  # type: ignore[no-untyped-def]
            if Path(path) == checkout:
                type(self).reads += 1
                if type(self).reads == 2:
                    # The recheck's own read: move HEAD before it lands,
                    # exactly as if a live process had just committed.
                    layout.commit(checkout, "late.txt")
            return super().head_sha(path)

    monkeypatch.setattr(cli_module, "WorktreeGit", MovesHeadOnRecheck)

    result = layout.cleanup()

    assert _by_path(result["deferred"])[str(checkout)]["reason"] == "head_moved"
    assert len(layout.events("worktree.recovery_archived", checkout)) == 1
    assert layout.events("worktree.untracked_reclaimed", checkout) == []
    assert checkout.exists()

    # A human deletes it by hand -- no ``git worktree remove``, no
    # further sweep decision of any kind.
    monkeypatch.setattr(cli_module, "WorktreeGit", WorktreeGit)
    shutil.rmtree(checkout)

    before = layout.event_count()
    result = layout.cleanup()

    assert str(checkout) not in _by_path(result["reclaimed"])
    assert layout.events("worktree.untracked_reclaimed", checkout) == []
    assert layout.event_count() == before


def test_a_live_process_in_the_checkout_defers_it(layout: Layout) -> None:
    checkout = layout.add("busy", "feature/busy")
    layout.commit(checkout)
    layout.git("push", "-q", "origin", "HEAD:feature/busy", cwd=checkout)
    sleeper = subprocess.Popen(["sleep", "60"], cwd=checkout)
    try:
        result = layout.cleanup()
    finally:
        sleeper.kill()
        sleeper.wait()

    reason = _by_path(result["deferred"])[str(checkout)]["reason"]
    assert reason.startswith("live_process:")
    assert checkout.exists()


def test_re_adding_a_reclaimed_path_gets_a_fresh_start_head(layout: Layout) -> None:
    first = layout.add("again", "feature/again-1")
    layout.backdate_nomination(first, minutes=120)
    assert _by_path(layout.cleanup()["reclaimed"])[str(first)]["retained_kind"] == (
        "start_head_window"
    )

    # The integration branch moved meanwhile; the new checkout starts there.
    layout.commit(layout.repo, "moved.txt")
    layout.git("push", "-q", "origin", "main", cwd=layout.repo)
    second = layout.add("again", "feature/again-2")
    assert second == first
    nominations = layout.events("worktree.cleanup_candidate", second)
    assert nominations[-1]["head_sha"] != nominations[0]["head_sha"]

    result = layout.cleanup()
    assert _by_path(result["deferred"])[str(second)]["reason"] == "no_new_work"
    assert second.exists()


# -- The daemon maintenance tick ---------------------------------------------


@pytest.mark.asyncio
async def test_the_daemon_tick_runs_the_same_sweep_with_the_configured_window(
    archived_layout: Layout,
) -> None:
    from hermes_orchestrator.cli import _run_daemon
    from hermes_orchestrator.config import load_settings
    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.processes import ProcessRegistry
    from hermes_orchestrator.runtime import _build_recovery_archive
    from hermes_orchestrator.worktrees import WorktreeCustodian, WorktreeLeases
    from tests.test_supervisor import FakeService

    layout = archived_layout
    pushed = layout.add("daemon-pushed", "feature/daemon", issue="ENG-30")
    layout.mark_done("ENG-30")
    layout.commit(pushed)
    layout.git("push", "-q", "origin", "HEAD:feature/daemon", cwd=pushed)
    (pushed / "notes.txt").write_text("notes\n", encoding="utf-8")
    untouched = layout.add("daemon-untouched", "feature/daemon-untouched")
    layout.backdate_nomination(untouched, minutes=45)

    settings = load_settings(layout.tmp, layout.state_dir)
    database = Database.open(layout.state_dir / "state.db")
    try:
        events = EventStore(database)
        git = WorktreeGit(runner=SubprocessGitRunner())
        custodian = WorktreeCustodian(
            WorktreeLeases(database, events),
            ProcessRegistry(database, events),
            git,
            recovery_archive=_build_recovery_archive(settings.projects, git),
        )
        await _run_daemon(
            FakeService(),
            once=True,
            interval=60,
            database=database,
            worktree_custodian=custodian,
            worktree_projects=settings.projects,
            worktree_state_dir=settings.state_dir,
            # 45 minutes old is past a 30-minute window, not the default 60.
            worktree_start_head_window_minutes=30,
        )
    finally:
        database.close()

    [reclaimed] = layout.events("worktree.untracked_reclaimed", pushed)
    assert reclaimed["retained_kind"] == "remote_contains"
    assert len(layout.events("worktree.recovery_archived", pushed)) == 1
    assert not pushed.exists()
    [window] = layout.events("worktree.untracked_reclaimed", untouched)
    assert window["retained_kind"] == "start_head_window"
    assert not untouched.exists()


# -- The unregistered-directory pass ----------------------------------------


def _moved_linked_worktree(layout: Layout, name: str, branch: str) -> Path:
    """A linked worktree moved by hand: git still names the old path, so
    the directory at the new one is unregistered but fully functional."""

    staging = layout.tmp / f"staging-{name}"
    layout.git(
        "worktree", "add", "-q", "-b", branch, str(staging), "main", cwd=layout.repo
    )
    layout.scratch_root.mkdir(parents=True, exist_ok=True)
    moved = layout.scratch_root / name
    staging.rename(moved)
    aged = (datetime.now(UTC) - timedelta(hours=3)).timestamp()
    os.utime(moved, (aged, aged))
    return moved.resolve()


def _moved_linked_worktree_detached(layout: Layout, name: str, sha: str) -> Path:
    """As :func:`_moved_linked_worktree`, but checked out detached at
    ``sha`` -- no branch of its own for the sweep to fetch."""

    staging = layout.tmp / f"staging-{name}"
    layout.git("worktree", "add", "-q", "--detach", str(staging), sha, cwd=layout.repo)
    layout.scratch_root.mkdir(parents=True, exist_ok=True)
    moved = layout.scratch_root / name
    staging.rename(moved)
    aged = (datetime.now(UTC) - timedelta(hours=3)).timestamp()
    os.utime(moved, (aged, aged))
    return moved.resolve()


def test_unregistered_directory_retained_on_any_remote_ref_is_reclaimed(
    layout: Layout,
) -> None:
    moved = _moved_linked_worktree(layout, "moved-pushed", "feature/moved")
    layout.commit(moved)
    layout.git("push", "-q", "origin", "HEAD:feature/moved", cwd=moved)
    layout.git("update-ref", "-d", "refs/remotes/origin/feature/moved", cwd=layout.repo)
    (moved / "README.md").unlink()
    os.utime(moved, ((datetime.now(UTC) - timedelta(hours=3)).timestamp(),) * 2)

    result = layout.cleanup()

    assert str(moved) in _by_path(result["reclaimed"]), result
    reclaimed = _by_path(result["reclaimed"])[str(moved)]
    assert reclaimed["retained_kind"] == "linked_worktree_remote_contains"
    assert reclaimed["dirt"] == "regenerable"
    assert not moved.exists()


def test_unregistered_directory_with_real_edits_is_never_removed(
    layout: Layout,
) -> None:
    moved = _moved_linked_worktree(layout, "moved-dirty", "feature/moved-dirty")
    (moved / "README.md").write_text("edited\n", encoding="utf-8")
    os.utime(moved, ((datetime.now(UTC) - timedelta(hours=3)).timestamp(),) * 2)

    result = layout.cleanup()

    # Correction 9c01 packet 2: an unregistered directory has no issue, so
    # it is never "done" -- unregenerable dirt always defers, never archives.
    assert _by_path(result["deferred"])[str(moved)]["reason"] == "dirty"
    assert (moved / "README.md").read_text(encoding="utf-8") == "edited\n"


def test_a_detached_unregistered_worktree_does_not_stand_on_a_stale_tracking_ref(
    layout: Layout,
) -> None:
    """INFRA-585 correction: a detached checkout has no branch of its own
    for the sweep to fetch. A stale ``refs/remotes/origin/feature/other``
    ref, left over from before that (unrelated) branch was force-pushed
    away, must not stand in as retention evidence just because it still
    (wrongly) "contains" HEAD. Correction 9c01 packet 6(e): the sweep's
    one ``git fetch --prune <remote>`` refreshes every tracking ref
    first, so the stale ref is corrected before it is read."""

    # Everything here runs through an INDEPENDENT clone -- never
    # ``layout.repo`` or a ``scratch-worktree add`` nomination -- both
    # because a push from ``layout.repo`` would update its own shared
    # tracking ref as a side effect (defeating the staleness this test
    # needs) and because a coexisting nomination reclaimed in the same
    # sweep tick triggers ``git worktree prune``, which would delete the
    # moved worktree's own administrative entry before this pass ever
    # evaluates it.
    other_clone = layout.tmp / "other-clone"
    layout.git("clone", "-q", str(layout.origin), str(other_clone), cwd=layout.tmp)
    layout.git("checkout", "-q", "-b", "feature/other", "origin/main", cwd=other_clone)
    (other_clone / "value.txt").write_text("value\n", encoding="utf-8")
    layout.git("add", "-A", cwd=other_clone)
    layout.git("commit", "-q", "-m", "value", cwd=other_clone)
    stale_head = layout.git("rev-parse", "HEAD", cwd=other_clone).strip()
    layout.git("push", "-q", "origin", "feature/other", cwd=other_clone)
    layout.git("fetch", "-q", "origin", cwd=layout.repo)
    assert (
        layout.git(
            "rev-parse", "refs/remotes/origin/feature/other", cwd=layout.repo
        ).strip()
        == stale_head
    )

    # Force-push feature/other to a DIVERGENT history that no longer
    # contains stale_head -- the shared tracking ref above is left stale
    # on purpose going into the sweep.
    layout.git("reset", "-q", "--hard", "origin/main", cwd=other_clone)
    (other_clone / "elsewhere.txt").write_text("elsewhere\n", encoding="utf-8")
    layout.git("add", "-A", cwd=other_clone)
    layout.git("commit", "-q", "-m", "elsewhere", cwd=other_clone)
    layout.git("push", "-q", "--force", "origin", "feature/other", cwd=other_clone)
    assert (
        layout.git(
            "rev-parse", "refs/remotes/origin/feature/other", cwd=layout.repo
        ).strip()
        == stale_head
    ), "the shared tracking ref must still be stale going into the sweep"

    moved = _moved_linked_worktree_detached(layout, "moved-detached", stale_head)

    result = layout.cleanup()

    assert _by_path(result["deferred"])[str(moved)]["reason"] == (
        "no_retention_evidence"
    )
    assert moved.exists()


# -- S5: reclaim disk under pressure -----------------------------------------


async def _daemon_tick(layout: Layout) -> None:
    """One ``_run_daemon(once=True)`` maintenance tick, wired exactly like
    ``test_the_daemon_tick_runs_the_same_sweep_with_the_configured_window``
    above, plus ``worktree_policy`` -- the one extra param the S5 disk
    pressure pass needs (``resource_thresholds.reclaim_on_yellow``, the
    yellow disk floor, sample freshness, and
    ``runtime_retention.keep_generations``)."""

    from hermes_orchestrator.cli import _run_daemon
    from hermes_orchestrator.config import load_settings
    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.processes import ProcessRegistry
    from hermes_orchestrator.runtime import _build_recovery_archive
    from hermes_orchestrator.worktrees import WorktreeCustodian, WorktreeLeases
    from tests.test_supervisor import FakeService

    settings = load_settings(layout.tmp, layout.state_dir)
    database = Database.open(layout.state_dir / "state.db")
    try:
        events = EventStore(database)
        git = WorktreeGit(runner=SubprocessGitRunner())
        custodian = WorktreeCustodian(
            WorktreeLeases(database, events),
            ProcessRegistry(database, events),
            git,
            recovery_archive=_build_recovery_archive(settings.projects, git),
        )
        await _run_daemon(
            FakeService(),
            once=True,
            interval=60,
            database=database,
            worktree_custodian=custodian,
            worktree_projects=settings.projects,
            worktree_state_dir=settings.state_dir,
            worktree_start_head_window_minutes=(
                settings.policy.scratch_start_head_window_minutes
            ),
            worktree_policy=settings.policy,
        )
    finally:
        database.close()


@pytest.mark.asyncio
async def test_green_disk_runs_no_pressure_pass(layout: Layout) -> None:
    # ``layout`` configures no ``yellow_available_disk_gib`` floor at
    # all, so ``disk_low`` stays ``None`` regardless of the sample --
    # the same "unconfigured means never armed" contract every other
    # resource floor in this module uses. A generously free sample
    # proves the same point when a floor IS configured elsewhere.
    layout.seed_resource_sample(disk_free_gib=500.0, pressure="green")

    await _daemon_tick(layout)

    assert layout.events_of_type("disk.reclaim_pass") == []


@pytest.mark.asyncio
async def test_yellow_disk_runs_a_pass_that_ignores_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout = _layout(
        tmp_path,
        monkeypatch,
        archive=False,
        policy_yaml_extra=("resource_thresholds:\n  yellow_available_disk_gib: 20.0\n"),
    )
    checkout = layout.add("pressure", "feature/pressure")

    # First cleanup: HEAD still equals the nomination head -- deferred
    # ``no_new_work``, which leaves a real backoff schedule behind it
    # (INFRA-585 S1's deferral bookkeeping).
    result = layout.cleanup()
    assert _by_path(result["deferred"])[str(checkout)]["reason"] == "no_new_work"

    # New work, pushed -- now reclaimable via ``remote_contains`` -- but
    # the backoff scheduled a moment ago has not elapsed yet.
    layout.commit(checkout)
    layout.git("push", "-q", "origin", "HEAD:feature/pressure", cwd=checkout)

    # Prove the backoff would otherwise hide it from an ordinary sweep:
    # it is neither reclaimed nor re-deferred, and nothing is journaled.
    before = layout.event_count()
    result = layout.cleanup()
    assert str(checkout) not in _by_path(result["reclaimed"])
    assert str(checkout) not in _by_path(result["deferred"])
    assert checkout.exists()
    assert layout.event_count() == before

    layout.seed_resource_sample(disk_free_gib=5.0, pressure="yellow")
    await _daemon_tick(layout)

    assert not checkout.exists()
    [event] = layout.events_of_type("disk.reclaim_pass")
    assert event["reclaimed"] == 1
    assert event["forced"] is False


@pytest.mark.asyncio
async def test_a_second_pass_within_the_rate_limit_window_is_a_no_op(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout = _layout(
        tmp_path,
        monkeypatch,
        archive=False,
        policy_yaml_extra=("resource_thresholds:\n  yellow_available_disk_gib: 20.0\n"),
    )
    layout.seed_resource_sample(disk_free_gib=5.0, pressure="yellow")

    await _daemon_tick(layout)
    [first] = layout.events_of_type("disk.reclaim_pass")
    assert first["forced"] is False

    # Still yellow, and well inside the rate-limit window -- a second
    # tick must not run the pass again or journal a second event.
    await _daemon_tick(layout)

    assert layout.events_of_type("disk.reclaim_pass") == [first]


def test_cleanup_now_runs_regardless_of_disk_level(layout: Layout) -> None:
    # No resource sample at all, and no yellow floor configured -- the
    # automatic pass could never run either way, but ``--now`` bypasses
    # that gate (and the rate limit) entirely.
    result = layout.cleanup_now()

    assert result["forced"] is True
    [event] = layout.events_of_type("disk.reclaim_pass")
    assert event == result


def test_report_and_now_together_is_a_usage_error_with_zero_writes(
    layout: Layout,
) -> None:
    """``--report`` and ``--now`` select mutually exclusive modes of the
    same command; argparse refuses both together before any reclaim or
    reporting code runs, and there is no forced reclaim silently masked
    by the report flag (or vice versa)."""

    before = layout.event_count()

    code, out, err = layout.invoke(
        "worktree-cleanup", "--project", PROJECT, "--report", "--now", "--json"
    )

    assert code == 2, (out, err)
    assert "not allowed with argument" in err
    assert out == ""
    assert layout.event_count() == before


@pytest.mark.asyncio
async def test_reclaim_on_yellow_false_disables_the_automatic_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout = _layout(
        tmp_path,
        monkeypatch,
        archive=False,
        policy_yaml_extra=(
            "resource_thresholds:\n"
            "  yellow_available_disk_gib: 20.0\n"
            "  reclaim_on_yellow: false\n"
        ),
    )
    layout.seed_resource_sample(disk_free_gib=5.0, pressure="yellow")

    await _daemon_tick(layout)

    assert layout.events_of_type("disk.reclaim_pass") == []


@pytest.mark.asyncio
async def test_a_pressure_due_tick_does_not_double_defer_the_same_real_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-585 S5 correction: a tick whose pressure pass is due used to
    run the ordinary per-project untracked sweep FIRST (unbounded,
    honouring backoff), then the SAME sweep again via the pressure pass
    (bounded, blind to backoff) moments later -- in the SAME tick. A real
    deferral reason that has nothing to do with backoff (here,
    unregenerable dirt on an issue that is not done) was journaled by
    BOTH passes, doubling this path's ``attempts`` -- and fast-forwarding
    its backoff schedule -- for no reason but coincidental tick timing.
    The ordinary sweep must be skipped this tick instead, leaving the
    pressure pass to defer it exactly once."""

    layout = _layout(
        tmp_path,
        monkeypatch,
        archive=False,
        policy_yaml_extra=("resource_thresholds:\n  yellow_available_disk_gib: 20.0\n"),
    )
    checkout = layout.add("edits", "feature/edits")
    layout.commit(checkout)
    layout.git("push", "-q", "origin", "HEAD:feature/edits", cwd=checkout)
    (checkout / "README.md").write_text("edited\n", encoding="utf-8")

    layout.seed_resource_sample(disk_free_gib=5.0, pressure="yellow")
    await _daemon_tick(layout)

    assert checkout.exists()
    deferred = layout.events("worktree.cleanup_deferred", checkout)
    assert [entry["reason"] for entry in deferred] == ["dirty"]
    assert deferred[-1]["attempts"] == 1


def test_a_bounded_pass_eventually_reaches_every_candidate_not_just_the_same_ones(
    layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-585 S5 correction: the disk-pressure pass's own bounded
    ``limit`` used to always truncate the SAME fixed-order prefix of
    candidates -- an unbounded ordinary sweep reaches every candidate
    regardless of order, but a BOUNDED pass that always inspects the
    same leading candidates never gets to whatever sits past its limit,
    however many times disk pressure recurs. ``_DISK_RECLAIM_SWEEP_LIMIT``
    is monkeypatched down to 2 so three real candidates -- all deferring
    for the SAME real reason, none of it backoff -- reproduce the
    truncation with only three worktrees instead of 33."""

    monkeypatch.setattr(cli_module, "_DISK_RECLAIM_SWEEP_LIMIT", 2)
    checkouts = []
    for index in range(3):
        checkout = layout.add(f"stuck{index}", f"feature/stuck{index}")
        layout.commit(checkout)
        # Never pushed: HEAD is on no remote ref at all, so retention
        # evidence can never be found -- a real, backoff-independent
        # deferral reason every single time this candidate is inspected.
        checkouts.append(checkout)

    layout.cleanup_now()
    layout.cleanup_now()

    for checkout in checkouts:
        deferred = layout.events("worktree.cleanup_deferred", checkout)
        assert deferred, f"{checkout} was never inspected by either bounded pass"
        assert {entry["reason"] for entry in deferred} == {"no_retention_evidence"}
        assert checkout.exists()


def test_a_disk_reclaim_pass_step_failure_is_captured_not_swallowed(
    layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-585 S5 correction: each step of the disk-pressure pass used
    to run under a bare ``with suppress(Exception):`` -- a step's own
    failure vanished silently, visible nowhere, not even in the
    ``disk.reclaim_pass`` event this call always journals. It must be
    captured into that event's own ``errors`` list instead."""

    def _boom(**_: Any) -> None:
        raise RuntimeError("unregistered sweep exploded")

    monkeypatch.setattr(cli_module, "_reclaim_unregistered_worktrees", _boom)

    result = layout.cleanup_now()

    assert result["errors"] == [
        {
            "project": PROJECT,
            "step": "unregistered",
            "type": "RuntimeError",
            "message": "unregistered sweep exploded",
        }
    ]
    [event] = layout.events_of_type("disk.reclaim_pass")
    assert event["errors"] == result["errors"]


def test_a_prune_step_failure_appears_in_the_reclaim_pass_payload_with_its_message(
    layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Correction 9c01 packet 6(c): ``prune_runtimes`` reports rather than
    raises; its own error text and the counts of candidates it could not
    remove (``in_use`` / ``process_scan_unavailable`` / ``remove_failed``)
    reach the durable ``disk.reclaim_pass`` payload, not stdout only."""

    import hermes_orchestrator.activation as activation_module
    from hermes_orchestrator.activation import RuntimePruneReport

    def _failing_prune(*_: Any, **__: Any) -> RuntimePruneReport:
        return RuntimePruneReport(
            kept=(
                ("a" * 40, "in_use:4242"),
                ("b" * 40, "remove_failed:PermissionError"),
                ("c" * 40, "remove_failed:OSError"),
                ("d" * 40, "active"),
            ),
            removed=(),
            finished=(),
            error="rmtree of runtimes/eeee failed: disk I/O error",
        )

    monkeypatch.setattr(activation_module, "prune_runtimes", _failing_prune)

    result = layout.cleanup_now()

    assert result["errors"] == [
        {
            "project": None,
            "step": "prune_runtimes",
            "type": "prune_failed",
            "message": "rmtree of runtimes/eeee failed: disk I/O error",
        }
    ]
    assert result["runtimes_blocked"] == {
        "in_use": 1,
        "process_scan_unavailable": 0,
        "remove_failed": 2,
    }
    [event] = layout.events_of_type("disk.reclaim_pass")
    assert event["errors"] == result["errors"]
    assert event["runtimes_blocked"] == result["runtimes_blocked"]


# -- Correction 9c01 packet 5: class F on every maintenance tick -------------


def _host_checkout(layout: Layout, sha: str) -> Path:
    """What ``post_merge`` leaves on every merge: a detached registered
    worktree of the self-host repo at ``state_dir/checkouts/<sha>``."""

    path = layout.state_dir / "checkouts" / sha
    path.parent.mkdir(parents=True, exist_ok=True)
    layout.git("worktree", "add", "-q", "--detach", str(path), sha, cwd=layout.repo)
    return path


@pytest.mark.asyncio
async def test_a_tick_without_disk_pressure_prunes_an_unreferenced_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout = _layout(tmp_path, monkeypatch, archive=False, self_host=True)
    old = layout.git("rev-parse", "HEAD", cwd=layout.repo).strip()
    layout.commit(layout.repo, "second.txt")
    new = layout.git("rev-parse", "HEAD", cwd=layout.repo).strip()
    unreferenced = _host_checkout(layout, old)
    dirty = _host_checkout(layout, new)
    (dirty / "local.txt").write_text("keep me\n", encoding="utf-8")
    # Plenty of free disk: the pressure pass is NOT due this tick.
    layout.seed_resource_sample(disk_free_gib=500.0, pressure="green")

    await _daemon_tick(layout)

    assert layout.events_of_type("disk.reclaim_pass") == []
    assert not unreferenced.exists()
    assert str(unreferenced) not in layout.registered()
    # Never removed dirty: class F only removes a clean checkout.
    assert (dirty / "local.txt").read_text(encoding="utf-8") == "keep me\n"

    # Replay: nothing further is removed.
    registered = layout.registered()
    await _daemon_tick(layout)
    assert layout.registered() == registered
    assert dirty.exists()
