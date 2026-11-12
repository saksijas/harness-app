"""087 doc pages, T1: settings, seed, migration 52 and the store.

Failure modes (written first): a page made twice (unique index); a page file
modified or swapped for a symlink after it was written (read_verified);
a request-shaped name reaching outside the folder (SAFE parts); a hard link to
the page (nlink); the day's cost counting another kind or another day; a repo
that opted in while the global flag is off; an unknown key in a repo's block.
"""

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from switchboard.config import (
    Config,
    DocPagesSettings,
    RepoConfig,
    RepoDocPages,
    repo_doc_pages,
)
from switchboard.core.service import Core
from switchboard.docpages import store

NOW = datetime(2026, 11, 12, 10, 0, tzinfo=UTC)


def _enqueue(core: Core, page: str, version: str = "20261112T100000Z") -> str:
    with core.tx() as conn:
        pid, _ = store.enqueue_tx(
            conn, source_kind="plan", source_id="t_1", version=version,
            doc_kind="spec", repo="r", base_sha="a" * 40, doc_sha256="b" * 64,
            title="T" * 300, page=page, now=NOW,
        )  # fmt: skip
    return pid


def test_queue_once_take_in_order_and_cost(core: Core) -> None:
    ids = {p: _enqueue(core, p) for p in ("questions", "review", "briefing", "spec")}
    with core.tx() as conn:  # again: the same rows, not new ones
        again, created = store.enqueue_tx(
            conn, source_kind="plan", source_id="t_1", version="20261112T100000Z",
            doc_kind="spec", repo="r", base_sha="a" * 40, doc_sha256="b" * 64,
            title="x", page="spec", now=NOW,
        )  # fmt: skip
    assert (again, created) == (ids["spec"], False)
    got = []
    for _ in range(4):
        with core.tx() as conn:
            row = store.take_next(conn)
        assert row is not None and row.state == "running" and row.attempts == 1
        got.append(row.page)
    assert got == ["briefing", "spec", "review", "questions"]
    with core.tx() as conn:
        assert store.take_next(conn) is None
        store.set_state_tx(
            conn, ids["spec"], "ready", usd_add=0.4, now=NOW, file_sha256="c" * 64,
            findings=[{"kind": "x", "at": "y"}],
        )  # fmt: skip
        store.set_state_tx(conn, ids["review"], "failed", usd_add=0.3, reason="bad")
    row = store.get(core.conn, ids["spec"])
    assert row and row.state == "ready" and row.ready_at and len(row.title) == 200
    assert row.findings == [{"kind": "x", "at": "y"}]
    assert store.version_usd(core.conn, row) == pytest.approx(0.7)
    assert [p.page for p in store.siblings(core.conn, row)] == list(store.PAGES)
    assert len(store.for_task(core.conn, "t_1")) == 4
    assert store.for_task(core.conn, "other") == []


def test_day_usd_counts_only_doc_pages_today(core: Core) -> None:
    def session(i: str, kind: str, at: datetime, usd: float) -> None:
        core.conn.execute(
            "INSERT INTO agent_sessions (id, kind, label, status, started_at,"
            " cost_usd) VALUES (?,?,?,?,?,?)",
            (i, kind, "l", "done", at.isoformat(timespec="seconds"), usd),
        )

    session("a1", "doc_pages", NOW - timedelta(hours=1), 0.5)
    session("a2", "doc_pages", NOW, 0.25)
    session("a3", "labeller", NOW, 9.0)
    session("a4", "doc_pages", NOW - timedelta(days=1), 9.0)
    assert store.day_usd(core.conn, NOW) == pytest.approx(0.75)


def test_files_are_private_verified_and_tamper_evident(
    core: Core, tmp_path: Path
) -> None:
    pid = _enqueue(core, "briefing")
    row = store.get(core.conn, pid)
    assert row
    root = tmp_path / "doc-pages"
    sha = store.write_page_for(core.conn, root, row, "briefing.html", b"<p>hi</p>")
    with core.tx() as conn:
        store.set_state_tx(conn, pid, "ready", file_sha256=sha, now=NOW)
    row = store.get(core.conn, pid)
    assert row
    d = store.page_dir(core.conn, root, row)
    assert oct(d.stat().st_mode & 0o777) == "0o700"
    assert oct(d.parent.stat().st_mode & 0o777) == "0o700"
    assert oct((d / "briefing.html").stat().st_mode & 0o777) == "0o600"
    assert [p.name for p in d.iterdir()] == ["briefing.html"]  # no .part left
    assert store.read_verified(core.conn, root, row) == b"<p>hi</p>"
    (d / "briefing.html").write_bytes(b"<p>HI</p>")  # same size, new bytes
    with pytest.raises(store.Unverified, match="sha256"):
        store.read_verified(core.conn, root, row)
    (d / "briefing.html").unlink()
    os.symlink("/etc/hosts", d / "briefing.html")
    with pytest.raises(store.Unverified, match="plain file"):
        store.read_verified(core.conn, root, row)
    with pytest.raises(ValueError):
        store.write_page(d, "../x.html", b"x")
    for bad in ("../x", "a/b"):
        with pytest.raises(store.Unverified, match="unsafe"):
            store.read_verified(core.conn, root, row, bad, sha256="a" * 64)
    with core.tx() as conn:
        with pytest.raises(ValueError, match="ready"):
            store.set_state_tx(conn, pid, "ready")
        with pytest.raises(ValueError, match="source_kind"):
            store.enqueue_tx(
                conn, source_kind="x", source_id="s", version="1", doc_kind="spec",
                repo="r", base_sha="a", doc_sha256="b", title="t", page="spec",
                now=NOW,
            )  # fmt: skip


def test_flags_and_repo_block(tmp_path: Path) -> None:
    assert DocPagesSettings().enabled is False
    assert DocPagesSettings().kinds == ["spec", "plan", "note", "roadmap"]
    with pytest.raises(ValidationError):
        RepoDocPages(enabled=True, typo=1)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        RepoDocPages(customers=["x" * 81])
    with pytest.raises(ValidationError):
        RepoDocPages(deny_terms=["x"] * 201)
    repo = RepoConfig(alias="r", path=tmp_path, doc_pages=RepoDocPages(enabled=True))
    other = RepoConfig(alias="o", path=tmp_path)

    class _S:
        def __init__(self, on: bool) -> None:
            self.doc_pages = DocPagesSettings(enabled=on)

    class _C:
        def __init__(self, on: bool) -> None:
            self.settings = _S(on)
            self.repos = [repo, other]

    assert repo_doc_pages(_C(True), "r")  # type: ignore[arg-type]
    assert not repo_doc_pages(_C(True), "o")  # type: ignore[arg-type]
    assert not repo_doc_pages(_C(True), "nope")  # type: ignore[arg-type]
    assert not repo_doc_pages(_C(False), "r")  # type: ignore[arg-type]
    assert Config  # imported for the type only
