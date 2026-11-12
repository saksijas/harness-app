"""079 fix round 1: the wiki store's commit path in isolation (I1b, I2, M1, M5).

Written before the code, the ways it could fail:
- an edit made after the gate validated the tree, but before the commit, is
  committed unchecked (git add -A picks up whatever is on disk);
- a `core.fsmonitor` (or another hook-like key) planted in the wiki's own
  `.git/config` runs as the daemon's user on `check` or `commit`;
- a rejected change is lost (untracked pages dropped, as `git stash create`
  would), or its ref message repeats a secret it refused;
- the gate raising, or the rejection ref failing, leaves the appended log
  entry in `log.md`.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from switchboard.wiki import store

PAGE = (
    "---\ntitle: Fees\nkind: repo\nrepos: []\npaths: []\nkeywords: []\n"
    "entities: []\nupdated: 2026-11-12\n---\n## Brief\n{brief}\n\n## Facts\n\n"
    "## Related\n- [index](../index.md)\n"
)
INDEX = "# Wiki index\n\n- [repos/fees.md](repos/fees.md)\n"
PASSWORD = "pass" + "word = '" + "abcdefghijklmnop'"


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=True
    ).stdout


def started(tmp_path: Path) -> Path:
    root = tmp_path / "wiki"
    store.init(root, today="2026-11-12")
    return root


def write_page(root: Path, brief: str) -> None:
    (root / "repos").mkdir(exist_ok=True)
    (root / "repos" / "fees.md").write_text(PAGE.format(brief=brief))
    (root / "index.md").write_text(INDEX)


def test_an_edit_after_the_gate_is_not_committed(tmp_path, monkeypatch) -> None:
    root = started(tmp_path)
    write_page(root, "Floors are per lender.")
    real = store.validate

    def racing(**kw):
        verdict = real(**kw)
        (root / "repos" / "fees.md").write_text(PAGE.format(brief=PASSWORD))
        return verdict

    monkeypatch.setattr(store, "validate", racing)
    result = store.commit(root, "add fees", today="2026-11-12")
    assert result.ok and result.sha
    committed = git(root, "show", "HEAD:repos/fees.md")
    assert "Floors are per lender." in committed and "abcdefghijklmnop" not in committed
    # the racing edit is still on disk, uncommitted, for the next gate
    assert git(root, "status", "--porcelain") == " M repos/fees.md\n"


def test_a_planted_fsmonitor_does_not_run(tmp_path) -> None:
    root = started(tmp_path)
    marker = tmp_path / "ran"
    hook = tmp_path / "hook.sh"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
    hook.chmod(0o755)
    git(root, "config", "core.fsmonitor", str(hook))
    write_page(root, "Floors are per lender.")
    assert store.check(root).ok
    assert store.commit(root, "add fees", today="2026-11-12").ok
    assert store.read_head(root)
    assert not marker.exists()


def test_a_rejected_change_is_kept_under_a_ref(tmp_path) -> None:
    root = started(tmp_path)
    head = git(root, "rev-parse", "HEAD")
    write_page(root, PASSWORD)  # both files untracked or modified
    result = store.commit(root, "add fees", today="2026-11-12")
    assert not result.ok and result.rejected and result.rejected_ref
    assert result.rejected_ref.startswith("refs/wiki/rejected/")
    assert git(root, "rev-parse", result.rejected_ref).strip() == result.rejected
    assert git(root, "rev-parse", "HEAD") == head
    assert git(root, "status", "--porcelain") == ""
    # the untracked page is in the kept commit; the log entry is not
    kept = git(root, "show", f"{result.rejected}:repos/fees.md")
    assert "abcdefghijklmnop" in kept
    assert "add fees" not in git(root, "show", f"{result.rejected}:log.md")
    message = git(root, "log", "-1", "--format=%B", result.rejected)
    assert message.startswith("wiki rejected: add fees")
    assert "abcdefghijklmnop" not in message
    # two rejections in the same second get two refs
    write_page(root, PASSWORD)
    again = store.commit(root, "add fees", today="2026-11-12")
    assert again.rejected_ref != result.rejected_ref
    refs = git(root, "for-each-ref", "--format=%(refname)", "refs/wiki/rejected/")
    assert len(refs.splitlines()) == 2


@pytest.mark.parametrize("where", ["validate", "_set_aside"])
def test_a_failure_restores_the_log(tmp_path, monkeypatch, where) -> None:
    root = started(tmp_path)
    log_before = (root / "log.md").read_bytes()
    write_page(root, PASSWORD if where == "_set_aside" else "Floors.")

    def boom(*a, **kw):
        raise store.WikiError("boom")

    monkeypatch.setattr(store, where, boom)
    with pytest.raises(store.WikiError, match="boom"):
        store.commit(root, "add fees", today="2026-11-12")
    assert (root / "log.md").read_bytes() == log_before
    # the operator's change is still on disk, untouched
    assert git(root, "status", "--porcelain", "--untracked-files=all") == (
        " M index.md\n?? repos/fees.md\n"
    )
