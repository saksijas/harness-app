"""The Worktrees page and the Sessions tree must not wait on the disk walk.

Measured on 2026-11-11: twelve jo-loans worktrees (node_modules, past the
200k-entry cap) took about 5 s each to walk, serially, on every request, so
`GET /api/worktrees` and `GET /api/workspace/tree` took 60-110 s. Each entry
was stamped with the time the walk began, so it was already stale when the
walk ended (the cache never hit), and every request (the tree refetches on
run messages, every 2 s) started a fresh walk; the parallel walks held the
GIL and slowed every other endpoint (`/api/task-list` 0.05 s -> 7.3 s).
"""

import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from switchboard.web import worktrees_api


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def _fresh_cache():
    worktrees_api.forget_cache()
    yield
    worktrees_api.forget_cache()


def _manager() -> SimpleNamespace:
    return SimpleNamespace(config=SimpleNamespace(repo=lambda alias: alias))


def test_dirty_cache_is_stamped_when_the_read_ends(tmp_path, monkeypatch):
    clock = Clock()
    calls: list[Path] = []

    def slow_dirty(repo, path):
        calls.append(path)
        clock.now += worktrees_api.WORKTREES_CACHE_S + 30  # a read longer than the TTL
        return False

    monkeypatch.setattr(worktrees_api.worktrees, "is_dirty", slow_dirty)
    items = [(str(tmp_path), "app")]
    worktrees_api.probe(_manager(), items, clock=clock)
    worktrees_api.probe(_manager(), items, clock=clock)
    assert len(calls) == 1  # the second read hit the cache


def test_probe_never_walks_the_disk(tmp_path, monkeypatch):
    monkeypatch.setattr(worktrees_api.worktrees, "is_dirty", lambda r, p: False)

    def boom(*a, **k):
        raise AssertionError("the request path walked the disk")

    monkeypatch.setattr(worktrees_api, "disk_bytes", boom)
    got = worktrees_api.probe(_manager(), [(str(tmp_path), "app")], clock=Clock())
    assert got[str(tmp_path)][0] is True


def test_disk_sizes_refresh_once_in_the_background(tmp_path, monkeypatch):
    clock = Clock()
    walks: list[str] = []
    gate = threading.Event()

    def walk(path, **k):
        gate.wait(5)
        walks.append(str(path))
        return 42

    monkeypatch.setattr(worktrees_api, "disk_bytes", walk)
    paths = [str(tmp_path)]

    async def scenario():
        assert worktrees_api.cached_disk(paths, clock=clock) == {str(tmp_path): None}
        first = worktrees_api.refresh_disk(paths, clock=clock)
        second = worktrees_api.refresh_disk(paths, clock=clock)  # one walk at a time
        assert first is second
        gate.set()
        await first
        assert worktrees_api.refresh_disk(paths, clock=clock) is None  # fresh: none
        clock.now += worktrees_api.DISK_CACHE_S + 1
        stale = worktrees_api.refresh_disk(paths, clock=clock)
        assert stale is not None
        await stale

    asyncio.run(scenario())
    assert walks == [str(tmp_path), str(tmp_path)]
    assert worktrees_api.cached_disk(paths, clock=clock) == {str(tmp_path): 42}
