"""The P2 end-to-end harness (Phase 2a, the PR watcher).

`P2World` is the M4R world (the real daemon in-process, a throwaway state dir
and config) plus what the watcher's scenarios need:

- `gh_state()` / `set_gh(...)`: the fake `gh`'s state file (World's own
  helpers, inherited), where Task 1 adds PR checks, comments and reviews;
- `poll()`: one watcher pass, synchronously (wired in Task 3; until then it
  raises NotImplementedError);
- `advance(minutes)`: the injected clock moves, nothing else runs;
- `judge`: a `FakeJudge` at the model boundary (used from Task 7);
- `notices()`: the operator notices sent since the world's start, as text;
- `watch_rows()` / `watch_events()`: the watcher's rows and events, for
  artifacts (`World.record` aliases the ids).

Ways this harness could make a scenario lie, written down before the code:
1. the judge answers a prompt nobody scripted (an empty queue must raise);
2. `advance` runs a poll by itself, so a scenario never sees the gap;
3. `notices` reads a different table than the one the operator is sent from.
"""

from datetime import timedelta
from pathlib import Path
from typing import Any

from tests.e2e.m4r_harness import M4RWorld


class FakeJudge:
    """The judge's model boundary: a queue of scripted answer strings.
    `calls` keeps (prompt, model) in order."""

    def __init__(self) -> None:
        self.answers: list[str] = []
        self.calls: list[tuple[str, str]] = []

    def script(self, *answers: str) -> None:
        self.answers.extend(answers)

    async def judge(self, prompt: str, *, model: str, timeout_s: float) -> str:
        self.calls.append((prompt, model))
        if not self.answers:
            raise AssertionError(
                f"FakeJudge has no scripted answer (call {len(self.calls)}, "
                f"model {model}): script one with world.judge.script(...)"
            )
        return self.answers.pop(0)


class P2World(M4RWorld):
    def __init__(self, tmp_path: Path, monkeypatch: Any, **kw: Any) -> None:
        super().__init__(tmp_path, monkeypatch, **kw)
        self.judge = FakeJudge()

    def poll(self) -> None:
        """One watcher pass over every due watch (Task 3)."""
        raise NotImplementedError("P2World.poll is wired in Task 3")

    def advance(self, minutes: float) -> None:
        self.clock.advance(timedelta(minutes=minutes))

    def notices(self) -> list[str]:
        """The text of every operator notice since the world's start: the
        messages `send_notice` records (kind 'notice', either direction)."""
        rows = self.call(
            lambda: self.core.conn.execute(
                "SELECT text FROM messages WHERE kind = 'notice' ORDER BY rowid"
            ).fetchall()
        )
        return [r["text"] for r in rows]

    def send_notice(self, text: str) -> None:
        """A notice through the daemon's real `send_notice` path."""
        self.call(self.app.state.send_notice, text)

    def watch_rows(self) -> list[dict]:
        rows = self.call(
            lambda: self.core.conn.execute(
                "SELECT * FROM pr_watches ORDER BY created_at, rowid"
            ).fetchall()
        )
        return [dict(r) for r in rows]

    def watch_events(self) -> list[dict]:
        return self.call(
            lambda: [
                {"watch": r["subject_id"], "kind": r["kind"], "data": r["data_json"]}
                for r in self.core.conn.execute(
                    "SELECT subject_id, kind, data_json FROM events"
                    " WHERE subject_type = 'pr_watch' ORDER BY id"
                ).fetchall()
            ]
        )
