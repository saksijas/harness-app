"""The 041 end-to-end world: a Linear link or a request builds on any repo.

`AnyRepoWorld` is M4L's `LinearWorld` (tests/e2e/m4l_harness.py, not edited)
with what an unregistered repo needs:

- config: `repos_root: <tmp>/repos` (where `add_repo` clones) and
  `auto_approve_plan: true` in switchboard.yaml (a keyword turns it off);
  `app` stays mapped to Linear team ENG; team OPS is mapped to no repo;
- two more "GitHub" remotes, `remotes/octo/widget.git` (seeded `README.md`
  and `tests/test_ok.py`) and `remotes/octo/stranger.git`, reached like
  M4's `octo/app` only through `<state>/git/remote.gitconfig`;
- the fake gh's `repo_meta`: the daemon's login can push to `octo/widget`,
  not to `octo/stranger`;
- `say(text, calls)`: the operator's chat message, with the scripted brain
  calling `calls` (tool, args) in that user-message wake, in order; it
  returns the message id and the calls' results (M4's `ScriptedBrain` runs
  each (needle, call) of `brain_script["user"].items()` whose needle is in
  the wake; `_Needles` gives every call the message itself as its needle).

Helpers stay in this file (m4_harness and m4l_harness are not edited).
"""

import json
from pathlib import Path
from typing import Any

import yaml

from tests.e2e.m4_harness import SEED_TEST, commit_files, git
from tests.e2e.m4l_harness import LinearWorld

WIDGET = "octo/widget"
STRANGER = "octo/stranger"


def seed_remote(w: LinearWorld, slug: str) -> Path:
    """A bare `remotes/<slug>.git` with one seed commit on main."""
    name = slug.split("/")[1]
    src = w.tmp / f"src-{name}"
    src.mkdir()
    git("init", "-q", "-b", "main", cwd=src)
    commit_files(
        src, {"README.md": f"{name}\n", "tests/test_ok.py": SEED_TEST}, "seed", w.clock
    )
    bare = w.remotes / f"{slug}.git"
    bare.parent.mkdir(parents=True, exist_ok=True)
    git("clone", "-q", "--bare", str(src), str(bare), cwd=w.tmp)
    return bare


class AnyRepoWorld(LinearWorld):
    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: Any,
        *,
        auto_approve_plan: bool = True,
        **kw: Any,
    ) -> None:
        super().__init__(tmp_path, monkeypatch, **kw)
        self.repos_root = tmp_path / "repos"
        self.edit_settings(
            # 031 Task 14: an issue's task is a composed task
            compose={"enabled": True},
            repos_root=str(self.repos_root), auto_approve_plan=auto_approve_plan
        )
        self.widget_bare = seed_remote(self, WIDGET)
        seed_remote(self, STRANGER)
        self.set_gh(
            repo_meta={WIDGET: {"can_push": True}, STRANGER: {"can_push": False}}
        )

    # --- the operator's chat ------------------------------------------------

    def say(self, text: str, calls: list[tuple[str, dict]]) -> tuple[str, list[dict]]:
        """The operator writes `text`; in that wake the brain calls `calls`.
        Returns (message id, the calls as recorded: tool, args, result,
        is_error)."""
        before = len(self.brain_calls)
        self.brain_script["user"] = _Needles(text, calls)
        msg = self.chat(text)
        self.wait(
            lambda: len(self.brain_calls) >= before + len(calls),
            f"{len(calls)} call(s) for {text!r}",
            120,
        )
        self.brain_script["user"] = {}
        return msg, self.brain_calls[before : before + len(calls)]

    # --- reading -------------------------------------------------------------

    def repos_yaml(self) -> bytes:
        return (self.cfg / "repos.yaml").read_bytes()

    def entry(self, alias: str) -> dict | None:
        data = yaml.safe_load(self.repos_yaml())
        return next((r for r in data["repos"] if r["alias"] == alias), None)

    def events(self, kind: str, subject_id: str | None = None) -> list[dict]:
        def read() -> list[dict]:
            sql = (
                "SELECT subject_type, subject_id, data_json FROM events"
                " WHERE kind = ?"
            )
            args: tuple = (kind,)
            if subject_id is not None:
                sql += " AND subject_id = ?"
                args = (kind, subject_id)
            rows = self.core.conn.execute(sql + " ORDER BY id", args).fetchall()
            return [
                {"subject": [r[0], r[1]], **json.loads(r[2] or "{}")} for r in rows
            ]

        return self.call(read)

    def asked(self, action: str) -> list[dict]:
        """The `operator_ask.acted` rows of `action`."""
        return [e for e in self.events("operator_ask.acted") if e["action"] == action]

    def task_questions(self, task_id: str) -> int:
        """Workflow questions plus run questions of the task."""

        def read() -> int:
            wq = self.core.conn.execute(
                "SELECT COUNT(*) FROM workflow_questions q JOIN workflows w"
                " ON w.id = q.workflow_id WHERE w.task_id = ?",
                (task_id,),
            ).fetchone()[0]
            rq = self.core.conn.execute(
                "SELECT COUNT(*) FROM questions q JOIN runs r ON r.id = q.run_id"
                " WHERE r.task_id = ?",
                (task_id,),
            ).fetchone()[0]
            return int(wq) + int(rq)

        return self.call(read)

    def question_messages(self) -> int:
        """Messages to the operator that carry a question."""
        return self.call(
            lambda: self.core.conn.execute(
                "SELECT COUNT(*) FROM messages WHERE direction = 'core_to_user'"
                " AND question_id IS NOT NULL"
            ).fetchone()[0]
        )

    def under_repos_root(self) -> list[str]:
        return sorted(p.name for p in self.repos_root.iterdir())


class _Needles(dict):
    """`brain_script["user"]` for one message: every (tool, args) of
    `calls`, in order, keyed so each matches the message's wake."""

    def __init__(self, text: str, calls: list[tuple[str, dict]]) -> None:
        super().__init__()
        self._calls = list(calls)
        self._text = text

    def items(self):  # type: ignore[override]
        return [(self._text, call) for call in self._calls]


def ok(call: dict) -> dict:
    assert not call["is_error"], call
    return json.loads(call["result"])


def err(call: dict) -> str:
    assert call["is_error"], call
    return call["result"]


# --- correction cycle 1: failures and a competing add ---------------------


def cli_reaches_github(w: LinearWorld) -> None:
    """`switchboard repo add` (and the dashboard) clone through the daemon
    user's own global git config, which M4's world points at a decoy. This
    points it at the "GitHub" remotes, so the CLI can add a repo here."""
    (w.tmp / "home" / ".gitconfig").write_text(
        f'[url "file://{w.remotes}/"]\n\tinsteadOf = https://github.com/\n'
    )


def cli_repo_add(w: LinearWorld, slug: str) -> int:
    """`switchboard repo add <slug>` in-process, on the world's config (its
    own event loop and database connection, as a second process would)."""
    from switchboard.cli import main

    return main(["repo", "add", slug, "--config", str(w.cfg)])


def repo_kinds(w: LinearWorld, alias: str) -> list[str]:
    """The kinds of the `repo` events of `alias`, oldest first."""
    return [e["kind"] for e in w.call(w.core.events_for, "repo", alias)]
