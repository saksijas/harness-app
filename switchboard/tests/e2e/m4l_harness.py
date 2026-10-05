"""The M4L end-to-end harness (Task 10; Tasks 13-15 append helpers at the end).

`LinearWorld` is M4's `World` (tests/e2e/m4_harness.py, not edited) with
Linear switched on:

- config: `World.__init__` writes the YAML; this class then adds
  `linear_config_dir` (a 0700 dir holding `KEY`), `linear` overrides and
  `linear_team: ENG` on the repo `app`, before anything is built;
- Linear itself: `FakeLinear` (tests/fakes/fake_linear.py) on the world's
  clock, users `me` (Mustafa, the key's user) and `ana` (Ana), teams ENG and
  OPS, the label `switchboard`. It is reached only through the transport
  `start()` injects into M4's `build()` (`World` has no build hook, so
  `start()` wraps the `build` name `m4_harness` imported for the length of
  `World.start()`);
- ordering: the daemon's Linear loop never runs (`linear_autopoll=False`).
  `poll()` and `pump()` run `poll_once` / `pump_now` on the daemon's loop
  when the test says so, as M4's agents act only when told.

Artifacts: `checkpoint(step)` records M4's snapshot (when a delivery
exists) plus `linear_snapshot()`; Linear UUIDs (issues, users, comment ids)
are aliased `uuid<n>` in order of first appearance, on top of M4's id, SHA
and digest aliases. No times are recorded.

Later tasks append helpers at the END of this file only, each in its own
fenced block (`# M4L Task <n>` ... `# end M4L Task <n>`).
"""

import json
import os
import re
from pathlib import Path
from typing import Any

import yaml

from switchboard.linear import auth
from switchboard.linear import records as lrecords
from tests.e2e import m4_harness
from tests.e2e.m4_harness import Agents, World
from tests.fakes.fake_linear import ME, FakeLinear

KEY = "lin_api_" + "E" * 40
TEAM = "ENG"
_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")


class LinearWorld(World):
    KEY = KEY

    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: Any,
        *,
        linear: dict | None = None,
        linear_team: str | None = TEAM,
        **kw: Any,
    ) -> None:
        super().__init__(tmp_path, monkeypatch, **kw)
        self.key_dir = tmp_path / "linear"
        self.key_dir.mkdir(mode=0o700)
        os.chmod(self.key_dir, 0o700)
        auth.write_key(self.key_dir, KEY, stamp="t0")
        self._stamp = 0
        self.edit_settings(linear_config_dir=str(self.key_dir), linear=linear or {})
        if linear_team is not None:
            self.edit_repo(linear_team=linear_team)
        self.fake = FakeLinear(clock=self.clock)
        self.fake.add_user("me", "Mustafa", me=True)
        self.fake.add_user("ana", "Ana")
        self.fake.add_team("ENG")
        self.fake.add_team("OPS")
        self.fake.label("switchboard")
        self.agents = Agents(self)
        self.linear: Any = None

    # --- config (before start, or followed by restart) ---------------------

    def edit_settings(self, **update: Any) -> None:
        path = self.cfg / "switchboard.yaml"
        data = yaml.safe_load(path.read_text())
        data.update(update)
        path.write_text(yaml.safe_dump(data))

    def edit_repo(self, **update: Any) -> None:
        path = self.cfg / "repos.yaml"
        data = yaml.safe_load(path.read_text())
        data["repos"][0].update(update)
        path.write_text(yaml.safe_dump(data))

    # --- the daemon -------------------------------------------------------

    def start(self) -> Any:
        """M4's start, with FakeLinear's transport and no Linear loop."""
        real = m4_harness.build

        def build(*args: Any, **kwargs: Any) -> Any:
            return real(
                *args,
                **kwargs,
                linear_transport=self.fake.transport(key=KEY),
                linear_autopoll=False,
            )

        m4_harness.build = build  # type: ignore[assignment]
        try:
            client = super().start()
        finally:
            m4_harness.build = real  # type: ignore[assignment]
        self.linear = self.app.state.linear
        return client

    # --- Linear side ------------------------------------------------------

    def issue(
        self,
        title: str,
        *,
        team: str = TEAM,
        labelled_by: str | None = "me",
        assignee: str | None = "me",
        project: str | None = None,
        description: str = "",
        history_complete: bool = True,
        creator: str | None = "me",
    ) -> Any:
        """An issue in Linear. `labelled_by`: "me", "ana" (a history entry),
        "creation" (label set when `creator` created it) or None (no
        label)."""

        def who(h: str | None) -> Any:
            return ME if h == "me" else h

        labels = () if labelled_by is None else ("switchboard",)
        by = None if labelled_by in (None, "creation") else who(labelled_by)
        return self.fake.add_issue(
            team, title, assignee=who(assignee), labels=labels, labelled_by=by,
            project=project, description=description,
            history_complete=history_complete, creator=who(creator),
        )  # fmt: skip

    def write_key(self, text: str) -> None:
        """A new key in the key file (`linear login` again), accepted by the
        fake; the daemon reads it on its next poll."""
        self._stamp += 1
        auth.write_key(self.key_dir, text, stamp=f"t{self._stamp}")
        self.fake.accept_key(text)

    # --- Switchboard side -------------------------------------------------

    def poll(self, force: bool = True) -> Any:
        """One poll on the daemon's loop (then the engine's kicked work)."""
        st = self.call(self.linear.poll_once, force=force)
        self.settle()
        return st

    def pump(self) -> None:
        """The outbox only (what a kick does)."""
        self.call(self.linear.pump_now)
        self.settle()

    def linear_rows(self) -> list[list[Any]]:
        def read() -> list[list[Any]]:
            return [
                [r.identifier, r.intake, r.reason, r.repo, r.task_id, r.changes,
                 r.detached]
                for r in lrecords.list_issues(self.core)
            ]  # fmt: skip

        return self.call(read)

    def linear_ops(self) -> list[list[Any]]:
        def read() -> list[list[Any]]:
            rows = self.core.conn.execute(
                "SELECT l.identifier, o.kind, o.milestone, o.state, o.attempts,"
                " o.receipt_json FROM linear_ops o"
                " JOIN linear_issues l ON l.issue_id = o.issue_id ORDER BY o.rowid"
            )
            out = []
            for r in rows:
                receipt = json.loads(r[5]) if r[5] else {}
                out.append([r[0], r[1], r[2], r[3], r[4], bool(receipt.get("adopted"))])
            return out

        return self.call(read)

    def linear_snapshot(self) -> dict:
        """Switchboard's Linear rows and ops, and Linear as the fake has it:
        per issue its state, comment first lines and attachments (title,
        subtitle); the operation names of every request, in order."""
        issues = {
            i["identifier"]: {
                "state": self.fake.state_of(iid),
                "comments": self.fake.comment_heads(iid),
                "attachments": [[t, s] for _, t, s in self.fake.attachments_on(iid)],
            }
            for iid, i in sorted(self.fake.issues.items(), key=lambda kv: kv[1]["seq"])
        }
        return {
            "rows": self.linear_rows(),
            "ops": self.linear_ops(),
            "linear": issues,
            "requests": list(self.fake.requests),
        }

    def has_delivery(self) -> bool:
        row = self.call(
            lambda: self.core.conn.execute("SELECT 1 FROM workflows LIMIT 1").fetchone()
        )
        return row is not None

    # --- artifacts --------------------------------------------------------

    def record(self, step: str, **facts: Any) -> None:
        """M4's record, with Linear UUIDs aliased first."""
        for m in _UUID.finditer(json.dumps(facts, default=str)):
            self.aliases._name(m[0], "uuid")
        super().record(step, **facts)

    def checkpoint(self, step: str, **extra: Any) -> None:
        """One transcript entry: M4's snapshot (once a delivery exists), the
        Linear snapshot and `extra`."""
        m4 = self.snapshot() if self.has_delivery() else {}
        self.record(step, **m4, linear=self.linear_snapshot(), **extra)


# M4L Task 13
def _t13_tasks(self: LinearWorld) -> list[str]:
    """Every task id, oldest first."""
    rows = self.call(
        lambda: self.core.conn.execute("SELECT id FROM tasks ORDER BY rowid").fetchall()
    )
    return [r["id"] for r in rows]


def _t13_row(self: LinearWorld, issue_id: str) -> dict:
    """The issue's `linear_issues` row as a dict."""
    import dataclasses

    row = self.call(lrecords.get_issue, self.core, issue_id)
    assert row is not None, f"no linear row for {issue_id}"
    return dataclasses.asdict(row)


def _t13_cancel(self: LinearWorld, task_id: str) -> None:
    """The operator cancels a delivery (`POST /api/tasks/{id}/close`)."""
    r = self.api("POST", f"/api/tasks/{task_id}/close", json={"status": "cancelled"})
    assert r.status_code == 200, r.text
    self.settle()


def _t13_add_repo(self: LinearWorld, alias: str, **fields: Any) -> None:
    """A second delivery-ready repo: another clone of the same bare remote
    (origin renamed away, as `World` does) with `app`'s `github`,
    `validation` and `publish`, plus `fields`. The running daemon picks it
    up from repos.yaml on its tick; this waits until it has."""
    from tests.e2e.m4_harness import git

    path = self.tmp / "repos" / alias
    git("clone", "-q", str(self.bare), str(path), cwd=self.tmp)
    git("remote", "rename", "origin", "unused", cwd=path)
    git("remote", "set-url", "unused", str(self.tmp / "nowhere"), cwd=path)
    file = self.cfg / "repos.yaml"
    data = yaml.safe_load(file.read_text())
    app = data["repos"][0]
    data["repos"].append(
        {
            "alias": alias,
            "path": str(path),
            "github": app["github"],
            "validation": app["validation"],
            "publish": app["publish"],
            **fields,
        }
    )
    file.write_text(yaml.safe_dump(data))
    self.wait(lambda: any(r.alias == alias for r in self.config.repos), alias)


def _t13_telegram_settled(self: LinearWorld) -> list[str]:
    """Wait until every recorded Telegram message (notices and questions)
    is posted (Telegram output is async); the first lines sent."""

    def done() -> bool:
        rows = self.call(
            lambda: self.core.conn.execute(
                "SELECT external_id FROM messages WHERE direction = 'core_to_user'"
                " AND channel = 'telegram'"
            ).fetchall()
        )
        posted = all(r[0] is not None for r in rows)
        return posted and len(self.telegram.sent) == len(rows)

    self.wait(done, "every Telegram message posted")
    return self.telegram_texts()


LinearWorld.tasks = _t13_tasks  # type: ignore[attr-defined]
LinearWorld.row = _t13_row  # type: ignore[attr-defined]
LinearWorld.cancel = _t13_cancel  # type: ignore[attr-defined]
LinearWorld.add_repo = _t13_add_repo  # type: ignore[attr-defined]
LinearWorld.telegram_settled = _t13_telegram_settled  # type: ignore[attr-defined]
# end M4L Task 13
