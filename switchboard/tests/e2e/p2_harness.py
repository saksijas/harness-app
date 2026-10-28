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

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml  # P2 Task 8

from switchboard.core.github import github_auth, run_cmd  # P2 Task 3
from switchboard.prwatch import (  # P2 Task 3
    gh_reads,
    judge,  # P2 Task 7
    poller,
)
from tests.e2e import m4_harness  # P2 Task 7
from tests.e2e.m4_harness import Clock  # P2 Task 3
from tests.e2e.m4r_harness import M4RWorld

# P2 Task 3


def _world_datetime(clock: Clock) -> type[datetime]:
    """`datetime` for gh_reads whose `now()` is the world's clock: a rate
    limit's reset is judged against the world's time, not the host's."""

    class WorldDatetime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> "WorldDatetime":  # type: ignore[override]
            at = clock()
            return cls.fromtimestamp(at.timestamp(), tz or UTC)

    return WorldDatetime


# end P2 Task 3


class FakeJudge:
    """The judge's model boundary: a queue of scripted answer strings.
    `calls` keeps (prompt, model) in order."""

    def __init__(self) -> None:
        self.answers: list[str] = []
        self.calls: list[tuple[str, str]] = []
        self.account_alias: str | None = "fake"  # P2 Task 7: None = no account

    def account(self) -> str | None:  # P2 Task 7
        return self.account_alias

    def script(self, *answers: str | BaseException) -> None:  # P2 Task 7
        """Answers in order; an exception instance is raised instead (P2
        Task 7: a timeout, no usable account)."""
        self.answers.extend(answers)  # type: ignore[arg-type]

    async def judge(self, prompt: str, *, model: str, timeout_s: float) -> str:
        self.calls.append((prompt, model))
        if not self.answers:
            raise AssertionError(
                f"FakeJudge has no scripted answer (call {len(self.calls)}, "
                f"model {model}): script one with world.judge.script(...)"
            )
        answer = self.answers.pop(0)
        # P2 Task 7
        if isinstance(answer, BaseException):
            raise answer
        # end P2 Task 7
        return answer


class P2World(M4RWorld):
    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: Any,
        pr_watch: dict[str, Any] | None = None,  # P2 Task 8
        **kw: Any,
    ) -> None:
        super().__init__(tmp_path, monkeypatch, **kw)
        # P2 Task 8: `pr_watch` settings written before the daemon starts
        path = self.cfg / "switchboard.yaml"
        data = yaml.safe_load(path.read_text())
        if pr_watch:
            data["pr_watch"] = {**data.get("pr_watch", {}), **pr_watch}
        data["compose"] = {"enabled": True}  # 031 Task 14: deliveries compose
        path.write_text(yaml.safe_dump(data))
        # end P2 Task 8
        self.judge = FakeJudge()
        # P2 Task 3
        monkeypatch.setattr(gh_reads, "datetime", _world_datetime(self.clock))
        # end P2 Task 3

    # P2 Task 7
    def start(self) -> Any:
        """The daemon with `self.judge` at the judge's model boundary."""
        real = m4_harness.build

        def build(*args: Any, **kwargs: Any) -> Any:
            return real(*args, **kwargs, judge_client=self.judge)

        m4_harness.build = build  # type: ignore[assignment]
        try:
            return super().start()
        finally:
            m4_harness.build = real  # type: ignore[assignment]

    def judge_next(self) -> str:
        """One `run_next` of the judge at the world's time, through the
        daemon's settings and `self.judge`; its outcome."""
        return self.call(
            judge.run_next,
            self.core,
            self.judge,
            self.config.settings.pr_watch,
            now=self.clock(),
        )

    def judgements(self) -> list[dict]:
        rows = self.call(
            lambda: self.core.conn.execute(
                "SELECT id, watch_id, head_sha, item_keys_json, state, error"
                " FROM pr_watch_judgements ORDER BY id"
            ).fetchall()
        )
        return [dict(r) for r in rows]

    def verdicts(self, watch_id: str) -> dict[int, list]:
        """gh_id -> [verdict, verdict_head, verdict_note] of the root review
        comments."""
        rows = self.call(
            lambda: self.core.conn.execute(
                "SELECT gh_id, verdict, verdict_head, verdict_note"
                " FROM pr_watch_items WHERE watch_id = ? AND kind = 'review_comment'"
                " AND in_reply_to IS NULL ORDER BY gh_id",
                (watch_id,),
            ).fetchall()
        )
        return {
            r["gh_id"]: [r["verdict"], r["verdict_head"], r["verdict_note"]]
            for r in rows
        }

    # end P2 Task 7

    # P2 Task 3
    def poll(self) -> list[str]:
        """One watcher pass over every due watch, at the world's time, through
        the daemon's own settings, gh login and fake gh; the polled ids."""
        return self.call(
            poller.poll_due,
            self.core,
            self.config.settings.pr_watch,
            github_auth(self.config),
            now=self.clock(),
            runner=run_cmd,
        )

    def deliver(self, title: str) -> dict:
        """031 Task 14: a composed task that finished with its PR #1
        (`composed` then `finish_pr`): {task, head}."""
        task = self.composed(title)
        return {"task": task, "head": self.finish_pr(task)}

    def composed(self, title: str) -> str:
        """031 Task 14: an open composed task the operator started; its id."""
        from switchboard.compose import admit

        def go() -> str:
            got = admit.admit_composed(
                self.core, self.config, title=title, repo="app", goal="g",
                started_by="operator", origin="dashboard",
            )  # fmt: skip
            assert got.error is None and got.task is not None, got.error
            self.wf_id = got.workflow_id
            return got.task.id

        task = self.call(go)
        self.settle()
        return task

    def finish_pr(self, task: str) -> str:
        """031 Task 14: the composed task's branch `sb/<task>` on the remote
        and its PR #1 in the gh fake (Core's push and open_pr), then its
        finish(pr) as `finish.finish` records it once the PR verified (the
        outcome, the "PR ready for review" notice and its `pr.ready` item),
        carried out by the real `finish.complete` (the close, the watch).
        The PR's head."""
        from switchboard import attention_store
        from switchboard.attention import Event
        from switchboard.compose import finish
        from switchboard.compose import records as compose_records
        from switchboard.prwatch import notices
        from tests.e2e.m4_harness import CHANGE, commit_files, git

        url = "https://github.com/octo/app/pull/1"
        branch = f"sb/{task}"
        git(
            "fetch", "-q", str(self.bare), "+refs/heads/*:refs/remotes/bare/*",
            cwd=self.src,
        )  # fmt: skip
        git("checkout", "-q", "-B", branch, "bare/main", cwd=self.src)
        head = commit_files(self.src, CHANGE, "queue: 409", self.clock)
        git("push", "-q", str(self.bare), f"HEAD:refs/heads/{branch}", cwd=self.src)
        title = self.call(self.core.get_task, task).title
        state = self.gh_state()
        state.setdefault("prs", []).append(
            {
                "number": 1, "url": url, "repo": "octo/app", "state": "OPEN",
                "isDraft": False, "headRefOid": head, "author": {"login": "sb-bot"},
                "head": branch, "base": "main", "title": title, "body": "",
            }
        )  # fmt: skip
        state["next"] = 2
        self.set_gh(**{k: v for k, v in state.items() if k != "calls"})

        async def go() -> None:
            core = self.core
            c = compose_records.get(core, task)
            with core.tx():
                compose_records.update_tx(
                    core, task, finished_outcome="pr", pr_url=url, pr_number=1
                )
                channel = "telegram" if notices.bound(core) else "web"
                mid = core._record_message_tx(
                    "core_to_user", channel, f"PR ready for review: {title}\n{url}",
                    kind="notice",
                )  # fmt: skip
                attention_store.record_tx(
                    core,
                    Event("pr.ready", f"pr_ready:{c.workflow_id}", task, core.clock()),
                    message_id=mid,
                )
            notices.post(core, mid)
            await finish.complete(self.engine, task)

        self.call(go)
        self.settle()
        return head

    def deliver_history(self, title: str) -> dict:
        """031 Task 14: a Deliver delivery an older daemon published (its
        history rows, `history_delivered`: its pushed head is Switchboard's
        own) and the watch its delivery started: {task, head}."""
        from tests.e2e.m4_harness import HISTORY_SHA, history_delivered

        task = history_delivered(self, title)
        self.call(
            self.engine.watch_pr_of,
            self.call(self.core.get_task, task),
            "https://github.com/octo/app/pull/1",
        )
        return {"task": task, "head": HISTORY_SHA[0]}

    def pr_read(self, number: int, **fields: Any) -> dict:
        """Create or update the fake's `pr_reads["octo/app#<n>"]` row (an
        open PR with no comments and no checks to start with)."""
        state = self.gh_state()
        rows = state.setdefault("pr_reads", {})
        key = f"octo/app#{number}"
        row = rows.get(key) or {
            "number": number,
            "url": f"https://github.com/octo/app/pull/{number}",
            "state": "OPEN",
            "headRefOid": "a" * 40,
            "baseRefName": "main",
            "headRefName": f"feature-{number}",
            "author": {"login": "sb-bot"},
            "isDraft": False,
            "isCrossRepository": False,  # Pair Task 10
            "headRepositoryOwner": {"login": "octo"},  # 031 Task 14: a target read
            "mergedAt": None,
            "issue_comments": [],
            "review_comments": [],
            "reviews": [],
            "checks": "none",
        }
        row.update(fields)
        rows[key] = row
        self.set_gh(pr_reads=rows)
        return row

    def add_items(self, number: int, endpoint: str, *items: dict) -> None:
        """Append comments or reviews to one endpoint of a pr_reads row."""
        row = self.gh_state()["pr_reads"][f"octo/app#{number}"]
        self.pr_read(number, **{endpoint: [*row[endpoint], *items]})

    def watch_manual(self, number: int) -> str:
        """Start a manual watch of octo/app#<n>; its id."""
        watch, _ = self.call(
            lambda: self.core.start_watch(
                slug="octo/app", number=number,
                url=f"https://github.com/octo/app/pull/{number}", task_id=None,
                origin="manual", settings=self.config.settings.pr_watch,
            )
        )  # fmt: skip
        return watch.id

    def watch(self, watch_id: str) -> dict:
        return next(r for r in self.watch_rows() if r["id"] == watch_id)

    def gh_reads_calls(self) -> list[list[str]]:
        """The watcher's gh calls so far (pr view/checks, api repos/..)."""
        return [
            c
            for c in self.gh_state()["calls"]
            if c[:2] in (["pr", "checks"], ["api", "user"])
            or (c[:2] == ["pr", "view"] and "--json" in c and c[2].isdigit())
            or (c[:1] == ["api"] and any(a.startswith("repos/") for a in c))
        ]

    # end P2 Task 3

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
        # 031 Task 14: a composed task's finish notice is a notice row too
        # (Deliver's "PR opened" row had no kind); the watcher's are these
        return [
            r["text"] for r in rows if not r["text"].startswith("PR ready for review:")
        ]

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


# 031 Task 14: test_p2_fixup's helpers, kept for the P2 tests that read a
# delivered PR's watch (Deliver's fix delivery went: a fix-up is a composed
# task, tests/e2e/test_compose_replaces_deliver.py)
def deliver_original(w: P2World, a: Any = None) -> dict:
    """The original task's PR (#1, by sb-bot), watched: a composed task that
    finished with it (an M4 delivery before)."""
    f = w.deliver("Queue answers 409")
    f["branch"] = f"sb/{f['task']}"
    return f


def refusal(w: P2World, watch_id: str) -> str:
    """The reason `start_fixup` refuses with (it must refuse)."""
    import pytest

    from switchboard.prwatch import fixup

    with pytest.raises(fixup.FixupRefused) as err:
        w.call(fixup.start_fixup, w.engine, watch_id)
    return err.value.reason


# end 031 Task 14
